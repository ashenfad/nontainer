"""App clock contracts for embedders with host-owned dispatch or discovery."""

import json
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
from threading import Event

import pytest

from nontainer import Store
from nontainer.apps import (
    AppScheduleClock,
    AppScheduleRegistry,
    AppScheduleRejected,
    AppScheduleResult,
    AppScheduleRun,
)

NOW = 1_735_689_600
ROW = dict(id="poll", every="1m", route="_poll", body={"ids": [1, 2]})


def validate(route):
    if route != "_poll":
        raise ValueError("unknown route")


@pytest.fixture
def registry():
    with Store(memory=True) as store:
        reg = AppScheduleRegistry(store)
        reg.bind("app", "v1", now=NOW)
        yield reg


def watch(clock, rows, version="v1"):
    clock.watch("app", version, discovery=lambda: rows, validate_route=validate)


def completed(result):
    future = Future()
    future.set_result(result)
    return future


def test_external_worker_and_independent_clock_share_admission(registry, monkeypatch):
    def no_pool(*a, **kw):
        pytest.fail("external submission must not create a pool")

    monkeypatch.setattr("nontainer.apps.clock.ThreadPoolExecutor", no_pool)
    sent = []

    def submit(run):
        # A queue boundary carries data only.
        sent.append(AppScheduleRun(**json.loads(json.dumps(asdict(run)))))
        return completed(AppScheduleResult("ok"))

    with closing(AppScheduleClock(registry, submit=submit)) as clock:
        watch(clock, [ROW])
        assert not clock.tick(NOW)
        # A host-owned clock only needs the registry. Claim the first
        # slot before the built-in clock sees it.
        view = registry.reconcile(
            registry.snapshot("app"), [ROW], validate_route=validate, now=NOW + 60
        )
        run = registry.admit(view, "poll", NOW + 60, now=NOW + 60)
        assert registry.finish(run, "ok", now=NOW + 61)
        assert not clock.tick(NOW + 62)
        (second,) = clock.tick(NOW + 181)
        assert sent == [second]
        assert (second.version, second.route, second.body, second.coalesced) == (
            "v1",
            "_poll",
            ROW["body"],
            1,
        )
        assert registry.snapshot("app").history[0].finished == NOW + 181
    snapshot = registry.snapshot("app")
    assert registry.admit(snapshot, "poll", NOW + 180, now=NOW + 181) is None
    # Closing the built-in clock leaves the custom clock usable.
    third = registry.admit(snapshot, "poll", NOW + 240, now=NOW + 240)
    assert registry.finish(third, "ok", now=NOW + 241)


def test_discovery_validation_hints_and_moved_slots(registry):
    rows = [ROW, dict(ROW, id="bad", route="missing")]
    reads = []

    def discover():
        reads.append(1)
        if len(reads) == 2:
            raise OSError("offline")
        return rows

    with closing(
        AppScheduleClock(
            registry, submit=lambda run: completed(AppScheduleResult("ok"))
        )
    ) as clock:
        clock.watch("app", "v1", discovery=discover, validate_route=validate)
        assert not clock.tick(NOW)
        assert registry.snapshot("app").errors == {"bad": "unknown route"}
        assert not clock.tick(NOW + 1) and len(reads) == 1
        clock.hint("app").changed()
        assert not clock.tick(NOW + 2)
        assert registry.snapshot("app").discovery_error == "offline"
        rows[:] = [dict(ROW, every="2m")]
        assert not clock.tick(NOW + 60)
        assert not registry.snapshot("app").discovery_error
        assert clock.tick(NOW + 180)[0].due == NOW + 180


def test_external_capacity_and_old_version_completion(registry):
    pending = Future()
    calls = []

    def submit(run):
        calls.append(run)
        return (
            pending
            if len(calls) == 1
            else completed(AppScheduleResult("failed", "HTTP 409"))
        )

    with closing(AppScheduleClock(registry, submit=submit, max_workers=1)) as clock:
        rows = [ROW, dict(ROW, id="second")]
        watch(clock, rows)
        clock.tick(NOW)
        try:
            (first,) = clock.tick(NOW + 60)
            assert not clock.tick(NOW + 61)
            with pytest.raises(RuntimeError, match="drain"):
                clock.unwatch("app")
            registry.bind("app", "v2", now=NOW + 62)
            watch(clock, rows, "v2")
            assert not clock.tick(NOW + 62)
            assert not pending.cancelled()
            assert registry.snapshot("app").candidates(NOW + 62) == {"second": NOW + 60}
        finally:
            if not pending.done():
                pending.set_result(AppScheduleResult("ok"))
        (second,) = clock.tick(NOW + 63)
        assert calls == [first, second]
        assert first.version == "v1" and second.version == "v2"
        clock.drain()
        latest, older = registry.snapshot("app").history
        assert (older.version, older.state) == ("v1", "ok")
        assert (latest.version, latest.state, latest.error) == (
            "v2",
            "failed",
            "HTTP 409",
        )
        clock.unwatch("app")


@pytest.mark.parametrize("outcome", ["ok", "cancelled", "unknown"])
def test_remote_cancel_is_a_request_not_a_result(registry, outcome):
    pending = Future()
    pending.set_running_or_notify_cancel()
    requests = []
    with closing(
        AppScheduleClock(registry, submit=lambda run: pending, cancel=requests.append)
    ) as clock:
        watch(clock, [ROW])
        clock.tick(NOW)
        try:
            (run,) = clock.tick(NOW + 60)
            registry.bind("app", "v1", now=NOW + 61, enabled=False)
            registry.bind("app", "v1", now=NOW + 62)
            assert not clock.tick(NOW + 63)
            assert not clock.tick(NOW + 64)
            assert requests == [run]
            assert registry.snapshot("app").running == {"poll": run}
        finally:
            pending.set_result(AppScheduleResult(outcome))
        assert registry.snapshot("app").history[0].state == outcome


def test_pending_future_cancelled_on_disable(registry):
    pending = Future()
    with closing(AppScheduleClock(registry, submit=lambda run: pending)) as clock:
        watch(clock, [ROW])
        clock.tick(NOW)
        try:
            assert clock.tick(NOW + 60)
            registry.bind("app", "v1", now=NOW + 61, enabled=False)
            assert not clock.tick(NOW + 61)
            assert pending.cancelled()
            assert registry.snapshot("app").history[0].state == "cancelled"
        finally:
            pending.cancel()


@pytest.mark.parametrize(
    "mode", ["raise", "future", "invalid", "malformed", "rejected", "refused"]
)
def test_submission_failure_does_not_replay_or_block_peers(registry, mode, caplog):
    calls = []

    def submit(run):
        calls.append(run.id)
        if run.id == "other":
            return completed(AppScheduleResult("ok"))
        if mode == "invalid":
            return None
        if mode == "malformed":
            return completed("ok")
        exc = (
            AppScheduleRejected("full")
            if mode in ("rejected", "refused")
            else TimeoutError("uncertain")
        )
        if mode in ("raise", "rejected"):
            raise exc
        failure = Future()
        failure.set_exception(exc)
        return failure

    with closing(AppScheduleClock(registry, submit=submit)) as clock:
        watch(clock, [ROW, dict(ROW, id="other")])
        clock.tick(NOW)
        first, other = clock.tick(NOW + 60)
        clock.drain()
        assert not clock.tick(NOW + 61)
        assert calls == ["poll", "other"]
        view = registry.snapshot("app")
        assert view.history[0].id == other.id
        if mode in ("rejected", "refused"):
            assert not view.running
            assert view.history[1].state == "failed"
            assert "rejected" in view.history[1].error
        else:
            assert view.running == {"poll": first}
            assert first.fire in caplog.text
            # Only the host can fence a worker after losing a reply.
            assert registry.finish(first, "unknown", now=NOW + 62)
        assert not clock.tick(NOW + 63)


def test_disable_between_admission_and_submit(registry, monkeypatch):
    admit = registry.admit

    def disable(*a, **kw):
        run = admit(*a, **kw)
        registry.bind("app", "v1", now=NOW + 60, enabled=False)
        return run

    monkeypatch.setattr(registry, "admit", disable)
    with closing(
        AppScheduleClock(registry, submit=lambda run: pytest.fail("disabled"))
    ) as clock:
        watch(clock, [ROW])
        clock.tick(NOW)
        assert clock.tick(NOW + 60)
        assert registry.snapshot("app").history[0].state == "cancelled"


def test_close_waits_for_callback_and_keeps_host_pool_alive(registry, monkeypatch):
    entered, release, closed = Event(), Event(), Event()
    finish = registry.finish

    def slow_finish(*a, **kw):
        entered.set()
        assert release.wait(5)
        return finish(*a, **kw)

    monkeypatch.setattr(registry, "finish", slow_finish)
    pending = Future()
    with ThreadPoolExecutor(2) as pool:
        clock = AppScheduleClock(registry, submit=lambda run: pending)
        watch(clock, [ROW])
        clock.tick(NOW)
        clock.tick(NOW + 60)
        completing = pool.submit(pending.set_result, AppScheduleResult("ok"))
        assert entered.wait(5)

        def close():
            clock.close()
            closed.set()

        closing_clock = pool.submit(close)
        assert not closed.wait(0.05)
        release.set()
        completing.result(timeout=5)
        closing_clock.result(timeout=5)
        assert registry.snapshot("app").history[0].state == "ok"
        assert pool.submit(int, "5").result() == 5


def test_hook_configuration_errors(registry):
    with pytest.raises(TypeError, match="cancel"):
        AppScheduleClock(registry, cancel=lambda run: None)
    with closing(AppScheduleClock(registry, submit=lambda run: None)) as clock:
        with pytest.raises(TypeError, match="discovery"):
            clock.watch("app", "v1", discovery=None)
        with pytest.raises(TypeError, match="validate_route"):
            clock.watch("app", "v1", discovery=lambda: [])
        with pytest.raises(ValueError, match="either"):
            clock.watch("app", "v1", discovery=lambda: [], jobs=object())
    with closing(AppScheduleClock(registry)) as clock:
        with pytest.raises(ValueError, match="either"):
            clock.watch("app", "v1", discovery=lambda: [], validate_route=validate)
    with pytest.raises(ValueError, match="state"):
        AppScheduleResult("typo")


def test_failed_settlement_surfaces_after_all_workers_drain(registry, monkeypatch):
    finish = registry.finish

    def fail_first(run, *args, **kwargs):
        if run.id == "poll":
            raise OSError("store offline")
        return finish(run, *args, **kwargs)

    monkeypatch.setattr(registry, "finish", fail_first)
    with closing(
        AppScheduleClock(
            registry, submit=lambda run: completed(AppScheduleResult("ok"))
        )
    ) as clock:
        watch(clock, [ROW, dict(ROW, id="second")])
        assert not clock.tick(NOW)
        assert len(clock.tick(NOW + 60)) == 2
        with pytest.raises(OSError, match="store offline"):
            clock.drain()
        view = registry.snapshot("app")
        assert set(view.running) == {"poll"}
        assert view.history[0].id == "second"
