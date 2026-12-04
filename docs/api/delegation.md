# Delegation — API reference

Part of the [API reference](../api.md).

## Delegation (`nontainer.sessions`)

Delegating to a subagent is a fork, and the helper, the `Job` /
`Answer` records and the `sessions` tool are in
[sessions.md](../sessions.md); the `SessionRunner` seam is in
[extending.md](../extending.md#sessionrunner--the-agent-loop). The
surface:

```python
Sessions(ws, runner, *, budget=None, max_workers=4, chain=(),
         on_answer=None,            # (name, answer) once each lands; settable
         loop=None,                 # an async runner's loop; default: the one
                                    # the helper is built in
         ledger=None,               # store.ledger(ws.session): jobs that outlive
                                    # the helper; default in memory
         beat_every=30, orphan_after=300,   # a shared ledger's leases
         inbox=None)                # answers put there as notes as they land;
                                    # a shared one with a shared ledger
helper.ask(task, *, name=None, paths=None, inherit=None, fork_from=None,
           resume=None, wait=False, budget=None,
           runner=None) -> Job | Answer   # runner: this job's, not the helper's
                                          # resume= a running child: into its run
await helper.aask(task, ...) -> Job | Answer
helper.list() -> list[Job]; helper.result(name) -> Answer   # JobRunning while it runs
helper.take() -> list[tuple[str, Answer]]   # landed and uncollected, once each
helper.outstanding() -> list[str]           # running, or answered and uncollected
helper.wait(timeout=None) -> list[str]      # names with an answer waiting
await helper.await_ready(timeout=None) -> list[str]
async for name, answer in helper.answers(): ...   # each as it lands, until closed
helper.cancel(name) -> Job   # answer discarded (an unheard earlier one kept);
                             # an async run is stopped too
helper.keep(name, *, kept=True); helper.base(name)   # kept=False takes a keep back
helper.sweep(idle, *, min_age=3600, spare=())   # spare: names this sweep leaves alone
helper.ledger -> LedgerStore # where its jobs are kept
helper.inbox -> Inbox | None # where its answers are put as notes, if anywhere
helper.closed -> bool        # close() has begun; waits on it end at once
helper.close(); await helper.aclose()   # or: with Sessions(...) as helper
Sessions.of(ws) -> Sessions | None    # the helper open over ws, the latest built

until_settled(run_turn, sessions=None, inbox=None, *, prompt,
              max_wakes=10, poll=0.5) -> Settled
await auntil_settled(...)                   # run_turn awaited
Settled(reply, wakes=0, unread=(), notes=0) # .text names the unread delegates
Job.asks -> tuple[Ask, ...]  # follow-ups after Job.task, in record order
Ask(id, task, state="sent", asked=0.0, run="")  # state: sent | read | carried | unanswered;
                                                # run: the run that answers it
Job.answer_kept -> bool      # cancelled, and an unheard earlier answer was kept
answer_notes(helper, inbox) -> list[Note]   # landed answers as delivered notes;
                                            # none for a helper with an inbox
```

An async runner (`run` is `async def`, typed `AsyncSessionRunner`)
runs on `loop`, `max_workers` at a time; what else changes is in
[extending.md](../extending.md#sessionrunner--the-agent-loop).
`ask(runner=)` runs one job on a runner of its own, sync or async, on a
helper whose runner is another ([sessions.md](../sessions.md#the-helper-nontainersessions)).

A ledger or an inbox that belongs to another session is refused with
`SessionsError`, and so is an in-memory inbox beside a shared ledger.

`ask(resume=)` on a child whose run is in flight puts the task into the
child's shared inbox and records it on the job, and a resume of a job
whose answer was not heard goes on with the job, carrying that answer:
both in [sessions.md](../sessions.md#asking-a-delegate-that-is-still-working).

`until_settled` runs a delegate's turns (`run_turn(None)` is a woken
turn, opened with `turn.opening()`) until neither its own delegates nor
a note in its inbox is outstanding, within `max_wakes` or until the
helper closes. It is built on the [wake policy](inbox.md#the-wake-policy), with
`max_wakes` as a budget no note refills; why a runner needs it is in
[extending.md](../extending.md#sessionrunner--the-agent-loop).
