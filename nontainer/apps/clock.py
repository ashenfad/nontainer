"""Host-driven clock for frozen app deployments."""

from __future__ import annotations

import logging
import math
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from concurrent.futures import wait as wait_all
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from threading import Event, Lock
from typing import Literal

from .dispatch import AppRuntime
from .schedules import AppScheduleRegistry, AppScheduleRun, AppScheduleSnapshot

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class AppScheduleResult:
    """Terminal report from a host worker that can no longer act on this run."""

    state: Literal["ok", "failed", "cancelled", "unknown"]
    error: str | None = None

    def __post_init__(self):
        if self.state not in ("ok", "failed", "cancelled", "unknown"):
            raise ValueError("invalid schedule result state")
        if self.error is not None and not isinstance(self.error, str):
            raise TypeError("expected an error message")


class AppScheduleRejected(Exception):
    """The host guarantees that the submitted occurrence was never accepted."""


@dataclass(frozen=True)
class AppScheduleBudget:
    """Per-clock limit on starts of sub-minute intervals and one-shots."""

    starts_per_second: float = 1
    burst: int = 2

    def __post_init__(self):
        rate = self.starts_per_second
        if type(rate) not in (int, float) or not math.isfinite(rate) or rate <= 0:
            raise ValueError("starts_per_second must be positive and finite")
        if type(self.burst) is not int or self.burst < 1:
            raise ValueError("burst must be a positive integer")


@dataclass(frozen=True)
class AppScheduleDeferral:
    """Last observed wait on this clock. No occurrence has been claimed."""

    due: float
    reason: Literal["rate_limit", "reserved_worker", "capacity", "admission_limit"]
    since: float


@dataclass(frozen=True)
class AppDiscoveryStats:
    """One clock watch, with elapsed times in seconds and Unix retry time."""

    reads: int = 0
    failures: int = 0
    retries: int = 0
    consecutive_failures: int = 0
    last_duration: float | None = None
    retry_at: float | None = None


def _metered(spec):
    # Counting all one-shots covers chains and fan-out across IDs and apps.
    return spec.at is not None or (spec.every is not None and spec.every < 60)


def _ordinary_due(view, candidates, now):
    return any(
        name not in view.running
        and not _metered(view.schedules[name])
        and now <= due + view.schedules[name].late
        for name, due in candidates.items()
    )


class _Bucket:
    def __init__(self, policy):
        self.policy = policy
        self.tokens = policy.burst
        self.updated = -math.inf

    def refill(self, now):
        if now > self.updated:
            self.tokens = min(
                self.policy.burst,
                self.tokens + (now - self.updated) * self.policy.starts_per_second,
            )
            self.updated = now


class _Hint:
    """The only capability offered to an app. No deployment selector."""

    def __init__(self):
        self._refresh_requested = Event()

    def changed(self) -> None:
        self._refresh_requested.set()


@dataclass
class _Target:
    version: str
    discover: Callable[[], object]
    validate_route: Callable[[str], None]
    jobs: AppRuntime | None
    workspaces: tuple
    hint: _Hint
    refresh_at: float = -math.inf
    failures: int = 0
    last_turn: int = 0
    last_read: int = 0
    last_metered: int = 0
    waits: tuple[int, dict[str, AppScheduleDeferral]] = field(
        default_factory=lambda: (-1, {})
    )
    order: dict[str, None] = field(default_factory=dict)
    discovery: AppDiscoveryStats = field(default_factory=AppDiscoveryStats)

    def read(self):
        # Measure the call itself, excluding executor queueing and time
        # spent waiting for other deployments to have their turns.
        start = time.perf_counter()
        try:
            return self.discover()
        finally:
            self.discovery = replace(
                self.discovery,
                reads=self.discovery.reads + 1,
                retries=self.discovery.retries + int(bool(self.failures)),
                last_duration=time.perf_counter() - start,
            )

    def since(self, name, due, now):
        previous = self.waits[1].get(name)
        return min(previous.since, now) if previous and previous.due == due else now


@dataclass
class _Batch:
    target: _Target
    view: AppScheduleSnapshot
    candidates: dict[str, float]
    names: deque[str]
    waits: dict[str, AppScheduleDeferral] = field(default_factory=dict)


@dataclass
class _Job:
    run: AppScheduleRun
    runtime: AppRuntime | None
    resumed: float | None
    metered: bool = False
    duration: float | None = None
    cancelled: Event = field(default_factory=Event)
    # A Future can report done before its completion callback has run.
    settled: Future[None] = field(default_factory=Future)


class AppScheduleClock:
    """Poll attached deployments and submit admitted POSTs to local or host workers.

    The lifecycle owner binds versions in the shared registry. Each clock
    watches those versions locally. The host owns the frozen workspaces and
    closes them after the clock drains. See docs/app-schedule-clock.md.
    """

    def __init__(
        self,
        registry: AppScheduleRegistry,
        *,
        refresh: float = 300,
        max_workers: int = 2,
        max_discoveries: int = 8,
        max_admissions: int = 32,
        discovery_workers: int = 1,
        budget: AppScheduleBudget | None = None,
        submit: Callable[[AppScheduleRun], Future[AppScheduleResult]] | None = None,
        cancel: Callable[[AppScheduleRun], None] | None = None,
    ):
        if not math.isfinite(refresh) or refresh <= 0:
            raise ValueError("refresh must be positive and finite")
        for name, value in (
            ("max_workers", max_workers),
            ("max_discoveries", max_discoveries),
            ("max_admissions", max_admissions),
            ("discovery_workers", discovery_workers),
        ):
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if submit is not None and not callable(submit):
            raise TypeError("submit must be callable")
        if cancel is not None and (submit is None or not callable(cancel)):
            raise TypeError("cancel requires a submit hook and must be callable")
        if budget is not None and not isinstance(budget, AppScheduleBudget):
            raise TypeError("budget must be an AppScheduleBudget")
        self._bucket = _Bucket(budget) if budget is not None else None
        self._submit = submit
        self._cancel = cancel
        self.registry = registry
        self.refresh = refresh
        self._limit = max_workers
        self.max_discoveries = max_discoveries
        self.max_admissions = max_admissions
        self._sequence = 0
        self._read_pool = (
            ThreadPoolExecutor(discovery_workers, thread_name_prefix="app-discovery")
            if discovery_workers > 1
            else None
        )
        self._pool = (
            ThreadPoolExecutor(max_workers, thread_name_prefix="app-cron")
            if submit is None
            else None
        )
        self._targets: dict[str, _Target] = {}
        self._hints: dict[str, _Hint] = {}
        self._running: dict[Future, _Job] = {}
        self._hint_lock = Lock()
        self._clock_lock = Lock()
        self._closed = False

    def hint(self, deployment: str) -> _Hint:
        """Grant this object as host.cron to visitors or jobs, never discovery."""
        with self._hint_lock:
            return self._hints.setdefault(deployment, _Hint())

    def watch(
        self,
        deployment: str,
        version: str,
        *,
        discovery: AppRuntime | Callable[[], object],
        jobs: AppRuntime | None = None,
        validate_route: Callable[[str], None] | None = None,
    ) -> None:
        """Attach a version without enabling it. A discovery callback returns
        the complete list for this deployment and version. When neither phase
        uses a local runtime, supply a validator that rejects bad POST routes
        with ValueError.
        """
        if self._submit is None and jobs is None:
            raise ValueError("supply either jobs on watch or submit on the clock")
        if self._submit is not None and jobs is not None:
            raise ValueError("choose either submit or local jobs, not both")
        if callable(discovery):
            reader = None
            discover = discovery
        else:
            reader = discovery
            if not callable(getattr(reader, "discover_schedules", None)):
                raise TypeError("expected a discovery runtime or callback")
            discover = partial(
                reader.discover_schedules, max_entries=self.registry.max_entries
            )
        runtimes = [r for r in (reader, jobs) if r is not None]
        for runtime in runtimes:
            runtime._require_scheduled_runtime()
            config = runtime.config
            if (
                config.request_deadline is None
                or not math.isfinite(config.request_timeout)
                or config.request_timeout <= 0
                or type(config.request_tick_limit) is not int
                or config.request_tick_limit <= 0
            ):
                raise ValueError(
                    "scheduled runtimes require a deadline, timeout and tick limit"
                )
        if reader is not None:
            if "cron" in reader.workspace.runtime.python_config.host_objects:
                raise ValueError("do not grant host.cron during discovery")
            if jobs is not None:
                if reader.workspace is jobs.workspace:
                    raise ValueError("use separate discovery and job workspaces")
                if reader.workspace.ref != jobs.workspace.ref:
                    raise ValueError(
                        "discovery and jobs must use the same frozen revision"
                    )
        validator = jobs if jobs is not None else reader
        if validator is not None:
            if validate_route is not None:
                raise ValueError("local runtimes provide their own route validation")
            validate_route = validator.validate_scheduled_route
        elif not callable(validate_route):
            raise TypeError("callback-only watches require validate_route")
        workspaces = tuple(r.workspace for r in runtimes)
        with self._clock_lock:
            hint = self.hint(deployment)
            if jobs is not None:
                grants = jobs.workspace.runtime.python_config.host_objects
                if grants.get("cron", hint) is not hint:
                    raise ValueError(
                        "grant only this deployment's clock hint as host.cron"
                    )
            if self._closed:
                raise RuntimeError("clock is closed")
            for job in self._running.values():
                if (
                    job.run.deployment != deployment
                    and job.runtime is not None
                    and any(job.runtime.workspace is ws for ws in workspaces)
                ):
                    raise ValueError("workspace still in use by another deployment")
            for name, target in self._targets.items():
                if name != deployment and any(
                    ws is existing
                    for ws in workspaces
                    for existing in target.workspaces
                ):
                    raise ValueError("use dedicated workspaces per deployment")
            self._targets[deployment] = _Target(
                version,
                discover,
                validate_route,
                jobs,
                workspaces,
                hint,
                last_turn=self._sequence,
                last_read=self._sequence,
            )

    def unwatch(self, deployment: str) -> None:
        """Detach locally after draining. Does not change the shared binding."""
        with self._clock_lock:
            self._reap()
            if any(job.run.deployment == deployment for job in self._running.values()):
                raise RuntimeError("drain running jobs before detaching")
            self._targets.pop(deployment, None)
            with self._hint_lock:
                self._hints.pop(deployment, None)

    def discovery_stats(self, deployment: str) -> AppDiscoveryStats | None:
        """Get a nonblocking snapshot of the current watch, if any."""
        target = self._targets.get(deployment)
        return target.discovery if target else None

    def deferred(self, view: AppScheduleSnapshot) -> dict[str, AppScheduleDeferral]:
        """Local reasons for waiting, scoped to the current registry snapshot.

        This is advisory. Reading it never waits for in-flight discovery.
        """
        target = self._targets.get(view.deployment)
        if self._closed or not target or not view.enabled or view.discovery_error:
            return {}
        generation, waits = target.waits
        if generation != view.generation:
            return {}
        return {
            name: wait
            for name, wait in waits.items()
            if name not in view.running
            and name not in view.holds
            and wait.due > view.through.get(name, -math.inf)
            and wait.due not in view.claims.get(name, ())
        }

    def tick(self, now: float | None = None) -> list[AppScheduleRun]:
        """Refresh a bounded set of deployments and return newly admitted runs.
        A supplied timestamp fixes discovery, admission and completion for tests.
        """
        if now is not None and not math.isfinite(now):
            raise ValueError("expected a finite timestamp")
        clock = time.time if now is None else lambda: now
        with self._clock_lock:
            if self._closed:
                raise RuntimeError("clock is closed")
            self._reap()
            cancelling = self._check_controls()
            free = self._limit - len(self._running)
            instant = clock()
            if self._bucket:
                self._bucket.refill(instant)
            selected, ordinary = self._select(instant, cancelling, free)
            observed = []
            started = []
            remaining = self.max_admissions
            batches = deque()

            def turn(batch):
                nonlocal remaining
                if self._admit_one(batch, clock, started, ordinary):
                    remaining -= 1
                    if batch.names:
                        batches.append(batch)

            # Offer each deployment one decision before giving any a second.
            # Do not let maintenance while full consume a waiting runnable turn.
            with closing(self._reads(selected, free)) as reads:
                for view, target, prior, read in reads:
                    if (
                        remaining
                        and len(self._running) < self._limit
                        and (not self._bucket or self._bucket.tokens >= 1)
                    ):
                        target.last_turn = target.last_read
                    batch = self._refresh(view, target, prior, read, clock)
                    if batch:
                        observed.append(batch)
                        if self._bucket and _ordinary_due(
                            batch.view, batch.candidates, clock()
                        ):
                            ordinary = True
                        if remaining:
                            turn(batch)
            while batches and remaining:
                turn(batches.popleft())
            for batch in observed:
                if batch.target.hint._refresh_requested.is_set():
                    continue
                for name in batch.names:
                    if name not in batch.view.running:
                        batch.waits[name] = AppScheduleDeferral(
                            batch.candidates[name],
                            "admission_limit",
                            batch.target.since(name, batch.candidates[name], clock()),
                        )
                batch.target.waits = (batch.view.generation, batch.waits)
            return started

    def _admit_one(self, batch, clock, started, ordinary):
        if batch.target.hint._refresh_requested.is_set():
            return False
        while batch.names:
            name = batch.names.popleft()
            view = batch.view
            due = batch.candidates[name]
            available = len(self._running) < self._limit
            instant = clock()
            since = batch.target.since(name, due, instant)
            metered = self._bucket is not None and _metered(view.schedules[name])
            # Misses and overlaps are decisions, never starts. Keep recording
            # them even with an empty bucket or a reserved worker.
            if instant <= due + view.schedules[name].late:
                reason = None
                if not available:
                    reason = "capacity"
                elif metered:
                    self._bucket.refill(instant)
                    if self._bucket.tokens < 1:
                        reason = "rate_limit"
                    elif (
                        ordinary
                        and self._limit > 1
                        and any(job.metered for job in self._running.values())
                    ):
                        reason = "reserved_worker"
                if reason:
                    if name not in view.running:
                        batch.waits[name] = AppScheduleDeferral(due, reason, since)
                        continue
                    # A running job may settle between snapshot and admission.
                    # The atomic check can record an overlap but must not start.
                    available = False
            run = self.registry.admit(
                view,
                name,
                due,
                now=instant,
                allow_start=available,
                waited=instant - since,
            )
            # Rotate every attempted decision, including overlaps and misses.
            # A deferred runnable ID above keeps its place.
            order = batch.target.order
            order[name] = order.pop(name)
            if run:
                if metered:
                    self._bucket.tokens -= 1
                    self._sequence += 1
                    batch.target.last_metered = self._sequence
                    batch.target.last_turn = batch.target.last_read
                self._launch(_Job(run, batch.target.jobs, view.resumed, metered), clock)
                started.append(run)
            return True
        return False

    def _check_controls(self):
        # Disable and re-enable must reach even old-version jobs when no
        # discovery or POST capacity is left. Interrupt affects a whole
        # workspace, so never restart it until cancellation finishes.
        cancelling = set()
        for future, job in self._running.items():
            deployment = job.run.deployment
            view = self.registry.snapshot(deployment)
            if (
                not view
                or not view.enabled
                or job.resumed != view.resumed
                or job.cancelled.is_set()
            ):
                self._request_cancel(future, job)
                cancelling.add(deployment)
        return cancelling

    def _select(self, now, cancelling, free):
        selected = []
        ordinary = False
        limit = min(self.max_discoveries, self.max_admissions)
        reserve = self._bucket and free and self._limit > 1 and limit > 1

        def priority(item):
            target = item[1]
            # Empty-bucket polls still rotate through maintenance. They
            # must not spend a deployment's turn on the next refill.
            if free and (not self._bucket or self._bucket.tokens >= 1):
                return target.last_turn
            return target.last_read

        for deployment, target in sorted(self._targets.items(), key=priority):
            view = self.registry.snapshot(deployment)
            if (
                deployment in cancelling
                or not view
                or not view.enabled
                or view.version != target.version
            ):
                target.refresh_at = -math.inf
                target.failures = 0
                continue
            if target.failures and now < target.refresh_at and view.discovery_error:
                continue
            if target.waits[0] != view.generation:
                target.waits = (view.generation, {})
            prior = view.candidates(now)
            if not (
                target.hint._refresh_requested.is_set()
                or now >= target.refresh_at
                or view.discovery_error
            ):
                if not prior:
                    continue
                if not free and all(
                    name not in view.running and now <= due + view.schedules[name].late
                    for name, due in prior.items()
                ):
                    target.waits = (
                        view.generation,
                        {
                            name: AppScheduleDeferral(
                                due, "capacity", target.since(name, due, now)
                            )
                            for name, due in prior.items()
                        },
                    )
                    continue
            # Keep one discovery turn for ordinary work if the first
            # group consists entirely of busy metered deployments.
            if reserve and _ordinary_due(view, prior, now):
                ordinary = True
            if len(selected) < limit:
                selected.append((view, target, prior))
            elif ordinary:
                selected[-1] = (view, target, prior)
            if len(selected) == limit and (not reserve or ordinary):
                break

        # Record discovery order before any parallel reads complete.
        for _, target, _ in selected:
            self._sequence += 1
            target.last_read = self._sequence
        # Where tokens are scarcer than workers, a fast reader must not
        # repeatedly take the only refill ahead of the same peer.
        if self._bucket and self._bucket.tokens < min(free, len(selected)):
            selected.sort(key=lambda item: item[1].last_metered)
        return selected, ordinary

    def _reads(self, selected, free):
        if self._read_pool is None:
            for view, target, prior in selected:
                yield view, target, prior, target.read
            return
        reads = {}
        try:
            for view, target, prior in selected:
                target.hint._refresh_requested.clear()
                future = self._read_pool.submit(target.read)
                reads[future] = (view, target, prior)
            # Never let a fast reader win the last worker by racing a peer.
            # With a slot for everyone a slow read needn't delay healthy jobs.
            contested = self._bucket and self._bucket.tokens < len(reads)
            order = (
                as_completed(reads) if len(reads) <= free and not contested else reads
            )
            for future in order:
                yield *reads[future], future.result
        finally:
            # Even if a registry call raises, no read can outlive this tick.
            wait_all(reads)

    def _refresh(self, view, target, prior, read, clock):
        pending = target.hint._refresh_requested
        if self._read_pool is None:
            pending.clear()
        try:
            entries = read()
        except Exception as exc:
            fresh = self.registry.suspend(view, str(exc))
        else:
            if pending.is_set():
                return None
            fresh = self.registry.reconcile(
                view, entries, validate_route=target.validate_route, now=clock()
            )
        if fresh is None:
            target.refresh_at = -math.inf
            return None
        if fresh.discovery_error:
            # Our failed refresh advanced the generation but kept the specs.
            # since() still requires the same ID and nominal due on recovery.
            target.waits = (fresh.generation, target.waits[1])
            target.failures = min(target.failures + 1, 7)
            target.refresh_at = clock() + min(
                self.refresh, 60, 2 ** (target.failures - 1)
            )
            target.discovery = replace(
                target.discovery,
                failures=target.discovery.failures + 1,
                consecutive_failures=target.discovery.consecutive_failures + 1,
                retry_at=target.refresh_at,
            )
            return None
        target.failures = 0
        target.discovery = replace(
            target.discovery, consecutive_failures=0, retry_at=None
        )
        target.refresh_at = clock() + self.refresh

        # Keep only ID order across ticks. Recompute eligibility and the
        # latest slot even for work deferred by capacity or a tick budget.
        target.order = {name: None for name in target.order if name in fresh.schedules}
        target.order.update(dict.fromkeys(fresh.schedules))
        candidates = fresh.candidates(clock())
        names = deque(
            name
            for name in target.order
            if name in candidates and (not prior or prior.get(name) == candidates[name])
        )
        return _Batch(target, fresh, candidates, names)

    def _current(self, job):
        # Disable/re-enable fences queued work. Rollout alone keeps the pin.
        run = job.run
        view = self.registry.snapshot(run.deployment)
        return (
            view
            and view.enabled
            and view.resumed == job.resumed
            and view.running.get(run.id) == run
            and not job.cancelled.is_set()
        )

    def _launch(self, job, clock):
        run = job.run
        if self._pool is not None:
            future = self._pool.submit(self._execute, job)
        else:
            if not self._current(job):
                self.registry.finish(run, "cancelled", now=clock())
                return
            try:
                future = self._submit(run)
                if not isinstance(future, Future) or future in self._running:
                    raise TypeError(
                        "submit must return a distinct concurrent.futures.Future"
                    )
            except AppScheduleRejected as exc:
                self.registry.finish(
                    run,
                    "failed",
                    now=clock(),
                    error=f"submission rejected: {exc}"[:1000],
                )
                return
            except Exception:
                # The message may already have reached the worker. Keep the
                # durable claim running until its owner can fence the worker.
                log.exception(
                    "Submission uncertain for %s; running claim retained", run.fire
                )
                return
        self._running[future] = job
        future.add_done_callback(partial(self._complete, job, clock))

    def _execute(self, job):
        if not self._current(job):
            return AppScheduleResult("cancelled")
        run = job.run
        start = time.perf_counter()
        try:
            response = job.runtime.dispatch_scheduled(
                run.route,
                id=run.id,
                due=datetime.fromtimestamp(run.due, UTC),
                fire=run.fire,
                body=run.body,
            )
            if 200 <= response.status < 300:
                return AppScheduleResult("ok")
            return AppScheduleResult("failed", f"HTTP {response.status}")
        except Exception as exc:
            return AppScheduleResult("failed", str(exc)[:1000])

        finally:
            job.duration = time.perf_counter() - start

    def _complete(self, job, clock, future):
        # May run inline under the clock lock or on a worker. Only the
        # clock thread mutates _running. Never take the clock lock here.
        try:
            self._settle(job, clock, future)
        except BaseException as exc:
            job.settled.set_exception(exc)
        else:
            job.settled.set_result(None)

    def _settle(self, job, clock, future):
        if future.cancelled():
            result = AppScheduleResult("cancelled")
        else:
            try:
                result = future.result()
                if not isinstance(result, AppScheduleResult):
                    raise TypeError("expected AppScheduleResult")
            except AppScheduleRejected as exc:
                result = AppScheduleResult("failed", f"submission rejected: {exc}")
            except Exception:
                if job.runtime is not None:
                    raise
                log.exception(
                    "Result uncertain for %s; running claim retained", job.run.fire
                )
                return
        # Only the built-in worker infers cancellation from interruption.
        # A remote cancellation request can race a successful terminal reply.
        if job.runtime is not None and job.cancelled.is_set():
            result = AppScheduleResult("cancelled")
        self.registry.finish(
            job.run,
            result.state,
            now=clock(),
            error=None if result.error is None else result.error[:1000],
            duration=job.duration,
        )

    def _request_cancel(self, future, job):
        if future.done():
            return
        if job.runtime is not None:
            # Retain the local worker's repeated interruption on each tick.
            job.cancelled.set()
            job.runtime.workspace.runtime.interrupt()
            return
        if job.cancelled.is_set():
            return
        job.cancelled.set()
        try:
            if self._cancel is not None:
                self._cancel(job.run)
            else:
                future.cancel()
        except Exception:
            log.exception("Could not cancel %s", job.run.fire)
            job.cancelled.clear()  # retry on the next tick

    def _reap(self, *, wait=False):
        if wait:
            # Wait for all callbacks before surfacing even the first error.
            wait_all(job.settled for job in self._running.values())
        for future, job in list(self._running.items()):
            if job.settled.done():
                del self._running[future]
                job.settled.result()

    def drain(self) -> None:
        """Wait for scheduled POSTs, surfacing registry settlement failures."""
        with self._clock_lock:
            self._reap(wait=True)

    def close(self) -> None:
        """Drain admitted jobs. A host-owned executor remains open."""
        with self._clock_lock:
            self._closed = True
            if self._read_pool is not None:
                self._read_pool.shutdown()
            if self._pool is not None:
                self._pool.shutdown()
            self._reap(wait=True)
