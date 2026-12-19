"""Opt-in, literal Termish calls from authoring Python. No OS process API."""

from __future__ import annotations

import sys
from contextlib import contextmanager
from contextvars import ContextVar
from subprocess import PIPE, CalledProcessError, CompletedProcess
from time import monotonic

# Deliberately exclude command dispatchers (find -exec, xargs, python),
# session control and commands that own commits.
VERBS = {
    "ws-env": ("reset",),
    "ws-git": ("ls", "ls-tree"),
    "ws-lib": ("outdated",),
    "ws-service": ("ls",),
}
SUPPORTED = frozenset(VERBS) | frozenset(
    "echo printf cat grep wc sort head tail tee jq pwd ls true false ws-curl".split()
)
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
        from termish import run_argv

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
        name = argv[0]
        if name not in SUPPORTED or name not in ctx.python_config.subprocess_commands:
            raise FileNotFoundError(f"{name}: unavailable in workspace subprocess")
        if name in VERBS and (len(argv) < 2 or argv[1] not in VERBS[name]):
            raise PermissionError(
                f"Allowed {name} operations: {', '.join(VERBS[name])}"
            )
        if self.remaining <= 0 or monotonic() >= self.until:
            raise TimeoutError("Workspace command budget exhausted")
        self.remaining -= 1
        self.busy = True
        try:
            # Dispatch on the caller's stack. Do not enter Workspace.terminal,
            # which would harvest and commit in the middle of the Python call.
            result = run_argv(
                argv,
                ctx.fs,
                stdin=data,
                commands={name: ctx.commands[name]} if name in ctx.commands else {},
                env=environment(ctx),
            )
        finally:
            self.busy = False
        if len(result.stdout) + len(result.stderr) > MAX_BYTES:
            raise ValueError("Workspace command output exceeds 1 MiB after execution")
        return result.returncode, result.stdout, result.stderr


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
