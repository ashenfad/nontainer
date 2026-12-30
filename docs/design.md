# Design notes

Why nontainer is shaped the way it is. This is the rationale doc — for
*using* nontainer, see [quick-start](quick-start.md) and the
[API reference](api.md); for the verbs the agent types, [ws-git.md](ws-git.md);
for the apps extra, [apps.md](apps.md); for writing against the seams,
[extending.md](extending.md).

## Script model, not a persistent REPL

Each `run_python` call is a fresh [sandtrap](https://github.com/ashenfad/sandtrap)
execution against the workspace. There is no long-lived interpreter
holding your variables between calls — a call runs, its top-level
bindings come back in `result.namespace` for the host, and the
interpreter is gone.

Durable state lives in three planes instead, each with one job:

- **`cache`** holds **data** — picklable values, versioned with the
  workspace.
- **`helpers/`** holds **code** — `.py` files on the filesystem,
  re-imported on demand.
- **the filesystem** holds **artifacts** — everything else the agent
  writes.

This is deliberate and it matches [agex](https://github.com/ashenfad/agex),
so an agent's mental model transfers verbatim. The alternative — a
resident REPL whose namespace *is* the state — couples "what the agent
computed" to "a live process that must stay up," which is exactly the
coupling a persistent, forkable, restorable workspace is trying to
break. Reusable code as importable files (not as REPL history) is what
makes fork and checkout mean something: you're versioning source and
data, not a heap.

## Commit granularity is the tool call or turn, not the write

A mutating tool call stages its filesystem and cache writes and flushes
them as **one atomic commit** carrying `info` metadata (`{"tool":
"terminal"}`, etc.). Two knobs:

- **Per-call** (default): every mutating call is its own commit.
  Maximum durability, chattier history — right when the loop is opaque
  to you (an MCP server can't see turn boundaries).
- **Per-turn**: `WorkspaceTools(commit="turn")` defers commits to a
  turn boundary hook, so a many-call turn is one commit (the agex
  model). Cleaner history; a crash mid-turn loses that turn's staged
  work (kvgit staging is in-memory).

Storing the agno session in the workspace moves the per-turn commit
off that hook: the db fires it when agno persists the run, because post
hooks run *before* that, and a hook-driven commit would hold the turn's
files but leave its conversation for the next commit. See
[agno-sessions.md](agno-sessions.md).

Under a turn (`ws.turn(run_id)`), neither the hook nor the db commits:
ending the turn stores the run, settles the inbox and lands the one
commit, stamped with the run and how it ended (`completed`,
`cancelled`, `interrupted`, `failed`). That is the per-turn unit for
any loop, not only agno's, and a workspace takes one turn at a time
(`TurnInProgress`).

Both of those are the *framework* committing — everything uncommitted,
at a moment the agent did not choose. That is safe to do at any moment
because the agent's own git is measured against the agent's own last
commit, not the store's head (next section).

Individual writes are deliberately *not* the unit: a handler that writes
three files mid-request, then raises, should leave nothing behind. The
staged buffer gives that atomicity for free, and high-tempo operational
state (an app's per-request scratch) belongs in an unversioned sidecar,
not in the commit history.

Results pin the commit they produced — `result.commit` is the id
(or `None` for a read-only call), so `ws.checkout(result.commit)` is
compensation by identity rather than counting steps. Read-only calls
don't commit at all; `ws.head` pins the state they observed.

## A session's history is append-only

Within a session, a branch head only ever moves forward. `ws.checkout`
does not rewind it: the target's state is *written* into the working
tree and committed, so going back is a new commit whose keyset equals
the target's — files, cache, the ws-git blob, the stored
conversation, everything the session holds. Going back is by
identity: name a commit from `log()`, since counting positions in a
log the verb itself appends to means something different each time.

That gives three properties worth naming:

- **Abandoned turns stay in the log.** The commits a checkout stepped
  off are still reachable from the head, so garbage collection never
  reclaims them and `store.clean()` finds nothing after a checkout.
  Nothing has to be tagged or forked before stepping off it. A host that
  wants the space back calls `store.expire`, which removes what commits
  older than a given age held and leaves them in the log.
- **Undo is redo-able.** The commit before a restore is the one the
  restore stepped off, so checking that one out goes back to where the
  checkout was invoked.
- **One verb, one behaviour.** The agent's `ws-git checkout` restores a
  tree and rewinds its own head while the store appends; the host's
  `ws.checkout` restores the whole session and the store appends. Two
  callers, one story about the store.

The only thing that moves a head backward is store-level admin —
`Store.delete` drops a branch, and its commits become collectable.
A live session never loses history it wrote.

## ws-git is a fiction over the store's history

An agent asks for git — an index it fills across several edits,
commits it names, a log it can read back. The store underneath has its
own history, made by the framework for durability at moments the agent
never chose. Those are not the same history, and the first version of
this tried to make them one: an agent commit WAS a framework commit,
and staging suspended autocommit so unstaged work stayed out of the
store until the agent landed it. That collided with the framework's
own durability points and with the plain rule that nothing an agent
writes should sit outside the store.

So the agent's git is metadata instead — a blob at a reserved key
holding the agent's head (a store commit hash), the staged paths, the
agent's tags, the context of an outstanding merge and the commit it
landed on. The rules below are the whole model:

- **The framework's commits are plumbing.** `status` diffs the working
  tree against the AGENT's head, so a turn hook, a session db or an
  autocommit between two edits leaves a composition exactly as it was.
  Nothing is withheld from the store and nothing suspends autocommit:
  an agent's work in progress is durable from the moment it is
  written, and still not in the agent's commit until the agent says
  so.
- **An agent commit's tree is exactly what the agent committed.** The
  paths modified but left out are written back to their content at the
  agent's head, the keyed commit is made, and the work in progress is
  written back into the tree straight after. Without that step a
  partial commit absorbs the unstaged edits into its own baseline —
  `status` goes clean over work the agent did not commit, and a later
  checkout brings it back as if it had.
- **The fiction's bookkeeping is part of its operations.** That
  restore, the tree a checkout writes, and the blob a merge records
  are committed by the operation itself, keyed to the paths it
  touched — not left to `autocommit`, which a per-turn host turns off,
  and not allowed to sweep up unrelated dirty work. A refused commit
  (a CAS conflict) puts the working tree and the index back. Which
  commits are the agent's is one rule: `info["tool"]` is the verb the
  agent composed (`ws-git`) or a host verb that changed its tree and
  took a place in its graph (`ws-git.merge`, `ws-git.revert`,
  `ws-git.cherry-pick`, `ws-git.apply`); the bookkeeping's `ws-git.restore`,
  `ws-git.checkout`, `ws-git.merge-record` and `ws-git.fork` are
  plumbing like the framework's own.
- **`log`, `show` and `diff` walk the agent's graph**, threaded
  through `virtual_parents` in commit info. The framework's per-call
  commits are never in it, so a log is the agent's own work and not a
  transcript of its tool calls; `ws-git log --all` is the escape that
  shows every commit the session holds, bookkeeping included.
- **Branches are real branches.** A session IS a branch, so `ws-git
  branch <name>` forks a session rather than making a pointer, and
  `ws-git checkout <ref>` restores a tree rather than switching: the
  fiction rewinds its own head, the store appends the restore as a new
  commit — which is exactly what the host's `ws.checkout` does with the
  whole session, so a host checkout rewinds the fiction too (its head
  is a key the restore carries). A merge takes only what has been
  committed on both sides, which under the fiction means
  *agent*-committed, and refuses a source that has more: the target
  refuses while it has work in flight, the source is merged at its last
  agent commit rather than at its store head, and a source whose agent
  has written since is refused rather than merged at a state it has
  moved past.
- **History is append-only, all the way through the fiction.** Every
  verb that looks like it moves a head backward appends instead:
  `ws-git checkout` appends the restore, `revert` and `cherry-pick`
  append the change they compute, and `merge --abort` appends the
  commit that takes the tree back, leaving the conflicted merge it
  undoes in the history for anyone who still wants it. That is why
  `rebase` is refused by name rather than approximated, and why a tag
  here pins nothing: every commit the agent made is reachable from its
  head already.
- **A fork starts fresh, and leaves a mark saying where.** The child
  gets no head, no staged set, no tags, no stash and no outstanding
  merge; an index is a composition in progress, and a delegate does not
  start halfway through somebody else's. The reset lands as a
  `ws-git.fork` commit, and EVERY fork lands one — a parent that never
  used ws-git included, where there is no state to clear. The commit is
  the child's fork POINT as well as its reset: without it, the change
  in a delegate's first commit reads as every file it inherited.
- **Merge moves files; the fiction's own state takes ours.** The blob
  and the view record are registered `ours` over the whole key, so a
  merge never brings the source's head, staged set, tags, stash record
  or outstanding merge across, and merging a delegate that was given a
  narrow view never narrows the caller. Two agents' bookkeeping is
  never reconciled, which is what keeps the merge rules about files
  alone.
- **A commit's change is measured against its VIRTUAL parent.** What a
  commit changed — what `revert` undoes and `cherry-pick` applies — is
  the difference from its parent in the agent's graph, never the
  store's: the framework commits an agent's edits for durability as
  they are made, so the store parent of a ws-git commit already holds
  them. An agent commit with none before it is measured against the
  commit its session was forked at, and against the empty tree for a
  session that never forked, so reverting a first commit removes the
  files it introduced.
- **Nothing moves the tree while a merge is outstanding.** A conflicted
  merge is a composition in progress: the markers are in the tree, and
  the recorded paths are the only thing that says they are there. A
  verb landing a change of its own would mark files the merge already
  marked, with no way to tell whose conflict is whose; one moving the
  tree elsewhere would carry the markers along and drop the record of
  them, leaving a clean status over a tree full of them — which is what
  a checkout of the merge commit itself would do. So every verb that
  moves this tree refuses until the markers are gone, and the message
  names the two ways out: commit the resolution, or
  `ws-git merge --abort`.
- **A tag is the agent's bookmark, not a store tag.** A name in the
  agent's blob pointing at one of its own commits, then a ref wherever
  a ref is taken. The store's tags are garbage-collection roots that
  deliberately outlive the session that made them; this one holds
  nothing in place, because an append-only history already reaches
  every commit the agent made from its head. So it is session-local:
  gone when the session is, not inherited by a fork, not brought over
  by a merge. A name spelled like a commit id (seven or more hex
  characters) is refused, which is what lets a tag be read before a
  hash with nothing ambiguous about it.
- **A stash is an ordinary session on the store.** `ws-git stash` forks
  the modified working set to `<session>.stash-N` and checks the agent
  back out at its last commit, so what the branch holds is the change
  and a pop is an ordinary three-way against that same commit. Nothing
  in the store learned what a stash is: `store.sessions()` lists the
  branch while one is up, and dropping it is `Store.delete` by name.
  What marks it as a stash is a record in its own ws-git blob, so a
  branch merely NAMED like one is not mistaken for one.

The one thing the substrate must provide is a keyed commit
(`provider.commit_keys`, gated by `caps.index`). Everything else is
bookkeeping over ordinary reads and writes, which is why the fiction
is provider-shaped rather than kvgit-shaped.

Whether the agent gets the verbs at all is the embedder's call: `ws-git`
is a terminal builtin registered by `register_wsgit(ws)`, the way
`enable_apps` registers `ws-curl`, and a session where nobody called it
answers `ws-git: command not found`. The host's `ws.index` needs no such
switch — a workspace whose provider has `caps.index` always has it.
Every verb, its output and its refusals are in [ws-git.md](ws-git.md).

**Delegation is a tool; versioning is the terminal.** The two halves are
spelled in different places on purpose. Sending work out is a `sessions`
tool call — one tool with an `action` argument, registered by the
adapters only when the embedder supplies a `SessionRunner` — and
bringing the work back is `ws-git diff <name>`, `ws-git worktree add
<dir> <name>`, `ws-git merge <name>`, `ws-git checkout <name> --
<paths>` or `ws-git cherry-pick <name>@<commit>` in the terminal, next
to every other verb over history. A tool never enters the executor: the model emits
it, the host runs it, the result lands in the transcript, so delegation
needs no transport on any rung and changes nothing per substrate, where
`ws-git` relays into the sandbox because a shell verb runs there. It is
also where the embedder's own concerns already live — who may fork or
read whom, budgets, the pending-merge UI — the same seam `test_app` sits
on. What the parent composes is the child's *branch*, and the terminal
already composes branches, so a second spelling for `merge` would buy
nothing and cost the model a choice.

## Delegation: forks, views and merges

A session is a kvgit branch carrying the whole world — files, cache,
the conversation. Forking one is O(1) and kvgit already three-way
merges branches, so delegating to a subagent, spawning a fresh worker
and consulting another session need no new primitives. They need a
calling convention over the ones that exist, plus a sparse view.
The convention itself — the helper, the records, the runner seam — is
in [sessions.md](sessions.md); this section is why it has that shape.

**Consult is not a merge.** Two unrelated sessions share only the
store's initial empty commit, so a three-way merge from there sees
every shared path as added on both sides and conflicts, and the
conversation record has no merge rule at all. Getting files from an
unrelated session is a take — `ws.take(ref, paths=[...])` — with
provenance in the commit's info, never a merge.

**A fork point is always a commit.** If the parent has uncommitted
writes, the fork lands them first and branches from *that* commit.
Forking a copy of the staging buffer would give the child a base that
never existed in history, no commit to point at as "delegated here",
and a merge base predating the parent's own uncommitted edits — which
would then come back looking like the child's work.

**The view is sparse, not a fence and not a prune.** `fork(paths=)`
narrows what the child's filesystem shows; its branch still holds
everything the parent had. A prune commit would make the merge back a
special case (every pruned path reads as a deletion on the child's
side), and a fence — refusing reads outside a set while the tree still
lists them — is a lie the agent trips over. A sparse checkout is the
shape git already has for "I only need this part", and the merge stays
ordinary three-way with no rule to special-case.

It comes with **one write rule, better than git's**: the child may
create a new path anywhere (it merges as an addition, and a delegate
needs somewhere to put notes), and a created path joins its view so it
can read back what it made; modifying or deleting a path that exists
outside the view is refused at write time, naming the view. You cannot
overwrite what you cannot see. The provider knows the full keyset, so
the check is cheap, and a guest rung applies the same rule to the
write harvest — the only way a guest can reach a hidden path is by
recreating it by name.

A change that lands beneath the view keeps to it as well. A merge into
a narrowed session takes what the source brings, hidden files
included, and leaves them hidden, as git's sparse checkout does; but a
file the merge leaves with conflict markers is the session's to
resolve, so it joins the view. A take, an apply, a revert and a
cherry-pick put the write rule to the files they resolve to: a hidden
one refuses the whole change before anything lands, and one they
create joins the view.

**The merge unit is the child's whole diff**, not the paths the caller
remembers pushing. Collateral edits are the common case — the delegate
touched a caller in `main.py` — and taking only what was seeded yields
a tree that does not run. `diff` groups changed paths as *in the
child's seed* vs *elsewhere* so collateral cannot be missed;
`checkout <ref> -- <paths>` is the deliberate narrowing.

**Merge is filesystem-only.** Files merge three-way; every other plane
takes ours:

| keys | rule |
|---|---|
| file keys (a VFS blob and the metadata row beside it) | three-way, marker merge; the row field-aware, its size taken from the merged bytes |
| `__cache__/*` | ours — a delegate's working memory does not come back |
| `__conversation__/*`, and a session's older `__agno__/*` | ours — a delegate's conversation does not come back; what it has to say arrives as its answer. Both planes, so a delegate still on the old one brings neither |
| `__compaction__/*` | ours — compaction's folds describe this session's conversation ([compaction.md](compaction.md)) |
| the ws-git blob (head, staged set, tags, stash record, outstanding merge), the view record, and the cwd key older commits hold | ours |

"Ours" has to own the *whole* prefix, not only contested keys: a merge
function runs only where both sides changed a key, so a run the
delegate added under `__conversation__/runs/<id>` would ride in
untouched. So those prefixes are registered as a `MergeChoice` over the
prefix — a
whole-side policy that also drops their-only adds — and only for the
merge verb. An ordinary commit that loses its CAS to a second handle on
the SAME session must still take that handle's conversation, which is
this session's own.

**Judgment to the LLM, bytes to the machine.** The merge is
mechanical: child-only changes apply, disjoint two-sided changes union,
identical bytes on both sides are not a conflict, and overlapping edits
come back with `<<<<<<<` markers. It never guesses. And it always
commits or changes nothing: a conflicted merge lands *with* the markers
and the provider tracks an outstanding merge context — `ws-git status`
shows `## merging` and `UU`, `diff --check` finds the markers, and the
next commit that removes them clears it, as does `ws-git merge
--abort`, which restores the tree to the commit the merge landed on and
appends that restore. A deliberate deviation from git, which leaves
conflicts uncommitted: here the conflicted state is itself a commit you
can check out, and there is no working tree to leave things in.

**A fork starts with a fresh ws-git state.** A branch carries the
workspace — files, cache, and with `inherit="full"` the
conversation — but never the agent's index, head, outstanding merge or
tags. That reset is what lets the merge rule reach a delegate at all,
since it is what gives the delegate a graph of its own to be measured
against. A delegate is the author of its own commits — nothing composes
one on its behalf, because a commit nobody wrote is a worse answer than
an honest refusal, and a delegate that committed and then wrote past it
is refused with what it left out reported. Before its first commit a
delegate is measured from the tree it was forked with: what it
inherited is not work it did, and what its view hides is not its
business.

**Work lives under the root.** Anything a session writes outside the
workspace root (scratch under `/tmp`, a library's cache at
`/.matplotlib`) is the sandbox's state, never the agent's work: no
status lists it, no commit or merge takes it, no diff shows it. A dud
guest only ever sees the root's subtree, so local sessions now agree
with it. Beside that, the app runtime's authoring output and whatever
the embedder's `ignore=` patterns name (its `.gitignore`) are treated
the same way; see `nontainer.ignore`. All of these are kept with the
session. Folders the embedder names with `scratch=` are not: their files
are held in memory until it closes (`nontainer.scratch`).

**Providers degrade honestly.** kvgit does all of it. An unversioned
provider refuses fork, merge, diff and take by name rather than
approximate them, and AgentFS is one today: its spike provider has no
commits yet. A provider that gains commits before a merge engine should
still refuse `fork` and `merge`: a fork you cannot merge back is a
trap, not a rung.

## Tags have two scopes, and nontainer picks them

A commit id is precise and unmemorable, so commits get names.
The question a naming feature has to answer is what a name *belongs
to*, and leaving that to embedders is how one flat namespace becomes a
convention nobody wrote down: session ids stuffed into tag strings, two
sessions racing for `v1`, and teardown that either orphans names or
deletes someone else's.

So the scope is part of the API. A **session** tag belongs to the
session that made it: another session's `v1` is a different tag, a
session lists only its own, and deleting the session deletes them —
that is what makes tagging cheap, because naming a state costs nothing
you have to clean up later. A **store** tag belongs to no session: it
is visible from every workspace on the store and survives the deletion
of the session that made it. That is the whole difference, and it is
the difference an embedder actually has: a commit worth naming
inside a conversation, versus a publication that has to outlive the
conversation — the snapshot an app serves, the state a link points at.

Storage keeps that separation honest rather than by convention: a
session tag is stored under `<session>/`, a store tag under `@store/`,
and a session id can never begin with `@` — so no session, however it
is named, can write into the scope that outlives it.

Both ride kvgit's tags, which are branch heads under a reserved name,
so a tagged commit anchors garbage collection with no rule of its
own: the state a publication names stays readable after everything else
about its session is gone. Readable needs one more thing, because kvgit
reads through a branch handle and a store tag belongs to no branch: the
store owns a reserved branch of its own, `@store/anchor`, minted the
first time a store-scoped read finds no session and no publication to
borrow from. It holds one empty commit, so it is a place to read from
and nothing else — and a store tag never depends on a session
outliving it. `store.tags.at` opens it as a **frozen**
workspace —
the files read-only down to the executor's filesystem, nothing able to
commit — because a published snapshot that could be written to is not
a snapshot.

**A store tag is also a ref**, wherever a verb reads one: the host's
(`ws.expand_ref`, `ws.files.attach`, `ws.take(tag, paths)`) and
the agent's (`ws-git worktree add`, `checkout <ref> -- <paths>`,
`diff`, `log`, `show`). Such a ref carries the tag where a session
would go and names the commit outright, so the read is frozen and
needs no branch — which is what lets an agent mount and take from a
state whose session was deleted months ago. The verbs that WRITE to a
named branch take no tag: there is no branch for a merge to come from.
A bare name is a session first and a store tag second, since a session
is the thing a listing shows.

## Publications

`store.publish(ws, name)` is the tag with the three things a served app
needs added to it. It derives a **new commit** holding only the app
subtree, on a reserved branch of its own, tagged store-scoped, recorded
in a small registry.

The derived commit is the whole idea. Tagging the session's own commit
would have been one line, and it would have published the transcript,
the uploads and the cache along with the app — a handler under a frozen
workspace reads the entire tree, and an export hands over the entire
tree. It would also have pinned the session's whole history alive,
because a tag keeps its ancestry reachable, so publishing v1 would make
the session immortal. And a fork from a version would inherit somebody
else's conversation, which is not what "work on this app" means.
Deriving fixes all three at once: privacy, garbage collection, and
forkability are the same property seen from three sides. The cost is
copying blobs, which is nothing at app sizes and would be nothing at
all under content addressing.

Provenance still matters, so it is kept as a **soft reference** in the
commit's info rather than a parent pointer: `published_from` names the
session and commit a version came from, and pins neither.

The branch is not bookkeeping. kvgit reads through a branch handle,
and a publication brings its own rather than borrowing a live session
or leaning on the store's anchor: the version, its tag and the handle
they are read through are one object that a teardown of everything
else leaves whole.

The registry — which versions exist, which one is current — is the
mutable half, and it is deliberately **generic**: no token, no route,
no database. Those describe a deployment of an app, not the app, and
they differ per embedder; a studio keeps them in its own table keyed by
name. What nontainer owns is the part every consumer would otherwise
reinvent identically.

## Old layouts migrate in one explicit step

Before monkeyfs 0.1.10 a branch kept every file's metadata in one
`__vfs_metadata__` table, and nontainer kept its own cwd under
`__cwd__`. For a while both were drained implicitly: an open dropped
`__cwd__`, monkeyfs moved a table entry to a row when that path was
written, and every merge carried rules for both keys. The draining
never finished — an entry leaves the table only when its path is
written, so a branch whose old files are never rewritten carries the
table forever — and it cost a merge rule per dead key on every commit.

So the conversion is explicit instead. `store.migrate_layout()` (or
`python -m nontainer.migrate`) rewrites each session head in one
commit; a writable open or a merge of a head still in the old layout
is refused by name rather than half-read. Frozen state is left as it
is: a tag and a publication name one state something may be serving,
and history is append-only, so none of them is rewritten. They still
read right because monkeyfs keeps its read fallback for the table, and
the verbs that bring an old commit's state into a live head — restore,
revert, cherry-pick, fork — convert it on the way in. The rules live in
one module (`nontainer/migrate/`), used by both the migration and those
verbs, so there is one definition of "the current layout".

## Tool exposure adapts to the environment

`tools="auto"`, on the shared `Toolset` under both the agno toolkit
and the MCP server, picks the surface from the config:

- **Plain workspace** (no host objects or `classes`, cache off) → one `terminal`
  tool, with `python` as a shell builtin bridging `run_python`. The
  shell frame tells no lies: `python` genuinely has script semantics
  and composes in pipelines.
- **Augmented workspace** (host objects, `classes`, `cache`, namespace-out
  conventions) → `terminal` **and** a separate `run_python` with its
  own framing, because script semantics would mislead about the
  namespace magic.

The diagnostic that settled it: if the terminal tool's description has
to explain namespace behavior, you wanted the split. `tools="terminal"`
/ `"split"` force it explicitly.

**Concurrency companion.** Tool descriptions instruct one call per turn
(batch via multiline scripts / `;` / pipes), so mutation is implicitly
sequential inside a script. Harnesses can't enforce per-tool
singularity (agno has no such flag; model-level `parallel_tool_calls=
False` is all-or-nothing), so a per-workspace lock is the backstop:
parallel calls serialize safely — each atomic and committed — rather
than corrupting each other. `Workspace.run_python()` is always the
embedder surface; the terminal `python` builtin is a thin bridge over
it, so the split is about framing, never behavior.

## Three seams, and where a session ends

nontainer separates three contracts that most sandboxes weld together,
and each is a real object rather than an internal detail:

- **`WorkspaceProvider`** — where state *lives*: fs + kv + the
  versioning verbs. `Workspace` is the session-scoped face of it.
- **`Executor`** — how code *runs* against that state: the python
  sandbox, the shell, worker lifecycle, result rendering. `Runtime`
  (`ws.runtime`) is the workspace-side face of it.
- **`SessionRunner`** — how an *agent turn* runs. The embedder owns the
  model and the loop, so nontainer names the seam and the delegation
  helper calls it.

The split that matters at runtime is the second one, and it has a
direction: executors never commit. A runtime produces results (and, on
a remote executor, a diff of what changed); the workspace absorbs
them, holds the single-writer lock, and decides what becomes a
commit. That is why swapping the executor for a real machine never
touches the versioning semantics — commit-per-call, fork,
checkout were always properties of the state layer.

The third object is `Store`, and it exists because a session is not
the only unit. Deleting a session, listing what a user has, sweeping
storage nothing reaches, and naming a commit that must outlive the
conversation that made it are all operations on the *set* of sessions.
Grafted onto a session handle they read as accidents of whichever
workspace happened to be open — `ws.tag(name, scope="store")` said
almost the opposite of what it does, since the whole point of that
scope is that the session is irrelevant. So store-level state lives on
`Store`, session-level state on `Workspace`, and a caller can tell
which is which by where the verb is.

The same rule sorts the verbs that move state between sessions. There
are two families, and they differ in what moves and in what a conflict
does. The framework's, `ws.checkout(commit)` (restore the whole
session) and `ws.land(base, theirs)` (land a fork's result), move the
session's *state* as a framework commit and never write a conflict
marker: a change `land` cannot make cleanly is refused whole. The
agent's git, `ws.index.merge` and `ws.index.apply`, moves *files*,
lands a commit in the agent's own graph, and leaves conflict markers
for the agent to resolve. So the first family is on `Workspace` and
the second on `ws.index`, beside the agent's `commit` and `log`: a host
that calls `ws.index.merge` can see from the call that it is acting in
the agent's history. Revert and cherry-pick are `apply` with its two
sides chosen for the caller, so they stay the agent's terminal verbs
and have no host method. A take (some paths made to match a ref) is
the host's, and is `ws.take(ref, paths)` rather than a second form of
the whole-session restore; the agent keeps git's spelling,
`ws-git checkout <ref> -- <paths>`, because that is the one a model
knows.

`nontainer.workspace(session)` stays as sugar for
`Store(...).open(session)`: the one-session case is the common one and
should not get longer.

## Five layers, one direction

The package is one distribution, and inside it the modules sit in five
layers:

| layer | modules | what it is |
|---|---|---|
| core | `store`, `workspace`, `runtime`, `protocol`, `executor*`, `providers/`, `turns`, `conversation`, `values`, `conformance/`, `agentgit`/`wsgit`, `wsverb`/`wscurl`, `artifacts`/`ui`/`dud_outputs`, ... | the fake little computer, and the seams above |
| sessions | `sessions` | delegation: a child session, a job, an answer |
| apps | `apps/` | the request loop over a workspace tree |
| testing verbs | `wspytest`, `wsvitest` | `ws-pytest` and `ws-vitest` |
| adapters | `adapters/` | the shared toolset, agno (tools, session db, compaction, conformance harness), MCP, a2ui, observation rendering |

The rule is that **core imports nothing from the other four, and the
other four run on core's public API**. One direction, no exceptions,
including the lazy import inside a function that looks harmless
because it defers rather than removes the dependency.

This buys two things. An embedder can take core and sessions without
apps, an adapter, or a browser; and every feature above core is proof
that core's public surface is enough to build on — the moment one of
them needs a private attribute, the answer is a public name, not a
reach-in. The rule is not a convention anybody has to remember:
`tests/test_layering.py` walks the package with `ast` and fails on the
first import or underscore attribute that crosses the wrong way, and
`tests/test_apps_surface.py` holds the tighter version of it for the
apps extra: no private attribute of `Workspace` is reachable from
`nontainer/apps/`. The one deliberate exception is ws-curl's ferry
spec, which lives in core (`nontainer/wscurl.py`) beside the relay
every `ws-*` verb shares (`nontainer/wsverb.py`) precisely so `apps/`
never has to reach for internals.

Whether nontainer is ever split into separate distributions is a
question for the day someone actually wants `nontainer-core` on its
own. Holding the seam now means that day is a repackaging rather than
a redesign.

## Warm workers expire when the embedder says so

Under process/kernel isolation, a view's resident workers rise toward
`PythonConfig.warm_view_workers` and, left alone, never decay: the cap
is a floor you fill and then keep paying for — per distinct view, per
workspace, and each one heavy on a pandas/plotly policy. At the default
of 1 that is a small bill. It matters for exactly the embedders told to
raise it (anyone serving concurrent app traffic), and in a multi-user
host with many open workspaces it multiplies.

Reaping an idle worker is semantically free, which is what makes it
worth doing: a view call is a fresh execution, so a rebuilt worker
loses nothing the contract offers — only warm imports, which cost time
on the next call, not correctness.

The constraint that shaped it is not obvious: **lazy expiry on checkout
does not work.** It fires only when there is traffic, and the case that
matters is memory held while nothing is happening. That left a
background timer thread — nontainer has none, and adding one to a
library means every embedder pays for a policy only some of them want —
or an embedder-driven `Runtime.reap_idle(max_age)` called from a
periodic task the host already owns. It is the latter, which is how
the rest of this splits: mechanism here, policy and scheduling with the
embedder, the same shape as the call table's `sweep` and `store.clean`. It
answers 0 on every rung with nothing to reap, so an embedder calls it
across every workspace it holds without branching on the executor.

## Sandbox honesty

In-process mode (`isolation="none"`) is a walled garden for cooperative
LLM-generated code, not a boundary against adversarial code — inherited
straight from sandtrap's own framing. When you want real distance, the
`isolation="process"` / `"kernel"` ladder is there (with sandtrap's
kernel-degradation caveats). We don't use the word "sandbox" in the
pitch; the pitch is the *workspace*.

## Later / maybe

- **Browser compute** — a published app served from the visitor's
  browser with the host-object bridge as the only server contact, and
  a third rung whose guest is a Pyodide worker in a tab, so the server
  keeps the provider and the loop and each user's machine runs each
  user's agent. Written up in [roadmap/browser.md](roadmap/browser.md):
  the trust boundary a browser-served publication moves and the rule
  that answers it (a visitor-facing host object is a public API the
  embedder shapes for that audience), the one contract note (`open`
  binds lazily), and why warmth is the embedder's. *Shipped in 0.7.7,
  ahead of both:* the ranged read on the filesystem protocol (the
  roadmap's Phase 0), `test_app` as a driver protocol
  ([apps.md, "The driver seam"](apps.md#the-driver-seam)), and static
  publications served with no executor
  ([apps.md](apps.md#static-publications-files-only-and-no-executor)).
  The browser-served publication and the Pyodide rung are still
  later; the roadmap's "Where this stands" is the ledger.
- **Curation** — agents learning from each other's sessions: a
  conversation read as files beside the tree that wrote it, a wiki kept
  from what recurs, skills that ship code and upgrade three-way, and a
  gate that has no answer key, so it tries a skill on forks of real
  states and then on probation. Written up in
  [roadmap/curation.md](roadmap/curation.md), with a ledger of what is built.
- **Schedules** — agents running work later or on a cadence with
  Unix-shaped verbs: `ws-at` and `ws-cron` write crontab lines as files
  in the workspace's `cron/`, a fire runs the line as a terminal command
  with no model, and a run that needs the agent says so with `ws-wake`.
  nontainer owns the verbs and what a fire means (`run_fire`); the
  embedder owns the clock, the runtime registry, and spend. Written up
  in [roadmap/schedules.md](roadmap/schedules.md), with a build order
  for the Python and Studio integrations. The Python host API and
  terminal verbs are in [Scheduled commands](schedules.md).
- **Compaction** — past a token budget, the older turns of a
  conversation are replaced in what the model is sent by one summary,
  recorded in the workspace so rewind and fork carry it; the stored
  conversation and the person's transcript keep everything. nontainer
  keeps the record of a fold and its rules, which every harness and
  reader share; each loop folds in its own way, and agno's adapter is
  nontainer's own. Basic compaction and the agno adapter shipped in
  0.8.8, and the harness corpus pins the contract; chaptering is the
  later part. Written up in [compaction.md](compaction.md),
  with a ledger.
- **run-ts** — a Node sidecar wrapping
  [agex-ts](https://github.com/ashenfad/agex-ts)'s runtime worker,
  bridged over an RPC filesystem. The only piece that needs Node;
  deferred until something pulls for npm-ecosystem authoring.
- **AgentFS commit/restore** via whole-file snapshots. The provider
  spike is unversioned today; wiring snapshots as commits is future
  work.
- **Merge-fn presets** for concurrent writers on one branch. kvgit has
  the CAS + three-way-merge machinery, and nontainer already registers
  policies for its own keys (the ws-git blob, the view record,
  file metadata rows), so a commit that loses its CAS to another handle
  on the same session merges those rather than raising. Opinionated
  defaults for the contents themselves — files and `cache` entries both
  writers changed — don't exist yet.
- **Distribution** — upstreaming a thin `WorkspaceTools` to agno's
  toolkit registry, and an MCP Skill document. Channels, not code.
