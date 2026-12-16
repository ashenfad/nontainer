"""The host can route just the disposable ws-cron run, or decline it."""

from dataclasses import replace

import pytest

from nontainer import Store, TerminalResult, WorkspaceError
from nontainer.adapters.tools import Toolset


@pytest.mark.parametrize("calls", ["in_place", "fork"])
def test_disable_run_only_and_restore(calls):
    with Store(memory=True) as store, store.open("home") as ws:
        Toolset(ws)
        tools = Toolset(ws, calls=calls, schedule_tests=False)
        for command in (
            "ws-cron add --name report @daily 'echo report'",
            "ws-at --name once +20m 'echo once'",
            "ws-cron ls",
            "ws-wake --help",
            "ws-cron next report",
            "ws-cron log report",
            "ws-cron pause report",
            "ws-cron resume report",
        ):
            assert not tools.terminal(command).is_error
        assert "ws-cron run" not in tools.terminal("ws-cron --help").text
        for command in ("ws-cron run report", "ws-cron run once"):
            result = tools.terminal(command)
            assert result.is_error and "disabled by the host" in result.text
        with ws.fork("copy") as child:
            assert "disabled by the host" in child.terminal("ws-cron run report").stderr

        Toolset(ws)
        assert "ws-cron run" in ws.terminal("ws-cron --help").stdout
        assert ws.terminal("ws-cron run report").stdout == "report\n"


@pytest.mark.parametrize("calls", ["in_place", "fork"])
def test_route_respects_readonly_and_nested_test_restrictions(calls):
    with Store(memory=True) as store, store.open("home") as ws:
        seen = []

        def route(request):
            seen.append(request.session)
            with store.open("home", create=False) as worker:
                return request.run(worker)

        tools = Toolset(ws, calls=calls, schedule_tests=route)
        ws.files.write("cron/check.cron", "*/5 * * * * echo $CRON_ID; echo bad > data")
        result = tools.terminal("ws-cron run check")
        assert (
            result.is_error and "check" in result.text and "read-only" in result.text
        ), result
        ws.files.write("cron/recursive.cron", "@daily ws-cron run check")
        nested = tools.terminal("ws-cron run recursive")
        assert nested.is_error and "inside a schedule run" in nested.text, nested
        ws.files.write("cron/pipeline.cron", "@daily false | true")
        assert tools.terminal("ws-cron run pipeline").is_error
        assert seen == ["home", "home", "home"]


@pytest.mark.parametrize("failure", ["rejected", "bad result"])
def test_callback_failure_cannot_run_locally_or_leave_a_snapshot(failure):
    ran = []
    with (
        Store(memory=True) as store,
        store.open("home", commands={"check": lambda ctx: ran.append(True)}) as ws,
    ):
        ws.files.write("cron/check.cron", "@daily check")
        seen = []

        def route(request):
            seen.append(request)
            if failure == "rejected":
                raise RuntimeError("private host diagnostic")
            return None

        Toolset(ws, schedule_tests=route)
        result = ws.terminal("ws-cron run check")
        assert result.exit_code and "schedule test" in result.stderr
        assert "private host diagnostic" not in result.stderr
        assert store.sessions() == ["home"]
        assert len(seen) == 1
        with pytest.raises(WorkspaceError, match="expired"):
            seen[0].run(ws)
        assert not ran


def test_worker_checks_session_revision_and_snapshot_before_running():
    with Store(memory=True) as store, store.open("home") as ws:

        def route(request):
            with pytest.raises(WorkspaceError, match="original session"):
                replace(request, session="other").run(ws)
            with pytest.raises(WorkspaceError, match="definition"):
                replace(request, revision="stale").run(ws)
            with pytest.raises(WorkspaceError, match="changed"):
                replace(request, commit="stale").run(ws)
            return TerminalResult("out", 17, "err")

        Toolset(ws, schedule_tests=route)
        ws.files.write("cron/test.cron", "@daily echo local")
        result = ws.terminal("ws-cron run test")
        assert result.exit_code == 17 and result.stdout == "out"
        assert result.stderr == "ws-cron: err"


def test_unsupported_snapshot_cannot_fall_back_to_local_execution():
    with Store(memory=True) as store, store.open("home") as ws:
        with store.open("other") as other:
            ws.files.attach(f"other@{other.head}", "/workspace/theirs")
        requests = []
        Toolset(ws, schedule_tests=requests.append)
        ws.files.write("cron/test.cron", "*/5 * * * * echo local")
        result = ws.terminal("ws-cron run test")
        assert result.exit_code and "attached" in result.stderr
        assert not requests and not result.stdout


def test_short_interval_uses_store_policy_in_fork_and_routed_test():
    with Store(memory=True, schedule_min_interval=5) as host, host.open("home") as ws:

        def route(request):
            with host.open("home", create=False) as worker:
                return request.run(worker)

        tools = Toolset(ws, calls="fork", schedule_tests=route)
        assert "minimum 5s" in tools.terminal("ws-cron --help").text
        assert not tools.terminal(
            "ws-cron add --name ping --every 5s 'echo pong'"
        ).is_error
        result = tools.terminal("ws-cron run ping")
        assert not result.is_error and "pong" in result.text
