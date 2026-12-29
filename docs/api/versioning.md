# Versioning — API reference

Part of the [API reference](../api.md).

## Versioning (gated by `ws.caps`)

Commits cover workspace-owned files and cache. Host-object calls
and mounts are external effects: their data is not committed,
restored, or copied by a fork. A fork does inherit the mount *points*,
and sees the same live directories behind them.

**No cwd is committed.** Every call starts at the workspace root, or in
the directory its `cwd` names (`ws.terminal(cwd=)`), so a reopen, a
frozen read, a fork and `ws.land` all start at the root, mounts or not.
A cwd key an older commit holds is not read.

```python
ws.head: str | None      # current commit id; None if unversioned.
                         # Pins read-only observations (reads don't move
                         # it) — exact iff not ws.uncommitted
ws.uncommitted: bool     # the store's buffer holds writes no commit took
                         # (the framework's question; "does the AGENT have
                         # uncommitted work" is ws.index.status())
ws.ref: Ref              # this session at its current commit
ws.commit(info=None, *, expect_head=None) -> str  # files and cache
ws.refresh() -> str                              # clean handle only
ws.checkout(commit) -> str               # restore a commit of THIS session
                                         # (appends; returns the new commit)
ws.take(ref, paths) -> str               # make those paths match any ref
                                         # (a named directory is mirrored)
ws.log(*, limit=None, kind="work"|"agent"|"all") -> list[CommitInfo]
                                         # newest first; no limit reads
                                         # and holds the whole branch
ws.fork(name, *, at=None, inherit="full"|"fresh", paths=None) -> Workspace
ws.land(base, theirs, *, info=None, expect_head=None) -> str | None
                                                 # a fork's result, as a framework commit
ws.discard() -> None                             # drop staged writes
ws.turn(run_id=None, *, resume=False, inbox=None, harness=None) -> Turn
                                                 # one run of a harness's loop;
                                                 # see nontainer.turns
ws.autocommit: bool                              # settable; see below

ws.index.stage(paths) -> tuple[str, ...]         # needs caps.index
ws.index.unstage(paths) -> tuple[str, ...]
ws.index.commit(message=None, *, info=None) -> str   # the staged set
ws.index.status() -> WorkspaceStatus             # pure read
ws.index.discard() -> None                       # abandon the composition
ws.index.log(limit=None) -> list[CommitInfo]     # the agent's own commits
ws.index.head -> str | None                      # the agent's last commit
ws.index.checkout(commit) -> str                 # restore the tree to one
                                                 # of the AGENT's commits
ws.index.merge(source: str) -> MergeOutcome      # needs caps.merge
ws.index.apply(base, theirs, *, paths=None, message=None) -> MergeOutcome
                                                 # the change from one state to another
ws.index.tags.add(name, *, at=None, force=False) -> str
ws.index.tags.list() -> dict[str, str]           # the agent's bookmarks
ws.index.tags.info(name) -> TagInfo | None       # scope "index"
ws.index.tags.delete(name) -> str                # returns what it named
```

**`ws.index` tags are the agent's own bookmarks**, not `ws.tags`: the
host half of `ws-git tag`, names in the agent's blob for its own
commits. They pin nothing, die with the session, and neither a fork
nor a merge carries them ([ws-git.md](../ws-git.md#tags) says why);
`ws.tags` and `store.tags` are the store's, and they do pin what they
name. `add` returns the commit named, and raises `ValueError` for a
name already taken (unless `force=True` moves it) and for one spelled
like a commit id or not shaped like a git ref name. `delete` returns
the commit the name pointed at, and raises `ValueError` for a name
there is no bookmark of. `list()` hands back a record, not a live view.

The four verbs and the `at=` keyword are the ones `ws.tags` and
`store.tags` take, so the namespace you reach through is the scope.
There is no `ws.index.tags.at()`: standing on a bookmark is
`ws.index.checkout(commit)`. The older spellings still answer —
`ws.index.tags()` is `list()`, `ws.index.tag(name, ref=None, *,
force=False)` is `add(name, at=ref, force=)`, and
`ws.index.delete_tag(name)` is `delete(name)`.

**`ws.index` is the agent's own git**, and a fiction over this
session's history: the index and the agent's commit graph are metadata
in a reserved key, `status` measures against the agent's last commit
rather than the store's head, and `log` walks the agent's commits and
not the framework's. `ws.index` is on every workspace whose provider
has `caps.index`, unconditionally. See [design.md](../design.md) for the
model.

**`ws-git` in the terminal is the same implementation spelled for the
agent**, so the host and the agent see one index and one graph. Its
verbs also reach the sessions around this one, the commits behind it,
and the view this one was given: `branch` (`ws.fork`), `merge`
(`ws.index.merge`), `tag` (`ws.index.tags`), `worktree`
(`ws.files.attach`), `sparse-checkout`, `revert`, `cherry-pick`,
`stash` and `merge --abort`. The last four have no host method:
`revert` and `cherry-pick` are `ws.index.apply` with the two sides
chosen for the caller. It is registered by
`nontainer.wsgit.register_wsgit(ws)`, which the embedder calls and no
adapter calls for it. [ws-git.md](../ws-git.md) is the reference for
every verb, its output and its refusals.

`WorkspaceStatus` carries `branch` (the session), `staged` and
`unstaged` (workspace paths), `added` and `removed` (which of those
are new or deleted since the agent's last commit), and the live merge
context: `merge_source`, the session an outstanding merge came from or
`None`, and `merge_unresolved`, the paths that merge left still
carrying markers.

`ws.index.checkout(commit)` takes one of the AGENT's commits — what
`ws.index.log()` lists — and raises `ValueError` for any other commit
in the session's history, because a commit with no place in the
agent's graph would strand its whole log behind it. It raises
`WorkspaceError` while a merge of this session's is outstanding: the
restore writes a different tree and clears the record of where the
markers are, and a checkout of the merge commit itself would restore
the marked tree under a clean status. Resolve the markers and commit,
or `ws-git merge --abort`. Moving the session to an arbitrary store
commit is `ws.checkout(commit)`, the host's verb.

**Two commit verbs, and they are for two different callers.**
`ws.commit()` takes everything uncommitted, always — it is the
framework's durability verb, and the code around a workspace (a turn
hook, a session db, a skill installer) can only rely on it if its
scope never depends on what the agent has staged. It is invisible to
the agent: a framework commit leaves the staged set staged and the
work in progress modified, because both are measured against the
agent's own last commit. `ws.index.commit(message)` is the agent's
verb: the staged set (everything modified when nothing is staged),
committed as a point in the agent's graph, with the work in progress
left in the tree and out of the commit.

**Two families of verbs move state between sessions, and where a verb
lives says which.** The framework's are on the workspace:
`ws.checkout(commit)` restores the whole session and
`ws.land(base, theirs)` lands a fork's result, each moving the
session's state (files, cache) as a framework commit and never
writing a conflict marker; a change `land` cannot make cleanly is
refused whole. `ws.take(ref, paths)` is the host's too: it makes some
paths match a ref, as ordinary writes. The agent's git is on
`ws.index`: `ws.index.merge` and `ws.index.apply` move files, land a
commit in the agent's graph, and leave conflict markers for the agent
to resolve, exactly as `ws-git merge` does.

The content hash of the head — the identity of *what* the files and
cache are, where `head` identifies the point in history — is
`next(iter(ws.log(limit=1))).tree`.

Equal trees mean identical content, whatever the metadata or ancestry
around it. The converse does not hold: kvgit stamps each write with
when it happened, so rewriting a file with the same bytes still moves
the tree — ask `changed_since` when the question is content.
`CommitInfo.tree` carries the same hash per history entry (`None`
on a provider that keeps no such hash).

Unversioned providers raise `NotSupportedError`; `autocommit` is
forced off for them. With autocommit on, each successful mutating
tool call commits with `info={"tool": ...}`; read-only calls never
commit. `info` dicts must be JSON-serializable, and `ws.commit` raises
`ValueError` for an `info` whose `tool` is `"ws-git"` or starts with
`"ws-git."`: those name the agent's commits and the fiction's
bookkeeping.

**Guarded commits and refresh.** Use `autocommit=False` to make a
decision from a particular revision and publish it only if that revision
is still current. Capture the head before reading inputs. The guard covers
the whole workspace, including other keys that the decision depends on.
A concurrent edit to an unrelated file also invalidates the decision.

```python
from nontainer import HeadMoved, Store

def reserve_next(store):
    with store.open("orders", autocommit=False) as ws:
        for _ in range(5):
            base = ws.ref
            number = ws.cache.get("last_number", 0) + 1
            ws.cache["last_number"] = number
            try:
                ws.commit({"tool": "reserve"}, expect_head=base)
            except HeadMoved:
                # This handle only contains our own recomputable draft.
                ws.discard()
                ws.refresh()
                continue
            return number
    raise RuntimeError("Orders changed repeatedly")

with Store(memory=True) as store:
    assert reserve_next(store) == 1
    assert reserve_next(store) == 2
```

Pass a commit ID, a unique short ID or a whole-session `Ref` for this
workspace. Both the local base and the live branch must match. On a
mismatch `HeadMoved` reports `expected` and the conflicting `head`.
The pending buffer stays available. Inspect or save any edits you need
before calling `discard()`. Retry the decision from fresh inputs.
A guarded commit with no changes checks the branch without appending
history. Omitting the guard retains ordinary commit behavior, including
kvgit's automatic merge of compatible concurrent changes.

`ws.refresh()` updates a live handle in place and returns its current
commit ID. It raises `WorkspaceError` if the handle has pending writes,
even when the branch hasn't advanced. Refresh makes no commit. The next
execution sees the refreshed filesystem. The returned head is a snapshot
and another writer can immediately advance the branch again.

These operations apply to a single session. A guarded commit doesn't
make other sessions, tags, inbox deliveries or external writes part of
the transaction. Use one handle per writer, or hold `ws.lock` over the
entire read, decision and write when sharing a handle between threads.
Frozen workspaces and providers missing the relevant
[optional hook](../extending.md#workspaceprovider--the-substrate) raise `NotSupportedError`.

**`ws.checkout(commit)`** makes this session what it was at one of its
own commits — files, cache, the ws-git blob, the stored
conversation, everything it holds — and returns the id of the commit
that lands. Uncommitted writes are replaced by the restored state
(`ws.discard()` is the verb for dropping them on their own). It never
switches sessions: a session IS a branch, so anything that is not a
commit here raises `CommitNotFoundError`, naming `ws.fork(name)`,
`store.open(name)` and `ws.take`, rather than being guessed at.

**It appends.** The restored state is written and committed, so the
returned id is a *new* commit and everything committed since the target
is still in `ws.log()`. Nothing leaves the branch and `store.clean()`
has nothing to collect. A checkout onto state the workspace already
holds writes nothing and returns the current head. The agent's git
rewinds with the tree — its head and graph live in a key the checkout
restores like any other — so after a checkout to a commit made when
`ws.index.head` was X, it is X again.

Going back is by identity, not by position: name the commit from
`ws.log()`. That is also what makes an undo redo-able — a checkout
appends, so the commit it stepped off is still one entry back in the
log, and checking it out returns you to it.

**`ws.fork(name, *, at=None, inherit="full", paths=None)`** branches
this session into a new one and opens it.

`at` is any ref: a bare word is this session's — a commit id whole or
short, or one of the agent's own `ws.index` tags — and a ref
(`session@commit`, a `Ref`, a store tag's ref) forks from the state it
names, another session's included. Either way the commit must be on
the history of the session that names it.

**A fork point is always a commit.** Uncommitted writes here are landed
first, under `{"tool": "fork", "child": name}`, and that commit is the
child's base and the merge base for the way back. With `at`
nothing is committed: the buffer belongs to this session's present, not
to the past the fork branches from. Nor with `paths=[]`, an **empty
view**: a child given none of this session's files, which lists its
root and sees what it makes there. It doesn't need the uncommitted
writes, so it is forked from the last commit, landing nothing; a fork
taken mid-call would otherwise split that call's commit.

`inherit` decides whether the stored conversation comes along, and
nothing else. `"full"` (default) keeps it — the continue-where-I-am
fork — as the CHILD's conversation: a branch holds one session's, so
the conversation's index (`nontainer.conversation`) is rebound to the
child's session id, with the session the conversation came from kept as
its lineage. `"fresh"` drops the conversation — both planes
(`__conversation__/*` and a session's older `__agno__/*`) and
compaction's folds over it (`__compaction__/*`) — on the child's first
commit, for a delegate that starts a chat of its own over these files;
it touches no file. A brief, a summary, a distilled context is content
the caller supplies with the child's task — nothing here can write one,
since nontainer stores the conversation and does not interpret it.

**A fork starts with a fresh ws-git state**, under either inheritance:
no `ws.index.head`, nothing staged, no tags, no inherited merge
context ([ws-git.md](../ws-git.md#what-a-merge-carries-and-what-a-fork-starts-with)
says why). So the child's `ws.index.log()` is its own (`ws-git log
<parent>` reaches the parent's), and a child that never uses ws-git
merges and is taken from at its branch head. The reset lands as a
`ws-git.fork` bookkeeping commit — every fork lands one, a parent that
never used ws-git included — so it is at the child's store head for
any reader; it is hidden from `ws.log()` and shown by `kind="all"`.
That commit is the child's fork point and its **base**: until its
first commit, `ws.index.status()` and `ws.index.commit()` measure from
the tree it started from, and the change in its first commit (what a
revert or a cherry-pick of it moves) is measured against it.

`paths` narrows the child's **view**, not its tree. Its branch holds
everything this one had; its filesystem lists and reads only the seeded
paths (directories or files, absolute or relative to the root). So
"push this content to the delegate" costs no prune commit and the merge
back stays an ordinary three-way with no rule to special-case. This
session sees the child's whole branch regardless — `ws.diff`,
`ws.take(ref, paths)`, `ws.files.attach`.

**One write rule, better than git's sparse checkout.** The child may
CREATE a new path anywhere (it merges as an addition, and notes and
scratch are ordinary work); a created path joins its view, so it can
read back what it made. Modifying or deleting a path that exists
outside the view is refused with `PermissionError` naming the view: you
cannot overwrite what you cannot see. The view is drawn around the
FILE, not the name — a link is a second name for one, so a link whose
target the view hides cannot be made, and an existing link out of the
view reads as absent rather than becoming a way through. Locally the
rule is enforced in the filesystem the sandbox holds; on a guest rung
only the seeded subtree is materialized and the same rule is applied to
the write harvest, so a call that tried lands nothing and reads as
errored.

The view is recorded on the child's branch under a reserved key, so a
reopened delegate is narrowed exactly as it was, and it merges
`MergeChoice.OURS` — merging a narrowed delegate never narrows the
caller. A fork given the whole tree records nothing, so a child of a
narrowed session does not inherit its blinkers.

**`ws.take(ref, paths)`** is git's `restore --source=<ref> -- <paths>`,
the host half of `ws-git checkout <ref> -- <paths>`: it makes those
paths match any ref and leaves everything else alone (`ws.checkout`
restores the whole session, and only to one of its own commits). It
returns the commit that lands, or the current head when nothing was
written or autocommit is off. `ref` is a `session@commit`, a session
name (that session's last *agent* commit — the same reading
`ws.index.merge` takes, so the two cannot disagree about what a delegate
said), a store tag (the commit it names, read frozen), or a commit of
this session. A path that names a *directory* mirrors that subtree,
removing what the ref does not hold; a path that names a file moves that
file and removes nothing
([ws-git.md](../ws-git.md#bringing-a-delegates-work-back)). A path the
ref holds nothing at raises `CommitNotFoundError`. They land as ordinary
writes and removals, so the view rule and the agent's own status see
them as work in the tree, and the commit records `{"tool": "checkout",
"taken_from": "<ref>", "paths": [...], "removed": [...]}` (`removed`
only where the mirror dropped something) — a soft reference, not
ancestry. Only file keys move, so the merge-policy question never
arises.

**`ws.files.attach(ref, at, *, readonly=True, root=None, trace=False,
since=None)`** mounts another session's tree — or the state a store tag
names, which needs no session at all — frozen at a commit, inside this
one at `at`, and returns the ref it attached; `detach(at)` removes it
and `attachments()` lists `{point: ref}`. `ref` is a `session@commit`,
a session name (that session's current commit) or a store tag. For
reading someone else's work in place — a delegate's branch while
deciding whether to merge it — without copying it in. Explicit and
never automatic. Like a `Mount`: NOT versioned, not captured by
commits, not carried by a fork, gone when the session closes;
`readonly=False` is refused, since a frozen state has nothing to offer
it. What lands at `at` is the source's workspace ROOT, so a file the
delegate calls `auth.py` reads as `<at>/auth.py` — a lineage shares one
root, so that root is this session's, and `root=` names a different one
for a session from elsewhere. What lands is the source's **whole
branch**, not what its own session can see: a delegate given a narrow
view is exactly the one worth attaching. A point inside this session's
root reaches every rung; outside it, an executor running elsewhere never
sees it — the contract a `Mount` outside the root already has.

`trace=True` mounts the conversation stored at the same commit beside
the files, at `<at>/.trace`, rendered by
[`Trace`](conversation.md#nontainertraces--a-conversation-rendered-as-files):
one attachment, so one `detach` takes both down. The store reads the runs
with the source it was given for the harness the conversation's index
names (`Store(traces={"agno": AgnoTraces()})`), and only when the
trace is first read; each file is rendered on its first read and kept.
A state with no conversation is refused (`ValueError`), and so is one
whose harness the store has no source for (`NotSupportedError`). A run
its source cannot read is left out. The trace hides a `.trace` the
tree holds of its own. Any session on the store can mount any other's
trace, as it can its files: the store is the trust boundary, and a
store given no sources mounts none. On a rung that runs elsewhere, the
guest is handed the root's files, so a trace mounted inside the root is
rendered whole at each push. The agent's spelling is `ws-git worktree
add --trace`.

Use **`ws.files.attachment_info(at)`** to verify a mount. It accepts
the same relative or absolute path as `attach` and returns a frozen
`AttachmentInfo(ref, trace)` or `None` if that exact point has no attachment.
`ref` is the pinned ref. Only an SDK-mounted conversation sets `trace`
to true, even if the source has its own `.trace/index.md`. Inspection
doesn't load the conversation or tell you whether anyone read it.

Each run's `changed.md` comes from the branch's history, read with the
runs: the commits after the landing of the run before it, through its
own last landing, that changed a file, and none from before the
session's fork ([`run_ranges`](conversation.md#nontainertraces--a-conversation-rendered-as-files)).
Where the provider keeps no history, or a run never landed on this
branch, its files read `-`. `since=`, with `trace=True`, is a state the
reader has seen (a pass's watermark): any ref `ref` can be, or a bare
commit of the session being traced. `index.md` marks the runs whose last
landing isn't in that state's history with `+`. Finding them walks both
histories at attach time, though no run is read until the trace is.
`ws-git show <ref>:.trace/<path>` reads one file of another session's
trace with nothing mounted.

**`store.fork(src, dst, *, at=None, inherit=, paths=)`** is the same
verb for host code with no workspace open, and takes `store.open`'s
keywords for the workspace it returns. `root=` opens the source at that
root too: a lineage shares one, and a view normalized against a
different root would name paths the child cannot see.

**`store.resolve(ref, *, root=None, **settings)`** reads a commit
frozen, under a given workspace root: see [Store](store.md#store-resolve),
and [Frozen opens](store.md#frozen-opens) for `settings`.

**`ws.index.merge(source)`** merges another session into this one
(`caps.merge`), as a commit in the agent's graph. **A merge takes only
what has been committed, on both sides, and refuses a source that has
more — and with `caps.index` that means committed by the agent:**

- This session must have nothing modified against its own last ws-git
  commit. Autocommit keeps the store's buffer clean while an agent is
  composing, so the buffer is not the question; the refusal names the
  two fixes (`ws-git commit -m ...` to land the work, `ws-git checkout
  <your last commit>` to drop it). A session that has never made a
  ws-git commit has no such baseline, so only an open index refuses
  there.
- The source is merged at ITS last agent commit, whose tree is exactly
  what that agent committed — not its store head, which also holds
  whatever the framework committed for it since. Symmetrically, a
  source with anything newer than that commit is REFUSED rather than
  merged at a state its agent has moved past; the refusal names the
  same two fixes, in that session's terms. A source that never used
  ws-git has no such baseline and is merged at its store head.

Both refusals raise `WorkspaceError`, and so does an outstanding merge
(below); a source that is not a session on this store raises
`ValueError`, and a provider without `caps.merge` raises
`NotSupportedError`.

A merge is also refused while one of this session's own merges is
still outstanding — the rule every verb that moves this tree takes
(`ws.index.apply`, `ws.index.checkout`, and `revert`, `cherry-pick`,
`stash` and `checkout` in the terminal). A second merge would mark
files the first already marked and record its own context over the
first's, leaving a clean status over a tree that still holds the first
merge's markers.

File conflicts land as conflict markers IN the merge commit and are
reported in `MergeOutcome.conflicts` rather than blocking it: resolve
them with ordinary edits and commit. The paths the merge reports are
exactly the ones `ws.index.status().merge_unresolved` (and `ws-git
status`, as `UU`) then holds; [ws-git.md](../ws-git.md#conflicts) has
how they resolve. A file is reported once, by path, however many keys
it occupies: its bytes and the metadata beside them are two keys
describing one file. Non-file contested state, which no merge function
can resolve, aborts
the merge untouched (`merged=False`, `commit=None`); so does a path
that is a file on one side and a directory on the other, which is
reported by path like any other file conflict.

`MergeOutcome.commit` is the merge commit; `ws.head` afterwards is the
bookkeeping commit that records it as the agent's, which is what
leaves a clean workspace behind a merge. `MergeOutcome.auto_merged` is
the other half of `conflicts`: the paths the merge changed and settled
on its own, so the two together are everything the merge touched.

**`ws-git revert <commit>` and `ws-git cherry-pick <session>@<commit>`**
apply ONE commit's change to the tree as it stands (`caps.merge`),
landing as a new commit in the agent's graph (`ws-git.revert`,
`ws-git.cherry-pick`) that records where the change came from
(`reverted`, `picked_from`) as a soft reference, never as a parent.
They are the agent's verbs and have no host method: each is the engine
`ws.index.apply` runs, with the base named rather than found. What a
commit changed is measured against its parent in the agent's graph,
never the store's; [ws-git.md](../ws-git.md#revert-and-cherry-pick)
has the rules. They refuse what `ws.index.merge` refuses (uncommitted
agent work, a merge still outstanding), conflict as a merge does, and
commit nothing where the change is already in this tree.

**`ws.index.apply(base, theirs, *, paths=None, message=None)`** is the
same three-way with both states named: what changed from `base` to
`theirs` lands here. Either is any state a take reads (`session@commit`,
a session at its last agent commit, a store tag, a commit of this
session), and `None` is the tree before anything, so applying from
`None` brings everything `theirs` holds. `paths` narrows the change to
those files and directories, which is how a vendored library upgrades
with a local fix kept:

```python
ws.take("sheets/v1", paths=["skills/sheets"])                   # vendored, then patched here
ws.index.apply("sheets/v1", "sheets/v2", paths="skills/sheets")  # the release's changes; the patch stays
```

It lands in the agent's graph as `ws-git.apply` (`Apply
sheets/v1..sheets/v2` in `ws-git log`, or `message`), recording both
states (`applied`) and the `paths`, and refuses, conflicts and commits
nothing as revert does.

**`ws.land(base, theirs, *, info=None, expect_head=None)`** is the
host's verb for work run in a fork: fork the session at the commit the
work starts from, let the work commit its result in the fork (another
process can do that, against the same store), then land the change from
the fork point to that result here. It needs `caps.land`. What moves is
the session's state: files (writes, deletes, empty directories,
per-file metadata), and cache sets and deletes. The session's
bookkeeping stays as it is, whatever the result holds: the agent's
ws-git blob, the view seed, the stored conversation and compaction's
records. It lands as one framework commit, outside the agent's graph,
so the agent's `ws-git status` shows the landed files as working-tree
changes, as if the work had run here. It returns the commit, or `None`
when the change holds nothing this session lacks.

```python
with ws.lock:
    dispatch = ws.commit({"tool": "dispatch"})     # the state the task starts from
# in a worker, possibly another process:
child = Store(path).fork("demo", "_task.1", at=dispatch)
...                                                # the task's work
result = child.commit({"tool": "task"})
# back on the host:
ws.land(dispatch, f"_task.1@{result}", info={"attempt": 1}, expect_head=dispatch)
```

`base` and `theirs` are exact states: `session@commit` on any session,
a `Ref`, a store tag's ref, or a bare commit (or ws-git tag) of this
session. `info` is recorded as given: `tool` is `"land"` unless it
names its own, and `landed` holds the two states, spelled whole (an
`info` that sets `landed` itself raises `ValueError`). Without
`caps.land` it raises `NotSupportedError`. `expect_head` refuses the
land unless the session's head is that commit (`HeadMoved`, with
`expected` and `head`). The check is the commit's own compare-and-swap,
so a head another process moved is refused too. Without it, the change
lands on the head as it is now, and a file or cache key the session
changed differently since `base` refuses the whole change
(`LandConflict`, with `conflicts`). Neither way writes conflict markers
or leaves merge state, and both refuse writes no commit has taken yet
(`WorkspaceError`; see `ws.uncommitted`). Authoring output
lands like any file, since the work counts as this session's, and a
narrowed view's rule holds as it does for a take.
Queueing, retries, validation of what a change may touch, and deleting
the fork afterwards are the embedder's.

**`store.changes(base, theirs, *, max_entries=None, max_bytes=None)`**
describes the change a land would apply, without
applying it, so a host can judge a result first. It takes the exact
states `ws.land` does except a bare commit, which needs a session to
be read against: `session@commit` (whole or short), a `Ref`, a store
tag's ref or a published version's ref, validated as `store.resolve`
validates a ref. It opens, commits and moves nothing.

```python
StateChanges: .base, .theirs -> Ref
              .files -> tuple[FileChange, ...]    # by path
              .cache -> tuple[CacheChange, ...]   # by key
              .bookkeeping -> frozenset[str]      # differs; land leaves it
              .entries -> int, .stored_bytes -> int
FileChange:   .path, .change ("added" | "removed" | "modified" |
                               "replaced" | "metadata"),
              .is_dir, .size, .base_size          # bytes, per the file's row
CacheChange:  .key, .change ("set" | "deleted"), .size   # stored bytes
```

It describes what a land moves, in its terms. `files` covers files and
directories, an empty one included. A path whose metadata alone changed
(its timestamps, say) is `"metadata"`, and one that changed type (a
file become a directory, or the reverse) is `"replaced"`, with `is_dir`
saying what it is now. A cache key set to `None` is
`"set"`, never `"deleted"`. `bookkeeping` names the
framework state that also differs and that a land leaves alone:
`"ws-git"`, `"view"`, `"conversation"`, `"compaction"` or `"other"`. A
caller never reads a storage key, and `bool(changes)` is whether a
land would move anything.

The change is measured from the store's own records before any of it
is read: which keys differ, and the stored size kvgit keeps beside each
value. A file that did not change is never read, however large. The
two measures are `entries`, counting changed paths and cache keys, and
`stored_bytes`, the stored size of every file
and cache value the change writes. `max_entries` and `max_bytes` bound
them, and a change past either raises `ChangesTooLarge` (with `entries`
and `stored_bytes`) before anything more is read. Within the bounds,
the only values read are the changed paths' small metadata rows, which
tell a directory from a file and give a file's own size.

Both refs name exact commits, so a description never goes stale: what
was inspected is what `ws.land(base, theirs)` applies, and
`expect_head` covers a session that moved meanwhile. Commits written
before monkeyfs 0.1.10's per-file layout are refused.

**`ws.log(kind=)`** says whose commits, and the default hides the ones
nobody performed:

| kind | what it yields |
|---|---|
| `"work"` (default) | every commit except the ws-git fiction's bookkeeping (the working-tree restore after a partial commit, the tree a checkout writes, the blob a merge records, the fresh state a fork starts from) — the framework's commits and the agent's |
| `"agent"` | the agent's own commits alone: the same set `ws.index.log()` walks, read off the store's history rather than the agent's graph |
| `"all"` | the store's history exactly as the provider keeps it, bookkeeping included |

`limit` counts what comes back, not what was read: `log(limit=5)` is
five commits of the kind asked for, however many stand between them. A
limit that asks for nothing gets nothing, whatever the kind —
`limit=0` is an empty log, and so is a negative one, matching the
provider's own history. A provider with no index makes no bookkeeping
commits, so `"work"` and `"all"` are the same history there. An unknown
kind raises `ValueError`. `ws.index.log()` is the agent's own fiction
and takes no `kind`.

`CommitInfo.parents` carries the ids a commit descends from: one for an
ordinary commit, two for a merge, empty for a root commit and for a
provider whose history is a list rather than a graph. A merge's first
parent is the side it was made from, so `ws.diff(merge.parents[0],
merge.id)` is the merge's own work. `CommitInfo.expired` is true for a
commit whose files [`store.expire`](store.md) removed: the record is all
that is left, and opening it raises `CommitExpiredError`.

### Tags (`ws.caps.tags`)

A tag is a name for a commit that outlives the call that made it —
immutable, and a garbage-collection root: the named commit and its
ancestry stay reachable for as long as the name does.

```python
ws.tags.add(name, *, at=None, info=None) -> str       # commit id
ws.tags.list() -> dict[str, str]                      # name -> commit id
ws.tags.info(name) -> TagInfo | None
ws.tags.delete(name) -> None
ws.tags.at(name) -> Workspace                # frozen; close it, see below
ws.diff(a, b) -> WorkspaceDiff                # two commit ids; needs
                                              # caps.versioned, not tags
ws.changed_since(ref) -> WorkspaceDiff       # tag name, commit id or Ref
```

`store.tags`, the store scope, takes the same verbs (its `add` names a
workspace or a ref) plus a bulk `list_info()`; it is under
[`store.tags`](store.md#store-tags).

**Two scopes, and the object you reach through is the scope** — no
argument to pass, and no flat namespace for embedders to partition
themselves:

| scope | belongs to | survives `Store.delete` | for |
|---|---|---|---|
| `"session"` (default) | this session | ❌ — it goes with the branch | commits worth naming: "before the refactor", "the state the report was built from" |
| `"store"` | no session | ✅ | publications: the snapshot an app serves, the state a link points at |

`ws.tags.list()` lists this session's own, so two sessions can each
hold a `v1` and neither sees the other's; `store.tags.list()` is the
one listing every session can read. Names come back the way you
passed them; the scope prefix kvgit stores them under (`<session>/`,
`@store/`) never surfaces, and a name that starts with one is rejected
so a scope can't be spoofed. The store prefix leads with `@`, which a
session id can never start with, so the two scopes cannot collide
however a session is named. Otherwise the rule is kvgit's: any
non-empty name without `%`, `/` included (`ValueError`). A new store
tag may also hold no `@` and no `:`, since a store tag is spelled
where `session@commit[:/path]` is
([`store.tags`](store.md#store-tags)). Tags never move — an existing
name raises `WorkspaceError` rather than being repointed. `ws.tags.add()`
commits staged work first (`info={"tool": "tag", "name": ...}`, like
`fork`), so the name means what the caller saw.

A session's tags are read through the workspace's own live handle, so
`ws.tags.info()` opens nothing and needs no bulk form; the store scope
has one, [`store.tags.list_info()`](store.md#store-tags).

`TagInfo` carries `name`, `scope`, `id` (the commit), `tree`,
`time`, the `info` dict, and `dangling` (the commit is not in the
store — damage, not an ordinary state). `ws.index.tags.info()` fills
the same record with `scope="index"` and the named commit's `tree` /
`time` / `info`, a bookmark carrying none of its own.

<a id="frozen-workspaces"></a>
**Frozen workspaces.** `ws.tags.at(name)` returns a `Workspace` over the
tagged state that can be read but never written — **by every door**:
`ws.frozen` is True, `autocommit` is forced off, `ws.files.write` /
`edit` / `remove` / `put`, `commit`, `fork`, `tags.add`, `checkout`,
`take` and `land` raise `NotSupportedError`, the host-side `ws.files.fs`
is read-only too, and the executor holds a read-only filesystem **and a
read-only cache**, so a shell redirect, `open(..., "w")` or `cache["x"]
= 1` from agent code fails where it happens with a message naming the
tag (`ws.files.fs.write(...)` and `ws.cache["x"] = 1` from the host
raise `PermissionError` the same way). On an executor with its own
substrate — a dud guest — the write lands in that substrate before
anything here can stop it, so the workspace refuses the harvest instead:
nothing is absorbed, the guest is re-synced from the frozen tree, and
the call comes back with a non-zero `exit_code` / an `error` carrying
the same refusal. `ExecutionContext.frozen` tells an executor it may
refuse earlier; nothing depends on it doing so. Reads, `run_python` that
only reads, and apps dispatch all work; `discard()` and `close()` work.
It inherits the parent's construction settings the way `fork` does —
python config **including its live host objects**, mounts, root,
executor factory, commands — so an app served from a snapshot still
talks to the session's live db. The files are frozen; the host's world
is not. A store-level frozen open (`store.tags.at`, `store.resolve`,
`Publication.open`) opens a tree rather than a session, so it has no
settings to inherit and takes them as keywords at the call instead
([Frozen opens](store.md#frozen-opens)).

**`diff` and `changed_since` need `caps.versioned`, not `caps.tags`.**
Comparing two commits is a versioning question; a name is one way to
reach a commit and not what makes two of them comparable. On a provider
that versions without naming, `changed_since` takes a commit — the name
lookup is the half `caps.tags` gates.

**`changed_since`** takes a tag name, a commit id or a `Ref`, and
compares it with the current head. A name is looked up as this
session's tag first and the store's second, so `ws.changed_since("v1")`
is the everyday spelling and a published store tag needs no extra
argument.
`WorkspaceDiff` holds `added` / `removed` / `modified` as absolute
workspace paths — `/workspace/data/in.csv`, the way agent code and
`ws.files.fs` name files. Framework keys (the cache, the stored
conversation, the filesystem's own bookkeeping) are not files and never
appear; neither do paths that are never work (outside the root, the
app runtime's authoring output, the embedder's `ignore=` patterns,
listed by `ws.ignore`). Staged-but-uncommitted work is not in the diff
at all (check `ws.uncommitted`).

It also carries `seed`: the paths the session the diff *ends at* was
seeded with, when it was narrowed by `fork(paths=)`, and empty
otherwise. `diff.in_seed` and `diff.elsewhere` split `diff.paths` by
it, which is how a caller reading a delegate's diff tells the work it
sent the delegate to do from everything else it touched. The merge
takes both — the grouping is what stops the second from going
unnoticed. It groups by the *seed*, not the delegate's current view: a
file the delegate created is in its view because it made it, and that
is exactly a change the caller has not seen before.

`modified` is the content question: a file re-saved with the bytes it
already had is not a change, even though it is a new write. kvgit
compares blob pointers, so the provider reads the bytes at both
commits for the paths that diff flagged — one read per candidate per
side — and keeps only the ones that really differ. `tree` behaves the
other way and is meant to: it moves on any write, because kvgit stamps
each entry with when it happened. `tree` identifies this exact write;
`diff` identifies the content.

