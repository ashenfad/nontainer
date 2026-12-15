# Services in the session commons

**Same-user implementation plan.** This plan covers Python sessions
using kvgit and the local executor. [Commons](../commons.md) explains how
to offer a service and bind another session's app. [Execution
environments](environments.md) describes how a shared test scope follows
a request across service calls.

A shift scheduler and an inventory tracker each own a database. A third
session builds a dashboard showing which pickups lack staff or stock.
Tomorrow a worker calls in sick. Refreshing the dashboard should show the
problem without another agent turn, a copied database or a network listener.

## One service from both sides

The scheduler keeps its implementation in `app/`. Its owner offers two
reads in one contribution. A headless app works too.

```text
app/api/records.py
app/api/coverage.py
shared/staffing/ABOUT.md
shared/staffing/service.toml
```

```toml
# shared/staffing/service.toml
[service]
routes = ["GET /api/records", "GET /api/coverage"]
```

`ABOUT.md` explains whose shifts these are, the day and time conventions,
the returned fields and an example. The whole contribution directory is
visible to eligible peers. Keep the database, credentials and real records
outside it. One listing can offer a service, a Python client and a
browser component. The service has its own declaration and binding.
The dashboard can use the grid with data it already has, bind the service
without installing any code, or do both.

### One installation per contribution

In the [browser library implementation](https://github.com/ashenfad/nontainer/pull/478),
`shared/staffing/__init__.py` supplies a Python client and
`shared/staffing/dist/index.js` supplies a browser module. Either entry
can stand alone. A peer runs `ws-lib install staffing` once. The installed
tree in `vendor/staffing/` has one local name, source, content revision,
optional version and update notice. An alias applies to both imports.
Python needs a valid identifier. Browser-only names may contain hyphens.
Optional versions in `pyproject.toml` and `package.json` must agree.

The owner imports its own code from `shared/`. The peer imports its
pinned copy. With browser libraries enabled, both pages load
`_libs/imports.js` before modules and import from `"staffing"`.
Building TSX changes the browser artifact inside that contribution.
Updating or removing a pin acts on the entire installation. Use separate
listings if clients and components need independent release schedules.
A copied `service.toml` never creates a binding or grants access.

### Binding the service

The owner runs `ws-service check staffing` and commits the offer. The
dashboard author discovers the contributions, chooses local names and
checks the resulting bindings.

```sh
ws-commons search shifts
ws-commons info staffing
ws-service use staffing --as shifts
ws-service use inventory
ws-service ls --json
```

A saved Python program and an app handler use the same names. A handler
can combine the results with ordinary Python.

```python
from host import services


def get(req):
    params = {"day": req.require("day")}
    try:
        shifts = services.get("shifts", "/api/records", params)
        pickups = services.get("inventory", "/api/records", params)
    except (LookupError, PermissionError, TimeoutError, RuntimeError):
        return {"error": "unavailable"}
    return {"shifts": shifts, "pickups": pickups}
```

Every call requires an explicit binding, including exploratory calls.
Use the same interface in terminal Python, `run_python`, app handlers and
scheduled work. A page calls its own backend. Add no model-facing tool,
arbitrary URL fetcher or cross-session database handle.

Teach the consumer to check `ws-service ls`, search Commons, read the
description and bind only what the task needs. If a source is missing,
explain which read is needed and ask the user to have the owner share it.
Do not guess names or use an empty local database. For a provider, keep
the decision to suggest sharing in the host's guidance. A useful example
is “Would you like other sessions to read shifts for coverage reports?”
Creating an app never creates an offer implicitly.

## What gets recorded

`ws-service use` writes a managed workspace file, beside `ws-libs.toml`.
This is the proposed wire format for the example.

```toml
# ws-services.toml
format = 1

[services.shifts]
source = "project-37:shared/staffing"
routes = ["GET /api/coverage", "GET /api/records"]

[services.inventory]
source = "project-54:shared/inventory"
routes = ["GET /api/records"]
```

- The source is the same durable session ID and original path used by
  library pins. Resolve the displayed Commons name **once**, using the
  caller's captured listing. Recheck that source and its declaration at
  bind time. If the offer changed, ask the caller to refresh discovery.
  A suffix assigned on the next capture cannot redirect a saved call.
- The local name defaults to the displayed listing name. Apply Commons
  name rules, quote TOML keys as needed, and reject duplicates. Repeating
  an identical bind succeeds without a write. Refuse silent replacement.
  `ws-service remove shifts` works offline. Rebind explicitly to adopt
  new routes or change providers.
- Record the currently offered routes. A removed route stops working
  immediately for new calls. A new route needs a new binding. Provider
  code and data remain live. A route can change behavior without changing
  its name. Prefer adding a new route for incompatible changes.
- The host must supply stable, non-recycled provider identities. Within
  a provider, the path denotes one continuing service, including after a
  revert. Give an unrelated replacement a new path. Deleting a session
  breaks its live bindings. A library copy survives. No implicit retention,
  fallback to a fork or automatic switch to a publication.
- Use the managed filesystem protections and atomic change rules from
  `ws-lib`. Preserve custom roots, read-only views, conflict detection,
  forks, merge and rewind. Revalidate manifests from history as untrusted
  input. Even a perfectly formed binding confers no authority. When
  enabling services in an existing workspace, report any conflicting
  unmanaged file and leave its contents intact.

## Discovery and diagnostics

| Surface | Meaning |
| --- | --- |
| `ws-commons ls/search/info` | Add a service capability, declared routes and validation errors for visible offers. Keep notes, skills and libraries usable when a service declaration is invalid. |
| `ws-service ls` | List **local bindings**, stable sources, effective routes and status. An empty list means no service names can be called. |
| `ws-service use NAME [--as LOCAL]` | Resolve an eligible offer and bind all its offered methods and paths, including writes. Report the saved routes. |
| `ws-service remove LOCAL` | Remove only the local declaration. Leave provider files and other aliases alone. |
| `ws-service check NAME` | Check the owner's working offer against its app. Show each route, problems and whether it is committed. Never grant access or execute user code during validation. |
| `ws-service consumers NAME` | Show visible committed dependencies on this owner's original contribution, including local aliases. Add publication versions in a later phase. |

Use the existing `--json` and `--jsonl` conventions for lists and consumer
queries. Distinguish local names from Commons display names in help and
errors. An unknown local name fails locally and points to `ws-service ls`
and `ws-commons search`. Never probe a guessed peer. Give authors a way to
check their own declaration even though Commons hides their own listings.
Use `ws-curl --env test` against the local app for behavior tests.

Parse a bounded, static TOML document. Accept one or more distinct, exact
`METHOD /api/NAME` routes matching public app handlers. Allow GET, POST,
PUT, PATCH and DELETE. Reject malformed
entries, private names, missing modules or verbs, wildcards, query strings,
encoded paths and unknown fields. Check every handler without importing it.
A syntax error or missing route invalidates the offer as a unit.

## Invocation and host responsibilities

Within one user's Commons, a visible service offers all its declared routes.
For example, Calendar may declare both GET and POST on `/api/events`.
After `ws-service use calendar`, an agent can book an event directly.

```python
from host import services

services.post("calendar", "/api/events", {"title": "Lunch"})
```

1. Read the caller's bindings at execution. Look up the exact alias, method
   and path. Check the stable source against the immediate caller's current
   Commons audience. Select one committed provider revision, validate its
   current offer and execute that same revision. A stale listing, a copied
   binding or a renamed alias cannot bypass these checks.
2. Open the provider's frozen tree in its own process with its helpers and
   installed libraries. Supply the target's resources through the selected
   environment. Keep the caller's database handles, grants, credentials and
   private request metadata out of the provider. Serve only declared public
   API routes. A frozen tree still permits effects through host objects.
3. Propagate the environment and scope to each hop. Dashboard can ask
   Staffing to book a Calendar event. Only Staffing needs a Calendar
   binding. Resolve Staffing's outgoing bindings from its committed tree.
   Track the active session identities to reject a cycle through any alias.
   Independent sibling calls can reuse a provider.
4. Bound the full chain by time, call count and depth. Reject excess work
   promptly when worker slots are occupied. Propagate cancellation to all
   descendants, bound host I/O independently and release workers, slots and
   snapshots on every exit. Exercise saturation with real processes before
   tuning defaults.
5. Bound JSON input and output. Preserve JSON null, empty collections and
   ordinary data fields named `error`. Distinguish missing bindings,
   unavailable routes, timeouts and failed requests. Return redacted
   errors, keeping private tracebacks and payloads out of consumer output.
   Never turn a failed lookup into an empty calendar. A timeout after a
   write can mean the booking succeeded. Do not replay automatically.
   Use endpoint-specific operation IDs when reconciliation is needed.

### Environments

An ordinary Python call, preview or `ws-curl` request uses live resources.
`test_app`, `ws-pytest`, `ws-curl --env test` and app schedule simulations
share the author's test scope. Snapshot draft code once per invocation.
A reset replaces the whole scope. Start empty or request lazy copies of
live databases where allowed. See [the lifecycle and decisions](environments.md).
Neither the provider nor its client library needs separate test routes.

## Consumers and dependency maps

Start with direct session consumers. Publication rows and the combined
SDK graph below describe later work.

A provider can ask who may be affected before changing a route.

```sh
ws-service consumers staffing --jsonl
```

```jsonl
{"kind":"session","id":"daily-ops","local":"shifts","source":"project-37:shared/staffing","routes":["GET /api/records"]}
{"kind":"publication","id":"warehouse","version":"v3","current":true,"local":"staff","source":"project-37:shared/staffing","routes":["GET /api/coverage"]}
```

Match exactly the caller's provider ID and original path, even after the
offer has been withdrawn. The argument is the owner's directory name.
Report one row per binding. Do not infer identity from a consumer's own
listings. Show declared dependencies even if access has since been revoked,
subject to current visibility. A binding says nothing about actual calls.

Follow [library consumer lookup](../commons.md#passive-updates-and-maintainer-notes).
Read only eligible committed manifests on demand. Recheck the audience
before each lookup, including against a warm cache. Exclude delegates,
scratch branches and hidden identities. Never reveal hidden counts. A
delegate cannot query its parent's consumers. An ordinary user fork is
a new consumer once eligible. Skip malformed entries with an incomplete
result indicator for visible inputs. An empty result cannot establish
that deletion is safe. Messaging requires its own grant.

Provide one SDK iterator over visible **direct** dependencies for hosts.
For example, `dependencies(viewer, consumer=...)` selects outgoing edges,
`dependencies(viewer, source=...)` selects incoming edges and omitting
both filters gives the visible collection.
Use the same rows for a session inspector, a collection-wide graph and
reverse lookups. Key consumers by kind and ID plus immutable version for
publications. Key providers by source. Keep consumer kind separate from
dependency kind. Within one consumer, the key is **dependency kind and
local name**. A dashboard that installs the mixed contribution above
and binds its live service has two dependencies on that provider.

| Dependency | Local name | Source | Details |
| --- | --- | --- | --- |
| library | `staffing` | `project-37:shared/staffing` | One pinned revision and optional version, with Python and browser entry points |
| service | `shifts` | `project-37:shared/staffing` | Bound methods and paths |

The service could also be called `staffing`. It would still be a separate
edge. Removing the library leaves the binding intact. Removing the
binding leaves both imports available. Count every installed pin, even
when unused. An author's own files in `shared/` create no self-dependency.

Read existing `ws-libs.toml` pins unchanged. Capabilities are optional
descriptions of the pinned bytes. Never split an edge by runtime or
infer a historical package's contents from today's provider. Combine
pins with `ws-services.toml` bindings and retained publication records.
Filter `ws-service consumers` to service edges and `ws-lib consumers` to
library edges. Never execute code, scan traces or infer imports. Only expose an edge when the viewer may see both ends.
No reverse registry, background indexing or graph-wide scan on an
ordinary workspace open.

## Publication and lifetime

See the [deployment proposal](service-publication.md) for the embedder API, recovery rules and staged verification plan.

A session can offer a service without publishing its app. The first
publication milestone supports **published consumers of session services**.
Keep the default `Store.publish` selection unchanged. An opt-in helper
captures **every installed library** and **only explicitly selected
service bindings** from one clean consumer commit. Validate the pins,
installed bytes and selected names before publishing. No import scan or
second app dependency manifest is needed.

- Freeze installed libraries even if the app never imports them. Keep
  Python files and package resources available to the backend. For the
  browser, serve only eligible public assets under `dist/` from installed
  and locally authored browser libraries. A local export can ship without
  an `ABOUT.md`. Never expose the entire mixed tree, Python source, pins
  or service declarations through browser URLs.
- Store a versioned description of the pins and selected service bindings
  in immutable `Version.info` under host control. Keep private identifiers
  out of visitor responses. Never publish a workspace lockfile as a public
  asset. No credentials or copies of provider data travel with a binding.
  The `browser_paths` helper in [#478](https://github.com/ashenfad/nontainer/pull/478) handles browser asset selection.
  Backend packaging and dependency records are part of this milestone.
- Recheck access for the deployment's own identity and audience. By default
  a public link gets no access to its author's personal services. Refuse
  selections the host cannot authorize. Recheck on invocation too.
- Resolve bindings from the selected version even after the author edits
  bindings or deletes the consumer session. Rollback restores that version's
  declarations. Include each eligible retained publication version once in
  dependency queries, marking the current version. Removing a version drops
  its edges. Expose all installed library edges through the same iterator.
- Deleting the **provider** leaves a visible broken dependency where
  authorized. Surface affected consumers to a human before deletion where
  possible. A durable published provider with its own database identity
  and a cross-user audience needs a separate design. Never silently
  retarget the session binding.

## Implementation order

Start S1, S2 and E1 in parallel. Join them on a local integration branch
before landing changes. Use editable SDK installs in Studio and the lab.

| Step | Scope | Evidence needed |
| --- | --- | --- |
| S1 | Revise [Commons bindings](https://github.com/ashenfad/nontainer/pull/481) and session consumer discovery. | Validate public reads and writes, stable sources, aliases, explicit rebind, withdrawal, forks and current visibility. |
| S2 | Extend [process dispatch](https://github.com/ashenfad/nontainer/pull/480) to Dashboard → Staffing → Calendar. | Check writes, sibling calls, cycles, exhausted capacity, deadlines and cancellation with cleanup. |
| E1 | Add host factories, scoped resources, draft capture, reset and tool selection. | Concurrent live and test requests, pending edits, one database per resource, lazy copies, reset while busy and no live fallback. |
| S3 | Join S1, S2 and E1. Use the same bindings in ordinary Python and app handlers. | Exercise current offers, nested test writes and missing dependencies. Keep publication separate. |
| E2 | Move Studio's schedule simulation into the SDK. Use `ws-app-cron list` and `ws-app-cron test ID DUE`. | Check the same draft and test scope during discovery and POST. Verify live schedules stay unchanged. |
| S4 | Wire Studio's SQLite factories, guidance and starters. | Verify Agno and agex, real browser and handler requests, ordinary live reads, shared test resources and isolated publications. |
| S5 | Replay the lab workplace with explicit SDK bindings. | Change live records, verify updates, check isolation and revoke access. Compare with earlier host-mapped trials. |

Follow with the combined dependency graph, explicit deployment selection
and cross-user publication as separate design and measurement work.

## Evidence and remaining questions

The [calendar trial](https://github.com/ashenfad/agex-lab/blob/main/reports/calendar-service.md)
showed that a direct GET was enough for simple reads. Two subsequent
[agex-lab pilots](https://github.com/ashenfad/agex-lab/pull/7) used a shift scheduler, inventory tracker and daily dashboard.
With documented routes and access, all 12 saved consumer apps in Round 21
passed replay. No agent installed a client in the eight trials offering one.
In Round 22 one author offered to share and the simulated user accepted.
All 11 remaining authors made working services after a plain-language
request. All six blocked dashboards recovered in one more turn. Before
that request they made 202 denied calls between them. Eight providers
tried their own newly declared service and got a denial because the lab
only connected other sessions. This motivates an authoritative list of
bindings and a separate check for authors.

In the Round 23 follow-up, eight consumers installed and loaded the
shared grid. All four dashboards adopted its accessibility repair through
`ws-lib update` without editing their apps. This tests a browser library's
lifecycle. SDK tests cover a contribution with both entry points.

These pilots used a host-supplied route mapping. **They did not test
explicit binding.** Repeat with the same fixtures and budgets. Verify
agents bind both providers, keep working after display names change, and
stop guessing when there is no eligible route. Count extra turns and
false claims of empty data. Test the private journal and standalone game
again. Compare user-initiated sharing with a short offer and an access
request from a blocked consumer, independently of the runtime contract.

Defer automatic client installation, package-derived bindings, cross-user
publication, automated outreach and TypeScript SDK parity. Existing clients
can accept a local binding name.
