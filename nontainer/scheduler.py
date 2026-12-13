"""The in-process schedule clock. Embedders name the sessions it may serve."""

from __future__ import annotations

import hashlib
import logging
import posixpath
import threading
import time
from collections import Counter
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import dataclass
from math import ceil

from .errors import CommitNotFoundError, WorkspaceError
from .schedule_fires import fire_id, kill_fires, recover_fires, run_fire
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
class _Occurrence:
    session: str
    root: str | None
    name: str
    due: float
    missed: int
    reason: str | None

    @property
    def key(self) -> tuple[str, str, float]:
        return self.session, self.name, self.due


class Scheduler:
    """Tick a fixed or callable set of session names on a shared store.

    Pass the same registry and workspace root used to configure the toolsets.
    `open(session, fire)` supplies a context manager over a live workspace or
    toolset, and must only open existing sessions. `on_result(session, result)`
    receives outcomes and `on_wake(session)` signals newly delivered notes,
    including recovered notes. Use tick() for a host-driven clock, or
    start()/close() for a background clock. tick() returns this tick's futures.
    """

    def __init__(
        self,
        store,
        sessions,
        *,
        open,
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
        self.store = store
        self.sessions = sessions if callable(sessions) else tuple(sessions)
        self._default_registry = ScheduleRegistry(store)
        self.registry = registry if registry is not None else self._default_registry
        self.open = open
        self.root = root
        self.on_result = on_result
        self.on_wake = on_wake
        self.interval = interval
        self._pool = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="ws-cron"
        )
        self._max_workers = max_workers
        self._per_session = per_session
        self._running = Counter()
        self._pending: dict[tuple[str, str, float], _Occurrence] = {}
        self._retry: dict[tuple[str, str, float], _Occurrence] = {}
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
            for session in sorted(names):
                try:
                    items = self._poll(session, now)
                except Exception:
                    _log.exception("reconciling schedules for %s failed", session)
                    continue
                if session in self._states:
                    visited.add(session)
                    jobs.update((job.key, job) for job in items)
            for key, job in list(self._retry.items()):
                if job.session in visited:
                    jobs.setdefault(key, job)
                elif job.session not in self._states:
                    del self._retry[key]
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

    def _poll(self, session, now):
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
                on_wake=self.on_wake,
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
            _emit(self.on_wake, session)

        jobs = []
        session_paused = self.registry.paused(session)
        call_rows = None
        for spec in state.specs.values():
            if spec.home != session or spec.expired(now):
                continue
            if spec.at is not None:
                if not spec.at <= now <= spec.at + spec.late:
                    continue
                if call_rows is None:
                    call_rows = self.store.calls(session).records.rows()
                occurrence = fire_id(spec.name, spec.at)
                if occurrence in call_rows.fire_claims:
                    continue
                row = call_rows.calls.get(occurrence)
                if row is not None and (
                    row.state != "waiting"
                    or spec.paused
                    or session_paused
                    or self.registry.hold(session, spec.name, spec.revision)
                ):
                    continue
            elif (
                spec.paused
                or session_paused
                or self.registry.hold(session, spec.name, spec.revision)
            ):
                continue
            jobs.extend(
                _Occurrence(session, root, spec.name, due, missed, reason)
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

    def _dispatch(self, job, now):
        key = job.key
        if key in self._pending:
            return None
        self._retry.pop(key, None)
        self._pending[key] = job
        reason = job.reason
        if (
            sum(self._running.values()) >= self._max_workers
            or self._running[job.session] >= self._per_session
        ):
            reason = reason or "queue full"
        kwargs = dict(
            registry=self.registry,
            open=self.open,
            due=job.due,
            now=now,
            missed=job.missed,
            skip=reason,
            root=job.root,
        )
        if reason:
            future = Future()
            try:
                future.set_result(run_fire(self.store, job.session, job.name, **kwargs))
            except Exception as error:
                future.set_exception(error)
        else:
            self._running[job.session] += 1
            future = self._pool.submit(
                run_fire, self.store, job.session, job.name, **kwargs
            )

        def completed(work):
            error = CancelledError() if work.cancelled() else work.exception()
            with self._lock:
                self._pending.pop(key, None)
                if reason is None:
                    self._running[job.session] -= 1
                if error is not None and job.session in self._states:
                    self._retry[key] = job
            if error is not None:
                _log.error("scheduled occurrence %s failed", key, exc_info=error)
                return
            result = work.result()
            _emit(self.on_result, job.session, result)
            if result.wake:
                _emit(self.on_wake, job.session)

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
