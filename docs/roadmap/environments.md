# Execution environments for apps and services

**Design spike, December 14, 2026.** Companion to [services](services.md).
The [experiment](environment_probe.py) runs on Nontainer 0.28.0. The
configuration and agent syntax proposed below are sketches. Neither
[the bindings PR](https://github.com/ashenfad/nontainer/pull/481) nor
[the dispatch probe](https://github.com/ashenfad/nontainer/pull/480)
implements them. For same-user Commons, the decisions here supersede
the earlier proposal's read-only routes, per-route grants and single-hop
restriction. Cross-user publication remains separate.

A planner tests a button that books a calendar event. It seeds a morning
appointment from the terminal, clicks the button in a browser and checks
the result in a Python test. All three steps should see the same calendar.
A second planner running the same test should see its own appointments.
When the user clicks the real button, it should book a real event.

**Choose the environment once at the entry point.** Carry that choice
through service calls. Each app still gets its own resources. The agent
shouldn't have to enumerate the dashboard's dependencies to test a button.

## Decision: snapshot the draft once per authoring test

Capture the working tree at the start of each opted-in authoring test.
Run the entire invocation in its own temporary runtime with the selected
environment. A browser run uses one capture for the page, its modules
and all handler requests. A later invocation sees later edits. Ordinary
interactive preview stays live.

| State | Lifetime |
| --- | --- |
| Author's working files, including pending additions, changes and deletions | Captured once per test invocation |
| Writes to scratch files and cache, where allowed | Discarded when that invocation ends |
| Local and provider test databases | Reused across invocations until scope reset or close |
| Provider code | Current authorized commit, resolved once per service call |

Generalize the capture behind [schedule previews](../../nontainer/calls.py).
Under the workspace lock take a consistent head and pending delta. Reuse
the head for a clean workspace. For dirty state apply the delta to a
disposable branch. Never advance the author's head, change their index
or discard their pending work. Release the lock before driving the test.
Keep the capture alive until its last request settles, including after
cancellation, then release references and remove temporary branches.

Use a frozen view for read-only execution and a disposable writable
workspace when a test needs writes. Keep the author's identity for
resource selection. Supply the chosen host objects before opening the
runtime. Do not inherit live capabilities or schedule-only commands
from the preview helper. This avoids swapping the resources of an active
worker. Keep the snapshot API internal until another use makes its
public shape clear.

## What the spike established

The [reproducer](environment_probe.py) runs a planner and a calendar with
process isolation, synthetic event lists and a fixed host-supplied route.
It imports a helper from the calendar's committed tree. From a checkout
with the apps extra and its Playwright Chromium installed, run

```sh
uv run --locked --extra apps python docs/roadmap/environment_probe.py
```

| Check | Observed on macOS, Python 3.11 and 3.13 |
| --- | --- |
| Bind only the planner's `db` to `testdb` | The planner wrote to the copy. Its service call still booked an event in the simulated live calendar. |
| Swap both `db` and `services` on a draft | The test calendar received the draft's changed title. Resolving the same workspace's head missed the edit. |
| Give a committed planner one complete set of test objects | A `ws-curl` POST, a Chromium `test_app` click and a `ws-pytest` assertion all saw the same calendar. |
| Reopen that commit twice and issue simultaneous POSTs | A saw its earlier bookings and A's new event. B saw only its seed and B's event. Neither changed live data. |
| Omit the test calendar | The request failed. It made no live booking. The planner's earlier write to its own test database remained. |

The probe passes the scope explicitly in the host's service object. It
opens distinct workspaces over one consumer commit for the concurrent
case. It does **not** switch a single warm worker between scopes, implement
service authorization, test SQLite transactions or propagate cancellation.
A provider frozen with `Store.resolve` can still write through its host
objects. Normal GET restrictions on workspace files and cache say nothing
about the side effects of those objects.

## Keep three decisions separate

1. **Code.** Run a capture of the author's draft, a scheduled snapshot or a
   published version. Resolve each provider once at its current committed
   revision. Check and execute the same revision.
2. **Visibility.** Within one user's Commons, a session can bind any
   visible service and use its offered reads and writes. Check visibility
   for the immediate caller at each hop. A copied binding alone grants
   no access.
3. **Resources.** The environment selects the host objects for the code
   being run. A **scope** is one instance of that environment. Two tests
   may both say `test` and have different calendars.

The service dependency graph stays the same when changing from live to
test. No environment names, test endpoints, credentials or database
handles go into `service.toml`, `ws-services.toml` or published artifacts.

## Proposed embedder surface

Start with a mapping of names to host-object factories on the existing
`PythonConfig`. Each factory returns the **complete** mapping for that
target, including any existing typed or stubbed `HostObject` entries.
Plain `PythonConfig(host_objects=...)` keeps working unchanged. Reject
configuring both sources. Avoid adding another profile type or requiring
a service-specific `open_reader` callback.

```python
# Proposed SDK syntax. The stores and clients here belong to the host.
from contextlib import closing

from nontainer import PythonConfig
from nontainer.apps import AppsConfig, enable_apps, with_services
from nontainer.commons import Commons

def live(ctx):
    return {"db": databases.for_target(ctx.target), "mail": mailer}

def trial(ctx):
    return {
        "db": trials.database(ctx.scope, ctx.target),
        "mail": trials.outbox(ctx.scope, ctx.target),
    }

python = PythonConfig(
    isolation="process",
    environments={"live": live, "test": trial},
)
view = Commons(store, viewer=session_id, sessions=peers)

with closing(view), store.open(session_id, mounts=view.mounts, python=with_services(python, view)) as ws:
    view.register(ws)
    enable_apps(ws, AppsConfig(test_environment="test"))
```

An embedder using only local app tests can omit Commons altogether.
Keep `Profile` as the container for Python configuration, mounts, commands
and executor settings. The profile carries the factories across a fork.
Existing `HostObject(factory=...)` still builds one object when a workspace
opens. It cannot choose resources for two concurrent requests by itself.

The SDK supplies an immutable context to the selected factory at the
start of an execution, before exposing host objects to that worker.
Use `live` for ordinary execution in an opted-in profile and validate
configured defaults when opening it. A factory can refuse the target.
A missing name, failed factory or missing resource never falls back to
live. Existing configurations with no registry reject explicit environment
selection.

| Context field | Meaning |
| --- | --- |
| `environment` | Host-selected name, such as `live` or `test` |
| `scope` | Opaque host-side handle shared by this run and later calls using the same test state |
| `target` | Stable identity of the session or deployment whose resources this handler uses |
| `caller` | Immediate caller for this hop |
| `revision` | Exact code ref for frozen execution, absent for working files |
| `route` | Authorized method and path for a service call, absent for a local execution |

Use the target's normal database identity. A host can map two sessions
to the same database, as Studio does for some forks. Key a test copy by
**scope and backing resource identity**, including the tenant where
applicable. Two aliases for the same calendar then see the same bookings.
A consumer never receives the calendar's database handle.

| Action | Principal | Target | Scope | Database |
| --- | --- | --- | --- | --- |
| Planner A tests a button | A | planner A | α | α / planner A |
| Button calls calendar | A | calendar | α | α / calendar |
| Planner B calls calendar in a test | B | calendar | β | β / calendar |
| User books through planner A | A | calendar | live | calendar |

For Studio, register the same factories for all sessions. A service
dispatch can start from a fresh process config with those factories
and the provider's root. Carry the scope and caller, never the
consumer's resolved objects, module grants or request credentials.
If providers need different module grants or mounts, the host must
select their profile by target. Keep that lookup outside the service
manifest. Test whether a general profile lookup is needed before
adding another required callback.
Nontainer supplies `services` to eligible consumers and rejects a name
collision. Each provider gets a service client backed by its own
bindings at the resolved revision.

For example, a browser click in A under α dispatches the working planner
handler with A's test objects. Its `services.post` carries α on the host.
Check that the bound calendar is visible to A and that the saved routes
and current offer both include the POST. Call the test factory with α and the
calendar target. Open that exact provider revision with the resulting
objects. A denied call never opens a provider database. A successful
call returns the normal endpoint result. Close the provider runtime and
keep the test data for the next request.

## Scope lifetime and selection

A top-level authoring workspace owns a lazy test scope per configured
name. Reuse it across tool calls until reset or close. A second independent
authoring workspace gets a fresh scope. Pass the active scope to transient
tool forks for the same operation. A new ordinary user fork starts fresh.
A delegated task can inherit a test scope only by host decision, with its
own effective identity. Never infer a database owner from a scratch ID.

The host owns resource creation and cleanup. A minimal scope API should
give factories a place to register cleanup (for example, an `ExitStack`
owned by the scope). Close request runtimes on every exit. Release pooled
test resources after the last active call finishes. Reset creates a new
generation for future calls and drains the old one. A late response
cannot populate the new generation. Keep live application resources
under their existing host lifetime.

### Decision: start empty and copy live data on request

A new test scope starts with empty databases. An ordinary reset returns
to that state. An explicit request to copy live data selects that policy
for the entire new scope, including services reached later. Agents do
not have to enumerate dependencies.

Nontainer carries the scope and its initialization choice through calls.
The embedder owns resource initialization and cleanup. On first use of
each backing database, the embedder creates one isolated database for
that scope, empty or seeded from an authorized live snapshot. Concurrent
first requests and aliases share that same instance. Later requests see
test writes until reset or close. If a requested copy is denied or fails,
report the error. Never substitute an empty database or a live handle.

Studio can use SQLite backup for each copy. A calendar accessed now and
inventory first accessed tomorrow reflect different points in time.
Use fixed fixtures for reproducible studies. Copying data never enables
live side effects. For example, the embedder can supply a test outbox
for calendar invitations. An unconfigured effect should fail explicitly.
Embedders must also review network grants, mounts, tasks and other paths
to real side effects.

## Decision: ordinary calls use live data and tests share a test scope

Use these defaults in Studio when the embedder opts into environments.
Choosing a scope for one invocation never changes the next command's
default. Show the effective environment in tool results, especially
for a live write.

| Entry point | Default |
| --- | --- |
| `ws-curl` (all methods), terminal Python, `run_python`, interactive preview | Live |
| `ws-curl --env test ...` | Shared test scope for setup and checks |
| `test_app(actions)`, `ws-pytest` | Shared test scope, including top-level test code and imported `host` objects |
| `ws-app-cron list`, `ws-app-cron test ID DUE` | Shared test scope with disposable schedule state |
| Service calls, including reads and writes | Inherit the caller's selected environment and scope |
| Real scheduled fires and published app requests | Live in Studio. The host selects deployment resources and principal. No visitor override. |

```sh
# Proposed. Seed through the normal application interface.
ws-curl --env test -X POST --json '{"title":"Morning"}' "$APP_ORIGIN/api/book"
ws-pytest tests/test_booking.py
```

A subsequent `test_app` sees Morning if the endpoint accepted the seed.
Application code uses `from host import db, services` in either environment.
Keep `bind` and `call(..., db=fake)`
for individual mocks within the selected environment. Resolve those names
only after selection. Reject attempts to select a missing or disallowed
environment before executing code. A handler cannot change environment
through parameters, headers, shell variables or a service call.
Reserve `environment=` on host-side dispatch and browser checks for
explicit selection. Surface a live override to the agent only when
the host permits it. Report the selection outside the HTTP response
body and shell stdout so pipelines keep receiving the original data.

Hosts that permit both reset modes could expose these commands.

```sh
ws-env reset test
ws-env reset test --copy-live
```

Both reset the entire test scope. Studio's existing `testdb.reset()`
only resets its local database. During migration keep that distinction
clear and avoid creating a second local test database.

## Implementation plan for app schedule tests

1. Once draft capture and shared test scopes are available, move Studio's
   `ws-app-cron` simulator into Nontainer's apps extension. Keep `list`
   and rename `run ID DUE` to `test ID DUE`. Both commands require a
   configured test environment. Never fall back to live resources.
2. Capture the draft once per invocation, including uncommitted edits.
   Discover schedules through `app/api/_cron.py` and validate routes with
   the existing app schedule registry. For `test`, check that the ID is
   due at the supplied timestamp with offset and dispatch its scheduled
   POST using the same capture and test scope. Use fresh claims each
   invocation so the author can repeat a test. Keep test data across
   invocations. Leave live timers, holds and history untouched.
3. Keep resource factories, discovery and handler grants, and execution
   budgets with the embedder. Studio supplies its query-only discovery
   database and writable test database for the POST. Nontainer should
   have no dependency on Studio's SQLite classes or `testdb` name.
4. Move the portable examples and tests upstream. After the dependency
   bump, retire Studio's duplicate registration and update its guidance,
   starters and integration tests to use `test`. Verify a reminder
   created in a browser test appears in `list`, rejects the wrong time,
   fires at its due time and appears as delivered in the next browser
   test. Verify the live reminder is unchanged.

## Changes to the services proposal

| Keep | Simplify or revisit |
| --- | --- |
| Explicit offers, stable sources, route snapshots, revocation and consumer lookup | One offer and one binding across all environments. No test-specific service registry. |
| Per-call visibility and route checks | Use normal target resources. Omit the per-route authorization callback. |
| Frozen provider code and isolated execution | For same-user sessions use the full committed tree, including helpers and installed libraries. No mandatory single-handler copy. |
| Process budgets, bounded inputs and outputs, redacted errors and admission control | Extend dispatch to existing public app verbs. Keep the timeout and cancellation findings from [S2](https://github.com/ashenfad/nontainer/pull/480). |
| Existing single-object substitutions | Stop teaching agents to assemble `db=testdb`, `services=testservices` and one substitution per integration. |

A minimal write-capable calendar offer and caller could look like this.

```toml
[service]
routes = ["GET /api/events", "POST /api/events"]
```

```python
from host import services

services.post("calendar", "/api/events", {"title": "Lunch"})
```

### Decision: bind all offered routes on a visible service

`ws-service use calendar` records every method and path in the current
offer. Show the bound routes. Reject an invisible service or an empty
offer. The example above binds both GET and POST. There is no
`--writes`, `--read-only` or per-route selection flag in the first version.

Check visibility, the saved binding and the current offer on every call.
Removing a route or hiding a service takes effect on the next call.
New routes require an explicit rebind. Keep the embedder's existing
Commons visibility controls as the access boundary.

### Decision: allow bounded service composition

Dashboard binds Staffing. Staffing binds Calendar. A Dashboard request
can ask Staffing to book a shift without binding Calendar directly.
Staffing resolves Calendar through its own bindings and Commons view.
Keep the originating caller for diagnostics. Propagate the environment
and scope throughout the chain. Each target still gets its own resources.

Reject cycles by stable provider identity on the active path, even
through aliases. Allow sibling calls to the same provider. Share a
deadline and total call budget across a request. Bound depth and fail
promptly if no worker is available. Test four service hops as a starting
limit and tune the limits from the probe.

A timeout can follow a successful booking. Report an unknown outcome
and never retry a mutation automatically. Support passing a stable
operation ID to an endpoint that implements deduplication. A caller
that needs confirmation should record a pending booking and reconcile
by ID. As the missing-calendar check demonstrates, separate databases
have no shared rollback. A workspace rewind cannot undo external writes.
Cancelling a caller also needs to stop its active providers. Budget
host I/O separately.

A full session tree fits the same-user [Commons trust model](../commons.md#choosing-the-audience)
where `ws-git` can already read committed peer files. This is an internal
execution choice. Never serve the tree as static assets. A public app's
audience can differ from the author's. Keep publication authorization,
explicit dependency selection and cross-user isolation separate.

## Draft capture and worker cost

The [draft probe](draft_snapshot_probe.py) uses the existing internal
`schedule_scratch(working=True, readonly=True)` path. With version 1
committed, it edits the handler to version 2, adds a file and removes
another. During the first run the author edits the handler to version 3.
Two GETs in that run see 2. Two GETs in the next run see 3. Both see
the addition and deletion. The author still has pending edits over
version 1 and no extra session remains visible after cleanup.

Local medians in milliseconds on macOS, Python 3.13.5, Sandtrap 0.8.0.
Each row uses a warm forkserver and 15 new runtimes after two warmups.
Both GETs use the same trivial handler. Total includes both requests
and waiting for cleanup. Each column is a separate median.

| Grants | Tree | Open | First GET | Second GET | Total |
| --- | --- | ---: | ---: | ---: | ---: |
| Default | Dirty | 0.8 | 39.7 | 0.6 | 41.9 |
| Dataframes and plotting, preloaded | Clean | 0.7 | 25.4 | 0.6 | 28.1 |
| Dataframes and plotting, preloaded | Dirty | 0.8 | 24.9 | 0.6 | 27.4 |
| Dataframes and plotting, no preload | Dirty | 0.8 | 247.8 | 0.6 | 251.4 |

```sh
probe=docs/roadmap/draft_snapshot_probe.py
uv run --locked --extra dev --extra apps python "$probe" --samples 15
uv run --locked --extra dev --extra apps python "$probe" --samples 15 --heavy --preload
uv run --locked --extra dev --extra apps python "$probe" --samples 15 --heavy
```

The first worker dominates this small in-memory case. Studio already
preloads these grants. Only preload modules suitable for import in
the forkserver. These measurements exclude Chromium startup, a real
database, large deltas and calls to other services. Measure those
before considering a pool across invocations.

## Verification before rollout

Test the complete environment design. Select the environment before
`ws-pytest` composes handlers and pass the same runtime through all
browser requests. Retain explicit substitutions as a comparison.

1. First probe Dashboard → Staffing → Calendar with isolated workers.
   Verify a write reaches the selected test calendar, live data stays
   unchanged and hiding Calendar from Staffing stops the next call.
   Test cycles, budget exhaustion, saturated workers, a timeout after
   a write and cancellation while the deepest worker is blocked. Check
   that all slots and snapshots are released and the next call succeeds.
2. Can a draft, a simultaneous live preview and two test scopes use the
   same code without leaking bindings, losing edits, committing the draft
   or changing the next run's resources? Check both warm and cold workers.
3. Can a test book an event, see it through another alias, reset and start
   fresh while a late request finishes? Check concurrent first access,
   lazy copies of a second provider, denied copies, revoked routes,
   missing stubs, cancellation and a timeout after a write.
4. Can agents do the same job with less teaching? Compare explicit binds
   and environment defaults on Agno and agex. Count live mutations during
   tests, missed setup, extra turns and correct end results. Include a
   single-app control with no services.

Follow the [implementation order](services.md#implementation-order). Verify
the combined branches locally before merging the service PRs.
