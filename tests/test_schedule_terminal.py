from nontainer import Store
from nontainer.schedule_terminal import fire_terminal
from nontainer.wsverb import FerrySpec, WsVerbHostHandler, shell_functions, tag


def test_fire_pipefail_keeps_output_and_control_operators():
    with Store(memory=True) as store, store.open("x") as ws:
        assert ws.terminal("false | cat").exit_code == 0
        assert fire_terminal(ws, "false | cat").exit_code == 1
        assert fire_terminal(ws, "false | cat || echo handled").stdout == "handled\n"
        result = fire_terminal(ws, "ls /missing 2>&1 | cat")
        assert result.exit_code == 2
        assert "missing" in result.stdout
        assert ws.terminal("false | cat").exit_code == 0


def test_pipefail_preserves_rightmost_failure_and_script_arguments():
    from termish import CommandResult

    def error(ctx):
        ctx.stdout.write(ctx.args[0])
        return CommandResult(exit_code=7)

    with Store(memory=True) as store, store.open("x", commands={"error": error}) as ws:
        result = fire_terminal(ws, "false | error 'two words' | cat")
        assert result.stdout == "two words"
        assert result.exit_code == 7


def test_ferry_transports_bounded_stdin_with_trailing_newlines():
    import base64

    with Store(memory=True) as store, store.open("x") as ws:

        def copy(ctx):
            ctx.stdout.write(ctx.stdin.read())

        cmd = tag(copy, FerrySpec("ws-copy", stdin=True))
        commands = {"ws-copy": cmd}
        relay = WsVerbHostHandler(ws, commands)
        data = base64.b64encode(b"first\nlast\n\n").decode()
        assert (
            relay.run_stdin("ws-copy", "/workspace", data, "-")["stdout"]
            == "first\nlast\n\n"
        )
        assert relay.run_stdin("ws-copy", "/workspace", "!", "-")["exit_code"]
        assert relay.run_stdin("ws-copy", "/workspace", "x" * 100_000, "-")["exit_code"]
        assert "run_stdin ws-copy" in shell_functions(commands)


def test_guest_ferry_reads_piped_wake_text(tmp_path):
    import pytest

    pytest.importorskip("dud")
    from nontainer.adapters.tools import Toolset
    from nontainer.executor_dud import DudExecutor

    with (
        Store(tmp_path) as store,
        store.open(
            "guest",
            executor_factory=lambda: DudExecutor(backend="subprocess"),
        ) as ws,
    ):
        toolset = Toolset(ws)
        result = toolset.terminal("printf 'first\\nlast\\n' | ws-wake -")
        assert not result.is_error, result.text
        assert [note.text for note in ws.inbox().pending()] == ["first\nlast\n"]


def test_guest_fire_gets_private_temp_and_rejects_read_only_harvest(tmp_path):
    from contextlib import nullcontext
    from pathlib import Path

    import pytest

    pytest.importorskip("dud")
    from nontainer.executor_dud import DudExecutor
    from nontainer.schedule_fires import run_fire
    from nontainer.schedule_registry import ScheduleRegistry

    with (
        Store(tmp_path / "store") as store,
        store.open(
            "guest",
            executor_factory=lambda: DudExecutor(backend="subprocess"),
        ) as ws,
    ):
        registry = ScheduleRegistry(store)
        ws.runtime.env["PATH"] = "/nontainer/nonexistent-bin"
        script = (
            'printf "%s\\n" "$TMPDIR" "$PATH"; '
            'printf "%s\\n" temporary > "$TMPDIR/probe"; '
            'read -r value < "$TMPDIR/probe"; printf "%s\\n" "$value"'
        )

        def fire(name, command):
            ws.files.write(
                f"cron/{name}.cron",
                f"# home=guest since=2020-01-01T00:00:00Z\n* * * * * {command}\n",
            )
            return run_fire(
                store,
                "guest",
                name,
                registry=registry,
                open=lambda *_: nullcontext(ws),
                manual=True,
            )

        clean = fire("temporary", script)
        assert clean.state == "ok", clean
        assert clean.commit is None
        temp, path, text = clean.output_tail.splitlines()
        assert temp.startswith("/tmp/nontainer-fire.")
        assert path == "/nontainer/nonexistent-bin"
        assert text == "temporary"
        assert not Path(temp).exists()  # subprocess runs against this host's /tmp

        dirty = fire("frozen", script + "; printf dirty > forbidden.txt")
        assert dirty.state == "failed", dirty
        other_temp, path, text, *_ = dirty.output_tail.splitlines()
        assert other_temp.startswith("/tmp/nontainer-fire.")
        assert other_temp != temp
        assert not Path(other_temp).exists()
        assert path == "/nontainer/nonexistent-bin"
        assert text == "temporary"
        assert "accepts no writes" in dirty.output_tail
        assert not ws.files.exists("forbidden.txt")


def test_a_lost_guest_does_not_retry_a_scheduled_shell(monkeypatch):
    from types import SimpleNamespace

    import pytest

    pytest.importorskip("dud")
    from dud.backends.base import SessionLost

    from nontainer.executor_dud import DudExecutor

    with (
        Store(memory=True) as store,
        store.open(
            "guest",
            executor_factory=lambda: DudExecutor(backend="subprocess"),
        ) as ws,
    ):
        executor = ws.runtime.executor
        calls = []

        def lost(script, **kwargs):
            calls.append(script)
            raise SessionLost("guest went away")

        with monkeypatch.context() as mock:
            mock.setattr(executor, "_ensure_session", lambda: None)
            mock.setattr(executor, "_follow_host_cwd", lambda: "")
            mock.setattr(executor, "_session", SimpleNamespace(shell=lost))
            with pytest.raises(SessionLost, match="guest went away"):
                fire_terminal(ws, "echo outside effect")
        assert len(calls) == 1
        assert executor._tree_stale
