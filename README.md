# nontainer 📦

**Versioned, forkable workspaces for code-using agents.**

Give any Python agent loop a stateful terminal and Python tool over a
workspace that commits files and cache together, forks in O(1), and
checks out as a unit. Run locally — where agent code can work through
whitelisted live host objects — or on a microVM while the workspace history
stays in the state layer.

Think of it as a fake little computer with branchable history, packaged as a
library. No Docker, cloud sandbox, or service required for the local default:
`pip install nontainer`.

> **Status: alpha.** Usable and tested end to end; the API will still
> move before 1.0.

## The core

Nontainer keeps three concerns separate:

| | Responsibility |
|---|---|
| **`WorkspaceProvider`** | Where files and cache live, and which history operations are real. The default [kvgit](https://github.com/ashenfad/kvgit) provider supplies cheap commits, forks, checkout, and history; other providers declare narrower capabilities rather than pretending equivalence. |
| **`Executor`** | Where terminal and Python code run and how they reach workspace state: locally through [sandtrap](https://github.com/ashenfad/sandtrap) and [monkeyfs](https://github.com/ashenfad/monkeyfs), or on a real machine through [dud](https://github.com/ashenfad/dud). |
| **Adapters** | How the two tools enter an existing agent loop: the core Python API, the shared `Toolset` any loop can call, an [agno](https://github.com/agno-agi/agno) toolkit built on it, or an MCP server. A loop wraps each run in a turn (`ws.turn(run_id)`), which lands one commit stamped with how the run ended. |

The model-facing surface stays small: a `terminal` and a `run_python` tool.
Unlike stateless sandbox calls, both are **stateful and bound to a session** —
the shell's `cd` sticks, files one call writes the next call reads, and a
`cache` dict persists for the whole conversation. Because that state is a
**versioned workspace**, each state-changing call can be committed as one
unit: the host can fork a session in O(1), check out any commit, or audit
its history without teaching the agent a version control protocol.

Delegation is the same idea one level up: a delegate
([`Sessions`](docs/sessions.md)) works on a fork, and the parent reads
its answer and decides what to merge. Words for an agent that is
already working, a person's follow-up, a parent's follow-up to a
delegate still working or a delegate's answer, go in
the session's [inbox](docs/api/inbox.md) and reach the model with its
next tool result. On a store, the inbox and the call table (the
calls a session runs, and its delegates' runs) can live in the kvgit
backend, shared by every process and host on it;
a delegate's run holds a lease there, so one whose process died is
reported as lost rather than waited on. A wake policy
(`nontainer.wake`) says whether what is left in the inbox when a turn
ends starts another turn.

> **What the sandbox is (and isn't).** In-process, the Python sandbox
> ([sandtrap](https://github.com/ashenfad/sandtrap)) is a **walled garden
> for cooperative LLM-generated code** — it gates what agent code can
> reach (modules, host objects, the filesystem) to an allowlist you
> control (safe stdlib on by default, everything else opt-in), not a
> hardened boundary against code *trying* to escape. That's the right
> posture for your own agent's code. For crash containment and
> kernel-enforced defense-in-depth around cooperative code, use
> `isolation="process"` / `"kernel"`. For actively untrusted code, or
> execution exposed to anonymous clients, step off the local model and
> use `DudExecutor()`'s microVM backend (see the
> [quick start](docs/quick-start.md)). Full framing in the
> [design notes](docs/design.md).

## What it looks like

```python
from nontainer import store

st = store()                        # default ~/.nontainer
ws = st.open("user-42")             # one session, one kvgit branch

ws.terminal("mkdir -p data && echo 'a,b\n1,2' > data/in.csv")
r = ws.run_python("""
import csv
rows = list(csv.reader(open('data/in.csv')))   # sees the shell's file
cache['n_rows'] = len(rows)                    # persists across the session
print(rows)
""")

r.commit                            # this call's commit; ws.checkout(it) restores it
ws.index.commit("baseline")         # or compose one and name it yourself

child = ws.fork("what-if")          # O(1) branch; the original is untouched
child.files.write("notes.md", "# findings\n")
child.index.commit("a thought")
ws.index.merge("what-if")           # and bring its work back
child.close()
```

The sandbox config, the backends, the executor rungs, the adapters and the apps loop are all in the [quick start](docs/quick-start.md).

## Related work

- **Cloud sandboxes** (E2B, Daytona, Modal, Fly Sprites): real isolation, real infra. They have persistence; none have history, forking, or in-process host-object access.
- **[mcp-run-python](https://github.com/pydantic/mcp-run-python)** (Pydantic): the incumbent local run-python (Pyodide-in-Deno). Stateless per call, no workspace, needs Deno.
- **[AgentFS](https://turso.tech/blog/agentfs)** (Turso): SQLite-backed agent FS + KV + SQL-queryable audit, snapshots by file copy. It comes at the problem from storage where nontainer comes from execution -- and nontainer runs on it as one of its backends.
- **[Val Town](https://www.val.town/)**: agents-deploying-endpoints as a polished cloud product (TS). The handler design here is the self-hosted, session-scoped, Python, versioned take on the same instinct.

## Part of the agex stack

nontainer composes [kvgit](https://github.com/ashenfad/kvgit), [monkeyfs](https://github.com/ashenfad/monkeyfs), [termish](https://github.com/ashenfad/termish), [sandtrap](https://github.com/ashenfad/sandtrap), and [reprobate](https://github.com/ashenfad/reprobate) -- each independently useful, each zero/minimal-dep -- and optionally [dud](https://github.com/ashenfad/dud) when the little computer should be a real one. [agex](https://github.com/ashenfad/agex) is the full agent framework over the same substrate; nontainer is the environment layer alone, offered to someone else's loop.

## Documentation

**Using it**

- [Quick Start](docs/quick-start.md) -- first workspace, sandbox config, backends, picking an executor rung, adapters, the apps loop
- [API Reference](docs/api.md) -- every class, method, and flag
- [Delegation](docs/sessions.md) -- subagents as branches: ask, read the answer, decide what to merge
- [Apps](docs/apps.md) -- handler contract, execution model, test_app, serving and threat model
- [agno sessions](docs/agno-sessions.md) -- the conversation in the workspace, so rewind and fork cover memory too

**What the agent sees**

- [Session commons](docs/commons.md) -- discover committed contributions from eligible sessions
- [ws-git](docs/ws-git.md) -- its git over its own session: every verb, what it prints, what it refuses
- [Unit tests](docs/testing.md) -- `ws-pytest` and `ws-vitest`: discovery, the flags, calling a handler with a fake, mocking at the fetch boundary

**Extending it**

- [Extending](docs/extending.md) -- the three seams (a new substrate, a new place code runs, the agent loop behind a delegation), and the harness contract with the scenarios that check it

**Why it's shaped this way**

- [Design notes](docs/design.md) -- execution model, commit granularity, tool exposure, and what's still ahead
- [Browser roadmap](docs/roadmap/browser.md) -- where browser-side serving and compute stand: what shipped, what is next, and the design behind both
- [Session commons](docs/roadmap/commons.md) -- how sessions could share libraries, test updates and report problems
- [One core with agex-ts](docs/roadmap/convergence.md) -- which parts both stacks share, which stay Python-only, and which are recipes
- [One Hub that also runs Python](docs/roadmap/one-hub.md) -- the plan for agex-studio's Hub to run Python through nontainer, on sandtrap first
- [The Hub's `python` command](docs/roadmap/hub-python.md) -- the design for that plan's second step
- [Commons services](docs/roadmap/services.md) -- proposed live app reads, explicit bindings and consumer discovery
- [Curation](docs/roadmap/curation.md) -- agents learning from each other's sessions: traces as files, a wiki, skills that ship code, and a gate with no answer key
- [Scheduled commands](docs/schedules.md) -- run a shell command later or on a cadence and wake the agent when it needs to act.
- [Compaction](docs/compaction.md) -- keeping a long conversation inside the context window: older turns folded into one summary for the model, the full transcript kept; nontainer keeps the record of each fold, and each loop folds its own way

**Seeing it run**

- [Tour](examples/tour.py) -- the whole surface end to end, with no LLM in the loop
- [Examples](examples/) -- live agno agents: a data analyst (`analyst.py`) and a build-and-verify web app (`webapp.py`)

## Install

Python 3.11 or later.

```bash
pip install nontainer            # workspace + terminal + run_python
```

The extras (agno, MCP, apps, AgentFS, dud, Postgres) are listed at the
top of the [quick start](docs/quick-start.md).

## Development

```bash
uv sync --extra dev --extra apps --extra agno --extra mcp --extra dud
uv run pytest -q -n auto      # one worker per core; drop -n for a single test
uv run ruff check nontainer tests && uv run ruff format --check nontainer tests
```

Include `--extra dud`: the DudExecutor tests guard themselves with
`importorskip`, so without it the whole real-machine suite skips
silently and the run is green for the wrong reason.

## License

MIT
