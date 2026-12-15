"""The host's reconciliation and admission boundary. No worker or clock."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from nontainer import Store
from nontainer.apps import AppScheduleRegistry

NOW = 1_735_689_600  # 2025-01-01 00:00 UTC
DAY = 86400
ONCE = dict(id="a", at="2024-12-31T16:00:00-08:00", route="_post")
REPEAT = dict(id="a", cron="* * * * *", route="_post")


def validate(route):
    if route not in ("_post", "refresh"):
        raise ValueError("unknown route")


def refresh(registry, view, entries, now=NOW):
    return registry.reconcile(view, entries, now=now, validate_route=validate)


@pytest.fixture
def registry():
    with Store(memory=True) as store:
        yield AppScheduleRegistry(store, history=1)


def test_complete_read_isolates_bad_rows_and_rejects_all_duplicates(registry):
    view = registry.bind("app", "v1", now=NOW)
    view = refresh(registry, view, [ONCE, dict(ONCE, id="b"), dict(ONCE, id="gone")])
    view = refresh(
        registry,
        view,
        [
            ONCE,
            None,
            dict(ONCE, id="b", route="missing"),
            dict(ONCE, id=[]),
            dict(ONCE, at="bad"),
            dict(ONCE, id="ok"),
            ONCE,
            {},
        ],
    )
    assert view.ignored.keys() == {1, 3, 7}
    assert "[0, 4, 6]" in view.errors["a"]
    assert view.errors["b"] == "unknown route"
    assert view.schedules.keys() == {"ok"}
    for name in ("a", "b", "gone"):
        assert registry.admit(view, name, NOW, now=NOW) is None
    assert registry.admit(view, "ok", NOW, now=NOW)


@pytest.mark.parametrize(
    "bad",
    [
        {"at": "2025-01-01T00:00:00"},
        {"at": "not a date"},
        {"at": 0},
        {"at": "2025-01-01T00:00Z", "tz": "UTC"},
        {"cron": "@daily", "at": ONCE["at"]},
        {"cron": "bad"},
        {"cron": "0 0 31 2 *"},
        {"cron": "@daily", "tz": "Missing/Zone"},
        {"cron": "@daily", "tz": []},
        {"cron": "@daily", "late": True},
        {"cron": "@daily", "late": "1d1s"},
        {"cron": "@daily", "timeout": "5m"},
        {"cron": "@daily", "body": "x" * 64001},
        {"route": 42, "cron": "@daily"},
        {},
    ],
)
def test_invalid_entry_never_uses_old_definition(registry, bad):
    view = refresh(registry, registry.bind("app", "v1", now=NOW), [ONCE])
    view = refresh(
        registry, view, [{"id": "a", "route": "_post", **bad}, dict(ONCE, id="b")]
    )
    assert view.errors.keys() == {"a"}
    assert view.schedules.keys() == {"b"}
    assert registry.admit(view, "a", NOW, now=NOW) is None


@pytest.mark.parametrize(
    "entries", [{"error": "bad"}, [ONCE] * 3, [dict(ONCE, body="x" * 200)]]
)
def test_incomplete_discovery_suspends_everything_before_validation(registry, entries):
    reg = AppScheduleRegistry(registry.store, max_entries=2, max_bytes=200)
    view = refresh(reg, reg.bind("app", "v1", now=NOW), [ONCE])
    failed = reg.reconcile(
        view, entries, validate_route=lambda _: pytest.fail("partial read"), now=NOW
    )
    assert failed.discovery_error and failed.schedules == view.schedules
    assert reg.admit(view, "a", NOW, now=NOW) is None
    assert reg.admit(failed, "a", NOW, now=NOW) is None
    assert reg.suspend(view, "stale") is None
    failed = reg.suspend(failed, "timeout")
    assert failed.discovery_error == "timeout"
    recovered = refresh(reg, failed, [ONCE])
    assert not recovered.discovery_error
    assert reg.admit(recovered, "a", NOW, now=NOW)


def test_cutoffs_survive_suspension_restart_and_route_edits(tmp_path):
    with Store(tmp_path) as store:
        reg = AppScheduleRegistry(store)
        view = refresh(reg, reg.bind("app", "v1", now=NOW), [REPEAT])
        assert reg.admit(view, "a", NOW, now=NOW) is None
        view = refresh(reg, view, [dict(REPEAT, cron="bad")])
        reg.suspend(view, "timed out")
    with Store(tmp_path) as store:
        reg = AppScheduleRegistry(store)
        view = reg.bind("app", "v2", now=NOW + 120)
        row = dict(REPEAT, route="refresh", body={"data": [1]}, late="1d", tz="UTC")
        view = refresh(reg, view, [row], NOW + 120)
        assert view.schedules["a"].cutoff == NOW
        row["body"]["data"].append(2)
        view.schedules["a"].body["data"].append(3)
        assert reg.admit(view, "a", NOW + 60, now=NOW + 120) is None
        run = reg.admit(view, "a", NOW + 120, now=NOW + 120)
        assert run.route == "refresh" and run.body == {"data": [1]}
        run.body["data"].append(4)
        assert reg.snapshot("app").running["a"].body == {"data": [1]}
        assert reg.finish(run, "failed", now=NOW + 125, error="500")
        assert not reg.finish(run, "ok", now=NOW + 125)
        assert reg.snapshot("app").history[0].error == "500"


def test_changed_cadence_zone_rollback_and_recreation_reset_cutoff(registry):
    view = registry.bind("app", "v1", now=NOW)
    for step, row in enumerate(
        (
            REPEAT,
            dict(REPEAT, tz="America/Denver"),
            dict(REPEAT, cron="@daily"),
            REPEAT,
            ONCE,
            REPEAT,
            None,
            REPEAT,
        )
    ):
        now = NOW + step * 60
        if step == 3:
            view = registry.bind("app", "v2", now=now)
            view = registry.bind("app", "v1", now=now)
        view = refresh(registry, view, [row] if row else [], now)
        if row and "cron" in row:
            assert view.schedules["a"].cutoff == now
            assert registry.admit(view, "a", now, now=now) is None


def test_binding_and_hold_are_checked_at_admission(registry):
    view = refresh(registry, registry.bind("app", "v1", now=NOW), [ONCE])
    registry.set_hold("app", "a", "operator review")
    assert registry.admit(view, "a", NOW, now=NOW) is None
    registry.bind("app", "v2", now=NOW)
    rollback = registry.bind("app", "v1", now=NOW)
    assert refresh(registry, view, []) is None
    assert registry.admit(rollback, "a", NOW, now=NOW) is None
    rollback = refresh(registry, rollback, [ONCE])
    assert rollback.holds["a"] == "operator review"
    registry.set_hold("app", "a", None)
    assert registry.admit(view, "a", NOW, now=NOW) is None
    registry.bind("app", "v1", now=NOW, enabled=False)
    assert registry.admit(rollback, "a", NOW, now=NOW) is None
    registry.bind("app", "v1", now=NOW + 60)
    resumed = registry.bind("app", "v1", now=NOW + 61)
    resumed = refresh(
        registry, resumed, [ONCE, dict(ONCE, id="b", at="2025-01-01T00:01Z")], NOW + 61
    )
    assert registry.admit(resumed, "a", NOW, now=NOW + 61) is None
    assert registry.admit(resumed, "b", NOW + 60, now=NOW + 61)


@pytest.mark.parametrize("delta", [0, 60])
def test_two_clocks_race_same_read(tmp_path, monkeypatch, delta):
    with Store(tmp_path) as first, Store(tmp_path) as second:
        clocks = [AppScheduleRegistry(store) for store in (first, second)]
        view = refresh(clocks[0], clocks[0].bind("app", "v1", now=NOW), [REPEAT])
        barrier = Barrier(2)

        def race(reg, due):
            kv = reg.store.repo.store
            cas = kv.cas_many

            def together(*args):
                monkeypatch.setattr(kv, "cas_many", cas)
                barrier.wait(timeout=5)
                return cas(*args)

            monkeypatch.setattr(kv, "cas_many", together)
            return reg.admit(view, "a", due, now=due)

        with ThreadPoolExecutor(max_workers=2) as pool:
            runs = list(pool.map(race, clocks, [NOW + 60, NOW + 60 + delta]))
        (winner,) = [run for run in runs if run]
        state = clocks[0].snapshot("app")
        assert state.running == {"a": winner}
        assert [r.state for r in state.history] == (["overlap"] if delta else [])
        assert clocks[1].finish(winner, "ok", now=NOW + 121)
        for due in (NOW + 60, NOW + 60 + delta):
            assert clocks[0].admit(view, "a", due, now=due) is None
        assert clocks[1].snapshot("app").history[0].state == "ok"


def test_claim_outlives_history_removal_window_extension_and_rollback(registry):
    first = registry.bind("app", "v1", now=NOW)
    first = refresh(registry, first, [dict(ONCE, late="1m"), dict(ONCE, id="b")])
    run = registry.admit(first, "a", NOW, now=NOW + 60)
    assert registry.finish(run, "ok", now=NOW + 70)
    assert registry.admit(first, "b", NOW, now=NOW + 3601) is None
    empty = refresh(
        registry, registry.bind("app", "v2", now=NOW + 3601), [], NOW + 3601
    )
    assert [r.state for r in empty.history] == ["missed"]
    first = registry.bind("app", "v1", now=NOW + DAY)
    first = refresh(
        registry,
        first,
        [dict(ONCE, late="1d"), dict(ONCE, id="b", late="1d")],
        NOW + DAY,
    )
    assert registry.admit(first, "a", NOW, now=NOW + DAY) is None
    assert registry.admit(first, "b", NOW, now=NOW + DAY) is None
    assert registry.snapshot("app").history == empty.history
    other = refresh(
        registry,
        registry.bind("other", "v1", now=NOW + DAY),
        [dict(ONCE, late="1d")],
        NOW + DAY,
    )
    assert registry.admit(other, "a", NOW, now=NOW + DAY).fire != run.fire


def test_running_survives_claim_retention_and_unpublish(registry):
    view = refresh(registry, registry.bind("app", "v1", now=NOW), [REPEAT])
    run = registry.admit(view, "a", NOW + 60, now=NOW + 60)
    later = NOW + 2 * DAY
    view = refresh(registry, view, [REPEAT], later)
    assert registry.admit(view, "a", later, now=later) is None
    disabled = registry.bind("app", "v1", enabled=False, now=later)
    assert disabled.running == {"a": run}
    assert disabled.history[0].state == "overlap"
    assert registry.finish(run, "unknown", now=later)
    assert registry.snapshot("app").history[0].state == "unknown"


def test_validation_failure_closes_admission_and_retains_previous_view(registry):
    def unavailable(route):
        raise RuntimeError("mount unavailable")

    view = refresh(registry, registry.bind("app", "v1", now=NOW), [ONCE])
    failed = registry.reconcile(view, [ONCE], now=NOW, validate_route=unavailable)
    assert "mount unavailable" in failed.discovery_error
    assert failed.schedules == view.schedules
    assert registry.admit(failed, "a", NOW, now=NOW) is None


def test_pruning_never_reopens_a_window_for_a_slow_clock(registry):
    view = refresh(registry, registry.bind("app", "v1", now=NOW), [ONCE])
    run = registry.admit(view, "a", NOW, now=NOW)
    registry.finish(run, "ok", now=NOW)
    view = refresh(registry, view, [], NOW + DAY + 1)
    assert not registry._doc("app").state()["claims"]
    view = refresh(registry, view, [ONCE], NOW)
    assert registry.admit(view, "a", NOW, now=NOW) is None


def test_hold_landing_between_read_and_claim_prevents_admission(registry, monkeypatch):
    view = refresh(registry, registry.bind("app", "v1", now=NOW), [ONCE])
    kv = registry.store.repo.store
    cas = kv.cas_many

    def hold_first(*args):
        monkeypatch.setattr(kv, "cas_many", cas)
        registry.set_hold("app", "a", "review")
        return cas(*args)

    monkeypatch.setattr(kv, "cas_many", hold_first)
    assert registry.admit(view, "a", NOW, now=NOW) is None
    assert not registry.snapshot("app").running


def test_bad_json_values_do_not_hide_duplicates_or_suspend_valid_peers(registry):
    view = registry.bind("app", "v1", now=NOW)
    rows = [
        ONCE,
        dict(ONCE, body=float("nan")),
        dict(ONCE, id="b", body={"nested": float("inf")}),
        dict(ONCE, id="c", body="\ud800"),
        dict(ONCE, id="d", body={"message": "九時です"}),
    ]
    view = refresh(registry, view, rows)
    assert view.errors.keys() == {"a", "b", "c"}
    assert "[0, 1]" in view.errors["a"]
    assert registry.admit(view, "d", NOW, now=NOW).body == rows[-1]["body"]


@pytest.mark.parametrize(
    ("name", "reason"), [("", "held"), (None, "held"), ("a", ""), ("a", False)]
)
def test_bad_holds_cannot_release_existing_holds(registry, name, reason):
    registry.bind("app", "v1", now=NOW)
    registry.set_hold("app", "a", "review")
    with pytest.raises(ValueError):
        registry.set_hold("app", name, reason)
    assert registry.snapshot("app").holds == {"a": "review"}


def test_deployments_of_one_version_have_independent_holds_claims_and_runs(registry):
    first, second = [
        refresh(registry, registry.bind(name, "v1", now=NOW), [ONCE])
        for name in ("reports", "reports/east")
    ]
    registry.set_hold(first.deployment, "a", "review")
    assert registry.admit(first, "a", NOW, now=NOW) is None
    east = registry.admit(second, "a", NOW, now=NOW)
    assert registry.finish(east, "ok", now=NOW)
    registry.set_hold(first.deployment, "a", None)
    local = registry.admit(first, "a", NOW, now=NOW)
    assert local.fire != east.fire
    assert registry.snapshot(first.deployment).history == ()
    assert registry.snapshot(second.deployment).running == {}
    assert registry.admit(second, "a", NOW, now=NOW) is None


def test_interval_anchor_and_normalization(registry):
    start = NOW + 0.125
    row = dict(id="a", route="_post", every="7m")
    view = refresh(registry, registry.bind("app", "v1", now=NOW), [row], start)
    spec = view.schedules["a"]
    assert spec.previous_at(start + 419.99) is None
    assert spec.next_after(start - 1) == start + 420
    assert spec.previous_at(start + 420) == start + 420
    assert spec.next_after(start + 420) == start + 840
    view = refresh(registry, view, [dict(row, every="420s", body={"x": 1})], start + 30)
    assert view.schedules["a"].cutoff == start
    view = refresh(registry, view, [dict(row, every="1h30m")], start + 45)
    assert view.schedules["a"].next_after(start) == start + 45 + 5400


@pytest.mark.parametrize(
    "bad",
    [
        dict(every="10s"),
        dict(every="0s"),
        dict(every=5),
        dict(every="1.5m"),
        dict(every="7m", tz="UTC"),
        dict(every="1m", cron="@daily"),
        dict(every="1m", at=ONCE["at"]),
        dict(cron="@every 5m"),
    ],
)
def test_interval_validation_is_per_job(registry, bad):
    row = dict(id="bad", route="_post", **bad)
    view = refresh(registry, registry.bind("app", "v1", now=NOW), [row, REPEAT])
    assert view.errors.keys() == {"bad"} and view.schedules.keys() == {"a"}


def test_fast_intervals_require_host_opt_in(registry):
    fast = AppScheduleRegistry(registry.store, min_interval=10)
    view = refresh(
        fast,
        fast.bind("app", "v1", now=NOW),
        [dict(id="a", route="_post", every="10s")],
    )
    assert view.candidates(NOW + 45) == {"a": NOW + 40}
    assert registry.admit(view, "a", NOW + 40, now=NOW + 45) is None
    assert fast.admit(view, "a", NOW + 40, now=NOW + 45)


def test_interval_recovery_rollout_and_clock_reversal(tmp_path):
    row = dict(id="a", route="_post", every="10s")
    with Store(tmp_path) as store:
        reg = AppScheduleRegistry(store, min_interval=10)
        view = refresh(reg, reg.bind("app", "v1", now=NOW), [row])
        run = reg.admit(view, "a", NOW + 10, now=NOW + 10)
        assert run.coalesced == 0
        assert reg.finish(run, "ok", now=NOW + 11)
    with Store(tmp_path) as store:
        reg = AppScheduleRegistry(store, min_interval=10)
        view = reg.bind("app", "v2", now=NOW + 45)
        view = refresh(reg, view, [dict(row, route="refresh")], NOW + 45)
        assert view.candidates(NOW + 45) == {"a": NOW + 40}
        assert reg.admit(view, "a", NOW + 40, now=NOW + 45, allow_start=False) is None
        assert reg.snapshot("app").through == {"a": NOW + 10}
        run = reg.admit(view, "a", NOW + 40, now=NOW + 45)
        assert run.route == "refresh" and run.coalesced == 2
        assert reg.finish(run, "ok", now=NOW + 46)
        assert reg.snapshot("app").history[0].coalesced == 2
        rolled = refresh(reg, reg.bind("app", "v1", now=NOW + 47), [row], NOW + 47)
        assert not rolled.candidates(NOW + 35)
        assert reg.admit(rolled, "a", NOW + 30, now=NOW + 35) is None
        assert rolled.schedules["a"].next_after(NOW + 47) == NOW + 50
        empty = refresh(reg, rolled, [], NOW + 48)
        assert empty.through == {}
        recreated = refresh(reg, empty, [row], NOW + 49)
        assert recreated.schedules["a"].next_after(NOW + 49) == NOW + 59


def test_concurrent_interval_admission_and_overlap(registry):
    reg = AppScheduleRegistry(registry.store, min_interval=10)
    row = dict(id="a", route="_post", every="10s")
    view = refresh(reg, reg.bind("app", "v1", now=NOW), [row])
    barrier = Barrier(2)

    def attempt():
        barrier.wait(timeout=5)
        return reg.admit(view, "a", NOW + 10, now=NOW + 10)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt) for _ in range(2)]
        (winner,) = [f.result() for f in futures if f.result() is not None]
    assert reg.admit(view, "a", NOW + 30, now=NOW + 35, allow_start=False) is None
    overlap = reg.snapshot("app").history[0]
    assert overlap.state == "overlap" and overlap.coalesced == 1
    assert reg.finish(winner, "unknown", now=NOW + 36)
    assert not reg.snapshot("app").candidates(NOW + 35)
    assert reg.admit(view, "a", NOW + 40, now=NOW + 40).coalesced == 0


@pytest.mark.parametrize("running", [False, True])
def test_restore_interval_progress_from_decisions_without_marker(registry, running):
    reg = AppScheduleRegistry(registry.store, min_interval=10, history=1)
    start = NOW + 0.125
    row = dict(id="a", route="_post", every="10s")
    view = refresh(reg, reg.bind("app", "v1", now=start), [row], start)
    for step in (10, 20, 30):
        run = reg.admit(view, "a", start + step, now=start + step)
        if step != 30 or not running:
            assert reg.finish(run, "ok", now=start + step + 1)

    def omit_progress(state, read):
        del state["through"]
        # Claims retained across schedule edits need not belong to this grid.
        state["claims"]["a"].append(start + 35)
        return None, {}, set()

    reg._doc("app").change(omit_progress)
    restored = reg.snapshot("app")
    assert restored.through == {"a": start + 30}
    if not running:
        restored = refresh(reg, restored, [row], start + 40)
    tick = reg.admit(restored, "a", start + 40, now=start + 40)
    if running:
        assert tick is None
        overlap = reg.snapshot("app").history[0]
        assert overlap.state == "overlap" and overlap.coalesced == 0
    else:
        assert tick.coalesced == 0

    changed = refresh(reg, restored, [dict(row, every="20s")], start + 41)
    assert changed.through == {}
