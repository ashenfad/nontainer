# Store — API reference

Part of the [API reference](../api.md).

## `nontainer.Store` — where sessions live

A `Workspace` is one session's world. A `Store` is the place those
sessions live in, and it owns the verbs about the *set* of them.

```python
Store(
    path: str | Path | None = None,       # default ~/.nontainer
    *,
    backend: "kvgit" | "agentfs" = "kvgit",
    kv: KVStore | str | None = None,      # kvgit: where its data lives (below)
    provider: StoreProvider | None = None,
    provider_factory: Callable[[str], WorkspaceProvider] | None = None,
    memory: bool = False,                 # everything in this process (below)
    traces: Mapping[str, TraceSource] | None = None,   # by harness name (below)
)
nontainer.store(...)                      # the same, as sugar

store.open(session, *, create=True, python=, mounts=, commands=, cache=, autocommit=,
           max_observation=, executor_factory=, root=, ignore=, scratch=, profile=) -> Workspace
store.sessions() -> list[str]             # session ids on the store
store.exists(session) -> bool
store.fork(src, dst, *, at=None, inherit="full", paths=None, **open_kwargs) -> Workspace
store.delete(sessions, *, min_age=3600) -> None
store.inbox(session, **settings) -> Inbox  # the session's shared inbox
store.calls(session, **settings) -> CallTable  # its shared call table (ws-ps,
                                          # and its delegates' runs)
store.resolve(ref, *, root=None, **settings) -> Workspace   # frozen, at
                                          # session@commit; close it
store.scratch(ref, name, **open_kwargs) -> Workspace   # a new session,
                                          # writable, its head that commit
store.changes(base, theirs, *, root=None, max_entries=None,
              max_bytes=None) -> StateChanges   # what a land would move
                                          # (versioning.md)
store.clean(*, min_age=3600) -> int       # sweep unreachable commits
store.expire(*, older_than, keep=(), min_age=3600) -> int   # drop old
                                          # commits' files, keep the log
store.migrate_layout(sessions=None, *, dry_run=False)
    -> dict[str, LayoutMigration]         # pre-monkeyfs-0.1.10 heads
store.tags -> StoreTags                   # store-scoped tags (below)
store.provider -> StoreProvider           # low-level access for adapters
store.repo -> kvgit.Repo                  # kvgit: the repository (power tool)
store.path -> Path | None                 # None for a memory or custom store
store.backend -> str                      # "kvgit", "agentfs" or "custom"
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

**Custom storage.** Pass `Store(provider=...)` a
[`StoreProvider`](../extending.md#storeprovider) to use `open`,
`sessions`, `exists` and `resolve` on its sessions. With `create=False`,
a missing session raises `WorkspaceError` and leaves storage untouched.
The provider owns its storage and the caller manages its lifetime.
Omit `path`, `kv`, `memory=True`, `provider_factory` and any non-default
backend. This store ignores `NONTAINER_KV`. Optional operations such as
`tags`, `scratch`, `delete`, `clean`, `changes`, `calls`, `inbox` and `publish`
raise `NotSupportedError` unless the provider implements the corresponding
[storage hooks](../extending.md#optional-lifecycle-operations).
There is no fallback repository.

For conditional cleanup, save `generation = ws.generation` before closing
the handle, then call `store.delete(name, expect_generation=generation)`.
Optionally supply `expect_head` too. The operation returns a boolean for
one session. A mismatch or missing session leaves storage untouched.
Backends without generation support, including kvgit, refuse this guard.

For low-level access, `store.provider` returns the supplied object or the
built-in backend's implementation. Close the handles its `open` and
`snapshot` methods return. The older `provider_factory` callable still
supports only live opens and raises `NotSupportedError` for
`store.provider`, `open(create=False)` and session discovery.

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
`kvgit` deletes the named branches from the store's kvgit backend, and
with each branch the session-scoped tags it owns, its shared inbox,
and its call table, leaving
store-scoped tags alone, since that scope exists so a publication
outlives its session;
`agentfs` unlinks the `<path>/<session>.db` files. Plural because a
caller often owns more than one session per logical one (the scratch
and delegate sessions forked from it, a batch cleanup); `sessions` may
be a single id or any iterable. Idempotent — a name that doesn't exist
and a store that was never created are both no-ops. Store-level, not
live-session: close any open `Workspace` on these sessions first.
Nothing stops a delete under an open one, and that workspace's next
commit then fails, its branch gone. It cleans only the workspace store, never
bookkeeping a caller keeps *beside* it. `min_age` is the orphan
sweep's grace period in seconds (kvgit only), so a concurrent writer
mid-commit is never swept out from under.

**`store.expire(*, older_than, keep=(), min_age=3600)`** removes the
files of old commits and keeps the commits; returns how many expired. A
session keeps every state it was ever in, so a long-lived one keeps every
version of everything it wrote, and this is how the old ones go. It
sweeps what `store.clean` does as well. Nothing calls it for you, and it
can't be undone.

```python
store.expire(older_than=7 * 86400)                    # on a timer of yours
store.expire(older_than=7 * 86400, keep=[ref, ...])   # and spare these
```

A commit's files stay until `older_than` seconds after the session moved
on from it, so every state from that time can still be opened, restored
or forked. After that `ws.log` still lists the commit, with
`CommitInfo.expired` set, and opening it raises `CommitExpiredError`, a
kind of `CommitNotFoundError`.

These stay whole at any age:

- every session as it is now, every publication and store tag, and the
  commit any two of them would merge from;
- what ws-git points at in each session: its tags, its last commit and
  the one before it, where a fork began (stashes included), and where
  `merge --abort` goes back to. The same for every state that
  `older_than`, a tag or `keep` holds, so restoring one leaves ws-git
  working;
- where a delegate was forked and what it last answered from, until its
  branch is swept;
- the schedules a session last ran by;
- the states in `keep`.

`keep` is for commits you have written down somewhere the store can't
see: refs (`session@commit`, whole or short) or whole commit ids. It
holds for that call only, so pass it every time. One that is gone
already is passed over; a word that names no commit raises `ValueError`.

- **Upgrade first.** The first commit to expire marks the store, and
  kvgit before 0.6 refuses to open it from then on.
- **Pick a quiet moment.** What to spare is read as the call starts. An
  agent that points at an old commit while it runs, and whose turn has
  not been committed yet, can find that commit expired.
- **The file on disk stops growing; it doesn't shrink.** SQLite reuses the
  space for what is written next. To give it back to the system, stop
  everything using the store and run `VACUUM` on
  `<path>/kvgit/kvgit.sqlite3`.
- **An open frozen workspace** on a commit that expires raises
  `kvgit.MissingContentError` at its next read.

Backends with no history return 0.

**`store.migrate_layout(sessions=None, *, dry_run=False)`** moves
session heads written before monkeyfs 0.1.10 onto the current layout.
That layout kept every file's metadata in one `__vfs_metadata__` table
and nontainer's cwd under `__cwd__`; neither is read as live state, so
a writable `open` (and a merge) of a head carrying either raises
`LegacyLayoutError`, naming the session, the keys and the command that
fixes it. Migrating a head is one commit on its branch: each table
entry becomes that file's own metadata row (a row already there wins;
an entry describing no file is dropped), and both keys are deleted. A
head already in the current layout is left alone and gets no commit,
so a second run changes nothing. `sessions`
is one id, several, or `None` for every session; naming one the store
does not hold is a `ValueError` rather than a new branch. `dry_run`
reports and writes nothing. The same thing from a shell:

```
python -m nontainer.migrate [--store DIR] [--backend kvgit|agentfs]
                            [--session NAME ...] [--dry-run]
```

It prints one line per session that needed it and a count. Each report
is a `LayoutMigration(session, found, rows, kept, dropped, commit,
dry_run)`: `found` is the legacy keys the head carried (empty, and
`clean` true, for a head that needed nothing), `rows` / `kept` /
`dropped` count table entries written, shadowed by an existing row, and
describing no file, and `commit`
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

<a id="store-resolve"></a>
**`store.resolve(ref)`** opens a frozen `Workspace` at the exact
commit a ref names — files and cache, with no tag needed. A `Ref` is `session@commit`, optionally
`session@commit:/path` (the path is carried, not yet interpreted);
`Ref.parse(str)` and `str(ref)` are the two directions. Resolving into
a session the store has never held raises rather than creating the
branch. `root=` is the workspace root to read under: a commit holds its
files at whatever root the session that made them used, so resolving at
the wrong one reads an empty tree. **A commit may be spelled short**, wherever a ref is taken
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

It holds the commit's state as it is: files and cache, and the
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
session's line resolves for as long as the session exists, unless the
host runs `store.expire`, which lets old ones go (`CommitExpiredError`).
Deleting the session ends it too: `store.resolve` raises
`WorkspaceError` (no such session), and once no branch or tag reaches
the commit, the sweep that `store.delete` and `store.clean` run collects
it after `min_age` (an hour by default). A frozen workspace still open on
a swept commit raises `kvgit.MissingContentError` at its next read, so
close frozen workspaces before deleting their session. A store tag keeps
a commit past its session, and past any expiry.

**A commit made with live mounts holds the committed tree.** The
mounted contents were never in it. A frozen open given the same mounts
(`store.resolve(ref, mounts=...)`) reads them; without them it reads no
mount. Either way it starts at the workspace root, as every workspace
does.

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

<a id="store-tags"></a>
**`store.tags`** — the store-scoped half of tags, the names that
deliberately outlive the session that made them (the two scopes, and
what a tag is, are under [Tags](versioning.md#tags-wscapstags)):

```python
store.tags.add(source, name, *, info=None) -> str      # source: a
                                                      # Workspace or a
                                                      # ref; the commit id
store.tags.list() -> dict[str, str]                    # name -> commit id
store.tags.info(name) -> TagInfo | None
store.tags.list_info() -> dict[str, TagInfo]           # every tag, one open
store.tags.delete(name) -> None
store.tags.at(name, **settings) -> Workspace           # frozen snapshot;
                                                      # close it
```

`list_info()` is the bulk read: every store-scoped tag described on
one backend open, where `info(name)` opens the store for each call — a
store keeps no handle of its own, and holding a branch open by name
would create that branch. `list()` stays the cheaper answer when only
the commit ids are wanted.

A tag made from a workspace records its ignore patterns (`ws.ignore`)
in its info under `"ignore"` when it has any, and `store.tags.at`
opens with them unless the call passes `ignore=`; one made from a ref
records none. The key is reserved, so `add` refuses an `info` that
sets it.

A store tag is a **ref**, spelled where `session@commit[:/path]` is
spelled, so a new name may hold neither `@` nor `:` — the two
delimiters that grammar owns — and `add` refuses one that does, since
such a name could be stored and never addressed. Slashes are fine,
which is what makes a publication's `<name>/<version>` one of these,
and publication names and versions follow session ID rules with no
leading dot allowed, so `publish`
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
`ws.files.attach`, `ws.take(tag, paths=[...])` and the ws-git verbs
that read one; `store.resolve` takes the tag's ref (`ws.expand_ref(name)`,
or a snapshot's `ws.ref`) rather than the bare name — so the state a
tag names is mountable and takeable from long after its session is
gone, which is why an embedder tags a commit it may want to start from
later. The
anchor is not a session, `sessions()` never lists it, `delete` refuses
a name that is not a session id and so cannot reach it, and `clean()`
keeps it: a branch head is a GC root, and the commit it holds owns
nothing to sweep.

<a id="frozen-opens"></a>
**Frozen opens take execution settings.** `store.tags.at(name,
**settings)`, `store.resolve(ref, *, root=None, **settings)` and
`Publication.open(version=None, **settings)` accept `Store.open`'s
construction keywords — `python`, `mounts`, `commands`, `cache`,
`max_observation`, `executor_factory`, `root`, `ignore`, `scratch` (a publication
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
how a published handler reaches a live database. `ignore` is the one
setting that describes the tree rather than the embedder's world, so a
version and a tag made from a workspace record it, and a frozen open of
either uses what was recorded unless the call passes `ignore=`
(`ignore=None` leaves the default, `ignore=()` opens with none).
`store.resolve` does the same for a published version's ref and a
store tag's; a `session@commit` ref records nothing to default to.
`Publication.open`
takes no `root`: a version records the workspace root its files were
published under, and reading them at another one finds an empty tree.
A session's own `ws.tags.at(name)` is the other shape — it inherits
the settings of the session it came from. What any frozen workspace
refuses, whichever door it came through, is under
[Frozen workspaces](versioning.md#frozen-workspaces).

**A publication with no handlers opens static**, and that is the
default tier: with no handler under `app/api/`, `Publication.open`
builds no executor, `ws.runtime.executes` is False, every execution
raises a `WorkspaceError`, and the execution settings are accepted and
go unused. `store.resolve` and `store.tags.at` never open static.
[apps.md](../apps.md#static-publications-files-only-and-no-executor)
has the rules and the serving half.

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
             .ignore -> tuple[str, ...]      # its workspace's ignore patterns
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
from under `paths`. Its default leaves out where an app's authoring
loop wrote for the agent alone in older versions — `app/logs/` (the
handler log, whose tracebacks and exception messages can carry secrets)
and `app/screenshots/` (test_app's captures); pass `exclude=()` to publish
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
a second version of somebody else's app. The check is part of the
reservation, one compare-and-swap on the registry, so two publishers
racing to open one lineage, on one host or two, get one success and one
`ValueError`, and the loser is refused before anything is written: no
branch, no tag, no commit, no record. It closes the check-then-publish
race only for the caller that stops doing the check — the swap covers
this call, not a read the caller made before it, and a name an earlier
`publication()` saw free can be taken before this call reserves it.

`Version.info` is the caller's own `publish(info=...)` keys, read back
off the registry row rather than the tag: listing publications with
their display titles and owners is one registry read and no backend
open. It carries what the caller passed and nothing else — what publish
writes itself is already spelled out by `name`, `version`,
`published_from`, `paths`, `exclude` and `ignore`. A row written before
the field existed reads as an empty mapping, and `paths`, `exclude` and
`ignore` as empty tuples. `info` counts for equality but is left out of
the hash, so a `Version` — and a `Publication` holding one — goes in a
set or a dict key like any other frozen record: the mapping holds
whatever JSON the caller passed, and that is not hashable.

`Version.ignore` is the publishing workspace's ignore patterns
(`ws.ignore`), recorded in the commit and on the row. `Publication.open`
uses them unless the call passes `ignore=`, so what the author's
workspace treated as never work stays so where the version is served.
A version published before they were recorded opens with none, as it
always did.

`Version.info` and `Publication.meta` both read as **read-only views
all the way down**: nested mappings are read-only too, and a JSON array
reads as a tuple. A record describes what the store holds, so the way to
change metadata is `set_meta`, where the compare-and-swap and the
validation are. A
view read off a record is accepted straight back, so
`store.set_meta(name, {**pub.meta, "title": "New"})` is how one key
changes.

`info` may not set `tool`, `name`, `version`, `published_from`,
`paths`, `exclude` or `ignore`: those are what publish writes into the
commit, and the commit is where a reader checks where a version came
from. A clash raises `ValueError`
naming the keys, rather than being silently overridden — a false
provenance in an immutable commit outlives every chance to notice it.

The publication verbs split their refusals by whose mistake it is. A
**`ValueError`** is the call's: a malformed publication name, an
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
publish at all — no branches and tags under it, a `provider_factory`
layout it does not own, or a provider that keeps no commits.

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
          "exclude": ["app/logs/", "app/screenshots/"],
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
  same source commit, `paths`, `exclude` and ignore patterns write the
  same version, so the commit becomes this publish's and the record is
  written over it, one version, one branch, no duplicate. That holds while the first attempt
  is still running, too, on another host: the branch's own
  compare-and-swap lands one commit, and the other attempt adopts it.
  A publish of anything else under that version is refused by name,
  and so is one from another workspace root, since relative `paths`
  name another tree there. `unpublish` clears what the dead attempt
  left once its reservation is older than `min_age` (an hour by
  default; `min_age=0` for one known to be dead), since age is all that
  tells a slow call on another host from a dead one. Another
  unpublish's reservation is taken over on the same terms. The record
  describes the commit that was adopted, not the call that adopted it: an adopted commit is immutable, so its
  `info` and `paths` are what the row and a late-minted tag carry, and
  the retry's own `info` lands nowhere.

  **Upgrading from 0.13.** nontainer 0.13 and earlier kept the registry
  in `publications.json` under the store path, one file per host, and
  a 0.13 process does not see the shared registry 0.14 keeps. Upgrading needs no step of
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

