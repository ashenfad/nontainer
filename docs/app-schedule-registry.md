# Deployment schedule registry

Use `nontainer.apps.AppScheduleRegistry` to share admission decisions across
clocks. Choose a stable deployment ID per installation, even if two installations
serve the same publication version. All clocks need the same kvgit store and
limits. The registry uses one compare-and-swap document per deployment outside
session branches and publication commits. Writes serialize within a deployment.
The host supplies Unix timestamps, discovery, route validation and execution.

See the [registry workload and measurements](../benchmarks/app_schedules.md)
for retention and write costs at one-minute and ten-second intervals.

## Admit one occurrence

The lifecycle owner calls `bind` on activation and version changes. Repeating
a binding preserves timing state. A clock takes a snapshot **before** reading
definitions from that version. This example assumes the host passes a complete
list from `discover()` and a `validate_route(name)` callback that raises
`ValueError` for an invalid or missing POST handler.

```python
from time import time
from nontainer.apps import AppScheduleRegistry

registry = AppScheduleRegistry(store)
registry.bind("acme", "v1", now=time())

def claim_daily(discover, validate_route):
    view = registry.snapshot("acme")
    if view is None or not view.enabled:
        return None
    try:
        entries = discover(view.version)
    except Exception as exc:
        registry.suspend(view, str(exc))
        return None
    now = time()
    fresh = registry.reconcile(view, entries, validate_route=validate_route, now=now)
    if fresh is None or fresh.discovery_error or "daily" not in fresh.schedules:
        return None
    due = fresh.schedules["daily"].previous_at(now)
    if due is not None:
        return registry.admit(fresh, "daily", due, now=now)
```

Only a returned run authorizes a POST. Use its pinned `version`, `route`, `body`,
`id`, UTC nominal `due` and occurrence key `fire`. Settle it once with
`registry.finish(run, "ok", now=time())` for a 2xx response. Other outcomes
are `failed`, `cancelled` and `unknown`, with optional `error=` text.
An unresolved run stays in `snapshot("acme").running` indefinitely.
The host owns cancellation and recovery. External writes can outlive a
handler, so use a business key or `fire` to deduplicate them.

## Discovery and controls

- Supply a complete list. Defaults are 1,000 entries, 1,000,000 bytes total
  and 64,000 bytes per body, measured as compact ASCII-escaped JSON.
  A failed read, non-list or exceeded total limit suspends the deployment.
  Its prior definitions remain inspectable. A successful empty list removes
  every definition. A stale `reconcile` or `suspend` returns `None` when
  another discovery or binding change has won. Discard that batch.
- Each entry requires a workspace-style schedule `id`, a `route` and exactly one of
  `every` (elapsed duration), `at` (ISO timestamp with explicit offset) or `cron` (workspace grammar,
  optional IANA `tz`, default UTC). Optional fields are a JSON `body` and
  `late` duration, default `1h`, maximum `1d`. Unknown fields, bad entries
  and all occurrences of duplicate IDs appear in `errors` by ID.
  `ignored` reports unusable IDs by zero-based position.
- `spec.next_after(t)` returns the next nominal Unix timestamp strictly
  after `t` and any recurring cutoff, or `None` when no future time exists.
  A one-shot at or before `t` can still qualify under its late window.
  Use the snapshot and admission checks for live eligibility, including
  holds, claims and deployment controls.
- Recurring work starts strictly after first valid discovery. Changing
  cadence or zone, switching from a one-shot or recreating a removed ID
  resets that cutoff. Suspension, route and body edits preserve it.
  A one-shot can already be due on first discovery.
- Use `set_hold("acme", "daily", "under review")` and release with `None`.
  Holds survive schedule removal. To change the source, bind the new frozen
  revision to the same deployment. When retiring a deployment, disable it with
  `bind("acme", "v1", enabled=False, now=time())`. After re-enabling,
  only occurrences due at or after that time qualify.
- Admission checks the current generation, controls and latest occurrence
  atomically. The late window includes its endpoint. Expired occurrences
  record `missed`, and competing occurrences of a running ID record
  `overlap`. Repeated claims leave the first decision intact.
- The newest 50 settled decisions per deployment appear in `history` by
  default. Compact claims survive through due plus one day. Reconciliation
  drops older claims, keeping the latest for each present ID so a completed
  reminder can stay in discovery without generating repeated misses.

## Elapsed intervals

Use `{"id":"poll","every":"7m","route":"_poll"}` for fixed elapsed
time. Combine whole units in descending order (w, d, h, m, s). A day
is 24 hours. Only calendar cron accepts a time zone. The interval grid
starts at first valid discovery while enabled. Equivalent durations,
handler changes and restarts keep the anchor. Changing the duration or
removing and reintroducing the ID resets it. Only the latest slot is
eligible after downtime. Overlap and late rules still apply.

`AppScheduleRegistry(min_interval=60)` sets the floor in seconds for
`every`. Set the same value on all replicas and on `register_schedule_test`.
A smaller `test_min_interval` permits faster draft checks and warns on
test-only entries. A single explicit interval test treats DUE as the
first slot of an isolated schedule. Each preview starts a fresh grid.

If a host permits sub-minute intervals, `max_fast_intervals` sets the
number allowed per deployment. The default is unlimited. The first valid
sub-minute intervals in discovery order use the allowance. Each excess
ID appears individually in `errors`. A held definition counts until it is
removed. One-shots, cron and intervals of a minute or more remain available.
Keep the same policy on all registry clients. For runtime start limits,
see [clock budgets](app-schedule-clock.md#sharing-a-start-budget).

Interval runs and history records expose `coalesced`, the number of
older grid slots folded into that decision. If a ten-second job last
ran at +10s and the clock returns at +45s, it selects +40s and reports
two coalesced slots. An earlier clock cannot then start +20s or +30s.
A worker shortage alone leaves the decision open. Elapsed slots before
re-enabling are excluded. Calendar and one-shot records use zero.

## Reading and upgrading claims

`snapshot.claims[id]` is a read-only sequence of exact nominal timestamps
in recording order. Use `due in snapshot.claims.get(id, ())` for membership.
Length, indexing and membership work directly on the stored runs. Use
`list(...)` only when you need every timestamp. A snapshot is advisory.
Call `admit` for the atomic decision, including when using your own clock.

The registry stores regularly spaced claims as a first timestamp, whole
seconds between claims and a count. An exception can start a new run or
remain a single timestamp. For example, if a job settles at +60, +120,
+180 and +300 seconds, changing the ID's definition to a one-shot at
+240 can still run it. Changing it to +120 cannot replay that occurrence.
A cadence's `through` marker separately prevents backfill on the same grid.

**Upgrade all processes sharing a store together.** Stop old readers and
writers, drain workers and take a consistent backup before restarting.
Old flat documents are readable. The first state change writes a tagged
document that earlier SDKs cannot read. Rolling an app back to an older
publication is safe on the new SDK. To downgrade the SDK, restore a
compatible backup offline and reconcile any effects since that backup
before enabling jobs again. Deleting registry state loses deduplication.

## Inspecting schedule health

`view.stats[id]` gives an `AppScheduleStats` summary even after another
job fills the shared history. Counts start with the first decision
recorded by this SDK. A removal drops the summary on reconciliation.
Claims follow independent retention rules. `view.claim_bytes` measures the
encoded claims map alone, excluding database overhead.

`last` is the latest decision. `runs` counts settled admissions, including
cancelled and unknown outcomes. Misses and overlaps have separate counts.
`consecutive_failures` counts failed runs since the last success. Skipped
interval slots contribute to `coalesced`. An overrun takes longer than
the interval at admission. `last_lag`, `last_wait` and `last_duration`
are seconds for the last settled admission. Lag starts at nominal due time.
Wait counts observed deferral of that occurrence. Duration measures local
dispatch or, for a host executor, admission through settlement. Independent
clocks may supply `waited=` on admission and `duration=` on settlement.
