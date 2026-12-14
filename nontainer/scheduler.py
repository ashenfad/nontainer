"""The in-process schedule clock. Embedders name the sessions it may serve."""

from __future__ import annotations

import hashlib
import logging
import posixpath
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from math import ceil

from .errors import CommitNotFoundError, WorkspaceError
from .schedule_fires import (
    FireResult,
    _result,
    fire_id,
    kill_fires,
    recover_fires,
    run_fire,
)
from .schedule_registry import ScheduleRegistry
from .schedule_specs import ScheduleSpec
from .store import Ref
from .workspace.config import normalize_root

_log = logging.getLogger(__name__)
_DAY = 86400
_HEARTBEAT_INTERVAL = 60
_MAX_MISSED_RECORDS = 50


def _emit(callback, *args):
    if callback is not None:
        try:
            callback(*args)
        except Exception:
            _log.exception("schedule callback failed for %s", args[0])


def reconcile(
    store, session, apply=None, *, registry=None, root=None, now=None, on_wake=None
):
    """Apply committed definitions and recover owed notes, signaling on_wake for new notes."""
    registry = registry if registry is not None else ScheduleRegistry(store)
    head, specs, errors = store.schedules(session, root=root)
    if head is None:
        return head, specs, errors
    before = registry.reconciled(session)
    inbox = store.inbox(session, root=root)
    waking = False
    if head != before:
        old = {}
        if before:
            try:
                old = store.schedules(session, root=root, commit=before)[1]
            except CommitNotFoundError:
                # A restored or re-created branch can have a different history.
                pass
        for name, spec in old.items():
            if spec.state == "active" and (
                name not in specs or specs[name].state != "active"
            ):
                kill_fires(store, session, name, registry=registry)
        for name, spec in specs.items():
            if spec.state == "active" and (
                name not in old or old[name].state != "active"
            ):
                registry.activated(session, name)
        pending = inbox.pending()
        for note in pending:
            if (
                note.origin
                and note.origin not in specs
                and note.origin not in errors
                and not note.final
            ):
                inbox.withdraw(note.id)
        for name, error in errors.items():
            inbox.put(
                f"{error.path}: {error.message}",
                id="cron-invalid:"
                + hashlib.sha256(f"{name}/{error.revision}".encode()).hexdigest(),
                if_absent=True,
                kind="mechanism",
                label="ws-cron",
                origin=name,
                hold=True,
            )
        if errors:
            waking = bool(
                {note.id for note in inbox.pending() if note.origin}
                - {note.id for note in pending}
            )
        if apply is not None:
            apply(session, old, specs)
        registry.mark_reconciled(session, head)
    waking |= recover_fires(store, session, registry=registry, inbox=inbox, now=now)
    if waking:
        _emit(on_wake, session)
    return head, specs, errors


@dataclass
class _ClockState:
    head: str
    root: str | None
    specs: dict[str, ScheduleSpec]
    cursor: float
    heartbeat: float | None


@dataclass(frozen=True)
class ScheduleOccurrence:
    """A due command for a host worker. Serialize with dataclasses.asdict."""

    session: str
    root: str | None
    name: str
    due: float
    missed: int
    revision: str

    def run(self, store, *, registry, open, now=None) -> FireResult:
        """Admit against the shared store using the worker's clock by default."""
        if not self.revision:
            raise ValueError("a schedule occurrence needs its expected revision")
        return run_fire(
            store,
            self.session,
            self.name,
            registry=registry,
            open=open,
            due=self.due,
            missed=self.missed,
            root=self.root,
            now=now,
            expected_revision=self.revision,
        )

    @property
    def key(self) -> tuple[str, str, float]:
        return self.session, self.name, self.due


@dataclass(frozen=True)
class _Job:
    occurrence: ScheduleOccurrence
    reason: str | None


class Scheduler:
    """Tick a fixed or callable set of session names on a shared store.

    Pass the same registry and workspace root used to configure the toolsets.
    `open(session, fire)` supplies a context manager over a live workspace or
    toolset, and must only open existing sessions. Alternatively pass
    `submit(occurrence)` returning a concurrent.futures.Future for the worker's
    FireResult. Fail the future on a lost acknowledgement. The host owns
    that executor and its shutdown. `on_result(session, result)`
    receives outcomes and `on_wake(session)` signals newly delivered notes,
    including recovered notes. Use tick() for a host-driven clock, or
    start()/close() for a background clock. tick() returns this tick's futures.
    """

    def __init__(
        self,
        store,
        sessions,
        *,
        open=None,
        submit: Callable[[ScheduleOccurrence], Future[FireResult]] | None = None,
        registry=None,
        on_result=None,
        on_wake=None,
        root=None,
        interval=3.0,
        max_workers=8,
        per_session=2,
    ):
        if not interval > 0 or max_workers < 1 or per_session < 1:
            raise ValueError("interval and concurrency limits must be positive")
        if open is None and submit is None:
            raise TypeError("Scheduler requires open or submit")
        self.store = store
        self.sessions = sessions if callable(sessions) else tuple(sessions)
        self._default_registry = ScheduleRegistry(store)
        self.registry = registry if registry is not None else self._default_registry
        self.open = open
        self.submit = submit
        self.root = root
        self.on_result = on_result
        self.on_wake = on_wake
        self.interval = interval
        self._pool = (
            ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="ws-cron")
            if submit is None
            else None
        )
        self._max_workers = max_workers
        self._per_session = per_session
        self._running = Counter()
        self._pending: dict[tuple[str, str, float], _Job] = {}
        self._retry: dict[tuple[str, str, float], _Job] = {}
        self._states: dict[str, _ClockState] = {}
        self._lock = threading.RLock()
        self._stopped = threading.Event()
        self._thread = None

    def tick(self, *, now=None):
        """Reconcile served sessions and dispatch due occurrences without waiting."""
        with self._lock:
            if self._stopped.is_set():
                raise RuntimeError("scheduler is closed")
            # A worker can start later than this poll. Use its live clock
            # at admission unless the host supplied an explicit tick time.
            dispatch_time = now
            now = time.time() if now is None else now
            names = set(self.sessions() if callable(self.sessions) else self.sessions)
            for removed in self._states.keys() - names:
                del self._states[removed]
            jobs = {}
            visited = set()
            recovered = set()
            for session in sorted(names):
                try:
                    items = self._poll(session, now, recovered.add)
                except Exception:
                    _log.exception("reconciling schedules for %s failed", session)
                    continue
                if session in self._states:
                    visited.add(session)
                    jobs.update((job.occurrence.key, job) for job in items)
            for key, job in list(self._retry.items()):
                item = job.occurrence
                if item.session not in self._states:
                    del self._retry[key]
                    continue
                if item.session not in visited:
                    continue
                try:
                    if self.submit is not None and self._recover_submission(
                        item, recovered
                    ):
                        jobs.pop(key, None)
                    else:
                        jobs.setdefault(key, job)
                except Exception:
                    _log.exception("checking scheduled occurrence %s failed", key)
                    jobs.pop(key, None)
            for session in recovered:
                _emit(self.on_wake, session)
            futures = []
            # Reserve workers for current occurrences before recording a
            # historical backlog. No skipped occurrence opens a workspace.
            for job in sorted(jobs.values(), key=lambda item: item.reason is not None):
                future = self._dispatch(job, dispatch_time)
                if future is not None:
                    futures.append(future)

            safe = {session: self._states[session].cursor for session in visited}
            for session, _, due in self._pending.keys() | self._retry.keys():
                if session in safe:
                    safe[session] = min(safe[session], due - 1)
            for session, cursor in safe.items():
                state = self._states[session]
                if (
                    state.heartbeat is None
                    or cursor >= state.heartbeat + _HEARTBEAT_INTERVAL
                ):
                    self.registry.beat(session, cursor)
                    state.heartbeat = cursor
            return futures

    def _poll(self, session, now, on_wake):
        root = self.root(session) if callable(self.root) else self.root
        if root is not None:
            root = normalize_root(root)
        head = self.store.repo.branches.get(session)
        # Delegation belongs to the store even with a host-supplied registry.
        if head is None or self._default_registry.is_delegate(session):
            self._states.pop(session, None)
            return []
        state = self._states.get(session)
        if state is not None and state.head != head and state.root == root:
            if not self._changed(session, root, state.head, head):
                self.registry.mark_reconciled(session, head)
                state.head = head
        if state is None or head != state.head or root != state.root:
            head, specs, _ = reconcile(
                self.store,
                session,
                registry=self.registry,
                root=root,
                now=now,
                on_wake=on_wake,
            )
            if head is None:
                self._states.pop(session, None)
                return []
            heartbeat = state.heartbeat if state else self.registry.heartbeat(session)
            cursor = state.cursor if state else heartbeat
            state = self._states[session] = _ClockState(
                head, root, specs, now if cursor is None else cursor, heartbeat
            )
        elif recover_fires(
            self.store, session, registry=self.registry, now=now, root=root
        ):
            on_wake(session)

        jobs = []
        session_paused = self.registry.paused(session)
        call_rows = None
        for spec in state.specs.values():
            if spec.home != session or spec.expired(now):
                continue
            stopped = (
                spec.paused
                or session_paused
                or self.registry.hold(session, spec.name, spec.revision)
            )
            if spec.at is not None:
                if not spec.at <= now <= spec.at + spec.late:
                    continue
                if call_rows is None:
                    call_rows = self.store.calls(session).records.rows()
                occurrence = fire_id(spec.name, spec.at)
                if occurrence in call_rows.fire_claims:
                    continue
                row = call_rows.calls.get(occurrence)
                if row is not None and (row.state != "waiting" or stopped):
                    continue
            elif stopped:
                continue
            jobs.extend(
                _Job(
                    ScheduleOccurrence(
                        session, root, spec.name, due, missed, spec.revision
                    ),
                    "paused or held" if stopped and self.submit is not None else reason,
                )
                for due, missed, reason in _occurrences(spec, state.cursor, now)
            )
        state.cursor = max(state.cursor, now)
        return jobs

    def _changed(self, session, root, before, after):
        try:
            change = self.store.changes(Ref(session, before), Ref(session, after))
        except WorkspaceError:
            # An unavailable diff (including a legacy layout) can always
            # fall back to reading the definitions.
            return True
        directory = posixpath.join(root or "/workspace", "cron")
        return any(
            file.change != "metadata"
            and (file.path == directory or file.path.startswith(directory + "/"))
            for file in change.files
        )

    def _recover_submission(self, item, recovered):
        """A transport error can arrive after the worker took the claim."""
        table = self.store.calls(item.session)
        rows = table.records.rows()
        call = fire_id(item.name, item.due)
        row = rows.calls.get(call)
        if call in rows.fire_claims:
            result = FireResult("duplicate", missed=item.missed)
        elif row is None:
            state = self._states[item.session]
            spec = state.specs.get(item.name)
            if state.root == item.root and spec and spec.revision == item.revision:
                return False
            result = FireResult(
                "skipped", error="schedule revision changed", missed=item.missed
            )
        elif row.state != "waiting" and not (row.noted and row.recorded):
            return True  # Leave it in _retry until it settles or its lease lapses.
        else:
            result = _result(table, row)
        # A worker may have published and cleared the owed note before
        # losing its reply. Recovery alone would not signal that delivery.
        if self.on_wake is not None or self.on_result is not None:
            inbox = self.store.inbox(item.session, root=item.root)
            if any(note.call == call for note in inbox.pending()):
                recovered.add(item.session)
                result = replace(result, wake=True)
        del self._retry[item.key]
        _emit(self.on_result, item.session, result)
        return True

    def _submit(self, item, reason, now):
        if reason is None and self.submit is not None:
            future = self.submit(item)
            if not isinstance(future, Future):
                raise TypeError("submit must return a concurrent.futures.Future")
            return future

        kwargs = dict(
            registry=self.registry,
            open=self.open,
            due=item.due,
            now=now,
            missed=item.missed,
            skip=reason,
            root=item.root,
        )
        if reason is None:
            return self._pool.submit(
                run_fire, self.store, item.session, item.name, **kwargs
            )
        # Skips never open a workspace. A host clock also fences them
        # against edits, just as it does the jobs sent to the worker.
        if self.submit is not None:
            kwargs["expected_revision"] = item.revision
        future = Future()
        future.set_result(run_fire(self.store, item.session, item.name, **kwargs))
        return future

    def _dispatch(self, job, now):
        item = job.occurrence
        key = item.key
        if key in self._pending:
            return None
        retry = self._retry.pop(key, None)
        self._pending[key] = job
        reason = job.reason
        if (
            sum(self._running.values()) >= self._max_workers
            or self._running[item.session] >= self._per_session
        ):
            reason = reason or "queue full"

        def completed(work):
            try:
                result = work.result()
                if not isinstance(result, FireResult):
                    raise TypeError("schedule worker must return a FireResult")
            except BaseException as error:
                failure = error
            else:
                failure = None
            # A timed-out worker can still take the claim between our
            # recovery check and retry. Follow that claim to completion.
            racing = (
                failure is None
                and retry is not None
                and self.submit is not None
                and result.state == "duplicate"
            )
            with self._lock:
                self._pending.pop(key)
                if reason is None:
                    self._running[item.session] -= 1
                if (failure is not None or racing) and item.session in self._states:
                    self._retry[key] = job
                    if racing:
                        return
            if failure is not None:
                _log.error("scheduled occurrence %s failed", key, exc_info=failure)
                return
            _emit(self.on_result, item.session, result)
            if result.wake:
                _emit(self.on_wake, item.session)

        if reason is None:
            self._running[item.session] += 1
        try:
            future = self._submit(item, reason, now)
        except Exception as error:
            future = Future()
            future.set_exception(error)
        future.add_done_callback(completed)
        return future

    def start(self):
        with self._lock:
            if self._stopped.is_set():
                raise RuntimeError("scheduler is closed")
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="schedule-clock", daemon=True
                )
                self._thread.start()
        return self

    def _run(self):
        while not self._stopped.is_set():
            try:
                self.tick()
            except Exception:
                _log.exception("schedule clock tick failed")
            self._stopped.wait(self.interval)

    def close(self):
        with self._lock:
            self._stopped.set()
        if self._thread is not None:
            self._thread.join()
        if self._pool is not None:
            self._pool.shutdown()


def _occurrences(spec, cursor, now):
    """Yield the latest due and a bounded tail of out-of-window misses."""
    if spec.at is not None:
        if spec.at <= now:
            yield spec.at, 0, None
        return
    if spec.since is None or now < cursor:
        return
    start = max(cursor, spec.since)
    latest = spec.previous_at(now)
    if latest is None or latest <= start:
        return

    next_due = spec.next_after(latest)
    window = _DAY if next_due is None else min(next_due - latest, _DAY)
    cutoff = now - window
    if latest < cutoff:
        yield latest, 0, "missed"
    else:
        due = spec.previous_at(latest - 1)
        missed = 0
        while due is not None and due > start and due >= cutoff:
            missed += 1
            due = spec.previous_at(due - 1)
        yield latest, missed, None

    due = spec.previous_at(min(latest - 1, ceil(cutoff) - 1))
    for _ in range(_MAX_MISSED_RECORDS):
        if due is None or due <= start or due < now - _DAY:
            break
        yield due, 0, "missed"
        due = spec.previous_at(due - 1)
