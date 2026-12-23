# One core for nontainer and agex-ts

**Plan. Nothing here is built.** nontainer moved ahead of
[agex-ts](https://github.com/ashenfad/agex-ts) to prototype how sessions
work together. This plan shrinks the gap from both sides: `@agex-ts/world`
gains a small part of that work, and nontainer consolidates the rest.

The use case behind it is a newsroom. Reporter sessions collect sources
each day, and an editor session assigns stories and lays out a paper. It
runs on agex-studio, which has the browser the reporters need. The
sessions must find each other, read each other's committed files and
leave notes. They don't need to install each other's code.

## The rule

Every part of nontainer is one of three things:

| Kind | Promise |
| --- | --- |
| **Shared core** | Same behavior in both stacks, pinned by a shared corpus |
| **Python-only** | Supported here, with the reason agex-ts leaves it out |
| **Recipe** | A prototype under `nontainer.recipes`, with no parity promise |

Nothing new that an agent sees joins the core until both stacks have it.
Parity means semantics. Names follow each language, and bytes can differ
where the corpus doesn't pin them.

A recipe graduates when all three hold:

1. A real use needs it. A lab result alone is not enough.
2. A host can't easily build it from the core.
3. Shared corpus cases can pin its behavior.

## Where the commands stand

| Kind | Commands |
| --- | --- |
| Shared core | `ws-git`, `ws-sessions`, `ws-ps`, `ws-at`, `ws-cron`, `ws-wake` |
| Python-only | `ws-curl`, `ws-pytest`, `ws-vitest`, `ws-env`, `ws-app-cron` |
| Recipe | `ws-commons`, `ws-lib`, `ws-service`, `ws-watch`, `ws-gh` |

The Python-only commands serve app handlers and their tests. agex-ts
apps have [no handlers](#decided-app-handlers-stay-python-only), so it
has nothing for them to act on.

A command both stacks have can still differ. `ws-git ls` and
`ws-sessions directory` and `send` exist only in nontainer today.

## Decided: the store is the boundary

Every session in a store can read every other through `ws-git` and
`ws-sessions ask --fork-from`. A peer list says who can be found and
messaged. It is not an access rule, and no API should suggest that it is.
Sessions that must not read each other belong in separate stores.

## Decided: app handlers stay Python-only

nontainer apps answer requests with Python handlers in `app/api/`.
agex-ts apps are static pages, and agex-studio's app bridge covers the
jobs a handler would do:

| Job | In agex-studio |
| --- | --- |
| Saved, shared data | `agex.db`, SQLite synced between a person's devices and their Hub |
| Compute | Web workers, `agex.task` and `agex.model` |
| Testing on safe data | `test_app`, on a copy of the database |

Handlers would also take something away. These apps read and write their
data with the Hub offline, and publish as static files. A route would
need the Hub running and reachable.

**Share the split instead.** Both stacks should teach agents to keep an
app's logic and SQL in plain modules, with the database passed in:

```text
app/index.html
app/index.js          the page, which passes in agex.db
app/lib/stories.js    logic and SQL
```

Agent code imports the same module from `run_ts` and passes in its own
`db`. In nontainer the same split leaves thin handlers over a module.
This needs guidance in each app skill and no new API, so it can land
apart from the build order below.

Two needs remain:

- **Secret keys.** A Hub refuses an app request that names a secret. It
  could make those requests itself, within the origins `app/agex.json`
  declares. That is agex-studio work.
- **Rules a visitor can't bypass,** such as other people posting to an
  app. That needs an always-on server with accounts. Use nontainer or an
  outside service.

**What this means for the prototypes.** Services become a recipe, since
they connect one app's handlers to another's. Browser libraries become a
recipe too. They could suit agex-ts later, if several apps start to share
components.

## Peers

nontainer asks the host who is visible in five places:
`session_directory`, `send_to`, and a `sessions` argument on each of
Commons, SharedSkills and Forge. agex-studio has a sixth answer,
`ws-studio others`. One callback replaces them.

```python
def peers():
    return [
        Peer("local", title="Local desk", description="Albany news and events"),
        Peer("tech", title="Tech desk", description="Running models locally"),
    ]

tools = Toolset(ws, peers=peers, send=True)
view = Commons(store, peers=peers, viewer="editor")
```

- `peers` is read on each use, so a new session appears without
  reopening the others. It enables `ws-sessions directory`.
- `send=True` enables `ws-sessions send` to those peers. It is off by
  default, so being listed doesn't make a session messageable.
- A host that needs a narrower list for one purpose passes a different
  callback.
- Scheduled commands keep today's limits: they can get the directory
  but not `send`.

`Peer` is today's `SessionPeer` under a shorter name. In agex-ts the same
options sit on `ToolOptions`, with peers as plain objects.

### Messages

`send` leaves a passive note. It waits for the recipient's next turn and
never starts one. agex-ts needs the inbox's `passive` flag first.

Both stacks add `--id ID`, so a retried schedule doesn't send twice. The
inbox already drops a repeated note ID. The command must scope the ID to
its sender, so two sessions can't collide.

Starting another session's turn stays the host's decision. If the
newsroom needs a desk to wake the editor, design that as a separate grant.

## Build order

### 1. Stop the drift

agex-ts copies nontainer's corpora with a script run by hand, and
neither repository's CI notices when the copy is stale. As of 0.34.0,
agex-ts is missing:

- `ws-git ls` and its `ls-tree` alias, with changes to four `ws-git`
  corpus files
- newer cases in `schedules/commands.json`
- the harness scenario
  `fire-notes-open-the-next-turn-with-their-source`

Sync them, port what fails, and add a CI check in agex-ts that reports
how far its copy is behind nontainer. It should warn rather than block,
so a nontainer change can't break unrelated agex-ts work.

*Done when* the copies match and a stale one is visible in CI.

### 2. Consolidate peers here

Add `peers` and `send`, and remove `session_directory`, `send_to` and
the three `sessions` arguments. Add corpus cases for `directory` and
`send`, which have none: listing, hidden peers, an unknown recipient,
the size limit, a repeated ID, and a passive note that doesn't wake.

*Done when* nontainer-studio builds its peer list once and the cases pass.

### 3. Port to agex-ts

Add passive notes, `peers`, `directory` and `send` against those cases.
agex-studio then replaces `ws-studio others` with `peers`.

*Done when* both stacks pass the same cases and a scripted newsroom runs
on agex-studio with no command of its own for finding sessions.

### 4. Merge SharedSkills into Commons

Both wrap the same internal collection. Commons gains a skills-only
option for hosts that don't want the rest, and `SharedSkills` goes. Its
`catalog()` and `browse_hint` aliases go with it.

Decide first which authoring path survives. SharedSkills reads
`shared-skills/NAME/SKILL.md`, and Commons reads `shared/NAME/SKILL.md`
beside an `ABOUT.md`. Existing sessions hold committed files at both.

### 5. Move the prototypes

Commons, library pins, services, browser libraries, watches and the
dependency map move under `nontainer.recipes`, beside Forge. The core
keeps only a general mount policy: import roots, protected paths and
refresh.

This is more than moving files. `turns.py` delivers watch updates when a
turn opens, so that needs a general hook. `apps/services.py`,
`apps/libraries.py`, `apps/dispatch.py` and `apps/jsharness.py` build on
services and browser libraries. The app layer needs hooks that those
recipes can plug into.

*Done when* nothing outside `nontainer.recipes` imports a recipe.

Forge can also drop its import of older single-session ledgers, once no
store that matters still has one.

## Differences to sort the other way

| agex-ts | nontainer | Next step |
| --- | --- | --- |
| `typedHost` | `HostObject(type=...)`, and typed signatures through `stub` | Compare contracts, then record the mapping |
| `withStub` | `HostObject(stub=...)` | Compare contracts, then record the mapping |
| `httpHost` | No equivalent found | Adopt it or mark it TypeScript-only |

This list covers the differences noticed so far. A full pass over both
public APIs belongs with step 1.

## Waiting on the newsroom

- **A peer mount that refreshes each turn.** `ws-git worktree` pins a
  commit, so a long-lived editor can read old files without noticing.
  `ws-git show` reads the latest commit. If agents get this wrong in
  practice, the mount is the part of Commons to graduate next.
- **Watches.** In the lab, always checking the source was as accurate as
  automatic notices and used slightly fewer calls.
- **Forge.** It coordinates changes to someone else's project. The
  newsroom's sessions only read each other. agex-ts already has scratch
  sessions and guarded landing if this changes.

## Evidence

The lab results come from small samples on synthetic business apps. None
tests reading the open web or editorial judgment.

- One `ws-git ls -r` example cut model calls from 136 to 88 across 16
  tasks, with every field correct either way
  ([round 35](https://github.com/ashenfad/agex-lab/blob/main/reports/round-35.md)).
- Direct notes led to 6 of 8 bug fixes, against 2 of 8 with silence.
  Agents rarely sent one unless asked
  ([communication](https://github.com/ashenfad/agex-lab/blob/main/reports/communication.md)).
- Unconditional checks matched automatic notices on accuracy
  ([round 42](https://github.com/ashenfad/agex-lab/blob/main/reports/round-42.md)).

## What breaks

- **nontainer's API,** in steps 2, 4 and 5. Each needs a changelog entry
  that names the replacement. nontainer-studio changes with each step.
- **agex-lab replays.** Rounds import the current names, so each must
  stay on the nontainer version it ran with.
