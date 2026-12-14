# Services in the session commons

**Draft design and implementation plan.** The commands and Python API below
are proposed. Today [Commons](../commons.md) discovers committed files and
installs libraries. An embedder can already [dispatch an app
request](../apps.md) and provide host objects. This proposal connects those
pieces for one user's Python sessions on kvgit and the local executor.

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
browser component. The service has its own declaration and authorization.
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
- Record the currently permitted routes. A removed route stops working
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
| `ws-commons ls/search/info` | Add a service capability, declared routes, bindable subset and validation errors for visible offers. Keep notes, skills and libraries usable when a service declaration is invalid. |
| `ws-service ls` | List **local bindings**, stable sources, effective routes and status. An empty list means no service names can be called. |
| `ws-service use NAME [--as LOCAL]` | Resolve an eligible offer and bind the allowed reads. Report omitted routes. Refuse an empty intersection. |
| `ws-service remove LOCAL` | Remove only the local declaration. Leave provider files and other aliases alone. |
| `ws-service check NAME` | Check the owner's working offer against its app. Show each route, problems and whether it is committed. Never grant access or execute user code during validation. |
| `ws-service consumers NAME` | Show visible committed dependencies on this owner's original contribution, including local aliases and publication versions. |

Use the existing `--json` and `--jsonl` conventions for lists and consumer
queries. Distinguish local names from Commons display names in help and
errors. An unknown local name fails locally and points to `ws-service ls`
and `ws-commons search`. Never probe a guessed peer. Give authors a way to
check their own declaration even though Commons hides their own listings.
Use `ws-curl` against the local app for behavior tests. A valid declaration
cannot promise that any particular consumer has a grant.

Parse a bounded, static TOML document. Accept one or more distinct, exact
`GET /api/NAME` routes matching public app handlers. Reject malformed
entries, private names, missing modules or verbs, wildcards, query strings,
encoded paths and unknown fields. Check every handler without importing it.
A syntax error or missing route invalidates the offer as a unit. Separately
show any host restrictions on a valid offer. No silently ignored routes.

## Invocation and host responsibilities

Keep the generic store independent of application policy. The following
sketch illustrates the intended split. Names are provisional.

```python
policy = ServicePolicy(authorize=authorize, open_reader=open_reader)
view = Commons(store, viewer=session_id, sessions=peers, services=policy)
with (
    closing(view),
    store.open(
        session_id, mounts=view.mounts, python=view.bind_services(python_config)
    ) as ws,
):
    view.register(ws)
    enable_apps(ws)
```

The host opts in. Without a policy, preserve existing commands, grants,
reserved filenames and primer. A policy composes with existing host objects
and refuses a conflicting `services` binding. Use a per-workspace factory
so forks and scheduled scratch workspaces read their own bindings. A frozen
consumer needs the same call support without a live Commons mount or
management commands.

`authorize(caller, source, commit, routes)` returns the subset this
principal may read. `open_reader(caller, source, commit)` is a context
manager for a frozen provider runtime with that caller's allowed data
scope. Nontainer owns binding resolution, manifest validation, request
construction and result handling. The host owns storage credentials and
the mapping from a stable source to its database. A consumer's local
`db=testdb` substitution cannot redirect a provider. Use a separate test
policy with isolated readers for integration tests.

1. Read the caller's working binding or frozen dependency set. A scheduled
   command sees its starting snapshot. A scheduled app route sees its
   deployment version. A delegate never gains the source session's authority
   by copying a file or choosing a fork point.
2. The embedder supplies the effective caller, including the deployment
   and audience for a published app. Intersect the bound routes with the
   current committed offer and current host authorization **on every call**.
   Check eligibility before reading protected metadata. Revocation affects
   the next call, even with a warm worker or retained discovery view.
   Discovery, binding, invocation, consumer visibility and sending notes
   are separate decisions. Default service access is denied.
3. Resolve the latest committed provider head once per call. Validate and
   dispatch the **same commit** in a separate frozen app runtime with
   the provider's live reader. Never call the owner's mutable workspace.
   A concurrent edit affects the next resolution. Reads across providers
   have no shared transaction. Record caller, source, route, resolved
   commit, status and timing in host diagnostics. Omit query values and bodies.
4. The host's `open_reader` supplies a genuinely read-only database facade
   and a minimal execution profile. Refuse service execution if it cannot
   provide one. A GET handler can otherwise write through a host object
   despite a frozen filesystem. Exclude unrelated files, secrets, writers,
   network, terminal, session and scheduling capabilities. A provider
   handling a service request gets no outbound service bindings in v1.
   A dashboard may call two providers directly. Nested forwarding is deferred.
5. Dispatch through the existing app contract with bounded query data,
   JSON response size and a deadline covering admission and execution.
   Never forward caller cookies, headers or credentials. Reject redirects
   and non-JSON responses. Reserve execution capacity or fail promptly
   under saturation. Authoring dispatch can hold a workspace lock.
   Capture caller state before crossing the process boundary. Never
   reacquire that lock from a provider or wait on a mutable peer. Release
   snapshots and workers on error, timeout and cancellation.

A host granting access to a mutable service trusts future handler edits
within that reader's data scope. Restrict the reader itself to data the
caller may receive. A host that needs review of code changes can require
a specific provider revision in its authorization decision. A route
allowlist alone cannot enforce field-level confidentiality.

**Return contract.** Return the decoded JSON value on success, including
an empty list or JSON null. Use `LookupError` for an unbound local name or
an unknown route on an authorized binding, `PermissionError` for unavailable
or denied sources without revealing hidden providers, `TimeoutError` for an
expired budget and `RuntimeError` for provider or encoding failures. Keep
tracebacks and response contents out of consumer errors. The lab returned
error dictionaries. Test the proposed exception translation across the
process boundary before settling it. A successful payload may itself have
an `error` field.

## Consumers and dependency maps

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
| service | `shifts` | `project-37:shared/staffing` | Bound GET routes |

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

Each row is a separately reviewable change. Start S1 and the S2 runtime
probe together. Keep the agent-facing API behind the host opt-in until
S3. Run S4 and S5 in parallel after S3. S6 joins both.

| Step | Scope | Acceptance checks |
| --- | --- | --- |
| S1 | Extend Commons metadata, commands and managed writes. Agree on source, route and binding formats. | Duplicate display names, custom roots, stale captures, changed offers, aliases, failed writes, rewind, read-only forks and malformed manifests. Check every declared route. Preserve an unused mount's zero payload reads. |
| S2 | Exercise the reader factory, process transport and frozen app dispatch with a host-supplied binding. | Distinguish empty, denied, missing, timeout and failure. Try a mutating GET, private route, nested call and concurrent edit. Saturate workers. Verify no wrong database, leaked capability, deadlock or retained snapshot. |
| S3 | Join explicit binding to runtime authorization. Add capability-aware primer and app skill examples. | Require `use` before calling. Test terminal Python, inline Python, preview, `test_app`, scheduled commands and app schedules. Check revoke and restore, checkout, fork, deletion and an offline provider. Verify no changes when disabled. |
| S4 | Add dependency iteration and `ws-service consumers` using Commons visibility. | Match by source across aliases, multiple listings and forks. Count a mixed pin once, even when unused. Keep a same-name service distinct. Verify current visibility, partial results and no message authority. Measure cold and warm scans with 10, 100 and 1,000 sessions. |
| S5 | Freeze all installed libraries and selected service bindings. Resolve live reads from that snapshot. Coordinate with [Commons B2](commons.md#integration-after-the-first-trials). | Verify different deployment audiences, independent versions, rollback, unused pin retention, private file exclusion from browser URLs, omitted bindings and both deletion cases. Replay a page and a scheduled route without a Commons mount. |
| S6 | Integrate publication rows, exercise both Studio harnesses and repeat the lab trials against the SDK. | Compare session and publication graphs. Check Agno and agex with the same guidance. Reopen the stored dashboard, change both databases, revoke each source and verify real browser output. |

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

Review the proposed error surface, route refresh behavior and publication
selection API before implementation. Defer automatic client installation,
package-derived bindings, writes, cross-user publication, automated outreach
and parity with the TypeScript SDK. Browser library delivery can proceed
independently of service dispatch. Existing clients can accept a local
binding name.
