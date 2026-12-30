"""Scratch paths: files a session keeps while it is open, and never saves.

What a tool writes on the way to something else (a bundle it rebuilds to
look at, a download it unpacks) is worth nothing later, but each version
of it would stay in the session's history. A host names such folders with
``scratch=`` on the workspace (``["tmp/"]``), and what is written in them
is held in memory: in no commit, so in no fork, merge or checkout either,
and gone when the workspace closes. ``ignore=`` is the other kind of path
that is never work, for files that are to be kept (:mod:`nontainer.ignore`).

The patterns are ``ignore``'s, matched against the whole path rather than
the one below the workspace root, so ``tmp/`` is ``/tmp`` too. The folder
itself is a directory like any other and is saved; what is in it is not.

``/tmp`` needs no making: it is always there, as on any machine, and in no
commit for that. This holds whether or not it is a scratch folder. Where
it isn't, what is written there is saved like any other file.

A session's calls that run on a session of their own share its scratch
files. A fork and a scheduled run start with none.

It works below the filesystem, on the store's keys, so everything above it
(the shell, code, ``ws.files``) sees one tree. What reads the store
directly, as commits and diffs do, sees none of it.
"""

from __future__ import annotations

import errno
import json
import sys
from collections.abc import Callable, Iterator, MutableMapping
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import RLock
from typing import Any

from monkeyfs import VirtualFS

from .ignore import NO_PATTERNS, Patterns

#: The bytes a session's scratch files may take together.
SCRATCH_LIMIT = 256 * 1024 * 1024

#: Why a scratch path is never work, as :func:`nontainer.ignore.why_ignored`
#: says it.
WHY_SCRATCH = "it is in a scratch folder, whose files are not saved"

_EPOCH = datetime.fromtimestamp(0, timezone.utc).isoformat()
_TMP_ROW = json.dumps(
    {"size": 0, "created_at": _EPOCH, "modified_at": _EPOCH, "is_dir": True}
).encode()
_TMP_KEY = VirtualFS().metadata_key("/tmp")


def is_scratch(path: str, patterns: Patterns) -> bool:
    """Whether ``path``, an absolute one, is a scratch file or folder."""
    return bool(patterns) and patterns.match(path.lstrip("/"))


def _path_of(key: str) -> str | None:
    """The absolute path a file's key, or its metadata row's, is for."""
    try:
        if VirtualFS.is_metadata_key(key):
            path = VirtualFS.path_for_metadata_key(key)
        elif VirtualFS._is_vfs_key(key):
            path = VirtualFS._decode_path(key)
        else:
            return None
    except (ValueError, UnicodeDecodeError):
        return None
    return "/" + path.lstrip("/")


def _above(path: str) -> Iterator[str]:
    """The directories ``path`` is in, nearest first, without the root."""
    parent = path.rpartition("/")[0]
    while parent:
        yield parent
        parent = parent.rpartition("/")[0]


class ScratchFiles:
    """The scratch files of a session, and of the calls it runs on
    sessions of their own, by store key."""

    def __init__(self, limit: int = SCRATCH_LIMIT) -> None:
        self.limit = limit
        self.changes = 0
        """Counts changes, so a holder can tell whether there were any."""
        self._values: dict[str, Any] = {}
        self._bytes = 0
        self._names: tuple[int, frozenset[str]] | None = None
        self._lock = RLock()

    def __len__(self) -> int:
        return len(self._values)

    def __contains__(self, key: object) -> bool:
        return key in self._values

    def copy(self) -> ScratchFiles:
        """The same files, apart from these."""
        out = ScratchFiles(self.limit)
        with self._lock:
            out._values = dict(self._values)
            out._bytes = self._bytes
        return out

    def keys(self) -> list[str]:
        with self._lock:
            return list(self._values)

    def get(self, key: str, default: Any = None) -> Any:
        return self._values.get(key, default)

    @staticmethod
    def _size(key: str, value: Any) -> int:
        """A file's bytes. Its row is small, and refusing one after its
        file was taken would leave the two apart."""
        if VirtualFS.is_metadata_key(key) or not hasattr(value, "__len__"):
            return 0
        return len(value)

    def check(self, more: int, path: str) -> None:
        """Refuse what would take the files past the limit. Asked before
        a change: a move refused once its source was gone would lose it."""
        if more > 0 and self._bytes + more > self.limit:
            raise OSError(
                errno.ENOSPC,
                f"doesn't fit: scratch files take {self.limit // (1024 * 1024)} MB "
                "at most together, so remove some first",
                path,
            )

    @contextmanager
    def moving(self, more: int, path: str) -> Iterator[None]:
        """Take a move that leaves ``more`` bytes here, which is asked of
        the limit first and then not again: on the way, what moves is in
        both places."""
        with self._lock:
            self.check(more, path)
            limit, self.limit = self.limit, sys.maxsize
            try:
                yield
            finally:
                self.limit = limit

    def set(self, key: str, value: Any, path: str) -> None:
        with self._lock:
            more = self._size(key, value) - self._size(key, self._values.get(key))
            self.check(more, path)
            self._values[key] = value
            self._bytes += more
            self.changes += 1

    def drop(self, key: str) -> bool:
        with self._lock:
            if key not in self._values:
                return False
            self._bytes -= self._size(key, self._values.pop(key))
            self.changes += 1
            return True

    def names(self) -> frozenset[str]:
        """The files and folders held, and the folders on the way there."""
        with self._lock:
            if self._names is None or self._names[0] != self.changes:
                held = {path for key in self._values if (path := _path_of(key))}
                for path in tuple(held):
                    held.update(_above(path))
                self._names = (self.changes, frozenset(held))
            return self._names[1]


class ScratchState(MutableMapping):
    """A session's keys, with the scratch files' kept apart.

    What a session's ``VirtualFS`` reads and writes. A scratch file the
    store has already (saved before its folder was scratch) reads from
    there until it is next written, which takes it out: were it left, its
    old content would be back when the session next opens.
    """

    def __init__(self, base: MutableMapping[str, Any]) -> None:
        self._base = base
        self.files = ScratchFiles()
        self.patterns = NO_PATTERNS
        self.tmp = False
        """Whether ``/tmp`` is there without being made."""
        if not callable(getattr(base, "keys_with_prefix", None)):
            # VirtualFS has its own way for a store that can't select.
            self.keys_with_prefix = None  # type: ignore[assignment]

    def _scratch(self, key: str) -> str | None:
        """The path of a scratch file's key, ``None`` for any other."""
        if not self.patterns:
            return None
        path = _path_of(key)
        return path if path is not None and is_scratch(path, self.patterns) else None

    def holds(self, key: str) -> bool:
        """Whether ``key`` is a scratch file's, or its metadata row's."""
        return self._scratch(key) is not None

    def takes(self, path: str) -> bool:
        """Whether what is written at ``path`` is a scratch file."""
        return is_scratch(path, self.patterns)

    def shows(self, path: str) -> bool:
        """Whether ``path`` is one of the scratch files there are, or a
        folder on the way to one, or ``/tmp``."""
        if self.tmp and path == "/tmp":
            return True
        return len(self.files) > 0 and path in self.files.names()

    def settle(self) -> None:
        """Let go of the scratch files whose folder is a file by now: the
        store's side of the tree changed underneath them."""
        if not len(self.files):
            return
        encode = VirtualFS()._encode_path
        files: dict[str, bool] = {}
        for key in self.files.keys():
            for folder in _above(_path_of(key) or ""):
                if folder not in files:
                    files[folder] = encode(folder) in self._base
                if files[folder]:
                    self.files.drop(key)
                    break

    # -- the mapping ---------------------------------------------------

    def __getitem__(self, key: str) -> Any:
        if key in self.files:
            return self.files.get(key)
        if self.tmp and key == _TMP_KEY and key not in self._base:
            return _TMP_ROW
        return self._base[key]

    def get(self, key: str, default: Any = None) -> Any:
        if key in self.files:
            return self.files.get(key, default)
        value = self._base.get(key)
        if value is None and self.tmp and key == _TMP_KEY:
            return _TMP_ROW
        return default if value is None else value

    def get_many(self, *keys: str) -> dict[str, Any]:
        found = {key: self.files.get(key) for key in keys if key in self.files}
        rest = [key for key in keys if key not in found]
        if rest:
            batch = getattr(self._base, "get_many", None)
            if callable(batch):
                found.update(batch(*rest))
            else:
                found.update({k: self._base[k] for k in rest if k in self._base})
        if self.tmp and _TMP_KEY in keys:
            found.setdefault(_TMP_KEY, _TMP_ROW)
        return found

    def __contains__(self, key: object) -> bool:
        return key in self.files or key in self._base or (self.tmp and key == _TMP_KEY)

    def __setitem__(self, key: str, value: Any) -> None:
        path = self._scratch(key)
        if path is None:
            self._base[key] = value
            return
        self.files.set(key, value, path)
        if key in self._base:
            del self._base[key]

    def __delitem__(self, key: str) -> None:
        held = self.files.drop(key)
        if key in self._base:
            del self._base[key]
        elif not held and not (self.tmp and key == _TMP_KEY):
            raise KeyError(key)

    def _own(self, wanted: Callable[[str], bool]) -> Iterator[str]:
        """The keys that are not the store's."""
        for key in self.files.keys():
            if wanted(key) and key not in self._base:
                yield key
        if self.tmp and wanted(_TMP_KEY):
            if _TMP_KEY not in self.files and _TMP_KEY not in self._base:
                yield _TMP_KEY

    def __iter__(self) -> Iterator[str]:
        yield from self._base
        yield from self._own(lambda key: True)

    def __len__(self) -> int:
        return len(self._base) + sum(1 for _ in self._own(lambda key: True))

    def keys_with_prefix(self, *prefixes: str) -> Iterator[str]:
        # Its own first: they are at hand, and one can answer the question.
        yield from self._own(lambda key: key.startswith(prefixes))
        yield from self._base.keys_with_prefix(*prefixes)  # type: ignore[attr-defined]


class ScratchFS(VirtualFS):
    """A ``VirtualFS`` over a :class:`ScratchState`, which moves a folder
    in among the scratch files whole or not at all."""

    def __init__(self, state: ScratchState) -> None:
        super().__init__(state)
        self.scratch = state

    def _meta_drop(self, canonical: str) -> None:
        super()._meta_drop(canonical)
        if self.scratch.tmp and canonical.strip("/") == "tmp":
            self._all_meta = None  # it is there again already

    def rename(self, src: str, dst: str) -> None:
        scratch = self.scratch
        if not scratch.patterns or not self.exists(src):
            return super().rename(src, dst)
        source, target = (
            "/" + self._canonical_path(path).strip("/") for path in (src, dst)
        )
        if self.isfile(src):
            moved = [("", self.getsize(src))]
        else:
            moved = [
                (info.path[len(source) :], info.size)
                for info in self.list_detailed(source, recursive=True)
                if not info.is_dir
            ]
        more = 0
        for rel, size in moved:
            if self._encode_path(source + rel) in scratch.files:
                more -= size
            if is_scratch(target + rel, scratch.patterns):
                more += size
        replaced = self._encode_path(target)
        if source != target and replaced in scratch.files:
            more -= len(scratch.files.get(replaced))
        with scratch.files.moving(more, dst):
            super().rename(src, dst)
