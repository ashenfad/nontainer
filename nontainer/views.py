"""What a session's filesystem shows: sparse views and attachments.

Two filesystem wrappers, both in the family monkeyfs's ``MountFS`` and
``ReadOnlyFS`` belong to — a ``FileSystem`` over a ``FileSystem``,
composed once when the workspace is built:

- :class:`ViewFS` is the **sparse view** a fork can be given. The
  child's branch still holds everything its parent had; only what it
  lists and reads is narrowed. That is what makes "push this content
  to the delegate" cost no prune commit, so the merge back stays an
  ordinary three-way with no rule to special-case.
- :class:`AttachFS` is where :meth:`Workspace.files.attach` mounts
  another session's frozen tree. It is always in the chain, because
  the executor is handed the filesystem object once at open and an
  attachment made later has to be visible through the same object.

One filesystem of its own, too: :class:`TraceFS`, a rendered
conversation, which ``attach(..., trace=True)`` mounts at ``.trace``
beside the attached tree.

**The write rule.** A narrowed session may CREATE a new path anywhere
— notes and scratch are ordinary, and a new path merges as an
addition. Modifying or deleting a path that exists outside the view is
refused with ``PermissionError``: you cannot overwrite what you cannot
see. Created paths join the view, because a delegate that could not
read back its own note would be a worse deal than git's sparse
checkout, not a better one. A merge brings hidden files without asking,
as a sparse checkout does, but one it leaves conflicted joins the view:
the session has to resolve it.

**Where the view is recorded.** :data:`VIEW_KEY`, a reserved store key
beside the ws-git blob, so it survives reopen and travels with a fork.
It merges ``MergeChoice.OURS``: a view describes the session reading
it, and a caller merging a narrowed delegate keeps its own (usually
absent, meaning the whole tree).

The record holds two lists, because two questions need them. The
**view** is what the session can see right now and is what the write
rule is checked against; the **seed** is what it was given and never
grows. A diff groups by the seed — the note a delegate wrote is in its
view because it made it, and it is exactly the collateral a caller
looking at the diff must not miss.
"""

from __future__ import annotations

import dataclasses
import json
import posixpath
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from .errors import NotSupportedError

if TYPE_CHECKING:
    from .scratch import ScratchState
    from .workspace.results import FileDescription

#: Reserved store key holding this session's view, when it has one. Not
#: a file key (the VFS prefixes its own), so no path can collide with
#: it. Absent means the full tree — a session with the whole tree
#: records nothing.
VIEW_KEY = "__ws_view__"

#: Layout version of the record.
VIEW_VERSION = 1


def read_many(fs: Any, paths: Iterable[str]) -> dict[str, bytes]:
    """Whole files by path, for those of ``paths`` that are files.

    One batched read where ``fs`` offers ``read_many`` (monkeyfs's
    ``VirtualFS`` answers it with one fetch from the store), one
    ``read`` per path where it does not. A path that is not a file is
    left out rather than raised on.
    """
    paths = list(paths)
    batch = getattr(fs, "read_many", None)
    if batch is not None:
        return batch(paths)
    found: dict[str, bytes] = {}
    for path in paths:
        try:
            found[path] = fs.read(path)
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            continue
    return found


def describe_many(fs: Any, paths: Iterable[str]) -> dict[str, FileDescription]:
    """Ask the effective filesystem for metadata, with no fallback to reads."""
    try:
        batch = getattr(fs, "describe_many", None)
    except PermissionError:
        # ReadOnlyFS refuses probes outside its fixed set of known methods.
        batch = None
    if not callable(batch):
        raise NotSupportedError("This filesystem does not support describe_many")
    requested = tuple(dict.fromkeys(paths))
    rows = batch(requested)
    # A backend may return extra rows. Never expose keys outside this batch.
    return {path: rows[path] for path in requested if path in rows}


def _record(raw: Any) -> dict | None:
    """A view record, parsed, or ``None`` where there is none to read.

    Tolerant of absence and of a layout it does not know: either means
    "this session sees everything", which is the answer that cannot
    hide a file from its owner by accident.
    """
    if isinstance(raw, dict):
        parsed: Any = raw
    elif raw is None:
        return None
    else:
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return None
    if not isinstance(parsed, dict) or parsed.get("version") != VIEW_VERSION:
        return None
    return parsed


def _paths(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(sorted({p for p in value if isinstance(p, str) and p.startswith("/")}))


def parse_view(raw: Any) -> tuple[str, ...] | None:
    """What this session can see now, or ``None`` for the full tree. An
    empty view is ``()``: a session given no files, which sees what it
    makes."""
    parsed = _record(raw)
    if parsed is None or not isinstance(parsed.get("paths"), list):
        return None
    return _paths(parsed["paths"])


def parse_seed(raw: Any) -> tuple[str, ...]:
    """What this session was GIVEN — its view minus what it has made
    since. Empty for a session that sees the whole tree, and what a
    diff groups by: the paths a delegate created are its own, and they
    are exactly the collateral a caller must not miss."""
    parsed = _record(raw)
    if parsed is None:
        return ()
    if isinstance(parsed.get("seed"), list):
        # Empty is a seed too: an empty view was given nothing, and what
        # it has made since is its own.
        return _paths(parsed["seed"])
    return _paths(parsed.get("paths"))


def encode_view(
    paths: "tuple[str, ...] | list[str]",
    seed: "tuple[str, ...] | list[str] | None" = None,
) -> bytes:
    return json.dumps(
        {
            "version": VIEW_VERSION,
            "paths": sorted(set(paths)),
            "seed": sorted(set(paths if seed is None else seed)),
        },
        sort_keys=True,
    ).encode()


def normalize_view(paths: "Any", root: str) -> tuple[str, ...]:
    """Caller-spelled seed paths → workspace-absolute, normalized.

    A seed is a directory or a file, spelled the way the caller thinks
    of it: absolute (``/workspace/auth``) or relative to the workspace
    root (``auth``), with or without a trailing slash. Empty is an
    empty view: a session given no files, which still lists its own
    root and sees what it makes there. A caller who means the whole
    tree passes ``None``.

    The filesystem root ``/`` is rejected for the same reason from the
    other end: a view of everything is not a view, and the spelling
    for it is ``paths=None``. The workspace root (``/workspace``) is
    an ordinary seed and does show the whole tree.
    """
    if isinstance(paths, str):
        paths = [paths]
    out: set[str] = set()
    for entry in paths:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(f"view paths must be non-empty strings: {entry!r}")
        text = entry.strip().rstrip("/") or "/"
        if not text.startswith("/"):
            text = posixpath.join(root, text)
        text = posixpath.normpath(text)
        if text == "/":
            raise ValueError(
                f"{entry!r} names the whole filesystem, which is not a view — "
                "pass paths=None for the whole tree, or name the workspace "
                f"root ({root!r}) to see all of it as a seed"
            )
        out.add(text)
    return tuple(sorted(out))


class ViewFS:
    """A filesystem narrowed to a subset of the tree beneath it.

    Everything outside the view reads as absent — ``exists`` is False,
    ``list`` does not name it, ``read`` and ``stat`` raise
    ``FileNotFoundError`` — while the tree underneath still holds it,
    which is what keeps a merge back ordinary. Writes follow the rule
    in this module's docstring: new paths anywhere, no modification or
    deletion of what the view hides.

    Ancestors of a view entry stay visible as directories, or the
    session could not list its own root to reach its seed. So do the
    workspace ``root`` and its ancestors, so that a session with an
    empty view can still list its root and write there.
    """

    __slots__ = ("_fs", "_paths", "_extend", "_root", "_scratch")

    def __init__(
        self,
        fs: Any,
        paths: "tuple[str, ...]",
        *,
        extend: "Any" = None,
        root: str | None = None,
        scratch: "ScratchState | None" = None,
    ) -> None:
        self._fs = fs
        # The session's own scratch files, which it is always shown: they
        # were made while it was open, not given or hidden. Making one
        # records nothing, since nothing of it is saved.
        self._scratch = scratch
        self._paths = tuple(sorted(set(paths)))
        self._root = None if root is None else posixpath.normpath(root)
        # Called with the new full view whenever a created path widens
        # it, so the record on the branch keeps up with what the
        # session can see. ``None`` in tests and other read-only uses.
        self._extend = extend

    # -- the view -------------------------------------------------------

    @property
    def view(self) -> tuple[str, ...]:
        return self._paths

    def __repr__(self) -> str:
        return f"<view of {type(self._fs).__name__}: {list(self._paths)}>"

    def _abs(self, path: str) -> str:
        if path.startswith("/"):
            return posixpath.normpath(path)
        return posixpath.normpath(posixpath.join(self._fs.getcwd(), path))

    def _visible_abs(self, target: str) -> bool:
        if target == "/" or (
            self._root is not None
            and (target == self._root or self._root.startswith(target + "/"))
        ):
            return True  # the root, and the way to it
        if self._scratch is not None and self._scratch.shows(target):
            return True
        for entry in self._paths:
            if target == entry or target.startswith(entry + "/"):
                return True  # in the view
            if entry.startswith(target + "/") or target == "/":
                return True  # a directory on the way to the view
        return False

    def _visible(self, path: str) -> bool:
        """Whether the view shows this NAME."""
        return self._visible_abs(self._abs(path))

    def _reachable(self, path: str) -> bool:
        """Whether the view shows this name AND what it really names.

        A link is a second name for a file, so a visible link into the
        hidden part of the tree would be a way to read and write
        exactly what the view was drawn to keep out. Everything the
        view answers goes through here, listings included: an entry
        that is named but reads as absent is the kind of half-truth a
        fence would be, and a sparse view is not a fence.
        """
        return self._visible(path) and not self._escapes(path)

    def _reachable_abs(self, target: str) -> bool:
        """:meth:`_reachable` for a path already made absolute."""
        return self._visible_abs(target) and not self._escapes(target)

    def _escapes(self, path: str) -> bool:
        """Whether this name leads somewhere the view hides.

        A link is a second name for a file, and a link ANYWHERE along a
        path leads there — the last component or a directory in the
        middle, which the name says nothing about. So where the backend
        can resolve a path, the RESOLVED path is what the view is asked
        about, on every access and resolved once per call (this runs on
        every operation and on every entry of a listing).

        Only a name that leads elsewhere can escape: a path that
        resolves to itself is answered by the name check alone, so a
        session may still create a new file at a name the view hides,
        which is the write rule.

        A backend that cannot resolve falls back to one metadata
        lookup, where any link it reports is treated as leaving: where
        a link goes is the whole question, and guessing it stays inside
        is the hole this closes. A backend with no links at all answers
        no (monkeyfs's ``VirtualFS`` refuses symlinks outright).
        """
        realpath = getattr(self._fs, "realpath", None)
        if realpath is not None:
            try:
                resolved: Any = realpath(path)
            except Exception:  # noqa: BLE001 - fall back to the link check
                resolved = None
            if isinstance(resolved, str):
                target = self._abs(resolved)
                if target == self._abs(path):
                    return False  # nothing was redirected
                return not self._visible_abs(target)
        islink = getattr(self._fs, "islink", None)
        if islink is None:
            return False
        try:
            return bool(islink(path))
        except Exception:  # noqa: BLE001 - a backend that cannot say has no links
            return False

    def _hidden(self, path: str) -> str:
        return (
            f"{path!r} is outside this session's view "
            f"({', '.join(self._paths)}) — it holds a file this session "
            "was not given, and a path it cannot see is one it may not "
            "change. Write somewhere new instead."
        )

    def _refuse_missing(self, path: str, op: str) -> None:
        """A hidden path answers reads the way an absent one does."""
        raise FileNotFoundError(f"No such file or directory: {path!r} ({op})")

    def _guard_write(self, path: str) -> None:
        """The write rule, in one place: a new path anywhere, never a
        change to one the view hides."""
        if self._escapes(path):
            raise PermissionError(self._hidden(path))
        target = self._abs(path)
        if self._visible_abs(target):
            return
        if self._fs.exists(path):
            raise PermissionError(self._hidden(path))
        if self._scratch is not None and self._scratch.takes(target):
            return
        self._widen(target)

    def sees(self, path: str) -> bool:
        """Whether this session's view shows ``path`` at all.

        The visibility question on its own, for code that reaches the
        tree through the provider rather than through this filesystem —
        the agent's index, whose ``working_files`` is the whole branch
        and would otherwise let an agent stage a file it cannot see.
        """
        return self._visible(path)

    def refuse_reason(self, path: str) -> str | None:
        """Why a write to ``path`` would be refused, or ``None``.

        The write rule asked rather than enforced, for a caller that
        has to decide before it starts: a guest rung harvests a whole
        call's writes at once, and applying half of them and then
        refusing would leave the session holding work the call is about
        to be told did not happen.
        """
        if self._visible(path) or not self._fs.exists(path):
            return None
        return self._hidden(path)

    def admit(self, paths: Iterable[str]) -> None:
        """The write rule over files written underneath this filesystem,
        all of them at once: refuse if any changes a path the view
        hides, and otherwise widen the view by the ones it creates.

        For a change that lands in the tree beneath the view rather
        than through it — an apply, written by the provider — which
        would otherwise change a hidden file unasked, and create files
        the session then could not see. Nothing is widened unless all
        of it is admitted.
        """
        paths = list(paths)
        for path in paths:
            reason = self.refuse_reason(path)
            if reason is not None:
                raise PermissionError(reason)
        new = {self._abs(path) for path in paths if not self._visible(path)}
        if new:
            self._widen(*new)

    def show(self, paths: Iterable[str]) -> tuple[str, ...]:
        """Widen the view by whichever of ``paths`` it hides; returns
        those, as absolute paths.

        For a file the session has to act on though it was not given
        it: a merge's conflict in a hidden file is the session's to
        resolve, and markers it cannot read are no way to ask.
        """
        hidden = tuple(sorted({self._abs(p) for p in paths if not self._visible(p)}))
        if hidden:
            self._widen(*hidden)
        return hidden

    def reset(self, paths: tuple[str, ...]) -> None:
        """Put the view back to ``paths``, recording nothing: for a
        caller undoing an :meth:`admit` whose change did not land."""
        self._paths = tuple(sorted(set(paths)))

    def _widen(self, *targets: str) -> None:
        self._paths = tuple(sorted({*self._paths, *targets}))
        if self._extend is not None:
            self._extend(self._paths)

    # -- reads ----------------------------------------------------------
    #
    # Every forward takes ``*args, **kwargs``: the guard is about the
    # path, and the rest of a filesystem method's signature belongs to
    # the filesystem underneath — mirroring it here is how a wrapper
    # silently drops an argument a backend grew.

    def read(self, path: str, *args: Any, **kwargs: Any) -> Any:
        if not self._reachable(path):
            self._refuse_missing(path, "read")
        return self._fs.read(path, *args, **kwargs)

    def read_many(self, paths: Iterable[str]) -> dict[str, bytes]:
        # What the view hides is left out, as a path that is not a file
        # is: a batch read is no way around the view.
        return read_many(self._fs, [path for path in paths if self._reachable(path)])

    def describe_many(self, paths: Iterable[str]) -> dict[str, FileDescription]:
        return describe_many(
            self._fs, (path for path in paths if self._reachable(path))
        )

    def exists(self, path: str) -> bool:
        return self._reachable(path) and self._fs.exists(path)

    def lexists(self, path: str) -> bool:
        return self._visible(path) and self._fs.lexists(path)

    def isfile(self, path: str) -> bool:
        return self._reachable(path) and self._fs.isfile(path)

    def isdir(self, path: str) -> bool:
        return self._reachable(path) and self._fs.isdir(path)

    def islink(self, path: str) -> bool:
        return self._visible(path) and self._fs.islink(path)

    def stat(self, path: str, *args: Any, **kwargs: Any) -> Any:
        if not self._reachable(path):
            self._refuse_missing(path, "stat")
        return self._fs.stat(path, *args, **kwargs)

    def getsize(self, path: str) -> int:
        if not self._reachable(path):
            self._refuse_missing(path, "getsize")
        return self._fs.getsize(path)

    def readlink(self, path: str) -> str:
        # Where a link goes is content, not a name: a link out of the
        # view does not get to say where it went.
        if not self._reachable(path):
            self._refuse_missing(path, "readlink")
        return self._fs.readlink(path)

    def access(self, path: str, mode: int) -> bool:
        return self._reachable(path) and self._fs.access(path, mode)

    def samefile(self, path1: str, path2: str) -> bool:
        for path in (path1, path2):
            if not self._reachable(path):
                self._refuse_missing(path, "samefile")
        return self._fs.samefile(path1, path2)

    def list(self, path: str = ".", recursive: bool = False) -> list[str]:
        # The directory itself is asked the same question its entries
        # are: a name that leads out of the view reads as absent, so
        # listing through a linked directory finds nothing to list
        # rather than an empty directory that is not empty.
        if not self._reachable(path):
            self._refuse_missing(path, "list")
        base = self._abs(path)
        return [
            entry
            for entry in self._fs.list(path, recursive=recursive)
            if self._reachable_abs(posixpath.normpath(posixpath.join(base, entry)))
        ]

    def list_detailed(self, path: str = ".", recursive: bool = False) -> list[Any]:
        if not self._reachable(path):
            self._refuse_missing(path, "list_detailed")
        # ``FileInfo.path`` is the directory as queried joined with the
        # entry, on every backend; ``name`` is the entry's own name and
        # says nothing about where under the directory it sits, so a
        # nested entry of a recursive listing can only be placed from
        # ``path``.
        return [
            info
            for info in self._fs.list_detailed(path, recursive=recursive)
            if self._reachable_abs(self._abs(getattr(info, "path", "")))
        ]

    def glob(self, pattern: str) -> list[str]:
        return [hit for hit in self._fs.glob(pattern) if self._reachable(hit)]

    def get_metadata_snapshot(self) -> dict[str, Any]:
        # Root-relative keys, so the leading slash goes back on before
        # the view is asked about them.
        return {
            path: meta
            for path, meta in self._fs.get_metadata_snapshot().items()
            if self._reachable_abs(posixpath.normpath("/" + path.lstrip("/")))
        }

    # -- writes ---------------------------------------------------------

    def write(self, path: str, *args: Any, **kwargs: Any) -> None:
        self._guard_write(path)
        self._fs.write(path, *args, **kwargs)

    def write_many(self, files: "dict[str, Any]", *args: Any, **kwargs: Any) -> None:
        for path in files:
            self._guard_write(path)
        self._fs.write_many(files, *args, **kwargs)

    def open(self, path: str, mode: str = "r", **kwargs: Any) -> Any:
        if any(c in mode for c in "wax+"):
            self._guard_write(path)
        elif not self._reachable(path):
            self._refuse_missing(path, "open")
        return self._fs.open(path, mode, **kwargs)

    def remove(self, path: str, *args: Any, **kwargs: Any) -> None:
        self._guard_change(path, "remove")
        self._fs.remove(path, *args, **kwargs)

    def remove_many(self, paths: "list[str]", *args: Any, **kwargs: Any) -> None:
        for path in paths:
            self._guard_change(path, "remove")
        self._fs.remove_many(paths, *args, **kwargs)

    def rmdir(self, path: str, *args: Any, **kwargs: Any) -> None:
        self._guard_change(path, "rmdir")
        self._fs.rmdir(path, *args, **kwargs)

    def truncate(self, path: str, *args: Any, **kwargs: Any) -> None:
        self._guard_change(path, "truncate")
        self._fs.truncate(path, *args, **kwargs)

    def chmod(self, path: str, *args: Any, **kwargs: Any) -> None:
        self._guard_change(path, "chmod")
        self._fs.chmod(path, *args, **kwargs)

    def chown(self, path: str, *args: Any, **kwargs: Any) -> None:
        self._guard_change(path, "chown")
        self._fs.chown(path, *args, **kwargs)

    def utime(self, path: str, *args: Any, **kwargs: Any) -> None:
        self._guard_change(path, "utime")
        self._fs.utime(path, *args, **kwargs)

    def rename(self, src: str, dst: str, *args: Any, **kwargs: Any) -> None:
        self._guard_change(src, "rename")
        self._guard_write(dst)
        self._fs.rename(src, dst, *args, **kwargs)

    def replace(self, src: str, dst: str, *args: Any, **kwargs: Any) -> None:
        self._guard_change(src, "replace")
        self._guard_write(dst)
        self._fs.replace(src, dst, *args, **kwargs)

    def link(self, src: str, dst: str, *args: Any, **kwargs: Any) -> None:
        self._guard_alias(src, dst)
        self._fs.link(src, dst, *args, **kwargs)

    def symlink(self, src: str, dst: str, *args: Any, **kwargs: Any) -> None:
        self._guard_alias(src, dst)
        self._fs.symlink(src, dst, *args, **kwargs)

    def _guard_alias(self, target: str, dst: str) -> None:
        """Making a second name for a file: the view has to be drawn
        around the FILE, not around the name.

        Otherwise a narrowed session links a visible name to a file the
        view hides and then reads and writes it through the alias — the
        one hole a name-only check cannot see. The target is resolved
        the way the filesystem will resolve it (a relative one against
        the directory the link lands in), and it is checked BEFORE the
        destination, so a refused link does not widen the view on its
        way out.
        """
        where = target
        if not where.startswith("/"):
            where = posixpath.join(posixpath.dirname(self._abs(dst)), where)
        where = posixpath.normpath(where)
        if not self._visible_abs(where) and self._fs.exists(where):
            raise PermissionError(self._hidden(target))
        self._guard_write(dst)

    def _guard_change(self, path: str, op: str) -> None:
        """Changing or dropping an EXISTING path: only inside the view.

        Outside it the answer depends on what is really there — a path
        the view hides is refused by name, and one that is simply not
        there gets the filesystem's own ``FileNotFoundError``.
        """
        if self._escapes(path):
            raise PermissionError(self._hidden(path))
        if self._visible(path):
            return
        if self._fs.exists(path):
            raise PermissionError(self._hidden(path))
        self._refuse_missing(path, op)

    # -- directories and position ---------------------------------------

    def mkdir(self, path: str, *args: Any, **kwargs: Any) -> None:
        # A directory is a container, never content: making one (or
        # finding it already there) changes no file the view hides, and
        # refusing it would break the parent-creating write that is the
        # ordinary way to put a new file under an unseen directory.
        self._fs.mkdir(path, *args, **kwargs)

    def makedirs(self, path: str, *args: Any, **kwargs: Any) -> None:
        self._fs.makedirs(path, *args, **kwargs)

    def chdir(self, path: str) -> None:
        if not self._visible(path):
            self._refuse_missing(path, "chdir")
        self._fs.chdir(path)

    def getcwd(self) -> str:
        return self._fs.getcwd()

    def realpath(self, path: str) -> str:
        resolved = self._fs.realpath(path)
        if isinstance(resolved, str) and not self._visible_abs(self._abs(resolved)):
            self._refuse_missing(path, "realpath")
        return resolved

    def resolve_path(self, path: str) -> str:
        return self._fs.resolve_path(path)

    def invalidate(self) -> None:
        invalidate = getattr(self._fs, "invalidate", None)
        if invalidate is not None:
            invalidate()

    def mount(self, prefix: str, fs: Any) -> None:
        raise PermissionError(
            "a narrowed session cannot mount: composition is the "
            "workspace's, and the view sits under it"
        )


class AttachFS:
    """The session's filesystem, plus whatever is attached to it.

    Always in the chain, and transparent while nothing is attached: the
    executor is handed one filesystem object when it opens, so an
    attachment made later has to arrive through that same object rather
    than by replacing it.

    An attachment is a ``MountFS`` mount like a workspace ``Mount`` —
    unversioned, explicit, and gone when the session closes. Composing
    one moves the working directory into the composition.

    ``home`` is where the cwd lands when the one it should go back to
    no longer resolves — detaching while standing inside the
    attachment, which would otherwise leave the session at the
    filesystem root.
    """

    __slots__ = ("_base", "_attached", "_active", "_home")

    def __init__(self, base: Any, home: str = "/") -> None:
        self._base = base
        self._attached: dict[str, Any] = {}
        self._active = base
        self._home = home

    def __repr__(self) -> str:
        return f"<{type(self._base).__name__} + {sorted(self._attached)}>"

    def __getattr__(self, name: str) -> Any:
        # Private and dunder names are never forwarded: the interpreter
        # probes them on arbitrary objects and expects AttributeError,
        # and this also stops the recursion an instance built without
        # __init__ would hit looking up its own slots.
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._active, name)

    @property
    def attachments(self) -> dict[str, Any]:
        return dict(self._attached)

    def attach(self, at: str, fs: Any) -> None:
        if at in self._attached:
            raise ValueError(f"already attached at {at!r}")
        self._attached[at] = fs
        self._compose()

    def detach(self, at: str) -> None:
        if at not in self._attached:
            raise ValueError(f"nothing attached at {at!r}")
        del self._attached[at]
        self._compose()

    def _compose(self) -> None:
        cwd = self._current_cwd()
        if self._attached:
            from monkeyfs import MountFS

            active: Any = MountFS(self._base, dict(self._attached))
        else:
            active = self._base
        self._active = active
        self._move(active, cwd)

    def _current_cwd(self) -> str:
        try:
            return self._active.getcwd()
        except Exception:  # noqa: BLE001 - a filesystem with no cwd starts at /
            return "/"

    def _move(self, fs: Any, where: str) -> None:
        for target in (where, self._home):
            try:
                if fs.getcwd() != target or not fs.isdir(target):
                    fs.chdir(target)
                return
            except Exception:  # noqa: BLE001 - try home, then give up
                continue


class SubtreeFS:
    """One directory of a filesystem, shown as if it were the root.

    What an attachment mounts: the source session's workspace root, so
    a file its agent calls ``auth.py`` reads as ``<mount>/auth.py``
    rather than ``<mount>/workspace/auth.py``. Reads only — an
    attachment is a frozen state, and ``ReadOnlyFS`` wraps this to
    refuse everything else by name.
    """

    __slots__ = ("_fs", "_prefix")

    def __init__(self, fs: Any, prefix: str) -> None:
        self._fs = fs
        self._prefix = posixpath.normpath(prefix) if prefix else "/"

    def __repr__(self) -> str:
        return f"<subtree {self._prefix!r} of {type(self._fs).__name__}>"

    def _under(self, path: str) -> str:
        rel = path.lstrip("/")
        return posixpath.normpath(
            posixpath.join(self._prefix, rel) if rel else self._prefix
        )

    def _out(self, path: str) -> str:
        """A path from the source, spelled the way this view names it."""
        if path == self._prefix:
            return "/"
        if path.startswith(self._prefix + "/"):
            return path[len(self._prefix) :]
        return "/" + path.lstrip("/")

    # -- reads ----------------------------------------------------------

    def read(self, path: str, *args: Any, **kwargs: Any) -> Any:
        return self._fs.read(self._under(path), *args, **kwargs)

    def read_many(self, paths: Iterable[str]) -> dict[str, bytes]:
        named: dict[str, list[str]] = {}
        for path in paths:
            named.setdefault(self._under(path), []).append(path)
        return {
            path: data
            for under, data in read_many(self._fs, list(named)).items()
            for path in named[under]
        }

    def open(self, path: str, mode: str = "r", **kwargs: Any) -> Any:
        return self._fs.open(self._under(path), mode, **kwargs)

    def exists(self, path: str) -> bool:
        return self._fs.exists(self._under(path))

    def lexists(self, path: str) -> bool:
        return self._fs.lexists(self._under(path))

    def isfile(self, path: str) -> bool:
        return self._fs.isfile(self._under(path))

    def isdir(self, path: str) -> bool:
        return self._fs.isdir(self._under(path))

    def islink(self, path: str) -> bool:
        return self._fs.islink(self._under(path))

    def stat(self, path: str, *args: Any, **kwargs: Any) -> Any:
        return self._fs.stat(self._under(path), *args, **kwargs)

    def getsize(self, path: str) -> int:
        return self._fs.getsize(self._under(path))

    def readlink(self, path: str) -> str:
        return self._out(self._fs.readlink(self._under(path)))

    def realpath(self, path: str) -> str:
        return self._out(self._fs.realpath(self._under(path)))

    def resolve_path(self, path: str) -> str:
        return self._out(self._fs.resolve_path(self._under(path)))

    def access(self, path: str, mode: int) -> bool:
        return self._fs.access(self._under(path), mode)

    def samefile(self, path1: str, path2: str) -> bool:
        return self._fs.samefile(self._under(path1), self._under(path2))

    def list(self, path: str = ".", recursive: bool = False) -> list[str]:
        # Entries come back relative to the directory that was asked
        # for, so they need no translation.
        return self._fs.list(self._under(path), recursive=recursive)

    def list_detailed(self, path: str = ".", recursive: bool = False) -> list[Any]:
        # The source spells each entry's path under its own prefix; the
        # view answers in its own namespace, as every other path it
        # hands back does.
        return [
            dataclasses.replace(info, path=self._out(info.path))
            for info in self._fs.list_detailed(self._under(path), recursive=recursive)
        ]

    def glob(self, pattern: str) -> list[str]:
        return [self._out(hit) for hit in self._fs.glob(self._under(pattern))]

    def get_metadata_snapshot(self) -> dict[str, Any]:
        prefix = self._prefix.lstrip("/")
        out: dict[str, Any] = {}
        for path, meta in self._fs.get_metadata_snapshot().items():
            plain = path.lstrip("/")
            if prefix and plain != prefix and not plain.startswith(prefix + "/"):
                continue
            out[plain[len(prefix) :].lstrip("/") if prefix else plain] = meta
        return out

    # -- position -------------------------------------------------------

    def getcwd(self) -> str:
        return "/"

    def chdir(self, path: str) -> None:
        if not self.isdir(path):
            raise FileNotFoundError(f"No such directory: {path!r}")

    def invalidate(self) -> None:
        invalidate = getattr(self._fs, "invalidate", None)
        if invalidate is not None:
            invalidate()


class TraceFS:
    """A rendered trace (:class:`~nontainer.traces.Trace`) as a
    filesystem: what ``attach(..., trace=True)`` mounts at ``.trace``.

    Nothing is rendered until something is read. ``load`` is called once,
    on the first call that needs the files, and returns the trace with
    the epoch time every file reports as its own (the pinned commit's).
    Each file is rendered the first time it is read and kept: it belongs
    to an immutable commit. Directories are the ones the files' paths
    imply. Reads only; ``ReadOnlyFS`` wraps this to refuse the rest by
    name.
    """

    __slots__ = ("_load", "_lock", "_trace", "_time", "_files", "_dirs", "_rendered")

    def __init__(self, load: Any) -> None:
        import threading

        self._load = load
        self._lock = threading.Lock()
        self._trace: Any = None
        self._time = ""
        self._files: frozenset[str] = frozenset()
        self._dirs: frozenset[str] = frozenset()
        self._rendered: dict[str, bytes] = {}

    def __repr__(self) -> str:
        return "<trace>" if self._trace is None else f"<trace of {self._trace.session}>"

    def _loaded(self) -> Any:
        with self._lock:
            if self._trace is None:
                from datetime import datetime, timezone

                trace, time = self._load()
                files = frozenset(trace.paths())
                dirs = {""}
                for path in files:
                    parent = posixpath.dirname(path)
                    while parent not in dirs:
                        dirs.add(parent)
                        parent = posixpath.dirname(parent)
                self._time = datetime.fromtimestamp(time or 0, timezone.utc).isoformat()
                self._files = files
                self._dirs = frozenset(dirs)
                self._trace = trace
            return self._trace

    @staticmethod
    def _key(path: str) -> str:
        """``path`` as the trace names it: relative to its root, which
        is also this filesystem's working directory."""
        return posixpath.normpath("/" + (path or "")).lstrip("/")

    def _bytes(self, key: str) -> bytes:
        trace = self._loaded()
        with self._lock:
            held = self._rendered.get(key)
        if held is None:
            if key in self._dirs:
                raise IsADirectoryError(f"Is a directory: '/{key}'")
            try:
                held = trace.read(key).encode("utf-8")
            except FileNotFoundError:
                raise FileNotFoundError(f"No such file: '/{key}'") from None
            with self._lock:
                held = self._rendered.setdefault(key, held)
        return held

    # -- reads ----------------------------------------------------------

    def read(self, path: str, offset: int = 0, size: int = -1) -> bytes:
        data = self._bytes(self._key(path))
        if offset < 0:
            raise ValueError(f"negative offset: {offset}")
        return data[offset:] if size < 0 else data[offset : offset + size]

    def read_many(self, paths: Iterable[str]) -> dict[str, bytes]:
        found: dict[str, bytes] = {}
        for path in paths:
            try:
                found[path] = self.read(path)
            except (FileNotFoundError, IsADirectoryError):
                continue
        return found

    def isdir(self, path: str) -> bool:
        self._loaded()
        return self._key(path) in self._dirs

    def isfile(self, path: str) -> bool:
        self._loaded()
        return self._key(path) in self._files

    def exists(self, path: str) -> bool:
        return self.isdir(path) or self.isfile(path)

    def lexists(self, path: str) -> bool:
        return self.exists(path)

    def islink(self, path: str) -> bool:
        return False

    def stat(self, path: str) -> Any:
        from monkeyfs import FileMetadata

        key = self._key(path)
        if self.isdir(key):
            return FileMetadata(0, self._time, self._time, is_dir=True)
        size = len(self._bytes(key))
        return FileMetadata(size, self._time, self._time)

    def getsize(self, path: str) -> int:
        return self.stat(path).size

    def list(self, path: str = ".", recursive: bool = False) -> list[str]:
        key = self._key(path)
        if not self.isdir(key):
            if self.isfile(key):
                raise NotADirectoryError(f"Not a directory: '/{key}'")
            raise FileNotFoundError(f"No such directory: '/{key}'")
        prefix = f"{key}/" if key else ""
        names = set()
        for entry in self._files | self._dirs:
            if not entry or not entry.startswith(prefix):
                continue
            rest = entry[len(prefix) :]
            names.add(rest if recursive else rest.split("/")[0])
        return sorted(names)

    def list_detailed(self, path: str = ".", recursive: bool = False) -> list[Any]:
        from monkeyfs import FileInfo

        # Each entry is named under the directory as it was asked for,
        # as every filesystem here names one.
        shown = "" if path in ("", ".") else path.rstrip("/") or "/"
        infos = []
        for name in self.list(path, recursive=recursive):
            full = f"{self._key(path)}/{name}".lstrip("/")
            meta = self.stat(full)
            infos.append(
                FileInfo(
                    name=posixpath.basename(name),
                    path=posixpath.join(shown, name),
                    size=meta.size,
                    created_at=meta.created_at,
                    modified_at=meta.modified_at,
                    is_dir=meta.is_dir,
                )
            )
        return infos

    def get_metadata_snapshot(self) -> dict[str, Any]:
        return {name: self.stat(name) for name in self.list("/", recursive=True)}

    # -- position -------------------------------------------------------

    def getcwd(self) -> str:
        return "/"

    def chdir(self, path: str) -> None:
        if not self.isdir(path):
            raise FileNotFoundError(f"No such directory: {path!r}")

    def resolve_path(self, path: str) -> str:
        return "/" + self._key(path)

    def realpath(self, path: str) -> str:
        return self.resolve_path(path)
