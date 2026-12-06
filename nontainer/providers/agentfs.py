"""AgentFSProvider: Turso AgentFS as the workspace substrate (spike).

One SQLite file per session — the workspace-as-artifact backend: copy
the ``.db`` to back it up, open it with any sqlite tool to audit it.
Requires the ``[agentfs]`` extra (``agentfs-sdk``).

What this spike provides:

- ``fs``: a sync adapter over the (async-only) AgentFS Python SDK,
  satisfying both the termish 16-method protocol and the monkeyfs
  patch surface (``open()``, ``getsize``, ...) — so terminal AND
  sandboxed python work unchanged.
- ``kv``: a ``MutableMapping`` over AgentFS's KV. AgentFS values are
  JSON-typed; non-JSON picklables are wrapped as
  ``{"__pickle_b64__": ...}`` transparently (the fidelity/
  inspectability tradeoff: plain values stay SQL-readable, exotic
  ones ride through opaquely).
- capabilities: ``versioned=False`` for the spike (AgentFS snapshots
  are whole-file copies; wiring them as commit/checkout is future
  work), ``sql_audit=True`` (the substrate is a queryable SQLite db).

Sync facade: the SDK is async-only, so each provider owns a
background event-loop thread; every operation round-trips through it
(``run_coroutine_threadsafe``). Fine at agent timescales.
"""

from __future__ import annotations

import asyncio
import base64
import errno
import io
import json
import os
import pickle
import posixpath
import threading
from collections.abc import Iterable, Iterator, MutableMapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..errors import NotSupportedError
from ..protocol import (
    Capabilities,
    CommitInfo,
    TagInfo,
    WorkspaceDiff,
    validate_session_id,
)

_AGENTFS_CAPS = Capabilities(
    versioned=False,
    staging=False,
    cheap_fork=False,
    merge=False,
    sql_audit=True,
    fuse_mount=False,
    tags=False,
)

_PICKLE_KEY = "__pickle_b64__"


class _Loop:
    """A dedicated event-loop thread; sync facade over an async SDK."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def call(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result()

    def close(self) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)


def _iso(epoch: int | float | None) -> str:
    if not epoch:
        return ""
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _already_exists(path: str) -> FileExistsError:
    """The error a directory operation raises for a path already taken,
    carrying the errno the standard library would."""
    return FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), path)


def _os_error(e: Any, path: str) -> OSError:
    """An AgentFS ``ErrnoException`` as the ``OSError`` the standard
    library raises for the same code: ``OSError`` built from an errno
    is the matching subclass, so EISDIR is ``IsADirectoryError``, ENOENT
    ``FileNotFoundError``, ENOTDIR ``NotADirectoryError``. Callers
    (termish, the monkeyfs patch layer, its conformance kit) catch
    those, never the SDK's own type. A code the errno module doesn't
    know stays a plain ``OSError``."""
    code = getattr(errno, getattr(e, "code", ""), None)
    if code is None:
        return OSError(str(e))
    return OSError(code, os.strerror(code), path)


class _AgentFsFS:
    """Sync fs adapter: termish protocol + monkeyfs patch surface."""

    def __init__(self, afs: Any, loop: _Loop) -> None:
        self._fs = afs
        self._loop = loop
        self._cwd = "/"

    # -- path handling -------------------------------------------------

    def resolve_path(self, path: str) -> str:
        if not path or path == ".":
            path = self._cwd
        if not path.startswith("/"):
            path = posixpath.join(self._cwd, path)
        norm = posixpath.normpath(path)
        return norm if norm.startswith("/") else "/" + norm

    # -- cwd -------------------------------------------------------------

    def getcwd(self) -> str:
        return self._cwd

    def chdir(self, path: str) -> None:
        resolved = self.resolve_path(path)
        if resolved != "/" and not self.isdir(resolved):
            raise FileNotFoundError(f"No such directory: '{path}'")
        self._cwd = resolved

    # -- stat family -----------------------------------------------------

    def _stat_raw(self, path: str) -> Any | None:
        from agentfs_sdk import ErrnoException

        try:
            return self._loop.call(self._fs.stat(self.resolve_path(path)))
        except ErrnoException:
            return None

    def exists(self, path: str) -> bool:
        p = self.resolve_path(path)
        return p == "/" or self._stat_raw(p) is not None

    def isfile(self, path: str) -> bool:
        s = self._stat_raw(path)
        return bool(s and s.is_file())

    def isdir(self, path: str) -> bool:
        p = self.resolve_path(path)
        if p == "/":
            return True
        s = self._stat_raw(p)
        return bool(s and s.is_directory())

    def stat(self, path: str) -> Any:
        from agentfs_sdk import ErrnoException
        from monkeyfs.base import FileMetadata

        p = self.resolve_path(path)
        if p == "/":
            return FileMetadata(size=0, created_at="", modified_at="", is_dir=True)
        # Not through _stat_raw: the predicates turn any failure into a
        # False answer, but stat (and so os.stat under patch) has to say
        # which failure it was, as the standard library does.
        try:
            s = self._loop.call(self._fs.stat(p))
        except ErrnoException as e:
            raise _os_error(e, path) from e
        return FileMetadata(
            size=s.size,
            created_at=_iso(getattr(s, "ctime", None)),
            modified_at=_iso(getattr(s, "mtime", None)),
            is_dir=s.is_directory(),
        )

    def getsize(self, path: str) -> int:
        return self.stat(path).size

    # -- read/write ------------------------------------------------------

    def read(self, path: str, offset: int = 0, size: int = -1) -> bytes:
        """The file's bytes, or the ``size`` of them starting at
        ``offset``.

        The range is honoured by slicing what the SDK returns: AgentFS
        reads a whole file or nothing, so there is no cheaper primitive
        to forward to. Slicing is still the required behaviour rather
        than an optimization — a caller that asks for the tail of a log
        and is handed the log reads the wrong bytes at the wrong
        position.

        ``offset`` counts from the start and must not be negative; a
        negative ``size`` reads to the end; a read starting at or past
        the end returns ``b""``, and one running past the end is
        truncated to what is there.
        """
        from agentfs_sdk import ErrnoException

        if offset < 0:
            raise ValueError(f"negative offset: {offset}")
        try:
            data = self._loop.call(
                self._fs.read_file(self.resolve_path(path), encoding=None)
            )
        except ErrnoException as e:
            raise _os_error(e, path) from e
        blob = data if isinstance(data, bytes) else data.encode()
        if offset == 0 and size < 0:
            return blob
        return blob[offset:] if size < 0 else blob[offset : offset + size]

    def write(self, path: str, content: bytes | str, mode: str = "w") -> None:
        data = content.encode() if isinstance(content, str) else content
        p = self.resolve_path(path)
        if mode.startswith("a") and self.exists(p) and self.isfile(p):
            data = self.read(p) + data
        # AgentFS write_file auto-creates parent directories.
        from agentfs_sdk import ErrnoException

        try:
            self._loop.call(self._fs.write_file(p, data))
        except ErrnoException as e:
            raise _os_error(e, path) from e

    def touch(self, path: str) -> None:
        p = self.resolve_path(path)
        if not self.exists(p):
            self.write(p, b"")

    def open(self, path: str, mode: str = "r", **kwargs: Any) -> Any:
        """File-like objects for the monkeyfs open() patch.

        Mode semantics (PR#1 review): plain "r" is a read-only buffer;
        any of w/a/x/+ makes it a write-back buffer flushed on close.
        Preload rules follow real files: r+/a/a+ start from existing
        content, w/w+ TRUNCATE. Position: append modes start at end,
        everything else at 0.
        """
        binary = "b" in mode
        writing = any(c in mode for c in "wax+")
        appending = "a" in mode
        p = self.resolve_path(path)

        if not writing:
            data = self.read(p)  # raises FileNotFoundError if missing
            return io.BytesIO(data) if binary else io.StringIO(data.decode())

        if "r" in mode and not self.exists(p):
            raise FileNotFoundError(f"No such file: '{path}'")

        adapter = self
        preload = b""
        if ("r" in mode or appending) and self.exists(p):
            preload = self.read(p)  # r+/a/a+ keep content; w/w+ truncate

        class _WriteBuffer(io.BytesIO if binary else io.StringIO):  # type: ignore[misc]
            def __init__(inner) -> None:  # noqa: N805
                super().__init__(
                    preload if binary else preload.decode("utf-8", "replace")
                )
                inner.seek(0, 2 if appending else 0)

            def close(inner) -> None:  # noqa: N805
                content = inner.getvalue()
                adapter.write(p, content, mode="w")
                super().close()

            def __exit__(inner, *exc: Any) -> None:  # noqa: N805
                inner.close()

        return _WriteBuffer()

    # -- directories -----------------------------------------------------

    def mkdir(self, path: str, parents: bool = False, exist_ok: bool = False) -> None:
        from agentfs_sdk import ErrnoException

        p = self.resolve_path(path)
        if parents:
            self.makedirs(p, exist_ok=exist_ok)
            return
        try:
            self._loop.call(self._fs.mkdir(p))
        except ErrnoException as e:
            if "EEXIST" in str(e):
                # ``exist_ok`` forgives an existing directory and
                # nothing else: a file at the path is still a collision.
                if not exist_ok or not self.isdir(p):
                    raise _already_exists(path) from e
            else:
                raise _os_error(e, path) from e

    def makedirs(self, path: str, exist_ok: bool = True) -> None:
        from agentfs_sdk import ErrnoException

        p = self.resolve_path(path)
        # The parents are forgiven for existing already, because that is
        # the normal case; the target is not, and it is created last
        # through ``mkdir`` so that a collision there is judged by
        # ``exist_ok`` at the moment it happens rather than by a check
        # made before the walk.
        parents = [seg for seg in p.split("/") if seg][:-1]
        cur = ""
        for seg in parents:
            cur += "/" + seg
            try:
                self._loop.call(self._fs.mkdir(cur))
            except ErrnoException as e:
                if "EEXIST" not in str(e):
                    raise _os_error(e, path) from e
        self.mkdir(p, exist_ok=exist_ok)

    def remove(self, path: str) -> None:
        from agentfs_sdk import ErrnoException

        try:
            self._loop.call(self._fs.unlink(self.resolve_path(path)))
        except ErrnoException as e:
            raise _os_error(e, path) from e

    def rmdir(self, path: str) -> None:
        from agentfs_sdk import ErrnoException

        try:
            self._loop.call(self._fs.rmdir(self.resolve_path(path)))
        except ErrnoException as e:
            raise _os_error(e, path) from e

    def rename(self, src: str, dst: str) -> None:
        from agentfs_sdk import ErrnoException

        try:
            self._loop.call(
                self._fs.rename(self.resolve_path(src), self.resolve_path(dst))
            )
        except ErrnoException as e:
            raise _os_error(e, src) from e

    # -- listing ---------------------------------------------------------

    def list(self, path: str = ".", recursive: bool = False) -> list[str]:
        from agentfs_sdk import ErrnoException

        p = self.resolve_path(path)
        try:
            entries = self._loop.call(self._fs.readdir(p))
        except ErrnoException as e:
            raise _os_error(e, path) from e
        if not recursive:
            return sorted(entries)
        out: list[str] = []
        for name in entries:
            child = posixpath.join(p, name)
            rel = name
            out.append(rel)
            if self.isdir(child):
                out.extend(
                    posixpath.join(rel, sub) for sub in self.list(child, recursive=True)
                )
        return sorted(out)

    def list_detailed(self, path: str = ".", recursive: bool = False) -> list[Any]:
        from termish.fs import FileInfo

        p = self.resolve_path(path)
        # ``path`` answers in the namespace the query was asked in: the
        # directory as the caller spelled it, joined with the entry, so
        # a relative query lists relative paths and an absolute one
        # absolute paths. ``name`` alone is the basename.
        if path in (".", ""):
            prefix = ""
        elif path.rstrip("/") == "":
            prefix = "/"
        else:
            prefix = path.rstrip("/") + "/"
        out: list[Any] = []
        for rel in self.list(p, recursive=recursive):
            meta = self.stat(posixpath.join(p, rel))
            out.append(
                FileInfo(
                    name=posixpath.basename(rel),
                    path=prefix + rel,
                    size=meta.size,
                    created_at=meta.created_at,
                    modified_at=meta.modified_at,
                    is_dir=meta.is_dir,
                )
            )
        return out

    def glob(self, pattern: str) -> list[str]:
        import fnmatch

        if pattern.startswith("/"):
            base, rel_out = "/", False
        else:
            base, rel_out = self._cwd, True
        matches = []
        for rel in self.list(base, recursive=True):
            candidate = rel if rel_out else posixpath.join(base, rel)
            if fnmatch.fnmatch(candidate, pattern):
                matches.append(candidate)
        return sorted(matches)


class _AgentFsKV(MutableMapping[str, Any]):
    """MutableMapping over AgentFS KV with pickle-b64 fallback for
    non-JSON values (plain JSON values stay SQL-inspectable)."""

    def __init__(self, kv: Any, loop: _Loop) -> None:
        self._kv = kv
        self._loop = loop

    @staticmethod
    def _encode(value: Any) -> Any:
        # JSON pass-through only when the value ROUND-TRIPS identically
        # (json.dumps accepts tuples but returns them as lists — that
        # would silently change the value). Marker-shaped dicts are
        # force-pickled so decode can't misread user data.
        marker_shaped = isinstance(value, dict) and _PICKLE_KEY in value
        if not marker_shaped:
            try:
                # (equality is type-sensitive enough here: (1,2) != [1,2],
                # {1: 'a'} != {'1': 'a'} — non-round-tripping values fall
                # through to pickle)
                if json.loads(json.dumps(value)) == value:
                    return value
            except (TypeError, ValueError):
                pass
        raw = pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
        return {_PICKLE_KEY: base64.b64encode(raw).decode()}

    @staticmethod
    def _decode(value: Any) -> Any:
        if isinstance(value, dict) and set(value) == {_PICKLE_KEY}:
            return pickle.loads(base64.b64decode(value[_PICKLE_KEY]))
        return value

    def __getitem__(self, key: str) -> Any:
        sentinel = object()
        value = self._loop.call(self._kv.get(key, sentinel))
        if value is sentinel:
            raise KeyError(key)
        return self._decode(value)

    def __setitem__(self, key: str, value: Any) -> None:
        self._loop.call(self._kv.set(key, self._encode(value)))

    def __delitem__(self, key: str) -> None:
        if key not in self:
            raise KeyError(key)
        self._loop.call(self._kv.delete(key))

    def __iter__(self) -> Iterator[str]:
        for entry in self._loop.call(self._kv.list("")):
            yield entry["key"]

    def __len__(self) -> int:
        return len(list(iter(self)))

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        sentinel = object()
        return self._loop.call(self._kv.get(key, sentinel)) is not sentinel

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default


class AgentFSProvider:
    """``WorkspaceProvider`` over a Turso AgentFS SQLite file."""

    @classmethod
    def delete(cls, path: str | Path, sessions: Iterable[str]) -> None:
        """Delete the named sessions' SQLite files under the store root.

        ``path`` is the store base — the directory that holds one
        ``<session>.db`` per session (mirrors ``workspace()``'s layout,
        where the factory hands the provider ``base / f"{session}.db"``).
        Plural, like the other providers' ``delete``. A missing db is a
        no-op; so is a store dir that was never created. SQLite may
        leave ``-wal`` / ``-shm`` / ``-journal`` sidecars next to the
        db, so those go too. Ids are validated first — a db filename is
        a session id, and the same no-separators rule keeps the unlink
        inside the store root.
        """
        names = [validate_session_id(s) for s in sessions]
        base = Path(path).expanduser()
        if not base.is_dir():
            return  # never-materialized store: nothing to delete
        for session in names:
            db = base / f"{session}.db"
            db.unlink(missing_ok=True)
            for suffix in ("-wal", "-shm", "-journal"):
                db.with_name(db.name + suffix).unlink(missing_ok=True)

    def __init__(self, db_path: str | Path, *, session: str) -> None:
        try:
            from agentfs_sdk import AgentFS, AgentFSOptions
        except ImportError as e:
            raise ImportError(
                "AgentFSProvider requires the agentfs extra: "
                "pip install nontainer[agentfs]"
            ) from e

        validate_session_id(session)
        self._session = session
        self._db_path = Path(db_path).expanduser()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._loop = _Loop()
        self._afs = self._loop.call(
            AgentFS.open(AgentFSOptions(path=str(self._db_path)))
        )
        self._fs = _AgentFsFS(self._afs.fs, self._loop)
        self._kv = _AgentFsKV(self._afs.kv, self._loop)
        self._closed = False

    # -- identity ------------------------------------------------------

    @property
    def session(self) -> str:
        return self._session

    @property
    def caps(self) -> Capabilities:
        return _AGENTFS_CAPS

    @property
    def db_path(self) -> Path:
        """The SQLite file backing this workspace (the artifact)."""
        return self._db_path

    # -- surfaces ------------------------------------------------------

    @property
    def fs(self) -> Any:
        return self._fs

    @property
    def kv(self) -> MutableMapping[str, Any]:
        return self._kv

    @property
    def dirty(self) -> bool:
        return False  # no staging: writes are durable immediately

    @property
    def frozen(self) -> bool:
        """Never. A snapshot is what ``at_tag`` hands back, and there
        are no tags here to open one at."""
        return False

    @property
    def frozen_at(self) -> str | None:
        return None

    # -- versioning: not in the spike ------------------------------------

    def _unsupported(self, op: str) -> NotSupportedError:
        return NotSupportedError(
            f"AgentFSProvider does not support {op}() (spike scope: AgentFS "
            "snapshots are whole-file copies; wiring them as commits is "
            "future work). Use the kvgit backend for versioning."
        )

    @property
    def head(self) -> str:
        raise self._unsupported("head")

    def commit(self, info: dict[str, Any] | None = None) -> str:
        raise self._unsupported("commit")

    def checkout(
        self,
        commit_id: str,
        *,
        info: dict[str, Any] | None = None,
        adjust: Any = None,
    ) -> str:
        raise self._unsupported("checkout")

    def history(self, *, limit: int | None = None) -> Iterable[CommitInfo]:
        raise self._unsupported("history")

    def fork(self, name: str, *, at: str | None = None) -> "AgentFSProvider":
        raise self._unsupported("fork")

    def merge(
        self, source: str, *, at: Any = None, info: Any = None, ignore: Any = None
    ) -> Any:
        raise self._unsupported("merge")

    def apply(
        self,
        base: Any,
        theirs: Any,
        *,
        info: Any = None,
        ignore: Any = None,
        paths: Any = None,
        admit: Any = None,
    ) -> Any:
        raise self._unsupported("apply")

    def land(
        self,
        base: Any,
        theirs: Any,
        *,
        info: Any = None,
        expect_head: Any = None,
        admit: Any = None,
        cwd: Any = True,
    ) -> Any:
        raise self._unsupported("land")

    def commit_keys(self, info: Any = None, *, keys: Any = ()) -> Any:
        raise self._unsupported("commit_keys")

    def files_at(self, commit: str) -> Any:
        raise self._unsupported("files_at")

    def working_files(self) -> Any:
        raise self._unsupported("working_files")

    def working_diff(self, commit: str) -> Any:
        raise self._unsupported("working_diff")

    def discard(self) -> None:
        raise self._unsupported("discard")

    def drop_unmoved_cwd(self) -> bool:
        return False  # no staging, and the filesystem keeps its cwd itself

    # -- tags: unsupported ---------------------------------------------

    def tag(
        self,
        name: str,
        *,
        at: str | None = None,
        info: dict[str, Any] | None = None,
        scope: str = "session",
    ) -> str:
        raise self._unsupported("tag")

    def check_tag(self, name: str, *, scope: str = "session") -> None:
        raise self._unsupported("check_tag")

    def tags(self, *, scope: str = "session") -> dict[str, str]:
        raise self._unsupported("tags")

    def tag_info(self, name: str, *, scope: str = "session") -> "TagInfo | None":
        raise self._unsupported("tag_info")

    def delete_tag(self, name: str, *, scope: str = "session") -> None:
        raise self._unsupported("delete_tag")

    def at_tag(self, name: str, *, scope: str = "session") -> "AgentFSProvider":
        raise self._unsupported("at_tag")

    def diff(self, a: str, b: str) -> "WorkspaceDiff":
        raise self._unsupported("diff")

    # -- reading across sessions: unsupported --------------------------

    def commit_at(
        self, commit: str, *, session: str | None = None
    ) -> "CommitInfo | None":
        raise self._unsupported("commit_at")

    def key_at(self, commit: str, key: str) -> Any:
        raise self._unsupported("key_at")

    def branch_head(self, session: str) -> str:
        raise self._unsupported("branch_head")

    def expand_commit(self, commit: str, *, session: str | None = None) -> str:
        """The text unchanged: the spike holds no commit ids, so
        there is no prefix here to expand and nothing to refuse."""
        return commit

    def mount(self) -> Any:
        raise NotSupportedError(
            "FUSE mounting is not exposed by the AgentFS Python SDK; "
            "use AgentFS's own tooling to mount the db file."
        )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._loop.call(self._afs.close())
        finally:
            self._loop.close()
