"""DudExecutor: real execution over a dud guest (the second Executor).

Where :class:`~nontainer.executor.LocalExecutor` emulates a computer
against workspace state (termish shell, monkeyfs VFS, sandtrap
gates), ``DudExecutor`` runs a *real* one: a dud ``Session`` — real
bash, real python, a real scratch filesystem — materialized from the
provider's tree, harvested back as a diff. The versioning semantics
(commit per call, fork, checkout) are untouched: they were always
the provider's, and the workspace stages the harvest through its
normal commit flow.

Requires the ``dud`` extra (``pip install nontainer[dud]``). The
default backend is ``"vm"`` — a real microVM boundary, resolved per
platform. The opt-in ``"subprocess"`` backend has ZERO containment:
agent code runs as the host user with open egress (own-agent-own-laptop
posture only; see dud's DESIGN.md "Backend ladder"). It is the dev/CI
floor, not a step on the isolation ladder — ``LocalExecutor`` is the
gated in-process option.

Intended deltas vs LocalExecutor (pinned by tests/test_dud_executor.py):

- **Policy is honoured or refused, never narrowed.** On VM rungs the
  guest has no network interface, so ``network=True`` (on the config
  or a ``ModuleGrant``) and ``stdlib=False`` raise at open; any
  ``isolation`` is exceeded by the VM. Module grants become the
  guest image's package list, pinned to the host's versions — the
  package, whole: a ``ModuleGrant``'s ``include``/``exclude`` member
  patterns are NOT enforced on a VM rung, because an installed
  package has no member granularity to enforce them at. The grants
  still decide WHICH packages exist, so a module left ungranted is
  absent rather than narrowed; ``include``/``exclude`` are a
  LocalExecutor refinement, and code relying on them to withhold part
  of a package it otherwise grants sees the whole of it here. The
  subprocess rung enforces nothing (the rung-1 guest IS the host
  env) and only refuses an explicit ``isolation`` above ``"none"``.
  ``host_objects`` survive: live
  objects become hostcall proxies behind dud's allowlist, granted
  their public methods so the reachable surface matches what
  ``LocalExecutor`` bridges over RPC; plain data is injected per call
  as inputs.
- **stderr merges into stdout.** A real terminal produces one
  transcript; ``TerminalResult.stderr``/``PythonResult.stderr`` stay
  empty (timeout notices excepted).
- **namespace narrows to codec values.** Outputs cross as dud's Value
  codec (json / bytes / file refs) — live Python objects don't leave
  the guest (DESIGN "Outputs: emits, not namespaces").
- **cache is opaque bytes host-side.** The guest pickles/unpickles;
  the host stores bytes and never unpickles guest bytes (the pickle
  rule). ``ws.cache`` reads of guest-written keys return ``bytes``.
- **ticks are gone**; ``PythonResult.ticks`` is always 0 (wall-clock
  timeout is the enforced budget). Injected terminal ``commands``
  (including apps' curl) don't exist in real bash.
"""

from __future__ import annotations

import io
import os
import pickle
import re
import shlex
import sys
import tarfile
import threading
import time
from collections.abc import Collection, Iterator, Mapping, MutableMapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from .cache import PREFIX
from .dud_outputs import _CWD, _PROBLEMS
from .errors import NotSupportedError
from .executor import (
    HOST_MODULE,
    ExecutionContext,
    HarvestLost,
    StagedDiff,
    ViewSpec,
    _apply_diff,
    _host_module_names,
    _named_classes,
    _refuse_async_host_methods,
    _refuse_live_calls,
    _refuse_reserved_host_name,
    _refuse_shadowed_host_module,
    _refuse_unnameable_classes,
    _truncate,
    flatten_grants,
)
from .host_objects import _by_value, _stubbed, _typed, _value
from .protocol import keep_names
from .remote import Host
from .views import read_many
from .workspace import PythonResult, TerminalResult, _trim_rendered_traceback

#: The guest-side flattener dud calls to serialize rich ``ui`` values
#: (see :mod:`nontainer.dud_outputs`). Named rather than discovered:
#: dud 0.4.0 stopped knowing what ``ui`` means, so this is the string
#: that tells it. ``ping()["outputs_hook"]` echoes it back and marks it
#: ``(not found)`` when the image lacks the module, which is the only
#: way the VM rungs report the difference.
#:
#: Resolution is an ordinary import *inside the guest*, so on the
#: ``subprocess`` rung this is nontainer's own module and always
#: present. On a VM rung the guest is an OCI image, so the module has
#: to be layered in with ``vm={"packages": [...]}`` alongside whatever
#: provides pandas or plotly in the first place — without those, no
#: value in ``ui`` can be rich enough to need flattening anyway.
_OUTPUTS_HOOK = "nontainer.dud_outputs:flatten"

# Provision the directory before applying the workspace's shell environment.
# Keep an absolute cleanup command so a schedule may set its own PATH.
_SCHEDULE_SHELL = """\
set -o pipefail
__nt_schedule_rm=$(command -p -v rm) || exit
__nt_schedule_tmp=$(command -p mktemp -d /tmp/nontainer-fire.XXXXXXXX) || exit
readonly __nt_schedule_rm __nt_schedule_tmp
trap '"$__nt_schedule_rm" -rf -- "$__nt_schedule_tmp"' EXIT
export TMPDIR="$__nt_schedule_tmp"
"""


def _ui_problems(reported: Any) -> tuple[str, ...]:
    """The guest flattener's notes, as the result carries them.

    Shaped ``{artifact name: note}`` on the wire and a plain tuple of
    text on the result, which is what an adapter puts in front of the
    agent. Anything else on the binding is ignored rather than
    reported: a diagnosis nobody wrote is worse than none.
    """
    if not isinstance(reported, dict):
        return ()
    return tuple(note for note in reported.values() if isinstance(note, str))


def _lost_exc() -> Any:
    """dud's ``SessionLost``, or a never-matching sentinel (the empty
    tuple) when the installed dud predates the lifecycle contract —
    ``except _lost_exc():`` then catches nothing and calls run bare."""
    try:
        from dud.backends.base import SessionLost
    except ImportError:
        return ()
    return SessionLost


# Guest-side wrapper for app-handler (view) execution. PRELUDE
# reconstructs the pickled inputs (Request et al.) that rode in host→
# guest; EPILOGUE reduces a dataclass result (Response) or a tuple (the
# apps response wire) to a tagged, json-crossable dict (bytes base64'd)
# since guest→host never pickles. All names are underscore-prefixed so
# the runner's harvest (which drops ``_*``) ignores the scaffolding.
_VIEW_PRELUDE = (
    "import pickle as __nt_pk, base64 as __nt_b64\n"
    "__nt_in = set()\n"
    "for __nt_k, __nt_v in __nt_pk.loads(__nt_b64.b64decode(__nt_blob)).items():\n"
    "    globals()[__nt_k] = __nt_v\n"
    "    __nt_in.add(__nt_k)\n"
)

# Runs BEFORE the prelude's unpickle: make the contract classes'
# modules importable in the guest. On the subprocess rung the plain
# import succeeds (guest shares the host venv). On a VM rung the guest
# has no nontainer install, so the module is synthesized from source
# shipped in ``__nt_boot`` (host→guest, the trusted direction — same as
# the pickle blob) and registered in ``sys.modules`` under its real
# dotted name, which is exactly where the unpickle will look for it.
_VIEW_BOOTSTRAP = (
    "import sys as __nt_sys, types as __nt_ty\n"
    "for __nt_mod in __nt_boot:\n"
    "    try:\n"
    "        __import__(__nt_mod)\n"
    "    except ImportError:\n"
    "        __nt_parts = __nt_mod.split('.')\n"
    "        for __nt_i in range(1, len(__nt_parts)):\n"
    "            __nt_pkg = '.'.join(__nt_parts[:__nt_i])\n"
    "            if __nt_pkg not in __nt_sys.modules:\n"
    "                __nt_pm = __nt_ty.ModuleType(__nt_pkg)\n"
    "                __nt_pm.__path__ = []\n"
    "                __nt_sys.modules[__nt_pkg] = __nt_pm\n"
    "        __nt_m = __nt_ty.ModuleType(__nt_mod)\n"
    "        __nt_sys.modules[__nt_mod] = __nt_m\n"  # register BEFORE exec
    "        exec(compile(__nt_boot[__nt_mod]['src'],\n"
    "                     '<contract:' + __nt_mod + '>', 'exec', 0, 1),\n"
    "             __nt_m.__dict__)\n"
    "        if '.' in __nt_mod:\n"
    "            __nt_par, __nt_leaf = __nt_mod.rsplit('.', 1)\n"
    "            setattr(__nt_sys.modules[__nt_par], __nt_leaf, __nt_m)\n"
    "    for __nt_n in __nt_boot[__nt_mod]['names']:\n"
    "        globals()[__nt_n] = getattr(__nt_sys.modules[__nt_mod], __nt_n)\n"
)

# Runs AFTER the bootstrap, which made ``nontainer.remote`` and each
# stub's module importable: a stubbed host object's name is bound to
# its stub, built around the hostcall proxy dud injected under that
# name, whose one method reaches the host half (``remote.Host``).
_STUB_PRELUDE = (
    "from nontainer.remote import stub as __nt_stub\n"
    "for __nt_n, (__nt_mod, __nt_q) in __nt_stubs.items():\n"
    "    globals()[__nt_n] = __nt_stub(\n"
    "        __nt_n, __nt_mod, __nt_q, globals()[__nt_n].call)\n"
)

_UI_INPUT = "__nt_ui"
"""What ``ui`` starts as, under a name of its own."""

_HOST_NAMES_INPUT = "__nt_host_names"
"""The input naming what belongs on the ``host`` module for one exec.

Underscore-prefixed, so the guest runner's harvest drops it the way it
drops the rest of the scaffolding."""

# ``from host import db``: the injected objects under a name code can
# import. A bare injected name is bound into the program the guest runs
# — top-level ``run_python`` code and an app handler — and a module that
# program imports gets none of it, so the import is the spelling that
# works at all three sites and the bare names are sugar over it.
#
# The guest is a fresh interpreter per exec with no import hook, so the
# module is source text: a ``sys.modules`` entry built from the guest's
# own globals, which is where the hostcall proxies, the plain-data
# inputs and the cache already are — the same values under both
# spellings, rebuilt per exec because that is what an exec gets. The
# names input says what belongs on it: the config's ``host_objects``
# plus ``cache``, and so not the ``ws_git``/``ws_curl`` handlers this
# rung registers for its own terminal verbs, which exist on one rung
# only and are not part of the import's contract.
#
# Nothing may write to it, by any door: an attribute set on a per-exec
# module would be a channel from one execution to the next, and there is
# no such thing. `__setattr__` and `__delattr__` refuse out loud, and
# the doors that do not go through them — `vars(host)[...] = x`,
# `host.__dict__[...] = x`, `object.__setattr__(host, ...)` — write into
# a module dict that nothing reads: the attributes live in a mapping the
# constructing call closes over, which `__getattribute__` answers from,
# so no attribute path reaches the mapping and the module dict cannot
# shadow it. `dir(host)` is what lists the names.
#
# The guest names are ``__nt_``-prefixed so the runner's harvest (which
# drops ``_*``) ignores the scaffolding. Inside the class body they
# would be mangled, so what the methods close over is single-underscore.
_HOST_PRELUDE = (
    "import sys as __nt_sys, types as __nt_ty\n"
    "def __nt_host_module(_nt_names, _nt_base):\n"
    "    _nt_get = _nt_base.__getattribute__\n"
    "    def _nt_refuse(_mod, _attr, *_rest):\n"
    "        raise AttributeError(\n"
    '            "Cannot set attribute \'" + _attr + "\' on module '
    f"'{HOST_MODULE}': \"\n"
    "            'the injected objects are read-only')\n"
    "    class Host(_nt_base):\n"
    "        def __getattribute__(self, attr):\n"
    "            try:\n"
    "                return _nt_names[attr]\n"
    "            except KeyError:\n"
    "                return _nt_get(self, attr)\n"
    "        def __dir__(self):\n"
    "            return sorted(_nt_names)\n"
    "        __setattr__ = _nt_refuse\n"
    "        __delattr__ = _nt_refuse\n"
    f"    return Host({HOST_MODULE!r})\n"
    "__nt_host = __nt_host_module(\n"
    "    {__nt_n: globals()[__nt_n]\n"
    f"     for __nt_n in {_HOST_NAMES_INPUT} if __nt_n in globals()}},\n"
    "    __nt_ty.ModuleType,\n"
    ")\n"
    f"__nt_sys.modules[{HOST_MODULE!r}] = __nt_host\n"
)

_HOST_PRELUDE_LINES = _HOST_PRELUDE.count("\n")

# dud's guest runner compiles an exec under this filename, so a frame
# naming it is a frame in the source nontainer sent.
_GUEST_FILE = "<session>"

_GUEST_FRAME = re.compile(rf'(File "{re.escape(_GUEST_FILE)}", line )(\d+)')


def _unshift_traceback(text: str, offset: int) -> str:
    """Renumber a guest traceback into the coordinates of the submitted
    code.

    The prelude and the submitted code compile as one unit, so every
    frame in it reports a line ``offset`` further down than the line
    whoever wrote the code counted. Frames at or above the offset are in
    the prelude itself and keep their numbers: there is no line of the
    submitted code to name them by.
    """
    if not offset or not text:
        return text

    def shift(m: "re.Match[str]") -> str:
        n = int(m.group(2))
        return m.group(1) + (str(n - offset) if n > offset else m.group(2))

    return _GUEST_FRAME.sub(shift, text)


_VIEW_EPILOGUE = (
    "\n"
    # Input names never ride back: LocalExecutor drops injected names
    # from the outgoing namespace, so parity says the unpickled inputs
    # (nt__req et al.) vanish here too — before the harvest, so the
    # non-codec Request object never even reaches dud's Value encoder.
    "for __nt_k in list(__nt_in):\n"
    "    globals().pop(__nt_k, None)\n"
    "import dataclasses as __nt_dc, base64 as __nt_b64\n"
    # Bytes travel as base64 text, and the tag names WHICH slots hold
    # them: the host decodes exactly those. Recognizing a bytes slot by
    # its shape instead would decode any value that merely looks like
    # one (a headers dict with a matching key).
    "def __nt_slots(__nt_items):\n"
    "    __nt_out, __nt_bin = {}, []\n"
    "    for __nt_k, __nt_v in __nt_items:\n"
    "        if isinstance(__nt_v, (bytes, bytearray)):\n"
    "            __nt_v = __nt_b64.b64encode(bytes(__nt_v)).decode()\n"
    "            __nt_bin.append(__nt_k)\n"
    "        __nt_out[__nt_k] = __nt_v\n"
    "    return __nt_out, __nt_bin\n"
    "def __nt_marshal(__nt_o):\n"
    # A tuple holding bytes would otherwise have no codec form, and dud's
    # harvest drops a binding it cannot encode without a word. One level
    # deep: the apps response wire is a flat tuple whose body is bytes.
    "    if type(__nt_o) is tuple:\n"
    "        __nt_v, __nt_bin = __nt_slots(enumerate(__nt_o))\n"
    "        return {'__nt_tuple__': [__nt_v[__nt_i] for __nt_i in range(len(__nt_o))],\n"
    "                'bin': __nt_bin}\n"
    "    if __nt_dc.is_dataclass(__nt_o) and not isinstance(__nt_o, type):\n"
    "        __nt_f, __nt_bin = __nt_slots(\n"
    "            (__nt_fld.name, getattr(__nt_o, __nt_fld.name))\n"
    "            for __nt_fld in __nt_dc.fields(__nt_o))\n"
    "        return {'__nt_dc__': type(__nt_o).__module__ + ':' + type(__nt_o).__qualname__,\n"
    "                'fields': __nt_f, 'bin': __nt_bin}\n"
    "    return __nt_o\n"
    "for __nt_name in [__nt_g for __nt_g in list(globals()) if not __nt_g.startswith('_')]:\n"
    "    globals()[__nt_name] = __nt_marshal(globals()[__nt_name])\n"
)


# What one view execution can carry back. dud bounds each harvested
# binding (``value``, 8 MiB by default) and everything one exec
# harvests (``outputs``, 32 MiB), measured on the wire, where bytes are
# base64 text: at the defaults, a response body of about 6.29 MB is the
# most that crosses. A view whose caller names the body it needs
# (``ViewSpec.result_bytes``) gets caps sized to carry it, up to this
# ceiling. The ceiling exists because the guest's supervisor parses
# each frame whole, and on a VM rung it is PID 1: it matches the
# largest single cache write dud itself accepts (64 MiB).
_VIEW_RESULT_LIMIT = 64 << 20
# dud's own defaults, which a sized view never goes below.
_DUD_VALUE_CAP = 8 << 20
_DUD_OUTPUTS_CAP = 32 << 20
# Room beside the body for the rest of the response wire (tag, status,
# content type, headers) and the epilogue's tagging.
_VIEW_WIRE_HEADROOM = 1 << 20


def _view_caps(result_bytes: int | None) -> dict[str, int] | None:
    """The dud caps that carry a ``result_bytes`` body back from a view
    execution, or ``None`` to keep dud's defaults.

    ``value`` fits the body as base64 (4 bytes per 3) plus headroom for
    the fields beside it. ``outputs`` is that plus dud's default budget
    for everything else the execution binds, so a handler's other
    module-level names cannot crowd the response out. dud derives the
    frame ceiling from these, so nothing else needs raising."""
    if result_bytes is None:
        return None
    body = min(max(int(result_bytes), 0), _VIEW_RESULT_LIMIT)
    value = max(-(-body // 3) * 4 + _VIEW_WIRE_HEADROOM, _DUD_VALUE_CAP)
    return {"value": value, "outputs": value + _DUD_OUTPUTS_CAP}


def _decode_slots(values: Any, bin_keys: Any) -> Any:
    """Reverse the epilogue's ``__nt_slots``: base64-decode exactly the
    slots its ``bin`` list names, leaving every other value as it is.

    Guest code can bind anything, so a ``bin`` list that is not a list,
    names a slot that is missing, or holds text that is not base64 leaves
    the value undecoded for the caller's own validation to refuse,
    rather than raising out of the result mapping."""
    import base64
    import binascii

    if not isinstance(bin_keys, list):
        return values
    for key in bin_keys:
        try:
            encoded = values[key]
        except (KeyError, IndexError, TypeError):
            continue
        if isinstance(encoded, str):
            try:
                values[key] = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError):
                pass
    return values


def _rebuild_view_value(value: Any, contract: tuple[type, ...]) -> Any:
    """Reverse ``_VIEW_EPILOGUE``: a ``{'__nt_tuple__': [...]}`` tag back
    to the tuple it was, and a ``{'__nt_dc__': ...}`` tag back to an
    instance of the named contract class, bytes decoded in both. Safe
    across a real boundary — primitives, and for a dataclass a known
    class name from the view's own ``extra_classes``, never pickle. An
    untagged value (plain dict/list/str/bytes) passes through."""
    if (
        isinstance(value, dict)
        and set(value) == {"__nt_tuple__", "bin"}
        and isinstance(value["__nt_tuple__"], list)
    ):
        return tuple(_decode_slots(list(value["__nt_tuple__"]), value["bin"]))
    return _rebuild_dataclass(value, contract)


def _rebuild_dataclass(value: Any, contract: tuple[type, ...]) -> Any:
    """Turn a ``{'__nt_dc__': ...}`` tag back into an instance of the
    named contract class (base64 bytes fields decoded). An untagged
    value passes through."""
    if not (isinstance(value, dict) and "__nt_dc__" in value):
        return value
    ref = value["__nt_dc__"]
    raw = value.get("fields")
    if not isinstance(raw, dict):
        return value
    fields = _decode_slots(dict(raw), value.get("bin"))
    for c in contract:
        if f"{c.__module__}:{c.__qualname__}" == ref:
            try:
                return c(**fields)
            except Exception:
                return value  # can't rebuild — leave the tag for the caller
    return value


def _class_boot(
    bind: Sequence[type], need: Sequence[type]
) -> tuple[str, dict[str, dict[str, Any]], dict[str, type]]:
    """How a guest gets the classes a run needs: ``(import lines, boot,
    shapes)`` for ``_VIEW_BOOTSTRAP``. Those in ``bind`` are also bound
    by name.

    Classes cross by SOURCE, not by install: grouped by defining module,
    each module's source ships so the guest can synthesize it when the
    import fails (VM rungs have no nontainer, nor the embedder's
    modules). A module whose source can't be read falls back to a plain
    import line, correct wherever the guest shares the host venv.

    A shape (:func:`nontainer.values.is_shape`) has no module to ship:
    it crosses inside the pickle, as the data it was built from, which
    ``nontainer.values`` builds it again from, so that module ships
    instead. ``shapes`` are the ones in ``bind``, for the pickle to bind
    by name."""
    import inspect

    from . import values

    shapes = {c.__name__: c for c in bind if values.is_shape(c)}
    if any(values.is_shape(c) for c in need):
        need = [values.Encoded, *need]
    boot: dict[str, dict[str, Any]] = {}
    for c in need:
        if values.is_shape(c):
            continue
        mod, name = getattr(c, "__module__", None), getattr(c, "__name__", None)
        if not mod or not name:
            continue
        entry = boot.setdefault(mod, {"src": None, "names": []})
        if c in bind and name not in entry["names"]:
            entry["names"].append(name)
    imports = ""
    for mod, entry in list(boot.items()):
        try:
            entry["src"] = inspect.getsource(sys.modules[mod])
        except Exception:
            names = entry["names"]
            imports += (
                f"from {mod} import {', '.join(names)}\n"
                if names
                else f"import {mod}\n"
            )
            del boot[mod]
    return imports, boot, shapes


def _stubs(cfg: Any) -> dict[str, list[str]]:
    """Each stubbed host object's stub, by module and qualified name."""
    return {
        name: [entry.stub.__module__, entry.stub.__qualname__]
        for name, entry in cfg.host_objects.items()
        if _stubbed(entry)
    }


def _guest_classes(cfg: Any) -> list[type]:
    """What a guest boots for a run: the classes it needs, and ahead of
    them, when there are stubs, a class from each module they run on,
    so the modules ship too."""
    need = _named_classes(cfg)
    if _stubs(cfg):
        from . import remote, values

        need = [values.Encoded, remote.Remote, *need]
    return need


def _typed_program(values: Mapping[str, Any], cfg: Any) -> tuple[str, dict[str, Any]]:
    """The guest prelude for a run with typed host data, classes or
    stubs: ``(source, guest inputs)``. The classes' modules are imported
    or rebuilt first, since the data, pickled in (host to guest, the
    trusted direction), names them as it unpickles, and the stubs are
    built around their proxies last."""
    import base64

    imports, boot, shapes = _class_boot(tuple(cfg.classes), _guest_classes(cfg))
    blob = base64.b64encode(pickle.dumps({**shapes, **values})).decode()
    stubs = _stubs(cfg)
    source = imports + _VIEW_BOOTSTRAP + _VIEW_PRELUDE
    if stubs:
        source += _STUB_PRELUDE
    return source, {"__nt_blob": blob, "__nt_boot": boot, "__nt_stubs": stubs}


def _hoist_future(code: str) -> tuple[str, str]:
    """``code``'s leading ``from __future__`` imports, and ``code`` with
    them taken out: ``(imports, rest)``.

    A future import must open the module it is in, and the guest program
    is a prelude followed by the code, so the imports go above the
    prelude. Only the import itself moves: a statement sharing its line
    (``from __future__ import annotations; import x``) stays below the
    prelude, and the code keeps its line numbers. Code that doesn't
    parse is left as it is, for the guest to say so."""
    import ast

    try:
        tree = ast.parse(code)
    except SyntaxError:
        return "", code
    body = tree.body
    start = (
        1
        if body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
        else 0
    )
    futures = []
    for node in body[start:]:
        if not (
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            and not node.level
        ):
            break
        futures.append(node)
    if not futures:
        return "", code
    hoisted = "".join(f"{ast.get_source_segment(code, n)}\n" for n in futures)
    # column offsets count UTF-8 bytes, and bytes split lines where the
    # parser does; taken out last first, so an earlier import's columns
    # on a shared line still hold
    lines = code.encode().splitlines(keepends=True)
    for node in reversed(futures):
        first, last = node.lineno - 1, (node.end_lineno or node.lineno) - 1
        before = lines[first][: node.col_offset]
        after = lines[last][node.end_col_offset or 0 :].lstrip(b" \t")
        if after.startswith(b";"):
            after = after[1:].lstrip(b" \t")
        if first == last:
            lines[first] = before + after
        else:
            lines[first] = before.rstrip() + b"\n"
            lines[first + 1 : last] = [b"\n"] * (last - first - 1)
            lines[last] = after
    return hoisted, b"".join(lines).decode()


def _view_program(
    code: str,
    inputs: Mapping[str, Any],
    view: ViewSpec,
    *,
    bind: Sequence[type] = (),
    need: Sequence[type] = (),
    stubs: Mapping[str, Sequence[str]] | None = None,
) -> tuple[str, dict[str, Any], int]:
    """The guest program for one view execution: ``(source, guest
    inputs, line offset)``. The guest inputs lack only the host-module
    names, which the caller adds; the line offset is how far the
    guest's line numbers run ahead of ``code``'s.

    Separate from the session so what a guest with no nontainer
    installed receives can be run and checked anywhere. ``bind`` and
    ``need`` are the config's classes and those its typed host data
    holds, which the handler gets as every run does; ``stubs`` the
    stubbed host objects' stubs, by module and qualified name, which
    ``need`` brings the modules of."""
    import base64

    imports, boot, shapes = _class_boot(
        (*view.extra_classes, *bind), (*view.extra_classes, *bind, *need)
    )
    blob = base64.b64encode(pickle.dumps({**shapes, **inputs})).decode()
    # The host prelude runs AFTER the view prelude: plain-data host
    # objects reach the guest inside the pickle blob, so they are
    # globals only once it has been unpickled.
    #
    # The handler's own source is what follows, at line 1 of ``code``
    # — so the guest's line numbers run ahead of the file's by the
    # whole of this prefix, and the result puts them back. That is
    # the number the logged traceback shows an agent reading its
    # own handler.
    # A view's bindings (ViewSpec.bind) rebind the guest global before
    # the host prelude builds the module from the globals, so the
    # import and the bare name are the same object.
    for pair in view.bind:
        if not all(isinstance(n, str) and n.isidentifier() for n in pair):
            raise ValueError(f"a view binding is two host object names: {pair!r}")
    # One assignment: Python evaluates the whole right side before it
    # binds any name, so a swap swaps rather than reading its own work.
    rebind = ""
    if view.bind:
        targets = "".join(f"{name}, " for name, _ in view.bind)
        sources = "".join(f"globals()[{other!r}], " for _, other in view.bind)
        rebind = f"{targets}= {sources}\n"
    stub = _STUB_PRELUDE if stubs else ""
    prefix = imports + _VIEW_BOOTSTRAP + _VIEW_PRELUDE + stub + rebind + _HOST_PRELUDE
    future, code = _hoist_future(code)
    prefix = future + prefix
    full = prefix + code + _VIEW_EPILOGUE
    guest = {"__nt_blob": blob, "__nt_boot": boot, "__nt_stubs": dict(stubs or {})}
    return full, guest, prefix.count("\n")


class _KvBytesCache(MutableMapping[str, bytes]):
    """dict[str, bytes] view over the provider kv for dud's cache plane.

    Guest keys map into nontainer's cache namespace (``__cache__/``
    prefix — see cache.py), so the guest's ``cache`` and the host's
    ``ws.cache`` are the same keyspace. Directionality of the pickle
    rule: host-written rich values are pickled here INTO the guest
    (serializing toward the untrusted side is safe); guest-written
    values arrive as opaque pickle bytes and are stored as-is — the
    host never unpickles them. nontainer's key rules (no ``__``
    prefix, no ``/``) are enforced guest-visibly only by the host
    ``Cache`` view for now; the dud runner's cache view is rule-blind
    (stage-3: move the rules guest-side)."""

    def __init__(self, kv: MutableMapping[str, Any]) -> None:
        self._kv = kv

    def __getitem__(self, key: str) -> bytes:
        value = self._kv[PREFIX + key]
        if isinstance(value, bytes):
            return value
        return pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)

    def __setitem__(self, key: str, value: bytes) -> None:
        self._kv[PREFIX + key] = value

    def __delitem__(self, key: str) -> None:
        del self._kv[PREFIX + key]

    def __iter__(self) -> Iterator[str]:
        plen = len(PREFIX)
        for k in list(self._kv.keys()):
            if k.startswith(PREFIX):
                yield k[plen:]

    def __len__(self) -> int:
        return sum(1 for k in self._kv.keys() if k.startswith(PREFIX))


def _canonical(name: str) -> str:
    """A distribution name as the packaging rules compare it: case does
    not matter, and runs of hyphens, underscores and dots are one
    hyphen."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_name(spec: str) -> str:
    """The distribution a requirement string names, canonicalized."""
    for sep in ("==", ">=", "<=", "~=", "!=", "===", ">", "<", "[", ";", "@"):
        spec = spec.split(sep, 1)[0]
    return _canonical(spec.strip())


def _owning_distributions(module: Any, candidates: list[str]) -> list[str]:
    """Which of ``candidates`` ship the file this module was imported
    from. A shared namespace (``google``, ``azure``) maps one top-level
    name to every distribution that populates it, and only the one
    owning the granted module's file belongs in the guest. A module
    with no file (a namespace package itself) keeps every candidate."""
    from importlib import metadata

    if len(candidates) < 2:
        return list(candidates)
    path = getattr(module, "__file__", None)
    if not path:
        return list(candidates)
    target = Path(path).resolve()
    owners = []
    for name in candidates:
        try:
            dist = metadata.distribution(name)
            files = dist.files or []
            if any(Path(dist.locate_file(f)).resolve() == target for f in files):
                owners.append(name)
        except Exception:
            continue
    return owners or list(candidates)


# Top-level module name -> the installed distributions that provide it,
# with the import-path stamp it was built under (see _dists_by_module).
_dists_by_module_cache: tuple[tuple[Any, ...], Mapping[str, list[str]]] | None = None


def _import_path_stamp() -> tuple[Any, ...]:
    """Each import-path entry with its modification time. Installing,
    upgrading or removing a distribution adds or removes a
    ``.dist-info`` entry in one of these directories, which changes
    that directory's time; so does a change to ``sys.path`` itself."""
    stamp = []
    for entry in sys.path:
        try:
            stamp.append((entry, os.stat(entry or ".").st_mtime_ns))
        except OSError:
            stamp.append((entry, None))
    return tuple(stamp)


def _dists_by_module() -> Mapping[str, list[str]]:
    """Which installed distributions provide each top-level module.

    Rebuilt only when the import path changes: ``packages_distributions()``
    reads every installed distribution's file list, which takes hundreds
    of milliseconds in a large environment, and every executor open with
    a package grant would otherwise pay it."""
    global _dists_by_module_cache
    stamp = _import_path_stamp()
    cached = _dists_by_module_cache
    if cached is None or cached[0] != stamp:
        from importlib import metadata

        cached = _dists_by_module_cache = (stamp, metadata.packages_distributions())
    return cached[1]


def _packages_from_grants(grants: Any) -> list[str]:
    """The distributions the granted modules come from, pinned to the
    host's installed versions, in grant order without repeats. The
    distribution map is read only when a grant names a module outside
    the standard library."""
    from importlib import metadata

    stdlib = getattr(sys, "stdlib_module_names", frozenset())
    packages: list[str] = []
    seen: set[str] = set()
    for grant in grants:
        module = getattr(grant, "module", grant)
        top = getattr(module, "__name__", "").partition(".")[0]
        if not top or top in stdlib or top in sys.builtin_module_names:
            continue
        candidates = list(_dists_by_module().get(top) or [])
        if not candidates:
            raise NotSupportedError(
                f"Granted module {top!r} has no installed distribution to layer "
                "into the VM guest, so the guest could not import it. Pass "
                'vm={"packages": [...]} for an image that carries it, or '
                'vm={"packages_from_grants": False} for a custom image.'
            )
        for dist in _owning_distributions(module, candidates):
            key = _canonical(dist)
            if key in seen:
                continue
            seen.add(key)
            packages.append(f"{dist}=={metadata.version(dist)}")
    return packages


def _merge_packages(derived: list[str], explicit: Any) -> list[str]:
    """Explicit ``vm={"packages": [...]}`` entries win over derived pins
    for the same distribution; everything else is kept, explicit first."""
    merged = [str(p) for p in (explicit or [])]
    names = {_requirement_name(p) for p in merged}
    for spec in derived:
        key = _requirement_name(spec)
        if key not in names:
            merged.append(spec)
            names.add(key)
    return merged


def _kept(result: PythonResult, keep: Collection[str] | None) -> PythonResult:
    """``result`` with its namespace narrowed to ``keep`` (``None``: as
    it is)."""
    names = keep_names(keep)
    if names is None:
        return result
    return replace(
        result, namespace={k: v for k, v in result.namespace.items() if k in names}
    )


class DudExecutor:
    """Executor over a dud backend — a host process or a real microVM.

    Construct bare and pass as ``Workspace(..., executor=DudExecutor())``;
    the workspace binds state via :meth:`open`. Everything above the
    transport is identical across rungs (dud's ``HostSession``), so this
    executor only chooses which one to open — via ``dud.session()``, so
    a new dud rung needs no edit here.

    - ``backend="vm"`` (default): whichever VM rung fits this host —
      vfkit on macOS, firecracker on Linux/KVM. Prefer it over naming
      one: config written against ``"vm"`` survives new rungs landing,
      and a host that can't provide one fails closed
      (``IsolationUnavailable``) rather than degrading silently.
    - ``backend="vfkit"`` / ``"firecracker"``: pin a specific rung.
    - ``backend="subprocess"``: the guest runtime as a host process.
      Real bash/python/files and **ZERO isolation** — agent code runs
      as you, with your network and your files. It buys fidelity, not
      a boundary, so it is opt-in: it's dud's dev/CI floor and the only
      rung that works with no hypervisor at all. ``root`` optionally
      pins the guest scratch dir. If you want containment without a VM,
      you want ``LocalExecutor``, not this.

    On the VM rungs ``vm`` is passed through to the dud session
    (``image``, ``kernel``, ``memory_mib``, ``cpus``, …); its defaults
    boot ``python:3.12-slim`` with the kernel resolved from
    ``$DUD_KERNEL``/``~/.dud``. ``vm={"pooled": False}`` opts out of
    warm-pool reuse. Requesting a rung the host can't provide fails
    closed (``IsolationUnavailable``).

    Concurrency: all wire-touching methods serialize on an internal
    lock. One session = one channel, and dud's request/response framing
    is not concurrency-safe — while the seam's sanctioned lock-free
    path (frozen app serving's ``exec_python(view=)``) stays *correct*
    here, it is serialized, not parallel. Parallel frozen serving needs
    per-request sessions (a dud golden-snapshot economy, not a v0
    concern)."""

    # Real bash in a guest: there is no hook for injected commands, so
    # apps' curl doesn't exist here and the primer must not teach it.
    # Closing this needs a guest->host channel reachable from the shell
    # (dud DESIGN.md, "The apps loop"); agents use test_app meanwhile.
    supports_commands = False

    # The verbs still reach the agent: nontainer.wsverb emits a guest
    # shell function per registered ws-* verb and relays each call home
    # over the hostcall channel.
    supports_ws_verbs = True

    # The guest runs against a copy of the tree (_push_tree), so a
    # filesystem-object mount is refused: the push would read all of it.
    copies_tree = True

    # The largest body a view execution carries back when asked to
    # (``ViewSpec.result_bytes``); see ``_VIEW_RESULT_LIMIT``.
    view_result_limit = _VIEW_RESULT_LIMIT

    def __init__(
        self,
        *,
        root: str | None = None,
        backend: str = "vm",
        vm: Mapping[str, Any] | None = None,
    ) -> None:
        self._host_root = root  # rung-1 host dir for dud's Session(root=)
        self._backend = backend
        self._vm = dict(vm or {})
        self._ctx: ExecutionContext | None = None
        self._session: Any | None = None
        # Whether the session's request in flight is an exec, which is
        # all interrupt() may cancel (_exec sets it, under self._lock).
        # Its own lock spans each change and interrupt()'s check and
        # cancel, so a cancel can't cross the end of the exec it checked.
        self._executing = False
        self._executing_lock = threading.Lock()
        self._work: str | None = None  # guest workspace dir (from ping)
        # Where the guest shell stands, as a host path; None when that is
        # not known (a session resumed from the pool, a cwd outside the
        # workspace). Every call starts at the host fs's cwd, which the
        # workspace sets before it and puts back at the root after, so
        # the guest is moved there whenever this differs from it.
        self._guest_at: str | None = None
        # The workspace root inside the provider fs (ExecutionContext
        # .root), normalized to "" for "/" so f"{root}/{rel}" composes.
        # Host <root>/x <-> guest <work>/x is THE path mapping; on VM
        # rungs both sides read /workspace/x (dud mounts its workspace
        # at the same absolute path), so agent code and prompts see one
        # path contract across executors.
        self._ws_root = ""
        self._plain: dict[str, Any] = {}  # plain-data host_objects
        self._typed: dict[str, Any] = {}  # typed host data (HostObject type=)
        self._live: dict[str, Any] = {}  # live host_objects (for recovery)
        self._packages: list[str] = []  # image packages derived from grants
        self._cache: Any | None = None  # kv-backed cache view (for recovery)
        self._closed = False
        # Guest tree diverged from the provider: set while a push is in
        # flight, cleared only when one lands. A parked tree in this
        # state must NOT carry an affinity tag (see _close_locked).
        self._tree_stale = False
        # One session = one channel; dud's framing can't interleave
        # requests. RLock: recovery paths make wire calls while held.
        self._lock = threading.RLock()

    # -- lifecycle -------------------------------------------------------

    def _make_session(self, host_objects: dict[str, Any], cache: Any) -> Any:
        """Open the dud session for the configured rung (transport only).

        Everything goes through ``dud.session()`` — the façade exists so
        consumers don't hardcode the backend switch. That's what makes
        ``backend="vm"`` resolve per platform (vfkit on macOS,
        firecracker on Linux) and what lets a new dud rung land without
        an edit here.
        """
        import dud

        # dud requires an explicit allowlist per host object -- registering one
        # without a grant is a PolicyError, not an implicit "everything
        # public". Public methods is the grant that matches what the local
        # executor exposes: its rpc handler rejects underscored names and
        # non-callables, so both rungs reach the same surface. public_methods
        # resolves to a concrete frozenset rather than a wildcard, so the grant
        # snapshots what exists now instead of whatever gets added later.
        allow = {name: dud.public_methods(obj) for name, obj in host_objects.items()}

        if self._backend == "subprocess":
            # No boot to skip, so no pooling; root pins the guest scratch dir.
            return dud.session(
                "subprocess",
                root=self._host_root,
                host_objects=host_objects,
                allow=allow,
                cache=cache,
                outputs_hook=_OUTPUTS_HOOK,
            )

        vm = dict(self._vm)
        # The guest mounts its workspace AT the host-side root, so
        # absolute paths agree across the boundary. root="/" can't
        # be mounted in a guest — dud's default (/workspace) stays
        # and the generic prefix mapping covers the difference.
        if self._ws_root:
            vm.setdefault("workspace", self._ws_root)
        # Same image spec across sessions -> the VM is fungible; reuse a
        # warm one (guest reset + tree push) instead of booting. close()
        # parks it back in dud's shared pool. State affinity: a parked VM
        # tagged with our provider head already HOLDS this workspace tree
        # (see close()); on such a match `resumed` is set and open()
        # skips the push entirely.
        pooled = vm.pop("pooled", True)
        vm.pop("packages_from_grants", None)
        packages = _merge_packages(self._packages, vm.pop("packages", None))
        if packages:
            vm["packages"] = packages
        return dud.session(
            self._backend,
            pooled=pooled,
            state=self._head() if pooled else None,
            host_objects=host_objects,
            allow=allow,
            cache=cache,
            outputs_hook=_OUTPUTS_HOOK,
            **vm,
        )

    def _prepare_config(self, cfg: Any) -> list[str]:
        """Fail closed on config a rung cannot honour; derive the image
        packages the grants imply.

        A VM guest has no network interface at all, so ``network=True``
        — on the config or on a ``ModuleGrant`` — asks for egress that
        does not exist; ``stdlib=False`` asks to withhold what every
        guest carries. Both raise rather than narrow silently, because
        a knob that reads as a policy and does nothing is worse than an
        error. Anything ``isolation`` asks for, a VM already exceeds.

        The subprocess rung enforces no policy at all and says so
        wherever it is named; it is the declared no-containment rung,
        so the config's defaults are not errors there. The one thing it
        refuses is an explicit ``isolation`` above ``"none"``, which is
        an ask for containment it cannot give.

        Module grants become the guest's package list on VM rungs:
        each granted module's distribution, pinned to the host's
        version, so what the agent may import is the same set on both
        rungs (plus the guest's stdlib and the packages' own
        dependencies). A granted module with no distribution — a local
        helper — cannot be layered in and raises. ``vm={
        "packages_from_grants": False}`` turns the derivation off for a
        custom image that already carries what it needs; an explicit
        ``vm={"packages": [...]}`` is merged either way, its pins
        winning.

        ``worker_setup`` is refused on every rung: a guest has no start
        hook to run it on, so a setup would never run."""
        if cfg.worker_setup is not None:
            raise NotSupportedError(
                "worker_setup on DudExecutor: a guest has no start hook to run "
                "it on, so it would never run. Use LocalExecutor with "
                "isolation='process' or 'kernel'."
            )
        if self._backend == "subprocess":
            if cfg.isolation != "none":
                raise NotSupportedError(
                    f"isolation={cfg.isolation!r} on the subprocess rung: it "
                    "runs agent code as the host user with no containment. "
                    "Use LocalExecutor for process/kernel isolation, or a VM "
                    "rung for a real boundary."
                )
            return []

        if cfg.network:
            raise NotSupportedError(
                "network=True on a VM rung: dud guests have no network "
                "interface, so there is no egress to grant. Drop network=True, "
                "or run in-process (LocalExecutor) where sandtrap can grant it."
            )
        if not cfg.stdlib:
            raise NotSupportedError(
                "stdlib=False on a VM rung: a guest's Python carries its whole "
                "standard library and cannot withhold it."
            )
        # The guest already supplies its standard library. LocalExecutor's
        # virtual stdlib adapters belong to the host, not the guest image.
        grants = flatten_grants(replace(cfg, stdlib=False))
        for grant in grants:
            if getattr(grant, "network", False):
                name = getattr(getattr(grant, "module", None), "__name__", "?")
                raise NotSupportedError(
                    f"ModuleGrant({name}, network=True) on a VM rung: dud guests "
                    "have no network interface, so the grant cannot be honoured."
                )

        if self._vm.get("packages_from_grants", True) is False:
            return []
        return _packages_from_grants(grants)

    def open(self, context: ExecutionContext) -> None:
        self._ctx = context
        self._ws_root = "" if context.root == "/" else context.root.rstrip("/")
        cfg = context.python_config
        if cfg.subprocess:
            raise NotSupportedError("Workspace subprocess requires LocalExecutor")
        _refuse_reserved_host_name(cfg)
        _refuse_async_host_methods(cfg)
        self._packages = self._prepare_config(cfg)
        # Live host objects cross as hostcall proxies behind dud's method
        # allowlist, granted their public methods in _make_session (dud 0.3
        # requires the grant explicitly). Plain data can't be proxied —
        # it rides into each exec as inputs instead (mirrors
        # LocalExecutor's direct namespace injection).
        # Typed host data (a HostObject with a type) is pickled in per
        # exec, its classes imported or rebuilt from source first. A
        # stubbed host object crosses as its host half, which the stub
        # built around the proxy in the guest reaches by its one method.
        _refuse_unnameable_classes(cfg, "on a dud machine")
        _refuse_live_calls(cfg, "on a dud machine")
        live: dict[str, Any] = {}
        for name, entry in cfg.host_objects.items():
            if _stubbed(entry):
                # the host half: the guest's stub reaches it by `call`
                live[name] = Host(name, entry.obj, entry.methods)
            elif _typed(entry):
                self._typed[name] = entry.obj
            elif _by_value(entry):
                self._plain[name] = _value(entry)
            else:
                live[name] = _value(entry)
        # One framework host object fronts every ``ws-*`` verb:
        # registered unconditionally when a workspace is bound, refused
        # at call time for a verb not registered there — so a post-open
        # registration (enable_apps on a live workspace) and a
        # fork-rebound runtime both work with no lifecycle coupling. A
        # user object under the same name fails closed (like
        # RESERVED_COMMANDS) rather than shadowing either way. Without a
        # bound workspace there is nothing to front, and the guest
        # functions are unoffered with it.
        ws = context.workspace
        if ws is not None:
            from .wsverb import DUD_OBJECT, WsVerbHostHandler

            # Pre-split names: a plain-data object under the same name
            # rides ``_plain``, not ``live`` — checking only ``live``
            # would miss the collision and register the framework
            # handler alongside the user's value.
            if DUD_OBJECT in cfg.host_objects:
                raise ValueError(
                    f"Reserved host object name: {DUD_OBJECT!r} fronts "
                    f"the ws-* terminal verbs — rename yours."
                )
            live[DUD_OBJECT] = WsVerbHostHandler(ws, context.commands)
        self._live = live
        self._cache = _KvBytesCache(context.kv)
        # The guest boots on first use (_ensure_session), not here: a
        # workspace opened to read files, serve a snapshot or list
        # history never runs code, and should not hold a machine.

    def _ensure_session(self) -> None:
        """Boot and bind the guest if it has not been yet. Called under
        ``self._lock``, so racing first calls boot one guest.

        Booting late also tags it better: the pool is asked for the
        provider's state as it is NOW, which a parked machine is more
        likely to hold than the state at open. A provider with
        uncommitted writes names no state (``ExecutionContext.head``),
        so it never resumes a parked tree and always gets a push."""
        if self._closed:
            raise RuntimeError("DudExecutor is closed")
        if self._session is None:
            self._session = self._make_session(self._live, self._cache)
            self._bind_session()

    def warm(self) -> None:
        """Boot the guest now rather than at the first execution, for a
        host that wants that latency paid up front — or wants to learn
        at open that the rung is unavailable. Idempotent, safe from any
        thread, and a no-op on an executor not yet open or already
        closed."""
        with self._lock:
            if self._ctx is None or self._closed:
                return
            self._ensure_session()

    def _bind_session(self) -> None:
        """Ping + materialize the tree + re-assert cwd on a freshly made
        session — closing it on ANY failure. Without this, a boot race
        or a bad tree raising out of the call that boots the guest
        orphans it: ``self._session`` would name a half-bound guest, and
        a leaked pooled session sits in the pool's bound set, which pool
        teardown doesn't reap. Cleared, the next call boots afresh."""
        try:
            self._work = self._session.ping()["workspace"]
            resumed = getattr(self._session, "resumed", False)
            if not resumed:
                self._push_tree()  # affinity hit: the tree is already ours
            # A resumed guest's shell stands wherever its last call left
            # it; a pushed tree puts it at the workspace root.
            self._guest_at = None
            self._assert_guest_cwd(at_root=not resumed)
            # Bound and current — either freshly pushed, or resumed on
            # an affinity match, which means the tree already IS ours.
            self._tree_stale = False
        except BaseException:
            try:
                self._session.close()
            except Exception:
                pass
            self._session = None
            raise

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        if self._closed:
            return
        # Closed whether or not a guest ever booted, so nothing boots
        # one afterwards.
        self._closed = True
        if self._session is not None:
            # Tag the parked tree with its provider commit so a session
            # resuming at this exact state skips the push (pool state
            # affinity). Every synced mutation path keeps guest == fs
            # view, and the head only names COMMITTED state — so a
            # divergent/dirty close simply yields a tag no future head
            # matches, degrading to the normal push. Raw ``ws.files.fs``
            # writes are inside the guarantee too: they mark the
            # workspace stale, and close() settles that before us.
            #
            # ``_tree_stale`` is the failure half of that settlement. A
            # close-time sync that RAISES is swallowed by the workspace
            # (close must not raise), which would otherwise leave a
            # diverged tree parked under a perfectly valid head tag —
            # the provider is clean, so _head() names a real commit —
            # and a later affinity resume would trust it, skip the
            # push, and serve stale files with no error anywhere. Park
            # untagged instead: costs one push on the next resume,
            # which is exactly the degradation the tag is an
            # optimization over (PR #23 review).
            try:
                self._session.park_state = None if self._tree_stale else self._head()
            except Exception:
                pass
            try:
                self._session.close()
            except Exception:
                pass  # best-effort by contract: the provider closes next

    def _head(self) -> str | None:
        """The provider's current commit id, if it exposes one."""
        if self._ctx is None or self._ctx.head is None:
            return None
        try:
            return self._ctx.head()
        except Exception:
            return None

    # -- death recovery ----------------------------------------------------

    def _with_recovery(self, fn: Any) -> Any:
        """Run one session call; on SessionLost, rebuild and retry ONCE.

        Any dud VM may vanish mid-conversation — a crash, or the pool
        reclaiming the least-recently-used session under a capacity cap
        (``DUD_VM_MAX_TOTAL``). The disposable thesis makes recovery
        uniform: reopen a session (warm-pool acquire when available),
        re-push the provider tree, retry the call. Workspace effects of
        the dead attempt never left the VM (diffs are pulled only after
        success) and cache writes land only on success, so the retry is
        at-most-once-observed for state; live-object ``hostcalls`` the
        dead attempt already made are the one thing that may repeat.
        """
        try:
            return fn()
        except _lost_exc():
            self._recover()
            return fn()

    def _recover(self) -> None:
        try:
            self._session.close()  # pool tears the corpse down, not parks
        except Exception:
            pass
        self._session = self._make_session(self._live, self._cache)
        self._bind_session()

    # -- python ----------------------------------------------------------

    def _host_module_names(self, ctx: ExecutionContext) -> list[str]:
        """The guest globals the ``host`` module carries for one exec.

        The config's ``host_objects``, its ``classes`` and ``cache`` —
        the same set ``LocalExecutor`` builds its module from, so ``from
        host import db`` names the same things on either rung. The
        ``ws_git`` and ``ws_curl`` handlers this rung registers alongside
        them are deliberately absent: they front terminal verbs that
        exist on one rung only, and a name only one rung answers is not
        a contract.
        """
        return _host_module_names(ctx.python_config)

    def exec_python(
        self,
        code: str,
        *,
        inputs: Mapping[str, Any] | None = None,
        stdin: str | None = None,
        argv: list[str] | None = None,
        echo: Literal["none", "last", "all"] | None = None,
        view: "ViewSpec | None" = None,
        keep: Collection[str] | None = None,
    ) -> PythonResult:
        """Run code in a fresh guest runner (script model, literally:
        one interpreter per exec).

        ``echo`` is the guest runner's concern (it does last-expression
        echo); per-call override is not wired in v0. ``stdin``/``argv``
        have no dud verb yet — and the terminal ``python`` builtin that
        used them doesn't exist here (real bash runs real python) — so
        they fail loud rather than silently dropping data. ``keep`` is
        applied as the guest's outputs come back, after the bindings
        this executor reads for itself are lifted off; the guest emits
        what it emits, under its own caps. ``view``
        (apps handler dispatch) is implemented in stage 3c (read-only
        views + contract-class injection + per-request atomicity);
        until that lands it raises rather than silently running a
        handler with full read-write access."""
        ctx = self._require_ctx()
        if stdin is not None or argv is not None:
            raise NotSupportedError(
                "exec_python(stdin=/argv=) is not supported by DudExecutor "
                "(no wire support in dud v0; use terminal() — real bash "
                "pipes into real python)"
            )
        if view is not None and view.deadline is not None:
            # Not wired for the guest yet, so refused rather than run
            # unbounded (``ViewSpec.deadline``).
            raise NotSupportedError(
                "ViewSpec.deadline is not supported by DudExecutor; use "
                "LocalExecutor with process or kernel isolation"
            )
        shadowed = _refuse_shadowed_host_module(ctx)
        if shadowed is not None:
            return PythonResult(stdout="", stderr="", error=shadowed)
        if view is not None:
            # The lock spans exec + harvest so a read-only view's diff
            # check can't see a concurrent call's writes.
            with self._lock:
                self._ensure_session()
                return _kept(self._exec_view(ctx, code, dict(inputs or {}), view), keep)

        from dud.values import NotRepresentable

        merged = dict(self._plain)
        merged.update(inputs or {})
        merged[_HOST_NAMES_INPUT] = self._host_module_names(ctx)
        cfg = ctx.python_config
        prefix = ""
        bound: set[str] = set()
        if self._typed or cfg.classes or _stubs(cfg):
            prefix, guest = _typed_program(self._typed, cfg)
            merged.update(guest)
            bound = {*self._typed, *(k.__name__ for k in cfg.classes)}
        if "ui" in merged and "ui" not in _host_module_names(cfg):
            # dud leaves the names it was given out of what comes back, and
            # `ui` is what the code adds its artifacts to
            merged[_UI_INPUT] = merged.pop("ui")
            prefix += f"ui = {_UI_INPUT}\n"
        future, code = _hoist_future(code)
        prefix = future + prefix
        program = prefix + _HOST_PRELUDE + code
        start = time.monotonic()
        try:
            with self._lock:
                self._ensure_session()
                if self._guest_astray():
                    # A python exec starts in the guest shell's cwd, which
                    # only a shell call moves.
                    self._assert_guest_cwd(at_root=False)
                result = self._with_recovery(
                    lambda: self._exec(
                        lambda: self._session.python(
                            program,
                            inputs=merged,
                            timeout=cfg.timeout,
                        )
                    )
                )
        except NotRepresentable as exc:
            # Mirror LocalExecutor's contract for bad inputs (there:
            # unpicklable; here: outside the Value codec).
            raise TypeError(
                f"inputs value is not codec-representable ({exc}). "
                "DudExecutor inputs must be json-representable data or "
                "bytes; live resources belong in PythonConfig.host_objects."
            ) from exc
        # The prelude rode in ahead of the submitted code, so the guest's
        # line numbers run ahead of the ones whoever wrote that code
        # counted. Hand back theirs.
        out = self._map_result(
            result,
            ctx,
            time.monotonic() - start,
            line_offset=prefix.count("\n") + _HOST_PRELUDE_LINES,
        )
        if bound:
            # the guest harvests its globals, typed data and classes
            # among them; they went in, and are not what the run made
            out = replace(
                out,
                namespace={k: v for k, v in out.namespace.items() if k not in bound},
            )
        return _kept(out, keep)

    def _exec_view(
        self,
        ctx: ExecutionContext,
        code: str,
        inputs: dict[str, Any],
        view: ViewSpec,
    ) -> PythonResult:
        """Restricted app-handler execution (apps dispatch).

        Contract objects don't fit dud's json/bytes codec, so they
        cross by direction: ``Request`` (and any inputs) ride IN as a
        host→guest pickle — the safe direction, same as the cache write
        path — reconstructed guest-side. Returns cross OUT via a small
        marshaller (guest→host never pickles): dataclass results (e.g.
        ``Response``) reduce to a tagged dict with base64 for bytes
        fields, reconstructed host-side from the view's declared
        ``extra_classes``; a tuple result (the apps response wire) crosses
        the same way, as a tagged list. Read-only is enforced (cache
        write raises guest-side; a GET that writes the fs is rejected
        here), and a mutating handler's writes are absorbed into the
        provider (so ``ws.files.fs`` reflects them, like LocalExecutor's
        write-through)."""
        merged = dict(self._plain)
        merged.update(self._typed)
        merged.update(inputs)
        cfg = ctx.python_config
        full, guest_inputs, line_offset = _view_program(
            code,
            merged,
            view,
            bind=tuple(cfg.classes),
            need=_guest_classes(cfg),
            stubs=_stubs(cfg),
        )
        guest_inputs[_HOST_NAMES_INPUT] = self._host_module_names(ctx)
        timeout = (
            view.timeout if view.timeout is not None else ctx.python_config.timeout
        )
        start = time.monotonic()
        result = self._with_recovery(
            lambda: self._exec(
                lambda: self._session.python(
                    full,
                    inputs=guest_inputs,
                    timeout=timeout,
                    caps=_view_caps(view.result_bytes),
                    cache_readonly=view.readonly_cache,
                )
            )
        )
        duration = time.monotonic() - start

        refusal: str | None = None
        if view.readonly_fs:
            # A session lost during this check recovers to a fresh guest
            # whose diff is empty — correct for a read-only view: nothing
            # was supposed to be written, nothing gets absorbed either way.
            d = self._with_recovery(lambda: self._session.diff(rebase=False))
            if not d.empty:
                # A read-only handler (a GET, or any verb under
                # readonly_handlers) that wrote the fs: rung-1 has no
                # read-only mount, so the write lands then is rejected
                # here — DESIGN.md.
                self._with_recovery(lambda: self._session.reset())
                return PythonResult(
                    stdout="",
                    stderr="",
                    error="PermissionError: filesystem is read-only in this handler",
                    ticks=0,
                    duration=duration,
                    truncated=False,
                    namespace={},
                )
        else:
            # Mutating handler: land the writes in the provider staging,
            # matching LocalExecutor's write-through (dispatch's atomicity
            # then discards them via ws.discard() on error). A session
            # lost HERE is a torn call — the handler's cache write-backs
            # already landed but its fs writes died unharvested — so it
            # surfaces as an errored result, which routes dispatch into
            # its ws.discard() atomicity path; retrying the diff on the
            # recovered guest would instead report success minus writes.
            try:
                d = self._session.diff(rebase=True)
            except _lost_exc():
                self._recover()
                out = self._map_result(
                    result,
                    ctx,
                    duration,
                    contract=tuple(view.extra_classes),
                    line_offset=line_offset,
                )
                return replace(
                    out,
                    error="HarvestLost: guest lost before the handler's "
                    "filesystem changes were harvested; its writes are gone "
                    "(a fresh guest was recovered)",
                )
            writes: Mapping[str, bytes] = {
                self._fs_rel(k): v for k, v in d.writes.items()
            }
            deletes = tuple(self._fs_rel(k) for k in d.deletes)
            if ctx.workspace is not None:
                # The read-only points of the composed filesystem —
                # attachments, read-only mounts — refuse a write where
                # it happens on a rung that executes against that
                # filesystem, so a handler writing into one raises
                # inside itself in-process and dispatch turns that into
                # a 500 with the message in its log. Here the write
                # succeeded in the guest and arrives in the harvest, so
                # the workspace's split is asked for the same verdict:
                # the refused paths are dropped, the handler's writes
                # beside them land as they would in-process, and the
                # refusal becomes this call's error — the errored
                # result dispatch already knows how to log, answer 500
                # for, and discard the staged remainder of.
                writes, deletes, refusal = ctx.workspace._readonly_refusal(
                    writes, deletes
                )
            _apply_diff(ctx.fs, writes, deletes)

        out = self._map_result(
            result,
            ctx,
            duration,
            contract=tuple(view.extra_classes),
            line_offset=line_offset,
        )
        # The refusal leads. In-process the handler stops AT the write
        # into a read-only point, so the refusal is the whole failure
        # and the only thing dispatch has to report; in the guest the
        # write succeeded and the handler ran on, so it may have failed
        # again afterwards for a reason of its own. That later error is
        # kept, on its own line under the refusal, because it happened
        # — but it goes second, so the response, the first line, and
        # the log entry say what the other rung says.
        if refusal is not None:
            message = f"PermissionError: {refusal}"
            if out.error is not None:
                message = f"{message}\n{out.error}"
            out = replace(out, error=message)
        return out

    def _map_result(
        self,
        result: Any,
        ctx: ExecutionContext,
        duration: float,
        contract: tuple[type, ...] | None = None,
        line_offset: int = 0,
    ) -> PythonResult:
        """``contract`` is set for a view execution, whose outputs went
        through ``_VIEW_EPILOGUE`` and are rebuilt here; it names the
        classes a tagged dataclass may be rebuilt as."""
        error = None
        if result.error is not None:
            # The guest renders its own traceback (rendering happens
            # where the objects live); errors without one (Timeout,
            # RunnerCrash) read as "Type: message". It is trimmed as the
            # other rungs' are: plumbing frames and host install paths
            # go.
            tb = _unshift_traceback(result.error.traceback.rstrip(), line_offset)
            tb = _trim_rendered_traceback(tb) if tb else tb
            error = tb or f"{result.error.etype}: {result.error.message}"

        namespace = dict(result.outputs)
        # The guest flattener's own diagnoses, on the binding it writes
        # them to (:mod:`nontainer.dud_outputs`). Lifted off the
        # namespace here because it is wire state, not something the
        # agent bound — and read only from this name, so a `ui` value
        # shaped like a diagnosis is just a value.
        ui_problems = _ui_problems(namespace.pop(_PROBLEMS, None))
        # Where an os.chdir in the code left the runner; the host fs
        # never moved. None where the guest did not say.
        ended = namespace.pop(_CWD, None)
        cwd = (
            self.guest_to_host(ended) if isinstance(ended, str) and self._work else None
        )
        if contract is not None:
            namespace = {
                k: _rebuild_view_value(v, contract) for k, v in namespace.items()
            }

        stdout, trunc = _truncate(result.transcript, ctx.max_observation)
        return PythonResult(
            stdout=stdout,
            stderr="",  # merged into the transcript guest-side
            error=error,
            ticks=0,  # no tick machinery: wall-clock timeout is the budget
            duration=duration,
            truncated=trunc,
            namespace=namespace,
            ui_problems=ui_problems,
            cwd=cwd,
        )

    # -- shell -----------------------------------------------------------

    def interrupt(self, *, grace: float | None = None) -> bool:
        """Cancel the guest's exec in flight: dud kills its process group
        and the call returns as at a timeout, so ``grace`` has nothing to
        add. Returns whether an exec
        was in flight. Only an exec: a cancel landing on the requests
        that bind a guest (its ping, the tree's push, the ``cd`` that
        restores its cwd) would undo them, and none is the call being
        stopped. Takes no lock: the running call holds the executor's.
        See ``Runtime.interrupt``."""
        with self._executing_lock:
            session = self._session
            return self._executing and session is not None and bool(session.cancel())

    def _exec(self, call: Any) -> Any:
        """``call``, a guest exec, marked as the one interrupt() stops.

        Unmarked under the lock interrupt() cancels under: a cancel that
        found it marked has gone out by then, while the exec's request
        was still the one in flight (dud cancels only that one), so
        nothing the session sends next can be what it stops."""
        with self._executing_lock:
            self._executing = True
        try:
            return call()
        finally:
            with self._executing_lock:
                self._executing = False

    def exec_shell(self, script: str) -> TerminalResult:
        """Real bash against the guest tree. Failure contract matches
        LocalExecutor's: never raises for command failure — where
        termish raises TerminalError and LocalExecutor folds it into
        (partial output, exit code, message), real bash's analog is a
        nonzero exit with everything in the merged transcript. Exit
        codes carry through untouched (127 for not-found, etc.)."""
        ctx = self._require_ctx()
        # The ws-* verbs as guest shell functions, prepended per exec,
        # so registration is read live — a post-open registration and a
        # fork-carried one both take effect with no session rebuild.
        # Only framework registrations count (a user's own command under
        # such a name stays a local-rung creature); otherwise the name is
        # simply absent, as on any rung that does not carry the verb.
        # Bare names (`curl`, `git`) are deliberately NOT ferried — in a
        # real shell those mean the machine's own.
        from .schedule_terminal import pipefail, shown
        from .wsverb import shell_functions

        scheduled = pipefail.get()
        script = shell_functions(ctx.commands) + script
        # The runtime's shell environment, exported per call (a
        # snapshot: guest `export` cannot leak back into the workspace).
        env = dict(ctx.shell_env or {})
        if scheduled:
            env.pop("TMPDIR", None)
        if env:
            exports = "".join(f"export {k}={shlex.quote(v)}\n" for k, v in env.items())
            script = exports + script
        if scheduled:
            script = _SCHEDULE_SHELL + script
        with self._lock:
            self._ensure_session()
            script = self._follow_host_cwd() + script

            def execute():
                return self._exec(
                    lambda: self._session.shell(
                        script, timeout=ctx.python_config.timeout
                    )
                )

            if scheduled:
                # A lost machine may already have made outside effects. The
                # claimed occurrence must never start its shell again.
                try:
                    result = execute()
                except _lost_exc():
                    self._tree_stale = True
                    raise
            else:
                result = self._with_recovery(execute)
        ended = self._note_guest_cwd(result.cwd)
        stderr = ""
        if result.timed_out:
            stderr = f"timeout: script exceeded {ctx.python_config.timeout}s"
        elif getattr(result, "cancelled", False):
            stderr = "interrupted: the script was stopped before it finished"
        limit = shown(ctx.max_observation)
        stdout, trunc_out = _truncate(result.transcript, limit)
        stderr, trunc_err = _truncate(stderr, limit)
        return TerminalResult(
            stdout=stdout,
            exit_code=result.exit_code,
            stderr=stderr,
            truncated=trunc_out or trunc_err,
            cwd=ended,
        )

    # -- staging -----------------------------------------------------------

    def diff(self) -> StagedDiff | None:
        """Harvest guest writes (rebase: the harvest becomes the new
        baseline, so each call yields only that call's changes).
        ``None`` for a clean harvest keeps read-only calls read-only
        (no provider dirtying, no phantom commits). A session lost
        HERE is a torn call, not a clean miss: the exec already
        committed its cache write-backs (they land inside a successful
        ``session.python``) while the fs writes died unharvested in the
        guest. Recover a fresh session, then raise ``HarvestLost`` so
        the workspace surfaces an errored result and unwinds the staged
        half — retrying the diff on the recovered guest would report
        success for a call whose fs effects silently vanished."""
        with self._lock:
            if self._session is None:
                return None  # no guest yet, so nothing it wrote
            try:
                d = self._session.diff(rebase=True)
            except _lost_exc() as exc:
                self._recover()
                raise HarvestLost(
                    "guest lost between execution and harvest: this call's "
                    "file writes died with it (a fresh guest was recovered "
                    "at the last synced state)"
                ) from exc
        if d.empty:
            return None
        return StagedDiff(
            writes={self._fs_rel(k): v for k, v in d.writes.items()},
            deletes=tuple(self._fs_rel(k) for k in d.deletes),
        )

    def _fs_rel(self, rel: str) -> str:
        """Guest-workspace-relative -> fs-root-relative (the StagedDiff
        contract): the guest harvests paths relative to its mount; the
        workspace stages them relative to the provider fs root."""
        base = self._ws_root.lstrip("/")
        return f"{base}/{rel}" if base else rel

    def sync(self) -> None:
        """Re-materialize the guest tree from the provider (wholesale:
        push_tree wipes and rebuilds — incremental shipping is a
        stage-3 economy), then put the guest shell at the host fs's cwd:
        push_tree resets it to the workspace root. A push that dies
        mid-flight routes through ``_recover()``, whose rebuild pushes
        (or affinity-resumes) the same tree itself — no retry on top,
        or the wholesale push would run twice."""
        with self._lock:
            if self._session is None:
                # No guest yet: the boot pushes the tree as it is then,
                # host writes made before it included.
                return
            try:
                self._push_tree()
            except _lost_exc():
                self._recover()  # rebuild pushes + re-asserts cwd itself
                return
            self._guest_at = None
            self._assert_guest_cwd()

    # -- internals ---------------------------------------------------------

    def _require_ctx(self) -> ExecutionContext:
        if self._ctx is None:
            raise RuntimeError("DudExecutor is not open (Workspace calls open())")
        return self._ctx

    def _push_tree(self) -> None:
        """Tar the workspace-root subtree of the provider (via the
        termish-protocol fs, so staged-but-uncommitted state is
        included) and push it as the guest's new baseline. Files the
        embedder parks OUTSIDE the root are host-only state by the
        contract — they never reach the guest."""
        fs = self._require_ctx().fs
        base = self._ws_root  # "" when the root is the fs root
        # From here until the push lands, the guest tree is NOT the
        # provider's: the caller reached us because they diverged. A
        # failure anywhere below (fs read, archive, wire) leaves this
        # set, which is what stops close() parking it under a tag.
        self._tree_stale = True
        buf = io.BytesIO()
        # Plain tar: gzip dominated reactivation ~4:1 at scale and buys
        # nothing on a local socket (guest extract auto-detects either).
        # Every file in one batched read: over a networked store that
        # is one round trip for the tree rather than one per file.
        names = fs.list(base or "/", recursive=True)
        contents = read_many(fs, [f"{base}/{rel}" for rel in names])
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for rel in names:
                data = contents.get(f"{base}/{rel}")
                if data is None:
                    continue  # a directory: the files under it carry it
                info = tarfile.TarInfo(name=rel)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        self._session.push_tree(buf.getvalue())
        self._tree_stale = False

    def _assert_guest_cwd(self, *, at_root: bool = True) -> None:
        """Point the guest shell at the host fs's cwd (best-effort: a
        cwd that doesn't exist guest-side, or lives outside the
        workspace root, stays where the guest shell is). ``at_root``:
        the guest shell is at its workspace root (a tree just pushed),
        so a host cwd at the root needs no call."""
        try:
            cwd = self._require_ctx().fs.getcwd()
        except Exception:
            return
        guest = self._host_to_guest(cwd)
        if guest is None:
            return  # host cwd outside the root: no guest analog
        if not (at_root and guest == self._work):
            self._session.shell(f"cd {shlex.quote(guest)}", timeout=10.0)
        self._guest_at = cwd

    def _guest_astray(self) -> bool:
        """Whether the guest shell may stand somewhere other than the
        host fs's cwd, where the next call starts."""
        try:
            return self._require_ctx().fs.getcwd() != self._guest_at
        except Exception:
            return False

    def _follow_host_cwd(self) -> str:
        """The line that starts a shell exec in the host fs's cwd, where
        the call starts, when the guest shell may stand elsewhere: a
        ``cd`` the host could not follow (into a directory made in the
        same call, which reaches the host only once it holds a file)
        leaves it there. ``""`` when the guest is already in step."""
        if not self._guest_astray():
            return ""
        guest = self._host_to_guest(self._require_ctx().fs.getcwd())
        if guest is None:
            return ""
        return f"cd {shlex.quote(guest)} || exit 1\n"

    def guest_to_host(self, guest_path: str) -> str | None:
        """A guest-absolute path to its host-absolute twin (the ws-git
        verb handler's cwd and absolute argv spellings).

        Same math as the cwd mirror below: guest <work>/x rides the
        host root as <root>/x. ``None`` when the path is outside the
        workspace — callers pass those through unchanged, and the
        provider then refuses them as unknown, honestly, instead of
        the mapping guessing.
        """
        work = self._work
        if work:
            # Path-boundary containment: a sibling sharing the string
            # prefix (/workspace-other vs /workspace) is outside, not
            # an in-workspace path with a funny first component.
            boundary = work if work.endswith("/") else work + "/"
            if guest_path != work and not guest_path.startswith(boundary):
                # A real shell reports resolved paths; the configured
                # workspace may ride a symlink (macOS /var -> /private/var).
                work = os.path.realpath(work)
                boundary = work if work.endswith("/") else work + "/"
            if guest_path == work or guest_path.startswith(boundary):
                rel = guest_path[len(work) :].lstrip("/")
                base = self._ws_root
                return f"{base}/{rel}" if rel else (base or "/")
        return None

    #: The spelling this mapper had before the Executor contract named
    #: it, kept so an existing caller reaching for it still lands here.
    _guest_to_host = guest_to_host

    def _host_to_guest(self, host_path: str) -> str | None:
        """The inverse mapping (the ws-curl ``-o`` write-back): a
        host-absolute workspace path to its guest-absolute twin.
        ``None`` outside the workspace root."""
        base = self._ws_root
        work = self._work
        if not work:
            return None
        if base:
            if host_path == base:
                return work
            boundary = base if base.endswith("/") else base + "/"
            if not host_path.startswith(boundary):
                return None
            rel = host_path[len(boundary) :]
        else:
            if host_path == "/":
                return work
            if not host_path.startswith("/"):
                return None
            rel = host_path[1:]
        if not rel:
            return work
        sep = "" if work.endswith("/") else "/"
        return f"{work}{sep}{rel}"

    def _note_guest_cwd(self, guest_cwd: str | None) -> str | None:
        """Where a shell call left the guest shell, as a host path, or
        ``None`` outside the workspace: the call's ``result.cwd``, and
        what the next call compares with where it starts. The host fs
        does not follow: a directory made in the call may not reach it
        until it holds a file, and the next call starts at the host's
        cwd whatever this was."""
        host = self.guest_to_host(guest_cwd) if guest_cwd and self._work else None
        self._guest_at = host
        return host
