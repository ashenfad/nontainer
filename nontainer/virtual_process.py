"""Opt-in, literal Termish calls from authoring Python. No OS process API."""

from __future__ import annotations

import sys
from contextlib import contextmanager
from contextvars import ContextVar
from subprocess import PIPE, CalledProcessError, CompletedProcess
from time import monotonic

from .errors import WorkspaceError

TARGET = "termish:argv"
MAX_BYTES = 1024 * 1024
MAX_CALLS = 32
_current = ContextVar("termish_invocation", default=None)
terminal_env = ContextVar("termish_environment", default=None)


class Invocation:
    """Owned and checked on the workspace side, including for RPC callers."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.remaining = MAX_CALLS
        self.until = monotonic() + ctx.python_config.timeout
        self.busy = False

    def invoke(self, argv, data):
        from termish import ArgvResult, run_argv

        from .runtime import RESERVED_COMMANDS

        if _current.get() is not self or self.busy:
            raise PermissionError("Inactive or recursive workspace command")
        if (
            type(argv) is not list
            or not argv
            or any(type(a) is not str or "\0" in a for a in argv)
            or type(data) is not bytes
        ):
            raise TypeError("Expected string arguments and bytes stdin")
        if (
            len(argv) > 4096
            or sum(len(a.encode()) for a in argv) + len(data) > MAX_BYTES
        ):
            raise ValueError("Workspace command input too large")
        ctx = self.ctx
        if self.remaining <= 0 or monotonic() >= self.until:
            raise TimeoutError("Workspace command budget exhausted")
        self.remaining -= 1
        # Termish resolves command, xargs and find -exec from this same table.
        # Omit both Python bridges, including for indirect calls and discovery.
        commands = {k: v for k, v in ctx.commands.items() if k not in RESERVED_COMMANDS}
        cwd = ctx.fs.getcwd()
        self.busy = True
        try:
            result = run_argv(
                argv, ctx.fs, stdin=data, commands=commands, env=environment(ctx)
            )
        except WorkspaceError as exc:
            result = ArgvResult(1, b"", f"{exc}\n".encode())
        finally:
            self.busy = False
            # Commands share files, but a child cannot cd its parent.
            if ctx.fs.getcwd() != cwd:
                ctx.fs.chdir(cwd)
        if len(result.stdout) + len(result.stderr) > MAX_BYTES:
            raise ValueError("Workspace command output exceeds 1 MiB after execution")
        return result.returncode, result.stdout, result.stderr


def nested_command(ws) -> bool:
    current = _current.get()
    return current is not None and current.busy and current.ctx.workspace is ws


def require_outer(ws, operation: str) -> None:
    """Keep the parent workspace in charge of its worker and commit."""
    if nested_command(ws):
        raise WorkspaceError(
            f"{operation} would interrupt the active Python call. "
            "Run it directly in the terminal."
        )


def dispatch(method, args, kwargs):
    current = _current.get()
    if current is None or method != "invoke" or kwargs or len(args) != 2:
        raise PermissionError("No matching workspace command")
    return current.invoke(*args)


def environment(ctx):
    incoming = terminal_env.get()
    env = dict(
        incoming[1]
        if incoming and incoming[0] is ctx.workspace
        else ctx.shell_env or {}
    )
    env.setdefault("HOME", ctx.root)
    env["PWD"] = ctx.fs.getcwd()
    return env


@contextmanager
def authoring(ctx):
    from sandtrap import RpcProxyMarker

    invocation = Invocation(ctx)

    def entry(operation):
        if ctx.python_config.isolation == "none":
            return _Entry(invocation, operation)
        return RpcProxyMarker(
            TARGET,
            wrapper="nontainer.virtual_process:_Entry",
            init_args=(operation,),
            methods=("invoke",),
        )

    token = _current.set(invocation)
    try:
        yield {
            "run": entry("run"),
            "check_output": entry("check_output"),
            "PIPE": PIPE,
            "CompletedProcess": CompletedProcess,
            "CalledProcessError": CalledProcessError,
        }
    finally:
        _current.reset(token)


class _Entry:
    """Worker-side conversion of a small subset of subprocess options."""

    def __init__(self, remote, operation):
        self._remote = remote
        self._operation = operation

    def __call__(
        self,
        args,
        *,
        input=None,
        capture_output=False,
        text=False,
        check=False,
        stdout=None,
        stderr=None,
        shell=False,
    ):
        if shell:
            raise ValueError(
                "shell=True is unavailable. Pass a list of literal arguments."
            )
        if (
            not isinstance(args, (tuple, list))
            or not args
            or not all(type(a) is str for a in args)
        ):
            raise TypeError("Pass a list or tuple of string arguments")
        if self._operation == "check_output":
            if capture_output or stdout is not None:
                raise ValueError("check_output already captures stdout")
            stdout = PIPE
            check = True
        if capture_output:
            if stdout is not None or stderr is not None:
                raise ValueError("capture_output conflicts with stdout or stderr")
            stdout = stderr = PIPE
        if stdout not in (None, PIPE) or stderr not in (None, PIPE):
            raise ValueError("Only subprocess.PIPE or inherited streams are supported")
        if input is None:
            data = b""
        elif text and type(input) is str:
            data = input.encode()
        elif not text and type(input) is bytes:
            data = input
        else:
            raise TypeError("input must be str in text mode and bytes otherwise")
        status, out, err = self._remote.invoke(list(args), data)

        def stream(raw, mode, inherit):
            if mode is None:
                if raw:
                    inherit.write(raw.decode(errors="replace"))
                return None
            return (
                raw.decode().replace("\r\n", "\n").replace("\r", "\n") if text else raw
            )

        result = CompletedProcess(
            args,
            status,
            stream(out, stdout, sys.stdout),
            stream(err, stderr, sys.stderr),
        )
        if check:
            result.check_returncode()
        return result.stdout if self._operation == "check_output" else result
