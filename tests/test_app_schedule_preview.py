"""Draft calendar inspection and dispatch without a live clock."""

import json
from datetime import UTC, datetime

import pytest

from nontainer import PythonConfig, Store
from nontainer.adapters.tools import Toolset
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


def test_simulate_calendar_interval_and_one_shot_share_history(draft):
    ws, phases = draft
    write_jobs(
        ws,
        [
            dict(id="poll", every="7m", route="_job"),
            dict(id="wall", cron="*/5 * * * *", route="_job"),
            dict(id="once", at="2026-01-01T00:10:00Z", route="_job"),
        ],
    )
    command = "ws-app-cron simulate --from 2026-01-01T01:03+01:00 --for 14m"
    report = ws.terminal(command)
    assert report, report
    rows = report.stdout.splitlines()
    assert [line.split()[:2] for line in rows[1:-1]] == [
        ["2026-01-01T00:05:00Z", "wall"],
        ["2026-01-01T00:10:00Z", "once"],
        ["2026-01-01T00:10:00Z", "poll"],
        ["2026-01-01T00:10:00Z", "wall"],
        ["2026-01-01T00:15:00Z", "wall"],
        ["2026-01-01T00:17:00Z", "poll"],
    ]
    assert rows[-1] == "6 succeeded, 0 missed"
    assert len(phases) == 2 and phases[0][0] == phases[1][0]
    assert ws.terminal(command).stdout == report.stdout
    assert (
        "2 succeeded"
        in ws.terminal(command.replace("simulate", "simulate poll")).stdout
    )


def test_simulate_limits_and_missed_one_shot(draft, monkeypatch):
    ws, phases = draft
    for args in (
        "",
        "--for 0s",
        "--for 367d",
        "--from 2026-01-01 --for 1m",
        "--for 1s --for 2s",
        "--for 2m --oops 1m",
    ):
        assert ws.terminal("ws-app-cron simulate " + args).exit_code == 2
    assert not phases
    write_jobs(ws, ROWS)
    assert (
        "0 succeeded, 1 missed"
        in ws.terminal("ws-app-cron simulate past --for 1s").stdout
    )
    assert not ws.terminal("ws-app-cron simulate missing --for 10s")
    monkeypatch.setattr("nontainer.apps.simulation._MAX_DECISIONS", 1)
    result = ws.terminal("ws-app-cron simulate --for 3h")
    assert not result and "stopped after 1" in result.stderr
    monkeypatch.setattr("nontainer.apps.simulation._MAX_SECONDS", 0)
    assert "time budget" in ws.terminal("ws-app-cron simulate --for 1h").stderr


def test_simulated_failure_identifies_slot_and_stops(draft):
    ws, _ = draft
    write_jobs(ws, [dict(id="fail", every="1m", route="_job")])
    ws.files.write("app/api/_job.py", "def post(req): raise HttpError(409, 'conflict')")
    result = ws.terminal("ws-app-cron simulate --for 5m")
    assert not result and "2026-01-01T00:01:00Z fail" in result.stderr
    assert "409" in result.stderr and "conflict" in result.stderr


def test_short_report_keeps_totals(draft):
    ws, _ = draft
    write_jobs(ws, [dict(id="meter", every="1m", route="_job")])
    result = ws.terminal("ws-app-cron simulate meter --for 22m")
    assert result and "22 succeeded" in result.stdout
    assert "omitted" in result.stdout and result.stdout.count("POST _job") == 20


def test_live_status_is_opt_in(draft):
    ws, phases = draft
    assert "status ID" not in ws.terminal("ws-app-cron --help").stdout
    assert ws.terminal("ws-app-cron status night").exit_code == 2
    assert not phases


def test_live_status_skips_draft_and_does_not_follow_forks():
    calls = []

    def status(caller, name):
        calls.append((caller.session, name))
        if name == "broken":
            raise RuntimeError("private host credentials")
        return {"id": name, "enabled": False}

    with (
        Store(memory=True) as store,
        store.open(
            "demo",
            python=PythonConfig(
                environments={"live": lambda ctx: {}, "trial": lambda ctx: {}}
            ),
        ) as ws,
    ):
        enable_apps(ws, AppsConfig(test_environment="trial"))
        register_schedule_test(
            ws, lambda *_: pytest.fail("draft opened"), live_status=status
        )
        help_text = ws.terminal("ws-app-cron --help").stdout
        assert "status ID" in help_text and "live schedule" in help_text
        assert "Draft commands never enable live schedules" in help_text
        for bad in (
            "status",
            "status ../night",
            "status night enable",
            "status --token abc",
        ):
            assert ws.terminal("ws-app-cron " + bad).exit_code == 2
        assert not calls
        result = ws.terminal("ws-app-cron status night")
        assert result and json.loads(result.stdout) == {"id": "night", "enabled": False}
        failed = ws.terminal("ws-app-cron status broken")
        assert (
            failed.exit_code == 1
            and not failed.stdout
            and "private" not in failed.stderr
        )
        out = Toolset(ws, calls="fork").terminal("ws-app-cron status night")
        assert not out.is_error and calls[-1][0].startswith("demo.call-")
        with ws.fork("child") as child:
            assert not child.terminal("ws-app-cron status night")
            assert (
                Toolset(child, calls="fork")
                .terminal("ws-app-cron status night")
                .is_error
            )
        assert [name for _, name in calls] == ["night", "broken", "night"]
