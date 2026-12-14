"""Simulate one occurrence in a draft's selected test environment."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime

from termish import CommandResult

from ..environments import draft_workspace, linked_runtime
from ..store import Store
from ..workspace import Profile, PythonConfig, Workspace
from .dispatch import AppRuntime, AppsConfig, app_runtime
from .schedules import AppScheduleRegistry

_HELP = """\
usage: ws-app-cron list
       ws-app-cron test ID DUE

Read app/api/_cron.py in the test environment and validate the whole list.
test also dispatches one matching POST in the test environment. Supply the exact
nominal due time with an offset, e.g. 2030-01-02T02:00:00Z. Each run
starts fresh, even for the same ID and time. Only test resource writes persist.
"""


class _PostFailure(Exception):
    pass


@contextmanager
def _phase(draft, factory, discovery, log_sink):
    python, apps = factory(draft, discovery)
    child = draft.store.resolve(
        draft.ref,
        root=draft.root,
        python=python,
        cache=False,
        mounts=Profile.of(draft).mounts,
    )
    with linked_runtime(draft, child):
        yield AppRuntime(child, apps, frozen=True, log_sink=log_sink)


def _check(draft, factory, store, stdout, log_sink, name, due, env):
    if not draft.files.exists("app/api/_cron.py"):
        raise ValueError("missing app/api/_cron.py")
    registry = AppScheduleRegistry(store)
    # Activate before the requested instant so even the first recurring
    # occurrence qualifies. Admission verifies the cadence or one-shot.
    start = due.timestamp() - 1 if due else 0
    view = registry.bind("simulation", draft.head, now=start)
    with _phase(draft, factory, True, log_sink) as reader:
        entries = reader.discover_schedules(max_entries=registry.max_entries)
        view = registry.reconcile(
            view, entries, validate_route=reader.validate_scheduled_route, now=start
        )
    if view.discovery_error:
        raise ValueError(view.discovery_error)
    if name is None:
        stdout.write(json.dumps(entries, indent=2) + "\n")
    if (view.errors or view.ignored) and name not in view.schedules:
        errors = [f"{key}: {error}" for key, error in view.errors.items()]
        errors.extend(f"index {i}: {error}" for i, error in view.ignored.items())
        raise ValueError("\n".join(errors))
    if name is None:
        return
    if name not in view.schedules:
        raise ValueError(f"no schedule named {name!r}")
    run = registry.admit(view, name, due.timestamp(), now=due.timestamp())
    if run is None:
        raise ValueError(f"{name!r} is not due at {due.isoformat()}")
    try:
        with _phase(draft, factory, False, log_sink) as worker:
            response = worker.dispatch_scheduled(
                run.route, id=name, due=due, fire=run.fire, body=run.body
            )
    except Exception as exc:
        raise _PostFailure(f"POST {run.route} ({env}) failed: {exc}") from exc
    report = f"POST {run.route} ({env}) {response.status} {response.text}\n"
    if not 200 <= response.status < 300:
        raise _PostFailure(report.rstrip())
    stdout.write(report)


def register_schedule_test(
    home: Workspace,
    factory: Callable[[Workspace, bool], tuple[PythonConfig, AppsConfig]],
) -> None:
    """Install ws-app-cron after enable_apps. The host supplies a factory
    (frozen test draft, discovering) returning the grants and budgets for
    that phase. Use the draft's selected test resources for both phases.
    No command is installed without a test environment or local commands.
    """

    def register(ws):
        if not ws.runtime.supports_commands or ws.frozen:
            return
        if "ws-app-cron" in ws.runtime.commands:
            return
        runtime = app_runtime(ws)
        if runtime is None or not (env := runtime.config.test_environment):
            return

        def command(ctx):
            args = list(ctx.args)
            if args in (["-h"], ["--help"]):
                ctx.stdout.write(_HELP)
                return
            name = due = None
            if len(args) == 3 and args[0] == "test":
                name = args[1]
                try:
                    due = datetime.fromisoformat(args[2])
                    if due.utcoffset() is None:
                        raise ValueError
                    due = due.astimezone(UTC)
                except (OverflowError, ValueError):
                    return CommandResult(
                        exit_code=2, stderr="DUE needs an ISO timestamp with offset\n"
                    )
            elif args != ["list"]:
                return CommandResult(exit_code=2, stderr=_HELP)
            diagnostics = []
            try:
                with (
                    draft_workspace(ws, env, readonly=True) as draft,
                    Store(memory=True) as store,
                ):
                    return _check(
                        draft,
                        factory,
                        store,
                        ctx.stdout,
                        diagnostics.append,
                        name,
                        due,
                        env,
                    )
            except _PostFailure as exc:
                failure = str(exc)
            except Exception as exc:
                failure = f"discovery ({env}): {exc}"
            # Frozen runtimes redact HTTP 500s. Give the author the actual
            # traceback from this simulation, never a live request log.
            return CommandResult(
                exit_code=1, stderr="\n".join([failure, *diagnostics]) + "\n"
            )

        command.__doc__ = _HELP
        ws.runtime.register_command("ws-app-cron", command, rebind=register)

    register(home)
