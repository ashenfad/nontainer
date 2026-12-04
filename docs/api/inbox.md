# Inbox and wake — API reference

Part of the [API reference](../api.md).

## The inbox (`nontainer.inbox`)

**The inbox: words for a model that is already working.** A run is
opaque while it happens — nothing can reach the model between the
moment it starts and the moment it ends. The seam that does exist is
the tool result, so that is where a note is delivered:

```python
tk = WorkspaceTools(ws, commit="turn")
agent = Agent(model=..., tools=[tk],
              pre_hooks=[tk.begin_turn], post_hooks=[tk.end_turn],
              tool_hooks=[tk.deliver])       # sync tools -> the sync hook,
                                             # under run() and arun() alike
tk.inbox.put("switch the chart to a log scale")   # from any thread
```

The note rides out with the agent's **next tool result**, never sooner:
nothing is interrupted and no message the model has already read is
rewritten. A run that ends without another tool call leaves the note
pending, for the embedder to start the next turn with. `tk.inbox` is an
`Inbox` (`nontainer.inbox`, no agno import) unless one is passed in:

```python
inbox = Inbox(*, frame=None, on_delivered=None, settled_ttl=SETTLED_TTL, store=None,
              beat_every=30, orphan_after=300,   # leases on deliveries (below)
              max_hold=3600)             # longest gap between a turn's drains
note = inbox.put(text, *, id=None, kind="principal", label="", job=None, answer=None)
                                           # id=: a retry returns the note already there
inbox.deliver_now(text, *, kind=..., label=..., job=None, answer=None,
                  attempt=None) -> Note    # minted delivered: what a turn source adds
inbox.pending() / inbox.withdraw(note.id) / inbox.drain(*, attempt=None)
inbox.delivered(*, attempt=None) / inbox.settle(*, attempt=None)
inbox.requeue(*, attempt=None) -> int
inbox.restore(notes)                       # just-drained notes back to the queue head
inbox.attempt -> str                       # the current attempt (below)
inbox.begin(attempt=None) -> str           # requeue the current one, start another
inbox.claim() -> (attempt, notes)          # pending notes into a fresh attempt
inbox.recover() -> int                     # abandoned deliveries back to the front
inbox.wait(timeout=None, *, poll=0.5) -> list[Note]   # until something is pending
await inbox.await_pending(timeout=None, *, poll=0.5)
inbox.render(notes) -> str                 # with this inbox's frame
inbox.announce(notes, *, allow_async)      # tells on_delivered
inbox.on_delivered = lambda notes: ...     # awaited by adeliver / aopening if awaitable
                                           # (a sync hook discards an awaitable)
```

Each note is framed with one line naming who is speaking. `kind`
is `"principal"` — whoever this session works for, the person at the
keyboard for a top-level session and the parent for a delegate — or
`"mechanism"`, the machinery around the agent, which is framed as
evidence rather than instruction — or `"event"`, something outside the
session reporting what happened (a webhook, a schedule, a file
arriving), framed as data from its source (`label`) and no one's
instruction. Text inside a tool result reads as the tool's output
unless something says otherwise, and the three carry different
authority.

**Attempts.** A delivery belongs to an attempt: one try at a turn.
Each `Inbox` object has a current one (`inbox.attempt`), which
`drain`, `deliver_now`, `settle` and `requeue` act on unless given
`attempt=`, so a caller that never names one sees one queue, as
before. `begin()` puts back what the current attempt delivered and
nothing settled, then starts another: the toolkit's `begin_turn` calls
it, since a retry threw the attempt's tool results away. `claim()`
takes every pending note into a fresh attempt and leaves the current
one alone: a host that starts a turn for what is waiting once a run
ends claims it, then makes the claim current with `begin(attempt)`
when that turn starts (so the turn's end settles it), or hands it back
with `requeue(attempt=...)`. A tool result delivering at the same
moment races the claim, and each note goes to exactly one of them.

**Leases on deliveries.** A turn can die holding notes it delivered:
its process crashed, and nothing will settle or requeue its attempt.
So an `Inbox` object holds the attempts it delivers under until it
settles or requeues them, and on a shared store renews them every
`beat_every` seconds while it lives (a heartbeat thread that holds the
object weakly). A delivery nobody renewed for `orphan_after` seconds is
abandoned, and `recover()` puts its notes back at the front of the
queue, as a requeue would; on a shared store `drain`, `claim` and
`pending` recover as they go, so the next tool result or woken turn in
any process delivers them. An object never recovers its own attempts.
Delivery after a crash is therefore at least once: a note the dead
turn's model had read is read again rather than lost. In memory,
where nothing renews a lease, only an explicit `recover()` does.

The heartbeat proves the process is alive, not that its turn is
moving, so renewal is capped: an attempt that makes no progress for
`max_hold` seconds (`MAX_HOLD`, an hour) stops being renewed and lapses
like a dead one. Progress is a drain under the attempt, even an empty
one, or a note delivered under it; a turn drains at every tool result,
so the cap is the longest a single tool call may run before the turn
counts as stuck. `max_hold=None` lifts it.

**Ids.** `put(id=...)` names the note, so a producer that retries
after losing the acknowledgment gets the note back, in whatever state
it is in, rather than queueing it twice; the same id with a different
text, kind, label or job raises `ValueError`. A settled note with a
producer's id is remembered for `settled_ttl` (`SETTLED_TTL`, seven
days); a minted id is forgotten once its note settles. A withdrawn
note with a producer's id counts as settled, so a retry does not bring
it back.

<a id="a-shared-inbox"></a>
**A shared inbox.** `Inbox()` keeps its notes in this process.
`store.inbox(session)` (or `ws.inbox()`, one per workspace) keeps the
session's in the store's kvgit backend, beside its branches and outside
all of them: every process and host on the store sees the same notes,
every change is a compare-and-swap, and the notes outlive the
processes. Restoring the session to an earlier commit unsends nothing,
a fork starts with an empty inbox, and `store.delete` deletes it. Each
process brings its own `frame` and `on_delivered` and has its own
attempts, so one process's `requeue` never takes back another's
delivery. It needs a kvgit store of the store's own layout; elsewhere
it raises `NotSupportedError`.

```python
inbox = store.inbox("analyst")             # or ws.inbox()
inbox = Inbox.shared(kv, name)             # any kvgit KVStore: Disk (SQLite),
                                           # Postgres, Memory
inbox = Inbox(store=my_store)              # an InboxStore of your own
```

`InboxStore` is the seam for a backend of an embedder's own (Redis, a
table in an app's database): `rows()`, `notes(ids)`, and
`change(decide)`, which reads the rows, runs `decide(rows, read)` on a
copy and stores the result atomically, deciding again when another
writer got there first. `read(ids)` gives `decide` note bodies from
inside the change, and `decide` calls nothing else on the store, so a
store may hold a plain lock or an open transaction while it runs. Rows are `InboxRow(id, state, attempt, at, named)`. Every
rule about how notes move is the inbox's, so a new store gets them for
free; `tests/test_inbox_stores.py` is the contract both shipped stores
pass.

`nontainer.inbox.split(text) -> (bare result, rendered notes)` is how an embedder
strips the block from a transcript or exempts it from tool-result
compression; the two halves concatenate back. It recognises a block by
the trailer `render` closes it with — the block's own length — not by
searching for `MARK`, so raw output that quotes the delimiter (a tool
printing this page) is left whole, and a note whose text contains it
cannot move the seam.

<a id="the-wake-policy"></a>
## The wake policy (`nontainer.wake`)

What a session does once a turn ends, decided from its inbox without a
loop: the embedder runs the turn it is told to.

```python
wake = Wake(budget=10, *, refill=True)   # budget 0: waking off
wake.heard()                  # the principal spoke: on again, budget refilled
wake.ended(status)            # cancelled / failed / interrupted turns waking off
decision = wake.next(inbox, *, answers_waiting=False)
# Idle()                      nothing waiting, or waking is off
# Message(notes)              the principal said something: the next turn's
#                             message (.text), answers first; refills the budget
# Woken(notes)                answers or events alone: a woken turn, one of the
#                             budget's
# Spent(notes, say)           budget gone; say is true once per refill
```

The rules are the ones a studio lands on: a message from the principal
(the person, or a delegate's parent) starts the next turn and refills
the budget; delegate answers and events alone wake the agent, at most
`budget` times before the principal speaks; and a turn that did not
complete stays stopped, queued messages included, until the principal
speaks again. Deciding delivers nothing; the turn that follows does,
opening with `turn.opening()`, which settles the notes with the turn.
`refill=False` is for a principal that is not a person: every turn
counts, so nothing that keeps leaving notes keeps the loop going.
`answers_waiting` counts answers outside the inbox, from a helper built
without one.

`inbox.wait(timeout)` blocks until a note is pending, which is how an
idle session hears there is something to decide: a put through the
same object wakes it at once, and a shared store is read again every
`poll` seconds, since another process's put wakes nobody here.

