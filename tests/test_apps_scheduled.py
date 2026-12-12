"""Host-driven dispatch of one occurrence on a frozen app."""

import datetime
import json
import sqlite3
import time
from contextlib import closing

import pytest

from nontainer import PythonConfig, Store
from nontainer.apps import (
    AppRuntime,
    AppScheduleClock,
    AppScheduleRegistry,
    AppsConfig,
    Cron,
    Request,
    ScheduleDiscoveryError,
    request,
)

DUE = datetime.datetime(2026, 1, 2, 2, tzinfo=datetime.timezone.utc)
DAILY = """def get():
    return [{
        "id": "daily", "cron": "0 2 * * *", "tz": "UTC",
        "route": "_rollup", "late": "6h",
    }]
"""
ROLLUP = """from host import db
from datetime import date, datetime, timedelta

def post(req):
    stop = datetime.fromisoformat(req.cron.due).date()
    last = db.query("SELECT max(day) FROM daily")[0][0]
    if last:
        day = date.fromisoformat(last) + timedelta(days=1)
    else:
        first = db.query("SELECT min(day) FROM events")[0][0]
        day = date.fromisoformat(first) if first else stop - timedelta(days=1)
    while day < stop:
        key = day.isoformat()
        db.execute(
            "INSERT OR REPLACE INTO daily(day, total) "
            "SELECT ?, count(*) FROM events WHERE day = ?",
            (key, key),
        )
        day += timedelta(days=1)
    return {"ok": True}
"""


class Database:
    def __init__(self, connection):
        self.connection = connection

    def query(self, sql):
        return self.connection.execute(sql).fetchall()

    def execute(self, sql, args):
        self.connection.execute(sql, args)


def publish(store, **modules):
    with closing(store.open("author")) as ws:
        for name, source in modules.items():
            ws.files.write(f"app/api/{name}.py", source)
        ws.commit()
        pub = store.publish(ws, "automation")
    store.delete("author", min_age=0)
    return pub


def assert_private(rt):
    for name in ("_cron", "_rollup"):
        for verb in ("GET", "POST"):
            assert rt.dispatch(request(verb, f"/api/{name}")).status == 404


def test_clock_rechecks_live_reminders_after_author_deletion(tmp_path):
    with (
        closing(Store(tmp_path)) as store,
        closing(sqlite3.connect(":memory:", check_same_thread=False)) as db,
    ):
        pub = publish(
            store,
            _cron="""from host import db
def get():
    return [dict(id=name, at=at, route="_send", body=text)
            for name, at, text in db.query("SELECT * FROM reminders")]
""",
            _send="""from host import db
def post(req):
    db.execute("INSERT INTO sent VALUES (?, ?)", (req.cron.fire, req.json))
    return {"ok": True}
""",
        )
        db.executescript("""
            CREATE TABLE reminders(name, at, text);
            CREATE TABLE sent(fire, text);
        """)
        db.executemany(
            "INSERT INTO reminders VALUES (?, ?, ?)",
            [(name, DUE.isoformat(), "old") for name in ("cancel", "edit")],
        )
        registry = AppScheduleRegistry(store)
        due = DUE.timestamp()
        registry.bind("live", pub.current, now=due - 60)
        python = PythonConfig(isolation="process", host_objects={"db": Database(db)})
        config = AppsConfig(request_deadline=5)
        with (
            closing(pub.open(execute=True, python=python)) as reader,
            closing(pub.open(execute=True, python=python)) as worker,
            closing(AppScheduleClock(registry)) as clock,
        ):
            clock.watch(
                "live",
                pub.current,
                discovery=AppRuntime(reader, config, frozen=True),
                jobs=AppRuntime(worker, config, frozen=True),
            )
            assert not clock.tick(due - 60)
            assert set(registry.snapshot("live").schedules) == {"cancel", "edit"}
            # External writes send no hint between discovery and dispatch.
            db.execute("DELETE FROM reminders WHERE name = 'cancel'")
            db.execute("UPDATE reminders SET text = 'new'")
            (run,) = clock.tick(due)
            clock.drain()
            assert not clock.tick(due + 1)
            assert registry.snapshot("live").history[0].state == "ok"
            assert db.execute("SELECT * FROM sent").fetchall() == [(run.fire, "new")]
            assert not store.exists("author")


@pytest.mark.parametrize("isolation", ["none", "process"])
def test_headless_rollup(tmp_path, isolation):
    with (
        closing(Store(tmp_path)) as store,
        closing(sqlite3.connect(":memory:", check_same_thread=False)) as db,
    ):
        pub = publish(store, _cron=DAILY, _rollup=ROLLUP)
        branches = {name: store._branch_head(name) for name in store._branches()}
        assert "author" not in branches
        with closing(pub.open()) as static:
            assert not static.runtime.executes
            assert_private(AppRuntime(static, frozen=True))

        db.executescript("""
            CREATE TABLE events(day);
            INSERT INTO events VALUES ('2026-01-01'), ('2026-01-01');
            CREATE TABLE daily(day PRIMARY KEY, total);
        """)
        config = PythonConfig(
            isolation=isolation, modules=[datetime], host_objects={"db": Database(db)}
        )
        with closing(pub.open(execute=True, python=config)) as snapshot:
            assert snapshot.runtime.executes
            rt = AppRuntime(snapshot, frozen=True)
            assert_private(rt)
            (entry,) = rt.discover_schedules()
            assert entry["id"] == "daily"
            result = rt.dispatch_scheduled(
                entry["route"], id=entry["id"], due=DUE, fire="fire-1"
            )
            assert result.status == 200, result.text
            assert db.execute("SELECT * FROM daily").fetchall() == [("2026-01-01", 2)]
        assert {
            name: store._branch_head(name) for name in store._branches()
        } == branches


@pytest.fixture
def store(tmp_path):
    with closing(Store(tmp_path)) as store:
        yield store


def fire(rt, route, **kwargs):
    return rt.dispatch_scheduled(route, id="daily", due=DUE, fire="fire-1", **kwargs)


@pytest.mark.parametrize(
    "modules", [{"_cron": "def get(): return []"}, {"_helper": "pass"}]
)
def test_empty_discovery(store, modules):
    with closing(publish(store, **modules).open(execute=True)) as ws:
        assert AppRuntime(ws, frozen=True).discover_schedules() == []


def test_discovery_preserves_bad_entries_in_place(store):
    entries = [
        None,
        {"id": "bad", "route": "../escape"},
        {"id": "daily", "route": "_rollup", "cron": "0 2 * * *"},
    ]
    pub = publish(store, _cron=f"def get(): return {entries!r}", _rollup=ROLLUP)
    with closing(pub.open(execute=True)) as ws:
        rt = AppRuntime(ws, frozen=True)
        assert rt.discover_schedules(max_entries=3) == entries
        rt.validate_scheduled_route(entries[2]["route"])
        with pytest.raises(ScheduleDiscoveryError, match="exceeded"):
            rt.discover_schedules(max_entries=2)
        small = AppRuntime(ws, AppsConfig(max_response_bytes=32), frozen=True)
        with pytest.raises(ScheduleDiscoveryError):
            small.discover_schedules()


@pytest.mark.parametrize(
    "source",
    [
        "def get(): raise ValueError('broken')",
        "def get(req): return []",
        "def get(): return {'status': 200, 'body': []}",
        "def get(): return Response(body=[])",
        "def get(): return '[]'",
        "def post(req): return []",
    ],
)
def test_failed_discovery_is_distinct_from_empty(store, source):
    with closing(publish(store, _cron=source).open(execute=True)) as ws:
        with pytest.raises(ScheduleDiscoveryError):
            AppRuntime(ws, frozen=True).discover_schedules()


def test_target_validation_before_execution(store):
    pub = publish(
        store,
        _cron="def post(req): return {}",
        _helper="def get(req): return {}",
        nested="def helper():\n    def post(req): return {}",
    )
    with closing(pub.open(execute=True)) as ws:
        rt = AppRuntime(ws, frozen=True)
        for name in (
            "",
            None,
            "https://host/",
            "../_private",
            "a.b",
            "/api/a",
            "bad-name",
            "_cron",
            "_helper",
            "nested",
            "missing",
        ):
            with pytest.raises(ValueError):
                rt.validate_scheduled_route(name)
            with pytest.raises(ValueError):
                fire(rt, name)


def test_scheduled_methods_require_frozen_execution(store):
    pub = publish(store, _cron=DAILY, _rollup=ROLLUP)
    with (
        closing(pub.open()) as static,
        closing(pub.open(execute=True)) as ws,
        closing(store.open("live")) as live,
    ):
        for rt in (
            AppRuntime(static, frozen=True),
            AppRuntime(ws),
            AppRuntime(live, frozen=True),
        ):
            with pytest.raises(ValueError, match="frozen"):
                rt.discover_schedules()
            with pytest.raises(ValueError, match="frozen"):
                fire(rt, "_rollup")


def test_only_internal_dispatch_supplies_occurrence(store):
    pub = publish(
        store,
        refresh="""
def post(req):
    meta = req.cron
    return {
        "cron": [meta.id, meta.due, meta.fire] if meta else None,
        "body": req.json, "headers": req.headers, "params": req.params,
    }
""",
    )
    with closing(pub.open()) as ws:
        rt = AppRuntime(ws, frozen=True)
        body = {"cron": {"id": "fake"}, "id": 42}
        public = request(
            "POST",
            "/api/refresh",
            headers={"X-Cron": "fake"},
            body=json.dumps(body).encode(),
        )
        assert json.loads(rt.dispatch(public).text)["cron"] is None
        with pytest.raises(ValueError):
            rt.dispatch(
                Request("POST", "/api/refresh", cron=Cron("fake", "fake", "fake"))
            )
        local = DUE.astimezone(datetime.timezone(datetime.timedelta(hours=-8)))
        resp = rt.dispatch_scheduled(
            "refresh", id="daily", due=local, fire="key", body=body
        )
        assert json.loads(resp.text) == {
            "cron": ["daily", DUE.isoformat(), "key"],
            "body": body,
            "headers": {},
            "params": {},
        }
        with pytest.raises(ValueError, match="timezone"):
            rt.dispatch_scheduled(
                "refresh", id="daily", due=local.replace(tzinfo=None), fire="key"
            )


def test_scheduled_writes_and_failures(store):
    pub = publish(
        store,
        _file="def post(req): open('/workspace/error', 'w').write('x')",
        _cache="def post(req): cache['error'] = 1",
        _broken="def post(req): raise RuntimeError('broken')",
        _redirect="def post(req): return Response(status=302)",
        _conflict="def post(req): raise HttpError(409, 'conflict')",
    )
    with closing(pub.open(execute=True)) as ws:
        rt = AppRuntime(ws, frozen=True)
        for route in ("_file", "_cache", "_broken"):
            assert fire(rt, route).status == 500
        assert not ws.files.fs.exists("/workspace/error")
        assert "error" not in ws.cache
        assert fire(rt, "_redirect").status == 302
        assert fire(rt, "_conflict").status == 409


@pytest.mark.parametrize(
    ("config", "operation", "status", "diagnostic"),
    [
        (
            AppsConfig(request_timeout=0.05, request_tick_limit=1_000_000_000),
            "while True: pass",
            500,
            "timeout",
        ),
        (AppsConfig(request_tick_limit=100), "while True: pass", 500, "tick"),
        (AppsConfig(request_deadline=1.0), "time.sleep(10)", 504, "deadline"),
    ],
)
def test_job_budgets_leave_visitors_usable(
    store, config, operation, status, diagnostic
):
    pub = publish(
        store,
        _job=f"import time\ndef post(req):\n    {operation}",
        ping="def get(req): return 'ok'",
    )
    with closing(
        pub.open(python=PythonConfig(isolation="process", modules=[time]))
    ) as ws:
        visitor = AppRuntime(ws, frozen=True)
        logs = []
        jobs = AppRuntime(ws, config, frozen=True, log_sink=logs.append)
        assert fire(jobs, "_job").status == status
        assert diagnostic in "".join(logs).lower(), logs
        assert visitor.config == AppsConfig()
        assert visitor.dispatch(request("GET", "/api/ping")).text == "ok"
