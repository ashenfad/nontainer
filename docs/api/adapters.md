# Adapters — API reference

Part of the [API reference](../api.md).

## Adapters

### The shared toolset (`nontainer.adapters.tools`)

```python
Toolset(
    workspace: Workspace,
    *,
    tools: "auto" | "terminal" | "split" = "auto",
    apps: AppRuntime | None = None,     # adds test_app
    sessions: SessionRunner | Sessions | None = None,  # adds sessions
    terminal_primer: str | None = None,
    python_primer: str | None = None,
    vision: bool = True,                # False: no view_image, test_app screenshots as paths
    inbox: Inbox | None = None,         # where a helper built from a runner
                                        # puts its answers
)
toolset.tools() -> list[Tool]           # the set, in a stable order
toolset.description(name) -> str
toolset.terminal(command) -> ToolOutput # and file_write, file_edit, view_image,
                                        # run_python, test_app, sessions_action
toolset.test_app(actions, viewport="desktop", bind=None, *, cancelled=None)
                                        # cancelled: the harness's stop check, never
                                        # the model's; an interrupt of ws.runtime stops it too
toolset.lock                            # the fence every call takes (not sessions)
toolset.split, toolset.sessions         # run_python on its own? the delegation helper

@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: Mapping[str, Any]       # JSON Schema for the arguments
    call: Callable[..., ToolOutput]
    async def acall(self, **arguments) -> ToolOutput   # on a worker thread

@dataclass(frozen=True)
class ToolOutput:
    text: str                           # what the model reads
    images: tuple[ToolImage, ...] = ()  # ToolImage(data, format, source)
    written: str | None = None          # the path file_write wrote
    is_error: bool = False              # the call did not do what it was asked
```

The workspace tools, defined once: their names, descriptions, argument
schemas, and what a call does and returns. The agno and MCP adapters
are built on it, and so is any other harness: a loop that takes JSON
Schemas reads `Tool.parameters` and calls `Tool.call` (or `acall` from
an event loop). agno and FastMCP derive a tool's schema from a Python
signature, so each of those adapters keeps a thin typed wrapper per
tool and maps a `ToolOutput` onto its own result shape; a test holds
the toolset's schemas to the parameters, and the required ones, that
agno derives.

`is_error` is for a harness that marks failed calls (an event stream, a
transcript): a failed edit, an unreadable image, a command that exited
non-zero, python that raised, a `test_app` run that was refused, could
not load the app, or had a check fail (`not result.ok`). The model
learns the same from `text`.

`run_python`'s description here does not teach the `ui = {...}`
convention, because that note promises the artifacts display beside the
reply, which only a host that renders them can keep. The agno toolkit
appends `PYTHON_UI_NOTE`; a host that renders artifacts should too. The
result reports the artifacts a call saved either way.

`render.toolkit_instructions(ws, *, split, turn_commits)` is the
standing guidance for a harness that keeps one system prompt: the
one-call-per-turn convention, how the session commits, and the skills
catalog. The agno toolkit's `instructions` are exactly this.

### agno (`nontainer.adapters.agno`, `[agno]` extra)

```python
WorkspaceTools(
    workspace: Workspace,
    *,
    tools: "auto" | "terminal" | "split" = "auto",
    apps: AppRuntime | None = None,     # adds the test_app tool
    sessions: SessionRunner | Sessions | None = None,  # adds the sessions tool;
                                        # a runner's helper is tk.sessions
    commit: "call" | "turn" = "call",
    session_db: KvgitSessionDb | KvgitStoreDb | None = None,  # conversation in the branch
    inbox: Inbox | None = None,         # mid-run notes; tk.inbox otherwise
    terminal_primer: str | None = None, # host guidance → terminal tool
    python_primer: str | None = None,   # host guidance → run_python tool
    vision: bool = True,                # False: no view_image; test_app
                                        # screenshots come back as paths
    **toolkit_kwargs,
)
# commit="turn": one commit per agent turn (the agex model) — wire
# tk.end_turn into Agent(post_hooks=[...]). Crash mid-turn can lose
# the turn's staged work; "call" trades chattier history for max
# durability. Workspace.autocommit is also publicly settable.
# session_db: the db over this same workspace (see below). Naming it
# makes end_turn a no-op — the db commits the turn instead; so does an
# open ws.turn, whose end commits.
```

`"auto"`: plain python env → one `terminal` tool; cache, host objects
or `classes` → split `terminal` + `run_python`. Parallel tool calls
serialize safely (agno `arun()` runs sync tools concurrently on
threads; the workspace's internal lock enforces single-writer, and
the adapter's own lock fences its surrounding work). With `apps=`, `test_app`
returns `ToolResult(content=..., images=[...])` — screenshots as real
images for vision models (paths only under `vision=False`).

**Primers** append embedder guidance to a tool's description — the
place to tell the agent about conventions the core can't infer (e.g.
"`db` is a SQLite store injected via host_objects — use it, not
`cache`, for shared state"). Strict 1-to-1 with the exposed tools:
`terminal_primer` → the `terminal` tool, `python_primer` → the
`run_python` tool. In terminal-only mode there is no `run_python`
tool, so a `python_primer` lands in the `terminal` tool's `python`
section (and warns). Same params on `build_server`.

**The inbox** — notes delivered to a running agent with its tool
results (`tk.inbox`, bound with `tool_hooks=[tk.deliver]`) — is in
[Inbox and wake](inbox.md).

**Two hook spellings** for that delivery, `tk.deliver` and
`tk.adeliver`, because agno has two chains: the sync one skips
a coroutine hook with a warning, and the async one hands a hook a
coroutine `next_func` that a sync hook cannot drive. Match the hook to
the **tool entrypoints**, not to `run()` versus `arun()`. agno picks
the execution path per tool call: a sync entrypoint runs in a thread
via `asyncio.to_thread` *unless* one of the tool hooks is a coroutine
function, in which case the whole call runs inline on the event loop.
So `tk.deliver` is right whenever the tools are sync — which is every
tool `WorkspaceTools` registers — under `arun()` as much as under
`run()`; binding `tk.adeliver` there would hold the event loop for the
length of every tool call, so a cancel could not reach the run and
nothing else on the loop would move. `tk.adeliver` exists for an
embedder that registers its own **async** tools beside the toolkit —
and then it goes on those tools, never on the agent. An agent-level
`tool_hooks` REPLACES every function's own hooks rather than adding to
them, so mixed tools bind per function and leave the agent's list
unset:

```python
tk = WorkspaceTools(ws)
for fn in tk.functions.values():          # the toolkit's tools are sync
    fn.tool_hooks = [tk.deliver]

@tool(tool_hooks=[tk.adeliver])           # an embedder's async tool
async def fetch(url: str) -> str: ...

agent = Agent(model=..., tools=[tk, fetch])   # no tool_hooks= here
```

Both hooks drain the same inbox, so a note rides out with whichever
tool answers next.

**Delegate answers** arrive the same way. The helper the toolkit builds
from a runner is made with `Sessions(..., inbox=tk.inbox)`, so each
answer becomes a `mechanism` note in `tk.inbox` the moment it lands and
rides out with the next tool result: mid-turn, not on the next one. A
`Sessions` you build yourself gets the same delivery by passing
`inbox=tk.inbox`. One built without an inbox still delivers: at each
tool result the delivery hook takes its landed answers
(`Sessions.take()`) as notes. Either way the `sessions` tool's
`result` action reads an answer on demand, and no answer is handed over
twice.

**Retry and cancel.** A failed or stopped run is an interrupt, not a
rollback: the workspace keeps what it wrote. agno's run-level retry
(`Agent(retries=N)`) rebuilds the run from the user message and forgets
the failed attempt's tool calls while their files stay, so with a
workspace set `Agent(retries=0)` and put the retries on the model
(`Model.retries`, default 0) to absorb transient provider errors — it
retries one model call and keeps the turn's tool results.
`tk.begin_turn` (a pre hook, once per attempt) re-queues notes
delivered on a dropped attempt and warns once when agno restarts a
run. So a woken turn that opens with `turn.opening()` settles those
notes (`tk.inbox.settle()`) before the run starts: they are the run's
own message, which a retry keeps, and `begin_turn` would otherwise put
them back in the queue. `tk.end_turn` settles the notes — whether or not a `session_db`
owns the commit. agno stops a cancelled run between steps and never
interrupts a tool, so `test_app` asks for itself: it stops when the
run that made the call is cancelled (`Agent.cancel_run`) or the
workspace's runtime is interrupted. `run_cancelled(fc)` returns that
check (or `None` when there is no telling), for an embedder's own long
tool that takes agno's `FunctionCall`.

agno's history skips a run whose status is error or cancelled, so the
model forgets a turn whose files are still there. After such a run —
once any in-place resume has been tried, since this marks the run
completed — call `keep_aborted_run(agent.db, session_id, run_id, note)`
(`nontainer.adapters.agno`): it closes the run with `[turn aborted
early: {note} — …]` and marks it completed, on agno 2's inline runs and
agno 3's runs table alike. agno runs no post hook for a **cancelled**
run, so an embedder that keeps a cancelled run's messages (the model
did see the notes) should also call `tk.inbox.settle()` in its cancel
path; otherwise the next turn re-delivers.

**Under a turn**, all of that is the turn's ending. Open one around
each run, bind agno's run id when the stream reveals it, and end it
with `finish_turn`:

```python
from nontainer.adapters.agno import finish_turn, status_of_error

turn = ws.turn(inbox=tk.inbox)
async for ev in agent.arun(prompt, stream=True, stream_events=True):
    turn.bind(ev.run_id)              # once the run has an id
    ...                               # RunCancelled -> "cancelled"; RunError ->
                                      # status_of_error(ev.error_type)
finish_turn(turn, agent.db, session_id, status, message)
```

`status_of_error` reads agno's `RunError.error_type`: a provider error
(`model_provider_error`, `model_rate_limit_error`) is `"interrupted"`,
which `acontinue_run` can resume in place under
`ws.turn(run_id, resume=True)`; anything else is `"failed"`.
`finish_turn` keeps a cancelled or failed run (best-effort, logged when
it cannot) and ends the turn, so the run, the files and the settled
inbox land in one commit stamped with the status — not two commits
stamped with agno's own `CANCELLED`/`ERROR`. The settle does not
depend on a post hook running, which a streamed run on agno 2.1 never
does.

**A tool call's outcome.** `ToolEnded.is_error` says a call did not
come out as asked: a non-zero exit, python that raised, an edit that
missed. agno's own `tool_call_error` says only that the function
raised, and nontainer's tools never raise, so a harness that streams
agno's events reads the outcome with `tool_failed(ws, ev.tool)` when a
`ToolCallCompleted` arrives: agno's flag, or the outcome the toolkit
logged under the call's id and tool name. Read it as the event arrives,
not later: the log keeps a run's calls until the run is stored, and a
model may reuse a call id in its next reply.

**Refusing a call.** An embedder that turns a call away before it runs
(a capacity limit, a policy) raises from its tool hook instead of
returning text, because returned text is a success in agno's record
and reads as a result to the model. `refuse(ws, reason, message="", *,
retry_after=None)` raises `ToolRefused`, and agno records the call as
failed under its own id, with its started and completed events:

```python
from nontainer.adapters.agno import refuse, tool_outcome, tool_refusal

def gate(function_name, function, arguments):
    if not slots.acquire(blocking=False):
        refuse(ws, "busy", "every sandbox slot is in use", retry_after=30)
    try:
        return function(**arguments)
    finally:
        slots.release()

agent = Agent(model=..., tools=[tk], tool_hooks=[tk.deliver, gate])
```

The model reads `not run: the call was refused before it started (every
sandbox slot is in use); nothing changed, so make the same call again
after 30 seconds`. A model told only that a call failed tends to change
approach rather than wait. agno sets `tool_call_error` on the tool
message, the `ToolExecution` and the stored run, but passes no error
flag on to the provider, so the text is all the model gets. Nor does
`ToolResult.metadata` carry anything: agno never copies it into the
message, the event or the stored run.

`tool_failed` is true for a refused call. `tool_outcome(ws, ev.tool)`
says `"refused"`, `"failed"` or `"ok"`, and `tool_refusal(ws, ev.tool)`
gives back the `ToolRefused` with its `reason`, `message` and
`retry_after`. Read both as the event arrives, as `tool_failed` is.
Only the toolkit's own tools are logged as refused: a refused call of
another tool reaches the model and agno's flag the same way, and reads
as `"failed"`. agno hands a tool hook no `FunctionCall`, so `refuse`
finds the call on the stack and must run inside it, in a tool hook or
the tool itself. agno's traceback for a refusal is dropped from its
log, and its one-line warning stays.

**Under the conformance corpus.**
`nontainer.adapters.agno_conformance.AgnoHarness` drives this adapter
the way this section tells an embedder to, and
`nontainer.adapters.corpus_delegates.CorpusDelegates` runs a
scenario's delegates; see
[extending.md](../extending.md#a-harness--the-loop-that-drives-a-session).

**The artifacts note (`run_python`).** The `ui = {...}` convention
materializes namespace values into `/ui/` files (spec formats > pixels >
html), then appends a single model-facing line to the tool result:

```
[ui artifacts: name -> /ui/name.plotly.json, other -> /ui/other.png]
```

The agent reads it to embed `![name](/ui/...)` in its reply; unreferenced
artifacts display after the prose.

The set that renders is closed: a plotly figure (the object or its spec
dict), a pandas DataFrame, a matplotlib figure, an image, or a list of
card rows — plus a string naming a workspace file the agent saved
itself, which is a pointer to an artifact rather than a value to
render. **Everything else is data, not an artifact**: a dict, a list of
other things, a number, a loose string. No file is written, and the
value earns a `ui_problems` note naming its shape and the shapes that
do render. Writing one anyway told the agent a rendering had happened,
and it went on to cite the path in its prose. A renderer inside the set
that raises earns a note too, naming the value and the error.

The `[ui artifacts: ...]` line is a **public, round-trippable
contract** — harnesses parse tool results with `parse_artifacts_note`,
never a private regex:

```python
from nontainer import artifact_kind
from nontainer.adapters.render import artifacts_note, parse_artifacts_note

parse_artifacts_note(tool_result)  # -> [(name, path), ...], [] if no note
artifact_kind("/ui/x.plotly.json")  # -> "plotly"
```

Grammar: `name " -> " path`, segments joined by `", "`, wrapped in
`[ui artifacts: ...]`. Names are **sanitized** (`[\w.-]+`, matching the
filename rule) so `", "`/`" -> "` never occur inside a name — that keeps
the parse unambiguous even when the note rides mid-string (it is appended
after the render output and before any `[ui note: ...]` problem lines).
`artifact_kind(path)` maps a suffix to its render kind
(`plotly`/`table`/`cards`/`image`/`html`/`json`/`text`/`binary`) — the
single source of truth mirroring studio's `Artifact.svelte` dispatch;
compound spec suffixes win over the bare `.json` floor.

**`ArtifactPath` (`nontainer.ArtifactPath`).** Values that cannot cross
as data — a plotly figure, a DataFrame, a matplotlib figure, a PIL
image — are written to `<root>/ui/<name>.<ext>` by `run_python` itself,
and the binding becomes an `ArtifactPath`:

```python
r.namespace["ui"]["chart"]        # ArtifactPath('/workspace/ui/chart.table.json',
                                  #              kind='table')
r.namespace["ui"]["note"]         # 'top three'   -- plain data untouched
```

A `str` subclass, so knowing the type is optional: an embedder that has
never heard of it still gets a working absolute path (it compares,
joins and serializes as one). One that cares uses
`isinstance(v, ArtifactPath)`, which a bare path string could not
answer — agents put ordinary strings in `ui` too. `.kind` is **derived**
from the suffix via `artifact_kind`, never stored, so it cannot
disagree with the path.

`ws.files.read_artifact(path) -> bytes | None` fetches one. It returns
`None` rather than raising when the file is unreadable, which is
exactly the `read_bytes` contract `turn_to_a2ui` documents — the
obvious `lambda p: ws.files.fs.read(p)` raises `FileNotFoundError` and breaks
the envelope's never-raises guarantee mid-stream:

```python
turn_to_a2ui(prose, artifacts, ws.files.read_artifact, file_url, surface_id=sid)
```

The components are the A2UI basic catalog's plus nontainer's own
extension types (`Chart`, `Stat`, `Callout`, `Table`), declared in
[`docs/a2ui/catalog.json`](../a2ui/catalog.json), whose URL is
`nontainer.adapters.a2ui.NONTAINER_CATALOG`. `Chart` is always emitted;
the other three only on a surface whose catalog is
`NONTAINER_CATALOG`, and under any other they degrade to basic
components.

Bytes, not a parsed payload: every consumer here parses for itself
(a2ui degrades on malformed JSON rather than raising), and a typed
loader would invite reading an artifact as the original object — which
a `head(200)` table cannot honour. Use `ArtifactPath.kind` to decide
how to interpret them.

Because this lives in `run_python` rather than an adapter, it is the
same on every executor: a VM guest serializes the object where it lives
and sends a claim home, the in-process path serializes it here, and
both produce the same binding, the same file, and the same
`ui_problems` when the 8MB cap is hit.

### agno sessions (`nontainer.adapters.agno_db`, `[agno]` extra)

The agent's conversation stored in the workspace branch, so one commit
holds the turn's files, `cache`, cwd **and** memory — `ws.checkout(commit)`
restores all four, `fork_session()` branches all four.

```python
from nontainer.adapters.agno_db import KvgitSessionDb, fork_session

ws = workspace("chat-42")
db = KvgitSessionDb(ws, db_path="/var/agno")  # db_path: inherited tables
tk = WorkspaceTools(ws, commit="turn", session_db=db)
agent = Agent(model=..., db=db, session_id=ws.session, tools=[tk],
              post_hooks=[tk.end_turn])
```

The db stores the conversation; sending it to the model is agno's
`add_history_to_context=True`. Set `num_history_runs` with it: left
unset, agno sends only the last three runs, so the agent forgets the
start of the conversation, and the prompt's prefix changes every run,
which defeats the prompt cache. `sys.maxsize` sends them all, and
[compaction](../compaction.md) keeps that inside the context window.

`KvgitSessionDb` is an agno `JsonDb` whose **sessions table** lives in
the branch:

| key | value |
|---|---|
| `__conversation__/index` | core's index: harness `"agno"`, the session, ordered run ids, lineage |
| `__conversation__/record` | session dict minus runs (and minus `run_ids`, which the index holds) |
| `__conversation__/runs/<run_id>` | one run dict each |

A session written before the plane was neutral holds `__agno__/session`
and `__agno__/runs/<run_id>` instead; it reads the same and moves to
`__conversation__/` on its next write (see
[agno-sessions.md](../agno-sessions.md#where-the-session-goes)).

One key per run so kvgit shares every earlier run by hash; values are
the JSON-shaped dicts agno hands over, never pickled agno objects.
Every other `BaseDb` table (memories, metrics, traces, evals,
knowledge) is inherited unchanged and writes to `db_path`: those are
cross-session and must not version with one branch.

**The commit trigger.** `upsert_session` writes its keys and then, when
the upsert added or changed a run, commits with `{"tool": "turn",
"runs": {run_id: status}}` — so the commit happens at the moment agno
persists the run, and names the runs that write changed, each with the
status agno gave it: `"COMPLETED"` for a finished run, `"RUNNING"` for
one agno checkpointed mid-run (`checkpoint="tool-batch"`, agno 3), which a
later commit names again when it ends. A run agno hands back unchanged
is not written again, so it is not named: reading a history for the
commit that landed a run is a walk for the first one that names it. This is
why `session_db=` exists: agno runs post hooks *before* it persists the
session, so `tk.end_turn` would commit the files without the
conversation. With a session db wired, `end_turn` is a no-op and stays
harmless to leave in `post_hooks`. While a turn is open on the
workspace (`ws.turn`), the write is left staged and the turn's end lands
it, stamped with the turn's status rather than agno's.

**One session per workspace.** `get_session` answers only for the
branch's session id, `get_sessions` returns at most one, and an upsert
with any other id raises `NotSupportedError` naming `fork_session` —
which is what stops agno's own `Agent.fork_session` over a per-branch
db (it copies runs into a *new* session id through the *same* db). Note
that agno logs and swallows exceptions from `upsert_session`, so what
the caller sees is that nothing was written. Team and workflow sessions
raise too. For agno's cross-session features, and for agno's own fork,
use `KvgitStoreDb` below.

**Import.** `db.seed(session)` writes a whole `AgentSession` into a
branch that holds no runs yet and commits it — the path for moving an
existing conversation out of another agno db. The session and its runs
land under the branch's own id, whatever id they carried at the source,
so an agent opened on `session_id=ws.session` finds them. It refuses a
branch that already holds runs, which is what keeps the rewind guard
meaningful everywhere else.

**Rewind.** Leave `Agent.cache_session` at its default (`False`): agno
then re-reads the session every run, so a checkout needs no
invalidation.
With it on, an upsert whose prior runs are not a tail of the branch's
`run_ids` raises (naming `cache_session`) and writes nothing. A tail,
not the whole list, because agno 3.x reads with a run limit and writes
back only the most recent runs; the branch keeps its full list.

```python
child = fork_session(ws, "what-if", conversation="inherit")  # or "fresh"; at= a commit
```

Returns the forked `Workspace`. The fork's record carries
`session_id = name` and `session_data["forked_from_session_id"]
= <parent>` (where agno keeps fork lineage), written in a commit of
the fork's own, so its head is consistent — `ws.fork` rebinds a
conversation it carries. Drive it with an agent whose `session_id` is
the fork name. `"fresh"` drops the run keys (and compaction's folds
over them) and empties `run_ids`, leaving the record: a clean chat over the forked files, under a
session the db can write to. `at=` branches from an earlier commit of
this session, files and conversation as they stood there, without
rewinding this session to get there.

Driving the fork is the same three constructions over the child:

```python
db2 = KvgitSessionDb(child, db_path="/var/agno")
tk2 = WorkspaceTools(child, commit="turn", session_db=db2)
agent2 = Agent(model=..., db=db2, session_id=child.session, tools=[tk2])
```

kvgit refuses to fork a branch with staged changes, so fork between
turns; in per-turn mode that is exactly when the workspace is clean.

#### `KvgitStoreDb` — one db per store, a branch per session

```python
from nontainer.adapters.agno_db import KvgitStoreDb

db = KvgitStoreDb(
    store,                      # the embedder's nontainer Store (or its path)
    open=registry.open,         # session_id -> the LIVE Workspace
    db_path="/var/agno",        # inherited tables, shared by all sessions
)
ws = registry.open("chat-42")
tk = WorkspaceTools(ws, commit="turn", session_db=db)
agent = Agent(model=..., db=db, session_id="chat-42", tools=[tk])
```

The agno-shaped face over the per-branch view: every session call is
routed to a `KvgitSessionDb` over the workspace `open` returns, so the
commit trigger and the guards are the same. `open` must return the
live workspace for an open session (the one its toolkit writes through)
and resume or create the branch otherwise; `WorkspaceTools` checks that
through `db.owns(workspace)`.

What the store adds: `get_sessions` lists every branch (committed heads,
read without opening; filters, `sort_by` `created_at`/`updated_at`
with ties by session id, `limit`/`page`; records loaded for the
returned page only, and their runs unless `include_runs=False`; a
small row per head, kept by commit hash, is what the filters and the
count read, so only heads that moved since the last listing are read
again), so
`search_past_sessions` and the AgentOS routers see the store's
sessions. `Agent.fork_session` works: a new id carrying
`session_data["forked_from_session_id"]` forks the parent's branch and
seeds agno's re-keyed copy of the runs — files shared by hash, the
conversation copy not. `get_session` for an unknown id returns `None`
and creates nothing. `delete_session` clears the conversation and
leaves the branch to the embedder (`Store.delete`).

This db is store-shaped already: its two arguments are a `Store` (or
its path) and an `open(session_id) -> Workspace`, which is exactly the
store and a `Store.open` the embedder wraps. The wrapper is the
embedder's because `open` must hand back the *live* workspace for a
session already open — a second `Workspace` over the same branch would
split the turn across two staging buffers — and only the embedder
knows which ones it is holding.

### agno traces (`nontainer.adapters.agno_traces`, no extra)

```python
AgnoTraces().read(body) -> TraceRun    # one stored agno RunOutput dict, in the neutral shape
```

The [trace source](conversation.md#nontainertraces--a-conversation-rendered-as-files)
for conversations `KvgitSessionDb` wrote, registered under the harness
name their index carries, `"agno"`:
`Store(..., traces={"agno": AgnoTraces()})`. It parses the stored dict
alone, so reading an agno session's trace needs no agno install.

- **Status** in core's words: `ERROR` is `failed`, `PENDING` is
  `running`, and a status with no counterpart is lowercased.
- **Times**: `created_at` starts the run; `created_at` plus
  `metrics.duration` ends it.
- **Tokens** from `metrics`. agno counts all five and drops zeros when
  it stores them, so with `metrics` present a missing count is 0.
- **The system prompt** is the run's first `system` message.
- **Events** follow `messages`, leaving out any replayed from history.
  An assistant message gives its reasoning, then its text, then one tool
  event per call. A call's result is the matching `tool` message among
  those right after it, since call ids repeat across a run.
- **Errors** are the stored `tool_call_error`. agno sets it when a tool
  function fails. nontainer's tools return normally and say in their
  text that a call failed, so `WorkspaceTools` logs each call's outcome
  by call id and `KvgitSessionDb` sets the flag on a failed call's
  stored message. agno never sends the flag to a model.

### agno compaction (`nontainer.adapters.agno_compaction`, `[agno]` extra, agno 2.5+)

`CompactingCompression(ws, policy, *, on_fold=None, summary_model=None)`
is an agno `CompressionManager` that keeps a long conversation inside
the context window. Pass it as the agent's `compression_manager`, with
`add_history_to_context=True` and `num_history_runs=sys.maxsize`.
Before every model call it splices the fold in force over the earlier
runs; once a request reaches `policy.budget` tokens it folds every
earlier run into one summary, records it in the workspace, and calls
`on_fold(fold)`. The run in progress is never folded. It compresses no
tool result, and a failure inside it is logged, never raised into the
agent's call.

The harness-neutral half is `nontainer.compaction`:
`Policy(budget, window=None)`, the `Fold` record, `record(ws, fold)`
(staged for the turn's commit), `folds(ws)` (oldest first) and
`in_force(ws_or_folds, message_ids)`. nontainer keeps the record and
its rules; how and when to fold is each loop's. The design, what agno behaviour
it rides on, and its limits (one run longer than the window still
fails) are in [compaction.md](../compaction.md).

### MCP (`nontainer.adapters.mcp`, `[mcp]` extra)

```python
build_server(workspace, *, tools="auto", apps=None, sessions=None,
             name="nontainer", terminal_primer=None,
             python_primer=None) -> FastMCP
```

CLI: `python -m nontainer.adapters.mcp --session S [--store DIR]
[--backend kvgit] [--tools auto|terminal|split] [--no-cache]
[--module NAME ...] [--apps] [--mount POINT=DIR[:rw] ...]` (stdio
transport). `--apps` enables the apps loop — a `test_app` tool
(screenshots return as MCP image content; needs the `[apps]` extra +
`playwright install chromium`, checked lazily at first `test_app`),
plus the `ws-curl` terminal builtin on executors that support injected
commands, or ferry `ws-*` verbs into guests (see `ws.runtime.supports_commands`
and `ws.runtime.supports_ws_verbs` under Introspection). `--mount /data=~/datasets`
exposes a host directory inside the workspace (read-only unless
`:rw`) — the inbound channel for real files, no base64 games.
`build_server` for anything the flags don't cover (module grants with
network/host-fs, host objects, primers).

**Failed calls.** Every tool returns a `CallToolResult` whose `isError`
is the call's `ToolOutput.is_error`: a non-zero exit, a failed edit, an
unreadable image, a `test_app` run that did not pass. A failed call
keeps its images, so a failed `test_app` still shows the page. The text
tools keep the output schema they advertise (`{"result": string}`) and
carry it as `structuredContent`, failed or not. FastMCP's in-process
`server.call_tool(...)` returns the same `CallToolResult`; read
`.content`.

Every tool body runs on a worker thread, so a long call leaves the
server's event loop free for pings and other requests; calls on one
workspace still take its lock in turn. A request the client cancels
stops a `test_app` run, and the cancellation waits for the run to
return. The server has no inbox: with
`sessions=`, the agent collects a delegate's answer with the tool's
`result` action.

**Artifact channels.** Every server also registers:

- a `view_image` tool (both adapters; not on an agno toolkit built with
  `vision=False`): the agent views a workspace
  image — a saved plot, a chart — returned as real image content for
  vision models (png/jpeg/gif/webp, 10MB cap).
- MCP **resources** (MCP adapter): any workspace file is readable as
  `workspace://{path}` — text files as text, binary as blob — and
  `workspace://-/tree` lists all paths. Tools are the agent's hands;
  resources are the client's window into the artifacts it produced
  (datasets out, plots out, zips out). `file_write` results carry a
  ground-truth `ResourceLink` to the written file, and the tool
  descriptions coach the agent to mention `workspace://` URIs when it
  produces an artifact for the user.

