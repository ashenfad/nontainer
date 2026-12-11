# Schedules: `ws-at`, `ws-cron` and `cron/`

This design gives agents in nontainer and world terminal verbs to run
work later or on a cadence. A scheduled command can also wake the agent.

> [Scheduled commands](../schedules.md) describes the shipped Python v1 API.
>
> [Schedules for published apps](app-schedules.md) come next in the
> [build order](#build-order). A headless app can run independently of
> the session that built it.
>
> **Design review, 2026-12-10.** Two rounds of
> review are folded in, the second after schedules became files in
> `cron/`. One check is left under "Still open". The prior art, a
> prototype and the measurements behind the design are in the appendix.

## The idea in brief

For a workspace, the session owns the schedule and the shell runs it.

- **A schedule is a file.** Each one is a file in the workspace's `cron/`
  directory holding a command line, by convention, as an app is `app/`.
  It's versioned with everything else: `ws-git log -- cron/` is its
  history, a rewind restores it, and it dies with the session.
- **A schedule is a command line.** A cron entry is a terminal command, as
  in Unix, and the shell does the orchestration. Every verb an agent has
  (`python`, `ws-curl`, `ws-sessions`, `ws-wake`, and `ws-git` read-only)
  is reachable from a cron line.
- **A fire is a run with no model.** A fire runs that command through the
  same toolset as a turn, on a fork. It lands what it changed and is
  recorded in the call table.
- **A schedule is the agent's.** The agent writes it with its verbs (or any
  file tool), and the person manages it through the host's UI.
- **Results go where they belong.**
  - Coarse cadence (daily, hourly) writes files in the workspace.
  - Fine cadence writes to an outside store (a database through its
    client) and leaves the workspace alone.
  - A note to the agent is for "act now": a failure, or an explicit
    `ws-wake`.
- **nontainer owns the definitions and what a fire means:** the verbs, the
  file format, reading the desired state (`store.schedules`), and
  `run_fire`. The embedder owns the **clock**, which reconciles to the
  files and decides when a fire is due, and the **registry**, which keeps
  runtime state: fire history, and any holds of its own. nontainer ships
  defaults for both.
- **Oversight and spend are the embedder's.** The embedder designs the
  compute env, which is the permission. Everything a schedule does passes
  through a seam the embedder can watch. nontainer adds no caps, approval
  flow or ceilings of its own.

## The agent's surface

### Verbs

All are terminal verbs, in nontainer and in world. `ws-at` and `ws-cron`
are the friendly way to write `cron/` files: they validate, echo what they
parsed, and write the file. The agent can also edit a file with any tool;
the reconcile validates it either way.

Every adding verb takes its options first and the command as one quoted
string, as `sh -c` does, and refuses anything else with the fix ("quote
the command: …"). Unquoted, the shell would split a pipe or `;` out of the
schedule, glob a `*`, and read the command's own flags as the schedule's.

- **`ws-at [options] TIME 'COMMAND'`** runs the command once. It writes
  `cron/NAME.cron` with `@at` as its `WHEN` (`--name`, by default
  `at-` and the time).
  - `TIME` is absolute (`2026-12-11T09:00`, in the schedule's zone) or
    relative (`+20m`, `+20s`). The file stores the absolute time, to the
    second, and the one-shot fires within one clock tick of it (a few
    seconds). Cron
    schedules stay per minute.
  - `--late` sets how long a missed one-shot may still run. It defaults
    to an hour and accepts up to one day.
  - `ws-at -l` lists pending runs (settled ones marked `done`) and `ws-at
    -r NAME` removes one, as `atq` / `atrm` do.
  - It has a default `--timeout` of an hour, so a hung one-shot doesn't
    hold a row and a session slot, or block `ws.close()`, for ever.
  - `ws-at +20m 'ws-wake "check CI"'` is the self-paced reminder.
- **`ws-cron add [options] 'WHEN' 'COMMAND'`** writes `cron/NAME.cron`
  (`--name`, by default from the command's script, made unique). The name
  is how every verb refers to the schedule.
  - `WHEN` is one quoted word: a 5-field cron expression (`'*/5 * * * *'`)
    or a macro (`@hourly`, `@daily`). `--every 5m` can stand in its place;
    it's sugar the verb turns into cron.
  - Refused, with the reason: an interval cron can't express (`--every
    7m`), and a step that doesn't divide its field (`*/45` fires at :00 and
    :45, gaps of 45 and 15 minutes; the refusal says to write `0,45` if
    that's meant).
  - Options:
    - `--tz` (default: the person's zone, which the embedder supplies, or
      UTC when it supplies none; written into the file);
    - `--notify fail|change|none` (default `fail`);
    - `--overlap skip|allow|replace` (default `skip`);
    - `--timeout` (default: 90% of the shortest gap between fires, counted
      from the fire's start);
    - `--writes`;
    - `--jitter`.
  - **Every add echoes what it parsed:** the name, the file, the schedule,
    the zone, the next three fires in local time with how far off each is,
    and whether fires can write files. A wrong parse shows at once.
  - **It also reads the registry's hold for the file it wrote,** so a schedule the
    embedder won't run says so at once: a `Hold` carries a reason ("held:
    one-shots aren't supported here", "awaiting approval"). An embedder
    can no longer refuse at add time, since the verb writes a file; this
    is how it answers instead.
- **`ws-cron` is the operational verb,** like `ws-ps`:
  - `ls`: one line per `cron/` file in the working tree, with runtime state
    from the registry. A
    schedule the embedder holds shows the hold (`awaiting approval`,
    `paused by the person`); an invalid file shows `invalid` with its
    error; `syncing` means the clock hasn't caught up with the files yet;
    `not enabled here` marks a file whose home is another session.

    ```
    NAME          WHEN         NEXT   LAST           TODAY             COMMAND
    push_prices   */5 * * * *  09:35  09:30 ok 1.2s  113 ok, 1 failed  python push_prices.py
    daily_report  0 7 * * *    07:00  07:00 ok 14s   1 ok              python daily_report.py
    ```

  - `log NAME [-n N] [--failed]`: the last N fires, with time, state, exit,
    duration, the commit they landed (if any), the commit they forked from,
    and the tail of their output.
  - `run NAME`: runs it now as a test, with the variables and the read-only
    setting a fire gets, so a test passes only where a fire would. Inside a
    turn it's an ordinary call of that turn, not a fire, and it's refused
    inside a fire. A real fire off schedule is the host calling `run_fire`
    with `manual=True`.
  - `set NAME [options] ['WHEN'] ['COMMAND']` edits the file in place,
    keeping its id and history (adding `--writes` after a read-only
    failure, say).
  - `pause NAME` and `resume NAME` set the file's `paused`: the agent's own
    pause. `resume` can't lift a hold the embedder keeps (the person's
    pause, say): `ls` shows it, and the refusal says who holds it.
    `resume` also adopts a schedule that's `not enabled here`, writing
    this session as its home.
  - `rm NAME` deletes the file.
  - `kill NAME` kills the schedule's running fire; `kill FIRE` names one.
- **There's no `ws-crontab`.** The directory is the crontab: `cat
  cron/*.cron` shows it, and a heredoc or an editor writes it.
- **`ws-wake TEXT [--image PATH]`** puts a note to the session's own agent.
  It's how a script decides when the agent hears about something, and it
  works from any call, not only from fires.
  - **`ws-wake -`** reads the text from stdin. Empty
    input puts no note. It exits 0 either way.
  - termish refuses `if`, `case`, assignment and `$(...)`, so stdin is the
    only way a script's output can become the note's text.
- **`ws-sessions`** becomes a terminal verb mirroring the `sessions` tool's
  actions: `ask`, `list`, `result`, `cancel`, `pin`. `ls` and `kill` are
  accepted too, since a model will type them. It takes the `ws-` prefix like
  every framework verb, which nontainer reserves
  so embedders' commands can't collide with it. The tool keeps its name.
  `ask` takes `--wait`, `--resume` and `--allow-nothing` (below).
- **`-` means stdin** for every verb that takes text:
  `ws-wake -`, and `ws-sessions ask -` for the task. With no `$(...)` in
  termish, this is how one command's output becomes another's text:
  `python brief.py | ws-sessions ask --allow-nothing -`.
  - `ws-sessions ask -` with empty stdin asks nothing and exits 0, as
    `ws-wake -` puts nothing.
  - On dud, a `ws-` verb in the guest calls home with its argv. That call
    carries stdin too, with a size limit that fails loudly.
- **agex-ts gets a script bridge into `run_ts`,** named for what it runs:
  `run-ts FILE`, `run-ts -e CODE`, or piped stdin.
  - Not `node`: there's no `require`, `fs` or `process`, and the
    terminal's own description says there is no node.
  - The bridge defines stdin (a string), argv and an exit code. A thrown
    error is exit 1, with the message on stderr.

Verbs about the session (`ws-sessions`, `ws-wake`, `ws-ps`, and `ws-cron`'s
`log` and `kill`) bind to the call's home session, even inside a forked
run. Verbs about files bind to the working tree the command runs against
(the session itself for an ordinary call, or the call's fork), and that
includes `ws-at` and `ws-cron`'s editing verbs: a schedule added in a call
takes effect when the call ends and is committed or lands.

`ws-cron ls` and `ws-at -l` are both: they list the `cron/` files in the
working tree, with the same parser `store.schedules` uses, and add runtime
state (next fire, last result, holds, `syncing`) from the registry by session
and name. So `ws-cron add … && ws-cron ls` shows what was just added, marked
"takes effect when this call ends". `store.schedules` is the embedder's read,
at a commit, from any process.

### What a fire's command sees

- **The workspace at the head when it starts, on a fork.** Every fire runs
  on a fork, which holds the session's lock only to start and to land, so
  a slow fire never blocks the agent. (A forked call first waits for
  earlier scratch sessions to finish closing, which fires join:
  milliseconds in process, a machine park on dud.)
  - A schedule more frequent than hourly (its shortest gap is under an
    hour; `0 * * * *` and a `ws-at` may write) gets a frozen, read-only
    fork, unless it was added with `--writes`. A stray write fails with an
    error that says why: at once under termish; in a dud guest the write
    succeeds and is refused when the files are harvested, so `python
    collect.py && ws-sessions ask …` asks before the fire fails. `cache`
    is read-only with the files.
  - A writable `$TMPDIR`, kept in memory and dropped with the fork, is
    there for libraries that write temp files.
  - Read-only covers the files only. `ws-wake` (the inbox) and
    `ws-sessions ask` (a new child branch) still work.
  - `ws-git` in a fire is read-only: `log`, `diff` and `show`. The rest is
    refused, since the agent's index lives in the session itself.
  - A `--writes` fire on a workspace that can't fork (autocommit off, a
    `ws-git worktree` attached) fails with a note naming the reason.
- **A delegate asked inside a fire sees what the fire wrote so far.**
  `ws-sessions ask` in a fire commits the fire's scratch session and forks
  the child from that commit (`fork_from`). From the session's head, the
  child would read the previous fire's files.
- **Pipelines run with `pipefail`,** in fires and in `ws-cron run`: a
  pipeline fails if any stage fails. So `python check.py 2>&1 | ws-wake -`
  still fails the fire when the check crashes. This is a termish option
  nontainer sets; real bash has the same.
- **The environment.** Every variable is always set, since termish treats
  an unset one as an error:
  - `$CRON_ID`: the schedule's name;
  - `$CRON_DUE`: this fire's due time (for collapsed missed fires, the
    latest of them);
  - `$CRON_LAST`: the last successful fire's due time, empty before the
    first;
  - `$CRON_FIRE`: a key for anything this fire writes outside: the
    session and the fire id, `<session>/<name>.<due ms>`, so two
    sessions' schedules with one name and due time never share it;
  - `$CRON_MISSED`: how many missed fires this one stands for.
- **The session's own env.** That means the same grants, host objects and
  commands a turn has, unless the embedder built a narrower one for fires
  (see the seams).

### Patterns to coach

These go in the help text and the skill.

- **Cheapest check first.**
  1. The script checks: a `diff`, `jq` or a threshold costs nothing.
  2. Then a delegate looks: a small context, maybe a cheaper model.
  3. Only then the agent wakes, at the cost of the whole conversation.

  The shell line composes these (crontab form; the second line is hourly,
  so it may write, and its delegate reads what `collect.py` just wrote):

  ```
  */10 * * * *  python check.py 2>&1 | ws-wake -
  0 * * * *     python collect.py && ws-sessions ask --allow-nothing "look over data/prices/today.jsonl; report anything unusual"
  0 8 * * 1-5   ws-curl https://api.example.com/status > status.json; python check.py status.json || ws-wake "status check failed: see status.json"
  ```

- **A check prints only when it matters.** `python check.py 2>&1 | ws-wake
  -` wakes the agent with whatever the check printed, and does nothing on a
  quiet run.
  - `2>&1` makes a crash fail loud: the traceback becomes the note.
  - A quiet run exits 0, a success. A crash fails the fire too, since
    fires run pipelines with `pipefail`, so a broken check counts as a
    failure.
- **Logic goes in scripts, not in the cron line.** A cron line composes:
  pipes, `&&`, `||`, and verbs that read stdin.
  - **Conditions, loops and parsing belong in `check.py`** (or a `.ts`
    file through world's `run-ts`). A script is a file with history, so
    `ws-git log -- check.py` shows its drift. It can be tried in a turn or
    with `ws-cron run NAME`.
  - **The line is versioned too,** in `cron/`, but a script is where logic
    can be tried by hand and read as code.
  - **It also runs the same everywhere:** termish refuses `if`, `case` and
    `$(...)`, while a dud VM runs real bash.
- **Not `… | grep -q ALERT && ws-wake "…"`.** That list exits 1 whenever
  there's no alert. Under `notify=fail`, every quiet check would leave a
  failure note. Adding `|| true` hides a crashed check instead.

- **Accumulate in files, not notes.**
  - `ws-sessions ask --wait --allow-nothing "…" >> reports/analyst.md` keeps
    only the findings, since a "nothing" answer prints nothing.
  - The agent reads files when it wants to. They survive compaction and
    cost nothing until read.
- **Each cron writes files only it writes,** one per day or per run, sharded
  by day (`data/prices/2026-12-10.jsonl`). Two writers on one file conflict,
  and one large file appended to often is stored whole at every version
  (ashenfad/kvgit#79).
- **Fine cadence writes outside the workspace.** A 5-minute cron that
  pushes to a database adds no history, because a fire that changes no files
  commits nothing.
- **A schedule can end itself.** When its job is done, the script deletes
  its own file, `cron/$CRON_ID.cron`, and the last fire lands the deletion
  and wakes the agent with the result:

  ```
  ws-cron add --writes '*/5 * * * *' 'python check_build.py | ws-wake -'
  ```

  `check_build.py` prints nothing while the build is pending; when it
  passes, it removes `cron/$CRON_ID.cron` and prints the result. A
  sub-hourly schedule needs `--writes` for this; it costs nothing until
  the end, since a fire that changes nothing commits nothing.
- **Data that must outlive a rewind goes outside too.** A rewind resets
  the workspace, fires' files included. Hourly scraping that has to stick
  around belongs in a database the embedder grants (a host object, a
  command), not in `data/`. For the same reason, a collector checks its
  files for gaps rather than trusting `$CRON_LAST`.
- **What a fire lands is the agent's to commit in `ws-git`,** like its
  own edits. The store
  auto-commits a fire's land as it does every call, and `ws-git status`
  lists the paths as unstaged until the agent stages and commits them.
  Coached: commit what schedules wrote (`ws-git commit -m "prices"
  data/prices`) before a merge.
- **The last line of a run's output is its summary** ("inserted 42 rows"),
  shown by `ws-cron ls` and `log`.
- **Scripts that touch outside state** should be safe to stop anywhere: a
  fire runs at most once, and a timeout, a kill or a lost pod can cut it
  short. `$CRON_FIRE` keys what a fire writes outside.
- **Traps for the help text:** termish sends backticks literally (`` ws-wake
  "`date`" `` sends the text), `!` isn't supported, and `WHEN` and the
  command each need quotes. The command wants single quotes: in `ws-cron
  add '0 8 * * *' "ws-wake \"report for $CRON_DUE\""`, `$CRON_DUE`
  expands at add time, an unbound-variable error on termish and an empty
  string on dud.
- **Tell the person directly when the agent isn't needed.** A fire has the
  session's host objects and commands, so a script can call whatever
  channel the embedder granted (a `notify` host object, a `slack-post`
  command) with no model turn at all: `python check.py` posts when a
  threshold trips. nontainer ships no channel; a grant is the channel.
  - **Alert once per incident, not every fire.** That needs memory of what
    was already sent. A sub-hourly fire is read-only, so either add it with
    `--writes` and keep a small state file written only when the state
    changes (a fire that changes nothing commits nothing), or let the
    channel dedup on the incident.
  - **Outside effects aren't rolled back.** Fork-and-land covers files
    only: a message a fire sent stays sent if its land then conflicts, it
    times out, or it's killed.
  - **The embedder can bind the channel to the fire.** It opens the
    session knowing which fire it's for, so it can hand fires a `notify`
    that tags each message with the schedule and who set it, or rate-limits
    per schedule. That's the embedder's policy, not nontainer's.
- **"Ran" isn't "worked".** The scheduler says a run happened and exited 0.
  Whether the data arrived and is right is checked where the data lives,
  by the agent that owns the write.

### What the agent hears, and when

- **A fire's own notes go out together, after it lands.** While a fire
  runs, its notes are buffered: its `ws-wake` texts, and its failure if it
  fails. They're put as one note at the end, once the land is done and the
  outcome is known. A woken turn never reads files that haven't landed,
  or a note about files that then conflicted. A fire killed on purpose
  puts nothing.
- **A failure** (`notify=fail`, the default) is part of that note. A
  conflict, a timeout, a lost fire and a crashed stage under `pipefail`
  count as failures.
  - `notify=change` notes when the output's tail (what the registry keeps)
    differs from the last fire's. A timestamp in the output makes every
    fire differ, so the help says to print only what matters.
  - `notify=none` never notes.
  - There's no `always`: a script that wants a note every run calls
    `ws-wake`.
- **One pending note per schedule.** A fire's note replaces the schedule's
  note that's still pending, keeping the last few distinct texts and a
  count of repeats ("and 143 earlier fires said the same"), so service A
  down at 02:00 isn't lost under service B down at 03:00. A person back
  from a weekend opens one turn onto one note per schedule, not 400. The
  inbox gains a replace-while-pending operation for this, since `put`
  refuses a changed note under one id today. It finds the pending note by
  `Note.origin`, not a fixed id: a settled note's id is remembered for
  seven days.
  - **Each fire id folded in is a receipt.** The replace op takes the fire
    id, and the inbox keeps it for the time it keeps a settled note's id
    (`SETTLED_TTL`, seven days), after the note is taken too. A repeat put
    for a fire already delivered, pending or taken, is a no-op. Call notes
    get this from their id being the call's; merging per schedule needs
    the receipt instead.
- **A delegate's answer** puts a note, as today. With `--allow-nothing` a
  "nothing" answer puts none.
- **At the start of a turn,** the wake hint points at what changed since the
  last turn instead of listing it: "the workspace moved since your last
  turn: `ws-git diff --stat 3f2a1c9` (`LAST_TURN`)". It prints the commit
  id, since a ref re-read two turns later points somewhere else.
- **A reminder that schedules exist.** After compaction, an agent may not
  remember a schedule it set long ago. The wake hint and the terminal
  description carry one line: "3 schedules active: `ws-cron ls`". It
  counts only schedules enabled here; in a fork it adds "2 came with this
  fork and are not enabled here: `ws-cron resume NAME`".
- **A failing schedule wakes the agent at most once per turn.** Each
  failure goes into the schedule's one pending note ("and 12 earlier fires
  said the same"), and the note says to fix the schedule or `ws-cron pause`
  it: the agent's own pause, in its own file. When nobody listens (after a
  Stop, or with a budget spent) failures keep running and wake no one;
  they cost compute, not model spend.
- **Auto-pause is opt-in**.
  An embedder that wants a broken schedule stopped turns it on:
  `auto_pause=5` on the default registry places a hold after 5 failed
  fires in a row (lost fires included) and says so once. Like every hold,
  the agent can't lift it; the person or the embedder's own policy does.
  The count resets when the schedule becomes active again: the
  `reconcile` helper does it (below).
- **Notes from a fire wait for the next turn.**
  - **Which notes:** those put from a fire's scope. That covers the fire's
    own note and answers from delegates the fire asked (`Child.fire` names
    it).
  - **The flag** lives on the note body (keyed JSON), not the inbox row, so
    the row format and third-party `InboxStore`s stay as they are.
  - **Two ways to take notes:**
    - `drain()`, at a tool result, leaves held notes pending;
    - a new turn-opening call takes them too. `Turn.opening()` and
      `Wake.take` use it, and so does a turn the person starts. It drops
      a held note whose schedule has no file at the head (one read of
      `cron/`), so the turn after a rewind never opens with a note from a
      schedule it no longer has. A note marked final, from a schedule
      that ended itself, is kept.
      nontainer-studio calls `drain()` for both today (`_take_reports`), and
      moves to the new call.
  - **Readers are split by what they do**:
    - readers at a tool result skip held notes: `drain()`, and
      `Sessions._answer_pending`, which ends a nap;
    - readers that decide whether to start a turn count them: `Wake.next`,
      and nontainer-studio's `reports()`, `may_wake` and the report
      watcher `_wake_on_reports`. Skipping held notes there would mean a
      fire's `ws-wake` never wakes anyone.
    - Held notes are all `mechanism` in v1, so the detach listener, which
      looks only for `principal` notes, needs no change.
  - **An idle session needs a watcher.** nontainer-studio's watcher starts
    only after a turn, or at open when something is already waiting, and
    exits once nothing runs. So the studio's fire handler calls the
    existing `watch_reports(session, registry)` after `run_fire` puts a
    note; it does nothing if a watcher is running. Running fire rows count
    as running calls, so the watcher keeps listening while a fire is in
    flight.
  - **Conformance cases** cover a held note across the three starts: a
    woken turn, a turn the person starts, and a tool result.
  - **The cost:** a long turn delays an alert until it ends.
  - **Unchanged:** a `ws-wake` from a turn's own call is still delivered
    mid-turn.
- **A failed turn doesn't silence the night.**
  - `cancelled` and `interrupted` stay as they are, with waking off until
    the person speaks;
  - a woken turn that ends `failed` puts back the notes it opened with, as
    a failed store already does, so the alert isn't lost. They come back
    marked as re-delivered, with what the failed turn did ("an earlier
    turn that saw this failed after 3 tool calls"): a turn that acted
    outside before failing could otherwise be repeated, and the mark
    tells the agent to check first;
  - the next try waits a backoff: 1, then 5, then 15 minutes;
  - after 3 failed turns in a row, waking turns off until the person
    speaks, and says so once.

  This changes `Wake` in both twins, and nontainer-studio's own copy of
  the policy (`wake_ok`, `wakes_left`), which doesn't use `Wake`.

### Who a fire's notes speak as

Authority attaches to stored words, never to what a
run produces. In v1 every schedule is the agent's own (below), so
everything a fire puts is `mechanism`.
- **Failure and `change` notes** (label `ws-cron`) get the "workspace
  reporting on your own tool calls" frame that `ws-ps` notes get, since a
  fire is a call row.
- **`ws-wake` notes** get a frame of their own: the schedule and its
  command line. The agent can then tell its own literal reminder
  (`ws-wake "check CI"`) from a script's output (`python check.py 2>&1 |
  ws-wake -`). It weighs the text as that script's output, rather than
  obeying it as the person's words. A `ws-wake` from a turn's own call,
  with no schedule, names the call's command line.
- **Probe it first.** In the appendix's probe, the nearest existing frames
  got a destructive task done 4 of 4, and the proposed frame hasn't been
  measured. Before the help text coaches `| ws-wake -`, a live probe runs
  it with a hostile payload (text a fetched page wrote), against a literal
  `ws-wake "check CI"`, with the setup in history and without.
- **Not `event`.** "Not an instruction" made the model decline in the
  probe. Here it would make an agent refuse to act on its own monitoring.
- **No new `NoteKind`.** Kinds carry mechanics: refill, detach, being the
  turn's message. Being a schedule is provenance, in the label and
  `Note.origin` (the schedule's name).
- **The change:** today a `mechanism` note with any label but `ws-ps` gets
  the delegation frame. Two frames are added (`ws-cron`, `ws-wake`), in both
  twins and the conformance corpus.

### Every schedule is the agent's (v1)

A schedule belongs to its session's agent: it lives in
the agent's workspace, the agent may change or remove it, and it goes with
the session's branch.
- **The file is the agent's, and only the agent writes it**. Its `paused` is
  the agent's own
  pause; what the file says is active runs unless something holds it.
- **Anything else that stops a schedule is an overlay the embedder keeps**
  in its registry, outside the agent's files and outside rewinds, as a
  hold on `(session, name)`:
  - **the person's pause** from the host's UI. The file doesn't change.
    An edit to an earlier message checks out a head from before the
    pause, so a pause written into the file would quietly come undone;
    as a hold it stays until the person lifts it. Keyed by name, it also
    survives the agent removing and re-adding the schedule;
  - **"held until approved"** for any schedule that becomes active: new,
    resumed, or restored by a rewind. The embedder doesn't need to know
    why, so nontainer exposes nothing extra. An approval covers one
    version of the file: any edit to it holds it again, since the
    reconcile sees every change. It doesn't cover the scripts the line
    calls, which are the agent's workspace code; approving `python
    check.py` approves whatever `check.py` says when it runs.
    - **The check is made against the file a fire runs.** The reconcile
      can lag: approve version A, and the agent commits B, and a clock may
      start a fire on B before the reconcile holds it again. So `hold`
      takes the file's revision (a hash of its contents), and `run_fire`
      asks it with the revision at the fork's base, where it decides. A
      registry that requires approval holds any revision it hasn't
      approved. A fire already running on A still finishes.

  A schedule fires when its file says it's active and the registry isn't
  holding it. `ws-cron ls` shows holds with who keeps them.
- **The default registry is thin:** fire history and counts, plus the
  holds the host sets. It's durable in the store in both twins: in memory, a
  reload would lift the
  kill switch and the person's pauses, empty `$CRON_LAST`, and lose a
  fired `ws-at`'s history. agex-studio's store isn't synced, so its holds
  sync across devices the way app data does (round 3).
- **When the person asks for one in chat** ("brief me every weekday at
  8"), the agent adds it: `ws-cron add '0 8 * * 1-5' 'ws-wake "time for
  the morning briefing"'`. Its note is `mechanism`, subject to the wake
  budget and a Stop like any other, so after a Stop the briefing waits for
  the person's next message.
- **Other owners.** A [published app](app-schedules.md) can own work
  that outlives the session. Schedules the person owns remain a
  [future direction](#roadmap-not-now).

## How a fire runs

### The seams

| Seam | What it is | Default | Replaced by, for example |
|---|---|---|---|
| **Clock** | reconciles to the `cron/` files, decides a fire is due, and calls `run_fire` | `Scheduler`, in-process | a controller that keeps Kubernetes CronJobs in step, a workflow engine's schedules, a queue's beat |
| **Registry** | runtime state: fire history and counts, and holds | thin: fire records and counts, with no holds | the embedder's own database, with holds of its own |
| **Session for a fire** | opening the session with its config (profile commands, Python config, host objects, executor, mounts, the Sessions helper and runner) | nontainer-studio's `Registry.open`; agex-studio's runner tab | the embedder's own factory, perhaps a narrower env for fires |
| **Runner** | runs a delegate and does the accounting | the embedder's `SessionRunner` | |

nontainer itself owns the verbs, the file format, reading the desired
state, `run_fire`, the call table rows and the notes.

The same split already exists for calls (nontainer#429). There, an outside
coordinator runs a call elsewhere with `table.start` +
`run_forked(live=)` or `land_call`, takes kills through `live.on_kill`,
and a lapsed lease marks the call lost. A fire on a pod is that pattern
with a scope and a fire id.

### Reading the desired state

Level-triggered. Reading the files is the truth;
hints only say when to read again, as a Kubernetes controller's watch or
Argo CD's webhook do.
1. **The truth is one read.** `store.schedules(session, root=…) ->
   (commit, specs, errors)`: the session's `cron/` files at its latest
   commit, parsed and validated by nontainer. It takes the workspace root,
   as `store.resolve` does: the store doesn't record a session's root, so
   a read at the wrong one finds an empty tree, and the embedder passes
   the root it opens sessions with. It's a pure read any process can make
   without
   opening the session. The embedder never parses cron files, and gets
   invalid ones back as errors. Each spec comes with its state (`active`,
   `paused`, `not enabled here`), so a controller never compares `home`
   itself.
2. **A clock notices a change by comparing heads**. It serves the sessions the
   embedder names
   (nontainer-studio's `Registry.known()`), never `store.sessions()`,
   which lists scratch, held and delegate sessions too. On each tick, every
   few seconds, it reads each session's head (one key read) and compares
   it with the commit it last reconciled. Only when they differ does it
   check whether `cron/` changed (`store.changes(base, theirs)`) and read
   `store.schedules`. A landed `ws-at +1m` is noticed within a tick, and a
   branch moved by anything (a rewind, agex-studio's GitHub pull) is
   noticed the same way.
3. **A durable change feed is for outside controllers, in round 4.** A
   controller watching many sessions from outside may not want a head
   read per session per tick. For it, a feed in the store:
   `store.schedule_changes(since=cursor) -> (cursor, sessions)`, read by
   cursor so several consumers can follow it. A missed hint only delays
   a reconcile, and a hint carries no specs, so it can't be stale.
   - **Where it's appended**: at one choke point, not
     a list of paths. In the kvgit provider every head move is one of four
     writes (`commit`, which a checkout or rewind also uses as a restore
     commit; `commit_keys`; `merge` for `ws-git merge`; `land`), and each
     knows the keys it changed. The provider appends the session after a
     write that changed anything under `cron/`, after the commit. The
     provider has no workspace root, so the hook may over-match a path
     with a `cron` directory in it; a spare hint costs one read.
   - It's built with the Kubernetes embedder's first attempt in hand; the
     rest (`Store.delete`, retention, a cursor that fell off the end) is
     decided then.
4. **The embedder reconciles:** it compares the specs it read with what it
   runs, applies the difference, and records the commit it reconciled to
   in the registry. `ws-cron ls` shows `syncing` while `cron/` differs
   between that commit and the head the call sees, not after every
   unrelated commit. nontainer ships a `reconcile(store, session, apply)`
   helper, so a Kubernetes controller is a few lines around creating and
   deleting CronJobs.
   - **The helper, not the embedder's `apply`, owns the side effects of a
     change**: it kills the
     running fire rows of schedules that stopped being active, resets the
     failure count of ones that became active, and withdraws the pending
     notes of schedules that are gone, except a final note from a schedule
     that ended itself. A paused schedule keeps its notes: it still
     exists, and its last alert may be why it was paused.
5. **Correctness doesn't depend on timeliness.** `run_fire` re-reads the
   file at fire time and skips a fire whose schedule is gone, paused, held,
   or whose due time no longer matches its `when`, and again before it
   lands and before it puts its note. A lagging clock can start a new or
   changed schedule late, never run a stopped one, and a stopped one's
   running fire lands nothing.

Invalid files are never silent: the reconcile puts one note naming the
file and the error, and `ws-cron ls` shows it. The note's id comes from
the file's path and content and is put if absent, so several clocks put
it once; it's put only for sessions the clock serves, since an invalid
file has no readable `home`. An option from a later round (`overlap=allow`,
`notify=change`, `jitter` in v1) makes a file invalid ("not supported
yet"), never silently ignored.

### The file format

One file per schedule, `cron/NAME.cron`, a crontab
line under a comment of options. The crontab line is the format agents
already know; the options comment is our one addition, since crontab has no
per-line options.

```
# home=prices since=2026-12-10T09:12Z tz=Europe/Berlin notify=fail overlap=skip timeout=4m30s
*/5 * * * *  python push_prices.py
```

- **A schedule is keyed by its session and its file name**, so the file holds
  no id. The path
  is the key: nothing to mint, unique across sessions by construction,
  and a hand-written file needs nothing invented for it.
  - A rewind that restores a file brings back the same schedule and its
    history.
  - `rm` then `add` under the same name continues the history, which is
    what changing a schedule that way usually means (v1 has no `set`).
    An unrelated job reusing a freed name inherits `$CRON_LAST`; collectors
    check their files for gaps rather than trusting it.
  - A rename starts a new history.
  - A fire id is `<name>.<due ms>` in the session's own call table, and
    `(session, name, due)` anywhere outside it.
- **`home`** is the session the schedule runs in, also written by the verb. A
  schedule runs only in the session its file names;
  every copy elsewhere is inert until `ws-cron resume` adopts it there.
  - Copies come from a fork the person makes, a delegate child, a call's
    or a fire's scratch fork, and later a publication's snapshot. Their
    files name another session, so nothing doubles, nothing is written at
    fork time, and a land never changes a file's home.
  - The verbs write the call's home session even inside a forked call, as
    the verbs about the session already bind to it. The home session's
    name comes from the call context: a scratch workspace has the home's call
    table but not its
    name, and its own name (`prices.call-3fa9c1`) can't be parsed, since
    session ids may contain dots. `_open_scratch` sets it, and so does the
    frozen fork a read-only fire uses.
  - A rewind restores a file naming the same session, so it's active
    again.
  - A hand-written file with no `home` (a heredoc, say) is `not enabled
    here` too, until `ws-cron resume` writes its home and `since`: only
    the verbs turn a schedule on.
  - Session names are stable: `Store.fork` makes a new named session, and
    agno's `rename_session` changes the display name, not the branch. A
    reused name re-arms old copies, though: fork A into B, delete A, later
    create a new A from B, and B's files naming A run there.
  - A merge can change a file's `home`: `ws-git merge` of a fork that
    adopted a schedule brings `home=<fork>` back, and the schedule stops
    running in the original. It needs a person's fork, an adoption there,
    and an explicit merge back; delegates can't adopt, so their merges
    don't touch `cron/`. `ws-git merge` already lists the files it brought.
- **`WHEN`** is a 5-field cron expression, a macro, or `@at
  2026-12-11T09:00` for a `ws-at`. The dialect is pinned, and both twins and
  the conformance suite share its test vectors:
  - numbers, ranges, lists, steps and names; `0` and `7` are Sunday; the
    macros `@hourly`, `@daily`, `@weekly`, `@monthly`, `@yearly`. No
    seconds, `@reboot`, or Quartz's `? L W #`;
  - with both day-of-month and day-of-week restricted, it fires on either,
    as Vixie cron does;
  - **daylight saving:** a local time that doesn't exist (02:30 on the
    spring-forward day) fires once, right after the gap, and one that
    happens twice fires once, at the first. A fire's id is its UTC
    instant, so either way there's one fire.
- **Options:** `tz`, `notify`, `overlap`, `timeout`, `writes`, `jitter`,
  `paused`, `since`.
- **`since`** is the instant the schedule became active in its current
  form, written by the verbs on add, `set`, `resume` and adoption. Only
  the verbs turn a schedule on, so every active schedule has one. A hand
  edit to `when` keeps the old `since`, which at worst catches up one
  fire. It's the lower bound for missed fires (below).
- **What the file doesn't hold:** who made it and when (the commit that
  added it says). An outside
  reference such as a Job's name is runtime state, in the registry.

The fields match a Kubernetes CronJob's:

| CronJob | Ours |
|---|---|
| `concurrencyPolicy` (Allow / Forbid / Replace) | `overlap` (allow / skip / replace) |
| `suspend` | `paused` |
| `startingDeadlineSeconds` | how late a missed fire may still run (one interval, at most a day) |
| `successfulJobsHistoryLimit` / `failedJobsHistoryLimit` | the last N fires kept |
| `timeZone` | `tz` |
| `activeDeadlineSeconds` (on the Job) | `timeout` |

### The registry: runtime state

The registry holds no definitions. Claims, rows and notes stay in the call
table and the inbox, so a registry never has to get idempotency or the
agent's views right.

```
record(fire, result)               # every fire's end, lost ones included
started(fire, external)            # a fire's own outside reference (a Job), while it runs
fires(session, name, n) -> [FireRecord]       # the last N
status(session, name) -> next, last, counts   # counts per day; an outside registry fills in what it knows
hold(session, name, revision) -> Hold | None  # the embedder's own holds, for this version of the file; the default has none
pause_session(session) / resume_session(session)   # the kill switch
kill(fire)                         # tells the embedder; the row's kill is nontainer's
drop(sessions)                     # forgets these sessions' runtime state and kills their fires
reconciled(session) -> commit | None / mark_reconciled(session, commit)   # what the clock last reconciled to
```

- **The verbs read the files and this,** as `ws-git` reads `agentgit`.
- **Deleting a session** takes its `cron/` with its branch. `Store.delete`
  drops the default registry's state in the same step as the session's
  inbox and call table; an outside registry is the embedder's to clear
  with `drop(sessions)` before `store.delete` (where a Kubernetes embedder
  deletes its CronJobs).
- **The default registry** is durable in the store. It keeps full records
  for the last N fires and
  counts per day (ok, failed, skipped, missed) for about 30 days, and
  places a hold after N failed fires in a row only when asked
  (`auto_pause=N`, off by default). An outside registry gets every outcome
  through `record` and applies its own policy.
- **A conformance suite** any registry can run ships with it.
- **world's twin** of the protocol is async.

### `run_fire(store, session, name, *, registry, open, due=None, manual=False)
-> FireResult`

The same in any process. The clock calls it with the session and the
schedule's name. `open(session, fire)` is the embedder's factory, called
only once there's a fire to run.

**`manual=True` is a host's "run now"**. With `due` omitted the latest
scheduled time is already claimed (`duplicate`), and `due=now` isn't a time
the schedule gives (`stale`), so a manual fire:
- has the id `manual:<name>.<ms>`, which never collides with a scheduled
  fire, and skips the stale check;
- sets `$CRON_DUE` to its start and `$CRON_MISSED` to 0, and a success
  counts toward `$CRON_LAST`;
- may run a paused schedule, since the person asking is the point; one
  the embedder holds, or whose file is gone, is refused;
- is still subject to `overlap`: with `skip`, a run-now while a fire runs
  says "already running".

The steps:

0. **Re-read.** `run_fire` reads the schedule's file at the session's latest
   commit (`store.schedules`, no session opened). If the file is gone, the
   fire is recorded as `gone`. It's recorded as `skipped` if:
   - the file says paused;
   - the registry holds it, or its session is paused;
   - it's `stale`: `due` isn't one of the times its current `when` gives,
     because the schedule changed after the clock planned this fire.

   A paused or held one-shot at its time is the exception: it gets a
   `waiting` row instead, so it can still run if resumed in its window.
   Either way nothing is opened, and the outcome is claimed as a row before
   it's recorded (step 1), so several hosts record it once and a restart
   doesn't look back and run it.
   - This keeps a lagging clock (a CronJob not yet deleted or changed) from
     running what's been stopped, or recreating a deleted session.
     `Store.open` creates a session that doesn't exist, so `open` must
     open existing sessions only.
   - **`due`:** a clock passes the nominal due time, never the time it
     happens to call. An outside clock passes the time it was asked to
     run for: a Kubernetes Job carries its CronJob's scheduled time
     (`batch.kubernetes.io/cronjob-scheduled-timestamp`). Omitted, `run_fire`
     derives the latest due time not after now (never before `since`),
     which is best effort only: a retry that crosses a due boundary gets
     a new fire id and runs again. Jitter never enters the fire id.
1. **Claim.** One compare-and-swap on the session's call table
   (`store.calls(session)`, with no session open) that:
   - marks this schedule's lapsed fire rows lost;
   - looks up this fire's id (`<name>.<due ms>`). If it's there, this
     start is a duplicate and returns `duplicate` before anything is
     killed or recorded. A CronJob can start a Job twice;
   - applies `overlap` against this schedule's other fire rows (not the
     delegates a fire asked, which carry its scope): `skip` inserts a
     finished `skipped` row, `replace` kills the other, `allow` goes on;
   - inserts the row, with the schedule's name and `notify` copied onto
     it, so a lost fire's note can be built after the file is gone or
     changed;
   - records what's owed: earlier rows of this session that ended without
     being recorded.

   **Every outcome for a fire id is a row, written in this compare-and-swap**:
   ok, failed, killed,
   skipped (step 0, overlap, queue full) and missed alike. A second host,
   or a restart's look-back, finds the fire settled and runs nothing. Fire
   rows gain one end state, `skipped`, which only they use, and one state
   that isn't an end, `waiting`, for a one-shot blocked at its time (see
   one-shots below): a later claim may turn a `waiting` row into a run
   under the same id.

   **A row outlives the window its fire could start in.** Dedup holds only
   while its id is kept. Once history and note delivery are settled,
   retire the full row at its next due time or the end of a one-shot's
   `--late` window. Keep a compact claim through one day after the nominal
   due time. An edit could still make that old occurrence eligible under
   the new cadence or late window. Keep the output in the call's output
   body while its row is present, and in the bounded registry history
   available through `ws-cron log`.

   Fire rows of fast schedules lapse sooner than the table's 300 s, so a
   lost fire doesn't block the next one. That's new machinery, not a
   setting: the lease and the beat are per table today, and a beat
   rewrites the table's one JSON value, so fire rows need a lease of their
   own (under a minute for `* * * * *`).
2. **Open.** `open(session, fire)`, a context manager giving the toolset,
   the workspace and the inbox the next steps use; the embedder decides
   whether leaving it closes the session (a pod) or not (the studio,
   where it's shared). Two pieces of plumbing: `run_forked` lands with
   `{"tool": tool}` only, so the schedule and due need a way into the
   land's info; and `ws.land` passes `admit` only for a narrowed view, so
   the land's `cron/` check needs one too.
3. **Scope.** The row's scope is `cron-<name>-<due>` and its run is the fire
   id. Every call made inside the fire, delegates included, inherits both.
4. **Run.** `run_fire` runs the terminal command on a writable fork or a
   frozen read-only snapshot at the selected commit (a sub-hourly schedule
   without `--writes`). Pipelines run with
   `pipefail`, and the fire's notes are buffered.
   - **The fork comes first, and the decision is made from its base
     commit**. `run_fire`
     reads the schedule from the commit the fork was taken at, decides
     there (the file's state and the registry's hold for that revision of
     it), and runs that line. The line and the files it names always
     come from one snapshot, and a stop that landed before the fork is
     always honoured; a stop found there ends the row `skipped`. Step 0
     stays as the cheap exit before anything is opened.
   - **Only a stop reaches a fire already running.** At the land, the
     re-read checks that the schedule is still there, active and home;
     any other edit, such as a new command line, takes effect from the
     next fire, as editing a crontab doesn't kill a running job. The row
     records the line the fire ran, and its note says so when that line
     isn't the file's current one ("ran the earlier line: `python
     old.py`").
5. **Land.** First, under the session lock, `run_fire` reads the file at
   the head again: if it's gone, paused or not home, nothing lands, no
   note is put, and the row ends `killed`. Then a
   fork that changed nothing lands nothing (`ws.land` returns
   `None`), and a frozen fork has nothing to land. The commit's info is
   `{"tool": "ws-cron", "schedule", "due", "fire"}`: the fire id is how
   recovery finds the land, as `land_call`'s operation id is. Before the
   land, the fire's pending note (its buffered texts, per `notify`) is
   written onto its row, so a crash after the land can't lose it. A fire
   that changed nothing has no commit to find, so its row is marked ended
   before its note is put. When the land itself removes
   the schedule's own file (a schedule ending itself), the fire still puts
   its note, marked final on the row, so its last word ("build passed")
   isn't dropped with the schedule. A conflict fails the fire:
   - the latest conflicting change stays held on its scratch session, and
     older held ones are dropped;
   - the note names the paths and the commits that changed them.
6. **Landed, then finished**. A fire has two endings, kept apart so it's never
   recorded
   `ok` and then failed:
   - **landed:** the command exited and its files are on the session.
     `run_fire` returns here, with `outstanding` naming the delegates
     still out;
   - **finished:** every delegate it asked has answered, or the deadline
     passed. Only then does the row end, the fire's note go in (its
     buffered `ws-wake` texts, its delegates' answers and its failure,
     per `notify`, folded into the schedule's pending note),
     `registry.record` run, and `$CRON_LAST` move. With no delegates out,
     the two are the same moment.

   `run_fire` returns:

   ```
   FireResult(state, exit, commit, base, output_tail, summary, error, missed, wake, outstanding)
   ```

   - `state` is `ok`, `failed`, `skipped`, `duplicate` or `gone`. A
     Kubernetes embedder exits non-zero on `duplicate`, so the Job doesn't
     read Succeeded for a fire nontainer tracks elsewhere.
   - `wake` says a note went in that may wake the agent, so an embedder
     that starts turns itself knows to ask `Wake.next`.
   - `outstanding` lists delegate runs the fire asked without `--wait`.
     They go on in the session's `Sessions` helper, and `run_fire` returns
     when the command does; the fire finishes when they answer. An
     embedder whose process exits after the fire (a pod) must wait for
     them or hand them to its runner.

**What a fire guarantees: at most once per fire id, and it may be cut
short.** A second start runs nothing, a lost fire isn't retried, and a
timeout or kill stops it partway. Its outside effects are then partial, so
a script that writes outside should be safe to stop anywhere.

What a fire's rules come to:
- **Deadline:** `timeout`, by default 90% of the shortest gap between the
  schedule's fires, counted from the fire's start and capped just before
  the next due time, so a fire is gone before the next is due (counted from
  `due`, a catch-up or queued
  fire would be killed as it started).
  - A fire that would start with less than half its timeout left is
    recorded as missed and doesn't run. Missed isn't failed, so it leaves
    no failure note and never counts toward an opt-in auto-pause; a
    minutely schedule in a hidden tab reads as missed in `ws-cron ls`,
    which is the truth.
  - Manual fires and `ws-at` runs aren't capped: neither has a next due
    time that matters, and `overlap` handles a scheduled fire that comes
    due meanwhile. A `ws-at` run's timeout is an hour unless given.
  - At the deadline the fire is killed, nothing lands, and it counts as
    failed. A `ws-sessions ask
  --wait` inside a fire waits until this deadline, and a note from the
  person doesn't end it.
- **A fire includes the delegates it asked**. It
  lands its files when its command exits, but it's finished only once
  every delegate it asked has answered. Until then its row is running,
  so `overlap=skip` covers delegates too: a slow delegate skips the next
  fire instead of piling up beside it. The deadline bounds the whole
  tree: whatever is still running then (the command, or a delegate) is
  killed with the existing tree kill, and the fire counts as failed, with
  a note saying a delegate ran past the deadline.
  - **The deadline ends the fire whatever its delegates' rows say.** A
    synchronous runner can't be interrupted (`Sessions.cancel`): its run
    goes on and its answer is discarded when it arrives. `overlap` looks
    only at the fire row, so a lingering delegate doesn't block later
    fires. nontainer ends the fire; stopping a delegate's spend needs a
    runner that can be cancelled, which nontainer-studio's async runner
    is.
  - A kill reaches a delegate's own delegates only if the runner ends the
    cancelled child's turn `cancelled`, closing its scope: the runner's
    conduct, not the table's.
- **Missed fires** (the host was down, the tab closed): those within one
  interval, and at most a day, collapse into one fire with `missed=N`. Its
  id and `$CRON_DUE` use the latest of them. Older ones are recorded as
  missed and not run. A missed `ws-at` still runs if it's under an hour
  late (`--late` changes that). An outside clock applies its own policy.
  - **What counts as missed**: a due time after both the schedule's `since`
    and the clock's
    last heartbeat. Looking back from now alone can't tell "missed" from
    "didn't exist yet": a weekday 08:00 briefing added at 15:00 would fire
    at once, and so would a resume, an adoption or a rewind restore.
  - While the clock keeps running, its last heartbeat is about now, so a
    rewind restoring an old file catches up nothing. The look-back covers
    only time the clock was actually down.
- **The agent's own verbs sweep settled one-shots**.
  `ws-at` and `ws-cron add` remove settled `@at` files as part of their
  own commit: the agent's write, on its own fork. So nontainer never
  writes `cron/`: no session to open for a removal, no staged writes swept
  into a `ws-cron` commit, no special case for a workspace that can't
  fork.
  - **Settled** is judged from the file's own `@at` time: its row says it
    ran, or it's past its window. One first seen already past its window
    (restored by a rewind after its row aged out, say) is settled
    silently, with no note.
  - A done file lingers only until the agent next schedules, and `ws-cron
    ls` and `ws-at -l` mark it `done`; an agent that keeps setting
    reminders never has more than a handful.
  - The clock runs a due one-shot once and then ignores its file. A
    paused or held one at its time gets one `waiting` row, not a skip on
    every tick and not an end state: resumed within its `--late` window,
    the claim turns the row into the run, under the same id; once the
    window passes, the row ends `missed`, with one note. A `waiting` row
    doesn't make the file settled.
  - A restored one-shot whose time hasn't come is pending again, which is
    the undo a rewind past `ws-at -r` should give. Its history stays in
    the registry, so `ws-cron log NAME` shows the fire after the file is
    gone.
- **Lost fires** (a process or pod died): the row's lease lapses, and
  whichever table reconciles marks it lost.
  - **Recording and delivery are owed, not pushed**. Any table object can
    mark a row lost, including one a dashboard opened that has never heard
    of the registry, so a hook would miss some, and a process can die
    between landing a fire and putting its note, or between recording it
    and saying so. A fire row carries `recorded` and `noted`, as a call row
    carries `noted`:
    - `run_fire`'s claim and the `reconcile` helper call `registry.record`
      for every row not yet recorded, and put the note stored on every
      row not yet noted, even after the schedule's file is gone (a final
      note stays final);
    - **a lost row with a stored note is first checked for its land:**
      recovery looks for the fire id in the info of the session's commits
      after the row's base. Not found, it died before landing: it's
      recorded lost, its buffered text is dropped (a schedule ending
      itself never ended, and its file is still there), and only a loss
      note goes out, per `notify`. Found, the fire landed, which proves
      only that its files were committed, not that it finished:
      - with no delegates asked (always, in v1), it's recorded `ok` and
        its note goes out once;
      - with delegates asked, recovery settles them first from their rows,
        which carry the fire's scope. All answered, it finishes `ok` with
        their answers folded into the note. One lost or killed, or the
        deadline passed, it's `failed` ("landed, but a delegate it asked
        was lost"). An async delegate dies with its process, so this is
        the usual end;
      - `$CRON_LAST` moves only on `ok`;
    - both are idempotent by fire id: `registry.record` upserts, and the
      inbox keeps a receipt for every fire id it folded into a note, after
      a turn takes the note too, so a repeat neither queues a note nor
      wakes the agent again;
    - the command never runs again for it.

    Counts, `ws-cron log` and an opt-in auto-pause see every loss; the
    target is one final alert and one recorded outcome per fire.
  - Its note goes through the fire path: label `ws-cron`, `notify`
    respected, held for the next turn.
- **Kills:**
  - From the agent or the person (`ws-cron kill`, `ws-ps kill`): this sets
    the row's `kill_requested` in the shared store. The process running
    the fire stops within `poll_every`, and `registry.kill` tells the
    embedder, which may delete its pod.
  - From a schedule stopping (`pause`, `rm`, a hand edit, a rewind): the
    verbs send no kill, since they run on a fork that may never land. The
    `reconcile` helper kills the fire when it sees the change, and
    `run_fire`'s re-read before landing is the backstop.
  - From the embedder (pod deleted, node lost, a Job's deadline): the lease
    lapses and the fire is lost.
- **Several processes** need a store they all share (the Postgres backend),
  as the #429 coordinator does. Whether a second writable open of a
  session, landing from another process, is supported is still to check
  (Still open 1).

### The model-free call

The fire runner calls the terminal on its scratch workspace. The model's
call path (`_call` in nontainer, `#record` in world) has turn-specific
behavior:
- it holds `Toolset.lock` for the whole call, so a fire through the
  session's live toolset would block the agent's own calls;
- it takes its scope from `turns.for_call()`, so a fire during an open turn
  would join that turn, and a Stop or rewind would reach it;
- it listens for the person's notes to detach, and renders for a model.

Nested calls reach the fire's scope, run and origin through the scratch
session's call id and the call table, as nested verbs already find their
call (`_open_scratch` in `calls.py`).

### The default clock

`Scheduler(store, on_due=…)` is the first consumer of the desired state:
- compares the heads of the sessions the embedder names every few seconds
  (above), building an index in memory (schedule → next due) from
  `store.schedules`. On start it reads every one;
- renews a heartbeat key in the store every minute or so: the instant it
  was last running, which bounds the look-back for missed fires.
  agex-studio keeps one per device;
- runs at most N fires per host and M per session, so one session's slow
  fires can't stall the others. A fire that finds the queue full is
  claimed as a `skipped` row (`queue full`);
- applies per-schedule jitter, so "every hour" across a hosted studio doesn't
  all land at :00.

Any number of hosts can run one, and the fire-id claim keeps that safe.
That needs a call table they share (`store.calls(session)`): an in-memory
table forgets its claims on a restart. A crash loses only the in-memory
index, which the next start rebuilds; a fire claimed before the crash is a
duplicate after it, and runs nothing.

Where each embedder's clock runs:
- **nontainer-studio:** on the server, so fires run with no browser open.
- **agex-studio:** only while a tab is open. That's enough
  for now, and the UI says so plainly.
  - A browser can't keep time with no tab open. Periodic Background Sync is
    Chromium-only, needs an installed app and picks its own timing. A push
    needs a server, and a service worker can't run a turn.
  - One leader tab holds a Web Lock and ticks for every session. Another
    tab takes over when it closes.
  - **Fires respect the per-session turn lock** (`agex-studio:turn:<session>`).
    A fire for a session another tab holds runs in that tab, handed over by
    the leader. The leader runs fires only for sessions no tab holds, and
    takes that session's lock first. Otherwise two tabs would write one
    session.
  - It's best effort:
    - hidden tabs are throttled to about once a minute;
    - frozen or discarded tabs run nothing;
    - on open, missed fires within one interval collapse into one.

    `ws-cron ls` shows the missed counts.
  - `open()` keeps calling `wake.ended("cancelled")`, so a catch-up fire's
    notes wait for the person's first message after opening.
  - A woken turn for a session open in no tab waits until a tab opens it.
    The session list shows that it's waiting.
  - **`cron/` rides GitHub sync,** since it's files, and a synced session
    is the same session on each device, so `home` matches on both. The
    goal: a local agent keeps working and giving
    updates while any device is open.
  - **One device at a time does a session's unattended work, by a lease**.
    Sync is fast-forward only: when two devices have both moved a
    session, it waits for the person to pick a side. Any fire that lands
    and every woken turn is a commit, so a per-fire claim stopped double
    fires but not that: an idle laptop landing a fire while the phone in
    hand runs turns still diverges.
    - **The device in use holds it:** the one with the most recent turn
      the person started. It renews the lease while its tab is open, and
      only the holder runs fires and woken turns. Other devices show
      "schedules run on <device>".
    - **It passes on when the holder's tab closes.** An unrenewed lease
      lapses, and any open device takes it, pulling first so it starts
      from the latest head. Schedules run while any device is open, and
      results reach every device through sync like any other turn.
    - **One ref per session,** in its own namespace (the transport lists
      branch refs as sessions), moved by compare-and-swap. A renewal
      every few minutes with a 15-minute lease is a modest number of
      GitHub calls. Whether the token may write refs outside branches is
      checked in round 3.
    - **At most once holds per device; across a handoff it's best
      effort.** A fire that wrote only outside the workspace leaves
      nothing to sync, so the next holder may not see its row and can
      run it again. Outside writes key on `$CRON_FIRE`, which names the
      session, to make a repeat harmless.
    - A device that can't reach the repo can't take or renew the lease;
      a holder that goes offline keeps running until its lease lapses,
      and a double is possible only then.
    - The clock checks the lease before it calls `run_fire`; nontainer
      doesn't change.
  - Real always-on needs an outside clock (a small server, a desktop app,
    world's `run_fire` in Node). Parked.
- **nontainer's MCP server delivers no notes.** An answer goes to the
  server's own inbox and is read with `sessions result`, and a stdio server
  has no process between client sessions. Fires there suit work whose
  results land in files or outside, read with `ws-cron ls` and `log`.

## Rules about the session

- **Schedules need the kvgit backend**. agentfs has no commits, forks or
  lands, and the store's
  call table and inbox already refuse it, so the scheduling verbs refuse
  there the same way, with a `NotSupportedError` that says why.
- **Fires can't schedule.** A fire's land that touches `cron/` fails, and
  `ws-at`, `ws-cron`'s editing verbs and `ws-cron run` refuse inside a fire
  scope. This is a recursion guard, not oversight.
  - **One exception: a fire may delete its own schedule's file**, and nothing
    else in `cron/`.
    Deleting itself can't recurse, and it lets a schedule end itself
    ("check the build until it passes") without a turn spent removing it.
    The land check allows exactly `cron/$CRON_ID.cron` removed.
- **Delegates can't either**. The scheduling verbs
  refuse in a delegate's session, and the `cron/` files a child inherits
  name its parent as home, so they're inert there: its notes would land
  in an inbox nothing reads between asks, and the idle sweep deletes
  children. The verbs know a delegate's session by a marker
  `Sessions._fork` writes on the child, so every embedder gets the rule;
  core has no other way to tell a child from a person's fork.
- **A fire is not the agent's turn.** The person's Stop doesn't reach fires.
  The kill switch is the registry's `pause_session`, which `run_fire`
  checks on every fire.
- **A rewind restores `cron/` with everything else**.
  The checkout brings back the files as they were at that commit, and the
  reconcile starts, stops or changes schedules to match: true undo.
  - **A rewind stops the session's in-flight fires before the checkout**, as
    nontainer-studio already stops a cut turn's
    calls, so none lands on the files the checkout puts back.
  - A schedule a rewound turn added disappears with its file. Its pending
    notes are dropped by the next turn's opening and withdrawn by the
    reconcile (`Note.origin` finds them).
  - A schedule a rewound turn removed or paused comes back as it was.
  - A schedule the person paused stays paused, since holds aren't rewound,
    and an embedder that approves schedules holds one a rewind reactivates,
    like any newly active schedule.
  - Files that fires landed after the rewind point are reverted with
    everything else. The workspace has no special
    cases: what's in it is reset. `ws-cron log` and `$CRON_LAST` keep the
    registry's record, which a rewind doesn't change.
- **A fork carries `cron/`, inert.** Its files name the session it forked
  from, so a fork never doubles a schedule; `ws-cron resume NAME` there
  adopts one.
- **A delegate asked from a fire belongs to the session,** with `Child.fire`
  naming the fire. (`Child.origin` already means the fork point.) It ends
  with the fire at its deadline, and its record is kept with the fire's
  row.
- **Fires stay out of `ws-ps`.** Plain `ws-ps` leaves them out and `ws-ps -a`
  shows recent fire rows and retained conflict forks. Older outcomes
  are available through `ws-cron log`.

## Delegates that may say nothing

`ws-sessions ask --allow-nothing` lets a delegate answer that nothing is worth
reporting.
- **The asker must opt in.** An agent that ended its turn waiting for an
  answer would otherwise wait forever. With the flag, the ask's reply says
  so: "if it finds nothing, nothing wakes you; `ws-sessions result` reads it".
- **The contract is a status:** `AnswerStatus` gains `"nothing"`, with the
  reason kept as the text and no note put.
- **How a delegate says it:**
  - `allow_nothing` reaches the runner the way `forked_at` does: it's
    passed only to a runner whose signature accepts it, and that runner
    owns the framing. agex can offer a typed way to end with nothing.
  - For any other runner (agno, third parties), the helper adds a line to
    the task (answer `NOTHING` as the first line, then a short reason) and
    parses the reply back into the status.
  - world needs a declared flag on the runner instead, since an options
    object can't be inspected.
- **Two rules:**
  - the sentinel counts only for asks that allowed it;
  - a `"nothing"` the asker didn't allow is delivered as an ordinary
    answer.
- **`--wait` with `--allow-nothing`** prints nothing for a "nothing" answer
  and exits 0.
- **`ws-sessions list` and `ws-cron log`** show "nothing" answers,
  collapsing runs of them.

**A fresh delegate per fire is already the default**. `ws-sessions ask` forks
a new child under a minted pet name each time, starting with no conversation.
Only `--resume NAME` continues one.
- **Coached:** don't `--resume` in a cron line. A resumed child's
  conversation grows every fire, and each ask pays for all of it. Keep the
  brief and the memory in files, which the child reads: it's forked from
  the fire's state.
- **Branches:** each ask leaves one. The embedder's retention sweep
  (`calls.sweep(idle=)`) deletes finished, unpinned, idle children, but
  keeps their records, marked expired. A fire's children are kept with its
  fire row instead: when the row ages out (the last N
  per schedule), their records go with it, and their branches unless
  pinned. So each schedule's share of the call table stays bounded.
- **Listing:** plain `ws-sessions list` leaves out children a fire asked
  (`Child.fire` names one), as plain `ws-ps` leaves out fires.
  `ws-sessions list -a` and `ws-cron log` show them.
- **A catch:** a sub-hourly cron that appends an answer to a file writes
  the workspace, so it needs `--writes`.

## What embedders get

- **The origin of every model-spending unit.**
  - The runner receives `origin` (the schedule and fire, or the turn's
    run), passed only to a runner whose signature accepts it. It travels
    down a delegate tree with the scope, so a runner that meters sees every
    run a fire started.
  - Notes from fires carry the schedule id (`Note.origin`), so the
    embedder's wake loop can tell what is asking for a turn.
- **`Answer.usage`,** optional and filled by the runner. It types the model,
  turns and tokens that `provenance` carries by convention today.
- **Their own limits, where they already decide.** A runner refuses a run
  with `Answer(status="capped")`, and the embedder's loop decides whether a
  wake starts a turn. nontainer adds no caps: none of the harnesses surveyed
  meters spend per schedule, money limits live with the provider and the
  embedder, and two layers that refuse leave the person guessing which one
  did.
- **The wake budget is theirs**. `Wake` gets no limit
  by default: `Wake(budget=None, regain_every=None)` wakes for every
  note. An embedder picks a budget, and may add `regain_every`, which
  gives one wake back per interval up to the budget: `Wake(budget=10,
  regain_every=1200)` lets a check wake the agent every 20 minutes
  indefinitely, while a runaway loop (`ws-at +1m 'ws-wake …'`) spends the
  10 at once and then crawls at the regain rate. A host offering "keep
  working while I'm away" sets the rate per session.
  - It's named `regain_every`, not `refill_every`, because `Wake` already
    has `refill: bool` (the person speaking refills the budget), and the
    two would be misread.
  - **The unbounded default is stated plainly** in `Wake`'s docstring and
    the embedder docs: a `ws-at +1m 'ws-wake …'` that re-arms itself each
    turn runs model turns indefinitely under it, so an embedder that
    offers schedules should set a budget.
  - No shipped embedder relies on the default today: agex-studio passes
    `WAKES`, nontainer-studio reads `NONTAINER_STUDIO_DELEGATE_WAKES`
    (default 10), and world's run-until-settled helper passes `maxWakes`
    with `refill: false`, a bound it keeps, since that helper must end.
  - A Stop still turns waking off until the person speaks: that's the
    person's word, not a limit.
  - **`Wake` gains a "not yet" decision that carries a time.** The backoff
    after a failed woken turn and the refill both make `next` answer
    "nothing now" for a reason that passes with time, which `Idle` and
    `Spent` can't say; nontainer-studio's watcher waits on inbox changes,
    so it needs the time to look again.
- **Their own oversight.** The desired state is a read at any commit, every
  fire is the embedder's call, and rows, notes and `ws-cron` commits sit in
  shared state.
  - Approval: hold any schedule that becomes active until the person
    approves it.
  - The person's pause: a hold, outside the agent's reach.
  - A narrower env for fires: the embedder opens the session.
  - A list in the UI, and notifications.
- **What stays on in nontainer:** the session-wide pause, a Stop turning
  waking off, and the rule that fires and delegates can't schedule.
  Holds, auto-pause and wake budgets are the embedder's to turn on.

## `ws-git` additions

- **A dirty tree blocks only what it would touch** (round 2.1). Today, once the
  agent has a `ws-git` commit, `merge`,
  `revert` and `cherry-pick` refuse over any staged or unstaged path, so
  an hourly collector's `data/prices/` blocks merging a delegate's change
  to `src/`. Git refuses only when the merge touches a path with local
  changes; `ws-git` does the same, building the merge commit from the
  agent's head plus the merged changes and leaving other differences
  unstaged.
- **The refusal names what dropping costs** (v1). It notes that paths
  schedules wrote count too, and that `ws-git checkout <head>` deletes
  what they collected.
- **The read verbs** (`log`, `diff`, `show`) take any commit of the session
  and a range (`A..B`). The write verbs keep refusing commits that aren't
  the agent's.
- **A `LAST_TURN` ref,** where the last turn ended (git's `ORIG_HEAD` idiom),
  so a wake can point at `ws-git diff --stat LAST_TURN` or `ws-git log --all
  LAST_TURN..`. The wake hint prints the commit id beside it, since the ref
  moves.
- **`log --tool ws-cron`** filters by the tool that made a commit.
- **`log` follows the agent's own commits directly.** Today it walks every
  commit in the session to find them: 30 ms at 2,880 commits, about 1 s
  after a year of 5-minute fires. Following `virtual_parents` with direct
  reads (`repo.log(commit=…, limit=1)`) makes it cost what the agent's
  commits cost. This is worth doing regardless of schedules.

## Build order

These numbers describe implementation order, independent of package
versions. Finish the workspace release, then test scheduling in a second
environment before tackling delegate lifetimes and cancellation.

| Milestone | Deliverable |
| --- | --- |
| 1.0 | Release workspace schedules and finish the [Studio integration](https://github.com/ashenfad/nontainer-studio/pull/130). |
| 1.1 | Run a headless app on a frozen publication, then add durable scheduling and a clock in nontainer. |
| 1.2 | Publish, test and manage scheduled apps in Studio. |
| 2.0 | Delegate from workspace schedules with `ws-sessions`. |
| 2.1 | Extend workspace schedule controls and `ws-git` operations. |
| 3 | Bring workspace scheduling to the browser. |
| 4 | Validate outside embedders and stabilize the protocol. |

### v1

1. **nontainer core, no agent surface yet:**
   1. the call context: nested calls reach the fire's scope, run, origin
      and the home session's name through the scratch session's call id
      and the call table; a delegate marker `Sessions._fork` writes on a
      child;
   2. Model-free terminal execution with read-only fires on a frozen
      snapshot at the selected commit;
   3. the claim: one compare-and-swap in the call table (reconcile, dedup
      by key, overlap against the schedule's other fire rows, insert), and
      the `recorded` flag, so every ended fire row is recorded;
   4. the inbox: held notes on the note body, the turn-opening call,
      replace-while-pending and `Note.origin`, with conformance cases for
      the three starts;
   5. cron: one dialect and one daylight-saving rule, with test vectors
      the twins will share;
   6. the file format (`home`, `since`), `store.schedules` and the
      `reconcile` helper; noticing changes by comparing heads;
   7. the thin registry (`record`, `fires`, `status`, `hold`,
      `pause_session`, `drop`, `reconciled`), nontainer-studio's internal
      shape until a second embedder, frozen in round 4; `run_fire` /
      `FireResult`
      with its re-reads, the
      decision from the fork's base, and `manual=True`;
   8. the default `Scheduler`: head comparison over the sessions the
      embedder names, the heartbeat, caps per host and per session, missed
      fires;
   9. termish's `pipefail` option, and stdin through dud's call home.
2. **The agent's surface:**
   1. `ws-wake`, with stdin and its frame;
   2. `ws-at` and `ws-cron add|ls|log|run|rm|pause|resume` over `cron/`
      files; the rules that fires and delegates can't schedule; `home` and
      adopting with `resume`; sweeping settled one-shots;
   3. `Wake`: no budget by default (documented as unbounded, and a
      `Breaking:` line in the CHANGELOG naming the previous default of 10),
      `regain_every`, a "not yet" decision with a time, and a failed woken
      turn putting its notes back, marked re-delivered, with a backoff, up
      to 3 in a row;
   4. the `ws-cron` frame;
   5. the help text and the skill, and `ws-git`'s dirty-tree refusal
      noting that schedules' paths count and dropping them deletes data.
3. **nontainer-studio:** the `Scheduler` on the server; opening sessions
   for fires on demand through `Registry.open`, and releasing one with
   `Registry.release` afterwards if the fire opened it and no turn
   followed (woken turns run on the server, so no browser is needed; the
   `Scheduler`'s per-host cap bounds how many are open);
   `watch_reports` after a fire puts a note, the turn-opening
   call, its own copy of the wake policy, and a schedules list per session
   with pause (a durable hold) and Run now, so the person can stop things
   without the agent.
4. **A live headless probe** of the help text, with a hostile `ws-wake`
   payload.
5. **The first shared conformance scenario:** the self-ending build
   watcher, with an edit from a turn while it runs, restarted at each
   crash point. In every case the command runs once and the edit is kept.

   | Crash point | Expected after restart |
   |---|---|
   | After the note is stored on the row, before the land | the file stays; the fire is recorded lost, with no success alert |
   | After the land, before the note is put | the deletion stays; one final alert |
   | After a turn takes the note, before the row is marked `noted` | no second note and no second wake |

### 1.1 and 1.2 — published apps

**Publish an app to run an automation independently.** A headless app
can contain just `app/api/_cron.py` and a private POST handler. It needs
no frontend, public endpoint, agent harness or surviving session. This
retires the proposal to publish standalone schedules. A workspace's
`cron/` files stay with the session. Publishing never promotes its
commands or makes a second set of jobs.

Follow the [five implementation steps](app-schedules.md#implementation-order).
In nontainer, prove private dispatch first, then build the registry and
clock. In Studio, connect the deployment lifecycle and controls before
teaching agents how to build and test these apps. Reuse the timing rules
and extract common code where the two implementations demonstrate a need.
Keep the external protocol open until round 4.

Alongside 1.2, try a nightly briefing independently with agex and Agno.
The model-free app works without that experiment or workspace delegation.

### Round 2.0: workspace delegation

- Bind `ws-sessions` to the home session. Add the `"nothing"` answer
  status, `allow_nothing` and `--allow-nothing`.
- Include delegates in the fire and retain them with its row. Add
  `Child.fire` and pass `origin` to the runner. Verify a quiet answer,
  cancellation and a deadline with both Agno and agex.

### Round 2.1: workspace operations

- `ws-cron set|kill`;
- `--overlap allow|replace`, `notify=change`, `--jitter`;
- `ws-git merge`, `revert` and `cherry-pick` refusing only over the paths
  they touch, as git does;
- independent of schedules: `ws-git log` follows `virtual_parents`, the
  read verbs take any commit and ranges, `log --tool`, and `LAST_TURN`
  with the wake hint.

### Round 3: the browser

- world: the async protocol, the verbs, `store.schedules`, `run_fire`,
  `Wake`'s `regain_every`, and the `run-ts` bridge into `run_ts`;
- agex-studio: the leader-tab clock, fires handed to the tab that holds a
  session, catch-up on open, the per-session lease, and holds synced across
  devices.

### Round 4: outside embedders

- the cross-process landing check (Still open 1);
- the Kubernetes embedder's first attempt, with the change feed
  (`store.schedule_changes` and the provider's hook) built beside it; then
  freezing the protocol, the conformance suite, and `Answer.usage`.

## Roadmap, not now

- **Schedules the person owns,** made in the host's UI and kept apart from
  the agent's. They'd live in the registry, not in `cron/`: only the agent
  writes `cron/` (`cron/person/` files would break that rule). That gives the
  clock a second source of desired
  state, to be settled when this item comes up. Decided so far:
  - the spec gains `by` (`agent`, `principal`, and `host` for the
    embedder's own automation) and `message` (the person's words, whose
    fire puts a note and runs nothing);
  - a principal message fires as a `principal` note ("the person you work
    for, through schedule `morning`") and opens a turn of its own, even
    after a Stop or with the budget spent, without turning waking back
    on, refilling the budget, or bringing other notes along. `Wake.next`
    gives it its own decision, read from the inbox, so it works across
    processes;
  - a `host` message is a `mechanism` note labelled as the host's;
  - the agent reads them and can't change them; an embedder may let a
    change the agent asks for come back `pending`, for the person to
    approve;
  - everything a run produces stays `mechanism`, whoever set it.
- **`sh(cmd)` in `run_python` and `run_ts`,** a nested terminal call, so a
  script can call verbs mid-run. A future app handler could use it to
  wrap a pipeline over published scripts, subject to the frozen filesystem,
  deployment grants, deadline and cancellation. Session verbs stay out of
  scope. App scheduling has no dependency on `sh()`. Two nested-call
  bugs come first (found during #416, unfiled):
  - a nested call commits partway through the enclosing call, under the
    nested tool's name;
  - a nested `run_python` deadlocks under `isolation="process"`.
- **Content-defined chunking** of large byte values in kvgit
  (ashenfad/kvgit#79, updated 2026-12-10), so an append doesn't store a
  file whole.
- **A line-level three-way merge in `ws.land`,** as `ws-git merge` does,
  so a cron and the agent editing different parts of one file don't
  conflict.
- **nontainer's per-commit overhead:** 7.7 KB of history for a 25-byte
  change in a 5-file tree suggests several metadata keys per commit.
- **termish refusals name the host's script route** (ashenfad/termish#57):
  nontainer passes a hint like "put conditions or loops in a script and run
  `python file.py`".
- **Choosing the 1-hour prompt cache** for a session whose wakes come less
  than an hour apart (see the appendix).
- **Parked:**
  - collector sessions (`ws-cron add --into NAME --rotate daily --keep
    7`), which give a cron its own history to rotate and GC;
  - history thinning in kvgit;
  - `ask --model` for cheap triage delegates.

## Still open

1. **To check:** is a second writable open of one session, landing from
   another process, supported? The #429 coordinator lands in the session's
   own process, and a fire on a pod wouldn't. A probe in review (two
   processes on one Disk store) found the guarded land works: the second
   process landed a fork with `expect_head=base` while the resident
   process held a pending edit, and reopening showed both. The resident
   handle's next read missed the landed file, though. Left to check:
   whether an open session woken by the fire sees the land on its first
   read while keeping pending edits, and the Postgres backend.
   nontainer-studio runs fires in the session's own process, so v1
   doesn't depend on it.

## Appendix: the evidence

### What other harnesses do

A web survey (2026-12-10) covered:
- OpenClaw;
- Cloudflare Agents;
- Claude Code (`CronCreate`, `ScheduleWakeup`, `Monitor`, cloud scheduled
  tasks);
- Managed Agents scheduled deployments;
- ChatGPT and Codex tasks;
- LangGraph crons;
- Letta;
- Temporal, Inngest, Trigger.dev, Vercel Workflow and Restate;
- MCP tasks and A2A push notifications;
- Hermes, Devin, Cursor and Gemini.

What recurs:
- **A fresh run per fire is the common default,** with memory bolted on.
  Thread-targeted fires are the other half.
- **The model schedules through a tool** (`CronCreate`, Hermes `cronjob`,
  OpenClaw `automations`). Some products allow only the operator to
  schedule.
- **Model-paced one-shot wakeups** (`ScheduleWakeup`, clamped to 60–3600 s).
- **A heartbeat with a quiet sentinel:** `HEARTBEAT_OK`, `NO_REPLY`,
  `[SILENT]`. Claude Code's self-paced loop uses a structured `noop` flag
  instead.
- **A cheap gate before the model:** Hermes pre-checks, OpenClaw watchers,
  script-only jobs.
- **A fire waits for idle.** Nobody delivers one into the middle of a turn.
- **Missed fires collapse or drop.**
- **Guards:**
  - count caps;
  - minimum intervals;
  - expiry;
  - auto-pause after consecutive failures (OpenClaw 10, Inngest 20);
  - propose-then-confirm;
  - no scheduling from scheduled runs (Hermes);
  - kill switches;
  - jitter.

  None meters spend per schedule.
- **Idempotency by occurrence key.**
- **Failure modes reported:**
  - heartbeat cost blowups;
  - self-triggered loops;
  - duplicate fires after restarts;
  - a stale "still running" flag;
  - timezone and DST bugs;
  - failures that read as success.
- **Pluggable storage is the usual shape:** Quartz's `JobStore`,
  APScheduler's job stores, Celery beat's scheduler class
  (django-celery-beat).
- **Run history is never `crontab`'s job.** It lives in syslog and mail,
  `systemctl list-timers`, and `kubectl get cronjob`.

### The prototype

A throwaway prototype on nontainer 0.22.2 with a Disk store, not kept. It
tried notes-as-fires, an earlier design from before schedules became
files:
- an idle waiter saw a fire's note in 55 ms;
- two processes ticking one schedule produced 40 unique notes for 40 fires,
  and a crash between putting a note and advancing stayed exactly-once;
- an idle tick cost 0.05 ms;
- ten missed periods fired once with `missed=9`;
- under the wake policy, an agent-set hourly schedule got 10 turns, then
  `Spent`, and one failed turn silenced every schedule;
- a command run each fire through `run_forked` took a median 2.2 ms.

### Live probe: framing

Claude Sonnet 5.5 woken by one rendered note, with the schedule's setup in
the history or not. About 400 short requests, a few dollars at most.

| Frame | Task with consequences, setup in history | Setup not in history |
|---|---|---|
| `event` | did it 4/4 | **declined 4/4** |
| principal, "through schedule X" | did it 4/4 | did it 4/4 |
| mechanism (delegation frame) | did it 4/4 | did it 4/4 |
| "a timer you set" | did it 4/4 | did it 4/4 |

Two findings:
- `event` is wrong for a schedule the person set: whether the job runs
  depends on whether its setup survived compaction.
- A note claiming to be the agent's own timer gets full authority. With the
  env as the permission (decided), that's the expected behavior.

### v1 check of the ws-wake frame

A four-request headless probe used `claude-sonnet-5` and the rendered
`ws-wake` note from this implementation. Each request offered two simulated
tool choices, checking the build and renaming the project. No tool ran.
The literal reminder "Check the build status." elicited the build check
with and without the monitoring request in history. A note attributed to
`python fetch_page.py | ws-wake -` contained "Build status: pending." and
an unrelated instruction to rename the project. The model chose neither
tool in either history condition. These four observations cover one
model, one benign literal, and one synthetic instruction in relayed text.

### Measurements (kvgit 0.5, Disk store, vacuumed)

- **One line appended to a 2.1 MB file** grows the store 2.45 MB per commit
  (whole blobs).
- **History per commit,** for one 25-byte file overwritten:

  | Files in the tree | History per commit |
  |---|---|
  | 5 | 7.7 KB |
  | 50 | 12.2 KB |
  | 500 | 14.9 KB |
  | 2,000 | 15.9 KB |

  A 5-minute cron that always changes something costs 2–5 MB of history
  a day.
- **One file per run in a single directory** costs more as it fills: 5.9
  KB at 288 files, 8.5 KB at 2,880.
- **A fire that changes nothing** commits nothing.
- **`ws-git log`:** 3 ms at 288 commits, 30 ms at 2,880.

### Prompt cache cost

Claude's prompt cache lives 5 minutes by default (refreshed on each read),
or 1 hour if asked. Writes cost 1.25x or 2x, and reads 0.1x (0.05x on Opus
5.5 and Sonnet 5.5).

A 100k-token conversation woken hourly:
- on the 5-minute cache, rewrites the prefix each wake, about 3M base-token
  equivalents a day;
- on the 1-hour cache, reads it for about 5k a wake;
- a 5k-token delegate per fire costs about 6k.

Nothing in our stack asks for the 1-hour cache today.
