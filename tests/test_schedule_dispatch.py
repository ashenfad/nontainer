"""Host queues transport nominal occurrences, never workspace commands."""

import json
from concurrent.futures import Future
from contextlib import closing, nullcontext
from dataclasses import asdict
from datetime import UTC, datetime

import pytest

from nontainer import Store
from nontainer.schedule_fires import fire_id
from nontainer.schedule_registry import ScheduleRegistry
from nontainer.scheduler import ScheduleOccurrence, Scheduler

DUE = datetime(2026, 12, 10, 12, 1, tzinfo=UTC).timestamp()
AT = "@at 2026-12-10T12:01:00Z"
PATH = "cron/check.cron"


def definition(command="echo hello", when=AT, options=""):
    return f"# home=main since=2026-12-10T10:00:00Z {options}\n{when} {command}\n"


@pytest.fixture
def queued():
    with Store(memory=True) as store, store.open("main", root="/jobs") as ws:
        deliveries = []

        def submit(item):
            future = Future()
            deliveries.append((item, future))
            return future

        with closing(Scheduler(store, ["main"], root="/jobs/", submit=submit)) as clock:
            yield store, ws, clock, deliveries


def test_serialize_catchup_and_admit_at_delivery(queued):
    store, ws, clock, deliveries = queued
    ws.files.write(PATH, definition('echo "$CRON_MISSED"', "* * * * *"))
    spec = store.schedules("main", root="/jobs")[1]["check"]
    assert clock.tick(now=DUE - 180) == []
    current, old = clock.tick(now=DUE)
    assert old.result().state == "missed"
    ((item, future),) = deliveries
    assert current is future
    payload = json.loads(json.dumps(asdict(item)))
    assert payload == dict(
        session="main",
        root="/jobs",
        name="check",
        due=DUE,
        missed=1,
        revision=spec.revision,
    )
    assert clock.tick(now=DUE + 1) == []
    admitted = []

    def opened(session, fire):
        admitted.append((session, fire.started, fire.id))
        return nullcontext(ws)

    worker = ScheduleOccurrence(**payload)
    result = worker.run(store, registry=clock.registry, open=opened, now=DUE + 2)
    current.set_result(result)
    assert result.state == "ok" and result.output_tail == "1"
    assert (
        worker.run(store, registry=clock.registry, open=opened, now=DUE + 3).state
        == "duplicate"
    )
    assert admitted == [("main", DUE + 2, fire_id("check", DUE))]


@pytest.mark.parametrize("change", ["edit", "cancel", "pause", "during-open"])
def test_stale_delivery_cannot_consume_replacement_one_shot(queued, change):
    store, ws, clock, deliveries = queued
    ws.files.write(PATH, definition("echo bad > old"))
    clock.tick(now=DUE)
    ((item, future),) = deliveries

    def replace():
        ws.files.write(PATH, definition("echo replacement > new"))

    def opened(*_):
        assert change == "during-open"
        replace()
        return nullcontext(ws)

    if change == "edit":
        replace()
    elif change == "pause":
        ws.files.write(PATH, definition(options="paused=true"))
    elif change == "cancel":
        ws.files.remove(PATH)

    result = item.run(store, registry=clock.registry, open=opened, now=DUE + 1)
    future.set_result(result)
    assert result.state == "skipped" and "revision" in result.error
    assert not ws.files.exists("old") and not ws.files.exists("new")
    assert clock.registry.fires("main", "check") == []
    if change in {"cancel", "pause"}:
        replace()
    clock.tick(now=DUE + 2)
    fresh, future = deliveries[1]
    result = fresh.run(
        store, registry=clock.registry, open=lambda *_: nullcontext(ws), now=DUE + 3
    )
    future.set_result(result)
    assert result.state == "ok"
    assert ws.files.read("new") == b"replacement\n"
    assert clock.tick(now=DUE + 4) == []


@pytest.mark.parametrize("stop", ["pause", "hold", "approval", "late"])
def test_worker_checks_live_controls_and_late_window(queued, stop):
    store, ws, clock, deliveries = queued
    ws.files.write(PATH, definition(options="late=1m"))
    registry = ScheduleRegistry(store, require_approval=True)
    revision = store.schedules("main", root="/jobs")[1]["check"].revision
    registry.approve("main", "check", revision)
    clock.tick(now=DUE)
    ((item, future),) = deliveries
    if stop == "pause":
        registry.pause_session("main")
    elif stop == "hold":
        registry.set_hold("main", "check", "maintenance")
    elif stop == "approval":
        registry.approve("main", "check", "other")
    now = DUE + (61 if stop == "late" else 1)
    result = item.run(
        store, registry=registry, open=lambda *_: pytest.fail("opened"), now=now
    )
    future.set_result(result)
    if stop == "late":
        assert result.state == "missed" and "late window" in result.error
    else:
        assert result.state == "skipped"
        assert store.calls("main").get(fire_id("check", DUE)).state == "waiting"


def test_limits_and_held_one_shots_settle_without_host_submission(queued):
    store, ws, clock, deliveries = queued
    for name in ("a", "b", "c", "d"):
        ws.files.write(f"cron/{name}.cron", definition())
    clock.registry.set_hold("main", "a", "maintenance")
    active, second, overflow, held = clock.tick(now=DUE)
    assert [item.name for item, _ in deliveries] == ["b", "c"]
    assert overflow.result().error == "queue full"
    assert "maintenance" in held.result().error
    assert clock.tick(now=DUE + 2) == []
    active.cancel()
    second.cancel()


@pytest.mark.parametrize("failure", ["raise", "future", "cancel", "invalid"])
def test_submission_failures_retry_and_release_capacity(failure):
    with Store(memory=True) as store, store.open("main") as ws:
        ws.files.write(PATH, definition(when="* * * * *"))
        attempts = []
        reported = []

        def submit(item):
            attempts.append(item)
            future = Future()
            if len(attempts) > 1:
                future.set_result(
                    item.run(
                        store,
                        registry=clock.registry,
                        open=lambda *_: nullcontext(ws),
                        now=DUE + 2,
                    )
                )
            elif failure == "raise":
                raise RuntimeError("queue closed")
            elif failure == "cancel":
                future.cancel()
            elif failure == "invalid":
                return None
            else:
                future.set_exception(TimeoutError())
            return future

        with closing(
            Scheduler(
                store,
                ["main"],
                submit=submit,
                max_workers=1,
                on_result=lambda _, r: reported.append(r),
            )
        ) as clock:
            assert clock.tick(now=DUE - 1) == []
            (failed,) = clock.tick(now=DUE)
            assert failed.cancelled() or failed.exception() is not None
            assert clock.registry.heartbeat("main") < DUE
            (success,) = clock.tick(now=DUE + 1)
            assert success.result().state == "ok"
            assert attempts[0] == attempts[1]
            assert reported == [success.result()]


def test_failed_ack_while_running_recovers_the_result_and_wake(queued):
    store, ws, clock, deliveries = queued
    ws.files.write(PATH, definition("ws-wake ready"))
    wakes = []
    reported = []
    clock.on_wake = wakes.append
    clock.on_result = lambda session, result: reported.append(result)
    clock.tick(now=DUE)
    ((item, future),) = deliveries

    def lost_ack(*_):
        future.set_exception(TimeoutError())
        assert clock.tick(now=DUE + 1) == []
        return nullcontext(ws)

    result = item.run(store, registry=clock.registry, open=lost_ack, now=DUE)
    assert result.state == "ok" and result.wake
    assert clock.tick(now=DUE + 2) == []
    assert clock.tick(now=DUE + 3) == []
    assert len(deliveries) == 1
    assert [r.state for r in reported] == ["ok"]
    assert wakes == ["main"]
    assert len(clock.registry.fires("main", "check")) == 1


def test_late_first_delivery_after_retry_keeps_its_wake(queued):
    store, ws, clock, deliveries = queued
    ws.files.write(PATH, definition("ws-wake ready"))
    wakes = []
    results = []
    clock.on_wake = wakes.append
    clock.on_result = lambda session, result: results.append(result)
    clock.tick(now=DUE)
    first, failed = deliveries[0]
    failed.set_exception(TimeoutError())
    clock.tick(now=DUE + 1)
    retry, future = deliveries[1]
    assert retry == first
    opened = lambda *_: nullcontext(ws)
    result = first.run(store, registry=clock.registry, open=opened, now=DUE + 2)
    duplicate = retry.run(store, registry=clock.registry, open=opened, now=DUE + 3)
    assert duplicate.state == "duplicate"
    future.set_result(duplicate)
    assert clock.tick(now=DUE + 4) == []
    assert wakes == ["main"]
    assert results == [result]


def test_retry_does_not_keep_sending_a_cancelled_schedule(queued):
    store, ws, clock, deliveries = queued
    ws.files.write(PATH, definition())
    (future,) = clock.tick(now=DUE)
    future.set_exception(TimeoutError())
    ws.files.remove(PATH)
    assert clock.tick(now=DUE + 1) == []
    assert len(deliveries) == 1
    assert clock.registry.fires("main", "check") == []


def test_wrong_workspace_root_does_not_consume_a_claim(queued):
    store, ws, clock, deliveries = queued
    ws.files.write(PATH, definition("echo bad > old"))
    clock.tick(now=DUE)
    ((item, future),) = deliveries
    with store.open("main", root="/other") as other:
        other.files.write(PATH, definition("echo bad > old"))
        result = item.run(
            store, registry=clock.registry, open=lambda *_: nullcontext(other), now=DUE
        )
        future.set_result(result)
        assert result.state == "skipped" and "root" in result.error
        assert not other.files.exists("old")
    assert len(clock.tick(now=DUE + 2)) == 1


def test_host_floor_applies_to_clock_status_and_worker_admission():
    with Store(memory=True, schedule_min_interval=5) as store, store.open("main") as ws:
        ws.files.write(PATH, definition(when="@every 5s"))
        ws.files.write("cron/short.cron", definition(when="@every 4s"))
        with closing(
            Scheduler(store, ["main"], open=lambda *_: nullcontext(ws))
        ) as clock:
            assert not clock.tick(now=DUE - 1)
            status = clock.registry.statuses("main", now=DUE - 1)
            assert set(status.errors) == {"short"}
            assert status.schedules["check"].next_due == DUE
            (future,) = clock.tick(now=DUE)
            result = future.result(timeout=5)
            assert result.state == "ok" and result.output_tail == "hello"
            assert not clock.tick(now=DUE)
