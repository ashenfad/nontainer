# Quick Start

nontainer gives your agent a fake little computer: a versioned
filesystem, a shell, and sandboxed Python — as tools for any
Python-based agent harness. No Docker, no cloud sandbox.

Python 3.11 or later.

```bash
pip install nontainer            # core: workspace + terminal + run_python
pip install nontainer[agno]     # + agno Toolkit adapter
pip install nontainer[mcp]      # + MCP server (python -m nontainer.adapters.mcp)
pip install nontainer[apps]     # + app handlers, ws-curl, Playwright test_app, serving router
pip install nontainer[agentfs]  # + AgentFS backend (agentfs-sdk)
pip install nontainer[dud]      # + real-machine / microVM execution
pip install nontainer[postgres] # + Postgres for the store (Store(kv="postgresql://..."))
```

## Your first workspace

```python
from nontainer import workspace

with workspace("demo", store="/tmp/nt") as ws:
    r = ws.terminal("mkdir -p data; echo 'a,b\n1,2' > data/in.csv; cat data/in.csv | wc -l")
    print(r.stdout)      # 2
    print(bool(r))       # True (exit code 0)

    r = ws.run_python("""
rows = open('data/in.csv').read().splitlines()
count = len(rows)
print(f"{count} rows")
""")
    print(r.stdout)          # 2 rows
    print(r.namespace)       # {'rows': [...], 'count': 2} — for YOUR code, not the model
```

Both tools share one world: files written by the shell are read by
python and vice versa, and `cd` is stateful across calls. Results
never raise for agent-code failure — check `r.exit_code` (terminal) or
`r.error` (python), or just truthiness.

## Running a Python CLI

The default local executor offers a subset of `argparse.ArgumentParser` in terminal
Python. Save a script and pass its arguments through the shell.

```python
ws.files.write("repeat.py", """
import argparse
p = argparse.ArgumentParser()
p.add_argument("word")
p.add_argument("--count", type=int, default=1)
args = p.parse_args()
print(args.word * args.count)
""")
assert ws.terminal("python repeat.py hi --count 2").stdout == "hihi\n"
```

`--help` writes to stdout and exits 0. Invalid arguments write usage and
an error to stderr and exit 2. `sys.exit(n)` ends the script with status
`n`, and `sys.exit("message")` writes to stderr and exits 1. Use ordinary
positionals, flags, defaults, types and choices. File expansion, `FileType`,
custom actions and subparsers are unavailable.

## The versioned workspace (kvgit backend, the default)

```python
from nontainer import workspace

ws = workspace("user-42")               # ~/.nontainer, branch per session
ws.terminal("echo v1 > report.md")
ws.run_python("cache['step'] = 1")      # cache: the persistent dict

# every mutating tool call is committed (autocommit=True)
for c in ws.log(limit=3):
    print(c.id[:8], c.info)

fork = ws.fork("what-if")               # O(1); shares storage
ws.checkout(c.id)                       # files + cache rewind together
```

Each `run_python` is a **fresh execution** — there's no resident REPL
holding variables between calls. State persists in three planes
instead, each with one job:

| plane | lifetime | what for |
|---|---|---|
| `result.namespace` | one call | handing values to the host |
| `cache` | session, **versioned** | data (picklable values) |
| files | session, versioned | artifacts; reusable code goes in `helpers/` |

So an agent's reusable code becomes a file under `helpers/` that later
calls `import`, and data it carries forward lands in `cache` — rather
than a REPL namespace surviving between calls. See the
[design notes](design.md) for why that shape.

The session's own verbs are on the object; the rest are grouped by the
seam they belong to — `ws.files` (read/write/edit/put/get/export),
`ws.index` (the staged set), `ws.tags` (this session's names), and
`ws.runtime` (how code runs: the executor, commands, shell variables).

Files live under the **workspace root** — `/workspace` by default
(`workspace(..., root=)`) — and every call starts there, so relative
paths just work (`ws.terminal(cmd, cwd="app")` starts one elsewhere; a
`cd` lasts for its call only). The root is the one absolute-path contract shared across
executors: a dud VM mounts its guest workspace at the same path, so
`/workspace/data/in.csv` names the same file whether agent code runs
in the local sandbox or a real machine.

## The store: what outlives one session

A `Workspace` is one session. The `Store` is the place those sessions
live in, and it owns the verbs about the *set* of them —
`workspace(...)` is sugar for opening one out of it:

```python
import nontainer

store = nontainer.store()            # default ~/.nontainer
ws = store.open("user-42")           # what workspace("user-42") does

store.sessions()                     # every session on the store
store.tags.add(ws, "v1")             # a name that outlives the session
snap = store.tags.at("v1")           # a frozen workspace at that name
ws.close()
store.delete("user-42")              # drop one, storage and all (close it first)
```

A tag is session-scoped by default and dies with the session;
`store.tags` is the store-scoped half — a publication that outlives it,
readable from any session on the store.

For scratch work and tests, keep the whole store in memory, so nothing
lands in `~/.nontainer`:

```python
store = nontainer.store(memory=True)   # sessions, history, publications
ws = nontainer.workspace("scratch", memory=True)   # the same, for one session
```

Nothing is written to disk, and the data lasts as long as the store
object does. A `workspace(..., memory=True)` owns its store, so closing
the workspace discards it.

## Fork, edit, merge

Delegation is a branch operation, not a VM operation. A fork is O(1), a
merge is three-way, and the whole thing is four verbs:

```python
from nontainer import store

st = store()
ws = st.open("user-42")
ws.files.write("/workspace/auth.py", "def login(): ...\n")
ws.files.write("/workspace/billing.py", "def charge(): ...\n")
ws.index.commit("baseline")             # the agent's own commit

# hand a delegate one file to work on: its BRANCH holds everything,
# its filesystem shows only the seed
child = ws.fork("refactor", inherit="fresh", paths=["auth.py"])
child.files.list("/workspace")          # ['/workspace/auth.py']
child.files.write("/workspace/auth.py", "def login(user): ...\n")
child.files.write("/workspace/notes.md", "why I did it\n")   # new: allowed
child.index.commit("refactored auth")

# see what it did before deciding — grouped by what you sent it to do
d = ws.diff(ws.head, child.index.head)
d.in_seed, d.elsewhere                  # {'/workspace/auth.py'}, {'/workspace/notes.md'}

ws.index.merge("refactor")              # or take a subset instead:
# ws.take("refactor", paths=["auth.py"])
child.close()
```

A merge takes only what has been committed, on both sides. Overlapping
edits come back as `<<<<<<<` markers *inside* the merge commit rather
than blocking it: `ws-git status` shows them as `UU`, the agent fixes
them with ordinary edits, and the next commit clears the merge context.
To read another session's tree in place without copying it:
`ws.files.attach("refactor", "reviews")`.

### Giving the agent the versioning verbs

The agent's half of this is `ws-git`, a terminal builtin the embedder
registers:

```python
from nontainer.wsgit import register_wsgit

register_wsgit(ws)                      # -> True: the shell answers now
ws.terminal("ws-git branch polish --paths auth.py")
ws.terminal("ws-git merge polish")      # ws-git help lists the rest
```

The rule: `ws.index` is the host's half and needs no switch — every
workspace whose backend has `caps.index` (kvgit does) has it. The
terminal `ws-git` exists only where `register_wsgit(ws)` has been
called, which no adapter does for you; until then the agent gets
`ws-git: command not found`. It returns whether the agent can type the
verb — True when it installed it and True when it was already there,
False on an executor that neither runs injected commands nor ferries
`ws-*` verbs into a guest, where nothing can be installed at all. Both
halves drive the same index, so host and agent see one composition. [ws-git.md](ws-git.md) is the reference for
the agent's half — every verb, what it prints, and what it refuses.

[examples/tour.py](../examples/tour.py) runs all of it end to end.

## Configuring the python sandbox

A safe stdlib set (math, json, csv, datetime, re, VFS-routed os/pathlib,
archives, ...) is granted by default — `import math` just works. Add
heavy libraries via presets, and anything else via modules/grants:

```python
import httpx
from nontainer import workspace, PythonConfig, ModuleGrant, Mount
from nontainer.presets import dataframes, plotting

ws = workspace(
    "analyst",
    python=PythonConfig(
        modules=[dataframes(), plotting(), ModuleGrant(httpx, network=True)],
        host_objects={"db": my_connection_pool},   # live objects, in-process
        timeout=30.0,
    ),
    mounts={"/data": Mount("/srv/datasets")},      # read-only host volume
)

r = ws.run_python("import pandas as pd; df = pd.read_csv('/data/big.csv')")
r = ws.run_python("rows = db.query('select 1')")   # your REAL pool
```

The same settings travel as one value, a `Profile(python=..., mounts=...)`:
pass it as `workspace(..., profile=)` or `store.open(..., profile=)`,
and read it back off a session with `Profile.of(ws)` to open another in
the same world.

Notes:

- `stdlib=False` gives a truly bare cell (no imports at all).
- Bare modules get no passthroughs; `ModuleGrant(..., network=True)`
  or `host_fs=True` grants per module. `host_objects` are live host
  resources — a superpower no cloud sandbox has.
- `host_objects` is fixed when the config is built: each executor takes
  its set when it opens, so a different set is a new config
  (`dataclasses.replace(python, host_objects={...})`). An entry may be a
  `HostObject`: `HostObject(rows, type=list[Row])` sends data of a
  declared type in by value on every rung, and `HostObject(db,
  stub=DbStub)` puts a typed class of yours in front of a live object.
  `PythonConfig(classes=[Row])` binds the classes agent code builds
  values of.
- Mounts are visible to BOTH tools and are not versioned; prefer
  `readonly=True` (the default) and copy inputs in when the agent
  should own them. `Mount(fs=obj)` mounts a filesystem object instead
  of a directory, read as the agent touches it (not on `DudExecutor`;
  see the [API reference](api/runtime.md#pythonconfig)).
- The sandbox is a walled garden for cooperative LLM-generated code
  (see sandtrap's security docs); `PythonConfig(isolation="process")`
  or `"kernel"` when you want real distance.

## Moving files in and out

```python
ws.files.put("~/Downloads/report.csv", "data/report.csv")   # host → workspace
data = ws.files.get("out/summary.md", "~/Desktop/summary.md")  # workspace → host
```

Or from the terminal: `tar -czf out.tgz out` then `ws.files.get("out.tgz", ...)`.

## Backends

| backend | what it is | versioning |
|---|---|---|
| `kvgit` (default) | one shared store, branch per session | ✅ commits, O(1) forks, checkout |
| `agentfs` | one SQLite file per session ([Turso AgentFS](https://github.com/tursodatabase/agentfs)) | ❌ (spike) — but SQL-inspectable |

Pick kvgit for fork/undo/history, and `agentfs` for the one-file-artifact
+ SQL-audit story. When agent code needs real files (sqlite, mmap, C
extensions), give it a writable `Mount`. Or implement
`WorkspaceProvider` and bring your own — the protocol is in
[extending.md](extending.md).

### Keeping history for growing files

The built-in kvgit store normally writes plain pickles. To share completed
chunks between versions of a growing log, set a byte threshold on the
writing store. For example, this enables chunking for files of 32 KiB
and up.

```python
from nontainer import Store

with Store("data", chunk_files_at=32 * 1024) as store:
    with store.open("agent") as ws:
        ws.terminal("echo done >> history.log")
```

**Upgrade all readers to Nontainer 0.33.2 or newer first.** This includes
workers, schedulers and readers of old snapshots. A custom kvgit repository
must register `AppendBytesCodec` for decoding. The option applies only to
writes through this store handle. Existing history stays unchanged. Omitting
the option resumes plain writes, but readers still need the codec for past
and present chunked files.

The minimum threshold is 1,024 bytes. Only file contents qualify. Cache
entries, conversation data and metadata keep their normal encoding.
kvgit 0.5.8 batches chunk reads across files for both live workspaces
and snapshots. Earlier compatible readers can issue a separate lookup
for each chunked file. A 32 KiB threshold is a starting point for growing
logs. Raising it keeps more small files inline. Chunking reduces retained
history for repeated appends. MonkeyFS still reads and hashes the entire
file on append.

## Where code runs (the `[dud]` extra)

The backend decides where state *lives*; the executor decides where
code *runs*, and the two are independent, because the versioning
semantics were always properties of the state layer and not of the
machine. The default is in-process. To run on a real machine instead,
hand the session a factory:

```python
from nontainer.executor_dud import DudExecutor

ws = workspace("user-42", executor_factory=lambda: DudExecutor())

# ... or the rung that needs no hypervisor, for dev and CI:
ws = workspace("user-42", executor_factory=lambda: DudExecutor(backend="subprocess"))
```

Same `terminal` / `run_python` tools, same commits, same O(1) forks.
What you buy is fidelity: C extensions, real subprocesses, sqlite on
real files, memory-mapped parquet — the workloads the in-process
emulation serves worst. What you give up is the local rung's policy
gating: a VM refuses what it cannot honour rather than narrowing it,
and `backend="subprocess"` has **no containment at all** — agent code
runs as you, with your network and your files. It buys fidelity, not a
boundary, which is why it is opt-in. For policy gating, crash
containment or kernel defense-in-depth without a VM, use
`LocalExecutor`, which is what you already have.

The rungs, the constructors, what a VM refuses and what it quietly
changes are in the [API reference](api/runtime.md#executors).

## Hooking up an agent

**agno:**

```python
from agno.agent import Agent
from nontainer import workspace
from nontainer.adapters.agno import WorkspaceTools

ws = workspace(session_id)
agent = Agent(model=..., tools=[WorkspaceTools(ws)])
```

**MCP** (Claude Code, or any MCP client):

```bash
python -m nontainer.adapters.mcp --session my-project --module math
python -m nontainer.adapters.mcp --session webdev --apps  # + ws-curl & test_app
```

**Any other loop:** `nontainer.adapters.tools.Toolset(ws).tools()` is
the same tools, defined once: each `Tool` has a `name`, a `description`,
a JSON Schema for its `parameters`, and a `call` (or `acall`) that
returns a `ToolOutput`. Wrap each run in `with ws.turn(run_id) as
turn:`, call `turn.deliver()` as each result lands (it returns any
notes waiting for the model, rendered, and the notes themselves, for a
user message after the round's tool results), and `turn.sending()` as
each model request goes out. The loop keeps
`images`, `written` and `is_error` itself. Ending the turn lands one
commit stamped with how the run ended. See the
[API reference](api/conversation.md#nontainerturns--the-turn-and-what-it-streams).

Agents also get `file_write` / `file_edit` tools in every mode — the
quoting-free path for multiline files and surgical exact-string edits
(the Claude-Code Write/Edit contract models already know).

Commit granularity is yours: the default commits every mutating
call (max durability); `tk = WorkspaceTools(ws, commit="turn")` plus
`Agent(post_hooks=[tk.end_turn])` gives the agex model — one commit
per agent turn, so checking out the commit before one undoes a whole
turn.

Words for an agent that is already working, a person's follow-up or a
delegate's answer, go in its inbox and reach it with its next tool
result, in a message of their own: wire `pre_hooks=[tk.begin_turn]` and `tool_hooks=[tk.deliver]`
beside `end_turn`, and call `tk.inbox.put(...)` from any thread.
`WorkspaceTools(ws, inbox=ws.inbox())` keeps the notes in the store
instead, shared by every process and host on it, and `nontainer.wake`
says whether the notes left over when a turn ends start another one.
See [Inbox and wake](api/inbox.md).

The conversation can live in the workspace too, so a checkout or a
fork carries the agent's memory along with the files:

```python
from nontainer.adapters.agno_db import KvgitSessionDb, fork_session

ws = workspace(session_id)
db = KvgitSessionDb(ws, db_path="/var/agno")   # agno's other tables go here
tk = WorkspaceTools(ws, commit="turn", session_db=db)
agent = Agent(model=..., db=db, session_id=ws.session, tools=[tk])

child = fork_session(ws, "what-if")            # files + chat, O(1)
```

One commit per turn then holds files, `cache` and the run agno just
persisted; `ws.checkout(commit)` restores all three and
`fork_session()` branches all three. Drive the fork with the same three
objects built over `child`. When agno's cross-session features matter — its
past-sessions tool, AgentOS, its own `fork_session` — use
`KvgitStoreDb` over the whole store instead of a db per workspace.
The reasoning is in [agno-sessions.md](agno-sessions.md); the shapes
are in the [API reference](api/adapters.md).

Values an agent wants *shown* go in a `ui` dict, which each run starts
with: anything that can
cross as data stays as it is, and a live object that cannot — a plotly
figure, a DataFrame, a matplotlib figure, a PIL image — is written to
`<root>/ui/<name>.<ext>` and the binding names where it went. The
adapters append one line to the tool result naming what was written,
so the agent can embed it in its reply. The full contract —
`ArtifactPath`, `read_artifact`, the note grammar — is in the
[API reference](api/adapters.md).

Tool exposure is automatic: a python environment with `cache`, host
objects or `classes` (the cache is on by default) gets a separate
`run_python` tool whose description explains the magic; a plain one
(`cache=False` and nothing injected) gets ONE `terminal` tool, with a
`python` builtin. Override with `tools="terminal"` / `"split"`.

## Apps: the agent builds and verifies a web app

Agents author full-stack apps: a no-build frontend plus **request
handlers** — serverless semantics, not resident servers. A file's path
is its route (`/workspace/app/api/scores.py` → `/api/scores`), and its
exported `get` / `post` are the verbs.

```python
from nontainer import store
from nontainer.adapters.agno import WorkspaceTools
from nontainer.apps import AppsConfig, enable_apps

APPS = AppsConfig()                       # build ONE; see serving below
st = store()
ws = st.open(session_id)
runtime = enable_apps(ws, APPS)           # registers ws-curl, ws-pytest, ws-vitest
agent = Agent(model=..., tools=[WorkspaceTools(ws, apps=runtime)])
```

The agent now has the full loop, no server anywhere:

```
echo 'def get(req): return {"ok": True}' > app/api/health.py
ws-curl $APP_ORIGIN/api/health           # test the backend instantly
# write app/index.html, then verify headlessly (screenshots included):
test_app([{"click": "#add"}, {"assert": "..."}, {"screenshot": true}])
```

`test_app` needs `pip install nontainer[apps]` and
`playwright install chromium`. Screenshots come back as real images
to vision models, and a request that failed is shown with its
handler's error; nothing is saved to the workspace.

> **`ws-curl` is a workspace verb.** It's a terminal builtin injected
> into termish and ferried into `DudExecutor` guests over hostcall — so
> it exists in the in-process shell and in guests running real bash.
> The tool description gates on `Executor.supports_commands` /
> `supports_ws_verbs` and simply won't teach it where it's absent;
> there, `test_app` is the verification path. Bare `curl` in a guest
> means the machine's own curl, not the workspace app.

To share an app, publish a **frozen snapshot** and mount the router:

```python
from nontainer.apps import build_router, mint_token

pub = st.publish(ws, "scoreboard")     # v1: a commit of app/ and nothing else
snapshot = pub.open(                   # frozen Workspace; immutable, so reuse it
    python=PythonConfig(host_objects={"db": db})   # the handlers' live store
)
token = mint_token()                   # the embedder's table maps token -> app

router = build_router(lambda t: snapshot if t == token else None, config=APPS)
app.mount("/apps", router)     # FastAPI or Starlette
# hand out: https://your.host/apps/{token}/
```

**Pass the SAME `AppsConfig` to `enable_apps` and `build_router`.** It is
one declaration governing two lifecycles: authoring drives `test_app` —
its request interception, the policy it enforces, and the agent's tool
description — while serving drives what a published snapshot is served
under. Two configs that disagree are an app that verifies green and
breaks published, and verification cannot catch it: the workspace
test_app runs against is not the one the router serves. Both default when
omitted, so a mismatch stays invisible until you customize one.

`AppsConfig()` is where the app becomes the embedder's rather than the
library's — which frontend the agent reaches for, which asset bytes are
served beside the app without entering the workspace, and the CSP both
walls enforce. `frontend_notes` states the approach and the libraries
and `static_assets` serves the bytes alongside the app; together they
are what a house design system rides on, and what makes an
**air-gapped** deployment work with no CDN in reach. Leave both unset
and agents get the built-in guidance — plain DOM first, Preact and
plotly from the CDN allowlist. Every field is in the
[API reference](api/apps.md); why each one exists is in
[apps.md](apps.md).

Serving is read-only and concurrent. Mutable app state does **not** go
in the workspace — it goes to an external store (a sqlite/postgres
client) injected via `host_objects`, and you tell the agent about it
with a `python_primer`. A publication carries the tree and nothing
else, and a live sqlite handle is not a file, so the objects are handed
over at the open as above; the same keywords work on `store.tags.at`
and `store.resolve`. See the `webapp` example for the full pattern.

See [apps.md](apps.md) for the full design (handler contract, frozen
serving, threat model) and the [API reference](api/apps.md) for every
signature.
