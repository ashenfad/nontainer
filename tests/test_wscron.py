"""The normal terminal entry points and their working-tree behavior."""

import re
from datetime import UTC, datetime
from importlib.resources import files
from types import SimpleNamespace

import pytest

from nontainer import Store, skills
from nontainer.schedule_fires import FireResult
from nontainer.schedule_registry import ScheduleRegistry
from nontainer.wscron import register_wscron


@pytest.fixture
def scheduled():
    with Store(memory=True) as store, store.open("main", root="/jobs") as ws:
        register_wscron(ws)
        yield ws, store, ScheduleRegistry(store)


def test_scheduling_catalog_points_only_to_a_mounted_app_guide(tmp_path):
    scheduling = files("nontainer") / "skills" / "scheduling"
    label = "- scheduling: Reminders in this chat and recurring workspace commands (ws-at, ws-cron)."
    guide = tmp_path / "building-apps"
    guide.mkdir()
    (guide / "SKILL.md").write_text("App reference")
    with Store(memory=True) as store:
        with store.open("plain", mounts=skills.mounts(scheduling)) as ws:
            assert label in skills.catalog(ws)
            assert "building-apps" not in skills.catalog(ws)
            ws.files.write("skills/building-apps/SKILL.md", b"My notes")
            assert label in skills.catalog(ws).splitlines()
        mounts = skills.mounts(scheduling, guide, root="/jobs")
        with store.open("guided", root="/jobs", mounts=mounts) as ws:
            assert (
                label + " For published apps use building-apps instead."
                in skills.catalog(ws)
            )

        custom = tmp_path / "scheduling"
        custom.mkdir()
        (custom / "SKILL.md").write_text("---\ndescription: Host schedules\n---\n")
        with store.open("custom", mounts=skills.mounts(custom, guide)) as ws:
            assert "- scheduling: Host schedules" in skills.catalog(ws).splitlines()
        (guide / "SKILL.md").unlink()
        with store.open("missing", root="/jobs", mounts=mounts) as ws:
            assert label in skills.catalog(ws).splitlines()
            assert not skills.mounted_app_guide(ws)


def test_mounted_scheduling_examples_edit_in_place():
    mounts = skills.mounts(files("nontainer") / "skills" / "scheduling")
    with Store(memory=True) as store, store.open("main", mounts=mounts) as ws:
        register_wscron(ws)
        guide = ws.files.read("skills/scheduling/SKILL.md").decode()
        create, edit, delegate = re.findall(r"```sh\n(.*?)```", guide, re.S)

        def run(example):
            for command in example.splitlines():
                result = ws.terminal(command)
                assert result.exit_code == 0, result
            return result.stdout

        run(create)
        before = ws.files.read("cron/collect.cron")
        listing = run(edit)
        assert "30 8 * * 1-5" in listing and "check-ci" in listing
        assert ws.files.read("cron/collect.cron") == before.replace(
            b"\n0 8 ", b"\n30 8 "
        )
        reminders = run("ws-at -l")
        assert "check-ci" in reminders and "collect" not in reminders
        run(delegate)
        _, specs, errors = store.schedules("main")
        assert not errors
        assert specs["review"].command == (
            'ws-sessions ask --wait --allow-nothing --raw "Report new anomalies in report.md" | ws-wake -'
        )


def test_add_and_list_see_working_tree_before_commit(scheduled):
    ws, store, registry = scheduled
    result = ws.terminal(
        "mkdir -p docs && cd docs && ws-cron add --every 5m 'python scripts/check.py'"
        " && ws-cron ls"
    )
    assert result.exit_code == 0, result
    assert "cron/check.cron" in result.stdout
    assert "read-only" in result.stdout
    assert "takes effect when this call ends" in result.stdout
    assert result.stdout.count("(in ") == 3
    assert ws.files.exists("/jobs/cron/check.cron")
    assert not ws.files.exists("/jobs/docs/cron/check.cron")
    commit, specs, errors = store.schedules("main", root="/jobs")
    assert not errors
    assert commit == result.commit
    assert specs["check"].when == "@every 5m"
    assert specs["check"].command == "python scripts/check.py"
    assert "syncing" in ws.terminal("ws-cron ls").stdout
    registry.mark_reconciled("main", commit)
    ws.files.write("unrelated.txt", "changed")
    after = ws.terminal("ws-cron ls").stdout
    assert "active" in after and "syncing" not in after
    assert (
        "check-2"
        in ws.terminal(
            "ws-cron add --writes '@hourly' 'python scripts/check.py'"
        ).stdout
    )


@pytest.mark.parametrize(
    ("command", "error"),
    [
        ("ws-cron add */5 '*' '*' '*' '*' echo hello", "quote the command"),
        ("ws-cron add '0 0 * * * *' 'echo hello'", "five fields"),
        ("ws-cron add --every 59s 'echo hello'", "minimum interval"),
        (
            "ws-cron add --notify 'fail writes=true' '@hourly' 'echo hello'",
            "single value",
        ),
        ("ws-cron add --name ../outside '@hourly' 'echo hi'", "invalid schedule name"),
        ("ws-cron add --jitter 5m '@daily' 'echo hi'", "not supported yet"),
        ("ws-at +20m echo hello", "quote the command"),
        ("ws-at --late wrong +20m 'echo hello'", "invalid duration"),
    ],
)
def test_refuses_invalid_add_without_writing(scheduled, command, error):
    ws, store, _ = scheduled
    before = ws.head
    result = ws.terminal(command)
    assert result.exit_code != 0
    assert error in result.stderr
    assert store.schedules("main", root="/jobs") == (before, {}, {})


def test_hold_pause_resume_and_adoption(scheduled, monkeypatch):
    ws, store, registry = scheduled
    ws._schedule_registry = registry
    registry.set_hold("main", "label", "paused by the person")
    result = ws.terminal("ws-cron add --name label '@daily' 'echo check'")
    assert result.exit_code == 0
    assert "held: paused by the person" in result.stdout
    assert ws.terminal("ws-cron pause label").exit_code == 0
    paused = ws.terminal("ws-cron ls").stdout
    assert "paused" in paused and "held: paused by the person" in paused
    failure = ws.terminal("ws-cron resume label")
    assert failure.exit_code != 0
    assert "paused by the person" in failure.stderr
    registry.set_hold("main", "label", None)
    assert ws.terminal("ws-cron resume label").exit_code == 0
    original = store.schedules("main", root="/jobs")[1]["label"]
    now = datetime(2030, 1, 1, tzinfo=UTC).timestamp()
    monkeypatch.setattr("nontainer.wscron.time", lambda: now)
    with ws.fork("copy") as child:
        assert "not enabled here" in child.terminal("ws-cron ls").stdout
        assert "adopted" in child.terminal("ws-cron resume label").stdout
        spec = store.schedules("copy", root="/jobs")[1]["label"]
        assert spec.home == "copy"
        assert spec.since == now
        assert spec.state == "active"
        assert spec.revision != original.revision
    assert store.schedules("main", root="/jobs")[1]["label"] == original


def test_resume_adopts_handwritten_file_and_preserves_comments(scheduled):
    ws, store, _ = scheduled
    ws.files.write(
        "cron/hand.cron",
        "# Keep this comment\n# notify=none\n@daily   echo handwritten\n",
    )
    ws.files.write("cron/malformed.cron", "@oops echo what\n")
    assert "invalid: unknown cron macro" in ws.terminal("ws-cron ls").stdout
    assert ws.terminal("ws-cron resume hand").exit_code == 0
    contents = ws.files.read("cron/hand.cron").decode()
    assert "# Keep this comment\n@daily   echo handwritten" in contents
    specs = store.schedules("main", root="/jobs")[1]
    assert specs["hand"].home == "main" and specs["hand"].notify == "none"
    assert ws.terminal("ws-cron rm malformed").exit_code == 0


def test_at_relative_absolute_defaults_and_sweeping(scheduled, monkeypatch):
    ws, store, _ = scheduled
    now = datetime(2026, 12, 11, 8, 0, tzinfo=UTC).timestamp()
    monkeypatch.setattr("nontainer.wscron.time", lambda: now)
    ws._schedule_timezone = "Europe/Berlin"
    outcome = ws.terminal("ws-at --name short --late 30s +20s 'echo later'")
    assert outcome.exit_code == 0, outcome
    assert "2026-12-11T09:00:20+01:00" in outcome.stdout
    short = store.schedules("main", root="/jobs")[1]["short"]
    assert short.at == now + 20
    assert short.timeout == 3600 and short.late == 30
    outcome = ws.terminal("ws-at --name midday 2026-12-11T12:00 'echo later'")
    assert outcome.exit_code == 0, outcome
    assert "12:00:00+01:00" in outcome.stdout
    now += 51
    assert "@at" in ws.terminal("ws-at -l").stdout
    assert "done" in ws.terminal("ws-at -l").stdout
    result = ws.terminal("ws-cron add --name daily '@daily' 'echo now'")
    assert result.exit_code == 0
    assert set(store.schedules("main", root="/jobs")[1]) == {"daily", "midday"}
    assert ws.terminal("ws-at -r midday").exit_code == 0
    assert ws.terminal("ws-at -r daily").exit_code != 0


def test_log_filters_before_limiting_and_reads_removed_schedule(scheduled):
    ws, _, registry = scheduled
    for index, state in enumerate(("killed", "ok", "ok")):
        registry.record(
            SimpleNamespace(
                id=f"check.{index}", name="check", due=index, started=0, session="main"
            ),
            FireResult(
                state=state,
                exit=int(state == "failed"),
                commit="committed" if index else None,
                base="fork-point",
                output_tail=f"message {index}",
                summary="summary",
                finished=float(index + 1),
            ),
        )
    result = ws.terminal("ws-cron log check -n 1 --failed")
    assert result.exit_code == 0
    assert "killed" in result.stdout and "fork-point" in result.stdout
    assert "message 0" in result.stdout and "message 2" not in result.stdout
    result = ws.terminal("ws-cron log check -n 1")
    assert "committed" in result.stdout and "message 2" in result.stdout


def test_reopened_delegates_and_fire_cannot_edit_or_run(scheduled):
    ws, _, registry = scheduled
    registry.mark_delegate("main")
    attempts = (
        "ws-at +1m 'echo hi'",
        "ws-cron add '@daily' 'echo hi'",
        "ws-cron pause one",
        "ws-cron resume one",
        "ws-cron rm one",
        "ws-cron run one",
    )
    for command in attempts:
        result = ws.terminal(command)
        assert result.exit_code != 0 and "delegates" in result.stderr, result
    ws._schedule_fire = object()
    for command in attempts:
        result = ws.terminal(command)
        assert result.exit_code != 0 and "schedule run" in result.stderr, result
    assert ws.terminal("ws-cron ls").exit_code == 0


def test_run_expands_cron_environment_and_uses_pipefail(scheduled):
    ws, _, _ = scheduled
    assert (
        ws.terminal(
            """ws-cron add --name check '@hourly' 'echo "$CRON_ID"; false | true'"""
        ).exit_code
        == 0
    )
    result = ws.terminal("ws-cron run check")
    assert "check" in result.stdout
    assert result.exit_code != 0
    assert "no fires" in ws.terminal("ws-cron log check").stdout


def test_subhourly_run_rejects_writes(scheduled):
    ws, _, _ = scheduled
    assert (
        ws.terminal(
            "ws-cron add --name frequent --every 5m 'echo hi > wrote'"
        ).exit_code
        == 0
    )
    result = ws.terminal("ws-cron run frequent")
    assert result.exit_code != 0
    assert not ws.files.exists("wrote")


@pytest.mark.parametrize("autocommit", [True, False])
@pytest.mark.parametrize("when", ["@hourly", "*/5 * * * *"])
def test_run_reads_same_call_staging_without_publishing_it(autocommit, when):
    with Store(memory=True) as store, store.open("main", autocommit=autocommit) as ws:
        register_wscron(ws)
        before = ws.head
        result = ws.terminal(
            f"printf hello > script.txt && ws-cron add --name check '{when}' 'cat script.txt'"
            " && ws-cron run check"
        )
        assert result.exit_code == 0, result
        assert result.stdout.endswith("hello")
        assert ws.files.read("script.txt") == b"hello"
        if autocommit:
            assert result.commit == ws.head != before
            assert store.schedules("main")[1]["check"].command == "cat script.txt"
        else:
            assert result.commit is None
            assert ws.head == before
            assert ws.uncommitted
            assert ws.files.exists("cron/check.cron")
            assert store.schedules("main") == (before, {}, {})


def test_writable_run_starts_from_staged_changes_and_discards_its_writes(scheduled):
    ws, _, _ = scheduled
    ws.files.write("source.txt", "earlier")
    ws.autocommit = False
    before = ws.head
    result = ws.terminal(
        "rm source.txt && echo parent > kept.txt && ws-cron add --name check '@hourly'"
        " 'cat kept.txt && echo scratch > preview.txt' && ws-cron run check"
    )
    assert result.exit_code == 0, result
    assert result.stdout.endswith("parent\n")
    assert ws.head == before
    assert not ws.files.exists("source.txt")
    assert ws.files.read("kept.txt") == b"parent\n"
    assert not ws.files.exists("preview.txt")


@pytest.mark.parametrize(
    "args",
    [
        "",
        "watch -n",
        "watch -n 0",
        "watch -n +2",
        "watch -n 1.5",
        "watch -n 101",
        "watch -n -1",
        "watch -n 1 -n 2",
        "watch --failed",
        "watch extra",
    ],
)
def test_next_rejects_bad_usage_before_lookup(scheduled, args):
    ws, _, _ = scheduled
    assert ws.terminal(f"ws-cron next {args}").exit_code == 2


def test_next_reads_working_edits_without_running_or_writing(scheduled, monkeypatch):
    ws, _, registry = scheduled
    now = datetime(2026, 12, 11, 8, tzinfo=UTC).timestamp()
    monkeypatch.setattr("nontainer.wscron.time", lambda: now)
    result = ws.terminal(
        "ws-cron add --name watch @hourly 'echo executed > result' && "
        "ws-cron next watch -n 01"
    )
    assert result.exit_code == 0
    assert result.stdout.splitlines()[-2:] == [
        "watch  UTC  takes effect when this call ends",
        "2026-12-11T09:00:00Z",
    ]
    before = ws.head
    preview = ws.terminal("ws-cron next watch -n 100")
    assert preview.stdout.splitlines()[0] == "watch  UTC  syncing"
    assert len(preview.stdout.splitlines()) == 101
    registry.mark_reconciled("main", before)
    ws.autocommit = False
    ws.files.write(
        "cron/watch.cron", "# home=main since=2026-12-01T00:00Z\n@daily echo changed"
    )
    assert ws.terminal("ws-cron next watch -n 1").stdout.splitlines() == [
        "watch  UTC  pending commit",
        "2026-12-12T00:00:00Z",
    ]
    ws.files.write("cron/watch.cron", "@invalid echo bad")
    for name, error in [
        ("watch", "unknown cron macro"),
        ("../watch", "invalid schedule name"),
        ("missing", "no schedule"),
    ]:
        result = ws.terminal(f"ws-cron next {name}")
        assert result.exit_code == 1 and error in result.stderr
    assert ws.head == before
    assert not ws.files.exists("result")
    assert registry.fires("main", "watch") == []


def test_next_in_paused_session_delegate_and_fire(scheduled):
    ws, _, registry = scheduled
    ws.terminal("ws-cron add --name watch @hourly 'echo hi'")
    registry.pause_session("main")
    for label in ("held: schedules are paused for this session", "not enabled here"):
        assert f"  {label}  -  " in ws.terminal("ws-cron ls").stdout
        lines = ws.terminal("ws-cron next watch").stdout.splitlines()
        assert lines[0] == f"watch  UTC  {label}"
        assert len(lines) == 4
        registry.mark_delegate("main")
    ws._schedule_fire = object()
    assert ws.terminal("ws-cron next watch").exit_code == 0


def test_log_and_last_use_due_order_and_working_zone(scheduled):
    ws, _, registry = scheduled
    ws.files.write(
        "cron/watch.cron", "# home=main since=2020-01-01T00:00Z\n@hourly echo hi"
    )
    # The clock dispatches the latest occurrence first after downtime.
    for due in (7200, 3600, 0):
        registry.record(
            SimpleNamespace(
                id=f"watch.{due}", name="watch", due=due, started=7200, session="main"
            ),
            FireResult(state="failed", output_tail=f"output {due}", finished=7201),
        )
    status = registry.statuses("main", root="/jobs", now=7201).schedules["watch"]
    assert status.last.due == 7200
    assert status.counts == {"failed": 3}
    ws.autocommit = False
    ws.files.write(
        "cron/watch.cron",
        "# home=main since=2020-01-01T00:00Z tz=Asia/Tokyo\n@daily echo hi",
    )
    listing = ws.terminal("ws-cron ls").stdout
    assert "TODAY(UTC)" in listing
    assert "1970-01-01T11:00:00+09:00 failed" in listing
    log = ws.terminal("ws-cron log watch -n 1").stdout
    assert "1970-01-01T11:00:00+09:00" in log and "output 7200" in log
    assert "output 3600" not in log
    ws.files.write("cron/watch.cron", "# tz=Asia/Tokyo\n@oops echo bad")
    invalid = ws.terminal("ws-cron log watch -n 1").stdout
    assert "1970-01-01T02:00:00Z" in invalid and "output 7200" in invalid
    ws.files.remove("cron/watch.cron")
    assert ws.terminal("ws-cron log watch -n 1").stdout == invalid


@pytest.mark.parametrize("minimum", [0, -1, True, 1.5, "5s"])
def test_invalid_workspace_interval_floor(minimum):
    with pytest.raises(ValueError, match="schedule_min_interval"):
        Store(memory=True, schedule_min_interval=minimum)


def test_workspace_interval_floor_applies_to_working_and_committed_files(tmp_path):
    from nontainer import store, workspace

    with store(tmp_path, schedule_min_interval=5) as host, host.open("main") as ws:
        register_wscron(ws)
        assert "minimum 5s" in ws.terminal("ws-cron --help").stdout
        for expression in ("--every 4s", "'@every 4s'"):
            failed = ws.terminal(f"ws-cron add --name tick {expression} 'echo hello'")
            assert not failed and "minimum interval is 5s" in failed.stderr
        assert ws.terminal("ws-cron add --name tick --every 5s 'echo hello'")
        assert ws.terminal("ws-cron add --name other '@every 6s' 'echo other'")
        assert ws.terminal("ws-cron pause tick")
        assert ws.terminal("ws-cron resume tick")
        assert ws.terminal("ws-cron next tick")
        assert ws.terminal("ws-cron run tick").stdout == "hello\n"
        ws.files.write("cron/invalid.cron", "@every 4s echo no")
        assert "minimum interval is 5s" in ws.terminal("ws-cron ls").stdout
        assert not ws.terminal("ws-cron run invalid")
        commit, specs, errors = host.schedules("main")
        assert specs["tick"].every == 5 and specs["other"].every == 6
        assert set(errors) == {"invalid"}
        assert host.schedules("main", commit=commit)[1]["tick"].every == 5
        with ws.fork("child") as child:
            assert "minimum 5s" in child.terminal("ws-cron --help").stdout
            assert child.terminal("ws-cron next tick")

    # Reopening the same bytes under a different policy revalidates them.
    with Store(tmp_path) as strict:
        _, specs, errors = strict.schedules("main")
        assert not specs and "minimum interval is 1m" in errors["tick"].message
    with workspace("main", store=tmp_path, schedule_min_interval=1) as ws:
        register_wscron(ws)
        assert ws.terminal("ws-cron add --name pulse --every 1s 'echo hello'")
        assert ws.store.schedules("main")[1]["pulse"].timeout == 1


def test_raised_interval_floor_only_affects_every():
    with Store(memory=True, schedule_min_interval=120) as host, host.open("main") as ws:
        register_wscron(ws)
        assert "minimum 2m" in ws.terminal("ws-cron --help").stdout
        assert not ws.terminal("ws-cron add --every 1m 'echo too-fast'")
        assert ws.terminal("ws-cron add '* * * * *' 'echo calendar'")
        assert ws.terminal("ws-at +5s 'echo once'")
