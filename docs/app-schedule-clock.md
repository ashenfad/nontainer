# Clock for scheduled apps

Use `AppScheduleClock` to run the [daily rollup](roadmap/app-schedules.md#what-the-app-author-writes)
or another scheduled automation. The host chooses each deployment's active
version, grants and tick frequency. Only the lifecycle owner calls
[`registry.bind`](app-schedule-registry.md). Every replica can watch that
version and tick against the same store. A host can select a frozen
working revision before publication and the served version afterwards.
Give each distinct source its own version identifier. Keep the deployment
ID stable so pauses, interval anchors and claims survive the switch.

This example assumes a publication `pub`, deployment database `db` and a
host shutdown event `stop`. Start the clock after binding the deployment.

```python
import datetime
from contextlib import closing
from time import time

from nontainer import PythonConfig
from nontainer.apps import AppRuntime, AppsConfig, AppScheduleClock, AppScheduleRegistry

registry = AppScheduleRegistry(pub.store)
deployment, version = "acme", pub.current
registry.bind(deployment, version, now=time())  # lifecycle owner

clock = AppScheduleClock(registry, refresh=300, max_workers=2)
read = PythonConfig(isolation="process")  # static daily definition
write = PythonConfig(
    isolation="process", modules=[datetime],
    host_objects={"db": db, "cron": clock.hint(deployment)},
)
with (
    closing(pub.open(version, execute=True, python=read)) as reader,
    closing(pub.open(version, execute=True, python=write)) as worker,
    closing(clock),
):
    clock.watch(
        deployment, version,
        discovery=AppRuntime(reader, AppsConfig(request_deadline=3), frozen=True),
        jobs=AppRuntime(worker, AppsConfig(
            request_timeout=20, request_tick_limit=40_000_000, request_deadline=30,
        ), frozen=True),
    )
    while not stop.is_set():
        clock.tick()
        stop.wait(1)
```

## Host workers

Use `submit=` to keep the built-in clock's due-time checks, capacity limit
and registry settlement while dispatching work through your own executor.
The clock creates no local POST pool in this mode. Pass a dedicated
discovery runtime to `watch` and omit `jobs`, or use callbacks for both
discovery and validation. For a host-owned clock, use the
[registry directly](app-schedule-registry.md#admit-one-occurrence).
Neither the registry nor a worker needs to construct an `AppScheduleClock`.

The following example takes a version-bound catalog and a host executor.
The catalog returns definitions and checks which private POST routes exist.
The executor runs `execute` with an admitted `AppScheduleRun`.

```python
from concurrent.futures import Future
from contextlib import closing
from time import time

from nontainer.apps import AppScheduleClock, AppScheduleResult, AppScheduleRun


def serve(registry, deployment, version, catalog, executor, execute, stop):
    def submit(run: AppScheduleRun) -> Future[AppScheduleResult]:
        return executor.submit(execute, run)

    registry.bind(deployment, version, now=time())
    with closing(AppScheduleClock(registry, submit=submit, max_workers=8)) as clock:
        clock.watch(
            deployment,
            version,
            discovery=catalog.list_schedules,
            validate_route=catalog.require_post,
        )
        while not stop.is_set():
            clock.tick()
            stop.wait(1)
```

- `discovery()` returns the complete list for the watched deployment and
  version. Keep it read-only and time-bounded. Discovery runs inside the tick.
  A thrown exception suspends admission. A new `watch` replaces the catalog
  on rollout. Hints, rechecks and registry limits apply in either mode.
- `validate_route(route)` returns normally for a valid POST. Raise
  `ValueError` for a bad route, or another exception to suspend the
  entire read. Supply it only when both phases use callbacks. When a local
  job runtime is present it validates routes, otherwise a local reader
  handles validation. A callback reader can also accompany local `jobs`.
- `submit(run)` returns promptly with a distinct
  `concurrent.futures.Future`. A slot stays occupied until completion
  and settlement are observed by the clock. The worker executes the
  pinned `deployment`, `version`, `route` and `body`. Forward the
  `id`, `fire` and Unix `due` (converted to an aware UTC datetime for
  `dispatch_scheduled`). Deduplicate deliveries using `fire`. The clock
  owns admission and settlement. Do not claim the run again on the worker.
- The clock holds its dispatch lock during hooks, including parallel
  discovery. Avoid reentering `watch`, `tick`, `drain`, `unwatch` or
  `close` from a hook. Completion may run inline or on a worker thread.
  Keep the store open through `close()`. The host owns its executor,
  transport and deadlines.

### Outcomes and cancellation

| Worker report | Clock action |
|---|---|
| `AppScheduleResult("ok")` | Settle a successful POST. |
| `AppScheduleResult("failed", "HTTP 409")` | Record failure and up to 1,000 characters of diagnostic text. |
| `AppScheduleResult("cancelled")` or a cancelled future | Record confirmed cancellation. Prior writes can survive. |
| `AppScheduleResult("unknown")` | Settle an uncertain outcome **only after the worker can no longer act**. |
| `AppScheduleRejected` raised by submission or reported by the future | The host guarantees the job was never accepted. Record failure and consume the slot. |
| Other exception, invalid future or malformed result | Log the occurrence key and leave the durable claim running for host recovery. |

The clock never automatically replays an admitted occurrence. After a lost
acknowledgement the local slot is released, but the same schedule ID
remains protected against overlap. See [recovery](#shutdown-and-recovery)
before clearing that claim. A future that never completes holds its slot
and blocks draining. Bound remote waits and arrange recovery on timeout.

On disable or disable/re-enable, the next tick calls `cancel(run)` if
configured. This optional hook requests interruption and returns promptly.
If it raises, the clock logs the failure and tries again on the next tick.
The future must still signal the actual outcome, including a success that
raced cancellation. With no hook the clock calls `future.cancel()`. A queue
adapter must mark its future running before work can escape cancellation
or supply a cancellation hook. Check the active claim and deployment
controls again before a queued worker starts. A version switch alone
preserves the original run.

## Refresh and dispatch

Use the same tick policy with local POST workers or `submit=`. The
registry has no polling policy of its own. For example, to run up to two
independent discovery calls alongside two POST workers, configure the clock
as follows.

```python
clock = AppScheduleClock(
    registry, max_workers=2, max_discoveries=2, discovery_workers=2,
)
```

| Option | Default | Meaning |
|---|---:|---|
| `max_workers` | 2 | Concurrent POSTs, including host submissions awaiting settlement |
| `max_discoveries` | 8 | Maximum discovery calls in one tick |
| `max_admissions` | 32 | Maximum registry admission attempts in one tick, including misses, overlaps and lost races |
| `discovery_workers` | 1 | With one, call discovery on the polling thread. Higher values use a separate pool across deployments |

Each tick checks cancellation for running jobs first. It gives the least
recently served deployments the next discovery turns, reserving at least
one potential admission per read. A deployment gets one attempt before
any gets a second. Within each deployment, attempted IDs move to the back.
Only the order survives locally between ticks. Deferred work stays unclaimed.
When a worker becomes available, the clock reevaluates the latest eligible
slot and reads the definition again. No queue accumulates during downtime.

The limits count calls per clock. Elapsed time varies. Finding work
can still require inspecting every deployment snapshot. A tick waits for
all its reads. With parallel discovery and a free slot for each deployment,
a ready peer can start while another read is still running. When workers
are scarce, turn order decides who goes first. Use thread-safe readers and
enforce deadlines even with parallel discovery.

- `tick()` returns admitted runs, including any that the host immediately
  rejects. Inspect `registry.snapshot(deployment)` for running jobs, errors
  and history. For tests, `tick(now)` fixes the Unix time of discovery,
  admission and settlement. Use `clock.drain()` before checking outcomes.
  Real execution deadlines still apply.
- Watch each deployment on startup and again with new runtimes on a version
  switch or rollback. The host must open both workspaces at the bound
  version. A new watch is immediately eligible. Large sets of watches can
  take multiple ticks to initialize. Periodic reads become eligible after
  `refresh` seconds (default 300).
- Failed discovery suspends admission. Retry delays double from one second
  up to the smaller of 60 seconds and `refresh`. Hints coalesce during
  backoff. A successful read or a new watch resets the delay. Invalid
  individual rows do not delay healthy IDs. Grant the reader a restricted
  database handle and keep reads free of writes and paid calls.
- To request an earlier read, give visitor or job code the same deployment's
  `clock.hint(deployment)` as `host.cron`. Call `cron.changed()` after committing
  a change. Discovery cannot have this grant. Hints are local and coalesce.
  A change during discovery discards the batch and requests another read
  on a later tick. Continuous invalidation can delay dispatch. A lost hint
  can cause a short late window to expire.
- Each due batch gets one fresh read. A moved or removed occurrence drops
  out. Unchanged nominal times use the latest route and body. The registry
  rechecks the generation, holds and claims atomically. Check external
  data again in the handler if changes after admission matter.
- `max_workers` bounds concurrent POSTs per clock. When full, runnable
  work waits unclaimed until another tick. Misses and overlaps can still
  be recorded. Allow capacity for discovery and visitors separately. Use
  dedicated local workspaces per deployment, separate from visitors. Grant
  thread-safe objects and bound their calls independently. A
  [worker deadline](apps.md#a-hard-deadline-request_deadline) cannot
  stop a host call already in progress.

## Sharing a start budget

An optional `AppScheduleBudget` limits starts across **all deployments on
one clock**. For example, this host allows one interval below a minute
per deployment and lets those intervals and one-shots share two initial
starts. A full second restores one start, up to two in reserve.

```python
from nontainer.apps import AppScheduleBudget, AppScheduleClock, AppScheduleRegistry

registry = AppScheduleRegistry(store, min_interval=10, max_fast_intervals=1)
clock = AppScheduleClock(
    registry,
    max_workers=2,
    budget=AppScheduleBudget(starts_per_second=1, burst=2),
)
```

The SDK default is no start budget. A configured budget charges **every**
one-shot, including the first one for a new ID. Rotating IDs or publishing
another app cannot reset the allowance. Calendar cron and intervals of
at least one minute do not spend it. Only a winning admission spends a
start, even if the host subsequently rejects submission. Losing a race,
recording a miss or overlap, or hitting capacity costs nothing.

When ordinary work is due, the clock saves a discovery turn for it when
there are at least two turns and two workers. During that poll at most
one worker can start metered work while another is needed for ordinary
jobs. Already running POSTs keep their slots. A single worker still takes
turns. The policy applies equally to local execution and `submit=`.

For a watched deployment, pass its latest registry snapshot to
`clock.deferred(view)` to inspect the last observed waits by ID. Each
`AppScheduleDeferral` gives the nominal Unix `due` and one of
`rate_limit`, `reserved_worker`, `capacity` or `admission_limit`.
A deferred occurrence has no claim. Rechecking it may reveal a new slot
or definition. Waits are advisory and local to the clock. Reading them
does not take the dispatch lock. A new clock starts with a full budget
and no waits. Hosts running several clocks need their own coordination
for a global rate limit. The independent registry only enforces definition
limits and atomic admission.

## Shutdown and recovery

On unpublish, bind the current version with `enabled=False` and tick
promptly. Each clock checks the shared binding on every tick and requests
interruption of its local jobs, including jobs pinned to a previous
version. Cancellation is best effort. It cannot undo writes. A version
switch alone leaves admitted jobs on their original runtimes. Keep those
workspaces open until drained. Use `clock.unwatch(deployment)` after
draining to detach locally. Closing the clock waits for admitted jobs and
leaves the shared binding intact.

A crash can leave a running claim. Neither age nor a restart proves its
owner has stopped. Only after independently confirming that the old
worker and any outstanding calls can no longer act, settle the specific
run with `registry.finish(run, "unknown", now=time())`. This preserves the
claim. Never replay an uncertain write blindly. Deduplicate external
effects using a business key or `req.cron.fire`.

## Diagnostics

`clock.discovery_stats(deployment)` returns an immutable snapshot or
`None` for an unwatched deployment. It includes reads, retries, failures,
the consecutive failure count, the last read duration in seconds and the
earliest Unix retry time during backoff. Replacing a watch resets these
local counts. Parallel reads time the discovery call itself. Each current
deferral includes `since`, the first observed wait for that nominal slot.
Use [registry statistics](app-schedule-registry.md#inspecting-schedule-health)
for durable job outcomes.
