# Conversation and turns — API reference

Part of the [API reference](../api.md).

## `nontainer.conversation` — the stored conversation

```python
@dataclass(frozen=True)
class Index:
    harness: str                  # "agno", "agex": who can read the record and runs
    session: str | None           # the session it belongs to; a fork rebinds it
    runs: tuple[str, ...] = ()    # run ids, in order
    forked_from: str | None = None
    legacy: bool = False          # read from the old __agno__/ plane (not stored)
    partial: bool = False         # a limited read omitted earlier IDs

read_index(kv, *, limit=None) -> Index | None            # index_of(ws), index_at(provider, commit)
read_record(kv, index=None) -> Any        # the harness's own session record (a copy)
read_runs(kv, run_ids, index=None) -> dict[str, Any]   # by id, one batched read
write(kv, index, *, record=..., runs=None, drop=(), paged=None)     # staged; migrates an old plane
stage_paging(ws, enabled=True, *, harness=None) -> bool
rebind(kv, child, *, parent) -> bool      # a full fork's: the index names the child
wipe(kv) -> bool                          # a fresh fork's: both planes and compaction
clear(kv) -> bool                         # both planes, compaction kept
```

A session's branch can hold the conversation that produced its files,
in any harness's format, in the same commit as those files. Core reads
only the index, at `__conversation__/index`: it is all that forking,
deleting and lineage need. The harness keeps its own record at
`__conversation__/record` and its runs at `__conversation__/runs/<id>`,
and core never parses either. `kv` is the mapping the keys live in: a
workspace's `provider.kv`, a frozen snapshot, or a forked provider's.

A session written before the plane was harness-neutral holds the agno
adapter's `__agno__/` keys. Those read through the same `Index`
(`legacy=True`), and the next `write` moves them, removing the old keys
in the same write. History keeps the old plane, so a checkout or fork
of an older commit reads it again and migrates on its next write.

### Paging long conversations

By default every turn writes the complete ordered list of run IDs.
For a long conversation that adds one run per commit, the stored copies
of that list grow quadratically. Paging keeps the most recent 0–127 IDs
with the header and each complete group of 128 under
`__conversation__/pages/<number>`. Run bodies and session records keep
their existing keys.

**Upgrade every reader and writer before enabling paging.** New versions
read either format and the legacy Agno plane. Earlier Nontainer versions
cannot read paged conversations. The change applies to one conversation.

On a clean, writable workspace with an existing conversation, stage the
migration and commit it. To switch back, pass `False` as the second
argument. A layout change is staged with any other pending work. Discarding
before commit abandons the entire pending buffer.

```python
from nontainer import conversation

with ws.lock:
    base = ws.head
    if conversation.stage_paging(ws):
        ws.commit(info={"tool": "page-conversation"}, expect_head=base)
```

For a new conversation, supply its harness name, for example
`conversation.stage_paging(ws, harness="agex")`. The first turn can
commit the index with its own changes. For lower-level callers,
`write(..., paged=True)` opts in and `paged=False` flattens. Omitting
the argument preserves the current layout. A migration updates only
the index unless the conversation is still on the legacy Agno plane,
in which case the normal migration also moves its record and bodies.

- A positive `read_index(kv, limit=n)` returns the most recent n IDs,
  counting IDs even when a body is absent. A truncated result has
  `partial=True` and cannot be written back. Full reads batch the pages.
- A normal new turn or a checkpoint of the latest run reads a bounded
  suffix. When IDs have missing bodies, or an older ID needs checking,
  writes can read the full index. A deletion near the start can rewrite
  all subsequent pages. Use the conversation APIs for all mutations so
  the header can track whether every indexed ID has a body key.
- With kvgit, a paged header or page write uses a guarded commit. A
  concurrent branch advance raises `HeadMoved` and leaves pending work
  intact. Save any needed changes, discard, refresh, and rebuild the
  update against the new head. A keyed commit cannot split a staged
  paged conversation or silently rebase it over a concurrent write.
- Full forks inherit the layout and rebind the header. Fresh forks and
  clearing the conversation remove the opt-in. Branch merges keep the
  receiving branch's conversation. A checkout restores the format at
  that commit. Switching back to flat leaves paged snapshots in history
  and those snapshots still require a compatible reader.

See [benchmark details](../../benchmarks/conversation_pages.md).

## `nontainer.traces` — a conversation rendered as files

```python
@dataclass(frozen=True)
class TraceRun:                   # one stored run, in the neutral shape
    id: str
    status: str                   # completed | running | paused | cancelled | interrupted | failed
    started: float | None = None  # epoch seconds
    ended: float | None = None
    model: str | None = None
    tokens: TraceTokens = TraceTokens()
    system: str | None = None     # the system prompt; None when the harness keeps none
    events: tuple[TraceEvent, ...] = ()
    # derived: tool_calls, tool_errors, duration, input, reply
    to_dict() -> dict; from_dict(data) -> TraceRun      # the neutral body

TraceTokens(input=None, output=None, cache_read=None, cache_write=None, reasoning=None)
TraceEvent(kind, text, tool=None, args=None, error=False)   # kind: user | assistant | thinking | tool

class TraceSource(Protocol):
    def read(self, body) -> TraceRun    # one run's stored body, in its harness's format
NeutralTraces()                         # the source for runs stored as TraceRun.to_dict()
                                        # (harness name NEUTRAL, "neutral")

TraceCommit(id, tool, added=(), modified=(), removed=(), expired=False)   # paths relative
                                        # to the root; expired: its change can't be read any more
run_ranges(runs, infos) -> dict[str, range]   # each run's commits, by position in infos (oldest first)

Trace(runs, *, session, commit, harness, changes=None, since=None, new=())
    # changes: {run id: [TraceCommit, ...]}, a run not named reads "not known"
    # since: a ref, printed as given; new: the run ids index.md marks with +
    .paths() -> list[str]               # README.md, index.md, system/<hash>.md, runs/<NNN>-<id>/...
    .read(path) -> str                  # rendered on read; FileNotFoundError for any other path
    .files() -> dict[str, str]
```

The design is [curation's](../roadmap/curation.md#traces-as-files). A source
parses one stored run, in its harness's format, into the neutral shape,
doing no I/O; `Trace` renders every file from that shape, so a trace
reads the same whichever harness wrote it. Token counts are kept as the
harness recorded them and never summed, since providers disagree on
what input and output include. `runs` are in the conversation index's
order, and a run's ordinal is its position from 1.

A store maps harness names to sources (`Store(traces=...)`; agno's is
`nontainer.adapters.agno_traces.AgnoTraces`), and
`ws.files.attach(ref, at, trace=True)` mounts the conversation at a
commit as these files ([Versioning](versioning.md#versioning-gated-by-wscaps)).

A commit LANDS a run when its info says `"tool": "turn"` and its `runs`
names the run. `run_ranges` gives each run the commits after the last
landing of any run before it, through its own last landing; other
commits' `runs` keys (agex-ts's fold stamps a count there) don't count.
A fork is a boundary too: every fork lands a `"tool": "ws-git.fork"`
commit on the child (`FORK_TOOL`), and no range reaches back past the
last one before the run's landing, so a forked session's first run
isn't given its parent's history.

The rendering is pinned byte for byte by the trace corpus,
`nontainer/conformance/traces/json/`: each case's runs as neutral
bodies, what each changed, and the `since` ref, with every file they
render to. A port of the renderer reads the runs through its own
neutral source and compares. Which commits are a run's is pinned by the
ws-git corpus (`what-each-run-changed`).

## `nontainer.values` — typed values across a boundary

```python
spec = Spec.of(list[Score], names=None)   # compiled once; Unsupported if it can't be
spec.kinds        # {"data"}: what it needs carried (data, bytes, table, array, live, any)
spec.travels      # no live part, so it can cross a process boundary
spec.types        # the record and enum classes it names
spec.check(value, *, full=False)   # strict; Mismatch says where (at scores[3].total)
spec.decode(encoded_or_blob)    # builds the declared type, or Mismatch

encoded = encode(value, *, limit=None)   # Encoded(tree, parts); Unencodable, TooLarge
encoded.to_bytes()                    # one blob, headed "nt-value/1"
Encoded.from_bytes(blob)              # Malformed for anything else

check(value, tp, *, names=None, full=False)   # Spec.of(tp).check, in one call
decode(encoded_or_blob, tp, *, names=None)    # Spec.of(tp).decode, in one call
kinds_of(tp, *, names=None)                   # Spec.of(tp).kinds, in one call
copy(value)                     # a copy no route reaches the original through
find_live(value, *, full=False) -> str | None  # where a value holds a live object

export_specs({"shape": spec, "result": spec}) -> dict   # specs as JSON data, "nt-spec/1"
load_specs(data, *, module=None) -> dict[str, Spec]     # read back over classes built here
is_shape(cls) -> bool                                   # a class load_specs built
```

These errors are the standard library's kinds, so the module runs in a
guest with no nontainer import: `Mismatch`, `Unsupported` and
`Unencodable` are `TypeError`s, `TooLarge` and `Malformed` are
`ValueError`s.

A harness handing values between the host and agent code (a task's
inputs and result, a delegate's answer) checks them against a declared
type in its own process, and decodes them into that type when they
arrive from another. The rules, the same for both:

- **Strict.** `"42"` is not an `int` and `True` is not an `int`; an
  `int` passes for a `float`. A numpy `int64` is not an `int`.
- **Deep.** A dataclass, NamedTuple or TypedDict is checked field by
  field, not only by class. A pydantic model is checked by its class
  (pydantic checked its fields when it was built) and decoded by its
  own `model_validate`.
- **Sampled when long.** A container of more than `SAMPLE_ABOVE`
  (10,000) items is checked on 30 of them: the first ten, the last ten
  and ten between, the same ones on every run. `full=True` checks every
  one. Decoding always checks every item, since it builds each.
- **Tables and arrays by class.** A DataFrame, a pyarrow table or a
  numpy array is never checked row by row.
- **What JSON can't tell apart decodes either way.** A tuple or a set
  arrives as a list where one is declared, and an enum's value decodes
  as the member. The wire stays plain JSON other languages read.

A spec stands for its type wherever one is taken: `Spec.of(spec)` is
the spec itself, `list[spec]` compiles, and a `HostObject`'s `type` or a
stubbed host object's annotation may be one. A type whose annotations
name the locals of the function that defined it compiles only with
those names, so compiling it once with them and handing the spec on is
how it reaches code that doesn't have them.

**Specs as data.** `export_specs` writes specs out as plain JSON, for a
process none of their classes exist in: a signature's parameters and
result, say. Each type is a tree of kinds, and each record and enum
appears once, by name, in a table the specs share. A record is written
with its docstring and fields (each one's type, whether it's required,
its default where that's plain data, and whether it's keyword-only).
An enum is written with its kind, docstring and members, aliases
included. `load_specs` reads it back over classes it builds: a dataclass
per record (a NamedTuple, TypedDict or pydantic model included) and an
enum of the same kind per enum (a `Flag` stays a flag, so its
combinations still decode), with the same names, fields and docstrings,
shared across the specs, so values made there encode and decode into
the writer's own classes. A field that isn't required and has no
default written defaults to `None`. What a shape leaves behind is
behaviour: methods, validators, and fields the class sets itself
(`init=False`), which run when the writer decodes a value.

The classes `load_specs` builds are shapes (`values.is_shape(cls)`):
loading the same types into the same `module` again gives the same
classes while any of them is in use (and they are let go with the
last), and they pickle as the data they were built from, since no
module holds them. So they work as `PythonConfig.classes` and as the
types of `HostObject(type=)` data on every rung: a worker process or a
dud machine builds them again from that data.

Writing refuses, with `Unsupported`, a live type, two different types
under one name, and a name the reader would refuse (a keyword, a
dunder, a member with a leading underscore). Reading back evaluates
nothing: every name must be an identifier, every node a kind a spec
has, nesting is bounded, and anything else is `Malformed`.

`encode` needs no type. A value becomes a JSON tree; what JSON lacks
rides as numbered binary parts its leaves point to, tagged `"$nt"`:
bytes, tables as Arrow IPC streams, arrays as `.npy` (read back without
pickle). Decoding only ever builds the declared type: a table where an
`int` is declared, or a field a record doesn't have, is a `Mismatch`.

The module imports only the standard library at module level, so a
sandbox without nontainer (a VM guest) can run it from its source;
numpy, pandas and pyarrow are imported only for values of theirs, and
pydantic never is.

## `nontainer.turns` — the turn, and what it streams

```python
ws.turn(run_id=None, *, resume=False, inbox=None, harness=None) -> Turn
ws.turns.begin(...) -> Turn          # the same, spelled for hook-based loops
ws.turns.current -> Turn | None      # the turn open now
ws.turns.for_call() -> Turn | None   # the turn a call starting now belongs to

with ws.turn(run_id, inbox=inbox, harness="mine") as turn:   # or async with
    ...                                  # the loop: model calls, tool calls
    turn.complete(body=run, record=...)  # or leave the block normally
turn.bind(run_id)                        # once, for a loop that mints the id
turn.run_id, turn.open                   # the run it names; whether it is still open
turn.scope                               # this attempt's scope ("turn-5c1e…"), which
                                         # its calls carry; closed on a stopped end
turn.deliver(*, vision=True) -> (text, notes)   # the queued notes, for a
                                         # message of their own after the round
await turn.adeliver()                    # the same, awaiting on_delivered
turn.sending()                           # a model request is going out: the
                                         # notes delivered so far are sent
turn.collect() -> list[Note]             # the notes alone, to place yourself
turn.opening(*, vision=True, woken=True) -> str | None   # a woken turn's first message: what
                                         # is waiting, rendered; None when nothing is
await turn.aopening(*, vision=True, woken=True)      # the same, awaiting on_delivered
turn.opened -> list[Note]                # the notes the opening delivered
turn.interrupt(message, *, body=None, record=...)   # an error to resume from
turn.end(status, *, body=None, record=..., message=None) -> str | None
turn.status, turn.commit                 # how it ended; the commit it landed
```

A turn is the span in which one run of a harness's loop drives the
session, and a workspace has one open at a time (another refuses with
`TurnInProgress`). Ending it does, in order:

1. stores the run's `body` under its id when one is given (and the
   harness's session `record`), the run joining the conversation's index
   (`nontainer.conversation`; `harness` names who wrote it);
2. settles what the inbox's current attempt delivered;
3. lands **one** commit with everything the turn left staged, stamped
   `{"tool": "turn", "runs": {run_id: status}}`, plus `"message"` when
   one is given. Nothing commits when nothing changed.

A turn that ends `cancelled` or `interrupted` first closes its scope
(`turn.scope`, fresh for every attempt, a resume of the run included)
in the call table attached to the workspace (`Toolset` attaches its
own): the calls the attempt started are killed, and a tool call still
on its way when the stop came runs nothing (`ScopeClosed`), whichever
reaches the table first. So a host stops a turn by stopping its loop.
An earlier turn's detached calls are in other scopes and run on, and a
turn that completes closes nothing. With no turn open, a call belongs to
the last turn if it was stopped, and to none otherwise
(`ws.turns.for_call()`).

When storing the run raises, the stored conversation is left as it
was and the attempt's notes go back in the queue rather than
settling, since no stored run holds them; the error goes on. A
status that is not a `RunStatus` is refused with `ValueError` and the
turn stays open; a second end raises `RuntimeError`.

Notes reach the model as tool results land: call
`turn.deliver()` as each one lands, and it hands back what is
queued in the inbox, rendered for a message of their own. Send the round's notes in one user
message after its tool results, the text of each delivery joined: a
model reads that slot as someone speaking, where text inside a tool
result can read as the tool's output, or as an injection. A harness
that can only add text to a tool result renders the notes marked
itself (`turn.collect()`, then `inbox.render(notes)`; see [the
inbox](inbox.md#the-inbox-nontainerinbox)). The notes are delivered,
not settled, until the turn ends; notes that cannot be rendered stay
queued for the next result, and a tool that raised delivers nothing.
The inbox's `on_delivered` hears of each delivery. `turn.collect()`
hands over the notes alone, to render yourself (and
`inbox.restore(notes)` if that fails). A note can carry images of its
own (`note.images`, a detached `test_app` run's captures): the text
names them, and the harness sends the images on the notes' message,
after the text, or, for a woken turn, with the opening message, whose
notes stay on `turn.opened`. `vision=False` is for a model that takes
none: the text then says they were left out.

The model is sent a round's notes only once its last call ends, so
until then a note from the person that `deliver` handed back still
counts as waiting: it detaches the round's next call
(`Toolset(calls="fork")`) and ends a delegate wait, as a queued one
would. Call `turn.sending()` as each model request goes out, and none
counts any more.

A woken turn opens with `turn.opening()`. The opening notes settle
with the turn. They return to the queue if rendering fails or if the
woken turn fails. A turn started by the person can use
`turn.opening(woken=False)` to take held schedule notes and events and
include them alongside the person's prompt. A host that sends the queued
notes as its own standalone message can use `wake.take(inbox, decision)`
and report the outcome to `wake.ended`. See [the wake policy](inbox.md#the-wake-policy).

**Attempts.** Tool-result notes belong to the inbox object's current
attempt. Each opening keeps its own attempt through the end of the
turn. See [the inbox](inbox.md#the-inbox-nontainerinbox).

Leaving the `with` block normally completes the turn; a
`CancelledError` (or any other `BaseException` that is not an
`Exception`) cancels it, any other exception fails it, and the
exception goes on. A block that ended the turn itself is left alone.
`ws.turn(run_id, resume=True)` continues an interrupted run in place,
which the conversation must hold. A cancelled or failed run should be
kept with a closing note, in the harness's own format, before the end;
for agno that is `finish_turn` (see the agno adapter below). Tool calls
still commit per call under `commit="call"`; while a turn is open, the
agno db and `tk.end_turn` leave the run's commit to it.

```python
RunStatus = Literal["completed", "cancelled", "interrupted", "failed"]   # RUN_STATUSES

RunStarted(run_id)                         # first, always
TextDelta(text), ThinkingDelta(text)       # streamed model output
ToolStarted(call_id, name, args)
Delivered(notes: tuple[DeliveredNote, ...])  # before the result it rode on
ToolEnded(call_id, name, result, is_error)
Usage(input_tokens, cached_tokens)
Compacted(through, runs, first, summary, tokens_before, tokens_after)
RunEnded(status: RunStatus, message)       # last, always

DeliveredNote(id, text, kind, label, call, answer)  # answer: a delegate's Answer
DeliveredNote.of(note), Compacted.of(fold)  # from an inbox Note, a compaction Fold

TurnEvent = Union[...]                     # the nine above (TURN_EVENTS)
event_from_dict(data) -> TurnEvent         # the reverse of dataclasses.asdict;
                                           # ValueError for an unknown kind
```

One vocabulary for what a turn streams, whatever loop produced it.
Each event is a frozen, keyword-only dataclass whose `kind` is its
class name (`RunStarted(run_id="r1")`); the JSON Schema of the union is
`nontainer/conformance/schema/turn_event.schema.json`. It is the live
stream only; stored formats stay the harness's own. A harness that
owns its loop yields them directly; the agno adapter's
conformance harness maps agno's run events onto them. What each status
means, and the harness corpus that checks a harness against the
contract (`nontainer.conformance`: tiers 0–5, `AgnoHarness`, and
delegation through `nontainer.adapters.corpus_delegates`), are in
[extending.md](../extending.md#a-harness--the-loop-that-drives-a-session).

