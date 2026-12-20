# agno sessions in the workspace

For an embedder running an [agno](https://github.com/agno-agi/agno)
agent who wants a rewind or a fork to carry the conversation too. The
shapes are in the [API reference](api.md); the commit model they ride
on is in the [design notes](design.md).

Status: implemented. Ships under the `[agno]` extra as
`nontainer.adapters.agno_db` (`KvgitSessionDb`, `KvgitStoreDb`,
`fork_session`); the [API
reference](api/adapters.md#agno-sessions-nontaineradaptersagno_db-agno-extra)
has the usage shape.

## Goal

One kvgit commit holds everything a turn touched: files, `cache`,
**and the agent's conversation**. `ws.checkout(commit)` rewinds all
three together; `ws.fork(name)` branches all three together.

With any other agno db, the conversation lives wherever the embedder
points agno's `db=` (sqlite, json, postgres), so an embedder that wants
to rewind memory alongside files has to stamp the workspace head onto
each turn, truncate agno's run list by hand, and hope the two writes
never diverge. Putting the session in the workspace makes the join
disappear: there is one store, one commit, one checkout.

This is the agex model, reached through agno's own storage
extension point rather than through agex.

## Where the session goes

agno's `AgentSession.to_dict()` is a flat dict plus a `runs` list of
run dicts, each carrying a `run_id`. The workspace stores it on the
harness-neutral conversation plane ([`nontainer.conversation`](api/conversation.md#nontainerconversation--the-stored-conversation)),
**one key per run**, not one blob:

```
__conversation__/index         core's index: harness "agno", the session,
                               run ids in order, the session it forked from
__conversation__/pages/<n>     complete groups of IDs when paging is enabled
__conversation__/record        the session dict minus its runs
__conversation__/runs/<id>     one run dict each
```

The session id, its fork lineage (`session_data["forked_from_session_id"]`)
and `run_ids` are read from the index, which core owns and a fork
rebinds without touching the record; the record holds the rest of what
agno stores.

**Sessions stored before the plane was neutral** keep the conversation
under `__agno__/` (`__agno__/session` with `run_ids`, and
`__agno__/runs/<id>`). They read as they always did, through the same
index, and the first write after moves them: the runs and the record
go to `__conversation__/` and the `__agno__/` keys are removed, in that
write's own commit. Older commits keep the old plane (history is
append-only), so a checkout or fork of one reads the old plane again
and migrates on its next write. Once a session has been written by this
version, nontainer releases from before it cannot read its
conversation.

kvgit shares structure at the key level: a commit that changes one
key writes a few HAMT nodes and reuses every other subtree by hash.
A turn therefore adds one run key and rewrites the small index and
record; the hundred earlier runs are shared with every prior commit,
every fork, and every branch. Storing the whole session under one
key would rewrite the entire conversation every turn and share
nothing, because kvgit has no content-defined chunking of byte
streams — its dedup is per key and per codec leaf.

Per-run keys also make runs individually addressable, which is what
a rewind, a transcript projection, or an a2ui egress wants anyway.

The `__conversation__/` prefix follows the existing convention:
framework keys are `__`-prefixed (`__vfs_...`, `__cache__/...`), and
the agent's `cache` view rejects `__` keys at write time, so agent code
cannot reach these by construction.

Compaction ([compaction.md](compaction.md)) keeps its folds beside
these, under `__compaction__/`, and never writes a run. The summary it
puts in what the model is sent is flagged as history, which agno leaves
out of a stored run only while `store_history_messages` is off. So
every path here that stores a run (the session upsert, agno 3's
`upsert_run`, a seeded fork) drops the messages compaction marks as
its own, whatever the agent's settings.

## agno 3's run methods

agno 3 moved runs out of the session row and gave its databases
`get_run`, `get_runs`, `delete_run` and `delete_runs`. Here they read
and remove the branch's stored runs, the ones `upsert_run` writes:

- `get_run(run_id)` and `get_runs(...)` answer in agno's shape: a run
  object, or with `deserialize=False` the row agno's own adapters
  build. `run_index` is the run's place in the session. `get_runs`
  applies agno's filters, order and pagination.
- `delete_run(run_id)` and `delete_runs(ids)` drop the run keys and
  their ids from the session record. That's a forward change, like
  deleting a file: the commits before it still hold the runs, and a
  rewind brings them back. Between turns the delete is committed, as
  `delete_session` is. During a turn it is staged with the turn, so a
  run upserted and then deleted before the turn's commit never lands.
- A compaction fold anchored in a deleted run stops applying, and an
  earlier one, or the full history, takes its place.

`KvgitStoreDb` answers these by run id alone, as agno 3 and AgentOS
ask. It finds the session holding the run: first among the sessions
it has written through, read live so a staged run is found, then in
each branch's committed session record, one key read per branch, as
`get_sessions` reads. `get_runs` without a `session_id` gathers every
session's runs the same way.

agno 2 has no runs table and never calls these, but they answer there
too, in agno 3's shape, for a caller that looks for them.

## One session per workspace

A `KvgitSessionDb` is constructed from one workspace and holds
exactly one session: the one the conversation's index names. There is
no routing. Whatever agno writes through it lands in that branch.

- `get_session(session_id)` returns the branch's session when the id
  matches, else `None`. With a positive `runs_limit`, both session and
  store adapters fetch only the most recent run bodies requested. If
  the index names a missing body, they look further back to fill the
  limit. The branch keeps its full history. With a
  [paged index](api/conversation.md#paging-long-conversations) a limited
  read and a matching write-back normally need only the most recent
  ID pages. Older checkpoints and gaps can require the full index.
- `get_sessions(...)` returns a list of at most one.
- `upsert_session(session)` with a `session_id` that does not match
  the branch's (once one is recorded) raises `NotSupportedError`.
  This is the guard that keeps agno's own `Agent.fork_session` from
  writing a second session into the branch (see Fork below).
- `delete_session` clears the conversation's keys; `rename_session`
  rewrites the record.

Every refusal here lands softly: agno's run loop wraps its storage calls
in a catch-all that logs a warning and carries on. That is agno's
behaviour, not a choice here, and it is why the guards refuse *before*
writing anything. Calling the db directly raises; driving it through an
`Agent` shows a warning and the observable effect is that nothing was
written. In per-turn mode without a turn, a refused or failed upsert
also means no commit fired, so the turn's staged files ride into the
next turn's commit; under a turn (`ws.turn`), the turn's end commits
whatever was staged.

Only `AgentSession` is supported. Team and workflow sessions raise
`NotSupportedError`.

Everything that is not the sessions table — user memories, metrics,
traces, eval runs, knowledge, and the rest of `BaseDb`'s surface —
is inherited unchanged from agno's `JsonDb` and lives on disk at the
path the embedder gives it. Those tables are cross-session by
design (a user's memories span many conversations), so they must
not version with a branch. The line is the same one the workspace
draws everywhere: session state versions, world state does not.

Subclassing `JsonDb` rather than implementing `BaseDb` from scratch
is deliberate. `BaseDb` is roughly 150 abstract methods; the sessions
table is seven of them, and agno 3's run methods (above, with
`upsert_run`) five more. Overriding those public methods is the whole
exposure to agno churn.

## Values

Run dicts and the session dict are stored as the JSON-shaped dicts
agno hands over — no pickling of agno objects, so a kvgit tree never
depends on agno's class layout, and the exporter story (dump a
branch to plain files) stays trivial. `AgentSession.from_dict` /
`RunOutput.from_dict` rebuild the objects on read.

Two things change on the way in. The messages compaction inserted are
dropped (above). And a call through nontainer's toolkit that failed (a
non-zero exit, python that raised) is flagged `tool_call_error` on its
tool message and its `tools` entry, which agno sets only when the tool
function itself raises; a flag once stored is kept on later writes.
That is what lets a trace (`AgnoTraces`) count those failures.

## The commit trigger

The two commit modes are the toolkit's own. A session db changes only
what fires the per-turn commit.

`WorkspaceTools(commit="turn")` means one commit per turn. Without a
session db, that commit comes from the `end_turn` post hook. With a
`KvgitSessionDb` on the same workspace (`session_db=db`) it comes from
the db instead: `upsert_session` writes its keys and then, if the
upsert added or changed a run, commits them, with `info={"tool":
"turn", "runs": {run_id: status}}` naming the runs that write changed,
each with agno's status (`"COMPLETED"`, or `"RUNNING"` for a run agno
checkpointed mid-run with `checkpoint="tool-batch"`, agno 3, which a
later commit names again when it ends). A run agno hands back
unchanged is not written again, so it is not named: finding the commit
that landed a run means walking the history for the first commit that
names it. The post hook becomes a no-op on such a workspace, so wiring
it stays harmless.

So the turn's files, cache, and conversation land in one
commit, and the commit happens at the moment agno persists the run.

Both are `ws.commit()` — everything uncommitted, which is what a
durability point has to mean. An agent that left a ws-git composition
open across the turn boundary keeps it anyway: ws-git measures against
the agent's own last commit, so a turn commit leaves its staged set
staged and its work in progress modified. A commit that read the index
to decide its scope would have done the opposite, committing the
agent's staged files and leaving the conversation behind.

Why the db and not the hook: in agno's sync run loop, post hooks
execute before the session is persisted. A hook-driven commit would
capture the turn's files but not its conversation, and the
conversation would ride into the *next* turn's first commit — which
is exactly the files-versus-memory divergence this design exists to
remove. Anchoring the commit to the persist makes agno's internal
ordering irrelevant: whenever agno writes the run, that is when the
turn is done.

agno may also upsert the session before the first run (creating the
record). That write carries no run, so it does not commit; it is
staged and rides into the turn's commit.

One commit per turn keeps the "a commit is a turn" invariant that
`ws.checkout(commit)` and `ws.log()` lean on, and it costs nothing
when the db is the trigger.

Under `commit="call"` every mutating tool call still commits,
and the db commits its own trailing write, so the head at the next
user message includes the conversation.

**Under a turn** (`ws.turn`, see [the turn](api/conversation.md#nontainerturns--the-turn-and-what-it-streams)),
the db commits nothing: its writes stay staged and the turn's end lands
them in one commit, stamped `{"tool": "turn", "runs": {run_id:
status}}` with the turn's status (`completed`, `cancelled`,
`interrupted`, `failed`) rather than agno's. Keeping an aborted run
with `keep_aborted_run` is then part of that same commit, where on its
own it lands a second one; `finish_turn` does both. Management writes
(a delete or a rename) made while a turn is open ride its commit too.

## Rewind

`ws.checkout(commit)` rewinds the run keys with everything else.
agno reads the session from the db at the start of every run
(`Agent.cache_session` defaults to `False`), so the next run sees
the rewound conversation with no invalidation step.

The rewind is a *restore commit*, not a rewind of the branch: the
checkout writes the target's state — files, `cache` and the run
keys together — and commits it, so the turns it stepped off are still
in `ws.log()` and checking out the commit it stepped off puts the
conversation back. What the reader sees is rewound; what the store
holds is everything that ever happened.

A fork can rewind past the point it was forked: its history begins
with its parent's commits, so restoring one restores a conversation
that names the parent. The checkout rebinds it to the fork in the same
commit, keeping the fork's lineage, so the session stays the fork's
and its next turn writes as it would anywhere else.

`cache_session=True` would break this: agno keeps the loaded session
object in memory across runs, so after a restore it would append to
the stale, pre-rewind run list and write the rewound turns back.

The db catches that. agno's upsert hands over the session's run
list, so the db checks that everything before the turn's new run is
a contiguous tail of the branch's `run_ids`. When the incoming list
carries runs the branch does not hold, the in-memory session is
stale, and the upsert raises with a message naming `cache_session`.
Nothing is written. The same guard catches any other path that would
write a conversation the branch's history does not lead to.

A conversation that already exists elsewhere — a session being moved
out of another agno db — is not one new run either. `seed(session)`
imports a whole session into a branch that holds no runs and commits
it; it refuses a branch that holds any, so the guard above keeps its
meaning everywhere a conversation is live. The session and its runs
land under the branch's own id, whatever id they carried at the
source, so an agent opened on `session_id=ws.session` finds them.

A tail rather than the whole list because agno 3.x reads the session
with a run limit and writes back only the most recent runs plus the
new one. The branch keeps its full list on such a write; a limited
read never shortens history.

A crash mid-turn loses the staged conversation and the staged files
together. That is the correct outcome: both or neither.

## Fork

Forking is a **workspace verb**, not an agno one:

```python
from nontainer.adapters.agno_db import fork_session

child = fork_session(ws, "what-if", conversation="inherit")  # or "fresh"
```

which does `ws.fork(name)`. A fork that carries the conversation
rebinds the index as it takes it: the index names `name` and records
the session the conversation came from, and the db reads those back
as `session_id` and `session_data["forked_from_session_id"]`, where
agno keeps fork lineage, so agno's own readers find it and it rides
along on every later upsert. That rebinding is written in a commit of
the fork's own, so the fork's head is consistent. A branch holds one
session's conversation, and the fork is a new session; drive it with
an agent whose `session_id` is the fork name. With
`conversation="fresh"` the run keys are deleted, with compaction's
folds over them, and `run_ids` cleared, giving a clean chat over the
forked files under a session the db can write to. Run ids are left as
they are: agno mints fresh ones on its own fork only to avoid
collisions inside a shared db, and branches never share one.

agno's `Agent.fork_session` cannot be used over a per-branch db. It
deep-copies every run into a *new session id through the same db*,
which assumes one db holding many sessions. The single-session
guard above turns that into a `NotSupportedError` whose message
names `fork_session(ws, ...)`. Over the store-level db below it
works, because the store can create the branch.

`fork_session(ws, name, at=commit)` branches from any earlier commit of
the session, with the files and the conversation as they were there,
without rewinding the session itself.

kvgit refuses to fork a branch with staged changes, so fork between
turns; in per-turn mode that is exactly when the workspace is clean.

## The store-level db

A `KvgitSessionDb` is a view over one branch, which is the right
building block and a narrower object than agno expects a db to be.
`KvgitStoreDb` covers a versioned store. Pass the embedder's `Store`
(or its path) and its `open(session_id) -> Workspace`. With a custom
[`StoreProvider`](extending.md#storeprovider), the db discovers sessions
through `heads()` and reads their conversation keys through `snapshot(ref)`.

```python
from nontainer.adapters.agno_db import KvgitStoreDb

db = KvgitStoreDb(store, open=registry.open, db_path="/var/agno")
ws = registry.open("chat-42")
tk = WorkspaceTools(ws, commit="turn", session_db=db)
agent = Agent(model=..., db=db, session_id="chat-42", tools=[tk])
```

`open` must hand back the *live* workspace for a session that is
open — the one its toolkit writes through, since a second
`Workspace` over the same branch would split a turn across two
staging buffers — and resume or create the branch for one that is
not. The toolkit checks this through the db's `owns(workspace)`.
Every session call is routed to a per-branch view over that
workspace, so the commit trigger and the guards are unchanged. The
store adds:

- **Listing.** `get_sessions` reads every branch's committed head,
  without opening the branch, then filters, sorts and paginates. agno's
  `search_past_sessions` tool and the AgentOS session routers see every
  session in the store; with a store per user, that is the user's
  sessions. A turn in flight in an open session shows once its commit
  lands.
  - Filtering, sorting and the total use a small row per head (session
    id, user, agent, name, created and updated times). Rows are kept by
    session and commit ID, so a later listing reads only
    the branches whose heads have moved since: a turn, a rename, a
    fork, a checkout or a deletion. Nothing has to keep the rows in
    step, and a store written before them needs nothing done.
  - Whole session records are read only for the page returned, at the
    commit its row came from. Their runs are read too, unless agno's
    `include_runs=False` is passed: then `runs` is `None` and no run is
    read.
  - Sessions with equal times are ordered by session id, in either
    direction, so a page boundary between them is stable.
- **agno's own fork.** `Agent.fork_session` writes a session under a
  new id whose `session_data["forked_from_session_id"]` names the
  parent. The store forks the parent's branch (files, cache, in
  one kvgit operation) and seeds agno's copy of the runs into it,
  under agno's fresh run ids. The files are shared by hash; the
  conversation copy is agno's, so it is not. `fork_session(ws, name)`
  remains the O(1) form.
- **Nothing created by a read.** `get_session` for an id with no
  branch returns `None`. A write to such an id opens it through the
  embedder.

`delete_session` clears a branch's conversation and leaves the
branch; a branch's life belongs to the embedder. The inherited
tables at `db_path` are shared by every session, which is what agno
expects of memories and metrics.

A path in place of the `Store` is taken as `Store(path)`, the same
`store=` the embedder passes to `workspace()`, and finds the backend
as that does (on disk, `<path>/kvgit`). Pass the `Store` itself when
it was built with `kv=` or in memory.

## agno assumptions this rides on

CI's `agno-versions` matrix runs the session-db tests on agno 2.1.0,
2.8.5 and 3.0.1, beside the latest release, so a bump re-checks them.

- `BaseDb` session methods and signatures: `get_session`,
  `get_sessions`, `upsert_session`, `upsert_sessions`,
  `delete_session`, `delete_sessions`, `rename_session`. agno 3.x
  also declares `get_tool_results_for_session`, which is its
  offloaded-payload index and not a tool-results view; `JsonDb` does
  not implement it, nothing in agno calls it, and this db inherits
  that not-implemented state rather than answering a different
  question under the same name.
- agno 3's run methods and signatures: `upsert_run` (called right
  after `upsert_session` with the run it stored), `get_run`,
  `get_runs`, `delete_run` and `delete_runs`.
- `AgentSession.to_dict()` emits `runs` as a list of dicts with
  `run_id`; `AgentSession.from_dict` accepts the same. `RunOutput`
  carries `forked_from_session_id`; a forked session carries its
  parent in `session_data["forked_from_session_id"]`, and
  `Agent.fork_session` copies runs under fresh ids into a new
  session id through the same db.
- `Agent.cache_session` defaults to `False`.
- `JsonDb.__init__(db_path=..., session_table=..., ...)` and that
  every non-session table goes through the inherited implementation
  untouched.
- agno's `isinstance(db, BaseDb)` checks pass because the class is a
  `JsonDb`.
- The run loop never compares the loaded record's `session_id`
  against the agent's, and never filters runs by `session_id` on
  read (this is what lets a forked branch carry the parent's run
  dicts unchanged).

## Costs and non-goals

- The index and the record are rewritten every turn. Both are small:
  the run id list, and agno's session metadata.
- Each run is one immutable blob. A run with large tool outputs is a
  large blob, once.
- Concurrency: one agent per workspace, which the workspace's
  single-writer lock already assumes.
- The embedder's own event log or transcript is not addressed here.
  With runs individually addressable it can be a projection of the run
  keys, as the trace files are (`nontainer.traces`, read through
  `AgnoTraces`); it is not required to be.
- The app `db` host object is unaffected. External state has no
  history, on purpose.
- No attempt to version user memories or any cross-session table.
- A per-branch `KvgitSessionDb` lists one session. agno's
  `get_sessions` is its "all of a user's sessions" call, and a view
  over one branch can only answer with that branch. Use
  `KvgitStoreDb` where agno's cross-session features matter.

## Tests

Against a real `Agent` with a scripted model (no LLM key):

- a turn produces exactly one new commit, whose tree contains the
  turn's file writes and one new `__conversation__/runs/<id>` key;
- `ws.checkout(previous_head)` followed by a run yields a
  conversation that does not contain the rewound turn;
- `fork_session(..., conversation="inherit")` produces a branch whose
  session id is the fork's and whose runs equal the parent's at that
  commit; `"fresh"` produces an empty run list over the same files;
- `Agent.fork_session()` over a per-branch db writes nothing (the
  guard raises inside the db; agno logs and swallows it); over the
  store db it forks the parent's branch and seeds the copied runs;
- the store db lists every branch, filters by user, sorts and
  paginates, reads committed heads without opening a workspace, and
  agno's `search_past_sessions` sees the other sessions through it;
- a team session raises `NotSupportedError`;
- an upsert whose prior runs are not the branch's runs (the
  `cache_session=True` shape: restore, then a run from a stale
  in-memory session) raises and writes nothing.
