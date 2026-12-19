# Can independent workers share Forge?

Local experiment based on `a4fc0b3`. Keep this branch on disposable
stores. Every host writing a ledger must follow the same protocol.
The [single-coordinator recipe](../recipes.md#recovery-contract) on
main still requires one host per ledger.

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

## Evidence and reproduction

Use Python 3.13 with the locked dev, apps, dud, agno and mcp extras.

```sh
python -m pytest -q tests/test_forge*.py tests/test_ws_gh.py
python -m benchmarks.forge_coordination --workers 4 --count 25
python -m benchmarks.forge_coordination --workers 8 --count 25
```

The [race tests](../../tests/test_forge_coordination.py) pause the
original writer on each side of the owner write and run a second Python
process. A separate barrier test uses two threads with independent disk
stores and coordinators. In 300 repetitions both workers returned the
same decision with one owner commit, one pending notice and no pin.
Thirty four-writer thread trials created 600 distinct issues.

The [process benchmark](../../benchmarks/forge_coordination.py) uses a
fresh temporary store, a start barrier and 25 submissions per worker.
One local run produced the following counts. They measure contention
under a burst. They do not predict production throughput.

| Processes | Issues | Pending notices | Create conflicts | Acknowledgement conflicts |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 25 | 25 | 0 | 0 |
| 4 | 100 | 100 | 64 | 35 |
| 8 | 200 | 200 | 96 | 197 |

All numbers were contiguous. No submission failed and the outbox drained
after recovery. The focused SDK run passed 316 tests. The offline lab
replay of Rounds 51–60 passed 41 and skipped two requiring the archived
Round 55C prototype. No live models were used.

## What to change before shipping

- **Ledger writes.** The public workspace API has guarded landing but
  ordinary commits may merge disjoint edits. This spike writes a fresh
  value to one common cache key on every ledger update to force conflicts.
  That depends on kvgit's merge rules and makes unrelated projects and
  acknowledgements compete. Prefer a provider capability for guarded
  commits using the existing kvgit `on_moved="raise"` behavior. Consider
  project-level records and a separate delivery queue if contention matters.
- **Open workspaces.** After a helper landed, the original caller could
  see success and still read old files. The spike refreshes a clean
  merging handle under its existing workspace lock, then invalidates the
  executor. Provider refresh discards staged work, so it must never run
  on a dirty handle. A public refresh-if-clean operation could centralize
  that rule and cover other hosts. Other open handles do not automatically
  observe external edits.
- **Failure isolation.** There is still one outstanding decision per
  ledger. An inaccessible owner can delay other projects. Recovery scans
  tag names, and finding a landed decision can read the owner's history.
  Duplicate create or comment requests after an ambiguous transport
  failure still require inspection. A stable client request ID could
  address that independently.
- **Provider coverage.** No storage or workspace APIs changed. The
  spike relies on built-in kvgit conflict types and refresh semantics.
  Custom providers, PostgreSQL, mixed-version deployments, full process
  kills and live host resources remain unverified. Fault tests interrupt
  individual writes and reopen the disk store.
