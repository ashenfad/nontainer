# Publishing an app that uses Commons

Proposal for the next step after [session services](services.md). The
examples sketch an API. Nontainer 0.29 ships same-user session bindings.
Studio currently selects [browser files](../apps.md) at publish time and
does not grant a deployment the author's live service bindings.

## One decision at deployment

A rental dashboard installs a chart library, binds Staffing as `shifts`,
Inventory as `stock`, and an experimental exporter as `archive`. Deploy
the dashboard with `shifts` and `stock`. The installed chart goes with it.
Leave `archive` behind. Tell the deployer which routes those two aliases
can call, including writes, and which audience can invoke the app.

- Libraries are code. Freeze every installed package, even an unused one.
  Read the exact bytes from this consumer's commit. A newer provider,
  changed display name or missing author has no bearing on the copy.
- Bindings select live services. Require a positive list of local names.
  With no selection the deployed app has no service access. A selected
  binding carries its saved routes at most. Reject unknown names, missing
  routes and unapproved providers at deployment. Never silently broaden
  access, switch sources by name or ship credentials.
- A service may itself call other services. Show declared downstream
  dependencies separately when visible. A selection authorizes direct
  calls to that service. Its own implementation can change and can have
  indirect effects. Even a GET handler may write to the database.

## Proposed embedder API

Keep generic `Store.publish` and existing apps working. Put the helper in
`nontainer.apps`. Have a single publish operation validate and package the
same commit. A separate preview is useful for the confirmation UI. Repeat
the checks under the publish operation and reject a stale preview.

```python
selection = Deployment(services=("shifts", "stock"))
plan = preview_app(ws, selection, browser=libraries)
# Display plan.dependencies and the host's intended audience.
publication = publish_app(
    ws, "daily-ops", selection,
    expected=plan.commit, browser=libraries, deployment=deployment,
    current=False,
)
```

`deployment` is a host-owned context. It supplies a stable identity,
its actual audience and a resolver for the services it can use. A host
that supplies no resolver can still publish a standalone app. For the
first implementation use the existing visibility model within one trust
domain. Select whole bindings. Do not introduce per-user route ACLs or
assume that a visitor to a public URL belongs to the author's Commons.

At serving time open a specific immutable version, give it the host's
deployment context, and use the same resolver for HTTP and scheduled
handlers. Bind the version to the deployment identity in the host registry.
The host controls which deployment serves which version. Do not derive
the caller from the browser, a URL parameter or the original session ID.

## Packaging and recovery

1. Require a clean workspace. Capture one commit and its effective sparse
   view. Read managed pins and bindings from that snapshot. Validate the
   installed tree against each revision and fail on conflicts or missing
   package files. Ignore unselected upstream outages. A malformed local
   manifest blocks packaging until repaired.
2. Keep the existing app exclusions. Include installed Python packages and
   resources in the private execution filesystem. Resolve local author
   imports explicitly too. For v1 package local Python contributions with
   an `__init__.py` from `shared/` and show the list before deployment.
   Keep private files out of that tree. Make only approved browser assets
   public using `browser_paths`, including local exports without an ABOUT.
   Check the URL router separately from the backend file selection. A
   static publication must stay static. Preserve headless API-only apps.
3. Store a schema version, pins, selected aliases, stable sources and saved
   routes in a reserved section of immutable `Version.info`. Keep mutable
   display metadata separate. The registry record is host-facing. Omit
   internal identifiers and manifests from visitor responses. Keep the
   original workspace's lockfiles out of the served tree.
4. Bind the selection to the publishing attempt. Today the reservation
   compares source, root, paths, exclusions and ignore patterns. An adopted
   commit retains its original extra info. Two selections can have the
   same files. Include a canonical dependency digest in reservation **and**
   adoption checks. A retry with a different selection must fail even
   when it asks for fewer routes. Preserve recovery of old versions with
   no dependency metadata, which grant no services.
5. Validate before moving the host's serving pointer. The first version
   of a lineage can be current in the store even with `current=False`.
   Only the host's completed activation exposes it. A failed update leaves
   traffic and scheduled dispatch on the previous version.

## Lifetime and visibility

Resolve a binding from the active version. Recheck visibility and current
offers on every call using the deployment identity. Use the intersection
of bound and currently offered routes. In-flight calls keep their chosen
snapshot. Withdrawal affects the next call. Propagate origin, immediate
caller, environment, deadline and capacity through nested calls. A rehearsal
uses test resources all the way through. A missing test binding fails closed.

Rolling back switches code, pins and bindings together. It never rewinds
live records or external effects. Deleting the author session leaves
the deployment runnable. Deleting a provider makes its service unavailable.
Never recycle a provider ID or silently connect a replacement. Keep a
broken reference visible to an authorized operator when the host retains
its identity. Do not leak identifiers or counts to other audiences.

Extend the dependency query with one row per retained version and local
name for each dependency kind. Mark the current version. A rollback
changes that flag, and removal drops only that version's rows. Deduplicate
by deployment identity for impact counts and show aliases for repair.
Recheck visibility of both endpoints for each query.

## Durable providers and other users

Follow with a separate provider identity owned by the host. Use an opaque
deployment ID and contribution path for the stable service reference.
The human-facing name can change. The host maps the identity to a current
version, durable database, audience and owner. Publishing a session app
does not transfer its live database. Require an explicit host migration
or a new empty database. Retiring the session leaves this provider intact.

A central host can include eligible published offers alongside same-user
listings. Distinguish session and deployment sources in bindings and
dependency queries. Explicitly rebind to migrate. A shared service can
offer reads and writes to its visible audience. Decide who owns that
audience and how to revoke it before exposing a cross-user catalog.
Keep forwarding of requests and automatic publication out of this step.

## Order and acceptance tests

| Step | Exercise |
| --- | --- |
| P1 · package | Compare two aliases and a mixed Python/browser kit. Change a pin, remove the author, request private files by URL, and verify the existing deployed version. Check static and headless variants. |
| P2 · dispatch | Deploy zero, one and both dashboard bindings. Verify missing data, live updates, route withdrawal, nested writes, test isolation, and a scheduled refresh. |
| P3 · recovery and graph | Interrupt a publish after writing the tag. Retry with the same selection and with fewer grants. Roll back, delete a version and compare visible impact rows. |
| P4 · Studio and lab | Preview the selection and actual deployment audience. Replay Dashboard → Staffing → Calendar after a provider update, a consumer deletion and a provider withdrawal. |
| P5 · durable provider | Exercise two users, explicit rebinding, database ownership, revocation and rollback on a central host before enabling broader discovery. |

Before implementing P1, decide whether the host should select local Python
packages explicitly instead of packaging every local package. This is
separate from the rule that all **installed** packages are dependencies.
