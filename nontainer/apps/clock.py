"""Host-driven clock for frozen app deployments."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_all
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from threading import Event, Lock
from typing import Literal

from .dispatch import AppRuntime
from .schedules import AppScheduleRegistry, AppScheduleRun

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


@dataclass
class _Job:
    run: AppScheduleRun
    runtime: AppRuntime | None
    resumed: float | None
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
        submit: Callable[[AppScheduleRun], Future[AppScheduleResult]] | None = None,
        cancel: Callable[[AppScheduleRun], None] | None = None,
    ):
        if not math.isfinite(refresh) or refresh <= 0:
            raise ValueError("refresh must be positive and finite")
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError("max_workers must be a positive integer")
        if submit is not None and not callable(submit):
            raise TypeError("submit must be callable")
        if cancel is not None and (submit is None or not callable(cancel)):
            raise TypeError("cancel requires a submit hook and must be callable")
        self._submit = submit
        self._cancel = cancel
        self.registry = registry
        self.refresh = refresh
        self._limit = max_workers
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
                version, discover, validate_route, jobs, workspaces, hint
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

    def tick(self, now: float | None = None) -> list[AppScheduleRun]:
        """Refresh synchronously and return newly admitted runs. A supplied
        timestamp fixes discovery, admission and completion time for tests.
        """
        if now is not None and not math.isfinite(now):
            raise ValueError("expected a finite timestamp")
        clock = time.time if now is None else lambda: now
        with self._clock_lock:
            if self._closed:
                raise RuntimeError("clock is closed")
            self._reap()
            started = []
            for deployment, target in self._targets.items():
                view = self.registry.snapshot(deployment)
                # Check old-version jobs too, even after replacing the target.
                cancelling = False
                for future, job in self._running.items():
                    if job.run.deployment == deployment and (
                        not view
                        or not view.enabled
                        or job.resumed != view.resumed
                        or job.cancelled.is_set()
                    ):
                        self._request_cancel(future, job)
                        cancelling = True
                # interrupt() reaches the whole job workspace. Do not restart
                # on it while an earlier cancellation is still in flight.
                if (
                    cancelling
                    or not view
                    or not view.enabled
                    or view.version != target.version
                ):
                    target.refresh_at = -math.inf
                    continue
                started.extend(self._poll(view, target, clock))
            return started

    def _poll(self, view, target, clock):
        now = clock()
        prior = view.candidates(now)
        pending = target.hint._refresh_requested
        if (
            not prior
            and not pending.is_set()
            and now < target.refresh_at
            and not view.discovery_error
        ):
            return []

        # Clear before the read. A racing change survives for the next tick.
        pending.clear()
        try:
            entries = target.discover()
        except Exception as exc:
            self.registry.suspend(view, str(exc))
            return []
        if pending.is_set():
            return []
        fresh = self.registry.reconcile(
            view,
            entries,
            validate_route=target.validate_route,
            now=clock(),
        )
        if fresh is None or fresh.discovery_error:
            target.refresh_at = -math.inf
            return []
        target.refresh_at = now + self.refresh

        # A periodic or hinted read can itself discover overdue one-shots.
        # For an existing due batch, only fire the same ID at the same time.
        candidates = fresh.candidates(clock())
        started = []
        for name, due in candidates.items():
            if pending.is_set():
                break
            if prior and prior.get(name) != due:
                continue
            available = len(self._running) < self._limit
            if (
                not available
                and name not in fresh.running
                and clock() <= due + fresh.schedules[name].late
            ):
                continue
            run = self.registry.admit(
                fresh, name, due, now=clock(), allow_start=available
            )
            if run:
                job = _Job(run, target.jobs, fresh.resumed)
                self._launch(job, clock)
                started.append(run)
        return started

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
            if self._pool is not None:
                self._pool.shutdown()
            self._reap(wait=True)
