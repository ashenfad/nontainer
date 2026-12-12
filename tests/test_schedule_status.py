"""The host's batched view and the fire times it can display."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime
from threading import Event

from nontainer import Store
from nontainer.schedule_fires import fire_id, recover_fires, run_fire
from nontainer.schedule_registry import ScheduleRegistry

_NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC).timestamp()
_HEADER = "# home=jobs since=2020-01-01T00:00:00Z"


def _write(ws, name, when="@hourly", options=""):
    return ws.files.write(f"cron/{name}.cron", f"{_HEADER} {options}\n{when} echo hi\n")


def test_statuses_batches_controls_history_and_one_shot_claims(tmp_path, monkeypatch):
    with Store(tmp_path) as store, store.open("jobs", root="/tools") as ws:
        registry = ScheduleRegistry(store, require_approval=True)
        _write(ws, "active")
        _write(ws, "unapproved")
        _write(ws, "paused", options="paused=true")
        _write(ws, "once", "@at 2026-12-10T12:00:00Z")
        ws.files.write("cron/inherited.cron", "@daily echo hi\n")
        ws.files.write("cron/broken.cron", "@bogus echo hi\n")
        head, specs, _ = store.schedules("jobs", root="/tools")
        for name in ("active", "paused", "once"):
            registry.approve("jobs", name, specs[name].revision)
        result = run_fire(
            store,
            "jobs",
            "once",
            registry=registry,
            open=lambda *_: nullcontext(ws),
            due=_NOW,
            now=_NOW,
            root="/tools",
        )
        assert result.state == "ok"
        recover_fires(store, "jobs", registry=registry, root="/tools", now=_NOW + 3601)
        # The nominal occurrence has only its compact claim now.
        rows = store.calls("jobs").records.rows()
        assert fire_id("once", _NOW) in rows.fire_claims

        kv = store.repo.store
        get_many = kv.get_many
        batches = []

        def traced(keys):
            if any(key.startswith("@nontainer/schedules/") for key in keys):
                batches.append(keys)
            return get_many(keys)

        monkeypatch.setattr(kv, "get_many", traced)
        snapshot = registry.statuses("jobs", root="/tools", now=_NOW)
        assert len(batches) == 1
        assert len(batches[0]) == len(specs) + 2  # controls, history, call claims
        assert snapshot.commit == head
        assert snapshot.errors["broken"].path == "cron/broken.cron"
        assert {name: row.state for name, row in snapshot.schedules.items()} == {
            "active": "active",
            "inherited": "not enabled here",
            "once": "done",
            "paused": "paused",
            "unapproved": "held",
        }
        assert snapshot.schedules["active"].next_due == _NOW + 3600
        assert snapshot.schedules["unapproved"].hold.reason == "awaiting approval"
        assert snapshot.schedules["once"].next_due is None
        assert snapshot.schedules["once"].last.state == "ok"
        assert snapshot.schedules["once"].counts == {"ok": 1}
        registry.pause_session("jobs")
        assert registry.statuses("jobs", root="/tools", now=_NOW).paused


def test_statuses_retries_if_definitions_move_during_batch(tmp_path, monkeypatch):
    with Store(tmp_path) as store, store.open("jobs") as ws:
        old = _write(ws, "check").commit
        registry = ScheduleRegistry(store)
        kv = store.repo.store
        get_many = kv.get_many
        changed = False

        def move_head(keys):
            nonlocal changed
            if not changed and any(
                key.startswith("@nontainer/schedules/") for key in keys
            ):
                changed = True
                _write(ws, "check", "@daily")
            return get_many(keys)

        monkeypatch.setattr(kv, "get_many", move_head)
        snapshot = registry.statuses("jobs", now=_NOW)
        assert snapshot.commit == ws.head != old
        assert snapshot.schedules["check"].spec.when == "@daily"
        assert snapshot.schedules["check"].next_due == _NOW + 12 * 3600
        assert registry.statuses("missing", now=_NOW).commit is None
        assert not store.exists("missing")


def test_fire_history_distinguishes_wall_time_from_due_and_old_rows(tmp_path):
    with Store(tmp_path) as store, store.open("jobs") as ws:
        _write(ws, "check")
        registry = ScheduleRegistry(store)
        before = time.time()
        result = run_fire(
            store,
            "jobs",
            "check",
            registry=registry,
            open=lambda *_: nullcontext(ws),
            due=_NOW,
            now=_NOW + 5,
        )
        assert result.state == "ok"
        (record,) = registry.fires("jobs", "check")
        assert record.due == _NOW
        assert before <= record.started <= record.finished <= time.time()
        assert record.duration == record.finished - record.started
        assert registry.statuses("jobs", now=_NOW).schedules["check"].last == record

        kv = store.repo.store
        key = "@nontainer/schedules/jobs/jobs/check"
        job = json.loads(kv.get(key))
        assert "started" not in job["records"][0]
        assert "finished" not in job["records"][0]
        del job["times"]  # History written before the timestamp fields.
        kv.set(key, json.dumps(job).encode())
        (legacy,) = registry.fires("jobs", "check")
        assert legacy.due == _NOW and legacy.started is None and legacy.finished is None

        next_due = _NOW + 3600
        run_fire(
            store,
            "jobs",
            "check",
            registry=registry,
            open=lambda *_: nullcontext(ws),
            due=next_due,
            now=next_due,
            skip="queue full",
        )
        skipped, legacy = registry.fires("jobs", "check")
        assert skipped.state == "skipped" and skipped.started is None
        assert before <= skipped.finished <= time.time()
        assert legacy.started is None and legacy.finished is None


def test_statuses_reports_running_recurring_fire_without_one_shots(tmp_path):
    entered, release = Event(), Event()

    def open_fire(*_):
        entered.set()
        assert release.wait(10)
        return nullcontext(ws)

    with (
        Store(tmp_path) as store,
        store.open("jobs") as ws,
        ThreadPoolExecutor() as pool,
    ):
        registry = ScheduleRegistry(store)
        _write(ws, "check")
        _write(ws, "idle")
        fire = pool.submit(
            run_fire,
            store,
            "jobs",
            "check",
            registry=registry,
            open=open_fire,
            due=_NOW,
            now=_NOW,
        )
        try:
            assert entered.wait(10)
            snapshot = registry.statuses("jobs", now=_NOW)
            assert snapshot.schedules["check"].state == "running"
            assert snapshot.schedules["check"].next_due == _NOW + 3600
            assert snapshot.schedules["idle"].state == "active"
        finally:
            release.set()
        assert fire.result(timeout=10).state == "ok"
        assert registry.statuses("jobs", now=_NOW).schedules["check"].state == "active"


def test_one_shot_due_now_claimed_and_late_in_cli_and_host(tmp_path, monkeypatch):
    from nontainer.wscron import register_wscron

    with Store(tmp_path) as store, store.open("jobs") as ws:
        register_wscron(ws)
        registry = ScheduleRegistry(store)
        _write(ws, "once", "@at 2026-12-10T12:00:00Z")
        registry.mark_reconciled("jobs", ws.head)

        def check(now, state, due):
            monkeypatch.setattr("nontainer.wscron.time", lambda: now)
            row = registry.statuses("jobs", now=now).schedules["once"]
            assert (row.state, row.next_due) == (state, due)
            timestamp = (
                "2026-12-10T12:00:00Z" if due is not None and due >= now else "-"
            )
            assert f"  {state}  {timestamp}  " in ws.terminal("ws-at -l").stdout
            assert ws.terminal("ws-cron next once").stdout.splitlines() == [
                f"once  UTC  {state}",
                timestamp if now < _NOW else "-",
            ]

        check(_NOW - 1, "active", _NOW)
        check(_NOW, "active", _NOW)
        check(_NOW + 1, "active", _NOW)

        def open_fire(*_):
            check(_NOW, "running", None)
            check(_NOW - 1, "running", None)
            return nullcontext(ws)

        result = run_fire(
            store, "jobs", "once", registry=registry, open=open_fire, due=_NOW, now=_NOW
        )
        assert result.state == "ok"
        # A clock adjustment must not expose the claimed time again.
        check(_NOW - 1, "done", None)
