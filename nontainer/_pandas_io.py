"""numpy's and pandas' file access, kept in the workspace.

Most of what numpy and pandas read and write goes through Python's
``open()``, which sandtrap routes to the workspace. ``loadtxt``,
``savetxt``, ``genfromtxt`` and ``fromregex`` call the ``open`` numpy saved
when it was imported, before there was anything to route it, so they missed
the workspace's files and wrote the host's. They now look it up at each call.

Two inputs would run outside the sandbox, and which one a call takes depends
on an argument, so an exclude can't tell them apart:

- ``numpy.load(..., allow_pickle=True)``. Unpickling calls whatever the
  file names, in the library's own frame, where nothing gates it.
- a database URL given to ``read_sql`` or ``to_sql``. SQLAlchemy opens it
  with a driver, and for SQLite that is a file on the host's disk.

They are refused where sandboxed code is what called, by the rule
:mod:`nontainer._arrow_io` follows: ``monkeyfs.current_fs`` holds a
filesystem then. Host code keeps both. The ``dataframes`` preset imports
this module in the host and, by granting it, in every worker. What is
refused whatever its arguments is in the preset's exclude lists.
"""

from __future__ import annotations

import builtins
import functools
import pickle
import sys
from types import ModuleType
from typing import Any

import monkeyfs

from . import (
    _lxml_io,  # noqa: F401 - what pandas opens through lxml
    _pandas_names,  # noqa: F401 - what a name in a string may reach
)

__all__: list[str] = []

_NO_PICKLE = (
    "loading a pickle is not available in the workspace: it runs whatever "
    "code the file names. Save arrays without object dtype, or a table as "
    "parquet."
)

_NO_URL = (
    "a database URL is not available in the workspace: its driver opens "
    "files outside it. Use the database object the host provides."
)


class _Pickle(ModuleType):
    """The ``pickle`` module as numpy sees it: everything but loading. A
    module itself, so that sandtrap refuses it to sandboxed code."""

    def __getattr__(self, name: str) -> Any:
        if (
            name in ("load", "loads", "Unpickler")
            and monkeyfs.current_fs.get() is not None
        ):
            raise PermissionError(_NO_PICKLE)
        return getattr(pickle, name)


def _open(*args: Any, **kwargs: Any) -> Any:
    """Whatever ``open`` is now, not when numpy was imported."""
    return builtins.open(*args, **kwargs)


def _refuse_urls(real: Any) -> Any:
    @functools.wraps(real)
    def pandasSQL_builder(con: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(con, str) and monkeyfs.current_fs.get() is not None:
            raise PermissionError(_NO_URL)
        return real(con, *args, **kwargs)

    pandasSQL_builder._nontainer = True  # type: ignore[attr-defined]
    return pandasSQL_builder


def _install() -> None:
    try:
        import numpy  # noqa: F401
        import pandas.io.sql as sql
    except ImportError:  # pragma: no cover - the preset imports both first
        return
    # private to numpy: a version without it leaves the test suite to say so
    datasource = sys.modules.get("numpy.lib._datasource")
    openers = getattr(datasource, "_file_openers", None)
    if None in getattr(openers, "_file_openers", {}):
        openers._file_openers[None] = _open
    shim = _Pickle("pickle")
    for name, module in sys.modules.copy().items():
        # the modules that load: private, and renamed between numpy versions
        if name.startswith("numpy.lib.") and (
            getattr(module, "__dict__", {}).get("pickle") is pickle
        ):
            module.pickle = shim  # type: ignore[attr-defined]
    if not getattr(sql.pandasSQL_builder, "_nontainer", False):
        sql.pandasSQL_builder = _refuse_urls(sql.pandasSQL_builder)


_install()
