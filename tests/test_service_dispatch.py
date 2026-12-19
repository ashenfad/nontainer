"""Real process boundaries. No Commons registration or metadata parsing."""

import gc
import json
import logging
import multiprocessing
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import NamedTuple

import pytest

from nontainer import PythonConfig, Store
from nontainer.apps import request
from nontainer.apps._service import services_object
from nontainer.apps.dispatch import AppRuntime

SOURCE = "owner:shared/staff"
RECORDS = "app/api/records.py"
READ = """
from host import db

def get(req):
    return [db.read(), req.params, req.headers, len(req.body)]
"""


class Binding(NamedTuple):
    source: str
    routes: tuple[str, ...]


class Database:
    def __init__(self, value):
        self.value = value
        self.reading = threading.Event()
        self.resume = threading.Event()
        self.resume.set()

    def read(self):
        self.reading.set()
        assert self.resume.wait(10)
        return self.value

    def write(self, value):
        self.value = value


class Target(NamedTuple):
    session: str
    commit: str
    bindings: dict[str, Binding]


class Host:
    def __init__(self, store, capacity=1):
        self.store = store
        self.db = Database("provider")
        self.databases = {"owner": self.db}
        self.capacity = capacity
        self.slots = threading.BoundedSemaphore(capacity)
        self.allowed = True
        self.resolutions = []
        self.opened = []
        self.snapshots = []
        self.active = {}
        self.bindings = {
            "dashboard": {
                "staff": Binding(SOURCE, ("GET /api/records", "GET /api/_private"))
            },
            "owner": {},
        }
        self.visible = {"dashboard": {"owner"}, "owner": set()}

    @contextmanager
    def resolve(self, caller, binding, route):
        self.resolutions.append((caller, binding.source, route))
        session = binding.source.split(":")[0]
        if not self.allowed or session not in self.visible[caller]:
            raise PermissionError
        commit = self.store.repo.branches[session]
        yield Target(session, commit, self.bindings[session].copy())

    @contextmanager
    def open_provider(self, call, child):
        self.opened.append(call)
        cfg = PythonConfig(
            isolation="process",
            host_objects={"db": self.databases[call.target], "services": child},
        )
        with self.store.resolve(
            f"{call.target}@{call.commit}", python=cfg, cache=False
        ) as ws:
            self.active[call.target] = ws
            try:
                yield ws
            finally:
                del self.active[call.target]
                self.snapshots.append(weakref.ref(ws))

    @contextmanager
    def dashboard(self, open_provider=None, **kwargs):
        obj = services_object(
            "dashboard",
            self.bindings["dashboard"],
            self.resolve,
            open_provider or self.open_provider,
            self.slots,
            interrupted=lambda: ws.runtime.interrupts,
            **kwargs,
        )
        objects = {
            "services": obj,
            "db": Database("consumer"),
            "testdb": Database("test"),
        }
        python = PythonConfig(isolation="process", host_objects=objects)
        with self.store.open("dashboard", python=python) as ws:
            yield ws

    def assert_closed(self, workers):
        assert not self.active
        gc.collect()
        assert len(self.snapshots) == len(self.opened)
        assert all(ref() is None for ref in self.snapshots)
        assert set(multiprocessing.active_children()) <= workers
        for _ in range(self.capacity):
            assert self.slots.acquire(blocking=False)


@pytest.fixture
def pair():
    with Store(memory=True) as store, store.open("owner") as owner:
        owner.files.write(RECORDS, READ)
        host = Host(store)
        workers = set(multiprocessing.active_children())
        yield host, owner
        host.assert_closed(workers)


def run(ws, code):
    result = ws.run_python("from host import services\n" + code)
    assert result.error is None, result.error
    return result.stdout.strip()


def test_authoring_lock_bind_and_credentials_stay_local(pair, caplog):
    host, owner = pair
    caplog.set_level(logging.DEBUG, logger="nontainer.apps")
    with host.dashboard() as ws:
        ws.files.write(
            "app/api/dashboard.py",
            """from host import db, services

def get(req):
    return [db.read(), services.get('staff', '/api/records', req.params)]
""",
        )
        req = request(
            "GET",
            "/api/dashboard?day=private",
            headers={"Authorization": "Bearer caller", "X-Token": "abc", "Cookie": "x"},
            body=b"data",
        )
        result = AppRuntime(ws).dispatch(req, bind={"db": "testdb"}, log=lambda _: None)
        assert result.status == 200, result.content
        assert json.loads(result.content) == [
            "test",
            ["provider", {"day": "private"}, {}, 0],
        ]
        host.db.write("live")
        assert run(ws, "print(services.get('staff', '/api/records')[0])") == "live"
    assert [(c.caller, c.source, c.commit) for c in host.opened] == [
        ("dashboard", SOURCE, owner.head)
    ] * 2
    assert "private" not in caplog.text
    assert owner.head in caplog.text


def call(ws, local="staff", path="/api/records", **params):
    return run(
        ws,
        f"""
try:
    print(services.get({local!r}, {path!r}, {params!r}))
except (LookupError, PermissionError, RuntimeError, TimeoutError) as exc:
    print(type(exc).__name__, str(exc))
""",
    )


FAILED = "RuntimeError service request failed"
DENIED = "PermissionError service unavailable"
MISSING = "LookupError unknown service or route"
EXPIRED = "TimeoutError service deadline exceeded, outcome unknown"


def test_inline_service_queries_match_app_requests_without_changing_routes(
    pair, caplog
):
    host, _ = pair
    caplog.set_level(logging.INFO, logger="nontainer.apps._service")
    path = "/api/records?day=old&day=2030-01-02&note=private+%23%3F%26&empty="
    with host.dashboard() as ws:
        assert call(ws, path=path) == call(ws, **request("GET", path).params)
        assert [c.route for c in host.opened] == ["GET /api/records"] * 2
        assert "private" not in caplog.text and "2030-01-02" not in caplog.text
        host.allowed = False
        assert call(ws, path=path) == DENIED


def test_inline_queries_reject_ambiguous_or_invalid_requests_before_resolution(pair):
    host, _ = pair
    with host.dashboard() as ws:
        for path in (
            "/api/_private?day=1",
            "https://example.org/api/records?day=1",
            "//example.org/api/records?day=1",
            "/api/%72ecords?day=1",
            "/api/records?day=1#next",
        ):
            assert call(ws, path=path) == MISSING
        assert call(ws, path="/api/records?" + "x=1&" * 2049) == FAILED
        assert call(ws, path="/api/records?x=" + "é" * 1500) == FAILED
        result = ws.run_python(
            "from host import services\n"
            "services.get('staff', '/api/records?day=1', params={'site': 'south'})"
        )
        assert "ValueError: Choose either a query string or params" in result.error
        assert not host.resolutions


def test_denied_and_missing_are_distinct_from_json_values(pair):
    host, owner = pair
    with host.dashboard() as ws:
        assert call(ws, "unknown") == MISSING
        assert call(ws, path="/api/other") == MISSING
        assert call(ws, path="/api/_private") == MISSING
        assert call(ws, path="/api/other?x=1") == MISSING
        assert call(ws, day="é" * 1500) == FAILED
        assert not host.resolutions
        host.allowed = False
        assert call(ws) == DENIED
        assert not host.opened
        host.allowed = True
        for body, expected in [
            ("[]", "[]"),
            (
                "Response(body='null', headers={'content-type':'application/json'})",
                "None",
            ),
            ("{'error':'out of stock'}", "{'error': 'out of stock'}"),
        ]:
            owner.files.write(RECORDS, f"def get(req):\n    return {body}\n")
            assert call(ws) == expected
        host.allowed = False
        assert call(ws) == DENIED
        assert len(host.opened) == 3


def test_refuse_fs_writes_unbound_forwarding_and_bad_responses(pair, caplog):
    host, owner = pair
    caplog.set_level(logging.DEBUG, logger="nontainer.apps")
    with host.dashboard() as ws:
        for status, action in [
            (500, "open('saved', 'w').write('changed')"),
            (500, "from host import services; services.get('staff', '/api/records')"),
            (500, "raise RuntimeError('confidential')"),
            (404, "raise HttpError(404, 'confidential')"),
            (302, "return Response(302, {}, {'location': '/api/records'})"),
            (None, "return 'confidential'"),
            (
                None,
                "return Response(body='NaN', headers={'content-type':'application/json'})",
            ),
            (500, "return ['x' * (1 << 20)]"),
        ]:
            owner.files.write(
                RECORDS,
                f"""def get(req):
    print("confidential")
    {action}
    return ["unexpected success"]
""",
            )
            expected = (
                f"ServiceError service request failed (HTTP {status})"
                if status
                else FAILED
            )
            assert call(ws) == expected, action
        assert host.db.read() == "provider"
    assert "confidential" not in caplog.text


def test_refuse_a_mutable_or_wrong_revision_workspace(pair):
    host, owner = pair

    @contextmanager
    def mutable(*_):
        yield owner

    @contextmanager
    def stale(call, child):
        owner.files.write(RECORDS, "def get(req): return ['wrong commit']")
        cfg = PythonConfig(isolation="process", host_objects={"services": child})
        with host.store.resolve(owner.ref, python=cfg) as ws:
            yield ws

    @contextmanager
    def missing_client(call, child):
        cfg = PythonConfig(isolation="process", host_objects={"db": host.db})
        with host.store.resolve(f"owner@{call.commit}", python=cfg) as ws:
            yield ws

    for factory in (mutable, stale, missing_client):
        with host.dashboard(open_provider=factory) as ws:
            assert call(ws) == DENIED
    assert not host.db.reading.is_set()


def test_reader_failure_discards_result_and_releases_capacity(pair):
    host, _ = pair

    @contextmanager
    def fails_on_close(*args):
        with host.open_provider(*args) as reader:
            yield reader
        raise OSError("private database information")

    with host.dashboard(open_provider=fails_on_close) as ws:
        assert call(ws) == FAILED
        assert host.db.reading.is_set()
    with host.dashboard() as ws:
        assert call(ws) == "['provider', {}, {}, 0]"


def test_call_uses_exact_authorized_commit_without_waiting_on_owner(pair):
    host, owner = pair
    start = threading.Event()
    resume = threading.Event()

    @contextmanager
    def paused(*args):
        start.set()
        assert resume.wait(10)
        with host.open_provider(*args) as reader:
            yield reader

    old = owner.head
    with host.dashboard(open_provider=paused) as ws, ThreadPoolExecutor() as pool:
        with owner.lock:
            pending = pool.submit(call, ws)
            try:
                assert start.wait(10)
                owner.files.write(RECORDS, "def get(req): return ['new']\n")
                resume.set()
                assert pending.result(timeout=5) == "['provider', {}, {}, 0]"
            finally:
                resume.set()
        assert call(ws) == "['new']"
    assert [c.commit for c in host.opened] == [old, owner.head]


def test_busy_and_cancelled_workers_release_the_reader(pair):
    host, owner = pair
    owner.files.write(
        RECORDS,
        """
def get(req):
    db.read()
    while True:
        pass
""",
    )
    host.db.resume.clear()
    with host.dashboard(timeout=15) as ws, ThreadPoolExecutor() as pool:
        code = """
try:
    services.get('staff', '/api/records')
except RuntimeError:
    pass
while True:
    pass
"""
        pending = pool.submit(ws.run_python, code)
        try:
            assert host.db.reading.wait(5)
            # A separate caller can't take a second provider slot or queue.
            with host.dashboard() as other:
                assert (
                    pool.submit(call, other).result(timeout=3)
                    == "RuntimeError service busy"
                )
                assert len(host.opened) == 1
            assert ws.runtime.interrupt()
        finally:
            host.db.resume.set()
        result = pending.result(timeout=4)
        assert "cancelled" in result.error.lower()
        assert not host.active
        owner.files.write(RECORDS, READ)
        assert call(ws) == "['provider', {}, {}, 0]"


def test_deadline_kills_provider_and_covers_admission(pair):
    host, owner = pair
    owner.files.write(
        RECORDS,
        """
import time

def get(req):
    db.read()
    time.sleep(30)
    return []
""",
    )
    with host.dashboard(timeout=1) as ws:
        start = time.monotonic()
        assert call(ws) == EXPIRED
        assert time.monotonic() - start < 6
        assert host.db.reading.is_set()
        assert not host.active
        owner.files.write(RECORDS, READ)
        assert call(ws) == "['provider', {}, {}, 0]"

    @contextmanager
    def delayed(*args):
        with host.open_provider(*args) as reader:
            time.sleep(0.15)
            yield reader

    host.db.reading.clear()
    with host.dashboard(timeout=0.1, open_provider=delayed) as ws:
        assert call(ws) == EXPIRED
        assert not host.db.reading.is_set()


STAFFING = """
from host import services

def get(req):
    try:
        first = services.get("agenda", "/api/events")
        if "again" in req.params:
            return [first, services.get("other-name", "/api/events")]
        return first
    except (RuntimeError, PermissionError) as exc:
        return {"error": str(exc)}

def post(req):
    return services.post("agenda", "/api/events", req.json, req.params)
"""

EVENTS = """
from app.api._format import label
from host import db

def get(req):
    return {"title": db.read()}

def post(req):
    db.write(label(req.json["title"]))
    return {"saved": db.read(), "params": req.params}
"""

EVENT_PATH = "app/api/events.py"


@pytest.fixture
def chain():
    with (
        Store(memory=True) as store,
        store.open("owner") as owner,
        store.open("calendar") as calendar,
    ):
        owner.files.write(RECORDS, STAFFING)
        calendar.files.write("app/api/_format.py", "def label(s): return 'Shift: ' + s")
        calendar.files.write(EVENT_PATH, EVENTS)
        host = Host(store, capacity=3)
        host.databases["calendar"] = Database("Morning")
        host.bindings["dashboard"]["staff"] = Binding(
            SOURCE, ("GET /api/records", "POST /api/records")
        )
        calendar_binding = Binding(
            "calendar:shared/events", ("GET /api/events", "POST /api/events")
        )
        host.bindings["owner"] = {
            "agenda": calendar_binding,
            "other-name": calendar_binding,
        }
        host.bindings["calendar"] = {}
        host.visible["owner"].add("calendar")
        host.visible["calendar"] = set()
        workers = set(multiprocessing.active_children())
        yield host, calendar
        host.assert_closed(workers)


def test_dashboard_staffing_calendar_use_own_bindings_and_same_test_scope(chain):
    host, _ = chain
    live = host.databases["calendar"]
    host.databases["calendar"] = Database("test")
    with host.dashboard() as ws:
        ws.files.write(
            "app/api/dashboard.py",
            """
from host import services

def post(req):
    return services.post("staff", "/api/records", req.json, req.params)
""",
        )
        assert call(ws, "agenda", "/api/events") == MISSING
        result = AppRuntime(ws).dispatch(
            request(
                "POST",
                "/api/dashboard?weekday=Monday",
                body=b'{"title":"Lunch"}',
            ),
            log=lambda _: None,
        )
        assert result.status == 200
        assert json.loads(result.content) == {
            "saved": "Shift: Lunch",
            "params": {"weekday": "Monday"},
        }
        assert live.value == "Morning"
        assert host.db.value == "provider"
        assert host.databases["calendar"].value == "Shift: Lunch"
        assert [(c.origin, c.caller, c.target) for c in host.opened] == [
            ("dashboard", "dashboard", "owner"),
            ("dashboard", "owner", "calendar"),
        ]
        assert host.opened[0].deadline == host.opened[1].deadline
        assert call(ws) == "{'title': 'Shift: Lunch'}"
        host.visible["owner"].clear()
        assert call(ws) == "{'error': 'service unavailable'}"
        assert host.opened[-1].target == "owner"


def test_provider_identity_cycles_are_distinct_from_siblings(chain):
    host, calendar = chain
    with host.dashboard() as ws:
        assert call(ws, again="true") == "[{'title': 'Morning'}, {'title': 'Morning'}]"
        host.visible["calendar"].add("owner")
        host.bindings["calendar"]["other"] = Binding(
            "owner:shared/another", ("GET /api/records",)
        )
        calendar.files.write(
            EVENT_PATH,
            """
from host import services

def get(req):
    try:
        return services.get("other", "/api/records")
    except RuntimeError as exc:
        return {"error": str(exc)}
""",
        )
        assert call(ws) == "{'error': 'service cycle'}"
        assert [c.target for c in host.opened] == [
            "owner",
            "calendar",
            "calendar",
            "owner",
            "calendar",
        ]


def test_chain_has_shared_call_budget_depth_and_nonblocking_admission(chain):
    host, _ = chain
    with host.dashboard(max_depth=1) as ws:
        assert call(ws) == "{'error': 'service call limit exceeded'}"
        assert len(host.opened) == 1
    with host.dashboard(max_calls=2) as ws:
        assert call(ws, again="true") == "{'error': 'service call limit exceeded'}"
        assert len(host.opened) == 3
        assert call(ws) == "{'title': 'Morning'}"
        with host.slots, host.slots:
            assert call(ws) == "{'error': 'service busy'}"
        assert call(ws) == "{'title': 'Morning'}"


def test_cancelling_origin_interrupts_every_descendant_and_releases_slots(chain):
    host, calendar = chain
    calendar.files.write(
        EVENT_PATH,
        """
from host import db

def get(req):
    db.read()
    while True:
        pass
""",
    )
    db = host.databases["calendar"]
    db.resume.clear()
    with host.dashboard(timeout=15) as ws, ThreadPoolExecutor() as pool:
        code = """
try:
    services.get("staff", "/api/records")
except RuntimeError:
    pass
while True:
    pass
"""
        pending = pool.submit(ws.run_python, code)
        try:
            assert db.reading.wait(5)
            assert set(host.active) == {"owner", "calendar"}
            assert ws.runtime.interrupt()
            until = time.monotonic() + 2
            while not all(w.runtime.interrupts for w in host.active.values()):
                assert time.monotonic() < until
                time.sleep(0.01)
        finally:
            # A synchronous database RPC must return before sandbox
            # cancellation can take effect. Real hosts need I/O deadlines.
            db.resume.set()
        result = pending.result(timeout=4)
        assert "cancelled" in result.error.lower()
        assert not host.active
        calendar.files.write(EVENT_PATH, EVENTS)
        assert call(ws) == "{'title': 'Morning'}"
        assert not any(t.name == "service-interrupt" for t in threading.enumerate())


def test_timeout_after_nested_write_has_unknown_outcome_and_no_retry(chain):
    host, calendar = chain
    calendar.files.write(
        EVENT_PATH,
        """
from host import db
import time

def post(req):
    db.write(db.read() + "!")
    time.sleep(30)
    return {}
""",
    )
    with host.dashboard(timeout=1.5) as ws:
        answer = run(
            ws,
            """
try:
    services.post("staff", "/api/records", {})
except TimeoutError as exc:
    print(str(exc))
""",
        )
        assert "outcome unknown" in answer
        assert host.databases["calendar"].value == "Morning!"
        assert len(host.opened) == 2
        assert not host.active
        calendar.files.write(EVENT_PATH, EVENTS)
        assert call(ws) == "{'title': 'Morning!'}"


def test_public_write_methods_use_only_the_declared_routes_and_json(pair):
    host, owner = pair
    verbs = ("post", "put", "patch", "delete")
    owner.files.write(
        RECORDS,
        "".join(
            f"def {verb}(req):\n    return [req.method, req.json, req.params]\n"
            for verb in verbs
        ),
    )
    code = "print(services.post('staff', '/api/records', {}))"
    with host.dashboard() as ws:
        assert "LookupError" in ws.run_python(code).error
    host.bindings["dashboard"]["staff"] = Binding(
        SOURCE, tuple(f"{verb.upper()} /api/records" for verb in verbs)
    )
    with host.dashboard() as ws:
        for verb in verbs:
            value = run(
                ws,
                f"print(services.{verb}('staff', '/api/records', {{'x': 1}}, {{'y': 'two'}}))",
            )
            assert value == f"['{verb.upper()}', {{'x': 1}}, {{'y': 'two'}}]"
            assert (
                run(
                    ws,
                    f"print(services.{verb}('staff', '/api/records?y=two', {{'x': 1}}))",
                )
                == value
            )
        assert (
            run(
                ws,
                """
try:
    services.post("staff", "/api/records", {"large": "x" * (1 << 20)})
except RuntimeError as exc:
    print(str(exc))
""",
            )
            == "service request failed"
        )
        assert len(host.opened) == 2 * len(verbs)
