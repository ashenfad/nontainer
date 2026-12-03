# API Reference

Every class, method and flag an embedder calls, across `nontainer`,
`nontainer.providers`, `nontainer.adapters.*` and `nontainer.apps`.
Delegation has a page of its own ([sessions.md](sessions.md)), the
seams an implementer writes against are in
[extending.md](extending.md), and why any of this is shaped the way it
is belongs to the [design notes](design.md).

## Where things live

Most of what an embedder wants is importable straight from
`nontainer`. These are the ones that are not, each named by the path
to import it from:

| import path | what it is |
|---|---|
| `nontainer.wsgit.register_wsgit(ws) -> bool` | installs the `ws-git` terminal verb on a workspace; the bool says whether the agent can type it |
| `nontainer.wspytest.register_wspytest(ws)` | installs `ws-pytest` (also wired in by `enable_apps`) |
| `nontainer.wsvitest.register_wsvitest(ws)` | installs `ws-vitest`, the browser-side twin |
| `nontainer.executor.LocalExecutor` | the default executor, in-process ([Executors](#executors)) |
| `nontainer.executor_dud.DudExecutor` | the executor over a dud backend — a host process or a real microVM ([Executors](#executors)) |
| `nontainer.ui.materialize_ui(ws, ui)` | turns an agent's `ui = {...}` values into workspace artifacts |
| `nontainer.executor.flatten_grants(cfg)` | what a `PythonConfig`'s modules flatten to |
| `nontainer.values` | typed values: a strict check, and an encoding decoded only into the declared type ([below](#nontainervalues--typed-values-across-a-boundary)) |
| `nontainer.remote` | typed calls through a `HostObject` stub: the host half, the sandbox half, and the contract read off a host object's annotations ([`PythonConfig`](#pythonconfig)) |
| `nontainer.apps.contract.filter_headers(raw)` | the allowlisted request headers a handler may see |
| `nontainer.adapters.render.apps_notes(config)` | the apps section of a terminal tool description |
| `nontainer.turns` | `Turn`, `RunStatus`, the `TurnEvent` classes ([below](#nontainerturns--the-turn-and-what-it-streams)) |
| `nontainer.conversation` | the stored conversation's index ([below](#nontainerconversation--the-stored-conversation)) |
| `nontainer.traces` | a stored conversation rendered as files: the neutral run shape, `TraceSource`, `Trace` ([below](#nontainertraces--a-conversation-rendered-as-files)) |
| `nontainer.sessions` | `Sessions`, `until_settled`, `auntil_settled`, `Settled`, `answer_notes` ([Delegation](#delegation-nontainersessions)) |
| `nontainer.inbox` | `Inbox`, `Note`, `render`, `split`; `InboxStore` and its two stores, `MemoryInboxStore` and `KvInboxStore` ([shared inbox](#a-shared-inbox)) |
| `nontainer.wake` | `Wake`, the wake policy for what a session does once a turn ends, and its decisions `Idle`, `Message`, `Woken`, `Spent` ([the wake policy](#the-wake-policy)) |
| `nontainer.ledger` | `LedgerStore`, where `Sessions` keeps its jobs, and its two stores, `MemoryLedgerStore` and `KvLedgerStore`; `JobRow`, `BEAT_EVERY`, `ORPHAN_AFTER` ([the job ledger](sessions.md#the-job-table-a-ledger)) |
| `nontainer.compaction` | the `Fold` record, `record`, `folds`, `in_force`, and the helpers a loop may fold with |
| `nontainer.conformance` | the harness corpus: `run`, `check`, `applies`, `Harness`; scenarios in `.corpus` and `.harness` ([extending.md](extending.md#a-harness--the-loop-that-drives-a-session)) |
| `nontainer.adapters.agno_db` | `KvgitSessionDb`, `KvgitStoreDb`, `fork_session` — agno session storage over a store |
| `nontainer.adapters.agno_traces` | `AgnoTraces`, the trace source for runs agno stored; needs no agno install |
| `nontainer.store_upgrade` | `upgrade(path, *, remove_old=False) -> DiskUpgrade`, the one-time move of a disk store written by 0.16 or earlier ([below](#nontainerstore--where-sessions-live)) |

## `nontainer.Store` — where sessions live

A `Workspace` is one session's world. A `Store` is the place those
sessions live in, and it owns the verbs about the *set* of them.

```python
Store(
    path: str | Path | None = None,       # default ~/.nontainer
    *,
    backend: "kvgit" | "agentfs" = "kvgit",
    kv: KVStore | str | None = None,      # kvgit: where its data lives (below)
    provider_factory: Callable[[str], WorkspaceProvider] | None = None,
    memory: bool = False,                 # everything in this process (below)
    traces: Mapping[str, TraceSource] | None = None,   # by harness name (below)
)
nontainer.store(...)                      # the same, as sugar

store.open(session, *, python=, mounts=, commands=, cache=, autocommit=,
           max_observation=, executor_factory=, root=, ignore=, profile=) -> Workspace
store.sessions() -> list[str]             # session ids on the store
store.exists(session) -> bool
store.fork(src, dst, *, at=None, inherit="full", paths=None, **open_kwargs) -> Workspace
store.delete(sessions, *, min_age=3600) -> None
store.inbox(session, **settings) -> Inbox  # the session's shared inbox
store.ledger(session) -> KvLedgerStore     # its shared delegate ledger
store.resolve(ref, *, root=None, **settings) -> Workspace   # frozen, at
                                          # session@commit; close it
store.scratch(ref, name, **open_kwargs) -> Workspace   # a new session,
                                          # writable, its head that commit
store.changes(base, theirs, *, root=None, max_entries=None,
              max_bytes=None) -> StateChanges   # what a land would move
store.clean(*, min_age=3600) -> int       # sweep unreachable commits
store.migrate_layout(sessions=None, *, dry_run=False)
    -> dict[str, LayoutMigration]         # pre-monkeyfs-0.1.10 heads
store.tags -> StoreTags                   # store-scoped tags (below)
store.repo -> kvgit.Repo                  # kvgit: the repository (power tool)
store.path -> Path | None                 # None for a memory store
store.memory -> bool
store.traces -> Mapping[str, TraceSource] # read-only
store.close() -> None                     # also a context manager
```

Store layout is the backend's: kvgit keeps one shared store with a
branch per session, `agentfs` keeps `<path>/<session>.db`.

**Where a kvgit store keeps its data.** On disk under `<path>/kvgit`
(SQLite, through kvgit's `Disk`) unless told otherwise:

```python
Store(path)                                       # on disk, as ever
Store(path, kv="postgresql://app@db.internal/nt") # PostgreSQL ([postgres] extra)
Store(path, kv=Postgres(dsn, table="sessions"))   # any kvgit KVStore
# or, with no kv=, from the environment:
#   NONTAINER_KV=postgresql://app@db.internal/nt
#   NONTAINER_KV_TABLE=sessions                   # default "kvgit"
```

**A memory store.** `Store(memory=True)` keeps the sessions, their
history and the publication registry in this process and writes
nothing to disk. The data lasts as long as the `Store` object does
(`close()` releases the repository handle, not the data), and two
memory stores share nothing. It is for scratch worlds and tests.
`path`, `kv` and `provider_factory` each say where state lives and are
refused alongside it, `NONTAINER_KV` is not consulted, and only the
kvgit backend has a memory form. `store.path` is `None` for one, and
`store.memory` is `True`.

**Upgrading from 0.16.** nontainer 0.16 and earlier kept `<path>/kvgit`
in the layout kvgit 0.4 wrote, which kvgit 0.5 does not read. Opening
such a store raises `LegacyDiskStoreError`, naming the directory and
the command that moves it:

```
python -m nontainer.store_upgrade <path> [--remove-old]
```

Run it once per store, with nothing else using the store: a write made
during the copy would be lost from it. The copy is kvgit's
`Disk.import_diskcache`, which copies every key with its bytes,
unpickles nothing, and puts the new database in place whole, so a copy
that fails leaves the store as it was. The old files stay beside the
new database, unread, until `--remove-old` removes them. Running it
again changes nothing. `nontainer.store_upgrade.upgrade(path, *,
remove_old=False)` is the same from Python; `path` is the store
directory or its `kvgit` directory, and it returns a `DiskUpgrade`
(`directory`, `imported`, `old_files`, `old_bytes`, `removed_old`).
PostgreSQL stores need nothing. The module goes in a later release.

`kv=` wins over `NONTAINER_KV`, which wins over the disk default. A
PostgreSQL store is shared by every process pointed at it, and any
number of them may commit and sweep at once. The store opens its
backend once, on first use, and every session and verb shares that one
repository — one connection pool, not one per call; `store.repo` is
that repository. The publication registry is kept in that backend
too, so every process and host pointed at it reads and writes one
registry.
`provider_factory` replaces all of that for `open` (bring your own
substrate); the store-level verbs then refuse, because the layout is
the factory's and guessing it would be worse than saying so.

`sessions()` lists session ids only: kvgit's `refs/tags/` tag refs,
the `@` store namespace (where the publication branches and the store's
own read anchor live), and the legacy `__void__` branch are reserved
names, not sessions.

**`store.delete(sessions, *, min_age=3600)`** drops a session's entire
stored state — sessions only: every name must be a session id, checked
before any of them reaches the backend, so the `@store/` branches (a
publication's, the read anchor) cannot be named for teardown; a
publication goes with `unpublish`. It dispatches by backend to the
layout `open` built —
`kvgit` deletes the named branches from `<path>/kvgit`, and with each
branch the session-scoped tags it owns, its shared inbox and its
delegate ledger, leaving
store-scoped tags alone, since that scope exists so a publication
outlives its session;
`agentfs` unlinks the `<path>/<session>.db` files. Plural because a
caller often owns more than one branch/db per logical session (an app publishing snapshot
branches, a batch cleanup); `sessions` may be a single id or any
iterable. Idempotent — a name that doesn't exist and a store that was
never created are both no-ops. Store-level, not live-session: close
any open `Workspace` on these sessions first (a kvgit store handle
pins its branch). It cleans only the workspace store, never
bookkeeping a caller keeps *beside* it. `min_age` is the orphan
sweep's grace period in seconds (kvgit only), so a concurrent writer
mid-commit is never swept out from under.

**`store.migrate_layout(sessions=None, *, dry_run=False)`** moves
session heads written before monkeyfs 0.1.10 onto the current layout.
That layout kept every file's metadata in one `__vfs_metadata__` table
and nontainer's cwd under `__cwd__`; neither is read as live state, so
a writable `open` (and a merge) of a head carrying either raises
`LegacyLayoutError`, naming the session, the keys and the command that
fixes it. Migrating a head is one commit on its branch: each table
entry becomes that file's own metadata row (a row already there wins;
an entry describing no file is dropped), `__cwd__` moves into the
filesystem's cwd slot when that is empty or holds the filesystem root,
and both keys are deleted. A head already in the current layout is left
alone and gets no commit, so a second run changes nothing. `sessions`
is one id, several, or `None` for every session; naming one the store
does not hold is a `ValueError` rather than a new branch. `dry_run`
reports and writes nothing. The same thing from a shell:

```
python -m nontainer.migrate [--store DIR] [--backend kvgit|agentfs]
                            [--session NAME ...] [--dry-run]
```

It prints one line per session that needed it and a count. Each report
is a `LayoutMigration(session, found, rows, kept, dropped, cwd, commit,
dry_run)`: `found` is the legacy keys the head carried (empty, and
`clean` true, for a head that needed nothing), `rows` / `kept` /
`dropped` count table entries written, shadowed by an existing row, and
describing no file, `cwd` is the working directory moved, and `commit`
is the migration commit (`None` on a dry run, a clean head, or a
backend without commits). `nontainer.migrate.migrate_provider(provider,
*, dry_run=False)` does one provider, for a store built on a
`provider_factory`, which `migrate_layout` refuses like the other
store-level verbs.

**Frozen state is never rewritten**: publication branches, tags and
old commits stay as they are, and keep reading right, because monkeyfs
still reads the table for a path with no row. Whatever brings an old
commit's state into a live head converts it on the way in instead — a
restore (`ws.checkout(commit)`), a revert or cherry-pick, a fork from
the commit (the child's first commit after the fork point is its
migration). A merge whose source commit predates the migration — a
source agent that has not committed since — merges the source's
migrated head when no file changed between the two, and is refused
otherwise.

**`store.resolve(ref)`** opens a frozen `Workspace` at the exact
commit a ref names — files, cache and cwd, with no tag needed. A `Ref` is `session@commit`, optionally
`session@commit:/path` (the path is carried, not yet interpreted);
`Ref.parse(str)` and `str(ref)` are the two directions. Resolving into
a session the store has never held raises rather than creating the
branch. **A commit may be spelled short**, wherever a ref is taken
(`store.resolve`, `ws.checkout`, `ws.take`, `ws.fork(at=)`,
`ws.files.attach`, `store.tags.add`, the ws-git verbs):
a unique prefix of seven hex characters or more — the length every
ws-git line prints — expands against that session's whole history, the
framework's commits included. An ambiguous prefix raises `ValueError`
naming the commits it could mean; one nothing matches raises
`CommitNotFoundError`, exactly as a whole id nothing matches does.

**A ref names a session AND a commit.** The commit must be on that
session's own line of history — the commits its head moved through,
the line a short id expands against — in every verb above. A whole id
another session made raises `CommitNotFoundError` rather than reading
as this session's state, and a commit a merge brought in is read under
the session that made it.

A host that hands work to another process commits under `ws.lock`,
takes `ws.ref`, and resolves it there while the live session moves on:
later commits, staged writes, and the live workspace closing reach
none of what the frozen one reads.

```python
with ws.lock:
    ws.commit({"tool": "task"})   # lands staged work: a ref is exact when clean
    ref = ws.ref
with store.resolve(ref) as snap:  # in the worker
    data = snap.files.read("/workspace/input.txt")
```

**`store.scratch(ref, name, **open_kwargs)`** is the writable
counterpart: it creates session `name` with its head at exactly the
commit `ref` names and opens it. Opening and closing it writes nothing,
and the first commit made in it has that commit as its only parent, so
the work lands back with `ws.land(ref, scratch.ref)` and the source is
untouched until then. The ref is validated as `resolve` validates it,
and a refused one creates nothing. `name` must be a session id the
store does not hold: it is created by one compare-and-swap, so of two
callers asking for one name one gets it and the other gets
`WorkspaceError`, and the first's session is left as it is. It is an
ordinary session from then on, closed and deleted like any other. It
opens at the root the source session used (pass `root=` for one not at
the default): at a root the commit holds no tree under, a writable open
would commit a baseline and move the head, so that is refused with
`ValueError`. A refused or failed open removes the session again, but
only while its head is still the commit, so a session another caller
committed to meanwhile is left alone.

It holds the commit's state as it is: files, cache and cwd, and the
bookkeeping too (the stored conversation, still the source's, the
agent's ws-git state, a narrowed view), which `ws.land` leaves where it
is. That suits an operation a host runs against the source's state. A
delegate agent with a conversation and a ws-git of its own is
`store.fork`, which commits that bookkeeping on the new session first,
so its head is never the fork point itself.

```python
with store.scratch(ref, "_op.1", autocommit=False) as op:   # in the worker
    op.files.write("/workspace/out.txt", compute(op))
    op.commit({"tool": "op"})
    result = op.ref
ws.land(ref, result, expect_head=ref.commit)               # back on the host
store.delete("_op.1")
```

**How long a ref reads.** Heads only move forward — `ws.checkout`
appends a restoring commit and nothing rewinds — so a commit on a
session's line resolves for as long as the session exists. Deleting the
session ends that: `store.resolve` raises `WorkspaceError` (no such
session), and once no branch or tag reaches the commit, the sweep that
`store.delete` and `store.clean` run collects it after `min_age` (an
hour by default). A frozen workspace still open on a swept commit then
reads its files as missing (`FileNotFoundError`), so close frozen
workspaces before deleting their session. A store tag keeps a commit
past its session.

**A commit made with live mounts holds the committed tree and the cwd.**
The mounted contents were never in it. A frozen open given the same
mounts (`store.resolve(ref, mounts=...)`) reads them and starts where
the session stood, even inside a mount. Without them it reads no mount,
and a cwd inside one starts it at the workspace root instead. A commit
made with mounts before 0.11.12 holds no cwd and starts there too.

**`ws.expand_ref(ref) -> Ref`** spells that commit half whole up
front: a short id, a whole one, or that session's own ws-git tag, and
what comes back names one exact state — ready for `store.resolve`, a
diff, a merge, with any `:/path` carried through. A word with no `@` in
it is a **store tag**, which names one commit and no session: the ref
that comes back carries the tag where a session would go (`ref.tag`,
spelled `@store/tag/<name>@<commit>`) and reads frozen at that commit,
so it answers with the session that reached it deleted. A bare session
name is not a ref in either spelling — it names a moving head rather
than one state. It is a workspace
verb rather than a store one because answering needs the session's
substrate: a tag is a name in the named session's own blob, and a
short id expands against that session's history. The session half is
checked first, so a ref into a session the store never held says so
(`ValueError`) instead of reporting on a commit nothing could hold;
a word that is neither tag nor commit raises `CommitNotFoundError`.

**`store.tags`** — the store-scoped half of tags, the names that
deliberately outlive the session that made them:

```python
store.tags.add(ws_or_ref, name, *, info=None) -> str   # commit id
store.tags.list() -> dict[str, str]                    # name -> commit id
store.tags.info(name) -> TagInfo | None
store.tags.list_info() -> dict[str, TagInfo]           # every tag, one open
store.tags.delete(name) -> None
store.tags.at(name, **settings) -> Workspace           # frozen snapshot;
                                                      # close it
```

A store tag is a **ref**, spelled where `session@commit[:/path]` is
spelled, so a new name may hold neither `@` nor `:` — the two
delimiters that grammar owns — and `add` refuses one that does, since
such a name could be stored and never addressed. Slashes are fine,
which is what makes a publication's `<name>/<version>` one of these,
and a publication name and version are session-id shaped, so `publish`
can mint nothing that breaks the rule. It is asked of a name being
created: a tag already on a store stays listable and openable by name
whatever it is called. Session-scoped tags (`ws.tags`) are reached by
name alone and take no such rule.

`add` takes the workspace whose current state to name (staged changes
are committed first, so the name means what the caller saw) or a ref
naming an exact commit. Any ref the store hands out is one `add` takes
back: a session's, and a published version's own `version.ref`, which
names the publication's reserved branch rather than a session — a
second, durable name for a released version, on the terms the registry
sets, so a version unpublished since is refused there as it is for
`store.resolve`. A workspace tags through its own provider, so
it must be one this store opened — `Store.open`, or a fork/snapshot of
one; a workspace from elsewhere is refused rather than silently tagging
*its* store. Session-scoped tags stay on the workspace (`ws.tags`). Because a store-scoped tag belongs
to no session, `store.tags.at(name).session` names whichever branch the
read was anchored on — the tag is the identity there, not the session,
and the snapshot's `ref` quotes the tag (`ref.tag == name`), which
`store.resolve` reads back for as long as the tag exists. A version
published from the snapshot records that ref as its `published_from`.
Earlier releases quoted `<borrowed branch>@<commit>` in both places, and
`store.resolve` still reads a saved ref of that shape while a store tag
names its commit; the workspace verbs take the tag's ref.
kvgit has no handle without a branch, so the read borrows one where it
can and mints one where it cannot: a session if the store has any,
otherwise a publication's own `@store/pub/...` branch, otherwise the
store's own `@store/anchor`, created on that first read and holding a
single empty commit. **A store-scoped tag therefore opens for as long
as it exists**, with every session deleted and nothing published. It is
also a **ref** the reading verbs take by name — `ws.expand_ref`,
`ws.files.attach`, `ws.take(tag, paths=[...])`, `store.resolve` and
the ws-git verbs that read one — so the state a tag names is mountable
and takeable from long after its session is gone, which is why an
embedder tags a commit it may want to start from later. The
anchor is not a session, `sessions()` never lists it, `delete` refuses
a name that is not a session id and so cannot reach it, and `clean()`
keeps it: a branch head is a GC root, and the commit it holds owns
nothing to sweep.

**Frozen opens take execution settings.** `store.tags.at(name,
**settings)`, `store.resolve(ref, *, root=None, **settings)` and
`Publication.open(version=None, **settings)` accept `Store.open`'s
construction keywords — `python`, `mounts`, `commands`, `cache`,
`max_observation`, `executor_factory`, `root`, `ignore` (a publication
takes no `root`) — applied to the frozen workspace they return, but not
`profile`: pass its fields. `autocommit` is not among them: a frozen
provider commits nothing, so the flag has nothing to switch. Nor are
`provider` and `executor`, for the reason `Store.open` refuses them —
the store builds the provider, and an executor instance is bound to
one session, so a caller hands over the `executor_factory` instead. An
unrecognized keyword raises `TypeError` naming the set.

The rule is that a commit holds the tree and nothing else: a live
sqlite handle is not a file, which is why `host_objects` are injected
rather than committed. So the store, which opens a tree rather than a
session, has no settings to inherit, and the embedder supplies them at
the call — `pub.open(python=PythonConfig(host_objects={"db": db}))` is
how a published handler reaches a live database. `Publication.open`
takes no `root`: a version records the workspace root its files were
published under, and reading them at another one finds an empty tree.
A session's own `ws.tags.at(name)` is the other shape — it inherits
the settings of the session it came from.

**A publication with no handlers opens static**, and that is the
default tier. A published tree with no `.py` file directly under
`app/api/` (an `_`-prefixed module there is a helper no URL routes to,
not a handler) has nothing to execute, so `Publication.open` builds no
executor for it at all — no sandbox, no worker, nothing warmed — and
the files serve as the bytes they are. `ws.runtime.executes` says
which tier a handle is on; on a static one every execution raises a
`WorkspaceError` naming the publication and the ref to resolve if code
is what you wanted. The execution settings are still accepted there
and go unused — `executor_factory` is never called — so an embedder
serving every publication from one table need not know a tree's tier
before opening it. Only `Publication.open` decides this: `store.resolve`
and `store.tags.at` name arbitrary states, and a frozen snapshot of a
session is a legitimate thing to run code against. `docs/apps.md` has
the serving half.

A **writable mount is refused** (`ValueError` naming the point). A
frozen workspace accepts no writes from anyone, and a mount is the one
part of its filesystem that is a real host directory rather than a
state in the store — `ws.files.fs` hands out the composed filesystem,
so a mount left writable would carry a write through to that
directory, permanently and outside the versioning plane. The flag is
surfaced rather than coerced: silently flipping it would hand back a
workspace whose mounts do not do what the caller asked. Pass
`Mount(..., readonly=True)` and the bytes read as they do anywhere
else.

**`store.publications`** — the app, published: an immutable version of
part of a session's tree, with a name and a pointer saying which
version is current.

```python
store.publish(ws, name, *, paths=("app/",),
              exclude=("app/logs/", "app/screenshots/"), version=None,
              current=True, create_only=False, info=None) -> Publication
store.publications() -> dict[str, Publication]         # by name
store.publication(name) -> Publication | None
store.set_current(name, version) -> Publication
store.set_meta(name, mapping) -> Publication           # replaces meta whole
store.unpublish(name, version, *, min_age=3600) -> None
store.import_registry(path=None) -> RegistryImport     # a 0.13 registry file

Publication: .name, .versions -> tuple[Version, ...], .current
             .meta -> Mapping[str, Any]      # the publication's own metadata
             .version(name) -> Version | None
             .current_version -> Version
             .open(version=None, **settings) -> Workspace   # frozen, at that
                                                            # version; close it

Version:     .name, .version, .tag, .ref, .published_from, .created
             .info -> Mapping[str, Any]      # the caller's publish info
             .paths -> tuple[str, ...]       # what was published
             .exclude -> tuple[str, ...]     # what was left out of it
```

What lands is **the subtree, not the session**. `publish` derives a new
commit holding the files under `paths` and the filesystem rows that
describe them — no cache, no working directory, no ws-git blob, no
conversation record, no file from outside `paths`. Provenance is a soft
reference in the commit's info (`published_from`, a `Ref`), not a parent
pointer, so a version is self-contained: it reads alone, it exports
alone, and it pins none of the session's history against `store.clean`.
Deleting the session leaves every version of it exactly as it was.

`paths` are workspace paths: relative entries are taken under `ws.root`
(`"app/"` means `<root>/app`), absolute ones as given, trailing slash
optional. `exclude` takes the same spelling and leaves those paths out
from under `paths`. Its default leaves out what an app's authoring loop
writes for the agent alone — `app/logs/` (the handler log, whose
tracebacks and exception messages can carry secrets) and
`app/screenshots/` (test_app's captures); pass `exclude=()` to publish
everything under `paths`, or the default's entries plus your own to
leave out more. Publishing paths that hold no files, once `exclude` is
left out, is refused rather than producing an empty version. `ws` must
be one this store opened and must be clean — publish names a commit, so
land staged changes with `ws.commit()` or drop them with `ws.discard()`
first. `version` defaults to `v<N>`, one past the highest `v`-number
the lineage holds. Only names of that exact shape are counted, so a
lineage holding `v1`, `v2` and `release-1` gets `v3`: the default is a
series of its own, and a version the caller named stands outside it. An embedder that wants
every version numbered passes `version=` itself. An explicit name must
be unused, because versions never move.

`create_only=True` refuses the call when `name` already holds any
version, rather than extending the lineage — for a caller that means to
open one and would rather hear about a collision than silently publish
a second version of somebody else's app. The check runs inside the lock
that decides between creating and extending, so two publishers racing
to open one lineage get one success and one `ValueError`, and the loser
is refused before anything is written: no branch, no tag, no commit, no
record. It closes the check-then-publish race only for the caller that
stops doing the check — the lock covers this call, not a read the
caller made before it, and a name an earlier `publication()` saw free
can be taken before this call reaches the lock.

`Version.info` is the caller's own `publish(info=...)` keys, read back
off the registry row rather than the tag: listing publications with
their display titles and owners is one registry read and no backend
open. It carries what the caller passed and nothing else — what publish
writes itself is already spelled out by `name`, `version`,
`published_from`, `paths` and `exclude`. A row written before the field
existed reads as an empty mapping, and `paths` and `exclude` as empty
tuples. `info` counts for equality but is left out of the hash, so a
`Version` — and a `Publication` holding one — goes in a set or a dict
key like any other frozen record: the mapping holds whatever JSON the
caller passed, and that is not hashable.

`Version.info` and `Publication.meta` both read as **read-only views
all the way down**: nested mappings are read-only too, and a JSON array
reads as a tuple. A record describes what the store holds, so the way to
change metadata is `set_meta`, where the lock and the validation are. A
view read off a record is accepted straight back, so
`store.set_meta(name, {**pub.meta, "title": "New"})` is how one key
changes.

`info` may not set `tool`, `name`, `version`, `published_from` or
`paths`: those are what publish writes into the commit, and the commit is where a
reader checks where a version came from. A clash raises `ValueError`
naming the keys, rather than being silently overridden — a false
provenance in an immutable commit outlives every chance to notice it.

The publication verbs split their refusals by whose mistake it is. A
**`ValueError`** is the call's: a name that is not session-id shaped, an
`info` key publish writes itself, a version name the lineage already
holds, a publication name that already holds a version under
`create_only`, `paths` matching no file, a version name `set_current`,
`unpublish` or `Publication.open` cannot find, and a `set_meta` whose
name is unknown or whose value is not a JSON-serializable mapping. An
embedder mapping errors to HTTP answers 400 to all of them. A **`WorkspaceError`** is the
store's state: a session with staged changes, a leftover tag or branch,
a version another call holds a reservation on, a version unpublished
since the `Publication` was fetched. A
**`NotSupportedError`** (a `WorkspaceError`) says this store cannot
publish at all — no branches and tags under it, or a `provider_factory`
layout it does not own.

One publish writes three things:

- a reserved branch `@store/pub/<name>/<version>` holding the derived
  commit, started from the store's empty root. It is what lets a
  version be opened without borrowing a live session, and a
  store-scoped read anchors on it before the store mints an anchor of
  its own. It is not a session — `store.sessions()` never lists it,
  `@` being a character no session id may start with — but it is a
  legal `Ref` target, so `store.resolve(str(version.ref))` opens it and
  `store.tags.add(version.ref, name)` names its commit.
- a store-scoped tag `<name>/<version>` naming that commit.
- a record in the **publication registry**, one JSON value kept in
  the store's own kvgit backend under the key
  `__nontainer_publications__`, beside the branches and tags it
  indexes. On PostgreSQL every host on the store shares it. A memory
  store keeps it in its in-memory backend, and a `provider_factory`
  store, which has no backend of its own, on the `Store` object. Read
  it with `store.publications()`. Its shape:

  ```json
  {
    "scoreboard": {
      "versions": {
        "v1": {
          "tag": "scoreboard/v1",
          "ref": "@store/pub/scoreboard/v1@<commit>",
          "published_from": "author@<commit>",
          "created": 1788897774.69,
          "root": "/workspace",
          "paths": ["app/"],
          "info": {"title": "Scores", "owner": "ann"}
        }
      },
      "current": "v1",
      "meta": {"title": "Scoreboard"}
    }
  }
  ```

  The registry is **generic**: no token, no route, no database. An
  embedder serving a publication keeps those in its own table keyed by
  name — see `docs/apps.md`.

  Every change to the registry is a read, a decision and a
  compare-and-swap that expects the bytes it read, retried when
  another writer got there first. So two publishers, on one host or
  two, never pick the same version number or drop each other's record,
  and no lock spans hosts.

  A publish first **reserves** its version in the registry, under the
  publication's `pending` entries, then writes the branch and the tag,
  and last turns the reservation into the record. A reserved version is
  published nowhere yet: no listing shows it and no ref resolves to it.
  While a call holds the reservation, no other call claims that version
  or clears what it has written: an explicit `version=` it holds is
  refused, and the next `v<N>` skips it. `unpublish` works the same way
  round. It takes the record out as a reservation of its own, removes
  the tag and the branch, then gives the reservation back. If the
  removal fails while the branch is still there, the version goes back
  whole, record and tag, so calling it again finishes the job; once the
  branch has gone, the version is gone.

  A process that dies mid-publish leaves its reservation, a branch,
  and usually its tag. Publishing the same thing again adopts them: the
  same source commit, `paths` and `exclude` write the same tree, so the
  commit becomes this publish's and the record is written over it, one
  version, one branch, no duplicate. That holds while the first attempt
  is still running, too, on another host: the branch's own
  compare-and-swap lands one commit, and the other attempt adopts it.
  A publish of anything else under that version is refused by name,
  and so is one from another workspace root, since relative `paths`
  name another tree there. `unpublish` clears what the dead attempt
  left once its reservation is older than `min_age` (an hour by
  default; `min_age=0` for one known to be dead), since age is all that
  tells a slow call on another host from a dead one. Another
  unpublish's reservation is taken over on the same terms. The record describes the commit that was adopted,
  not the call that adopted it: an adopted commit is immutable, so its
  `info` and `paths` are what the row and a late-minted tag carry, and
  the retry's own `info` lands nowhere.

  **Upgrading from 0.13.** nontainer 0.13 and earlier kept the registry
  in `publications.json` under the store path, one file per host, and
  no longer see the registry once 0.14 runs. Upgrading needs no step of
  its own: the first time a 0.14 `Store` reads or changes the registry,
  it imports its own file. The records are merged into the shared
  registry rather than written over it, and the file is renamed
  `publications.json.imported`, so each host's file is imported on that
  host's first use. A record whose store tag no longer names its commit
  is not imported, since the shared tags say that version was
  unpublished or published over elsewhere. It is logged instead.

  The automatic import never fails the read that triggered it. A
  process that can read the store but not write it (a read-only
  directory, a read-only database role) logs why, goes on with the
  shared registry, and leaves the file for a process that can write.
  It is attempted once per `Store` object.

  `store.import_registry(path=None)` is the same import, asked for. Use
  it to import a file from anywhere, such as a retired host's that will
  never run 0.14, copied over; to retry one that couldn't be imported
  where it lies; or to see what an import did. It raises where the
  automatic import logs. It returns a `RegistryImport`: `imported`,
  `present` (already in the registry, which stood) and `skipped`, each
  as `name/version`, plus `source` and `renamed`. Only the store's own
  file is renamed. Importing a file twice imports nothing new, so it is
  safe to run again.

  ```python
  with Store(path, kv=url) as store:
      report = store.import_registry("/srv/old-host/publications.json")
      print(report.imported, report.skipped)
  ```

A `Publication` is a **snapshot of the registry**, not a capability:
`open()` re-reads it and refuses a version that has since been
unpublished, and so does `store.resolve` on a publication's ref. The
same goes for the branch — a reserved `@store/` branch is never created
by being opened, so a stale ref cannot resurrect what an unpublish
deleted (which would then block republishing that version).

**Two kinds of metadata, and the split is mutability.**
`Version.info` is written at publish and never edited: it says what a
version was shipped as, and a reader comparing two versions can trust
it. `Publication.meta` is the mutable overlay on the row — what
changes about a published app without a release. Renaming an app from
"Scores" to "Scoreboard" is `store.set_meta("scoreboard", {"title":
"Scoreboard"})`; every version keeps the title it shipped under, and
nothing is republished. `set_meta` replaces the mapping whole rather
than merging, so dropping a key is spelled the same way as changing
one, and `{}` clears it; values must be JSON-serializable, because the
registry is stored as JSON, and what lands is a copy, so editing a nested
list afterwards says nothing about the publication. A publication with none reads as an empty
mapping, and so does a row written before the field existed.
`publish` leaves `meta` where it is on an existing publication and
starts a new lineage with none; the last `unpublish` takes the row and
its `meta` with it, so republishing the name starts empty. A
`Publication` fetched before a `set_meta` keeps the old one; re-reading
it is what shows the new one.

`set_current` is the mutable half: it moves the pointer, and moves it
back as easily. That is true for **code**. Data a version's handlers
wrote lives outside the workspace and does not roll back with it.

`current=False` records the version and leaves the pointer where it
is, so a caller can land a tree, check it at `pub.open(version)` and
switch with `set_current` after. The version that opens a lineage takes
the pointer whatever the flag says, because a publication must point
somewhere.

`unpublish` removes a version's tag, its branch and its record. The
current version is refused while others remain, so undoing a publish
that went wrong means moving the pointer back with `set_current`
first — or publishing with `current=False`, which never takes it. The
last version of a publication may go however it is pointed at, and
takes the publication's record with it. A version with no record but a
branch or a tag of its name is cleared the same way, so an operator can
free the name a publish that died mid-way left reserved. A publish or
an unpublish still holding its reservation, on this host or another, is
left alone until the reservation is older than `min_age`. Only what publish itself
wrote is cleared: a store tag may hold a slash, so `release/prod`
answers to `unpublish("release", "prod")` by name alone, and a tag or
branch whose info does not carry publish's provenance (`tool`, `name`,
`version`, `published_from`, `paths`) is left where it is and the call
raises `ValueError`.

## `nontainer.workspace(...)` — the factory

```python
workspace(
    session: str,
    *,
    store: str | Path | None = None,      # default ~/.nontainer
    backend: "kvgit" | "agentfs" = "kvgit",
    provider: WorkspaceProvider | None = None,   # overrides backend/store
    python: PythonConfig | None = None,
    mounts: dict[str, Mount] | None = None,
    commands: dict[str, CommandFunc] | None = None,
    cache: bool = True,
    autocommit: bool = True,
    max_observation: int = 32_000,
    executor_factory: Callable[[], Executor] | None = None,
    root: str | None = None,               # default "/workspace"
    ignore: Iterable[str] | None = None,   # the embedder's .gitignore
    profile: Profile | None = None,        # the six above, plus variables, as one value
    memory: bool = False,                  # Store(memory=True); refuses store/provider
) -> Workspace
```

Sugar for `Store(store, backend=backend).open(session, ...)` — the
shortest way in when a caller has one session in mind. Session
resolution: `kvgit` → branch per session in one shared store;
`agentfs` → `store/<session>.db`. `provider`
overrides `backend`/`store` entirely, the same substitution
`Store(provider_factory=...)` makes, for one session. Session ids are
validated (`SESSION_ID_RE`) on every path — they often flow from
untrusted input.

`root` is the **workspace root**: the absolute path agent-visible
files live under, and the one path contract shared across executors.
cwd starts there, VFS module imports resolve from it, skills live
at `<root>/skills`, the app tree is `<root>/app` — and a VM executor
(dud) mounts its guest workspace at this exact path, so an absolute
path in agent code names the same file on every executor. Forks
inherit it. `root="/"` selects the flat layout, with agent files at the
filesystem root and no VM path parity — a guest can't mount at the fs
root.

**What is never work.** Anything outside the root is never the agent's
work: scratch under `/tmp`, a library's cache, whatever a session writes
elsewhere in the filesystem. No ws-git status lists it, no commit or
merge takes it, no diff (and so no delegate's answer) names it; it is
still written and kept for the session to read back. The app runtime's
authoring output (`<root>/app/logs`, `<root>/app/screenshots`) is
treated the same way, and so is whatever `ignore` names: the
embedder's `.gitignore`, a subset of its syntax matched against paths
relative to the root:

```python
ws = store.open("chat-42", ignore=["__pycache__/", "*.log", "/build/"])
ws.ignore   # ("__pycache__/", "*.log", "/build/")
```

A name with no `/` (or only a trailing one) matches at any depth; a
leading or inner `/` anchors to the root; a trailing `/` matches a
directory and everything below it; `*` and `?` stay within a segment
and `**` crosses them; `#` lines and blank lines are skipped. Negation
(`!`) is refused at construction rather than half-supported. Forks,
tags and publications inherit the patterns. See `nontainer.ignore`.

## `Workspace`

One instance == one session's world. Not thread-safe: one workspace,
one thread at a time (adapters enforce this with a lock). Context
manager (`with ... as ws:` closes on exit).

The session's own state — the two tools, the commit flow, the lock —
is on the object; everything else is reached through a namespace that
says which seam it belongs to:

| | holds | |
|---|---|---|
| `ws.files` | the file surface | read / write / edit / remove / put / get / list / exists / read_artifact / attach / detach / attachments / export / fs |
| `ws.index` | the agent's own git | stage / unstage / commit / status / discard / log / head / checkout / merge / apply |
| `ws.index.tags` | the agent's own bookmarks | add / list / info / delete |
| `ws.tags` | this session's tags | add / list / info / delete / at |
| `ws.runtime` | how code runs | the executor, commands, shell variables, the raw calls |
| `store.tags` | names that outlive the session | add / list / info / delete / at |

The namespaces are views: they hold the workspace and no state, so
`ws.files` is the same object every time you ask and costs nothing to
reach.

### Lifetimes

**A `Workspace` owns what it closes.** `ws.close()` releases the
runtime and its executor, closes anything attached under
`ws.files.attach`, and then closes the provider — *including* a
provider the embedder built and passed in. A workspace is the owner of
its substrate, not a borrower of one, so a caller that wants the
provider to outlive the workspace has to say so by not handing it over.
`ws.drain()` closes the same way, after confirming that what the
workspace's execution started is gone (see `rt.drain` below).

**Every frozen open is a workspace to close.** `ws.tags.at(name)`,
`store.tags.at(name)`, `store.resolve(ref)` and
`Publication.open(version)` each return a `Workspace` of their own,
with its own runtime and — everywhere but a static publication, which
has no code to run and is given no executor — its own executor, on a
VM rung its own machine. Reading a snapshot and walking away leaks all of that, so
each is a `with` block or a `try` / `finally`:

```python
with store.resolve(ref) as snap:
    report = snap.files.read("/workspace/report.md")

served = pub.open()                 # a frozen workspace, held
try:
    router = build_router(served, config)
finally:
    served.close()                  # when the app stops being served
```

**A `Store` owns the backend it builds.** A kvgit store opens its
repository on first use and every workspace it opens borrows it, so
closing a workspace leaves it open and `store.close()` closes it — for
a store on a PostgreSQL URL, its connection pool. A `KVStore` handed in
as `kv=` is the caller's: `store.close()` lets go of it without closing
it. Close the workspaces first, then the store; a store used again
after `close()` reopens its repository.
`nontainer.workspace(...)` builds a store for the one workspace it
returns, and that workspace owns it: closing the workspace closes the
store, and with it the backend.

**Closing a served snapshot mid-request is safe; closing the store is
not.** A frozen workspace (`pub.open()`, `store.resolve(...)`,
`store.tags.at(...)`) borrows its store's repository, so closing it
closes nothing a request reads through, and a request already inside a
handler finishes normally on every executor. On `DudExecutor` the guest
serves one call at a time, so `close()` waits for that call rather than
returning at once.

What a closed snapshot does not do is run new handlers: on
`DudExecutor` a request that reaches one raises `RuntimeError:
DudExecutor is closed`, while static files still serve. (The in-process
executor happens to keep running handlers, but that is not a promise.) So
evict in order: take the snapshot out of routing, then close it. Where
a request can look a snapshot up before an eviction and dispatch after
it, keep a count of requests holding it and close when that count
reaches zero.

The store's repository is another matter: every snapshot reads through
it, and `store.close()` closes it under them, which on a PostgreSQL
store closes the connection pool and fails any request in flight. Stop
serving before closing the store.

**`AppRuntime.close()` is a no-op**, kept so the symmetric shape can be
written. An app runtime holds no workers of its own: handler calls run
on the workspace's runtime, whose warm workers `ws.runtime.reap_idle`
releases and `ws.close()` reaps. Neither a store nor an app runtime
closes the workspaces it handed out — that is the caller's, above.

### The two tools

```python
ws.terminal(command: str) -> TerminalResult
ws.run_python(code: str, *, inputs: dict | None = None,
              keep: Collection[str] | None = None) -> PythonResult

# async host facades — run the sync execution in a thread so an
# event-loop host (FastAPI, etc.) stays responsive. Same results,
# same semantics; the agent's code is unchanged (still sync).
await ws.aterminal(command) -> TerminalResult
await ws.arun_python(code, *, inputs=None, keep=None) -> PythonResult
```

Neither raises for agent-code failure — check truthiness. `inputs`
must be picklable data (per-call counterpart to the construction-time
`host_objects`, which are live resources).

`keep` names the bindings `result.namespace` carries (`None`, the
default: every one). Under process isolation the rest stay in the
worker, unpickled, so a caller that reads only a binding or two pays
nothing to serialize and transfer the code's scratch values. `ui` is
materialized either way, since its artifacts are part of what the call
did. The agent's `run_python` tool keeps only `ui`; apps dispatch and
ws-pytest keep their own result bindings. A bare string is refused:
write `keep=("ui",)`.

Use the `a*` variants when embedding in an async server — they're
just `run_in_executor` wrappers, so CPU-bound sandbox work never
blocks your loop. A workspace is single-writer and enforces it:
mutating calls hold an internal lock, so parallel calls to one
workspace serialize safely (each atomic + committed) instead of
corrupting staged state. Read-only accessors don't take the lock.
`run_in_threadpool(ws.run_python, code)` from Starlette works too if
you'd rather not use the facade.

`terminal` executes pipes, redirects (`> >> <`), `&&`/`||`/`;`,
quoting, ~33 builtins (via termish) plus injected commands. `cd`
persists across calls (and is committed with them on kvgit, so a
checkout restores it).
A reserved `python` builtin bridges into `run_python` with script
semantics: `python -c 'code'`, `python file.py`, or piped stdin;
stdout flows to the pipeline, errors → exit 1, the namespace is
dropped.

`run_python` scope: whitelisted `modules`, injected `host_objects`
(as bare names, and as `from host import db` — which a module on the fs
can use too), `cache` (when enabled), stdlib `open()`/`os` routed to the
workspace fs (monkeyfs), imports from `helpers/` on the fs. Script model:
top-level bindings do NOT persist between calls — they are *reported*
via `result.namespace`.

### Results

```python
@dataclass(frozen=True)
class TerminalResult:
    stdout: str; exit_code: int; stderr: str = ""; truncated: bool = False
    commit: str | None = None       # commit this call created
    # truthy iff exit_code == 0
    # stderr: the failing final command's own, unredirected; "" when it
    # failed silently or 2>&1 / 2>/dev/null / 2>file sent it elsewhere

@dataclass(frozen=True)
class PythonResult:
    stdout: str; stderr: str = ""       # stderr chatter ≠ failure
    error: str | None = None            # rendered traceback, or None
    ticks: int = 0; duration: float = 0.0; truncated: bool = False
    namespace: Mapping[str, Any] = {}   # for the HOST; adapters never
                                        # inline it into observations
    commit: str | None = None       # commit this call created
    ui_problems: tuple[str, ...] = ()   # why a `ui` value did not render
                                        # as intended (the 8MB cap; a value
                                        # nothing renders) -- actionable
                                        # text meant to reach the agent
    deadline_exceeded: bool = False     # a view call ended at its
                                        # ViewSpec.deadline; error says so
    # truthy iff error is None

@dataclass(frozen=True)
class WriteOutcome:                     # from files.write / files.put
    path: str; size: int; created: bool
    commit: str | None = None

@dataclass(frozen=True)
class RemoveOutcome:                    # from files.remove
    path: str; size: int               # the bytes the file HELD
    commit: str | None = None
```

Every mutating call's result pins the commit its autocommit
created — `ws.checkout(result.commit)` is compensation by identity,
no step counting. `commit` is `None` when nothing was committed:
read-only call, no-op edit, turn-mode committing (the id comes from
`end_turn()` instead), or an unversioned provider. Host-facing like
`namespace` — adapters never render it into the model's observation.

Oversized stdout from `print()` is rebuilt **budget-aware** from
[reprobate](https://github.com/ashenfad/reprobate) renderings: structural
elision (`[0, 1, 2, ...996 more]`) instead of a mid-token cut. The sandbox
renders each print as it is made (sandtrap's `render_prints`), so printed
values are never copied, and under process isolation only text crosses
to the host; a note counts the prints that didn't fit. Small output stays
byte-exact. Output that isn't prints (`sys.stdout.write`, a library's
logging) and stderr keep their start and their end, with a marker
between, as the sandbox captures them, at most four observations' worth.

### Files (`ws.files`)

```python
ws.files.read(path, offset=0, size=-1) -> bytes   # raises if absent
ws.files.exists(path) -> bool
ws.files.list(path=".", recursive=False) -> list[str]
    # files and directories, sorted, spelled the way `path` was —
    # absolute in, absolute out, so an entry goes straight back into
    # `read`. One level down by default; `recursive` takes everything
    # beneath, walking with the filesystem's own recursion (which does
    # not descend into symlinked directories, so a link to an ancestor
    # is listed, not followed).
ws.files.fs                 # termish-protocol filesystem (seed/harvest directly)
ws.cache              # MutableMapping; raises NotSupportedError if disabled
ws.files.write(path, content) -> WriteOutcome   # parents created; committed
ws.files.edit(path, old, new, replace_all=False) -> EditOutcome
    # exact-string replacement with agent-tolerant fallbacks (the agex
    # strategy set, ported): exact → trailing-ws-flexible →
    # indent-flexible (replacement re-indented to the file's baseline);
    # replacement-already-present → no-op (count=0, "already_applied").
    # Unique-match-or-replace_all; WorkspaceError with a "did you mean
    # these lines?" snippet otherwise. Carries `commit` when the
    # edit committed.
ws.files.remove(path) -> RemoveOutcome        # delete one file (committed)
    # the view rule and the commit flow that `write` gets, spelled the
    # other way. A directory is refused (IsADirectoryError) — emptying
    # one is `rm -r` in the terminal or a take that mirrors it; a
    # path holding nothing raises FileNotFoundError, as `read` does.
ws.files.put(src, dest=None) -> WriteOutcome # host file → workspace (committed)
ws.files.get(src, dest=None) -> bytes        # workspace → host (never commits)
ws.files.read_artifact(path) -> bytes | None # unreadable IS the answer
ws.files.export() -> ContextManager[Path]    # the workspace at a real
                                             # path (FUSE providers only)
ws.runtime.register_command(name, fn)          # add a termish command post-construction
```

Writes through `ws.files` are the same operation the file tools
perform: the single-writer lock is held for the call and the commit
flow runs when it lands. Reads take no lock and never commit.
`ws.files.fs` is the escape hatch below all of that — documented and
supported, but it writes straight to the provider, so a host thread
using it while agent calls run holds `ws.lock` itself. It bypasses the
workspace's *policy* gates — the view rule, the commit flow — and never
its frozenness: on a frozen workspace every mutating verb
(`write`, `makedirs`, `remove`, `rename`, …) raises `PermissionError`
naming the tag, while reads pass through.

Cache key rules: str keys, no `__` prefix, no `/`; values validated
picklable at write (`CacheError` otherwise). Cache holds **data**;
reusable code belongs in `helpers/` files.

### Versioning (gated by `ws.caps`)

Commits cover workspace-owned files and cache. Host-object calls
and mounts are external effects: their data is not committed,
restored, or copied by a fork. A fork does inherit the mount *points*,
and sees the same live directories behind them.

**The cwd is committed, mounts or not.** A commit records it, and a
reopen, a frozen read, a fork and `ws.land` all start from it, whether
the session had mounts or attachments or not. A cwd inside a mount is
stored as a path. A handle that can't reach the stored cwd starts at the
workspace root and writes nothing until the agent changes directory,
whether the mount is missing for it or the directory is gone.

```python
ws.head: str | None      # current commit id; None if unversioned.
                         # Pins read-only observations (reads don't move
                         # it) — exact iff not ws.uncommitted
ws.uncommitted: bool     # the store's buffer holds writes no commit took
                         # (the framework's question; "does the AGENT have
                         # uncommitted work" is ws.index.status())
ws.ref: Ref              # this session at its current commit
ws.commit(info: dict | None = None) -> str   # everything: files+cache+cwd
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
ws.turn(run_id=None, *, resume=False, inbox=None, harness=None, sources=()) -> Turn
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

**`ws.index` tags are the agent's own bookmarks**, not `ws.tags`. A
name in the agent's blob, pointing at one of its commits: it pins
nothing (the session's history is append-only and reaches every commit
the agent made), it belongs to this session and dies with it, a fork
starts with none, and a merge brings none over. `list()` hands back a
record of what they are, not a live view. `ws.tags` and `store.tags`
are the store's, and they do pin what they name.

The four verbs and the `at=` keyword are the same ones `ws.tags` and
`store.tags` take, so the vocabulary is learned once and the namespace
you reach through is the scope. There is no `ws.index.tags.at()`: a
bookmark names a commit this session's history already holds, and
standing on one is `ws.index.checkout(commit)`. The older spelling
still answers — `ws.index.tags()` is `list()`, `ws.index.tag(name,
ref=None, *, force=False)` is `add(name, at=ref, force=)`, and
`ws.index.delete_tag(name)` is `delete(name)`.

**`ws.index` is the agent's own git**, and a fiction over this
session's history: the index and the agent's commit graph are metadata
in a reserved key, `status` measures against the agent's last commit
rather than the store's head, and `log` walks the agent's commits and
not the framework's. `ws.index` is on every workspace whose provider
has `caps.index`, unconditionally. See [design.md](design.md) for the
model.

**`ws-git` in the terminal is the same implementation spelled for the
agent**, so the host and the agent see one index and one graph. It adds
the verbs that reach the sessions around this one, the commits behind
it, and the view this one was given — `branch`, `merge` (with
`--abort`), `revert`, `cherry-pick`, `worktree`, `sparse-checkout`,
`tag` and `stash`. Three have no host half: `revert` and `cherry-pick`,
which are `ws.index.apply` with the two sides chosen for the caller,
and `stash`. It is
registered by `nontainer.wsgit.register_wsgit(ws)`, which the embedder
calls and no adapter calls for it. [ws-git.md](ws-git.md) is the
reference for every verb, its output and its refusals.

`WorkspaceStatus` carries `branch` (the session), `staged` and
`unstaged` (workspace paths), and the live merge context:
`merge_source`, the session an outstanding merge came from or `None`,
and `merge_unresolved`, the paths that merge left still carrying
markers.

`ws.index.checkout(commit)` takes one of the AGENT's commits — what
`ws.index.log()` lists — and refuses any other commit in the session's
history, because a commit with no place in the agent's graph would
strand its whole log behind it. It is refused outright while a merge
of this session's is outstanding: the restore writes a different tree
and clears the record of where the markers are, and a checkout of the
merge commit itself would restore the marked tree under a clean
status. Resolve the markers and commit, or `ws-git merge --abort`. Moving the session to an arbitrary
store commit is `ws.checkout(commit)`, the host's verb.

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
session's state (files, cache, cwd) as a framework commit and never
writing a conflict marker; a change `land` cannot make cleanly is
refused whole. `ws.take(ref, paths)` is the host's too: it makes some
paths match a ref, as ordinary writes. The agent's git is on
`ws.index`: `ws.index.merge` and `ws.index.apply` move files, land a
commit in the agent's graph, and leave conflict markers for the agent
to resolve, exactly as `ws-git merge` does.

The content hash of the head — the identity of *what* the files and
cache are, where `head` identifies the point in history — is
`next(iter(ws.log(limit=1))).tree`.

**`ws.checkout(commit)`** makes this session what it was at one of its
own commits — files, cache, cwd, the ws-git blob, the stored
conversation, everything it holds — and returns the id of the commit
that lands. Uncommitted writes are replaced by the restored state
(`ws.discard()` is the verb for dropping them on their own). It never
switches sessions: a session IS a branch, so anything that is not a
commit here is refused with a message naming `ws.fork(name)` and
`store.open(name)` rather than guessed at.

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
its lineage. `"fresh"` drops the conversation, on both planes
(`__conversation__/*` and a session's older `__agno__/*`), and
compaction's `__compaction__/*` folds over it,
on the child's first commit, for a delegate that starts a chat of its own over these files;
it touches no file. A brief, a summary, a distilled context is content
the caller supplies with the child's task — nothing here can write one,
since nontainer stores the conversation and does not interpret it.

**A fork starts with a fresh ws-git state**, under either inheritance:
no `ws.index.head`, nothing staged, no inherited merge context. A
branch carries the workspace; an index is a composition in progress,
and a delegate does not start halfway through somebody else's. So the
child's `ws.index.log()` is its own (`ws-git log <parent>` reaches the
parent's), and — the reason it matters — a child that never uses ws-git
merges and is taken from at its branch head, the rule the fiction
already had for a session with no agent commit. The reset lands as a
`ws-git.fork` bookkeeping commit, so it is at the child's store head
for any reader; it is hidden from `ws.log()` and shown by `kind="all"`.
Every fork lands it, a parent that never used ws-git included: the
commit is the child's fork POINT as well as its reset, and
`ws-git cherry-pick` and `ws-git revert` measure the change in the
child's first commit against it. The mark is also the child's
**base**: until its
first commit, `status`, `diff`, `add -A` and `commit` measure from the
tree it started from, so what it inherited is not work it did and its
first commit takes only what it changed. A session that is no fork has
no base, and before its first commit reads the way a repo does before
its first: everything it can see is modified.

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
view reads as absent rather than becoming a way through. Locally the rule is enforced in
the filesystem the sandbox holds; on a guest rung only the seeded
subtree is materialized and the same rule is applied to the write
harvest, so a call that tried lands nothing and reads as errored.

The view is recorded on the child's branch under a reserved key, so a
reopened delegate is narrowed exactly as it was, and it merges
`MergeChoice.OURS` — merging a narrowed delegate never narrows the
caller. A fork given the whole tree records nothing, so a child of a
narrowed session does not inherit its blinkers.

**`ws.take(ref, paths)`** is git's
`restore --source=<ref> -- <paths>`: it makes those paths match any ref
and leaves everything else alone (`ws.checkout` restores the whole
session, and only to one of its own commits). `ref` is a
`session@commit`, a session name (that
session's last *agent* commit — the same reading `ws.index.merge`
takes, so the two cannot disagree about what a delegate said),
a store tag (the commit it names, read frozen), or a commit of this
session. A path that names a *directory* mirrors
that subtree — a file it holds here and the ref does not is removed,
so taking a delegate's `pkg/` cannot leave behind the `pkg/old.py` the
delegate deleted — while a path that names a file moves that file and
removes nothing. They land as ordinary writes and removals, so the
view rule and the agent's own status see them as work in the tree, and
the commit records `{"tool": "checkout", "taken_from": "<ref>",
"paths": [...], "removed": [...]}` (`removed` only where the mirror
dropped something) — a soft reference, not ancestry. Only file keys
move, so the merge-policy question never arises.

**`ws.files.attach(ref, at, *, readonly=True, root=None, trace=False, since=None)`** mounts
another session's tree — or the state a store tag names, which needs no
session at all — frozen at a commit, inside this one at `at`;
`detach(at)` removes it and `attachments()` lists `{point: ref}`. For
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
view is exactly the one worth attaching. A point inside this session's root
reaches every rung; outside it, an executor running elsewhere never
sees it — the contract a `Mount` outside the root already has. The
working directory is stored as it is with a mount, so a session
committed with a tree attached reopens where its agent was standing, or
at its root if that was inside the attachment.

`trace=True` mounts the conversation stored at the same commit beside
the files, at `<at>/.trace`, rendered by
[`Trace`](#nontainertraces--a-conversation-rendered-as-files): one
attachment, so one `detach` takes both down. The store reads the runs
with the source it was given for the harness the conversation's index
names (`Store(traces={"agno": AgnoTraces()})`), and only when the
trace is first read; each file is rendered on its first read and kept.
A state with no conversation is refused (`ValueError`), and so is one
whose harness the store has no source for (`NotSupportedError`). A run
its source cannot read is left out. The trace hides a `.trace` the
tree holds of its own. Any session on the store can mount any other's
trace, as it can its files: the store is the trust boundary, and a
store given no sources mounts none. On a rung that runs elsewhere, the guest is
handed the root's files, so a trace mounted inside the root is
rendered whole at each push. The agent's spelling is `ws-git worktree
add --trace`.

Each run's `changed.md` comes from the branch's history, read with the
runs: the commits after the landing of the run before it, through its
own last landing, that changed a file, and none from before the
session's fork ([`run_ranges`](#nontainertraces--a-conversation-rendered-as-files)).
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

**`store.resolve(ref, *, root=None, **settings)`** reads a commit under
a given workspace root. A commit holds its files at whatever root the
session that made them used, so resolving at the wrong one reads an
empty tree. `settings` are the rest of `Store.open`'s construction
keywords, applied to the frozen workspace it returns (see *Frozen opens
take execution settings* under `store.tags`).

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
  ws-git has no such baseline and is merged at its store head, as
  before.

A merge is also refused while one of this session's own merges is
still outstanding — the rule every verb that moves this tree takes
(`ws.index.apply`, `ws.index.checkout`, and `revert`, `cherry-pick`,
`stash` and `checkout` in the terminal). A second merge would mark
files the first already marked and record its own context over the
first's, leaving a clean status over a tree that still holds the first
merge's markers.

File conflicts land as conflict markers IN the merge commit and are
reported in `MergeOutcome.conflicts` rather than blocking it: resolve
them with ordinary edits and commit — the paths the merge reports are
exactly the ones `ws-git status` then shows as `UU`, and each stops
being unresolved when its markers are gone, not when it is committed.
A file is reported once, by path, however many keys it occupies: its
bytes and the metadata beside them are two keys describing one file.
Non-file contested state, which no merge function can resolve, aborts
the merge untouched (`merged=False`, `commit=None`); so does a path
that is a file on one side and a directory on the other, which is
reported by path like any other file conflict.

`MergeOutcome.commit` is the merge commit; `ws.head` afterwards is the
bookkeeping commit that records it as the agent's, which is what
leaves a clean workspace behind a merge. `MergeOutcome.auto_merged` is
the other half of `conflicts`: the paths the merge changed and settled
on its own, so the two together are everything the merge touched.

**`ws-git revert <commit>` and `ws-git cherry-pick <session>@<commit>`**
apply ONE commit's change to the tree as it stands (`caps.merge`). They
are one operation with the two commits swapped: a three-way whose base
is named rather than found, resolved by the rules a merge resolves by,
landing as a new commit whose only parent is the current head. They are
the agent's verbs and have no host method: each is the engine
`ws.index.apply` runs, with the two sides chosen for the caller.

- `revert <commit>` undoes the change that commit made. The commit
  stays where it is and the undoing lands on top — history here is
  append-only, and a revert is itself a commit that can be reverted.
  What is undone is the CHANGE, not the state: work done since in
  other files, and elsewhere in the same file, stands.
- `cherry-pick <session>@<commit>` applies one commit's change from
  another session (short ids accepted). Its change, not its tree: what
  the commit before it holds is left as yours. Bringing everything a
  session committed is `merge`. The ref names a session AND a
  commit, and the named session must be one whose history reaches it —
  whole id or short — so a sibling's commit under the wrong name is
  refused rather than applied with a provenance nothing supports.

**What a commit CHANGED is the difference from the state it was
composed on**, which for a ws-git commit is its parent in the AGENT's
graph and never the store's: the framework commits an agent's edits
for durability as they are made, so the store parent of a ws-git
commit already holds them. An agent commit with none before it was
composed on the state its session started from — the fork, which is
what makes a delegate's first commit its own work rather than the tree
it inherited, and otherwise the empty tree, so reverting a first
commit removes the files it introduced. A merge commit reverts to
ours, the side it was made from, as git's `-m 1` does.

Both refuse work the agent has not committed (the rule `ws.index.merge`
takes, naming the verb that refuses) and a merge still outstanding.
Conflicts are spelled exactly as a merge's are, under a `## merging`
line naming what was applied. Where the change is already in this tree,
nothing is committed: `merged` False, `commit` None, and no conflicts.
The commit records where the change came from (`reverted`,
`picked_from`) as a soft reference, never as a parent — applying one
commit's change does not make its history this session's.

**`ws.index.apply(base, theirs, *, paths=None, message=None)`** is the
same three-way with both states named: what changed from `base` to
`theirs` lands here. Either is any state a take reads (`session@commit`, a
session at its last agent commit, a store tag, a commit of this
session), and `None` is the tree before anything, so applying from
`None` brings everything `theirs` holds. `paths` narrows the change to
those files and directories, which is how a vendored library upgrades
with a local fix kept:

```python
ws.take("sheets/v1", paths=["skills/sheets"])                   # vendored, then patched here
ws.index.apply("sheets/v1", "sheets/v2", paths="skills/sheets")  # the release's changes; the patch stays
```

It lands in the agent's graph as `ws-git.apply` (`Apply sheets/v1..sheets/v2`
in `ws-git log`, or `message`), recording both states (`applied`) and
the `paths`, and refuses, conflicts and commits nothing as revert does.

**`ws.land(base, theirs, *, info=None, expect_head=None)`** is the
host's verb for work run in a fork: fork the session at the commit the
work starts from, let the work commit its result in the fork (another
process can do that, against the same store), then land the change from
the fork point to that result here. It needs `caps.land`. What moves is
the session's state: files (writes, deletes, empty directories,
per-file metadata), cache sets and deletes, and the cwd. The session's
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
a `Ref`, a store tag's ref, or a bare commit of this session. `info` is
recorded as given: `tool` is `"land"` unless it names its own, and
`landed` holds the two states, spelled whole. `expect_head` refuses the
land unless the session's head is that commit (`HeadMoved`, with
`expected` and `head`). The check is the commit's own compare-and-swap,
so a head another process moved is refused too. Without it, the change
lands on the head as it is now, and a file or cache key the session
changed differently since `base` refuses the whole change
(`LandConflict`, with `conflicts`). Neither way writes conflict markers
or leaves merge state, and both refuse staged work. Authoring output
lands like any file, since the work counts as this session's, and a
narrowed view's rule holds as it does for a take. The cwd lands where
the result stored one, with mounts on either side or not. A result
whose cwd is the filesystem root (a worker opened with mounts before
0.11.12) stored none, and the session's cwd stays.
Queueing, retries, validation of what a change may touch, and deleting
the fork afterwards are the embedder's.

**`store.changes(base, theirs, *, root=None, max_entries=None,
max_bytes=None)`** describes the change a land would apply, without
applying it, so a host can judge a result first. It takes the same
exact states `ws.land` does, validated as `store.resolve` validates a
ref, and opens, commits and moves nothing.

```python
StateChanges: .base, .theirs -> Ref
              .files -> tuple[FileChange, ...]    # by path
              .cache -> tuple[CacheChange, ...]   # by key
              .cwd -> tuple[str | None, str] | None   # (before, after)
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
`"set"`, never `"deleted"`. `cwd` is set when a land would move the cwd,
by the same rule a land reads it with. `bookkeeping` names the
framework state that also differs and that a land leaves alone:
`"ws-git"`, `"view"`, `"conversation"`, `"compaction"` or `"other"`. A
caller never reads a storage key, and `bool(changes)` is whether a
land would move anything.

The change is measured from the store's own records before any of it
is read: which keys differ, and the stored size kvgit keeps beside each
value. A file that did not change is never read, however large. The
two measures are `entries`, counting changed paths and cache keys plus
the cwd if it moves, and `stored_bytes`, the stored size of every file
and cache value the change writes. `max_entries` and `max_bytes` bound
them, and a change past either raises `ChangesTooLarge` (with `entries`
and `stored_bytes`) before anything more is read. Within the bounds,
the only values read are the changed paths' small metadata rows, which
tell a directory from a file and give a file's own size.

Both refs name exact commits, so a description never goes stale: what
was inspected is what `ws.land(base, theirs)` applies, and
`expect_head` covers a session that moved meanwhile. Commits written
before monkeyfs 0.1.10's per-file layout are refused.

Unversioned providers raise `NotSupportedError`; `autocommit` is
forced off for them. With autocommit on, each successful mutating
tool call commits with `info={"tool": ...}`; read-only calls never
commit. `info` dicts must be JSON-serializable.

Equal trees mean identical content, whatever the metadata or ancestry
around it. The converse does not hold: kvgit stamps each write with
when it happened, so rewriting a file with the same bytes still moves
the tree — ask `changed_since` when the question is content.
`CommitInfo.tree` carries the same hash per history entry (`None`
on a provider that keeps no such hash).

**`ws.log(kind=)`** says whose commits, and the default hides the ones
nobody performed:

| kind | what it yields |
|---|---|
| `"work"` (default) | every commit except the ws-git fiction's bookkeeping (the working-tree restore after a partial commit, the tree a checkout writes, the blob a merge records) — the framework's commits and the agent's |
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
merge.id)` is the merge's own work.

#### Tags (`ws.caps.tags`)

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

store.tags.add(ws_or_ref, name, *, info=None) -> str  # the store scope
store.tags.list() / .info(name) / .delete(name) / .at(name)
store.tags.list_info() -> dict[str, TagInfo]          # every tag, one open
```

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
non-empty name without `%`, `/` included. Tags never move — an existing
name raises rather than being repointed. `ws.tags.add()` commits staged
work first (`info={"tool": "tag", "name": ...}`, like `fork`), so the
name means what the caller saw.

`store.tags.list_info()` is the bulk read: every store-scoped tag
described on one backend open, where `info(name)` opens the store for
each call — a store keeps no handle of its own, and holding a branch
open by name would create that branch. `list()` stays the cheaper
answer when only the commit ids are wanted. A session's tags are read
through the workspace's own live handle, so `ws.tags.info()` opens
nothing and needs no bulk form.

`TagInfo` carries `name`, `scope`, `id` (the commit), `tree`,
`time`, the `info` dict, and `dangling` (the commit is not in the
store — damage, not an ordinary state). `ws.index.tags.info()` fills
the same record with `scope="index"` and the named commit's `tree` /
`time` / `info`, a bookmark carrying none of its own.

**Frozen workspaces.** `ws.tags.at(name)` returns a `Workspace` over the
tagged state that can be read but never written — **by every door**:
`ws.frozen` is True, `autocommit` is forced off, `file_write` /
`file_edit` / `put` / `commit` / `fork` / `tag` / `checkout` raise
`NotSupportedError`, the host-side `ws.files.fs` is read-only too, and
the executor holds a read-only filesystem **and a read-only
cache**, so a shell redirect, `open(..., "w")` or `cache["x"] = 1` from
agent code fails where it happens with a message naming the tag
(`ws.files.fs.write(...)` and `ws.cache["x"] = 1` from the host raise
`PermissionError` the same way). On an executor with its own substrate — a dud guest — the write
lands in that substrate before anything here can stop it, so the
workspace refuses the harvest instead: nothing is absorbed, the guest
is re-synced from the frozen tree, and the call comes back with a
non-zero `exit_code` / an `error` carrying the same refusal.
`ExecutionContext.frozen` tells an executor it may refuse earlier;
nothing depends on it doing so. Reads, `run_python` that only reads,
and apps dispatch all work; `discard()` and `close()` work. It inherits the parent's
construction settings the way `fork` does — python config **including
its live host objects**, mounts, root, executor factory, commands — so
an app served from a snapshot still talks to the session's live db.
The files are frozen; the host's world is not. A store-level frozen
open (`store.tags.at`, `store.resolve`, `Publication.open`) opens a
tree rather than a session, so it has no settings to inherit and takes
them as keywords at the call instead.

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
`ws.files.fs` name files. Framework keys (cache, cwd, the stored
conversation, the filesystem's own bookkeeping) are not files and never
appear, and staged-but-uncommitted work is not in the diff at all
(check `ws.uncommitted`).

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

### Introspection

```python
ws.session: str
ws.caps: Capabilities         # what the PROVIDER can do
ws.root: str                  # the workspace root (see the factory)
ws.frozen: bool               # a read-only snapshot at a tag (tags.at)
ws.store: Store | None        # the store this session was opened from
ws.inbox() -> Inbox           # its session's shared inbox, one per workspace
ws.provider: WorkspaceProvider   # the substrate under it
ws.runtime: Runtime           # how code runs against this state (below)
ws.runtime.supports_commands: bool    # executor capability, below
ws.runtime.supports_ws_verbs: bool
ws.runtime.cache_enabled: bool
ws.runtime.python_config: PythonConfig
ws.runtime.guest_to_host(path) -> str | None   # a guest path, host-spelled
ws.runtime.app_driver: AppDriver | None  # the executor's own app driver,
                                         # if the rung offers one
ws.runtime.view_result_limit: int | None  # the largest bytes value one
                                         # view execution can carry back
ws.runtime.view_deadline: bool  # whether a view call can be held to
                                # ViewSpec.deadline
```

**`ws.store`** is what makes store-level work on this session's
neighbours possible from a workspace in hand: open a sibling session,
resolve a ref, delete branches, read store-scoped tags. It is `None`
for a workspace built straight from a provider — nothing claims it, so
those verbs are unavailable and a caller that needs one has to say
which store it means. `nontainer.sessions` branches on exactly this to
explain why a sweep or a continue cannot run.

**`ws.provider`** is the substrate, for callers that know which one
they have and want something only it offers (kvgit's `kv` mapping, a
`refresh()` after another handle committed). The workspace's own verbs
are the portable surface: what they express works on every substrate,
and this does not.

**`ws.runtime.guest_to_host(path)`** maps a guest-absolute path back to
the host's spelling, for answers that carry the guest's paths (a
traceback frame, a shell's cwd). `None` where there is nothing to map:
an in-process executor has one spelling, and a path outside the
workspace has no host twin.

`ws.caps` describes the substrate: versioning, staging, cheap forks,
merge, tags, the index. Execution capabilities are the runtime's,
because they belong to the executor rather than to where state lives —
the same workspace answers differently under a different
`executor_factory`.

**`ws.runtime.supports_commands`** — whether injected terminal commands
(`commands=`, `ws.runtime.register_command`) actually reach the shell —
an `Executor` capability, declared the way `ws.caps` declares a
provider's:

| Executor | `supports_commands` | why |
|---|---|---|
| `LocalExecutor` | `True` | termish receives the mapping, so an injected command is a real command |
| `DudExecutor` | `False` | a guest runs actual bash, so injected commands don't reach it — but `ws-*` verbs (ws-git, ws-curl, ws-pytest) ferry in over hostcall |

Tool descriptions gate on it — the apps primer teaches `ws-curl` only
where it exists (injected commands, or the `ws-*` ferry on guests), since promising an agent a command that answers
`command not found` costs it turns.

On an executor without it, `test_app` is the verification path.
Importing a handler module and calling its verb by hand is *not* an
equivalent substitute: it skips routing and runs GET without its
read-only filesystem, so it can pass on code the real request path
rejects.

### Extension surface

For embedders composing execution features *on top of* the workspace —
the apps extra is the reference consumer. Most callers never need
these; they are a documented, kept-stable contract so extensions don't
reach into internals (and stay portable across providers):

```python
ws.runtime.exec_python(code, *, inputs=None, stdin=None, argv=None,
               echo=None, view=None, keep=None) -> PythonResult
    # the raw execution path: no commit, no lock. `view` (a
    # ViewSpec) requests a restricted, budgeted execution — a
    # read-only fs/cache view, a tighter timeout/tick budget, contract
    # classes in scope, the size of bytes value it must carry back
    # (result_bytes), a hard deadline (deadline, where
    # ws.runtime.view_deadline) — and is executor-neutral: no sandbox object
    # crosses the seam. `echo` overrides expression echo for the call;
    # stdin/argv expose sandtrap's synthetic `sys`. Safe to call
    # concurrently with a `view` (frozen app serving does); callers
    # whose work mutates the workspace hold ws.lock.
ws.lock: threading.RLock
    # the single-writer lock the mutating public methods hold. Hold it
    # for host-side/extension work that mutates the workspace (ws.files.fs
    # writes, ws.cache mutation, read-modify-write) and must serialize
    # with tool calls. RLock: safe to hold around locked public calls.
```

## `Runtime` (`ws.runtime`)

The executor half of a session. `Workspace` holds the state — the
provider, the lock, the commit flow, cwd, the cache key rules;
`Runtime` holds everything about *running code* against it.

```python
Runtime(ws, *, executor=None, python=None, mounts=None,
        commands=None, max_observation=32_000)

rt.executor -> Executor            # the bound executor
rt.python_config -> PythonConfig
rt.supports_commands / rt.supports_ws_verbs -> bool
rt.app_driver -> AppDriver | None  # the executor's own app driver, for
                                   # test_app to verify on the runtime
                                   # an app will be served from; None
                                   # on every rung today (apps.md)
rt.view_result_limit -> int | None # the largest bytes value one view
                                   # execution carries back (ViewSpec.
                                   # result_bytes asks for up to this);
                                   # None on LocalExecutor, 64 MiB on
                                   # DudExecutor. Apps lowers its
                                   # response-size caps to it.
rt.view_deadline -> bool           # whether a view call can be held to
                                   # ViewSpec.deadline: LocalExecutor
                                   # under process/kernel isolation.
                                   # Apps refuses request_deadline
                                   # where it is False.
rt.exec_python(code, ...) -> PythonResult   # raw: no lock, no commit
rt.exec_shell(script) -> TerminalResult     # raw: no lock, no commit
rt.register_command(name, fn, *, rebind=None) -> None
rt.env -> MutableMapping[str, str]  # the shell environment, live
                                    # (rt.env["X"] = "1"; del rt.env["X"];
                                    #  dict(rt.env); a fork replays it)
rt.cache_enabled -> bool
rt.commands / rt.framework_commands   # the live mappings
rt.stale -> bool ; rt.mark_stale() ; rt.sync_if_stale()
rt.diff() -> StagedDiff | None
rt.warm() -> None                     # start the session worker now
rt.warm(view: ViewSpec) -> int        # start that view's pooled workers;
                                      # how many it started
rt.reap_idle(max_age: float) -> int   # close workers idle >= max_age
                                      # seconds; how many it closed
rt.interrupt() -> bool                # stop the code running now;
                                      # whether any was running
rt.interrupts -> int                  # how many times interrupt() was
                                      # called (a test_app run watches it)
rt.close() -> None
rt.drain(timeout: float = 10.0) -> DrainResult  # close, then confirm what
                                      # execution started is gone
```

Executors never commit. A runtime returns results and the workspace
decides what becomes a commit — which is why `ws.terminal` and
`ws.run_python` (the committing verbs) stay on `Workspace` and the raw
ones live here. There are no delegates on `Workspace` for the rest:
`ws.runtime.exec_python`, `ws.runtime.register_command`,
`ws.runtime.env` and `ws.runtime.python_config` are where they
are because the executor, not the substrate, is what answers.

A `Runtime` is normally built by the workspace and reached as
`ws.runtime`. It is also constructible **directly over an existing
workspace, frozen included** — which is what serving a published
snapshot needs: a second execution environment over the same state,
with its own executor and its own budget, while the session's own
runtime keeps running. Closing it releases only its executor.

`mounts=` here are this runtime's alone. Mount composition otherwise
belongs to the workspace, so that `ws.files.fs` and execution see the same
tree.

**Execution starts on first use.** Under process/kernel isolation,
`run_python` runs on a worker the runtime keeps for the workspace's
life; on `DudExecutor`, everything runs in a guest machine. Either
starts with the first execution that needs it: not at open. A workspace opened to read files, serve a snapshot or
list history never starts one. The sandbox and its policy are still
built at open, so a bad configuration fails there. What moves to the
first execution is the start itself: its latency (about 14ms for a
worker with `preload_grants`; a pooled VM acquire plus a tree push on
dud) and any failure to start. **`rt.warm()`** starts it now, for a
host that knows code is coming (a chat session opening) and wants that
first call to pay nothing, or that wants to learn at open that the
rung is unavailable. It is idempotent, and a no-op on a closed runtime
and wherever there is nothing to start (in-process isolation).

**`rt.warm(view)`** does the same for a view's workers: it fills that
view's pool to `PythonConfig.warm_view_workers`, each worker started,
prepared by the `worker_setup` if there is one, and left idle, so the
first requests to a published app find workers ready. It returns how
many it started (`0` once the pool is full), and counts workers already
serving a call toward the cap without waiting for them. Only pooled
workers can be warmed: a call past the cap still starts a transient
one. It answers `0` wherever there is nothing to warm: in-process
isolation, `warm_view_workers=0`, `DudExecutor`, a closed runtime, and
any executor without `warm_view`. Either form raises `WorkerSetupError`
when a setup fails, with the workers already started kept.

**`rt.reap_idle(max_age)`** releases what a runtime holds warm and
unused. On `LocalExecutor` under process/kernel isolation that is the
resident view workers apps' handler dispatch keeps
(`PythonConfig.warm_view_workers`): every one idle for at least
`max_age` seconds is closed, and the next request for its view starts
a fresh one. A worker mid-request is never touched, and neither is the
session worker `run_python` runs on, once started. It returns how many it closed,
and 0 wherever there is nothing idle to release — in-process
isolation, a static publication, a closed runtime, `DudExecutor` (one
guest serves every call) and any executor that does not declare
`reap_idle` — so an embedder calls it on every workspace it holds open
without asking which rung each is on.

Nothing calls it for you. An expiry checked when the next request
arrives would fire only under traffic, and the memory worth reclaiming
is the memory held while nothing is happening, so the embedder
schedules it on the timer it already runs for `sessions.sweep` and
`store.clean`. A worker's exit may take a moment, so an event-loop host
reaps from a thread:

```python
async def reap_forever(open_workspaces, *, every=60.0, max_age=600.0):
    while True:
        await asyncio.sleep(every)
        for ws in list(open_workspaces()):   # sessions and served
            await asyncio.to_thread(          # publications alike
                ws.runtime.reap_idle, max_age
            )
```

Reaping is semantically free: each view call is a fresh execution, so
a rebuilt worker costs its start (noticeable with a heavy stack such
as pandas or plotly) and nothing else.

**`rt.interrupt()`** stops the code running now, for a host whose user
stops a turn mid-call: the call ends early rather than being waited
out. It ends as a timeout ends it, an errored result with the output
it had, and its writes commit with it as any failed call's do. It
returns whether anything was running. `LocalExecutor` cancels the
sandbox, which stops at the code's next loop iteration or function
call, so one long blocking call (a `time.sleep`, a slow request) still
runs out; `DudExecutor` has the guest kill the process at once. It
doesn't take the workspace's lock, which the running call holds, and is
safe from any thread. A call that has not reached its sandbox yet is
not touched, so a host stopping a turn calls it again until the call
returns.

A call that runs no sandboxed code can't be stopped that way, and
watches **`rt.interrupts`**, the number of times `interrupt()` has been
called, instead. The agent's `test_app` (the toolset's) notes the count
when the call begins, and its browser run stops once the count moves,
failing the action in progress as cancelled. It holds no workspace
lock, so a host that interrupts only while the lock is taken should
interrupt once whenever it stops a turn with a call in flight.

**`rt.drain(timeout=10.0)`** closes the runtime, then waits for
confirmation that every process its execution started is gone, for a
host that runs one job at a time and admits the next only once the last
has left nothing running. On `LocalExecutor` that needs
`PythonConfig(supervise_tree=True)` (Linux, process or kernel
isolation): each worker then runs under a supervisor that ends whatever
the worker left behind when it exits, `SIGTERM` and then `SIGKILL`
after `tree_grace`. The drain covers the session worker and every view
worker the runtime used, reaped and replaced ones included. sandtrap's
broker is untouched, so the next workspace's workers still start warm.
A call still running in another thread when the drain starts ends with
its worker and returns as an errored result. That includes a call
blocked where `interrupt()` can't reach it, so a host whose stop didn't
land can drain anyway.

A workspace ends a job with **`ws.drain(timeout=10.0)`**: it drains its
runtime, then closes as `ws.close()` does, and returns the drain's
`DrainResult`. Drain before closing, not after. A call still running
holds the lock `ws.close()` takes, so closing first waits that call
out, however long it is stuck; draining first ends it.

```python
for job in jobs:
    ws = workspace(job.session, python=PythonConfig(
        isolation="process", supervise_tree=True, preload_grants=True))
    try:
        run(job, ws)
    finally:
        outcome = ws.drain(timeout=10.0)
    if not outcome.confirmed:
        retire_executor()   # timed_out: drain again; lost_contact: give up
```

A `DrainResult` says what could be confirmed: `"confirmed"`,
`"timed_out"` (some worker's processes are still being ended; drain
again to wait longer), `"lost_contact"` (some can no longer be
accounted for), or `"unsupported"`, where the executor can't say:
`DudExecutor` for now, and `LocalExecutor` in-process or without
`supervise_tree`. A runtime that does not execute (`NoExecutor`)
confirms at once. Processes the host starts itself, for a host object
or a custom command, are the host's to account for. `drain` is safe to
call again and after `close`.

## Executors

The provider decides where state *lives*; the executor decides where
code *runs* against it. Two ship:

| executor | isolation | fidelity |
|---|---|---|
| `LocalExecutor` (default) | sandtrap's walled garden; optional process/kernel defense-in-depth | emulated shell + filesystem |
| `DudExecutor()` — i.e. `backend="vm"` | a disposable microVM — vfkit on macOS, firecracker on Linux/KVM | real machine |
| `DudExecutor(backend="subprocess")` | **none** — host process | real bash, real files |

```python
from nontainer.executor import LocalExecutor         # the default
from nontainer.executor_dud import DudExecutor       # the [dud] extra

LocalExecutor()                                      # takes no arguments
DudExecutor(*, root=None, backend="vm", vm=None)

workspace("user-42", executor_factory=lambda: DudExecutor())
store.open("user-42", executor_factory=lambda: DudExecutor())
Workspace(..., executor=DudExecutor())               # this session only
```

**Two injection shapes, because an executor is stateful.** One may own
a guest VM, so an instance is bound to one session and cannot be
shared. `executor_factory` is a zero-arg builder: it builds this
session's executor and is carried into `ws.fork()`, so a whole lineage
runs on the same kind. A ready `executor=` instance serves the
workspace it is handed to and nothing else — its forks fall back to the
factory — which is why `Store.open` and the frozen opens take the
factory and refuse the instance. With neither, a session gets a
`LocalExecutor`.

**`LocalExecutor()` takes no arguments.** Everything about how it runs
code is the session's `PythonConfig`: the grants, the isolation rung,
the timeout and tick budget, `warm_view_workers`, `preload_grants`.
`isolation="kernel"` on a platform that cannot apply the kernel
mechanisms raises sandtrap's `IsolationUnavailable` when the worker
spawns, rather than running agent code with no kernel restrictions;
so does `isolation="process"` where there is no multiprocessing
(Pyodide). The worker spawns with the first execution, so that is
where the error arrives. A host that wants to know at open, to fall
back to another rung say, calls `ws.runtime.warm()` right after
opening, which spawns it then.

### `DudExecutor` — a real machine (the `[dud]` extra)

`pip install nontainer[dud]`.

- **`backend`** — `"vm"` (the default) resolves per host: vfkit on
  macOS, firecracker on Linux/KVM. Prefer it to naming one, since
  config written against `"vm"` survives new rungs landing; `"vfkit"`
  and `"firecracker"` pin one. A rung the host cannot provide fails
  closed with dud's `IsolationUnavailable` rather than degrading
  quietly. `"subprocess"` is the guest runtime as an ordinary host
  process.
- **`root`** — the guest scratch directory, on the subprocess rung
  only.
- **`vm`** — passed through to the dud session on the VM rungs:
  `image`, `kernel`, `memory_mib`, `cpus`, `packages`, and the rest of
  the backend's own constructor. The defaults boot `python:3.12-slim`
  with the kernel resolved from `$DUD_KERNEL` / `~/.dud`, and the guest
  mounts its workspace at this session's `root`, so an absolute path
  means the same file on both rungs. A session parks its VM in dud's
  warm pool and reuses a warm one instead of booting — a parked VM
  still holding this exact tree resumes with no push at all;
  `vm={"pooled": False}` opts out.

The guest boots with the first execution, not at open, on every rung
(see [`Runtime`](#runtime-wsruntime)): opening a dud workspace to read
it costs no machine and no tree push. A rung that turns out to be
unavailable says so then, or at `ws.runtime.warm()`.

Everything above the transport is the same: the same `terminal` /
`run_python` tools, the same commits, the same O(1) forks.
[dud](https://github.com/ashenfad/dud) receives a tree, executes
against a real filesystem and returns a diff, which the provider
commits exactly as it commits a local one.

**Policy is honoured or refused, never narrowed.** A VM guest has no
network interface at all, so `network=False` holds by construction and
`network=True` — on the config or on a `ModuleGrant` — raises
`NotSupportedError` at open rather than pretending; `stdlib=False`
raises for the same reason, a guest's Python carrying its whole
standard library and unable to withhold it; and anything `isolation`
asks for, a VM already exceeds. The subprocess rung enforces none of
it — agent code runs as you, with your network and your files — and
refuses only an explicit `isolation` above `"none"`, which is an ask
for containment it cannot give. It is the only rung that needs no
hypervisor, which is what makes it the dev/CI floor.

**Module grants become the guest's package list** on a VM rung: each
granted module's distribution, pinned to the host's installed version,
in grant order — so what the agent may import is the same set on both
rungs, plus the guest's stdlib and those packages' own dependencies. A
granted module with no installed distribution (a local helper) cannot
be layered in and raises `NotSupportedError` naming the two ways
round: `vm={"packages": [...]}` for an image that carries it, or
`vm={"packages_from_grants": False}` for a custom image that already
does. An explicit `vm={"packages": [...]}` is merged either way, and
its pin wins for a distribution the derivation also named.

What does not cross is a `ModuleGrant`'s `include` / `exclude` member
patterns: an installed package has no member granularity to enforce
them at, so a package granted in part locally is granted whole here.
The grants still decide WHICH packages exist, so a module left
ungranted is absent rather than narrowed — but code relying on the
patterns to withhold part of a package it otherwise grants gets the
whole of it on a guest.

**What a real machine changes rather than restricts:**

| | on a guest rung |
|---|---|
| `stderr` | merged into stdout, the way a real terminal produces one transcript — `TerminalResult.stderr` / `PythonResult.stderr` stay empty (timeout notices excepted) |
| `PythonResult.ticks` | always 0: there is no tick machinery, and the wall-clock timeout is the enforced budget |
| `result.namespace` | values cross as dud's codec (json, bytes, file refs); live Python objects do not leave the guest |
| `ws.cache` | the guest pickles and the host stores the bytes without ever unpickling them, so a read of a guest-written key returns `bytes` |
| injected `commands` | absent — real bash has no hook for them, which is what `supports_commands` False says; the `ws-*` verbs ferry in over hostcall instead |

`host_objects` survive either rung: a live object becomes a hostcall
proxy behind dud's allowlist, granted its public methods so the
reachable surface matches what `LocalExecutor` bridges, plain data
rides into each call as inputs, and a `HostObject` with `type=` or
`stub=` crosses as [`PythonConfig`](#pythonconfig) describes. What a workspace's executor can do is
readable on the runtime — `supports_commands`, `supports_ws_verbs` and
`guest_to_host(path)` are under [Introspection](#introspection).
Writing an executor of your own is
[extending.md](extending.md#executor--where-code-runs).

## `Profile` — a session's world as one value

```python
@dataclass(frozen=True)
class Profile:
    python: PythonConfig = PythonConfig()
    mounts: Mapping[str, Mount] = {}           # read-only once built
    commands: Mapping[str, CommandFunc] = {}   # read-only once built
    variables: Mapping[str, str] = {}          # environment variables; read-only
    executor_factory: Callable[[], Executor] | None = None
    root: str = "/workspace"                   # normalized
    ignore: tuple[str, ...] = ()

    @classmethod
    def of(cls, ws: Workspace) -> Profile      # read one back
```

What the world a session's agent works in holds, and where its code
runs. `store.open(session, profile=profile)` and
`workspace(session, profile=profile)` take it in place of the six
keywords it bundles; passing it with any of them is refused, so neither
can be silently ignored. `variables` has no open keyword of its own: a
profile's variables are applied to `ws.runtime.env` when the session
opens (names a shell could not expand are refused when the profile is
built, and values are coerced to `str`). A fork inherits all of it, as
forks have always inherited these settings, and `Profile.of(ws)` reads
it back, with mounts normalized and commands and variables as the
session holds them now (the framework's own commands left out).

```python
profile = Profile(
    python=PythonConfig(host_objects={"db": db}),
    variables={"API_BASE": "http://api.internal"},
    ignore=("*.log",),
)
ws = store.open("chat-42", profile=profile)
child = ws.fork("chat-42.trial")
assert Profile.of(child) == Profile.of(ws)
other = store.open("chat-43", profile=dataclasses.replace(profile, root="/home/agent"))
```

`cache`, `autocommit` and `max_observation` are not part of it: they say
how a session behaves, not what its world holds. Frozen opens
(`store.resolve`, `store.tags.at`, a publication's `open`, which takes
no `root`) take the keywords, not `profile`.

## `nontainer.conversation` — the stored conversation

```python
@dataclass(frozen=True)
class Index:
    harness: str                  # "agno", "agex": who can read the record and runs
    session: str | None           # the session it belongs to; a fork rebinds it
    runs: tuple[str, ...] = ()    # run ids, in order
    forked_from: str | None = None
    legacy: bool = False          # read from the old __agno__/ plane (not stored)

read_index(kv) -> Index | None            # index_of(ws), index_at(provider, commit)
read_record(kv, index=None) -> Any        # the harness's own session record (a copy)
read_runs(kv, run_ids, index=None) -> dict[str, Any]   # by id, one batched read
write(kv, index, *, record=..., runs=None, drop=())     # staged; migrates an old plane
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

TraceCommit(id, tool, added=(), modified=(), removed=())   # paths relative to the root
run_ranges(runs, infos) -> dict[str, range]   # each run's commits, by position in infos (oldest first)

Trace(runs, *, session, commit, harness, changes=None, since=None, new=())
    # changes: {run id: [TraceCommit, ...]}, a run not named reads "not known"
    # since: a ref, printed as given; new: the run ids index.md marks with +
    .paths() -> list[str]               # README.md, index.md, system/<hash>.md, runs/<NNN>-<id>/...
    .read(path) -> str                  # rendered on read; FileNotFoundError for any other path
    .files() -> dict[str, str]
```

The design is [curation's](curation.md#traces-as-files). A source
parses one stored run, in its harness's format, into the neutral shape,
doing no I/O; `Trace` renders every file from that shape, so a trace
reads the same whichever harness wrote it. Token counts are kept as the
harness recorded them and never summed, since providers disagree on
what input and output include. `runs` are in the conversation index's
order, and a run's ordinal is its position from 1.

A store maps harness names to sources (`Store(traces=...)`), and
`ws.files.attach(ref, at, trace=True)` mounts the conversation at a
commit as these files ([above](#versioning-gated-by-wscaps)).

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
copy(value)                     # a copy no route reaches the original through
find_live(value) -> str | None  # where a value holds a live object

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
shared across the specs, so values
made there encode and decode into the writer's own classes. What a shape
leaves behind is behaviour: methods, validators, and fields the class
sets itself (`init=False`), which run when the writer decodes a value.
The classes `load_specs` builds are shapes (`values.is_shape(cls)`):
loading the same types into the same `module` again gives the same
classes while any of them is in use (and they are let go with the
last), and they pickle as the data they were built from, since no
module holds them. So they work as `PythonConfig.classes` and as the
types of `HostObject(type=)` data on every rung: a worker process or a
dud machine builds them again from that data.
A live type, two different types under one name, or a name the reader
would refuse (a keyword, say), is `Unsupported` when written. Reading back evaluates nothing: every name must be an
identifier, every node a kind a spec has, nesting is bounded, and
anything else is `Malformed`.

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
ws.turn(run_id=None, *, resume=False, inbox=None, harness=None, sources=()) -> Turn
ws.turns.begin(...) -> Turn          # the same, spelled for hook-based loops
ws.turns.current -> Turn | None      # the turn open now

with ws.turn(run_id, inbox=inbox, harness="mine") as turn:   # or async with
    ...                                  # the loop: model calls, tool calls
    turn.complete(body=run)              # or leave the block normally
turn.bind(run_id)                        # once, for a loop that mints the id
turn.deliver(result) -> (text, notes)    # a tool result with its queued notes
await turn.adeliver(result)              # the same, awaiting on_delivered
turn.collect() -> list[Note]             # the notes alone, for a non-text result
turn.opening() -> str | None             # a WOKEN turn's first message: what is
                                         # waiting, rendered; None when nothing is
await turn.aopening()                    # the same, awaiting on_delivered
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
2. settles the inbox's delivered notes;
3. lands **one** commit with everything the turn left staged, stamped
   `{"tool": "turn", "runs": {run_id: status}}`, plus `"message"` when
   one is given. Nothing commits when nothing changed.

Notes reach the model on tool results: call `turn.deliver(result)` on
each one before the model sees it, and it appends what is queued in the
inbox, then whatever each of `sources` adds (pass
`lambda inbox: nontainer.sessions.answer_notes(helper, inbox)` for the
answers of a helper built without an inbox; one built with
`inbox=` puts them in the inbox itself). The notes are delivered, not settled,
until the turn ends; notes that cannot be appended stay queued for the
next result. The inbox's `on_delivered` hears of each delivery.

A turn started for its delegates' answers or a queued note, rather than
by a prompt, opens with `turn.opening()`: the notes are delivered from
there as `deliver` delivers them, settle with the turn, and go back to
the queue if they cannot be rendered.

Leaving the `with` block normally completes the turn; a
`CancelledError` cancels it and any other exception fails it, and the
exception goes on. A block that ended the turn itself is left alone.
`ws.turn(run_id, resume=True)` continues an interrupted run in place,
which the conversation must hold. A cancelled or failed run should be
kept with a closing note, in the harness's own format, before the end;
for agno that is `finish_turn` (see the agno adapter below). Tool calls
still commit per call under `commit="call"`; while a turn is open, the
agno db and `tk.end_turn` leave the run's commit to it.

```python
RunStatus = Literal["completed", "cancelled", "interrupted", "failed"]

RunStarted(run_id)                         # first, always
TextDelta(text), ThinkingDelta(text)       # streamed model output
ToolStarted(call_id, name, args)
Delivered(notes: tuple[DeliveredNote, ...])  # before the result it rode on
ToolEnded(call_id, name, result, is_error)
Usage(input_tokens, cached_tokens)
Compacted(through, runs, first, summary, tokens_before, tokens_after)
RunEnded(status: RunStatus, message)       # last, always

DeliveredNote(id, text, kind, label, job, answer)  # answer: a delegate's Answer
DeliveredNote.of(note), Compacted.of(fold)  # from an inbox Note, a compaction Fold

TurnEvent = Union[...]                     # the nine above
event_from_dict(data) -> TurnEvent         # the reverse of dataclasses.asdict
```

One vocabulary for what a turn streams, whatever loop produced it.
Each event is a frozen, keyword-only dataclass whose `kind` is its
class name (`RunStarted(run_id="r1")`). A
harness that owns its loop yields them directly; the agno adapter's
conformance harness maps agno's run events onto them. What each status
means, and the harness corpus that checks a harness against the
contract (`nontainer.conformance`: tiers 0–5, `AgnoHarness`, and
delegation through `nontainer.adapters.corpus_delegates`), are in
[extending.md](extending.md#a-harness--the-loop-that-drives-a-session).

## `PythonConfig`

```python
@dataclass(frozen=True)
class PythonConfig:
    modules: Sequence[ModuleType | ModuleGrant | Sequence[...]] = ()
    stdlib: bool = True                     # curated safe-stdlib set
    host_objects: Mapping[str, Any | HostObject] = {}   # read-only once built
    network: bool = False
    isolation: "none" | "process" | "kernel" = "none"
    timeout: float = 30.0
    tick_limit: int = 50_000_000
    memory_limit_mb: int | None = None
    echo: "none" | "last" | "all" = "last"  # bare-final-expr display in run_python
    warm_view_workers: int = 1                   # resident app-handler workers
    preload_grants: bool = False            # share granted modules via the broker
    policy: sandtrap.Policy | None = None   # bypass the sugar entirely
    worker_setup: WorkerSetup | None = None # run on every worker before it serves
    classes: Sequence[type] = ()            # bound by name in every run
```

- `stdlib=True` (default) grants the curated safe-stdlib set
  (`nontainer.presets.STDLIB`): math/statistics/decimal/fractions,
  random (minus global seed/state), collections/itertools,
  heapq/bisect, narrow functools (`partial`, `reduce`, `lru_cache`,
  `cache`), narrow types (`SimpleNamespace`, `MappingProxyType` — the
  rest of that module is the interpreter's own machinery), narrow
  dataclasses (`dataclass`, `field`, `fields`, `asdict`, `astuple`,
  `replace`, `is_dataclass`, `InitVar`, `KW_ONLY`, `MISSING`,
  `FrozenInstanceError`; `make_dataclass` is excluded because it execs
  source built from field names given as strings),
  datetime/time/calendar/zoneinfo, re/string/textwrap,
  difflib, narrow shlex (`quote`, `join`),
  json/csv/struct/base64/binascii/uuid/hashlib, pprint/traceback
  formatters, the annotation half of typing (`Any`, `Optional`,
  `Union`, `Literal`, `Protocol`, `TypedDict`, `NamedTuple`, `cast`,
  the container aliases, …; `get_type_hints` and `ForwardRef` are
  excluded because they `eval` string annotations host-side),
  `unittest.mock` (the public API; `unittest` itself exposes nothing
  else),
  io, VFS-routed os/os.path/pathlib/glob/fnmatch, and
  gzip/zipfile/tarfile. `stdlib=False` for a truly bare cell.
- `pickle` is intentionally excluded: deserialization executes
  attacker-selected reducers outside the sandbox's normal call gating,
  and serialization can invoke object reduction hooks. Trusted
  embedders can still opt in explicitly with
  `modules=[ModuleGrant(pickle)]`; do not do so for agent-controlled
  data.
- `numbers` and `collections.abc` are intentionally excluded:
  `ABCMeta.register` mutates process-global type registries, and module
  member filters do not currently constrain attributes reached through
  an ABC class returned by the module.
- `modules` extends the stdlib set and flattens one level of nesting,
  so preset grant lists splice in directly:
  `modules=[dataframes(), plotting(), my_module]`. Explicit grants
  for a stdlib module override its stdlib-set registration.
- `ModuleGrant(module, network=False, host_fs=False, include="*",
  exclude=("_*", "*._*"), recursive=False, name=None)` — per-module
  passthroughs and member patterns (sandtrap semantics). `host_fs`
  lets a library's own code manage real-fs state (download caches,
  temp files); it is NOT how you share data with the agent (that's
  `Mount`). `name` is for submodules reached as attributes
  (`ModuleGrant(os.path, name="os.path")`). Filters propagate through
  `recursive=True` to submodules, and dotted patterns match qualified
  names (`"DataFrame.eval"`, `"pandas.core*"`) — sandtrap ≥ 0.2.2
  semantics.
- `HostObject(obj, type=None, stub=None)` is a `host_objects` entry that says
  more than the object. With `type`, `obj` is data of that type, sent
  into the sandbox by value on every rung: in-process each run gets its
  own copy (`nontainer.values.copy`), and under process isolation and
  on dud a pickled copy (host to sandbox, the trusted direction), its
  record and enum classes imported there or rebuilt from their module's
  source. Either way a change to it lasts only the run, and never
  reaches the host's object. The value is checked against the type when
  the entry is made (`nontainer.values`, strictly), and a type with a
  live part is refused. Without `type` or `stub`, the entry is the
  object itself. Passing both is refused (`TypeError`), and `stub` must
  be a class.
- With `stub`, `obj` is a live object that code calls through a class
  of the embedder's that runs in the sandbox, built there on every rung
  as `stub(remote)`. `remote.<method>(...)` calls `obj`'s method of that
  name, typed by its annotations (`nontainer.remote`): an argument that
  doesn't fit raises `TypeError` at the call
  (`ledger.add(): at row.score: expected int, got str '9'`), and one
  that does reaches `obj` built afresh as its declared type, on every
  rung: encoded (`nontainer.values.encode`) and decoded by that type,
  in-process too, so a subclass passed in arrives as the type itself
  and the host never unpickles what the sandbox sent. Off in-process the
  sandbox encodes and the host decodes, and a refusal comes back as data,
  raised where the call was made. An encoding can't tell a list from a
  tuple, or a dict with a record's fields from the record, so either is
  accepted for the other, on every rung. The result comes back by
  value. A parameter without an annotation is `Any`, which off
  in-process means plain data, and one call's arguments are capped at
  6 MiB encoded there. The stub's own code runs in the sandbox, so it
  can end the run by raising a `BaseException` of its own, as a task's
  `success` does, and a stub that can't be built is one that raises
  `RuntimeError` saying why when code uses it:

  ```python
  class Ledger:                      # on the host
      def add(self, row: Row) -> int: ...
      def report(self, value: Report) -> None: ...

  class LedgerStub:                  # in the sandbox
      def __init__(self, remote):
          self._remote = remote
      def add(self, row):
          return self._remote.add(row)
      def finish(self, report):
          self._remote.report(report)
          raise Done                 # a BaseException: the run ends here

  PythonConfig(classes=(Row, Report),
               host_objects={"ledger": HostObject(Ledger(), stub=LedgerStub)})
  ```

  Under process isolation the worker imports the stub by its qualified
  name, and on dud the guest imports it or rebuilds its module from
  source, so a stub defined inside a function or in `__main__` is
  refused at open there, as is a type with a live part in any of the
  object's signatures.
- A host object's calls don't count against `timeout`, on every rung:
  the timeout bounds the code, not the host it calls. A stub's own
  methods are the code's and stay on the clock; only its calls through
  `remote` are the host's (in-process, not one handed a live argument).
  The tick limit still counts the code, and cancelling the turn still
  stops a script that waits.
- A stub's host half runs as host code on every rung. In-process that
  means the context the run was started from, the embedder's, so the
  host object's own network calls, files and scheduled work are the
  host's, as they are in the host half elsewhere. A call that hands
  over a live argument (possible only in-process) stays in the
  sandbox's context, since sandbox code it holds, a generator say,
  would otherwise run unconfined. A plain host object, without `stub`,
  is called directly by code in-process and runs in the sandbox's
  context: its network is refused and its files are the sandbox's.
  Give it a stub to have it run as host code.
- `HostObject(factory=..., type=None, stub=None)` takes the place of
  `obj` for an object each world needs its own of: the host half of
  something that has to know which session called it. `factory(ws)` is
  called as each world opens, forks included, and what it returns is
  that world's object, under the same `type` or `stub` and checked as
  any entry is. The world is still opening when it's called (its
  runtime isn't built yet), so the object keeps it and uses it from its
  own calls. A factory that raises fails the open. `Profile.of(ws)` and
  a fork carry the factory, not the object, so each world makes its
  own; `ws.runtime.python_config` holds what this world made.

  ```python
  PythonConfig(host_objects={
      "agex": HostObject(factory=lambda ws: Tasks(agent, ws), stub=TasksStub),
  })
  ```
- `classes` are bound by name in every run and importable from `host`:
  the types agent code builds values of. In-process they are registered
  with the policy; under process isolation the worker imports them by
  qualified name; on dud the guest imports them or rebuilds their module
  from its source, so that module should need nothing the guest lacks.
  A class defined inside a function or in `__main__` can't be named from
  another process, and is refused at open under isolation and on dud.
  Every entry must be a class, and the names must be unique and must
  not be a host object's, `host` or `cache` (`ValueError` at
  construction), since code names them.
- `host_objects` is read-only once the config is built: each executor
  takes its set when it opens, so an object added later would reach
  in-process code and nowhere else. A different set is a different
  config, `dataclasses.replace(python, host_objects={...})`, for a
  workspace opened (or forked) with it.
- `host_objects` are bound into the program the executor runs — the
  top-level `run_python` code, and an app handler — and also arrive as a
  synthetic `host` module: `from host import db` resolves at the top
  level, in a handler, and in a workspace module the program imports,
  which the bare name does not reach. One spelling that works
  everywhere, with the bare names as sugar where the code is a REPL.
  `cache` rides the module too, as the view's own — the read-only one
  under a GET handler.

  The module is rebuilt per execution, because the objects it carries
  differ per call, and it takes no writes: an attribute set on it would
  be a channel from one execution to the next. A module that wants to be
  patchable does `import host` and reads `host.db` at the call site —
  `from host import db` binds at import time, so patching `host.db`
  afterwards changes nothing the module reads. `patch.object(host, ...)`
  is refused for the same read-only reason; patch the name your own
  module reads.

  `host` is reserved. A host object or a module grant under that name is
  refused at construction, and a workspace `host.py` (or `host/`) comes
  back as an execution error naming the rule — `import host` resolves
  the injected objects ahead of the workspace tree, so the file would
  never run and nothing would say why.
- Kernel caveat: with `isolation="kernel"`, ANY network/host-fs grant
  disables that kernel restriction for the whole worker (seccomp/
  Landlock are monotonic). nontainer emits a `RuntimeWarning` at
  construction when this happens.
- `memory_limit_mb` (process/kernel only) bounds how far the worker's
  memory may grow during one execution, enforced by the kernel on Linux.
  With `isolation="none"` it is refused at construction
  (`NotSupportedError`): sandtrap sets the limit on the process the code
  runs in, which in-process is the host, so it would cap the host and
  every thread in it. A `policy` with a `memory_limit` is refused the
  same way. It bounds the worker only, not what an execution costs
  host-side: cache values and files the code writes, the host's copy of
  the result, the shell, or `ui` rendering. On macOS it is enforced only
  at sandtrap's checkpoints, which is not reliable.
- `warm_view_workers` (process/kernel only) caps the resident workers kept
  for `exec_python(view=...)` calls — in practice, apps' handler
  dispatch (the live preview, `test_app`, published-app requests).
  `run_python` and plain `exec_python` are unaffected: they run in the
  session sandbox, whose worker starts with the first execution (or
  `ws.runtime.warm()`) and is held for the workspace's life.

  It is a **latency optimization, not a safety mechanism**. What it
  buys is worker start, which a worker pays by re-importing the granted
  stack rather than inheriting it: little on a stdlib policy, many times
  that in time and memory with pandas/numpy/plotly granted.

  The default of `1` keeps the app-iteration loop warm (edit,
  `test_app`, preview — essentially sequential) while holding one
  worker. Raise it for genuinely concurrent serving. Past the cap,
  requests fall back to a per-call sandbox rather than queueing, so
  too-low costs latency while too-high costs memory.

  Two numbers, worth not conflating: **peak** workers during a burst is
  set by concurrency, not by this cap — N concurrent calls means N
  workers alive at once either way. **Resident** workers afterwards is
  `min(N, warm_view_workers)`, because transients are reaped when their
  call ends while pooled ones are kept. Left alone, residency only rises
  toward the cap, so the cap is a floor you fill and keep paying for
  (per distinct view, per workspace), not a ceiling you retreat from.
  [`ws.runtime.reap_idle(max_age)`](#runtime-wsruntime) is how it
  drains: the embedder calls it on a timer and idle workers past
  `max_age` are closed.

  `0` gives every call a pristine worker, and is the only setting with
  clean process-state semantics: any pool >0 means `sys.modules` and
  module globals outlive the request that touched them, shared between
  handlers of one app.
- `preload_grants` (process/kernel only) imports your granted modules once
  into sandtrap's forkserver broker, so every worker inherits them
  copy-on-write instead of importing its own copy. It is the big lever on
  worker cost and moves both numbers at once — with a heavy stack granted,
  a worker starts many times faster and holds a fraction of the memory. It applies to
  **every** worker including the session worker each workspace holds from its
  first execution on, so across many open workspaces it moves more memory than
  `warm_view_workers` does.

  Off by default because preloading runs your grants' *import-time code in
  the broker*: a module that starts a background thread on import leaves the
  broker multi-threaded, and a worker forked from it can inherit a lock held
  by that thread — the exact hang the forkserver default prevents. Your
  grants are yours to vouch for; the stdlib and data-stack presets are fine.
- `worker_setup` (process/kernel only) runs embedder code on each worker
  before any execution reaches it: the session worker, every view worker,
  pooled or transient, and each replacement after `reap_idle` or a crash.
  It is how a host prepares what lives in a worker (a granted library's
  metadata, a client it caches) without the broker, where `preload_grants`
  would put it and where threads and live connections must not be, and
  without prefixing every call's source:

  ```python
  PythonConfig(
      modules=[ModuleGrant(client_lib, host_fs=True)],
      isolation="process",
      worker_setup=WorkerSetup(
          "import client_lib\nclient_lib.load_metadata()",
          timeout=60.0,          # its own budget; None takes `timeout`
          admit=limiter.slot,    # optional: (SetupEvent) -> context manager
      ),
  )
  ```

  The source is compiled when the `WorkerSetup` is built and runs as
  sandboxed code under the workspace's own policy, with the namespace and
  `host` module an execution on that worker gets; its output is discarded.
  Its `timeout` is its own, so a slow setup needs no different `ViewSpec`
  and lands in the same pool. `admit`, if given, is called with a
  `SetupEvent(worker="session" | "view", view, pooled, generation)` and
  returns a context manager entered before the setup and exited after it
  however it ends, so a host can admit setups through the limiter it
  already runs. `interrupt()` cancels a setup like any execution.

  A setup that raises or runs past its budget fails the start: the worker
  is killed, the call that needed it (or `rt.warm`) raises
  `WorkerSetupError`, and the next call starts a fresh worker and runs the
  setup again. A worker the setup did not finish on never serves a call.
  `isolation="none"` refuses it at open (there is no worker, and the setup
  would change the host's own modules), and so does `DudExecutor`, whose
  guests have no start hook. A transient worker pays for the setup on
  every call it serves, since it serves one, so a slow setup is a reason
  to raise `warm_view_workers` and to `rt.warm(view)` ahead of traffic.

  **It is process-wide, not per-workspace.** The preload list is read once,
  when the broker starts, so the first workspace to start a worker decides
  for the process. Later workspaces still work — their modules are imported
  per worker — and sandtrap emits a `RuntimeWarning` naming what won't be
  inherited. Set it uniformly across the workspaces you build.
- `Mount(path, readonly=True)` — a real directory in the workspace
  tree, visible to both tools, NOT versioned/forked.
- `Mount(fs=obj)` — a filesystem object in place of the directory:
  content that isn't on local disk, such as a document store fetched
  as the agent reads it. It needs the monkeyfs reads `exists`, `isdir`,
  `isfile`, `list`, `read` and `stat` (`MOUNT_FS_METHODS`); `getsize`,
  `islink` and `glob` are derived from those when it has none of its
  own, and are used when it does. It is handed paths under its own root (at
  `/workspace/docs`, `/workspace/docs/a.md` reaches it as `/a.md`).
  Always read-only. Nothing but the agent's own reads reach it:
  commits, ws-git and forks read none of it. The workspace borrows the
  object: a fork shares it, so it must take calls from more than one
  session and thread, and `close()` leaves it open. Under
  `isolation="process"` the worker's reads come back to it on the host,
  so a client and its credentials stay there. An executor that copies
  the tree into a machine of its own (`copies_tree`, `DudExecutor`)
  refuses it, since the copy would read all of it.

## Skills (`nontainer.skills`)

Claude-Code-compatible skills: `<root>/skills/<name>/SKILL.md` with a
`name`/`description` frontmatter, plus any reference files beside it.
The agno toolkit appends a catalog of them to its instructions;
reading one needs no tool beyond the terminal.

```python
skills.mounts(*sources, root="/workspace") -> dict[str, Mount]
skills.mounts_from_modules(python_or_modules, root="/workspace") -> dict[str, Mount]
skills.discover(module)               # a package's skill directories
skills.catalog(ws)                    # the instructions' skills primer
```

**Two kinds.** The agent's *own* skills are ordinary workspace files
it writes: they version, fork and rewind with the session, and it can
improve one like any other file. An embedder's or a library's skills,
which are never the agent's to change, arrive *mounted*: a read-only
view of a directory on the host.

```python
ws = store.open("chat", mounts=skills.mounts(STARTER_SKILLS_DIR))

python = PythonConfig(modules=[mylib, dataframes()])
ws = store.open("chat", python=python, mounts=skills.mounts_from_modules(python))
```

`mounts` takes directories of skills (or single skill directories) and
returns one read-only `Mount` per skill at `<root>/skills/<name>`,
named by its frontmatter `name` or else its directory's. A name of
dots alone is refused, and leading dots are dropped.
`mounts_from_modules` does the same for every granted module whose
package ships `<pkg>/skills/<name>/SKILL.md`: it takes a
`PythonConfig` or its `modules` list, looks at each package once, and
skips a package whose skills have no directory on disk (one imported
from a zip). Both raise `ValueError` for two skills with one name.

Mounts are not versioned, so ws-git never lists a mounted skill and no
commit, fork point or publication copies one; a fork sees the same
directory. That is the point: a skill the framework copied into the
tree would read in `ws-git status` as work the agent never did. The
catalog lists mounted skills beside the agent's own. An agent that
wants to adapt a mounted skill copies it under a new name.

## Presets (`nontainer.presets`)

Curated grant lists for the heavy libraries, with agex's accumulated
exclude lists (global RNG state, memory-mapped host files, display
calls). Presets run at config-construction time — host level — which
is when their environment side effects must happen.

```python
from nontainer.presets import dataframes, plotting

PythonConfig(modules=[dataframes(), plotting()])

STDLIB                    # the stdlib=True grant tuple, reusable
dataframes()              # numpy + pandas (ImportError if missing), and
                          # pyarrow when installed, its file I/O routed
plotting(plotly=None)     # matplotlib: Agg-pinned + font cache warmed
                          # plotly: None=if installed, True=required, False=skip
```

**pyarrow's file I/O stays in the workspace.** pyarrow opens a path in
C++, beneath the VFS's patches, so without help a path handed to it —
by agent code, or by pandas, which since 3.1 hands parquet paths
straight to pyarrow — would read and write the host's disk. With
pyarrow installed, `dataframes()` routes that I/O through a pyarrow
filesystem over the workspace: parquet (pandas' too), datasets, csv,
json, feather, ipc, orc, `input_stream`/`output_stream`, `OSFile`,
`memory_map` for reading, and `pyarrow.fs.LocalFileSystem()`, which
returns the workspace's filesystem; a `file://` URI, as a path or as a
filesystem (`filesystem="file:///data"`, `FileSystem.from_uri`), is a
workspace path too. A writable memory map has no
workspace equivalent and is refused with a reason; a URI with a scheme
(`s3://`) is left to pyarrow. The rule is the one Python's `open()`
follows: I/O goes where `open()` would go at that moment. Host code is
untouched, and so is a module granted the host's filesystem
(`ModuleGrant(host_fs=True)`), whose calls keep pyarrow's native I/O.
The routing is installed when the preset runs, and in each worker as it
re-imports the preset's grants; a pyarrow grant made without the preset
is not routed. pyarrow calls the filesystem from its own threads, so the
workspace sees one of those operations at a time; I/O runs at Python's
speed, not C++'s.

**`nontainer.executor.flatten_grants(cfg) -> list[ModuleGrant]`** is
the other direction: a whole `PythonConfig` read the way the thing
registering the grants reads it — the stdlib set first when enabled,
then the config's own entries, preset lists flattened one level and
bare modules wrapped, with a later grant of the same name winning. Ask
it rather than re-deriving the rules; that is how a tool primer naming
the importable modules stays true to what the sandbox actually allows.

## Providers (`nontainer.providers`)

Which substrate a store uses is `backend=` on `Store` /
`nontainer.workspace`, or a `provider_factory` for one of your own.
Two ship:

| backend | what it is | pick it for |
|---|---|---|
| `kvgit` (default) | one shared store, a branch per session | fork, undo, history, merge, tags |
| `agentfs` | one SQLite file per session ([Turso AgentFS](https://github.com/tursodatabase/agentfs)), the `[agentfs]` extra | the one-file-artifact and SQL-audit story |

They declare what they can do rather than pretending equivalence, and
`ws.caps` is that declaration:

| | versioned | staging | cheap_fork | merge | land | tags | sql_audit |
|---|---|---|---|---|---|---|---|
| Kvgit | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ |
| AgentFS | ❌ (spike) | ❌ | ❌ | ❌ | ❌ | ❌ | ✅ |

A verb a backend lacks raises `NotSupportedError` naming the
capability, so a narrower substrate is a smaller surface rather than a
worse emulation. `caps.merge` gates more than `merge`: the `apply`
primitive behind `ws.index.apply` and ws-git's `revert` and
`cherry-pick` needs it too.

`codecs="scientific"` on kvgit enables numpy/pandas chunk dedup
(requires `kvgit[scientific]`).

Writing a provider of your own — the protocol, the two commit
primitives, the read views, each bundled provider's constructor and
`delete` — is in [extending.md](extending.md).

## Delegation (`nontainer.sessions`)

Delegating to a subagent is a fork, and the helper, the `Job` /
`Answer` records, the `SessionRunner` seam and the `sessions` tool are
in [sessions.md](sessions.md). The surface:

```python
Sessions(ws, runner, *, budget=None, max_workers=4, chain=(),
         on_answer=None,            # (name, answer) once each lands; settable
         loop=None,                 # an async runner's loop; default: the one
                                    # the helper is built in
         ledger=None,               # store.ledger(ws.session): jobs that outlive
                                    # the helper; default in memory
         beat_every=30, orphan_after=300,   # a shared ledger's leases
         inbox=None)                # answers put there as notes as they land
helper.ask(task, *, name=None, paths=None, inherit=None, fork_from=None,
           resume=None, wait=False, budget=None,
           runner=None) -> Job | Answer   # runner: this job's, not the helper's
await helper.aask(task, ...) -> Job | Answer
helper.list() -> list[Job]; helper.result(name) -> Answer   # JobRunning while it runs
helper.take() -> list[tuple[str, Answer]]   # landed and uncollected, once each
helper.outstanding() -> list[str]           # running, or answered and uncollected
helper.wait(timeout=None) -> list[str]      # names with an answer waiting
await helper.await_ready(timeout=None) -> list[str]
async for name, answer in helper.answers(): ...   # each as it lands, until closed
helper.cancel(name) -> Job   # answer discarded; an async run is stopped too
helper.keep(name); helper.base(name); helper.sweep(idle, *, min_age=3600)
helper.ledger -> LedgerStore # where its jobs are kept
helper.closed -> bool        # close() has begun; waits on it end at once
helper.close(); await helper.aclose()
Sessions.of(ws) -> Sessions | None    # the helper open over ws, the latest built

until_settled(run_turn, sessions=None, inbox=None, *, prompt,
              max_wakes=10, poll=0.5) -> Settled
await auntil_settled(...)                   # run_turn awaited
Settled(reply, wakes=0, unread=(), notes=0) # .text names the unread delegates
answer_notes(helper, inbox) -> list[Note]   # landed answers as delivered notes;
                                            # none for a helper with an inbox
```

An async runner (`run` is `async def`, typed `AsyncSessionRunner`) runs
on `loop`, `max_workers` at a time, and landing its answer runs on a
thread; `close()` on that loop with runs in flight is refused (`aclose`
awaits them). `ask(runner=)` runs one job on a runner of its own, sync
or async, on a helper whose runner is another: a task's typed call on
a helper driving another harness's delegates, say. An async one runs on
the helper's loop, the `loop=` it was built with, or the loop the ask
is made from.
`until_settled` runs a delegate's turns (`run_turn(None)` is a woken
turn, opened with `turn.opening()`) until neither its own delegates nor
a note in its inbox is outstanding, within `max_wakes` or until the
helper closes. It is built on the [wake policy](#the-wake-policy), with
`max_wakes` as a budget no note refills.

<a id="the-wake-policy"></a>
### The wake policy (`nontainer.wake`)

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

## Errors (`nontainer`)

Every error class nontainer defines is a `WorkspaceError`, so one
`except` clause holds the package, with one exception: `nontainer.values`'
own are the standard library's kinds (see [above](#nontainervalues--typed-values-across-a-boundary)),
and arguments that don't fit a constructor (`HostObject`,
`PythonConfig`, `Profile`) raise `TypeError` / `ValueError`.

`WorkspaceError` (base) · `NotSupportedError` (capability missing) ·
`WorkerSetupError` (`PythonConfig.worker_setup` failed on a new worker) ·
`SessionIdError` · `CommitNotFoundError` · `BookkeepingLost` ·
`SessionsError` (no such job, or an ask refused) · `JobRunning` (not yet) ·
`TurnInProgress` (a turn is already open on this workspace) ·
`BranchExpired` (the job's branch was swept) · `LegacyLayoutError` (a
head written before monkeyfs 0.1.10, which `store.migrate_layout`
converts) · `LegacyDiskStoreError` (a disk store written by 0.16 or
earlier, which `python -m nontainer.store_upgrade` moves) · `HeadMoved` (`ws.land(expect_head=)` found the session
elsewhere) · `LandConflict` (a land's change and the session changed
the same file or cache key differently) · `ChangesTooLarge`
(`store.changes` measured a change past `max_entries` or `max_bytes`) ·
`CacheError` (a cache
write that cannot complete — also a `ValueError`) · `HarvestLost` (a
remote executor lost its guest between a successful exec and the write
harvest, so the call is torn rather than absent — also a
`RuntimeError`).

## Adapters

### The shared toolset (`nontainer.adapters.tools`)

```python
Toolset(
    workspace: Workspace,
    *,
    tools: "auto" | "terminal" | "split" = "auto",
    apps: AppRuntime | None = None,     # adds test_app
    sessions: SessionRunner | Sessions | None = None,  # adds sessions
    terminal_primer: str | None = None,
    python_primer: str | None = None,
    vision: bool = True,                # False: no view_image, test_app screenshots as paths
)
toolset.tools() -> list[Tool]           # the set, in a stable order
toolset.description(name) -> str
toolset.terminal(command) -> ToolOutput # and file_write, file_edit, view_image,
                                        # run_python, test_app, sessions_action
toolset.lock                            # the fence every call takes (not sessions)
toolset.split, toolset.sessions         # run_python on its own? the delegation helper

@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: Mapping[str, Any]       # JSON Schema for the arguments
    call: Callable[..., ToolOutput]
    async def acall(self, **arguments) -> ToolOutput   # on a worker thread

@dataclass(frozen=True)
class ToolOutput:
    text: str                           # what the model reads
    images: tuple[ToolImage, ...] = ()  # ToolImage(data, format, source)
    written: str | None = None          # the path file_write wrote
    is_error: bool = False              # the call did not do what it was asked
```

The workspace tools, defined once: their names, descriptions, argument
schemas, and what a call does and returns. The agno and MCP adapters
are built on it, and so is any other harness: a loop that takes JSON
Schemas reads `Tool.parameters` and calls `Tool.call` (or `acall` from
an event loop). agno and FastMCP derive a tool's schema from a Python
signature, so each of those adapters keeps a thin typed wrapper per
tool and maps a `ToolOutput` onto its own result shape; a test holds
the toolset's schemas equal to the ones agno derives.

`is_error` is for a harness that marks failed calls (an event stream, a
transcript): a failed edit, an unreadable image, a command that exited
non-zero, python that raised, a `test_app` run that was refused, could
not load the app, or had a check fail (`not result.ok`). The model
learns the same from `text`.

`run_python`'s description here does not teach the `ui = {...}`
convention, because that note promises the artifacts display beside the
reply, which only a host that renders them can keep. The agno toolkit
appends `PYTHON_UI_NOTE`; a host that renders artifacts should too. The
result reports the artifacts a call saved either way.

`render.toolkit_instructions(ws, *, split, turn_commits)` is the
standing guidance for a harness that keeps one system prompt: the
one-call-per-turn convention, how the session commits, and the skills
catalog. The agno toolkit's `instructions` are exactly this.

### agno (`nontainer.adapters.agno`, `[agno]` extra)

```python
WorkspaceTools(
    workspace: Workspace,
    *,
    tools: "auto" | "terminal" | "split" = "auto",
    apps: AppRuntime | None = None,     # adds the test_app tool
    sessions: SessionRunner | Sessions | None = None,  # adds the sessions tool
    commit: "call" | "turn" = "call",
    session_db: KvgitSessionDb | KvgitStoreDb | None = None,  # conversation in the branch
    inbox: Inbox | None = None,         # mid-run notes; tk.inbox otherwise
    terminal_primer: str | None = None, # host guidance → terminal tool
    python_primer: str | None = None,   # host guidance → run_python tool
    vision: bool = True,                # False: no view_image; test_app
                                        # screenshots come back as paths
    **toolkit_kwargs,
)
# commit="turn": one commit per agent turn (the agex model) — wire
# tk.end_turn into Agent(post_hooks=[...]). Crash mid-turn can lose
# the turn's staged work; "call" trades chattier history for max
# durability. Workspace.autocommit is also publicly settable.
# session_db: the db over this same workspace (see below). Naming it
# makes end_turn a no-op — the db commits the turn instead; so does an
# open ws.turn, whose end commits.
```

`"auto"`: plain python env → one `terminal` tool; cache, host objects
or `classes` → split `terminal` + `run_python`. Parallel tool calls
serialize safely (agno `arun()` runs sync tools concurrently on
threads; the workspace's internal lock enforces single-writer, and
the adapter's own lock fences its surrounding work). With `apps=`, `test_app`
returns `ToolResult(content=..., images=[...])` — screenshots as real
images for vision models.

**Primers** append embedder guidance to a tool's description — the
place to tell the agent about conventions the core can't infer (e.g.
"`db` is a SQLite store injected via host_objects — use it, not
`cache`, for shared state"). Strict 1-to-1 with the exposed tools:
`terminal_primer` → the `terminal` tool, `python_primer` → the
`run_python` tool. In terminal-only mode there is no `run_python`
tool, so a `python_primer` lands in the `terminal` tool's `python`
section (and warns). Same params on `build_server`.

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

**Two hook spellings** because agno has two chains: the sync one skips
a coroutine hook with a warning, and the async one hands a hook a
coroutine `next_func` that a sync hook cannot drive. Match the hook to
the **tool entrypoints**, not to `run()` versus `arun()`. agno picks
the execution path per tool call: a sync entrypoint runs in a thread
via `asyncio.to_thread` *unless* one of the tool hooks is a coroutine
function, in which case the whole call runs inline on the event loop.
So `tk.deliver` is right whenever the tools are sync — which is every
tool `WorkspaceTools` registers — under `arun()` as much as under
`run()`; binding `tk.adeliver` there would hold the event loop for the
length of every tool call, so a cancel could not reach the run and
nothing else on the loop would move. `tk.adeliver` exists for an
embedder that registers its own **async** tools beside the toolkit —
and then it goes on those tools, never on the agent. An agent-level
`tool_hooks` REPLACES every function's own hooks rather than adding to
them, so mixed tools bind per function and leave the agent's list
unset:

```python
tk = WorkspaceTools(ws)
for fn in tk.functions.values():          # the toolkit's tools are sync
    fn.tool_hooks = [tk.deliver]

@tool(tool_hooks=[tk.adeliver])           # an embedder's async tool
async def fetch(url: str) -> str: ...

agent = Agent(model=..., tools=[tk, fetch])   # no tool_hooks= here
```

Both hooks drain the same inbox, so a note rides out with whichever
tool answers next.

**Retry and cancel.** A failed or stopped run is an interrupt, not a
rollback: the workspace keeps what it wrote. agno's run-level retry
(`Agent(retries=N)`) rebuilds the run from the user message and forgets
the failed attempt's tool calls while their files stay, so with a
workspace set `Agent(retries=0)` and put the retries on the model
(`Model.retries`, default 0) to absorb transient provider errors — it
retries one model call and keeps the turn's tool results. `tk.begin_turn` (a pre hook, once per attempt)
re-queues notes delivered on a dropped attempt and warns once when agno
restarts a run. `tk.end_turn` settles the notes — whether or not a
`session_db` owns the commit.

agno's history skips a run whose status is error or cancelled, so the
model forgets a turn whose files are still there. After such a run —
and after any in-place resume, since this marks the run completed —
call `keep_aborted_run(agent.db, session_id, run_id, note)`
(`nontainer.adapters.agno`): it closes the run with `[turn aborted
early: {note} — …]` and marks it completed, on agno 2's inline runs and
agno 3's runs table alike. agno runs no post hook for a **cancelled**
run, so an embedder that keeps a cancelled run's messages (the model
did see the notes) should also call `tk.inbox.settle()` in its cancel
path; otherwise the next turn re-delivers.

**Under a turn**, all of that is the turn's ending. Open one around
each run, bind agno's run id when the stream reveals it, and end it
with `finish_turn`:

```python
from nontainer.adapters.agno import finish_turn, status_of_error

turn = ws.turn(inbox=tk.inbox)
async for ev in agent.arun(prompt, stream=True, stream_events=True):
    turn.bind(ev.run_id)              # once the run has an id
    ...                               # RunCancelled -> "cancelled"; RunError ->
                                      # status_of_error(ev.error_type)
finish_turn(turn, agent.db, session_id, status, message)
```

`status_of_error` reads agno's `RunError.error_type`: a provider error
(`model_provider_error`, `model_rate_limit_error`) is `"interrupted"`,
which `acontinue_run` can resume in place under
`ws.turn(run_id, resume=True)`; anything else is `"failed"`.
`finish_turn` keeps a cancelled or failed run (best-effort, logged when
it cannot) and ends the turn, so the run, the files and the settled
inbox land in one commit stamped with the status — not two commits
stamped with agno's own `CANCELLED`/`ERROR`. The settle no longer
depends on a post hook running, which a streamed run on agno 2.1 never
does.

**A tool call's outcome.** `ToolEnded.is_error` says a call did not
come out as asked: a non-zero exit, python that raised, an edit that
missed. agno's own `tool_call_error` says only that the function
raised, and nontainer's tools never raise, so a harness that streams
agno's events reads the outcome with `tool_failed(ws, ev.tool)` when a
`ToolCallCompleted` arrives: agno's flag, or the outcome the toolkit
logged under the call's id and tool name. Read it as the event arrives,
not later: the log keeps a run's calls until the run is stored, and a
model may reuse a call id in its next reply.

**Refusing a call.** An embedder that turns a call away before it runs
(a capacity limit, a policy) raises from its tool hook instead of
returning text, because returned text is a success in agno's record
and reads as a result to the model. `refuse(ws, reason, message="", *,
retry_after=None)` raises `ToolRefused`, and agno records the call as
failed under its own id, with its started and completed events:

```python
from nontainer.adapters.agno import refuse, tool_outcome, tool_refusal

def gate(function_name, function, arguments):
    if not slots.acquire(blocking=False):
        refuse(ws, "busy", "every sandbox slot is in use", retry_after=30)
    try:
        return function(**arguments)
    finally:
        slots.release()

agent = Agent(model=..., tools=[tk], tool_hooks=[tk.deliver, gate])
```

The model reads `not run: the call was refused before it started (every
sandbox slot is in use); nothing changed, so make the same call again
after 30 seconds`. A model told only that a call failed tends to change
approach rather than wait. agno sets `tool_call_error` on the tool
message, the `ToolExecution` and the stored run, but passes no error
flag on to the provider, so the text is all the model gets. Nor does
`ToolResult.metadata` carry anything: agno never copies it into the
message, the event or the stored run.

`tool_failed` is true for a refused call. `tool_outcome(ws, ev.tool)`
says `"refused"`, `"failed"` or `"ok"`, and `tool_refusal(ws, ev.tool)`
gives back the `ToolRefused` with its `reason`, `message` and
`retry_after`. Read both as the event arrives, as `tool_failed` is.
Only the toolkit's own tools are logged as refused: a refused call of
another tool reaches the model and agno's flag the same way, and reads
as `"failed"`. agno hands a tool hook no `FunctionCall`, so `refuse`
finds the call on the stack and must run inside it, in a tool hook or
the tool itself. agno's traceback for a refusal is dropped from its
log, and its one-line warning stays.

With `sessions=` wired, every delegate answer that has landed is taken
at the same delivery point (`Sessions.take()`) and arrives as a
`mechanism` note — mid-turn instead of on the next one.

**The artifacts note (`run_python`).** The `ui = {...}` convention
materializes namespace values into `/ui/` files (spec formats > pixels >
html), then appends a single model-facing line to the tool result:

```
[ui artifacts: name -> /ui/name.plotly.json, other -> /ui/other.png]
```

The agent reads it to embed `![name](/ui/...)` in its reply; unreferenced
artifacts display after the prose.

The set that renders is closed: a plotly figure (the object or its spec
dict), a pandas DataFrame, a matplotlib figure, an image, or a list of
card rows — plus a string naming a workspace file the agent saved
itself, which is a pointer to an artifact rather than a value to
render. **Everything else is data, not an artifact**: a dict, a list of
other things, a number, a loose string. No file is written, and the
value earns a `ui_problems` note naming its shape and the shapes that
do render. Writing one anyway told the agent a rendering had happened,
and it went on to cite the path in its prose. A renderer inside the set
that raises earns a note too, naming the value and the error. This line is a **public, round-trippable
contract** — harnesses parse tool results with `parse_artifacts_note`, never
a private regex:

```python
from nontainer import artifact_kind
from nontainer.adapters.render import artifacts_note, parse_artifacts_note

parse_artifacts_note(tool_result)  # -> [(name, path), ...], [] if no note
artifact_kind("/ui/x.plotly.json")  # -> "plotly"
```

Grammar: `name " -> " path`, segments joined by `", "`, wrapped in
`[ui artifacts: ...]`. Names are **sanitized** (`[\w.-]+`, matching the
filename rule) so `", "`/`" -> "` never occur inside a name — that keeps
the parse unambiguous even when the note rides mid-string (it is appended
after the render output and before any `[ui note: ...]` problem lines).
`artifact_kind(path)` maps a suffix to its render kind
(`plotly`/`table`/`cards`/`image`/`html`/`json`/`text`/`binary`) — the
single source of truth mirroring studio's `Artifact.svelte` dispatch;
compound spec suffixes win over the bare `.json` floor.

**`ArtifactPath` (`nontainer.ArtifactPath`).** Values that cannot cross
as data — a plotly figure, a DataFrame, a matplotlib figure, a PIL
image — are written to `<root>/ui/<name>.<ext>` by `run_python` itself,
and the binding becomes an `ArtifactPath`:

```python
r.namespace["ui"]["chart"]        # ArtifactPath('/workspace/ui/chart.table.json',
                                  #              kind='table')
r.namespace["ui"]["note"]         # 'top three'   -- plain data untouched
```

A `str` subclass, so knowing the type is optional: an embedder that has
never heard of it still gets a working absolute path (it compares,
joins and serializes as one). One that cares uses
`isinstance(v, ArtifactPath)`, which a bare path string could not
answer — agents put ordinary strings in `ui` too. `.kind` is **derived**
from the suffix via `artifact_kind`, never stored, so it cannot
disagree with the path.

`ws.files.read_artifact(path) -> bytes | None` fetches one. It returns
`None` rather than raising when the file is unreadable, which is
exactly the `read_bytes` contract `turn_to_a2ui` documents — the
obvious `lambda p: ws.files.fs.read(p)` raises `FileNotFoundError` and breaks
the envelope's never-raises guarantee mid-stream:

```python
turn_to_a2ui(prose, artifacts, ws.files.read_artifact, file_url, surface_id=sid)
```

Bytes, not a parsed payload: every consumer here parses for itself
(a2ui degrades on malformed JSON rather than raising), and a typed
loader would invite reading an artifact as the original object — which
a `head(200)` table cannot honour. Use `ArtifactPath.kind` to decide
how to interpret them.

Because this lives in `run_python` rather than an adapter, it is the
same on every executor: a VM guest serializes the object where it lives
and sends a claim home, the in-process path serializes it here, and
both produce the same binding, the same file, and the same
`ui_problems` when the 8MB cap is hit.

### agno sessions (`nontainer.adapters.agno_db`, `[agno]` extra)

The agent's conversation stored in the workspace branch, so one commit
holds the turn's files, `cache`, cwd **and** memory — `ws.checkout(commit)`
restores all four, `fork_session()` branches all four.

```python
from nontainer.adapters.agno_db import KvgitSessionDb, fork_session

ws = workspace("chat-42")
db = KvgitSessionDb(ws, db_path="/var/agno")  # db_path: inherited tables
tk = WorkspaceTools(ws, commit="turn", session_db=db)
agent = Agent(model=..., db=db, session_id=ws.session, tools=[tk],
              post_hooks=[tk.end_turn])
```

The db stores the conversation; sending it to the model is agno's
`add_history_to_context=True`. Set `num_history_runs` with it: left
unset, agno sends only the last three runs, so the agent forgets the
start of the conversation, and the prompt's prefix changes every run,
which defeats the prompt cache. `sys.maxsize` sends them all, and
[compaction](compaction.md) keeps that inside the context window.

`KvgitSessionDb` is an agno `JsonDb` whose **sessions table** lives in
the branch:

| key | value |
|---|---|
| `__conversation__/index` | core's index: harness `"agno"`, the session, ordered run ids, lineage |
| `__conversation__/record` | session dict minus runs (and minus `run_ids`, which the index holds) |
| `__conversation__/runs/<run_id>` | one run dict each |

A session written before the plane was neutral holds `__agno__/session`
and `__agno__/runs/<run_id>` instead; it reads the same and moves to
`__conversation__/` on its next write (see
[agno-sessions.md](agno-sessions.md#where-the-session-goes)).

One key per run so kvgit shares every earlier run by hash; values are
the JSON-shaped dicts agno hands over, never pickled agno objects.
Every other `BaseDb` table (memories, metrics, traces, evals,
knowledge) is inherited unchanged and writes to `db_path`: those are
cross-session and must not version with one branch.

**The commit trigger.** `upsert_session` writes its keys and then, when
the upsert added or changed a run, commits with `{"tool": "turn",
"runs": {run_id: status}}` — so the commit happens at the moment agno
persists the run, and names the runs that write changed, each with the
status agno gave it: `"COMPLETED"` for a finished run, `"RUNNING"` for
one agno checkpointed mid-run (`checkpoint="tool-batch"`, agno 3), which a
later commit names again when it ends. A run agno hands back unchanged
is not written again, so it is not named: reading a history for the
commit that landed a run is a walk for the first one that names it. This is
why `session_db=` exists: agno runs post hooks *before* it persists the
session, so `tk.end_turn` would commit the files without the
conversation. With a session db wired, `end_turn` is a no-op and stays
harmless to leave in `post_hooks`. While a turn is open on the
workspace (`ws.turn`), the write is left staged and the turn's end lands
it, stamped with the turn's status rather than agno's.

**One session per workspace.** `get_session` answers only for the
branch's session id, `get_sessions` returns at most one, and an upsert
with any other id raises `NotSupportedError` naming `fork_session` —
which is what stops agno's own `Agent.fork_session` over a per-branch
db (it copies runs into a *new* session id through the *same* db). Note
that agno logs and swallows exceptions from `upsert_session`, so what
the caller sees is that nothing was written. Team and workflow sessions
raise too. For agno's cross-session features, and for agno's own fork,
use `KvgitStoreDb` below.

**Import.** `db.seed(session)` writes a whole `AgentSession` into a
branch that holds no runs yet and commits it — the path for moving an
existing conversation out of another agno db. The session and its runs
land under the branch's own id, whatever id they carried at the source,
so an agent opened on `session_id=ws.session` finds them. It refuses a
branch that already holds runs, which is what keeps the rewind guard
meaningful everywhere else.

**Rewind.** Leave `Agent.cache_session` at its default (`False`): agno
then re-reads the session every run, so a checkout needs no
invalidation.
With it on, an upsert whose prior runs are not a tail of the branch's
`run_ids` raises (naming `cache_session`) and writes nothing. A tail,
not the whole list, because agno 3.x reads with a run limit and writes
back only the most recent runs; the branch keeps its full list.

```python
child = fork_session(ws, "what-if", conversation="inherit")  # or "fresh"; at= a commit
```

Returns the forked `Workspace`. The fork's record carries
`session_id = name` and `session_data["forked_from_session_id"]
= <parent>` (where agno keeps fork lineage), written in a commit of
the fork's own, so its head is consistent — `ws.fork` rebinds a
conversation it carries. Drive it with an agent whose `session_id` is
the fork name. `"fresh"` drops the run keys (and compaction's folds
over them) and empties `run_ids`, leaving the record: a clean chat over the forked files, under a
session the db can write to. `at=` branches from an earlier commit of
this session, files and conversation as they stood there, without
rewinding this session to get there.

Driving the fork is the same three constructions over the child:

```python
db2 = KvgitSessionDb(child, db_path="/var/agno")
tk2 = WorkspaceTools(child, commit="turn", session_db=db2)
agent2 = Agent(model=..., db=db2, session_id=child.session, tools=[tk2])
```

kvgit refuses to fork a branch with staged changes, so fork between
turns; in per-turn mode that is exactly when the workspace is clean.

#### `KvgitStoreDb` — one db per store, a branch per session

```python
from nontainer.adapters.agno_db import KvgitStoreDb

db = KvgitStoreDb(
    store,                      # the embedder's nontainer Store (or its path)
    open=registry.open,         # session_id -> the LIVE Workspace
    db_path="/var/agno",        # inherited tables, shared by all sessions
)
ws = registry.open("chat-42")
tk = WorkspaceTools(ws, commit="turn", session_db=db)
agent = Agent(model=..., db=db, session_id="chat-42", tools=[tk])
```

The agno-shaped face over the per-branch view: every session call is
routed to a `KvgitSessionDb` over the workspace `open` returns, so the
commit trigger and the guards are the same. `open` must return the
live workspace for an open session (the one its toolkit writes through)
and resume or create the branch otherwise; `WorkspaceTools` checks that
through `db.owns(workspace)`.

What the store adds: `get_sessions` lists every branch (committed heads,
read without opening; filters, `sort_by` `created_at`/`updated_at`
with ties by session id, `limit`/`page`; records loaded for the
returned page only, and their runs unless `include_runs=False`; a
small row per head, kept by commit hash, is what the filters and the
count read, so only heads that moved since the last listing are read
again), so
`search_past_sessions` and the AgentOS routers see the store's
sessions. `Agent.fork_session` works: a new id carrying
`session_data["forked_from_session_id"]` forks the parent's branch and
seeds agno's re-keyed copy of the runs — files shared by hash, the
conversation copy not. `get_session` for an unknown id returns `None`
and creates nothing. `delete_session` clears the conversation and
leaves the branch to the embedder (`Store.delete`).

This db is store-shaped already: its two arguments are a store
directory and an `open(session_id) -> Workspace`, which is exactly
`store.path` and a `Store.open` the embedder wraps. The wrapper is the
embedder's because `open` must hand back the *live* workspace for a
session already open — a second `Workspace` over the same branch would
split the turn across two staging buffers — and only the embedder
knows which ones it is holding.

### agno traces (`nontainer.adapters.agno_traces`, no extra)

```python
AgnoTraces().read(body) -> TraceRun    # one stored agno RunOutput dict, in the neutral shape
```

The [trace source](#nontainertraces--a-conversation-rendered-as-files)
for conversations `KvgitSessionDb` wrote, registered under the harness
name their index carries, `"agno"`:
`Store(..., traces={"agno": AgnoTraces()})`. It parses the stored dict
alone, so reading an agno session's trace needs no agno install.

- **Status** in core's words: `ERROR` is `failed`, `PENDING` is
  `running`, and a status with no counterpart is lowercased.
- **Times**: `created_at` starts the run; `created_at` plus
  `metrics.duration` ends it.
- **Tokens** from `metrics`. agno counts all five and drops zeros when
  it stores them, so with `metrics` present a missing count is 0.
- **The system prompt** is the run's first `system` message.
- **Events** follow `messages`, leaving out any replayed from history.
  An assistant message gives its reasoning, then its text, then one tool
  event per call. A call's result is the matching `tool` message among
  those right after it, since call ids repeat across a run.
- **Errors** are the stored `tool_call_error`. agno sets it when a tool
  function fails. nontainer's tools return normally and say in their
  text that a call failed, so `WorkspaceTools` logs each call's outcome
  by call id and `KvgitSessionDb` sets the flag on a failed call's
  stored message. agno never sends the flag to a model.

### agno compaction (`nontainer.adapters.agno_compaction`, `[agno]` extra, agno 2.5+)

`CompactingCompression(ws, policy, *, on_fold=None, summary_model=None)`
is an agno `CompressionManager` that keeps a long conversation inside
the context window. Pass it as the agent's `compression_manager`, with
`add_history_to_context=True` and `num_history_runs=sys.maxsize`.
Before every model call it splices the fold in force over the earlier
runs; once a request reaches `policy.budget` tokens it folds every
earlier run into one summary, records it in the workspace, and calls
`on_fold(fold)`. The run in progress is never folded. It compresses no
tool result, and a failure inside it is logged, never raised into the
agent's call.

The harness-neutral half is `nontainer.compaction`:
`Policy(budget, window=None)`, the `Fold` record, `record(ws, fold)`
(staged for the turn's commit), `folds(ws)` (oldest first) and
`in_force(ws_or_folds, message_ids)`. nontainer keeps the record and
its rules; how and when to fold is each loop's. The design, what agno behaviour
it rides on, and its limits (one run longer than the window still
fails) are in [compaction.md](compaction.md).

### MCP (`nontainer.adapters.mcp`, `[mcp]` extra)

```python
build_server(workspace, *, tools="auto", apps=None, sessions=None,
             name="nontainer", terminal_primer=None,
             python_primer=None) -> FastMCP
```

CLI: `python -m nontainer.adapters.mcp --session S [--store DIR]
[--backend kvgit] [--tools auto|terminal|split] [--no-cache]
[--module NAME ...] [--apps] [--mount POINT=DIR[:rw] ...]` (stdio
transport). `--apps` enables the apps loop — a `test_app` tool
(screenshots return as MCP image content; needs the `[apps]` extra +
`playwright install chromium`, checked lazily at first `test_app`),
plus the `ws-curl` terminal builtin on executors that support injected
commands, or ferry `ws-*` verbs into guests (see `ws.runtime.supports_commands`
and `ws.runtime.supports_ws_verbs` under Introspection). `--mount /data=~/datasets`
exposes a host directory inside the workspace (read-only unless
`:rw`) — the inbound channel for real files, no base64 games.
`build_server` for anything the flags don't cover (module grants with
network/host-fs, host objects, primers).

**Failed calls.** Every tool returns a `CallToolResult` whose `isError`
is the call's `ToolOutput.is_error`: a non-zero exit, a failed edit, an
unreadable image, a `test_app` run that did not pass. A failed call
keeps its images, so a failed `test_app` still shows the page. The text
tools keep the output schema they advertise (`{"result": string}`) and
carry it as `structuredContent`, failed or not. FastMCP's in-process
`server.call_tool(...)` returns the same `CallToolResult`; read
`.content`.

**Artifact channels.** Every server also registers:

- a `view_image` tool (both adapters; not on an agno toolkit built with
  `vision=False`): the agent views a workspace
  image — a saved plot, a chart — returned as real image content for
  vision models (png/jpeg/gif/webp, 10MB cap).
- MCP **resources** (MCP adapter): any workspace file is readable as
  `workspace://{path}` — text files as text, binary as blob — and
  `workspace://-/tree` lists all paths. Tools are the agent's hands;
  resources are the client's window into the artifacts it produced
  (datasets out, plots out, zips out). `file_write` results carry a
  ground-truth `ResourceLink` to the written file, and the tool
  descriptions coach the agent to mention `workspace://` URIs when it
  produces an artifact for the user.

## Apps (`nontainer.apps`, serving/test_app need the `[apps]` extra)

Design doc: [apps.md](apps.md).

Apps is an **extension**, not a workspace feature. `Workspace`,
`Store.open` and `nontainer.workspace()` take no `AppsConfig` and know
nothing about handlers; `enable_apps(ws, config)` wires everything in
afterwards through the surface any extension may use —
`ws.runtime.register_command` for `ws-curl`, `ws.runtime.env` for
`$APP_ORIGIN`, `ws.runtime.exec_python(view=...)` for handler dispatch,
and `ws.lock` where its work mutates. No private attribute of
`Workspace` is reachable from `nontainer/apps/`, which is what makes
that surface the one an extension of your own can build on too.

```python
enable_apps(ws, config: AppsConfig | None = None) -> AppRuntime
    # builds handler sandboxes + registers the `ws-curl` terminal builtin
    # (injected commands, or the `ws-*` ferry on guests)
    # idempotent, and a fork of a workspace with an app is already
    # wired: the child rebuilds the loop bound to itself as part of the
    # fork, so this hands back that runtime and the config of the first
    # wiring is the one that stands
app_runtime(ws) -> AppRuntime | None    # what a workspace is wired with

AppsConfig(request_timeout=5.0, request_tick_limit=10_000_000,
           max_response_bytes=10_000_000,  # the largest TEXT body a
           #   handler may answer with: text/*, JSON, XML, JavaScript
           #   (+json/+xml types too; the rule ws-curl uses for text).
           #   Enforced in the handler's sandbox right after encoding,
           #   and again on the host; over it, 500 with a message (in
           #   the response and api.log) steering to aggregation,
           #   pagination, or a table requested as Arrow. Lowered to
           #   the executor's ws.runtime.view_result_limit when that is
           #   smaller. static_assets are exempt. Only the embedder sets
           #   it: handler code cannot raise it.
           script_hosts=DEFAULT_SCRIPT_HOSTS,  # where browser scripts may
           #   load from — drives test_app interception, the served CSP,
           #   and the agent-facing allowlist sentence (one declaration)
           apps_primer=None,  # embedder guidance APPENDED to the apps
           #   notes (available endpoints, house conventions)
           static_assets={},  # {url_prefix: AssetSource} — fixed files
           #   served WITH the app but absent from the workspace: a
           #   vendored component library, fonts, a charting bundle.
           #   {"vendor": "/srv/assets"} serves /srv/assets/mui.js at
           #   vendor/mui.js. To the browser what host_objects are to
           #   handlers: embedder-supplied, reached at request time,
           #   outside the versioning plane — so the agent cannot ls,
           #   read, or edit them (it is told so, in a sentence derived
           #   from this mapping; `ws-curl $APP_ORIGIN/vendor/mui.js` still works), and
           #   they add nothing to commits, forks, or a guest tree.
           #   Same-origin, so script_hosts needs no entry. Assets skip
           #   the response-size caps and win over a workspace file at
           #   the same path (noted in api.log). Prefixes may nest
           #   (vendor, vendor/charts): a path serves from the most
           #   specific prefix covering it, whatever the declared order;
           #   two spellings of one prefix (vendor, vendor/) are refused,
           #   as is a prefix under api/ or the authoring dirs. A source
           #   is a host dir or files in memory, {relative_path: bytes},
           #   for an asset built at startup (relative paths, no . or ..,
           #   bytes only); the config keeps a read-only copy. See apps.md.
           frontend_notes=None,  # which frontend approach to reach for,
           #   which libraries exist, and where they come from — the
           #   part of the notes only the embedder can know. None = the
           #   built-in block ("plain DOM is the most reliable choice",
           #   Preact/htm from esm.sh, plotly from jsdelivr); "" omits
           #   it; a string REPLACES it — including the plain-DOM
           #   recommendation, which is the point for an embedder
           #   vendoring a design system. Import
           #   render.DEFAULT_FRONTEND_NOTES to extend rather than
           #   discard. Replaces (not appends) because the built-in
           #   block says "copy this exactly" and names a CDN — a
           #   correction underneath it would lose. Air-gapped
           #   deployments set this alongside static_assets.
           csp=None,  # the Content-Security-Policy served HTML carries
           #   AND the one test_app enforces. None derives it from
           #   script_hosts (serve.build_csp); "" disables; a string is
           #   verbatim. Declare it HERE rather than only on
           #   build_router: verification reads the config, so a policy
           #   passed only to the router is one test_app never sees.
           csp_extend={},  # {directive: sources} ADDED to the derived
           #   policy: {"connect-src": ("http://tiles.internal",)} lets
           #   an intranet app reach a plain-http API without copying
           #   the whole policy into csp and losing its link to
           #   script_hosts. Appends (de-duplicated, derived sources
           #   first) or adds a directive the derived policy lacks;
           #   it cannot tighten one — that is what csp is for. Setting
           #   both csp and csp_extend raises ValueError. test_app's
           #   interception reads the RESOLVED policy, so an origin the
           #   extension permits (an http tile host in img-src, an
           #   intranet API in connect-src, a framed host in frame-src)
           #   verifies the way it serves instead of being aborted;
           #   script HOSTS still belong in script_hosts, which also
           #   drives ws-curl's message and the agent-facing allowlist
           #   sentence.
           origin="http://localhost",  # the app's canonical base URL.
           #   enable_apps exports it as $APP_ORIGIN — in the termish
           #   shell and in a dud guest's real bash — which is how the
           #   agent spells a request: `ws-curl $APP_ORIGIN/api/scores`.
           #   Fictional: no listener exists, dispatch is by path, so a
           #   port here is decorative.
           handler_example=None,  # the example handler the apps notes
           #   show — the code an agent copies for its first endpoint.
           #   None = the built-in get reading a file under app/data/,
           #   which keeps no state a publication drops; "" omits it; a
           #   string REPLACES it (__WS__ in it becomes the workspace
           #   root). For an embedder whose handlers keep state in a
           #   store it injects: an example that doesn't use it, with
           #   the real rule in apps_primer underneath, loses, because
           #   the example is what gets copied. nontainer's own contract
           #   stays either way — only verb functions are routed, the
           #   return shapes, HttpError, the read-only handlers, what a
           #   published app holds.
           driver=None,  # the AppDriver test_app runs through. None
           #   picks: this field, then the executor's own
           #   (ws.runtime.app_driver), then a headless Chromium on the
           #   host. A driver takes one DriveSpec — the actions, the
           #   viewport, the policy, and how the app is SERVED (a
           #   callable into this dispatch) — and answers a DriveReport.
           #   The invariant: the driver's dispatcher is the dispatcher
           #   the publication will use. See apps.md.
           max_binary_response_bytes=32_000_000,  # the largest body of
           #   any type max_response_bytes does not cover: images,
           #   octet-stream, the Arrow stream a table return answers
           #   with. Enforced the same way.
           readonly_handlers=False,  # True: every handler runs against
           #   a read-only filesystem and cache, whatever the verb, while
           #   authoring as once published — through ws-curl, test_app,
           #   a preview and dispatch alike, on every executor. A write
           #   raises PermissionError, the request 500s, api.log says
           #   why. Host objects stay writable (a db's insert writes),
           #   and so does the workspace through the agent's own tools;
           #   test_app still writes screenshots and the request log.
           #   The apps notes then say every handler is read-only;
           #   teach where state goes with handler_example.
           request_deadline=None)  # a hard limit on each handler call,
           #   in seconds: past it the worker is killed and the request
           #   answers 504 (api.log: DEADLINE; a staged write discarded).
           #   request_timeout is checked as the code runs, so a handler
           #   blocked in a call runs past it; nothing pauses this. Set
           #   it above request_timeout. Counts from when the executor
           #   takes the call (a worker start included); a host object's
           #   call in flight holds the 504 until it returns. Needs
           #   process/kernel isolation on the local executor; elsewhere
           #   building the app runtime raises NotSupportedError. See
           #   apps.md, "A hard deadline". Fields are declared in this
           #   order, so positional construction binds them this way.

AppRuntime(ws, config=None, *, frozen=False, log_sink=None, screenshot_sink=None)
# log_sink(line) / screenshot_sink(path, png): handler log lines and
# test_app captures, as data instead of workspace writes. With both, a
# run writes nothing, so it can verify a pinned, read-only input.
AppRuntime.dispatch(request: Request, *, bind=None) -> WireResponse
AppRuntime.test_app(actions=None, *, viewport="desktop", bind=None,
                    max_screenshots=5, load_timeout_ms=10_000,
                    action_timeout_ms=5_000, assert_timeout_ms=2_000,
                    eval_timeout_ms=10_000, run_timeout_ms=60_000,
                    settle_cap=5.0, cancelled=None) -> TestAppResult
# The arguments are the whole request, all plain data: a worker runs
# runtime.test_app(**request) (docs/apps.md, "Verifying in a worker").
# Every wait is bounded: an eval fails after eval_timeout_ms, a wait
# above action_timeout_ms is refused, and a run still going at
# run_timeout_ms stops, fails the action in progress, and returns.
# cancelled: the caller's, not part of the request: a callable asked
# while the run goes; a true answer stops it as its budget would. It
# must answer promptly (a flag read): a check that blocks holds a thread
# of the small pool every run's checks share. A run returns once its
# page is closed and the requests it sent are answered.
# bind: {"name": "other"} has handlers read host object `other` where
# they read `name`, for this run's (or this request's) requests only.
# Nothing is bound unless asked. ws-curl takes it as --bind NAME=OTHER.
AppRuntime.save_screenshots(shots: Mapping[str, bytes]) -> tuple[str, ...]
# a worker's captures, written to the paths a direct run writes
TestAppResult.to_dict() -> dict   /   TestAppResult.from_dict(d) -> TestAppResult
# JSON-safe and bytes-free; round-trips exactly, so render_test_app
# reads a decoded result as it reads a direct run's

request(method, url, *, body=b"", headers=None) -> Request  # convenience

# test_app shares one Chromium across all calls (async Playwright on a
# dedicated loop-thread); concurrent tests get their own contexts,
# bounded by a semaphore. Tune before the first test_app:
configure_browser(max_concurrent=8)
await arun_test_app(runtime, actions, ...)   # async entry (no waiting thread)
shutdown_browser()                           # close browser + loop (also atexit)
```

Handler contract (agent-authored files under `/workspace/app/api/`):

```python
Request(method, path, params, headers, body, json)
    .require(name, typ=str)     # HttpError(400) if missing/mistyped.
    # Liberal-in, symmetric across JSON body and query params: strings
    # coerce through typ (bool: true/1/false/0); JSON's single number
    # type means int passes for float and integral float for int;
    # bools are never numbers.
Response(status=200, body=None, headers={})
    # header keys may be any casing; normalized (lowercased) on the
    # wire, where an agent-set Content-Type wins over the inferred
    # type. Serving allowlists the rest: content-type, cache-control,
    # vary, etag, last-modified, content-disposition, location, and any
    # x-* custom header. Everything else is dropped — set-cookie,
    # access-control-allow-*, content-security-policy, x-frame-options
    # are the embedder's to set, not the app's, and the proxy commands
    # x-accel-* / x-sendfile / x-lighttpd-send-file are refused out of
    # the x-* namespace so a handler cannot reach an internal location
    # through a server in front.
HttpError(status, message)
    # status (here and on Response) must be an integer from 100 to 599;
    # any other is refused like an unencodable return: 500 + BAD RETURN.
```

Liberal returns: dict/list → JSON · str → text · bytes → blob ·
`Response` → as specified · None → 204. The encoding runs inside the
sandbox the handler ran in, and only `(status, content type, headers,
body bytes)` crosses back, so every executor answers with the same
bytes (see apps.md, "Where the response is encoded"). GET handlers run against a
read-only filesystem AND a read-only cache view. Failed mutating
handlers discard their staged writes when the provider was clean at
dispatch. Logs: `/workspace/app/logs/api.log`.

`test_app` actions: `{"click": sel}` · `{"type": [sel, text]}` ·
`{"select": [sel, value]}` (option value, then visible label) ·
`{"read": sel}` · `{"eval": js}` · `{"assert": js}` (retries ~2s) ·
`{"goto": "about.html"}` (a page in the app, relative) ·
`{"screenshot": true}` (→ `/workspace/app/screenshots/`) · `{"wait": ms}`.
Viewports: `"desktop"`/`"tablet"`/`"mobile"` or `{width, height}`.

## Unit tests (`ws-pytest` and `ws-vitest`)

Agent-facing reference: [testing.md](testing.md). One verb per language,
each the tool's shape rather than the tool. `ws-pytest` runs Python
through the workspace's own executor — tests run where the agent's code
runs, under the session's python config. `ws-vitest` runs JavaScript as
page code in a headless Chromium, host-side on every rung, against the
files the workspace holds (the asymmetry `test_app` has). `enable_apps`
registers both; a workspace without an app registers them directly.

```python
from nontainer.wspytest import register_wspytest, run_pytest, render_report

register_wspytest(ws)                  # the `ws-pytest` terminal verb
report = run_pytest(ws, argv=())       # the record; argv is the verb's own
print(render_report(report, verbosity=0, tb="short"))   # the terminal text
```

```python
from nontainer.wsvitest import register_wsvitest, run_vitest, render_report

register_wsvitest(ws)                  # the `ws-vitest` terminal verb
report = run_vitest(ws, argv=())       # the same record, tool="vitest"
print(render_report(report, verbose=False))             # vitest's shape
```

`ws-vitest` needs the `[apps]` extra plus `playwright install chromium`,
the same browser `test_app` drives. A missing browser comes back as a
failing report rather than an exception.

The record is the product and the text is a rendering of it — the same
division `TestAppResult` / `render_test_app` has, and for the same
reason: a UI or a script reads the counts and the outcomes rather than
parsing `3 passed, 1 failed`.

```python
TestReport(tool, ok, collected, passed, failed, errors, skipped,
           duration, exit_code, outcomes=(), stdout="",
           collection_error=None, notes=())
    # bool(report) is report.ok: truthy when the run was green
    # str(report) is the count line: "2 failed, 8 passed in 0.31s",
    #   for a caller that has to say how a run went in one line
    # tool: "pytest" | "vitest" — one record, so one consumer
    #   reads either
    # exit_code for pytest is pytest's: 0 passed · 1 failures · 2 a file
    #   that would not collect · 4 a bad argument (a flag, a path, or a
    #   test name nothing defines) · 5 nothing collected. For vitest it
    #   is 0 or 1, as vitest's is: a refused flag, a filter that matched
    #   nothing and a failing test all exit 1
    # notes: what the run refused to do silently — a test file under
    #   app/ (which publishes), a conftest.py nobody reads, a .test.js
    #   under app/api/ that could not load, a blocked request. Every
    #   vitest run ends with the note that its browser is host-side
    # stdout: handler stdout (pytest) · the page console (vitest)

TestOutcome(name, file, line, status, duration=0.0, message=None,
            traceback=None, frames=())
    # name is the test's id: "tests/test_scores.py::test_limit" for
    #   pytest, "tests/util.test.js > add > adds" for vitest
    # status: passed | failed | error
    # traceback: pytest's short traceback / vitest's stack, agent frames
    #   only
    # frames: the same failure as data — TestFrame(path, line, function,
    #   source, column), each carrying the source it shows, so a report
    #   renders where the workspace that produced it is gone. column is
    #   0 where the language's frames carry none, as Python's do

render_report(report, *, verbosity=0, tb="short") -> str     # wspytest
    # verbosity: -1 (-q) · 0 · 1 (-v);  tb: "short" | "long" | "no"

render_report(report, *, verbose=False) -> str               # wsvitest
    # verbose: --reporter=verbose, a line per test rather than per file
```

A test reaches a handler through `call`, written `from host import
call`: the handler is composed into the test program so it runs where
the test's fakes are, and the import is rewritten to that closure
rather than executed — there is nothing for the `host` module to hand
out. A bare `call` with no import still resolves, and a handler that
imports it gets the ImportError a request would give it.
`ws-pytest --help` is where the agent reads this contract; the
signature is repeated here for the host-side reader.

```python
from host import call

call(module, method="GET", path=None, *, params=None, body=None,
     json=None, headers=None, **objects) -> TestResponse
    # module: the name under app/api/, as a string literal
    # **objects: optional. A name not passed binds as dispatch would,
    #   so a call with none runs against the session's own objects.
    #   A keyword substitutes one of the handler's dependencies under
    #   either spelling it reads them by — `from host import db` or
    #   the bare `db` — and a keyword the handler never reads is an
    #   error
TestResponse(status, content, content_type, headers)
    .text · .json · .ok
```

`nontainer.apps.contract.HANDLER_CONTRACT` is the tuple of names a
handler may use without importing them (`Request`, `Response`,
`HttpError`): dispatch binds them for a request, and `ws-pytest` puts
them in scope of the test and of every handler module composed into it
— the ones a test `call`s, and the ones it imports.

`call` does not reproduce the read-only filesystem a real GET runs
under (and every handler, under `AppsConfig.readonly_handlers`) — a
read-only handler that writes passes there and 500s under `ws-curl`,
which is where structural REST is enforced.

Serving (frozen snapshots — read-only, concurrent):

```python
build_router(
    resolve: Callable[[str], Workspace | None],   # token → read-only ws @ commit
    *,
    config: AppsConfig | None = None,
    csp: str | None = None,  # None → config.csp, itself defaulting to
    #   build_csp(config.script_hosts) extended by config.csp_extend; a
    #   string overrides wholesale HERE ONLY (test_app reads the config,
    #   so prefer AppsConfig.csp / AppsConfig.csp_extend); "" disables.
    #   Whatever it resolves to is what served HTML carries: a handler
    #   returning its own Content-Security-Policy has it dropped.
    #   Carries 'wasm-unsafe-eval': browsers gate WebAssembly on
    #   script-src, and test_app enforces the allowlist by intercepting
    #   requests rather than sending this header — so without it a
    #   wasm-backed bundle verifies green and dies published.
    on_log: Callable[[str], None] | None = None,  # default: nontainer.apps logger
) -> Router                            # ASGI; app.mount("/apps", router)

mint_token(nbytes: int = 32) -> str    # capability-grade token
```

Serving is **stateless and read-only**: `resolve` is called per request
(cache inside it if expensive; the router does not close its result),
and handlers may read the workspace + call `host_objects` but cannot
mutate the VFS (a write → 500). Requests run **concurrently** (fresh
read-only sandbox each — no cache, no lock, no lifecycle). Mutable app
state goes to an external store via `host_objects`. Rate limiting is an
edge concern.
