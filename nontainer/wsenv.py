"""Opt-in, disposable project commands. The host owns the resource policy."""

from __future__ import annotations

import shlex
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from .environments import (
    EnvironmentContext,
    EnvironmentScope,
    linked_runtime,
    reset_environment,
    select_python,
)
from .errors import WorkspaceError
from .protocol import validate_session_id
from .schedule_terminal import passed_on
from .store import Ref

if TYPE_CHECKING:
    from . import Profile, StateChanges, TerminalResult, Workspace

_USAGE = "ws-env run [--from SESSION[@REV]] [--copy-live] [--] COMMAND [ARG ...]"
_SH = "sh takes -c 'COMMANDS', a FILE of commands, or commands on stdin"


@dataclass(frozen=True)
class EnvironmentRunner:
    """Run a command in a fresh, writable project snapshot.

    Return a scratch-safe Profile for the requested caller and target, or
    None to decline. For profiles with named environments, only the given
    test environment is selected. Configure adds optional commands to the
    scratch workspace, e.g. enable_apps with its default settings.
    """

    profile: Callable[[EnvironmentContext], Profile | None]
    configure: Callable[[Workspace], Any] | None = None
    environment: str = "test"

    def __post_init__(self):
        if (
            not isinstance(self.environment, str)
            or not self.environment.strip()
            or self.environment == "live"
        ):
            raise ValueError("Choose a non-live environment")

    def register(self, ws: Workspace) -> None:
        """Grant ws-env run to this caller alone."""
        if ws.frozen or ws.store is None or ws.store.backend != "kvgit":
            raise ValueError("Register on a live project workspace")
        cmd = _command(ws)
        if cmd.runner is not None:
            raise ValueError("ws-env run already registered")
        # Reset-only registrations keep their original fork behavior.
        # Once run is granted, resolve the caller and pending edits here.
        ws.runtime._in_place_commands |= {"ws-env"}
        cmd.runner = self

    def check(self, *argv: str, copy_live: bool = False) -> EnvironmentCheck:
        """A fixed host command for Forge. Independent of terminal registration."""
        if not argv or not argv[0]:
            raise ValueError("Expected a check command")
        return EnvironmentCheck(self, argv, copy_live)

    @contextmanager
    def _workspace(
        self,
        ws: Workspace,
        source: str | Ref | None,
        copy_live: bool,
        changes: StateChanges | None,
    ) -> Iterator[Workspace]:
        from .calls import (
            _draft_base,
            _temp_directory,
            hold_close,
            let_close,
            scratch_name,
        )

        store = ws.store
        if store is None or ws.frozen or store.backend != "kvgit":
            raise ValueError("Expected a live versioned workspace")
        with ExitStack() as stack:
            hold_close(ws)
            stack.callback(let_close, ws)
            with ws.lock:
                ws._check_open()
                if source is None:
                    target = ws.ref
                    if ws.uncommitted:
                        target = Ref(
                            *_draft_base(ws, target.commit, stack, tool="ws-env")
                        )
                    project = ws.session
                else:
                    if isinstance(source, str) and "@" not in source:
                        project = validate_session_id(source)
                        head = store.provider.heads().get(project)
                        if not head:
                            raise ValueError("Project unavailable")
                        source = Ref(project, head)
                    ref = Ref.parse(source)
                    project = validate_session_id(ref.session)
                    if ref.tag or ref.path:
                        raise ValueError("Expected a whole project revision")
                    target = store._exact_ref(ref, "ws-env run")

            scope = EnvironmentScope(copy_live=copy_live)
            stack.callback(scope._close)
            ctx = EnvironmentContext(
                self.environment, scope, project, ws.session, target.commit
            )
            profile = self.profile(ctx)
            if profile is None:
                raise ValueError("Project unavailable")
            python = profile.python
            if python.environments:
                python = select_python(python, ctx)
            profile = replace(
                profile,
                python=python,
                mounts={
                    path: replace(m, readonly=True)
                    for path, m in profile.mounts.items()
                },
            )
            with _temp_directory():
                trial = store.scratch(
                    target,
                    scratch_name(ws),
                    profile=profile,
                    autocommit=False,
                    scratch=ws.scratch,
                )
            stack.callback(store.delete, trial.session)
            if source is None:
                ws._lend_scratch(trial, copy=True)
            with linked_runtime(ws, trial):
                if changes is not None:
                    trial.land(changes.base, changes.theirs)
                if self.configure:
                    self.configure(trial)
                yield trial

    def run(
        self,
        ws: Workspace,
        argv: Sequence[str],
        *,
        source: str | Ref | None = None,
        copy_live: bool = False,
        stdin: str = "",
        changes: StateChanges | None = None,
    ) -> TerminalResult:
        """Run argv from the root. Without source include pending author edits.

        Apply optional changes to the private copy before configuring it.
        The host must approve both revisions and the profile used to run them.
        """
        if (
            isinstance(argv, (str, bytes))
            or not argv
            or not argv[0]
            or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
        ):
            raise ValueError("Expected a command and arguments")
        from . import TerminalResult

        with self._workspace(ws, source, copy_live, changes) as trial:
            try:
                script = _shell_script(trial, argv, stdin)
            except ValueError as exc:
                return TerminalResult(stdout="", exit_code=1, stderr=str(exc))
            if script is not None:
                return trial.terminal(script)
            script = shlex.join(argv)
            if stdin:
                trial.files.fs.write("/tmp/ws-env-stdin", stdin.encode())
                script += " < /tmp/ws-env-stdin"
            return trial.terminal(script)


@dataclass(frozen=True)
class EnvironmentCheck:
    runner: EnvironmentRunner
    argv: tuple[str, ...]
    copy_live: bool


def _shell_script(trial: Workspace, argv: Sequence[str], stdin: str) -> str | None:
    """The script given to sh or bash, for the trial's own terminal to run.

    None for any other command, and where the terminal has a sh: one the
    host registered, or the machine's own under real bash.
    """
    name, *args = argv
    if (
        name not in ("sh", "bash")
        or name in trial.runtime.commands
        or not trial.runtime.supports_commands
    ):
        return None
    if stdin and not args:
        return stdin
    if not stdin and len(args) == 2 and args[0] == "-c":
        return args[1]
    if not stdin and len(args) == 1 and args[0] and not args[0].startswith("-"):
        if not trial.files.fs.isfile(args[0]):
            raise ValueError(f"{name}: {args[0]}: No such file")
        return trial.files.read(args[0]).decode()
    raise ValueError(_SH)


def _parse(args: list[str]):
    source = None
    copy = False
    while args and args[0].startswith("-"):
        arg = args.pop(0)
        if arg == "--":
            break
        if arg == "--from" and source is None and args:
            source = args.pop(0)
        elif arg == "--copy-live" and not copy:
            copy = True
        else:
            raise ValueError(_USAGE)
    if not args:
        raise ValueError(_USAGE)
    return source, copy, args


class _Command:
    def __init__(self, ws: Workspace):
        self.ws = ws
        self.runner: EnvironmentRunner | None = None
        self.test: str | None = None

    def python_note(self, tool: str) -> str:
        note = f"{tool} uses live data, including calls through `host.call`. Resetting {self.test} does not switch Python."
        if self.runner:
            note += " For a disposable check, use `ws-env run python script.py` or `ws-env run python -` in the terminal."
        return note + f" Use `ws-curl --env {self.test}` for persistent test data."

    def __call__(self, ctx):
        from termish import CommandResult

        args = list(ctx.args)
        usage = []
        if self.runner:
            usage.append(_USAGE)
        if self.test:
            usage.append(f"ws-env reset {self.test} [--copy-live]")
        if args in (["--help"], ["-h"]) or (self.runner and args == ["run", "--help"]):
            ctx.stdout.write("Usage: " + "\n       ".join(usage) + "\n")
            if self.runner:
                ctx.stdout.write(
                    "Run at the project root. Files and test data are discarded on exit. Default source includes your edits.\n"
                    "For several commands on the same test data, use sh -c 'COMMAND && COMMAND'.\n"
                )
            if self.test:
                ctx.stdout.write(
                    "Reset persistent test data across the app and its services.\n"
                    + self.python_note("Plain `python`")
                    + "\n"
                )
            ctx.stdout.write(
                "Start empty, or request a copy of each live database on first use with --copy-live.\n"
            )
            return
        if self.test and args in (
            ["reset", self.test],
            ["reset", self.test, "--copy-live"],
        ):
            copy = len(args) == 3
            reset_environment(self.ws, self.test, copy_live=copy)
            choice = "copy live data on first use" if copy else "start empty"
            ctx.stdout.write(
                f"Reset {self.test} data ({choice}). "
                + self.python_note(
                    "Plain Python (including `run_python` when available)"
                )
                + "\n"
            )
            return
        if self.runner and args[:1] == ["run"]:
            try:
                source, copy, argv = _parse(args[1:])
            except ValueError as exc:
                return CommandResult(exit_code=2, stderr=str(exc))
            token = passed_on.set(True)
            try:
                result = self.runner.run(
                    self.ws, argv, source=source, copy_live=copy, stdin=ctx.stdin.read()
                )
            except (ValueError, WorkspaceError, OSError) as exc:
                return CommandResult(exit_code=1, stderr=str(exc))
            finally:
                passed_on.reset(token)
            ctx.stdout.write(result.stdout)
            return CommandResult(exit_code=result.exit_code, stderr=result.stderr)
        return CommandResult(exit_code=2, stderr="usage: " + "\n".join(usage) + "\n")


def _command(ws: Workspace) -> _Command:
    from .wsverb import FerrySpec, tag

    existing = ws.runtime.commands.get("ws-env")
    if isinstance(existing, _Command):
        return existing
    command = _Command(ws)
    # enable_apps re-registers reset via ws-curl. Never inherit run.
    spec = FerrySpec("ws-env", map_bare_paths=False, stdin="run")
    ws.runtime.register_command("ws-env", tag(command, spec), rebind=lambda child: None)
    return command


def register_wsenv(ws: Workspace, test: str) -> None:
    _command(ws).test = test


def python_environment_note(ws: Workspace, tool: str) -> str:
    """Describe the actual authoring commands before the first tool call."""
    cmd = ws.runtime.commands.get("ws-env")
    if isinstance(cmd, _Command):
        if cmd.test:
            return "\n\n" + cmd.python_note(tool)
        if cmd.runner:
            return "\n\nUse `ws-env run python script.py` or `ws-env run python -` in the terminal for a disposable check."
    return ""
