"""Live service calls and isolated tests through public APIs."""

import json
from contextlib import closing
from threading import BoundedSemaphore

import pytest

from nontainer import Mount, PythonConfig, Store
from nontainer.apps import (
    AppsConfig,
    enable_apps,
    register_schedule_test,
    request,
    skill_files,
    with_services,
)
from nontainer.commons import Commons


class Bookings:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def book(self, title):
        self.rows.append(title)
        return list(self.rows)

    def read(self):
        return list(self.rows)


def test_calls_follow_new_bindings_and_current_offers_in_warm_workspace():
    live = Bookings(["live"])
    contexts = []
    peers = ["owner", "planner"]

    def select(ctx):
        contexts.append(ctx)
        if ctx.target != "owner":
            return {"private": "planner only"}
        db = (
            live
            if ctx.environment == "live"
            else ctx.scope.resource(
                ctx.target, lambda: Bookings(live.rows if ctx.scope.copy_live else [])
            )
        )
        return {"db": db}

    cfg = PythonConfig(
        isolation="process", environments={"live": select, "test": select}
    )
    with Store(memory=True) as store, store.open("owner") as owner:
        owner.files.write("shared/calendar/ABOUT.md", "Event bookings")
        offer = "shared/calendar/service.toml"
        owner.files.write(
            offer, '[service]\nroutes = ["GET /api/events","POST /api/events"]'
        )
        owner.files.write("helper.py", "prefix='meeting: '")
        owner.files.write(
            "app/api/events.py",
            """from host import db
from helper import prefix

def get(req):
    return db.read()

def post(req):
    return db.book(prefix + req.require("name"))
""",
        )
        commit = owner.commit()
        view = Commons(store, sessions=lambda: list(peers), viewer="planner")
        with (
            closing(view),
            store.open(
                "planner", mounts=view.mounts, python=with_services(cfg, view)
            ) as ws,
        ):
            view.register(ws)
            rt = enable_apps(ws, AppsConfig(test_environment="test"))
            ws.files.write(
                "app/api/events.py",
                """from host import services
def post(req):
    return services.post("cal", "/api/events", {"name":"Ada"})
""",
            )
            ws.commit()
            read = """python -c 'from host import services; print(services.get("cal", "/api/events"))'"""
            assert not ws.terminal(read)
            assert ws.terminal("ws-service use calendar --as cal")
            assert "live" in ws.terminal(read).stdout
            ctx = contexts[-1]
            assert (ctx.target, ctx.caller, ctx.revision, ctx.route) == (
                "owner",
                "planner",
                commit,
                "GET /api/events",
            )
            assert ws.terminal("ws-env reset test --copy-live")
            post = request("POST", "/api/events")
            response = rt.dispatch(post, environment="test")
            assert response.status == 200, response.text
            assert json.loads(response.text) == ["live", "meeting: Ada"]
            assert live.rows == ["live"]
            assert rt.dispatch(post).status == 200
            assert live.rows == ["live", "meeting: Ada"]
            peers.remove("owner")
            assert not ws.terminal(read)
            peers.append("owner")
            owner.files.write(offer, '[service]\nroutes = ["GET /api/events"]')
            owner.commit()
            assert rt.dispatch(post).status == 500
            assert live.rows == ["live", "meeting: Ada"]
            assert ws.terminal(read)
            assert ws.terminal("ws-service remove cal")
            assert not ws.terminal(read)


def test_simulate_draft_in_two_phases_using_one_test_scope(tmp_path):
    (tmp_path / "id").write_text("book")
    live = Bookings()
    checks = []

    def trial(ctx):
        return {"db": ctx.scope.resource("bookings", Bookings)}

    def phase(draft, discovery):
        db = draft.runtime.python_config.host_objects["db"]
        checks.append((draft.head, db, discovery))
        grants = {} if discovery else {"db": db}
        return PythonConfig(isolation="process", host_objects=grants), AppsConfig()

    cfg = PythonConfig(
        isolation="process",
        environments={"live": lambda ctx: {"db": live}, "test": trial},
    )
    with (
        Store(memory=True) as store,
        store.open(
            "draft",
            python=cfg,
            autocommit=False,
            mounts={"/settings": Mount(tmp_path, readonly=False)},
        ) as ws,
    ):
        enable_apps(ws, AppsConfig(test_environment="test"))
        register_schedule_test(ws, phase)
        head = ws.head
        ws.files.write(
            "app/api/_cron.py",
            """def get():
    with open("/settings/id") as f:
        return [{"id":f.read(),"route":"_book","at":"2030-01-02T10:00Z"}]
""",
        )
        ws.files.write(
            "app/api/_book.py",
            """from host import db
def post(req):
    with open("/settings/id") as f:
        assert req.cron.id == f.read()
    try:
        with open("/settings/id", "w") as f:
            f.write("changed")
    except PermissionError:
        pass
    return db.book(req.cron.id)
""",
        )
        cmd = "ws-app-cron test book 2030-01-02T10:00Z"
        assert ws.terminal("ws-app-cron list")
        assert not ws.terminal(cmd.replace("10:00", "10:01"))
        assert not ws.terminal(cmd.replace("test", "run"))
        for _ in range(2):
            result = ws.terminal(cmd)
            assert result, result
            a, b = checks[-2:]
            assert a[:2] == b[:2] and a[2] and not b[2]
        assert checks[-1][1].rows == ["book", "book"]
        assert (tmp_path / "id").read_text() == "book"
        assert live.rows == [] and ws.head == head and ws.uncommitted


def test_services_and_guidance_require_explicit_environment_configuration():
    for name in ["SKILL.md", "references/testing.md"]:
        plain = skill_files()[name]
        assert b"--env test" not in plain and b"--copy-live" not in plain
        guide = skill_files(AppsConfig(test_environment="trial"))[name]
        assert b"--env trial" in guide
        assert b"ws-env reset trial --copy-live" in guide
    with (
        Store(memory=True) as store,
        closing(Commons(store, sessions=[], viewer="a")) as view,
    ):
        with pytest.raises(ValueError, match="environment"):
            with_services(PythonConfig(), view)

        factories = {"live": lambda ctx: {}}
        with pytest.raises(ValueError, match="kernel-isolated"):
            with_services(
                PythonConfig(isolation="kernel", environments=factories),
                view,
                provider=PythonConfig(isolation="process", environments=factories),
            )


def test_one_off_calls_share_test_resources_without_installing_a_binding():
    live = Bookings(["live"])
    slots = BoundedSemaphore(1)
    peers = ["owner"]
    contexts = []

    def select(ctx):
        if ctx.target != "owner":
            return {}
        contexts.append(ctx)
        return {
            "db": live
            if ctx.environment == "live"
            else ctx.scope.resource("owner", Bookings)
        }

    cfg = PythonConfig(
        isolation="process", environments={"live": select, "test": select}
    )
    with (
        Store(memory=True) as store,
        store.open("owner") as owner,
        closing(Commons(store, sessions=lambda: list(peers), viewer="planner")) as view,
        store.open(
            "planner", mounts=view.mounts, python=with_services(cfg, view, slots=slots)
        ) as ws,
    ):
        owner.files.write("shared/calendar/ABOUT.md", "Event bookings")
        owner.files.write(
            "shared/calendar/service.toml",
            '[service]\nroutes = ["GET /api/events","POST /api/events"]',
        )
        owner.files.write(
            "app/api/events.py",
            """from host import db
def get(req):
    if "fail" in req.params:
        print("private output")
        raise HttpError(409, "private message")
    return {"events":db.read(), "params":req.params}
def post(req):
    return db.book(req.require("name"))
""",
        )
        commit = owner.commit()
        view.register(ws)
        assert "--env" not in ws.terminal("ws-service help").stdout
        assert not ws.terminal("ws-service call calendar GET /api/events --env test")
        enable_apps(ws, AppsConfig(test_environment="test"))
        assert "--env test" in ws.terminal("ws-service help").stdout
        ws.files.write("data/event.json", '{"name":"Ada"}')
        head = ws.head
        call = "ws-service call calendar "
        result = ws.terminal(call + "GET '/api/events?day=1&day=2'")
        assert result, result
        assert json.loads(result.stdout) == {"events": ["live"], "params": {"day": "2"}}
        assert (contexts[-1].caller, contexts[-1].revision) == ("planner", commit)
        assert ws.terminal(
            "cd data && " + call + "POST /api/events --json @event.json --env test"
        )
        assert ws.terminal(
            call + """POST /api/events --env test --json '{"name":"Ben"}'"""
        )
        result = ws.terminal(call + "GET /api/events --env test | jq .events")
        assert json.loads(result.stdout) == ["Ada", "Ben"]
        assert live.rows == ["live"]
        assert ws.head == head
        assert not ws.files.exists("ws-services.toml")
        for invalid in (
            "DELETE /api/events",
            "GET /api/_private",
            "GET https://host/api/events",
            "POST /api/events --json @/etc/passwd",
            "POST /api/events --json bad",
            "GET /api/events --env missing",
        ):
            assert not ws.terminal(call + invalid)
        with slots:
            busy = ws.terminal(call + "GET /api/events")
            assert not busy and "busy" in busy.stderr
        result = ws.terminal(call + "GET /api/events?fail=1")
        assert (
            not result
            and not result.stdout
            and "409" in result.stderr
            and "private" not in result.stderr
        ), result
        assert ws.terminal("ws-service use calendar --as cal")
        result = ws.run_python("""from host import services
try:
    services.get("cal", "/api/events?fail=1")
except services.ServiceError as exc:
    print(isinstance(exc, RuntimeError), exc.status)
""")
        assert result.stdout.strip() == "True 409", result
        help_result = ws.terminal("ws-service call --help")
        assert help_result and "display name" in help_result.stdout
        alias = ws.terminal("ws-service call cal GET /api/events")
        assert not alias and "display name" in alias.stderr
        peers.clear()
        assert not ws.terminal(call + "GET /api/events")


@pytest.mark.parametrize("name", ["trial", "test"])
def test_one_off_nested_write_uses_only_the_selected_environment(name):
    live = Bookings()
    contexts = []

    def select(ctx):
        if ctx.route:
            contexts.append(ctx)
        if ctx.target != "ledger":
            return {}
        return {
            "db": live
            if ctx.environment == "live"
            else ctx.scope.resource("ledger", Bookings)
        }

    cfg = PythonConfig(
        isolation="process",
        environments={"live": select, name: select, "private": select},
    )
    with Store(memory=True) as store:
        with store.open("ledger") as ledger:
            ledger.files.write("shared/book/ABOUT.md", "Bookings")
            ledger.files.write(
                "shared/book/service.toml", '[service]\nroutes = ["POST /api/book"]'
            )
            ledger.files.write(
                "app/api/book.py",
                'from host import db\ndef post(req): return db.book(req.require("name"))',
            )
        with (
            closing(Commons(store, viewer="board", sessions=["ledger"])) as view,
            store.open("board", mounts=view.mounts) as board,
        ):
            view.register(board)
            assert board.terminal("ws-service use book --as backend")
            board.files.write("shared/board/ABOUT.md", "Posts")
            board.files.write(
                "shared/board/service.toml", '[service]\nroutes = ["POST /api/posts"]'
            )
            board.files.write(
                "app/api/posts.py",
                """from host import services
def post(req):
    name = req.require("name")
    return services.post("backend", "/api/book", {"name":name})
""",
            )
        with (
            closing(
                Commons(store, viewer="reader", sessions=["board", "ledger"])
            ) as view,
            store.open(
                "reader", mounts=view.mounts, python=with_services(cfg, view)
            ) as ws,
        ):
            view.register(ws)
            enable_apps(ws, AppsConfig(test_environment=name))
            cmd = "ws-service call board POST /api/posts"
            body = """ --json '{"name":"Ada"}'"""
            for env in ("private", "missing", f"{name} --env live"):
                assert not ws.terminal(cmd + " --env " + env + body)
            assert not contexts
            result = ws.terminal(cmd + f" --env {name}" + body)
            assert result and json.loads(result.stdout) == ["Ada"], result
            assert [(c.caller, c.target, c.environment) for c in contexts] == [
                ("reader", "board", name),
                ("board", "ledger", name),
            ]
            assert contexts[0].scope is contexts[1].scope
            invalid = ws.terminal(cmd + f" --env {name} --json '{{}}'")
            assert not invalid and "400" in invalid.stderr and not invalid.stdout
            assert not live.rows
            assert ws.terminal(cmd + """ --json '{"name":"Ben"}'""")
            assert live.rows == ["Ben"]
        with (
            closing(Commons(store, viewer="board", sessions=["reader"])) as view,
            store.open("board", mounts=view.mounts) as board,
        ):
            view.register(board)
            assert board.terminal("ws-service consumers board --json").stdout == "[]\n"


def test_one_off_uses_current_display_name_even_when_a_local_binding_matches():
    cfg = PythonConfig(isolation="process", environments={"live": lambda ctx: {}})
    with Store(memory=True) as store:
        for provider in ("a", "b"):
            with store.open(provider) as owner:
                owner.files.write("shared/board/ABOUT.md", "Posts")
                owner.files.write(
                    "shared/board/service.toml",
                    '[service]\nroutes = ["GET /api/posts"]',
                )
                owner.files.write(
                    "app/api/posts.py", f"def get(req): return ['{provider}']"
                )
        with (
            closing(Commons(store, viewer="reader", sessions=["b"])) as view,
            store.open("reader", mounts=view.mounts) as ws,
        ):
            view.register(ws)
            assert ws.terminal("ws-service use board")
        with (
            closing(Commons(store, viewer="reader", sessions=["a", "b"])) as view,
            store.open(
                "reader", mounts=view.mounts, python=with_services(cfg, view)
            ) as ws,
        ):
            view.register(ws)
            result = ws.terminal("ws-service call board GET /api/posts")
            assert result and json.loads(result.stdout) == ["a"], result
            result = ws.run_python(
                'from host import services\nprint(services.get("board", "/api/posts"))'
            )
            assert result.stdout.strip() == "['b']", result
