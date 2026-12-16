"""Durable claims and model-free scheduled calls."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from nontainer import Store
from nontainer import schedule_fires as fires
from nontainer.schedule_registry import ScheduleRegistry


def _define(ws, command, when="@hourly", name="build", options=""):
    ws.files.write(
        f"cron/{name}.cron",
        f"# home=home since=2020-01-01T00:00:00Z {options}\n{when} {command}\n",
    )


def _due():
    return int(time.time() // 3600) * 3600


class _Crash(BaseException):
    pass


def _recovery_cases():
    shared = (
        Path(__file__).resolve().parents[1]
        / "nontainer"
        / "conformance"
        / "schedules"
        / "crash-recovery.json"
    )
    return [
        pytest.param(
            case["point"],
            case["state"],
            case["definition_stays"],
            case["note"],
            id=case["point"],
        )
        for case in json.loads(shared.read_text())
    ]


@pytest.mark.parametrize(
    "point,wanted_state,file_stays,wanted_note",
    _recovery_cases(),
)
def test_self_ending_fire_recovers_exactly_once(
    tmp_path, monkeypatch, point, wanted_state, file_stays, wanted_note
):
    database = tmp_path / "store"
    outside = tmp_path / "command-starts"
    delivered = []
    due = _due()
    occurrence = fires.fire_id("build", due)

    with Store(database) as store:

        def finish_build(ctx):
            with outside.open("a") as log:
                log.write("started\n")
            # A foreground edit committed while the fire runs on its own fork.
            ws.files.write("foreground.txt", "from a turn")

        with store.open("home", commands={"finish-build": finish_build}) as ws:
            _define(
                ws,
                "finish-build && echo report > build.txt && rm cron/build.cron"
                " && echo 'build report' && ws-wake 'build passed'",
            )
            registry = ScheduleRegistry(store)

            def crash_before_land(*args, **kwargs):
                row = store.calls("home").get(occurrence)
                assert row.fire["note"]["text"] == "build passed"
                assert row.landing
                raise _Crash

            def crash_after_land(table, live, result, **kwargs):
                assert result.commit
                raise _Crash

            mark_delivered = fires._delivered

            def crash_after_take(table, row, **flags):
                if flags.get("noted"):
                    with ws.turn("opening", inbox=ws.inbox()) as turn:
                        delivered.append(turn.opening())
                    raise _Crash
                mark_delivered(table, row, **flags)

            with monkeypatch.context() as mock:
                if point == "before_land":
                    mock.setattr(ws, "land", crash_before_land)
                elif point == "after_land":
                    mock.setattr(fires, "_end", crash_after_land)
                else:
                    mock.setattr(fires, "_delivered", crash_after_take)

                with pytest.raises(_Crash):
                    fires.run_fire(
                        store,
                        "home",
                        "build",
                        registry=registry,
                        open=lambda *_: nullcontext(ws),
                        due=due,
                        now=due + 5,
                    )

    with Store(database) as restarted:

        def age_lease(rows, read):
            row = rows.calls[occurrence]
            rows.calls[occurrence] = replace(row, beat=time.time() - 360)
            return None, {}, set()

        restarted.calls("home").records.change(age_lease)
        registry = ScheduleRegistry(restarted)
        assert fires.recover_fires(
            restarted, "home", registry=registry, now=due + 15
        ) is (wanted_note is not None)
        assert not fires.recover_fires(restarted, "home", registry=registry)
        (record,) = registry.fires("home", "build")
        assert record.state == wanted_state
        assert record.output_tail == ("" if file_stays else "build report")
        row = restarted.calls("home").get(occurrence)
        assert row.recorded and row.noted
        assert (row.commit is None) is file_stays
        assert record.started == row.started
        assert record.finished == row.finished
        if point == "after_land":
            assert record.finished == next(restarted.repo.log(commit=row.commit)).time

        with restarted.open("home") as ws:
            assert ws.files.exists("cron/build.cron") is file_stays
            assert ws.files.exists("build.txt") is (not file_stays)
            assert ws.files.read("foreground.txt") == b"from a turn"
            with ws.turn("after restart", inbox=ws.inbox()) as turn:
                opening = turn.opening()
                if wanted_note is None:
                    assert opening is None
                else:
                    assert wanted_note in opening
                    assert ("build passed" in opening) is (not file_stays)

        result = fires.run_fire(
            restarted,
            "home",
            "build",
            registry=registry,
            open=lambda *_: pytest.fail("duplicate opened a workspace"),
            due=due,
            now=due + 15,
        )
        assert result.state == "duplicate"
        assert not result.wake
        assert outside.read_text() == "started\n"
    assert bool(delivered) is (point == "after_take")
    if delivered:
        assert "build passed" in delivered[0]


def test_claim_is_atomic_and_overlap_skips_without_opening(tmp_path):
    begun, release = Event(), Event()
    due = _due()
    with Store(tmp_path / "store") as store:

        def blocked(ctx):
            begun.set()
            assert release.wait(10)

        with store.open("home", commands={"blocked": blocked}) as ws:
            _define(ws, "blocked && echo landed > result.txt")
            registry = ScheduleRegistry(store)
            with ThreadPoolExecutor() as threads:
                first = threads.submit(
                    fires.run_fire,
                    store,
                    "home",
                    "build",
                    registry=registry,
                    open=lambda *_: nullcontext(ws),
                    due=due,
                    now=due + 1,
                )
                try:
                    assert begun.wait(10)

                    def never_open(*args):
                        pytest.fail("a rejected fire opened a workspace")

                    duplicate = fires.run_fire(
                        store,
                        "home",
                        "build",
                        registry=registry,
                        open=never_open,
                        due=due,
                        now=due + 2,
                    )
                    second = fires.run_fire(
                        store,
                        "home",
                        "build",
                        registry=registry,
                        open=never_open,
                        manual=True,
                        now=due + 2,
                    )
                    assert duplicate.state == "duplicate"
                    assert (
                        second.state == "skipped" and second.error == "already running"
                    )
                    assert not ws.files.exists("result.txt")
                finally:
                    release.set()
                assert first.result(timeout=10).state == "ok"
            assert ws.files.read("result.txt") == b"landed\n"


def test_held_one_shot_can_resume_or_expire(tmp_path):
    due = _due()
    with Store(tmp_path / "store") as store, store.open("home") as ws:
        registry = ScheduleRegistry(store)
        when = "@at " + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(due))
        _define(ws, "echo resumed", when, options="late=30s paused=true")
        _define(
            ws, "echo expired", when, name="expiring", options="late=10s paused=true"
        )
        for name in ("build", "expiring"):
            result = fires.run_fire(
                store,
                "home",
                name,
                registry=registry,
                open=lambda *_: pytest.fail("held one-shot opened a workspace"),
                due=due,
                now=due + 1,
            )
            assert result.state == "skipped"
            assert store.calls("home").get(fires.fire_id(name, due)).state == "waiting"
            assert registry.fires("home", name) == []

        # Resume changes since, but the waiting occurrence retains its due.
        resumed = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(due + 5))
        ws.files.write(
            "cron/build.cron", f"# home=home since={resumed}\n{when} echo resumed\n"
        )
        result = fires.run_fire(
            store,
            "home",
            "build",
            registry=registry,
            open=lambda *_: nullcontext(ws),
            due=due,
            now=due + 5,
        )
        assert result.state == "ok"
        assert result.output_tail == "resumed"

        assert fires.recover_fires(store, "home", registry=registry, now=due + 11)
        (record,) = registry.fires("home", "expiring")
        assert record.state == "missed"
        assert "expired while paused" in ws.inbox().pending()[0].text


def test_minutely_fire_keeps_temp_and_rejects_workspace_writes(tmp_path):
    with Store(tmp_path / "store") as store, store.open("home") as ws:
        registry = ScheduleRegistry(store)
        _define(
            ws,
            "echo $CRON_ID $CRON_MISSED > $TMPDIR/private;"
            " cat $TMPDIR/private; echo denied > new.txt",
            "* * * * *",
        )
        before = ws.head
        result = fires.run_fire(
            store,
            "home",
            "build",
            registry=registry,
            open=lambda *_: nullcontext(ws),
            due=_due(),
            now=_due() + 1,
            missed=2,
        )
        assert result.state == "failed" and result.exit != 0
        assert result.output_tail.startswith("build 2\n")
        assert "accepts no writes" in result.output_tail
        assert ws.head == before
        assert not ws.files.exists("new.txt")


def test_raw_edits_to_other_cron_files_are_rejected(tmp_path):
    with Store(tmp_path / "store") as store, store.open("home") as ws:
        _define(ws, "echo expected", name="other")
        _define(ws, "rm cron/other.cron && echo should-not-land > changed.txt")
        registry = ScheduleRegistry(store)
        result = fires.run_fire(
            store,
            "home",
            "build",
            registry=registry,
            open=lambda *_: nullcontext(ws),
            manual=True,
        )
        assert result.state == "failed"
        assert "cron/other.cron" in result.error
        assert ws.files.exists("cron/other.cron")
        assert not ws.files.exists("changed.txt")


def test_an_owner_found_lost_after_its_landing_claim_cannot_land(tmp_path, monkeypatch):
    with Store(tmp_path / "store") as store, store.open("home") as ws:
        _define(ws, "echo report > result.txt && ws-wake 'build passed'")
        registry = ScheduleRegistry(store)
        actual_land = ws.land
        due = _due()
        occurrence = fires.fire_id("build", due)

        def mark_lost_before_land(*args, **kwargs):
            def age(rows, read):
                row = rows.calls[occurrence]
                assert row.landing
                rows.calls[occurrence] = replace(row, beat=time.time() - 360)
                return None, {}, set()

            with Store(store.path) as other:
                other.calls("home").records.change(age)
                assert fires.recover_fires(
                    other, "home", registry=ScheduleRegistry(other)
                )
            return actual_land(*args, **kwargs)

        monkeypatch.setattr(ws, "land", mark_lost_before_land)
        result = fires.run_fire(
            store,
            "home",
            "build",
            registry=registry,
            open=lambda *_: nullcontext(ws),
            due=due,
            now=due + 2,
        )
        assert result.state == "lost"
        assert not ws.files.exists("result.txt")
        (note,) = ws.inbox().pending()
        assert "stopped renewing" in note.text
        assert "build passed" not in note.text


@pytest.mark.parametrize("stop", ["kill", "timeout"])
def test_killed_or_expired_command_drops_scratch_and_wake(tmp_path, stop):
    begun, release = Event(), Event()
    with Store(tmp_path / "store") as store:

        def blocked(ctx):
            begun.set()
            assert release.wait(8)

        with store.open("home", commands={"blocked": blocked}) as ws:
            _define(
                ws,
                "blocked && echo staged > out.txt && ws-wake 'build passed'",
                options="timeout=1s" if stop == "timeout" else "",
            )
            registry = ScheduleRegistry(store)
            with ThreadPoolExecutor() as threads:
                result = threads.submit(
                    fires.run_fire,
                    store,
                    "home",
                    "build",
                    registry=registry,
                    open=lambda *_: nullcontext(ws),
                    manual=True,
                )
                try:
                    assert begun.wait(5)
                    if stop == "kill":
                        assert fires.kill_fires(store, "home", registry=registry) == 1
                    else:
                        deadline = time.monotonic() + 5
                        while not any(
                            row.kill_requested for row in store.calls("home").calls()
                        ):
                            assert time.monotonic() < deadline
                            time.sleep(0.02)
                finally:
                    release.set()
                outcome = result.result(timeout=10)
            assert not ws.files.exists("out.txt")
            if stop == "timeout":
                assert outcome.state == "failed" and outcome.error == "fire timed out"
                (note,) = ws.inbox().pending()
                assert "timed out" in note.text
                assert "build passed" not in note.text
            else:
                assert outcome.state == "killed"
                assert not ws.inbox().pending()


def test_only_the_latest_conflicting_fork_is_held(tmp_path):
    with Store(tmp_path / "store") as store:
        turn_edit = iter(("first turn edit", "second turn edit"))

        def edit_on_home(ctx):
            ws.files.write("same.txt", next(turn_edit))

        with store.open("home", commands={"edit-on-home": edit_on_home}) as ws:
            _define(
                ws, "echo report > same.txt && edit-on-home && ws-wake 'build passed'"
            )
            registry = ScheduleRegistry(store)
            for instant in (time.time(), time.time() + 1):
                result = fires.run_fire(
                    store,
                    "home",
                    "build",
                    registry=registry,
                    open=lambda *_: nullcontext(ws),
                    manual=True,
                    now=instant,
                )
                assert result.state == "failed"
                assert "same.txt" in result.error
            assert ws.files.read("same.txt") == b"second turn edit"
            earlier, latest = store.calls("home").calls()
            assert earlier.fork is None and latest.fork is not None
            assert store.exists(latest.fork)
            (note,) = ws.inbox().pending()
            assert "same.txt" in note.text and "build passed" not in note.text


def test_manual_occurrences_cannot_collide_with_valid_schedule_names():
    due = _due()
    assert fires.fire_id("build", due, manual=True) != fires.fire_id(
        "build.manual", due
    )


@pytest.mark.parametrize("approve_edit", [False, True])
def test_an_approved_running_revision_can_land_after_an_edit(tmp_path, approve_edit):
    with Store(tmp_path / "store") as store:

        def edit_definition(ctx):
            _define(ws, "echo new > new.txt", options="writes=true")
            if approve_edit:
                new = store.schedules("home")[1]["build"]
                registry.approve("home", "build", new.revision)

        with store.open("home", commands={"edit-definition": edit_definition}) as ws:
            _define(
                ws, "edit-definition && echo old > old.txt && ws-wake 'original ran'"
            )
            registry = ScheduleRegistry(store, require_approval=True)
            old = store.schedules("home")[1]["build"]
            registry.approve("home", "build", old.revision)
            then = time.time()

            def open_next(*_):
                if not approve_edit:
                    pytest.fail("unapproved revision opened a workspace")
                return nullcontext(ws)

            outcome = fires.run_fire(
                store,
                "home",
                "build",
                registry=registry,
                open=lambda *_: nullcontext(ws),
                manual=True,
                now=then,
            )
            assert outcome.state == "ok"
            assert ws.files.read("old.txt") == b"old\n"
            (note,) = ws.inbox().pending()
            assert "original ran" in note.text
            assert "earlier line" in note.text
            assert old.command in note.text

            outcome = fires.run_fire(
                store,
                "home",
                "build",
                registry=registry,
                open=open_next,
                manual=True,
                now=then + 1,
            )
            if approve_edit:
                assert outcome.state == "ok"
                assert ws.files.read("new.txt") == b"new\n"
            else:
                assert outcome.state == "skipped"
                assert outcome.error == "held: awaiting approval"
                assert not ws.files.exists("new.txt")


def test_opening_uses_the_definition_and_script_from_the_same_head(tmp_path):
    with Store(tmp_path / "store") as store, store.open("home") as ws:
        _define(ws, "cat script.txt > result.txt && echo old")
        ws.files.write("script.txt", "before")
        registry = ScheduleRegistry(store)

        def opened(*_):
            _define(ws, "cat script.txt > result.txt && echo new")
            ws.files.write("script.txt", "after")
            return nullcontext(ws)

        result = fires.run_fire(
            store, "home", "build", registry=registry, open=opened, manual=True
        )
        assert result.output_tail == "new"
        assert ws.files.read("result.txt") == b"after"


def test_add_does_not_sweep_a_running_one_shot_past_its_late_window(tmp_path):
    from nontainer.adapters.tools import Toolset

    begun, release = Event(), Event()
    due = int(time.time()) - 2
    when = "@at " + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(due))
    with Store(tmp_path / "store") as store:

        def blocked(ctx):
            begun.set()
            assert release.wait(8)

        with store.open("home", commands={"blocked": blocked}) as ws:
            registry = ScheduleRegistry(store)
            Toolset(ws, schedule_registry=registry)
            _define(ws, "blocked && echo done > report.txt", when, options="late=1s")
            with ThreadPoolExecutor() as threads:
                result = threads.submit(
                    fires.run_fire,
                    store,
                    "home",
                    "build",
                    registry=registry,
                    open=lambda *_: nullcontext(ws),
                    due=due,
                    now=due + 0.5,
                )
                try:
                    assert begun.wait(5)
                    added = ws.terminal("ws-at --name later +20m 'echo later'")
                    assert added, added.stderr
                    assert ws.files.exists("cron/build.cron")
                finally:
                    release.set()
                assert result.result(timeout=10).state == "ok"
            assert ws.files.read("report.txt") == b"done\n"


def test_one_shot_late_window_accepts_at_most_a_day():
    from nontainer.schedule_specs import parse_schedule

    when = "@at 2026-12-11T00:00:00Z echo later"
    spec = parse_schedule("build", f"# late=1d\n{when}", "home")
    assert spec.late == 86400
    with pytest.raises(ValueError, match="late cannot exceed 1d"):
        parse_schedule("build", f"# late=48h\n{when}", "home")


@pytest.mark.parametrize("one_shot", [False, True], ids=["cadence", "late-window"])
def test_compact_claim_blocks_late_delivery_after_edit(tmp_path, one_shot):
    due = _due()
    occurrence = fires.fire_id("build", due)
    when = (
        "@at " + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(due))
        if one_shot
        else "* * * * *"
    )
    with Store(tmp_path / "store") as store, store.open("home") as ws:
        registry = ScheduleRegistry(store)
        _define(ws, "echo output", when, options="late=1m" if one_shot else "")
        result = fires.run_fire(
            store,
            "home",
            "build",
            due=due,
            now=due,
            registry=registry,
            open=lambda *_: nullcontext(ws),
        )
        assert result.state == "ok" and result.output_tail == "output"
        table = store.calls("home")
        row = table.get(occurrence)
        assert "draft" not in row.fire and "output_tail" not in row.fire["result"]
        assert table.output(occurrence) == "output"

        fires.recover_fires(store, "home", registry=registry, now=due + 65)
        assert occurrence not in table.records.rows().calls
        assert table.records.rows().fire_claims[occurrence] == due + 86400
        assert table.records.outputs([occurrence]) == {}

        if one_shot:
            _define(ws, "echo must-not-run", when, options="late=1h")
            spec = store.schedules("home")[1]["build"]
            assert fires.one_shot_settled(store, "home", spec, now=due + 70)
        else:
            _define(ws, "echo must-not-run", "@hourly")
        result = fires.run_fire(
            store,
            "home",
            "build",
            due=due,
            now=due + 70,
            registry=registry,
            open=lambda *_: pytest.fail("compacted occurrence started again"),
        )
        assert result.state == "duplicate"
        assert [row.output_tail for row in registry.fires("home", "build")] == [
            "output"
        ]
        fires.recover_fires(store, "home", registry=registry, now=due + 86401)
        assert not table.records.rows().fire_claims


def test_delegate_cannot_run_even_a_hand_written_matching_definition(tmp_path):
    with Store(tmp_path / "store") as store, store.open("home") as ws:
        registry = ScheduleRegistry(store)
        registry.mark_delegate("home")
        _define(ws, "echo must-not-run")
        outcome = fires.run_fire(
            store,
            "home",
            "build",
            registry=registry,
            open=lambda *_: pytest.fail("a delegate opened a workspace"),
            manual=True,
        )
        assert outcome.state == "skipped"
        assert "delegate" in outcome.error


def test_recurring_occurrences_more_than_a_day_late_do_not_run(tmp_path):
    with Store(tmp_path / "store") as store, store.open("home") as ws:
        registry = ScheduleRegistry(store)
        _define(ws, "echo must-not-run", "@weekly")
        spec = store.schedules("home")[1]["build"]
        due = spec.previous_at(time.time())
        outcome = fires.run_fire(
            store,
            "home",
            "build",
            registry=registry,
            open=lambda *_: pytest.fail("an old occurrence opened a workspace"),
            due=due,
            now=due + 25 * 3600,
        )
        assert outcome.state == "missed"
        assert "more than a day" in outcome.error


def test_writable_fork_drops_temporary_files_and_permits_read_only_git(tmp_path):
    with Store(tmp_path / "store") as store, store.open("home") as ws:
        registry = ScheduleRegistry(store)
        _define(
            ws,
            "echo report > $TMPDIR/scratch && cat $TMPDIR/scratch > report.txt "
            "&& ws-git log",
        )
        first = time.time()
        result = fires.run_fire(
            store,
            "home",
            "build",
            registry=registry,
            open=lambda *_: nullcontext(ws),
            manual=True,
            now=first,
        )
        assert result.state == "ok", result
        assert ws.files.read("report.txt") == b"report\n"
        assert not ws.files.fs.exists("/tmp/scratch")

        _define(ws, "ws-git commit -m forbidden")
        result = fires.run_fire(
            store,
            "home",
            "build",
            registry=registry,
            open=lambda *_: nullcontext(ws),
            manual=True,
            now=first + 1,
        )
        assert result.state == "failed"
        assert "only use ws-git log, diff, and show" in result.output_tail


def test_repeated_failure_is_logged_but_does_not_keep_waking(tmp_path):
    start = _due()

    def run(minute, manual=False):
        result = fires.run_fire(
            store,
            "home",
            "build",
            registry=registry,
            open=lambda *_: nullcontext(ws),
            now=start + minute * 60,
            manual=manual,
        )
        if result.wake:
            (note,) = ws.inbox().drain_opening()
            assert "failed" in note.text
            ws.inbox().settle()
        return result

    with Store(tmp_path) as store, store.open("home") as ws:
        registry = ScheduleRegistry(store)
        _define(ws, "cat input", when="@every 1m")
        assert run(0).wake
        assert not run(1).wake
        assert not fires.recover_fires(store, "home", registry=registry, now=start + 61)
    with Store(tmp_path) as store, store.open("home") as ws:
        registry = ScheduleRegistry(store)
        assert not run(2).wake
        assert run(3, manual=True).wake
        assert not run(4).wake
        assert run(1440).wake
        ws.files.write("input", "ok")
        assert run(1441).state == "ok"
        assert ws.terminal("rm input")
        assert run(1442).wake
        assert not run(1443).wake
        _define(ws, "cat missing", when="@every 1m")
        assert run(1444).wake
        assert len(registry.fires("home", "build", None)) == 10
        assert len(store.calls("home").records.rows().failure_notices) == 1


def test_changed_failure_and_explicit_wake_are_never_muted():
    with Store(memory=True) as store, store.open("home") as ws:
        registry = ScheduleRegistry(store)

        def run(minute):
            result = fires.run_fire(
                store,
                "home",
                "build",
                registry=registry,
                open=lambda *_: nullcontext(ws),
                now=_due() + minute * 60,
            )
            assert result.state == "failed"
            if result.wake:
                ws.inbox().drain_opening()
                ws.inbox().settle()
            return result.wake

        _define(ws, "cat input && false", when="@every 1m")
        ws.files.write("input", "first")
        assert run(0)
        assert not run(1)
        ws.files.write("input", "second")
        assert run(2)
        _define(ws, "ws-wake 'explicit' && false", when="@every 1m")
        assert run(3)
        assert run(4)


def test_failure_notice_recovers_after_settlement_before_inbox(tmp_path, monkeypatch):
    due = _due()
    with Store(tmp_path) as store, store.open("home") as ws:
        _define(ws, "false", when="@every 1m")
        registry = ScheduleRegistry(store)

        def interrupt(*args):
            raise _Crash

        with monkeypatch.context() as mock:
            mock.setattr(fires, "_publish", interrupt)
            with pytest.raises(_Crash):
                fires.run_fire(
                    store,
                    "home",
                    "build",
                    registry=registry,
                    open=lambda *_: nullcontext(ws),
                    now=due,
                )
        assert not ws.inbox().pending()
    with Store(tmp_path) as store, store.open("home") as ws:
        registry = ScheduleRegistry(store, auto_pause=2)
        assert fires.recover_fires(store, "home", registry=registry, now=due + 10)
        assert not fires.recover_fires(store, "home", registry=registry, now=due + 11)
        assert len(ws.inbox().drain_opening()) == 1
        ws.inbox().settle()
        repeat = fires.run_fire(
            store,
            "home",
            "build",
            registry=registry,
            open=lambda *_: nullcontext(ws),
            now=due + 60,
        )
        assert repeat.state == "failed" and not repeat.wake
        assert "auto-paused" in registry.hold("home", "build", None).reason


def test_short_interval_renews_before_another_table_can_reap_it(monkeypatch):
    from queue import Queue
    from types import SimpleNamespace

    from nontainer import calltable

    # Drive the first watcher round without depending on real thread timing.
    watcher = Queue()
    monkeypatch.setattr(
        calltable,
        "_watch_while_running",
        lambda ref, delay: watcher.put((ref(), delay)),
    )

    with Store(memory=True, schedule_min_interval=1) as store, store.open("home") as ws:
        _define(ws, "echo done > out.txt", when="@every 1s", options="writes=true")
        observer = store.calls("home")

        def opened(session, fire):
            owner, delay = watcher.get(timeout=5)
            row = observer.get(fire.id)
            expiry = row.beat + row.fire["lease"]
            assert observer.lapsed(row, now=expiry)
            assert 0 < delay <= row.fire["lease"] / 3
            with monkeypatch.context() as patch:
                now = owner._beaten + delay + 0.001
                patch.setattr(calltable, "time", SimpleNamespace(time=lambda: now))
                assert owner._tick()
                now = expiry
                observer.reconcile()
                assert observer.get(fire.id).running
            return nullcontext(ws)

        result = fires.run_fire(
            store,
            "home",
            "build",
            registry=ScheduleRegistry(store),
            open=opened,
            manual=True,
        )
        assert result.state == "ok", result
        assert ws.files.read("out.txt") == b"done\n"
