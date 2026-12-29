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
- **It starts on sandtrap with process isolation,** and a short list of
  libraries that keep to the session's files. `dud` stays possible behind the
  same contract.
- **Apps stay JavaScript.** Python prepares data for them. Python handlers wait
  for an app that needs one.
- **The library list is the protection.** It guards against mistakes, and
  [not against hostile code](#what-this-protects-against).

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
session, or fails with a clear message.** sandtrap uses monkeyfs to redirect
Python's own file calls. A library that opens files from native code goes
around that, unless nontainer redirects it too or blocks the function.

| Libraries | Status |
| --- | --- |
| numpy, pandas, pyarrow | Ready, as `presets.dataframes()`. It redirects pyarrow's native file access, including pandas' Parquet files |
| matplotlib, plotly | Ready, as `presets.plotting()` |
| scipy, scikit-learn | Probably easy, since they mostly work in memory. They need a preset and the test |
| polars | Needs its path-based readers and writers redirected, as for pyarrow, or blocked |
| DuckDB, `sqlite3` | Left out. Opening files natively is central to both. `db` covers the app's own data |

The test is a suite that tries each library's readers and writers on real files
outside the session. **It runs again whenever a library's version changes,**
since a new release can add a way in. It is `tests/test_library_files.py`, and
[it found gaps](#evidence) that the first probes had missed.

The Hub's owner can shorten the list. Adding to it takes a passing test. An
agent can't install a package.

## What this protects against

The Hub sets `isolation="process"`, as nontainer-studio does. nontainer's own
default is `"none"`, so the Hub must ask for it. Agent code then runs in a
separate process, and a crash there doesn't take the Hub down.

**This guards against mistakes, not hostile code.** Process isolation adds no
limits from the operating system. A gap in one library could reach the owner's
files or the network, and an agent that reads the web can be misled into looking
for one. sandtrap's
[security notes](https://github.com/ashenfad/sandtrap/blob/main/docs/security.md#threat-model)
say the same. nontainer-studio already runs on this trust. It suits an owner's
own Hub, and the setup should say so plainly.

Two cheap steps limit the harm:

- **Python gets a process of its own,** apart from the Hub's, with none of the
  Hub's API keys in its environment.
- **Grants stay narrow.** No library gets the network or the real disk.

Two limits still need an answer:

- **Runaway native code.** A long loop inside a library runs past sandtrap's
  timeout. The Hub needs a deadline that kills the worker, and **Stop** must do
  the same.
- **Memory.** `memory_limit_mb` isn't reliable on macOS.

**`isolation="kernel"` could come later, as an extra layer.** It would block the
network today. It doesn't limit file access yet, because sandtrap applies that
limit only when the session's files are a real folder, and nontainer keeps them
in a virtual filesystem. sandtrap could learn to block the real disk in that
case too.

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
- The Hub runs work that its owner doesn't trust, or has to hold against hostile
  code.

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

### 1. Test the libraries

Turn the probes behind this page into the suite, and cover every file reader
and writer of the ready libraries. Fix or block whatever fails.

*Done when* the suite passes under process isolation on macOS and Linux, and
runs in CI when a library's version changes.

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
- **The ready libraries needed work.** A first set of 39 probes found no way to
  a real file, but it only looked at absolute paths and errors. The test suite,
  which also checks that each function works on the session's own files, found
  several: `numpy.savetxt` wrote to the real disk, a pickle ran code, and
  matplotlib could start other programs. They are closed, apart from
  `DataFrame.query`, which can still call a function the sandbox refuses.
- **A library that isn't safe does get out.** `sqlite3`, allowed on purpose, read
  and wrote files outside the session, with process and with kernel isolation.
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
