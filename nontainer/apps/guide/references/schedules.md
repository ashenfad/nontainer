# Scheduled routes

Use `app/api/_cron.py` for an app's jobs. Workspace reminders
stay in the workspace. A scheduled app can be headless.

Choose exactly one timing field per entry.

- `every` runs after each elapsed period, for example `"every": "7m"`
  or `"every": "1h30m"`. Omit `tz`. The first run is one period after
  discovery on the enabled deployment. Check `ws-app-cron --help` for
  the live and test minimums.

- `cron` uses five fields starting with minutes, or a macro like `@daily`.
  The fastest recurrence is once per minute (`* * * * *`). Use an IANA
  `tz` for local calendar time. The default is UTC.
- `at` runs once at an absolute time with an offset, such as
  `2030-01-02T09:00:15Z`. Seconds are allowed. Omit `tz`.

If the live minimum exceeds the requested cadence, explain the limit.
Computing elapsed steps on a read changes when the writes happen.

```python
def get():
    return [{"id": "daily", "cron": "0 9 * * *", "tz": "UTC", "route": "_daily"}]
```

Discovery takes no request and returns the whole list. Keep it read-only,
give each job a stable ID and store absolute one-shot times once. A time
recomputed relative to now can keep moving into the future.

Define `post(req)` in `app/api/_daily.py`. Use `req.cron.id`,
`req.cron.due` and `req.cron.fire` to identify the occurrence. Use a
stable key for external writes so retries cannot repeat the effect.
An underscore route cannot be called over HTTP. Files and cache are
read-only. Use only the host objects granted to jobs.

When available, check `ws-app-cron --help` before writing the draft.
The host chooses which version runs automatically. If available, use
`ws-app-cron status ID` to check live activation. To test the draft, run

```sh
ws-app-cron list
ws-app-cron next daily -n 3
ws-app-cron test daily --next
```

`next` shows nominal UTC times without running the handler. `test` sends
one POST immediately in the test environment. To test an exact time,
including a past one-shot, use `ws-app-cron test daily 2030-01-02T09:00Z`.
Use `req.cron.due` for the scheduled instant. The handler's wall clock
does not advance to match it. Each command uses fresh schedule history.
Test data persists. Verify the resulting data. Confirm activation
separately before reporting that the schedule is running.

## Test several occurrences

Run `ws-app-cron simulate daily --from 2030-01-02T00:00Z --for 2d`.
Omit the ID to run **all** discovered jobs. Omit `--from` to start now.
Simulation advances scheduler time to each due instant without sleeping.
Jobs share one test environment and one temporary history. Check the
resulting rows. Use a fixed start and repeat to detect duplicate effects.
Only the scheduler and `req.cron.due` follow this timeline. Python and
browser clocks keep running normally.
