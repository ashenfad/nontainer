"""Shell pipeline status for scheduled commands, scoped to one terminal call."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import replace
from uuid import uuid4

from termish import CommandResult, TerminalError, execute_script, to_script

pipefail = ContextVar("nontainer_pipefail", default=False)


def fire_terminal(ws, command):
    """Run through the ordinary terminal entry point with pipefail enabled."""
    token = pipefail.set(True)
    try:
        return ws.terminal(command)
    finally:
        pipefail.reset(token)


def execute_pipefail(script, fs, *, commands, env):
    """Keep termish's parser, expansion, redirects and control operators.

    termish 0.2.x exposes a handler map but no pipeline-status option. Wrap
    the stages of each pipeline to propagate its rightmost nonzero status
    through the last stage. Each invocation owns its handlers and status.
    """
    from termish.interpreter.core import BUILTINS

    tree = to_script(script)
    handlers = {**BUILTINS, **commands}
    wrapped = dict(commands)
    pipelines = []
    for pipeline in tree.pipelines:
        if len(pipeline.commands) < 2:
            pipelines.append(pipeline)
            continue
        stage_commands = []
        status = [0]
        for index, command in enumerate(pipeline.commands):
            last = index + 1 == len(pipeline.commands)
            name = f"__nt_pipe_{uuid4().hex}"
            wrapped[name] = _stage(handlers, status, last)
            stage_commands.append(
                replace(command, name=name, args=[command.name, *command.args])
            )
        pipelines.append(replace(pipeline, commands=stage_commands))
    return execute_script(
        replace(tree, pipelines=pipelines), fs, commands=wrapped, env=env
    )


def _stage(handlers, status, last):
    def run(ctx):
        if not ctx.args:
            result = CommandResult()
        else:
            name, *args = ctx.args
            handler = handlers.get(name)
            if handler is None:
                result = CommandResult(127, f"{name}: command not found")
            else:
                try:
                    result = handler(replace(ctx, args=args)) or CommandResult()
                except TerminalError as exc:
                    result = CommandResult(exc.exit_code, exc.display_stderr)
                except Exception as exc:
                    result = CommandResult(1, f"{name}: execution error: {exc}")
        if result.exit_code:
            status[0] = result.exit_code
        return CommandResult(status[0] if last else 0, result.stderr)

    return run
