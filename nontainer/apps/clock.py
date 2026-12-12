"""Host-driven clock for frozen app deployments."""

from __future__ import annotations

import math
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Event, Lock

from .dispatch import AppRuntime
from .schedules import AppScheduleRegistry, AppScheduleRun


class _Hint:
    """The only capability offered to an app. No deployment selector."""

    def __init__(self):
        self._refresh_requested = Event()

    def changed(self) -> None:
        self._refresh_requested.set()


@dataclass
class _Target:
    version: str
    discovery: AppRuntime
    jobs: AppRuntime
    hint: _Hint
    refresh_at: float = -math.inf


@dataclass
class _Job:
    run: AppScheduleRun
    runtime: AppRuntime
    resumed: float | None
    cancelled: Event = field(default_factory=Event)

    def cancel(self):
        self.cancelled.set()
        self.runtime.workspace.runtime.interrupt()


class AppScheduleClock:
    """Poll attached deployments and run scheduled POSTs on a bounded pool.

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
    ):
        if not math.isfinite(refresh) or refresh <= 0:
            raise ValueError("refresh must be positive and finite")
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError("max_workers must be a positive integer")
        self.registry = registry
        self.refresh = refresh
        self._limit = max_workers
        self._pool = ThreadPoolExecutor(max_workers, thread_name_prefix="app-cron")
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
        self, deployment: str, version: str, *, discovery: AppRuntime, jobs: AppRuntime
    ) -> None:
        """Attach dedicated runtimes for the same version without enabling it."""
        for runtime in (discovery, jobs):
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
        if discovery.workspace is jobs.workspace:
            raise ValueError("use separate discovery and job workspaces")
        if discovery.workspace.ref != jobs.workspace.ref:
            raise ValueError("discovery and jobs must use the same frozen revision")
        if "cron" in discovery.workspace.runtime.python_config.host_objects:
            raise ValueError("do not grant host.cron during discovery")
        with self._clock_lock:
            hint = self.hint(deployment)
            grants = jobs.workspace.runtime.python_config.host_objects
            if grants.get("cron", hint) is not hint:
                raise ValueError("grant only this deployment's clock hint as host.cron")
            if self._closed:
                raise RuntimeError("clock is closed")
            for job in self._running.values():
                if job.run.deployment != deployment and (
                    job.runtime.workspace is jobs.workspace
                    or job.runtime.workspace is discovery.workspace
                ):
                    raise ValueError("workspace still in use by another deployment")
            for name, target in self._targets.items():
                if name != deployment and any(
                    ws is target.jobs.workspace or ws is target.discovery.workspace
                    for ws in (discovery.workspace, jobs.workspace)
                ):
                    raise ValueError("use dedicated workspaces per deployment")
            self._targets[deployment] = _Target(version, discovery, jobs, hint)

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
        """Refresh synchronously and return newly launched runs. A supplied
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
                for job in self._running.values():
                    if job.run.deployment == deployment and (
                        not view
                        or not view.enabled
                        or job.resumed != view.resumed
                        or job.cancelled.is_set()
                    ):
                        job.cancel()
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
            entries = target.discovery.discover_schedules(
                max_entries=self.registry.max_entries
            )
        except Exception as exc:
            self.registry.suspend(view, str(exc))
            return []
        if pending.is_set():
            return []
        fresh = self.registry.reconcile(
            view,
            entries,
            validate_route=target.jobs.validate_scheduled_route,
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
                future = self._pool.submit(self._execute, job, clock)
                self._running[future] = job
                started.append(run)
        return started

    def _execute(self, job, clock):
        run = job.run
        error = None
        outcome = "cancelled"
        # The lifecycle owner may have disabled this deployment between
        # admission and worker startup. An ordinary rollout keeps the pin.
        view = self.registry.snapshot(run.deployment)
        if (
            view
            and view.enabled
            and view.resumed == job.resumed
            and view.running.get(run.id) == run
            and not job.cancelled.is_set()
        ):
            try:
                response = job.runtime.dispatch_scheduled(
                    run.route,
                    id=run.id,
                    due=datetime.fromtimestamp(run.due, UTC),
                    fire=run.fire,
                    body=run.body,
                )
                outcome = "ok" if 200 <= response.status < 300 else "failed"
                if outcome == "failed":
                    error = f"HTTP {response.status}"
            except Exception as exc:
                outcome, error = "failed", str(exc)[:1000]
        if job.cancelled.is_set():
            outcome, error = "cancelled", None
        self.registry.finish(run, outcome, error=error, now=clock())

    def _reap(self, *, wait=False):
        for future in list(self._running):
            if wait or future.done():
                del self._running[future]
                future.result()

    def drain(self) -> None:
        """Wait for scheduled POSTs, surfacing registry settlement failures."""
        with self._clock_lock:
            self._reap(wait=True)

    def close(self) -> None:
        """Stop local admission and wait for all admitted work to settle."""
        with self._clock_lock:
            self._closed = True
            self._pool.shutdown()
            self._reap(wait=True)
