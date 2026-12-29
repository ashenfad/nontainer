"""Durable host controls and history beside a session's versioned schedules."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .schedule_fires import Fire, FireResult
    from .schedule_specs import ScheduleError, ScheduleSpec
    from .store import Store

from ._kvdoc import CHANGE_ATTEMPTS, compact_json, drop_prefixes
from .calltable import CallRows, _decode_rows, _shared_call_state_key
from .errors import WorkspaceError

_PREFIX = "@nontainer/schedules/"


@dataclass(frozen=True)
class Hold:
    reason: str


@dataclass(frozen=True)
class FireRecord:
    id: str
    name: str
    due: float
    state: str
    exit: int | None
    duration: float
    commit: str | None
    base: str | None
    output_tail: str
    summary: str
    error: str | None
    missed: int

    started: float | None = None
    """Unix time the fire was admitted, or None for a skipped or older record."""
    finished: float | None = None
    """Unix time the outcome finished or was observed, if recorded."""


_State = Literal["active", "paused", "held", "not enabled here", "done", "running"]


@dataclass(frozen=True)
class ScheduleStatus:
    spec: ScheduleSpec
    state: _State
    next_due: float | None
    hold: Hold | None
    last: FireRecord | None
    counts: dict[str, int]


@dataclass(frozen=True)
class ScheduleSnapshot:
    commit: str | None
    schedules: dict[str, ScheduleStatus]
    errors: dict[str, ScheduleError]
    paused: bool = False


def _record_from_row(job, row) -> FireRecord:
    started, finished = job.get("times", {}).get(row["id"], (None, None))
    return FireRecord(**row, started=started, finished=finished)


def _job_status(job, day: str) -> tuple[FireRecord | None, dict[str, int]]:
    records = job.get("records", [])
    last = _record_from_row(job, records[0]) if records else None
    return last, job.get("days", {}).get(day, {})


def _running_names(calls: CallRows) -> set[str]:
    return {
        call.fire["name"]
        for call in calls.calls.values()
        if call.running and call.fire is not None
    }


def _effective_state(
    spec: ScheduleSpec,
    calls: CallRows,
    now: float,
    *,
    delegate: bool,
    paused: bool,
    held: bool,
    running: set[str],
) -> tuple[_State, float | None]:
    """Use the same eligibility rules for committed and working definitions."""
    from .schedule_fires import _one_shot_settled, fire_id

    if spec.state == "not enabled here" or delegate:
        return "not enabled here", None
    if spec.expired(now):
        return ("running" if spec.name in running else "done"), None
    if _one_shot_settled(spec, calls, now):
        return "done", None
    if spec.paused or paused:
        return "paused", None
    if held:
        return "held", None
    if spec.at is None:
        return ("running" if spec.name in running else "active"), spec.next_nominal(now)
    occurrence = calls.calls.get(fire_id(spec.name, spec.at))
    if occurrence is not None and occurrence.running:
        return "running", None
    # Hosts can still dispatch a late one-shot at its original due time.
    return "active", spec.at if now <= spec.at + spec.late else None


class ScheduleRegistry:
    """Default schedule runtime state on the store's shared KV.

    A hold survives removing the file or rewinding the branch. Approval is
    opt-in and is bound to the exact bytes a fire is about to execute.
    """

    def __init__(
        self,
        store: Store,
        *,
        history: int = 50,
        auto_pause: int | None = None,
        require_approval: bool = False,
    ):
        if history < 1 or (auto_pause is not None and auto_pause < 1):
            raise ValueError("history and auto_pause must be positive")
        self.store = store
        self.history = history
        self.auto_pause = auto_pause
        self.require_approval = require_approval

    def _kv(self, session):
        return self.store._shared_kv(
            "schedules", session, "schedule registry", "a kvgit store"
        )

    def _key(self, session, part):
        return f"{_PREFIX}{session}/{part}"

    def _read(self, session, part="session"):
        raw = self._kv(session).get(self._key(session, part))
        return json.loads(raw) if raw else {}

    def _update(self, session, edit, *, part="session"):
        kv = self._kv(session)
        key = self._key(session, part)
        for _ in range(CHANGE_ATTEMPTS):
            raw = kv.get(key)
            data = json.loads(raw) if raw else {}
            edit(data)
            encoded = compact_json(data)
            if encoded == raw or kv.cas_many({key: raw}, {key: encoded}):
                return
        raise WorkspaceError(f"schedule registry for {session!r} kept changing")

    def mark_delegate(self, session):
        self._update(session, lambda data: data.update(delegate=True))

    def is_delegate(self, session):
        return self._read(session).get("delegate", False)

    def hold(self, session: str, name: str, revision: str) -> Hold | None:
        return self._hold(self._read(session), name, revision)

    def _hold(self, state, name: str, revision: str) -> Hold | None:
        if reason := state.get("holds", {}).get(name):
            return Hold(reason)
        if self.require_approval and revision != state.get("approvals", {}).get(name):
            return Hold("awaiting approval")
        return None

    def running_hold(self, session: str, name: str, revision: str) -> Hold | None:
        """Only an explicit host hold stops a fire admitted on this revision."""
        reason = self._read(session).get("holds", {}).get(name)
        return Hold(reason) if reason else None

    def set_hold(self, session, name, reason):
        if reason:
            self._update(
                session,
                lambda data: data.setdefault("holds", {}).update({name: reason}),
            )
            return
        # Clear the hold and its failure streak together. A racing failed
        # fire is counted on exactly one side of the operator's release.
        kv = self._kv(session)
        control = self._key(session, "session")
        job_key = self._key(session, f"jobs/{name}")
        for _ in range(CHANGE_ATTEMPTS):
            raw = kv.get(control)
            state = json.loads(raw) if raw else {}
            if state.get("holds", {}).pop(name, None) is None:
                return
            job_raw = kv.get(job_key)
            expected = {control: raw, job_key: job_raw}
            writes = {control: compact_json(state)}
            if job_raw:
                job = json.loads(job_raw)
                job["failures"] = 0
                writes[job_key] = compact_json(job)
            if kv.cas_many(expected, writes):
                return
        raise WorkspaceError(f"schedule hold for {session!r}/{name!r} kept changing")

    def approve(self, session, name, revision):
        self._update(
            session,
            lambda data: data.setdefault("approvals", {}).update({name: revision}),
        )

    def pause_session(self, session):
        self._update(session, lambda data: data.update(paused=True))
        from .schedule_fires import kill_fires

        kill_fires(self.store, session, registry=self)

    def resume_session(self, session):
        self._update(session, lambda data: data.update(paused=False))

    def drop(self, sessions):
        """Stop live fires and remove registry state before deleting sessions."""
        from .schedule_fires import kill_fires

        names = {sessions} if isinstance(sessions, str) else set(sessions)
        for name in names:
            kv = self._kv(name)
            kill_fires(self.store, name, registry=self)
            drop_shared(kv, [name])

    def paused(self, session):
        return self._read(session).get("paused", False)

    def reconciled(self, session):
        return self._read(session).get("commit")

    def mark_reconciled(self, session, commit):
        self._update(session, lambda data: data.update(commit=commit))

    def heartbeat(self, session):
        return self._read(session).get("heartbeat")

    def beat(self, session, now):
        self._update(
            session,
            lambda data: data.update(heartbeat=max(now, data.get("heartbeat", now))),
        )

    def last_success(self, session: str, name: str) -> float | None:
        return self._read(session, f"jobs/{name}").get("last_success")

    def activated(self, session, name):
        def reset(job):
            if job:
                job["failures"] = 0

        self._update(session, reset, part=f"jobs/{name}")

    def status(self, session, name):
        job = self._read(session, f"jobs/{name}")
        last, counts = _job_status(job, str(int(time.time() // 86400)))
        return {"last": last, "counts": counts}

    def statuses(
        self, session: str, *, root: str | None = None, now: float | None = None
    ) -> ScheduleSnapshot:
        """Read committed schedules and their effective status for one session.

        Definitions come from one commit. The pause flag, holds, history,
        and call state are read in one shared state batch. If the
        branch changes during the read, retry against its new head.
        ``now`` is a Unix timestamp used to determine next due times and counts.
        """
        now = time.time() if now is None else now
        day = str(int(now // 86400))
        for _ in range(CHANGE_ATTEMPTS):
            commit, specs, errors = self.store.schedules(session, root=root)
            if commit is None:
                return ScheduleSnapshot(None, {}, errors)
            control_key = self._key(session, "session")
            job_keys = {name: self._key(session, f"jobs/{name}") for name in specs}
            calls_key = _shared_call_state_key(session)
            keys = [control_key, *job_keys.values()]
            if specs:
                keys.append(calls_key)
            raw = self._kv(session).get_many(keys)
            if self.store.repo.branches.get(session) == commit:
                break
        else:
            raise WorkspaceError(f"schedule status for {session!r} kept changing")

        control = json.loads(raw.get(control_key, b"{}"))
        paused = control.get("paused", False)
        calls = _decode_rows(raw[calls_key]) if calls_key in raw else CallRows()
        running = _running_names(calls)
        statuses = {}
        for name, spec in specs.items():
            hold = self._hold(control, name, spec.revision)
            last, counts = _job_status(json.loads(raw.get(job_keys[name], b"{}")), day)
            state, next_due = _effective_state(
                spec,
                calls,
                now,
                delegate=control.get("delegate", False),
                paused=paused,
                held=hold is not None,
                running=running,
            )
            statuses[name] = ScheduleStatus(spec, state, next_due, hold, last, counts)
        return ScheduleSnapshot(commit, statuses, errors, paused)

    def fires(self, session: str, name: str, n: int | None = 10) -> list[FireRecord]:
        """History in descending due order, sorted before trimming on write."""
        if n is not None and n < 0:
            raise ValueError("n must be non-negative")
        job = self._read(session, f"jobs/{name}")
        return [_record_from_row(job, row) for row in job.get("records", [])[:n]]

    def record(self, fire: Fire, result: FireResult) -> None:
        finished = result.finished if result.finished is not None else time.time()
        day = int(fire.due // 86400)
        record = FireRecord(
            fire.id,
            fire.name,
            fire.due,
            result.state,
            result.exit,
            max(0, finished - fire.started),
            result.commit,
            result.base,
            result.output_tail,
            result.summary,
            result.error,
            result.missed,
        )

        session = fire.session
        kv = self._kv(session)
        key = self._key(session, f"jobs/{fire.name}")
        receipts = self._key(session, f"receipts/{fire.name}/")
        bucket = f"{receipts}{day}"
        for _ in range(CHANGE_ATTEMPTS):
            raw = kv.get(key)
            job = json.loads(raw) if raw else {}
            days = job.setdefault("days", {})
            horizon = max(day, job.get("horizon", day))
            if day < horizon - 29:
                return
            job["horizon"] = horizon
            # The job's CAS serializes writers to its receipt buckets. Reading
            # only today's receipts keeps a heartbeat or approval check cheap.
            seen_raw = kv.get(bucket)
            seen = json.loads(seen_raw) if seen_raw else []
            if fire.id in seen:
                return
            seen.append(fire.id)
            expired = [old for old in days if int(old) < horizon - 29]
            for old in expired:
                del days[old]
            counts = days.setdefault(str(day), {})
            counts[result.state] = counts.get(result.state, 0) + 1
            records = job.setdefault("records", [])
            row = asdict(record)
            del row["started"], row["finished"]
            records.append(row)
            records.sort(key=lambda row: (row["due"], row["id"]), reverse=True)
            del records[self.history :]
            # Keep timestamps beside the rows so older readers can still
            # construct their FireRecord from the unchanged row shape.
            times = job.setdefault("times", {})
            started = (
                None if result.state in {"skipped", "gone", "missed"} else fire.started
            )
            times[fire.id] = [started, finished]
            job["times"] = {
                row["id"]: times[row["id"]] for row in records if row["id"] in times
            }
            expected = {key: raw, bucket: seen_raw}
            writes = {bucket: compact_json(seen)}
            if result.state == "ok":
                job["last_success"] = max(job.get("last_success", fire.due), fire.due)
                job["failures"] = 0
            elif result.state in {"failed", "lost"}:
                job["failures"] = job.get("failures", 0) + 1
                if self.auto_pause and job["failures"] >= self.auto_pause:
                    control_key = self._key(session, "session")
                    control_raw = kv.get(control_key)
                    controls = json.loads(control_raw) if control_raw else {}
                    controls.setdefault("holds", {}).setdefault(
                        fire.name, f"auto-paused after {job['failures']} failed fires"
                    )
                    expected[control_key] = control_raw
                    writes[control_key] = compact_json(controls)
            writes[key] = compact_json(job)
            if kv.cas_many(expected, writes, [receipts + old for old in expired]):
                return
        raise WorkspaceError(
            f"schedule history for {session!r}/{fire.name!r} kept changing"
        )


def _shared_commit(kv, session: str) -> str | None:
    """:meth:`ScheduleRegistry.reconciled`, read straight from ``kv``."""
    raw = kv.get(f"{_PREFIX}{session}/session")
    return json.loads(raw).get("commit") if raw else None


def drop_shared(kv, sessions):
    drop_prefixes(kv, (f"{_PREFIX}{name}/" for name in sessions))
