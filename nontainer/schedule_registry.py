"""Durable host controls and history beside a session's versioned schedules."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .schedule_fires import Fire, FireResult
    from .store import Store

from ._kvdoc import CHANGE_ATTEMPTS, compact_json, drop_prefixes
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
        state = self._read(session)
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
        recent = job.get("records", [])
        day = str(int(time.time() // 86400))
        counts = job.get("days", {}).get(day, {})
        return {"last": FireRecord(**recent[0]) if recent else None, "counts": counts}

    def fires(self, session: str, name: str, n: int | None = 10) -> list[FireRecord]:
        if n is not None and n < 0:
            raise ValueError("n must be non-negative")
        records = self._read(session, f"jobs/{name}").get("records", [])
        return [FireRecord(**row) for row in records[:n]]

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
            records.append(asdict(record))
            records.sort(key=lambda row: (row["due"], row["id"]), reverse=True)
            del records[self.history :]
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


def drop_shared(kv, sessions):
    drop_prefixes(kv, (f"{_PREFIX}{name}/" for name in sessions))
