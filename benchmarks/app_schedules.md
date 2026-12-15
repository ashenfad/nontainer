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

## Compact claims

The [compact run](app_schedules_compact.jsonl) repeats the same commands
and seed on the same machine as the [flat baseline](app_schedules.jsonl).
These are day-two medians for ten aligned jobs on SQLite after warm-up.
Each pair gives the flat value followed by the compact value.

| Period | Exact retained slots | Registry bytes | Bytes written per batch | CPU, ms | Elapsed, ms |
|---|---:|---:|---:|---:|---:|
| 60 s | 14,400 | 229,064 / 13,328 | 4,814,104 / 282,148 | 119.807 / 5.074 | 121.0 / 5.074 |
| 10 s | 86,400 | 1,309,064 / 13,328 | 27,494,104 / 282,148 | 691.472 / 5.034 | 694.995 / 5.041 |

Both compact workloads write the same amount because each ID needs one
run regardless of its stride. The 50 recent records still take space.
Both workloads still commit 21 writes per batch. Switching to a different
transaction model would be a separate decision. With the memory backend
the ten-second batch took 4.218 ms, down from 672.86 ms.

These are synthetic regular histories. Irregular decisions, gaps and
out-of-order completions can require more runs or single timestamps.
In the worst case, storage still scales with retained decisions. The
benchmark excludes contention, app discovery, handlers and worker queues.


## Recovery under contention

Run from the checkout with the test dependencies installed.

```sh
PYTHONPATH=. python benchmarks/app_schedules.py --race --repeats 100
PYTHONPATH=. python benchmarks/app_schedules.py --disk --repeats 5
```

The race seeds a day of ten-second decisions, closes with the last POST
in flight, then opens two SQLite owners a simulated day later. It checks
the hold across a version change and rollback, retires the orphan as
unknown, reverses time and races two readers for each successive slot.
It fails on replay, an unexpected backlog or any round without one winner.

[One run](app_schedules_race.jsonl) had 100 winners in 100 rounds,
8,639 skipped slots coalesced on recovery and 100 CAS conflicts. The
barrier synchronizes attempts, so the conflict count can vary. CPU and
committed payload bytes cover the race loop. The traced Python peak
includes setup and excludes native allocations and SQLite buffers.
[The separate retention run](app_schedules_recovery.jsonl) used the
same synthetic history protocol as above. For ten ten-second jobs the
state measured 16,624 bytes at 24 hours and 16,658 at 48 hours, retaining
86,400 slots. Neither command runs application code or sleeps for days.
