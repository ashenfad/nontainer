"""Inspect and test draft schedules in the selected test environment."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from time import time

from termish import CommandResult

from ..environments import draft_workspace, linked_runtime
from ..schedule_specs import format_duration, parse_interval
from ..store import Store
from ..workspace import Profile, PythonConfig, Workspace
from .dispatch import AppRuntime, AppsConfig, app_runtime
from .schedules import AppScheduleRegistry

_HELP = """\
usage: ws-app-cron list
       ws-app-cron next ID [-n N]
       ws-app-cron test ID --next
       ws-app-cron test ID DUE

Draft: app/api/_cron.py (test environment: {env}). Preview has no running clock.
Choose one timing field:
  every "7m" or "1h30m"   elapsed from activation, first due after one period
  cron "0 9 * * *"        five fields, one minute minimum, no seconds, optional IANA tz
  at "2030-01-02T02:00Z"  One-shot with offset, seconds allowed
Minimum every: {live} live, {test} in tests. No tz on every or at.
list validates and prints JSON. next shows future nominal UTC times (default
3, -n 1 to 100). Neither runs a POST or checks live activation.
test dispatches one POST immediately. Use --next or an exact ISO timestamp
with offset, e.g. 2030-01-02T02:00:00Z. This sets req.cron.due without
changing wall time. Each command starts with fresh schedule history.
Only test resource writes persist.
"""


@dataclass(frozen=True)
class _Request:
    name: str | None = None
    preview_count: int | None = None
    due: datetime | None = None


def _arguments(args: list[str]) -> _Request:
    if args == ["list"]:
        return _Request()
    if args[:1] == ["next"]:
        if len(args) == 2:
            return _Request(args[1], preview_count=3)
        if len(args) == 4 and args[2] == "-n":
            digits = args[3].lstrip("0")
            if not re.fullmatch(r"[0-9]{1,3}", digits) or int(digits) > 100:
                raise ValueError("-n needs a number from 1 to 100")
            return _Request(args[1], preview_count=int(digits))
    if len(args) == 3 and args[0] == "test":
        if args[2] == "--next":
            return _Request(args[1])
        try:
            due = datetime.fromisoformat(args[2])
            if due.utcoffset() is None:
                raise ValueError
            return _Request(args[1], due=due.astimezone(UTC))
        except (OverflowError, ValueError):
            raise ValueError(
                "DUE needs an ISO timestamp with offset or --next"
            ) from None
    raise ValueError()


def _iso(timestamp):
    # One-shots can have fractional seconds. Keep previews copyable.
    return datetime.fromtimestamp(timestamp, UTC).isoformat().replace("+00:00", "Z")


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


@dataclass(frozen=True)
class _Policy:
    live: int
    test: int


def _preview(spec, start, count, env, stdout):
    cadence = f"{spec.cron} {spec.tz}" if spec.cron else "once"
    if spec.every is not None:
        cadence = f"every {format_duration(spec.every)} from {_iso(start)}"
    stdout.write(
        f"{spec.id} -> POST {spec.route}  {cadence}  draft ({env})  nominal UTC times\n"
    )
    cursor = start
    for _ in range(count):
        slot = spec.next_after(cursor)
        if slot is None:
            if cursor == start:
                stdout.write("no future occurrence\n")
            break
        stdout.write(_iso(slot) + "\n")
        cursor = slot


def _check(draft, factory, store, stdout, log_sink, request, env, policy):
    name, due = request.name, request.due
    if not draft.files.exists("app/api/_cron.py"):
        raise ValueError("missing app/api/_cron.py")
    registry = AppScheduleRegistry(store, min_interval=policy.test)
    # Activate before the requested instant so even the first recurring
    # occurrence qualifies. Admission verifies the cadence or one-shot.
    start = due.timestamp() - 1 if due else round(time(), 6)
    with _phase(draft, factory, True, log_sink) as reader:
        entries = reader.discover_schedules(max_entries=registry.max_entries)
        # A standalone interval test has no live anchor. Make DUE its
        # first slot. Invalid entries still go through normal validation.
        if due and isinstance(entries, list):
            for row in entries:
                if (
                    isinstance(row, dict)
                    and row.get("id") == name
                    and isinstance(row.get("every"), str)
                ):
                    try:
                        start = due.timestamp() - parse_interval(
                            row["every"], policy.test
                        )
                    except ValueError:
                        pass
                    break
        view = registry.bind("simulation", draft.head, now=start)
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
    spec = view.schedules[name]
    if spec.every is not None and spec.every < policy.live:
        stdout.write(
            f"{name}: test only. Live minimum is {format_duration(policy.live)}.\n"
        )
    if request.preview_count is not None:
        return _preview(spec, start, request.preview_count, env, stdout)
    if due is None:
        first = spec.next_after(start)
        if first is None:
            hint = (
                f"; test explicitly with {_iso(spec.at)}" if spec.at is not None else ""
            )
            raise ValueError(f"{name!r} has no future occurrence{hint}")
        due = datetime.fromtimestamp(first, UTC)
        stdout.write(f"Nominal due: {_iso(first)}\n")
    # Keep the exact selected slot for admission, even where conversion to
    # datetime rounds the request timestamp to microseconds.
    nominal = due.timestamp() if request.due is not None else first
    run = registry.admit(view, name, nominal, now=nominal)
    if run is None:
        suggestion = (
            spec.at if spec.at is not None else spec.next_after(due.timestamp())
        )
        hint = f"; try {_iso(suggestion)}" if suggestion is not None else ""
        raise ValueError(f"{name!r} is not due at {due.isoformat()}{hint}")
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
    *,
    min_interval: int = 60,
    test_min_interval: int | None = None,
) -> None:
    """Install ws-app-cron after enable_apps. The host supplies a factory
    (frozen test draft, discovering) returning the grants and budgets for
    that phase. Use the draft's selected test resources for both phases.
    No command is installed without a test environment or local commands.
    """

    policy = _Policy(
        min_interval,
        test_min_interval if test_min_interval is not None else min_interval,
    )
    if any(type(n) is not int or n < 1 for n in (policy.live, policy.test)):
        raise ValueError("interval limits must be positive whole seconds")

    def register(ws):
        if not ws.runtime.supports_commands or ws.frozen:
            return
        if "ws-app-cron" in ws.runtime.commands:
            return
        runtime = app_runtime(ws)
        if runtime is None or not (env := runtime.config.test_environment):
            return

        help_text = _HELP.format(
            env=env,
            live=format_duration(policy.live),
            test=format_duration(policy.test),
        )

        def command(ctx):
            args = list(ctx.args)
            if args in (["-h"], ["--help"]):
                ctx.stdout.write(help_text)
                return
            try:
                request = _arguments(args)
            except ValueError as exc:
                return CommandResult(
                    exit_code=2, stderr=str(exc) + "\n" if exc.args else help_text
                )
            diagnostics = []
            try:
                with (
                    draft_workspace(ws, env, readonly=True) as draft,
                    Store(memory=True) as store,
                ):
                    _check(
                        draft,
                        factory,
                        store,
                        ctx.stdout,
                        diagnostics.append,
                        request,
                        env,
                        policy,
                    )
                return
            except _PostFailure as exc:
                failure = str(exc)
            except Exception as exc:
                failure = f"discovery ({env}): {exc}"
            # Frozen runtimes redact HTTP 500s. Give the author the actual
            # traceback from this simulation, never a live request log.
            return CommandResult(
                exit_code=1, stderr="\n".join([failure, *diagnostics]) + "\n"
            )

        command.__doc__ = help_text
        ws.runtime.register_command("ws-app-cron", command, rebind=register)

    register(home)
