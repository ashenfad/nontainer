"""Passive file watches. A declaration travels with files, receipts with the chat."""

from __future__ import annotations

import json
import logging
import posixpath
import secrets
import shlex
import time
import tomllib
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from difflib import SequenceMatcher, unified_diff
from typing import TYPE_CHECKING, Any

from termish import CommandResult

from .commons import _CommonsFS, _read
from .commons_metadata import CONTRIBUTION_NAME
from .errors import WorkspaceError
from .inbox import Note
from .planes import CONVERSATION_PREFIX
from .protocol import validate_session_id
from .wsverb import abspath

if TYPE_CHECKING:
    from .workspace import Workspace

_LOG = logging.getLogger(__name__)
_CONFIG = "ws-watch.toml"
_KEY = CONVERSATION_PREFIX + "watches"
_LIMIT = 8
_MAX_BYTES = 64 * 1024
_MAX_CHARS = 2048
_MODES = ("diff", "additions", "snapshot")
_HELP = """ws-watch add [--mode diff|additions|snapshot] PATH
ws-watch ls | ws-watch read PATH | ws-watch rm PATH
Watch a small UTF-8 workspace file or /commons/NAME/file. The next turn
gets a preview. Later changes show a diff (default), new and replacement
lines (additions), or current contents (snapshot). Never wakes you.
ls shows stable paths you can pass to rm, even if a Commons name moved."""


def _validate(path: str) -> None:
    if not isinstance(path, str) or len(path) > 512 or not path.isprintable():
        raise ValueError("Expected a file path of at most 512 printable characters")
    if ":" in path:
        session, _, rest = path.partition(":")
        validate_session_id(session)
        shared, _, rest = rest.partition("/")
        name, _, path = rest.partition("/")
        if (
            shared != "shared"
            or not CONTRIBUTION_NAME.fullmatch(name)
            or path == ".source.json"
        ):
            raise ValueError("Expected SESSION:shared/NAME/file")
    if any(part in ("", ".", "..") for part in path.split("/")):
        raise ValueError(
            "Expected a workspace-relative path or SESSION:shared/NAME/file"
        )


def _local(ws: Workspace, path: str) -> str:
    absolute = posixpath.join(ws.root, path)
    if any(
        absolute == p or absolute.startswith(p.rstrip("/") + "/")
        for p in ws.mount_points
    ):
        raise ValueError(
            "Only workspace files and Commons contributions can be watched"
        )
    return absolute


@dataclass(frozen=True)
class _Watch:
    token: str
    mode: str = "diff"


def _config(ws: Workspace) -> dict[str, _Watch]:
    fs = ws._view_fs or ws.provider.fs
    try:
        raw = fs.read(_local(ws, _CONFIG))
    except FileNotFoundError:
        return {}
    if len(raw) > _MAX_BYTES:
        raise ValueError("ws-watch.toml is too large")
    doc = tomllib.loads(raw.decode())
    paths = doc.get("paths")
    ids = doc.get("ids", {})
    modes = doc.get("modes", {})
    if (
        doc.keys() - {"paths", "ids", "modes"}
        or not isinstance(paths, list)
        or len(paths) > _LIMIT
        or not isinstance(ids, dict)
    ):
        raise ValueError(f"Expected paths = [...] with up to {_LIMIT} files")
    for path in paths:
        _validate(path)
    if len(set(paths)) != len(paths) or any(
        k not in paths or not isinstance(v, str) or len(v) > 32 for k, v in ids.items()
    ):
        raise ValueError("Duplicate path or invalid subscription ID")
    if not isinstance(modes, dict) or any(
        k not in paths or v not in _MODES for k, v in modes.items()
    ):
        raise ValueError("Expected a known path and mode diff, additions or snapshot")
    return {path: _Watch(ids.get(path, ""), modes.get(path, "diff")) for path in paths}


def _text(fs: Any, path: str) -> str:
    if fs.stat(path).size > _MAX_BYTES:
        raise ValueError("Expected a file up to 64 KiB")
    raw = fs.read(path)
    if len(raw) > _MAX_BYTES or b"\0" in raw:
        raise ValueError("Expected a small UTF-8 text file")
    return raw.decode()


def _quote_path(path: str) -> str:
    quoted = shlex.quote(path)
    if len(quoted) <= 1200:
        return quoted
    # Single quotes can expand fivefold under shlex.quote. Bound the
    # command to leave room for the preview even on quote-heavy paths.
    return '"' + "".join("\\" + c if c in '\\"$`' else c for c in path) + '"'


def _render(
    before: str | None,
    now: str,
    mode: str = "diff",
    *,
    command: Callable[[], str] | None = None,
) -> str:
    if before is None:
        text = "Initial contents\n" + now
    elif mode == "snapshot":
        text = "Current contents\n" + now
    elif mode == "additions":
        old = before.splitlines(keepends=True)
        new = now.splitlines(keepends=True)
        added = []
        removed = False
        for tag, _, _, start, end in SequenceMatcher(None, old, new).get_opcodes():
            if tag != "equal":
                added.extend(new[start:end])
                removed |= tag in ("replace", "delete")
        text = "New and updated lines"
        if removed:
            text += " (previous lines removed)"
        text += "\n" + "".join(added)
        if not added:
            text = "Lines removed. No new lines."
    else:
        # Keep the end-of-file newline significant, even on single-line notes.
        def lines(value: str) -> list[str]:
            return [
                s if s.endswith("\n") else s + "\n\\ No newline at end of file\n"
                for s in value.splitlines(keepends=True)
            ]

        text = "".join(
            unified_diff(lines(before), lines(now), "previous", "current", n=2)
        )
    if len(text) <= _MAX_CHARS:
        return text
    action = command() if command else "read the file for more"
    suffix = f"\n[truncated, run: {action}]" if command else f"\n[truncated, {action}]"
    return text[: _MAX_CHARS - len(suffix)] + suffix


@dataclass
class WatchUpdate:
    notes: list[Note] = field(default_factory=list)
    baseline: dict[str, tuple[str, str]] | None = None

    @contextmanager
    def stage(self, ws: Workspace):
        """Advance only in the turn commit. A failed commit must not leave a receipt staged."""
        if self.baseline is None:
            yield
            return
        kv = ws.provider.kv
        old = kv.get(_KEY)
        try:
            if self.baseline:
                kv[_KEY] = self.baseline
            elif old is not None:
                del kv[_KEY]
            yield
        except BaseException:
            if old is None:
                kv.pop(_KEY, None)
            else:
                kv[_KEY] = old
            raise


class Watches:
    def __init__(self, ws: Workspace):
        self.ws = ws
        self.presented: ContextVar[WatchUpdate | None] = ContextVar(
            "presented", default=None
        )
        mount = ws._settings.mounts.get("/commons")
        self.view = (
            mount.fs.view if mount and isinstance(mount.fs, _CommonsFS) else None
        )
        self._last: tuple[set[str], dict[str, str | None], dict[str, str]] | None = None

    def _path(self, cwd: str, arg: str) -> str:
        path = arg
        if ":" not in arg:
            absolute = abspath(cwd, arg)
            if absolute.startswith("/commons/"):
                alias, _, leaf = absolute[len("/commons/") :].partition("/")
                row = self.view._contributions.get(alias) if self.view else None
                if row is None:
                    raise ValueError(
                        "Unknown contribution. Use ws-watch ls for stable paths"
                    )
                path = f"{row.source}/{leaf}"
            else:
                path = posixpath.relpath(absolute, self.ws.root)
        _validate(path)
        return path

    def _read_command(self, path: str, text: str) -> str:
        if ":" not in path:
            return "cat " + _quote_path(_local(self.ws, path))
        # A watch follows an owner across alias moves. A mount, however,
        # can still be pinned to an earlier snapshot in a long-lived session.
        owner, name, leaf = path.split("/", 2)
        if self.view and not self.view._closed:
            try:
                for alias, row in self.view._contributions.items():
                    if row.source == f"{owner}/{name}":
                        if (
                            leaf in row.files
                            and _text(row.files.fs, f"{row.files.folder}/{leaf}")
                            == text
                        ):
                            return "cat " + _quote_path(f"/commons/{alias}/{leaf}")
                        break
            except (OSError, ValueError, WorkspaceError):
                # Never lose a valid update to a stale/unreadable mount.
                pass
        return "ws-watch read " + _quote_path(path)

    def command(self, ctx: Any) -> CommandResult | None:
        args = list(ctx.args)
        if args in ([], ["help"], ["--help"]):
            ctx.stdout.write(_HELP + "\n")
            return None
        try:
            paths = _config(self.ws)
            if args == ["ls"]:
                for path, watch in paths.items():
                    suffix = "" if watch.mode == "diff" else f"\t{watch.mode}"
                    ctx.stdout.write(path + suffix + "\n")
                return None
            mode = None
            if len(args) == 4 and args[:2] == ["add", "--mode"]:
                mode = args[2]
                if mode not in _MODES:
                    return CommandResult(exit_code=2, stderr=_HELP)
                args = ["add", args[3]]
            if len(args) != 2 or args[0] not in ("add", "rm", "read"):
                return CommandResult(exit_code=2, stderr=_HELP)
            path = self._path(ctx.fs.getcwd(), args[1])
            if args[0] == "read":
                if path not in paths:
                    raise ValueError("Not watched. See ws-watch ls for stable paths")
                if ":" in path:
                    text = self._shared({path}).get(path)
                    if text is None:
                        raise ValueError("Watched file unavailable")
                else:
                    text = _text(
                        self.ws._view_fs or self.ws.provider.fs, _local(self.ws, path)
                    )
                ctx.stdout.write(text)
                return None
            if args[0] == "add":
                if path in paths and mode in (None, paths[path].mode):
                    ctx.stdout.write(f"Already watching {path}\n")
                    return None
                if path not in paths and len(paths) >= _LIMIT:
                    raise ValueError(f"Watch up to {_LIMIT} files")
                if ":" in path:
                    if path not in self._shared({path}):
                        raise ValueError("No visible small UTF-8 file at that source")
                else:
                    _text(
                        self.ws._view_fs or self.ws.provider.fs, _local(self.ws, path)
                    )
                # A remove and re-add between openings starts a new subscription.
                token = paths[path].token if path in paths else secrets.token_hex(6)
                paths[path] = _Watch(token, mode or "diff")
            elif paths.pop(path, None) is None:
                raise ValueError("Not watched. See ws-watch ls for stable paths")
            file = _local(self.ws, _CONFIG)
            if paths:
                quote = lambda obj: json.dumps(obj, ensure_ascii=False)
                data = f"paths = {quote(list(paths))}\n"
                if any(v.token for v in paths.values()):
                    data += "\n[ids]\n" + "".join(
                        f"{quote(k)} = {quote(v.token)}\n"
                        for k, v in paths.items()
                        if v.token
                    )
                if any(v.mode != "diff" for v in paths.values()):
                    data += "\n[modes]\n" + "".join(
                        f"{quote(k)} = {quote(v.mode)}\n"
                        for k, v in paths.items()
                        if v.mode != "diff"
                    )
                self.ws.files.write(file, data)
            else:
                self.ws.files.remove(file)
            ctx.stdout.write(
                f"{'Watching' if args[0] == 'add' else 'Removed'} {path}\n"
            )
        except (OSError, ValueError, WorkspaceError, RecursionError) as exc:
            return CommandResult(exit_code=1, stderr=f"{_CONFIG}: {exc}")
        return None

    def _shared(self, paths: set[str]) -> dict[str, str]:
        # Recheck visibility even on a cache hit. Only open the watched owners,
        # and only read the opt-in file and watched leaves of each contribution.
        view = self.view
        if (
            not paths
            or view is None
            or view._closed
            or view._store is not self.ws.store
        ):
            return {}
        targets = {p: p.split("/", 2) for p in paths}
        owners = {p.partition(":")[0] for p in paths} & view._eligible("contributions")
        owners.discard(view._viewer)
        with view._store._repo() as repo:
            if repo is None:
                return {}
            heads = {sid: repo.branches.get(sid) for sid in owners}
        if self._last and self._last[:2] == (paths, heads):
            return self._last[2]
        sources = {f"{prefix}/{name}" for prefix, name, _ in targets.values()}
        found = {}
        with ExitStack() as holds:
            entries = _read(
                view._store, owners, view._root, view._viewer, holds, sources, heads
            )
            for row in entries:
                for path, (_, _, leaf) in targets.items():
                    if path != f"{row.source}/{leaf}" or leaf not in row.files:
                        continue
                    try:
                        found[path] = _text(row.files.fs, f"{row.files.folder}/{leaf}")
                    except (OSError, ValueError):
                        continue
        self._last = paths, heads, found
        return found

    def opening(self) -> WatchUpdate:
        ws = self.ws
        try:
            paths = _config(ws)
        except (OSError, ValueError, WorkspaceError, RecursionError):
            # A broken declaration does not suppress unrelated opening events.
            # The command reports the parse error without overwriting the file.
            return WatchUpdate()
        try:
            old = ws.provider.kv.get(_KEY, {})
            if not paths and not old:
                return WatchUpdate()
            current = self._shared({p for p in paths if ":" in p})
            notes = []
            baseline = {}
            for path, watch in paths.items():
                token = watch.token
                previous, before = old.get(path, (None, None))
                if previous != token:
                    before = None
                try:
                    text = (
                        current[path]
                        if ":" in path
                        else _text(ws._view_fs or ws.provider.fs, _local(ws, path))
                    )
                except (KeyError, OSError, ValueError):
                    # A withdrawn file gets one notice. Do not quote its old
                    # contents, including in a diff if it becomes visible again.
                    if before is None:
                        continue
                    body = "Watched file unavailable."
                else:
                    baseline[path] = (token, text)
                    if before == text:
                        continue
                    body = _render(
                        before,
                        text,
                        watch.mode,
                        command=lambda p=path, t=text: self._read_command(p, t),
                    )
                notes.append(
                    Note(
                        id="watch-" + secrets.token_hex(8),
                        kind="event",
                        label=f"ws-watch {path}",
                        created=time.time(),
                        hold=True,
                        passive=True,
                        text=body,
                    )
                )
            return WatchUpdate(notes, baseline if baseline != old else None)
        except Exception:
            _LOG.warning("Could not check ws-watch.toml", exc_info=True)
            return WatchUpdate()


def register_wswatch(ws: Workspace) -> None:
    """Enable local file watches. Commons.register also installs this verb."""
    if (
        ws.frozen
        or not ws.runtime.supports_commands
        or "ws-watch" in ws.runtime.commands
    ):
        return
    ws._watches = Watches(ws)
    ws.runtime.register_command(
        "ws-watch", ws._watches.command, rebind=register_wswatch
    )


@contextmanager
def watch_opening(ws: Workspace) -> Iterator[list[Note]]:
    """For hosts composing a prompt *before* their driver starts a turn.

    Include the returned notes in the prompt. Run the driver and any resumes
    inside this context. Turn.opening won't present them a second time, and
    only a completed turn will record the baseline. Decide to start first.
    """
    watches = getattr(ws, "_watches", None)
    if watches is None:
        yield []
        return
    update = watches.opening()
    token = watches.presented.set(update)
    try:
        yield update.notes
    finally:
        watches.presented.reset(token)
