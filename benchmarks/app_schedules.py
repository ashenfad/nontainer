"""Measure interval registry cost independently of workers and app code.

PYTHONPATH=. python benchmarks/app_schedules.py --repeats 5
Use --disk for a fresh temporary SQLite store per workload.
"""

import argparse
import json
import platform
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from statistics import median
from threading import Barrier
from time import perf_counter, process_time
from unittest.mock import patch

from nontainer import Store
from nontainer.apps import AppScheduleRegistry
from nontainer.apps.schedules import AppScheduleRecord

DEPLOYMENT = "benchmark"
DAY = 86400
# Include a fractional anchor as in a real activation.
START = 1_800_000_000.125


def validate(route):
    if route != "_tick":
        raise ValueError(route)


@contextmanager
def count_writes(store, key):
    """Count committed registry payloads, excluding storage engine overhead."""
    kv = store.repo.store
    original = kv.cas_many
    counters = {"writes": 0, "write_bytes": 0, "conflicts": 0}

    def cas(expected, writes, removes):
        success = original(expected, writes, removes)
        if key in writes:
            if success:
                counters["writes"] += 1
                counters["write_bytes"] += len(writes[key])
            else:
                counters["conflicts"] += 1
        return success

    with patch.object(kv, "cas_many", cas):
        yield counters


def seed(reg, entries, first, end, step):
    """Build prior successful decisions in chunks, outside the timed path.

    Use the registry recorder so this also exercises the next storage format.
    No application execution or CAS per historical fire is simulated.
    """
    doc = reg._doc(DEPLOYMENT)

    def record(state, read):
        for offset in range(first, end, step):
            due = START + offset
            for index, row in enumerate(entries):
                name = row["id"]
                state["through"][name] = due
                reg._record(
                    state,
                    AppScheduleRecord(
                        "v1",
                        name,
                        due,
                        f"{offset:056x}{index:08x}",
                        "ok",
                        due,
                        due,
                        None,
                    ),
                )
        return None, {}, set()

    doc.change(record)


def batch(reg, entries, now):
    key = reg._doc(DEPLOYMENT)._state_key
    with count_writes(reg.store, key) as counts:
        cpu = process_time()
        start = perf_counter()
        view = reg.snapshot(DEPLOYMENT)
        pending = view.candidates(now)
        read = perf_counter()
        fresh = reg.reconcile(view, entries, validate_route=validate, now=now)
        candidates = fresh.candidates(now)
        if pending != {row["id"]: now for row in entries} or candidates != pending:
            raise RuntimeError("unexpected due batch")
        for name, due in candidates.items():
            run = reg.admit(fresh, name, due, now=now)
            if not run or run.coalesced or not reg.finish(run, "ok", now=now):
                raise RuntimeError(f"failed to settle {name}")
        end = perf_counter()
        cpu = process_time() - cpu
    settled = reg.snapshot(DEPLOYMENT)
    if settled.candidates(now):
        raise RuntimeError("settled slot still eligible")
    return {
        "snapshot_ms": (read - start) * 1000,
        "batch_ms": (end - start) * 1000,
        "cpu_ms": cpu * 1000,
        **counts,
    }


def measure(store, jobs, step, repeats):
    reg = AppScheduleRegistry(store, min_interval=10)
    entries = [
        dict(id=f"job-{i:02}", route="_tick", every=f"{step}s") for i in range(jobs)
    ]
    bound = reg.bind(DEPLOYMENT, "v1", now=START)
    reg.reconcile(bound, entries, validate_route=validate, now=START)
    key = reg._doc(DEPLOYMENT)._state_key
    cursor = step
    # START is the activation instant. The first due time is START + step.
    for day in range(3):
        end = day * DAY + step
        while cursor < end:
            # Exercise pruning at six-hour boundaries and after each sampled
            # batch. Never manufacture a day-two registry with two days of claims.
            stop = min(cursor + 6 * 3600, end)
            seed(reg, entries, cursor, stop, step)
            cursor = stop
            reg.reconcile(
                reg.snapshot(DEPLOYMENT),
                entries,
                validate_route=validate,
                now=START + cursor,
            )
        view = reg.snapshot(DEPLOYMENT)
        expected = min(day, 1) * DAY // step
        if any(len(view.claims.get(row["id"], ())) != expected for row in entries):
            raise RuntimeError("incorrect retained history")
        size = len(store.repo.store.get(key))
        samples = []
        for _ in range(repeats + 1):
            samples.append(batch(reg, entries, START + cursor))
            cursor += step
        yield {
            "jobs": jobs,
            "period_s": step,
            "history_h": 24 * day,
            "retained_slots": jobs * expected,
            "state_bytes": size,
            **{k: round(median(s[k] for s in samples[1:]), 3) for k in samples[0]},
        }


def race(path, rounds):
    """Two independent owners after a crash, a day offline and a rollback."""
    entries = [dict(id="counter", every="10s", route="_tick")]

    def refresh(reg, version, now):
        view = reg.bind(DEPLOYMENT, version, now=now)
        return reg.reconcile(view, entries, validate_route=validate, now=now)

    with Store(path) as store:
        reg = AppScheduleRegistry(store, min_interval=10)
        refresh(reg, "v1", START)
        seed(reg, entries, 10, DAY, 10)
        due = START + DAY
        view = refresh(reg, "v1", due)
        if not reg.admit(view, "counter", due, now=due):
            raise RuntimeError("missing in-flight occurrence")
        reg.set_hold(DEPLOYMENT, "counter", "maintenance")

    with Store(path) as first, Store(path) as second:
        owners = [AppScheduleRegistry(s, min_interval=10) for s in (first, second)]
        reg, peer = owners
        now = due + DAY
        view = refresh(reg, "v2", now)
        interrupted = view.running["counter"]
        if not peer.finish(interrupted, "unknown", now=now):
            raise RuntimeError("could not retire orphaned claim")
        view = refresh(peer, "v1", now)
        if view.history[0].state != "unknown" or view.candidates(now):
            raise RuntimeError("lost hold or outcome on rollback")
        reg.set_hold(DEPLOYMENT, "counter", None)
        if reg.admit(view, "counter", due, now=due):
            raise RuntimeError("replayed unknown occurrence")
        key = reg._doc(DEPLOYMENT)._state_key
        gate = Barrier(2)

        def contend(owner):
            gate.wait(timeout=10)
            return owner.admit(view, "counter", now, now=now)

        with (
            ThreadPoolExecutor(max_workers=2) as pool,
            count_writes(first, key) as left,
            count_writes(second, key) as right,
        ):
            cpu = process_time()
            for index in range(rounds):
                view = refresh(reg, "v1", now)
                winners = [run for run in pool.map(contend, owners) if run]
                if len(winners) != 1:
                    raise RuntimeError("expected exactly one winner")
                run = winners[0]
                if run.coalesced != (DAY // 10 - 1 if index == 0 else 0):
                    raise RuntimeError("unexpected backlog")
                if not peer.finish(run, "ok", now=now):
                    raise RuntimeError("could not settle winner")
                settled = reg.snapshot(DEPLOYMENT)
                if settled.candidates(now) or settled.candidates(now - 10):
                    raise RuntimeError("settled or skipped slot still eligible")
                now += 10
            return dict(
                rounds=rounds,
                coalesced=settled.stats["counter"].coalesced,
                claim_bytes=settled.claim_bytes,
                cpu_ms=round(1000 * (process_time() - cpu), 3),
                **{key: left[key] + right[key] for key in left},
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disk", action="store_true")
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument(
        "--race",
        action="store_true",
        help="race two SQLite owners after restart, using --repeats rounds",
    )
    args = parser.parse_args()
    if not 1 <= args.repeats <= 100:
        parser.error("use 1 to 100 repeats")
    if args.race:
        import tracemalloc

        with tempfile.TemporaryDirectory() as path:
            tracemalloc.start()
            result = race(path, args.repeats)
            result["peak_python_bytes"] = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
            print(json.dumps(result, sort_keys=True))
        return
    for jobs in (1, 10):
        for step in (60, 10):
            with (
                tempfile.TemporaryDirectory() as path,
                Store(path) if args.disk else Store(memory=True) as store,
            ):
                for row in measure(store, jobs, step, args.repeats):
                    print(
                        json.dumps(
                            dict(
                                row,
                                repeats=args.repeats,
                                backend="sqlite" if args.disk else "memory",
                                python=platform.python_version(),
                                system=platform.platform(),
                            ),
                            sort_keys=True,
                        ),
                        flush=True,
                    )


if __name__ == "__main__":
    main()
