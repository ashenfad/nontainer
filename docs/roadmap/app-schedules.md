# Schedules for published apps

**Proposal for milestones 1.1 and 1.2** in the [scheduling roadmap](schedules.md#build-order).
An [app](../apps.md) declares its schedules and handles an internal POST
when one falls due. The host keeps time and records what ran.

## A headless app

An automation that rolls up yesterday's events at 02:00 can publish
just these two files.

```text
app/
└── api/
    ├── _cron.py
    └── _rollup.py
```

`_cron.py` returns one daily entry targeting `_rollup`. Its private
handler writes the result through the deployment's database grant.
There is no `index.html`, public API or need to issue a visitor link.
The automation keeps running after its authoring session is deleted.
The host can manage it entirely by deployment ID.

The same publication can grow a dashboard. Add `app/index.html` and
`app/api/daily.py` in a later version to show the results. Keep the
deployment ID, database, schedule IDs, claims, holds and run history.
Rolling back to the headless version removes the dashboard and keeps
the rollup. Serving a page, accepting public requests and running
scheduled work are independent capabilities of one publication.

This is how an author publishes a background job. The workspace's
`cron/` files remain local to the session. There is no standalone
schedule publication or automatic conversion of terminal commands.

## Who owns what

| nontainer | Embedder (Studio, for example) |
| --- | --- |
| Open a frozen publication for scheduled execution, even if every route is private | Identify enabled deployments and bind each to a version, database and grants |
| Invoke and validate discovery, dispatch an internal POST and supply `req.cron` | Observe data changes, run the clock and choose refresh and resource limits |
| Compute due times, reconcile definitions and provide a default shared registry | Give all clocks the same registry, manage holds and show outcomes |

The host chooses the active version for each deployment. If it serves
visitors, they see that same version. Studio uses its deployment
manifest for that choice. Two deployments of one publication
can use different databases. Give each a stable ID independent of its
version, URL and authoring session.

Default to the store's shared KV under a separate deployment namespace.
This state survives deletion of the authoring session and creates no
publication commits. An embedder can supply another durable backend.
It must support an atomic conditional update (compare-and-swap or a
transaction) of the state for one schedule in one deployment. All clocks
must see the same activation time, active run and occurrence claims.

Reuse the timing rules from [scheduled commands](../schedules.md) where
they fit. Today's clock reads session heads and its fire path expects a
workspace. Start with a host-supplied tick and a single dispatch. A
reusable clock loop can follow once the app path works.

## What the app author writes

The two modules below are the entire headless app. The deployment
supplies a database with `events(day)` and `daily(day, total)` tables.

```python
# app/api/_cron.py
def get():
    return [{
        "id": "daily", "cron": "0 2 * * *", "tz": "UTC",
        "route": "_rollup", "late": "6h",
    }]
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

### Editable reminders

An app with a reminders table and a private `_remind` handler can also
derive its schedules from live rows. A visitor reschedules a reminder by
editing the data. No new version is needed.

```python
# app/api/_cron.py
from host import db

def get():
    return [
        {"id": f"reminder-{key}", "at": due,
         "route": "_remind", "body": {"id": key}}
        for key, due in db.query("SELECT id, due FROM reminders WHERE active = 1")
    ]
```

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

**Scheduled POSTs.** Start with a second frozen `AppRuntime` for the
same published version. Give its `AppsConfig` a host-set execution
timeout, tick limit and wall-clock deadline (`request_timeout`,
`request_tick_limit`, `request_deadline`). A long rollup can exhaust a
visitor's tick budget even with extra time. Keep visitor settings intact.
The workspace executor owns the workers. Limit concurrent jobs explicitly
and reserve capacity for visitors. A second runtime alone cannot do that.

Use one job ceiling in the first implementation. Defer per-entry
`timeout` until internal dispatch can enforce a shorter deadline on a
single call. Propagate remaining time and cancellation into host calls
where supported. [Killing a worker](../apps.md#a-hard-deadline-request_deadline)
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
   by that interval plus the read time.

Allow a `late` window shorter than the refresh interval. A meeting alert
may be useless a minute late. Suppose a visitor creates a 09:01 reminder
with `late=1m` just after the 09:00 refresh. If the hint is lost and the
next refresh is at 09:05, the clock records a miss. The host can warn
when a short window makes delivery depend on the hint.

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

## When discovery fails

Validate each entry of a complete list independently. One malformed
reminder must leave the daily rollup runnable. Apply the same rules
during refresh and before dispatch.

| Result | What the clock does |
| --- | --- |
| Empty list | Remove every definition. Retain unexpired claims. |
| Bad time, unknown route or field, invalid option or oversized body | Report the error against the ID and suspend it. Never fall back to its previous definition. |
| Duplicate ID | Reject every entry with that ID, even if only one is otherwise valid. Report all conflicting positions. |
| Missing or unusable ID | Report the list index and ignore the entry. |
| Exception, timeout, non-list result or exceeded total entry or byte limit | Suspend dispatch for the deployment. Preserve the prior view for inspection, report the discovery error and retry. |

Check the whole response bounds before accepting any entries. A complete
list removes previously known IDs that are now absent. An ID reported
as invalid remains suspended. After a failed read, never dispatch from
the old view or infer removals from a partial result.

## Admission and recovery

**Read once per due batch per deployment.** A fresh `get()` catches a
cancellation or a time change even if the external store sent no hint.
Discard the batch if its version changed. Match each candidate by ID and
nominal time, dropping any that disappeared or moved. Use the fresh route
and body. At admission, recheck the deployment's enabled flag, version
and holds. Skip overlapping runs of the same ID. Pin the admitted snapshot
for the handler. A reminder handler should check its row again before
sending because data can change after discovery.

**When recurring work starts.** On first valid discovery of a recurring
ID, persist the time the host accepted its cadence and time zone. Only
occurrences strictly after that time qualify. A daily 09:00 digest first
seen at 09:30 starts tomorrow, even if a lost hint delayed discovery
from 08:55. A one-shot keeps its explicit due time and may still run late.

- Preserve the cutoff across restarts, version switches and changes to
  the route, body or `late` if the cron expression and effective time
  zone are unchanged.
- Reset the cutoff on a cadence or zone change, a switch from one-shot
  to recurring, or recreation after an observed removal. A rollback to
  an earlier cadence is another change. Keep occurrence claims intact.
- Suspension alone preserves the last valid timing and cutoff. Compare
  against them when the entry becomes valid again.

**Offer only the latest due occurrence of each schedule.** For app
schedules, propose an optional `late` duration for both kinds, default
`1h`, maximum `1d`. Admit from the nominal due time through `due + late`,
strictly before the next due time if recurring. The window governs
starting work. Once admitted, the job has its own execution deadline.
Record an expired occurrence as missed. The app decides how to fill gaps.

- After host downtime, keep the persisted cutoffs and consider only the
  latest eligible occurrence within the window.
- Disabling a deployment stops admission. On re-enable, admit only jobs
  due at or after re-enable time. Keep this cutoff across restarts.
  Version switches and rollbacks preserve the deployment's identity.
- On unpublish, stop admission and request cancellation of running jobs.
  A crash after an external write can leave an unknown outcome. Avoid
  blind replay and use a business key or `req.cron.fire` for deduplication.

**Decide admission atomically.** In one registry update, check the
current timing and cutoff, check for an existing claim for (deployment
ID, schedule ID, nominal UTC due time), and decide overlap. Record the
winning run or an overlap skip. A duplicate leaves the original decision
alone. Two clocks racing on different due times for the same ID must
never both see an idle schedule. Dispatch only after the update succeeds.

**Keep compact claims through the longest permitted window.** Replace
a settled record with a compact claim. Retain it through `due + 1d`, including
across edits, restarts, rollbacks and deployment removal. After that,
no valid definition can admit the occurrence. Never expire a running
job on this basis. Keep display history on a separate retention policy.

For example, a noon reminder runs with `late=1m`. At 12:05 an edit
extends it to `1h`. Dropping the claim at 12:01 would allow a second
POST. A completed one-shot can stay in `get()` indefinitely. To request
a new occurrence, change its ID or due time.

## Implementation order

Each step is a separately testable PR. Start with a single occurrence.
The first three steps need no browser, agent harness or Studio process.

### 1.1 in nontainer

**A. Discover and dispatch a private route.** Publish the two-file
headless app, delete the session and supply one due time directly.
Discover the daily entry and invoke its POST. Expect one database row
and no new session branches. Verify HTTP 404 for both private modules.
In a separate app, verify a public POST cannot forge cron metadata.

Today [static publications](../apps.md#static-publications-files-only-and-no-executor)
get no executor when every module is private. Try an explicit execution
opt-in for the scheduler's frozen open. Keep the ordinary open static.
Upgrading the host alone must never activate private helper modules.
Check the test dispatcher too, since it currently excludes private modules.

**B. Reconcile definitions and claim occurrences.** Add the deployment
registry, validation, activation cutoffs and atomic admission. Test a bad
row, duplicate IDs and an over-limit list separately. Race two clocks on
the same occurrence and on overlapping occurrences. Compact a claim,
extend the window and roll back. Expect one POST. Verify isolation across
two deployments of the same version with separate databases.

**C. Drive the clock.** Add change hints, periodic refresh, recovery
and execution limits. With a fake clock, move or cancel a reminder
without a hint. Verify one fresh read per due batch and no stale POST.
Race a change with discovery. Check the 09:01 reminder and 09:00 digest
examples. Compare restart with re-enable, test holds and cancel mid-run.

### 1.2 in nontainer-studio

**D. Manage the deployment.** Connect publication, version changes,
unpublish and live database invalidation to the clock. Publish a headless
app without a placeholder page. Show **View runs** with next due times,
holds and failures in place of an empty preview or a link to a missing
page. Verify a rollup after session deletion and cancellation on
unpublish. In a second test, add a dashboard and roll back. Verify that
the database and history survive and the same occurrence runs only once.

**E. Teach and test the authoring loop.** Add headless and interactive
examples to the building-apps skill. Let the author inspect definitions,
simulate a due time against a test database and distinguish discovery
errors from failed POSTs. Keep the background clock off in preview by
default. Verify both examples without changing live data.

The first release runs handlers directly. A future `sh()` could let a
handler wrap a published pipeline under the same grants and limits.
None of these steps depends on nested shell execution.

## Where agents fit

A nightly briefing is the same POST. The handler selects events, asks a
helper to summarize those inputs, then stores the result keyed by day.
Give the helper no database access. Treat its deadline, cancellation and
cost as part of the fire. The host must opt into unattended model use.

Two independent experiments follow from that example.

- **Alongside 1.2 in Studio.** Run the briefing with agex's existing
  scratch tasks, then with an Agno implementation that can run without
  agex installed.
  Compare validation, grants, cancellation and cost reporting. Use the
  results to decide what, if anything, belongs in a shared task API.
- **Workspace round 2.0.** Continue [scheduled delegation](schedules.md#round-20-workspace-delegation)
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
