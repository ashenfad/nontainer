"""Bounded checks stop at admission, independent of the run timeout."""

import time
from contextlib import nullcontext
from datetime import datetime
from types import SimpleNamespace

import pytest

from nontainer import Store
from nontainer.schedule_fires import run_fire
from nontainer.schedule_registry import ScheduleRegistry
from nontainer.schedule_specs import parse_schedule
from nontainer.scheduler import Scheduler
from nontainer.wscron import register_wscron

NOW = datetime.fromisoformat("2026-05-01T09:02:00Z").timestamp()
END = NOW + 7200
LAST = END - 300
PATH = "cron/watch.cron"
ADD = "ws-cron add --name watch --every 5m --writes --until +2h 'echo checked >> out'"


@pytest.fixture
def scheduled(monkeypatch):
    monkeypatch.setattr("nontainer.wscron.time", lambda: NOW)
    with Store(memory=True) as store, store.open("main") as ws:
        register_wscron(ws)
        yield ws, store, ScheduleRegistry(store)


def test_until_is_absolute_and_preserved_through_edits(scheduled, monkeypatch):
    ws, store, registry = scheduled
    created = ws.terminal(ADD)
    assert created.exit_code == 0, created
    assert "until 2026-05-01T11:02:00Z" in created.stdout
    assert b"until=2026-05-01T11:02:00Z" in ws.files.read(PATH)
    monkeypatch.setattr("nontainer.wscron.time", lambda: NOW + 60)
    assert ws.terminal("ws-cron pause watch && ws-cron resume watch").exit_code == 0
    assert store.schedules("main")[1]["watch"].until == END
    assert "until 2026-05-01T11:02:00Z" in ws.terminal("ws-cron ls").stdout
    # The schedule is retained after expiry. It can still be tested manually.
    monkeypatch.setattr("nontainer.wscron.time", lambda: END)
    assert ws.terminal("ws-cron resume watch").exit_code == 1
    assert ws.terminal("ws-cron run watch").exit_code == 0
    assert not ws.files.exists("out")
    assert ws.terminal("ws-at +1m 'echo hi'").exit_code == 0
    assert ws.files.exists(PATH)
    assert registry.statuses("main", now=END).schedules["watch"].state == "done"


@pytest.mark.parametrize(
    "args",
    [
        "ws-cron add --until +0m @hourly",
        "ws-cron add --until +1m @hourly",
        "ws-cron add --until 2026-05-01T10:00Z @hourly",
        "ws-cron add --until 2026-05-01T09:02Z @hourly",
        "ws-cron add --until bad @hourly",
        "ws-cron add --until +2h --until +3h @hourly",
        "ws-at --until +2h +1m",
    ],
)
def test_invalid_or_empty_windows_are_atomic(scheduled, args):
    ws, _, _ = scheduled
    before = ws.head
    assert ws.terminal(f"{args} 'echo hi'").exit_code != 0
    assert ws.head == before


def test_until_takes_the_schedule_zone_and_only_recurring_files(scheduled):
    ws, store, _ = scheduled
    out = ws.terminal(
        "ws-cron add --name watch --tz America/New_York --until 2026-05-01T07:02 @hourly 'echo yes'"
    )
    assert out.exit_code == 0
    assert store.schedules("main")[1]["watch"].until == END
    with pytest.raises(ValueError, match="recurring"):
        parse_schedule(
            "watch", "# until=2026-05-01T11:02Z\n@at 2026-05-01T11:00Z echo hi", "main"
        )
    with pytest.raises(ValueError):
        parse_schedule("watch", "# until=+2h\n@hourly echo hi", "main")


def test_reopen_past_cutoff_never_catches_up_or_wakes(scheduled):
    ws, store, registry = scheduled
    ws.terminal(ADD)
    opened = []

    def clock():
        return Scheduler(
            store, ["main"], open=lambda *_: opened.append(True) or nullcontext(ws)
        )

    first = clock()
    try:
        assert first.tick(now=LAST - 60) == []
    finally:
        first.close()
    resumed = clock()
    try:
        assert resumed.tick(now=END + 60) == []
        assert registry.fires("main", "watch") == []
        result = run_fire(
            store,
            "main",
            "watch",
            open=resumed.open,
            registry=registry,
            due=LAST,
            now=END,
        )
        assert result.state == "skipped" and not result.wake
        assert not opened and not ws.files.exists("out")
        assert not store.inbox("main").pending()
    finally:
        resumed.close()


def test_expiry_during_setup_skips_command(scheduled, monkeypatch):
    ws, store, registry = scheduled
    ws.terminal(ADD)
    now = LAST

    def open_slowly(*_):
        nonlocal now
        now = END
        return nullcontext(ws)

    monkeypatch.setattr(
        "nontainer.schedule_fires.time",
        SimpleNamespace(time=lambda: now, monotonic=time.monotonic),
    )
    result = run_fire(
        store, "main", "watch", open=open_slowly, registry=registry, due=LAST
    )
    assert result.state == "skipped" and "expired" in result.error
    assert not ws.files.exists("out")


def test_edit_during_open_shortens_window(scheduled):
    ws, store, registry = scheduled
    ws.terminal(ADD)

    def shorten(*_):
        ws.files.write(PATH, ws.files.read(PATH).replace(b"11:02:", b"10:57:"))
        return nullcontext(ws)

    result = run_fire(
        store, "main", "watch", open=shorten, registry=registry, due=LAST, now=LAST
    )
    assert result.state == "skipped" and "expired" in result.error
    assert not ws.files.exists("out")


def test_running_check_can_finish_after_expiration(scheduled, monkeypatch):
    from nontainer import schedule_terminal

    ws, store, registry = scheduled
    ws.terminal(ADD)
    terminal = schedule_terminal.fire_terminal
    now = LAST

    def finish_late(scratch, command):
        nonlocal now
        now = END
        row = registry.statuses("main", now=now).schedules["watch"]
        assert row.state == "running" and row.next_due is None
        return terminal(scratch, command)

    monkeypatch.setattr(schedule_terminal, "fire_terminal", finish_late)
    monkeypatch.setattr(
        "nontainer.schedule_fires.time",
        SimpleNamespace(time=lambda: now, monotonic=time.monotonic),
    )
    result = run_fire(
        store,
        "main",
        "watch",
        open=lambda *_: nullcontext(ws),
        registry=registry,
        due=LAST,
    )
    assert result.state == "ok"
    assert now == END
    assert ws.files.read("out") == b"checked\n"
    assert registry.statuses("main", now=now).schedules["watch"].state == "done"


def test_extending_the_window_does_not_replay_claims(scheduled):
    ws, store, registry = scheduled
    ws.terminal(ADD)

    def run(due, now):
        return run_fire(
            store,
            "main",
            "watch",
            registry=registry,
            open=lambda *_: nullcontext(ws),
            due=due,
            now=now,
        )

    assert run(LAST, LAST).state == "ok"
    assert registry.statuses("main", now=LAST).schedules["watch"].next_due is None
    ws.files.write(PATH, ws.files.read(PATH).replace(b"11:02:", b"12:02:"))
    assert run(LAST, END).state == "duplicate"
    assert run(LAST + 300, LAST + 300).state == "ok"
    assert ws.files.read("out") == b"checked\nchecked\n"


def test_elapsed_grid_survives_resume_and_file_edits(scheduled, monkeypatch):
    ws, store, _ = scheduled
    assert ws.terminal(ADD)
    assert b"@every 5m" in ws.files.read(PATH)
    assert "09:07:00Z" in ws.terminal("ws-cron next watch").stdout
    assert ws.terminal("ws-cron pause watch")
    monkeypatch.setattr("nontainer.wscron.time", lambda: NOW + 321)
    assert ws.terminal("ws-cron resume watch")
    spec = store.schedules("main")[1]["watch"]
    assert spec.since == NOW and spec.previous_at(NOW + 321) is None
    assert spec.next_after(NOW + 321) == NOW + 600
    ws.files.write(PATH, ws.files.read(PATH).replace(b"@every 5m", b"@every 7m"))
    assert store.schedules("main")[1]["watch"].next_after(NOW + 321) == NOW + 420
    assert ws.terminal("ws-cron add --name wall '*/5 * * * *' 'echo hi'")
    assert "09:10:00Z" in ws.terminal("ws-cron next wall").stdout
