"""Disposable commands use only the target profile approved by the host."""

import json
from contextlib import closing

import pytest

from nontainer import EnvironmentRunner, Mount, Profile, PythonConfig, Store
from nontainer.adapters.tools import Toolset
from nontainer.apps import AppsConfig, enable_apps, with_services
from nontainer.commons import Commons


def test_pending_draft_exact_sources_and_stdin():
    seen = []

    def profile(ctx):
        seen.append((ctx.caller, ctx.target, ctx.revision))
        if ctx.target in ("author", "shop"):
            return Profile(root="/project")

    with (
        Store(memory=True) as store,
        store.open("author", root="/project", autocommit=False) as ws,
        store.open("shop", root="/project") as shop,
    ):
        store.open("other", root="/project").close()
        shop.files.write("value", "old")
        old = shop.commit()
        shop.files.write("value", "new")
        shop.commit()
        ws.files.write("value", "committed")
        ws.commit()
        ws.files.write("value", "draft")
        ws.files.write("tests/probe.py", "print(open('value').read())")
        head = ws.head
        before = store.sessions()
        runner = EnvironmentRunner(profile)
        runner.register(ws)
        assert ws.terminal("ws-env run cat value").stdout == "draft"
        assert ws.terminal("ws-env run --from author cat value").stdout == "committed"
        assert ws.terminal("cd tests && ws-env run pwd").stdout.strip() == "/project"
        assert (
            ws.terminal(
                "cat tests/probe.py | ws-env run --from shop -- python -"
            ).stdout
            == "new\n"
        )
        assert seen[-1] == ("author", "shop", shop.head)
        assert (
            ws.terminal(f"ws-env run --from shop@{old[:7]} cat value").stdout == "old"
        )
        assert seen[-1] == ("author", "shop", old)
        assert ws.terminal("ws-env run --from shop rm value")
        assert not ws.terminal("ws-env run --from shop false")
        assert not ws.terminal("ws-env run --from other ls")
        for arg in (
            "",
            "--copy-live",
            "--from",
            "--unknown ls",
            "--from absent ls",
            "--from shop@bad ls",
            f"--from shop@{old}:/value cat value",
        ):
            assert not ws.terminal("ws-env run " + arg)
        assert store.sessions() == before
        assert ws.head == head and ws.uncommitted
        assert ws.files.read("value") == b"draft"
        assert shop.files.read("value") == b"new"


def test_tool_fork_and_grants():
    with Store(memory=True) as store, store.open("a") as ws:
        ws.runtime.env["SECRET"] = "hidden"
        ws.files.write("file", "original")
        ws.commit()
        tools = Toolset(ws, calls="fork", schedules=False)
        runner = EnvironmentRunner(
            lambda ctx: Profile(variables={"TARGET": ctx.target})
        )
        runner.register(ws)
        answer = tools.terminal("""ws-env run python -c 'print(open("file").read())'""")
        assert not answer.is_error and "original" in answer.text
        assert (
            runner.run(ws, ["echo", "it's $SECRET; echo leaked"]).stdout
            == "it's $SECRET; echo leaked\n"
        )
        assert runner.run(ws, ["python", "-c", 'print("hi")']).stdout == "hi\n"
        for cmd in ("ws-env", "ws-git", "ws-sessions", "ws-cron", "ws-wake", "ws-gh"):
            assert ws.terminal(f"ws-env run {cmd} --help").exit_code == 127
        with ws.fork("child") as child:
            assert "ws-env" not in child.runtime.commands


class Rows:
    def __init__(self, values=()):
        self.values = list(values)

    def add(self, value):
        self.values.append(value)
        return self.values

    def read(self):
        return self.values


@pytest.mark.parametrize("reset_first", [True, False])
def test_run_never_touches_live_or_persistent_test_data(reset_first):
    live = Rows(["live"])
    closed = []

    def test(ctx):
        return {
            "db": ctx.scope.resource(
                ctx.target,
                lambda: Rows(live.read() if ctx.scope.copy_live else []),
                closed.append,
            )
        }

    cfg = PythonConfig(environments={"live": lambda _: {"db": live}, "test": test})
    runner = EnvironmentRunner(lambda ctx: Profile(python=cfg), configure=enable_apps)
    with Store(memory=True) as store, store.open("a", python=cfg) as ws:
        if reset_first:
            enable_apps(ws, AppsConfig(test_environment="test"))
            assert "ws-env" not in ws.runtime.in_place_commands
        runner.register(ws)
        if not reset_first:
            enable_apps(ws, AppsConfig(test_environment="test"))
        ws.files.write(
            "app/api/data.py",
            "from host import db\ndef get(req): return db.read()\ndef post(req): return db.add('new')",
        )
        ws.files.write(
            "tests/test_data.py",
            "from host import db\ndef test_app():\n    db.add('x')\n    assert call('data').json == ['x']",
        )
        ws.commit()
        assert ws.terminal("ws-env reset test --copy-live")
        assert json.loads(
            ws.terminal(
                "ws-curl --env test -X POST $APP_ORIGIN/api/data"
            ).stdout.splitlines()[-1]
        ) == ["live", "new"]
        assert ws.terminal("ws-env run ws-pytest -q")
        refused = ws.terminal(
            "ws-env run ws-curl --env live -X POST $APP_ORIGIN/api/data"
        )
        assert not refused and "cannot switch" in refused.stderr
        assert json.loads(
            ws.terminal("ws-env run ws-curl -X POST $APP_ORIGIN/api/data").stdout
        ) == ["new"]
        assert json.loads(
            ws.terminal(
                "ws-env run --copy-live ws-curl -X POST $APP_ORIGIN/api/data"
            ).stdout.splitlines()[-1]
        ) == ["live", "new"]
        assert (
            ws.terminal(
                "ws-env run python -c 'from host import db; print(db.read())'"
            ).stdout
            == "[]\n"
        )
        assert not ws.terminal(
            "ws-env run python -c 'from host import db; db.add(1); assert False'"
        )
        assert len(closed) == 6
        assert live.read() == ["live"]
        assert json.loads(
            ws.terminal("ws-curl --env test $APP_ORIGIN/api/data").stdout.splitlines()[
                -1
            ]
        ) == ["live", "new"]
        with ws.fork("child") as child:
            assert child.terminal("ws-env reset test")
            assert not child.terminal("ws-env run echo no")


def test_service_calls_share_disposable_scope_across_project_boundary():
    live = Rows(["real"])
    seen = []

    def select(ctx):
        seen.append(ctx)
        if ctx.target == "planner":
            return {}
        assert ctx.environment == "test"
        return {
            "db": ctx.scope.resource(
                ctx.target, lambda: Rows(live.read() if ctx.scope.copy_live else [])
            )
        }

    cfg = PythonConfig(
        isolation="process", environments={"live": select, "test": select}
    )
    with (
        Store(memory=True) as store,
        store.open("calendar") as calendar,
        store.open("auditor") as auditor,
        closing(
            Commons(store, sessions=["planner", "calendar"], viewer="planner")
        ) as view,
        store.open("planner", mounts=view.mounts) as planner,
    ):
        calendar.files.write("shared/events/ABOUT.md", "Events")
        calendar.files.write(
            "shared/events/service.toml",
            '[service]\nroutes = ["POST /api/events","GET /api/events"]',
        )
        calendar.files.write(
            "app/api/events.py",
            "from host import db\ndef post(req): return db.add('temp')\ndef get(req): return db.read()",
        )
        calendar.commit()
        view.register(planner)
        assert planner.terminal("ws-service use events")
        planner.files.write(
            "probe.py",
            """from host import services
services.post("events","/api/events",{})
print(services.get("events","/api/events"))
""",
        )
        planner.commit()
        runner = EnvironmentRunner(
            lambda ctx: (
                Profile(python=with_services(cfg, view))
                if ctx.target == "planner"
                else None
            )
        )
        runner.register(auditor)
        for option, expected in [("--copy-live", ["real", "temp"]), ("", ["temp"])]:
            seen.clear()
            out = auditor.terminal(
                f"ws-env run --from planner {option} python probe.py"
            )
            assert out and str(expected) in out.stdout, out
            assert [(c.target, c.caller) for c in seen] == [
                ("planner", "auditor"),
                ("calendar", "planner"),
                ("calendar", "planner"),
            ]
            assert len({id(c.scope) for c in seen}) == 1
        assert live.read() == ["real"]


def test_setup_failure_cleans_up():
    released = []

    def profile(ctx):
        ctx.scope.resource("connection", lambda: "connection", released.append)
        return Profile()

    def configure(ws):
        raise RuntimeError("setup failed")

    runner = EnvironmentRunner(profile, configure=configure)
    with Store(memory=True) as store, store.open("a") as ws:
        ws.files.write("draft", "pending")
        with pytest.raises(RuntimeError, match="setup failed"):
            runner.run(ws, ["true"])
        assert store.sessions() == ["a"]
        assert released == ["connection"]


def test_dud_input(tmp_path):
    pytest.importorskip("dud")
    from nontainer.executor_dud import DudExecutor

    with (
        Store(tmp_path) as store,
        store.open(
            "a", executor_factory=lambda: DudExecutor(backend="subprocess")
        ) as ws,
    ):
        EnvironmentRunner(lambda ctx: Profile()).register(ws)
        result = ws.terminal("echo 'print(6*7)' | ws-env run python -")
        assert result and result.stdout.strip() == "42", result
        assert (
            ws.terminal("printf 'one\\ntwo\\n' | ws-env run cat").stdout == "one\ntwo\n"
        )
        redirected = ws.terminal("echo hi > input.txt && ws-env run cat < input.txt")
        assert redirected and redirected.stdout == "hi\n", redirected


def test_cache_copy_mounts_and_profile_are_explicit(tmp_path):
    (tmp_path / "input").write_text("fixture")
    profile = Profile(mounts={"/workspace/fixtures": Mount(tmp_path, readonly=False)})
    with Store(memory=True) as store, store.open("a") as ws:
        ws.cache["n"] = 42
        ws.commit()
        runner = EnvironmentRunner(lambda ctx: profile)
        before = ws.ref
        result = runner.run(
            ws,
            [
                "python",
                "-c",
                """print(cache["n"])
cache["n"] = 77
print(open("fixtures/input").read())
open("fixtures/input", "w").write("bad")
""",
            ],
        )
        assert not result and "42" in result.stdout and "fixture" in result.stdout
        assert ws.ref == before and ws.cache["n"] == 42
        assert (tmp_path / "input").read_text() == "fixture"
        assert not profile.mounts["/workspace/fixtures"].readonly
        assert store.sessions() == ["a"]


def test_python_guidance_follows_authoring_grants():
    def descriptions(ws, **kwargs):
        return {
            t.name: t.description
            for t in Toolset(ws, schedules=False, **kwargs).tools()
        }

    cfg = PythonConfig(environments={"live": lambda _: {}, "preview": lambda _: {}})
    with Store(memory=True) as store, store.open("author", python=cfg) as ws:
        assert "ws-env" not in descriptions(ws)["run_python"]
        enable_apps(ws, AppsConfig(test_environment="preview"))
        for text in (
            descriptions(ws)["terminal"],
            descriptions(ws)["run_python"],
            ws.terminal("ws-env reset preview").stdout,
            ws.terminal("ws-env --help").stdout,
        ):
            assert "uses live data" in text and "host.call" in text
            assert "ws-curl --env preview" in text
            assert "ws-env run" not in text

        runner = EnvironmentRunner(lambda _: Profile(python=cfg), environment="preview")
        runner.register(ws)
        split = descriptions(ws)
        receipt = ws.terminal("ws-env reset preview --copy-live").stdout
        assert "copy live data on first use" in receipt and "run_python" in receipt
        for text in (
            receipt,
            split["terminal"],
            split["run_python"],
            descriptions(ws, tools="terminal")["terminal"],
        ):
            assert "ws-env run python -" in text
            assert "does not switch Python" in text
        with ws.fork("child") as child:
            assert "ws-env run" not in descriptions(child)["terminal"]


def test_reset_does_not_redirect_python_or_handler_calls():
    live = Rows()
    cfg = PythonConfig(
        environments={
            "live": lambda _: {"db": live},
            "test": lambda ctx: {"db": ctx.scope.resource(ctx.target, Rows)},
        }
    )
    with Store(memory=True) as store, store.open("author", python=cfg) as ws:
        enable_apps(ws, AppsConfig(test_environment="test"))
        EnvironmentRunner(
            lambda _: Profile(python=cfg), configure=enable_apps
        ).register(ws)
        ws.files.write(
            "app/api/data.py",
            "from host import db\ndef post(req): return db.add(req.json['label'])",
        )
        ws.commit()

        def probe(label):
            return f"""from host import call
print(call('data', 'POST', json={{'label': '{label}'}}).json)"""

        out = ws.terminal(
            "ws-env reset test && python - <<'PY'\n" + probe("shell") + "\nPY"
        )
        assert out and "uses live data" in out.stdout
        assert ws.run_python(probe("tool")).stdout.strip() == "['shell', 'tool']"
        scratch = ws.terminal(
            "ws-env run python - <<'PY'\n" + probe("scratch") + "\nPY"
        )
        assert scratch.stdout.strip() == "['scratch']"
        assert live.read() == ["shell", "tool"]


@pytest.mark.parametrize("isolation", ["process", "none"])
def test_disposable_command_from_python_sees_pending_writes(isolation):
    cfg = PythonConfig(isolation=isolation, subprocess=True)
    with Store(memory=True) as store, store.open("parent", python=cfg) as ws:
        runner = EnvironmentRunner(lambda ctx: Profile())
        runner.register(ws)
        result = ws.run_python("""import subprocess
with open('current', 'w') as f:
    f.write('draft')
print(subprocess.check_output(['ws-env', 'run', 'cat', 'current'], text=True))
""")
        assert not result.error and result.stdout == "draft\n", result
        assert store.sessions() == ["parent"]


def test_grants_are_explicit_and_the_host_can_deny_copying():
    with Store(memory=True) as store, store.open("a") as ws:
        with pytest.raises(ValueError, match="non-live"):
            EnvironmentRunner(lambda _: Profile(), environment="live")
        runner = EnvironmentRunner(
            lambda ctx: None if ctx.scope.copy_live else Profile()
        )
        runner.register(ws)
        with pytest.raises(ValueError, match="already registered"):
            runner.register(ws)
        for invalid in ("ls", [], [""], ["cat", 3], ["ls", "file\0"]):
            with pytest.raises(ValueError, match="Expected a command"):
                runner.run(ws, invalid)
        assert "ws-env run" in ws.terminal("ws-env --help").stdout
        assert "unavailable" in ws.terminal("ws-env run --copy-live pwd").stderr
        assert ws.terminal("ws-env run pwd")
        assert store.sessions() == ["a"]
