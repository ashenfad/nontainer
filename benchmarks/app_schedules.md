# App schedule registry baseline

One deployment with ten aligned ten-second schedules retained **86,400
claims** after one day. The count stayed flat through day two. At that
point a single batch submitted **27.49 MB** of registry state across 21
successful writes. The equivalent one-minute workload submitted **4.81 MB**.
This is the cost of the registry alone, before running any app code.

## Results

Measured on 2026-12-15 at `ac11431`, on an Apple M4 with 24 GiB, macOS
26.5 arm64, Python 3.12.3 and kvgit 0.5.3. Each cell with two numbers gives
the 24-hour and 48-hour samples, in that order. Times are medians in ms.

| Jobs | Period | Claims retained | State bytes at 48 h | Payload bytes per batch at 48 h | Memory batch | SQLite batch |
|---:|---:|---:|---:|---:|---:|---:|
| 1 | 60 s | 1,440 | 32,846 | 98,779 | 2.27 / 2.31 | 2.50 / 2.53 |
| 1 | 10 s | 8,640 | 140,846 | 422,779 | 10.48 / 10.78 | 11.06 / 11.33 |
| 10 | 60 s | 14,400 | 229,064 | 4,814,104 | 113.53 / 115.08 | 118.33 / 121.00 |
| 10 | 10 s | 86,400 | 1,309,064 | 27,494,104 | 651.69 / 672.86 | 678.54 / 695.00 |

[All 24 observations](app_schedules.jsonl) include empty-start runs,
snapshot and candidate time, CPU time and successful write counts.
The day-two ten-job SQLite run took 695 ms per batch, of which the initial
snapshot and candidate scan took 4.79 ms. CPU time was 691 ms. Starting
with empty history, the same batch took 4.07 ms. The single-writer run
had no competing clock. Time spent waiting for contention is unmeasured.

The registry serializes one document per deployment. A ten-job batch
writes that document once during reconciliation, ten times for admission
and ten times for settlement. The 50-row history cap bounds the displayed
records. Exact claims have their own retention window. The extra 24 bytes
at 48 hours are consistent with the pruning timestamp entering the state.

## Reproduce

Run from the repository root in the SDK development environment.

```sh
PYTHONPATH=. python benchmarks/app_schedules.py --repeats 5 > memory.jsonl
PYTHONPATH=. python benchmarks/app_schedules.py --repeats 5 --disk > disk.jsonl
python -m pytest tests/test_app_schedule_claims.py
```

[The harness](app_schedules.py) creates a fresh store per workload and
enables ten-second intervals just for that registry. It uses fractional
activation times and the actual elapsed schedule definitions. It seeds
successful historical decisions via the private recorder in chunks of at
most six hours, then reconciles to prune. This simulates the retained
history without waiting two days or admitting each historical fire.

At each checkpoint, `state_bytes` and `retained_slots` describe the state
before warm-up. The harness skips one warm-up batch, then advances one
interval for each sample. The zero-hour sample therefore includes short
histories as the measured batches accumulate. Each batch takes a snapshot,
selects candidates, reconciles the same entries, checks eligibility again,
and admits and settles each due ID serially. It checks for duplicate
eligibility after settlement outside the timed region.

`write_bytes` counts successful compare-and-swap payload bytes for the
registry key. SQLite pages, journal writes, process startup, actual
discovery code, workers and handler costs are outside this metric.
The [Studio workload](https://github.com/ashenfad/nontainer-studio/pull/159)
exercises live workers and visitors separately.

## What to compare next

Repeat the same traces before changing dispatch order. Check that regular
schedules take less space and CPU, including the minute case. Preserve
exact decisions across holes, fractional timestamps, version changes and
the inclusive retention boundary. The seeded randomized tests use a plain
set as the reference. A last-seen timestamp alone would lose unclaimed
holes when an ID becomes a one-shot. These measurements do not establish
a safe minimum interval for a production deployment.
