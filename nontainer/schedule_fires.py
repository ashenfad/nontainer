"""Claim, run, and recover scheduled terminal calls."""

from __future__ import annotations

import base64
import hashlib
import logging
import math
import secrets
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from .calls import hold_close, let_close, schedule_scratch
from .calltable import Call, CallRows, CallTable, LiveCall, summarize
from .errors import CallLost, HeadMoved, LandConflict, WorkspaceError
from .schedule_terminal import FireTerminal

if TYPE_CHECKING:
    from kvgit import Commit

    from .inbox import Inbox, NoteImage
    from .schedule_specs import ScheduleSpec
    from .schedule_tests import ScheduleTest
    from .store import Store
    from .workspace import TerminalResult, Workspace

__all__ = ["Fire", "FireResult", "fire_id", "kill_fires", "recover_fires", "run_fire"]

_log = logging.getLogger(__name__)
_DAY = 86400
_TAIL = 8192
_ATTEMPTS = 8
_READ_ONLY = (
    "Fires more frequent than hourly run read-only. "
    "Set --writes on the schedule to allow workspace and cache changes."
)


class _AdmissionChanged(WorkspaceError):
    """The worker lost permission to start while opening the workspace."""


class _FireStopped(WorkspaceError):
    """The host withdrew permission for a fire while it was landing."""


@dataclass(frozen=True)
class Fire:
    """A claimed occurrence, as seen by the embedder's workspace factory."""

    id: str
    session: str
    name: str
    due: float
    started: float
    deadline: float
    expires: float
    missed: int = 0
    manual: bool = False
    revision: str | None = None
    base: str | None = None
    command: str = ""
    notify: str = "none"
    overlap: str = "skip"

    @property
    def scope(self) -> str:
        return f"cron-{self.name}-{self.id.rsplit('.', 1)[-1]}" + (
            "-manual" if self.manual else ""
        )


@dataclass(frozen=True)
class FireResult:
    """What became of the occurrence, including any change it landed."""

    state: str
    exit: int | None = None
    commit: str | None = None
    base: str | None = None
    output_tail: str = ""
    summary: str = ""
    error: str | None = None
    missed: int = 0
    wake: bool = False
    outstanding: tuple[str, ...] = ()
    finished: float | None = None


@dataclass
class _Execution:
    fire: Fire
    paused_at_start: bool = False
    delegate_error: str | None = None
    notes: list[tuple[str, tuple[NoteImage, ...]]] = field(default_factory=list)


def fire_id(name: str, due: float, *, manual: bool = False) -> str:
    """An occurrence key within its session, using the nominal due time."""
    mode = "manual:" if manual else ""
    return f"{mode}{name}.{round(due * 1000)}"


def schedule_environment(fire: Fire, last_due: float | None = None) -> dict[str, str]:
    """Shell variables shared by real fires and ``ws-cron run``."""

    def iso(at: float) -> str:
        return (
            datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z")
        )

    return {
        "CRON_ID": fire.name,
        "CRON_DUE": iso(fire.due),
        "CRON_LAST": "" if last_due is None else iso(last_due),
        "CRON_FIRE": f"{fire.session}/{fire.id}",
        "CRON_MISSED": str(fire.missed),
    }


def buffer_wake(ws: Workspace, text: str, images: Iterable[NoteImage] = ()) -> bool:
    """Buffer a fire's wake until its outcome is durable."""
    execution = getattr(ws, "_schedule_fire", None)
    if execution is None:
        return False
    execution.notes.append((text, tuple(images)))
    return True


def _lookup(store: Store, session: str, name: str, *, root=None, commit=None):
    try:
        head, schedules, errors = store.schedules(session, root=root, commit=commit)
    except (ValueError, WorkspaceError):
        if store.exists(session):
            raise
        return None, None, None
    return head, schedules.get(name), errors.get(name)


def _stopped(
    spec: ScheduleSpec,
    registry: Any,
    session: str,
    manual: bool,
    *,
    approved_revision: str | None = None,
) -> str | None:
    if spec.home != session:
        return "not enabled here"
    if not manual and spec.paused:
        return "schedule paused"
    if registry.paused(session):
        return "session paused"
    check_hold = (
        registry.hold
        if approved_revision is None
        else getattr(registry, "running_hold", registry.hold)
    )
    hold = check_hold(session, spec.name, approved_revision or spec.revision)
    return None if hold is None else f"held: {hold.reason}"


def _occurrence(
    session: str,
    name: str,
    when: float,
    now: float,
    spec: ScheduleSpec | None,
    *,
    manual: bool,
    missed: int,
) -> Fire:
    timeout = 3600 if spec is None else spec.timeout
    deadline = now + timeout
    next_due = None if manual or spec is None else spec.next_after(when)
    if next_due is not None and spec.at is None:
        deadline = min(deadline, next_due - 0.001)
    if manual:
        expires = max(deadline, now + _DAY)
    elif spec is not None and spec.at is not None:
        # An edit may extend the late window within the one-day cap.
        expires = spec.at + _DAY
    else:
        expires = max(deadline, when + _DAY)
    return Fire(
        fire_id(name, when, manual=manual),
        session,
        name,
        when,
        now,
        deadline,
        expires,
        missed=missed,
        manual=manual,
        revision=None if spec is None else spec.revision,
        command="" if spec is None else spec.command,
        notify="none" if spec is None else spec.notify,
        overlap="skip" if spec is None else spec.overlap,
    )


def _compact_after(fire: Fire, spec: ScheduleSpec | None) -> float:
    """When a settled full row can give way to its occurrence id."""
    if fire.manual:
        return fire.expires
    if spec is None:
        return fire.started
    if spec.at is not None:
        return min(fire.expires, spec.at + spec.late)
    next_due = spec.next_after(fire.due)
    return min(fire.expires, next_due) if next_due is not None else fire.expires


def _decision(
    store: Store,
    fire: Fire,
    spec: ScheduleSpec | None,
    invalid: Any,
    registry: Any,
    *,
    skip: str | None = None,
) -> tuple[FireResult | None, bool]:
    from .schedule_registry import ScheduleRegistry

    def result(state: str, reason: str) -> FireResult:
        return FireResult(state, error=reason, missed=fire.missed)

    if ScheduleRegistry(store).is_delegate(fire.session):
        return result("skipped", "delegate sessions cannot run schedules"), False
    if spec is None:
        if invalid is not None:
            return result("skipped", f"invalid schedule: {invalid.message}"), False
        return result("gone", "schedule file is gone"), False
    if not fire.manual and spec.expired(fire.started):
        return result("skipped", "schedule has expired"), False
    too_early = spec.at is None and spec.since is not None and fire.due < spec.since
    if not fire.manual and (too_early or not spec.matches(fire.due)):
        return result("skipped", "stale schedule time"), False
    stop = _stopped(spec, registry, fire.session, fire.manual)
    if not fire.manual and spec.at is not None:
        if fire.started > spec.at + spec.late:
            return result("missed", "one-shot is past its late window"), False
        if stop is not None and spec.home == fire.session:
            return result("skipped", stop), True
    if skip is not None:
        if skip == "missed":
            return result("missed", "missed while the clock was down"), False
        return result("skipped", skip), False
    if not fire.manual and spec.at is None and fire.started >= fire.due + _DAY:
        return result("missed", "scheduled occurrence is more than a day late"), False
    if stop is not None:
        return result("skipped", stop), False
    if fire.deadline - fire.started < spec.timeout / 2 - 0.001:
        return result("missed", "less than half the timeout remained"), False
    return None, False


def run_fire(
    store: Store,
    session: str,
    name: str,
    *,
    registry: Any,
    open: Callable[[str, Fire], AbstractContextManager[Any]],
    due: float | datetime | None = None,
    manual: bool = False,
    now: float | None = None,
    missed: int = 0,
    skip: str | None = None,
    root: str | None = None,
    expected_revision: str | None = None,
) -> FireResult:
    """Run one occurrence at most once per occurrence key.

    The factory receives only admitted occurrences. It yields the existing
    workspace or its Toolset, and controls its lifetime. Yield the result of
    ``nontainer.adapters.wssessions.scheduled_sessions(helper)`` to grant delegation.
    The helper must use this session's shared call table and run async
    delegates on another thread's event loop.
    Yield ``scheduled_directory(ws, peers)`` from the same module to grant
    just the read-only directory without a delegation helper.

    Pass expected_revision to reject a delayed delivery if the definition
    has changed, without consuming the replacement's occurrence key.
    """
    started = time.monotonic()
    live_clock = now is None
    now = time.time() if now is None else now

    def admission_time() -> float:
        return time.time() if live_clock else now + (time.monotonic() - started)

    head, spec, invalid = _lookup(store, session, name, root=root)
    if head is None:
        return FireResult("gone", error="session is gone", missed=missed)
    if expected_revision is not None and (
        spec is None or spec.revision != expected_revision
    ):
        return FireResult("skipped", error="schedule revision changed", missed=missed)
    if manual:
        due, missed = now, 0
    elif due is None and spec is not None:
        due = spec.previous_at(now)
        if due is None or (
            spec.at is None and spec.since is not None and due < spec.since
        ):
            return FireResult("skipped", error="schedule has no due occurrence yet")
    if isinstance(due, datetime):
        due = (
            due.replace(tzinfo=timezone.utc).timestamp()
            if due.tzinfo is None
            else due.timestamp()
        )
    if due is None:
        due = math.floor(now / 60) * 60
    if not math.isfinite(due):
        raise ValueError("due must be a finite timestamp")
    if due > now:
        return FireResult("skipped", error="occurrence is not yet due", missed=missed)

    fire = _occurrence(session, name, due, now, spec, manual=manual, missed=missed)
    lease = (
        90.0
        if spec is None or spec.shortest_gap is None
        else min(90.0, spec.shortest_gap / 2)
    )
    # The watcher sleeps before its first renewal. Its regular poll period
    # can be as long as the entire lease for a one-second interval.
    table = store.calls(session, beat_every=lease / 3)
    verdict, waiting = _decision(store, fire, spec, invalid, registry, skip=skip)
    wall_started = time.time()
    if verdict is None:
        state, finished = "running", None
    else:
        state, finished = ("waiting", None) if waiting else ("skipped", wall_started)
    row = Call(
        id=fire.id,
        tool="ws-cron",
        summary=summarize(fire.command),
        state=state,
        started=wall_started,
        finished=finished,
        fork=(
            f"{session}.fire-{secrets.token_hex(6)}"
            if verdict is None and spec is not None and spec.can_write
            else None
        ),
        beat=wall_started,
        scope=fire.scope,
        run=fire.id,
        fire={
            **asdict(fire),
            "lease": lease,
            "recurring": spec is not None and spec.at is None,
            "result": None if verdict is None else asdict(verdict),
            "root": root,
            "compact_after": _compact_after(fire, spec),
            "waiting_until": spec.at + spec.late if waiting else None,
        },
    )
    if expected_revision is not None and store.repo.branches.get(session) != head:
        # Re-evaluate admission against a fresh snapshot on the next attempt.
        raise WorkspaceError("session changed during schedule admission")
    chosen, live, stopped = table.claim_fire(
        row, overlap=fire.overlap, now=wall_started
    )
    for call_id in stopped:
        replaced = table.get(call_id)
        _external_kill(registry, _fire(replaced))
    inbox = store.inbox(session, root=root)
    if live is None:
        waking = _recover(
            store,
            table,
            registry,
            inbox,
            now=now,
            exclude=fire.id if chosen is not None else None,
        )
        if chosen is None:
            return FireResult("duplicate", missed=missed, wake=waking)
        result = _result(table, chosen)
        if waiting:
            return replace(result, wake=waking)
        if result.state == "missed":
            original = table.get(fire.id)
            if original.fire and original.fire.get("was_waiting"):
                result = replace(result, error="one-shot expired while paused or held")
                _put_result(
                    table, chosen, result, note=_note(fire, result, (), force=True)
                )
        waking |= _publish(store, table, _current_row(table, fire.id), registry, inbox)
        return replace(result, wake=waking)

    timeout = threading.Event()
    timer = None
    release = False

    def stop() -> None:
        if table._request_kill(fire.id, timed_out=True):
            timeout.set()
            live._kill()

    def arm(deadline: float) -> None:
        nonlocal timer
        if timer is not None:
            timer.cancel()
        remaining = deadline - now - (time.monotonic() - started)
        if remaining <= 0:
            stop()
            return
        timer = threading.Timer(remaining, stop)
        timer.daemon = True
        timer.start()

    try:
        arm(fire.deadline)
        waking = _recover(store, table, registry, inbox, now=now, exclude=fire.id)
        try:
            with open(session, fire) as opened:
                ws, custom_inbox, terminal = _workspace(opened, session)
                if expected_revision is not None:
                    from .workspace.config import normalize_root

                    if ws.root != normalize_root(root or "/workspace"):
                        raise _AdmissionChanged("schedule workspace root changed")
                if custom_inbox is not None:
                    inbox = custom_inbox
                result = _execute(
                    store,
                    ws,
                    registry,
                    table,
                    live,
                    fire,
                    timeout,
                    arm,
                    terminal,
                    admission_time,
                    expected_revision,
                )
        except _AdmissionChanged as error:
            release = True
            return FireResult("skipped", error=str(error), missed=missed, wake=waking)
        except Exception as error:
            # If landing was already completed, its row is authoritative even
            # when releasing the workspace subsequently fails.
            current = table.get(fire.id)
            if not current.running and current.state != "lost":
                _log.warning("closing fire %s failed", fire.id, exc_info=True)
                result = _result(table, current)
            elif current.landing:
                raise  # Its outcome is owed and recovery consults commit history.
            else:
                result = _interrupted(fire, live, timeout) or FireResult(
                    "failed", error=str(error), missed=missed
                )
                _end(table, live, result)
        settled = _current_row(table, fire.id)
        if settled is None:
            return replace(
                result, wake=waking
            )  # Another clock settled and compacted it.
        if settled.state == "lost":
            waking |= _recover(store, table, registry, inbox, now=now)
            settled = _current_row(table, fire.id)
            if settled is None:
                return replace(result, wake=waking)
        if settled.fire is not None and settled.fire["result"] is not None:
            result = _result(table, settled)
        waking |= _publish(store, table, settled, registry, inbox)
        if settled.state == "held":
            _discard_older_holds(store, table)
        return replace(result, wake=waking)
    finally:
        if timer is not None:
            timer.cancel()
            if release:
                timer.join()
        live.forget()
        if release:
            # No command started. Retire our timer and live handle before
            # another revision can reuse this key, even on the same table.
            def unclaim(rows, read):
                row = rows.calls.get(fire.id)
                if row is not None and row.running and row.owner == table.owner:
                    del rows.calls[fire.id]
                return None, {}, set()

            table.records.change(unclaim)


def _workspace(
    opened: Any, session: str
) -> tuple[Workspace, Inbox | None, FireTerminal | None]:
    from .inbox import Inbox
    from .workspace import Workspace

    terminal = None
    inbox = None
    workspace = None
    parts = opened if isinstance(opened, tuple) else (opened,)
    for part in parts:
        if isinstance(part, FireTerminal):
            terminal = part
            part = terminal.workspace
        if isinstance(part, Workspace):
            workspace = part
            inbox = getattr(part, "_schedule_inbox", None) or inbox
        elif isinstance(part, Inbox):
            inbox = part
        elif isinstance(candidate := getattr(part, "workspace", None), Workspace):
            workspace = candidate
            inbox = getattr(part, "inbox", None) or inbox
    if workspace is None or workspace.session != session:
        raise WorkspaceError(
            f"open() must yield the existing workspace for {session!r}"
        )
    if terminal is not None and terminal.workspace is not workspace:
        raise WorkspaceError("the fire terminal must belong to the opened workspace")
    return workspace, inbox, terminal


def _execute(
    store: Store,
    ws: Workspace,
    registry: Any,
    table: CallTable,
    live: LiveCall,
    fire: Fire,
    timeout: threading.Event,
    arm: Callable[[float], None],
    terminal: FireTerminal | None,
    admission_time: Callable[[], float],
    expected_revision: str | None,
) -> FireResult:
    from .schedule_terminal import delegated_terminal, fire_terminal

    hold_close(ws)
    try:
        with ws.lock:
            ws._check_open()
            base, spec, invalid = _lookup(store, fire.session, fire.name, root=ws.root)
        if expected_revision is not None and (
            spec is None or spec.revision != expected_revision
        ):
            raise _AdmissionChanged("schedule revision changed")
        if base is None:
            result = FireResult("gone", error="session is gone", missed=fire.missed)
            _end(table, live, result)
            return result
        if spec is not None:
            # Selecting an immutable base before parsing ties the line and any
            # script it runs to the same commit.
            fire = replace(
                _occurrence(
                    fire.session,
                    fire.name,
                    fire.due,
                    fire.started,
                    spec,
                    manual=fire.manual,
                    missed=fire.missed,
                ),
                base=base,
            )
        if not _update(
            table,
            live,
            **asdict(fire),
            root=ws.root,
            recurring=spec is not None and spec.at is None,
            compact_after=_compact_after(fire, spec),
        ):
            return FireResult(
                "lost", base=base, error="fire lease lapsed", missed=fire.missed
            )
        refusal, waiting = _decision(store, fire, spec, invalid, registry)
        if expected_revision is not None and waiting:
            raise _AdmissionChanged(refusal.error)
        interrupted = _interrupted(fire, live, timeout)
        if interrupted is not None or refusal is not None:
            result = interrupted or replace(refusal, base=base)
            _end(table, live, result)
            return result
        assert spec is not None
        arm(fire.deadline)
        with schedule_scratch(ws, base, readonly=not spec.can_write, live=live) as (
            scratch,
            retain,
        ):
            execution = _Execution(fire, paused_at_start=spec.paused)
            scratch._schedule_fire = execution
            scratch._schedule_registry = registry
            scratch.runtime.env.update(
                schedule_environment(fire, _last_due(registry, fire.session, fire.name))
            )
            interrupted = _interrupted(fire, live, timeout)
            if interrupted is not None:
                _end(table, live, interrupted)
                return interrupted
            # Opening the workspace or preparing the scratch session can
            # cross the cutoff. Once started, the command keeps its deadline.
            if not fire.manual and spec.expired(admission_time()):
                result = FireResult(
                    "skipped",
                    base=base,
                    error="schedule has expired",
                    missed=fire.missed,
                )
                _end(table, live, result)
                return result
            if terminal is None:
                outcome = fire_terminal(scratch, fire.command)
            else:
                outcome = delegated_terminal(scratch, execution, terminal, live)
            if not spec.can_write:
                outcome = _explain_readonly(outcome)
            result = _interrupted(fire, live, timeout)
            if result is not None:
                _end(table, live, result)
                return result
            output = "\n".join(
                filter(None, (outcome.stdout.rstrip(), outcome.stderr.rstrip()))
            )
            tail = output[-_TAIL:]
            result = FireResult(
                "ok" if outcome else "failed",
                exit=outcome.exit_code,
                base=base,
                output_tail=tail,
                summary=summarize(tail.splitlines()[-1]) if tail else "",
                error=None if outcome else f"command exited {outcome.exit_code}",
                missed=fire.missed,
            )
            if execution.delegate_error and result.state == "ok":
                result = replace(result, state="failed", error=execution.delegate_error)
            if spec.can_write and scratch.uncommitted:
                scratch.commit({"tool": "ws-cron"})
            final, refused = _schedule_changes(store, scratch, base, spec.path)
            if refused:
                result = replace(
                    result,
                    state="failed",
                    error=f"a fire can only remove its own schedule file; tried to change {refused}",
                )
                _end(table, live, result)
                return result
            return _land_and_finish(
                store,
                ws,
                scratch,
                registry,
                table,
                live,
                execution,
                result,
                final=final,
                retain=retain,
                timeout=timeout,
            )
    finally:
        let_close(ws)


def _interrupted(
    fire: Fire, live: LiveCall, timeout: threading.Event
) -> FireResult | None:
    if timeout.is_set():
        return FireResult(
            "failed", base=fire.base, error="fire timed out", missed=fire.missed
        )
    if live.killed:
        return FireResult(
            "killed", base=fire.base, error="fire was killed", missed=fire.missed
        )
    return None


def _schedule_changes(
    store: Store, scratch: Workspace, base: str, path: str
) -> tuple[bool, str | None]:
    """Allow one cron change on a fire's fork: removing its definition."""
    if scratch.head == base:
        return False, None
    cron = scratch.root.rstrip("/") + "/cron"
    own = scratch.root.rstrip("/") + "/" + path
    change = store.changes(
        f"{scratch.session}@{base}", f"{scratch.session}@{scratch.head}"
    )
    final = False
    for file in change.files:
        if file.path == own and file.change == "removed":
            final = True
        elif file.path.startswith(cron + "/") or (
            file.path == cron and file.change != "metadata"
        ):
            return False, file.path
    return final, None


def _land_and_finish(
    store: Store,
    ws: Workspace,
    scratch: Workspace,
    registry: Any,
    table: CallTable,
    live: LiveCall,
    execution: _Execution,
    result: FireResult,
    *,
    final: bool,
    retain: Callable[[], None],
    timeout: threading.Event,
) -> FireResult:
    fire = execution.fire
    claim = False
    commit = None
    held = None
    note = None

    def admit(paths: list[str]) -> None:
        row = table.get(fire.id)
        if not row.running or row.owner != table.owner:
            raise CallLost(f"fire {fire.id} lost its claim before landing")
        running_hold = getattr(registry, "running_hold", registry.hold)
        if (
            registry.paused(fire.session)
            or running_hold(fire.session, fire.name, fire.revision) is not None
        ):
            raise _FireStopped("schedule was stopped")

    with ws.lock:
        for _ in range(_ATTEMPTS):
            head, current, _ = _lookup(store, fire.session, fire.name, root=ws.root)
            if current is None or _stopped(
                current,
                registry,
                fire.session,
                fire.manual and execution.paused_at_start,
                approved_revision=fire.revision,
            ):
                result = replace(result, state="killed", error="schedule was stopped")
                note = None
                break
            previous = (
                registry.fires(fire.session, fire.name, 1)
                if fire.notify == "change"
                else ()
            )
            prior_tail = previous[0].output_tail if previous else None
            note = _note(
                fire,
                result,
                execution.notes,
                final=final,
                changed=result.output_tail != prior_tail,
                earlier=current.command != fire.command,
            )
            if not _update(
                table,
                live,
                draft=_result_metadata(result),
                note=note,
                output=result.output_tail,
            ):
                return replace(result, state="lost", error="fire lease lapsed")
            if not claim:
                verdict = live._decide()
                if verdict == "drop":
                    result = _interrupted(fire, live, timeout) or replace(
                        result, state="killed", error="fire was killed"
                    )
                    note = None
                    break
                if verdict == "hold":
                    return replace(result, state="lost", error="fire lease lapsed")
                claim = True
            if scratch.head == fire.base:
                break
            try:
                if ws.uncommitted:
                    ws.commit({"tool": "land", "call": "ws-cron"})
                    continue  # The published schedule must be checked again.
                assert fire.base is not None and scratch.head is not None
                commit = ws.land(
                    f"{scratch.session}@{fire.base}",
                    f"{scratch.session}@{scratch.head}",
                    info={
                        "tool": "ws-cron",
                        "schedule": fire.name,
                        "due": fire.due,
                        "fire": fire.id,
                    },
                    expect_head=head,
                    _admit=admit,
                )
                if commit is not None and head == fire.base:
                    scratch._state_alias = (commit, scratch.head)
                break
            except HeadMoved:
                continue
            except CallLost:
                return replace(result, state="lost", error="fire lease lapsed")
            except _FireStopped as error:
                result = replace(result, state="killed", error=str(error))
                note = None
                break
            except LandConflict as conflict:
                result = replace(
                    result,
                    state="failed",
                    error=f"{conflict} Fire base {fire.base[:7]}, current head {head[:7]}.",
                )
                retain()
                held = scratch.session
                note = None
                break
            except WorkspaceError as error:
                result = replace(result, state="failed", error=str(error))
                retain()
                held = scratch.session
                note = None
                break
        else:
            result = replace(
                result, state="failed", error="session kept moving during land"
            )
            retain()
            held = scratch.session
            note = None
        result = replace(result, commit=commit)
        _end(table, live, result, note=note, held=held)
    return result


def _current_row(table: CallTable, call_id: str) -> Call | None:
    try:
        return table.get(call_id)
    except KeyError:
        return None


def _fire(row: Call) -> Fire:
    assert row.fire is not None
    return Fire(**{key: row.fire[key] for key in Fire.__dataclass_fields__})


def _result(table: CallTable, row: Call) -> FireResult:
    assert row.fire is not None
    data = dict(row.fire["result"])
    if "output_tail" not in data:
        data["output_tail"] = table.records.outputs([row.id]).get(row.id, "")
    data["outstanding"] = tuple(data.get("outstanding", ()))
    data.setdefault("missed", row.fire["missed"])
    return FireResult(**data)


def _update(
    table: CallTable, live: LiveCall, *, output: str | None = None, **change: Any
) -> bool:
    def update(rows, read):
        row = rows.calls.get(live.id)
        if row is None or not row.running or row.owner != table.owner:
            return False, {}, set()
        summary = summarize(change["command"]) if "command" in change else row.summary
        rows.calls[live.id] = replace(row, summary=summary, fire={**row.fire, **change})
        return True, {} if output is None else {row.id: output}, set()

    return table.records.change(update)


def _result_metadata(result: FireResult) -> dict[str, Any]:
    data = asdict(result)
    del data["output_tail"]
    return data


def _failure_notice(rows: CallRows, fire: dict, result: FireResult, note):
    """Decide with the result CAS so retries replay exactly the same note."""
    if fire["manual"] or not fire.get("recurring"):
        return note
    name, due = fire["name"], fire["due"]
    for key, (when, _) in list(rows.failure_notices.items()):
        if when + _DAY <= due:
            del rows.failure_notices[key]
    previous = rows.failure_notices.get(name)
    if previous and previous[0] > due:
        # A late completion cannot erase the newer decision.
        return note
    if result.state == "ok":
        rows.failure_notices.pop(name, None)
    elif (
        result.state in ("failed", "lost")
        and note
        and note["label"] == "ws-cron"
        and not note["final"]
    ):
        # Keep command output private to the existing log and inbox.
        signature = hashlib.sha256(
            f"{fire['revision']}:{result.exit}:{note['text']}".encode()
        ).hexdigest()
        if previous and previous[1] == signature:
            return None
        rows.failure_notices[name] = (due, signature)
    return note


def _put_result(
    table: CallTable,
    row: Call,
    result: FireResult,
    *,
    note: dict[str, Any] | None = None,
    held: str | None = None,
    now: float | None = None,
) -> bool:
    finished = time.time() if now is None else now
    state = {
        "ok": "done",
        "failed": "held" if held else "failed",
        "skipped": "skipped",
        "missed": "skipped",
        "gone": "skipped",
        "killed": "killed",
        "lost": "lost",
    }[result.state]

    def end(rows, read):
        current = rows.calls.get(row.id)
        if current != row:
            return False, {}, set()
        notice = _failure_notice(rows, row.fire, result, note)
        fire = {**row.fire, "result": _result_metadata(result), "note": notice}
        fire.pop("draft", None)
        rows.calls[row.id] = replace(
            row,
            state=state,
            finished=finished,
            error=result.state in ("failed", "lost"),
            commit=result.commit,
            fork=held,
            fire=fire,
        )
        return True, {row.id: result.output_tail}, set()

    return table.records.change(end)


def _end(
    table: CallTable,
    live: LiveCall,
    result: FireResult,
    *,
    note: dict[str, Any] | None = None,
    held: str | None = None,
) -> None:
    while True:
        row = table.get(live.id)
        if not row.running or row.owner != table.owner:
            return
        if row.kill_requested and not row.landing:
            if row.fire.get("timed_out"):
                result = replace(result, state="failed", error="fire timed out")
            else:
                result = replace(result, state="killed", error="fire was killed")
            note = None
        if note is None:
            note = _note(_fire(row), result, ())
        if _put_result(table, row, result, note=note, held=held):
            return


def _note(
    fire: Fire,
    result: FireResult,
    texts: Iterable[tuple[str, tuple[NoteImage, ...]]],
    *,
    final: bool = False,
    force: bool = False,
    changed: bool = False,
    earlier: bool = False,
) -> dict[str, Any] | None:
    messages = []
    images = []
    for text, attached in texts:
        if text:
            messages.append(text)
        images.extend(
            {"png": base64.b64encode(image.png).decode(), "label": image.label}
            for image in attached
        )
    explicit = bool(messages or images)
    if result.state in ("failed", "lost") and fire.notify != "none":
        messages.append(
            f"Schedule {fire.name} {result.state}. {result.error or ''}".rstrip()
        )
        if result.output_tail:
            messages.append(result.output_tail)
        messages.append(
            f"Use ws-cron log {fire.name} to inspect the result or ws-cron pause {fire.name} to pause it."
        )
    elif force and fire.notify != "none":
        messages.append(
            f"Schedule {fire.name} was missed. {result.error or ''}".rstrip()
        )
    elif fire.notify == "change" and changed and result.state == "ok":
        messages.append(
            result.output_tail or f"Schedule {fire.name} produced no output."
        )
    if not messages and not images:
        return None
    if earlier:
        messages.append(f"Ran the earlier line: `{fire.command}`")
    return {
        "text": "\n\n".join(messages),
        "images": images,
        "label": "ws-wake" if explicit else "ws-cron",
        "final": final,
    }


def _publish(
    store: Store, table: CallTable, row: Call | None, registry: Any, inbox: Inbox
) -> bool:
    """Drain the registry and inbox work owed by a settled row."""
    from .inbox import NoteImage

    if (
        row is None
        or row.fire is None
        or row.running
        or row.state == "waiting"
        or (row.recorded and row.noted)
    ):
        return False
    if row.fire["result"] is None or not store.exists(row.fire["session"]):
        return False
    wake = False
    fire = _fire(row)
    if not row.recorded:
        try:
            registry.record(
                replace(fire, started=row.started),
                replace(_result(table, row), finished=row.finished),
            )
        except Exception:
            _log.warning("recording fire %s failed", fire.id, exc_info=True)
        else:
            _delivered(table, row, recorded=True)
    if not row.noted:
        note = row.fire.get("note")
        if note is not None:
            try:
                wake = (
                    inbox.put_schedule(
                        note["text"],
                        origin=fire.name,
                        fire=fire.id,
                        command=fire.command,
                        call=fire.id,
                        label=note["label"],
                        images=[
                            NoteImage(base64.b64decode(image["png"]), image["label"])
                            for image in note["images"]
                        ],
                        final=note["final"],
                    )
                    is not None
                )
            except Exception:
                _log.warning("noting fire %s failed", fire.id, exc_info=True)
                return False
        _delivered(table, row, noted=True)
    return wake


def _delivered(table: CallTable, row: Call, **flags: bool) -> None:
    def mark(rows, read):
        current = rows.calls.get(row.id)
        if (
            current is not None
            and current.state == row.state
            and current.fire == row.fire
        ):
            fire = dict(current.fire)
            if flags.get("noted"):
                fire.pop("note", None)
            rows.calls[row.id] = replace(current, fire=fire, **flags)
        return None, {}, set()

    table.records.change(mark)


def _landed_commit(store: Store, fire: Fire) -> Commit | None:
    from kvgit import UnknownBranchError

    repo = store._kvgit_repo()
    if repo is None:
        return None
    try:
        head = repo.branches[fire.session]
    except UnknownBranchError:
        return None
    for commit in repo.log(commit=head, first_parent=True):
        if commit.hash == fire.base:
            break
        if isinstance(commit.info, dict) and commit.info.get("fire") == fire.id:
            return commit
    return None


def _recover(
    store: Store,
    table: CallTable,
    registry: Any,
    inbox: Inbox | None,
    *,
    now: float,
    exclude: str | None = None,
    root: str | None = None,
) -> bool:
    snapshot = table.records.rows()
    wall_time = time.time()
    if any(
        (
            row.fire is not None
            or (row.child in snapshot.children and snapshot.children[row.child].fire)
        )
        and table.lapsed(row, wall_time)
        for row in snapshot.calls.values()
    ):
        table.reconcile()
        snapshot = table.records.rows()
    waking = False
    trim = any(expires < now for expires in snapshot.fire_claims.values())
    held_names = set()
    discard_holds = False
    for row in snapshot.calls.values():
        if row.fire is None or row.id == exclude:
            continue
        if row.state == "held" and row.fork is not None:
            name = row.fire["name"]
            discard_holds |= name in held_names
            held_names.add(name)
        trim |= _compactable(row, now) and row.fire.get("trimming_until", 0) <= now
        if row.running or (row.recorded and row.noted):
            continue
        fire = _fire(row)
        if row.state == "waiting":
            if now <= row.fire["waiting_until"]:
                continue
            result = FireResult(
                "missed",
                error="one-shot expired while paused or held",
                missed=fire.missed,
            )
            if not _put_result(
                table, row, result, note=_note(fire, result, (), force=True)
            ):
                continue
            row = _current_row(table, row.id)
        elif row.state == "lost" and row.fire["result"] is None:
            for child in snapshot.calls.values():
                if (
                    child.child
                    and child.running
                    and child.run == row.id
                    and child.scope == row.scope
                ):
                    table._request_kill(child.id)
            draft = row.fire.get("draft")
            commit = (
                _landed_commit(store, fire)
                if draft is not None and row.landing
                else None
            )
            if commit is not None:
                data = dict(draft)
                if "output_tail" not in data:
                    data["output_tail"] = table.records.outputs([row.id]).get(
                        row.id, ""
                    )
                result = replace(FireResult(**data), commit=commit.hash)
                note = row.fire.get("note")
            else:
                result = FireResult(
                    "lost",
                    base=fire.base,
                    error="fire owner stopped renewing its lease",
                    missed=fire.missed,
                )
                note = _note(fire, result, ())
            if not _put_result(
                table,
                row,
                result,
                note=note,
                held=row.fork if commit is None else None,
                now=commit.time if commit is not None else row.finished,
            ):
                continue
            if commit is not None and row.fork is not None:
                _drop_fork(store, row.fork)
            row = _current_row(table, row.id)
        if row is not None:
            if inbox is None:
                inbox = store.inbox(fire.session, root=root)
            waking |= _publish(store, table, row, registry, inbox)
    if discard_holds:
        _discard_older_holds(store, table)
    if trim:
        _trim(store, table, now, exclude=exclude)
    return waking


def recover_fires(
    store: Store,
    session: str,
    *,
    registry: Any,
    inbox: Inbox | None = None,
    now: float | None = None,
    root: str | None = None,
) -> bool:
    """Settle lapsed fires and deliver any results these rows are owed.

    Returns whether a fresh note went into the session's inbox.
    """
    if not store.exists(session):
        return False
    return _recover(
        store,
        store.calls(session),
        registry,
        inbox,
        now=time.time() if now is None else now,
        root=root,
    )


def _drop_fork(store: Store, fork: str) -> bool:
    try:
        store.delete(fork)
    except Exception:
        _log.warning("deleting old fire fork %s failed", fork, exc_info=True)
        return False
    return True


def _discard_older_holds(store: Store, table: CallTable) -> None:
    retained = set()
    held = (
        row
        for row in table.calls()
        if row.state == "held" and row.fire is not None and row.fork is not None
    )
    for row in sorted(held, key=lambda call: call.finished or 0, reverse=True):
        name = row.fire["name"]
        if name not in retained:
            retained.add(name)
            continue
        if _drop_fork(store, row.fork):

            def clear(rows, read):
                current = rows.calls.get(row.id)
                if current is not None and current.fork == row.fork:
                    rows.calls[row.id] = replace(current, fork=None)
                return None, {}, set()

            table.records.change(clear)


def _compactable(row: Call, now: float) -> bool:
    return (
        row.fire is not None
        and row.recorded
        and row.noted
        and row.fork is None
        and now >= row.fire.get("compact_after", row.fire["expires"])
    )


def _trim(
    store: Store, table: CallTable, now: float, *, exclude: str | None = None
) -> None:
    # Fence resumes and pins before deleting branches as the idle sweep does.
    # A second clock can retry a crashed deletion after the lease, including
    # the case where the branches are gone but their records are still here.
    def trim(rows, read):
        for id, expires in list(rows.fire_claims.items()):
            if now > expires:
                del rows.fire_claims[id]
        removed = set()
        claimed = {}
        children = {}
        for child in rows.children.values():
            if child.fire is not None:
                children.setdefault(child.fire, []).append(child)
        running = {r.child for r in rows.calls.values() if r.running and r.child}
        for row in list(rows.calls.values()):
            if (
                row.id == exclude
                or not _compactable(row, now)
                or row.fire.get("trimming_until", 0) > now
            ):
                continue
            owned = children.get(row.id, ())
            if any(child.name in running for child in owned):
                continue  # A stopped synchronous runner still holds the branch.
            names = []
            for child in owned:
                if child.pinned:
                    rows.children[child.name] = replace(child, fire=None)
                else:
                    rows.children[child.name] = replace(child, expired=True)
                    names.append(child.name)
            if names:
                claimed[row.id] = names
                rows.calls[row.id] = replace(
                    row,
                    fire={
                        **row.fire,
                        "trimming": table.owner,
                        "trimming_until": now + 90,
                    },
                )
            else:
                forget(rows, row, removed)
        return claimed, {}, removed

    def forget(rows, row, removed):
        del rows.calls[row.id]
        removed.add(row.id)
        if now <= row.fire["expires"]:
            rows.fire_claims[row.id] = row.fire["expires"]

    claimed = table.records.change(trim)
    if not claimed:
        return
    names = [name for group in claimed.values() for name in group]
    try:
        gone = set(table._expire(store, names, min_age=3600))
    except Exception:
        _log.warning("expiring scheduled delegates failed", exc_info=True)
        return

    def finish(rows, read):
        removed = set()
        for id, group in claimed.items():
            row = rows.calls.get(id)
            if not row or row.fire.get("trimming") != table.owner:
                continue
            if not gone.issuperset(group):
                continue
            for name in group:
                del rows.children[name]
                for run in rows.runs(name):
                    del rows.calls[run.id]
                    removed.add(run.id)
            forget(rows, row, removed)
        return None, {}, removed

    table.records.change(finish)


def _external_kill(registry: Any, fire: Fire) -> None:
    kill = getattr(registry, "kill", None)
    if kill is not None:
        try:
            kill(fire)
        except Exception:
            _log.warning(
                "telling the registry to kill %s failed", fire.id, exc_info=True
            )


def kill_fires(
    store: Store,
    session: str,
    name: str | None = None,
    *,
    registry: Any,
    fire: str | None = None,
) -> int:
    """Stop running occurrences for a schedule or one named occurrence."""
    if not store.exists(session):
        return 0
    table = store.calls(session)
    stopped = 0
    for row in table.calls():
        if (
            row.fire is not None
            and row.running
            and (name is None or row.fire["name"] == name)
            and (fire is None or row.id == fire)
            and table.kill(row.id)
        ):
            _external_kill(registry, _fire(row))
            stopped += 1
    return stopped


def one_shot_settled(
    store: Store | None,
    session: str,
    schedule: ScheduleSpec,
    *,
    now: float | None = None,
) -> bool:
    """Whether an ``@at`` file may be swept by the agent's adding verb."""
    if schedule.at is None:
        return False
    rows = (
        store.calls(session).records.rows()
        if store is not None and store.exists(session)
        else CallRows()
    )
    return _one_shot_settled(schedule, rows, time.time() if now is None else now)


def _one_shot_settled(schedule: ScheduleSpec, rows: CallRows, now: float) -> bool:
    if schedule.at is None:
        return False
    occurrence = fire_id(schedule.name, schedule.at)
    if occurrence in rows.fire_claims:
        return True
    if row := rows.calls.get(occurrence):
        return not row.running and row.state != "waiting"
    return now > schedule.at + schedule.late


def _test_inputs(
    ws: Workspace, schedule: ScheduleSpec
) -> tuple[str, str, float, float | None]:
    now = time.time()
    session = getattr(ws, "_schedule_home", ws.session)
    registry = getattr(ws, "_schedule_registry", None)
    last_due = (
        _last_due(registry, session, schedule.name) if registry is not None else None
    )
    base = ws.head
    if base is None:
        raise WorkspaceError("testing a schedule needs a committed workspace")
    return session, base, now, last_due


def run_schedule_test(
    ws: Workspace, schedule: ScheduleSpec, *, request: ScheduleTest | None = None
) -> TerminalResult:
    """Try a definition in a disposable fork with the fire's restrictions."""
    from .schedule_terminal import fire_terminal

    if request is None:
        session, base, now, last_due = _test_inputs(ws, schedule)
    else:
        session, now, last_due = request.session, request.now, request.last_due
        base = request.commit
    fire = _occurrence(
        session, schedule.name, now, now, schedule, manual=True, missed=0
    )
    with schedule_scratch(
        ws,
        base,
        readonly=not schedule.can_write,
        working=request is None,
        source_session=request.snapshot if request is not None else None,
    ) as (scratch, _):
        test_base = scratch.head
        assert test_base is not None
        scratch._schedule_test = True
        scratch._schedule_fire = _Execution(fire)
        scratch.runtime.env.update(schedule_environment(fire, last_due))
        outcome = fire_terminal(scratch, schedule.command)
        if not schedule.can_write:
            outcome = _explain_readonly(outcome)
        assert scratch.store is not None
        _, refused = _schedule_changes(scratch.store, scratch, test_base, schedule.path)
        if refused:
            message = f"a fire can only remove its own schedule file; tried to change {refused}"
            stderr = "\n".join(filter(None, (outcome.stderr, message)))
            return replace(
                outcome, exit_code=outcome.exit_code or 1, stderr=stderr, commit=None
            )
        return replace(outcome, commit=None)


def _explain_readonly(outcome: TerminalResult) -> TerminalResult:
    if not outcome and "accepts no writes" in outcome.stderr:
        return replace(outcome, stderr=f"{outcome.stderr.rstrip()}\n{_READ_ONLY}")
    return outcome


def _last_due(registry: Any, session: str, name: str) -> float | None:
    last_success = getattr(registry, "last_success", None)
    if last_success is not None:
        return last_success(session, name)
    for record in registry.fires(session, name, 50):
        if record.state == "ok":
            return record.due
    return None
