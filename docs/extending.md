# Extending nontainer

For implementers of the three seams (a new substrate, a new place code
runs, the agent loop behind a delegation) and of a harness, the loop
that drives a session. If you are embedding nontainer rather than
extending it, the [API reference](api.md) is the page you want; why
the seams are drawn here is in the
[design notes](design.md#three-seams-and-where-a-session-ends).

The contracts live in one module, `nontainer.protocol`, so an
implementer of any of them reads one file:

| seam | what it decides | the workspace-side face |
|---|---|---|
| `StoreProvider` | how to find and open sessions | `Store` |
| `WorkspaceProvider` | where state lives | `Workspace` |
| `Executor` | where code runs against it | `Runtime` (`ws.runtime`) |
| `SessionRunner` | how an agent turn runs | `nontainer.sessions.Sessions` |

## StoreProvider

Supply a `StoreProvider` when your backend knows the session inventory
and can open committed states. For a callable that only opens a live
workspace, keep using `Store(provider_factory=...)`.

```python
class StoreProvider(Protocol):
    def open(self, session: str, *, create: bool = True) -> WorkspaceProvider: ...
    def heads(self) -> Mapping[str, str | None]: ...
    def snapshot(self, ref: Ref) -> WorkspaceProvider: ...
```

- `open` returns a fresh live handle. With `create=False`, look up and
  open an existing session in one operation. A missing session raises
  `WorkspaceError` without creating anything, even during a concurrent
  deletion.
- `heads` samples the full committed ID for each session. Exclude
  private records and tags. An unversioned session has a `None` head.
  Within a session, a commit ID must always identify the same state.
- `snapshot` opens an independent frozen handle at a session ref. Resolve
  a short ID on the named session's own history. Raise `CommitNotFoundError`
  for a missing session or a commit outside that history, and
  `NotSupportedError` on an unversioned store. Report the full ID as
  `head`. Later commits must leave the snapshot unchanged. Document
  how deletion and garbage collection affect open snapshots. Keep KV
  reads lazy so a conversation listing can read just the keys it needs.

```python
with Store(provider=backend) as store:
    with store.open("chat", create=False) as ws:
        ref = ws.ref
    with store.resolve(ref) as frozen:
        print(frozen.files.read("notes.txt"))
```

The caller owns `backend`. Each workspace closes its own handle.
Adapters can use `store.provider` on custom and built-in stores. The
Agno adapter borrows snapshot handles directly and closes them after
reading. See [the in-memory example](../tests/dict_provider.py)
and [its contract tests](../tests/test_store_provider.py).

### Optional lifecycle operations

Implement these hooks on the same object. The three required methods
stay unchanged. Unsupported operations raise `NotSupportedError`.

```python
def scratch(ref: Ref, name: str) -> WorkspaceProvider: ...
def delete(session: str, *, expect_generation: str | None,
           expect_head: str | None, min_age: float) -> bool: ...
def clean(*, min_age: float) -> int: ...
def tags() -> Mapping[str, TagInfo]: ...
def tag(ref: Ref, name: str, *, info: dict | None) -> str: ...
def delete_tag(name: str) -> None: ...
```

Scratch requires delete. Atomically create a new live session at the
exact ref and return its handle with a nonempty string `generation`.
Every live open of that session reports the same token across commits.
Always issue a fresh token on recreation. Delete checks both supplied
guards in the removal transaction and returns whether it removed the
session. Failed scratch setup uses both guards. Keep any active snapshot
readable through collection until close.

Tag creation must verify the source and claim an unused immutable name
atomically. Return its commit ID. Keep the state reachable after session
deletion and implement `snapshot(Ref.at_tag(name, commit))` even with zero
sessions. Check the tag still names that commit at open. See
[the test provider](../tests/provider_backend.py).

### Inspecting and landing work

A workspace with `caps.inspect` implements `commit_at(id, session=...)`
even when `caps.merge` is false. Check `branch_head(session)` separately
for freshness. A historical commit can still belong to that session.
Use `caps.land` and pass `expect_head` to guard the destination write.

For bounded comparisons a store may implement
`changes(base, theirs, *, max_entries, max_bytes) -> StateChanges`.
Both arguments are exact refs. Use an index of sizes and fingerprints
to enforce both limits before fetching bodies. Raise `ChangesTooLarge`
on overflow. Report files, cache and bookkeeping separately. The host
checks parents and request metadata and decides whether to land.
See [the inspection tests](../tests/test_provider_inspection.py).

### Shared calls and inboxes

A store can supply `inbox_store(session, *, generation) -> InboxStore`
and, for shared calls, `call_store(session, *, generation) -> CallStore`.
Both return records with `shared = True`. Nontainer handles delivery,
leases, cancellation, and orphan notices. `Store.calls` binds both sets
of records to one live generation. `ws.inbox()` uses the workspace's
original generation even on its first access.

Check the generation atomically when binding. Keep records separate
from version history. A new session gets empty records, including a
scratch fork. Delete the records with that generation. Delayed writes
through old handles must fail or affect only detached records. See
[the two-handle tests](../tests/test_provider_coordination.py).

### Publication storage

Supply three hooks together for publishing. They use the existing
`snapshot(ref)` reader and the same tag names as `store.tags`.

```python
def publication_registry() -> bytes | None: ...
def stage_publication(files: Mapping[str, bytes], *, info: dict) -> ContextManager[str]: ...
def compare_publications(expected: bytes | None, updated: bytes,
                         *, versions: Mapping[str, Ref]) -> bool: ...
```

Nontainer holds the committed source snapshot open through the end of
the staging context. `files` is a lazy, read-only mapping of selected
absolute paths. Iterating keys, testing membership and checking its
length fetch no file bodies. Looking up a selected key reads its bytes
on demand. Unselected keys raise `KeyError`. Consume the mapping within
the staging context.

A provider can copy the bytes via `files.items()` or reuse immutable
objects at `Ref.parse(info["published_from"])` for the paths in
`files.keys()`. Use that exact commit even if the session advances.
Retain only the selected files and their parent directories. The new
tree must survive deletion of the source and collection of its history.

Store a self-contained tree with its commit info.
Yield its ID and protect the tree from collection until context exit.
A staged tree is private. A failed or interrupted attempt must eventually
release its hold. Plan for processes that die without running cleanup.

Treat the registry as opaque bytes, initially absent. Compare the
stored value to `expected`. Return false on mismatch without changing
anything. On success replace it and the complete set of published
tag-to-ref bindings in one transaction. Validate new roots, protect
unrelated tags, and release roots removed by unpublish. Retain any
state that an open snapshot still needs. A snapshot of a publication
must check that the exact reserved ref is still active as it acquires
the read handle.

Nontainer owns reservations, validation, version numbering and the
current pointer. A provider unable to guarantee atomic activation
and reader retention should omit the hooks. See
[the publication tests](../tests/test_provider_publications.py).

## `WorkspaceProvider` — the substrate

One provider instance is one session's world. Session resolution
("kvgit branch per session id") happens in the factory that builds the
provider, not in the provider. Providers are not thread-safe and do not
need to be: `Workspace` owns the single-writer invariant.

```
session · caps · fs · kv · dirty · head · frozen · frozen_at
commit / checkout / history / fork / discard / merge / apply
commit_at / land
commit_keys / files_at / working_files / working_diff / key_at
branch_head / expand_commit
tag / check_tag / tags / tag_info / delete_tag / at_tag / diff
mount · close
```

Every one of those is called without a guard, so a provider that omits
one is not a provider a workspace can drive; a provider without the
capability a member needs raises `NotSupportedError` there rather than
leaving the attribute off. Two optional hooks support hosts coordinating
independent workspace handles, and a third keeps temporary files out of
the store. Existing providers can keep their
ordinary `commit(info)` signature. A missing hook raises `NotSupportedError`
on the corresponding [workspace operation](api/versioning.md).

- `commit_if_head(expected, info=None) -> str` requires versioning and
  staging. The workspace supplies a full commit ID when it can expand
  the reference. Require the pending buffer's base to match it. Publish
  the complete buffer with an atomic guard against the same live branch
  head. A separate read followed by ordinary commit can race. Raise
  `HeadMoved` on mismatch and keep the pending buffer intact. With an
  empty buffer, check the live tip and return its ID without writing.
- `refresh()` reloads the current branch in place, preserving references
  to `fs` and `kv` and invalidating provider caches. This low-level hook
  may drop pending writes. Delegation already uses it for recovery.
  `Workspace.refresh()` checks that the handle is clean under the workspace
  lock before invoking it and invalidates the executor when the head moves.
- `keep_scratch(patterns=, tmp=)` keeps what `fs` writes at the patterns
  in memory, and shows `/tmp` without its being made when `tmp`. Put a
  `nontainer.scratch.ScratchState` between the filesystem and the store's
  keys and return it, as `KvgitProvider` does. Without the hook, `scratch=`
  is refused and `/tmp` is made as the workspace root is.

Three surfaces carry the state:

- **`fs`** — a filesystem satisfying termish's `FileSystem` protocol
  (16 methods). termish executes shell commands against it; monkeyfs
  routes sandboxed `open()` / `os.*` through it.
- **`kv`** — a `MutableMapping[str, Any]` for small values. nontainer
  builds the agent-facing `cache` on top (prefix-scoped, key rules,
  picklability checks). Values must round-trip pickle, or the
  provider's own encoding.
- **`dirty`** — staged-but-uncommitted writes exist. Always False
  without `caps.staging`.

**Two commit primitives.** `commit(info)` takes everything
uncommitted, always — it is the framework's durability verb, and the
code around a workspace can only rely on it if its scope never depends
on what the agent has staged. `commit_keys(info, keys=...)` takes
exactly the keys it is given and returns `None` when none of them had
anything pending. `keys` are provider keys as stored
(`__conversation__/index`) or absolute workspace paths, which the provider
resolves to its own keys; whatever bookkeeping a commit of those keys
needs to be readable rides along.

**Two read views.** `files_at(commit)` and `working_files()` give this
session's files by workspace path — at a commit, and live with
uncommitted writes included and uncommitted deletions excluded. Both
are read views rather than copies: values are read on demand, so
comparing two trees costs the blobs it actually reads. A view may also
offer `get_many(paths)` — the values of those paths it holds, in one
read — and the agent's git uses it where it has one, so a provider over
a networked store can answer a whole diff in a round trip per side.

**What changed, cheaply.** `diff(a, b)` is two commits' file-level
changes and `working_diff(commit)` is one commit's against the working
tree. The agent's git asks these rather than walking two views, so a
provider that can find a change without reading every file — kvgit
diffs its keysets structurally and reads only the candidates — makes
`status`, `commit` and `checkout` cost the change and not the tree.

**A provider holds no index.** The agent's git is metadata built over
`commit_keys` and those two views, and `ws.index` owns it. That one
keyed-commit primitive is the whole substrate requirement for the
fiction, which is why it is provider-shaped rather than kvgit-shaped.

`checkout` **appends**: the state is restored by writing it, so the
result is a new commit whose keyset equals the target's, and every
commit made since the target is still in `history()`. It converges on
the target — a write another handle lands while it is in flight is
superseded rather than carried into the result — and when the working
state already equals the target, nothing is committed and the current
head comes back. An optional `adjust` callable edits the target's state
through a mutable view before it lands, and its writes land in the same
commit; the workspace uses it to keep a restored conversation naming the
session that restored it.

`apply(base, theirs, info=)` is the three-way of a merge with the base
NAMED rather than found, which is why one primitive spells two verbs: a
revert names the commit as `base` and its parent as `theirs`, a
cherry-pick names them the other way about. `None` on either side names
the tree before anything. Either id may name a commit on another
session — a change is content, and reading it takes no place in anyone's
graph — and both are recorded as soft references, never as parents.

`at_tag` returns a **frozen** provider: reads see the tagged state,
`commit` / `checkout` / `fork` / `tag` / `delete_tag` raise
`NotSupportedError`, and writes may stage (so `dirty` can become True)
but have nowhere to land. Such a provider reports `frozen` True and
`frozen_at` the name it was opened at; every other handle answers False
and `None`, including one on a substrate with no tags to freeze at — a
provider with nothing to snapshot is not frozen, it is ordinary.

**Reading across sessions.** `branch_head(session)` is another
session's current commit, for the verbs that are about a branch that is
not this one — merging it, cherry-picking from it, attaching its tree,
resolving a bare session name as a ref. `key_at(commit, key)` is the
non-file half of `files_at`: it reads the framework's own planes, the
ws-git blob and the seed a session was given, out of a commit without
materializing a tree. `expand_commit(commit, session=)` turns the seven
characters every ws-git line prints back into a whole id, and hands
back anything it cannot expand unchanged — a prefix nothing matches
included — so the read that follows refuses it in its own words.

### Frozen file descriptions

A frozen provider's filesystem can optionally implement
`describe_many(paths) -> Mapping[str, FileDescription]`. This hook
requires no change to either provider protocol. Nontainer sends a batch
of distinct path strings through the workspace filesystem. Sparse views
filter both names and resolved targets before forwarding the batch.

Return a `nontainer.FileDescription(size, sha256)` for each visible file,
keyed by the path as supplied. Resolve each path as `read` does at the
frozen revision. Omit directories and missing paths. The size in bytes
and lowercase SHA-256 hex digest must describe the whole file as read.
A storage codec may change both the length and digest of its record.

If the index lacks reliable metadata for any requested file, raise
`NotSupportedError` for the batch. Omitting that file would report it
as missing. Leave the decision to fetch bodies to the caller. See the
[indexed test provider](../tests/test_file_descriptions.py).

The [kvgit provider](../nontainer/providers/kvgit.py) uses MonkeyFS
`stat_many` to batch the selected metadata rows. A missing row prompts
a key membership check, which needs no file bytes. When a merge creates
new content, Nontainer computes the size and digest together from the
merged bytes, including any conflict markers.

### What each capability gates

`Capabilities` is flags rather than promises: declare the difference
instead of pretending equivalence. `versioned` is the master switch —
with it False, `commit` / `checkout` / `history` / `fork` all raise
`NotSupportedError` and the rest are meaningless.

| flag | what it turns on |
|---|---|
| `versioned` | `commit`, `checkout`, `history`, `fork` |
| `staging` | writes accumulate until `commit()`; `discard()` drops them. False means writes are durable immediately and `discard()` raises |
| `cheap_fork` | fork is O(1) with shared storage. False but versioned still forks — just expensively, by copy |
| `inspect` | Exact `commit_at` by ID, optionally restricted to one session. Also implied by `merge`. |
| `merge` | `merge`, the `apply` primitive behind `ws.index.apply` and ws-git's `revert` / `cherry-pick`, and the `commit_at` lookup that names the commits an apply resolves between — three verbs, not one |
| `land` | `land`: the change between two commits of any session, applied as one framework commit that carries files and cache and leaves the session's bookkeeping alone. Refuses rather than merges where both sides changed a key, and guards on an expected head through the commit's own compare-and-swap |
| `tags` | `tag` / `tags` / `tag_info` / `delete_tag` / `at_tag`. Not `diff`, which is versioning's: a name is one way to reach a commit, not what makes two comparable |
| `index` | `commit_keys` and the read views, so the agent-facing git fiction is available |
| `sql_audit` | an operation-level audit log queryable with SQL |
| `fuse_mount` | `mount()` exposes the workspace at a real path for subprocesses and C extensions |

### The bundled providers

The default `Store` and `KvgitProvider.open` read both ordinary pickles
and values chunked with kvgit's `AppendBytesCodec`. They continue to write
ordinary pickles. Upgrade all readers, including workers and tools that
open historical snapshots, before enabling chunked writes in a custom
repository. Older readers cannot load chunked values. When you supply
your own repository or a different codec, you control its decoder.

```python
KvgitProvider.open(path=None, *, session, codecs=None)  # None → memory store
KvgitProvider(repo, worktree, *, session)                # bring your own kvgit Repo
KvgitProvider.on(repo, session)        # borrow a Repo someone else closes (a Store's)
    .repo              # the kvgit Repo the branch lives in
    .worktree          # the kvgit Worktree (host-side power tool)
KvgitProvider.delete(path, sessions)   # drop branches (path = the on-disk store dir)
KvgitProvider.delete_in(repo, sessions)   # the same, on a Repo already open

AgentFSProvider(db_path, *, session)                     # [agentfs] extra
    .db_path           # the SQLite artifact
AgentFSProvider.delete(path, sessions) # unlink dbs (path = the store base)
```

Each `delete(path, sessions)` is the store-level teardown primitive
`Store.delete` dispatches to — plural, idempotent, and validating
session ids first where a bad name could escape the store root
(agentfs). Kvgit's works on the store's `Repo` rather than through a
branch handle, so even the last session on a store deletes cleanly, and
one garbage-collection sweep follows the deletion. `path` is the
store directory — the same `store/kvgit` that `open` takes for kvgit;
the parent store base for agentfs (it resolves `<session>.db` under
it).

## `Executor` — where code runs

`WorkspaceProvider` says where state *lives*; `Executor` says how code
*runs* against it. The contract has two capability flags, two lifecycle
methods, two execution methods, two staging methods and one path
mapper; every other member is optional, and `Runtime` probes for it and
answers a default where it is missing. Choosing and configuring one of
the two that ship is the embedder's side, in the
[API reference](api/runtime.md#executors).

```python
supports_commands: bool
supports_ws_verbs: bool
app_driver: AppDriver | None   # optional
view_result_limit: int | None  # optional
view_deadline: bool            # optional
copies_tree: bool              # optional

def open(self, context: ExecutionContext) -> None
def close(self) -> None
def reap_idle(self, max_age: float) -> int   # optional
def warm(self) -> None                        # optional
def warm_view(self, view: ViewSpec) -> int    # optional
def interrupt(self, *, grace=None) -> bool     # optional
def drain(self, timeout: float) -> DrainResult   # optional
def exec_python(code, *, inputs=None, stdin=None, argv=None,
                echo=None, view=None, keep=None,
                whole_output=False) -> PythonResult
def exec_shell(script: str) -> TerminalResult
def diff(self) -> StagedDiff | None
def sync(self) -> None
def guest_to_host(self, guest_path: str) -> str | None
```

**A script's output isn't cut before a pipe.** The terminal's `python`
passes `whole_output=True`, since what it prints may go to a file or to
another command. Return all of it, or an `error` past what the executor
can hold. An executor without the parameter still works, but a script
whose result is `truncated` then fails.

**Executors never commit.** Both execution methods return a result
whose `commit` is `None`; the workspace holds the single-writer lock,
absorbs whatever the executor staged, and decides what becomes a
commit. That direction is why swapping the executor for a real machine
never touches the versioning semantics. Agent-code failure is a result
(`PythonResult.error`, a non-zero `exit_code`), never an exception.

**`supports_commands`** — whether `ExecutionContext.commands` reach the
shell. `LocalExecutor` runs termish and hands it the mapping, so an
injected builtin is a real command; `DudExecutor` runs actual bash in a
guest, which has no such hook, and declares `False`. Tool descriptions
are built against the flag. An executor predating the flag reads as
`True`.

**`supports_ws_verbs`** — whether the `ws-*` verbs reach that shell
some other way. They are the agent's own tools and must work wherever
the agent's code runs, so an executor with no command registry
declares this True and carries them across itself; `DudExecutor` does,
`LocalExecutor` declares `False` because its commands are already
reachable. The framework registers and advertises a verb where either
flag holds. Default `False`, so an executor that declares neither is
read as in-process — except that one written before these members were
named is recognized by the private `_guest_to_host` it would carry.

**`guest_to_host(path)`** — a guest-absolute path as the host spells
it, or `None` where nothing maps. A traceback frame, the shell's idea
of cwd and a verb's argv all arrive in the guest's spelling, and naming
a workspace file means mapping one back; `None` is the honest answer
for an in-process executor and for a guest path outside the workspace,
which a caller passes through unchanged rather than guessing at.

**`app_driver`** *(optional)* — the
[`AppDriver`](apps.md#the-driver-seam) `test_app` should verify an app
with, or nothing. The rung that will SERVE an app is the rung that can
verify it the way a visitor sees it, so an executor able to offer that
runtime says so by defining the name; `Runtime.app_driver` reads it and
answers `None` for everything else, which is every executor that ships
today. An embedder overrides the choice with `AppsConfig.driver`.

**`view_result_limit`** *(optional)* — the largest `bytes` value one
view execution can carry back, or nothing for no limit. An executor
whose transport bounds what an execution returns declares it, and sizes
that bound to a view's `result_bytes` up to it; `Runtime.view_result_limit`
reads it and answers `None` for an executor that does not define the
name. Apps lowers its response-size caps to it, so a body too large to
carry is refused with a message naming the limit rather than lost on
the way. `DudExecutor` declares 64 MiB; `LocalExecutor` carries
whatever it is handed and declares nothing.

**`view_deadline`** *(optional)* — whether a view call can be held to
`ViewSpec.deadline`. `Runtime.view_deadline` reads it and answers False
for an executor that does not define the name, and apps refuses
`AppsConfig.request_deadline` there. `LocalExecutor` answers True under
process or kernel isolation, where it kills the call's worker at the
deadline.

**`copies_tree`** *(optional)* — whether execution runs against a copy
of the workspace tree the executor made in a machine of its own, rather
than the workspace filesystem in place. The workspace then refuses a
filesystem-object mount (`Mount(fs=...)`): the copy would read all of
it, and nothing in the machine could reach the object afterwards.
`DudExecutor` declares `True`; an executor that does not define the
name reads as `False`.

**`open(context)`** binds to one session's state and prepares what
execution will need, without starting it. `LocalExecutor` builds the
default sandbox and its policy, so a bad configuration fails here;
`DudExecutor` checks its config and wires its host objects and cache.
Neither starts a process or a machine: `LocalExecutor`'s isolation
worker and `DudExecutor`'s guest start with the first execution (or
`warm()`), so a workspace opened to read files or serve a snapshot
holds nothing it would not use. An executor of your own may start
eagerly here instead, if it has no reason to wait. `Runtime.__init__`
calls it once, as the last step of its own construction, so no
construction failure after that point can orphan whatever it does
start. A workspace builds exactly one runtime for
itself, and a frozen open or a fork builds another for the workspace it
returns. It is not re-entrant. `close()` must be best-effort and
idempotent and **must not raise**: the workspace closes its provider
next regardless.

**`warm()`** *(optional)* — start now whatever the executor would
otherwise start at its first execution. `LocalExecutor` starts its
session worker lazily under process/kernel isolation, and
`DudExecutor` boots its guest lazily, so opening a workspace costs no
process and no machine; `warm()` starts either ahead of the first
execution. `Runtime.warm` calls it where it is defined and does
nothing where it is not. It must be idempotent and safe to call from
any thread.

**`warm_view(view)`** *(optional)* — start the workers a view keeps
between calls now, and return how many it started. `LocalExecutor`
fills that view's pool to `warm_view_workers`. `Runtime.warm(view)`
calls it and answers 0 for an executor that does not define it, so an
executor with no per-view workers leaves it out.

An executor handed a `PythonConfig.worker_setup` runs it on every
worker or machine it starts, before any execution reaches that one, or
refuses the config at `open` with `NotSupportedError`. Ignoring it
would leave a host believing its workers prepared when none is.

**`reap_idle(max_age)`** *(optional)* — release whatever the executor
keeps warm between calls and has left unused for at least `max_age`
seconds, and return how many it released. `LocalExecutor` closes the
idle workers of its view pool; nothing checked out is touched, and the
next call for that view starts a fresh one. The embedder schedules it
through `Runtime.reap_idle`, which answers 0 for an executor that does
not define the name — `DudExecutor` does not, since its one guest
serves every call and nothing sits idle beside it. An executor that
does define it must make it safe to call from any thread while view
calls are in flight, and after `close()`.

**`interrupt()`** *(optional)* — stop the executions running now, and
return whether there were any. `Runtime.interrupt` calls it from
another thread while the call it stops holds the workspace lock, so it
must not wait on that call. `LocalExecutor` cancels each running
sandbox at its next checkpoint; `DudExecutor` cancels the guest exec in
flight. Without it, `Runtime.interrupt` answers False. An executor that
can kill a call that doesn't stop takes `grace`, the seconds to give it
first. One that doesn't take it is interrupted without.

**`drain(timeout)`** *(optional)* — close, then wait up to `timeout`
seconds for confirmation that every process the executor started is
gone, as a `DrainResult`. `Runtime.drain` answers `"unsupported"` for
an executor that does not define it (`DudExecutor`); `LocalExecutor`
confirms under `PythonConfig.supervise_tree` and answers
`"unsupported"` without it.

**`exec_python(keep=)`** names the bindings `PythonResult.namespace`
must carry (`None`: every one), so an executor that carries the
namespace across a boundary can leave the rest unserialized. Callers
that select pass it and others don't, so an executor without the
parameter still serves the latter.

### Concurrency

**`exec_python(view=)` may be called concurrently, and the rest may
not.** `terminal`, `run_python` and every mutating workspace verb run
under the workspace's single-writer `RLock`, so an executor sees them
one at a time whatever the host does with threads. Serving an app from
a frozen snapshot takes no such lock — there is nothing to write, and
one request must not queue behind another — so view calls arrive in
parallel and **a view exec must be reentrant**. Each executor answers
that its own way: `LocalExecutor` draws a resident worker per call from
a pool, `DudExecutor` has one guest channel and serializes internally.
Authoring dispatch (a mutable workspace) is an ordinary mutating call
and takes the lock like one.

**`diff()` and `sync()` are called around execs, never during one.**
The workspace calls `diff` after every mutating exec, holding the lock,
before its commit flow; it marks the executor stale whenever it moves
provider state behind its back and calls `sync` once, lazily, before
the next execution rather than at the moment of the change. So an
executor is never asked to harvest a call that is still running, and
never asked to re-materialize a tree it is mid-exec against.

**`exec_python(view=)`** is where an executor is asked for a
restricted, budgeted execution — the apps extra's handler dispatch is
the only consumer. A `ViewSpec` declares the *intent*
(`readonly_fs`, `readonly_cache`, `timeout`, `tick_limit`,
`extra_classes`, `result_bytes`, `deadline`) and each executor realizes it its own way:
`LocalExecutor` builds a sandtrap sandbox with a memoized policy and
registers the extra classes; `DudExecutor` ships those classes' module
*source* so a guest with no nontainer installed can synthesize them,
and rejects a non-empty write-diff (rung 1) or mounts read-only (VM
rungs). No sandbox object crosses the seam, so nothing sandtrap-shaped
rides on the protocol. The read-only pair is not optional: dispatch
asks for it on every GET, on every request to a published app, and on
every request under `AppsConfig.readonly_handlers`, and checks nothing
afterwards, so an executor must refuse a write with a `PermissionError`
whose message says "read-only" (dispatch reads that to say why in
the request's log). `tick_limit` is LocalExecutor's alone — a remote
executor has no tick machinery, and wall-clock is its guard.
`result_bytes` is the largest bytes value the caller needs back (apps:
the response body, under its size caps); `DudExecutor` raises dud's
per-value and per-exec harvest caps to carry it, and `LocalExecutor`
has nothing to raise. `deadline` is a hard limit on the call, counted
from when the executor takes it: an executor that keeps it ends the call
there however it must and sets `PythonResult.deadline_exceeded`, and one
that can't raises `NotSupportedError` rather than run the call
unbounded. `LocalExecutor` keeps it under process or kernel isolation,
by killing the call's worker; `DudExecutor` refuses it.

What a view exec must **carry back** is narrow. Apps dispatch encodes
the handler's response inside the execution, using a class it passes in
`extra_classes`, and reads exactly one binding from the result's
`namespace`: `nt__wire`, a flat tuple of built-in primitives —

```
("nt-response/1", status: int, content_type: str, headers: dict[str, str], body: bytes)
("nt-noted-response/1", status: int, content_type: str, headers: dict[str, str], body: bytes, note: str)
("nt-refused/1", message: str)
("nt-not-acceptable/1", message: str)
```

An executor has to return that tuple as a `tuple`, each element of its
exact built-in type, with the body's bytes unchanged. The host checks
every element's type and answers 500 when one is off, so an executor
that turns the tuple into a list, or the bytes into base64 text,
serves nothing but errors. `DudExecutor`'s codec is JSON plus top-level
bytes, so its epilogue tags a tuple as a list with base64'd bytes
elements and rebuilds it host-side. An executor that cannot carry a
value it was asked for should leave the binding out rather than send
something in its place: dispatch reports a missing wire as its own
error.

**`diff()` and `sync()`** exist for executors whose writes do not land
in the provider directly. The workspace calls `diff` after every
mutating exec, before its commit flow, and `sync` whenever it moves
provider state behind the executor's back — checkout, discard, the
host-side write helpers, direct `ws.files.fs` writes. Both are free
no-ops for `LocalExecutor`: its writes land in the provider the moment
they happen, so there is nothing to harvest and no second copy to
refresh. `DudExecutor` harvests the guest's writes as a `StagedDiff`
(whole-file payloads, not patches, translated to fs-root-relative
paths, with the harvest rebased so each call yields only its own
changes) and re-materializes the tree wholesale on `sync`. `sync` is
called lazily, once, before the next execution, so N host writes cost
one sync rather than N; before the guest has booted it does nothing,
since the boot pushes the tree as it is then.

A remote executor that loses its guest **between a successful exec and
the harvest** raises `HarvestLost` from `diff()` rather than returning
an empty diff. The call is torn, not cleanly absent: cache write-backs
land inside the successful exec while fs writes cross only in the
follow-up harvest, so an empty diff would report success for a call
whose file effects silently vanished. The workspace surfaces an errored
result and unwinds the staged half.

### `ExecutionContext`

What `open` binds to. For `LocalExecutor` these are live references and
execution works directly against the provider-backed objects; a remote
executor treats the context as the two ends of its transport. Three
fields are held **by reference on purpose** and must not be copied at
open:

- `commands` — the workspace mutates it after construction
  (`register_command`, which is how `enable_apps` installs `ws-curl`).
- `shell_env` — the runtime publishes into it after construction
  (`$APP_ORIGIN`), so an executor that copied it would run every later
  call without those variables. Executors snapshot it *per call*
  instead, so a command mutating the mapping termish is handed does not
  leak into the next call. It belongs to the runtime, not the
  workspace: one workspace can carry several runtimes, each with its
  own variables.
- `workspace` — the live workspace, for framework callbacks that must
  act *as* it. `None` when the context is hand-built, and then those
  callbacks are simply unoffered.

`head` is a callable rather than a value: it returns the commit id the
workspace fs currently *equals*, and `None` whenever staging is dirty
or the provider has no commit identity. An executor with a reusable
substrate uses it as a content-addressed state tag — a parked machine
tagged with the same id can resume with no tree push — so a tag must
never name a state the tree does not exactly hold, which is why it is
read at tag time rather than frozen at open.

`frozen` says this workspace is a read-only snapshot. Honouring it is
an **optimization, never the guarantee**: `LocalExecutor` needs no code
for it, since the `fs` and `kv` bound here are already read-only views
that raise where the write happens, while an executor running against
its own substrate may write freely and report the harvest — the
workspace refuses to absorb it and tells the caller the call was
refused.

`root` is the workspace root, the one absolute-path contract shared
across executors: `LocalExecutor` points sandtrap's module imports
there, and a VM executor mounts its guest workspace at that exact path,
so an absolute path in agent code means the same file everywhere.

### Reaching the host from a guest

Two mechanisms carry host-side behaviour into a guest that runs real
bash and real Python, and an executor with its own substrate needs
both.

**The `ws-*` verb ferry.** A `ws-` name operates on the workspace
through nontainer, so it is implemented once on the host and relayed
from the guest. `nontainer.wsverb` is that relay: it emits one guest
shell function per registered verb, prepended per exec so a
registration made after the executor opened takes effect with no
session rebuild, and each function calls home over `dud-hostcall` to a
single host object named `ws_verb` (`wsverb.DUD_OBJECT`). A user host
object under that name is refused at executor open rather than
shadowing either way. The handler invokes the LIVE command from the
registry of the runtime whose executor ferried it, absorbs the guest's
writes first so every verb dispatches against fresh state, and answers
with a JSON triple (`stdout`, `stderr`, `exit_code`, plus base64
`files` for captures) that the guest function splits back onto the real
streams. What a verb supplies is a `FerrySpec` saying which of its
flags carry filesystem paths, which carry free text, and whether its
bare arguments are paths at all — the one thing the relay cannot guess,
since a ws-curl URL and a ws-git pathspec both start with `/` and mean
opposite things. Only commands tagged as framework verbs are fronted,
so a custom command under a framework name stays a local-rung creature.

**The host prelude.** `PythonConfig.host_objects` arrive in a guest as
plain data inside the execution's payload (typed host data and
`PythonConfig.classes` as pickled values with their classes' module
source), so the dud executor prepends
a prelude that synthesizes the `host` module around them: `from host
import db` resolves in a guest exactly as it does in-process, and the
module refuses attribute sets there for the same reason it does here.
The prelude shifts the submitted code's line numbers, and the executor
renumbers guest tracebacks back into the coordinates of the code the
caller sent.

Both are declared on the executor and reported by `Runtime` for the
callers that gate on them: `ws.runtime.supports_ws_verbs` is True for a
guest-bridging executor even though `supports_commands` is False there,
and `ws.runtime.guest_to_host(path)` maps a guest path back for a
caller that has no business knowing which rung it is on.

## `SessionRunner` — the agent loop

Running a nested agent turn is neither provider-shaped nor
executor-shaped: it needs a model, a tool loop and a budget, none of
which nontainer owns. So the protocol names the seam and the embedder
implements it.

```python
class MyRunner:
    def run(
        self, session: str, task: str, *, budget=None, forked_at: str | None = None
    ) -> Answer | str:
        ...
```

One method: run this session with this task and answer. `session`
names the workspace the turn runs against, `task` is the instruction,
`budget` caps the work and its interpretation is the runner's (turns,
tokens, seconds), and `forked_at` is the parent's commit the child was
forked from (below). A plain `str` means an `answered` answer with that
text; an `Answer` says more. Whatever a runner returns, the caller
fills in what only the host knows — the child's ref, its branch, the
paths it changed — so a runner that returns them is not required to
get them right. A runner that raises does not lose the job — it
resolves as `failed` with the exception's text as the answer. How the
helper calls it, what an answer names, what retention does and what
refuses are all in [sessions.md](sessions.md).

**Synchronous or async.** A synchronous `run` is called on a worker
thread of the helper's own, up to `max_workers` at once. An
`async def run` (typed `AsyncSessionRunner`) is scheduled on an event
loop instead: the one the helper was built in, or
`Sessions(..., loop=)`. Then:

- `max_workers` bounds the runs in flight;
- landing an answer, which does store work, runs on a thread, so the
  loop never waits on it;
- `cancel` stops the run, where a synchronous runner's answer can only
  be discarded, and the branch is free once the run has ended;
- on that loop's own thread, `ask(wait=True)` would block the loop it
  waits on, so it is refused, and so is `close()` while runs are in
  flight: `aask` and `aclose` await instead.

**A reply is not always the answer.** A delegate may delegate, and an
agent told to end its turn while its own delegates work (rather than
poll for them) replies "waiting on them" with its delegates still
running. Returned as the answer, that strands their results: the parent
gets the waiting message, and the delegate's delegates answer to a
session nobody runs again. A note from the delegate's caller that
arrived after its last tool call is stranded the same way.
`until_settled` is the loop that prevents both, written once:

```python
from nontainer.sessions import until_settled   # auntil_settled from a coroutine

settled = until_settled(
    run_turn,            # run_turn(prompt) -> reply; run_turn(None) is a woken turn
    child_sessions,      # the delegate's own helper, if it may delegate
    inbox,               # the delegate's inbox, if it has one
    prompt=task,
    max_wakes=10,
)
return settled.text      # the reply, naming any delegates still unread
```

After each reply it checks the delegate's own delegates (running, or
answered and not yet heard) and its inbox, which is where their answers
come back too: pass the helper's inbox, or leave `inbox` out. While
either holds something, the reply is the delegate waiting: it waits for
news (half a second at a time, since a note counts too) and runs a
woken turn, `run_turn(None)`, which the runner opens with
`turn.opening()` (`await turn.aopening()` from a coroutine): the
inbox's notes, answers among them, rendered. Once nothing is pending, the
last reply is the answer. `max_wakes` bounds the woken turns, a
parent's note included (the loop runs the [wake
policy](api/inbox.md#the-wake-policy) with no refill), and when they run out,
or when nothing that could still come would wake it, it answers with
what it has: `Settled.unread` names the
delegates not yet heard from, and `Settled.text` says so in the answer.
A helper that closes while its delegates still run ends the wait the
same way. `Settled` holds the last `reply`, the `wakes` taken, the
`unread` delegates and the number of `notes` left undelivered; `poll=`
sets how often the inbox is looked at (half a second by default). Nudges,
what counts as a reply and how a turn is run stay the runner's.

**The child's inbox is its own.** A parent asking a delegate that is
still working puts the ask into `store.inbox(session)`, by the child's
name, from whichever process it is in. So a runner opens the child's
workspace from the store and drives its turns with the child's own
`ws.inbox()`: the inbox it passes to `until_settled` and gives the
agent (`WorkspaceTools(child, inbox=child.inbox())` with agno). An
`Inbox()` of its own, for a session a store holds, never sees those
asks. Nothing is lost then, since an ask the run never reads starts the
next one, but the delegate answers its first task before it hears the
correction. The conformance corpus holds a harness to this: its notes
are put by the session's name ([sessions.md](sessions.md#asking-a-delegate-that-is-still-working)).

`forked_at` is the parent's commit the child was forked from (`None`
when the parent's provider keeps no commits). It is a parameter rather
than only a line of the answer's provenance because a runner needs it
*before* the child's first turn: the child arrives as a peer, and the
provenance header that says so ("asked by session X at commit Y") goes
at the top of the turn. It is optional in the signature too — the
helper reads `run`'s signature once per runner and passes the fork
point only where it is accepted (by name or through `**kwargs`), so a
runner written without the parameter keeps working. `sessions.base(name)`
returns the same commit for a caller holding only the job name.

## A harness — the loop that drives a session

A harness is what runs the model against a session: the agno adapter
ships here, and [agex](https://github.com/ashenfad/agex) is a harness of
its own built on nontainer. nontainer holds the conversation in the branch,
delivers mid-turn notes and keeps the commits; a harness owns the loop.
Two things are shared so that every harness can be read and checked
the same way.

**What a turn streams** is `nontainer.turns.TurnEvent`:

| event | when |
|---|---|
| `RunStarted(run_id)` | first, always; the run id is what a cancel names |
| `TextDelta(text)`, `ThinkingDelta(text)` | streamed model output |
| `ToolStarted(call_id, name, args)` | before a tool runs |
| `Delivered(notes)` | notes delivered as a tool result landed, before that result's `ToolEnded`; a delegate's note carries its `Answer` |
| `ToolEnded(call_id, name, result, is_error)` | after a tool returns |
| `Usage(input_tokens, cached_tokens)` | once per model call, where the harness reports it |
| `Compacted(through, runs, first, summary, tokens_before, tokens_after)` | a new compaction fold, with its summary |
| `RunEnded(status, message)` | last, always |

**A turn** (`ws.turn`, `nontainer.turns.Turn`) is the span in which
one run drives the session. A harness opens one around each run and
ends it with how the run ended; the end stores the run's body when the
harness hands it over, settles the inbox, and lands one commit stamped
with the run and its status. With the context manager, an exception
fails the turn and a `CancelledError` cancels it, so those endings hold
by construction. A hook-based harness, whose run starts and ends in
different callbacks, uses `ws.turns.begin` and `turn.end`. As each tool
result lands the harness calls `turn.deliver()`, which hands back the
notes queued mid-turn, and sends them in a user message after the
round's tool results (where a model reads them as someone speaking,
not as a tool's output); the end settles them. It calls
`turn.sending()` as each model request goes out: until then a note
from the person it delivered still counts as waiting, so it detaches
the round's later calls. Delegate answers arrive among them: the helper is built with the
turn's inbox and puts them there.

A run ends `completed`, `cancelled` (stopped from outside), `interrupted`
(an error the harness may resume from, such as a provider failure: the
run is kept as it stood and resuming continues it in place) or `failed`
(any other error). A cancelled or failed run is kept with a closing
note, so the model remembers the work it did before the cut.

**The harness corpus** (`nontainer.conformance`) is the contract as
scenarios, grouped in tiers: 0–1 how a turn ends and what each ending
leaves, 2 the conversation in the branch, 3 notes delivered as tool
results land, 4 compaction, 5 delegation, 6 calls in the background. Each runs a harness on a memory
store with a scripted model, and checks how each turn ended, the kinds
of event it streamed (every stream opening with `RunStarted` and
closing with `RunEnded`), the files, the stored runs, the commits, the
inbox, the compaction folds, and how each delegate came back
(`Expect.delegates`, a `DelegateExp` per delegate: its status, what its
answer mentions, its wakes and the delegates it never heard from), and
what became of each gated call (`Expect.calls`). Exact text, token counts and timing are not checked, and neither
is how a harness decides to fold: only the record and its rules. The scripted model is the clock: an
outside event (a cancel, a queued note) fires when the model is asked
for the reply after it, so every harness sees the same timing. An event
can also be an act of its own, fired between turns. Every
script ends on a reply, and a harness must ask for each one, no more
and no fewer: asking past the end fails `script`, and a turn or a
delegate that ends with replies left fails `turn<N>.script` or
`delegate.<name>.script`.

```python
from nontainer.conformance import applies, check, run
from nontainer.conformance.harness import SCENARIOS

for scenario in SCENARIOS:
    if applies(scenario, my_harness):
        assert check(scenario, run(scenario, my_harness)) == {}
```

A harness implements `Harness.open(ws, clock)`, returning a session
that runs a turn, resumes, cancels, reads its stored runs and the run
statuses a commit records. Its scripted model asks `clock.next(sent)`
for each reply, passing each message the request carried as
`(role, text)`, the role `"system"`, `"user"`, `"assistant"` or
`"tool"` (how a scenario sees whether a fold is in force, and that a
note went out in a message of its own rather than inside a tool
result: `TurnExp.notes_apart`), and reports a step's `input_tokens` as
the request's usage. It declares the capabilities it
has (`resume`, `keeps-aborted-runs`, `compaction`, for which `open`
also takes `budget=`, `delegation` and `detach`); a scenario that needs one it
lacks does not apply. A harness also lists its `known_gaps`, the checks
it fails today, and a test expects exactly those to fail.

**Delegation (tier 5).** A harness with `delegation` takes
`sessions=` in `open` (the helper its `sessions` tool asks through, and
whose answers it delivers on tool results), runs a woken turn with
`session.wake()` (opening with `Turn.opening()`), and returns the
delegates' runner from `delegation(store, scenario)`, which is
`nontainer.adapters.corpus_delegates.CorpusDelegates(self, store,
scenario)` for most. Each delegate then runs as a session of the same
harness, on its own branch, with its own script (`Scenario.delegates`),
through `until_settled`. A delegate is held until a `delegate_answers`
event releases it and waits for its answer, so where the answer lands
is fixed by the script.

Stops and edits reach delegates through the call table. A turn that
ends cancelled stops the calls and delegates it started, on the table
attached to its workspace: a harness that builds a `Toolset` with its
helper has that done for it, and one that asks through the helper
directly calls `helper.calls.attach(ws)`. A `checkout` act plays a
host's edit. The runner unsays the turns it cuts,
`CallTable.unsay(runs)` by the run ids their `RunStarted` events
named, so a harness's rows must carry the run id it streams. A delegate
the first stopped comes back `killed`, and one the second took back
`unsaid` (`DelegateExp.status`).

**Calls in the background (tier 6).** A harness with `detach` runs
`terminal` calls on forks, recorded on the call table attached to the
workspace, and detaches one once a note from the person has waited
while it runs: a `Toolset(calls="fork")` does both. It also runs woken turns (`session.wake()`), as for delegation.
The runner gives every session a `gate <name>` terminal command that
blocks until a `call_ends` event opens it (or the scenario ends), so a
scenario's call runs until its script says; a `queue_note` just before
the call is the person speaking while it runs. `call_ends` waits until
the call has ended on the call table, which puts the note telling of a
detached call's end in the inbox first; `stop_call` kills it there, as
`ws-ps kill` does, and the gate exits 130 once the call's runtime is
interrupted. `Expect.calls` names each gated call's row state, whether
it came back as a stand-in, and whether its end was told; a told note
must open as every harness writes it (`conformance.runner.END_NOTE`),
which is what a host parses to show how a call ended, and a held
call's note must say where its change is kept (`HELD_LINE`).

The agno adapter's harness is
`nontainer.adapters.agno_conformance.AgnoHarness`. It opens a turn
around each run and ends it with `nontainer.adapters.agno.finish_turn`,
and passes every scenario with no known gaps. agno releases before 2.8
raise a run error out of the run and store a cancelled run without its
messages, so the scenarios that need a kept or resumable run do not
apply there; before 2.5 the compaction scenarios do not apply either.

Scenarios are written in Python with builders (`turn`, `writes`,
`says`, `thinks`, `calls`, `summarizes`, `cancel`, `queue_note`,
`fails`, `resume`, `wake`, `checkout`, `fork`, `asks`,
`delegate_answers`, `delegate`, `gated`, `call_ends`, `stop_call`). For harnesses in other languages, each is also committed as
JSON under `nontainer/conformance/harness/json/`, with JSON Schemas for
the format and for `TurnEvent` under `nontainer/conformance/schema/`.
`python -m nontainer.conformance.export` regenerates them, and
`tests/test_corpus_drift.py` fails when they drift. The cases for
`ws-sessions directory` and `send` are in
`nontainer/conformance/sessions/peers.json`, which
`python -m nontainer.adapters.corpus_peers` regenerates.

## Conformance

This is the page where naming tests is the point. An implementation is
expected to pass:

| suite | what it holds |
|---|---|
| `tests/test_kvgit_provider.py`, `tests/test_agentfs_provider.py` | each bundled provider against the protocol, capability flags included |
| `tests/test_protocol.py` | the shapes the seams speak |
| `tests/test_wsgit_conformance.py` | the same ws-git scripts read identically on the local and dud rungs |
| `tests/test_wscurl_conformance.py` | the same for `ws-curl` |
| `tests/test_wspytest_conformance.py`, `tests/test_wsvitest_conformance.py` | the same for the two test verbs |
| `tests/test_conformance_agno.py` | the agno adapter against the harness corpus, known gaps expected to fail |
| `tests/test_corpus.py` | the corpus format and runner, against a reference harness that passes every scenario |
| `tests/test_inbox_stores.py` | an [`InboxStore`](api/inbox.md#a-shared-inbox): the inbox's rules on every store, yours added to `STORES` |

The cross-rung suites are the discriminating ones for a new executor:
a same-script write-then-verb flow passes trivially where the command
and the files share one substrate and passes on a guest rung only if
the verb ferry absorbs writes first. They restrict themselves to shell
features both shells offer, so what they compare is the verbs'
contract rather than a shell's dialect.
