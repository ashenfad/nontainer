# Runtime and executors — API reference

Part of the [API reference](../api.md).

## `Runtime` (`ws.runtime`)

The executor half of a session. `Workspace` holds the state — the
provider, the lock, the commit flow, the cache key rules;
`Runtime` holds everything about *running code* against it.

```python
Runtime(ws, *, executor=None, python=None, mounts=None,
        commands=None, max_observation=32_000)

rt.workspace -> Workspace          # the workspace whose state it runs on
rt.executor -> Executor            # the bound executor
rt.executes -> bool                # False where there is nothing to run
                                   # (a publication with no app/api/
                                   # handler): every execution raises
rt.python_config -> PythonConfig
rt.max_observation -> int          # output budget, in characters
rt.supports_commands / rt.supports_ws_verbs -> bool
rt.guest_to_host(path) -> str | None   # a guest path as the host spells
                                       # it; None in-process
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
rt.exec_python(code, *, inputs=None, stdin=None, argv=None,
               echo=None, view=None, keep=None,
               whole_output=False) -> PythonResult
                                            # raw: no lock, no commit
rt.exec_shell(script) -> TerminalResult     # raw: no lock, no commit
rt.register_command(name, fn, *, rebind=None, in_place=False) -> None
rt.in_place_commands -> frozenset[str]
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
rt.interrupt(*, grace: float | None = None) -> bool
                                      # stop the code running now;
                                      # whether any was running
rt.interrupts -> int                  # how many times interrupt() was
                                      # called (a test_app run watches it)
rt.close() -> None
rt.drain(timeout: float = 10.0) -> DrainResult  # close, then confirm what
                                      # execution started is gone
```

Use `rt.register_command("report", report, in_place=True)` for a command
that needs the live workspace. With `Toolset(calls="fork")`, a terminal
script naming it runs in full on that workspace. Forks and snapshots
omit the command. To provide a child with its own instance, pass a
`rebind(child)` factory that registers a fresh command on the child.
Ordinary registrations without either option copy across as-is.

Executors never commit. A runtime returns results and the workspace
decides what becomes a commit — which is why `ws.terminal` and
`ws.run_python` (the committing verbs) stay on `Workspace` and the raw
ones live here. There are no delegates on `Workspace` for the rest:
`ws.runtime.exec_python`, `ws.runtime.register_command`,
`ws.runtime.env` and `ws.runtime.python_config` are where they
are because the executor, not the substrate, is what answers.

**`rt.exec_python`** is the raw execution path that extensions
composing on the workspace use (the apps extra is the reference
consumer). `view` (a `ViewSpec`) requests a restricted, budgeted
execution — a read-only fs/cache view, a tighter timeout/tick budget,
contract classes in scope, the size of bytes value it must carry back
(`result_bytes`), a hard deadline (`deadline`, where
`rt.view_deadline`) — and is executor-neutral: no sandbox object
crosses the seam. `echo` overrides expression echo for the call;
`stdin`/`argv` expose sandtrap's synthetic `sys`, and the error's
traceback names the script `argv[0]`, as the terminal's `python` does.
`whole_output=True` returns stdout and stderr uncut, for output that goes
on to a pipe or a file. More than 32 million characters is an error. It is safe to call
concurrently with a `view` (frozen app serving does); callers whose
work mutates the workspace hold `ws.lock`.

<a id="introspection"></a>
**What a workspace's executor can do is read off the runtime, not
`ws.caps`,** which describes the substrate. Execution capabilities
belong to the executor rather than to where state lives, so the same
workspace answers differently under a different `executor_factory`.

**`rt.supports_commands`** — whether injected terminal commands
(`commands=`, `ws.runtime.register_command`) actually reach the shell —
is an `Executor` capability, declared the way `ws.caps` declares a
provider's:

| Executor | `supports_commands` | why |
|---|---|---|
| `LocalExecutor` | `True` | termish receives the mapping, so an injected command is a real command |
| `DudExecutor` | `False` | a guest runs actual bash, so injected commands don't reach it — but `ws-*` verbs (ws-git, ws-curl, ws-pytest) ferry in over hostcall |

Tool descriptions gate on it — the apps primer teaches `ws-curl` only
where it exists (injected commands, or the `ws-*` ferry on guests,
`supports_ws_verbs`), since promising an agent a command that answers
`command not found` costs it turns.

On an executor without it, `test_app` is the verification path.
Importing a handler module and calling its verb by hand is *not* an
equivalent substitute: it skips routing and runs GET without its
read-only filesystem, so it can pass on code the real request path
rejects.

**`rt.guest_to_host(path)`** maps a guest-absolute path back to the
host's spelling, for answers that carry the guest's paths (a traceback
frame, a shell's cwd). `None` where there is nothing to map: an
in-process executor has one spelling, and a path outside the workspace
has no host twin.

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
starts with the first execution that needs it, not at open: a
workspace opened to read files, serve a snapshot or list history never
starts one. The sandbox and its policy are still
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
session worker `run_python` runs on, once started. It returns how many
it closed, and 0 wherever there is nothing idle to release — in-process
isolation, a static publication, a closed runtime, `DudExecutor` (one
guest serves every call) and any executor that does not declare
`reap_idle` — so an embedder calls it on every workspace it holds open
without asking which rung each is on.

Nothing calls it for you. An expiry checked when the next request
arrives would fire only under traffic, and the memory worth reclaiming
is the memory held while nothing is happening, so the embedder
schedules it on the timer it already runs for the call table's `sweep` and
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
call, so one long call (a matrix decomposition, a slow regex) still
runs out; `DudExecutor` has the guest kill the process at once. It
doesn't take the workspace's lock, which the running call holds, and is
safe from any thread. A call that has not reached its sandbox yet is
not touched, so a host stopping a turn calls it again until the call
returns.

Pass **`grace`** to not wait such a call out: `rt.interrupt(grace=0.5)`.
Under process or kernel isolation, a call still running that many
seconds later has its worker killed. The files it had written and closed
are kept, but its output is lost with the worker, and the next call
starts a fresh one. A call that stops in time keeps its output and its
worker. Interrupting again never puts the kill off. With
`isolation="none"` there is no worker to kill, and `grace` changes
nothing.

A call that runs no sandboxed code can't be stopped that way, and
watches **`rt.interrupts`**, the number of times `interrupt()` has been
called, instead. The agent's `test_app` (the toolset's) notes the count
when the call begins, and its browser run stops once the count moves,
failing the action in progress as cancelled. It holds no workspace
lock, so a host that interrupts only while the lock is taken should
interrupt once whenever it stops a turn with a call in flight.

A call the toolset runs on a fork for this workspace
(`Toolset(calls="fork")`) is not interrupted: it runs in the fork's
runtime, and may be an earlier turn's, left running in the background.
Killing its row in the call table (`CallTable.kill`) stops it.
`rt.drain()` drains that runtime as well, within the same
`timeout`, answering the less certain of the two results. So is a
finished call whose processes were still ending when it returned: its
runtime stays with this one until they are confirmed gone. That call
doesn't hold this workspace's lock either.

**`rt.drain(timeout=10.0)`** closes the runtime, then waits for
confirmation that every process its execution started is gone, for a
host that runs one job at a time and admits the next only once the last
has left nothing running. On `LocalExecutor` that needs
`PythonConfig(supervise_tree=True)` (Linux, process or kernel
isolation; anywhere else the workspace refuses to open): each worker then runs under a supervisor that ends whatever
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
confirms at once. `outcome.confirmed` is the status test, and
`workers`, `helpers` and `killed` count the workers confirmed gone, the
processes they left running, and how many of those had to be killed
after `tree_grace`. Processes the host starts itself, for a host object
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
`stub=` crosses as [`PythonConfig`](#pythonconfig) describes. What a
workspace's executor can do is readable on the runtime
([Introspection](#introspection)).
Writing an executor of your own is
[extending.md](../extending.md#executor--where-code-runs).

## `PythonConfig`

```python
@dataclass(frozen=True)
class PythonConfig:
    modules: Sequence[ModuleType | ModuleGrant | Sequence[...]] = ()
    stdlib: bool = True                     # curated safe-stdlib set
    subprocess: bool = False                # workspace terminal from Python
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
    supervise_tree: bool = False            # account for what workers start (drain)
    tree_grace: float = 1.0                 # seconds from SIGTERM to SIGKILL
```

- `stdlib=True` (default) grants the curated safe-stdlib set
  (`nontainer.presets.STDLIB`): math/statistics/decimal/fractions,
  random (minus global seed/state), collections/itertools,
  heapq/bisect, `copy.copy(x)` and `copy.deepcopy(x)` for built-in data
  (lists, dicts, tuples, sets, frozensets, bytearrays and scalar values).
  Deep copies preserve shared references and cycles. Custom copy and
  serialization hooks and caller-provided memo dictionaries are unsupported.
  Also included are narrow functools (`partial`, `reduce`, `lru_cache`,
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
  gzip/zipfile/tarfile. The default preset also includes
  `tempfile.TemporaryDirectory`, `NamedTemporaryFile`, `mkdtemp` and
  `gettempdir`. Paths use the workspace filesystem. Use context managers
  for cleanup and flush a named file before reopening it by name.
  `stdlib=False` gives a bare cell.
- [Workspace subprocesses](#workspace-subprocesses) let ordinary scripts
  invoke terminal commands and read workspace environment variables.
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
  names (`"DataFrame.eval"`, `"pandas.core*"`).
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
  refused when the workspace opens (`ValueError`), and a workspace `host.py` (or `host/`) comes
  back as an execution error naming the rule — `import host` resolves
  the injected objects ahead of the workspace tree, so the file would
  never run and nothing would say why.
- Kernel caveat: with `isolation="kernel"`, ANY network/host-fs grant
  disables that kernel restriction for the whole worker (seccomp/
  Landlock are monotonic). nontainer emits a `RuntimeWarning` when the
  workspace opens with such a config.
- `memory_limit_mb` (process/kernel only) bounds how far the worker's
  memory may grow during one execution, enforced by the kernel on Linux.
  With `isolation="none"` it is refused when the workspace opens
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
  a worker starts many times faster and holds a fraction of the memory.
  It applies to **every** worker, including the session worker each
  workspace holds from its first execution on, so across many open
  workspaces it moves more memory than `warm_view_workers` does.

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
- `supervise_tree` (process/kernel only, Linux only) runs each worker
  under a supervisor that ends whatever the worker left running when
  it exits, `SIGTERM` and then `SIGKILL` after `tree_grace` seconds, so
  [`rt.drain`](#runtime-wsruntime) can confirm the processes are gone.
  Asked for in-process it raises `NotSupportedError` at open, and off
  Linux sandtrap's `IsolationUnavailable`.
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

### Workspace subprocesses

Set `PythonConfig(subprocess=True)` to let ordinary `run_python` and
terminal Python scripts run Termish builtins and the workspace's registered
commands. This includes commands the embedder adds later through
`ws.runtime.register_command`. Inside a script, use
`subprocess.check_output(["help"], text=True)` to discover commands.

For example, enable apps with a
[test environment](../apps.md) called `test`. A script can then check
the same preview records that the browser and `ws-pytest` see.

```python
import json
import os
import subprocess

url = os.environ["APP_ORIGIN"] + "/api/lessons"
response = subprocess.run(
    ["ws-curl", "--env", "test", "-w", "\\n%{http_code}", url],
    capture_output=True, text=True, check=True,
)
body, status = response.stdout.rsplit("\n", 1)
assert status == "200", response.stderr
lessons = json.loads(body)
```

**Commands retain their normal effects.** When apps are enabled,
`ws-curl` can make live requests. Pass `--env test` on each
preview request. `ws-env reset test` clears the test data without
changing the default for later requests.

The option defaults to `False`. Use `LocalExecutor` with the standard Python
policy. Frozen snapshots, app handlers and other restricted views do not
receive the injected module or the environment. Dud uses its own shell
and refuses this option.

Commands share workspace files. A child command's `cd` lasts for that
command only. Two constraints apply even through `command`, `find -exec`
and `xargs`.

- The active Python worker cannot run a second script. The `python` and
  `python3` bridges are absent. Commands such as `ws-pytest` and `ws-curl`
  can still use their separate execution views.
- The outer call owns the commit. For example, `ws-git add`, `status` and
  `diff` work. Run `ws-git commit`, merges, history restores and stash
  push or pop directly in the terminal. An embedder command can write
  files with `ws.files.write`. Those writes join the outer call. Avoid
  calling `ws.commit()`, `ws.terminal()` or `ws.run_python()` on the
  active workspace.

`subprocess.run` and `check_output` take a list or tuple of literal
strings. Termish runs one command in the current workspace directory.
There is no host process, executable search or shell expansion.
Use `input`, `text`, `capture_output`, `stdout=PIPE`, `stderr=PIPE` and
`check`. A checked failure raises `CalledProcessError`. The outer Python
call owns the workspace commit. Each call gets a copy of workspace
variables in `os.environ` and `os.getenv`, including `HOME` and `PWD`.
Changes to that copy stay in Python. Nested commands use workspace values.

Each Python call can issue up to 32 subprocess requests. A request
such as `xargs` can itself run multiple commands. Each request accepts
up to 4,096 arguments including its name and 1 MiB of arguments plus stdin.
The 1 MiB combined output limit is checked after capture, so a failed
call may already have written data. The time check runs before dispatch
and cannot interrupt a running command.

## Skills (`nontainer.skills`)

Claude-Code-compatible skills: `<root>/skills/<name>/SKILL.md` with a
`name`/`description` frontmatter, plus any reference files beside it.
The agno toolkit appends a catalog of them to its instructions;
reading one needs no tool beyond the terminal.

```python
skills.mounts(*sources, root="/workspace") -> dict[str, Mount]
skills.mounts_from_modules(python_or_modules, *, root="/workspace") -> dict[str, Mount]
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
from a zip). Both raise `ValueError` for two skills with one name, and
`mounts` also for a source that is not a directory on disk or holds no
skill.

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
plotting(*, plotly=None)  # matplotlib: Agg-pinned + font cache warmed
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
`nontainer.workspace`, or one of your own: `Store(provider_factory=)`,
or `workspace(provider=)` for one session.
Two ship:

| backend | what it is | pick it for |
|---|---|---|
| `kvgit` (default) | one shared store, a branch per session | fork, undo, history, merge, tags |
| `agentfs` | one SQLite file per session ([Turso AgentFS](https://github.com/tursodatabase/agentfs)), the `[agentfs]` extra | the one-file-artifact and SQL-audit story |

They declare what they can do rather than pretending equivalence, and
`ws.caps` is that declaration:

| | versioned | staging | index | cheap_fork | merge | land | tags | sql_audit |
|---|---|---|---|---|---|---|---|---|
| Kvgit | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ |
| AgentFS | ❌ (spike) | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | ✅ |

A verb a backend lacks raises `NotSupportedError` naming the
capability, so a narrower substrate is a smaller surface rather than a
worse emulation. What each flag gates — `caps.merge`, for one, covers
more than `merge` — is in
[extending.md](../extending.md#what-each-capability-gates).

`KvgitProvider.open(path, session=..., codecs="scientific")`, built
through a `provider_factory`, enables numpy/pandas chunk dedup
(requires `kvgit[scientific]`); the stores nontainer builds itself use
pickle.

Writing a provider of your own — the protocol, the two commit
primitives, the read views, each bundled provider's constructor and
`delete` — is in [extending.md](../extending.md).

