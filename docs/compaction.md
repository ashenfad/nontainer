# Compaction

> **Status, 2026-10-08: released in 0.8.8** (`nontainer.compaction`,
> `nontainer.adapters.agno_compaction`), with the contract pinned by the
> harness corpus since. How a long conversation stays inside the
> model's context window. Past a token budget, older turns are
> replaced, in what the model is sent, by one summary. The person still
> sees the whole transcript, and the stored conversation is never
> rewritten. **nontainer owns the record of a fold and its rules**, the
> contract every harness and the studio read; **each loop folds in its
> own way**, and agno's adapter is nontainer's own.
> [Where this stands](#where-this-stands) is the ledger.

## Why now

The studio sent its agent only the last three runs: agno's default when
`num_history_runs` is unset. A delegate's answer wakes its parent as a
run of its own, so after one round of delegation the agent no longer
had the turns in which it had asked. Asked how delegation had gone, it
said it had never delegated. The moving window also changed the start
of the prompt on every run, so from the fifth run on no run hit the
prompt cache.

The fix (nontainer-studio #78) sends every earlier run, so history is
unbounded. agno's tool-result compression summarises old tool results
past a watermark, but it never touches prose or tool-call arguments (a
large `file_write` is all argument), and it has a cost of its own (see
[Tool-result compression](#tool-result-compression)). Compaction is the
bound, and it doesn't use tool-result compression.

## The contract and the folding

Every harness that compacts shares these, and the studio reads them
whichever loop wrote them:

- **The record:** each fold is a `Fold` in the workspace's
  `__compaction__/` plane ([below](#where-the-records-live)), written
  during the turn that made it and landing with that turn's commit.
- **The anchor:** a fold names the last message it covers by that
  message's id in the harness. It is in force only while that message
  is in the history; otherwise an earlier fold whose anchor is, or none.
- **Rewind and fork:** a checkout takes back the folds made after it, a
  full fork carries them, and a fresh fork starts without them.
- **The stored conversation never holds a summary.** Folding changes
  what the model is sent, never what is stored.
- **The event:** a new fold is streamed as `Compacted` (the turn
  events in `nontainer.turns`), which is the embedder's moment to show
  it (with agno's adapter, `on_fold` is that moment).

What a loop decides for itself: when to fold, what a fold covers, what
it splices into a request, how the summary is written, and whether it
folds within a run. agno's adapter is one way, described below; agex
folds its own conversations, within a task's run as well. A loop may
use the core's helpers for the texts and the hard cases, or not.

The harness corpus pins the contract (tier 4,
`nontainer/conformance/harness/compaction.py`): a request over budget
folds and is streamed as `Compacted`; the fold stays in force without
another summary; a second fold takes in the first; a rewind takes folds
back; a full fork carries them and a fresh fork drops them; and no
scenario may leave a summary in the stored conversation. A scenario
crosses the budget with a scripted reply's `input_tokens`, and the
reply to the harness's summary request is a step of its script.

## The short version: agno's folding

- **Trigger:** the request about to be sent is over a token budget.
- **Fold:** every earlier run is summarised into one summary. Only the
  run in progress stays as it is: it holds the person's latest message,
  and its messages are what the harness stores. The next fold
  summarises the previous summary plus the runs since, so there is only
  ever one summary in context. This is what Claude Code's compaction
  does.
- **Record:** each fold writes a record (which runs it covers, the
  summary, and the sizes before and after) into the workspace. Records
  are only ever added. The stored runs are never touched.
- **Model's view:** system prompt, the summary, then any runs after the
  fold, word for word, and the run in progress.
- **Person's view:** the full transcript, with a marker where a fold
  happened that opens to the summary. What the agent remembers is then
  something the person can read.
- **Cache:** one miss per fold. Between folds the start of the prompt
  is stable: the context shrinks in waves rather than through a sliding
  window.

## What agno offers, and why not that

agno 3 (checked on 3.0.11, with nothing new in 3.1's release notes) has
four mechanisms. None is a size-triggered summary of past turns:

| Mechanism | What it does | Problem |
|---|---|---|
| `num_history_runs` / `num_history_messages` | Sends only the last N runs or messages | Old turns are dropped with no summary, and the window moves every run |
| `CompressionManager` | Summarises old tool results past a token limit | Tool results only |
| Offload (`agno.offload`) | Moves oversized tool results to files | Tool results only |
| Session summaries | Re-summarises the session after every run, into the system prompt | Adds to the context rather than replacing anything, costs a model call per run, and changes the system prompt every run |

agno's own compaction (`Agent(compaction=True)`, since agno 3.1.2,
from [PR #9873](https://github.com/agno-agi/agno/pull/9873)) is close
to this design: a derived view over an append-only transcript, a
run-based tail and a size trigger, with a `CompactionRecord` that
removing restores the full conversation. The agno adapter could hand
the agno side to it. The reasons to have our own anyway:

- **It isn't agno-only.** Other harnesses get the same behaviour.
- **Records version with the workspace,** so rewind and fork already do
  the right thing (below). agno keeps its records in an
  `agno_compactions` table beside the conversation.
- **Room for chaptering** later, with no new mechanism.

## Where the records live

The records go in a plane of their own, `__compaction__/`, named in
`planes.py` beside `__conversation__/` and `__cache__/`.

- **Not inside `__conversation__/`.** That plane holds what was said,
  in the harness's own format, and these records are compaction's.
- **One key per fold** (`__compaction__/fold/000001`, and on), never
  rewritten. The latest whose anchor is present is the one in force.
  Earlier ones stay as history, and also let a reader say what the
  agent remembered at any commit.
- **Commit:** a fold made during a turn is written then and carried by
  the turn's next commit, so it lands with the turn that made it.
- **Merge policy is ours,** like the conversation. A delegate's folds
  describe a delegate's conversation and never merge into its caller.
- **Rewind:** a checkout to an earlier commit takes the records with
  the runs. A fold made after that commit is gone with the turns it
  folded.
- **Fork with `inherit="full"`** copies runs and records together, so
  the child starts with the parent's summary and the parent's tail.
- **Fork with `inherit="fresh"`** drops the conversation, and the
  records with it. So does agno_db's `fork_session(...,
  conversation="fresh")`, which keeps the session record but drops the
  runs.

A record names the last message it covers by that message's id in the
harness, its anchor. Ids are opaque strings to the core. agno gives
every message a UUID, stores it with the run, and keeps it in the
copies a later run is sent, so the adapter finds the anchor in the
history it is handed without reading the stored runs. That keeps it
working over any agno db, not only nontainer's.

## The record

```python
@dataclass(frozen=True)
class Fold:
    through: str               # id of the last message folded (the anchor)
    summary: str
    runs: int = 0              # how many turns it covers, earlier folds' included
    tokens_before: int = 0     # the request size that crossed the budget
    tokens_after: int = 0      # the same request, folded (estimated)
    model: str = ""            # what wrote the summary
    at: float = field(default_factory=time.time)   # when it was made
    first: str | None = None   # None = from the start; set for chaptering
```

Basic compaction always folds from the start, so `first` is `None` and
each new fold covers everything its predecessor did plus more. `first`
is there for chaptering: a fold over a range in the middle, with a name
and a projection, is the same record with `first` set.

**Failing open.** If the anchor is not in the history (an edit unsaid
that turn), the record is not in force; an earlier fold whose anchor is
still there takes its place, and with none the full history is sent.
A cut in the wrong place would hand the model a summary of turns that,
as far as the person can see, never happened. An over-long request is
visible and corrects itself on the next fold.

## The core: `nontainer.compaction`

The core is the contract's record plus helpers a loop may use. It
knows ids, token counts and text, and nothing about any harness or
model:

- **Records:** `Fold`, `record(ws, fold)`, `folds(ws)` and
  `in_force(ws, ids)`, the fold a history with those message ids gets
  (`ws` may be a list of folds already read).
- **Policy:** `Policy(budget, window=None)`: `due(tokens)` and
  `fits(tokens)`. There are no knobs beyond the budget and the window,
  and a `window` smaller than the `budget` is refused (`ValueError`).
- **Texts:** `summary_request()` (what to keep: decisions, file paths,
  names, open threads, what was delegated and what came back; what to
  drop; and how to fold a prior summary in rather than stacking them),
  `summary_message(summary)` and `ACK`, the pair spliced in its place.
- **The hard cases:** `reduce` and `transcript` for a history too
  large for one summary request, and `chunks` for one too large even
  then; `estimate_tokens` at four characters a token.
- **`MARK` and `is_ours`:** the id prefix on messages compaction
  inserts, which a session db uses to keep them out of a stored run.

The algorithm, deciding and splicing, is not the core's. It belongs to
each loop, since it depends on how the loop holds its messages and
builds its requests (decided 2026-10-08, in place of a core
`turn.context` over neutral messages).

## The agno adapter

agno calls its `compression_manager` before **every** model call, with
the full message list for that request: system prompt, history and the
current run (`agno/models/base.py`, `should_compress` then `compress`).
The adapter is a `CompressionManager` subclass. It replaces `compress`
entirely and never calls agno's tool-result compression, so it only
applies and makes folds. agno calls the manager only when
`compress_tool_results=True`, so that flag stays on as the gate despite
its name.

- **Applying the record in force** replaces the folded runs' messages
  with the summary, edited in place in `messages`. History messages are
  per-run copies flagged `from_history`, and agno strips everything
  with that flag before a run is stored. The summary messages carry the
  flag too, so the edit changes what the model is sent and never what
  is stored. Each message keeps the `id` it has in its stored run, and
  that is how the adapter maps a fold's run ids to messages.
- **Deciding to fold** happens when the request is still over budget
  after that. The adapter folds every earlier run, so a cut falls at a
  run boundary and never between a tool call and its result; it writes
  the summary, records the fold and applies it, all before the model
  call goes out. The turn waits for the summary, as it does in Claude
  Code.
- **Measuring the request** uses what the provider reported rather than
  a tokenizer. Every assistant message carries the input tokens of the
  call that produced it, and keeps them in the copies a later run is
  sent. So the latest assistant message in `messages` gives the size of
  the previous request, whether that was earlier in this run or the end
  of the last one. Anything after it is estimated at four characters a
  token, and each image by its size: the more of Claude's most for
  one (1,600, `IMAGE_TOKENS`) and Gemini's 258 per 768-pixel tile, so
  the screenshots a tool just returned are counted too. The count is
  exact where most of the request is, and nothing needs `tiktoken` or
  `tokenizers`. Providers differ in what that number holds. OpenAI's
  (and so OpenRouter's) and Gemini's include the tokens read from the
  prompt cache. Anthropic's counts only the
  uncached part and reports cache reads and writes beside it, so for
  agno's Claude (direct, Bedrock, Vertex) those are added. Counted
  alone, a mostly cached request would look small and never fold.
  After a switch to a different provider, the first request is measured
  by the new model's rule from the old one's report.
- **Applying a fold is idempotent.** The message list persists across a
  run's model calls, so the summary pair spliced in before the first
  call is still there before the second. The adapter recognises its own
  messages (by an id it gives them) and leaves them be.
- **The summary call** is made from inside `compress`, through the
  agent's own model. `compress` is not handed the tool list, but
  `should_compress` is, just before, so the adapter keeps it from
  there.
- **The summary's shape** is a user/assistant pair (a "summary of the
  conversation so far" message and a short acknowledgement), so roles
  still alternate for every provider.
- **`on_fold(record)`** is the embedder's hook for showing it: the
  studio emits a transcript marker.
- **A failure inside the adapter** is logged, never raised into the
  agent's model call: the request goes out uncompacted.

**The cache-friendly summary.** The cheapest summary is written by the
agent's own model, sent the same messages the agent was about to be
sent plus one instruction to summarise. Almost all of that request is
already in the provider's cache. A separate cheaper model sees the
history cold, which is cheaper per token and costs more overall for a
long history. The adapter does the former by default; `summary_model=`
gives the latter.

A cache hit needs the request to start the same way, and a provider
puts the tool definitions ahead of the messages (Anthropic does). So
the summary request carries the agent's tool list unchanged, and
forbids calling a tool (`tool_choice="none"`) rather than leaving the
tools out. Leaving them out would miss the cache on the whole history.

Not every provider accepts that. Meta's models on OpenRouter take only
`tool_choice="auto"` and reject `"none"` with a 400, at once and at no
token cost; the fold then takes the reduced path below, which misses
the cache but sends a much shorter transcript. Retrying with `"auto"`
was ruled out: the tools agno hands a compression manager are live
`Function` objects, so a tool call the model made anyway would run a
real workspace tool in the middle of compaction.

**A fold that would not fit.** The summary request is at least as long
as the history it summarises. When that is past the model's window,
the plain request fails, and so does every later turn's: the session
would be stuck. So a fold too large for one request is summarised from
a reduced copy of the history: a tool result past 300 characters is
cut to those, under a note of its length (`[48,213 characters; it
began:]`), and a tool call's arguments past 2,000 characters are cut
there. If that is still too large, it is summarised in chunks, in order
and at message boundaries, each chunk folded into the summary so far.
This path misses the cache and only runs in this edge case. It is what
lets a session recover after a single run outgrew the window.

## Other harnesses

Each harness folds in its own way and writes the same records. agex
owns its loop, so it builds every request itself and can fold within a
run too. A harness built on another framework needs a seam where the
request is assembled, and the ones worth supporting each have one:

- **pydantic-ai:** `history_processors` hand you the message list before
  each request.
- **OpenAI Agents SDK:** a `Session`'s `get_items` decides what history
  goes in.
- **LangGraph:** `pre_model_hook` sees the messages before the model
  node.

Each would map its messages to ids, decide and splice in its own way,
and write `Fold` records; the tier 4 scenarios say whether it keeps the
contract.

## The embedder's side (the studio)

- **Budget:** a per-model watermark, 60% of the model's context window.
  The studio computed the same figure for tool-result compression
  before #79 removed it. The core has no default of its own.
- **Marker:** a transcript event ("Context compacted: 12 turns
  summarised") that expands to the summary. It is a projection of the
  record, so a reload shows it again.
- **Delegates:** a delegate's turn budget is small enough that it
  should rarely fold. It runs the same mechanism if it does.

## Tool-result compression

Compaction doesn't use it, and an embedder using compaction shouldn't
need it. If one enables agno's anyway, it has a cost to know about.
agno rebuilds history from the stored runs every run, as copies that it
drops before storing the run, so it keeps a compression only when it is
made in the result's own run. A result that first crosses the watermark
in a later run is compressed again on every turn after: a model call
each, and a reworded summary that changes the prompt. With every
earlier run sent, that grows with the conversation. The fix (writing
the compression back onto the stored message, which nontainer-studio
#78 did) belongs to the embedder, not to compaction. The studio has
since dropped tool-result compression instead (#79).

## Chaptering, later

Chaptering, as agex does it, is the richer strategy on the same pieces.
The agent itself picks ranges of finished work, names them and writes
each summary, and the originals stay browsable as files under
`/chapters/<slug>/`.

- **Records:** chapters are folds with `first` set, plus a name.
- **Folding:** the agent's own model, with the agex chapter prompt.
- **Originals as files:** the trace projection
  ([curation](roadmap/curation.md#traces-as-files), `nontainer.traces`)
  already renders a conversation's runs as files, and would serve
  chapters too.

None of this needs to be decided to build basic compaction. The one
thing basic compaction must not do is close the door, and a record that
can hold a range is enough.

## Rough edges

- **The seam is behavioural, not a contract.** It relies on agno passing
  `messages` by reference, honouring edits made to it in place, and
  stripping `from_history` messages before storing a run.
  `tests/test_agno_compaction_seam.py` drives agno's real run loop and
  pins all of it, along with the usage on history copies and a summary
  call made from inside `compress`. Its name puts it in the
  `agno-versions` CI matrix.
- **`store_history_messages` must stay off,** which is agno's default.
  agno strips `from_history` messages before storing a run only when it
  is off; turned on, the summary pair would be stored inside the new
  run, in every transcript built from it. The adapter's docs say so,
  and nontainer's session dbs back it up: the adapter gives the
  messages it inserts ids with a marker prefix, and the db drops any
  such message from a run before writing it. That holds whatever the
  agent's flags are, and it is the same recognition that makes applying
  a fold idempotent.
- **agno 2.1.0 has no `CompressionManager`,** and that is nontainer's
  agno floor. The manager arrived in 2.4, but on 2.4 the summary the
  adapter splices into a request is stored with the run
  (`test_the_splice_never_reaches_the_stored_conversation` fails on
  2.4.0 and 2.4.8). The adapter's floor is agno 2.5: the seam and
  adapter tests pass on 2.5.0, 2.5.17, 2.6.0, 2.7.0, 2.8.0, 2.8.5 and
  3.x, and CI runs them on 2.5.0, 2.8.5 and 3.0.1. Imported on anything
  older, or on an agno missing a hook, the adapter raises an
  `ImportError` that says what it needs rather than failing somewhere
  inside.
- **`compress_tool_results` must stay `True`,** or agno never calls the
  manager. The adapter doesn't compress tool results despite the name.
- **One run is not bounded.** Folds cut at run boundaries and never
  touch the run in progress, whose messages are what agno stores. A
  single very long run (a delegate's 60 tool calls, a huge file read)
  can still outgrow the window, and that turn ends in the provider's
  error. The session recovers on the next turn, through the reduced or
  chunked fold above. Preventing the overflow itself means compacting
  within the run, as Claude Code does mid-turn. Here that would mean
  sending the model a different list from the one agno stores, which is
  seam research for later, if this happens in practice.
- **A run folded mid-turn returns once.** A fold made during a run
  cannot cover that run, so on the next turn it arrives in full as an
  earlier run. If it was what crossed the budget, the next turn's first
  request folds again, summarising the summary plus that run: one more
  summary call, and then it settles.
- **The summary is lossy.** That is the trade. The full conversation
  stays in the branch, the person sees all of it, and chaptering's
  browsable originals are the later answer for the agent.

## API

```python
from nontainer.compaction import Policy
from nontainer.adapters.agno_compaction import CompactingCompression

agent = Agent(
    ...,
    db=db,
    add_history_to_context=True,
    num_history_runs=sys.maxsize,          # every earlier run; agno's default is 3
    compression_manager=CompactingCompression(
        ws,
        Policy(budget=120_000, window=200_000),
        on_fold=lambda fold: emit_marker(fold),
    ),
)
```

- **`Policy(budget, window=None)`:** fold once a request reaches
  `budget` tokens. `window` is the model's context length; with it, a
  fold whose summary request would not fit is made from a reduced
  transcript at once, and without it only after the provider refuses
  the plain request.
- **`on_fold(fold)`** is called with each new record.
- **`summary_model=`** writes summaries in place of the agent's own
  model, from a reduced transcript (so without the prompt cache).
- agno turns its `compress_tool_results` flag on by itself for this
  manager; it is the gate agno calls a manager behind. Nothing here
  compresses a tool result.
- The adapter needs agno 2.5 or later and says so when imported with an
  older one.

```python
from nontainer.compaction import folds, in_force

folds(ws)                  # -> list[Fold], oldest first
in_force(ws, message_ids)  # -> Fold | None, the one a history with these ids gets
```

## Where this stands

| Step | State |
|---|---|
| The studio sends every earlier run (nontainer-studio #78) | merged |
| The studio drops tool-result compression (nontainer-studio #79) | merged |
| Spike: the agno seam against agno's real run loop (`tests/test_agno_compaction_seam.py`) | done: holds on agno 2.5 and later (2.5.0, 2.8.5 and 3.0.1 in CI) and on 3.0.1 and 3.0.11, sync and streaming |
| `__compaction__/` plane and the `Fold` record | released in 0.8.8 (`nontainer/compaction.py`, `planes.py`) |
| Core: policy, texts, reduce and chunks | released in 0.8.8 |
| agno adapter (`CompactingCompression`), with the db backstop | released in 0.8.8 (`nontainer/adapters/agno_compaction.py`) |
| Studio: budget, marker event (nontainer-studio #80) | merged |
| Checked against a real model (`openrouter:meta/muse-spark-1.3-contributor`) | done; see below |
| The contract in the harness corpus (tier 4), passed by agno and the reference harness | released in 0.10.0 |
| Chaptering | later; see above |

## Checked live

A studio session on `openrouter:meta/muse-spark-1.3-contributor`, with
the budget lowered to 15k, built a small Python module with tests over
five turns, then crossed the budget on the sixth:

- **The fold:** turn 6 folded the five earlier turns. Its first request
  went from about 19.7k tokens to 7.4k. The record's estimate of the
  folded size, about 11k, ran high in this session; it is four
  characters a token, so it is no bound either way.
- **The summary:** written by the reduced path, since this provider
  refuses `tool_choice="none"` (above). It kept the facts the person
  asked to be remembered, every file with its methods and tests, the
  sandbox quirks met along the way and the workaround for each, and
  the state of the work.
- **After the fold:** asked without looking at any files, the agent
  named the two fixes its first failing tests needed and why its tests
  cannot import `tempfile`, both of which were only in the folded turns.
- **Reuse:** the next two turns applied the same fold with no summary
  call, and their requests were mostly read from the provider's cache.

Before the fold, most of that session's requests missed the cache, with
occasional large hits. That is OpenRouter routing successive calls to
different providers, and it happens with or without compaction; pinning
a provider order for a model is the fix for that, on the embedder's side.

## Open questions

- **A kept tail.** Keeping the last run or two verbatim protects the
  exchange just before a fold. Left out to start; an option to add if
  summaries prove lossy there.
- **Compacting within a run.** See the rough edge above.
- **Manual compaction.** A "compact now" for the person (Claude Code's
  `/compact`) is a fold with the budget check skipped. Cheap to add once
  the fold exists.
- **Summarising a summary.** Each fold re-summarises the previous
  summary, which drifts over many folds. Chaptering's nested summaries
  are one answer; carrying a few key facts forward verbatim is another.
