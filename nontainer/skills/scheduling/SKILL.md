---
name: scheduling
nontainer-scope: workspace
description: Reminders in this chat and recurring workspace commands (ws-at, ws-cron).
---

# Scheduling workspace commands

Use these commands for work that stays in this workspace. Schedules that publish with an app belong in the app.

Start with `ws-cron ls` to see all schedules, including invalid files, and avoid duplicates. `ws-at -l` lists only one-shots.

## Remind once or run every weekday

```sh
ws-at --name check-ci +20m 'ws-wake "check CI"'
ws-cron add --name collect --tz Europe/Berlin '0 8 * * 1-5' 'python collect.py'
```

Put options first. Quote the time expression and command separately. Single quotes defer variables such as `$CRON_DUE` until the run. Check the next time and zone printed. If held, report the reason.

For a temporary check, add `--until +2h` or `--until 2026-12-24T17:00` to `ws-cron add`. Use `ws-cron next NAME -n 5` to check the times. No automatic run starts at or after the cutoff, even after downtime. Running commands can finish. A finished recurring job stays as `done`. Edit `until=` to extend it or remove the job with `ws-cron rm NAME`.

Finished or expired one-shots show as `done`. The next successful creation with `ws-at` or `ws-cron add` removes those files.

One-shots (even `+20m`) and recurring jobs at least an hour apart can write files and cache by default. A recurring job with a shortest interval under an hour is read-only unless you pass `--writes`. Give each job its own output paths.

Run `ws-cron --help` to check the host's minimum elapsed interval (default
`1m`). Use `ws-cron add --every 7m 'python poll.py'` to write `@every 7m`
with a UTC `since` anchor. An
interval created at 09:03 first runs at 09:10. Edits keep the anchor.
Resume records a separate cutoff and skips paused slots. For calendar
alignment, use five fields such as `*/5 * * * *`.

## Change a schedule

Read `cron/NAME.cron` from the workspace root. Edit the time or command in place, keeping the `#` header and its options intact. For example, move collection to 08:30 and check the new time and status.

```sh
cat cron/collect.cron
sed -i 's/^0 8 /30 8 /' cron/collect.cron
ws-cron ls
```

Use `ws-cron pause NAME` and `ws-cron resume NAME` to pause or resume. For a schedule marked `not enabled here`, resume enables it in this workspace. Remove a schedule with `ws-cron rm NAME` or cancel a one-shot with `ws-at -r NAME`.

## Polling other sessions

If the host grants scheduled peer discovery, pipe `ws-sessions directory --jsonl`
to a script. Compare non-null `activity` per session and print `session@head`
for review only when the run list changes. A run finishing under the same ID
keeps its token. Interactive access and previews do not grant scheduled access.

## Checks that need judgment

Use a script for a fixed rule. If scheduled delegation is enabled, use
`ws-sessions` when the check needs judgment. Skip `--name` on recurring asks.

```sh
ws-cron add --name review @daily 'ws-sessions ask --wait --allow-nothing --raw "Report new anomalies in report.md" | ws-wake -'
```

`--raw` pipes just the reply. A quiet check writes nothing and sends no
note. Use `--json` instead for a script that checks `status` and `text`.
It includes a quiet reason with status `nothing`, so avoid piping JSON
directly to `ws-wake`. Only `answered` and `nothing` succeed. An interrupted
wait can leave the pipe empty and fail. A preview cannot start delegates.

## Test and troubleshoot

- Test scripts on copies or synthetic inputs with separate output paths and cache keys. Never overwrite a user upload to simulate a change. Stub external writes or use a test endpoint.
- If `ws-cron --help` lists `run`, `ws-cron run NAME` tests the command and discards file changes, cache updates and `ws-wake` notes. Otherwise use `ws-cron next NAME` to check times without executing the command. **External calls still happen and may cost money.** A real run can save state and deliver notes. For authorized external writes, use `$CRON_FIRE` as an idempotency key if the service supports it.
- In a scheduled run, `python check.py | ws-wake -` fails if `check.py` fails, even when `ws-wake` succeeds. Inspect failures with `ws-cron log NAME -n 5 --failed`.
- `ws-wake "text"` leaves a note for a later turn. Failures also leave notes unless you set `--notify none`. An unchanged recurring failure sends one automatic note per 24h until success or a definition change. Inspect `ws-cron log NAME --failed` for repeats. Hosts can limit automatic turns even when a note was delivered.
