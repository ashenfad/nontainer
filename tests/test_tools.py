"""The shared toolset: one definition of the workspace tools that every
harness adapter wraps."""

import asyncio
import base64

import pytest

from nontainer import PythonConfig, Store
from nontainer.adapters.tools import Tool, ToolOutput, Toolset
from nontainer.inbox import Inbox

# a 1x1 transparent png
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA"
    "60e6kgAAAABJRU5ErkJggg=="
)


class _Runner:
    def run(self, session, task, *, budget=None):  # pragma: no cover - never run
        return "unused"


@pytest.fixture
def ws():
    workspace = Store(memory=True).open("s")
    yield workspace
    workspace.close()


# -- the set -------------------------------------------------------------------


def test_the_set_follows_the_session(ws):
    assert [t.name for t in Toolset(ws).tools()] == [
        "terminal",
        "file_write",
        "file_edit",
        "view_image",
        "run_python",
    ]
    assert "view_image" not in [t.name for t in Toolset(ws, vision=False).tools()]
    assert "run_python" not in [t.name for t in Toolset(ws, tools="terminal").tools()]
    toolset = Toolset(ws, sessions=_Runner(), inbox=Inbox())
    assert [t.name for t in toolset.tools()][-1] == "sessions"
    toolset.sessions.close()


@pytest.mark.parametrize("calls", ["in_place", "fork"])
def test_schedule_verbs_can_be_removed_on_rebuild(ws, calls):
    verbs = {"ws-at", "ws-cron", "ws-wake"}
    original = Toolset(ws, calls=calls)
    assert verbs <= ws.runtime.commands.keys()
    assert all(verb in original.description("terminal") for verb in verbs)

    for _ in range(2):
        tools = Toolset(ws, calls=calls, schedules=False)
        assert verbs.isdisjoint(ws.runtime.commands)
        assert verbs.isdisjoint(ws.runtime.framework_commands)
        assert all(verb not in tools.description("terminal") for verb in verbs)
    assert tools.terminal("echo hi").text == "hi"
    assert tools.call_table is original.call_table
    assert tools.call_table.get("t1").state == "done"
    assert not tools.terminal("ws-ps").is_error
    for verb in verbs:
        assert tools.terminal(f"{verb} --help").is_error
    with ws.fork("copy") as child:
        assert verbs.isdisjoint(child.runtime.commands)

    restored = Toolset(ws)
    assert verbs <= ws.runtime.commands.keys()
    assert not restored.terminal("ws-cron ls").is_error


def test_schedules_false_preserves_other_command_owners(ws):
    def custom(ctx):
        ctx.stdout.write("custom")

    def register_custom(workspace):
        workspace.runtime.register_command("ws-cron", custom, rebind=register_custom)

    register_custom(ws)
    Toolset(ws)
    tools = Toolset(ws, schedules=False)
    assert "ws-cron" not in tools.description("terminal")
    assert tools.terminal("ws-cron").text == "custom"
    with ws.fork("copy") as child:
        assert child.terminal("ws-cron").stdout == "custom"


def test_a_plain_environment_gets_no_run_python():
    workspace = Store(memory=True).open("plain", cache=False)
    toolset = Toolset(workspace)
    assert not toolset.split
    assert "run_python" not in [t.name for t in toolset.tools()]
    workspace.close()


def test_each_tool_carries_its_description_and_schema(ws):
    for tool in Toolset(ws).tools():
        assert isinstance(tool, Tool)
        assert tool.description
        assert tool.parameters["type"] == "object"
        assert set(tool.parameters["required"]) <= set(tool.parameters["properties"])


def test_the_schemas_name_the_parameters_agno_derives(ws):
    """The toolset's JSON Schemas are written out by hand, for loops that
    take a schema rather than a signature. agno derives its schemas from
    the adapter's typed wrappers, so the two must agree on every tool's
    parameters and which of them are required. The rendering of a type
    is agno's and varies by release (2.1 renders ``dict`` as a closed
    empty object); the golden surface file pins the locked release's."""
    pytest.importorskip("agno")
    from nontainer.adapters.agno import WorkspaceTools
    from nontainer.apps import enable_apps

    apps = enable_apps(ws)
    toolset = Toolset(ws, apps=apps, sessions=_Runner(), inbox=Inbox())
    tk = WorkspaceTools(ws, apps=apps, sessions=toolset.sessions)
    derived = {}
    for name, fn in tk.functions.items():
        fn.process_entrypoint()
        derived[name] = fn.to_dict()["parameters"]

    def shape(schema):
        return sorted(schema["properties"]), sorted(schema.get("required", []))

    ours = {t.name: shape(t.parameters) for t in toolset.tools()}
    assert ours == {name: shape(schema) for name, schema in derived.items()}
    toolset.sessions.close()


# -- the calls -----------------------------------------------------------------


def test_terminal_flags_a_failed_command(ws):
    toolset = Toolset(ws)
    ok = toolset.terminal("echo hi")
    assert ok.text == "hi" and not ok.is_error
    bad = toolset.terminal("cat /nope")
    assert bad.is_error
    assert "exit code" in bad.text


def test_file_write_names_what_it_wrote(ws):
    out = Toolset(ws).file_write("notes.md", "abc")
    assert out.text == "wrote notes.md (3 bytes)"
    assert out.written == "notes.md"
    assert not out.is_error


def test_file_edit_reports_failure_as_an_error(ws):
    toolset = Toolset(ws)
    toolset.file_write("a.txt", "hello world")
    done = toolset.file_edit("a.txt", "world", "there")
    assert done.text == "replaced 1 occurrence(s) in a.txt" and not done.is_error
    # a repeat is recognized as already applied: a no-op, not a failure
    repeat = toolset.file_edit("a.txt", "world", "there")
    assert repeat.text.startswith("no-op:") and not repeat.is_error
    missing = toolset.file_edit("a.txt", "absent", "x")
    assert missing.is_error and missing.text.startswith("edit failed:")


def test_view_image_returns_the_image(ws):
    ws.files.write("dot.png", PNG)
    toolset = Toolset(ws)
    out = toolset.view_image("dot.png")
    (image,) = out.images
    assert image.data == PNG and image.format == "png" and image.source == "dot.png"
    missing = toolset.view_image("nope.png")
    assert missing.is_error and not missing.images


def test_run_python_flags_an_error_and_notes_artifacts(ws):
    toolset = Toolset(ws)
    out = toolset.run_python("ui = {'kpis': [{'label': 'n', 'value': 3}]}")
    assert "[ui artifacts: kpis -> /workspace/ui/kpis.cards.json]" in out.text
    assert not out.is_error
    assert toolset.run_python("1 / 0").is_error


def test_acall_runs_the_call_off_the_loop(ws):
    (terminal,) = [t for t in Toolset(ws).tools() if t.name == "terminal"]
    out = asyncio.run(terminal.acall(command="echo async"))
    assert isinstance(out, ToolOutput) and out.text == "async"


def test_sessions_without_a_runner_is_not_a_tool(ws):
    toolset = Toolset(ws)
    assert toolset.sessions is None
    with pytest.raises(RuntimeError):
        toolset.sessions_action("list")


def test_host_objects_make_the_set_split():
    workspace = Store(memory=True).open(
        "h", cache=False, python=PythonConfig(host_objects={"n": 3})
    )
    assert Toolset(workspace).split
    workspace.close()


# -- what the shared layer changed for MCP -------------------------------------


@pytest.mark.asyncio
async def test_mcp_run_python_reports_ui_artifacts(ws):
    """MCP's run_python returned the bare python output, so artifacts the
    call saved went unmentioned; it now reports them as agno's does."""
    pytest.importorskip("mcp")
    from nontainer.adapters.mcp import build_server

    server = build_server(ws)
    result = await server.call_tool(
        "run_python", {"code": "ui = {'kpis': [{'label': 'n', 'value': 3}]}"}
    )
    blocks = result.content
    text = "".join(getattr(b, "text", "") for b in blocks)
    assert "[ui artifacts: kpis -> /workspace/ui/kpis.cards.json]" in text


def test_test_app_hands_its_cancel_check_only_to_an_apps_that_takes_it(ws, monkeypatch):
    """An embedder's `apps` need only take actions, viewport and bind; a
    cancel check reaches one that also takes `cancelled`."""
    from nontainer.apps import enable_apps
    from nontainer.apps.testapp import TestAppResult

    apps = enable_apps(ws)
    toolset = Toolset(ws, apps=apps)
    seen = []

    def plain(actions, viewport="desktop", bind=None):
        seen.append("plain")
        return TestAppResult(ok=True)

    monkeypatch.setattr(apps, "test_app", plain)
    assert not toolset.test_app([{"wait": 1}], cancelled=lambda: False).is_error

    def stoppable(actions, viewport="desktop", bind=None, cancelled=None):
        seen.append(cancelled())
        return TestAppResult(ok=True)

    monkeypatch.setattr(apps, "test_app", stoppable)
    assert not toolset.test_app([{"wait": 1}], cancelled=lambda: True).is_error
    assert seen == ["plain", True]


def test_test_app_hands_log_only_to_an_apps_that_takes_it(ws, monkeypatch):
    """The model's ``log`` (a flag, or its JSON spelling as a string)
    reaches an `apps` that takes it, and only when asked; one that
    doesn't take it is called as before."""
    from nontainer.apps import enable_apps
    from nontainer.apps.testapp import TestAppResult

    apps = enable_apps(ws)
    toolset = Toolset(ws, apps=apps)
    seen = []

    def plain(actions, viewport="desktop", bind=None):
        seen.append("plain")
        return TestAppResult(ok=True)

    monkeypatch.setattr(apps, "test_app", plain)
    assert not toolset.test_app([{"wait": 1}], log=True).is_error

    def logging(actions, viewport="desktop", bind=None, log=False):
        seen.append(log)
        return TestAppResult(ok=True, log=() if log else None)

    monkeypatch.setattr(apps, "test_app", logging)
    out = toolset.test_app([{"wait": 1}], log="true")
    assert "[run log] no request reached the app's api" in out.text
    assert "[run log]" not in toolset.test_app([{"wait": 1}]).text
    assert seen == ["plain", True, False]
    refused = toolset.test_app([{"wait": 1}], log="sometimes")
    assert refused.is_error and "log must be true or false" in refused.text


def test_an_interrupt_after_a_test_app_call_began_stops_its_run(ws, monkeypatch):
    """A host stops a turn with ``ws.runtime.interrupt()``. A browser run
    is no sandboxed code, so the call's cancel check watches the count
    of interrupts from where the call began."""
    from nontainer.apps import enable_apps
    from nontainer.apps.testapp import TestAppResult

    apps = enable_apps(ws)
    toolset = Toolset(ws, apps=apps)
    ws.runtime.interrupt()  # before the call: not its stop
    seen = []

    def stoppable(actions, viewport="desktop", bind=None, cancelled=None):
        seen.append(cancelled())
        ws.runtime.interrupt()
        seen.append(cancelled())
        return TestAppResult(ok=True)

    monkeypatch.setattr(apps, "test_app", stoppable)
    before = ws.runtime.interrupts
    toolset.test_app([{"wait": 1}])
    assert seen == [False, True]
    assert ws.runtime.interrupts == before + 1

    seen.clear()
    toolset.test_app([{"wait": 1}])  # a later call counts from its own start
    assert seen == [False, True]


def test_a_test_app_run_that_did_not_pass_is_an_error(ws, monkeypatch):
    """A run that could not load the app, or whose check failed, comes
    back as a result rather than an exception; the flag follows it."""
    from nontainer.apps import enable_apps
    from nontainer.apps.testapp import TestAppResult

    apps = enable_apps(ws)
    toolset = Toolset(ws, apps=apps)
    monkeypatch.setattr(
        apps,
        "test_app",
        lambda actions, **kwargs: TestAppResult(ok=False, load_error="no browser"),
    )
    assert toolset.test_app([{"wait": 1}]).is_error
    monkeypatch.setattr(
        apps, "test_app", lambda actions, **kwargs: TestAppResult(ok=True)
    )
    assert not toolset.test_app([{"wait": 1}]).is_error
