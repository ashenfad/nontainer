# One core for nontainer and agex-ts

**Part built.** nontainer moved ahead of
[agex-ts](https://github.com/ashenfad/agex-ts) to prototype how sessions
work together. This plan shrinks the gap from both sides: `@agex-ts/world`
gains the parts a real use needs, and nontainer sorts out which of its
prototypes to keep.

The corpora are synced, and both stacks list files, find peers and leave
notes the same way. Next, nontainer-studio puts the recipes in front of
people. What to drop is decided after that.

[One Hub that also runs Python](one-hub.md) plans where the two servers go.

Three uses on agex-studio drive it:

- **A character library.** One session maintains posable, animated
  character models. Other sessions build games with them. Today the
  person pastes the library's session ID into each game session and asks
  it to look. This use exists now.
- **A newsroom.** Reporter sessions collect sources each day, and an
  editor session assigns stories and lays out a paper. This one is still
  an idea.
- **A calendar.** One session keeps a calendar app, with its events in the
  app's database. Other sessions want to check it and add to it. The app
  exists, but no other session can reach its data.

The first two need sessions to find each other, read each other's files and
leave notes. Both stacks now do that with `ws-git` and `ws-sessions`. The
calendar needs [routes that other sessions can call](#decided-both-stacks-share-app-handlers).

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

`ws-service`, app handlers and app-owned schedules are
[headed for the shared core](#decided-both-stacks-share-app-handlers). They
join it once agex-ts has them.

Reasons for the Python-only commands:

- `ws-curl` and `ws-app-cron` test app handlers and their schedules, which
  agex-ts doesn't have yet. Port each with the part it tests.
- `ws-pytest` tests Python.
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

## Decided: both stacks share app handlers

An app can offer routes, and other sessions can call them. nontainer
already does this. agex-ts gains the same convention, so a session can ask
the calendar app what's on this week without waking its agent.

This replaces an earlier decision to keep handlers Python-only, which said
that handlers need a server, while agex-ts apps work offline and publish as
static files. That holds for Python. A JavaScript handler can run wherever
the app's data is. The earlier decision also looked only at an app's own
page, which has `agex.db` and gains little. Between sessions, handlers let
the app decide what others can see and change.

### The contract

nontainer's handlers follow the Next.js and SvelteKit idiom, so the
JavaScript form is that idiom itself:

```js
// app/api/events.js, reached as /api/events
import { db } from 'host'
import { upcoming } from '../lib/calendar.js'

export async function GET(request) {
  const days = Number(new URL(request.url).searchParams.get('days') ?? 7)
  return Response.json({ events: await upcoming(db, days) })
}
```

| | nontainer | agex-ts |
| --- | --- | --- |
| `/api/events` | `app/api/events.py` | `app/api/events.js` |
| Methods | `get(req)`, `post(req)` and so on | `GET(request)`, `POST(request)` and so on |
| Request and response | nontainer's `Request`, and plain values or a `Response` | The web's `Request` and `Response` |
| Host objects | Free names, or `from host import db` | `import { db } from 'host'` |
| Private | `_name.py`, never reached by a request | `_name.js`, the same |

Shared cases pin the routing, the statuses for a missing route or method,
and which routes stay private. How a handler reads its request follows each
language.

**Keep handlers thin.** Logic and SQL go in plain modules such as
`app/lib/calendar.js`, with the database passed in. The page passes
`agex.db` and a handler passes `db`, so both give the same answer. An app
that nobody else calls needs no handlers.

In a trial, the agex-ts kernel ran a file like this unchanged, reading and
writing a throwaway database.

### Calling another session

- **`ws-service` is the way in, in both stacks.** The app lists its routes
  in `service.toml`, and nothing else can be called. A session that depends
  on them records it in `ws-services.toml`, and `ws-service call` makes a
  single call.
- **The app's own committed code answers,** with its own database. The
  caller gets only the response. It never holds the database.
- **No agent wakes and no model runs.** For work that needs judgment, send
  a note.
- **It runs where the app's session lives:** on the Hub for a Hub's session,
  or in the browser for a local one.

This keeps to the [store boundary](#decided-the-store-is-the-read-boundary).
Any session can read the app's files. The routes limit what it can do with
the app's data.

A read-only `db` for other sessions would be less work. But every caller
would have to understand the app's tables, all of them would be open, and
nothing would record who depends on them.

### Saying what a session offers

A title such as "Calendar" doesn't say that a session has routes to call or
a library to copy. Commons already has a convention for that, and both
stacks share it: a folder `shared/NAME/`, with an `ABOUT.md` whose first
lines say what the thing is, and a `service.toml` when it has routes.
**`ws-sessions directory` lists these under each session,** so an agent
finds a session and what it offers in one step.

- **Only `shared/` counts.** A game that copies a library gets its `ABOUT.md`
  too, under `app/lib/`. Listing those would make every game look like the
  library's owner. In agex-studio the library stays in `app/lib/NAME`, and
  the entry in `shared/` points to it.
- **`SESSION:shared/NAME` names an offer.** `ws-services.toml` already
  records it that way. Display names can repeat.
- **The skills for libraries and routes make the entry part of the job.** In
  the lab, no operational app listed itself when built, and all four did
  when asked.

agex-ts takes none of the rest of Commons: the `/commons` mount, ranked
search, `ws-lib` and `ws-watch` stay [on trial here](#which-recipes-to-keep).

### Schedules an app owns

An app can also declare its own jobs, as nontainer's do.
`app/api/_cron.js` returns the list, and a private handler does the work:

```js
// app/api/_cron.js
import { db } from 'host'

export async function GET() {
  const { rows } = await db.query('SELECT id, due FROM reminders WHERE active = 1')
  return Response.json(rows.map(({ id, due }) =>
    ({ id: `reminder-${id}`, at: due, route: '_remind', body: { id } })))
}
```

`_remind.js` exports `POST(request, { cron })`, where `cron` has nontainer's
`id`, `due` and `fire`. The entries keep nontainer's format, so the timing
rules share their cases. `ws-cron` stays for work that belongs to the
session and not to the app.

**On agex-studio, only a Hub runs them.** It has one clock, which runs
whether or not a device is connected, so no job runs twice. A paired device
never runs `_cron.js` or a private handler. It shows the data and edits it,
and its changes reach the Hub when it syncs. Studio without a Hub leaves
these schedules out, and the skill says so.

Four limits to design for or teach:

- **Conflicts.** If a job changes a row that a device also changed offline,
  the Hub refuses that device's whole batch. Jobs should write rows of their
  own, such as a `reminders_sent` table.
- **Late edits.** A change made offline reaches the clock only after a sync,
  so a job can still run at the old time.
- **Reaching the person.** A Hub can't send a push notification. A reminder
  could wait in the app, or go to the app's session as a note.
- **Keys.** A Hub refuses an app's request that names a secret, so a job
  can't use those services.

### What handlers don't give

- **Rules a visitor can't bypass,** such as other people posting to an app.
  In a published app all the code runs in the visitor's browser. This needs
  an always-on server with accounts.
- **A clock for a published app.** On agex-studio it is a static page, with
  nothing to run its jobs.
- **One app calling another from its page.** Agents come first. A device
  may hold only one of the two databases, so this needs its own design.

### Still open

- **Whether a page calls its own routes** with `fetch('/api/...')`. It
  would be familiar, but `agex.db` already covers it.
- **Whether delegates and scheduled commands may call routes.** A morning
  briefing that reads the calendar is a good reason to allow at least `GET`.

## Which recipes to keep

The recipes came quickly, about 5,500 lines in all, and no host has them
on by default. **Being unused so far is not a reason to drop one.** The
question is what a person, an agent or the system could do with it that
they can't do as well without it.

| Recipe | Likely benefit | Plan |
| --- | --- | --- |
| Dependency lookup | Shows what a deletion or change will break | Keep. First into Studio |
| Services | Live records between apps. `ws-service` checks that a route exists and shows when a connection has broken | Keep, and [share with agex-ts](#decided-both-stacks-share-app-handlers) |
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

**New sessions get pet names,** such as `sleepy-otter`, in both studios.
nontainer-studio has them, and both stacks name delegates that way.
agex-studio's `s-<time>-<random>` is hard to tell apart in a note or a
command. The name is the session's permanent ID, so:

- Existing sessions keep theirs. Tags, notes and library records use them.
- Whoever creates the session, the Hub or the browser, checks that the name
  is free and draws again if it isn't.
- A deleted session's name isn't used again, since old records would then
  point to another session.
- The word list makes 1,024 pairs. Add a third word when they run short.

The title still says what a session is for.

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
  share a record, and for services once it has them.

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
where agex-ts has no use for them.

### Alongside: app handlers in agex-ts

This needs none of the steps above, apart from separating services from
Commons in step 3 before both stacks can share one `ws-service`.

1. **Offers (built).** `ws-sessions directory` lists what is under `shared/`
   in both stacks, with shared cases, and the `shared-libraries` skill adds an
   entry. It doesn't say which offers have routes: that comes with step 2.
   This is useful for libraries before any route exists.
2. **Routes.** `@agex-ts/world` runs a session's handlers, and `ws-service`
   offers and calls them. Studio wires it up in the browser and on a Hub.
   Add shared cases for the contract, and rewrite the "no agent-written
   backend" part of
   [agex-ts's design notes](https://github.com/ashenfad/agex-ts/blob/main/docs/design.md#apps-and-services).
3. **Testing and teaching.** Agents can try a route on a copy of the app's
   data, and the app skill gets a short section on thin handlers.
4. **Schedules.** The Hub's clock reads `_cron.js`, and reads it again when
   the app's data changes. A regular check covers a missed change. Agents
   can list, preview and test the jobs, as with `ws-app-cron`. Decide how a
   job reaches the person before promising reminders.

Pet names in agex-studio need none of this and can ship at any time.

*Done when* another session can find the calendar, check it and add an event
without waking its agent, and then when a reminder follows an event that was
moved on a phone.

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
