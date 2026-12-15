"""Live service calls and isolated tests through public APIs."""

import json
from contextlib import closing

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
