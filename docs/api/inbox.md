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
`turn.deliver()` and settles at its end. The agno toolkit is one
such delivery point, `tk.inbox` bound with `tool_hooks=[tk.deliver]`;
its hooks, which one goes on which tools, and settling on a cancel are
in [the agno adapter](adapters.md#agno-nontaineradaptersagno-agno-extra).

**Where a note goes.** In a message of its own, after the round's tool
results: the slot a model reads as someone speaking. Inside a tool
result, a person's words can read as the tool's output, and Claude can
dismiss them as a prompt injection, which is what an early run of
these notes found. A harness that can only add text to a tool result
(an MCP server) appends the notes marked instead (`render(notes)`):
`MARK` before them and a trailer after, so `split` finds where the
tool's output ended.

The surface:

```python
inbox = Inbox(*, frame=None, on_delivered=None, settled_ttl=SETTLED_TTL, store=None,
              beat_every=30, orphan_after=300,   # leases on deliveries (below)
              max_hold=MAX_HOLD, schedule_origins=None)
note = inbox.put(text, *, id=None, kind="principal", label="", call=None, answer=None,
                 images=(), if_absent=False, origin=None, hold=False, passive=False, final=False,
                 command="")
                                           # id=: a retry returns the note already there;
                                           # if_absent: whichever note came first stands
inbox.pending(*, include_held=True) -> list[Note]  # queued, in arrival order
inbox.withdraw(note_id) -> bool            # False once it is on its way, or unknown
inbox.drain(*, attempt=None) -> list[Note] # take notes available at a tool result
inbox.drain_opening(*, attempt=None, schedule_origins=None) -> list[Note]
                                           # include notes held for the next turn
inbox.put_schedule(text, *, origin, fire, label="ws-cron", command="", call=None,
                   images=(), final=False) -> Note | None
inbox.settle(*, attempt=None)              # delivered -> settled
inbox.restore(notes)                       # just-drained notes back to the queue head
inbox.wait(timeout=None, *, poll=0.5) -> list[Note]   # until a non-passive note is pending
await inbox.await_pending(timeout=None, *, poll=0.5) -> list[Note]
inbox.render(notes, *, vision=True, marked=True) -> str  # with this inbox's frame
inbox.on_delivered = lambda notes: ...     # awaited by adeliver / aopening if awaitable
                                           # (a sync hook discards an awaitable)

# for harness and library code
inbox.delivered(*, attempt=None) -> list[Note]   # every attempt's unless named
inbox.retire(ids) -> dict[str, RowState]   # end notes whatever their state; states before
inbox.begin(attempt=None) -> str           # put the current attempt's back, start another
inbox.announce(notes, *, allow_async)      # tells on_delivered
inbox.name -> str | None                   # a shared store's name for it
inbox.store -> InboxStore

Note(id, text, kind="principal", label="", created=0.0, call=None, answer=None,
     images=(), origin=None, hold=False, final=False, command="", redelivered="", passive=False)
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
Settling and putting back are the two ways out of the middle state,
and the harness binds them to the run's own boundaries: a turn's end
settles (`settle()`), and a retry that discards the attempt's messages
puts them back (`begin()`, below), each note where it stood: ahead of anything queued since,
because it was said first, and behind any note still pending from
before it. `restore(notes)` is for a delivery that failed after the drain
(the tool result could not take the text): only those notes go back.
`withdraw` takes back a pending note and nothing else, since delivery
cannot be taken back; `False` says it is too late. A note taken back
ends **withdrawn**, not settled, so a reader can tell "nobody read it"
from "read and done"; `pending()` and `delivered()` list neither.

`retire(ids)` ends notes whatever state they are in, and returns each
one's state before (`pending`, `delivered`, `settled` or `withdrawn`;
an id the inbox does not hold is left out). A pending note ends
withdrawn and a delivered one settled. Either way it is finished for
good: no drain, retry or lapsed lease brings it back. It is for a
producer whose reader is gone while another may come along, which is
how [an ask to a running delegate](../sessions.md#asking-a-delegate-that-is-still-working)
is taken back, and its state before says whether it was read.

**Schedule notes.** A settled fire can call `put_schedule` to coalesce
its report into one pending mechanism note per schedule. The inbox
retains each fire's receipt while its note is pending or delivered and
for `settled_ttl` after it settles or is withdrawn. A repeat with the
same fire key returns `None`. The note keeps recent distinct texts and
counts repetitions. A delegate answer from a fire can use
`put(..., hold=True, origin=name)` to wait for the next turn as well.

`pending()` includes held notes. A held schedule note can wake an idle session.
`drain()` skips them. `drain_opening()` includes them and withdraws
those whose schedule file is missing at head, keeping `final=True`
notes from a schedule that ended itself. A shared store inbox supplies
the file lookup. A custom inbox can pass `schedule_origins`, a callable
that returns the set of schedule names at head.

**Passive events.** Use `put(text, kind="event", passive=True)` for
information that is not worth starting a turn for. A running turn reads
the note at its next tool result (`drain()`). Otherwise it opens the next
turn something else starts. It is visible in `pending()` but cannot satisfy
`wait()`, `await_pending()` or `Wake.next()` alone. Add `hold=True` to keep
it out of a turn already running. A host implementing its own wake policy must ignore passive notes
when deciding whether to start a turn and recheck the trigger at delivery.
Include them with `turn.opening(woken=False)` on a user turn or with
the reports on an independently triggered wake.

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
and the three carry different authority. `ws-cron` uses the workspace
reporting frame. `ws-wake` names the command and, for a fire, the
schedule that produced the text. `frame=` replaces
`default_frame` for a deployment that names its principal differently.

**Images.** A note can carry images (`put(images=[NoteImage(png,
label)])`): a detached `test_app` run's captures come with the note
telling of its end. The rendered text names them under the note's own
text (`[2 images (capture 1, capture 2) come with this note]`), and the
harness hands the model the images themselves beside it, in the order
`note_images(notes)` gives. `render(notes, vision=False)` is for a model
that takes no images: the line then says they were left out, so the
model still knows they exist. `turn.deliver`, `turn.opening` and
`wake.take` take the same `vision`; a harness sends
the images on the notes' own message, after the text. A turn keeps the
notes its opening delivered as `turn.opened`, for a harness that sends
their images with the opening message. The agno toolkit does both: the
notes' images go to the model on the notes' message, and
`agno_images(turn.opened)` turns a woken turn's into agno media.

**Attempts.** A delivery belongs to an attempt: one try at a turn.
Each `Inbox` object has a current one, which `drain`, `settle` and
`delivered` act on unless given `attempt=`, so a caller that never
names one sees a single queue. `begin()` puts back what the current
attempt delivered and nothing settled, then starts another: the agno
toolkit's `begin_turn` calls it, since an agno retry throws the
attempt's tool results away. `Turn.opening()` and `Wake.take()` hold
the run's opening notes in a separate attempt. `begin()` can requeue
tool-result notes while the opening stays with the run.

A host that starts a turn for what is waiting once a run ends hands
it over with `turn.opening()`, or with
[`wake.take`](#the-wake-policy-nontainerwake) for a message of its own.
When the person supplies a prompt, `turn.opening(woken=False)` takes
the held notes and the events so the host can send them alongside that
prompt. Every drain is atomic, so simultaneous deliveries each go to one reader.

**Leases on deliveries.** A turn can die holding notes it delivered:
its process crashed, and nothing will settle its attempt or put it
back. So an `Inbox` object holds the attempts it delivers under until
it settles them or puts them back, and on a shared store renews them every
`beat_every` seconds while it lives (a heartbeat thread that holds the
object weakly). A delivery nobody renewed for `orphan_after` seconds is
abandoned: on a shared store the next `drain`, `pending` or
`wake.take` puts its notes back where they stood in the queue
first, so the next tool result or woken turn in any process delivers
them. An object never recovers its own attempts.
Delivery after a crash is therefore at least once: a note the dead
turn's model had read is read again rather than lost. In memory,
where nothing renews a lease, none lapses either: the notes and the
turn holding them live and die in one process.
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
own attempts, so one process's retry never takes back another's
delivery. It needs a kvgit store of the store's own layout; elsewhere
it raises `NotSupportedError`, as `ws.inbox()` does on a frozen
snapshot or a workspace no store opened.

```python
inbox = store.inbox("analyst")             # or ws.inbox()
inbox = Inbox(store=KvInboxStore(kv, name))   # any kvgit KVStore: Disk (SQLite),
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
wake = Wake(budget=10, regain_every=1200)  # example: regain one wake every 20 minutes
wake.heard()                               # the principal spoke
decision = wake.next(inbox)
# Idle()                                   no wake
# Message(notes)                           principal notes start a turn
# Woken(notes)                             other notes start a turn
# NotYet(at)                               try again at Unix time at
# Spent(notes, say, reason)                budget exhausted or too many failures
text, notes = wake.take(inbox, decision, vision=True)
# Run the turn for Message or Woken, then report how it ended.
wake.ended(status, tool_calls=0)
```

`Wake()` defaults to `budget=None`, so a schedule that re-arms itself
can start turns indefinitely. Set a finite budget to bound model
spend, or `budget=0` to disable waking. The principal speaking refills
the budget. `regain_every` gives back one wake per interval, up to the
configured budget. With `refill=False`, each turn started from the
inbox spends a wake, including a turn from the principal's message.

A cancelled or interrupted turn disables waking until the principal
speaks and the host calls `heard()`. A failed woken turn requeues its
opening notes with the count of tool calls it made and backs off for
one minute after the first failure and five minutes after the second.
After three consecutive failures it disables waking until `heard()`.
`Spent.say` tells the host when to announce the reason once.

The host may use `turn.opening()` and let the turn manage its notes.
To use the opening as a standalone message, call `wake.take` instead.
It takes what is still pending, frames the mechanism and event notes,
then appends any principal text. A `Message` settles immediately. A
`Woken` claim is settled or requeued when the host calls `wake.ended`.
Pass `tool_calls` when the host tracks how many calls the turn made.
The host records delivery when it uses `wake.take`.
[`until_settled`](delegation.md#delegation-nontainersessions) is one
loop built on this policy.

`inbox.wait(timeout)` blocks until a note is pending, which is how an
idle session hears there is something to decide: a change through the
same object wakes it at once, and a shared store is read again every
`poll` seconds, since another process's put wakes nobody here (an
embedder with a push channel of its own can wait on that and call
`pending()` instead). `await inbox.await_pending(timeout)` is the same
from a coroutine.
