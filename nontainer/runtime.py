"""Runtime: the executor half of a session.

``Workspace`` holds a session's state — the provider, the single-writer
lock, the commit flow, the cache key rules. ``Runtime`` holds
everything about *running code* against that state: which
:class:`~nontainer.protocol.Executor` is bound, the terminal command
registry, the shell environment, the python config, and the freshness
of the executor's view of the provider.

The division is the same one the ``Executor`` seam already draws, made
visible in the API:

- **Runtime-side**: executor construction and lifecycle, the raw
  execution calls, command registration, shell variables, and the
  stale/sync bookkeeping a remote executor needs.
- **Workspace-side**: the lock, the commit flow, and
  the absorb-or-unwind handling of an executor's write harvest.
  Executors never commit; a runtime returns results and the workspace
  decides what becomes a commit.

A ``Runtime`` is normally built by ``Workspace.__init__`` and reached
as ``ws.runtime``. It is also constructible directly over an existing
workspace — including a frozen one — which is what serving a published
snapshot needs: a second execution environment over the same state,
with its own executor and its own budget, while the session's own
runtime keeps running.
"""

from __future__ import annotations

import inspect
import posixpath
import re
import threading
import time
import warnings
from collections.abc import Callable, Collection, Iterator, Mapping, MutableMapping
from contextvars import ContextVar
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal, overload

from .protocol import DrainResult, ExecutionContext, StagedDiff, ViewSpec, keep_names
from .virtual_process import terminal_env
from .workspace import (
    Mount,
    PythonConfig,
    PythonResult,
    TerminalResult,
    Workspace,
    _frozen_fs,
    _state_identity,
)

if TYPE_CHECKING:
    from .protocol import Executor

RESERVED_COMMANDS = frozenset({"python", "python3"})
"""Terminal command names nontainer owns. ``python``/``python3`` are
the bridge into :meth:`Runtime.exec_python`; a caller cannot claim
them, and a fork does not inherit them (the new runtime re-adds its
own, bound to itself)."""

_SHELL_VAR_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_scratch_temp = ContextVar("nontainer_scratch_temp", default=False)


class _ShellEnv(MutableMapping[str, str]):
    """The shell environment as an ordinary mutable mapping.

    A dict with one rule: a name that a shell could not expand is
    refused at write time, where the caller is, rather than becoming a
    variable nothing can ever read. Values are coerced to ``str`` for
    the same reason — the environment a shell receives is strings, and
    an int stored here would only fail further away.

    One instance per runtime, handed to the executor by reference
    (``ExecutionContext.shell_env``), so a variable published after the
    executor opened is visible to the next call.
    """

    __slots__ = ("_values",)

    def __init__(self) -> None:
        self._values: dict[str, str] = {}

    def __getitem__(self, name: str) -> str:
        return self._values[name]

    def __setitem__(self, name: str, value: str) -> None:
        if not isinstance(name, str) or not _SHELL_VAR_RE.fullmatch(name):
            raise ValueError(f"Invalid shell variable name: {name!r}")
        self._values[name] = value if isinstance(value, str) else str(value)

    def __delitem__(self, name: str) -> None:
        del self._values[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"<shell env: {sorted(self._values)}>"


def _accepts_keep(executor: Any) -> bool:
    """Whether ``executor.exec_python`` takes ``keep``: by name, or
    through ``**kwargs``. One written before ``keep`` existed does not."""
    return _accepts(executor.exec_python, "keep")


def _accepts(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


class Runtime:
    """How code runs against one workspace's state.

    Args:
        ws: The workspace whose state executions see. Its filesystem,
            kv, root and frozen flag are what the executor binds to.
        executor: A ready :class:`~nontainer.protocol.Executor` for
            THIS runtime. An executor is stateful and bound to one
            session (it may own a subprocess or a guest VM), so an
            instance is never shared. Default: an in-process
            ``LocalExecutor``.
        python: Sandbox policy. ``None`` inherits the workspace's
            current config when it already has a runtime (serving a
            snapshot under the session's own policy), else the
            defaults.
        mounts: Real directories (or filesystem objects) exposed to
            *this runtime's* executions only. A workspace composes its
            own mounts into the filesystem it hands over — so
            ``ws.files.fs`` and execution agree — and passes none here;
            a standalone runtime uses this to add mounts of its own.
        commands: Terminal commands available to shell executions
            (termish ``CommandFunc`` signature). Reserved names and the
            framework's ``ws-`` prefix are refused.
        max_observation: Observation budget in characters for rendered
            stdout/stderr.
    """

    # An extension may install a handler on a single runtime. Returning None
    # leaves the normal executor path untouched. Explicit execution views
    # (handlers, tests and the extension's own execution) bypass it.
    python_entry: Callable[..., PythonResult | None] | None = None

    def __init__(
        self,
        ws: Workspace,
        *,
        executor: "Executor | None" = None,
        python: PythonConfig | None = None,
        mounts: Mapping[str, Mount] | None = None,
        commands: Mapping[str, Callable[..., Any]] | None = None,
        max_observation: int = 32_000,
    ) -> None:
        self._ws = ws
        self._closed = False
        self._interrupts = 0
        self._interrupts_lock = threading.Lock()
        # Drain every linked worker. Interrupt only those executing the
        # current operation, never an independent background tool fork.
        self._linked: set[Runtime] = set()
        self._inline: set[Runtime] = set()
        if python is not None:
            self._python_config = python
        else:
            existing = getattr(ws, "_runtime", None)
            self._python_config = (
                existing.python_config if existing is not None else PythonConfig()
            )
        self._max_observation = max_observation
        self._cache_enabled = ws._cache_enabled

        # The filesystem executions see. The workspace has already
        # composed its own mounts into the one it hands over; extra
        # mounts here are this runtime's alone and are deliberately NOT
        # visible through ``ws.files.fs``.
        self._fs = ws._fs
        extra = Workspace._normalize_mounts(mounts)
        if extra:
            self._fs = Workspace._build_fs(self._fs, extra)

        # -- terminal commands: user injections + the python bridge --
        user_commands = dict(commands or {})
        reserved = RESERVED_COMMANDS.intersection(user_commands)
        if reserved:
            raise ValueError(
                f"Reserved terminal command name(s): {sorted(reserved)}. "
                "'python' is nontainer's bridge into run_python."
            )
        # Same ws-* reservation as register_command: constructor
        # injections are equally public, and without this a
        # user-claimed ws-* name would collide halfway through a later
        # framework registration, leaving it partially configured.
        prefixed = sorted(k for k in user_commands if k.startswith("ws-"))
        if prefixed:
            raise ValueError(
                f"Reserved terminal command prefix: {prefixed} — the 'ws-' "
                "prefix names framework verbs (ws-git, ws-curl, ws-pytest); "
                "rename yours."
            )
        user_commands["python"] = self._python_command
        user_commands["python3"] = self._python_command  # the reflex spelling
        self._commands = user_commands
        # Framework-owned commands (ws-git, ws-curl, ws-pytest) and how to re-bind
        # them: a command closure captures the workspace it was built
        # for, so a fork/snapshot that merely copied the mapping would
        # dispatch into its parent — the fork-bleed. fork()/at_tag()
        # drop these names from the copy and rebuild them bound to the
        # new workspace instead. Populated via
        # register_command(rebind=...), never replayed as construction
        # arguments: like commands themselves, factories arrive after
        # construction.
        self._framework_commands: dict[str, Callable[[Workspace], None]] = {}
        self._in_place_commands: frozenset[str] = frozenset()
        # Shell environment for script executions: `$VAR` expansion on
        # the termish rung, exported into the guest on dud rungs.
        # Runtime-owned (not ExecutionContext) so post-construction
        # features can contribute — `enable_apps` publishes
        # `$APP_ORIGIN` here. Executors snapshot it per call;
        # fork()/at_tag() replay it like commands. Embedders may add
        # their own; the shell never writes back.
        self._shell_env = _ShellEnv()

        # Host-side writes move provider state behind a remote
        # executor's back; the workspace flags it and the next
        # execution syncs.
        self._executor_stale = False

        if executor is None:
            # Imported here rather than at the top of the module: a
            # runtime handed an executor never touches the default
            # implementation, and a workspace serving files only
            # should not pay for the sandbox stack to find that out.
            from .executor import LocalExecutor

            executor = LocalExecutor()
        # The workspace's own mounts too: they are in the filesystem this
        # runtime hands over, whichever runtime the workspace built first.
        Workspace._refuse_object_mounts({**ws._settings.mounts, **extra}, executor)
        self._executor = executor
        fs = _frozen_fs(self._fs, ws._frozen_at) if ws.frozen else self._fs
        self._temp: Any = None
        """The private ``/tmp`` a run on a copy of a session has."""
        if _scratch_temp.get():
            from monkeyfs import MountFS, VirtualFS

            self._temp = VirtualFS()
            temp = {"/tmp": self._temp}
            fs = MountFS(fs, temp)
            fs.chdir(ws.root)
            self._fs = fs
            # Host-side verbs such as ws-wake --image see the same temporary
            # files while retaining the workspace's normal write guards.
            ws._public_fs = MountFS(ws._public_fs, temp)
            ws._public_fs.chdir(ws.root)
        # open() LAST: it may fork a persistent isolation worker (see
        # LocalExecutor.open), so nothing after it can fail and orphan
        # one.
        self._executor.open(
            ExecutionContext(
                fs=fs,
                kv=ws._kv_view,
                commands=self._commands,
                shell_env=self._shell_env,
                python_config=self._python_config,
                cache_enabled=self._cache_enabled,
                max_observation=self._max_observation,
                head=_state_identity(ws._provider, ws),
                root=ws.root,
                frozen=ws.frozen,
                workspace=ws,
            )
        )

    # ------------------------------------------------------------------
    # identity / capabilities
    # ------------------------------------------------------------------

    @property
    def workspace(self) -> Workspace:
        """The workspace whose state these executions see."""
        return self._ws

    @property
    def executor(self) -> "Executor":
        """The bound executor. EXTENSION SURFACE: read it to probe
        capabilities or to reach an implementation-specific handle;
        the runtime owns its lifecycle.

        A runtime that cannot run code (``executes`` is false) binds a
        stand-in instead of a real executor: it holds no sandbox and
        no worker, and refuses every execution."""
        return self._executor

    @property
    def executes(self) -> bool:
        """Whether this runtime runs code at all.

        False for a workspace opened over a tree with nothing to run —
        a publication whose files hold no ``app/api/`` handler opens
        that way — where there is no executor, no sandbox and no
        worker, and every execution raises instead of running. True
        everywhere else, an executor written before the flag included.
        """
        return bool(getattr(self._executor, "executes", True))

    @property
    def python_config(self) -> PythonConfig:
        """The sandbox policy these executions run under."""
        return self._python_config

    @property
    def module_roots(self) -> tuple[str, ...]:
        """Workspace Python import roots in order, including mounted libraries."""
        return (self._ws.root, *self._ws._library_roots)

    @property
    def cache_enabled(self) -> bool:
        """Whether the agent-facing ``cache`` exists for these
        executions. A workspace-construction choice (``cache=False``),
        read here because execution is what sees it: the sandbox binds
        no ``cache`` name, and ``ws.cache`` raises."""
        return self._cache_enabled

    @property
    def max_observation(self) -> int:
        """Observation budget in characters for rendered output."""
        return self._max_observation

    @property
    def supports_commands(self) -> bool:
        """Whether injected terminal commands reach the shell.

        An executor capability (``Executor.supports_commands``): true
        for the in-process termish shell, false for one running real
        bash in a guest. Tool descriptions gate on it — apps' fetch
        verb ``ws-curl`` is only worth teaching where it exists.

        Defaults to true for executors predating the flag: that's the
        historical behavior, so a third-party executor keeps whatever
        it had rather than silently losing the primer's fetch section.
        """
        return getattr(self._executor, "supports_commands", True)

    @property
    def supports_ws_verbs(self) -> bool:
        """Whether ``ws-*`` verbs ferry into the shell.

        True for guest-bridging executors (the dud rung ferries ws-git
        and ws-curl over the hostcall channel) even though
        ``supports_commands`` is false there — real bash has no command
        registry. Tool descriptions offer the portable verbs where
        either flag holds. Same probe ``register_wsgit`` gates on, in
        one place.

        An executor that declares neither the flag nor its public
        mapper is read by whether it carries the private
        ``_guest_to_host``, which is the spelling a guest executor
        written before the contract named these two would have.
        """
        executor = self._executor
        declared = getattr(executor, "supports_ws_verbs", None)
        if declared is not None:
            return bool(declared)
        return hasattr(executor, "_guest_to_host")

    @property
    def app_driver(self) -> Any:
        """The executor's own app driver, or None.

        ``test_app`` verifies an app by driving it somewhere; an
        executor that can offer the runtime the app will actually be
        served on says so here, and one that cannot offers nothing and
        gets the host's headless browser. Optional on the executor
        (``Executor.app_driver``), so an executor written before the
        contract named it simply has none.

        The object is an ``AppDriver`` — ``run(spec) -> report`` — and
        is not typed here: core has nothing to say about apps, and
        reaches for this name only because apps may not reach into core
        privately.
        """
        return getattr(self._executor, "app_driver", None)

    @property
    def view_result_limit(self) -> int | None:
        """The largest ``bytes`` value one view execution can carry
        back, or None when the executor has no such limit.

        An executor that returns results over a transport with a size
        bound declares it here (``Executor.view_result_limit``); the
        apps runtime lowers its response-size caps to it, so a body too
        large to carry is refused with a message naming this limit
        rather than lost on the way. Optional on the executor: one that
        declares nothing carries whatever it is handed, as the
        in-process executor does.
        """
        return getattr(self._executor, "view_result_limit", None)

    @property
    def view_deadline(self) -> bool:
        """Whether a view execution can be held to ``ViewSpec.deadline``.

        The apps runtime refuses ``AppsConfig.request_deadline`` where
        this is False, rather than serve handlers it can't bound. The
        executor declares it (``Executor.view_deadline``), and one that
        declares nothing can't: LocalExecutor can under process or
        kernel isolation, which have a worker to kill, and not in
        process.
        """
        return bool(getattr(self._executor, "view_deadline", False))

    def guest_to_host(self, guest_path: str) -> str | None:
        """A guest-absolute path as the HOST spells it, or None.

        On a rung that runs code inside a guest, the paths an answer
        carries — a traceback frame, a shell's idea of cwd — are the
        guest's, and naming a workspace file means mapping one back.
        None where there is nothing to map: an in-process executor has
        one spelling, and a path outside the workspace has no host
        twin, which a caller passes through unchanged rather than
        guessing at.

        ``Executor.guest_to_host`` answers it; an executor written
        before the contract named it is asked through the private
        ``_guest_to_host`` instead.
        """
        executor = self._executor
        mapper = getattr(executor, "guest_to_host", None) or getattr(
            executor, "_guest_to_host", None
        )
        return mapper(guest_path) if mapper is not None else None

    # ------------------------------------------------------------------
    # execution
    # ------------------------------------------------------------------

    def exec_shell(self, script: str) -> TerminalResult:
        """EXTENSION SURFACE: run a shell script — no lock, no
        commit. ``Workspace.terminal`` wraps this with the
        single-writer lock and the commit flow; most callers want that.

        The executor's view is brought current first, so a host-side
        write is visible to the guest's very next ``cat``. Raises
        ``RuntimeError`` once the runtime is closed or drained."""
        self._check_open()
        self.sync_if_stale()
        return self._executor.exec_shell(script)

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
        whole_output: bool = False,
    ) -> PythonResult:
        """EXTENSION SURFACE: the raw execution path — no commit,
        no lock. For embedders composing execution features on top of
        the workspace; most callers want ``Workspace.run_python``.
        Consumers: ``run_python`` itself, the terminal ``python``
        builtin, and the apps dispatch (which passes a ``view`` for
        restricted handler execution — a read-only fs/cache view, a
        tighter budget, contract classes).

        ``view`` (see :class:`~nontainer.protocol.ViewSpec`) requests a
        restricted, budgeted execution; it is executor-neutral (no
        sandbox object crosses the seam). ``echo`` overrides
        expression-echo for this call (``None`` = ``PythonConfig.echo``;
        script surfaces pass ``"none"``); ``stdin``/``argv`` expose the
        synthetic ``sys`` (the terminal ``python`` builtin wires the
        pipeline in), and a traceback names the script ``argv[0]``. ``keep`` names the bindings ``result.namespace``
        carries (``None``: every one); an executor carrying the namespace
        across a boundary leaves the rest behind. ``whole_output`` returns
        stdout and stderr uncut, for output that goes on to a pipe or a
        file; more than an executor holds (32 million characters for
        ``LocalExecutor``) is an ``error``. Safe to call concurrently — a ``view`` mints a
        fresh sandbox per call (frozen app serving relies on this);
        callers whose work mutates the workspace serialize via
        ``Workspace.lock``.

        Delegates to the executor (``LocalExecutor.exec_python`` —
        where the namespace assembly and rendering live). Raises
        ``RuntimeError`` once the runtime is closed or drained: nothing
        a drain confirmed gone may start again."""
        self._check_open()
        # The chokepoint for python execution — run_python, the
        # terminal ``python`` builtin, and apps dispatch all land here,
        # so a host-side write is visible to every one of them.
        self.sync_if_stale()
        names = keep_names(keep)
        if view is None and self.python_entry is not None:
            prepared = self.python_entry(
                self._ws,
                code,
                inputs=inputs,
                stdin=stdin,
                argv=argv,
                echo=echo,
                keep=names,
                **({"whole_output": True} if whole_output else {}),
            )
            if prepared is not None:
                return prepared
        selects = names is not None and _accepts_keep(self._executor)
        whole = whole_output and _accepts(self._executor.exec_python, "whole_output")
        result = self._executor.exec_python(
            code,
            inputs=inputs,
            stdin=stdin,
            argv=argv,
            echo=echo,
            view=view,
            **({"keep": names} if selects else {}),
            **({"whole_output": True} if whole else {}),
        )
        if names is not None and not selects:
            # An executor written before keep existed returns every
            # binding: the narrowing happens here instead, so a caller
            # that selects gets what it asked for on any executor.
            result = replace(
                result,
                namespace={k: v for k, v in result.namespace.items() if k in names},
            )
        return result

    def _python_command(self, ctx: Any) -> Any:
        """The reserved ``python`` terminal builtin: a thin bridge over
        ``exec_python`` with script semantics — stdout flows to the
        pipeline, errors become exit code 1 + stderr, and the result
        namespace is deliberately DROPPED (pipelines are text;
        namespace-out belongs to the direct ``run_python`` surface).

        Forms: ``python -c 'code'`` | ``python file.py`` | piped stdin.
        Piped input reaches the code as ``sys.stdin`` (real-shell
        idiom: ``cat data | python script.py``), and ``sys.argv`` is
        populated — via sandtrap's synthetic ``sys``.
        """
        from termish import CommandResult

        args = list(ctx.args)
        inputs = {"__name__": "__main__"}
        # argv is always set so `sys`/argv are available in every form.
        if args and args[0] == "-c":
            if len(args) < 2:
                return CommandResult(exit_code=2, stderr="python: -c needs code")
            code = args[1]
            argv = ["-c", *args[2:]]
            stdin = ctx.stdin.read()  # piped data (empty when no pipe)
        elif args and args[0] == "-":
            # explicit "read program from stdin"; trailing args → argv
            code = ctx.stdin.read()
            if not code.strip():
                return CommandResult(exit_code=2, stderr="python: no code on stdin")
            argv = ["-", *args[1:]]
            stdin = ""  # program consumed stdin
        elif args and args[0].startswith("-"):
            return CommandResult(
                exit_code=2,
                stderr=f"python: unsupported option {args[0]!r} "
                "(only -c and - are supported)",
            )
        elif args:
            path = args[0]
            try:
                code = self._fs.read(path).decode("utf-8")
            except Exception as e:
                return CommandResult(exit_code=1, stderr=f"python: {path}: {e}")
            # Use the virtual cwd that resolved the file. argv[0] preserves
            # the spelling on the command line, as in Python.
            inputs["__file__"] = posixpath.normpath(
                posixpath.join(self._fs.getcwd(), path)
            )
            argv = [path, *args[1:]]
            stdin = ctx.stdin.read()
        else:
            code = ctx.stdin.read()  # stdin IS the code here (consumed)
            if not code.strip():
                return CommandResult(
                    exit_code=2, stderr="python: no code (use -c, a file, or stdin)"
                )
            argv = [""]
            stdin = ""

        # echo="none": script semantics by contract — a bare trailing
        # expression must not inject repr lines into pipelines. And a
        # script runs as __main__, as `python file.py` does anywhere: the
        # sandbox's own module name would skip every `if __name__ ==
        # "__main__": main()` guard, and the script would exit 0 having
        # done nothing.
        token = terminal_env.set((self._ws, ctx.env))
        try:
            result = self.exec_python(
                code,
                inputs=inputs,
                stdin=stdin,
                argv=argv,
                echo="none",
                keep=(),  # a script's output is its text
                # The shell sends it to a pipe or a file, or shows it.
                whole_output=True,
            )
        finally:
            terminal_env.reset(token)
        ctx.stdout.write(result.stdout)
        if result.error is not None:
            return CommandResult(exit_code=1, stderr=result.error)
        if result.truncated:
            # an executor without whole_output: what reads this next can't
            # tell part of a table from all of it
            return CommandResult(exit_code=1, stderr="its output was cut")
        if result.stderr or result.exit_code is not None:
            return CommandResult(exit_code=result.exit_code or 0, stderr=result.stderr)
        return None

    # ------------------------------------------------------------------
    # the command registry / shell environment
    # ------------------------------------------------------------------

    @property
    def commands(self) -> dict[str, Callable[..., Any]]:
        """The live terminal command mapping the executor dispatches
        through. Mutated by :meth:`register_command`; bound by
        reference into ``ExecutionContext``, so a registration after
        construction reaches the shell."""
        return self._commands

    @property
    def framework_commands(self) -> dict[str, Callable[[Workspace], None]]:
        """Framework-owned command names mapped to the factory that
        rebuilds each one bound to a different workspace. What a
        fork/snapshot replays instead of inheriting parent-bound
        closures."""
        return self._framework_commands

    @property
    def in_place_commands(self) -> frozenset[str]:
        """Names that require a Toolset terminal call on this workspace."""
        return self._in_place_commands

    def register_command(
        self,
        name: str,
        fn: Callable[..., Any],
        *,
        rebind: "Callable[[Workspace], None] | None" = None,
        in_place: bool = False,
    ) -> None:
        """Add a terminal command after construction (termish
        ``CommandFunc`` signature). Used by extras (e.g. apps' `curl`);
        also public for embedders. Reserved names and collisions with
        existing injections are rejected.

        ``rebind`` marks a framework-owned command: a factory taking
        the new workspace (usually the same function that called this)
        that rebuilds the command bound to a fork/snapshot.
        By default, commands without a factory copy across as-is.

        With ``in_place=True``, a Toolset terminal script naming this
        command runs here even under ``calls="fork"``. The command stays
        local to this runtime unless a ``rebind`` factory registers a
        fresh instance on the child.

        The ``ws-`` prefix is reserved the same way: user-injected
        commands cannot claim it, so framework verbs never fight an
        agent's own command and no rename is ever needed. Framework
        registrations pass ``rebind`` and are exempt.
        """
        if name in RESERVED_COMMANDS:
            raise ValueError(f"Reserved terminal command name: {name!r}")
        if name.startswith("ws-") and rebind is None:
            raise ValueError(
                f"Reserved terminal command prefix: {name!r} — the 'ws-' "
                "prefix names framework verbs (ws-git, ws-curl, ws-pytest); "
                "rename yours."
            )
        if name in self._commands:
            raise ValueError(f"Terminal command already registered: {name!r}")
        self._commands[name] = fn
        if in_place:
            self._in_place_commands |= {name}
        if rebind is not None:
            self._framework_commands[name] = rebind

    @property
    def env(self) -> MutableMapping[str, str]:
        """The shell environment for script executions (``$VAR``
        expansion on the termish rung, exported into the guest on dud
        rungs), as a live mutable mapping::

            rt.env["APP_ORIGIN"] = "http://app.local"
            del rt.env["APP_ORIGIN"]
            dict(rt.env)

        Publishing is what post-construction features do
        (``nontainer.apps`` publishes ``$APP_ORIGIN``), and embedders
        may add their own. Forks and snapshots inherit a copy. The
        shell never writes back: this is configuration, not state.
        """
        return self._shell_env

    def forkable_commands(self) -> dict[str, Callable[..., Any]]:
        """User commands safe to inherit: everything except the
        reserved bridge names (a new runtime re-adds them) and
        in-place or framework-owned commands. A factory can register
        a fresh command bound to the fork."""
        skip = (
            RESERVED_COMMANDS
            | self._framework_commands.keys()
            | self._in_place_commands
        )
        return {k: v for k, v in self._commands.items() if k not in skip}

    # ------------------------------------------------------------------
    # the executor's view of provider state
    # ------------------------------------------------------------------

    @property
    def stale(self) -> bool:
        """Provider state has moved without the executor seeing it; the
        next execution syncs before it runs."""
        return self._executor_stale

    def mark_stale(self) -> None:
        """Flag the executor's view as out of date. Every path where
        provider state moves behind its back calls this — checkout /
        discard, the host-side write helpers, direct
        ``ws.files.fs`` writes."""
        self._executor_stale = True

    def sync_if_stale(self) -> None:
        """Bring a remote executor's view current, once, right before
        it is used. No-op for ``LocalExecutor``, whose writes are
        already write-through.

        Cleared BEFORE the push, then RESTORED if the push raises.
        Clearing first is what keeps a write that lands mid-sync
        marked — it re-flags and earns its own sync — but a sync that
        fails leaves the guest exactly as stale as it was, so the flag
        has to come back or the retry would run against the old tree
        believing itself current. The executor may still be
        recoverable: ``DudExecutor.sync`` handles a lost session
        itself, and what propagates here is the harder class (tree
        read, archive, push) where a caller retry is the point.
        """
        if not self._executor_stale:
            return
        self._executor_stale = False
        try:
            self._executor.sync()
        except BaseException:
            self._executor_stale = True
            raise

    def diff(self) -> "StagedDiff | None":
        """Harvest the executor's staged writes since the last harvest.
        ``None`` from an executor that writes through to the provider.
        The workspace absorbs the result before its commit flow."""
        return self._executor.diff()

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------

    @overload
    def warm(self) -> None: ...

    @overload
    def warm(self, view: ViewSpec) -> int: ...

    def warm(self, view: ViewSpec | None = None) -> int | None:
        """Start now what the executor would otherwise start at its first
        execution — on ``LocalExecutor`` under process/kernel isolation,
        the session worker ``run_python`` runs on; on ``DudExecutor``,
        the guest machine.

        Opening a workspace starts neither: one opened to read files,
        serve a snapshot or list history never runs code, and holds
        nothing it would not use. A host that wants the first execution
        to pay no start-up cost calls this when it knows code is coming
        — a chat session opening, say — and a host that wants to learn
        at open that the rung is unavailable calls it straight after
        opening. Idempotent, and a no-op on a closed runtime and on an
        executor with nothing to start (in-process isolation).

        With ``view``, it starts the workers that view keeps warm instead
        (``PythonConfig.warm_view_workers``) and returns how many it
        started, so the first calls for that view, a published app's
        handlers say, find a worker ready and prepared. ``0`` where there
        is nothing to warm, including an executor without
        ``warm_view``.

        Either way the ``worker_setup`` runs on each worker started, and a
        failed one raises :class:`~nontainer.errors.WorkerSetupError`.
        """
        if view is not None:
            if self._closed:
                return 0
            warm_view = getattr(self._executor, "warm_view", None)
            return warm_view(view) if warm_view is not None else 0
        if self._closed:
            return None
        warm = getattr(self._executor, "warm", None)
        if warm is not None:
            warm()
        return None

    def reap_idle(self, max_age: float) -> int:
        """Release execution resources that have sat idle for at least
        ``max_age`` seconds; returns how many were released.

        On ``LocalExecutor`` that is the resident view workers apps'
        handler dispatch keeps warm (``PythonConfig.warm_view_workers``):
        each one idle that long is closed, and the next call for its
        view starts a fresh one. Nothing checked out is touched, and
        neither is the session worker serving ``run_python`` once it
        has started.

        Nothing calls this for the embedder. Expiring a worker when the
        next call arrives would fire only under traffic, and the memory
        worth reclaiming is the memory held while nothing is happening,
        so the embedder schedules it on a timer it already owns — beside
        the call table's ``sweep`` and ``store.clean``. It may block while
        workers exit, so an event-loop host runs it in a thread.

        Returns 0 wherever there is nothing idle to release: a closed
        runtime, a runtime that does not execute, and an executor that
        does not declare ``reap_idle`` (``DudExecutor``, whose one guest
        serves every call). So it is safe to call on every open
        workspace without asking which rung each is on.
        """
        if self._closed:
            return 0
        reap = getattr(self._executor, "reap_idle", None)
        return int(reap(max_age)) if reap is not None else 0

    def interrupt(self, *, grace: float | None = None) -> bool:
        """Stop the code running now, and return whether there was any.

        For a host whose user has stopped the turn while a tool call
        runs: the call ends early instead of being waited out. It ends
        the way a timeout ends it, as an errored result with the
        output it had, and the writes it made commit with it as any
        failed call's do. ``LocalExecutor`` cancels the sandbox, which
        stops at the code's next loop iteration or function call, so a
        single long call (a matrix decomposition, a slow regex) still
        runs out first; ``DudExecutor`` kills the guest's process group
        at once.

        ``grace`` doesn't wait such a call out: under process or kernel
        isolation, a call still running that many seconds after the
        interrupt has its worker killed (``0``: at once). Its result is an
        error too, and the files it had written and closed are kept, but
        its output is lost with the worker, and the next call starts a
        fresh one. Interrupting again never puts the kill off. In process
        there is no worker to kill, and ``grace`` changes nothing.

        Safe from any thread, and it does not take the workspace's lock,
        which the running call holds. A call that has not reached its
        sandbox yet is not touched, so a host stopping a turn calls this
        again while the call is still running. False on a closed
        runtime and on an executor that does not declare ``interrupt``.

        A call that runs no sandboxed code can't be reached that way, and
        watches :attr:`interrupts` instead. The agent's ``test_app`` does:
        its browser run stops once this is called after the call began.

        A call running on a fork of this workspace on its behalf (the
        toolset's forked calls, ``Toolset(calls="fork")``) is not
        touched: it runs in the fork's runtime, and it may belong to an
        earlier turn that left it running in the background. A forked
        call stops when its row in the call table is killed
        (:meth:`~nontainer.calltable.CallTable.kill`), which interrupts
        the fork's runtime. :meth:`drain` still reaches it.
        """
        if self._closed:
            return False
        with self._interrupts_lock:
            self._interrupts += 1
            inline = list(self._inline)
        interrupt = getattr(self._executor, "interrupt", None)
        options: dict[str, Any] = {}
        if grace is not None and _accepts(interrupt, "grace"):
            options["grace"] = grace
        stopped = bool(interrupt(**options)) if interrupt is not None else False
        for runtime in inline:
            stopped = runtime.interrupt(grace=grace) or stopped
        return stopped

    def _link(self, runtime: "Runtime", *, interrupt: bool = False) -> None:
        """:meth:`drain` here also reaches ``runtime`` from now on: the
        runtime of a fork running a call for this workspace, kept until
        :meth:`_unlink` once its processes are confirmed gone. Refused
        once this runtime is closed, so no call starts on a fork after a
        drain. Only an inline worker opts in to :meth:`interrupt`.
        A forked call stops through its row in the call table."""
        with self._interrupts_lock:
            if self._closed:
                raise RuntimeError("Runtime is closed")
            self._linked.add(runtime)
            if interrupt:
                self._inline.add(runtime)

    def _unlink(self, runtime: "Runtime") -> None:
        with self._interrupts_lock:
            self._linked.discard(runtime)
            self._inline.discard(runtime)

    def _prune_linked(self) -> None:
        """Unlink the closed runtimes whose processes are confirmed gone,
        or whose executor can't say, keeping those still ending them or
        out of reach."""
        with self._interrupts_lock:
            closed = [rt for rt in self._linked if rt._closed]
        for runtime in closed:
            if runtime.drain(0).status in ("confirmed", "unsupported"):
                self._unlink(runtime)

    def drain(self, timeout: float = 10.0) -> DrainResult:
        """Close this runtime, then wait up to ``timeout`` seconds for
        confirmation that every process its execution started is gone.

        For a host that runs one job at a time and admits the next only
        once the last has left nothing running. It closes as
        :meth:`close` does, so nothing executes here afterwards, and then
        asks the executor. On ``LocalExecutor`` with
        ``PythonConfig.supervise_tree`` (Linux), that covers the session
        worker and every view worker this runtime used, replaced and
        reaped ones included, with whatever each of them started. The
        sandtrap broker those workers came from stays warm for the next
        workspace. A call still running in another thread ends with its
        worker and returns as an errored result, even one blocked where
        :meth:`interrupt` can't reach it. A workspace's job ends with
        ``Workspace.drain``, which drains before it closes: closing the
        workspace first would wait such a call out.

        A :class:`~nontainer.DrainResult` says what could be confirmed:
        ``"confirmed"``, ``"timed_out"`` (drain again to wait longer),
        ``"lost_contact"`` (retire the executor), or ``"unsupported"``
        where the executor can't say: one that does not declare ``drain``
        (``DudExecutor``), and ``LocalExecutor`` in-process or without
        ``supervise_tree``. Processes the host started itself, a host
        object's or a custom command's included, are the host's to
        account for. Safe to call again, and after :meth:`close`.

        A call running on a fork for this workspace
        (``Toolset(calls="fork")``) is drained with it, within the same
        ``timeout``, and so is a finished one whose processes were still
        ending when it returned: its runtime is drained the same way, and
        the result is the less certain of the two, its counts summed.
        """
        deadline = time.monotonic() + timeout
        self.close()
        drain = getattr(self._executor, "drain", None)
        result = DrainResult("unsupported") if drain is None else drain(timeout)
        # A call running on a fork for this workspace (the toolset's
        # forked calls) runs in the fork's runtime, and the workspace's
        # job is not over until that runtime is drained too.
        with self._interrupts_lock:
            linked = list(self._linked)
        for runtime in linked:
            left = max(0.0, deadline - time.monotonic())
            result = _worse(result, runtime.drain(left))
        return result

    @property
    def interrupts(self) -> int:
        """How many times :meth:`interrupt` has been called on this open
        runtime. A long call that isn't sandboxed code, which ``interrupt``
        can't stop, notes the count it started at and stops once it
        moves."""
        return self._interrupts

    def _check_open(self) -> None:
        if self._closed:
            raise RuntimeError("Runtime is closed")

    def close(self) -> None:
        """Release execution resources. Idempotent. Settles a pending
        sync first: a closing executor may park its tree tagged with
        the provider head for later affinity (``DudExecutor.close``),
        and parking a stale tree under a matching tag would let a
        future session resume it and skip the push, silently losing
        host-side writes. Best-effort — a failure there must not block
        the close."""
        if self._closed:
            return
        self._closed = True
        try:
            self.sync_if_stale()
        except Exception:
            pass
        # Executor.close is best-effort-must-not-raise by contract, but
        # executors are an extension surface — a third-party one that
        # breaks the contract must not get to stop the workspace from
        # closing its provider (a held kvgit store). Warn rather than
        # swallow: the violation is theirs to fix.
        try:
            self._executor.close()
        except Exception:
            warnings.warn(
                f"{type(self._executor).__name__}.close() raised — "
                "Executor.close must not (best-effort by contract); "
                "closing the provider anyway",
                RuntimeWarning,
                stacklevel=3,
            )


_DRAIN_ORDER = ("confirmed", "unsupported", "timed_out", "lost_contact")


def _worse(a: DrainResult, b: DrainResult) -> DrainResult:
    """Two drains as one: the less certain status, the counts summed."""
    status = max(a.status, b.status, key=_DRAIN_ORDER.index)
    return DrainResult(
        status,
        workers=a.workers + b.workers,
        helpers=a.helpers + b.helpers,
        killed=a.killed + b.killed,
    )
