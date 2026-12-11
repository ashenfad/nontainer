---
name: scheduling
description: Set, test, and inspect a reminder or recurring workspace command with nontainer's ws-at, ws-cron, and ws-wake verbs.
---

# Scheduling workspace commands

Use a one-shot for a specific time and a recurring schedule for a repeated check or script. Confirm the next run time and time zone in the command's output.

```sh
ws-at --name check-ci +20m 'ws-wake "check CI"'
ws-cron add --name collect --tz Europe/Berlin '0 8 * * 1-5' 'python collect.py'
```

Put options first. Quote the cron expression and the command separately. Single quotes around the command defer variables such as `$CRON_DUE` until the scheduled run. Use scripts for conditions and loops. The cron line can compose commands with pipes, `&&`, and `||`.

- Use `ws-at -l` for one-shots and `ws-cron ls` for all schedules. If a schedule you need shows `held`, report the reason shown. Use `ws-cron log NAME -n 5 --failed` to inspect failures.
- Use `ws-cron run NAME` to try the command under the same shell rules. A pipeline returns a failure status if any step fails. The test discards workspace changes and `ws-wake` notes. Use a test endpoint or stub out external writes when trying a command that writes to an external service.
- Runs less than an hour apart have a read-only workspace by default, including cache. Use `--writes` when the job needs to write files. Give each job its own output paths to avoid conflicting edits.
- Keep alerts concise. `ws-wake "text"` leaves a note for a later turn. A failure also leaves a note by default. Use `--notify none` to silence automatic failure notes.
- Use `ws-cron pause NAME` and `ws-cron resume NAME` to pause or resume a schedule. If a schedule shows `not enabled here`, use `ws-cron resume NAME` to enable it in this workspace. Use `ws-cron rm NAME` to remove a schedule or `ws-at -r NAME` to cancel a one-shot.
- If a scheduled command writes to an external service that accepts an idempotency key, pass `$CRON_FIRE` to help the service avoid duplicate writes for that scheduled run.
