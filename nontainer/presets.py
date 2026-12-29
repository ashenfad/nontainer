"""Curated module-grant presets for :class:`~nontainer.PythonConfig`.

Each preset returns a list of :class:`~nontainer.ModuleGrant` that
splices into ``PythonConfig.modules`` (nested sequences flatten)::

    from nontainer.presets import dataframes, plotting

    PythonConfig(modules=[dataframes(), plotting()])

The exclude lists are ported from agex's registration helpers — the
accumulated knowledge of what trips up sandboxed LLM-written code
(global random state, VFS-bypassing pathlib methods, backend switching)
lives here so embedders don't rediscover it.

The safe-stdlib set (:data:`STDLIB`) is granted by default via
``PythonConfig(stdlib=True)``; presets carry only the optional heavy
libraries. Presets run at config-construction time — host level,
before any sandboxed code — which is exactly when environment side
effects (matplotlib's Agg backend, font-cache warm-up) must happen.
"""

from __future__ import annotations
import __future__ as future

import base64
import binascii
import bisect
import calendar
import collections
import csv
import dataclasses
import datetime
import decimal
import difflib
import fnmatch
import fractions
import functools
import glob
import gzip
import hashlib
import heapq
import io
import itertools
import json
import math
import os
import pathlib
import pprint
import random
import re
import shlex
import statistics
import string
import struct
import tarfile
import textwrap
import time
import traceback
import types
import typing
import unittest
import unittest.mock
import urllib
import urllib.parse
import uuid
import warnings
import zipfile
import zoneinfo

from sandtrap.fs import tempfile as _vfs_tempfile

from . import _data_copy, _script_argparse
from .workspace import ModuleGrant

__all__ = ["STDLIB", "dataframes", "plotting"]


# -- the always-on set (PythonConfig.stdlib) ---------------------------------

# random minus process-global state: agents in a shared interpreter
# must not reseed or capture the host's RNG.
_RANDOM_EXCLUDE = ("_*", "*._*", "seed", "getstate", "setstate", "SystemRandom")

# Callback combinators that don't introduce a new capability: their
# callables and arguments must already be reachable by agent code.
_FUNCTOOLS_INCLUDE = ("partial", "reduce", "lru_cache", "cache")

# String-only shell rendering. `split` stays out: on Python 3.11,
# split(None) reads sys.stdin, which is too surprising for a default
# grant (and the project still supports 3.11).
_SHLEX_INCLUDE = ("quote", "join")

# The annotation vocabulary and nothing else. get_type_hints and
# ForwardRef stay out: both eval a string annotation on the host, in
# typing's own globals and with real builtins, which turns a string an
# agent wrote into code the sandbox never sees. An annotation that is
# never evaluated is inert, which is what makes the rest safe.
_TYPING_INCLUDE = (
    "Any",
    "Optional",
    "Union",
    "List",
    "Dict",
    "Tuple",
    "Set",
    "FrozenSet",
    "Callable",
    "Iterable",
    "Iterator",
    "Sequence",
    "Mapping",
    "MutableMapping",
    "Literal",
    "TypeVar",
    "Generic",
    "Protocol",
    "TypedDict",
    "NamedTuple",
    "cast",
    "overload",
    "TYPE_CHECKING",
    "Final",
    "ClassVar",
    "Type",
)

# The record decorator, the functions that read one, and the two
# markers its field syntax needs. make_dataclass stays out: it takes
# field names as strings and interpolates them into source it execs
# host-side, so its safety is CPython's identifier check rather than
# anything this grant can state. The decorator reads names from a
# class body instead, where they are identifiers by construction.
_DATACLASSES_INCLUDE = (
    "dataclass",
    "field",
    "fields",
    "asdict",
    "astuple",
    "replace",
    "is_dataclass",
    "FrozenInstanceError",
    "MISSING",
    "KW_ONLY",
    "InitVar",
)

# The two data-shaped types in a module that is otherwise the
# interpreter's own machinery. SimpleNamespace is the record an agent
# reaches for and MappingProxyType is a read-only view of a dict;
# FunctionType, CodeType and ModuleType are how sandboxed code would
# rebuild the objects the sandbox refuses to hand it.
_TYPES_INCLUDE = ("SimpleNamespace", "MappingProxyType")

# Representation-to-string helpers only. Agents can print the result;
# no need to grant the stream-writing classes/functions by default.
_PPRINT_INCLUDE = ("pformat", "saferepr", "isrecursive", "isreadable")

STDLIB: tuple[ModuleGrant, ...] = (
    # math & numbers
    ModuleGrant(math),
    ModuleGrant(statistics),
    ModuleGrant(decimal),
    ModuleGrant(fractions),
    ModuleGrant(random, exclude=_RANDOM_EXCLUDE),
    # containers & iteration
    ModuleGrant(collections),
    ModuleGrant(_data_copy, name="copy", include=("copy", "deepcopy"), exclude=("_*",)),
    ModuleGrant(itertools),
    ModuleGrant(heapq),
    ModuleGrant(bisect),
    ModuleGrant(functools, include=_FUNCTOOLS_INCLUDE),
    ModuleGrant(types, include=_TYPES_INCLUDE),
    ModuleGrant(dataclasses, include=_DATACLASSES_INCLUDE),
    # dates & time
    ModuleGrant(time),
    ModuleGrant(calendar),
    ModuleGrant(datetime),
    ModuleGrant(zoneinfo),
    # text
    ModuleGrant(re),
    ModuleGrant(string),
    ModuleGrant(textwrap),
    ModuleGrant(difflib),
    ModuleGrant(shlex, include=_SHLEX_INCLUDE),
    # data formats
    ModuleGrant(json),
    ModuleGrant(csv),
    ModuleGrant(struct),
    # url/query-string wrangling: pure string functions only — the
    # network-touching side of urllib (request/error) stays out. The
    # bare package rides along so `import urllib.parse` resolves, but
    # exposes nothing beyond parse.
    ModuleGrant(urllib, include=("parse",)),
    ModuleGrant(
        urllib.parse,
        name="urllib.parse",
        include=(
            "quote",
            "quote_plus",
            "unquote",
            "unquote_plus",
            "urlencode",
            "parse_qs",
            "parse_qsl",
            "urlparse",
            "urlunparse",
            "urlsplit",
            "urlunsplit",
            "urljoin",
        ),
    ),
    ModuleGrant(base64),
    ModuleGrant(binascii),
    ModuleGrant(uuid),
    ModuleGrant(hashlib),
    # __future__: a compiler directive that is also a real import at
    # run time, so the sandbox has to allow it or `from __future__
    # import annotations` — which model-written modules carry by habit
    # — fails at the first line. The module holds feature flags and
    # nothing else.
    ModuleGrant(future, name="__future__"),
    # testing: the workspace module a handler imports is the unit worth
    # testing, and patching its collaborators is how that test is
    # written. The bare package rides along so `import unittest.mock`
    # resolves, but exposes nothing beyond mock — the runners, the
    # TestCase assertions and the rest are a different tool.
    ModuleGrant(unittest, include=("mock",)),
    # The default exclude stands: `patch`/`MagicMock`/`sentinel` are
    # the API, `_patch` and its neighbours are the implementation.
    ModuleGrant(unittest.mock, name="unittest.mock", recursive=True),
    # debugging: safe formatters only
    ModuleGrant(pprint, include=_PPRINT_INCLUDE),
    ModuleGrant(traceback, include=("format_exc", "format_exception", "print_exc")),
    # warnings: libraries emit them constantly and agents reach for
    # filterwarnings to quiet pandas/sklearn deprecation noise
    ModuleGrant(
        warnings,
        include=("warn", "filterwarnings", "simplefilter", "catch_warnings"),
    ),
    ModuleGrant(typing, include=_TYPING_INCLUDE),
    # file IO — routed through the workspace VFS by the sandbox
    ModuleGrant(io, include=("BytesIO", "StringIO", "TextIOWrapper")),
    ModuleGrant(
        os,
        include=(
            "listdir",
            "walk",
            "remove",
            "unlink",
            "mkdir",
            "makedirs",
            "rename",
            "stat",
            "getcwd",
            "chdir",
        ),
    ),
    ModuleGrant(
        os.path,
        name="os.path",
        # VFS-routed queries (monkeyfs patches exists/isfile/.../getsize/
        # abspath) plus pure string math (join/split/normpath/relpath).
        # getmtime/getatime/getctime stay OUT: monkeyfs doesn't patch
        # them, so they'd hit the host fs — os.stat(p).st_mtime is the
        # granted, VFS-routed route to timestamps.
        include=(
            "exists",
            "isfile",
            "isdir",
            "islink",
            "lexists",
            "samefile",
            "realpath",
            "abspath",
            "getsize",
            "join",
            "basename",
            "dirname",
            "splitext",
            "split",
            "normpath",
            "relpath",
        ),
    ),
    # pathlib is fully VFS-routed (monkeyfs patches it), so no method
    # excludes — agex excluded Path.read_*/write_* because ITS
    # interception layer didn't cover pathlib; ours does.
    ModuleGrant(pathlib),
    ModuleGrant(glob),
    ModuleGrant(fnmatch),
    # archives — all open() under the hood, so VFS-routed
    ModuleGrant(gzip),
    ModuleGrant(zipfile),
    ModuleGrant(tarfile),
    ModuleGrant(
        _script_argparse,
        name="argparse",
        include=("ArgumentParser",),
        exclude=("_*",),
    ),
    ModuleGrant(
        _vfs_tempfile,
        name="tempfile",
        include=(
            "TemporaryDirectory",
            "NamedTemporaryFile",
            "mkdtemp",
            "gettempdir",
        ),
    ),
)


# -- optional heavy libraries -------------------------------------------------

# sandtrap >= 0.2.2: excludes on a recursive grant propagate to
# submodules (and their classes' instances), and dotted patterns match
# owner-qualified names — so one grant per library suffices.
_NUMPY_EXCLUDE = (
    "_*",
    "*._*",
    # memory-mapped host files
    "memmap",
    "DataSource*",
    # process-global RNG state (numpy.random.seed and friends;
    # also blocks RandomState().seed — an agent-created Generator
    # via default_rng() is unaffected and the better idiom anyway)
    "seed",
    "set_state",
    "get_state",
    # each runs source, a compiler or a shared library outside the sandbox
    "runstring",
    "rundocs",
    "measure",
    "test",
    "ctypeslib",
    "numpy.ctypeslib*",
    "f2py",
    "numpy.f2py*",
)

_PANDAS_EXCLUDE = (
    "_*",
    "*._*",
    "eval",  # pd.eval / DataFrame.eval: string-expression evaluation
    # unpickling runs whatever code the file names (numpy.load's
    # allow_pickle is refused in _pandas_io)
    "read_pickle",
    "to_pickle",
    "pandas.io.pickle*",
    "pandas.compat.pickle_compat*",
    # HDF5 and SPSS files are opened by a C library, on the host's disk
    "read_hdf",
    "to_hdf",
    "HDFStore",
    "pandas.io.pytables*",
    "read_spss",
    # the clipboard of whoever runs the host
    "read_clipboard",
    "to_clipboard",
    "pandas.io.clipboard*",
    "test",
    "pandas.core*",
    "pandas.plotting*",
    "pandas.testing*",
    "pandas.util*",
)


_PYARROW_EXCLUDE = (
    "_*",
    "*._*",
    # _arrow_io checks pyarrow.fs.FileSystem.from_uri, a stand-in. This is the
    # original, which every other filesystem class and object still inherits
    "FileSystem.from_uri",
    # clients and servers that open their own connections, in C++. A host that
    # wants one grants pyarrow.flight itself
    "pyarrow.flight*",
    # runs a plan that names files by URI, opened on the host's disk
    "pyarrow.substrait*",
    # its ffi object calls any C function
    "pyarrow.cffi*",
)


def dataframes() -> list[ModuleGrant]:
    """numpy + pandas, recursively, with the agex exclude lists.

    Raises ImportError if either library is missing — presets fail
    loudly at config time, not on the agent's first import.
    """
    # Arrow's default mimalloc pool keeps per-thread heaps that are NOT
    # fork-safe: a worker forked from a threaded host segfaults in
    # mi_thread_init on its first arrow allocation (observed on macOS:
    # SIGSEGV in libarrow, "multi-threaded process forked"). The system
    # allocator has no such state. pyarrow reads this env var at IMPORT
    # — and `import pandas` (3.x) imports pyarrow — so this must run
    # before the first pandas import anywhere in the process; setdefault
    # here is best-effort for embedders that imported pandas earlier
    # (they should set the env themselves, before that import).
    os.environ.setdefault("ARROW_DEFAULT_MEMORY_POOL", "system")
    import numpy
    import pandas

    # refuses pickles and database URLs, in the host now and in a worker when
    # it re-imports the grants, as _arrow_io does below
    from . import _pandas_io

    grants = [
        ModuleGrant(numpy, recursive=True, exclude=_NUMPY_EXCLUDE),
        ModuleGrant(pandas, recursive=True, exclude=_PANDAS_EXCLUDE),
        ModuleGrant(_pandas_io, include=(), exclude="*"),
    ]
    # pandas 3 backs its default string dtype with pyarrow; when it's
    # installed, grant it so agent-level `import pyarrow` works too
    # (pandas' own internal use never needed the grant — registered
    # library code runs natively).
    try:
        import pyarrow
    except ImportError:
        return grants
    grants.append(ModuleGrant(pyarrow, recursive=True, exclude=_PYARROW_EXCLUDE))
    # pyarrow opens a path in C++, beneath the VFS: the module routes it
    # to the workspace (pandas' parquet I/O included), and refuses its
    # network clients where there is no network, when imported, which
    # this does here and a worker does when it re-imports the grants.
    # Nothing in it is the agent's to reach.
    from . import _arrow_io

    grants.append(ModuleGrant(_arrow_io, include=(), exclude="*"))
    return grants


_MATPLOTLIB_EXCLUDE = (
    "_*",
    "*._*",
    # interactive-display calls: no-ops under Agg, but invite
    # REPL-style usage from agents
    "show",
    "pause",
    "ion",
    "ioff",
    "isinteractive",
    # backend pinned to Agg below; agents can't flip it mid-session
    "switch_backend",
    # its test helpers start programs, and its Sphinx directives run source
    "matplotlib.testing*",
    "matplotlib.sphinxext*",
)

_PLOTLY_EXCLUDE = (
    "_*",
    "*._*",
    "show",
    "plot",  # plotly.offline.plot
    "iplot",
    "kaleido",
    "orca",
    "print_grid",
    "plot_mpl",  # writes a page and opens a browser on it
    "iplot_mpl",
    "mpl_to_plotly",
    "get_config_*",
    "warning_*",
)


def _warm_font_cache() -> None:
    """Render a tiny figure with text so matplotlib builds its
    ``fontlist.json`` cache now, at host level. Deferred to the first
    sandboxed ``savefig``, the cache build acquires a lock file inside
    matplotlib's package directory — a write the sandbox blocks."""
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots()
    try:
        ax.text(0.5, 0.5, "warm")
        fig.savefig(io.BytesIO(), format="png")
    finally:
        plt.close(fig)


def plotting(*, plotly: bool | None = None) -> list[ModuleGrant]:
    """matplotlib (Agg-pinned, font cache pre-warmed) — plus plotly.

    Args:
        plotly: ``None`` (default) includes plotly iff installed;
            ``True`` requires it (ImportError if missing); ``False``
            skips it.

    Environment side effects happen here, at call time — host level,
    before any sandboxed execution: the backend is forced to Agg
    (headless environments can't probe a GUI backend) and the font
    cache is warmed (best-effort; warns on failure).
    """
    import matplotlib

    matplotlib.use("Agg")
    try:
        _warm_font_cache()
    except Exception as e:  # pragma: no cover
        warnings.warn(
            f"matplotlib font cache warm-up failed: {e}. First savefig() "
            "inside the sandbox may fail.",
            UserWarning,
            stacklevel=2,
        )

    # movies and TeX need other programs, which it refuses in the sandbox
    from . import _matplotlib_io

    grants = [
        ModuleGrant(_matplotlib_io, include=(), exclude="*"),
        # excludes propagate to submodules (sandtrap >= 0.2.2), so this
        # covers matplotlib.pyplot's show/ion/switch_backend too
        ModuleGrant(matplotlib, recursive=True, exclude=_MATPLOTLIB_EXCLUDE),
    ]

    if plotly is not False:
        # Alias every import so the `plotly` parameter (bool | None) is
        # never rebound to the module — bare `import plotly.express` /
        # `import plotly.subplots` would both bind the top-level name.
        try:
            import plotly as plotly_mod
            import plotly.express as plotly_express
            import plotly.subplots as _  # force-load before the crawl  # noqa: F401
        except ImportError:
            if plotly is True:
                raise
        else:
            grants.append(
                ModuleGrant(plotly_mod, recursive=True, exclude=_PLOTLY_EXCLUDE)
            )
            grants.append(ModuleGrant(plotly_express, recursive=True))
            # plotly.colors.qualitative and the other palettes are modules
            # of this package, which a grant of plotly doesn't cover
            import _plotly_utils.colors as palettes

            grants.append(ModuleGrant(palettes, recursive=True))
    return grants
