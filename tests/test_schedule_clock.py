"""Clock reconciliation, catch-up bounds, and delivery callbacks."""

from datetime import UTC, datetime
from threading import Event

import pytest

from nontainer import Store
from nontainer.schedule_fires import FireResult, fire_id
from nontainer.schedule_registry import ScheduleRegistry
from nontainer.schedule_specs import parse_schedule
from nontainer.scheduler import Scheduler, _occurrences

_START = datetime(2026, 12, 10, 12, tzinfo=UTC).timestamp()
_DUE = _START + 60


def _definition(when="* * * * *", **options):
    options = {"home": "main", "since": "2026-12-10T12:00:00Z", **options}
    header = " ".join(f"{key}={value}" for key, value in options.items())
    return f"# {header}\n{when} echo hello\n"


def _do_not_open(*args):
    raise AssertionError("this occurrence should not open a workspace")


def test_catchup_dispatches_latest_and_bounds_historical_records():
    spec = parse_schedule("check", _definition(), "main")
    latest = _START + 86400 * 365
    occurrences = list(_occurrences(spec, _START, latest))
    assert occurrences[0] == (latest, 1, None)
    assert len(occurrences) == 51
    assert occurrences[1] == (latest - 120, 0, "missed")
    assert spec.since == _START
    assert list(_occurrences(spec, _START, _START)) == []


def test_failure_before_claim_retries_without_moving_heartbeat(monkeypatch):
    with Store(memory=True) as store, store.open("main") as ws:
        ws.files.write("cron/check.cron", _definition())
        tried = []

        def run(_store, session, name, *, due, **kwargs):
            tried.append(due)
            if len(tried) == 1:
                raise RuntimeError("call table unavailable")
            return FireResult("ok")

        monkeypatch.setattr("nontainer.scheduler.run_fire", run)
        clock = Scheduler(store, ["main"], open=_do_not_open, max_workers=1)
        try:
            assert clock.tick(now=_DUE - 2) == []
            (failed,) = clock.tick(now=_DUE)
            with pytest.raises(RuntimeError, match="call table unavailable"):
                failed.result(timeout=5)
            # Wait until the sole worker has run the failed future's callback.
            clock._pool.submit(lambda: None).result(timeout=5)
            assert clock.registry.heartbeat("main") < _DUE
            (retried,) = clock.tick(now=_DUE + 1)
            assert retried.result(timeout=5).state == "ok"
            assert tried == [_DUE, _DUE]
        finally:
            clock.close()


def test_paused_jobs_do_not_take_slots_and_queue_skips_notify(monkeypatch):
    with Store(memory=True) as store, store.open("main") as ws:
        ws.files.write("cron/a-paused.cron", _definition(paused="true"))
        ws.files.write("cron/b-held.cron", _definition())
        ws.files.write("cron/c-active.cron", _definition())
        ws.files.write("cron/d-overflow.cron", _definition())
        registry = ScheduleRegistry(store)
        registry.set_hold("main", "b-held", "paused by the person")
        release = Event()
        opened, reported, wake = [], [], []

        def run(_store, session, name, *, skip, **kwargs):
            if skip:
                assert name == "d-overflow" and skip == "queue full"
                return FireResult("skipped", wake=True, error=skip)
            opened.append(name)
            assert release.wait(5)
            return FireResult("ok")

        monkeypatch.setattr("nontainer.scheduler.run_fire", run)
        clock = Scheduler(
            store,
            ["main"],
            open=_do_not_open,
            registry=registry,
            max_workers=1,
            on_result=lambda session, result: reported.append((session, result.state)),
            on_wake=wake.append,
        )
        try:
            assert clock.tick(now=_DUE - 2) == []
            active, overflow = clock.tick(now=_DUE)
            assert overflow.result(timeout=5).state == "skipped"
            assert reported == [("main", "skipped")]
            assert wake == ["main"]
            release.set()
            assert active.result(timeout=5).state == "ok"
            assert opened == ["c-active"]
        finally:
            release.set()
            clock.close()


def test_unrelated_heads_keep_parsed_definitions(monkeypatch):
    with Store(memory=True) as store, store.open("main", root="/jobs") as ws:
        original = store.schedules
        parsed = []

        def traced(*args, **kwargs):
            parsed.append(kwargs.get("commit"))
            return original(*args, **kwargs)

        monkeypatch.setattr(store, "schedules", traced)
        ws.files.write("cron/check.cron", _definition("@daily"))
        clock = Scheduler(store, ["main"], open=_do_not_open, root="/jobs")
        try:
            assert clock.tick(now=_DUE - 2) == []
            assert parsed == [None]
            touched = ws.files.write("unrelated.txt", "already changed")
            assert clock.tick(now=_DUE) == []
            assert parsed == [None]
            assert clock.registry.reconciled("main") == touched.commit

            revised = ws.files.write("cron/check.cron", _definition("@hourly"))
            assert clock.tick(now=_DUE + 3) == []
            assert parsed == [None, None, touched.commit]
            assert clock.registry.reconciled("main") == revised.commit
        finally:
            clock.close()


def test_recovery_expires_waiting_one_shot_and_signals_note():
    with Store(memory=True) as store, store.open("main") as ws:
        ws.files.write(
            "cron/wait.cron", _definition("@at 2026-12-10T12:01:00Z", late="1m")
        )
        registry = ScheduleRegistry(store)
        registry.set_hold("main", "wait", "waiting for review")
        alerted = []
        clock = Scheduler(
            store,
            ["main"],
            open=_do_not_open,
            registry=registry,
            on_wake=alerted.append,
        )
        try:
            assert clock.tick(now=_DUE - 2) == []
            (waiting,) = clock.tick(now=_DUE)
            assert waiting.result(timeout=5).state == "skipped"
            row = store.calls("main").get(fire_id("wait", _DUE))
            assert row.state == "waiting"
            assert alerted == []
            assert clock.tick(now=_DUE + 61) == []
            assert alerted == ["main"]
            (note,) = store.inbox("main").pending()
            assert "expired while paused or held" in note.text
            assert clock.tick(now=_DUE + 62) == []
            assert alerted == ["main"]
        finally:
            clock.close()


def test_invalid_definition_signals_once_even_with_unrelated_commits():
    with Store(memory=True) as store, store.open("main") as ws:
        ws.files.write("cron/invalid.cron", "@reboot echo bad")
        alerted = []
        registry = ScheduleRegistry(store)
        registry.mark_reconciled("main", "0" * 40)
        clock = Scheduler(
            store,
            ["main"],
            open=_do_not_open,
            registry=registry,
            on_wake=alerted.append,
        )
        try:
            assert clock.tick(now=_DUE - 2) == []
            assert alerted == ["main"]
            (note,) = store.inbox("main").pending()
            assert "unknown cron macro" in note.text
            ws.files.write("unrelated.txt", "updated")
            assert clock.tick(now=_DUE) == []
            assert alerted == ["main"]
        finally:
            clock.close()


def test_delegate_with_matching_home_does_not_take_a_worker_slot(monkeypatch):
    class HostRegistry(ScheduleRegistry):
        def is_delegate(self, session):
            return False

    with Store(memory=True) as store, store.open("main") as ws:
        ws.files.write("cron/regular.cron", _definition())
        with ws.fork("child") as delegate:
            ScheduleRegistry(store).mark_delegate(delegate.session)
            delegate.files.write("cron/forged.cron", _definition(home=delegate.session))
            offered = []

            def run(_store, session, name, *, skip, **kwargs):
                offered.append((session, name, skip))
                return FireResult("ok")

            monkeypatch.setattr("nontainer.scheduler.run_fire", run)
            clock = Scheduler(
                store,
                ["child", "main"],
                open=_do_not_open,
                registry=HostRegistry(store),
                max_workers=1,
            )
            try:
                assert clock.tick(now=_DUE - 2) == []
                (ordinary,) = clock.tick(now=_DUE)
                assert ordinary.result(timeout=5).state == "ok"
                assert offered == [("main", "regular", None)]
                assert clock.registry.reconciled("child") is None
            finally:
                clock.close()


def test_idle_ticks_persist_at_most_one_heartbeat_per_minute(monkeypatch):
    with Store(memory=True) as store, store.open("main"):
        registry = ScheduleRegistry(store)
        beats = []
        beat = registry.beat

        def traced(session, cursor):
            beats.append(cursor)
            beat(session, cursor)

        monkeypatch.setattr(registry, "beat", traced)
        clock = Scheduler(store, ["main"], registry=registry, open=_do_not_open)
        try:
            for offset in range(0, 60, 3):
                assert clock.tick(now=_START + offset) == []
            assert beats == [_START]
            assert clock.tick(now=_START + 60) == []
            assert beats == [_START, _START + 60]
        finally:
            clock.close()


def test_held_one_shot_waits_without_redispatch_and_runs_after_release():
    from contextlib import nullcontext

    with Store(memory=True) as store, store.open("main") as ws:
        ws.files.write("cron/held.cron", _definition("@at 2026-12-10T12:01:00Z"))
        registry = ScheduleRegistry(store)
        registry.set_hold("main", "held", "waiting for review")
        clock = Scheduler(
            store, ["main"], registry=registry, open=lambda *_: nullcontext(ws)
        )
        try:
            (waiting,) = clock.tick(now=_DUE)
            assert waiting.result(timeout=5).state == "skipped"
            clock._pool.submit(lambda: None).result(timeout=5)
            for now in (_DUE + 3, _DUE + 6, _DUE + 9):
                assert clock.tick(now=now) == []
            registry.set_hold("main", "held", None)
            (woken,) = clock.tick(now=_DUE + 12)
            assert woken.result(timeout=5).state == "ok"
        finally:
            clock.close()
