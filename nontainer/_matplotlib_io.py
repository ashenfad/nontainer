"""matplotlib's use of other programs, refused in the sandbox.

matplotlib starts ``ffmpeg`` and ImageMagick to write a movie, and TeX to
set text. A program it starts has the host's files, not the workspace's,
so a movie would land on the host's disk, or the call would hang waiting
for it. ``PillowWriter`` writes a GIF in Python and stays in the workspace.

While sandboxed code is running (``monkeyfs.current_fs`` holds a
filesystem, as in :mod:`nontainer._arrow_io`), the ``subprocess`` that
matplotlib's modules see refuses to start anything. Host code keeps the
real one. The ``plotting`` preset imports this module in the host and, by
granting it, in every worker.
"""

from __future__ import annotations

import contextlib
import importlib
import subprocess
import sys
from types import ModuleType
from typing import Any

import monkeyfs

__all__: list[str] = []

_STARTS = frozenset(
    {"Popen", "run", "call", "check_call", "check_output", "getoutput"}
    | {"getstatusoutput"}
)

_NO_PROGRAMS = (
    "matplotlib can't start another program in the workspace (ffmpeg, "
    "ImageMagick or TeX). Save an animation as a .gif with writer='pillow', "
    "and leave text.usetex off."
)


class _Subprocess(ModuleType):
    """The ``subprocess`` module as matplotlib sees it. A module itself, so
    that sandtrap refuses it to sandboxed code as it does the real one."""

    def __getattr__(self, name: str) -> Any:
        if name in _STARTS and monkeyfs.current_fs.get() is not None:
            raise PermissionError(_NO_PROGRAMS)
        return getattr(subprocess, name)


#: Imported on first use otherwise, which would be after the patch.
_LATE = (
    "matplotlib.animation",
    "matplotlib.backends.backend_pgf",
    "matplotlib.backends.backend_ps",
    "matplotlib.dviread",
    "matplotlib.texmanager",
)


def _install() -> None:
    try:
        import matplotlib  # noqa: F401
    except ImportError:  # pragma: no cover - the preset imports it first
        return
    for name in _LATE:
        with contextlib.suppress(ImportError):
            importlib.import_module(name)
    shim = _Subprocess("subprocess")
    for name, module in sys.modules.copy().items():
        if (name == "matplotlib" or name.startswith("matplotlib.")) and (
            getattr(module, "__dict__", {}).get("subprocess") is subprocess
        ):
            module.subprocess = shim  # type: ignore[attr-defined]


_install()
