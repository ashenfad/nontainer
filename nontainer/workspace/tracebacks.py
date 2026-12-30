"""Rendering an error for the agent: the traceback, without the plumbing."""

from __future__ import annotations

import re
import traceback
from pathlib import Path

_HOST_PREFIX_RE = re.compile(r'(File ")/[^"]*/(?:site-packages|python\d+\.\d+)/')
_FRAME_RE = re.compile(r'\s+File "([^"]*)"')
_UNIT_FRAME_RE = re.compile(r'^([ |]+File ")<sandtrap:\d+>(?=")', re.MULTILINE)
_UNPARSED_FRAME_RE = re.compile(r'^([ |]+File ")<unknown>(?=")', re.MULTILINE)


def _render_error(exc: BaseException) -> str:
    """The full traceback, not just the message — line numbers are what
    an agent's repair loop aims at.

    Under process isolation the traceback object doesn't survive the
    pickle home, so sandtrap's worker renders it in situ and attaches
    the text (``_st_traceback_text``, sandtrap >= 0.2.10); prefer that,
    fall back to formatting whatever frames we hold (in-process runs,
    older sandtraps, host-made errors like StTimeout)."""
    text = getattr(exc, "_st_traceback_text", None)
    if not isinstance(text, str) or not text:
        text = "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__)
        ).rstrip()
    return _trim_rendered_traceback(text)


def _name_script(text: str, argv0: str) -> str:
    """``text``, a rendered traceback, naming the script it came from.

    sandtrap compiles every execution under a name of its own
    (``<sandtrap:4>``), which says nothing to whoever ran
    ``python stats.py``. The script is named as it was on the command
    line, and code that has no file as Python names it: ``<string>`` for
    ``-c``, ``<stdin>`` for a piped program.

    Code that doesn't parse has no frames yet, and its error names
    ``<unknown>``. Below a frame of the script that is a module the script
    imported, so it is left alone there."""
    name = {"-c": "<string>", "-": "<stdin>", "": "<stdin>"}.get(argv0, argv0)
    frame = _UNPARSED_FRAME_RE
    if _UNIT_FRAME_RE.search(text):
        frame = _UNIT_FRAME_RE
    return frame.sub(lambda m: m.group(1) + name, text)


def _machinery_dirs() -> tuple[str, ...]:
    """Package dirs whose frames are sandbox plumbing, not signal."""
    import monkeyfs
    import sandtrap

    return tuple(
        str(Path(m.__file__).parent) for m in (sandtrap, monkeyfs) if m.__file__
    )


_PLUMBING_FILES = ("nontainer/remote.py", "<contract:nontainer.remote>")
"""Files whose frames are plumbing wherever they run: a stubbed host
object's call raises its refusal from ``nontainer.remote``, imported or
rebuilt from source in a guest, and what the agent needs is its own line
and the error."""


def _trim_rendered_traceback(text: str) -> str:
    """De-noise a rendered traceback for agent-visible surfaces.

    Sandtrap/monkeyfs machinery frames go entirely — a gate raising
    through ``__st_import__`` is OUR plumbing, not the agent's bug
    (``strip_internal_frames`` can only strip LEADING frames; text is
    where trailing ones can go). Host install prefixes carry zero
    signal and leak paths, so surviving library frames read
    ``pandas/core/generic.py``, not the absolute venv path. And
    pathological depth gets middle-elided — the entry frames and the
    raise site are the ends worth keeping."""
    machinery = _machinery_dirs()
    lines: list[str] = []
    dropping = False
    for line in text.splitlines():
        m = _FRAME_RE.match(line)
        if m:
            dropping = m.group(1).startswith(machinery) or m.group(1).endswith(
                _PLUMBING_FILES
            )
        elif not line.startswith(("    ", "\t")):
            dropping = False  # left column: header / exception line
        if dropping:
            continue
        lines.append(_HOST_PREFIX_RE.sub(r"\1", line))
    if len(lines) > 60:
        elided = len(lines) - 48
        lines = lines[:8] + [f"[... {elided} traceback lines elided ...]"] + lines[-40:]
    return "\n".join(lines)
