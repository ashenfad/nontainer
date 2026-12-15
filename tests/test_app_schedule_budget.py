"""Exercise optional clock-local budgets without a runtime or sleeps."""

from concurrent.futures import Future
from contextlib import closing
from datetime import UTC, datetime

import pytest

from nontainer import Store
from nontainer.apps import (
    AppScheduleBudget,
    AppScheduleClock,
    AppScheduleRegistry,
    AppScheduleResult,
)

START = 1_800_000_000.125


def once(name, due=START):
    return dict(id=name, at=datetime.fromtimestamp(due, UTC).isoformat(), route="_work")


def interval(name, every="10s"):
    return dict(id=name, every=every, route="_work")


@pytest.fixture
def registry():
    with Store(memory=True) as store:
        yield AppScheduleRegistry(store, min_interval=10)


def watch(clock, deployment, rows):
    clock.registry.bind(deployment, "v1", now=START)
    clock.watch(deployment, "v1", discovery=lambda: rows, validate_route=lambda _: None)


def complete(run):
    future = Future()
    future.set_result(AppScheduleResult("ok"))
    return future


@pytest.mark.parametrize("rate", [True, 0, -1, float("nan"), float("inf")])
def test_rate_must_be_positive_and_finite(rate):
    with pytest.raises(ValueError):
        AppScheduleBudget(starts_per_second=rate)


@pytest.mark.parametrize("burst", [False, 0, 0.5])
def test_positive_integer_burst(burst):
    with pytest.raises(ValueError):
        AppScheduleBudget(burst=burst)


def test_registry_caps_only_valid_fast_intervals_even_on_existing_binding(registry):
    view = registry.bind("app", "v1", now=START)
    rows = [
        interval("dup"),
        interval("dup"),
        interval("bad", "1s"),
        interval("first"),
        interval("minute", "1m"),
        interval("later"),
        once("reminder"),
    ]

    def refresh(reg, view):
        return reg.reconcile(view, rows, validate_route=lambda _: None, now=START)

    view = refresh(registry, view)
    with pytest.raises(ValueError):
        AppScheduleRegistry(registry.store, max_fast_intervals=-1)
    strict = AppScheduleRegistry(registry.store, min_interval=10, max_fast_intervals=1)
    assert strict.admit(view, "later", START + 10, now=START + 10) is None
    view = refresh(strict, view)
    assert set(view.schedules) == {"first", "minute", "reminder"}
    assert set(view.errors) == {"bad", "dup", "later"}
    assert "limit" in view.errors["later"]
    rows.remove(interval("first"))
    assert "later" in refresh(strict, view).schedules


def test_one_shot_fanout_cannot_bypass_budget_or_create_catchup_burst(registry):
    with closing(
        AppScheduleClock(
            registry, submit=complete, max_workers=8, budget=AppScheduleBudget()
        )
    ) as clock:
        watch(clock, "app", [once(str(i)) for i in range(8)])
        assert [r.id for r in clock.tick(START)] == ["0", "1"]
        view = registry.snapshot("app")
        assert not view.running and set(view.claims) == {"0", "1"}
        assert {w.reason for w in clock.deferred(view).values()} == {"rate_limit"}
        assert not clock.tick(START + 0.75)
        assert not clock.tick(START - 10)
        assert not clock.tick(START + 0.875)
        assert [r.id for r in clock.tick(START + 1)] == ["2"]
        # A long pause only restores the burst, even with idle workers.
        assert [r.id for r in clock.tick(START + 120)] == ["3", "4"]
        assert clock.deferred(view) == {}
        current = registry.snapshot("app")
        assert set(clock.deferred(current)) == {"5", "6", "7"}
        registry.set_hold("app", "5", "paused")
        assert set(clock.deferred(registry.snapshot("app"))) == {"6", "7"}
        assert not clock.deferred(registry.bind("app", "v2", now=START + 121))


@pytest.mark.parametrize("workers", [1, 2])
def test_shared_refill_rotates_between_contending_deployments(registry, workers):
    with closing(
        AppScheduleClock(
            registry,
            submit=complete,
            discovery_workers=workers,
            budget=AppScheduleBudget(burst=1),
        )
    ) as clock:
        for name in "ab":
            watch(clock, name, [once(str(i)) for i in range(6)])
        assert [clock.tick(START + i)[0].deployment for i in range(12)] == list(
            "ab" * 6
        )


def test_one_shots_and_fast_intervals_share_tokens_but_regular_jobs_do_not(registry):
    with closing(
        AppScheduleClock(
            registry, submit=complete, max_workers=4, budget=AppScheduleBudget(burst=1)
        )
    ) as clock:
        watch(clock, "a", [once("send", START + 60)])
        watch(
            clock,
            "b",
            [
                interval("fast"),
                interval("minute", "1m"),
                dict(id="cron", cron="* * * * *", route="_work"),
            ],
        )
        assert not clock.tick(START)
        runs = clock.tick(START + 60)
        assert {r.id for r in runs} == {"send", "minute", "cron"}
        view = registry.snapshot("b")
        assert "fast" not in view.through
        assert clock.deferred(view)["fast"].reason == "rate_limit"
        (later,) = clock.tick(START + 81)
        assert (later.id, later.due, later.coalesced) == ("fast", START + 80, 7)


def test_reservation_and_capacity_defer_without_claiming(registry):
    slow = Future()
    with closing(
        AppScheduleClock(
            registry,
            submit=lambda run: slow if run.id == "a" else complete(run),
            budget=AppScheduleBudget(),
        )
    ) as clock:
        watch(
            clock,
            "app",
            [once("a", START + 60), once("b", START + 60), interval("ordinary", "1m")],
        )
        clock.tick(START)
        try:
            assert [r.id for r in clock.tick(START + 60)] == ["a", "ordinary"]
            view = registry.snapshot("app")
            assert clock.deferred(view)["b"].reason == "reserved_worker"
            assert "b" not in view.claims
            # The ordinary slot is no longer waiting, so use the second worker.
            assert [r.id for r in clock.tick(START + 60)] == ["b"]
        finally:
            slow.cancel()


def test_only_successful_admission_spends_a_token(registry, monkeypatch):
    original = registry.admit

    def race(view, name, due, **kwargs):
        if name == "lost":
            registry.set_hold(view.deployment, name, "pause")
        return original(view, name, due, **kwargs)

    monkeypatch.setattr(registry, "admit", race)
    with closing(
        AppScheduleClock(registry, submit=complete, budget=AppScheduleBudget(burst=1))
    ) as clock:
        watch(
            clock,
            "app",
            [once("lost"), dict(once("miss", START - 10), late="1s"), once("winner")],
        )
        assert [r.id for r in clock.tick(START)] == ["winner"]
        assert [r.state for r in registry.snapshot("app").history] == ["ok", "missed"]


def test_default_clock_has_no_rate_limit(registry):
    with closing(AppScheduleClock(registry, submit=complete, max_workers=4)) as clock:
        watch(clock, "app", [once(str(i)) for i in range(4)])
        assert len(clock.tick(START)) == 4


def test_empty_polls_do_not_consume_next_refill_turn(registry):
    with closing(
        AppScheduleClock(
            registry,
            submit=complete,
            max_discoveries=1,
            budget=AppScheduleBudget(burst=1),
        )
    ) as clock:
        for name in "ab":
            watch(clock, name, [once(str(i)) for i in range(10)])
        starts = [r.deployment for i in range(16) for r in clock.tick(START + i / 2)]
        assert starts == list("ab" * 4)


def test_settlement_between_overlap_check_and_admission_cannot_bypass_budget(
    registry, monkeypatch
):
    pending = Future()
    with closing(
        AppScheduleClock(
            registry,
            submit=lambda run: pending if run.due == START + 10 else complete(run),
            budget=AppScheduleBudget(starts_per_second=0.01, burst=1),
        )
    ) as clock:
        watch(clock, "app", [interval("fast")])
        clock.tick(START)
        try:
            assert len(clock.tick(START + 10)) == 1
            original = registry.admit

            def settle(view, *args, **kw):
                assert "fast" in view.running
                pending.set_result(AppScheduleResult("ok"))
                return original(view, *args, **kw)

            monkeypatch.setattr(registry, "admit", settle)
            assert not clock.tick(START + 20)
            assert registry.snapshot("app").through == {"fast": START + 10}
        finally:
            pending.cancel()
