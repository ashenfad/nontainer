"""Schedule a real terminal call through the in-process clock and its durable state."""

from contextlib import nullcontext

from nontainer import Store
from nontainer.adapters.tools import Toolset
from nontainer.schedule_fires import Fire, FireResult
from nontainer.schedule_registry import ScheduleRegistry
from nontainer.scheduler import Scheduler


def test_clock_reconciles_workspace_edits_and_runs_a_due_command():
    with Store(memory=True) as store, store.open("resident") as ws:
        tools = Toolset(ws)
        assert not tools.terminal(
            "ws-cron add --tz UTC --name report '@hourly' 'echo ready > result'"
        ).is_error
        _, specs, _ = store.schedules("resident")
        due = specs["report"].next_after(specs["report"].since)
        clock = Scheduler(store, ["resident"], open=lambda *_: nullcontext(tools))
        try:
            assert clock.tick(now=due - 2) == []
            futures = clock.tick(now=due)
            assert len(futures) == 1
            result = futures[0].result(timeout=5)
            assert result.state == "ok", result
            assert ws.files.read("result") == b"ready\n"
            assert clock.tick(now=due + 1) == []
            assert len(clock.registry.fires("resident", "report")) == 1
            assert clock.registry.last_success("resident", "report") == due
        finally:
            clock.close()


def test_controls_and_counts_survive_restart_and_clear_with_session(tmp_path):
    with Store(tmp_path) as store:
        with store.open("demo"):
            pass
        registry = ScheduleRegistry(store, history=1, require_approval=True)
        registry.approve("demo", "report", "hash-A")
        assert registry.hold("demo", "report", "hash-A") is None
        assert registry.hold("demo", "report", "hash-B").reason == "awaiting approval"
        registry.pause_session("demo")
        for i in (1, 2, 1):
            fire = Fire(str(i), "demo", "report", i, i, i + 1, i + 2)
            registry.record(fire, FireResult("ok"))
        assert [r.id for r in registry.fires("demo", "report")] == ["2"]
        assert registry.last_success("demo", "report") == 2
    with Store(tmp_path) as store:
        registry = ScheduleRegistry(store)
        assert registry.paused("demo")
        assert registry.last_success("demo", "report") == 2
        registry.drop(["demo"])
        assert not registry.paused("demo")
        assert registry.fires("demo", "report") == []
        registry.set_hold("demo", "other", "maintenance")
        store.delete("demo")
        assert registry.hold("demo", "other", "v1") is None
        assert not registry.paused("demo")
        assert registry.fires("demo", "report") == []


def test_background_terminal_does_not_join_live_turn():
    with Store(memory=True) as store, store.open("demo") as ws:
        tools = Toolset(ws)
        with ws.turn("live"):
            future = tools.run_background(
                "terminal",
                {"command": "echo independent > x"},
                scope="host-job",
                run="host-run",
            )
            result, land = future.result(timeout=5)
            assert result.exit_code == 0 and land.commit
            (row,) = tools.call_table.calls()
            assert (row.scope, row.run) == ("host-job", "host-run")


def test_existing_only_open_cannot_create_an_absent_schedule_session():
    import pytest

    from nontainer import WorkspaceError

    with Store(memory=True) as store:
        with pytest.raises(WorkspaceError, match="no such session"):
            store.open("gone", create=False)
        assert not store.exists("gone")
        with store.open("demo") as first, store.open("demo", create=False) as second:
            assert first.head == second.head


def test_releasing_auto_pause_starts_a_new_failure_streak():
    with Store(memory=True) as store:
        registry = ScheduleRegistry(store, auto_pause=2)

        def fail(i):
            registry.record(
                Fire(str(i), "demo", "report", i, i, i + 1, i + 2), FireResult("failed")
            )

        fail(1)
        fail(2)
        assert registry.hold("demo", "report", "v1") is not None
        registry.set_hold("demo", "report", None)
        fail(3)
        assert registry.hold("demo", "report", "v1") is None
        fail(4)
        assert registry.hold("demo", "report", "v1") is not None
