---
name: scheduling
description: Set, test, and inspect a reminder or recurring workspace command with nontainer's ws-at, ws-cron, and ws-wake verbs.
---

# Scheduling workspace commands

Use a one-shot for a specific time and a recurring schedule for a repeated check or script. Confirm the next fire and its time zone in the command's output.

```sh
ws-at --name check-ci +20m 'ws-wake "check CI"'
ws-cron add --name collect --tz Europe/Berlin '0 8 * * 1-5' 'python collect.py'
```

Put options first. Quote the cron expression and the command separately. Single quotes around the command defer variables such as `$CRON_DUE` until the scheduled run. Use scripts for conditions and loops. The cron line can compose commands with pipes, `&&`, and `||`.

- Use `ws-at -l` and `ws-cron ls` to see the workspace's schedules and any holds. Use `ws-cron log NAME -n 5 --failed` to inspect failures.
- Use `ws-cron run NAME` to test with the schedule's environment and pipeline failure behavior. The test discards its workspace changes and `ws-wake` notes.
- Runs less than an hour apart have a read-only workspace by default, including cache. Use `--writes` when the job needs to write files. Give each writer its own output paths to avoid merge conflicts.
- Keep alerts concise. `ws-wake "text"` leaves a note for a later turn. A failure also leaves a note by default. Use `--notify none` to silence automatic failure notes.
- Each definition lives in `cron/NAME.cron`. Use `ws-cron pause NAME`, `ws-cron resume NAME`, and `ws-cron rm NAME` to manage it. Inherited or hand-written definitions activate when you adopt them with `ws-cron resume NAME`. Only the host can clear its holds.
- A rewind can undo files and schedule definitions. A script can use `$CRON_FIRE` as an idempotency key when it writes to an outside service. The service's writes survive a rewind.
