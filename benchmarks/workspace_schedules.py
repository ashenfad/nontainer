"""Measure local workspace fires on disk with a synthetic one-minute grid."""

import argparse
import json
import math
import platform
import tempfile
import time
from contextlib import closing, nullcontext
from datetime import UTC, datetime
from statistics import median

from nontainer import Store
from nontainer.schedule_registry import ScheduleRegistry
from nontainer.scheduler import Scheduler

CASES = {
    "read": ("echo ready", False),
    "write": ("echo $CRON_DUE >> ticks", True),
    "note": ("ws-wake ready", False),
    "failure": ("echo offline && false", False),
}


def measure(case, rounds):
    command, writes = CASES[case]
    with (
        tempfile.TemporaryDirectory() as path,
        Store(path) as store,
        store.open("bench") as ws,
        closing(
            Scheduler(
                store,
                ["bench"],
                registry=ScheduleRegistry(store),
                open=lambda *_: nullcontext(ws),
            )
        ) as clock,
    ):
        start = int(time.time())
        anchor = datetime.fromtimestamp(start, UTC).isoformat()
        ws.files.write(
            "cron/check.cron",
            f"# home=bench since={anchor} writes={str(writes).lower()} notify=fail\n@every 1m {command}\n",
        )
        if clock.tick(now=start):
            raise RuntimeError("unexpected activation")
        elapsed = []
        wakes = commits = 0
        cpu = time.process_time()
        for i in range(1, rounds + 1):
            before = time.perf_counter()
            (task,) = clock.tick(now=start + i * 60)
            result = task.result(timeout=30)
            elapsed.append(1000 * (time.perf_counter() - before))
            if result.state != ("failed" if case == "failure" else "ok"):
                raise RuntimeError(result)
            commits += int(result.commit is not None)
            if result.wake:
                (note,) = ws.inbox().drain_opening()
                if note.origin != "check":
                    raise RuntimeError(note)
                ws.inbox().settle()
                wakes += 1
        cpu = time.process_time() - cpu
        if writes and len(ws.files.read("ticks").splitlines()) != rounds:
            raise RuntimeError("missing landing")
        expected = {"failure": 1, "note": rounds}.get(case, 0)
        if wakes != expected or commits != (rounds if writes else 0):
            raise RuntimeError(
                f"unexpected totals: {wakes} notes and {commits} commits"
            )
        rows = store.calls("bench").records.rows()
        return dict(
            case=case,
            rounds=rounds,
            commits=commits,
            wakes=wakes,
            full_rows=len(rows.calls),
            compact_claims=len(rows.fire_claims),
            median_ms=round(median(elapsed), 3),
            p95_ms=round(sorted(elapsed)[math.ceil(rounds * 0.95) - 1], 3),
            cpu_ms_per_fire=round(cpu * 1000 / rounds, 3),
            system=platform.platform(),
            python=platform.python_version(),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=60)
    args = parser.parse_args()
    if not 1 <= args.rounds <= 1440:
        parser.error("use 1 to 1440 rounds")
    for case in CASES:
        print(json.dumps(measure(case, args.rounds), sort_keys=True), flush=True)
