# Scheduled routes

Use `app/api/_cron.py` for a published app's jobs. Workspace reminders
stay in the workspace. A scheduled app can be headless.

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

If available, run `ws-app-cron list` against the test environment, then
`ws-app-cron test daily 2030-01-02T09:00Z` for the example above.
Supply an exact due time with its offset. Each invocation reads the
draft again and starts with fresh schedule history. Test data persists.
Verify the resulting data. Confirm activation separately before reporting
that the schedule is running.
