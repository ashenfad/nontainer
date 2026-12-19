# Delegation — API reference

Part of the [API reference](../api.md).

## Delegation (`nontainer.sessions`)

Delegating to a subagent is a fork, and the helper, the `Job` /
`Answer` records and the `sessions` tool are in
[sessions.md](../sessions.md); the `SessionRunner` seam is in
[extending.md](../extending.md#sessionrunner--the-agent-loop). The
surface:

```python
Sessions(ws, runner, *,
         inbox,                     # needed: answers put there as notes as they
                                    # land; the table's inbox, so a shared one
                                    # with a shared table
         budget=None, max_workers=4, chain=(),
         loop=None,                 # an async runner's loop; default: the one
                                    # the helper is built in
         calls=None)                # store.calls(ws.session): jobs that outlive
                                    # the helper, with its leases; default in memory
helper.ask(task, *, name=None, paths=None, inherit=None, fork_from=None,
           resume=None, wait=False, budget=None,
           runner=None) -> Job | Answer   # runner: this job's, not the helper's
                                          # resume= a running child: into its run
await helper.aask(task, ...) -> Job | Answer
helper.list() -> list[Job]; helper.result(name) -> Answer   # a read; JobRunning
                                                            # while it runs
jobs(table, *, unsaid=False) -> list[Job]   # list() from a call table alone:
                                            # store.calls(session); unsaid=True keeps
                                            # the children an edit unsaid
helper.cancel(name) -> Job   # stops the run (an async one at once): its
                             # answer discarded, a note says so
helper.pin(name, *, pinned=True); helper.base(name)   # pinned=False takes a pin back
helper.calls -> CallTable    # where its jobs' runs are kept; .sweep(idle=) is retention
helper.calls.delegate_refs(name, *, parent, source) -> tuple[Ref, Ref]
helper.inbox -> Inbox        # where its answers are put as notes
helper.closed -> bool        # close() has begun; waits on it end at once
helper.close(); await helper.aclose()   # or: with Sessions(...) as helper
Sessions.of(ws) -> Sessions | None    # the helper open over ws, the latest built

until_settled(run_turn, sessions=None, inbox=None, *, prompt,
              max_wakes=10, poll=0.5) -> Settled
await auntil_settled(...)                   # run_turn awaited
Settled(reply, wakes=0, unread=(), notes=0) # .text names the unread delegates
Job.asks -> tuple[Ask, ...]  # the latest run's follow-ups, sent to it or
                             # carried into it, in record order
Job.call -> str | None       # the latest run's row in helper.calls
Ask(id, task, state="sent", asked=0.0, run="")  # state: sent | read | carried | unanswered;
                                                # run: the run that answers it
```

An async runner (`run` is `async def`, typed `AsyncSessionRunner`)
runs on `loop`, `max_workers` at a time; what else changes is in
[extending.md](../extending.md#sessionrunner--the-agent-loop).
`ask(runner=)` runs one job on a runner of its own, sync or async, on a
helper whose runner is another ([sessions.md](../sessions.md#the-helper-nontainersessions)).

A call table or an inbox that belongs to another session is refused
with `SessionsError`, and so is a table that tells another inbox than
the helper's, or none: a delegate's answer is its run's note.

For a delegate explicitly forked from another session, read both
revisions from the asking session's call table in one snapshot.

```python
base, tip = helper.calls.delegate_refs("fix", parent="reviewer", source="calendar")
```

Use the short name or the full child name (`reviewer.fix`). With shared
records, `store.calls("reviewer")` works after the helper closes. The first
ref names the original fork commit on `calendar`. The second names the
latest run's committed answer, even if either branch has since moved.
A running or failed resume never falls back to an earlier answer.
A missing, swept or withdrawn delegate, a quiet or uncommitted answer,
a store-tag fork or a mismatched session raises `SessionsError`.
The read trusts the supplied table and pins neither revision. Coordinate
retention with sweeping if you need to keep the result.

A run is a row in the call table, and the stops that reach a call
reach it: `ws-ps kill`, the stop of the turn that asked, and unsaying
that turn's run (`table.unsay`), which also unsays the child it asked for
([sessions.md](../sessions.md#stopping-a-run)). A stopped run's
answer reads as `failed` with provenance `{"killed": True, ...}`.

`ask(resume=)` on a child whose run is in flight puts the task into the
child's shared inbox and records it on the run, and each run's answer
comes back as its own note: both in
[sessions.md](../sessions.md#asking-a-delegate-that-is-still-working).

`until_settled` runs a delegate's turns (`run_turn(None)` is a woken
turn, opened with `turn.opening()`) until neither its own delegates nor
a note in its inbox is outstanding, within `max_wakes` or until the
helper closes. It is built on the [wake policy](inbox.md#the-wake-policy), with
`max_wakes` as a budget no note refills; why a runner needs it is in
[extending.md](../extending.md#sessionrunner--the-agent-loop).
