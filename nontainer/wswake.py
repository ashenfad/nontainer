"""The terminal verb that puts a note in the session's own inbox."""

from __future__ import annotations

import posixpath
import shlex
from typing import Any

from .errors import WorkspaceError
from .inbox import WAKE_LABEL, NoteImage
from .wsverb import FerrySpec, abspath, tag

_USAGE = "usage: ws-wake TEXT [--image PATH]"
_HELP = (
    f"{_USAGE}\n"
    "Put a note in this session's inbox. Use '-' to read text from stdin.\n"
    "Empty input leaves no note. --image attaches a workspace PNG.\n"
)

FERRY = FerrySpec(
    WAKE_LABEL,
    map_bare_paths=False,
    path_flags=("--image",),
    stderr_prefix=True,
    stdin=True,
)


def make_wswake_command(ws: Any) -> Any:
    """Bind the inbox and executing files to this workspace."""

    def wswake(ctx: Any) -> Any:
        from termish import CommandResult

        args = list(ctx.args)
        if args in (["-h"], ["--help"]):
            ctx.stdout.write(_HELP)
            return None
        words = args[1:] if args[:1] == ["--"] else args
        if len(words) != 1 and (len(words) != 3 or words[1] != "--image"):
            return CommandResult(exit_code=2, stderr=f"{_USAGE}\n")
        text = ctx.stdin.read() if words[0] == "-" else words[0]
        if not text.strip():
            return None
        images: tuple[NoteImage, ...] = ()
        try:
            if len(words) == 3:
                path = abspath(ctx.fs.getcwd(), words[2])
                png = ws.files.read(path)
                if not png.startswith(b"\x89PNG\r\n\x1a\n"):
                    return CommandResult(
                        exit_code=1, stderr=f"{words[2]} is not a PNG\n"
                    )
                images = (NoteImage(png, posixpath.basename(path)),)

            from .schedule_fires import buffer_wake

            if buffer_wake(ws, text, images):
                return None
            inbox = getattr(ws, "_schedule_inbox", None)
            if inbox is None:
                inbox = ws.inbox()
            command = getattr(ws, "_terminal_command", None) or shlex.join(
                [WAKE_LABEL, *args]
            )
            inbox.put(
                text,
                kind="mechanism",
                label=WAKE_LABEL,
                call=getattr(ws, "_call_id", None),
                images=images,
                command=command,
            )
        except (OSError, WorkspaceError) as exc:
            return CommandResult(exit_code=1, stderr=f"{exc}\n")
        return None

    return wswake


def register_wswake(ws: Any) -> None:
    """Register ``ws-wake`` when the executor can run or ferry it."""
    runtime = ws.runtime
    if (
        runtime.supports_commands or runtime.supports_ws_verbs
    ) and WAKE_LABEL not in runtime.commands:
        runtime.register_command(
            WAKE_LABEL, tag(make_wswake_command(ws), FERRY), rebind=register_wswake
        )
