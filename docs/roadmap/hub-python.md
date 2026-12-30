# The Hub's `python` command

**Design, nothing built.** This is step 2 of
[One Hub that also runs Python](one-hub.md#2-python-on-the-hub): an agent in an
[agex-studio](https://github.com/ashenfad/agex-studio) session runs a Python
script on that session's files and app database. A throwaway prototype ran the
main parts, and [what it showed](#what-the-prototype-showed) is at the end.

## The short version

- **Python reads and writes the session's files through the Hub, as it needs
  them.** Nothing is copied over first, and nothing is collected afterwards.
  `run_ts` already works this way.
- **One Python program serves the whole Hub.** It loads the libraries once.
- **Each `python` call gets a fresh worker process,** as a real `python` would.
  Starting one took about 20 ms.
- **Stop kills that worker** and touches no other session.
- **agex-ts doesn't change.** The Python libraries need
  [eight changes](#what-has-to-be-fixed-first) first. nontainer 0.37.2 has
  five, and its next release has the rest.

## What an agent sees

```bash
python stats.py data.csv | tee summary.txt
python -c 'import pandas as pd; print(pd.read_csv("data.csv").describe())'
```

```python
# stats.py
import sys
import pandas as pd
import plotly.express as px
from host import db

costs = pd.read_csv(sys.argv[1])
sales = pd.DataFrame(db.query("SELECT day, n FROM sales WHERE n > ?", [0]))
both = sales.merge(costs, on="day")
both.to_csv("app/margin.csv", index=False)
print(both.n.mean())
ui = {"margin": px.line(both, x="day", y="n")}
```

- **The forms are `python FILE`, `python -c CODE` and a program on stdin,** with
  arguments and piped input. nontainer's own `python` command takes the same.
- **Paths are relative to where the shell is.** A script imports other `.py`
  files of the session.
- **Files written before an error are kept,** and the agent sees the traceback.
- **A whole terminal command makes one commit,** however many scripts it runs.
- **Nothing lasts between calls** except files and `db`.

It works wherever the session's terminal does: in a delegate, a schedule, and a
background call.

### `db`

`from host import db` gives the same database as `run_ts`, with plain calls in
place of `await`:

| Call | Returns |
| --- | --- |
| `db.query(sql, params=None)` | the rows, as a list of dicts |
| `db.transaction([[sql, params], ...])` | one list of rows for each statement |
| `db.tables()` | the app's tables and their SQL |

`pd.DataFrame(db.query(...))` then just works. A blob arrives as `bytes`. The Hub
runs each call through the same checks as `run_ts`, so a delegate still reaches
its lead's database and nothing else. Checkpoints stay in `run_ts`.

Under `ws-env run`, Python gets that run's test copy, never the live data.

### Charts

A script assigns `ui = {"name": value}`, as nontainer's agents already do. A
Plotly or matplotlib figure, a DataFrame and a row of cards each become a file
under `/workspace/ui`. The command prints the same `[ui artifacts: ...]` line that
`run_ts` does, and Studio already reads that line from any tool's result.

When the output is piped or redirected, the line goes to stderr, so it never ends
up in the agent's file.

### What it doesn't have

- **No network.** Fetch with `curl` first, then read the file.
- **No other host objects.** `web`, `media`, `pdf` and `agex` stay in `run_ts`.
- **No `subprocess` and no `pip install`.** The shell already combines commands,
  and the owner chooses the libraries.

## How it works

```text
the Hub (Node)                    the Python program            a worker
python stats.py  ── run ───────►  starts a worker  ──────────►  runs the code
session files    ◄─ read, write ─ passes it on     ◄──────────  open("data.csv")
db               ◄─ query ─────── passes it on     ◄──────────  db.query(...)
output, exit code ◄─ done ─────── ends the worker  ◄──────────  finishes
```

### Files on demand

sandtrap's worker already sends every file operation to the program that started
it, which answers from a filesystem object. Here that object passes the question
to the Hub, and the Hub answers from the files of the call that is running.

[The roadmap](one-hub.md) first proposed sending the changed files each way. This
is better on every count that mattered:

- There is no second copy to keep in step after an undo, a checkout or an edit.
- A session with gigabytes of files costs nothing until a script opens one.
- Writes are in the session as they happen, so an error, a Stop or a crash loses
  only a file that wasn't closed yet.
- `tmp/`, mounted skills and read-only folders keep their rules, since the Hub
  applies them.

The cost is a message for each operation, which shows with
[thousands of small files](#what-the-prototype-showed). The program keeps the last
file it read for the length of a call, since readers come back for parts of it.

### One program, a worker for each call

| | First call | Later sessions | Memory for each more |
| --- | --- | --- | --- |
| A program for each session | 3 s or more | the same again | about 350 MB |
| **One program, a worker for each call** | 1–4 s | about 20 ms | 35–40 MB, while it runs |

The Hub runs each terminal command on its own fork of the session, so one session
can have several running at once. A worker that belonged to a session would have
to be shared or multiplied. One for each call has neither problem, and nothing an
earlier script did to a library is left behind.

The program starts with the first `python` call. It ends with the Hub, or after ten
minutes without a call, since it holds about 350 MB while idle. **At most four
workers run at once.** Further calls wait their turn, and Stop works on those too.

### Messages

The two talk over the program's stdin and stdout. Each message is a length, a
small JSON header, and then raw bytes for a file's content. A call's number is on
every message, so calls can overlap. The program prints nothing else there.

**Both ends live in agex-studio,** in `headless/python/`. They change together in
one pull request, so there are no versions to agree on. The Python end uses
nontainer as any other host does.

## When something goes wrong

| What happens | What the agent and the session get |
| --- | --- |
| The code raises | Exit code 1 and the traceback, naming the script and its line |
| It uses more than two minutes of its own time | Stopped, as `run_ts` is. Waiting for `db` doesn't count |
| It is stuck in a library's native code | The worker is killed five seconds later |
| Someone presses Stop | The worker is asked to stop, then killed after 0.3 s. Exit code 130 |
| The worker crashes | Exit code 1, saying so. The next call gets a new worker |
| The whole program crashes or stops answering | Every running call fails with that message, and the next one starts it again |
| It uses too much memory | The worker is killed past 4 GB, and the message says so |

On Linux the memory limit can be the kernel's (`memory_limit_mb`). That isn't
reliable on macOS, so there the program looks at each running worker's memory once
a second. A script that grows very fast can still get past it. **This part is
untested.**

## Setting it up

Python is off until the owner runs one command:

```bash
node headless/cli.mjs python install
```

- **It uses [uv](https://docs.astral.sh/uv/),** and says how to get it if it's
  missing. uv also fetches Python itself, so the Python that came with the
  computer doesn't matter. macOS's own is too old.
- **It installs an exact list,** `headless/python/requirements.lock`, with a hash
  for every file, into `python/` in the Hub's folder. The libraries take about
  275 MB.
- **An update to that list** is a pull request in agex-studio, after nontainer's
  library tests pass on the new versions. The Hub notices that the installed list
  is older and prints the command to run again.

Without it the Hub is as it is now: no command, no skill, and nothing about Python
in what agents are told.

**The program gets none of the Hub's environment.** It starts with a `PATH`, a
home folder of its own and the settings the libraries need. The keys in `.env`
never reach it.

## What has to be fixed first

The first five affect anyone who uses these libraries through nontainer 0.37.1.
Each is fixed in the library that causes it.

| # | Problem | Where | State |
| --- | --- | --- | --- |
| 1 | `pd.read_csv` fails on a file of 5 MB or more. Since 3.1 pandas maps such a file into memory, and a session's file has no real file handle to map | monkeyfs | Fixed in 0.4.5 |
| 2 | pyarrow reaches the network. Its clients connect from C++, which sandtrap doesn't see. `pyarrow.substrait` also read files from the host's disk | nontainer | Fixed in 0.37.2 |
| 3 | What a grant excludes can be reached through its class: `pd.DataFrame.to_pickle(df, path)` | sandtrap | Fixed in 0.11.1 |
| 4 | Matrix maths crashes a worker on macOS. Loading pyarrow's Azure client starts threads, and a worker forked after that can't use Apple's maths library | nontainer | Fixed in 0.37.2 |
| 5 | A `match` statement reads any attribute, unchecked, and can run a program on the host, with process isolation too | sandtrap | Fixed in 0.11.1 |

Then three things the prototype did without. All three are built, for the nontainer
release after 0.37.2:

6. **A Stop that always works** (sandtrap 0.12.0 and nontainer). `interrupt()` waits
   for the code's next step, which native code may not reach. `interrupt(grace=0.3)`
   kills the worker if the code is still running 0.3 seconds later.
7. **Charts without a workspace** (nontainer). `materialize_ui(fs, ui, root=...)`
   needs only a session's files and its root.
8. **Tracebacks that name the script** (nontainer). They say `stats.py`, not
   `<sandtrap:4>`.

## Trust

This adds nothing to [what the roadmap says](one-hub.md#what-this-protects-against):
it guards against mistakes, not hostile code. Two points matter for a Hub:

- **The library list and sandtrap's checks are what keep Python offline and off
  the disk.** Items 2, 3 and 5 got past them, so the Hub shouldn't ship Python on
  anything older than the releases that close them.
- **The setup command says plainly** that agents will run Python on this computer
  as this user, with no limits from the operating system.

## Building it

**1. The libraries.** The items above, each with a test. The first five don't wait
for the rest.

**2. agex-studio.** The Python program, the `python` command beside `curl` in
`hubProfile`, the test database in `serviceOptions`, and the setup command.
`abilities.js` lists it as the Hub's only.

- *Tests with no Python:* the Node end against a small stand-in program, for
  overlapping calls, Stop, a crash and a bad message.
- *Tests with Python:* a `python-check.mjs` in `hub:check`, on the locked list,
  covering this page's example, files, `db`, charts, Stop in native code, a
  delegate, a schedule and `ws-env run`.

**3. The skill.** One short page, `python-data`: when to use Python and when
`run_ts`, `db`, `ui`, writing a small result for the app to read, and the libraries
there are. It's mounted only where Python is installed.

*Done when* an agent analyses an uploaded file with pandas and shows the result in
an app that still opens offline. Then come
[the lab round and real use](one-hub.md#3-use-it).

## Still open

- **Whether four workers and 4 GB are right.** They're guesses, to be set from use.
- **Thousands of small files.** Batching could help, if real work needs it.
- **Python in the browser's own sessions.** Not planned. Studio without a Hub stays
  TypeScript only.

## What the prototype showed

It ran on one Mac on December 29, 2026, with nontainer 0.37.1, pandas 3.1.2 and
`@agex-ts/world` 0.19, on throwaway sessions. World was not changed.

**It worked:** the script above as written, local imports, piped input, exit codes,
kept files after an error, one commit for each command, charts from Plotly, matplotlib and a DataFrame,
and forked calls as the Hub makes them.

| Measured | Result |
| --- | --- |
| Fresh worker: `print`, or a small pandas job | about 20 ms |
| Fresh worker: save a matplotlib chart, or a Parquet file | about 75 ms |
| Fresh worker: a Plotly chart | about 330 ms |
| 30 calls, six at a time | 1.4 s in all |
| One column from a 66 MB Parquet file, through the Hub | 170 ms |
| Making and writing 98 MB (Parquet and CSV) | 2.3 s |
| Read 1,000 small files | 1.0 s |
| Write 1,000 small files | 3.6 s |
| Stop during a long `svd` | 0.3 s, with another session answering in 9 ms meanwhile |

- The program's first call took between 1 and 4 seconds with the libraries
  preloaded, and about 7 without.
- After a Stop, the file written before it was there, and the next call took 15 ms.
- The timings for a fresh worker, and for 30 calls, leave out the Hub's own share.
  The file timings include it, with the session in SQLite.
- The Stop test ran one program for two sessions, with a worker kept for each.

**Not tried:** a real Hub, Linux, a model writing the scripts, the memory limit, the
setup command, `ws-env run`, a delegate or a schedule.
