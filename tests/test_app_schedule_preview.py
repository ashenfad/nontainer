"""Draft calendar inspection and dispatch without a live clock."""

import json
from datetime import UTC, datetime

import pytest

from nontainer import PythonConfig, Store
from nontainer.apps import (
    AppScheduleRegistry,
    AppsConfig,
    enable_apps,
    register_schedule_test,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
ROWS = [
    dict(id="night", cron="0 18 * * *", tz="America/Los_Angeles", route="_job"),
    dict(id="once", at="2026-01-01T01:00:00.123456+00:00", route="_job"),
    dict(id="past", at="2025-01-01T00:00Z", route="_job"),
]


@pytest.fixture
def draft(monkeypatch):
    monkeypatch.setattr("nontainer.apps.simulation.time", lambda: NOW)
    phases = []

    def factory(draft, discovery):
        phases.append((draft.head, discovery))
        return PythonConfig(isolation="process"), AppsConfig()

    config = PythonConfig(
        isolation="process",
        environments={"live": lambda ctx: {}, "trial": lambda ctx: {}},
    )
    with (
        Store(memory=True) as store,
        store.open("demo", python=config, autocommit=False) as ws,
    ):
        enable_apps(ws, AppsConfig(test_environment="trial"))
        register_schedule_test(ws, factory)
        yield ws, phases


def write_jobs(ws, entries=ROWS):
    ws.files.write("app/api/_cron.py", f"def get(): return {entries!r}")
    ws.files.write("app/api/_job.py", "def post(req): return {'due': req.cron.due}")


def test_help_and_usage_need_no_app(draft):
    ws, phases = draft
    result = ws.terminal("ws-app-cron --help")
    assert result and "test environment: trial" in result.stdout
    for phrase in ("one minute", "no seconds", "One-shot", "wall time", "--next"):
        assert phrase in result.stdout
    for args in (
        "next",
        "next night -n",
        "next night -n 0",
        "next night -n 101",
        "next night -n xyz",
        "test night --next extra",
        "test night 2026-01-01",
    ):
        assert ws.terminal("ws-app-cron " + args).exit_code == 2
    assert not phases


def test_preview_and_test_resolve_one_frozen_draft(draft):
    ws, phases = draft
    write_jobs(ws)
    assert json.loads(ws.terminal("ws-app-cron list").stdout) == ROWS
    preview = ws.terminal("ws-app-cron next night")
    assert preview, preview
    header, *times = preview.stdout.splitlines()
    assert "America/Los_Angeles" in header and "draft (trial)" in header
    assert times == [f"2026-01-0{i}T02:00:00Z" for i in (1, 2, 3)]
    assert (
        ws.terminal("ws-app-cron next night -n 1").stdout.splitlines()[1:] == times[:1]
    )
    wrong = ws.terminal("ws-app-cron test night 2026-01-01T01:30Z")
    assert not wrong and times[0] in wrong.stderr
    assert all(discovery for _, discovery in phases)
    phases.clear()
    result = ws.terminal("ws-app-cron test night --next")
    assert (
        result
        and times[0] in result.stdout
        and "2026-01-01T02:00:00+00:00" in result.stdout
    )
    reader, worker = phases
    assert reader[0] == worker[0] and reader[1] and not worker[1]


def test_one_shots_preserve_precision_and_allow_explicit_past_tests(draft):
    ws, phases = draft
    write_jobs(ws)
    preview = ws.terminal("ws-app-cron next once -n 100")
    assert preview.stdout.splitlines()[1:] == ["2026-01-01T01:00:00.123456Z"]
    assert "no future occurrence" in ws.terminal("ws-app-cron next past").stdout
    past = ws.terminal("ws-app-cron test past --next")
    assert not past and "2025-01-01T00:00:00Z" in past.stderr
    assert all(discovery for _, discovery in phases)
    assert ws.terminal("ws-app-cron test past 2025-01-01T00:00Z")
    result = ws.terminal("ws-app-cron test once --next")
    assert result and "01:00:00.123456+00:00" in result.stdout


def test_seconds_diagnostic_does_not_block_valid_peer(draft):
    ws, phases = draft
    write_jobs(ws, [*ROWS, dict(id="fast", cron="*/10 * * * * *", route="_job")])
    bad = ws.terminal("ws-app-cron next fast")
    assert not bad and "fast:" in bad.stderr and "one minute" in bad.stderr
    assert "five fields" in bad.stderr and "seconds" in bad.stderr
    assert ws.terminal("ws-app-cron next night")
    assert all(discovery for _, discovery in phases)


@pytest.mark.parametrize(
    ("cron", "instant", "following"),
    [
        ("15,30 2 * * *", "2026-03-08T07:00Z", "2026-03-09T06:15Z"),
        ("45 1 * * *", "2026-11-01T05:45Z", "2026-11-02T06:45Z"),
    ],
)
def test_next_respects_activation_gap_and_fold(cron, instant, following):
    due = datetime.fromisoformat(instant).timestamp()
    with Store(memory=True) as store:
        registry = AppScheduleRegistry(store)
        view = registry.bind("app", "v1", now=due - 1)
        entries = [dict(id="job", route="_job", cron=cron, tz="America/New_York")]
        view = registry.reconcile(
            view, entries, validate_route=lambda _: None, now=due - 1
        )
        spec = view.schedules["job"]
        assert spec.next_after(NOW) == spec.previous_at(due) == due
        assert spec.next_after(due) == datetime.fromisoformat(following).timestamp()


def test_interval_preview_and_explicit_test(draft):
    ws, phases = draft
    write_jobs(ws, [dict(id="poll", every="7m", route="_job")])
    report = ws.terminal("ws-app-cron next poll -n 2")
    assert report and report.stdout.splitlines()[1:] == [
        "2026-01-01T00:07:00Z",
        "2026-01-01T00:14:00Z",
    ]
    assert "00:07:00+00:00" in ws.terminal("ws-app-cron test poll --next").stdout
    assert (
        "04:00:00+00:00"
        in ws.terminal("ws-app-cron test poll 2025-02-01T04:00Z").stdout
    )
