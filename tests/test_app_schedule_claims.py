"""Compare compact claims against plain timestamps."""

import json
import math
from datetime import UTC, datetime
from pathlib import Path
from random import Random
from runpy import run_path

import pytest

from nontainer import Store
from nontainer.apps import AppScheduleRegistry
from nontainer.apps._claims import ClaimTimes, append_claim, compact, prune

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
    assert results[-1]["state_bytes"] < 20_000
    assert all(row["state_bytes"] > 0 and row["write_bytes"] > 0 for row in results)
    assert all(row["writes"] > 0 and row["conflicts"] == 0 for row in results)


def test_flat_registry_migrates_on_first_change_and_rejects_unknown_formats():
    with Store(memory=True) as store:
        reg = AppScheduleRegistry(store)
        dues = [START + i * 60 for i in range(1440)]
        now = dues[-1]
        reconcile(reg, "v1", [at(dues[500])], now)
        doc = reg._doc("app")
        kv, key = store.repo.store, doc._state_key
        old = json.dumps(dict(doc.state(), claims={"a": dues})).encode()
        assert kv.cas_many({key: kv.get(key)}, {key: old}, set())
        view = reg.snapshot("app")
        assert not view.candidates(now)
        assert reg.admit(view, "a", dues[500], now=now) is None
        assert kv.get(key) == old

        reg.set_hold("app", "a", "pause")
        raw = kv.get(key)
        assert len(raw) < len(old) // 10
        restored = AppScheduleRegistry(store).snapshot("app")
        assert restored.claims["a"] == dues
        assert restored == reg.snapshot("app")
        assert restored.holds == {"a": "pause"}
        unknown = b'["claims-v2",{}]'
        assert kv.cas_many({key: raw}, {key: unknown}, set())
        with pytest.raises(ValueError, match="unsupported"):
            reg.bind("app", "v2", now=now)
        assert kv.get(key) == unknown


def test_prune_matches_flat_list_across_runs_holes_and_late_finishes():
    rng = Random(431)
    for keep in (False, True):
        flat = []
        blocks = []
        for i in range(200):
            start = START + i * 3021 + rng.choice([0, 0.25, -0.125])
            step = rng.choice([10, 30, 60])
            batch = [start + step * j for j in range(rng.randint(4, 30))]
            batch.pop(rng.randrange(len(batch)))
            if rng.randrange(3) == 0:
                batch.append(batch.pop(0))
            for due in batch:
                append_claim(blocks, due)
            flat.extend(batch)
            now = start + rng.choice([0, DAY, DAY + step])
            if rng.randrange(2):
                now = math.nextafter(now, math.inf)
            latest = max(flat) if keep else None
            expected = [t for t in flat if t == latest or t + DAY >= now]
            assert prune(blocks, now, DAY, keep_latest=keep) == (expected != flat)
            flat = expected
            times = ClaimTimes(blocks)
            assert list(times) == flat
            assert times[::-2] == flat[::-2]
            for j in range(-len(flat), len(flat)):
                assert times[j] == flat[j]
            with pytest.raises(IndexError):
                times[len(flat)]
            for due in batch:
                assert (due in times) == (due in flat)
                assert (math.nextafter(due, math.inf) in times) is False


def test_subtraction_rounding_does_not_manufacture_regular_claims():
    # At an exponent boundary the smaller timestamp has finer resolution.
    start = math.nextafter(1.0, 0.0)
    assert 2.0 - start == 1.0
    dues = [start, 2.0, 3.0, 4.0, 5.0]
    blocks = compact(dues)
    assert list(ClaimTimes(blocks)) == dues
    assert prune(blocks, DAY + 3, DAY, keep_latest=True)
    assert list(ClaimTimes(blocks)) == dues[2:]
    large = [-1.0e16, 0.0, 1.0e16, 2.0e16]
    assert compact(large) == large


def test_lookup_and_pruning_do_not_expand_runs(monkeypatch):
    blocks = compact([START + i * 10 for i in range(8640)])
    assert len(blocks) == 1
    assert ClaimTimes(blocks) == ClaimTimes(list(ClaimTimes(blocks)))
    assert ClaimTimes(blocks) != ClaimTimes(blocks[:-1])
    monkeypatch.setattr(ClaimTimes, "__iter__", lambda self: pytest.fail("expanded"))
    assert prune(blocks, START + DAY + 10, DAY, keep_latest=True)
    times = ClaimTimes(blocks)
    assert len(times) == 8639
    assert times[0] == START + 10 and times[-1] == START + DAY - 10
    assert START not in times and START + 30 in times and START + 31 not in times


def test_disk_race_after_day_offline(tmp_path):
    bench = run_path(str(Path(__file__).parents[1] / "benchmarks/app_schedules.py"))
    result = bench["race"](tmp_path, 4)
    assert result["coalesced"] == DAY // 10 - 1
    assert result["writes"] >= 8
    assert 0 < result["claim_bytes"] < 512
