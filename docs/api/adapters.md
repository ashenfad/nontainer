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
    sessions: SessionRunner | Sessions | None = None,
    sessions_interface: "tool" | "terminal" = "tool",
    session_directory: SessionDirectory | None = None,
    send_to: Iterable[str] | Callable[[], Iterable[str]] | None = None,
    wake_peer: WakePeer | None = None,  # lets send start a turn
    terminal_primer: str | None = None,
    python_primer: str | None = None,
    vision: bool = True,                # False: no view_image (test_app's output
                                        # still carries its captures, for the host)
    inbox: Inbox | None = None,         # where the person's notes wait: the
                                        # helper's, else the attached table's,
                                        # else (when one is needed) ws.inbox()
    calls: "in_place" | "fork" = "in_place",  # fork: terminal, run_python and
                                        # test_app run on a fork, landed when
                                        # they end
    detach: bool | float | None = None, # with fork, unless False (or the
                                        # table tells another inbox): a call
                                        # comes back as a stand-in once a
                                        # principal note has waited
                                        # DETACH_GRACE (1.5) seconds, or the
                                        # number given
    wait_limit: float | None = WAIT_LIMIT,  # the longest a sessions ask with
                                        # wait=true waits (600 s; None: no limit)
    wakes: bool = False,                # True: a note wakes an idle agent, so
                                        # stand-ins and unwaited delegates say
                                        # to end the turn (needs an inbox)
)
toolset.tools() -> list[Tool]           # the set, in a stable order
toolset.description(name) -> str
toolset.terminal(command, cwd=None, *, cancelled=None) -> ToolOutput
                                        # and file_write, file_edit, view_image,
                                        # run_python(code, cwd=None), test_app,
                                        # sessions_action
toolset.test_app(actions, viewport="desktop", bind=None, log=False, *, cancelled=None)
                                        # images: the run's captures, in order;
                                        # log: the run's whole log in the text;
                                        # cancelled: the harness's stop check, never
                                        # the model's; an interrupt of ws.runtime stops it too
toolset.sessions_action(action, task="", name="", paths=None, inherit="",
                        fork_from="", resume="", wait=False, *, cancelled=None)
                                        # cancelled: as test_app's, for a wait
toolset.lock                            # the fence every call takes (not sessions)
toolset.split, toolset.sessions         # run_python on its own? the delegation helper
toolset.call_table                      # the table attached to ws: the helper's,
                                        # else one already attached
                                        # (store.calls(session).attach(ws)),
                                        # else one in memory (ws-ps reads it)
toolset.detach, toolset.inbox           # the grace window (None: never), the inbox
toolset.wait_limit, toolset.wakes       # the longest a sessions wait lasts; wakes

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
    images: tuple[ToolImage, ...] = ()  # ToolImage(data, format, source=None)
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

**Every `terminal` and `run_python` call starts at the workspace root**,
or in the directory its `cwd` argument names, and a `cd` in it lasts for
that call only (`ws.terminal(cwd=)`). A call that ends somewhere else
says so in its result: the next one starts at the root again unless it
passes `cwd`.

`run_python`'s description here does not teach the `ui = {...}`
convention, because that note promises the artifacts display beside the
reply, which only a host that renders them can keep. The agno toolkit
appends `PYTHON_UI_NOTE`; a host that renders artifacts should too. The
result reports the artifacts a call saved either way.

**Forked calls** (`calls="fork"`, `nontainer.calls`). Each `terminal`
and `run_python` call, and each `test_app` run (below), runs in a
scratch session at the workspace's head
(`Store.scratch`: files, cache, the agent's ws-git state and a
narrowed view as the commit holds them), and its change lands on the
workspace as one commit under the call's own tool (`ws.land`). The log,
`ws-git status` and the result read as they would had the call run in
place, but the workspace's lock is held only to start and to land the
call, so a turn's end, a delegate's land or a host-side write is not
waited out behind it. The scratch session is closed and deleted off the
call's path; the next forked call and `ws.close()` wait for it.

- A change that no longer applies when the call ends (the workspace
  changed the same file or cache key meanwhile) is not applied: the
  result says so and names the scratch session that keeps it, and is
  marked `is_error`. A change to other paths lands onto the moved head.
- Writes the workspace holds uncommitted when a call starts or lands (a
  request a host's preview served, a raw write through `ws.files.fs`)
  are committed first, under `{"tool": "fork", "call": tool}` at the
  start and `{"tool": "land", "call": tool}` at the land. The call sees
  them, and they keep its change off only by touching the same file or
  cache key. Writes the call leaves uncommitted on its fork (an app
  request served there commits nothing itself) are part of its change.
- `ws.runtime.interrupt()` does not reach the forked call, which runs
  in its scratch session's runtime and may be an earlier turn's, left
  running in the background: killing its row (`CallTable.kill`, below)
  stops it. `ws.drain()` drains its runtime with the workspace's, as it does a finished call's
  whose processes were still ending (a supervised tree's grace) when it
  returned. `ws.close()` waits for it to
  land, as it waits out a call running in place. The workspace's lock is
  not held while it runs, so a host must not take a free lock to mean no
  call is in flight.
- On `DudExecutor` each scratch session takes a VM from dud's pool. When
  the call lands onto a workspace still where the call started, the
  machine parks under the landed commit, so the next call resumes it
  without pushing the tree.
- Runs in place instead: a workspace that can't land a fork's change
  (unversioned, no `caps.land`, not opened through a `Store`, frozen),
  one whose calls don't commit (`autocommit` off, agno's
  `commit="turn"`), one with trees attached (`ws.files.attach`, `ws-git
  worktree add`), which belong to the open workspace and not to its
  commit, and a terminal script naming a command registered with
  [`in_place=True`](runtime.md). This includes `ws-git`, whose index
  and graph live in the workspace's own bookkeeping.
- The whole script runs in place, including pipelines and compound
  commands. Matching looks for the literal name bounded by the start
  or end of the script or characters outside letters, digits, underscore
  and hyphen. Quoted text and comments can match. Names assembled by
  expansion or invoked from another file can be missed. A `ws-git`
  reached indirectly inside a forked call refuses and says to run it
  as a command of its own.

```python
from nontainer.calls import run_forked, land_call, unforkable, Landing, names_ws_git

unforkable(ws) -> str | None            # why calls can't fork here, or None
run_forked(ws, tool, call, *, live=None) -> (result, Landing)
                                        # call(scratch_ws) on a scratch session at
                                        # ws's head, landed under {"tool": tool}
run_in_place(ws, call, *, live=None) -> result   # the same call on ws itself
land_call(ws, tool, base, theirs, *, live, info=None, expect_head=None) -> Landing
                                        # publish a change made elsewhere as the
                                        # call's result: claim, then a strict land
Landing(commit, held, reason, conflicts, killed)
                                        # .landed: on the workspace, or no change
```

**The call table and `ws-ps`** (`nontainer.calltable`). Every
`terminal`, `run_python` and `test_app` call the toolset runs, and
every run of a delegate ([sessions](../sessions.md#the-call-table)), is
a row in the table attached to the workspace (`toolset.call_table`): `t1`, `t2` and on, the tool, the first line of the
command (a `test_app` run's is a line naming its actions, `click #add,
screenshot`), when it started and ended, what became of it, and the result
the agent read. Beside the rows it keeps a record of each delegate's
child (`Child`), changed with them in the same step, so the table is
the session's record of its calls and of the delegates they made, and
anyone holding the store can read both (`store.calls(session)`). The
workspace's `ws-ps` verb reads it, and a host's stop button calls it:

```
ws-ps [-a | -n N]            the last 20 calls, the last N, or all kept
ws-ps kill ID...             stop running calls
ws-ps out ID                 the result read for a call
```

- A killed call is interrupted, and interrupted again until it ends (an
  interrupt touches only code already running). One running on a fork
  lands nothing, so nothing it wrote reaches the workspace; one running
  in place stops as an interrupted call does. Its result says it was
  stopped. A kill is too late once a forked call's change has begun to
  land.
- `ws-ps` needs no workspace lock, and a forked call's `ws-ps` reads the
  table of the workspace it runs for. It won't kill the call running
  it. The toolset's fence runs an agent's calls one at a time,
  so from the agent's own terminal `ws-ps` lists and reads back, and
  stopping is for the host or another process, except for a call that
  was detached (below), which runs beside the agent's later calls.
- In memory by default, the table lasts as long as the toolset.
  `store.calls(session)` builds one on the store's shared state that
  every process opening the session sees and that outlives them:
  another process lists the calls, waits for one, reads its output, and
  its `kill` is a request the process running the call carries out
  within `poll_every`. A running call holds a lease its table renews
  (`beat_every`); a call whose lease lapsed (`orphan_after`) is marked
  `lost` when a table reconciles, and the session's agent is told in a
  note in its shared inbox that names the scratch session holding the
  call's work. Reading changes nothing: `calls()`, `get()`, `output()`
  and `ws-ps`'s listing show a dead process's call as running until a
  reconcile finds it (`ws-ps` adds how long it has gone without a beat). A table reconciles when it starts a call, kills or
  waits for one, sweeps, and on its watcher's beat; a host calls
  `table.reconcile()` to hear about calls nobody here runs (opening a
  session after a restart, say). A forked call
  claims its landing in the same compare-and-swap that checks it still
  holds its lease: one found lost before the claim lands nothing and
  keeps its scratch session (a table that finds its own running call
  lost stops it, and what it did until then is kept the same way), and
  a loss found after it says the change
  may have landed, and gives way to the owner's own record of the end.
  A kill is too late once the landing is claimed.
  Each change is a compare-and-swap on one key: about 1 ms a call in
  place on a disk store, 2 to 4 ms forked.
- **Stopping a turn's calls** (`table.cancel`). Each call the toolset
  runs in a turn records the turn's scope and run (`Call.scope`,
  `Call.run`; `ws.turns.for_call()`). `cancel(scopes=)` kills the
  running calls started in those turn attempts and closes the scopes: a
  `start` in a closed one raises `ScopeClosed`, and the tool returns
  `NOT_RUN` without running anything, so a tool call on its way when
  the stop came is caught whichever comes first, with no polling. A
  closed scope is forgotten after `orphan_after`. A turn that ends
  cancelled or interrupted does this for its own scope, so a host stops
  a turn by stopping its loop.
  `cancel(..., stop="forked")` closes the scopes as usual but stops only
  the calls running on a fork, for a harness that stops a turn's forked
  calls at once and leaves its delegates' runs to the turn's end.
- **Unsaying** (`table.unsay(runs)`), for an edit that cuts turns
  from the conversation. It selects by run, every attempt of it, and
  closes those calls' scopes. The agent is never told of a call it
  selects: a running one is killed and puts no note when it ends, a
  finished one's note is withdrawn if still pending (from the table's
  inbox; the toolset hands its own to the table it makes), and the row
  is marked `quiet`, which no reconcile tells of and `ws-ps` does not
  list. A kill or a cancel leaves a detached call's end note to say it
  was stopped.
- The `keep` (100) calls that finished last are kept, and every call
  whose work is on a scratch session (`held`, `lost`) until `sweep(idle=)`
  deletes that session, `idle` seconds after the call ended. With an
  inbox, a call whose note is still queued is kept too, until a
  reconcile finds the note settled or withdrawn (`Call.heard`), so an
  unsay can still take it back. The same
  sweep retires idle delegates' branches
  ([sessions.md](../sessions.md#retention-an-idle-ttl-the-embedder-sweeps)).

**`test_app` as a call.** With `calls="fork"` and `apps` an
`AppRuntime` over the workspace, a `test_app` run takes a fork as the
other calls do, and an app runtime over the fork serves it: it tests the
app as it stood when the run started, and the writes its requests make
land when it ends. A kill (`ws-ps kill`, `table.kill`) stops the browser
run and drops those writes; what a handler did to a host object (a
`bind` test store) happened at once and stays. An interrupt of the
workspace's runtime stops it as before. An embedder's own `apps` (one
that forwards runs to a worker) can't be pointed at a fork, so its runs
go in place, still rows in the table.

**A call your own loop runs** (`table.start`). A harness's own tool,
or a coordinator applying what an external worker returned, records
its call with `table.start` and runs it with `run_forked(live=)`, so a
kill and the land agree on which came first. The change is staged on
the call's scratch session, and reaches the workspace only through the
land, which follows the claim: the compare-and-swap that checks the
row for a kill request and marks it landing.

```python
live = table.start("worker", "apply the worker's files", scope=scope, run=run)

def apply(scratch):
    job = worker.submit(...)
    live.on_kill(job.cancel)              # a kill now reaches the worker
    result = job.result()                 # blocks on the worker
    validate(result)                      # raise, and nothing lands
    for path, text in result.files.items():
        scratch.files.write(path, text)   # staged: the workspace doesn't see it yet
    return result

try:
    result, landing = run_forked(ws, "worker", apply, live=live)
except BaseException as e:
    # a kill that stopped the worker raises here too
    state = "killed" if live.killed else "failed"
    live.finish(state, output=f"{type(e).__name__}: {e}", error=True)
    raise
state = "killed" if live.killed else "held" if landing.held else "done"
live.finish(state, output="...", commit=landing.commit, held=landing.held)
```

- A kill before the claim wins: the change is dropped with the scratch
  session (`landing.killed`), and `kill()` returns `True`. Once the
  claim is made, `kill()` returns `False`, too late, and `table.wait(id)`
  returns the row as `finish` records it: `done`, with the commit the
  change landed as. On a shared table (`store.calls(session)`) both are
  changes to the store, so this holds between processes.
- A kill interrupts the scratch session's runtime, which doesn't reach
  host code waiting on a worker. `live.on_kill(hook)` does: register
  it once the work is handed on. The first kill calls it once, on the
  thread that kills (the table's watcher, for another table's
  request), and a call already killed calls it at once, so a kill that
  came first still reaches the work. It hands the stop on without
  waiting for the call to end. A hook that raises is logged; the kill
  stands.
- A coordinator that dies after the claim leaves the row to be found
  lost, still marked landing: the agent is told the change may have
  landed, and the commit tagged `{"tool": "worker"}` says whether it
  did.

**Publishing a result made elsewhere** (`land_call`). When the worker's
result is already a ref, validated against the parent it was dispatched
from, `land_call` publishes it as the call's result without copying it
through a scratch session: the same claim, then a strict
`ws.land(base, theirs, info=, expect_head=)`.

```python
live = table.start("worker", "publish the worker's result", scope=scope, run=run)
try:
    landing = land_call(
        ws, "worker", parent, result_ref,   # the change from parent to result_ref
        live=live,
        info={"op": op_id, "result": result_id},
        expect_head=parent.commit,
    )
except BaseException as e:                 # HeadMoved, LandConflict, CallLost, ...
    live.finish("failed", output=f"{type(e).__name__}: {e}", error=True)
    raise
live.finish("killed" if landing.killed else "done", commit=landing.commit)
```

- What can be checked without writing is checked before the claim, so
  a claim isn't spent on a land bound to fail: `info` names neither
  `tool` nor `landed`, the workspace can land and holds no uncommitted
  writes, both states resolve, and the branch's head is `expect_head`.
- A kill before the claim wins: nothing is written, and the call
  returns `Landing(killed=True)`. After the claim `kill()` returns
  `False`.
- With `expect_head`, a head another process moved after the check
  raises `HeadMoved` after the claim, with nothing written, even when
  the change would apply cleanly. A kill in that window got `False`
  though nothing was published: the claim and the land are two
  compare-and-swaps on two keys.
- The commit carries `{"tool": tool, **info}`. A retry after a crash
  looks for its operation id in `ws.log()` to tell whether the result
  landed.
- A call whose row was found lost before the claim raises `CallLost`,
  with nothing written. It isn't reported as held: a held call's
  session is the sweep's to delete, and here that would be the
  worker's.

**Detaching a call** (`detach=`). With `calls="fork"`, unless
`detach=False` (it needs an inbox, the session's by default, and by
default one the attached table tells too, since an unsay takes a
detached call's end note back from the table's inbox), a `terminal`, `run_python` or
`test_app` call that runs on a fork runs on a thread of its own while
the toolset listens to the inbox. Once a `principal` note (the person the agent works for) has
waited the grace window, the call comes back as a stand-in:

```
[call t3 (run_python: import pandas …) is still running after 41 s. It goes
on in the background, and its result arrives as a note when it ends: don't
assume how it turns out. `ws-ps kill t3` stops it, and then nothing it
changed is applied.]
```

The adapter delivers the note with that result as it delivers any note,
so the agent answers the person at once instead of after the call.

- With nobody speaking nothing changes: every call returns its own
  result. A note that arrives during a call shorter than the grace
  window waits for that call's result, rather than costing the agent a
  round for the call's end later. Only `principal` notes detach a call;
  delegate answers and events wait for the result as before.
- The detached call goes on, and lands its change when it ends as any
  forked call does, or keeps it on its scratch session when it no longer
  applies. Then it puts a `mechanism` note in the inbox, labelled
  `ws-ps` (`inbox.CALLS_LABEL`), saying how the call ended, with its
  result up to `END_INLINE` (2000) characters; `ws-ps out` prints the
  rest. A detached `test_app` run's captures come with the note
  (`Note.images`, labelled `capture 1` and on). The note goes out with
  a later tool result, or wakes the agent once its turn is over
  (`nontainer.wake`, within the wake budget).
- The note goes in before the call's row reads finished, so a host
  that sees the row end finds the note already there. Its id is
  `call-<id>.<owner>` (`calltable.note_id`), which a lost call's note
  shares, put only if absent (`inbox.put(if_absent=True)`): the agent
  hears of a call once, from whichever came first. `Note.call` names
  the row. The row records that the call was detached and whether the
  note went in (`Call.detached`, `Call.noted`); when the put failed,
  the table's next reconcile puts a shorter note from the row.
- The toolset's fence is let go when the stand-in returns, so the calls
  that follow run beside the detached one, each on its own fork. The
  agent's own `ws-ps` can then read and stop it.
- A call that runs in place never detaches. This includes a script naming
  an in-place command such as `ws-git`, a
  `test_app` run through an embedder's own `apps`, and every call on a
  workspace that can't fork. `file_write`, `file_edit`, `view_image` and
  `sessions` run to their end as before, except a `sessions` ask that
  waits (below).
- The terminal, python and test_app descriptions say from the first
  request that
  a call can come back still running, and how `ws-ps` reads and stops
  one, so the tool list and descriptions don't change when a
  call first detaches (which would break the prompt cache).
- Calls of one round run one after another, and the model reads a
  note delivered with the first only once the last ends. So a delivered
  `principal` note counts as waiting until the model is sent it: the
  turn counts what `turn.deliver()` hands back until `turn.sending()`,
  which the loop calls before each model request (the agno toolkit
  does both on the open turn), and the round's next call detaches as it
  would for a queued note.
- **Telling the agent to end its turn** (`wakes=True`). Told only that
  a result arrives later, models sleep or poll for it. For a harness
  that starts a turn when a note lands while the agent is idle
  (`nontainer.wake`), `wakes=True` adds `WAKE_HINT` to the stand-in, the
  detach paragraph of the descriptions, a delegate sent off without a
  wait and a wait that ended early: don't sleep or poll, go on with
  other work or end the turn, and the note wakes the agent.

**A delegate's run is a call.** Each run is a `sessions` row (`ws-ps`
lists it as `<child>: <task>`), recorded in the turn that asked for it:
a stop of that turn stops the run, as it stops the turn's other calls,
and an ask in a turn already stopped returns `NOT_RUN`. `ws-ps kill`
stops it too. A stopped run's answer is discarded, and the agent is
told it was stopped in a note, unless the stop was quiet.

**Peer discovery.** Pass [`session_directory`](../sessions.md#session-directory)
to enable `ws-sessions directory` independently of delegation. The callback
returns an iterable of `SessionPeer` values from `nontainer.adapters.wssessions`.
Pass [`send_to`](../sessions.md#leaving-a-note) to enable `ws-sessions send`, and
`wake_peer` with it to let a note start a turn in an idle session.

**Terminal delegation.** Choose [`sessions_interface="terminal"`](../sessions.md#terminal-delegation)
to expose `ws-sessions` during terminal calls. The harness may pass
`cancelled` to `toolset.terminal` to end a delegate wait.

**Waiting for a delegate.** A `sessions` ask with `wait=true` waits on
the run's row. A kill or a stop of the turn ends the wait with the run.
The wait alone ends before the answer, giving the turn back, when:

- the harness's `cancelled` answers true (the agno toolkit passes its
  run's cancel check, the MCP server a cancelled request's, which is
  how a client's tool-call timeout ends it), or the workspace's runtime
  is interrupted;
- a `principal` note has waited the grace window (`detach`'s, else
  `DETACH_GRACE`). This needs only an inbox: a wait holds no workspace,
  so it needs neither `calls="fork"` nor `detach`. The note stays for
  the adapter to deliver with the result;
- `wait_limit` seconds have passed.

The result then reads as the ask would without a wait, and says why the
wait ended:

```
delegated to lead.sleepy-otter (call t4): survey the repo
[stopped waiting for it after 3.1 s, as a note for you came in.
lead.sleepy-otter goes on working (ws-ps kill t4 stops it), and its answer
arrives as a note when it lands: don't assume what it says.]
```

The delegate goes on, unless the turn then ends stopped (a cancelled or
interrupted turn stops what it asked for), and its answer arrives as it
would have without the wait: a note in the helper's inbox, which
`sessions result` also reads. An answer already there when the wait is
told to stop is returned, and its note withdrawn. `Sessions.ask(wait=)`
on the host API is unchanged.

```python
from nontainer.calltable import CallTable, Call

CallTable(records=None, *, store=None, inbox=None, keep=100,
          beat_every=30.0, orphan_after=300.0, poll_every=0.5)
store.calls(session, **settings) -> CallTable   # shared, outlives the process
table.calls() -> list[Call]             # oldest first; a read, changes nothing
table.get(id) -> Call                   # KeyError: not kept
table.output(id) -> str | None          # the result the agent read, once it ended
table.reconcile()                       # mark lapsed calls lost; tell the agent of
                                        # those, and of detached calls not yet told
table.kill(id) -> bool                  # stop it (a request, for another table's call)
table.cancel(*, scopes=(), stop="all") -> list[str]
                                        # stop turn attempts' calls, refuse later
                                        # starts in them; stop="forked": stop only
                                        # forked calls
table.unsay(runs) -> list[str]          # an edit's cut: stop runs' calls without a
                                        # note, withdraw their notes, unsay children
table.wait(id, timeout=None) -> Call    # still .running if it did not end in time
table.sweep(*, idle, spare=(), min_age=3600) -> list[str]
                                        # delete held and lost calls' sessions and
                                        # idle, unpinned delegates' branches
table.attach(ws)                        # the table ws's ws-ps reads (the toolset does this)
table.children() -> dict[str, Child]    # every delegate's child, by name; a read
table.pin(name, *, pinned=True) -> Child   # spare its branch from the sweep;
                                        # BranchExpired once swept

# for harness and library code
table.start(tool, command, *, fork=None, scope=None, run=None) -> LiveCall
                                        # record a call your own loop runs: run it
                                        # with run_in_place / run_forked (live=),
                                        # then live.finish(state, ...)
live.on_kill(hook)                      # the first kill calls hook, at once if it
                                        # came already: stop what an interrupt
                                        # doesn't reach
live.killed, live.lost                  # whether it was stopped; whether that was
                                        # because another table marked it lost
table.inbox -> Inbox | None
table.lapsed(call, now=None) -> bool    # another table's lease on it went orphan_after
# rows a runner keeps itself (Sessions, for a delegate's runs):
table.records -> CallStore              # rows(), outputs(ids), change(decide)
table.trim(rows) -> set[str]            # in a change: forget calls past keep
table.adopt(call_id, on_kill) -> LiveCall   # renew a row's lease, hand a kill on;
                                        # live.forget() once a change records its end
table.tell(ids=None) -> int             # put the notes owed, as reconcile does

@dataclass(frozen=True)
class Call:
    id: str                             # t1, t2 and on
    tool: str                           # terminal, run_python, test_app,
                                        # sessions (a delegate's run)
    summary: str                        # the command's first line, cut short
    state: "running" | "done" | "held" | "killed" | "failed" | "lost"
    started: float
    finished: float | None
    error: bool                         # the result was an error
    commit: str | None                  # a landed forked call's commit
    fork: str | None                    # its scratch session; for held and lost,
                                        # the one holding its work
    kill_requested: bool
    detached: bool                      # the agent got a stand-in for it
    noted: bool                         # a note told the agent how it ended
                                        # (detached) or that it was lost
    scope: str | None                   # the turn attempt it started in
    run: str | None                     # that turn's run
    quiet: bool                         # unsaid: the agent never hears of it
    # a delegate's run only (tool "sessions"); its output is the Answer
    child: str | None                   # the child session it drives
    child_run: str | None               # the run's own id, unique across processes
    task: str                           # what it was asked
    asks: tuple[Ask, ...]               # follow-ups sent to it, or carried into it
    answered: str | None                # answered | declined | capped | failed
    ref: str | None                     # what its answer landed: session@commit,
    changed: dict[str, tuple[str, ...]] # the paths, and whether work was left
    uncommitted: bool                   # out of the child's ws-git head

@dataclass(frozen=True)
class Child:                            # a delegate's child, beside its runs
    name: str
    base: str | None                    # the commit it was forked from
    source: str | None                  # the ref its answers descend from
    origin: tuple[str, str] | None      # a fork point elsewhere: as spelled, resolved
    pinned: bool                        # spared by a sweep (sessions pin)
    touched: float                      # last asked, pinned or un-pinned
    expired: bool                       # a sweep took its branch
    run: str | None                     # the run that first asked for it
    scope: str | None                   # that turn attempt, for a run named late
    unsaid: bool                        # an unsay of that run took it back

note_id(call_id, owner) -> str          # call-t4.<owner>: the id of that note
```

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
    sessions: SessionRunner | Sessions | None = None,  # helper on tk.sessions
    sessions_interface: "tool" | "terminal" = "tool",
    session_directory: SessionDirectory | None = None,
    commit: "call" | "turn" = "call",
    session_db: KvgitSessionDb | KvgitStoreDb | None = None,  # conversation in the branch
    inbox: Inbox | None = None,         # mid-run notes; tk.inbox otherwise
    terminal_primer: str | None = None, # host guidance → terminal tool
    python_primer: str | None = None,   # host guidance → run_python tool
    vision: bool = True,                # False: no view_image; test_app
                                        # returns its text alone
    calls: "in_place" | "fork" = "in_place",  # see the toolset's forked calls
    detach: bool | float | None = None, # see the toolset's detaching calls (on
                                        # with fork); listens to tk.inbox
    wakes: bool = False,                # see the toolset's wakes
    schedule_registry: ScheduleRegistry | None = None,
    schedule_timezone: str = "UTC",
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
returns `ToolResult(content=..., images=[...])` — its captures as real
images for vision models (the text alone under `vision=False`, which
still numbers the captures).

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

**Notes go to the model apart from the tool results.** agno has no seam
for adding a message after a round, so the delivery hook puts the notes
on the tool result, marked, and the model moves them as each request
goes out: `tk.begin_turn` hands the agent's model to
`move_notes_apart(model, on_request=...)` (which tells the open turn,
`turn.sending()`), which gives it a
subclass of its own class whose `invoke`, `ainvoke`, `invoke_stream`
and `ainvoke_stream` pass the request's messages through
`notes_apart(messages)`. Each tool result loses its block, and the
round's notes follow in one user message, after the message agno adds
for the round's images; the notes' images (ids under `NOTE_IMAGE_ID`)
move into it from that message, which is left out when nothing else is
in it. The stored run keeps the notes on the tool results, and the
same stored messages always give the same request, so the conversation
stays append-only. A run whose pre hook sees no agent leaves the notes
in the tool result, with lines saying whose images are whose.
`move_notes_apart` also serves a model the hook never sees.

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

Both hooks drain the same inbox, so a note goes out with whichever
tool answers next. For a live session that supports schedules,
`WorkspaceTools` defaults to the shared session inbox. Pass `inbox=`
to choose a queue of your own.

**Delegate answers** arrive the same way. The helper the toolkit builds
from a runner is made with `Sessions(..., inbox=tk.inbox)`, so each
answer becomes a `mechanism` note in `tk.inbox` the moment it lands and
goes out with the next tool result: mid-turn, not on the next one. A
`Sessions` you build yourself needs an inbox: pass `inbox=tk.inbox`
for the same delivery. The `sessions` tool's `result` action reads an
answer on demand, and takes back its note while it is pending, so the
model doesn't read the answer twice.

**Notes with images** (a detached `test_app` run's captures) reach the
model on the notes' message. The hook puts them on the tool result
that delivers the notes, after the result's own (a plain-text result
becomes a `ToolResult` to carry them), and the request moves them.
With `vision=False` they stay off, and the note's text says they were
left out. A woken turn opens with them:
`agent.run(turn.opening(), images=agno_images(turn.opened) or None)`.

**Retry and cancel.** A failed or stopped run is an interrupt, not a
rollback: the workspace keeps what it wrote. agno's run-level retry
(`Agent(retries=N)`) rebuilds the run from the user message and forgets
the failed attempt's tool calls while their files stay, so with a
workspace set `Agent(retries=0)` and put the retries on the model
(`Model.retries`, default 0) to absorb transient provider errors — it
retries one model call and keeps the turn's tool results.
`tk.begin_turn` (a pre hook, once per attempt) re-queues notes
delivered on a dropped attempt, warns once when agno restarts a
run, and moves notes apart (above). Woken turns that call
`turn.opening()` keep the opening notes in a separate attempt until
`Turn.end`. A host using `wake.take(inbox, decision)` to send a
standalone message calls `wake.ended` when the turn ends.
`tk.end_turn` settles the tool-result notes — whether or not a
`session_db` owns the commit. agno stops a cancelled run between steps and never
interrupts a tool, so `test_app` asks for itself: it stops when the
run that made the call is cancelled (`Agent.cancel_run`), the
workspace's runtime is interrupted or the call is killed.
`run_cancelled(fc)` returns that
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

**The artifacts note (`run_python`).** The `ui["name"] = value`
or `ui = {...}` convention materializes namespace values into `/ui/` files (spec formats > pixels >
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
holds the turn's files, `cache` **and** memory — `ws.checkout(commit)`
restores all three, `fork_session()` branches all three. Design and
rationale: [agno-sessions.md](../agno-sessions.md).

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
the branch, on the conversation plane: `__conversation__/index`,
`__conversation__/record` and one `__conversation__/runs/<run_id>` key
per run, as JSON-shaped dicts ([key layout, and the older `__agno__/`
plane](../agno-sessions.md#where-the-session-goes)). Every other
`BaseDb` table is inherited unchanged and writes to `db_path`.

- **Commit trigger.** `upsert_session` writes its keys and, when the
  upsert added or changed a run, commits with `{"tool": "turn",
  "runs": {run_id: status}}`, agno's status for each run that write
  changed. With `session_db=` wired, `tk.end_turn` is a no-op. Under an
  open `ws.turn` the write stays staged and the turn's end commits it
  with the turn's status. [Why](../agno-sessions.md#the-commit-trigger).
- **One session per workspace.** `get_session` answers only for the
  branch's session id; `get_sessions` returns at most one. An upsert
  with any other id, and any team or workflow session, raises
  `NotSupportedError` (agno logs and swallows it, so nothing is
  written); this is what refuses agno's own `Agent.fork_session`. For
  cross-session features use `KvgitStoreDb`.
  [Details](../agno-sessions.md#one-session-per-workspace).
- **`db.seed(session)`** writes and commits a whole `AgentSession`
  under the branch's own id; it refuses a branch that already holds
  runs. [Import and rewind](../agno-sessions.md#rewind).
- **Rewind.** Leave `Agent.cache_session` at `False`. With it on, an
  upsert whose prior runs are not a tail of the branch's `run_ids`
  raises (naming `cache_session`) and writes nothing.
  [Why](../agno-sessions.md#rewind).

```python
fork_session(ws, name, *, conversation="inherit", at=None) -> Workspace
# conversation: "inherit" (carry the runs) or "fresh" (drop them and their folds)
# at: a commit of this session to branch from; default the head

child = fork_session(ws, "what-if", conversation="inherit")
```

The fork's `session_id` is `name`, with the parent in
`session_data["forked_from_session_id"]`. Driving the fork is the same
three constructions over the child:

```python
db2 = KvgitSessionDb(child, db_path="/var/agno")
tk2 = WorkspaceTools(child, commit="turn", session_db=db2)
agent2 = Agent(model=..., db=db2, session_id=child.session, tools=[tk2])
```

kvgit refuses to fork a branch with staged changes, so fork between
turns. [Fork](../agno-sessions.md#fork).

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

A versioned [`StoreProvider`](../extending.md#storeprovider) works here
too. Pass `Store(provider=backend)` and have the registry open live
sessions through that store. Listing reads each selected record and
its runs at the same sampled commit. Forking requires support from
the workspace provider.

Every session call is routed to a `KvgitSessionDb` over the workspace
`open` returns, so the commit trigger and the guards are the same.
`open` must return the live workspace for an open session and resume
or create the branch otherwise; `WorkspaceTools` checks that through
`db.owns(workspace)`. On top of that:

- `get_sessions` lists every branch's committed head, with agno's
  filters, `sort_by` `created_at`/`updated_at` (ties by session id) and
  `limit`/`page`; `include_runs=False` leaves `runs` as `None`.
- `Agent.fork_session` works: it forks the parent's branch and seeds
  agno's re-keyed copy of the runs.
- `get_session` for an unknown id returns `None` and creates nothing.
- `delete_session` clears the conversation and leaves the branch
  (`Store.delete` is the embedder's).

How listing reads heads, and why `open` is the embedder's:
[the store-level db](../agno-sessions.md#the-store-level-db).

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

```python
CompactingCompression(ws, policy, *, on_fold=None, summary_model=None)
# an agno CompressionManager; pass it as the agent's compression_manager
```

Use it with `add_history_to_context=True` and
`num_history_runs=sys.maxsize`. Once a request reaches `policy.budget`
tokens it folds every earlier run into one summary, records it in the
workspace and calls `on_fold(fold)`. It compresses no tool result, and
a failure inside it is logged, never raised into the agent's call.
Usage and parameters: [compaction.md](../compaction.md#api); how it
folds: [the agno adapter](../compaction.md#the-agno-adapter).

The harness-neutral half is `nontainer.compaction`:
`Policy(budget, window=None)`, the `Fold` record, `record(ws, fold)`
(staged for the turn's commit), `folds(ws)` (oldest first) and
`in_force(ws_or_folds, message_ids)`. The design, what agno behaviour
it rides on, and its limits (one run longer than the window still
fails) are in [compaction.md](../compaction.md).

### MCP (`nontainer.adapters.mcp`, `[mcp]` extra)

```python
build_server(workspace, *, tools="auto", apps=None, sessions=None,
             sessions_interface="tool", session_directory=None,
             name="nontainer", terminal_primer=None,
             python_primer=None, calls="in_place", schedule_registry=None,
             schedule_timezone="UTC") -> FastMCP
```

CLI: `python -m nontainer.adapters.mcp --session S [--store DIR]
[--backend kvgit] [--tools auto|terminal|split] [--no-cache]
[--module NAME ...] [--apps] [--mount POINT=DIR[:rw] ...]` (stdio
transport). `--apps` enables the apps loop — a `test_app` tool
(captures return as MCP image content; needs the `[apps]` extra +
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

