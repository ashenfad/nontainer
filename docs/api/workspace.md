# Workspace — API reference

Part of the [API reference](../api.md).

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
    scratch: Iterable[str] | None = None,  # folders whose files are never saved
    profile: Profile | None = None,        # python, mounts, commands, executor_factory,
                                           # root and ignore, plus variables, as one value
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
untrusted input. One leading dot is allowed, as in `.memory`. A host can
hide these sessions in a default listing. They remain ordinary sessions
for store operations, sharing and access. The names `.` and `..` are invalid.

`root` is the **workspace root**: the absolute path agent-visible
files live under, and the one path contract shared across executors.
Every call starts there, VFS module imports resolve from it, skills live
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
still written and kept for the session to read back. The authoring
output older versions of the app runtime wrote (`<root>/app/logs`,
`<root>/app/screenshots`) is treated the same way, and so is whatever `ignore` names: the
embedder's `.gitignore`, a subset of its syntax matched against paths
relative to the root:

```python
ws = store.open("chat-42", ignore=["__pycache__/", "*.log", "/build/"])
ws.ignore   # ("__pycache__/", "*.log", "/build/")
```

A name with no `/` (or only a trailing one) matches at any depth; a
leading or inner `/` anchors to the root; a trailing `/` matches a
directory and everything below it; `*` and `?` stay within a segment
and `**` crosses them; `[abc]` is a character class; `#` lines and
blank lines are skipped. Negation (`!`) is refused at construction
rather than half-supported. Forks and the session's own tag snapshots
(`ws.tags.at`) inherit the patterns. The store-level frozen opens have
no session to inherit from, so the patterns travel with the state
instead: `store.publish` records them with the version and
`store.tags.add(ws, name)` with the tag, and `Publication.open`,
`store.tags.at` and `store.resolve` on either one's ref open with them
unless the call passes `ignore=` (`ignore=()` for none). A
`session@commit` ref records nothing, and opens with what the call
passes. See `nontainer.ignore`.

**What is never saved.** `/tmp` is always there, but what is written in it
is saved with the session like any file outside the root. `scratch` names
folders whose files are not:

```python
ws = store.open("chat-42", scratch=["tmp/"])
ws.scratch   # ("tmp/",)
```

Their files are held in memory, up to 256 MB together, and are gone when
the workspace closes. No commit holds them, so a fork starts without them
and a checkout leaves them alone. A call that runs on a session of its own
shares them, and a scheduled run starts with none. The folder itself is
saved. The patterns are `ignore`'s, matched against the whole path, so
`tmp/` is `/tmp` and any folder named `tmp`. What is moved or copied out is
saved as usual.

Leave it off where the session is closed and opened again while an agent
works, since each close empties the folders. Agents are told to count on
`/tmp` only for the turn, whether or not it is set. It needs a provider
with `keep_scratch`, as kvgit's has; another refuses it with
`NotSupportedError`. See `nontainer.scratch`.

## `Workspace`

One instance == one session's world. Single-writer: mutating calls
hold the workspace's lock (`ws.lock`), so calls from several threads
serialize rather than interleave (see *The two tools*). Context manager
(`with ... as ws:` closes on exit).

The session's own state — the two tools, the commit flow, the lock —
is on the object; everything else is reached through a namespace that
says which seam it belongs to:

| | holds | |
|---|---|---|
| `ws.files` | the file surface | read / describe_many / write / edit / remove / put / get / list / exists / read_artifact / attach / detach / attachments / export / fs |
| `ws.index` | the agent's own git | stage / unstage / commit / status / discard / log / head / checkout / merge / apply |
| `ws.index.tags` | the agent's own bookmarks | add / list / info / delete |
| `ws.tags` | this session's tags | add / list / info / delete / at |
| `ws.runtime` | how code runs | the executor, commands, shell variables, the raw calls |
| `store.tags` | names that outlive the session | add / list / list_info / info / delete / at |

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
`ws.drain(timeout=10.0)` closes the same way, after confirming that
what the workspace's execution started is gone, and returns a
`DrainResult` (see `rt.drain` in [Runtime](runtime.md)).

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
ws.terminal(command: str, *, cwd: str | None = None) -> TerminalResult
ws.run_python(code: str, *, inputs: dict | None = None,
              keep: Collection[str] | None = None,
              cwd: str | None = None) -> PythonResult

# async host facades — run the sync execution in a thread so an
# event-loop host (FastAPI, etc.) stays responsive. Same results,
# same semantics; the agent's code is unchanged (still sync).
await ws.aterminal(command, *, cwd=None) -> TerminalResult
await ws.arun_python(code, *, inputs=None, keep=None, cwd=None) -> PythonResult
```

**Every call starts at the workspace root, or in the directory its
`cwd` names**, absolute or relative to the root. A `cd` (or `os.chdir`)
inside it lasts for the call only, and `result.cwd` says where the call
ended. A `cwd` that is not a directory fails the call without running
it. Nothing stores a cwd: a commit, a fork, a land and a reopen hold
none, so a call never starts where another left off, and calls running
side by side on forks can't race over it. On dud, an empty directory
made in the guest isn't on the host until it holds a file, so a `cwd`
naming one is refused until then.

Neither raises for agent-code failure — check truthiness. `inputs`
must be picklable data (per-call counterpart to the construction-time
`host_objects`, which are live resources).

`keep` names the bindings `result.namespace` carries (`None`, the
default: every one). Under process isolation the rest stay in the
worker, unpickled, so a caller that reads only a binding or two pays
nothing to serialize and transfer the code's scratch values. `ui` is
materialized either way, since its artifacts are part of what the call
did. The code starts with an empty `ui` dict, and one left empty isn't in
the result. The agent's `run_python` tool keeps only `ui`; apps dispatch and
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
quoting, ~50 builtins (via termish) plus injected commands. `cd`
persists across calls (and is committed with them on kvgit, so a
checkout restores it).
A reserved `python` builtin bridges into `run_python` with script
semantics: `python -c 'code'`, `python file.py`, or piped stdin;
stdout flows to the pipeline and the namespace is dropped. Running a
file sets `__file__` to its absolute workspace path and preserves the
command-line spelling in `sys.argv[0]`. Inline code and piped input
have no `__file__`. Unhandled exceptions exit 1. With [script exit
support](../quick-start.md#running-a-python-cli), `sys.exit(n)` returns
status `n` to the shell.

`run_python` scope: whitelisted `modules`, injected `host_objects`
(as bare names, and as `from host import db` — which a module on the fs
can use too), `cache` (when enabled), stdlib `open()`/`os` routed to the
workspace fs (monkeyfs), and imports of modules on the fs, resolved from
the workspace root (`from helpers import x` finds `<root>/helpers.py`
or a `<root>/helpers/` package). Script model:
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
    # failed silently or 2>&1 / 2>/dev/null / 2>file sent it elsewhere;
    # a rung running real bash merges stderr into stdout and keeps this
    # for its own notices (a timeout)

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
    exit_code: int | None = None       # explicit sys.exit status for
                                       # rt.exec_python in script mode
    # truthy iff error is None and exit_code in (None, 0)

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
read-only call, no-op edit, turn-mode committing (the turn's commit
carries the id instead: `turn.commit`, or what `ws.commit()` returns),
or an unversioned provider. Host-facing like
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
ws.files.describe_many(paths) -> dict[str, FileDescription]  # frozen workspaces only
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
ws.files.edit(path, old_string, new_string, *, replace_all=False) -> EditOutcome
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

On a frozen workspace with a [file index](../extending.md#frozen-file-descriptions),
build a manifest without downloading the files.

```python
with store.resolve(ref) as frozen:
    rows = frozen.files.describe_many(["app/index.html", "app/data.bin"])
    for path, file in rows.items():
        print(path, file.size, file.sha256)
```

Keys keep the spelling you supplied. Relative paths use the same working
directory as `read`. Missing paths, directories and files hidden by the
sparse view are omitted. Empty files have size zero and the SHA-256 of
empty bytes. Compare the returned keys as well as the descriptions when
checking two manifests.

The built-in kvgit provider reads the stored MonkeyFS metadata for the
selected paths. The digest covers the file bytes before kvgit encodes
them. Resolving a tag or publication uses the same lookup, including when
the authoring workspace ran in Dud. Describing files starts no guest.

An older file may have no stored digest. Requesting one such file raises
`NotSupportedError` for the whole batch. The file remains readable, and
rewriting it records a digest in the new revision. Live workspaces,
mount compositions and filesystems without this operation also raise
`NotSupportedError`. The caller decides whether to read and hash files.

Writes through `ws.files` are the same operation the file tools
perform: the single-writer lock is held for the call and the commit
flow runs when it lands. Reads take no lock and never commit.
`ws.files.fs` is the escape hatch below all of that — documented and
supported, but it writes straight to the provider, so a host thread
using it while agent calls run holds `ws.lock` itself. It bypasses the
workspace's *policy* gates — the view rule, the commit flow — and never
its frozenness: on a frozen workspace every mutating verb
(`write`, `makedirs`, `remove`, `rename`, …) raises `PermissionError`
naming the tag or commit it is frozen at, while reads pass through.

Cache key rules: str keys, no `__` prefix, no `/`; values validated
picklable at write (`CacheError` otherwise). Cache holds **data**;
reusable code belongs in `helpers/` files.

### Introspection

```python
ws.session: str
ws.caps: Capabilities         # what the PROVIDER can do
ws.root: str                  # the workspace root (see the factory)
ws.frozen: bool               # a read-only snapshot (tags.at, resolve,
                              # pub.open)
ws.store: Store | None        # the store this session was opened from
ws.inbox() -> Inbox           # its session's shared inbox, one per workspace
ws.provider: WorkspaceProvider   # the substrate under it
ws.runtime: Runtime           # how code runs against this state
```

What the runtime can do — `supports_commands`, `supports_ws_verbs`,
`executes`, `cache_enabled`, `python_config`, `guest_to_host`,
`app_driver`, `view_result_limit`, `view_deadline` — is read off
`ws.runtime` ([Runtime](runtime.md#runtime-wsruntime), and
[Introspection](runtime.md#introspection) for what it means).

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

`ws.caps` describes the substrate: versioning, staging, cheap forks,
merge, tags, the index. Execution capabilities are the runtime's
([why](runtime.md#introspection)).

### Extension surface

For embedders composing execution features *on top of* the workspace —
the apps extra is the reference consumer. Most callers never need
these; they are a documented, kept-stable contract so extensions don't
reach into internals (and stay portable across providers). The raw
execution path, `ws.runtime.exec_python` (no commit, no lock, and a
`view` for a restricted, budgeted call), is in
[Runtime](runtime.md#runtime-wsruntime); the lock is the workspace's:

```python
ws.lock: threading.RLock
    # the single-writer lock the mutating public methods hold. Hold it
    # for host-side/extension work that mutates the workspace (ws.files.fs
    # writes, ws.cache mutation, read-modify-write) and must serialize
    # with tool calls. RLock: safe to hold around locked public calls.
```

`with ws.rollback_if_clean() as rollback:` holds the same lock for one
operation. If the provider supports staging and starts clean, call
`rollback()` once inside the block to discard the operation's staged file
and cache writes. Otherwise `rollback` is `None`, which protects pending
work. Leaving the block does not commit or discard anything automatically.
External effects such as writes to a host database survive rollback.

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

    def with_mounts(self, *groups: Mapping[str, Mount]) -> Profile

    @classmethod
    def of(cls, ws: Workspace) -> Profile      # read one back
```

`profile.with_mounts(first, second)` derives a profile with independent
mount groups. It rejects duplicate, nested or noncanonical points, including
collisions with the original profile. It borrows the sources. See
[composing workspace recipes](../recipes.md) for lifetime and usage.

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

