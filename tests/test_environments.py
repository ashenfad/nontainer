"""Authoring tests select one environment for the complete invocation."""

import json
import shlex
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from nontainer import (
    EnvironmentRunner,
    HostObject,
    Profile,
    PythonConfig,
    Store,
    WorkspaceError,
)
from nontainer.adapters.tools import Toolset
from nontainer.apps import (
    AppsConfig,
    DriveReport,
    arun_test_app,
    enable_apps,
    render_test_app,
    request,
)
from nontainer.environments import (
    draft_workspace,
    environment_scope,
    reset_environment,
    select_python,
)


class Rows:
    def __init__(self, values=()):
        self.values = list(values)

    def insert(self, title: str) -> int:
        self.values.append(title)
        return len(self.values)

    def read(self) -> list[str]:
        return list(self.values)


EVENTS = """from host import db

def get(req):
    return db.read()

def post(req):
    db.insert(req.require('title'))
    return db.read()
"""


def python_for(live, **kwargs):
    def trial(ctx):
        def new():
            return Rows(live.read() if ctx.scope.copy_live else ())

        return {
            "db": ctx.scope.resource(ctx.target, new),
            "fixture": HostObject(factory=lambda ws: Rows(["stand-in"])),
        }

    return PythonConfig(
        environments={"live": lambda ctx: {"db": live}, "test": trial},
        **kwargs,
    )


def post(title):
    return request("POST", "/api/events", body=json.dumps({"title": title}).encode())


class Browser:
    def __init__(self, drive):
        self.drive = drive

    def run(self, spec):
        self.drive(spec)
        return DriveReport(loaded=True)


@pytest.mark.parametrize("isolation", ["none", "process"])
def test_reset_browser_curl_and_unit_tests_share_data_but_never_live_state(isolation):
    live = Rows(["real"])
    python = python_for(live, isolation=isolation)
    delivered = []

    def drive(spec):
        delivered.append(spec.serve("POST", "/api/events", b'{"title":"browser"}', {}))
        delivered.append(spec.serve("GET", "/api/events", b"", {}))

    with (
        Store(memory=True) as store,
        store.open("a", python=python, autocommit=False) as ws,
    ):
        assert Profile.of(ws).python is python
        assert not ws.runtime.python_config.environments
        rt = enable_apps(ws, AppsConfig(driver=Browser(drive), test_environment="test"))
        ws.files.write("app/api/events.py", EVENTS)
        ws.files.write("tests/fixture.txt", "sibling")
        ws.files.write(
            "tests/test_app.py",
            """from host import db
seen_at_import = db.read()

def test_rows():
    with open("fixture.txt") as f:
        assert f.read() == "sibling"
    assert seen_at_import == ['seed', 'browser']
    assert call('events').json == seen_at_import
    assert call('events', db=fixture).json == ['stand-in']
    db.insert('unit')
""",
        )
        first = ws.head
        assert ws.run_python("print(db.read())").stdout.strip() == "['real']"
        out = ws.terminal(
            """ws-curl --env test --json '{"title":"seed"}' $APP_ORIGIN/api/events | jq -r '.[0]' """
        )
        assert out and "seed" in out.stdout and "[" not in out.stdout
        answer = rt.test_app([])
        assert answer.ok and answer.environment == "test"
        assert type(answer).from_dict(answer.to_dict()) == answer
        assert "[environment: test]" in render_test_app(answer)
        assert len(delivered) == 2
        for response in delivered:
            assert response.status == 200
            assert json.loads(response.content) == ["seed", "browser"]
        unit = ws.terminal("cd tests && ws-pytest test_app.py")
        assert unit and "1 passed" in unit.stdout, unit.stdout + unit.stderr
        get = request("GET", "/api/events")
        assert json.loads(rt.dispatch(get, environment="test").content) == [
            "seed",
            "browser",
            "unit",
        ]
        assert json.loads(
            rt.dispatch(get, environment="test", bind={"db": "fixture"}).content
        ) == ["stand-in"]
        plain = ws.terminal("ws-curl $APP_ORIGIN/api/events")
        assert json.loads(plain.stdout) == ["real"]
        write = ws.terminal("ws-curl -X POST $APP_ORIGIN/api/events")
        assert "environment live" in write.stdout
        assert live.read() == ["real"]
        assert ws.terminal("ws-env reset test --copy-live")
        live.insert("before first use")
        assert json.loads(rt.dispatch(post("scratch"), environment="test").content) == [
            "real",
            "before first use",
            "scratch",
        ]
        assert json.loads(rt.dispatch(post("live")).content) == [
            "real",
            "before first use",
            "live",
        ]
        assert json.loads(rt.dispatch(get, environment="test").content) == [
            "real",
            "before first use",
            "scratch",
        ]
        assert ws.terminal("ws-env reset test")
        assert json.loads(rt.dispatch(get, environment="test").content) == []
        assert ws.uncommitted and ws.head == first and store.sessions() == ["a"]


def test_browser_retains_its_draft_and_scope_while_the_author_keeps_editing():
    first = threading.Event()
    resume = threading.Event()
    responses = []

    def drive(spec):
        for i in range(2):
            responses.append(spec.serve("POST", "/api/edit", b"", {}))
            if i == 0:
                first.set()
                assert resume.wait(10)

    live = Rows(["real"])
    with Store(memory=True) as store, store.open("a", python=python_for(live)) as ws:
        rt = enable_apps(ws, AppsConfig(driver=Browser(drive), test_environment="test"))
        ws.files.write("app/api/edit.py", "def post(req): return 'v1'")
        ws.autocommit = False
        head = ws.head
        ws.files.write(
            "app/api/edit.py",
            """def post(req):
    db.insert('v2')
    return db.read()
""",
        )
        with ThreadPoolExecutor(1) as pool:
            run = pool.submit(rt.test_app, [])
            try:
                assert first.wait(10)
                ws.files.write("app/api/edit.py", "def post(req): return 'v3'")
                reset_environment(ws, "test")
                preview = rt.dispatch(request("POST", "/api/edit"))
                assert preview.content == b"v3"
            finally:
                resume.set()
            assert run.result().ok
        assert [json.loads(r.content) for r in responses] == [["v2"], ["v2", "v2"]]
        responses.clear()
        assert rt.test_app([]).ok
        assert [r.content for r in responses] == [b"v3", b"v3"]
        assert ws.uncommitted and ws.head == head and store.sessions() == ["a"]
        assert live.read() == ["real"]


async def test_async_browser_uses_the_configured_scope_and_allows_an_explicit_live_check():
    delivered = []

    def drive(spec):
        delivered.append(spec.serve("GET", "/api/events", b"", {}))

    with (
        Store(memory=True) as store,
        store.open("a", python=python_for(Rows(["real"]))) as ws,
    ):
        ws.files.write("app/api/events.py", EVENTS)
        rt = enable_apps(ws, AppsConfig(driver=Browser(drive), test_environment="test"))
        assert (await arun_test_app(rt, [])).environment == "test"
        assert (await arun_test_app(rt, [], environment="live")).environment == "live"
        assert [json.loads(r.content) for r in delivered] == [[], ["real"]]


def test_creator_identity_follows_transient_tool_forks_but_not_user_forks():
    contexts = []

    def hook(ctx, ws):
        contexts.append(ctx)
        return HostObject(f"{ctx.target}/{ctx.environment}", type=str)

    python = python_for(Rows(), _services_factory=hook)
    with Store(memory=True) as store, store.open("a", python=python) as ws:
        ws.files.write("app/api/events.py", EVENTS)
        rt = enable_apps(ws, AppsConfig(test_environment="test"))
        tools = Toolset(ws, apps=rt, calls="fork")
        assert "a/live" in tools.run_python("print(services)").text
        assert not tools.terminal(
            """ws-curl --env test --json '{"title":"seed"}' $APP_ORIGIN/api/events"""
        ).is_error
        assert (
            '["seed"]'
            in tools.terminal("ws-curl --env test $APP_ORIGIN/api/events").text
        )
        assert {ctx.target for ctx in contexts} == {"a"}
        assert len({ctx.scope for ctx in contexts if ctx.environment == "test"}) == 1
        assert not tools.terminal("ws-env reset test").is_error
        assert "[]" in tools.terminal("ws-curl --env test $APP_ORIGIN/api/events").text
        with (
            ws.fork("child") as child,
            environment_scope(child, "test") as other,
            environment_scope(ws, "test") as original,
        ):
            assert child.run_python("print(services)").stdout.strip() == "child/live"
            assert other is not original
            assert child.terminal("ws-env reset test")
            with environment_scope(ws, "test") as still:
                assert still is original


@pytest.mark.parametrize("readonly", [False, True])
def test_capture_includes_pending_changes_and_removals_and_releases_on_failure(
    readonly,
):
    with Store(memory=True) as store, store.open("a", python=python_for(Rows())) as ws:
        ws.files.write("removed", "old")
        head = ws.head
        ws.autocommit = False
        ws.files.remove("removed")
        ws.files.write("added", "new")
        with pytest.raises(RuntimeError, match="abort"):
            with draft_workspace(ws, "test", readonly=readonly) as draft:
                assert draft.frozen is readonly
                assert draft.environment_context.revision == draft.head
                assert draft.environment_context.target == "a"
                assert (
                    not {"ws-at", "ws-cron", "ws-wake"} & draft.runtime.commands.keys()
                )
                with store.resolve(draft.ref) as snapshot:
                    assert snapshot.files.read("added") == b"new"
                    assert not snapshot.files.fs.exists("/workspace/removed")
                if not readonly:
                    draft.files.write("added", "test")
                    draft.cache["test"] = 1
                raise RuntimeError("abort")
        assert ws.head == head and ws.uncommitted and ws.files.read("added") == b"new"
        assert "test" not in ws.cache and store.sessions() == ["a"]


def test_scope_creates_each_resource_once_and_releases_after_last_use():
    opened, closed = [], []

    def create():
        opened.append(object())
        return opened[-1]

    with Store(memory=True) as store, store.open("a", python=python_for(Rows())) as ws:
        with environment_scope(ws, "test") as old:
            with ThreadPoolExecutor(8) as pool:
                items = list(
                    pool.map(
                        lambda _: old.resource("db", create, closed.append), range(20)
                    )
                )
            assert len(opened) == 1 and all(item is opened[0] for item in items)
            reset_environment(ws, "test", copy_live=True)
            assert not closed and not old.copy_live
            with environment_scope(ws, "test") as fresh:
                assert fresh.copy_live
                assert fresh.resource("db", create, closed.append) is not opened[0]
        assert closed == opened[:1]
        with pytest.raises(RuntimeError, match="closed"):
            old.resource("db", create)
    assert opened == closed and len(closed) == 2


def test_provider_receives_own_context_and_no_root_client_or_live_resources():
    seen = []

    def trial(ctx):
        seen.append(ctx)
        return {"identity": ctx.target}

    p = PythonConfig(
        environments={"live": lambda ctx: {"db": "live"}, "test": trial},
        _services_factory=lambda ctx, ws: "root",
    )
    with Store(memory=True) as store, store.open("a", python=p) as ws:
        with draft_workspace(ws, "test") as draft:
            ctx = replace(draft.environment_context, target="b", route="POST /api/book")
            provider = select_python(p, ctx, services="child")
            with store.open("b", python=provider) as b:
                assert b.environment_context == ctx
                assert Profile.selected(b).python.host_objects == {"identity": "b"}
                assert b.runtime.python_config.host_objects == {
                    "identity": "b",
                    "services": "child",
                }
        assert seen[0].scope is seen[1].scope
        assert seen[1].caller == "a"
        assert ws.runtime.python_config.host_objects == {
            "db": "live",
            "services": "root",
        }


def test_refuse_missing_or_denied_environment_without_running_or_leaking_a_capture():
    def deny(ctx):
        raise PermissionError("denied copy")

    live = Rows()
    python = PythonConfig(environments={"live": lambda ctx: {"db": live}, "test": deny})
    with (
        Store(memory=True) as store,
        store.open("a", python=python, autocommit=False) as ws,
    ):
        ws.files.write("app/api/events.py", EVENTS)
        rt = enable_apps(ws, AppsConfig(test_environment="test"))
        with pytest.raises(ValueError, match="unknown"):
            rt.dispatch(post("wrong"), environment="missing")
        with pytest.raises(PermissionError, match="denied"):
            rt.dispatch(post("wrong"), environment="test")
        assert not ws.terminal("ws-env reset live")
        assert not ws.terminal("ws-curl --env test --env live $APP_ORIGIN/api/events")
        assert not ws.terminal("ws-curl --env missing $APP_ORIGIN/api/events")
        assert not ws.terminal("ws-curl --env test $APP_ORIGIN/api/events")
        assert not ws.terminal("ws-pytest")
        assert live.read() == [] and store.sessions() == ["a"]


def test_profile_validation_and_legacy_compatibility():
    config = {"live": lambda ctx: {}}
    with pytest.raises(ValueError, match="either"):
        PythonConfig(environments=config, host_objects={"x": 1})
    with pytest.raises(ValueError, match="live"):
        PythonConfig(environments={"test": lambda ctx: {}})
    with pytest.raises(ValueError, match="already supplies"):
        with Store(memory=True) as store:
            store.open(
                "bad",
                python=PythonConfig(
                    host_objects={"services": "conflict"},
                    _services_factory=lambda *_: None,
                ),
            )
    with Store(memory=True) as store, store.open("a") as ws:
        with pytest.raises(ValueError, match="unknown"):
            enable_apps(ws, AppsConfig(test_environment="test"))
        rt = enable_apps(ws)
        assert "ws-env" not in ws.runtime.commands
        assert not ws.terminal("ws-curl --env test $APP_ORIGIN/api/events")
        with pytest.raises(ValueError, match="unknown"):
            rt.dispatch(post("wrong"), environment="live")


def test_draft_forwards_interrupt_and_releases_worker():
    with Store(memory=True) as store, store.open("a", python=python_for(Rows())) as ws:
        with draft_workspace(ws, "test", readonly=True) as draft:
            ws.runtime.interrupt()
            assert draft.runtime.interrupts == 1
        with pytest.raises(WorkspaceError, match="closed"):
            draft.run_python("pass")
        assert not ws.runtime._linked


def test_browser_click_through_a_forked_tool_and_followup_pytest(chromium_available):
    live = Rows(["real"])
    with (
        Store(memory=True) as store,
        store.open("planner", python=python_for(live, isolation="process")) as ws,
    ):
        ws.files.write("app/api/events.py", EVENTS)
        ws.files.write(
            "app/index.html",
            """<!doctype html><button id="book">Book</button>
<output id="result"></output>
<script>
document.querySelector('#book').onclick = async () => {
  const reply = await fetch('api/events', {
    method: 'POST', body: JSON.stringify({title: 'click'})
  })
  document.querySelector('#result').textContent = (await reply.json()).join(',')
}
</script>""",
        )
        ws.files.write(
            "tests/test_calendar.py",
            "def test_calendar(): assert call('events').json == ['seed', 'click']",
        )
        app = enable_apps(ws, AppsConfig(test_environment="test"))
        tools = Toolset(ws, apps=app, calls="fork")
        assert not tools.terminal(
            """ws-curl --env test --json '{"title":"seed"}' $APP_ORIGIN/api/events"""
        ).is_error
        result = tools.test_app(
            [
                {"click": "#book"},
                {
                    "assert": "document.querySelector('#result').textContent === 'seed,click'"
                },
            ]
        )
        assert not result.is_error, result.text
        assert "[environment: test]" in result.text
        unit = tools.terminal("ws-pytest")
        assert not unit.is_error and "1 passed" in unit.text, unit.text
        assert live.read() == ["real"]


def test_selected_profile_preserves_factories_and_never_reselects_live():
    live = Rows(["live"])
    config = python_for(live)
    with Store(memory=True) as store, store.open("a", python=config) as ws:
        assert Profile.of(ws).python is config
        with draft_workspace(ws, "test") as draft:
            selected = Profile.selected(draft)
            assert not selected.python.environments
            objects = selected.python.host_objects
            assert objects["db"] is not live
            assert objects["fixture"].factory is not None
            with store.open("helper", profile=selected) as helper:
                actual = helper.runtime.python_config.host_objects
                assert actual["db"] is objects["db"]
                assert (
                    actual["fixture"].obj
                    is not draft.runtime.python_config.host_objects["fixture"].obj
                )


def test_run_takes_several_commands_on_the_same_test_data():
    live = Rows(["live"])
    cfg = python_for(live)
    both = (
        "python -c \"from host import db; db.insert('new')\" && "
        'python -c "from host import db; print(db.read())"'
    )
    with Store(memory=True) as store, store.open("a", python=cfg) as ws:
        runner = EnvironmentRunner(lambda _: Profile(python=cfg))
        runner.register(ws)
        ws.files.write("steps.sh", f"#!/bin/sh\n{both}\n")
        ws.commit()
        head = ws.head
        for command in (
            f"sh -c {shlex.quote(both)}",
            "bash steps.sh",
            f"sh <<'E'\n{both}\nE",
        ):
            result = ws.terminal(f"ws-env run --copy-live {command}")
            assert result.stdout == "['live', 'new']\n", result
        assert live.read() == ["live"]
        # its files too, and its exit code
        result = ws.terminal(
            "ws-env run sh -c 'echo x > made && cat made | tr x y; cat none'"
        )
        assert result.stdout == "y\n" and result.exit_code == 1
        assert "none" in result.stderr
        assert ws.head == head and not ws.files.fs.exists("made")
        assert store.sessions() == ["a"]
        # everything a command prints is passed on
        many = "ws-env run python -c 'for i in range(50_000): print(i)'"
        assert ws.terminal(f"{many} | wc -l").stdout.strip() == "50000"
        shown = ws.terminal(many)
        assert shown.truncated and len(shown.stdout) <= 32_000
        # a host's own check is the same
        check = runner.check("sh", "steps.sh", copy_live=True)
        result = check.runner.run(ws, check.argv, copy_live=check.copy_live)
        assert result.stdout == "['live', 'new']\n", result


def test_run_says_how_sh_is_used_and_leaves_a_host_its_own():
    usage = "ws-env: sh takes -c 'COMMANDS', a FILE of commands, or commands on stdin"
    with Store(memory=True) as store, store.open("a") as ws:
        runner = EnvironmentRunner(lambda _: Profile())
        runner.register(ws)
        ws.files.write("steps.sh", "true")
        for args in (
            "sh",
            "sh -c",
            "sh -x steps.sh",
            "sh -c true more",
            "sh steps.sh more",
            "sh -c true <<E\nin\nE",
            "bash steps.sh <<E\nin\nE",
        ):
            result = ws.terminal(f"ws-env run {args}")
            assert not result and result.stderr.strip() == usage, (args, result)
        result = ws.terminal("ws-env run bash none.sh")
        assert result.exit_code == 1 and "bash: none.sh: No such file" in result.stderr
        assert runner.run(ws, ["sh"]).exit_code == 1
        assert "sh -c" in ws.terminal("ws-env --help").stdout

        def theirs(ctx):
            ctx.stdout.write(f"theirs: {ctx.args} {ctx.stdin.read()}")

        own = EnvironmentRunner(
            lambda _: Profile(),
            configure=lambda trial: trial.runtime.register_command("sh", theirs),
        )
        assert own.run(ws, ["sh", "-c", "echo no"]).stdout == (
            "theirs: ['-c', 'echo no'] "
        )
        assert own.run(ws, ["sh"], stdin="in").stdout == "theirs: [] in"


def test_run_uses_the_real_sh_where_there_is_one(tmp_path):
    pytest.importorskip("dud")
    from nontainer.executor_dud import DudExecutor

    def real():
        return DudExecutor(backend="subprocess")

    with Store(tmp_path) as store, store.open("a") as ws:
        EnvironmentRunner(lambda _: Profile(executor_factory=real)).register(ws)
        ws.files.write("steps.sh", 'echo "$0 $1"')
        for command, out in (
            ("ws-env run sh -c 'echo a > made && cat made'", "a\n"),
            # refused by the in-process terminal
            ("ws-env run bash -e steps.sh more", "steps.sh more\n"),
        ):
            result = ws.terminal(command)
            assert result.stdout == out, (command, result)
