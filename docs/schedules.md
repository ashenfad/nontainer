# Scheduled terminal commands

A schedule is a file in the session’s `cron/` directory. The terminal verbs write these files, and a host running a `Scheduler` executes their commands when due. Use a kvgit store. A fork inherits the files with their original `home`, so only the original session runs them. Use `ws-cron resume NAME` in a new session to adopt a copy.

```sh
ws-at --name remind +20m 'ws-wake "check the build"'
ws-cron add --name report --tz Europe/Berlin '0 8 * * 1-5' 'python report.py'
ws-cron ls
ws-cron next report -n 5
ws-cron log report
ws-cron pause report
```

Quote the command at creation so variables such as `$CRON_DUE` expand when it runs. A fire gets an immutable starting commit. The shell runs on a scratch workspace. Writable changes land together, and a conflict leaves the conflicting result on its scratch branch. One-shots and recurring schedules with at least an hour between fires can write files by default. More frequent schedules run read-only unless you pass `--writes`. Writable fires require a workspace with autocommit enabled and no attached worktrees. A fire may remove its own schedule. Other changes under `cron/` are refused when landing.

A fire can deliver a `ws-wake` note to the next turn. Its command and output are attributed to the schedule. The host decides when to start a turn. Reading the note after a restart uses the same occurrence identity as the original delivery. Writes to an outside service happen as the command runs and can survive a subsequent timeout, cancellation or landing conflict. Use `$CRON_FIRE` as an idempotency key if the service supports one.

With the default `--notify fail`, a recurring command that keeps failing
the same way sends one automatic alert per 24 hours of nominal due
times. A different diagnostic (including output tail), exit code or
definition sends a fresh alert. A successful automatic run resets the
streak. Every failure still counts toward auto-pause and appears in the
bounded `ws-cron log NAME --failed` history. Explicit `ws-wake` messages,
one-shots and manual runs bypass this filter. The decision is saved with
the result, so a restart can finish delivering a pending alert once.

Run `ws-cron --help` to check the host's minimum elapsed interval (default
`1m`). Use `ws-cron add --every 7m 'python poll.py'` to write `@every 7m`
with a UTC `since` anchor. An
interval created at 09:03 first runs at 09:10. Edits keep the anchor.
Resume records a separate cutoff and skips paused slots. For calendar
alignment, use five fields such as `*/5 * * * *`.

### Checking times and history

`ws-cron ls` lists all schedules in the working tree. `ws-at -l` lists only
one-shots. The next successful `ws-at` or `ws-cron add` removes settled
one-shot files from their home session. Their retained logs remain available.

`ws-cron next NAME` previews the next three calendar times without running
the command. Use `-n N` for 1 to 100 times. The first line gives the name,
time zone and current state. Recurring times follow both the current time
and the file's `since` time. A one-shot shows at most one future time.
A dash means no future time remains.

Paused, held and copied schedules still have a calendar preview.
Their `NEXT` column in listings shows `-`, as it does for a claimed or
past one-shot. A late one-shot can still run within its late window.

`ws-cron log NAME -n 5` shows the five latest retained outcomes by due time,
even when the clock processed older occurrences later. Add `--failed` to
filter before limiting. The listing and log use the working definition's
time zone. The log falls back to UTC if the file is missing or invalid.
`TODAY(UTC)` counts outcomes by the UTC date of the due time.

### Stop recurring checks at a cutoff

```sh
ws-cron add --name watch --every 5m --until +2h 'python check.py | ws-wake -'
ws-cron add --name report --tz Europe/Berlin --until 2026-12-24T17:00 '0 9 * * 1-5' 'python report.py'
```

`--until` accepts the same times as `ws-at` and applies only to recurring
schedules. The CLI resolves a delay from creation time, interprets a local
timestamp in the schedule's zone and saves an absolute UTC `until=` in the
header. A hand-written header takes an absolute time. The creation command
rejects a window with no calendar slot strictly before the cutoff.

No automatic command starts at or after the cutoff, including catch-up
after downtime. A running command keeps its usual timeout. For example,
a five-minute check created at 09:02 with `--until +2h` can last start
at 10:57. If the clock restarts at 11:03, it skips the 10:57 check.

The listing shows `done` after expiry once any current run finishes.
The file and history stay available. Pause and resume preserve the cutoff.
Edit or remove `until=` to extend the schedule. Existing claims still
prevent duplicate runs. An explicit Run now or `ws-cron run` remains
available under the usual permissions. The latter is a disposable preview.

### Controlling disposable command tests

`ws-cron run NAME` tests a command immediately. This path is independent
of the clock and its dispatch policy. The default runs locally. Set
`schedule_tests=False` on `Toolset`, Agno’s `WorkspaceTools` or MCP’s
`build_server` to disable only this subcommand. Users can still add, edit,
pause and remove schedules, list them, check upcoming times with
`ws-cron next` and read history with `ws-cron log`.

To route tests to workers, supply a synchronous callback instead. Here
`pool` is a host-owned process pool with access to the same disk store.

```python
from nontainer import Store
from nontainer.adapters.tools import Toolset
from nontainer.schedule_tests import ScheduleTest

def test_on_worker(path, request: ScheduleTest):
    with Store(path) as store, store.open(
        request.session, root=request.root, create=False
    ) as ws:
        return request.run(ws)

def dispatch_test(request):
    return pool.submit(test_on_worker, store_path, request).result()

tools = Toolset(resident, schedule_tests=dispatch_test)
```

Open a fresh worker workspace with the session’s profile, commands, mounts
and environment. Only the worker runs the command. For a trusted JSON
transport use `dataclasses.asdict` and reconstruct `ScheduleTest(**data)`
and `nontainer.TerminalResult(**reply)`. The request references a temporary
branch containing the working tree, including pending files and cache
changes. It carries no live workspace or environment variables. Attached
worktrees cannot be routed.

The worker checks the snapshot and definition, applies the usual fire
restrictions and returns stdout, stderr and exit status. File and cache
writes and wake notes are discarded. No fire is recorded. **External
effects can still happen.** Submit once and wait for completion inside the
callback. The snapshot is dropped when the callback returns or raises,
so late requests fail. This does not cancel a worker already running.
The host owns worker time limits and cancellation. Callback errors fail
the command without a local retry.

### Setting the workspace interval minimum

Use `Store(path, schedule_min_interval=5)` to allow
`ws-cron add --every 5s 'echo tick'`. The value is a positive whole
number of seconds and defaults to 60. The `store()` and `workspace()`
helpers accept the same keyword. Direct parser calls such as
`parse_schedule(name, data, session, min_interval=5)` accept the
minimum explicitly.

The setting belongs to each Store instance. Configure the same value
on every authoring host, clock and worker sharing a backend. A stricter
host reports shorter `@every` files as invalid without rewriting them.
The minimum applies only to workspace elapsed intervals. Five-field
calendar cron, `ws-at` and app schedules have independent timing rules.

`Scheduler(interval=...)` sets the poll period in seconds. Choose a
poll period short enough for your fastest job. Under load, the clock
can skip occurrences. The default command timeout for a one-second
interval is one second.

### Running the host clock

A host supplies its own list of sessions and a factory that yields each session’s configured toolset or workspace. An application with a resident workspace can yield that same object through `contextlib.nullcontext`. A host that opens workspaces on demand can use an existing-only open, as below. Include the same profile and root used for the foreground session.

```python
from nontainer.adapters.tools import Toolset
from nontainer.schedule_registry import ScheduleRegistry
from nontainer.scheduler import Scheduler

registry = ScheduleRegistry(store)
tools = Toolset(resident, schedule_registry=registry, schedule_timezone="Europe/Berlin")

def open_for_fire(session, fire):
    return store.open(session, create=False, profile=profile)

clock = Scheduler(
    store,
    sessions=lambda: ["reports"],
    open=open_for_fire,
    registry=registry,
    on_wake=signal_session,  # Host callback receiving the session name.
)
clock.start()
# Keep the clock alive with the host. At shutdown:
clock.close()
```

Agno’s `WorkspaceTools` and MCP’s `build_server` accept the same
`schedule_registry` and `schedule_timezone` arguments. Pass the clock’s
registry so `ws-cron` and `ws-at` show its holds and history. The IANA
time zone defaults to `UTC` and applies to new schedules without `--tz`.

Pass `schedules=False` to `Toolset` or Agno’s `WorkspaceTools` to omit
`ws-at`, `ws-cron`, `ws-wake` and their terminal guidance. The default is
`True`, even with `wakes=False` or `schedule_registry=None`. Rebuilding the
tools changes the commands on that workspace and future forks. Inbox
delivery, existing schedule files and the host clock are independent.

`clock.tick()` also works in a host-driven loop. It returns futures for occurrences dispatched by that tick. Use `run_fire(store, session, name, registry=registry, open=open_for_fire, due=nominal_time)` from `nontainer.schedule_fires` to supply an occurrence from another clock. Pass the nominal UTC Unix timestamp on every retry. The host’s Run now action uses `manual=True`.

`registry.pause_session(session)` stops the session’s scheduled work. A person can also place a durable hold with `registry.set_hold(session, name, reason)` and release it by passing `None`. Holds survive workspace checkout. For approvals, construct the registry with `require_approval=True`, then pass the reviewed file’s `revision` to `registry.approve(session, name, revision)`. The approval covers the schedule line and options. A script the line calls runs from the fire’s starting commit.

The clock offers the latest due occurrence first after downtime. For each recurring schedule it retains up to 50 older missed occurrences from the preceding day. The wake callback also signals notes delivered during crash recovery. At host startup, check the shared inbox for notes that were already delivered before the last shutdown. Hosts that open workspaces in another process should reopen the session before reading a remote land. A resident handle can continue to see its earlier snapshot.

### Dispatching to a host worker

Pass `submit` to keep scheduled commands out of the clock process. The
clock still computes due times, handles catch-up, records skips and checks
its `max_workers` and `per_session` limits. It creates no worker pool and
doesn't call `open`. Only the worker needs the workspace factory.

For example, a host with a process pool can pass plain data to a worker
that opens the same persistent store. Use the same registry settings,
including approval requirements, and the same workspace configuration
in both processes.

```python
from dataclasses import asdict

from nontainer import Store
from nontainer.schedule_registry import ScheduleRegistry
from nontainer.scheduler import ScheduleOccurrence, Scheduler

def worker(path, payload):
    occurrence = ScheduleOccurrence(**payload)
    with Store(path) as shared:
        def open_existing(session, fire):
            return shared.open(session, root=occurrence.root or "/workspace", create=False)

        return occurrence.run(
            shared, registry=ScheduleRegistry(shared), open=open_existing,
        )

# In the clock process, store is already open at path.
clock = Scheduler(
    store, ["reports"],
    submit=lambda occurrence: pool.submit(worker, path, asdict(occurrence)),
    on_wake=signal_session,
)
```

The frozen occurrence carries `session`, `root`, `name`, `due`, `missed` and
`revision`. It can round-trip through JSON. Only accept trusted queue
messages. The worker uses its own current time for admission and the
nominal `due` for the durable claim. It checks the committed definition
and current controls again. A changed, paused or deleted file cannot
substitute a different line, even if the change happens during `open`.
A stale delivery returns `skipped` without claiming the replacement’s
time. An eligible replacement one-shot can still run within its late
window. A hold or session pause keeps a one-shot waiting. Once a command
starts, normal overlap, cancellation, landing and wake rules apply.

`submit` must return promptly with a `concurrent.futures.Future` that
resolves to the worker's `FireResult`. A queue adapter must bound the wait
for an acknowledgement and fail the future on timeout. An unresolved
future keeps its slot. Raising from `submit`, cancelling the future or
failing it releases the slot and keeps the clock heartbeat behind that
occurrence. On the next tick the clock checks the shared claim before
retrying. It waits for an existing runner or lease recovery, reports a
settled result (or `duplicate` after compaction), and signals a still-pending
wake. A retry uses the original due time. Cancelling a future doesn't
stop a worker that already started. Use the registry controls to stop it.
`clock.close()` stops dispatch. The host must drain its workers and
callbacks before closing the store.

### Polling the session directory

To grant a scheduled command read-only [peer discovery](sessions.md#session-directory)
without a runner or permission to send notes to peers, return
`scheduled_directory(ws, peers)` from the fire opener. Here `peers` is
the same kind of callback as for an interactive session.

```python
from contextlib import nullcontext
from nontainer.adapters.wssessions import SessionPeer, scheduled_directory

def peers():
    return [SessionPeer("reports")]

def open_for_fire(session, fire):
    assert session == ws.session
    if fire.name == "poll":
        return nullcontext(scheduled_directory(ws, peers))
    return nullcontext(ws)
```

```sh
ws-cron add --name poll --every 5m 'ws-sessions directory --jsonl | python check.py | ws-wake -'
```

Have `check.py` compare each non-null `activity` with the last accepted
token for that session. Print the corresponding `session@head` only when
review is needed. Empty output stays quiet. Save tokens after review.
The directory grant leaves the schedule's write policy unchanged. An
ordinary toolset and a `ws-cron run` preview do not carry the grant.
To allow delegation too, use
`scheduled_sessions(delegates, session_directory=peers)`.

### Delegating from a workspace schedule

A host can let a scheduled command spend model calls. To grant that
permission, yield `scheduled_sessions(delegates)` from the fire opener.
Yielding the ordinary workspace or toolset alone keeps delegation
off, including when its interactive tools support `ws-sessions`.
Previews with `ws-cron run` and published apps never inherit this grant.

For an already open `ws`, keep the helper alive across fires. The host
controls which occurrences can delegate and what the runner may do.

```python
from contextlib import nullcontext
from nontainer.adapters.wssessions import scheduled_sessions
from nontainer.sessions import Sessions

calls = store.calls(ws.session)
delegates = Sessions(ws, runner, calls=calls, inbox=calls.inbox)

def open_for_fire(session, fire):
    assert session == ws.session  # This example serves one workspace.
    if fire.name == "review":
        return nullcontext(scheduled_sessions(delegates))
    return nullcontext(ws)
```

Run the clock or `run_fire` on a worker thread. An async runner needs
its own running event loop, supplied when constructing `Sessions` or
through `loop=`. Close the helper after stopping the clock, using
`await delegates.aclose()` for async runners. To list and collect the
same jobs interactively, give the foreground toolset this helper too.

```sh
ws-cron add --name review @hourly 'python collect.py && ws-sessions ask --allow-nothing "Review the new data and report anomalies"'
```

When another command needs the reply, use [terminal output formats](sessions.md#terminal-delegation).
For example, a quiet check sends no note, and a failed delegate fails the pipeline.

```sh
ws-cron add --name triage @daily 'ws-sessions ask --wait --allow-nothing --raw "Flag new anomalies in report.md" | ws-wake -'
```

The home session owns the child. A writable fire checkpoints its scratch
files at the ask so the child sees what `collect.py` wrote. A read-only
fire uses its selected base. Delegate edits stay on their own branch.
A fire can list, collect, pin, cancel or resume only its own children.
Resume requires a completed child in the same occurrence. Use fresh
names for repeated fires. A scheduled ask refuses `--fork-from`.
Delegates cannot start schedules.

**The fire waits for its delegates before landing.** Without `--wait`
the shell continues immediately. The fire still holds its scheduler slot
and prevents overlap until its delegates finish. Uncollected reports
join the fire's single buffered note. An uncollected failed or lost run
fails the fire. With `--wait` the shell receives the answer directly.
A foreground message never interrupts that wait.

A kill or timeout cancels async runs and drops the pending scratch changes
and reports. A synchronous runner already executing can keep spending
until it returns. The fire ends at its deadline and discards that answer.
Runners should propagate cancellation to their own nested work.

`ws-sessions list -a` includes scheduled jobs and `ws-cron log NAME`
shows the retained runs. `Child.fire` identifies the owning occurrence.
When the clock compacts a fire row, it also removes its finished children
and their branches. Pin a branch to keep it, or resume it in a foreground
turn after the fire ends. The ordinary idle sweep then applies.

The [roadmap](roadmap/schedules.md) describes a future split between
landing and delegate completion. Currently `run_fire` returns a settled
result with empty `outstanding`. There is no second completion callback.

Upgrade all processes sharing a store before using scheduled delegation
or quiet answers. Earlier readers cannot decode the new child field or
the `nothing` status.

### Reading schedule status

Use the same registry as the clock to populate a host's schedules panel.

```python
snapshot = registry.statuses("reports")
for name, status in snapshot.schedules.items():
    print(name, status.state, status.next_due, status.last)
for error in snapshot.errors.values():
    print(error.path, error.message)
```

The snapshot includes the source commit, valid definitions with effective state,
holds, next nominal due times, the most recent outcome, and today's UTC counts.
A running recurring schedule still reports its next nominal due time.
A one-shot within its late window retains its original due time for the
host, even when the listing shows a dash.
Invalid definitions appear in `errors`. Pass the workspace's custom `root` if it
uses one. The registry reads history, controls, and call state in a
single batch and retries if the branch moved during the read. Runtime state uses
the backend's batch-read consistency. A missing session
returns an empty snapshot with a `None` commit.

`FireRecord.due` is the nominal occurrence time. `started` records when the fire
was admitted, and `finished` records when it finished or its loss was observed.
A land recovered after a crash uses the landed commit's timestamp. A skipped or
missed occurrence has no `started` value. History written before timestamps
were recorded returns `None` for both fields.
