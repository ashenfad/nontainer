# One core for nontainer and agex-ts

**Part built.** nontainer moved ahead of
[agex-ts](https://github.com/ashenfad/agex-ts) to prototype how sessions
work together. This plan shrinks the gap from both sides: `@agex-ts/world`
gains the parts a real use needs, and nontainer sorts out which of its
prototypes to keep.

The corpora are synced, and both stacks list files, find peers and leave
notes the same way. Next, nontainer-studio puts the recipes in front of
people. What to drop is decided after that.

Two uses on agex-studio drive it:

- **A character library.** One session maintains posable, animated
  character models. Other sessions build games with them. Today the
  person pastes the library's session ID into each game session and asks
  it to look. This use exists now.
- **A newsroom.** Reporter sessions collect sources each day, and an
  editor session assigns stories and lays out a paper. This one is still
  an idea.

Both need sessions to find each other, read each other's files and leave
notes. Both stacks now do that with `ws-git` and `ws-sessions`.

## The rule

Every part of nontainer is one of three things:

| Kind | Promise |
| --- | --- |
| **Shared core** | Same behavior in both stacks, pinned by a shared corpus |
| **Python-only** | Supported here, with the reason agex-ts leaves it out |
| **Recipe** | A prototype on trial, with no parity promise |

Nothing new that an agent sees joins the core until both stacks have it.
Parity means semantics. Names follow each language, and bytes can differ
where the corpus doesn't pin them.

A new recipe starts as a skill. It becomes code when the text isn't
enough, or when a person or the system needs what it records. Its code
graduates to the core when all three hold:

1. A real use needs it. A lab result alone is not enough.
2. Without it, each host would build its own version.
3. Shared corpus cases can pin its behavior.

## Where things stand

| Kind | Parts |
| --- | --- |
| Shared core | `ws-git`, `ws-sessions`, `ws-ps`, `ws-at`, `ws-cron`, `ws-wake` |
| Python-only | `ws-curl`, `ws-pytest`, `ws-app-cron`, `ws-vitest`, `ws-env`, app serving, executors and isolation, Postgres |
| Recipe | `ws-service`, `ws-lib`, `ws-commons`, `ws-gh`, `ws-watch`, shared skills, and the dependency lookup |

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

## Which recipes to keep

The recipes came quickly, about 5,500 lines in all, and no host has them
on by default. **Being unused so far is not a reason to drop one.** The
question is what a person, an agent or the system could do with it that
they can't do as well without it.

| Recipe | Likely benefit | Plan |
| --- | --- | --- |
| Dependency lookup | Shows what a deletion or change will break | Keep. First into Studio |
| Services | Live records between apps. `ws-service` checks that a route exists and shows when a connection has broken | Keep |
| `ws-lib` | Records which version each session copied, reports newer ones and refuses to overwrite local edits | Keep the record and the outdated check. The installer is open |
| Shared skills | Offers a peer's skill without being asked for it | Keep |
| Commons search | Finds work by what it offers, not only by title | Open. It should matter more as sessions multiply |
| Forge (`ws-gh`) | Remembers what was reported, fixed or declined across nights, and could give Studio a review list | Open |
| `ws-watch` | Tells a session that a file it relies on has changed | Open, with the weakest case so far |

Recipes stay in this package until that is settled. A separate repository
would need its own releases while still reaching into this one's
internals.

### What the lab can settle

**A scripted run shows whether a recipe is required.** agex-lab has six
workflows that pass without any recipe command, using only files,
`ws-git`, `ws-sessions`, schedules and disposable tests: reusing and
updating a library, checking a remembered rule, following a peer's
procedure, handing over a requirement, reporting a bug at night, and a
dashboard over three live apps. The dashboard still needs the
`host.services` import.

**It doesn't show that a recipe adds nothing.** None of the six asks what
breaks when a session goes, or which bugs were already declined. A person
using Studio will.

**Live rounds settle the rest,** where the question is how well an agent
does. Each compares matched groups from the same starting files:

| Round | Compares | Informs |
| --- | --- | --- |
| Handoff | A plain note with a Forge issue, over several nights | Forge |
| Library | A taught copy with `ws-lib`, through an update and a local edit | The installer |
| Search | `ws-sessions directory` with Commons search, among many sessions | Commons |
| Memory | Reading the memory file with a watch on it | `ws-watch` |

### Knowing what depends on what

Apps declare the services they call in `ws-services.toml`, and
`host.services` calls nothing else. `ws-lib` records each copy in
`ws-libs.toml`. `Commons.dependencies()` reads both across sessions and
says when it couldn't read one. It runs no code, and works for a host even
when no session mounts Commons.

The two kinds carry different risks. A live service breaks as soon as its
provider goes. A copied library keeps working, but gets no more fixes.

Three gaps:

- **Broken connections vanish from the list.** Once a provider is deleted,
  `dependencies(consumer=...)` drops the row, since the viewer can't see
  both ends. A caller's own declarations should still be listed, marked as
  missing.
- **Copies made with `ws-git` leave no record a program can read.**
  agex-studio's skill writes `app/lib/SOURCES.md` as prose. Pick one
  format that both stacks read, with the session, path, commit and version.
- **Published apps aren't covered.** A published version isn't a session,
  so nothing lists what it depends on.

The lookup finds declarations, not use. Code pasted in without a record
won't show, so an empty list doesn't prove that a deletion is safe.

### Sharing a library

The skill's convention is the same in both stacks. Only the folder
differs, because an agex-studio app carries just what is under `app/`:

- A library is a folder with an `ABOUT.md` that says what it is.
- A release is a commit whose message starts with the name and version.
- A copy keeps the same folder, taken from a release and not from
  unfinished work.
- The copy's source, commit and version are recorded where a program can
  read them.

agex-studio already ships all but the last as its `shared-libraries` skill.
Both stacks should also ask the maintainer to tell known users about a
fix, with an example that fails on the old release. The lookup says who
they are.

## Testing on a Hub

Almost every agex-lab round so far ran on the Python stack. As agex-ts
gains the same features, the lab should test them on an agex-studio Hub
too. A result from one stack may not carry over: the prompts, tools and
app bridge all differ.

agex-lab has a driver that starts a Hub from a pinned agex-studio commit,
seeds its sessions, sends prompts and moves the clock, under the lab's
spending limits. Both stacks render the same trace files, pinned by a
shared corpus, so graders can read either. Rounds use saved pages in place
of the live web, so they can be repeated.

**What to run**

- **Matched rounds.** Repeat a small task on both stacks with the same
  model and starting files. Start with finding records through
  `ws-git ls`, then copying and updating a library.
- **Hub-only rounds** for what Python doesn't have: the browser tool,
  site approvals, unattended turns, and apps using `agex.db`.

Keep the corpora as the parity check. They show that two commands behave
the same. Lab rounds show whether agents use them well.

## Peers and messages

`ws-sessions directory` and `send` are in both stacks. The use that settled
it: on a Hub, one session reviewed another's app and found a bug, and the
person had to carry the message across by hand. A fork can be asked about
its work, but the original session never hears of it.

The contract is `sessions/peers.json` in the shared cases.

| Question | Answer |
| --- | --- |
| Who can be messaged? | Separate from who is listed. `send` takes a list or a callback, so a desk can see everyone and message only the editor. |
| Is the caller in the list? | The host includes it, and its row is marked (`self`). Forge requires it, and `send` refuses it. |
| How long is the list? | The plain listing stops at 30 and says so. `--jsonl` and `--json` hold every session. |
| Do delegates inherit it? | No. agex-studio passes a parent's tool options to its delegates, so it must strip these. |
| When is it sampled? | At each call for `directory` and `send`, so a new session appears at once. |
| What about scheduled commands? | They can be granted the directory but not `send`, as now. |
| Which adapters offer it? | MCP has the directory but not `send`. Keep that unless a use appears. |

A turn already running reads a message at its next tool result. For an idle
session it starts no turn, unless the host grants that separately (`wake_peer`,
`wakePeer` in agex-ts), within the editor's own limit on automatic turns. Then
waking is the default, and a desk passes `--no-wake` for news that needs
nothing done.

**Published apps need no command of their own.** Both stacks publish to
store tags, which `ws-git` reads and `ws-git tag --store` lists. agex-studio
dropped its `ws-studio` command for these.

## Build order

Done: one script syncs every corpus and CI warns when a copy is behind,
peers and notes work in both stacks, and the Hub driver runs.

### 1. Show dependencies in nontainer-studio

- Each session shows what it uses and what uses it. A service connection
  lists its routes and marks those that can write, meaning any method but
  `GET`.
- Deleting a session that others use says so first, such as "Dashboard
  uses this session's stock service." The person can still go ahead.
- When some declarations couldn't be read, it says that too.

These need no new API here. They should work whether or not Commons is
on, since a declaration outlives the setting.

Then list a missing provider as missing, so that an app whose connection
broke can say which one.

*Done when* a person deleting a provider sees who depends on it, a
dashboard that lost its provider says so, and a connection that can write
is easy to spot.

### 2. Integrate the rest of the likely keepers

- Turn services on by default in Studio on the local executor, without the
  rest of Commons (see step 3) and with a setting to turn them off. **Step 1
  ships first**, for the reason below.
- Show copied libraries, their versions and any newer release.
- Give agex-studio the same view for library copies, once both stacks
  share a record. Services don't apply there, because its apps have no
  handlers.

**Services wait for step 1 because nobody is asked before a connection is
made.** One agent offers a route, another connects to it, and the caller can
then change the provider's live data through that route. All the sessions
in a Studio belong to one person, and each offers only the routes it lists,
so seeing the connections should be enough. If one ever surprises someone,
add an approval the first time a session connects to a route that can
write. Published apps don't carry these connections.

*Done when* people have used each one for real work, with notes on what it
told them that they wouldn't have known.

### 3. Separate the parts

This removes nothing, so it can run alongside steps 1 and 2.

- Services, the dependency lookup and shared skills each need only a fresh
  read of a few named files in other sessions. Move that reader out from
  under Commons, so a host can enable any of them alone.
- `turns.py` delivers watch updates through `Workspace._watches`, and
  `inbox.py` has an `_opening_events` hook for Commons notices. Give both
  one general way to add a line when a turn opens.
- `tests/test_layering.py` counts the recipe modules as core today. List
  them, and fail on any new import into them.

*Done when* no core attribute exists only for one recipe.

### 4. Try the open ones

Run the [live rounds](#what-the-lab-can-settle), and put Forge's reports in
Studio as a review list. Judge search with as many sessions as a person
really has.

*Done when* each open recipe has notes from both the lab and Studio.

### 5. Decide what to drop

Keep a recipe if people or agents did something with it that they couldn't
do as well without it. Turn the others into skills, or move them to
agex-lab if its rounds still need the code.

Kept recipes then graduate by [the rule](#the-rule), or stay Python-only
where agex-ts has no use for them, as with services.

### Alongside: pilot both uses

**The library.** Ask new game sessions for characters without giving a
session ID.

**The newsroom.** Run two desks and an editor on their own Hub. A scripted
run of this shape worked. A real model hasn't tried it.

*Done when* there are notes from at least three games and two weeks of
editions on what agents missed, got stale or needed the person for. Those
notes can change every step above.

## Differences to sort the other way

| agex-ts | nontainer | Next step |
| --- | --- | --- |
| `typedHost` | `HostObject(type=...)`, and typed signatures through `stub` | Compare contracts, then record the mapping |
| `withStub` | `HostObject(stub=...)` | Compare contracts, then record the mapping |
| `httpHost` | No equivalent found | Adopt it or mark it TypeScript-only |

This list covers the differences noticed so far. A full pass over both
public APIs is still to do.

## Waiting on the pilots

- **A peer mount that refreshes each turn.** `ws-git worktree` pins a
  commit, so a long-lived editor can read old files without noticing.
  `ws-git show` reads the latest commit.
- **Update notices.** Whether copies fall behind in practice, and whether
  a line in Studio is enough or the agent needs telling too.

## Evidence

The lab results come from small samples, nearly all on synthetic business
apps and the Python stack. None covers the open web or editorial judgment.

**Finding and installing**

- In one small live run on a Hub, sessions with the `shared-libraries` skill
  and sessions without it all delivered working games
  ([Hub library round](https://github.com/ashenfad/agex-lab/blob/main/docs/replay/hub-library.md#first-live-run)).
- A managed install showed no gain in speed or correctness over a taught
  copy. Updates passed in 4 of 6 trials against 5 of 6, though most
  failures came from unrelated script limits
  ([discovery study](https://github.com/ashenfad/agex-lab/blob/main/reports/commons-discovery.md)).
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
- One affected app was never fixed after silence or a bare revision
  notice, 0 of 3 each. It was fixed 3 of 3 times when the notice included
  a failing example
  ([round 16](https://github.com/ashenfad/agex-lab/blob/main/reports/upstream.md)).
- In round 17, maintainers sent notes in 2 of 24 trials, both after
  being encouraged to help dependents.
- **Seeing a new commit is not enough.** Four of 16 readers without
  guidance missed a correction, although each had seen the source's new
  commit in the directory. Always checking and automatic notices both got
  all 48 right. Every group read its memory through a watch, so this
  doesn't measure watches themselves
  ([round 42](https://github.com/ashenfad/agex-lab/blob/main/reports/round-42.md)).

**Handing over a fix**

- Owners fixed and protected 12 of 12 defects from a runnable issue, with
  104 calls. With a prepared patch they also fixed 12 of 12, with 261
  calls including the agents that wrote the patches. Both went through
  Forge, so this doesn't compare it with plain notes
  ([round 60](https://github.com/ashenfad/agex-lab/blob/main/reports/round-60.md)).

## What breaks

- **nontainer's API,** in steps 3 and 5. Each change needs a changelog
  entry that names the replacement.
- **nontainer-studio.** It accepts any nontainer from 0.30.0 up, delivers
  watches, and builds its optional services on a Commons view. Release a
  version with an upper bound before the first breaking change.
- **agex-lab replays.** Rounds import the current names, so each must
  stay on the nontainer version it ran with.
