# Can independent workers share Forge?

Local experiment based on `a4fc0b3`. Keep this branch on disposable
stores. Every host writing a ledger must follow the same protocol.
The [recovery contract](../recipes.md#recovery-contract) here differs
from the single coordinator on main.

**Result.** On disk-backed kvgit, independent workers can converge on
one merge decision without a Forge lock or a lease. This is optimistic
coordination with bounded retries. There is no guarantee of progress
for an individual caller. The workspace and backend retain their own
synchronization. The trusted participant model is unchanged.

## The failure on main

A paused after committing the intent to merge a calendar fix. B listed
PRs, saw an unchanged owner and cleared the intent. A then landed the
fix. The ledger rejected A's update on `__cache__/:intent`. Further
recovery still reported an open PR and the owner had the new files.
Both individual branch writes obeyed the storage contract.

## Protocol under test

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
Rotate it when these change. With no ID, the experiment uses a random
per-instance value. Permission to merge is still per registration.

Every new diff or check attempt supersedes the previous receipt for that
proposal. A check runs outside the commit retry loop. Its result must
still match its attempt token. A slow passing check cannot reapprove a
newer failure. The ledger retains review state and its history, including
probe invalidations. The guest's scratch files remain disposable.

## Guarded workspace follow-up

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

The issue and PR lists retain their existing keys so the lab can still
inspect and restore a handoff. Each owner now has a separate pending
decision (`:intent:<owner>`) and outbox (`:notices:<owner>`). The first
operation on an older ledger moves the previous pending entries in one
guarded commit, preserving approval state and event IDs. Stop all old
writers before testing. Never run an older coordinator on the new layout.

Explicit recovery discovers pending work from ledger keys and scoped
tags, including work for an owner outside the current participant list.
It tries each owner independently. An `ExceptionGroup` identifies failed
projects or pins after the pass. Delivery remains best effort with
durable retry. Ledger access and enumerating tags are shared dependencies.
A store outage can still stop the pass, and a slow owner can delay the
serial sweep. Ordinary commands can continue in other workers.

## Evidence and reproduction

Use Python 3.13 with the locked dev, apps, dud, agno and mcp extras.

```sh
python -m pytest -q tests/test_forge*.py tests/test_ws_gh.py
python -m benchmarks.forge_coordination --workers 4 --count 25
python -m benchmarks.forge_coordination --workers 8 --count 25
python -m benchmarks.forge_coordination --workers 8 --count 25 --projects 8
python -m benchmarks.forge_coordination --workers 8 --count 25 --projects 8 --separate-ledgers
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

After project isolation, three runs per configuration with eight
processes each gave the following ranges. Every run created all 200
issues with contiguous numbers per owner, delivered 200 notices and
drained the outboxes after recovery.

| Projects | Ledgers | Create conflicts per run | Acknowledgement conflicts per run |
| ---: | ---: | ---: | ---: |
| 1 | 1 | 99–136 | 197–198 |
| 8 | 1 | 379–457 | 139–180 |
| 8 | 8 | 0 | 0 |

Separate ledgers are a control using existing `Forge(ledger=...)`
instances with one fixed destination per worker. A single registration
still points at one ledger. Separate projects on that ledger have
independent recovery but can still exhaust the 32-attempt write budget.

The focused Forge run passed 127 tests. The offline lab
replay of Rounds 51–60 passed 41 and skipped two requiring the archived
Round 55C prototype. No live models were used.

## What to change before shipping

- **Contention.** Consider routing each owner to its own ledger if
  concurrent writes are common. That needs a plan for existing data,
  ledger discovery and recovery across projects.
- **Recovery cost.** Recovery scans tag names, and finding a landed
  decision can read the owner's history.
  Duplicate create or comment requests after an ambiguous transport
  failure still require inspection. A stable client request ID could
  address that independently.
- **Provider coverage.** Forge still uses kvgit for proposal retention.
  Custom providers for Forge, PostgreSQL, mixed-version deployments, full process
  kills and live host resources remain unverified. Fault tests interrupt
  individual writes and reopen the disk store.
