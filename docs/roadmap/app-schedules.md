# Schedules for published apps

**Draft for review.** The APIs below are proposals. The first test is a
published app that rolls up yesterday's events at 02:00 with no browser,
no agent harness and no surviving authoring session. A second test lets
a visitor reschedule a reminder without republishing the app.

A [workspace schedule](schedules.md) runs a command for a session. An
[app](../apps.md) can outlive that session. Give the app two jobs of its
own. It describes the schedules it wants, and it handles a POST when one
falls due. The host keeps time and records what ran.

## Who owns what

| nontainer | Embedder (Studio, for example) |
| --- | --- |
| Open a frozen publication for scheduled execution, even if every route is private | Identify enabled deployments and bind each to a version, database and grants |
| Invoke and validate discovery, dispatch an internal POST and supply `req.cron` | Observe data changes, run the clock and choose refresh and resource limits |
| Compute due times, reconcile definitions and enforce atomic occurrence claims keyed by the supplied deployment ID | Supply durable runtime storage, manage holds and show outcomes |

The host resolves the same version it serves to visitors. Studio uses its
deployment manifest for that choice. Two deployments of one publication
can use different databases. Give each a stable ID independent of its
version, URL and authoring session.

Reuse the timing rules from [scheduled commands](../schedules.md) where
they fit. Today's clock reads session heads and its fire path expects a
workspace. Start with a host-supplied tick and a single dispatch. A
reusable clock loop can follow once the app path works.

## What the app author writes

```python
# app/api/_cron.py
from host import db

def get():
    jobs = [{
        "id": "daily", "cron": "0 2 * * *", "tz": "UTC",
        "route": "_rollup", "timeout": "5m", "late": "6h",
    }]
    for key, due in db.query("SELECT id, due FROM reminders WHERE active = 1"):
        jobs.append({
            "id": f"reminder-{key}",
            "at": due,
            "route": "_remind",
            "body": {"id": key},
        })
    return jobs
```

`get()` returns the complete list. Each entry has a stable app-local
`id`, exactly one of `at` (an absolute timestamp with offset) or `cron`
(the workspace grammar, optional IANA `tz`, default UTC), a route and an
optional JSON body. Store the intended time. Computing "ten minutes from
now" on every read would push a reminder forward forever.

```python
# app/api/_rollup.py
from host import db
from datetime import date, datetime, timedelta

def post(req):
    stop = datetime.fromisoformat(req.cron.due).date()
    last = db.query("SELECT max(day) FROM daily")[0][0]
    if last:
        day = date.fromisoformat(last) + timedelta(days=1)
    else:
        first = db.query("SELECT min(day) FROM events")[0][0]
        day = date.fromisoformat(first) if first else stop - timedelta(days=1)
    while day < stop:
        key = day.isoformat()
        db.execute(
            "INSERT OR REPLACE INTO daily(day, total) "
            "SELECT ?, count(*) FROM events WHERE day = ?",
            (key, key),
        )
        day += timedelta(days=1)
    return {"ok": True}
```

Dates are UTC `YYYY-MM-DD` strings. The app finalizes days in order and
`daily.day` is a primary key. If Friday is the last row and the clock
returns on Monday at 03:00, Monday's 02:00 POST writes Saturday and
Sunday, including a zero for a quiet day. A partial run resumes from the
last committed day. The nominal due time fixes the end of the range.

## Routes and authority

- The host dispatches internally to `app/api/<route>.py`'s `post(req)`.
  A route is a single module name. Reject URLs, paths, dotted names and
  the discovery module itself. Validate the target before admitting work.
- A public route like `refresh` can also serve a Refresh button. Use a
  private route like `_rollup` for background work. Keep the existing
  HTTP refusal for **all** underscore modules, including `_cron`. Only
  the internal dispatcher can select a private target for a fire.
- The body arrives in `req.json`. The runtime supplies `req.cron.id`,
  `req.cron.due` (UTC ISO 8601) and `req.cron.fire` (occurrence key).
  Ordinary requests have `req.cron = None`. Headers and JSON cannot set
  it. Scheduled requests carry no visitor credentials.
- Use the frozen publication's read-only filesystem and cache. Writes go
  through granted host objects. No session fork, commit, land, inbox,
  shell or wake. Record claims, holds and outcomes in host runtime state
  outside the publication. Record exceptions, timeouts and non-2xx
  responses as failures.

A visitor may influence a job through app data. Keep routes fixed in
code and validate inputs in the handler. The host decides which deployments
can run schedules and bounds list size, cadence and spending.

**Discovery.** Start with the deployment's grants. The host can narrow
them, for example by substituting a read-only database client or omitting
paid model calls. Refuse `cron.changed()` during discovery. Give `get()`
a short deadline and bound both entry count and response bytes. Teach
authors to keep it free of writes and paid calls. Run it twice with
instrumented test grants to catch side effects. Arbitrary host objects
can still write even with a frozen filesystem.

**Scheduled POSTs.** Reserve capacity for visitor requests. Give jobs
their own concurrency budget and wall-clock deadline. The optional
`timeout` duration starts at admission and is capped by the host, which
also supplies a default. Keep the ordinary request settings unchanged.
The handler's execution budget must accommodate the scheduled work.
Propagate the remaining time and cancellation into host calls where
supported. [Killing a worker](../apps.md#a-hard-deadline-request_deadline)
cannot stop a host call already in progress. Bound those calls separately.

## When to read again

A visitor changes a cadence with one data write. A separate timer API
would ask every handler to update the data and then call `set` or
`cancel`. A crash between those writes or a forgotten call could leave
the old timer in place indefinitely. Here every successful discovery
rebuilds the clock's view from the app's data. A lost hint costs time.

1. Discover on activation, restart and every change of current version,
   including rollback. Removing `_cron.py` removes the schedules.
2. Offer `from host import cron` in the app extension. Call
   `cron.changed()` after committing a change that could affect `get()`.
   The call asks the host to read again. It takes no arguments, carries
   no definitions and can only invalidate the bound deployment.
3. Coalesce bursts. If a change arrives during discovery, read again
   afterwards. Discard a result if the deployment changed underneath it.
   Refresh periodically even without hints. Publish the maximum interval
   between refreshes. With a healthy clock, a lost hint can delay discovery
   by that interval plus the read time. A short-lived one-shot can miss
   its window, so choose the interval with the shortest supported `late`
   in mind.
4. A successful `[]` removes everything. On an exception, timeout or
   invalid list (including duplicate IDs), keep the last good view for
   inspection, surface the error, suspend dispatch and retry discovery.
   Never run old code as a fallback for a broken new version.

For example, an app that derives reminders from a granted calendar
can signal a change in the same handler that updates the calendar.

```python
# app/api/reschedule.py
from host import calendar, cron

def post(req):
    calendar.reschedule(req.require("id", str), req.require("due", str))
    cron.changed()
    return {"ok": True}
```

The calendar grant enforces authorization and validates the date. A
change in a different calendar client needs a host notification or the
periodic refresh. Discovery itself must never signal a change.

**Studio experiment.** Observe committed writes to the live `db` for
deployments with schedules. This covers a handler, a job and an agent's
`run_python` import. In Studio those writers can share a database file
across different handles. Key the signal by store identity and fan it out
to the deployments that use it. Ignore test databases. If this works,
the building-apps skill can teach the ordinary database example without
a single call to `changed()`. Keep the explicit hint for other stores.
Measure discovery calls and latency during bursts and continuous writes
to an unrelated table. If necessary, space out hint-driven reads per
deployment. Keep a pending change until read and preserve the periodic
refresh and pre-dispatch checks even under sustained traffic.

## Admission and recovery

**Read once per due batch per deployment.** A fresh `get()` catches a
cancellation or a time change even if the external store sent no hint.
Discard the batch if its version changed. Match each candidate by ID and
nominal time, dropping any that disappeared or moved. Use the fresh route
and body. At admission, recheck the deployment's enabled flag, version
and holds. Skip overlapping runs of the same ID. Pin the admitted snapshot
for the handler. A reminder handler should check its row again before
sending because data can change after discovery.

**Offer only the latest due occurrence of each schedule.** For app
schedules, propose an optional `late` duration for both kinds, default
`1h`, maximum `1d`. Admit from the nominal due time through `due + late`,
strictly before the next due time if recurring. The window governs
starting work. Once admitted, the job has its own execution deadline.
Record an expired occurrence as missed. The app decides how to fill gaps.

- Start new recurring schedules at activation. After host downtime,
  consider only the latest occurrence within the window. A one-shot
  discovered late can still run inside its window.
- Disabling a deployment stops admission. On re-enable, admit only jobs
  due at or after re-enable time. Keep this cutoff across restarts.
  Version switches and rollbacks preserve the deployment's identity.
- On unpublish, stop admission and request cancellation of running jobs.
  A crash after an external write can leave an unknown outcome. Avoid
  blind replay and use a business key or `req.cron.fire` for deduplication.

**Keep compact claims through the longest permitted window.** Atomically
claim (deployment ID, schedule ID, nominal UTC due time) before dispatch.
Two clocks must share that decision. Once settled, the full record can
give way to a compact claim. Retain it through `due + 1d`, including
across edits, restarts, rollbacks and deployment removal. After that,
no valid definition can admit the occurrence. Never expire a running
job on this basis. Keep display history on a separate retention policy.

For example, a noon reminder runs with `late=1m`. At 12:05 an edit
extends it to `1h`. Dropping the claim at 12:01 would allow a second
POST. Changing a recurring job from every minute to hourly creates the
same risk. A completed one-shot can stay in `get()` indefinitely. To
request a new occurrence, change its ID or due time.

## First implementation and review gates

| Step | Evidence to bring back |
| --- | --- |
| 1. Dispatch a single occurrence with a fake clock | Publish only `_cron.py` and `_rollup.py` under `api/`. Delete the session. Observe one database row, zero session branches created, and HTTP 404 for both private routes. A public POST cannot forge cron metadata. |
| 2. Reconcile live data | Move or cancel a reminder without a hint. Verify one fresh read per due batch and no stale POST. Race a change with discovery, return an invalid list and recover. Check a missed hint on a new timer both inside and outside its late window. |
| 3. Exercise deployment lifetime | Race two clocks, compact a claim, extend the window and roll back. Expect one POST. Compare restart with re-enable, test holds, unpublish mid-run and verify isolation across two databases. |
| 4. Try the Studio authoring loop | Inspect schedules and simulate a due time against a test database. No background clock in preview by default. Show a discovery error separately from a failed POST. |

**Start with step 1.** Today [static publications](../apps.md#static-publications-files-only-and-no-executor)
get no executor when every module is private. Try an explicit execution
opt-in for the scheduler's frozen open. Keep ordinary static serving cheap.
Existing private helper modules must never start running merely because
a host upgrades. Check the test dispatcher too, since it currently excludes
private modules.

## Where agents fit

A nightly briefing is the same POST. The handler selects events, asks a
helper to summarize those inputs, then stores the result keyed by day.
Give the helper no database access. Treat its deadline, cancellation and
cost as part of the fire. The host must opt into unattended model use.

Two independent experiments follow from that example.

- **Studio.** Run the briefing first with agex's existing scratch tasks,
  then with an Agno implementation that can run without agex installed.
  Compare validation, grants, cancellation and cost reporting. Use the
  results to decide what, if anything, belongs in a shared task API.
- **Workspace round 2.** Continue [scheduled delegation](schedules.md#round-2-delegates-and-operations)
  against both harnesses. A fresh delegate still forks a session. A
  published app has no parent to fork or resume. Neither experiment
  blocks the model-free app schedule.

## Measurements before choosing Studio defaults

1. Compare a static list with 1,000 changing reminders. Include executor
   startup, serialization and validation in the cost of each full read.
   Measure delay from commit to discovery with a lost hint and under
   continuous unrelated writes. Use those results to set refresh intervals.
2. Saturate the scheduled job budget while serving visitor requests.
   Measure visitor latency, test a slow host call and check when the
   worker and job slot actually become available after cancellation.
