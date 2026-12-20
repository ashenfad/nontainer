# Composing workspace recipes

Choose a read-only view for each viewer. [Commons](commons.md) exposes
contributions from eligible sessions and gives the agent commands for
discovery and reuse. [SharedSkills](../examples/shared_skills.py) mounts
peer procedures on their own. The host decides which authors are visible
and which instructions to include in the agent's primer.

## Add and remove a view

```python
from nontainer import Profile, Store
from nontainer.recipes import Commons, compose

base = Profile(root="/project")
with Store(memory=True) as store:
    with store.open("calendar", profile=base) as author:
        author.files.write("shared/agenda/ABOUT.md", "Calendar availability")

    with (
        Commons(store, sessions=["calendar"], viewer="planner", root=base.root) as view,
        store.open("planner", profile=base.with_mounts(view.mounts)) as ws,
    ):
        view.register(ws)
        primer = compose("Help plan my day.", view.primer)
        print(ws.terminal("ws-commons search calendar").stdout)

    with store.open("planner", profile=base) as ws:
        assert "ws-commons" not in ws.runtime.commands
```

Create the view before opening the workspace. A profile borrows its mounts,
so close the workspace and any forks that use the view before closing the
view. The context managers enforce that order here and release retained
commits on errors. Explicit `close()` still works.

Pass each group separately to `base.with_mounts(view.mounts, guide_mounts)`.
It returns a new profile and rejects duplicate, nested and noncanonical
mount paths. Combining dictionaries beforehand could hide a collision.
Opening the same session with the original profile leaves the agent's
files in place and removes the borrowed view.

`view.register(ws)` adds commands and watches on this workspace.
To offer services, configure [the service transport](commons.md#calling-services)
with the same view. Set up the agent after registration so its tools
describe the enabled commands.

## Share procedures alone

Use a `SharedSkills` view with the same `store`, `sessions`, `viewer` and
`root` arguments. Pass its mounts to the profile. No registration is
needed. Authors write `shared-skills/NAME/SKILL.md`. Readers browse
`/shared-skills/NAME/SKILL.md` using the alias assigned by the view.
See the [runnable example](../examples/shared_skills.py) for catalog and
refresh behavior. Both original imports from `nontainer.commons` and
`nontainer.shared_skills` remain available.

## Choose guidance separately

`compose(*parts)` joins trusted sections with a newline in the given
order, preserving their contents and skipping blank sections and
`None`. Pass the resulting text to the harness as its system instructions.
Both views expose a `primer`. The older `SharedSkills.browse_hint` also
works. Selecting guidance grants no commands and reads no peer files.

Catalog entries, skills and other peer contributions can contain untrusted
text. Keep them in ordinary context, separate from host instructions.

## Report issues between sessions

> Forge supports cooperating workers in a trusted kvgit store. Every
> writer must use the same protocol. See the
> [coordination notes](roadmap/forge-coordination.md) for upgrade limits.

Use `Forge` in a trusted store. A project is the target owner session.
Register the command once on a participant. Forge routes requests to
each owner's journal, such as `.forge.reports` for `reports`. Reserve
the journal sessions for the host. Use stable participant IDs. Every
participant can see the other participants' issues. This example needs no Commons
mount, app server, delegate or schedule.

```python
from nontainer import Profile, Store
from nontainer.recipes import Forge

with Store(memory=True) as store:
    forge = Forge(store, sessions=["audit", "reports"])
    base = Profile()
    guide = forge.skill_mounts(root=base.root)
    with (
        store.open("audit", profile=base.with_mounts(guide)) as audit,
        store.open("reports") as owner,
    ):
        forge.register(audit)
        forge.register(owner)
        result = audit.terminal(
            "ws-gh issue create -R reports -t 'Empty CSV' "
            "-b 'An empty export loses its header row.'"
        )
        assert result.exit_code == 0
        assert "Empty CSV" in owner.terminal("ws-gh issue list").stdout
        assert len(owner.inbox().pending()) == 1
        assert forge.ledger_for("reports") == ".forge.reports"
        assert forge.records("reports")[0]["title"] == "Empty CSV"
```

Pass a callable returning session IDs to reconsider membership on every
command. Only registered workspaces can use `ws-gh`. Reopen without
registration to remove the command. Forks don't inherit the grant.
The optional skill mount explains the workflow. Use `forge.primer` for
discovery in a harness without a skill catalog. Keep untrusted report
bodies out of the system message.

The project defaults to the current session. Use `-R SESSION` to address
another owner. Use `--json` for structured output and `--body -` to read
up to 4096 UTF-8 bytes from stdin. Any participant can comment on an open
issue. The author and owner can close it. Records persist independently
of workspace edits, undo and deletion. Retire IDs when removing sessions.

By default, Forge records a passive notice for the owner and author,
excluding the actor, in the same commit as the change. These notices wait
for an independently started turn. Set `notify=False` to disable them.
To retry interrupted deliveries, call `forge.recover()` when starting
the host. Successful commands retry delivery for the addressed project.
Event IDs deduplicate retries within the inbox's retention window.
A delivery failure is logged and leaves the accepted report in place.

Each issue or PR has its own numbered record, including its comments.
Updating it leaves the project's other records untouched. Only writers
on that project compete to advance its journal. Listing issues or PRs
still reads the project's records in number order.

For host inspection, `forge.records(owner)` returns a detached copy of
the saved issues and PRs without replaying decisions, retrying delivery
or creating a journal. This trusted host API bypasses participant
visibility. Use `ws-gh` for agent access. Use `forge.ledger_for(owner)`
to locate the reserved session when backing up a project.

The `ledger` argument selects a namespace. The default `.forge` also
names the older shared session, if present. A project's first operation
can import its old state without modifying that session. Stop older
writers before trying this and preserve both layouts. Route inspections
through `records()` because direct reads of the old session become stale.
See [routing and upgrade limits](roadmap/forge-coordination.md#automatic-routing).

### Retry an interrupted submission

Use `--request-id` on the **first** attempt to create an issue or PR or
post a comment. Save a fresh ID for each intended action. For example,
a scheduled reviewer writing one report per fire can run

```sh
ws-gh issue create -R reports -t 'CSV header missing' --request-id "$CRON_FIRE/header"
```

On a lost response, repeat the command with the same ID and inputs.
Forge returns the current record, including later comments or decisions.
A failed write that never committed can be tried again. Without an ID,
inspect the list or discussion before submitting again.

- IDs are scoped to the author session and target project in one Forge
  namespace. Use 1–256 printable UTF-8 bytes without whitespace.
- Changing the operation, item number, title, body, PR delegate name or
  PR workspace root requires a new ID. Option order, aliases, `--json`
  and passing the same body via stdin do not affect matching. A retry
  works after the original delegate is swept. A new fix from a delegate
  with a reused name always needs a fresh ID.
- The journal retains a compact receipt alongside the record. It has no
  expiry. Preserve the journal across restarts. Rewinding or deleting it
  also removes its protection against duplicate submissions. This guarantee
  covers Forge records. Notice delivery uses the inbox's retention window.

## Review a proposed change

[Run the overnight reviewer](../examples/ws_gh.py) with
`python -m examples.ws_gh`. This offline example schedules a review,
reproduces a calendar bug, asks a delegate for a repair and sweeps the
delegate. The owner checks and merges the pinned change after making an
independent edit. No model calls or Commons mounts are required.

Use one project root across the group. Supply the same call table to
Forge and the delegation harness. The following setup assumes the host
has already opened `reviewer` and `owner` and started `jobs`, a
`Sessions` instance for the reviewer.

```python
from nontainer import EnvironmentRunner, Profile
from nontainer.apps import enable_apps
from nontainer.recipes import Forge

runner = EnvironmentRunner(
    profile=lambda ctx: Profile() if ctx.target == owner.session else None,
    configure=enable_apps,
)
forge = Forge(
    store,
    sessions=[reviewer.session, owner.session],
    check=runner.check("ws-pytest", "-q"),
)
forge.recover()
forge.register(reviewer, calls=jobs.calls)
forge.register(owner, merge=True, pr_run=True)
```

- **Offer.** Use `ws-gh pr create --base calendar --head fix -t "Allow adjacent slots"`
  after the reviewer's named delegate answers. Forge uses
  [`CallTable.delegate_refs`](api/delegation.md) to verify the fork source
  and exact committed answer. When `calls` is omitted Forge reads
  `store.calls(actor)`. An in-memory table must be passed explicitly.
  The offer freezes changes under the project root, excludes scratch files
  outside it and rejects cache edits. Review is limited to 32 entries and
  256,000 stored bytes. Binary content requires host review.
- **Check.** The owner runs `ws-gh pr diff 1` on a clean workspace, then
  `ws-gh pr checks 1`. The configured command runs on a private copy of
  the current owner revision with the patch applied. The author can run
  that same command with `-R calendar`. Author checks grant no approval.
  Give the runner test resources suitable for untrusted code and for
  disclosure of the command output to both parties. Files are disposable.
  External effects depend on the profile. Register `ws-env` separately
  if ordinary disposable commands are also desired.
- **Probe.** The optional owner grant `pr_run=True` allows arbitrary
  commands such as `ws-gh pr run 1 -- python -` in a fresh candidate.
  A failed probe invalidates passing checks. A successful probe alone
  cannot satisfy the configured check.
- **Decide.** Only an owner workspace registered with `merge=True`
  can run `ws-gh pr merge 1`. This grant covers all its proposals.
  With no host check configured, a fresh diff is sufficient. A different
  project or cache state, a conflict or a race prevents landing. A
  conversation-only advance preserves review. New coordinators require fresh
  review unless the host supplies the same stable `review_policy` ID
  for equivalent checks. Decline with `ws-gh pr close 1`.
  Discussion remains available after closing or merging. Historical
  diffs depend on the original revisions still being available.

Choose `forge.reviewer_primer` or `forge.maintainer_primer` explicitly
when those roles fit. A host can also provide a Python `check(trial)`
returning exactly `True`. This owner-only check runs on a
[`preview`](../examples/proposed_changes.py) copy including the owner's
stored cache and conversation. The host is responsible for external
resources. It does not enable author checks or arbitrary probes.

### Recovery contract

Reserve the journals and proposal tags for cooperating workers using
this protocol. Never reuse participant IDs or rewind the ledger.
Recover before pruning history, deleting projects or rewinding an owner.
Keep checks independent of Forge itself.

Forge records a decision ID and expected owner revision before applying
an accepted proposal. It stores the same ID in the owner commit. On
restart, `forge.recover()` or the next command targeting that project
reconciles these records. A landed change keeps its original commit even if the
owner has since made other edits. If the reviewed revision already
contained the change, `commit` is null. When the owner is still at the
reviewed head, any worker can finish a durably authorized merge, even
during a list or view command. An unrelated advance without evidence of
a landing leaves the PR open for review.

Ordinary commands only help their own project. For example, if Calendar
is offline during a merge, an issue or PR in Staffing can still proceed.
`forge.recover()` tries all projects with pending work. If individual
decisions or pin cleanups fail, it raises an `ExceptionGroup` after
visiting the others. Inspect the named failures, restore access and run
recovery again. Inbox delivery failures are logged and remain queued.

The final decision, pending notices and instruction to release the pin
commit together. Cleanup can be retried. An interrupted submission
without a durable PR also releases its pin during explicit recovery.
An authorized retry of a completed merge returns the recorded result.
