"""Reference claim membership for future storage changes."""

from datetime import UTC, datetime
from pathlib import Path
from random import Random
from runpy import run_path

import pytest

from nontainer import Store
from nontainer.apps import AppScheduleRegistry

START = 1_800_000_000.125
DAY = 86400


def at(due):
    return dict(
        id="a",
        at=datetime.fromtimestamp(due, UTC).isoformat(),
        route="_tick",
        late="1d",
    )


def reconcile(reg, version, rows, now):
    view = reg.bind("app", version, now=now)
    view = reg.reconcile(view, rows, validate_route=lambda _: None, now=now)
    assert not view.errors and not view.discovery_error
    return view


@pytest.mark.parametrize("seed", [7, 91])
def test_exact_claims_after_retiming_and_rollback(seed):
    # Keep a plain set independent of the registry's representation. Slots
    # folded into an interval decision do not become exact one-shot claims.
    rng = Random(seed)
    with Store(memory=True) as store:
        reg = AppScheduleRegistry(store, min_interval=10, history=2)
        claimed = set()
        interval = dict(id="a", every="10s", route="_tick")
        view = reconcile(reg, "v1", [interval], START)
        for step in range(1, 101):
            now = START + 10 * step
            if rng.randrange(4) == 0:
                continue
            run = reg.admit(view, "a", now, now=now)
            assert run and reg.finish(run, "ok", now=now)
            claimed.add(now)

        # Reuse the ID with holes, repeats and fractional exceptions. Move
        # back and forth between versions and sometimes remove the ID first.
        probes = [START + 10 * step for step in range(1, 101)]
        probes += [due + 0.25 for due in probes[::5]]
        probes *= 2
        rng.shuffle(probes)
        for i, due in enumerate(probes):
            now = START + 1100 + i
            if rng.randrange(6) == 0:
                reconcile(reg, "v2", [], now)
            view = reconcile(reg, rng.choice(["v1", "v2"]), [at(due)], now)
            assert set(view.claims["a"]) == claimed
            assert view.candidates(now) == ({} if due in claimed else {"a": due})
            run = reg.admit(view, "a", due, now=now)
            if due in claimed:
                assert run is None
            else:
                assert run and reg.finish(run, "ok", now=now)
                claimed.add(due)
        # Compare membership at the exact inclusive pruning boundary and
        # retain only the newest decision once the entire series expires.
        for edge in (START + 500, START + 500.125, START + 2000):
            view = reconcile(reg, "v1", [at(max(claimed))], edge + DAY)
            assert set(view.claims["a"]) == {
                t for t in claimed if t >= edge or t == max(claimed)
            }
        assert not reconcile(reg, "v1", [], START + DAY + 2001).claims


def test_measurement_exercises_two_retention_windows():
    benchmark = run_path(str(Path(__file__).parents[1] / "benchmarks/app_schedules.py"))
    with Store(memory=True) as store:
        results = list(benchmark["measure"](store, jobs=2, step=60, repeats=1))
    assert [row["retained_slots"] for row in results] == [0, 2880, 2880]
    assert all(row["state_bytes"] > 0 and row["write_bytes"] > 0 for row in results)
    assert all(row["writes"] > 0 and row["conflicts"] == 0 for row in results)
