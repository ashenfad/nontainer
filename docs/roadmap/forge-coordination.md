# Can independent workers share Forge?

Every host writing a ledger must follow the same protocol. The
[recovery contract](../recipes.md#recovery-contract) allows a worker to
finish a decision authorized by a peer.

**Result.** On disk-backed kvgit, independent workers can converge on
one merge decision without a Forge lock or a lease. This is optimistic
coordination with bounded retries. There is no guarantee of progress
for an individual caller. The workspace and backend retain their own
synchronization. The trusted participant model is unchanged.

## The original single-coordinator race

Worker A paused after recording its intent to merge a calendar fix.
Worker B listed PRs, saw an unchanged owner and cleared the intent.
A then landed the fix. The ledger rejected its update on `__cache__/:intent`. Further
recovery still reported an open PR and the owner had the new files.
Both individual branch writes obeyed the storage contract.

## Coordination protocol

1. A worker records an explicit owner authorization, unique decision ID,
   proposal tag and reviewed head in the ledger. A concurrent decline
   must win before that write. Old intents without authorization cannot
   cause a new landing.
2. Any worker can complete the decision. If the owner is still at the
   reviewed head, try `land(expect_head=...)`. If it moved, find the
   decision ID and proposal on the commit directly following that head.
   An unrelated change leaves the PR open for review. An already satisfied
   target needs no new commit. If the target moved after a no-op and
   before recording it, there is no marker and the PR can require review
   again.
3. Persist the result, cleanup instruction and passive notices together.
   A second worker can safely observe that the pin was already released.
   A concurrent tag deletion exposed a transient read of tag identity with
   missing metadata. Treat that as an invalid proposal and confirm absence
   before considering cleanup complete. A lost delivery acknowledgement
   leaves an event ID for retry within the inbox deduplication window.
4. Only explicit `recover()` scans for unclaimed tags in this ledger's
   namespace. Record withdrawal before deletion. This competes with PR
   publication on the ledger. Recovery can cancel a live submission in
   that window. The author gets a retryable failure. A previous version
   of this spike left a durable reservation behind after a crash before
   adding the tag. The scoped scan avoids that residue.

The significant policy change is that a read such as `pr list` may
finish an authorized write even if the original worker died before
landing. The reader cannot authorize a new merge. Authorization survives
a change to the participant list. If a host needs revocation or strictly
observational reads, restrict helping to explicit recovery and merge
requests and show an in-progress state on ordinary reads. That variant
has not been tested. Keep IDs stable and finish recovery before deleting
or rewinding an owner.

## Review continuity

With `Forge(..., review_policy="calendar-tests-v1")`, matching workers
can perform diff, checks and merge on separate handles. Only give the
same ID to hosts using equivalent code, resources and check policy.
Rotate it when these change. With no ID, Forge uses a random
per-instance value. Permission to merge is still per registration.

Every new diff or check attempt supersedes the previous receipt for that
proposal. A check runs outside the commit retry loop. Its result must
still match its attempt token. A slow passing check cannot reapprove a
newer failure. The ledger retains review state and its history, including
probe invalidations. The guest's scratch files remain disposable.

## Guarded workspace commits

The original spike forced a conflict by writing a fresh value to one
common cache key on every ledger update. This branch drops that key.
Each attempt uses a private workspace and publishes its decision with
`journal.commit(info, expect_head=journal.head)`. A stale attempt
opens the ledger again and recomputes. The kvgit provider uses the same
atomic branch operation as guarded landing. A clean guard only checks
the tip. In particular, preparing a proposal pin creates no reservation.

Simultaneous first opens exposed another race before any Forge writes.
Each opener could try to merge its own root directory over newer work.
The workspace now guards that initial commit on capable providers. A
late opener with no pending user edits can adopt the winner's root.

After a peer completes a merge, the original handle calls
`ws.refresh()` if clean. This updates the existing filesystem and cache
and invalidates a stale executor. Dirty handles keep their pending edits.
Other open handles still need explicit refresh.

## Project isolation

The project is the target owner session, even for a request from a
different author. A command only helps that project's merge or cleanup
and retries that project's passive notices. It does not open another
owner to complete an unrelated decision. The
[isolation tests](../../tests/test_forge_isolation.py) cover interrupted
landings and tag deletes, concurrent decisions, inaccessible owners,
orphan pins, undeliverable notices and restarts.

## Automatic routing

One `Forge(store, sessions=...)` registration handles all visible owners.
An explicit `--repo`, PR creation's `--base`, or the caller's own session
selects the owner. A project can include multiple applications, libraries
and other files. They share one issue and PR numbering sequence.

| Command | Journal |
| --- | --- |
| `ws-gh issue create -R calendar -t Slots` | `.forge.calendar` |
| `ws-gh pr create --base team.staff --head fix -t Shifts` | `.forge.team.staff` |
| `ws-gh pr list` run in `calendar` | `.forge.calendar` |

The [router](../../nontainer/recipes/_forge_ledgers.py) derives the session
ID directly. It preserves the entire owner suffix, including leading
dots. A custom namespace uses `.forge-<hex-encoded namespace>.<owner>`
to avoid ambiguity. The constructor reserves these generated prefixes.
Forge excludes journals from registration and visibility even when
the host enumerates every session. The store still lists them. Hosts
must exclude them from other agent access paths. A dot is a naming
convention and supplies no access control.

A first writer claims a pristine session with a marker containing the
format, namespace and owner. It commits that marker and any imported
state under one head guard. Competitors retry from the winning state.
A name collision with existing work fails closed. An interrupted empty
initialization can be retried. Listing an untouched project on a new
store and calling `forge.records(owner)` allocate no journal. Host
inspection reads stored records without running recovery.

### Numbered records

Format 2 keeps a project counter and one cache entry per issue or PR.
A create advances the counter and writes the record under the same head
guard as any receipt and notices. Opening a PR also indexes its head and
tag. Closing or merging removes both entries in the guarded decision.
This lets duplicate checks and pin recovery look up open PRs directly.
Commenting on a closed PR leaves those indexes alone, even if a newer
PR proposes the same head.

Numbered commands read the requested record. Lists and host inspection
read all records in number order. Each comment rewrites that discussion,
so a single long thread can still accumulate substantial history.

Stop older writers before upgrading. On the first command or recovery
for a format 1 project, Forge replaces its list with numbered records
and builds the indexes in one guarded commit. Request receipts, review
state, pending decisions and notices keep their existing keys. Host
inspection alone can read either version without upgrading it. Existing
history remains in the store.

### Moving from a shared ledger

Freeze old writers. Keep the old shared session and its tags intact.
The first command for an owner copies just its records, review receipts,
decision and notices with their existing IDs. Both older pending-work
layouts are supported. A claimed journal takes precedence from then on.
The old session is a source for projects yet to be imported. Never rewind,
delete or reuse a journal or owner ID. Losing a journal can make an old
snapshot look current again. There is no online cutover, downgrade or
automatic cleanup of the source.

### Restart discovery

Explicit recovery enumerates matching sessions, checks ownership markers
and looks for pending work. It also checks legacy pending entries and
scoped proposal tags. It can finish a durable decision after a visibility
change. Errors are collected per project or pin and reported as an
`ExceptionGroup` after the pass. An inaccessible journal does not block
other projects. A pin with no corresponding journal or legacy evidence
is retained for inspection. Delivery remains best effort with durable
retry. Startup scanning scales with the journal and tag counts. A slow
owner can delay the serial sweep. A store outage can still stop the pass.

See the [routing tests](../../tests/test_forge_ledgers.py) for collision,
restart, import interruption and read-only inspection cases.

## Request deduplication

The client supplies an optional [request ID](../recipes.md#retry-an-interrupted-submission).
The project journal stores one key per author and ID with a digest of
the parsed inputs and the assigned issue or PR number. A single guarded
commit writes this receipt, the project record and any pending notices.
A losing writer reopens the journal. Replays check current membership
and resolve the saved number before reading delegate state. The same
ID cannot authorize a different command.

PR creation also checks the key after preparing the proposal tag.
If a peer won meanwhile, withdraw the losing attempt's private pin using
the ordinary recoverable cleanup path. A mismatched request fails after
cleanup. No losing attempt can free the winner's pin.

The [request tests](../../tests/test_forge_requests.py) interrupt writes
on both sides of the commit, exit a process before notice delivery,
interleave competing proposals and replay after a delegate is gone.
A local four-process probe repeated the same ten creates and ten comments
from each worker. All 80 calls succeeded with ten issues, ten comments
and twenty passive notices. Receipts live as long as the journal, using one
small cache entry per distinct accepted request ID.

### Storage comparison

A local disk-backed kvgit probe created short issues in one project,
with a separate reporter and normal notice delivery. Each cell is the
median size in MiB of the entire closed store across three fresh runs.
The ID runs used a distinct ID per issue and retried the first, middle
and latest submissions at each checkpoint without advancing the journal.

| Issues | List | Numbered | List with IDs | Numbered with IDs |
| ---: | ---: | ---: | ---: | ---: |
| 100 | 1.70 | 1.25 | 2.44 | 1.59 |
| 365 | 14.67 | 5.52 | 17.64 | 6.69 |
| 1,000 | 95.13 | 16.88 | 104.84 | 19.95 |

These sizes include version history and storage overhead. They describe
new projects and do not predict savings on existing revisions.

## Evidence and reproduction

Use Python 3.13 with the locked dev, apps, dud, agno and mcp extras.

```sh
python -m pytest -q tests/test_forge*.py tests/test_ws_gh.py
python -m benchmarks.forge_coordination --workers 4 --count 25
python -m benchmarks.forge_coordination --workers 8 --count 25
python -m benchmarks.forge_coordination --workers 8 --count 25 --projects 8
```

The [race tests](../../tests/test_forge_coordination.py) pause the
original writer on each side of the owner write and run a second Python
process. A separate barrier test uses two threads with independent disk
stores and coordinators. In 300 repetitions both workers returned the
same decision with one owner commit, one pending notice and no pin.
With frequent thread switches, 120 four-writer trials created 2,400 distinct issues.

The [process benchmark](../../benchmarks/forge_coordination.py) uses a
fresh temporary store, a start barrier and 25 submissions per worker.
Before project isolation, one local run produced the following counts.
They measure contention under a burst. They do not predict production
throughput.

| Processes | Issues | Pending notices | Create conflicts | Acknowledgement conflicts |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 25 | 25 | 0 | 0 |
| 4 | 100 | 100 | 118 | 46 |
| 8 | 200 | 200 | 147 | 188 |

Before automatic routing, three runs per configuration with eight
processes each gave the following ranges. Every run created all 200
issues with contiguous numbers per owner, delivered 200 notices and
drained the outboxes after recovery.

| Projects | Ledgers | Create conflicts per run | Acknowledgement conflicts per run |
| ---: | ---: | ---: | ---: |
| 1 | 1 | 99–136 | 197–198 |
| 8 | 1 | 379–457 | 139–180 |
| 8 | 8 | 0 | 0 |

The last row was a control with a manually selected ledger for each
worker. With automatic routing, every worker used the default constructor.
In three more runs per configuration, every run still delivered 200
issues and 200 notices with no failed submissions.

| Projects | Automatic ledgers | Initialization conflicts | Create conflicts | Acknowledgement conflicts |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 5–7 | 118–122 | 198–199 |
| 8 | 8 | 0 | 0 | 0 |

This isolates unrelated writers. A busy single owner still shares one
head and a caller can exhaust the 32-attempt budget. The benchmark counts
conflicts recorded at the Forge commit boundary.

The offline lab replay of Rounds 51–60 passed 41 and skipped two
requiring the archived Round 55C prototype. No live models were used.

## Remaining limits

- **Lifecycle.** Keep the shared source intact after switching. A
  deleted journal can look like an owner that has never had one.
  Reserve names across all host session discovery paths.
- **Recovery cost.** Recovery scans tag names, and finding a landed
  decision can read the owner's history.
- **Provider coverage.** Forge still uses kvgit for proposal retention.
  Cross-process tests exercise disk and PostgreSQL stores, including
  interruption after a commit and before delivery. Custom providers for
  Forge, mixed-version deployments and live host resources remain unverified.
