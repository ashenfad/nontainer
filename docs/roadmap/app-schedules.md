# Schedules for published apps

**Draft for review.** The APIs below are proposals. The first test is a
published app that rolls up yesterday's events at 02:00 with no browser,
no agent harness and no surviving authoring session. A second test lets
a visitor reschedule a reminder without republishing the app.

A [workspace schedule](schedules.md) runs a command for a session. An
[app](../apps.md) can outlive that session. Give the app two jobs of its
own. It describes the schedules it wants, and it handles a POST when one
falls due. The host keeps time and records what ran.

## What the app author writes

```python
# app/api/_cron.py
from host import db

def get():
    jobs = [
        {"id": "daily", "cron": "0 2 * * *", "tz": "UTC", "route": "_rollup"}
    ]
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
from datetime import datetime, timedelta

def post(req):
    day = datetime.fromisoformat(req.cron.due).date() - timedelta(days=1)
    db.execute(
        "INSERT OR REPLACE INTO daily(day, total) "
        "SELECT ?, count(*) FROM events WHERE day = ?",
        (day.isoformat(), day.isoformat()),
    )
    return {"ok": True}
```

Here the app stores UTC dates and `daily.day` is a primary key. Using
the nominal UTC due time gives the same day even if delivery runs late.
A client can read the result the following morning.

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
  outside the publication. Apply timeouts and concurrency limits, and
  record exceptions and non-2xx responses as failures.

A visitor may influence a job through app data. Keep routes fixed in
code and validate inputs in the handler. The host decides which deployments
can run schedules and bounds list size, cadence and spending. Discovery
itself executes app code. Give it a deadline and read-only data grants
where available. A frozen filesystem cannot make a database client pure.

## When to read again

The app's data is authoritative. A reminder edit requires one data
write. The clock can rebuild its view without replaying timer operations.

1. Discover on activation, restart and every change of current version,
   including rollback. Removing `_cron.py` removes the schedules.
2. Offer `from host import cron` in the app extension. Call
   `cron.changed()` after committing a change that could affect `get()`.
   The call asks the host to read again. It takes no arguments, carries
   no definitions and can only invalidate the bound deployment.
3. Coalesce bursts. If a change arrives during discovery, read again
   afterwards. Discard a result if the deployment changed underneath it.
   Recheck occasionally to recover missed signals and external writes.
   Document the resulting delay for newly added timers.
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
Measure discovery calls per write burst before adding finer controls.

## What can run

The host identifies a deployment independently of the version, session
and URL. Two deployments of the same code may serve different databases.
Only the current version of an enabled deployment drives its clock.

- Before dispatch, re-read desired state for due work. Check the current
  version, holds, ID and nominal time. Drop cancelled or moved work.
  Pin that snapshot for the handler. A change after admission cannot
  undo an external write. A reminder handler should check its row again.
- Claim once per (deployment, ID, nominal UTC due time). Preserve compact
  claims across edits, restarts and version switches. A completed one-shot
  can stay in `get()` without firing again. A new due time or a new ID
  identifies a new occurrence. Skip overlapping runs of the same ID.
- On unpublish, stop admitting work and cancel outstanding runs where
  possible. Retain enough history to explain failures. A crash after a
  database write can leave the outcome unknown. Avoid blind replay and
  use a unique business key or `req.cron.fire` for external deduplication.

Reuse timing and occurrence rules from [scheduled commands](../schedules.md).
Today's clock reads session heads and the fire path expects a workspace.
Prove the app path separately before extracting shared code.

## First implementation and review gates

| Step | Evidence to bring back |
| --- | --- |
| 1. Dispatch a single occurrence with a fake clock | Publish only `_cron.py` and `_rollup.py` under `api/`. Delete the session. Observe one database row, zero session branches created, and HTTP 404 for both private routes. A public POST cannot forge cron metadata. |
| 2. Reconcile live data | Create, edit and cancel reminders. Race a change with discovery, lose a hint, return an invalid list, then recover. Verify the next due time and the absence of stale dispatch. |
| 3. Exercise deployment lifetime | Race two clocks for one occurrence, restart, republish, roll back and unpublish. Check claims and holds. Run the same version over two databases and verify isolation. |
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

## Questions for review

1. Should discovery see an explicit allowlist of read-only host objects?
   How should an embedder expose a store with no read-only client?
2. Is a full read per due batch affordable? Measure a static list and a
   changing list of 1,000 reminders before adding targeted lookups.
3. How long may a missed hint delay a new one-shot? Choose a refresh
   interval and late-delivery policy together, including after downtime.
4. Should disabling and later re-enabling a deployment catch up missed
   jobs? Define when a deleted deployment's claims can be forgotten.
