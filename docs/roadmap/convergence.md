# One core for nontainer and agex-ts

**Plan. Nothing here is built.** nontainer moved ahead of
[agex-ts](https://github.com/ashenfad/agex-ts) to prototype how sessions
work together. This plan shrinks the gap from both sides: `@agex-ts/world`
gains the parts a real use needs, and nontainer consolidates the rest.

Two uses on agex-studio drive it:

- **A character library.** One session maintains posable, animated
  character models. Other sessions build games with them. Today the
  person pastes the library's session ID into each game session and asks
  it to look. This use exists now.
- **A newsroom.** Reporter sessions collect sources each day, and an
  editor session assigns stories and lays out a paper. This one is still
  an idea.

The library needs listing and installing. The newsroom needs sessions to
read each other's files, and perhaps to leave notes.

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
2. Without it, each host would build its own version.
3. Shared corpus cases can pin its behavior.

## Where things stand

| Kind | Parts |
| --- | --- |
| Shared core | `ws-git`, `ws-sessions`, `ws-ps`, `ws-at`, `ws-cron`, `ws-wake` |
| Moving to the core | Listing (`ws-commons ls`, `search`, `info`) and installing (`ws-lib install`, `ls`, `outdated`, `update`, `remove`) |
| Python-only | `ws-curl`, `ws-pytest`, `ws-app-cron`, `ws-vitest`, `ws-env`, app serving, executors and isolation, Postgres |
| Recipe | `ws-service`, `ws-watch`, `ws-gh`, and the rest of Commons and `ws-lib` |

Reasons for the Python-only commands:

- `ws-curl`, `ws-pytest` and `ws-app-cron` serve app handlers, which
  agex-ts apps [don't have](#decided-app-handlers-stay-python-only).
- `ws-vitest` tests browser modules, which agex-ts apps do have. There,
  `run_ts` can already import a module and check it. Port the command if
  agents need more.
- `ws-env` mostly selects live or test resources for handlers. Its
  disposable runs could suit agex-ts later, which has scratch sessions.

Both stacks list files with `ws-git ls` and store tags with
`ws-git tag --store`, and offer `ws-sessions directory` and `send` when
the host grants them.

## Decided: the store is the read boundary

Every session in a store can read every other through `ws-git` and
`ws-sessions ask --fork-from`. No list of sessions limits that, and no
API should suggest that it does. A list can still limit what a session
may *do*: who it can message, or whose service it can call.

Two consequences:

- **Isolate with separate stores.** A newsroom reads untrusted pages, so
  give it a Hub folder of its own, away from the person's other sessions.
- **Share within one store.** A library in a browser's own Studio is out
  of reach for games on a Hub.

## Decided: app handlers stay Python-only

agex-ts apps are static pages.
[Its design notes](https://github.com/ashenfad/agex-ts/blob/main/docs/design.md#apps-and-services)
explain why there is no agent-written backend. The Hub doesn't change
that. The app bridge already gives an app synced SQLite, model calls and
tests on a copy of its data. Handlers would also need the Hub running,
while these apps work offline and publish as static files.

Both stacks should teach the same split instead: logic and SQL in plain
modules such as `app/lib/stories.js`, with the database passed in. The
page passes `agex.db`, and agent code passes its own `db`. In nontainer
the split leaves thin handlers over a module. This is guidance for each
app skill, with no new API, so it can land at any time.

Three needs remain, none of them for `@agex-ts/world`:

- **Secret keys on a Hub.** Local Studio fills them for an app's
  requests. A Hub refuses.
- **Rules a visitor can't bypass,** such as other people posting to an
  app. That needs an always-on server with accounts.
- **A clock for a published app.** It has none.

## Library sharing

A session offers a directory, and another installs a copy:

```text
shared/characters/ABOUT.md         what it is and how to use it
shared/characters/dist/index.js    the entry point
shared/characters/dist/...         models and other assets
```

```sh
ws-commons search character
ws-lib install characters
ws-lib outdated
```

Reading and copying already work in agex-ts through `ws-git`. In a trial
with two sessions, a binary file arrived intact, and the consumer's copy
stayed put when the library changed. Three things were missing: a way to
find the library by what it offers, a record of where the copy came from,
and a way to learn that a newer version exists.

**What graduates**

- The `shared/NAME/ABOUT.md` convention, listing and search.
- Install, update and remove, with a pin that records the source and
  revision, and a refusal to overwrite local edits.
- `ws-lib outdated`. Automatic notices wait until consumers are seen to
  fall behind.

**What stays a recipe:** Python import roots, `ws-lib build`, consumer
lookup, the dependency map, services and watches.

**Who is listed.** The host supplies the sessions, including the viewer,
whose own names Commons reserves. For agex-studio that is every top-level
session in the store. The list is sampled when a turn opens, as Commons
does now.

**Decide in step 3.** Pick one convention for each and teach it to future
agents. Existing libraries can be changed to fit, so neither needs to
support older layouts.

- **Where a copy goes.** nontainer uses `vendor/` and serves it through a
  generated import map. An agex-studio app carries only what is under
  `app/`. The install root is probably a host setting.
- **How a library finds its assets.** agex-studio gives each module a
  data URL, so a path relative to the module won't resolve. A library
  needs the page's `appAssets`, or a base passed in by the game.

## Testing on a Hub

Every agex-lab round so far ran on the Python stack. As agex-ts gains the
same features, the lab should test them on an agex-studio Hub too. A
result from one stack may not carry over: the prompts, tools and app
bridge all differ.

**What a Hub round needs.** `openRuntime` in agex-studio already accepts
a model, a clock, a network and a browser, and a script has driven three
scheduled sessions on a throwaway store that way. Still to build:

- A small Node driver in agex-lab that starts a Hub from a pinned
  agex-studio commit, seeds sessions, sends prompts and moves the clock.
- One output for both stacks: final files, runs and token usage. Both
  already render the same trace files, pinned by a shared corpus, so the
  graders can read either.
- The lab's spending limits around the Hub's model calls.
- Saved pages in place of the live web, so runs can be repeated.

**What to run**

- **Matched rounds.** Repeat a small task on both stacks with the same
  model and starting files. Start with finding records through
  `ws-git ls`, then installing and updating a library.
- **Hub-only rounds** for what Python doesn't have: the browser tool,
  site approvals, unattended turns, and apps using `agex.db`.

Keep the corpora as the parity check. They show that two commands behave
the same. Lab rounds show whether agents use them well.

## Peers and messages

`ws-sessions directory` and `send` graduate. The use that settled it: on a
Hub, one session reviewed another's app and found a bug, and the person had
to carry the message across by hand. A fork can be asked about its work, but
the original session never hears of it.

The contract is `sessions/peers.json` in the shared cases.

| Question | Answer |
| --- | --- |
| Who can be messaged? | Separate from who is listed. `send` takes a list or a callback, so a desk can see everyone and message only the editor. |
| Is the caller in the list? | The host includes it, and its row is marked (`self`). Forge requires it, and `send` refuses it. |
| How long is the list? | The plain listing stops at 30 and says so. `--jsonl` and `--json` hold every session. |
| Do delegates inherit it? | No. agex-studio passes a parent's tool options to its delegates, so it must strip these. |
| When is it sampled? | At each call for `directory` and `send`, and at a turn opening for Commons. |
| What about scheduled commands? | They can be granted the directory but not `send`, as now. |
| Which adapters offer it? | MCP has the directory but not `send`. Keep that unless a use appears. |

A message is a passive note that never starts a turn. Letting a desk wake
the editor would be a separate grant.

**Published apps need no command of their own.** Both stacks publish to
store tags, which `ws-git` already reads. `ws-git tag --store` lists them, so
agex-studio's `ws-studio published` can go, and `ws-studio others` with it.

## Build order

### 1. Stop the drift

agex-ts copies nontainer's corpora with two scripts run by hand, and
neither repository's CI notices a stale copy. As of 0.34.0:

- agex-ts lacks `ws-git ls` and its `ls-tree` alias. Four `ws-git` corpus
  files differ.
- `schedules/commands.json` and both harness schemas are behind.
- The scenario `fire-notes-open-the-next-turn-with-their-source` needs a
  `schedule_wake` event that the agex-ts runner doesn't have.
- Neither script copies `sessions/output.json`.

Use one script for every corpus. Add a CI job in agex-ts that warns when
its copy is behind, and run it on a schedule, since a quiet repository
gets no pushes to trigger it.

*Done when* the copies match and a stale one shows up in CI.

### 2. Pilot both uses with today's tools

**The library.** Ask the character session to add an `ABOUT.md`. Then ask
new game sessions for characters without giving a session ID.
`ws-studio others` lists sessions by title, which may be enough to start.

**The newsroom.** Run two desks and an editor on their own Hub, using
`ws-studio others`, `ws-git show` and worktrees. A scripted run of this
shape worked. A real model hasn't tried it.

*Done when* there are notes from at least three games and two weeks of
editions on what agents missed, got stale or needed the person for. Those
notes can change every step below.

**The first Hub round.** Build the driver from [Testing on a
Hub](#testing-on-a-hub) alongside the pilots, and turn what goes wrong in
them into its first tasks. The pilots don't wait for it.

### 3. Consolidate library sharing here

- Merge SharedSkills into Commons. nontainer-studio uses both at once
  with different authors, so skills need their own author filter, as well
  as a way to turn the rest off. Drop the `catalog()` and `browse_hint`
  aliases.
- Choose one path for skills. SharedSkills reads
  `shared-skills/NAME/SKILL.md`, and Commons reads `shared/NAME/SKILL.md`
  beside an `ABOUT.md`. Existing sessions may hold files at both.
- Split listing and installing from the rest of Commons and `ws-lib`.
- Record corpus cases for both. There are none now.

*Done when* listing and installing import nothing that stays a recipe.

### 4. Port library sharing to agex-ts

Build it against those cases and release `@agex-ts/world`. agex-studio
then adopts it and teaches it in the app skill.

*Done when* both stacks pass the cases, a matched lab round has run on
both, and a new game session finds, installs and later updates the
characters without being given an ID.

### 5. Peers and messages

Pin the table above with shared cases in nontainer, then port to agex-ts.
agex-studio then drops `ws-studio` for `ws-sessions directory`,
`ws-sessions send` and `ws-git tag --store`.

*Done when* both stacks pass the cases and one Hub session can leave
another a note.

### 6. Move the prototypes

Services, watches, consumer lookup and the dependency map move under
`nontainer.recipes`, beside Forge. This is more than moving files. The
core and app layer reach into them in several places:

- `turns.py` delivers watch updates, through `Workspace._watches`.
- `inbox.py` has an `_opening_events` hook that Commons sets for notices.
- `apps/services.py`, `apps/dispatch.py` and `apps/__init__.py` build on
  services and Commons metadata. The app skill text mentions both.

Each needs a general hook or a new home. The private mount policy stays,
including the fresh captures that scheduled runs use.

*Done when* nothing outside `nontainer.recipes` imports a recipe, and no
core attribute exists only for one.

## Differences to sort the other way

| agex-ts | nontainer | Next step |
| --- | --- | --- |
| `typedHost` | `HostObject(type=...)`, and typed signatures through `stub` | Compare contracts, then record the mapping |
| `withStub` | `HostObject(stub=...)` | Compare contracts, then record the mapping |
| `httpHost` | No equivalent found | Adopt it or mark it TypeScript-only |

This list covers the differences noticed so far. A full pass over both
public APIs belongs with step 1.

## Waiting on the pilots

- **A peer mount that refreshes each turn.** `ws-git worktree` pins a
  commit, so a long-lived editor can read old files without noticing.
  `ws-git show` reads the latest commit.
- **Watches and update notices.** The evidence is mixed. See below.
- **Forge.** It coordinates changes to someone else's project. It could
  matter if game sessions start proposing fixes to the characters.

## Evidence

The lab results come from small samples on synthetic business apps, all
on the Python stack. None covers games, the open web or editorial
judgment.

**Finding and installing**

- Of ten sessions offered a package, nine installed it and seven
  delivered a correct app that depended on it
  ([round 15](https://github.com/ashenfad/agex-lab/blob/main/reports/advertising.md)).
- No operational app listed itself when built. All four did when asked
  ([round 26](https://github.com/ashenfad/agex-lab/blob/main/reports/round-26.md)).
- One `ws-git ls -r` example cut model calls from 136 to 88 across 16
  tasks, with every field correct either way
  ([round 35](https://github.com/ashenfad/agex-lab/blob/main/reports/round-35.md)).

**Learning of a change**

- Consumers of a library fixed 2 of 8 bugs with silence, 4 of 8 with
  automatic notices and 6 of 8 with direct notes. The researchers wrote
  the notes. Notices did slightly better on useful upgrades, 4 of 8
  against 3
  ([round 17](https://github.com/ashenfad/agex-lab/blob/main/reports/communication.md)).
- In the same round, maintainers sent notes in 2 of 24 trials, both after
  being encouraged to help dependents.
- **Seeing a new commit is not enough.** Four of 16 readers without
  guidance missed a correction, although each had seen the source's new
  commit in the directory. Always checking and automatic notices both got
  all 48 right
  ([round 42](https://github.com/ashenfad/agex-lab/blob/main/reports/round-42.md)).

## What breaks

- **nontainer's API,** in steps 3 and 6, and in step 5 if it happens.
  Each change needs a changelog entry that names the replacement.
- **nontainer-studio.** It accepts any nontainer from 0.30.0 up. Release
  a version with an upper bound before the first breaking change.
- **agex-lab replays.** Rounds import the current names, so each must
  stay on the nontainer version it ran with.
