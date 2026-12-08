# Inbox and wake — API reference

Part of the [API reference](../api.md).

## The inbox (`nontainer.inbox`)

**The inbox: words for a model that is already working.** A run is
opaque while it happens — nothing can reach the model between the
moment it starts and the moment it ends. The seam that does exist is
the tool result, so that is when a note is delivered. An `Inbox` is a
queue anyone can put a note into, from any thread (and, shared, from
any process); whatever drives the agent drains it at each tool result
and sends what it took in a user message after the round's tool
results:

```python
from nontainer.inbox import Inbox

inbox = Inbox()
inbox.put("switch the chart to a log scale")   # from any thread, mid-run

notes = inbox.drain()                         # as a tool result lands
text = inbox.render(notes, marked=False)      # framed, for a message of its own
inbox.settle()                                # the turn ended: done with them
```

The note goes out with the agent's **next tool result**, never sooner:
nothing is interrupted and no message the model has already read is
rewritten. A run that ends without another tool call leaves the note
pending, for the embedder to start the next turn with (the [wake
policy](#the-wake-policy) says when). The inbox imports no agent
framework, and a harness seldom calls those three itself: a
[turn](conversation.md#nontainerturns--the-turn-and-what-it-streams)
(`ws.turn(run_id, inbox=inbox)`) drains and renders at
`turn.deliver_apart()` and settles at its end. The agno toolkit is one
such delivery point, `tk.inbox` bound with `tool_hooks=[tk.deliver]`;
its hooks, which one goes on which tools, and settling on a cancel are
in [the agno adapter](adapters.md#agno-nontaineradaptersagno-agno-extra).

**Where a note goes.** In a message of its own, after the round's tool
results: the slot a model reads as someone speaking. Inside a tool
result, a person's words can read as the tool's output, and Claude can
dismiss them as a prompt injection, which is what an early run of
these notes found. A harness that can only add text to a tool result
(an MCP server) appends the notes marked instead (`render(notes)`,
`turn.deliver(result)`): `MARK` before them and a trailer after, so
`split` finds where the tool's output ended.

The surface:

```python
inbox = Inbox(*, frame=None, on_delivered=None, settled_ttl=SETTLED_TTL, store=None,
              beat_every=30, orphan_after=300,   # leases on deliveries (below)
              max_hold=MAX_HOLD)         # longest a delivery goes without progress
inbox = Inbox.shared(kv, name, *, frame=None, ...)  # Inbox(store=KvInboxStore(kv, name))
note = inbox.put(text, *, id=None, kind="principal", label="", call=None, answer=None,
                 images=(), if_absent=False)
                                           # id=: a retry returns the note already there;
                                           # if_absent: whichever note came first stands
inbox.deliver_now(text, *, kind=..., label=..., call=None, answer=None,
                  attempt=None) -> Note    # minted delivered: what a turn source adds
inbox.pending() -> list[Note]              # queued, in arrival order
inbox.withdraw(note_id) -> bool            # False once it is on its way, or unknown
inbox.withdraw_all(ids) -> bool            # all pending ones, or none while one is delivered
inbox.retire(ids) -> dict[str, RowState]   # end notes whatever their state; states before
inbox.drain(*, attempt=None) -> list[Note] # pending -> delivered
inbox.delivered(*, attempt=None) -> list[Note]   # every attempt's unless named
inbox.settle(*, attempt=None)              # delivered -> settled
inbox.requeue(*, attempt=None) -> int      # delivered -> pending, where it stood
inbox.restore(notes)                       # just-drained notes back to the queue head
inbox.attempt -> str                       # the current attempt (below)
inbox.begin(attempt=None) -> str           # requeue the current one, start another
inbox.claim(ids=None) -> (attempt, notes)  # pending notes (or just ids) into a fresh attempt
inbox.recover() -> int                     # abandoned deliveries back in the queue
inbox.wait(timeout=None, *, poll=0.5) -> list[Note]   # until something is pending
await inbox.await_pending(timeout=None, *, poll=0.5) -> list[Note]
inbox.render(notes, *, vision=True, marked=True) -> str  # with this inbox's frame
inbox.announce(notes, *, allow_async)      # tells on_delivered
inbox.on_delivered = lambda notes: ...     # awaited by adeliver / aopening if awaitable
                                           # (a sync hook discards an awaitable)
inbox.name -> str | None                   # a shared store's name for it
inbox.store -> InboxStore

Note(id, text, kind="principal", label="", created=0.0, call=None, answer=None,
     images=())                            # call: the call-table row it tells of;
                                           # images: NoteImage(png, label="") each
render(notes, *, frame=None, vision=True, marked=True) -> str
                                           # each framed note; marked: MARK before
                                           # and a trailer after; "" for none
images_line(note, *, vision=True) -> str   # the line naming a note's images; "" for none
note_images(notes) -> list[NoteImage]      # every image the notes carry, in order
default_frame(note) -> str                 # the one line before each note's text
split(text) -> (bare result, rendered notes)   # a marked block off a tool result
unmark(block) -> str                       # a marked block as the notes alone
WAKE_HINT                                  # "end your turn" line (Toolset(wakes=True))
```

**A note's three states.** **Pending** is queued and not yet seen.
**Delivered** is drained at a tool result and on its way to the model,
under an attempt that may yet be thrown away. **Settled** is done: the
turn that carried it ended, and nothing will deliver it again.
`settle()` and `requeue()` are the two ways out of the middle state,
and the harness binds them to the run's own boundaries: a turn's end
settles, and a retry that discards the attempt's messages requeues,
putting each note back where it stood: ahead of anything queued since,
because it was said first, and behind any note still pending from
before it. `restore(notes)` is for a delivery that failed after the drain
(the tool result could not take the text): only those notes go back.
`withdraw` takes back a pending note and nothing else, since delivery
cannot be taken back; `False` says it is too late. A note taken back
ends **withdrawn**, not settled, so a reader can tell "nobody read it"
from "read and done"; `pending()` and `delivered()` list neither.
`withdraw_all(ids)` takes back several notes in one step, or none of
them while one is delivered (`False`), for a producer that must not
take back half of what it said: the call table's sweep takes back a
delegate's answers this way before it deletes the branch they describe.

`retire(ids)` ends notes whatever state they are in, and returns each
one's state before (`pending`, `delivered`, `settled` or `withdrawn`;
an id the inbox does not hold is left out). A pending note ends
withdrawn and a delivered one settled. Either way it is finished for
good: no `recover`, `requeue` or drain brings it back. It is for a
producer whose reader is gone while another may come along, which is
how [an ask to a running delegate](../sessions.md#asking-a-delegate-that-is-still-working)
is taken back, and its state before says whether it was read.

**Who is speaking.** Each note is framed with one line naming who is
speaking. `kind` is `"principal"` — whoever this session works for, the
person at the keyboard for a top-level session and the parent for a
delegate — or `"mechanism"`, the machinery around the agent (a
delegate's answer arriving), which is framed as evidence rather than
instruction, and, labelled `ws-ps` (`CALLS_LABEL`), as the workspace
reporting on the agent's own tool calls (one that ended after it was
detached, one that was lost) — or `"event"`, something outside the session reporting
what happened (a webhook, a schedule, a file arriving), framed as data
from its source (`label`) and no one's instruction. Every frame says
the note is not part of any tool's output, which holds in either slot,
and the three carry different authority. `frame=` replaces
`default_frame` for a deployment that names its principal differently.

**Images.** A note can carry images (`put(images=[NoteImage(png,
label)])`): a detached `test_app` run's captures come with the note
telling of its end. The rendered text names them under the note's own
text (`[2 images (capture 1, capture 2) come with this note]`), and the
harness hands the model the images themselves beside it, in the order
`note_images(notes)` gives. `render(notes, vision=False)` is for a model
that takes no images: the line then says they were left out, so the
model still knows they exist. `turn.deliver_apart`, `turn.deliver`,
`turn.opening` and `wake.take` take the same `vision`; a harness sends
the images on the notes' own message, after the text. A turn keeps the
notes its opening delivered as `turn.opened`, for a harness that sends
their images with the opening message. The agno toolkit does both: the
notes' images go to the model on the notes' message, and
`agno_images(turn.opened)` turns a woken turn's into agno media.

**Attempts.** A delivery belongs to an attempt: one try at a turn.
Each `Inbox` object has a current one (`inbox.attempt`), which
`drain`, `deliver_now`, `settle` and `requeue` act on unless given
`attempt=`, so a caller that never names one sees a single queue.
`begin()` puts back what the current attempt delivered and nothing
settled, then starts another: the agno toolkit's `begin_turn` calls it,
since an agno retry throws the attempt's tool results away. `claim()`
takes every pending note into a fresh attempt and leaves the current
one alone: a host that starts a turn for what is waiting once a run
ends claims it, then makes the claim current with `begin(attempt)`
when that turn starts, before it delivers anything (so the turn's end
settles it), or hands it back with `requeue(attempt=...)`. The host
renders claimed notes itself (`render(notes)`), since a turn's
`opening()` delivers only what is still pending. `claim(ids)` takes
only those notes, for a host that already knows which it will deliver
(one note a turn, say): the ones still pending, in queue order, while
every other note stays pending where it stands. An id missing from the
notes returned was not pending, because another worker claimed,
drained or withdrew it first; `withdraw` is no substitute, since it
records the note as unread. A tool result
delivering at the same moment races the claim, and each note goes to
exactly one of them. A loop that calls `begin()` at the start of every
run, as `begin_turn` does, settles a woken turn's opening at once
(`settle()`) before the run starts: the opening is the run's own
message, which a retry keeps, so those notes must not go back.

**Leases on deliveries.** A turn can die holding notes it delivered:
its process crashed, and nothing will settle or requeue its attempt.
So an `Inbox` object holds the attempts it delivers under until it
settles or requeues them, and on a shared store renews them every
`beat_every` seconds while it lives (a heartbeat thread that holds the
object weakly). A delivery nobody renewed for `orphan_after` seconds is
abandoned, and `recover()` puts its notes back where they stood in the
queue, as a requeue would; on a shared store `drain`, `claim` and
`pending` recover as they go, so the next tool result or woken turn in
any process delivers them. An object never recovers its own attempts.
Delivery after a crash is therefore at least once: a note the dead
turn's model had read is read again rather than lost. In memory,
where nothing renews a lease, only an explicit `recover()` does.
`beat_every` must be positive and shorter than `orphan_after`, or
`Inbox()` raises `ValueError`.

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
text, kind, label, call or images raises `ValueError`. With
`if_absent=True` an id already here returns that note whatever it says:
for two producers telling of one thing, such as a call's end and its
loss, which share the id `call-<id>.<owner>` so the agent hears of the
call once. An id is 1 to
`MAX_ID_LENGTH` (200) characters with no whitespace or control
characters; one that is not raises `ValueError` too. A settled note
with a producer's id is remembered for `settled_ttl` (`SETTLED_TTL`,
seven days); a minted id (a random token) is forgotten once its note
settles. A withdrawn note is kept and forgotten the same way, so a retry
does not bring it back.

<a id="a-shared-inbox"></a>
**A shared inbox.** `Inbox()` keeps its notes in this process.
`store.inbox(session)` (or `ws.inbox()`, one object per workspace)
keeps the session's in the store's kvgit backend, beside its branches
and outside all of them: every process and host on the store sees the
same notes, every change is a compare-and-swap, and the notes outlive
the processes. A note's images are raw bytes under keys of their own
(`image/<id>/<n>`), written and removed with the note, so the state
every change rewrites stays small. Restoring the session to an earlier commit unsends
nothing, a fork starts with an empty inbox, and `store.delete` deletes
it. Each process brings its own `frame` and `on_delivered` and has its
own attempts, so one process's `requeue` never takes back another's
delivery. It needs a kvgit store of the store's own layout; elsewhere
it raises `NotSupportedError`, as `ws.inbox()` does on a frozen
snapshot or a workspace no store opened.

```python
inbox = store.inbox("analyst")             # or ws.inbox()
inbox = Inbox.shared(kv, name)             # any kvgit KVStore: Disk (SQLite),
                                           # Postgres, Memory
inbox = Inbox(store=my_store)              # an InboxStore of your own
```

`InboxStore` is the seam for a backend of an embedder's own (Redis, a
table in an app's database): a `shared` flag (whether other processes
see the same notes, which turns leases and lazy recovery on), `rows()`,
`notes(ids)`, and `change(decide)`, which reads the rows, runs
`decide(rows, read)` on a copy and stores the result atomically,
deciding again when another writer got there first. `read(ids)` gives
`decide` note bodies from inside the change, and `decide` calls nothing
else on the store, so a store may hold a plain lock or an open
transaction while it runs. Rows are `InboxRow(id, state, attempt, at,
named)`. Every rule about how notes move is the inbox's, so a new store
gets them for free; `tests/test_inbox_stores.py` is the contract both
shipped stores (`MemoryInboxStore`, `KvInboxStore(kv, name)`) pass.

`split(text) -> (bare result, rendered notes)` is how an embedder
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
wake = Wake(budget=WAKE_BUDGET, *, refill=True)   # 10; budget 0: waking off
wake.heard()                  # the principal spoke: on again, budget refilled
wake.ended(status)            # cancelled / failed / interrupted turns waking off
wake.on, wake.left            # whether it may wake; wakes left in the budget
decision = wake.next(inbox, *, answers_waiting=False)
# Idle()                      nothing waiting, or waking is off
# Message(notes)              the principal said something: the next turn's
#                             message (.text), answers first; refills the budget
# Woken(notes)                answers or events alone: a woken turn, one of the
#                             budget's (notes empty for answers_waiting alone)
# Spent(notes, say)           budget gone; say is true once per refill
text, notes = wake.take(inbox, decision, *, vision=True)   # what is waiting,
                              # taken and settled
                              # as the turn's own message; ("", []) for
                              # Idle, Spent, or nothing left
```

The rules: a message from the
principal (the person, or a delegate's parent) starts the next turn and
refills the budget; delegate answers and events alone wake the agent,
at most `budget` times before the principal speaks; and a turn that did
not complete stays stopped, queued messages included, until the
principal speaks again. While waking is off `next` answers `Idle()`
whatever is pending, so the embedder calls `heard()` when the principal
speaks after a stop. Deciding delivers nothing; the turn that follows
does, opening with `turn.opening()`, which settles the notes with the
turn. An embedder that sends the principal's words as the turn's own
message instead calls `wake.take(inbox, decision)`: it drains what is
pending and settles it at once, since the notes are the run's message
and a retry keeps them, so neither the first tool result nor
`begin_turn` brings them back. The text is the answers and events
rendered as the inbox renders them, then the principal's words; a
woken turn's is the rendered notes alone. It is built from what the
drain got, which may not be the decision's notes when another process
delivered some in between, and taking a principal note refills the
budget as `heard()` does. `on_delivered` is not told: the embedder
records the message it sends. `refill=False` is for a principal that is not a person: every
turn counts, a principal's included, so nothing that keeps leaving
notes keeps the loop going. `answers_waiting` counts answers outside
the inbox, from a helper built without one.
[`until_settled`](delegation.md#delegation-nontainersessions) is one
loop built on this policy.

`inbox.wait(timeout)` blocks until a note is pending, which is how an
idle session hears there is something to decide: a change through the
same object wakes it at once, and a shared store is read again every
`poll` seconds, since another process's put wakes nobody here (an
embedder with a push channel of its own can wait on that and call
`pending()` instead). `await inbox.await_pending(timeout)` is the same
from a coroutine.
