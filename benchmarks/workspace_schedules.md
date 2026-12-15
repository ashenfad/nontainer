# Workspace schedule costs

Run from the checkout with the test dependencies installed.

```sh
PYTHONPATH=. python benchmarks/workspace_schedules.py --rounds 60
```

Each tick measures the local clock through claim, scratch execution,
result persistence and any inbox delivery. The harness drains each note
before the next tick to distinguish suppression from inbox coalescing.
Process CPU includes the drain. The writable case checks committed lines
against the number of fires.

## Local sample

[Raw measurements](workspace_schedules.jsonl) on macOS-26.5-arm64-arm-64bit
with Python 3.12.3. Each case runs 60 sequential fires
against a fresh disk store. The clock advances in synthetic one-minute
steps. Durations are wall time, excluding time between scheduled slots.

| Workload | Median ms | p95 ms | Commits | Wake notes |
|---|---:|---:|---:|---:|
| Read-only shell | 2.72 | 4.59 | 0 | 0 |
| Append and land | 5.59 | 7.58 | 60 | 0 |
| Explicit wake note | 2.80 | 4.57 | 0 | 60 |
| Repeated identical failure | 2.65 | 4.31 | 0 | 1 |

Every case finished with 59 compact occurrence claims and one full
row. All 60 failures settled. Only the first sent a note. All 60 explicit
wake requests sent notes. The host decides whether to start model turns.
This sample measures a single resident workspace with one job.
