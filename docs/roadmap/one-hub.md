# One Hub that also runs Python

**Planned, nothing built.** An
[agex-studio](https://github.com/ashenfad/agex-studio) Hub runs a person's
sessions on their own computer, and its agents write TypeScript. This plan
adds Python for data work, run by nontainer. It doesn't merge the two stacks.

[One core for nontainer and agex-ts](convergence.md) covers what the two
libraries share. This page covers where their servers go.

## The short version

- **One Hub owns the sessions.** It is agex-studio's. It keeps the files, the
  history, the clock and the paired devices.
- **Python is a second way to run code in a session,** beside `run_ts`. An
  agent uses it on the same files and the same app database.
- **It starts on sandtrap,** with a short list of libraries. `dud` stays
  possible behind the same contract.
- **Apps stay JavaScript.** Python prepares data for them. Python handlers wait
  for an app that needs one.
- **Native code must be kept off the owner's files first.** Today
  [it isn't](#before-it-runs-on-a-real-hub).

## Why one Hub

The two studios began far apart: one a Python server, the other a page with no
server. A Hub is a server too, so they now build many of the same features
twice.

| Choice | Result |
| --- | --- |
| **One Hub, two languages** | Each Hub feature is built once. Python arrives as a small, optional part |
| Two Hubs, one protocol | The page could connect to either, but every Hub feature is still built twice |
| One storage layout | Either stack could open the other's sessions. It takes a migration of existing stores and still leaves two servers |

kvgit's format is already the same in both languages, but what each stack
stores in it is not. File keys, encodings and conversation records all differ.
With one Hub, only one side writes the store, so none of that has to change.

agex-studio once ran Python through Pyodide, and its rebuild chose a single
kernel. That suited a page with no server. A Hub can run ordinary Python with
its native libraries, so Pyodide isn't needed. Studio without a Hub stays
TypeScript only.

## The contract

An agent runs `python` in the terminal:

```bash
python stats.py | tee summary.txt
```

```python
# stats.py
import pandas as pd
from host import db

sales = pd.DataFrame(db.query("SELECT day, n FROM sales"))
sales.to_csv("app/sales.csv", index=False)
print(sales.n.mean())
```

Behind it:

1. The Hub sends the session's files, or only what changed since the last call.
2. Python runs, and its calls to `db` go back to the Hub.
3. Python returns its output and the files it changed.
4. **The Hub makes the commit,** one for the whole terminal command. Python
   never writes the store.

An error behaves as it does in `run_ts`: the agent sees the traceback, and
files written before it are kept.

**Agents should see nothing specific to sandtrap,** so that `dud` can replace
it. The skill teaches relative paths, `from host import db` and scripts that
save what they need. It doesn't promise that a variable lasts between calls.

A `python` command comes before any `run_python` tool. It works in pipes and
scripts, and needs no change to agex-ts.

## The libraries

**A library joins the list when a test shows that its file access lands in the
session, or fails with a clear message.** sandtrap redirects Python's own file
calls. A library that opens files from native code goes around that.

| Libraries | Status |
| --- | --- |
| numpy, pandas, pyarrow | Ready, as `presets.dataframes()`. It redirects pyarrow's native file access, including pandas' Parquet files |
| matplotlib, plotly | Ready, as `presets.plotting()` |
| scipy, scikit-learn | Probably easy, since they mostly work in memory. They need a preset and the test |
| polars | Needs its path-based readers and writers redirected, as for pyarrow, or blocked |
| DuckDB, `sqlite3` | Left out. Opening files natively is central to both. `db` covers the app's own data |

The Hub's owner chooses the list. An agent can't install a package.

## Before it runs on a real Hub

**sandtrap's strictest setting doesn't protect files here.** With
`isolation="kernel"`, the operating system limits a worker's file access only
when the session's files are a real folder. nontainer keeps them in a virtual
filesystem, so sandtrap skips that limit. It still blocks the network.

In a test on macOS, `sqlite3` was allowed on purpose. It then read and wrote
files outside the session. The library list is therefore the only thing
between Python code and the owner's files, and a Hub's folder holds API keys.
One gap in one library would be enough.

A virtual filesystem should make a strict limit easier, because the session's
code has no need of the real disk. The worker needs to read Python and its
libraries, and to use a private temporary folder. So:

- **sandtrap should offer that limit** for a virtual filesystem, on macOS and
  Linux.
- **The library list becomes the second layer,** and mostly there to give a
  clear message.
- **A Hub refuses to run Python without it.** It doesn't fall back.

**Even then, sandtrap is meant for cooperative code.** Its
[security notes](https://github.com/ashenfad/sandtrap/blob/main/docs/security.md#threat-model)
say so, and add that code which escapes its Python layer could run in the
process that started the worker. So keep that process apart from the Hub's own,
with no keys in it.

An agent that reads the web can be misled into writing hostile code, and the
Hub runs its TypeScript in a sandboxed browser with no network. Before Python
is on by default, compare the two and write down what the owner is trusting. If
sandtrap isn't enough, that is a reason for `dud`.

Two smaller limits also need an answer:

- **Runaway native code.** A long loop inside a library runs past sandtrap's
  timeout. The Hub needs a deadline that kills the worker, and **Stop** must do
  the same.
- **Memory.** `memory_limit_mb` isn't reliable on macOS.

## Apps

**Python prepares, and the app presents.** A script writes a small result to
`db` or to a file under `app/`, and the page reads it. The app still works
offline on a paired device. If its data is in files, it can also be published
as a static page.

This covers a report, a dashboard refreshed each morning, or a table of
predictions made ahead of time.

It doesn't cover an answer that needs Python at the moment someone asks, such
as scoring new input with a trained model. If an app needs that, it can have
Python handlers, using
[the contract both stacks share](convergence.md#the-contract):

- **They run on sandtrap,** even if `python` moves to `dud`. A page may make
  several requests at once, and [dud took far longer](#evidence) for each.
- **They get no native file access.** `ws-curl` and `test_app` use the same
  runtime, so an agent finds a problem while building.
- **Other sessions come first,** through `ws-service`. A page that calls its own
  Python handler can't work offline or be published as a static page, so that
  choice stays
  [open](convergence.md#still-open).

## When to add dud

`dud` gives an agent real Python on real files, in a small virtual machine or in
a plain process with no isolation. Only the virtual machine suits a Hub. Any of
these would be reason to add it:

- Real work needs DuckDB, polars reading large files itself, or a package that
  can't pass the library test.
- Agents need real `bash` or other programs.
- The Hub runs work that its owner doesn't trust.

nontainer already runs both behind [one interface](../extending.md), so the
contract above holds. It could be a choice for each session. Its costs are a
slower call, a virtual machine to set up, and packages fixed when its image is
built. The virtual machine hasn't been tried for this plan.

## What happens to each project

| Project | Role |
| --- | --- |
| agex-studio | The one Hub and its page |
| agex-ts | Sessions, tools and `run_ts`, as now |
| nontainer | A Python library for hosts that embed agents, and the Hub's Python. It no longer needs every Hub feature |
| nontainer-studio | Unchanged for now. It folds in once the Hub covers what people use it for |

One thing nontainer-studio does has no match on a Hub: a published link that
keeps serving Python handlers and live data. Settle that before retiring
anything.

## Build order

### 1. Close the file gap

Add the limit to sandtrap for virtual filesystems. Then turn the library test
into a suite that every library on the list must pass.

*Done when* `sqlite3`, allowed on purpose, can't read or write a file outside
the session on macOS or Linux.

### 2. Python on the Hub

- A small nontainer program that the Hub starts when Python is first used, and
  keeps running. Each session has its own worker.
- The `python` command, with files, `db` and the libraries marked ready.
- Only changed files are sent each way.
- **Stop**, a deadline and a crashed worker all leave the session usable.
- Charts reach the chat the way they do from `run_ts`.
- A short skill on when to use Python, and how to hand results to an app.

It is off unless the owner sets it up. The Hub runs as it does now without it.

*Done when* an agent analyses an uploaded file with pandas, and shows the result
in an app that still opens offline.

### 3. Use it

Run a lab round on a Hub that compares the same data tasks with and without
Python. Use it for real work too, and note which libraries agents reach for and
don't have.

*Done when* those notes say whether Python earned its place, and which library
comes next.

### 4. Decide the rest

Choose on evidence from step 3: polars, `dud`, Python handlers, and what becomes
of nontainer-studio.

**If Python sees little use, stop there.** nontainer stays a library, and
matching the Hub feature for feature is no longer a goal.

## Still open

- **Where Python comes from.** The Hub is a Node program. Its owner needs a
  Python environment with the right packages, and a simple way to get one.
- **What `db` looks like.** In `run_ts`, `query` is awaited and returns
  `{ rows }`, each row an object. nontainer-studio's returns a list of tuples.
  The proposal is a plain call that returns a list of dicts, which pandas takes
  as it is, with the same SQL and the same limits as `run_ts`.
- **Python in scheduled commands.** A nightly refresh is a good use. It should
  follow whatever limits the Hub puts on other unattended work.
- **Large files.** Sending changes helps, but a session with gigabytes of data
  hasn't been tried.

## Evidence

These are small trials on one Mac, with throwaway scripts and data.

- **Shared stores need work.** nontainer opened a store that `@agex-ts/world`
  had written, and listed no sessions. Through a small adapter, plain Python
  kvgit read the session's files and committed one that TypeScript then read.
- **Python fits in a TypeScript session.** In an `@agex-ts/world` session, a
  `python` command read a file and the database with pandas and wrote a CSV.
  The whole terminal command made one commit. agex-ts was not changed.
- **Native code escapes the virtual filesystem.** With process and with kernel
  isolation, `sqlite3` read and wrote files outside the session. Python's own
  `open()` and pandas' Parquet reader could not.
- **sandtrap is fast once its worker is running.** The same handlers, called
  five times each:

| Handler | sandtrap, process or kernel | `dud`, plain process |
| --- | --- | --- |
| Reads `db` | 1–2 ms | About 320 ms |
| Uses pandas | 1–2 ms | About 1,170 ms |
| Reads a CSV with pandas | About 2 ms | About 1,200 ms |

A session's first call to sandtrap took up to 1.4 s, and a handler's first call
up to 20 ms. `dud` starts Python for each call, so it imports pandas each time.

Not tried: `dud` in a virtual machine, a real Hub, a model using any of this,
large sessions, or stopping a call partway.
