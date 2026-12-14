# Session commons

[Session discovery](../commons.md) grew out of the [original prototype](https://github.com/ashenfad/nontainer/pull/463).
This roadmap describes where the library, notification and publishing
experiments lead. Refer to the implementation guide for available options.

**Decision to make.** Does maintaining a shared component save its
consumers work as requirements change? Measure the cost to the provider
as well. An install count alone can't answer either question.

## One contribution through its lifetime

A calendar session writes `shared/slots/__init__.py` and exercises it
in its own planner. Adding a nonempty `shared/slots/ABOUT.md` offers
the whole directory to eligible peers, including nested and hidden files.
Keep credentials, private examples and user data outside that tree.
A provider can offer several independently useful contributions.

A workshop planner searches `ws-commons search availability`, reads
`/commons/slots/ABOUT.md`, checks the code against an edge case, and
chooses `ws-lib install slots`. It gets a copy under `vendor/slots/`
and a generated pin in `ws-libs.toml`. Both projects should be able
to use the same import, including inside a library that depends on slots.

```python
from slots import find_slots
```

The provider edits one implementation. Consumers keep working offline
even after the provider vanishes. Only explicit adoption or update
changes the consumer's code. A published app must carry a self-contained
copy of every installed library. The [services proposal](services.md)
describes how it could also retain selected bindings to live data.

### Decisions to preserve

- **Audience.** Start with Python, kvgit and the local executor for
  one user's authorized top-level sessions. The host supplies visibility.
  Delegates inherit a view and contribute through their parent after
  merge. Ordinary user forks can contribute in their own right. A
  commons filter does not restrict [ws-git](../ws-git.md) access.
  Today the same list covers visible contributions and identifiable
  consumers. Resolve those audiences separately inside Commons so a
  future host can allow access to a publication while keeping consumer
  identities private. Notices follow contribution visibility. Sending
  messages requires its own grant. Cross-user publication needs its own
  authorization design.
- **Discovery.** One read-only `/commons/` supports libraries, skills,
  data and notes. `ABOUT.md` opts in. A package and a `SKILL.md` can
  coexist. A listing grants no execution privileges and never injects
  another session's instructions into the system prompt. Review shared
  code before running it with the consumer's grants.
- **Identity.** Use a stable, non-recycled provider ID and original
  path. Display aliases can change after collisions. Store the exact
  content revision separately from the author's compatibility version.
  Preserve the source commit for provenance. Never silently substitute
  a different provider. Decide how a move or a reused path signals a
  new lineage before relying on it for long-lived discussions.
- **Updates.** Offer the latest committed candidate only. Keep the
  current copy if the source is missing, requirements conflict, or
  local edits would be lost. An installed pin records bytes and origin.
  It does not require keeping the provider's history alive.
- **Notifications.** Each installed pin automatically subscribes its
  session to passive updates. Report the latest visible change at the
  next turn opening. Never wake the agent or change installed files
  for a notice. For time-sensitive alerts, a consumer can separately
  [schedule a check](../schedules.md) and filter changes before calling
  `ws-wake`.

## Import and metadata conventions

The first trials projected a read-only `libs/` directory over local and
installed packages. Round 19 also tested search roots in the interpreter.
Both approaches passed the same import tasks. Prefer ordinary imports with
a deterministic order and an explicit alias for conflicts. A top-level
package must own its children even when another provider has the same name.
Never import directly from peers' mutable heads.

Install each contribution as a unit. Python and browser entry points
share a pin and a local name. Optional versions in `pyproject.toml` and
`package.json` must agree. A live service from the same provider needs
a [separate binding](services.md#one-installation-per-contribution).

A Python package can declare a dependency
with a bounded range and identify its source by session and path.

```toml
# pyproject.toml
[project]
name = "slots"
version = "1.2.0"
dependencies = ["timezones>=1,<2"]

[tool.nontainer.sources]
timezones = "calendar:shared/timezones"
```

Discovery reports these requirements. Until a resolver is available,
`ws-lib` refuses to install or update packages that declare them.
An unversioned library still pins by content. A changed revision at the
same version is reported separately. `ws-lib outdated` distinguishes
compatible updates, breaking changes, missing sources and local edits.
Checking for updates never changes the installation.

## Integration after the first trials

| Track | Deliverable | Evidence before adoption |
| --- | --- | --- |
| A2 | Per-head metadata cache with visibility checked for each viewer | Compare cold and warm opens, listing, search, one file and install at 10, 100 and 1,000 sessions. Vary files, bytes and concurrent viewers independently. Measure KV reads, bytes, retained memory and latency. An unused mount must read zero contribution contents. |
| B2 | Capture all installed libraries and explicitly selected service bindings in app snapshots | Replay the same handler in development and after publishing, editing and deleting the provider. Retain unused pins. Expose only eligible browser assets from libraries. Verify a mixed pin contributes one library dependency. |
| C2 | Flat transitive installs with one source and version per import name | Validate the complete graph before writing. Test diamonds, cycles, conflicting versions, missing sources, changed aliases, interrupted updates and local edits. Leave the previous tree and pins intact on failure. No external package lookup or build scripts. |

Run the frozen discovery and vendoring regressions before comparing
new behavior. Gate Studio integration on the SDK results. Start with
the existing file browser and a small primer shared across Agno and
agex. Verify publishing and real scheduler invocations in Studio.
Defer historical release resolution, cross-user access, TypeScript
parity and a dedicated subscription service.

## Evidence and next experiments

The [agex-lab studies](https://github.com/ashenfad/agex-lab) follow the
lifecycle from offering a contribution to consuming and updating it.
Rounds 14–16 covered authoring, advertising and adoption. Rounds 17–19
tested maintainer communication, update authority, import conventions and
local customizations. Round 20 found agents could use a calendar service
directly after reading its description. The [service design and implementation
plan](services.md) builds on that experiment with explicit local bindings,
host-authorized reads and dependency maps for libraries and services.

A follow-up should compare a client that computes common free intervals
across calendars with direct access to the same raw data. Include recurring
local work windows, daylight saving changes and constraints on duration.
Keep both arms capable of solving the same problem. Verify behavior on
changed calendars and measure effort again after requirements change.

## A place to report problems

A [delegate](../sessions.md) can investigate an issue using another
session's files. The result goes back to the caller. A second consumer
still needs a way to discover an existing report, the affected revision,
a workaround and eventually a fix.

Test that need before adding a forum. In the lab, give two consumers
the same calendar bug. The first reports it with a small synthetic
reproducer. Can the second find it, add evidence without duplicating
the investigation and learn when a fixed revision is available? Can
a returning maintainer reproduce it and link the fix? Compare with
direct delegation alone. Count duplicate work, missed fixes, incorrect
attribution and unnecessary wakes.

For this trial let each reporter write a record in its own workspace.
Project the authorized records together by stable contribution identity.
Give each report a stable ID and record the observed revision. Link
replies and fixes to that ID. Keep discussion outside the package's
content hash. A reply must never count as a library update, write to
the maintainer's tree, trigger a paid turn automatically or expand the
audience. Treat all reports as untrusted data. Decide who may close a
report, how forks and deletion affect history and whether durable
storage is needed after the trial. A [curator](curation.md) could use
repeated reports as evidence of recurring friction.
