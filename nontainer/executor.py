"""Executor: the execution seam.

nontainer separates two contracts that most sandboxes weld together:

1. ``WorkspaceProvider`` (protocol.py) — where state LIVES: fs + kv +
   versioning verbs.
2. ``Executor`` (here) — how code RUNS against that state: the python
   sandbox, the shell, worker lifecycle, result rendering.

Today there is one implementation. :class:`LocalExecutor` is the
in-process sandtrap + termish wiring that used to live inside
``Workspace`` — moved, not rewritten. The seam exists for a second
implementation: a real machine (subprocess, microVM) that materializes
the workspace tree, runs real bash / real python against it, and hands
back a diff of what changed. Because nontainer uses a script model —
no resident interpreter state; persistence lives in cache + files —
the machine is stateless between calls, so swapping it never touches
the versioning semantics (commit per call, fork, checkout), which
were always properties of the state layer.

The split of responsibilities:

- **Executor-side**: sandbox/policy construction, worker lifecycle,
  namespace assembly (inputs, host-object bridging, cache injection),
  shell interpretation, and observation rendering (budget-aware prints,
  truncation) — rendering sits executor-side because a remote executor
  must render where the printed objects live.
- **Workspace-side**: the single-writer lock, the commit flow, the
  cache layer's key rules, apps dispatch. Executors
  never commit; they produce results (and, remotely, diffs) for
  the workspace to commit.

Error taxonomy (stage-1 shape):

- Failure of the AGENT'S code is a result, never a host exception:
  ``PythonResult.error`` carries the rendered traceback — timeout /
  tick / memory kills included — and shell failure is an exit code.
- Failure of the EXECUTOR ITSELF (bad construction config, a crashed
  worker) raises. One informal family today (sandtrap/termish's own
  exceptions); a remote transport will formalize it — guest crash and
  lost connection must stay distinguishable from agent bugs.

Concurrency: executors inherit the workspace's single-writer model —
mutating calls arrive serialized under ``Workspace.lock``. The one
sanctioned concurrent path is ``exec_python(view=...)`` under frozen
app serving, which dispatches WITHOUT the workspace lock — an
executor must make that safe its own way: ``LocalExecutor`` gives each
concurrent view call a sandbox of its own, checked out from
:class:`_ViewWorkerPool` under process/kernel isolation and minted
per-call in-process; an executor multiplexing one transport
(``DudExecutor``'s single session channel) must serialize internally.
"""

from __future__ import annotations

import pickle
import threading
import time
import warnings
from collections.abc import Callable, Collection, Mapping, MutableMapping
from contextlib import contextmanager, nullcontext
from types import ModuleType
from typing import Any, Literal

from .cache import Cache
from .errors import NotSupportedError, WorkerSetupError, WorkspaceError
from .host_objects import HostObject, _by_value, _stubbed, _typed, _value

# The contract itself lives in protocol.py, next to WorkspaceProvider,
# so an implementer reads one file and nothing has to import this
# module (and with it sandtrap and termish) to type-check against the
# seam. Re-exported here because this is where the seam is documented
# and where every implementation imports it from.
from .protocol import (
    DrainResult,
    ExecutionContext,
    Executor,
    HarvestLost,
    StagedDiff,
    ViewSpec,
    _EntryView,
    clear_way,
    keep_names,
)
from .remote import Host, Local, build
from .values import copy as copy_value

# Config/result types (and traceback rendering) stay in the workspace
# package: they are the public vocabulary both sides of the seam speak.
# The import is one-way — the workspace only imports this module lazily.
from .workspace import (
    ModuleGrant,
    PythonConfig,
    PythonResult,
    SetupEvent,
    TerminalResult,
    _name_script,
    _render_error,
)

__all__ = [
    "ExecutionContext",
    "Executor",
    "HarvestLost",
    "LocalExecutor",
    "StagedDiff",
    "ViewSpec",
    "_apply_diff",
]


def _apply_diff(
    fs: Any, writes: Mapping[str, bytes], deletes: tuple[str, ...] | list[str]
) -> None:
    """Land a write/delete harvest on a workspace fs (parents created,
    missing deletes tolerated) — the single absorption loop shared by
    the workspace (``StagedDiff`` staging) and remote executors
    (mutating-view write-through), so the two paths can't drift.

    Deletes land first: a harvest that swapped a file for a directory
    (or back) deletes what stands in the way of its writes, and a file
    written where only emptied directories are left clears them
    (:func:`~nontainer.protocol.clear_way`)."""
    from pathlib import PurePosixPath

    for rel in deletes:
        try:
            fs.remove("/" + rel.lstrip("/"))
        except Exception:
            pass  # already gone (e.g. parent dir removed first)
    for rel, data in writes.items():
        path = "/" + rel.lstrip("/")
        clear_way(fs, path)
        # PurePosixPath: workspace paths are POSIX regardless of host OS
        parent = str(PurePosixPath(path).parent)
        if parent not in (".", "/", ""):
            fs.makedirs(parent, exist_ok=True)
        fs.write(path, data)


class _ReadOnlyCache(MutableMapping):
    """Read-only cache view for a read-only handler: a GET, a published
    app's, or any under ``AppsConfig.readonly_handlers``.

    MutableMapping so derived mutators (pop, clear, update, setdefault)
    route through ``__setitem__``/``__delitem__`` and raise
    ``PermissionError`` rather than ``AttributeError``. (Moved here from
    apps.dispatch: the executor now owns read-only-view construction.)
    """

    def __init__(self, cache: Mapping) -> None:
        self._cache = cache

    def __getitem__(self, key: str) -> Any:
        return self._cache[key]

    def __iter__(self):
        return iter(self._cache)

    def __len__(self) -> int:
        return len(self._cache)

    def __contains__(self, key: object) -> bool:
        return key in self._cache

    def get(self, key: str, default: Any = None) -> Any:
        return self._cache.get(key, default)

    def __setitem__(self, key: str, value: Any) -> None:
        raise PermissionError("cache is read-only in this handler")

    def __delitem__(self, key: str) -> None:
        raise PermissionError("cache is read-only in this handler")


# ----------------------------------------------------------------------
# rendering / policy helpers
# ----------------------------------------------------------------------


#: The most one print's rendering may take, and the most prints rendered.
#: At the default observation they are what the observation asks for; a
#: larger observation is held to them, so what the renderings retain stays
#: bounded (about 2.5M characters) however large the observation is set.
_MAX_PER_PRINT = 16_000
_MAX_RENDERED_PRINTS = 160


def _print_rendering(max_observation: int) -> Any:
    """How the sandbox renders each print as it is made: up to half the
    observation for one print, so a single large value keeps its
    structure, and as many prints as the observation can show at the
    smallest share each (a print gets at least 200 characters), each
    held to its cap."""
    from sandtrap import PrintRendering

    return PrintRendering(
        per_print=min(_MAX_PER_PRINT, max(200, max_observation // 2)),
        limit=min(_MAX_RENDERED_PRINTS, max(1, max_observation // 200)),
    )


def _render_prints(rendered: list[str], count: int, budget: int) -> str:
    """Stdout rebuilt from the prints the sandbox rendered as they were
    made, within ``budget``.

    Each print gets an even share of the budget (floored so early
    prints stay legible when there are many), and one rendered longer
    than its share is cut there. ``count`` is every print made, so the
    elision says how many were left out, those never rendered included.
    Approximation caveat: print's sep/end kwargs aren't captured, so
    values join with a space and prints with newlines (the overwhelmingly
    common case).
    """
    per_print = max(200, budget // max(1, count))
    lines: list[str] = []
    used = 0
    for i, text in enumerate(rendered):
        if len(text) > per_print:
            text = text[: per_print - 3] + "..."
        if used + len(text) > budget:
            lines.append(f"[...{count - i} more print(s) elided]")
            break
        lines.append(text)
        used += len(text) + 1
    else:
        if count > len(rendered):
            lines.append(f"[...{count - len(rendered)} more print(s) elided]")
    return "\n".join(lines)


#: The most characters a script may print to stdout, or to stderr, for a pipe
#: or a file. It bounds what this process holds and is never a quiet cut: a
#: script that passes it fails.
MAX_SCRIPT_OUTPUT = 32_000_000


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def _truncate_ends(text: str, limit: int) -> tuple[str, bool]:
    """``text`` within ``limit``, keeping its start and its end.

    The start says what a run was doing and the end how it finished,
    where a head cut loses the second.
    """
    if len(text) <= limit:
        return text, False
    marker = f"\n... [{len(text)} characters, cut to {limit}] ...\n"
    if len(marker) >= limit:
        # no room to say what was cut: the start, within the limit
        return text[:limit], True
    room = limit - len(marker)
    head = room // 2
    tail = room - head
    return text[:head] + marker + (text[-tail:] if tail else ""), True


def _host_object_rpc_handler(obj: Any):
    """Parent-side dispatch for one bridged host object: the worker's
    proxy calls methods by name; the live object never crosses. Public
    methods only — the proxy can't reach dunders or privates."""

    def handler(method: str, args: tuple, kwargs: dict) -> Any:
        if method.startswith("_"):
            raise AttributeError(method)
        attr = getattr(obj, method)
        if not callable(attr):
            raise AttributeError(
                f"{method!r} is not a method (attribute reads don't cross "
                "the process-isolation bridge)"
            )
        return attr(*args, **kwargs)

    return handler


def _surface_kwargs(obj: Any) -> dict[str, Any]:
    """``methods``/``attributes`` for an ``RpcProxyMarker``.

    Declaring the surface is what lets the worker's proxy tell a method from a
    data attribute. Undeclared, it hands back a caller for every name, so
    ``obj.attr`` reads as None and ``obj.attr = x`` is silently lost.
    """
    from sandtrap import rpc_surface

    methods, attributes = rpc_surface(obj)
    return {"methods": methods, "attributes": attributes}


def _stub_for(name: str, entry: HostObject, bridged: bool) -> Any:
    """What code holds for a stubbed host object: its stub, built here
    around the object's contract in-process, or, under isolation, a
    marker the worker builds it from around a proxy to the host half
    (:class:`nontainer.remote.Host`)."""
    if not bridged:
        return build(name, entry.stub, Local(name, entry.obj, entry.methods))
    from sandtrap import RpcProxyMarker

    return RpcProxyMarker(
        target=f"host:{name}",
        wrapper="nontainer.remote:proxied",
        init_args=(name, entry.stub.__module__, entry.stub.__qualname__),
        methods=("call",),
        attributes=(),
    )


def _named_classes(cfg: PythonConfig) -> list[type]:
    """The classes a run must be able to name: the config's, then those
    the typed host data holds, then the stubs and the classes their
    host objects' results name."""
    found = list(cfg.classes)
    for entry in cfg.host_objects.values():
        if _typed(entry):
            found.extend(t for t in entry.spec.types if t not in found)
    for entry in cfg.host_objects.values():
        if _stubbed(entry):
            more = (entry.stub, *entry.methods.result_types())
            found.extend(t for t in more if t not in found)
    return found


def _refuse_memory_limit_in_process(cfg: PythonConfig) -> None:
    """Refuse, at open, a memory limit for code that runs in-process.

    sandtrap enforces the limit as ``RLIMIT_AS`` on the process the code
    runs in, and in-process that is the host: the cap lands on the whole
    host and every thread in it, and two executions that overlap can
    leave it there after both end. Only a worker can be given a limit of
    its own, so a limit without one is a promise this rung cannot keep.
    """
    if cfg.isolation != "none":
        return
    if cfg.policy is not None:
        limit, name = getattr(cfg.policy, "memory_limit", None), "policy.memory_limit"
    else:
        limit, name = cfg.memory_limit_mb, "memory_limit_mb"
    if limit is not None:
        raise NotSupportedError(
            f"{name}={limit} with isolation='none' would cap the whole host "
            "process, not the sandboxed code: the limit is set on the process "
            "the code runs in. Use isolation='process' or 'kernel' to run the "
            "code in a worker with a limit of its own."
        )


def _refuse_live_calls(cfg: PythonConfig, where: str) -> None:
    """Refuse, at open, a stubbed host object with a type with a live
    part in a signature: arguments and results cross by value, and
    only in-process can a live object do that."""
    for name, entry in cfg.host_objects.items():
        if not _stubbed(entry):
            continue
        live = entry.methods.live_parts()
        if live:
            raise ValueError(
                f"host object {name!r}: {live[0]} has a live part, so code "
                f"running {where} can't pass it by value; only data, bytes, "
                "tables and arrays cross"
            )


def _refuse_unnameable_classes(cfg: PythonConfig, where: str) -> None:
    """Refuse, at open, a class that can't be named from another
    process: one defined inside a function or in a script's
    ``__main__``. A run elsewhere imports each class by its module and
    name (or rebuilds the module from its source), and neither finds
    these."""
    for klass in _named_classes(cfg):
        if "<locals>" in klass.__qualname__:
            why = "is defined inside a function"
        elif klass.__module__ == "__main__":
            why = "is defined in __main__"
        else:
            continue
        raise ValueError(
            f"{klass.__qualname__} {why}, so code running {where} can't name "
            "it; define it at the top level of an importable module"
        )


HOST_MODULE = "host"
"""The module every execution can import the injected objects from.

A bare injected name is a REPL convenience: it is bound into the
program the executor runs — top-level ``run_python`` code and an app
handler — and a module that program imports gets none of it. The
import is the spelling that works at all three sites, so ``from host
import db`` is the contract and the bare names are sugar over it.

The name is therefore reserved: a host object, a module grant or a
workspace module called ``host`` would be shadowed by the module or
shadow it, with nothing said either way.
"""


def _refuse_async_host_methods(cfg: PythonConfig) -> None:
    """Refuse a host object with ``async`` methods, at open, on every
    rung alike.

    None of them can call one yet, and each failed its own way: in
    process, agent code got a bare coroutine object back, a value that
    looks like a result from a call that never ran; under process
    isolation the coroutine would not pickle; on the dud rung the codec
    could not carry it. One refusal here, naming the methods, before
    any code runs. The methods looked at are the public ones the
    transport would expose (``rpc_surface``). Detection is static, so a
    wrapped coroutine function not marked with
    ``inspect.markcoroutinefunction`` slips past.
    """
    import inspect

    from sandtrap import rpc_surface

    for name, entry in cfg.host_objects.items():
        if _by_value(entry):
            continue
        obj = _value(entry)
        methods, _ = rpc_surface(obj)
        found = [
            m
            for m in methods
            if inspect.iscoroutinefunction(getattr(obj, m, None))
            or inspect.isasyncgenfunction(getattr(obj, m, None))
        ]
        if found:
            raise ValueError(
                f"host object {name!r} has async methods ({', '.join(found)}); "
                "async host methods aren't supported yet. Expose sync methods "
                "instead (run the coroutine on your own loop, e.g. "
                "asyncio.run_coroutine_threadsafe(coro, loop).result()), or "
                "pass a sync facade."
            )


def _host_module_names(cfg: PythonConfig) -> list[str]:
    """What the ``host`` module holds: the host objects, the classes and
    the cache."""
    return [*cfg.host_objects, *(k.__name__ for k in cfg.classes), "cache"]


def _refuse_reserved_host_name(cfg: PythonConfig) -> None:
    """Refuse a config whose own names collide with the ``host`` module.

    Construction time, because both collisions are the embedder's: a
    host object named ``host`` would have to live inside the module
    named ``host``, and a module grant under that name is a second
    answer to ``import host``.
    """
    if HOST_MODULE in cfg.host_objects:
        raise ValueError(
            f"Reserved host object name: {HOST_MODULE!r} is the module the "
            "injected objects are imported from (`from host import db`) — "
            "rename yours."
        )
    for grant in flatten_grants(cfg):
        if cfg.subprocess and (grant.name or grant.module.__name__) == "subprocess":
            raise ValueError("Choose either a subprocess grant or subprocess=True")
        if (grant.name or grant.module.__name__) == HOST_MODULE:
            raise ValueError(
                f"Reserved module grant name: {HOST_MODULE!r} is the module "
                "the injected objects are imported from (`from host import "
                "db`) — grant yours under another name."
            )


def _refuse_shadowed_host_module(ctx: ExecutionContext) -> str | None:
    """The rendered error for a workspace ``host.py`` / ``host/``, or None.

    ``import host`` resolves the injected-objects module ahead of the
    workspace tree, so a file of that name in the tree never runs and
    nothing says why. Agent code writes these files, so this is an
    execution result rather than a raised exception — the agent renames
    the file and carries on.
    """
    root = "" if ctx.root == "/" else ctx.root.rstrip("/")
    for rel in (f"{HOST_MODULE}.py", HOST_MODULE):
        path = f"{root}/{rel}"
        try:
            if ctx.fs.exists(path):
                return (
                    f"ImportError: {path} shadows the module the injected "
                    "objects are imported from (`from host import db`). "
                    f"{HOST_MODULE!r} is reserved — rename it."
                )
        except OSError:
            continue
    return None


def flatten_grants(cfg: PythonConfig) -> list[ModuleGrant]:
    """Normalize ``cfg.modules`` to a flat ModuleGrant list: the stdlib
    set first (when enabled), then user entries — nested sequences
    (preset grant lists) flatten one level, bare modules wrap. A later
    registration of the same module name wins in sandtrap, so explicit
    user grants override the stdlib set's.

    Public and here rather than in ``presets``: presets BUILDS grant
    lists, while this reads a whole :class:`PythonConfig` the way the
    thing that registers the grants reads it. So it is the one honest
    answer to "what may this code import", and anything describing a
    sandbox from the outside — a tool primer naming the importable
    modules — asks it instead of re-deriving the rules and drifting.
    """
    from collections.abc import Sequence

    entries: list[ModuleType | ModuleGrant] = []
    if cfg.stdlib:
        from .presets import STDLIB

        entries.extend(STDLIB)
    for entry in cfg.modules:
        if isinstance(entry, (ModuleType, ModuleGrant)):
            entries.append(entry)
        elif isinstance(entry, Sequence) and not isinstance(entry, (str, bytes)):
            entries.extend(entry)
        else:
            raise TypeError(
                f"PythonConfig.modules entry {entry!r} is not a module, "
                "ModuleGrant, or sequence of them"
            )
    return [e if isinstance(e, ModuleGrant) else ModuleGrant(e) for e in entries]


def _past_deadline(deadline: float, duration: float) -> PythonResult:
    """The result of a view call ended at its ``ViewSpec.deadline``."""
    return PythonResult(
        stdout="",
        error=f"StDeadline: the call ran past its {deadline:g}s deadline and "
        "was stopped",
        duration=duration,
        deadline_exceeded=True,
    )


def _authoring(view: ViewSpec | None) -> bool:
    return view is None or isinstance(view, _EntryView)


def _view_key(view: ViewSpec) -> tuple:
    """A hashable identity for a view.

    ``ViewSpec`` is frozen but not reliably hashable: a caller may hand
    ``extra_classes`` a list (a frozen dataclass stores what it is
    given), which is why ``_build_sandbox``'s policy memo already
    coerces to a tuple. Same coercion, same reason — and the two keys
    differ on purpose: the policy memo keys only what the *policy*
    depends on, while a worker also embodies the fs/cache views.
    """
    return (
        _authoring(view),  # Workers also retain their subprocess RPC handlers.
        bool(view.readonly_fs),
        bool(view.readonly_cache),
        view.timeout,
        view.tick_limit,
        tuple(view.extra_classes),
        view.allow_method_overrides,
    )


def _worker_alive(sandbox: Any) -> bool:
    """Whether a process/kernel sandbox still has a live worker.

    Asked rather than left to the next ``exec()``, which would start a
    replacement worker lazily, mid-call. An unrecognized shape reads as
    dead: recycling a sandbox we can't vouch for is the worse error.
    """
    try:
        return bool(getattr(sandbox, "worker_alive", False))
    except Exception:
        return False


def _shutdown_quietly(sandbox: Any) -> None:
    """Reap a worker, best-effort — teardown must never raise into a
    request path or into ``close()``."""
    shutdown = getattr(sandbox, "shutdown", None)
    if callable(shutdown):
        try:
            shutdown()
        except Exception:
            pass


class _TreeLedger:
    """Every supervised sandbox an executor built, until its workers'
    process trees are confirmed gone, and what the confirmed ones came to.

    A sandbox enters at :meth:`track`, when it is built, and is retired
    once nothing will use it again: a view worker reaped or a transient
    one done, the session sandbox at close. A retired sandbox is settled
    as soon as its supervisors have reported, checked without waiting
    each time a sandbox is tracked or retired, so a long-lived executor
    serving many view calls does not keep every sandbox it ever built.
    :meth:`drain` waits for the rest.

    Once :meth:`close` is called it takes no more sandboxes, so a drain
    after it covers every sandbox the executor can still start a worker
    on: one tracked in time is drained with the rest, and a drained
    sandbox starts no worker.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # One thread drains sandboxes at a time: a sandbox's drain is not
        # made to be called from two at once.
        self._settling = threading.Lock()
        self._open: list[Any] = []
        self._retired: list[Any] = []
        self._workers = self._helpers = self._killed = 0
        self._lost = False
        self._closed = False

    def track(self, sandbox: Any) -> bool:
        """Account for a sandbox just built, before any worker starts on
        it. False once the ledger is closed: the sandbox must not be
        used, since no drain would cover it."""
        with self._lock:
            if self._closed:
                return False
            self._open.append(sandbox)
        self._settle_retired()
        return True

    def close(self) -> None:
        """Take no more sandboxes."""
        with self._lock:
            self._closed = True

    def retire(self, sandbox: Any) -> None:
        """Note that nothing will execute on ``sandbox`` again; draining it
        ends it, so only such a sandbox is ever drained before the end."""
        with self._lock:
            if any(open_ is sandbox for open_ in self._open) and not any(
                retired is sandbox for retired in self._retired
            ):
                self._retired.append(sandbox)
        self._settle_retired()

    def drain(self, timeout: float) -> DrainResult:
        """Drain every sandbox not yet settled, within ``timeout``
        seconds in all."""
        deadline = time.monotonic() + timeout
        with self._settling:
            with self._lock:
                pending = list(self._open)
            for sandbox in pending:
                self._settle(sandbox, max(deadline - time.monotonic(), 0.0))
        with self._lock:
            if self._lost:
                status = "lost_contact"
            elif self._open:
                status = "timed_out"
            else:
                status = "confirmed"
            return DrainResult(
                status,
                workers=self._workers,
                helpers=self._helpers,
                killed=self._killed,
            )

    def _settle_retired(self) -> None:
        # Opportunistic: whoever is already settling covers these, or the
        # next track or retire does.
        if not self._settling.acquire(blocking=False):
            return
        try:
            with self._lock:
                retired = list(self._retired)
            for sandbox in retired:
                self._settle(sandbox, 0.0)
        finally:
            self._settling.release()

    def _settle(self, sandbox: Any, timeout: float) -> None:
        try:
            result = sandbox.drain(timeout=timeout)
        except Exception:
            return  # still open: the final drain asks again
        if result.status == "timed_out":
            return
        with self._lock:
            if not any(open_ is sandbox for open_ in self._open):
                return
            self._open = [open_ for open_ in self._open if open_ is not sandbox]
            self._retired = [r for r in self._retired if r is not sandbox]
            # A sandbox's counts cover its confirmed trees, so they are
            # taken once, when it settles either way.
            self._workers += result.workers
            self._helpers += result.helpers
            self._killed += result.killed
            if result.status != "confirmed":
                self._lost = True


class _NotPoolable(Exception):
    """Internal signal: ``build()`` produced a sandbox with no worker
    (``isolation="none"``), so there is nothing to keep resident."""

    def __init__(self, sandbox: Any) -> None:
        super().__init__("sandbox has no worker to pool")
        self.sandbox = sandbox


class _ViewWorkerPool:
    """Resident workers for ``exec_python(view=...)`` under
    process/kernel isolation.

    **This is a cost amortizer. It is no longer a safety mechanism** —
    read that before concluding it can be deleted.

    It began as one. A view sandbox was minted and reaped per call, so
    every app handler dispatch cost one ``fork()`` from whatever the
    host looked like at that moment; under live serving that host is an
    ASGI server dispatching through ``anyio.to_thread``, and forking a
    multi-threaded process can hand the child a lock held by a thread
    that doesn't exist in it — the child then *hangs* rather than
    crashing (sandtrap#38). sandtrap >= 0.3 forks workers from a
    forkserver broker instead, so that hazard is gone at its source and
    this pool no longer stands between anyone and a deadlock.

    What kept it worth having is the other half, which got *worse* in
    the same change. A per-call worker used to be a copy-on-write fork
    of a host that already had the stack imported: nearly free, with
    near-zero private memory. A forkserver worker re-imports the granted
    modules instead — cheap for a stdlib policy, but slow and heavy once
    pandas/numpy/plotly are granted. Forkserver made worker creation
    safe and far more expensive, and the pool was already here when the
    bill arrived.

    Checkout is exclusive. One exec at a time per sandbox is sandtrap's
    contract (undocumented, but structural: ``exec`` writes and reads
    one pipe, with no lock of its own), so two threads sharing a worker
    would interleave messages on it.

    Saturation mints a transient sandbox rather than queueing. A caller
    already inside a request has no deadline to give us, so blocking
    would trade a latency problem for an availability one.

    Two distinct numbers follow, and they are easy to conflate:

    - **Peak** workers is set by concurrency, not by ``size``. N
      concurrent view calls means N workers alive at once either way —
      ``size`` pooled, the rest transient. So this cap does not bound
      the memory a burst can reach.
    - **Resident** workers is ``min(N, size)`` after a burst:
      transients are reaped when their call ends, pooled ones are kept.
      Left alone, the cap is a floor that fills and stays filled rather
      than a ceiling that drains.

    Bound concurrent view traffic at your own edge if the peak matters;
    nontainer deliberately doesn't, because deciding what to do instead
    of running (503, queue, shed) needs to know what kind of request it
    is, and only the embedder does.

    **Idle workers expire only when asked.** :meth:`reap_idle` closes
    every idle worker that has sat unused for ``max_age`` seconds, and
    the embedder schedules it. Expiring lazily at checkout would fire
    only under traffic, and the memory worth reclaiming is the memory
    held while nothing is happening; a timer thread of our own would
    make every executor pay for a policy only the embedder can set.
    Reaping loses nothing the contract offers — each view call is a
    fresh execution, so a rebuilt worker costs its start and nothing
    else. Checkout is LIFO, so under light traffic the same worker
    stays hot while the rest age out.

    **Reuse is visible to handler code.** A pooled worker keeps its
    process state between calls: ``sys.modules``, module globals, and
    anything a handler mutated through a granted module outlive the
    request that did it, where a per-call fork gave each request a
    pristine copy-on-write view. The blast radius is one workspace —
    a pool belongs to one ``LocalExecutor``, and distinct sessions
    resolve to distinct executors — so this is state shared between
    handlers of a single app, all authored together. Set
    ``PythonConfig.warm_view_workers=0`` for the old per-call semantics.
    """

    def __init__(
        self,
        size: int,
        *,
        enabled: bool,
        clock: Callable[[], float] = time.monotonic,
        retire: Callable[[Any], None] | None = None,
    ) -> None:
        self._size = size if enabled else 0
        self._lock = threading.Lock()
        # Told of each sandbox the pool is done with, once it is shut down.
        self._retire = retire
        # Monotonic, so a wall-clock step never makes a worker look
        # older or younger than it is.
        self._clock = clock
        # Each idle worker with the moment it went idle, in release
        # order: checkout pops from the end, so the front holds the
        # workers that have waited longest.
        self._idle: dict[tuple, list[tuple[Any, float]]] = {}
        # Live count includes checked-out workers, so the cap bounds
        # RESIDENT processes rather than idle ones.
        self._live: dict[tuple, int] = {}
        self._closed = False

    @property
    def enabled(self) -> bool:
        return self._size > 0

    @contextmanager
    def checkout(self, view: ViewSpec, build: Callable[[bool], Any]):
        """Yield a sandbox ready to ``exec``, whatever its provenance.

        **The way to use this pool.** :meth:`acquire` and :meth:`release`
        are the bookkeeping primitives underneath; they hand back a
        ``pooled`` flag that decides whether the CALLER must enter the
        sandbox, reap it, and hand it back — three obligations that
        differ per branch and are silently wrong if mixed up. Handing a
        transient to ``release`` puts it in the idle set, pushing
        residency past the cap.

        Here that is unrepresentable: pooled workers are released, own
        workers are entered and reaped, and in-process sandboxes (which
        have no worker at all) are simply yielded.
        """
        sandbox, pooled = self.acquire(view, build)
        if pooled:
            try:
                yield sandbox
            finally:
                # Even when exec raised: an executor-level failure (crashed
                # worker, lost connection) must free the slot, and release()
                # reaps rather than recycles a worker that didn't survive.
                self.release(view, sandbox)
            return
        own_worker = callable(getattr(sandbox, "shutdown", None)) and hasattr(
            sandbox, "__enter__"
        )
        if own_worker:
            try:
                with sandbox:
                    yield sandbox
            finally:
                if self._retire is not None:
                    self._retire(sandbox)
        else:
            yield sandbox

    def acquire(self, view: ViewSpec, build: Callable[[bool], Any]) -> tuple[Any, bool]:
        """Check out a worker for ``view``, or build a transient sandbox.

        Prefer :meth:`checkout`, which owns the lifecycle for both cases.
        This is the primitive: it returns ``(sandbox, pooled)``, where a
        pooled sandbox is already entered and must be handed back to
        :meth:`release`, and a transient one is the caller's to enter and
        reap. Only a POOLED sandbox may be released. ``build`` is told
        which the sandbox it builds will be.
        """
        if self._size <= 0 or self._closed:
            return build(False), False

        key = _view_key(view)
        with self._lock:
            idle = self._idle.get(key)
            while idle:
                sandbox, _ = idle.pop()
                if _worker_alive(sandbox):
                    return sandbox, True
                # A worker that died between calls (crash, OOM, seccomp
                # kill, or the unresponsive-worker kill) frees its slot.
                self._live[key] -= 1
                self._reap(sandbox)
            if self._live.get(key, 0) >= self._size:
                return build(False), False
            self._live[key] = self._live.get(key, 0) + 1
        return self._start_reserved(key, build)

    def _start_reserved(
        self, key: tuple, build: Callable[[bool], Any]
    ) -> tuple[Any, bool]:
        """Build and start a worker for a slot already reserved under
        ``key``, giving the slot back if it can't be pooled or fails to
        start."""
        # Fork outside the lock: a concurrent checkout of an idle worker
        # must not queue behind someone else's worker start.
        try:
            sandbox = build(True)
            enter = getattr(sandbox, "__enter__", None)
            if not callable(getattr(sandbox, "shutdown", None)) or enter is None:
                # No worker to pool (in-process sandbox): hand it back as
                # transient and release the reservation.
                raise _NotPoolable(sandbox)
            enter()
        except _NotPoolable as unpoolable:
            self._unreserve(key)
            return unpoolable.sandbox, False
        except BaseException:
            self._unreserve(key)
            raise
        return sandbox, True

    def _unreserve(self, key: tuple) -> None:
        """Give back a slot reserved under ``key``. A :meth:`close` since
        the reservation cleared every count, and there is none to give
        back: the failure that brought us here is what the caller sees."""
        with self._lock:
            if key in self._live:
                self._live[key] -= 1

    def fill(self, view: ViewSpec, build: Callable[[bool], Any]) -> int:
        """Start workers for ``view`` until it holds as many as the pool
        keeps, leaving each idle; returns how many it started.

        Workers checked out count toward the cap and are not waited for.
        A worker that fails to start gives its slot back and the failure
        propagates, with the ones already started kept.
        """
        if self._size <= 0:
            return 0
        key = _view_key(view)
        started = 0
        while True:
            with self._lock:
                if self._closed or self._live.get(key, 0) >= self._size:
                    return started
                self._live[key] = self._live.get(key, 0) + 1
            sandbox, pooled = self._start_reserved(key, build)
            if not pooled:  # in-process: nothing to keep warm
                return started
            self.release(view, sandbox)
            started += 1

    def release(self, view: ViewSpec, sandbox: Any) -> None:
        """Return a checked-out worker. Dead or post-close workers are
        reaped instead of recycled."""
        key = _view_key(view)
        alive = _worker_alive(sandbox)
        with self._lock:
            if alive and not self._closed:
                self._idle.setdefault(key, []).append((sandbox, self._clock()))
                return
            self._live[key] = self._live.get(key, 1) - 1
        self._reap(sandbox)

    def _reap(self, sandbox: Any) -> None:
        _shutdown_quietly(sandbox)
        if self._retire is not None:
            self._retire(sandbox)

    def close(self) -> None:
        """Reap every idle worker. Workers still checked out are reaped
        by their own :meth:`release` — the flag makes that terminal."""
        with self._lock:
            self._closed = True
            idle = [sb for group in self._idle.values() for sb, _ in group]
            self._idle.clear()
            self._live.clear()
        for sandbox in idle:
            self._reap(sandbox)

    def reap_idle(self, max_age: float) -> int:
        """Close every idle worker unused for at least ``max_age``
        seconds; returns how many were closed.

        Checked-out workers are never touched: only the idle set is
        read, and a worker leaves it the moment a checkout takes it.
        Each reaped worker gives its slot back, so the next call for
        that view builds a fresh one. A view left with no workers at
        all drops out of the bookkeeping entirely. ``max_age <= 0``
        reaps every idle worker.

        Workers are chosen under the lock and shut down outside it:
        a shutdown may wait seconds on a worker's exit, and a
        concurrent checkout must not queue behind that. A disabled or
        closed pool holds no idle workers and returns 0.
        """
        if self._size <= 0:
            return 0
        reaped: list[Any] = []
        with self._lock:
            if self._closed:
                return 0
            now = self._clock()
            for key in list(self._idle):
                keep: list[tuple[Any, float]] = []
                for sandbox, since in self._idle[key]:
                    if now - since >= max_age:
                        reaped.append(sandbox)
                        self._live[key] -= 1
                    else:
                        keep.append((sandbox, since))
                if keep:
                    self._idle[key] = keep
                else:
                    del self._idle[key]
                if self._live.get(key) == 0:
                    del self._live[key]
        for sandbox in reaped:
            self._reap(sandbox)
        return len(reaped)


# ----------------------------------------------------------------------
# the default implementation
# ----------------------------------------------------------------------


class LocalExecutor:
    """The in-process executor: sandtrap for python, termish for the
    shell, both over the workspace's monkeyfs-protocol filesystem.

    Writes land directly in the provider (monkeyfs/termish write
    through), so :meth:`diff`/:meth:`sync` are no-ops — atomicity and
    versioning are entirely the provider's staging + the workspace's
    commit flow. Lifecycle: under process/kernel isolation the
    sandbox forks a persistent worker at :meth:`open` and reaps it at
    :meth:`close`; view calls (apps' handler dispatch) draw resident
    workers from a :class:`_ViewWorkerPool` reaped at the same time,
    rather than forking one per call. :meth:`reap_idle` closes the idle
    ones sooner, when the embedder asks.
    """

    # termish takes the injected mapping directly (see exec_shell), so
    # apps' curl is a real command here.
    supports_commands = True

    # Nothing to ferry: the commands ARE reachable, and there is no
    # guest whose paths would need carrying across.
    supports_ws_verbs = False

    @property
    def view_deadline(self) -> bool:
        """Whether a view call can be held to ``ViewSpec.deadline``:
        under process or kernel isolation, where the call's worker is
        killed when it passes. In process the code runs in this process,
        where nothing can stop it."""
        ctx = self._ctx
        return ctx is not None and ctx.python_config.isolation != "none"

    def __init__(self) -> None:
        self._ctx: ExecutionContext | None = None
        # build_sandbox memoizes built policies per parameter set (the
        # registration loop is the expensive part); open() seeds the
        # memo with the default sandbox's build.
        self._policy_memo: dict[Any, Any] = {}
        self._sandbox: Any | None = None
        # Under process/kernel isolation the session sandbox's worker
        # starts on the first execution that needs it, not at open():
        # a workspace opened to read files, serve a snapshot or list
        # history never runs code, and should not hold a worker.
        self._session_lock = threading.Lock()
        self._session_started = False
        self._closed = False
        # Sized at open(), where the config is known. A pool that is
        # never opened is a pool that is never used, so an inert one is
        # the right default — close() must work regardless.
        self._pool = _ViewWorkerPool(0, enabled=False)
        # Under PythonConfig.supervise_tree, every sandbox built, until
        # its workers' trees are confirmed gone.
        self._trees = _TreeLedger()
        # The sandboxes executing now, per call, for interrupt().
        self._running: dict[object, Any] = {}
        self._running_lock = threading.Lock()

    # -- lifecycle -------------------------------------------------------

    def open(self, context: ExecutionContext) -> None:
        self._ctx = context
        cfg = context.python_config
        _refuse_reserved_host_name(cfg)
        _refuse_async_host_methods(cfg)
        _refuse_memory_limit_in_process(cfg)
        if cfg.worker_setup is not None and cfg.isolation == "none":
            raise NotSupportedError(
                "worker_setup prepares a worker, and isolation='none' runs code "
                "in this process: there is no worker, and the setup would "
                "change the host's own modules, which every workspace shares. "
                "Use isolation='process' or 'kernel', or prepare the host "
                "yourself."
            )
        if cfg.supervise_tree and cfg.isolation == "none":
            raise NotSupportedError(
                "supervise_tree accounts for the processes a worker starts, and "
                "isolation='none' runs code in this process: what it starts is "
                "this process's own. Use isolation='process' or 'kernel'."
            )
        if cfg.isolation != "none":
            _refuse_unnameable_classes(cfg, "in a worker process")
            _refuse_live_calls(cfg, "in a worker process")
        self._sandbox = self._build_sandbox()
        # View calls keep resident workers instead of forking per call.
        # Pooling only means anything where a call would otherwise fork:
        # an in-process view sandbox costs no worker at all.
        self._pool = _ViewWorkerPool(
            cfg.warm_view_workers,
            enabled=cfg.isolation != "none",
            retire=self._trees.retire if cfg.supervise_tree else None,
        )
        # The sandbox and its policy are built here, so a bad config
        # still fails at open. Its worker (process/kernel isolation)
        # starts on first use: see _session_sandbox and warm().

    def _session_sandbox(self) -> Any:
        """The session sandbox, its worker started if it has one and has
        not started yet. One worker however many first calls race here:
        exec_python is safe to call concurrently."""
        if self._require_ctx().python_config.isolation == "none":
            self._check_open()
            return self._sandbox  # in-process: no worker to start
        if not self._session_started:
            with self._session_lock:
                if self._closed:
                    raise RuntimeError("LocalExecutor is closed")
                if not self._session_started:
                    self._sandbox.__enter__()
                    self._session_started = True
        return self._sandbox

    def warm(self) -> None:
        """Start the session worker now rather than at the first
        execution, for a host that wants that latency paid up front.
        Idempotent, safe from any thread, and a no-op where there is
        nothing to start: in-process isolation, and an executor not yet
        open or already closed. A warm that loses a race with close()
        is the last case, so it checks under the lock close() takes;
        an execution after close still raises, as it should."""
        ctx = self._ctx
        if ctx is None or ctx.python_config.isolation == "none":
            return
        with self._session_lock:
            if self._closed or self._session_started:
                return
            self._sandbox.__enter__()
            self._session_started = True

    def warm_view(self, view: ViewSpec) -> int:
        """Start the workers ``view`` keeps warm now, rather than at the
        calls that would need them; returns how many it started.

        Fills the view's pool to ``PythonConfig.warm_view_workers``, each
        worker started (and prepared, with ``worker_setup``) and left
        idle, so the first calls for that view find one ready. Only kept
        workers can be warmed: a call past the cap still gets a transient
        one. Raises :class:`~nontainer.errors.WorkerSetupError` if a
        setup fails, with the workers already started kept. ``0`` where
        there is nothing to warm: in-process isolation, a pool of size
        0, or an executor not yet open or already closed."""
        ctx = self._ctx
        if ctx is None or self._closed or ctx.python_config.isolation == "none":
            return 0
        return self._pool.fill(
            view, lambda pooled: self._build_sandbox(view, pooled=pooled)
        )

    def _check_open(self) -> None:
        """Refuse an execution once the executor is closed, whichever path
        it takes: nothing runs after :meth:`close` or :meth:`drain`."""
        if self._closed:
            raise RuntimeError("LocalExecutor is closed")

    def close(self) -> None:
        # First, so a view sandbox built from here on is refused rather
        # than started where no drain would cover it. A session worker
        # start already under way finishes before the lock below is ours,
        # and is shut down with the rest.
        self._closed = True
        self._trees.close()
        self._pool.close()  # best-effort internally
        with self._session_lock:
            started, self._session_started = self._session_started, False
        shutdown = getattr(self._sandbox, "shutdown", None)
        if started and callable(shutdown):  # process/kernel worker
            try:
                shutdown()
            except Exception:
                pass  # best-effort by contract: the provider closes next
        if self._ctx is not None and self._ctx.python_config.supervise_tree:
            self._trees.retire(self._sandbox)

    def drain(self, timeout: float = 10.0) -> DrainResult:
        """Close, then wait up to ``timeout`` seconds for confirmation
        that every process this executor's workers started is gone: the
        session worker and every view worker, pooled or transient,
        including those reaped or replaced along the way. See
        ``Runtime.drain``.

        ``"unsupported"`` without ``PythonConfig.supervise_tree``, and
        ``"confirmed"`` on an executor never opened, which ran nothing.
        Safe to call again: it waits on whatever is still unsettled.
        """
        self.close()
        ctx = self._ctx
        if ctx is None:
            return DrainResult("confirmed")
        if not ctx.python_config.supervise_tree:
            return DrainResult("unsupported")
        return self._trees.drain(timeout)

    def reap_idle(self, max_age: float) -> int:
        """Close view workers idle for at least ``max_age`` seconds;
        returns how many were closed.

        Only the view pool is reaped. The session worker, which serves
        ``run_python``, is held from its first use (or :meth:`warm`) to
        :meth:`close` and is not touched. Safe to call from any thread at any time,
        before :meth:`open` and after :meth:`close` included, where
        there is nothing to reap.
        """
        return self._pool.reap_idle(max_age)

    def interrupt(self, *, grace: float | None = None) -> bool:
        """Cancel every sandbox executing now: each stops with
        ``StCancelled`` at its next checkpoint, or under process or kernel
        isolation has its worker killed ``grace`` seconds later. Returns
        whether any was executing. See ``Runtime.interrupt``."""
        options: dict[str, Any] = {}
        ctx = self._ctx
        if grace is not None and ctx and ctx.python_config.isolation != "none":
            options["grace"] = grace  # in process there is no worker to kill
        # Under the lock: a call leaves `_running` before its sandbox goes
        # back to the pool, so every one cancelled here still belongs to
        # the call it was running, not to one that picked it up since.
        with self._running_lock:
            for sb in self._running.values():
                sb.cancel(**options)
            return bool(self._running)

    def guest_to_host(self, guest_path: str) -> str | None:
        """Always ``None``: execution is in-process, so a path has one
        spelling and there is nothing to map back."""
        return None

    # -- python ----------------------------------------------------------

    def _build_sandbox(
        self, view: ViewSpec | None = None, *, pooled: bool = True
    ) -> Any:
        """Build a sandtrap sandbox for the executor's standard
        environment (``view=None``, the long-lived default built at
        :meth:`open`) or for a per-call restricted view (apps handler
        dispatch). Handlers inherit the workspace isolation (the
        symmetry rule) — a view never overrides it.

        The built ``Policy`` is memoized per ``(timeout, tick_limit,
        extra_classes, allow_method_overrides)``. Registration is expensive,
        and the config is frozen, so a fresh sandbox per handler call is
        cheap (a COW worker fork over a memoized policy). The memo is
        race-tolerant: a duplicate build is wasted work, not corruption.
        Read-only fs/cache views are realized here — ``ReadOnlyFS`` and
        the ro cache rpc handler — so the returned sandbox refuses
        writes on its own. A worker sandbox runs the config's
        ``worker_setup`` on each worker it starts; ``pooled`` says whether
        it is kept for later calls, for the setup's ``admit`` gate.

        Raises once the executor is closed: a view call after
        :meth:`close` or :meth:`drain` starts nothing."""
        from sandtrap import sandbox

        self._check_open()
        ctx = self._require_ctx()
        cfg = ctx.python_config
        timeout = view.timeout if view else None
        tick_limit = view.tick_limit if view else None
        extra_classes = tuple(view.extra_classes) if view else ()
        allow_method_overrides = bool(view and view.allow_method_overrides)
        captured = self._captured(view)
        key = (timeout, tick_limit, extra_classes, allow_method_overrides, captured)
        policy = self._policy_memo.get(key)
        if policy is None:
            policy = self._build_policy(
                timeout=timeout,
                tick_limit=tick_limit,
                extra_classes=extra_classes,
                allow_method_overrides=allow_method_overrides,
                max_stdout=captured,
            )
            self._policy_memo[key] = policy

        fs = ctx.fs
        if view is not None and view.readonly_fs:
            from monkeyfs import ReadOnlyFS

            fs = ReadOnlyFS(ctx.fs)

        # A read-only cache view is bridged to the worker via the rpc
        # handler here (the in-process case injects it in exec_python) —
        # both paths must agree on read-only-ness, keyed off the view.
        ro_cache = bool(view and view.readonly_cache and ctx.cache_enabled)
        rpc_handlers = None
        if cfg.isolation != "none":
            rpc_handlers = {}
            if cfg.subprocess and _authoring(view) and not ctx.frozen:
                from .virtual_process import TARGET, dispatch

                rpc_handlers[TARGET] = dispatch
            if ctx.cache_enabled:
                cache_obj = _ReadOnlyCache(Cache(ctx.kv)) if ro_cache else None
                rpc_handlers["cache"] = self._cache_rpc_handler(cache_obj)
            for name, entry in cfg.host_objects.items():
                if _stubbed(entry):
                    host = Host(name, entry.obj, entry.methods)
                    rpc_handlers[f"host:{name}"] = _host_object_rpc_handler(host)
                elif not _by_value(entry):
                    rpc_handlers[f"host:{name}"] = _host_object_rpc_handler(
                        _value(entry)
                    )

        built = sandbox(
            policy,
            isolation=cfg.isolation,
            mode="raw",
            filesystem=fs,
            rpc_handlers=rpc_handlers,
            # Each print rendered by reprobate as it is made, so oversized
            # stdout can be rebuilt within budget from structural
            # renderings (see _render_prints) rather than cut mid-token,
            # and without copying the printed values.
            render_prints=_print_rendering(ctx.max_observation),
            # the sandbox-level default; script surfaces (terminal
            # python, app handlers) override per-exec with echo="none"
            echo=cfg.echo,
            # Live host objects already stay parent-side behind RPC markers,
            # so process/kernel workers need no ambient host descriptors.
            close_fds=cfg.isolation != "none",
            # Ignored in-process. Process-wide and first-use-wins in
            # sandtrap, so the first workspace to start a worker decides
            # for the process — sandtrap warns when a later one asks for
            # a preload the running broker doesn't have.
            preload_grants=cfg.preload_grants,
            **(
                {"on_worker_start": self._worker_setup(view, pooled)}
                if cfg.isolation != "none" and cfg.worker_setup is not None
                else {}
            ),
            **(
                {"supervise_tree": True, "tree_grace": cfg.tree_grace}
                if cfg.supervise_tree
                else {}
            ),
        )
        # A close that began after the check above has closed the ledger
        # first, so a sandbox built across it is refused here, before any
        # worker starts on it.
        if cfg.supervise_tree and not self._trees.track(built):
            raise RuntimeError("LocalExecutor is closed")
        return built

    def _worker_setup(
        self, view: ViewSpec | None, pooled: bool
    ) -> Callable[[Any], None]:
        """The start hook that runs ``PythonConfig.worker_setup`` on each
        worker a sandbox starts, before any execution reaches it.

        Admitted through the setup's ``admit`` gate, given the namespace
        an execution on that worker gets, and cancellable by
        ``interrupt()`` like one. Raising fails the start: sandtrap kills
        the worker, and the next execution starts a fresh one."""
        setup = self._require_ctx().python_config.worker_setup
        assert setup is not None

        def prepare(sb: Any) -> None:
            event = SetupEvent(
                worker="session" if view is None else "view",
                view=view,
                pooled=pooled,
                generation=sb.generation,
            )
            gate = setup.admit(event) if setup.admit is not None else nullcontext()
            with gate:
                namespace: dict[str, Any] = {}
                host_module = self._bind_names(namespace, sb, view)
                call = object()
                with self._running_lock:
                    self._running[call] = sb
                try:
                    result = sb.exec(
                        setup.source,
                        namespace=namespace,
                        modules={HOST_MODULE: host_module},
                        echo="none",
                        keep=(),
                        timeout=setup.timeout,
                    )
                finally:
                    with self._running_lock:
                        del self._running[call]
            if result.error is not None:
                raise WorkerSetupError(
                    "worker_setup failed on a new "
                    f"{event.worker} worker:\n{_render_error(result.error)}"
                )

        return prepare

    @property
    def method_override_names(self) -> tuple[str, ...]:
        """Live resources whose methods ws-pytest can redirect in this executor."""
        cfg = self._require_ctx().python_config
        if cfg.policy is not None:
            # The supplied policy may also run ordinary code. Never opt it in.
            return ()
        return tuple(
            name for name, entry in cfg.host_objects.items() if not _by_value(entry)
        )

    def _captured(self, view: ViewSpec | None) -> int:
        """The most characters of stdout, and of stderr, an execution
        captures: longer output comes back cut and marked. A script's may
        go to a pipe, so the session's own executions keep all a script
        may print, one that imports ``call`` included. Another view's
        (a handler's, a test's) is only ever read, so a few observations'
        worth is enough: past one, it is rebuilt or cut anyway."""
        ctx = self._require_ctx()
        policy = ctx.python_config.policy
        if policy is not None:
            own = policy.max_stdout
            return MAX_SCRIPT_OUTPUT if own is None else min(own, MAX_SCRIPT_OUTPUT)
        shown = 4 * ctx.max_observation
        return max(shown, MAX_SCRIPT_OUTPUT) if _authoring(view) else shown

    def _build_policy(
        self,
        *,
        timeout: float | None,
        tick_limit: int | None,
        extra_classes: tuple[type, ...],
        allow_method_overrides: bool,
        max_stdout: int,
    ) -> Any:
        """One policy build: registration loop + extra classes + live
        host objects + the kernel-degradation warning."""
        from sandtrap import Policy

        ctx = self._require_ctx()
        cfg = ctx.python_config
        grants = flatten_grants(cfg)
        if cfg.policy is not None:
            # An embedder-supplied policy is theirs wholesale — including
            # module_root, which they must align with the workspace root
            # if they move it.
            policy = cfg.policy
        else:
            policy = Policy(
                timeout=timeout if timeout is not None else cfg.timeout,
                tick_limit=tick_limit if tick_limit is not None else cfg.tick_limit,
                memory_limit=cfg.memory_limit_mb,
                allow_network=cfg.network,
                # bounded where it is captured (see _captured), keeping
                # its start and its end
                max_stdout=max_stdout,
                stdout_keep="ends",
                # VFS imports resolve from the workspace root, so
                # `from helpers import x` finds <root>/helpers.py — the
                # same place agent open() sees it, and the same place a
                # VM guest resolves it from (parity across executors).
                module_root=ctx.root,
                **(
                    {"extra_module_roots": ctx.workspace._library_roots}
                    if ctx.workspace is not None and ctx.workspace._library_roots
                    else {}
                ),
                allow_exit=True,
            )
            for grant in grants:
                policy.module(
                    grant.module,
                    name=grant.name,
                    include=grant.include,
                    exclude=grant.exclude,
                    recursive=grant.recursive,
                    network_access=grant.network,
                    host_fs_access=grant.host_fs,
                )

        for klass in (*extra_classes, *cfg.classes):
            policy.cls(klass)

        # Live (non-plain-data) host objects need attribute-level policy —
        # but only in-process, where the real object is what lands in the
        # namespace. Under process/kernel isolation the agent holds an
        # RpcProxy instead, whose type is not the object's, so this
        # registration never matches it and gates nothing; the proxy's own
        # declared surface (RpcProxyMarker methods/attributes) is what applies
        # there. Registering anyway would only impose the policy's portability
        # requirements — a host object whose class is defined inside a
        # function could not be serialized — for no gating in return.
        # A stub is different: code holds the stub itself on every rung,
        # built in the worker under isolation, and it is importable there
        # (open refuses one that isn't), so it is registered everywhere.
        #
        # host_time: the timeout bounds the code, not the host it calls,
        # so time inside a host object's calls doesn't count against it.
        # A proxy's calls under isolation are the worker's RPCs, which
        # sandtrap already counts as host time. A stub's methods are the
        # sandbox's code and stay on the clock: only its calls through
        # ``remote`` are the host's, and ``remote`` counts those itself.
        for name, entry in cfg.host_objects.items():
            if _stubbed(entry):
                policy.cls(entry.stub, name=name)
            elif cfg.isolation == "none" and not _by_value(entry):
                policy.cls(type(_value(entry)), name=name, host_time=True)

        if allow_method_overrides and (names := self.method_override_names):
            policy.allow_method_overrides(*names, module=HOST_MODULE)

        # Loud construction-time warning when a kernel sandbox's policy
        # degrades a kernel restriction (seccomp/Landlock are monotonic).
        if cfg.isolation == "kernel":
            grants_network = cfg.network or any(g.network for g in grants)
            grants_host_fs = any(g.host_fs for g in grants)
            if grants_network or grants_host_fs:
                degraded = [
                    n
                    for n, on in (
                        ("network", grants_network),
                        ("host-fs", grants_host_fs),
                    )
                    if on
                ]
                warnings.warn(
                    f"isolation='kernel' with {'/'.join(degraded)} grant(s): "
                    "the corresponding kernel restriction is disabled for the "
                    "ENTIRE worker; only Python-level gating remains for it.",
                    RuntimeWarning,
                    stacklevel=4,
                )

        return policy

    def _cache_rpc_handler(
        self, cache: Any | None = None
    ) -> Callable[[str, tuple, dict], Any]:
        """RPC dispatch onto a parent-side live cache (the agex
        pattern) for process/kernel isolation. Default: the
        workspace's own cache; callers may hand in a view (apps pass
        their read-only wrapper) — its exceptions cross to the worker
        and re-raise at the call site."""
        if cache is None:
            cache = Cache(self._require_ctx().kv)

        def handler(method: str, args: tuple, kwargs: dict) -> Any:
            match method:
                case "getitem":
                    return cache[args[0]]
                case "setitem":
                    cache[args[0]] = args[1]
                    return None
                case "delitem":
                    del cache[args[0]]
                    return None
                case "iter":
                    return list(cache)
                case "len":
                    return len(cache)
                case "contains":
                    return args[0] in cache
                case _:
                    raise AttributeError(method)

        return handler

    def exec_python(
        self,
        code: str,
        *,
        inputs: Mapping[str, Any] | None = None,
        stdin: str | None = None,
        argv: list[str] | None = None,
        echo: Literal["none", "last", "all"] | None = None,
        view: ViewSpec | None = None,
        keep: Collection[str] | None = None,
        whole_output: bool = False,
    ) -> PythonResult:
        """See ``Workspace.exec_python`` (the documented extension
        surface, which delegates here) for the caller-facing contract."""
        from contextlib import ExitStack

        ctx = self._require_ctx()
        if ctx.python_config.subprocess and _authoring(view):
            from .virtual_process import require_outer

            require_outer(ctx.workspace, "Starting another Python script")
        # Counted from here, so a worker started for this call counts.
        taken = time.monotonic()
        deadline = view.deadline if view is not None else None
        if deadline is not None and not self.view_deadline:
            raise NotSupportedError(
                "ViewSpec.deadline needs a worker to kill, and under "
                "isolation='none' the code runs in this process, where "
                "nothing can stop it: use process or kernel isolation"
            )
        shadowed = _refuse_shadowed_host_module(ctx)
        if shadowed is not None:
            return PythonResult(stdout="", stderr="", error=shadowed)
        namespace: dict[str, Any] = {}

        for name, value in (inputs or {}).items():
            try:
                pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
            except Exception as exc:
                raise TypeError(
                    f"inputs[{name!r}] is not picklable data ({exc}). "
                    "inputs carry per-call data; live resources belong in "
                    "PythonConfig.host_objects."
                ) from exc
            namespace[name] = value

        # A view runs in a restricted sandbox (policy memoized); otherwise
        # the long-lived default built at open(). checkout() owns the
        # worker's whole lifecycle — warm, transient, or in-process — so
        # nothing here branches on where the sandbox came from.
        with ExitStack() as stack:
            if view is not None:
                sb = stack.enter_context(
                    self._pool.checkout(
                        view,
                        lambda pooled: self._build_sandbox(view, pooled=pooled),
                    )
                )
            else:
                sb = self._session_sandbox()

            host_module = self._bind_names(namespace, sb, view)
            modules = {HOST_MODULE: host_module}
            start = time.monotonic()
            options: dict[str, Any] = {}
            if ctx.python_config.subprocess and _authoring(view) and not ctx.frozen:
                from .virtual_process import authoring, environment

                modules["subprocess"] = stack.enter_context(authoring(ctx))
                options["environ"] = environment(ctx)
            if deadline is not None:
                left = deadline - (start - taken)
                if left <= 0:
                    # Starting the worker took the whole deadline. That
                    # can't be cut short, but the code needn't run, and a
                    # pooled worker is kept for the next call.
                    return _past_deadline(deadline, 0.0)
                options["deadline"] = left
            call = object()
            with self._running_lock:
                self._running[call] = sb
            try:
                exec_result = sb.exec(
                    code,
                    namespace=namespace,
                    modules=modules,
                    stdin=stdin,
                    argv=argv,
                    echo=echo,
                    # a worker leaves an unselected binding behind
                    # unpickled
                    keep=keep_names(keep),
                    **options,
                )
            finally:
                with self._running_lock:
                    del self._running[call]
            duration = time.monotonic() - start

        if deadline is not None:
            from sandtrap import StDeadline

            if isinstance(exec_result.error, StDeadline):
                # Its worker was killed, and it is reaped by now: the
                # pool takes no dead worker back.
                return _past_deadline(deadline, duration)

        error = (
            _render_error(exec_result.error) if exec_result.error is not None else None
        )
        if error is not None and argv and view is None:
            # argv means a script. A view's program is composed (ws-pytest
            # reads its frames back), and keeps the name it was given.
            error = _name_script(error, argv[0])

        # Filter the outgoing namespace: sandtrap already excludes
        # injected names; defensively drop modules and _-prefixed too.
        # An input `ui` is what the code adds its artifacts to, so it is
        # an output as well.
        given = set(namespace)
        if "ui" in (inputs or {}):
            given -= {"ui"} - {*_host_module_names(ctx.python_config)}
        out_ns = {
            k: v
            for k, v in exec_result.namespace.items()
            if not k.startswith("_")
            and not isinstance(v, ModuleType)
            and k not in given
        }

        if whole_output:
            stdout, stderr = exec_result.stdout, exec_result.stderr
            most = self._captured(view)
            lost = max(len(stdout), len(stderr)) > most
            if lost:
                cut = (
                    f"printed more than {most:,} characters, so its output is "
                    "incomplete. Write large results to a file with open()"
                )
                error = cut if error is None else f"{error.rstrip()}\n{cut}"
            return PythonResult(
                stdout=stdout,
                stderr=stderr,
                error=error,
                ticks=exec_result.ticks,
                duration=duration,
                truncated=lost,
                namespace=out_ns,
                exit_code=exec_result.exit_code,
            )

        raw_stdout = exec_result.stdout
        rendered = getattr(exec_result, "rendered_prints", None)
        if len(raw_stdout) > ctx.max_observation and rendered:
            # Oversized stdout with rendered prints: rebuild the view from
            # reprobate's structural renderings (hard budget, "...N more"
            # markers) instead of a mid-token cut.
            stdout = _render_prints(
                rendered, exec_result.print_count, ctx.max_observation
            )
            trunc_out = True
        else:
            # output that isn't prints (sys.stdout.write, a library's
            # logging): its start and its end, as the sandbox kept them
            stdout, trunc_out = _truncate_ends(raw_stdout, ctx.max_observation)
        stderr, trunc_err = _truncate_ends(exec_result.stderr, ctx.max_observation)
        return PythonResult(
            stdout=stdout,
            stderr=stderr,
            error=error,
            ticks=exec_result.ticks,
            duration=duration,
            truncated=trunc_out or trunc_err,
            namespace=out_ns,
            exit_code=exec_result.exit_code,
        )

    def _bind_names(
        self, namespace: dict[str, Any], sb: Any, view: ViewSpec | None
    ) -> dict[str, Any]:
        """Add what every execution on ``sb`` is given to ``namespace``:
        host objects, classes, a view's bindings and the cache. Returns
        the ``host`` module's attributes, built from the same values."""
        ctx = self._require_ctx()
        bridged = hasattr(sb, "_rpc_handlers")

        for name, entry in ctx.python_config.host_objects.items():
            obj = _value(entry)
            if _typed(entry) and not bridged:
                # data sent by value: each run its own copy, as a
                # worker's unpickled one is, so a change lasts the
                # run and never reaches the host's object
                obj = copy_value(obj)
            if _stubbed(entry):
                namespace[name] = _stub_for(name, entry, bridged)
            elif bridged and not _by_value(entry):
                from sandtrap import RpcProxyMarker

                # Methods RPC to the parent's live object; attribute READS
                # don't cross. Declare the object's surface so the worker's
                # proxy can SAY that — undeclared, it hands back a callable
                # for every name, so `obj.attr` reads as None and `obj.attr =
                # x` is silently lost. Older sandtrap ignores the extra
                # fields, so this degrades to the previous behaviour.
                namespace[name] = RpcProxyMarker(
                    target=f"host:{name}", **_surface_kwargs(obj)
                )
            else:
                namespace[name] = obj
        for klass in ctx.python_config.classes:
            namespace[klass.__name__] = klass
        # A view's bindings: one host object handed over under
        # another's name, before the host module is built from the
        # namespace, so the import and the bare name agree.
        # Every right-hand side is read from the names as they
        # were, so {"db": "testdb", "testdb": "db"} swaps the two.
        original = dict(namespace)
        for name, other in view.bind if view is not None else ():
            namespace[name] = original[other]

        # Cache injection mirrors _build_sandbox's rpc-handler choice:
        # a read-only view gets the read-only wrapper (in-process) or
        # the marker onto the ro rpc handler (bridged).
        ro_cache = bool(view and view.readonly_cache and ctx.cache_enabled)
        if ctx.cache_enabled:
            if not bridged:
                base = Cache(ctx.kv)
                namespace["cache"] = _ReadOnlyCache(base) if ro_cache else base
            else:
                from sandtrap import RpcProxyMarker

                # wrapper (imported in the worker) restores mapping
                # syntax — a bare RpcProxy can't serve cache[k]
                namespace["cache"] = RpcProxyMarker(
                    target="cache", wrapper="nontainer.cache:RemoteCache"
                )
        # The same values under a name code can import. Built from
        # the namespace rather than from the config, so the module's
        # attributes are whatever the namespace got: markers (which
        # sandtrap materializes as live proxies worker-side, exactly
        # as it does for the namespace) under bridged isolation, and
        # the view's own cache — the read-only one under a GET.
        # Handed to the exec rather than to the sandbox because host
        # objects differ per call and pooled workers outlive one.
        host_module = {
            name: namespace[name]
            for name in _host_module_names(ctx.python_config)
            if name in namespace
        }
        return host_module

    # -- shell -----------------------------------------------------------

    def exec_shell(self, script: str) -> TerminalResult:
        from termish import ParseError, TerminalError, execute

        from .schedule_terminal import pipefail, shown

        self._check_open()
        ctx = self._require_ctx()
        if ctx.python_config.subprocess:
            from .virtual_process import require_outer

            require_outer(ctx.workspace, "Starting another terminal")
        # Snapshot per call: command mutations of the env dict must not
        # leak across calls (termish shares the dict it is given).
        env = dict(ctx.shell_env or {})
        # termish refuses an unset variable, so $HOME needs a value: the
        # workspace root, unless the runtime's environment sets one.
        env.setdefault("HOME", ctx.root)
        try:
            output = execute(
                script, ctx.fs, commands=ctx.commands, env=env, pipefail=pipefail.get()
            )
            exit_code, stderr = 0, ""
        except ParseError as e:
            output, exit_code, stderr = "", 2, f"parse error: {e}"
        except TerminalError as e:
            # The exit code is the failing command's own (127 for
            # not-found, curl's 22). Its stderr is only what reached the
            # screen: the command's own diagnostic, named once, or ""
            # when it failed silently or its stderr was redirected
            # (2>&1 put it in the output already). Earlier failures the
            # script ran past are in the output, where they were shown.
            output, exit_code, stderr = (
                e.partial_output,
                e.exit_code,
                e.display_stderr,
            )

        # Cut for whoever reads it here, once the script is done with it.
        limit = shown(ctx.max_observation)
        stdout, trunc_out = _truncate_ends(output, limit)
        stderr, trunc_err = _truncate(stderr, limit)
        return TerminalResult(
            stdout=stdout,
            exit_code=exit_code,
            stderr=stderr,
            truncated=trunc_out or trunc_err,
        )

    # -- staging (no-ops: writes land in the provider directly) -----------

    def diff(self) -> StagedDiff | None:
        return None

    def sync(self) -> None:
        pass

    # -- internals ---------------------------------------------------------

    def _require_ctx(self) -> ExecutionContext:
        if self._ctx is None:
            raise RuntimeError("LocalExecutor is not open (Workspace calls open())")
        return self._ctx


# ----------------------------------------------------------------------
# the files-only tier
# ----------------------------------------------------------------------


class NoExecutor:
    """An executor that refuses to execute: the tier for a tree that
    holds nothing to run.

    A workspace built with one is SERVED rather than run. Reads, the
    index, tags and history all work exactly as they do anywhere else,
    and nothing builds a sandbox, forks an isolation worker or warms a
    view worker — there is no code here to give one to. Every
    execution raises :class:`~nontainer.errors.WorkspaceError` carrying
    ``reason``, which is the one message that says why this workspace
    cannot run code and what to open instead.

    The capability flags read false, so a caller that asks before it
    calls — tool descriptions, the ``ws-*`` verb registration — leaves
    the execution surfaces out instead of advertising one that raises.
    """

    supports_commands = False

    supports_ws_verbs = False

    executes = False
    """Whether this executor runs code at all.

    Read through ``Runtime.executes``, in the spirit of the two flags
    above: an executor that does not declare it runs code, so the
    default stays true for every implementation but this one.
    """

    def __init__(self, reason: str) -> None:
        self._reason = reason

    @property
    def reason(self) -> str:
        """Why this workspace cannot run code — the text every refusal
        below carries."""
        return self._reason

    # -- lifecycle: nothing to bind, nothing to release -------------------

    def open(self, context: ExecutionContext) -> None:
        pass

    def close(self) -> None:
        pass

    def drain(self, timeout: float = 10.0) -> DrainResult:
        """Always confirmed: nothing ran, so nothing was started."""
        return DrainResult("confirmed")

    # -- execution: the refusal -------------------------------------------

    def exec_python(
        self,
        code: str,
        *,
        inputs: Mapping[str, Any] | None = None,
        stdin: str | None = None,
        argv: list[str] | None = None,
        echo: Literal["none", "last", "all"] | None = None,
        view: ViewSpec | None = None,
        keep: Collection[str] | None = None,
    ) -> PythonResult:
        raise WorkspaceError(self._reason)

    def exec_shell(self, script: str) -> TerminalResult:
        raise WorkspaceError(self._reason)

    # -- staging: nothing runs, so nothing is ever staged -----------------

    def diff(self) -> StagedDiff | None:
        return None

    def sync(self) -> None:
        pass

    def guest_to_host(self, guest_path: str) -> str | None:
        return None
