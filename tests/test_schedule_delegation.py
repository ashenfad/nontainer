"""A workspace fire spends model calls only through its explicit home helper."""

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext

import pytest

from nontainer import Answer, Store
from nontainer.adapters.tools import Toolset
from nontainer.adapters.wssessions import scheduled_sessions
from nontainer.schedule_fires import kill_fires, recover_fires, run_fire
from nontainer.schedule_registry import ScheduleRegistry
from nontainer.sessions import Sessions


class Runner:
    def __init__(self):
        self.requests = []

    def run(self, session, task, *, budget, origin, allow_nothing, forked_at):
        self.requests.append((session, task, origin, allow_nothing, forked_at))
        return (
            Answer("No changes", status="nothing") if allow_nothing else "Review this"
        )


@pytest.fixture
def home(tmp_path):
    with Store(tmp_path / "db") as store, store.open("home") as ws:
        yield ws


def helper(ws, runner):
    calls = ws.store.calls("home")
    return Sessions(ws, runner, calls=calls, inbox=calls.inbox)


def define(ws, command, *, when="@hourly", options=""):
    ws.files.write(
        "cron/job.cron",
        f"# home=home since=2020-01-01T00:00:00Z {options}\n{when} {command}\n",
    )


def fire(ws, sessions=None, **options):
    return run_fire(
        ws.store,
        "home",
        "job",
        registry=ScheduleRegistry(ws.store),
        open=lambda *_: nullcontext(scheduled_sessions(sessions) if sessions else ws),
        manual=True,
        **options,
    )


def test_grant_is_explicit_and_home_bound(home):
    runner = Runner()
    define(home, "ws-sessions ask report")
    with helper(home, runner) as sessions:
        tools = Toolset(home, sessions=sessions, sessions_interface="terminal")
        assert fire(home).state == "failed"
        assert tools.terminal("ws-cron run job").is_error
        assert "ws-sessions" not in home.runtime.commands
        assert not runner.requests
        with Sessions(home, runner, inbox=home.inbox()) as private:
            assert "store.calls" in fire(home, private).error


@pytest.mark.parametrize("when", ["@hourly", "* * * * *"])
def test_home_owns_ask_and_fire_delivers_one_note(home, when):
    runner = Runner()
    home.files.write("data", "before")
    readonly = when != "@hourly"
    define(
        home,
        ("" if readonly else "echo after > data && ")
        + "printf check | ws-sessions ask --name scout - && ws-wake ready",
        when=when,
    )
    with helper(home, runner) as sessions:
        turn = home.turns.begin("foreground")
        try:
            result = fire(home, sessions)
            assert result.state == "ok", result
            assert result.wake
            (job,) = sessions.list()
            assert job.name == "home.scout"
            row = sessions.calls.get(job.call)
            child = sessions.calls.children()[job.name]
            parent = sessions.calls.get(child.fire)
            assert row.scope == parent.scope != turn.scope
            assert row.run == parent.id == child.fire != "foreground"
            assert runner.requests == [
                (
                    job.name,
                    "check",
                    dict(
                        session="home",
                        run=parent.id,
                        schedule="job",
                        fire=parent.id,
                        deadline=parent.fire["deadline"],
                    ),
                    False,
                    child.base,
                )
            ]
            with home.store.open(job.name) as branch:
                assert branch.files.read("data") == (
                    b"before" if readonly else b"after\n"
                )
                assert "ws-sessions" not in branch.runtime.commands
                assert ScheduleRegistry(home.store).is_delegate(job.name)
            assert home.files.read("data") == (b"before" if readonly else b"after\n")
            sessions.calls.reconcile()
            (note,) = sessions.inbox.pending()
            assert note.origin == "job" and "ready" in note.text
            assert "Review this" in note.text
            tools = Toolset(home, sessions=sessions, sessions_interface="terminal")
            assert job.name not in tools.terminal("ws-sessions list").text
            assert job.name in tools.terminal("ws-sessions list -a").text
        finally:
            turn.end("completed")


@pytest.mark.parametrize("wait", ["", "--wait"])
def test_quiet_answers_are_readable_without_waking(home, wait):
    runner = Runner()
    define(home, f"ws-sessions ask --allow-nothing {wait} --name scout check")
    with helper(home, runner) as sessions:
        result = fire(home, sessions)
        assert result.state == "ok", result
        assert not result.wake and not sessions.inbox.pending()
        assert sessions.result("scout").status == "nothing"
        assert sessions.result("scout").text == "No changes"
        if wait:
            assert not result.output_tail
        else:
            assert "nothing wakes you" in result.output_tail


@pytest.mark.parametrize("wait", ["", "--wait"])
@pytest.mark.parametrize("stop", ["kill", "timeout"])
async def test_async_delegate_stops_with_fire(home, wait, stop):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class Slow:
        async def run(self, session, task, *, budget):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    define(
        home,
        f"echo pending > data && ws-sessions ask {wait} check",
        options="timeout=1s" if stop == "timeout" else "",
    )
    sessions = helper(home, Slow())
    try:
        task = asyncio.create_task(asyncio.to_thread(fire, home, sessions))
        await asyncio.wait_for(started.wait(), 4)
        if stop == "kill":
            assert (
                kill_fires(home.store, "home", registry=ScheduleRegistry(home.store))
                == 1
            )
        result = await asyncio.wait_for(task, 5)
        await asyncio.wait_for(cancelled.wait(), 4)
        assert result.state == ("failed" if stop == "timeout" else "killed")
        assert not home.files.exists("data")
        assert sessions.list()[0].status == "killed"
        assert bool(sessions.inbox.pending()) == (stop == "timeout")
    finally:
        await sessions.aclose()


def test_stuck_sync_runner_cannot_extend_deadline_or_send_a_late_note(home):
    started = threading.Event()
    release = threading.Event()

    class Slow:
        def run(self, session, task, *, budget):
            started.set()
            assert release.wait(10)
            return "too late"

    define(home, "ws-sessions ask --wait check", options="timeout=1s")
    with helper(home, Slow()) as sessions, ThreadPoolExecutor() as threads:
        try:
            result = threads.submit(fire, home, sessions)
            assert started.wait(4)
            assert result.result(timeout=4).error == "fire timed out"
        finally:
            release.set()
        sessions.close()
        (note,) = sessions.inbox.pending()
        assert "too late" not in note.text and "timed out" in note.text
        assert sessions.list()[0].status == "killed"


def test_retention_expires_with_fire_and_spares_pinned_children(home):
    define(
        home,
        "ws-sessions ask --name keep --allow-nothing x && ws-sessions ask --name drop --allow-nothing y",
    )
    with helper(home, Runner()) as sessions:
        assert fire(home, sessions).state == "ok"
        calls = sessions.calls
        sessions.pin("keep")
        assert calls.sweep(idle=0) == []
        occurrence = calls.children()["home.drop"].fire
        log = Toolset(home).terminal("ws-cron log job").text
        assert "home.drop  nothing" in log
        recover_fires(
            home.store,
            "home",
            registry=ScheduleRegistry(home.store),
            now=calls.get(occurrence).fire["expires"] + 1,
        )
        assert home.store.exists("home.keep")
        assert not home.store.exists("home.drop")
        assert set(calls.children()) == {"home.keep"}
        assert not any(
            row.id == occurrence or row.child == "home.drop" for row in calls.calls()
        )
        assert sessions.result("keep").status == "nothing"


@pytest.mark.parametrize(
    "action",
    [
        "cancel human",
        "pin human",
        "result human",
        "ask --resume human run",
        "ask --fork-from home run",
    ],
)
def test_fire_cannot_take_over_interactive_children(home, action):
    runner = Runner()
    define(home, f"ws-sessions {action}")
    with helper(home, runner) as sessions:
        sessions.ask("work", name="human", wait=True)
        assert fire(home, sessions).state == "failed"
        assert len(runner.requests) == 1
        assert not sessions.list()[0].pinned


def test_wait_ignores_principal_note_and_does_not_double_deliver(home):
    define(home, "ws-sessions ask --wait review > report")
    started, release = threading.Event(), threading.Event()

    class Slow:
        def run(self, session, task, *, budget):
            started.set()
            assert release.wait(5)
            return "full answer"

    with helper(home, Slow()) as sessions, ThreadPoolExecutor() as threads:
        result = threads.submit(fire, home, sessions)
        try:
            assert started.wait(3)
            sessions.inbox.put("new instruction", kind="principal")
            assert not result.done()
        finally:
            release.set()
        assert result.result(timeout=5).state == "ok"
        assert b"full answer" in home.files.read("report")
        assert [note.text for note in sessions.inbox.pending()] == ["new instruction"]


@pytest.mark.parametrize("after_delete", [True, False])
def test_crashed_child_cleanup_is_retried(home, monkeypatch, after_delete):
    from nontainer.calltable import CallTable

    define(home, "ws-sessions ask --name scout --allow-nothing x")
    with helper(home, Runner()) as sessions:
        assert fire(home, sessions).state == "ok"
        calls = sessions.calls
        occurrence = calls.children()["home.scout"].fire
        now = calls.get(occurrence).fire["expires"] + 1
        registry = ScheduleRegistry(home.store)
        expire = CallTable._expire

        def crash(self, *args, **kwargs):
            if after_delete:
                expire(self, *args, **kwargs)
            raise RuntimeError("crash")

        with monkeypatch.context() as patch:
            patch.setattr(CallTable, "_expire", crash)
            recover_fires(home.store, "home", registry=registry, now=now)
        assert calls.children()["home.scout"].expired
        recover_fires(home.store, "home", registry=registry, now=now + 91)
        assert not calls.children() and not calls.calls()
        assert not home.store.exists("home.scout")


def test_invalid_runner_reports_unwaited_failure_and_releases_branch(home):
    define(home, "ws-sessions ask --name scout --allow-nothing x")
    with helper(home, object()) as sessions:
        result = fire(home, sessions)
        assert result.state == "failed" and "home.scout" in result.error
        (note,) = sessions.inbox.pending()
        assert "failed" in note.text and "run" in note.text
        assert sessions.result("scout").status == "failed"
        assert (
            sessions.ask("again", runner=Runner(), resume="scout", wait=True).status
            == "answered"
        )


def test_nested_runner_inherits_attribution_only(home):
    last = Runner()

    class Outer:
        def run(self, session, task, *, budget):
            with home.store.open(session) as child:
                tools = Toolset(child)
                assert tools.terminal("ws-at +1m 'echo no'").is_error
                assert tools.terminal("ws-sessions ask no").is_error
                with Sessions(child, last, inbox=child.inbox()) as inner:
                    return inner.ask("nested", wait=True).text

    define(home, "ws-sessions ask --name scout review")
    with helper(home, Outer()) as sessions:
        assert fire(home, sessions).state == "ok"
        ((_, _, origin, _, _),) = last.requests
        assert origin["fire"] == sessions.calls.children()["home.scout"].fire
        assert origin["session"] == "home" and origin["schedule"] == "job"


def test_guest_delegates_from_checkpoint(tmp_path):
    pytest.importorskip("dud")
    from nontainer.executor_dud import DudExecutor

    with (
        Store(tmp_path / "db") as store,
        store.open(
            "home", executor_factory=lambda: DudExecutor(backend="subprocess")
        ) as ws,
        helper(ws, Runner()) as sessions,
    ):
        ws.files.write("data", "old")
        define(
            ws,
            "echo new > data && printf review | ws-sessions ask --name scout --wait -",
        )
        result = fire(ws, sessions)
        assert result.state == "ok", result
        assert not result.wake and "Review this" in result.output_tail
        with store.open("home.scout") as child:
            assert child.files.read("data") == b"new\n"


def test_same_session_name_on_another_store_is_not_a_grant(home, tmp_path):
    define(home, "ws-sessions ask review")
    runner = Runner()
    with Store(tmp_path / "other") as other, other.open("home"):
        calls = other.calls("home")
        with Sessions(home, runner, calls=calls, inbox=calls.inbox) as sessions:
            result = fire(home, sessions)
            assert result.state == "failed" and "home store" in result.error
            assert not runner.requests


async def test_prepared_grant_checks_loop_on_dispatch(home):
    class AsyncRunner:
        async def run(self, session, task, *, budget):
            return "not reached"

    define(home, "ws-sessions ask check", options="timeout=2s")
    sessions = helper(home, AsyncRunner())
    try:
        grant = await asyncio.to_thread(scheduled_sessions, sessions)
        result = run_fire(
            home.store,
            "home",
            "job",
            registry=ScheduleRegistry(home.store),
            open=lambda *_: nullcontext(grant),
            manual=True,
        )
        assert result.state == "failed" and "event loop" in result.error
        assert sessions.list() == []
    finally:
        await sessions.aclose()


def test_scheduled_output_pipelines(home):
    with helper(home, Runner()) as sessions:
        define(home, "ws-sessions ask --wait --raw check | ws-wake -")
        assert fire(home, sessions).state == "ok"
        assert [note.text for note in sessions.inbox.pending()] == ["Review this"]
        define(home, "ws-sessions ask --wait --raw --allow-nothing check | ws-wake -")
        assert fire(home, sessions).state == "ok"
        define(home, "ws-sessions ask --wait --allow-nothing --json check | cat > data")
        assert fire(home, sessions).state == "ok"
        record = json.loads(home.files.read("data"))
        assert (record["status"], record["text"]) == ("nothing", "No changes")
        assert [note.text for note in sessions.inbox.pending()] == ["Review this"]


def test_failed_delegation_fails_a_raw_pipeline(home):
    runner = Runner()
    runner.run = lambda *a, **kw: Answer("unavailable", status="failed")
    with helper(home, runner) as sessions:
        define(home, "ws-sessions ask --wait --raw check | wc -c")
        result = fire(home, sessions)
        assert result.state == "failed"
        assert "unavailable" in result.output_tail
