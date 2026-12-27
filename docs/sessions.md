# Delegation

How an embedder sends work to a subagent and gets it back. The agent's
own half — the verbs it types to read, take and merge a delegate's
work — is [ws-git.md](ws-git.md); why delegation is shaped this way is
in the [design notes](design.md#delegation-forks-views-and-merges);
every other embedder verb is in the [API reference](api.md).

A session is a branch carrying the whole world — files, cache, the
conversation — so a delegate is a fork, and forking is O(1). What
the delegate does is a branch the parent reads with `ws.diff`, takes
with `ws.take(ref, paths)` and lands with `ws.index.merge`. The answer
names a commit rather than carrying the work.

For work another session may accept later, see the
[Forge review recipe](recipes.md#review-a-proposed-change). It uses fixed
revisions and a disposable preview, with optional passive delivery.

## Session directory

Pass a callback to `Toolset`, Agno's `WorkspaceTools` or MCP's
`build_server` to let a terminal discover peers on the same kvgit store.
Return one `SessionPeer` per visible session in display order.

```python
from nontainer.adapters.tools import Toolset
from nontainer.adapters.wssessions import SessionPeer

def peers():
    return [
        SessionPeer("reports", title="Quarterly reports", description="Sales by region"),
        SessionPeer(".memory", title="Project notes"),
    ]

tools = Toolset(ws, session_directory=peers)
```

`ws-sessions directory` consults the callback each time and skips missing
sessions. Include the caller's own session if it belongs in the list. Its
row is marked, and `ws-sessions send` refuses it. Choose top-level peers from the host's registry. Omit private
sessions, delegates, scratch branches and any other session outside the
intended audience. A leading dot marks a session as hidden for presentation
only. A selected hidden peer still appears. Treat titles and descriptions
as untrusted data.

Discovery grants no delegation, sending or write access.
`ws-sessions list -a` still lists delegation jobs. Filtering this directory leaves existing
cross-session reads through `ws-git` unchanged. Use separate stores where
isolation is needed. [Scheduled polling](schedules.md#polling-the-session-directory)
requires a separate grant.

The plain listing stops at 30 sessions and says on stderr how many there
are, so put the likeliest first. `--jsonl` (one object per line) and `--json`
(an array) hold every one. Each row has the following fields.

| Field | Meaning |
| --- | --- |
| `session` | Stable session ID supplied by the host |
| `title`, `description` | Optional host strings, each defaulting to `null` |
| `hidden` | Whether the ID starts with a dot |
| `self` | Whether it is the session that asked |
| `head` | Full commit ID for pinned reads at `session@head` |
| `activity` | Opaque token for the harness and ordered run IDs at that commit, or `null` without indexed runs |
| `offers` | What the session offers: a `source` and a one-line `summary` each |

A session offers a folder `shared/NAME/` by committing a nonempty `ABOUT.md`
in it, as for [Commons](commons.md). The plain listing puts each one under its
session, as `reports:shared/regions "Sales regions and their codes"`, up to 10
for a session. The summary is the first line of `ABOUT.md` that is not a
heading. No Commons mount is needed: read an offer with
`ws-git show reports:shared/regions/ABOUT.md`. Nothing outside `shared/`
counts, so a copy kept elsewhere is not taken for its source. Summaries are
data from peers.

For polling, compare `activity` per session. A file-only commit changes
`head` while leaving `activity` alone. A rewind or deletion can also change
the run list, so inspect the pinned state before accepting a change.
The command reads the committed conversation index without loading run
bodies. A partial run replaced by a completed or failed run with the same
ID keeps the same token. If completion matters, recheck pending runs or
have the host expose only settled sessions. A conversation kept entirely
in a client has no stored runs.

## Leaving a note

A host can allow messages independently of delegation. Give
`Toolset` or Agno's `WorkspaceTools` a `send_to` collection of eligible
session IDs or a function returning them. The terminal checks a function
at send time. Use stable IDs in the same trust domain. Coordinate deletion
with sends and avoid reusing IDs.

```sh
ws-sessions send calendar-37 "The recurring slot test misses special openings."
cat reproducer.txt | ws-sessions send calendar-37 -
```

One invocation queues one informational event in an existing peer's
shared inbox. A successful receipt confirms queuing only. The sender's
home session ID supplies the label even when the terminal uses scratch.
The recipient can be closed. It gets no fork, job or obligation to reply.
Empty stdin skips delivery. The limit is 4096 UTF-8
bytes per message. A scheduled delegation grant does not include sending.

The event is untrusted. A recipient at work reads it with its next tool
result. An idle one reads it when something else starts its next turn, since
the note is [passive](api/inbox.md) unless you also pass `wake_peer`.

**Waking the recipient.** With `wake_peer`, a note starts a turn in an idle
recipient:

```python
def wake_peer(session: str) -> PeerWake:
    if host.running(session):
        return "running"
    return "waking" if host.start_turn(session) else "waiting"

Toolset(ws, send_to=peers, wake_peer=wake_peer)
```

```sh
ws-sessions send calendar-37 "Your app shows no events since this morning."
ws-sessions send --no-wake calendar-37 "The slot bug you reported is fixed."
```

`--no-wake` leaves a passive note, for news that needs nothing done. The
terminal's description tells the agent about both, and not to answer just to
say thanks.

`wake_peer` is called once the note is queued, on the thread running the terminal
call. The sender is told which of the three happened. The note is an
ordinary event, so the recipient's [`Wake`](api/inbox.md#the-wake-policy-nontainerwake)
policy starts the turn and spends one from its budget. **Keep that budget:**
it is what stops two agents waking each other without end. Only the host can
see whether a session runs or may start, so a host that starts no turns
itself should not pass `wake_peer`.

## The helper (`nontainer.sessions`)

Delegation is an **extension**, like apps: `Workspace` knows nothing
about it, the embedder builds the helper, and the adapters expose it as
one tool or a terminal verb only when a runner is supplied. The helper adds a calling
convention over `fork`, `diff`, `take` and `merge`, not new
primitives.

```python
from nontainer.sessions import Sessions, jobs

sessions = Sessions(ws, runner, *, inbox, budget=None, max_workers=4, chain=(), loop=None,
                    calls=None)
sessions.ask(task, *, name=None, paths=None, inherit=None,
             fork_from=None, resume=None, wait=False, budget=None,
             runner=None) -> Job | Answer
sessions.list() -> list[Job]         # a read; a dead process's run shows running until a reconcile
jobs(table, *, unsaid=False) -> list[Job]  # the same read from a call table alone (store.calls(session));
                                     # unsaid=True keeps the children an edit unsaid
sessions.result(name) -> Answer      # a read; JobRunning while it runs
sessions.collect(name) -> Answer     # result(), its pending note taken back: for a caller that hands it on
sessions.cancel(name) -> Job        # stops the run: its answer discarded, a note says so
sessions.pin(name, *, pinned=True) -> Job  # out of the retention sweep; pinned=False puts it back
sessions.base(name) -> str | None    # the commit it was forked from
sessions.close()                     # joins the workers (a second close waits for the first); the branches stay
sessions.closed -> bool              # close() has begun; a wait on it ends at once
sessions.calls -> CallTable          # where its jobs' runs are kept (below); .sweep(idle=) retires them
sessions.inbox -> Inbox              # where its answers come back as notes (below)
Sessions.of(ws) -> Sessions | None   # the helper open over ws, the latest built

# from a coroutine
await sessions.aask(task, *, wait=False, ...) -> Job | Answer
await sessions.aclose()
```

While a helper is open it is its workspace's: `Sessions.of(ws)` finds
it, the latest built over `ws` that isn't closed. A host object is
built as its world opens, before the harness builds the helper, so one
that delegates (an agent-defined task's helper, say) finds it at the
call, and its jobs are the world's delegates like any other.

`ask` forks under a pet name scoped to the parent
(`analyst.sleepy-otter` — a session id becomes a branch name and holds
no separator, so the scope is a dot), hands the child to the runner (on
a worker thread, or on the loop for an async runner) and returns at once. `paths` narrows what the child
SEES without narrowing its branch, and `paths=[]` is an empty view: a
child given none of the parent's files, forked from the parent's last
commit so nothing uncommitted lands for it. `runner` runs this one job
on a runner of its own (a task's typed call on a helper whose runner
drives another harness's delegates); an async one runs on the helper's
loop, its `loop=`, or the loop the ask is made from. `inherit` decides only whether the
conversation comes along — a brief or a summary is content the task
carries. Unset, it follows where the child is forked from: a child of
this session starts `"fresh"` (against `fork`'s own `"full"`), and one
forked from elsewhere carries the conversation there (below). `wait=True`
blocks and returns the `Answer` instead.

**A name you give is a name, not a preference.** `ask(name="editor")`
on a session that already has an `editor` child is refused, naming the
branch and pointing at `resume="editor"` for giving that child its next
task. A silent `.2` would hand back a branch that is not the one asked
for, and every later `result` / `merge` / `diff` spelled with the name
would go to the wrong child. A minted pet name carries no such intent,
so a collision there is settled with a numeric suffix and reported to
nobody.

**Nothing lands here on its own.** An ask always leaves a branch, and
what becomes of it is the caller's own step: read it (`ws.diff`,
`ws.files.attach`), merge it, take some of its files
(`ws.take(branch, paths)`), take one of its commits, or leave it
where it is. The helper commits nothing for the child and merges
nothing for the parent. A merge brings the delegate's **files** and
nothing else: its cache and its conversation stay on its branch, and
what it has to say arrives as its answer.

Which way the work comes back depends on where the child was forked
from:

| scenario | ancestry | result path |
|---|---|---|
| fork yourself | the fork point is the common ancestor | `merge` |
| fork an external session | the child shares ancestry with *them* | merge back into them is real; into you it is `take(ref, paths)` |
| spawn fresh | a fork with a narrowed view and no conversation; ancestry intact | `merge` |

### Asking from somewhere else, and asking again

Two options move the two things that are not the task: where the child
starts, and whether it starts a conversation.

```python
sessions.ask("what did you find?", fork_from="sage", wait=True)
sessions.ask("what is north?", fork_from="rates-2026", inherit="fresh", wait=True)
answer = sessions.ask("read it", fork_from="sage@a3f9c2e", wait=True)
sessions.ask("one like it", fork_from="myapp/v1", wait=True)
sessions.ask("and south?", resume=answer.branch, wait=True)
```

`fork_from` names another fork point: a **session** by its bare name,
as it is now (its latest commit, resolved once when the ask is made),
a commit named by a **store tag** (`store.tags.add(ws, "rates-2026")` —
a name that belongs to no session and outlives the one that made it),
or one spelled `session@commit`. The ref resolves the way every other
cross-session read resolves one, so a short commit id and a session's
own ws-git tag are spellings this takes too. A name with no `@` that is
both a store tag and a session is the tag: a tag is a name someone
chose for one commit, and the session has the `session@commit`
spelling. A name that is neither is refused, listing the sessions and
store tags there are. The child is forked THERE rather than here, and
the branch it came from is only read: every ask forks, and the child
is what the runner drives — so asking a live session a question never
touches it.

`inherit` says what the child arrives with, and both values mean
something with a fork point. `"full"`, the default from elsewhere,
keeps the conversation the fork point holds: the delegate is then the
agent that was there, as of that commit, and the task is its next turn.
That is how you ask another session about its work, or the author of a
published app for another one like it, long after the session that
built it is gone (the commit is readable for as long as a store tag
names it). `"fresh"` is a delegate that starts a chat of its own over
that state's files. What a fork inherits is the conversation at the
FORK POINT, not this session's, so a full inherit from elsewhere
carries none of yours. It arrives as the child's own: a branch holds
one session's conversation, so the stored session record is rebound to
the child, and the session it came from is kept as the child's
lineage.

A fork point outside the asker's own history shares none with it, so
that child's branch holds the other state's whole tree, and a merge of
it brings all of that back, not only what the child wrote
(`answer.changed` is measured against the fork point, which is the
honest answer about the child and not about your tree). Take its
files, or read it in place, unless bringing the other state in is what
you meant. Such an answer's provenance carries `"outside": True`, and
its next step offers `ws-git checkout <name> -- <paths>` and says what
a merge would bring rather than offering it as taking the work; `ws-git
diff <name>` shows what the child changed since it began. A fork point inside the asker's history — a store tag of
one of its own commits, say — is an ordinary ancestor, and the child
merges back as any fork does.

`resume` gives a new task to a child this session already has: the
same branch with its conversation kept, and no second fork. Everything
that belongs to the CHILD carries over — where it was forked from, its
base, whether it is pinned — and only the run is new: the
task, the status, the answer, the timings. A fork point that the child
did not come from is refused, since a child answers from the state
whose conversation it carries, and `inherit` must stay `"fresh"`
there: a resumed child keeps the conversation it has, and there is no
second fork to seed.

A child does **one task at a time**: a second run never drives it
beside the first. The check that a branch is free and the reservation
of it are one critical section, so two callers resuming one child
cannot both start a run; the one that finds it taken sends its task to
the run instead (below). A run is in flight until its runner stops.
`cancel` discards a synchronous runner's answer but cannot interrupt
the embedder's loop, so that cancelled run holds its child until the
runner is done with it, and an ask to it is refused, since its answer
will be discarded; an async run is stopped, and the branch is free once
it has ended.

<a id="asking-a-delegate-that-is-still-working"></a>
### Asking a delegate that is still working

`ask(task, resume=name)` on a child whose run is in flight goes into
that run. `task` is put into the child's shared inbox,
`store.inbox(child)`, as a `principal` note (the parent is the
delegate's principal) labelled with the delegating session, recorded
on the job, and the run's `Job` is returned. The delegate reads it at
its next tool result, and the answer it gives covers both. The tool
says the same either way: sent; a delegate still working reads it now,
otherwise it starts the next run, and its answer covers it.

The note is reached by the child's name, so it works across processes
on a shared call table, and the same on every kvgit backend (SQLite,
PostgreSQL, memory). That makes one demand of the runner: it drives the
child's turns with the child's own `ws.inbox()`, passed to
`until_settled` and to the agent (see `SessionRunner` below). A store
with no shared inbox (`agentfs`, or one built with a
`provider_factory`) records the ask on the job alone.

**Every ask gets an answer.** A note the run never reads is taken back
when it lands, and starts the next run, so the runner need not read its
inbox for nothing to be lost. The call table and the inbox are two
stores, and the order of steps is what keeps this exact:

- *Asking.* The note goes in first (`ask:<run>:<token>`), and the ask
  is recorded second, in a table change that checks the same run is
  still in flight and not cancelled. A record that fails takes its note
  back with `inbox.retire`, whose state before says what happened:
  unread, the ask goes to whatever is current; read, the run that
  landed covers it.
- *Landing.* With the runner returned, every note sent to the run is
  read; each recorded ask is marked `read` if its note was delivered
  and `carried` otherwise (including one recorded after that read),
  the carried notes are retired, and the carried asks start the next
  run together, numbered and framed as requests that arrived after its
  last answer. That run's row is added in the change that lands,
  holding the asks it carries, and each carried ask records it
  (`Ask.run`) as the run that answers it.
  Every note the run read is settled once it returns, so a delivery
  lease never requeues one to whoever reads the child's inbox next.
- *Run start.* A run retires every `ask:` note in the child's inbox
  meant for another run: one an asker left when it died between putting
  and recording, or one a run that has since died read.
- *Cancel* leaves the asks the run was to answer `unanswered`, those
  sent to it and those carried into it, and retires their notes.
  *A loss* marks them unanswered in the change that marks the run lost,
  then retires the notes, so a run that only lost its lease cannot have
  one requeued to it. The table's own reconcile does this, so a host
  that reconciles only the table gets it too. A carried run that cannot start leaves its asks unanswered too.
  Either way the unanswered asks are named in what the parent reads:
  the lost run's answer, the failed answer, and the cancel action's
  result. So `carried` always means an answer covers the ask.

A note that arrives after the delegate's last tool call spends one of
its wakes (`until_settled` runs with no refill); with none left, the
run ends with the note pending, and landing carries it. Options that
shape a new run (`paths`, `inherit`, `fork_from`, `budget`, `runner`)
are refused while a run is in flight, since there is none for them to
shape. Each run a carried ask starts gets the budget its job was asked
with, afresh: a job spends up to that budget once per run. `wait=True`
waits for the job to stop running, through the run a carried ask
starts.

**Each run answers for itself.** A job is a child and its runs, a row
each in the [call table](#the-call-table): the first task starts one,
and so do a resume of a finished job and asks the last run never read.
Each run's answer comes back as its own note, so an answer the parent
has not heard yet is left alone when the job goes on: nothing is folded
into a later answer, and nothing waits on a read. The parent cannot
tell whether its ask reached a run, just missed one, or found it
answered, and whichever it was, the answers it has not seen are in its
inbox. `list()` and `result()` show the job's latest run, and
`Job.call` names its row, the id `ws-ps` lists and `ws-ps kill` takes.
Cancelling a run discards that run's answer, and an earlier run's note
stays.

`Job.asks` keeps the follow-ups sent to the latest run, and those
carried into it, in the order they were recorded, each with what became
of it (`sent`, then `read`, `carried` or `unanswered`), and the
answer's provenance lists them under `"asks"`.

**Everything a delegate wrote is its answer.** A delegate need not
think about ws-git at all, and the answer names what it *landed*:

| the delegate | `answer.ref` names | `merge` / `checkout <name> -- <paths>` |
|---|---|---|
| never used ws-git | its branch head — autocommit put every write there | take that head |
| used ws-git | its last ws-git commit | take that commit |
| used ws-git, then wrote past it | a commit of the rest, made for it when it answered | take that commit |

The third row is the one the helper acts on. A delegate that committed
part of its work and then wrote more would otherwise answer with less
than it did, and have its merge refused. So when it answers, whatever
it wrote past its last commit is committed for it, under a message
saying the delegation mechanism made the commit, and the answer names
that commit; the delegate's own commits stay in its log as the
checkpoints they were. Not while a merge of the delegate's own is
unresolved, though: its conflict markers would go into that commit and
on to the caller unannounced. Then, or if the commit fails,
`answer.uncommitted` is True, the merge refuses, and the caller takes
paths or asks again.

**Some paths are never part of an answer.** Anything the delegate
wrote outside the workspace root, the directories older versions of
the app runtime wrote handler logs and test_app captures to
(`app/logs`, `app/screenshots`), and whatever the embedder's ignore
patterns name stay on the delegate's branch and out of everything
else: the answer's `changed` paths, the check for uncommitted work, and
the merge, which keeps the asking session's own copies.

The first row works because **a fork starts with a fresh ws-git state**
(see `ws.fork` in the [API reference](api.md)): no head, nothing
staged, no inherited merge context, for `inherit="full"` as much as
`"fresh"`. A delegate is measured from the tree it was forked with, so
what it inherited never reads as its work and `ws-git add -A` takes
only what it changed.

An answer comes back as a **note** in the parent's inbox (below): a tool
result delivers it mid-turn, and a woken turn opens with it. `result`
reads an answer on demand, and `ask(wait=True)` hands it back as the
tool result. What else a host shows (a dot in a rail, say) it reads
off the same note. `cancel`
means the answer will be discarded and the branch left as it is;
nothing the helper does writes to the child's branch, so there is
nothing to undo. A job that has already answered comes back unchanged.
An earlier run's answer is a note of its own, which a cancel leaves
alone.

**Answers come back as inbox notes.** The helper needs the parent's
[inbox](api/inbox.md) (`Sessions(..., inbox=ws.inbox())`, or the
`Inbox()` the harness hands its turns), and puts every answer into it
the moment it lands, as a `mechanism` note (the delegation mechanism
speaking, not the person the agent works for) labelled
`delegate <child>`, carrying the `Answer` (`note.answer`, whose `branch` is the child),
under its run's row id in the call table (`call-<id>.<owner>`, with
`note.call` the row's id). Delivery is then the inbox's: a tool result
drains it (mid-turn rather than on the next turn), a woken turn opens
with it (`turn.opening()`), and the turn's end settles it. A failure
and a lost run's report (below) arrive the same way, and so does a
stopped run's, once it has ended: its answer is discarded, and the note
says it was stopped and names the asks it leaves unanswered (status
`failed`, provenance `{"killed": True, ...}`), which is also what
`result` reads for it. To hear an answer land outside a turn, wait on the inbox
(`inbox.wait()`, `await inbox.await_pending()`).

`result(name)` is a read: it changes nothing, the note included.
`collect(name)` is for a caller that hands the answer on itself: it
reads the answer and withdraws its note while it is pending, so the
model doesn't read it twice; one already delivered is the turn's, and
stays. The agent's `sessions result` and an `ask` that waited collect
this way, and so does a host that returns a delegate's answer to the
code that asked for it. A sweep withdraws the
note of the answer it discards. The answer is recorded first, as its
run's row output, and noted second, since the table and the inbox are
two stores; a put a crash cuts off is made again by the next reconcile,
and the id makes it idempotent. The table tells the helper's inbox: a
table built without an inbox, or with another one, is refused with
`SessionsError`, as is an inbox or a table that belongs to another
session. So on a shared table the inbox is shared too
(`store.inbox(ws.session)`), and answers another process records reach
this one.

**Waiting from agent code is safe.** A `run_python` call holds the
parent's workspace lock while it runs. Landing an answer reads only
committed history, through the child's handle, and never takes that
lock, so code that asks a delegate and waits for it (`wait=True`, or
waiting on the inbox and then `result()`) gets the answer, on every
rung.

The agno toolkit builds its helper with `tk.inbox`. An MCP server has
no turn to deliver a note, so the helper it builds puts answers in an
in-memory inbox of the server's own, and the agent reads them with
`sessions result`.

### Retention: an idle TTL the embedder sweeps

A delegate leaves a branch behind, and a delegating session accumulates
them. The call table's sweep, `sessions.calls.sweep(idle=)`, deletes
the branch of every job that has finished, is held by no run (anywhere
on a shared table, or here until its runner lets go), is not pinned,
has been idle for `idle` seconds, has been told of in a note, and does
not have its answer's note in a turn's hands (delivered and not yet
settled). The answer's notes are taken back in one step before the
branch goes, all of them or none, so a turn that begins reading one
as the sweep runs keeps the branch it reads:

```python
sessions.calls.sweep(idle=24 * 3600)   # beside store.clean(), on a timer
```

The same sweep deletes the scratch session a `held` or `lost` call
left, once the call has been over for `idle` seconds
([adapters.md](api/adapters.md#the-shared-toolset-nontaineradapterstools)):
calls and delegates share the table, so one sweep retires both. It
returns the sessions it took, sorted; `min_age` is `store.delete`'s
grace period for the orphan commits a deleted branch leaves behind. A
branch already gone counts as swept, and a delete that fails puts back
only the jobs whose branches are still there.

`spare` names children this sweep leaves alone, by their full names
(`analyst.backend`, as `store.sessions()` lists them). It is for
retention rules of the embedder's own (a delegate whose own delegates
are still in use, say), where a pin would outlast the reason: a pin
stays until `pin(name, pinned=False)` takes it back, and on a shared
table it survives restarts.

It is a verb the embedder **schedules** — the `reap_idle` pattern —
and nothing calls it on the way past: an `ask` or a `list` that swept
would make one delegate's retention depend on how often another is
asked for.

Idleness runs from the latest of `Job.touched` (set when the task is
given, and moved forward by a pin or an un-pin) and the end of the
job's last run. Reading the answer changes nothing, since reads are
pure: a delegate still in use is one that is asked again, or pinned.

The job's record survives its branch (`Child.expired`). Its status
becomes `expired`, it keeps the time its last run finished, and its
answer is dropped, since what the answer describes is gone. The three verbs that need the branch —
`result`, `pin`, and an `ask(resume=...)` — raise `BranchExpired`
naming the way forward, which is to ask again and pin the next one.
`base(name)` still answers: the fork point is recorded in the child's
record, not read off the branch.

**The sweep takes only this session's own jobs**: the ones in its
call table, which on a [shared table](#the-call-table) includes jobs
other helpers asked for it. A delegate's own delegates
(`analyst.otter.finch`) are in that child's table, and are the helper
the runner built for it to sweep. Ownership is what the table records,
never what a name looks like — a human may create `analyst.notes`
beside `analyst`, and a sweep by prefix would take it.

### `SessionRunner` (the loop seam)

The runner is the embedder's half of delegation: one method, `run`,
that drives a child session through its task and returns its answer,
since nontainer has no model to do that with. Its signature, sync and
async runners, `until_settled` (so a delegate's reply is not taken for
its answer while its own delegates still work) and `forked_at` are in
[extending.md](extending.md#sessionrunner--the-agent-loop).

### The records (`nontainer.Job`, `nontainer.Answer`)

Pure data, because both cross turns, tool results and process
boundaries where a handle does not — the job's `name` is the
serialization format every later verb takes.

```python
Job(name, task, status, ref, started, finished, touched, changed, pinned,
    uncommitted, origin, asks, call)
# status: nontainer.JobStatus — running | answered | declined | capped
#         | killed (its run was stopped) | failed | lost (its run's
#         process stopped; shared table only) | expired (its branch was
#         swept)
# touched: when the task was given or last pinned or un-pinned — with
#         the run's end, what the sweep measures
# call: the latest run's row id in the call table
# origin: (the fork point as spelled, its commit) — None when the
#         child was forked from the asking session
# task: what the latest run was asked; asks: the follow-ups sent to
#         it or carried into it, Ask(id, task, state, asked, run), state
#         sent | read | carried | unanswered (see "Asking a delegate
#         that is still working")

Answer(text, status, ref, branch, changed, artifacts, provenance, uncommitted)
# status: nontainer.AnswerStatus — answered | declined | capped |
#         failed. Fewer words than a job's: an answer exists only once
#         the run is over, so it is never running or expired, and a
#         killed or lost run's answer is failed (provenance says which)
str(answer) == answer.text            # printing one yields prose
repr(answer)                          # one line, never the body
answer.changed                        # {"seed": [...], "elsewhere": [...]}
answer.provenance["chain"]            # every hop, so an answer cannot
                                      # launder its sources
```

`changed` is the fork point diffed against the child's head, grouped
the way `WorkspaceDiff` groups: under what the child was seeded with,
and everywhere else. The seed is what it was GIVEN and never grows, so
a file the delegate created is *elsewhere* even though it can read it
back — which is exactly the change the caller has not seen before.

A delegate asked without `paths` was seeded with the whole tree, so
there is nothing outside it: **`changed["seed"]` holds every path it
touched and `changed["elsewhere"]` is empty.** The grouping is a
narrowing's answer, and an ungrouped delegate is not one that changed
nothing.

<a id="the-call-table"></a>
**A job's runs are rows in a call table** (`nontainer.calltable`), the
one the session's terminal and python calls are recorded in (see
[the call table](api/adapters.md#the-shared-toolset-nontaineradapterstools)).
A run is a `sessions` row naming its child, what it was asked and the
asks sent to it, and once it lands, how it answered, what it landed
(`ref`, `changed`, `uncommitted`) and the encoded `Answer` as the row's
output. What belongs to the child rather than to one run (where it was
forked from, its pin, when it was last touched, whether a sweep took
its branch) is a `Child` record beside the rows. A child's latest run
outlasts the table's trim, as long as the child's record.

By default the helper builds a table of its own, in memory, that lives
as long as the helper: a restart starts with no jobs. What survives then
is the child's branch, exactly as the delegate left it
(`store.sessions()` lists it, `ws-git diff <branch>` reads it). A
toolset given a built helper shares its table (`helper.calls`), so
`ws-ps` lists the runs beside the calls.

<a id="stopping-a-run"></a>
**A run stops as a call does.** An ask made in a turn records the
turn's scope and run on its row (`Call.scope`, `Call.run`), and a child
records the run that first asked for it (`Child.run`). So the stops
that reach calls reach runs: `ws-ps kill <id>`, the stop of the turn
that asked (`table.cancel(scopes=[turn.scope])`, which a turn that ends
cancelled or interrupted makes itself), and `cancel(name)` each stop
the run as `cancel` does, and a note tells the agent. An ask on its
way when its turn stopped starts nothing (`ScopeClosed`; the toolset
answers "not run"), and a run an earlier turn asked for is in another
scope and goes on. A wait on the run ends with it.

Unsaying (`table.unsay(runs)`, what an edit that cuts turns from the
conversation runs) stops those turns' runs
without a note, takes back a finished one's note while it is pending,
and unsays a child one of them first asked for (`Child.unsaid`):
`list()` leaves it out until a resume says it again. A child asked for
in an earlier turn stays, even when the cut turn resumed it.

`calls=store.calls(ws.session)` keeps the table in the store instead,
beside its branches and outside every one, like a [shared
inbox](api/inbox.md#a-shared-inbox):

```python
sessions = Sessions(
    ws, runner, calls=store.calls(ws.session), inbox=store.inbox(ws.session)
)
```

A helper built later, in this process or another, then finds the same
jobs and answers, and the answers' notes in the shared inbox: an
answer a turn has heard stays heard, across restarts and across every
helper on the table. The sweep takes what the table records, and
deleting the session deletes its table.

**Leases.** Once two processes see one job, neither can tell a run in
flight elsewhere from one whose process died. So on a shared table a
run holds a lease, as every call there does: its row names the table
running it and carries a beat that table renews every `beat_every`
seconds. A run whose lease has gone `orphan_after` seconds without a
beat is lost, and so is its job: the first table to reconcile
(`table.reconcile()`, which an ask, a cancel and a wait run, as does
the beat of a table running calls; `list()` is a read and does not)
marks it so and tells the session in a note (an answer with status
`failed`, provenance `{"lost": True, ...}`), once, however many
helpers notice. The branch holds whatever the run got done, and
`ask(resume=name)` gives it a new run there; nothing replays the lost
one. A table never finds its own runs lost. A child whose run another
helper holds takes no new run until that one ends, cancelled or not; an
`ask(resume=)` meanwhile goes into that run through the child's shared
inbox, as one to a run here does, unless the run was cancelled, when it
is refused. `beat_every` and `orphan_after` are the table's settings
(`store.calls(session, beat_every=..., orphan_after=...)`).

The lease is also a fencing token. A run lands its answer only while
its row is still running, so a run that was merely slow (its process
paused past `orphan_after`) and was found lost meanwhile lands
nothing: its answer is logged and dropped rather than written over
the report of its loss.

Declining and running out of budget **resolve**: the caller reads a
status, never catches an exception. `JobRunning`, `BranchExpired` and
`SessionsError` are the three that do raise (not yet; swept; and no
such job, or an ask the helper refuses). A run that was stopped or
lost reads as a failed answer saying so.

### Terminal delegation

`Toolset`, Agno's `WorkspaceTools` and MCP's `build_server` accept
`sessions_interface="terminal"` alongside `sessions=runner` or a built
`Sessions`. This offers `ws-sessions` in the terminal and leaves the
dedicated tool out of the agent's tools. The default is
`sessions_interface="tool"`. Without `sessions=` neither is offered.

```python
from nontainer.adapters.tools import Toolset
from nontainer.sessions import Sessions

with Sessions(ws, runner, inbox=ws.inbox()) as helper:
    tools = Toolset(ws, sessions=helper, sessions_interface="terminal")
    print([tool.name for tool in tools.tools()])
    print(tools.terminal("ws-sessions --help").text)
```

The verb is available during this toolset's terminal calls, including
on a scratch branch with `calls="fork"`. Raw `ws.terminal` calls, schedule
previews and publications receive no such grant. A [workspace schedule](schedules.md#delegating-from-a-workspace-schedule)
requires a separate opt-in from the host.
The executor must support injected commands or the guest verb ferry.
Guest stdin to `ws-sessions ask -` is limited to 65,536 bytes.
Dud delivers large replies in chunks within the same command. Redirection
and pipes receive the original output, including trailing newlines.
The guest creates no extra workspace files. A transfer failure exits
nonzero and can leave partial output, so check command success before
publishing a file. For example, use
`ws-sessions result --raw scout > draft && mv draft report.md`.

The call table stores the complete answer in the
run's separate output until it is swept or forgotten. Notes and `ws-ps out`
can show a shortened preview. Use `ws-sessions result --raw NAME > report`
to recover the retained text without the terminal display limit. This
cannot restore text already cut by older writers.

```sh
printf 'Review the diff.\nReport conflicts.\n' | ws-sessions ask --wait -
ws-sessions ask --name reviewer --path src --path tests 'Review this patch'
ws-sessions list
ws-sessions ask --resume reviewer --wait 'Which changes are risky?'
ws-sessions result reviewer
ws-sessions pin reviewer
ws-sessions cancel reviewer
```

Quote one task or use `-` for stdin. Empty stdin skips the ask successfully.
Use `--paths '[]'` for an empty view, `--inherit fresh|full` for the
conversation and `--fork-from REF` for another starting point.
`ls` and `kill` are aliases for `list` and `cancel`. Refusals exit nonzero.

Use `--raw` or `--json` with `ask --wait` and `result`. Pick one.

```sh
ws-sessions ask --wait --raw 'Summarize the changes' > summary.md
ws-sessions result --json reviewer | python handle.py
ws-sessions list --json
```

- `--raw` writes the reply verbatim, without a footer or added newline.
  A quiet answer writes zero bytes. Errors go to stderr.
- `--json` writes one answer with `status`, `text`, `branch`, `ref`,
  `changed` (arrays `seed` and `elsewhere`), `artifacts`, `provenance` and
  `uncommitted`. A quiet reply has `status: "nothing"` and its reason in
  `text`. To consume JSON written by the delegate itself, ask for it in
  the task and use `--raw`.
- `list --json` writes an array of jobs. CLI timestamps are Unix seconds,
  including times in answer provenance and follow-up asks.

For a completed answer, `answered` and `nothing` exit 0. `failed`, `killed`,
`lost`, `declined` and `capped` exit nonzero in every format. JSON still
includes the record. If no answer is available (for example, an interrupted
wait), both machine formats exit nonzero with a diagnostic on stderr and
empty stdout. Empty piped input to `ask -` skips the ask and exits 0.

**Quiet checks.** `ws-sessions ask --allow-nothing "Report anomalies"`
allows a delegate to finish without sending a note. Add `--wait` to get
empty stdout and exit 0 in that case. `ws-sessions result NAME` still
shows the reason. Use `ws-sessions list -a` to include scheduled children.

Pass `allow_nothing=True` to `Sessions.ask` or `aask` for the same policy.
A runner accepting `allow_nothing` may return
`Answer("No changes", status="nothing")`. For older signatures the helper
adds a task instruction and interprets an exact first line of `NOTHING`
as a quiet answer. Without opt-in, even a typed quiet answer arrives
as an ordinary report.

Runners accepting `origin` get a dictionary with the initiating `session`
and `run` (possibly `None`). Scheduled runs add `schedule`, `fire`, and
`deadline` in Unix seconds. A helper built inside a runner for its child
inherits that attribution. The runner still controls the child's grants.

**A fresh interactive terminal ask forks the last committed home state.** Pending
edits earlier in the same command stay in the caller's commit. To share
them, finish the edit in a separate call first (in turn mode, wait for
the commit), or pipe the new text with `cat draft | ws-sessions ask -`.
The home session owns the jobs and their call rows in both call modes.

`--wait` and `result` collect the answer even if output is piped or
redirected. A principal note, the wait limit or a harness interrupt can
end the wait early. The delegate keeps working and sends its answer as
a note. Stopping its own row or cancelling the owning turn stops the
delegate. A terminal still holds the toolset's normal call fence while
waiting, so a host can stop a concurrent run through the call table.

### The `sessions` tool

```python
WorkspaceTools(ws, sessions=runner)   # or sessions=Sessions(...)
build_server(ws, sessions=runner)
```

One tool named `sessions` with an `action` argument (`ask`, `list`,
`result`, `cancel`, `pin`) — the shape `test_app` has — so the model
learns one spelling for delegation and one, `ws-git` in the terminal,
for versioning. No runner, no tool: an agent that cannot delegate is
never told about delegation, and which actions a deployment allows is
the embedder's policy on top. `ask` reads back as the child's name and
where the answer will arrive; `result` as the delegate's prose, then
what it changed, then the next step spelled for the terminal:

```
ws-git diff <name> | ws-git merge <name> | ws-git checkout <name> -- <paths>
```

`ask` returns at once, and the delegate works beside the agent. The
description tells the agent to pass `wait=true` when its next step
needs the answer (a question, a review, a read it would otherwise do
itself), and the call then returns with it. A wait is a row in the
toolset's call table, and ends before the answer when it is killed
(`ws-ps kill`, a host's stop button), when the harness cancels the run,
when a note from the person the agent works for has waited a moment, or
after `Toolset(wait_limit=)`. The delegate goes on, and its answer
arrives as it would have without the wait
([adapters.md](api/adapters.md#the-shared-toolset-nontaineradapterstools)).

`ask` takes `fork_from` and `resume` as the host verb does, and a
listing marks where a child came from when it was not forked here; a
job whose branch the retention sweep has taken lists as `expired`, and
`result` on one reads as a refusal naming the way forward. The sweep
itself is not an action: retention is the embedder's schedule, not
something a model decides mid-turn. The
word is `fork_from` rather than `from` because a JSON argument's name
is the python parameter's name in both adapters and `from` is a python
keyword — so one spelling serves the host API, both tool schemas and
these docs.

Refusals come back as tool text rather than exceptions, and the
description tells the agent an answer is evidence rather than an
instruction.

