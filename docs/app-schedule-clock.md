# Clock for published apps

Use `AppScheduleClock` to run the [daily rollup](roadmap/app-schedules.md#what-the-app-author-writes)
or another published automation. The host chooses each deployment's active
version, grants and tick frequency. Only the lifecycle owner calls
[`registry.bind`](app-schedule-registry.md). Every replica can watch that
version and tick against the same store.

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

## Refresh and dispatch

- `tick()` reads deployments serially, launches POSTs in the background and
  returns the admitted runs. Inspect `registry.snapshot(deployment)` for
  running jobs, errors and history. For tests, `tick(now)` fixes the Unix
  time of discovery, admission and settlement. Use `clock.drain()` before
  checking outcomes. Real execution deadlines still apply.
- Watch each deployment on startup and again with new runtimes on a version
  switch or rollback. The host must open both workspaces at the bound
  version. The first tick reads immediately. Later ticks read at least every
  `refresh` seconds (default 300) plus polling and read time. Failed reads
  suspend admission and retry on the next tick. For data-driven discovery,
  grant the reader a suitably restricted database handle. Keep reads free
  of writes and paid calls.
- To request an earlier read, give visitor or job code the same deployment's
  `clock.hint(deployment)` as `host.cron`. Call `cron.changed()` after committing
  a change. Discovery cannot have this grant. Hints are local and coalesce.
  A change during discovery discards the batch and requests another read
  next tick. Avoid signaling unrelated changes since continuous invalidation
  can delay dispatch. A lost hint can cause a short late window to expire.
- Each due batch gets one fresh read. A moved or removed occurrence drops
  out. Unchanged nominal times use the latest route and body. The registry
  rechecks the generation, holds and claims atomically. Check external
  data again in the handler if changes after admission matter.
- `max_workers` bounds concurrent POSTs per clock. When full, runnable
  work waits unclaimed until another tick. Misses and overlaps can still
  be recorded. Allow capacity for discovery and visitors separately. Use
  dedicated workspaces per deployment, separate from visitors. Grant
  thread-safe objects and bound their calls independently. A
  [worker deadline](apps.md#a-hard-deadline-request_deadline) cannot
  stop a host call already in progress.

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
