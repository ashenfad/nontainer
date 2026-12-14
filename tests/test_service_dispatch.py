"""Two real process boundaries. No Commons registration or metadata parsing."""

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

from nontainer import HostObject, PythonConfig, Store
from nontainer.apps import request
from nontainer.apps._service import ServiceCalls, ServiceStub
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


class Reader:
    """Only this facade crosses into provider code."""

    def __init__(self, database):
        self._database = database

    def read(self):
        return self._database.read()


class Host:
    def __init__(self, store):
        self.store = store
        self.db = Database("provider")
        self.slots = threading.BoundedSemaphore(1)
        self.allowed = True
        self.resolutions = []
        self.opened = []
        self.snapshots = []
        self.active = None

    def resolve(self, caller, source, route):
        self.resolutions.append((caller, source, route))
        if self.allowed and (caller, source, route) == (
            "dashboard",
            SOURCE,
            "GET /api/records",
        ):
            return self.store.repo.branches["owner"]

    @contextmanager
    def open_reader(self, caller, source, commit):
        self.opened.append((caller, source, commit))
        # A whole-session snapshot could still read the owner's private
        # files. This host packages just the approved handler from that ref.
        with Store(memory=True) as isolated:
            with self.store.resolve(f"owner@{commit}") as snapshot:
                with isolated.open("api") as app:
                    app.files.write(RECORDS, snapshot.files.read(RECORDS))
                    ref = app.ref
            cfg = PythonConfig(
                isolation="process", host_objects={"db": Reader(self.db)}
            )
            with isolated.resolve(ref, python=cfg, cache=False) as reader:
                self.active = reader
                try:
                    yield reader
                finally:
                    self.active = None
                    self.snapshots.extend([weakref.ref(reader), weakref.ref(snapshot)])

    def calls(self, timeout=5, open_reader=None):
        binding = Binding(SOURCE, ("GET /api/records", "GET /api/_private"))
        return ServiceCalls(
            "dashboard",
            {"staff": binding},
            self.resolve,
            open_reader or self.open_reader,
            self.slots,
            timeout,
        )

    def dashboard(self, **kwargs):
        objects = {
            "services": HostObject(self.calls(**kwargs), stub=ServiceStub),
            "db": Database("consumer"),
            "testdb": Database("test"),
        }
        python = PythonConfig(isolation="process", host_objects=objects)
        return self.store.open("dashboard", python=python)


@pytest.fixture
def pair():
    with Store(memory=True) as store, store.open("owner") as owner:
        owner.files.write("secret.txt", "confidential")
        owner.files.write(RECORDS, READ)
        host = Host(store)
        workers = set(multiprocessing.active_children())
        yield host, owner
        assert host.active is None
        gc.collect()
        assert len(host.snapshots) == 2 * len(host.opened)
        assert all(ref() is None for ref in host.snapshots)
        assert set(multiprocessing.active_children()) <= workers
        assert host.slots.acquire(blocking=False)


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
    assert host.opened == [("dashboard", SOURCE, owner.head)] * 2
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
EXPIRED = "TimeoutError service deadline exceeded"


def test_denied_and_missing_are_distinct_from_json_values(pair):
    host, owner = pair
    with host.dashboard() as ws:
        assert call(ws, "unknown") == MISSING
        assert call(ws, path="/api/other") == MISSING
        assert call(ws, path="/api/_private") == MISSING
        assert call(ws, path="/api/records?x=1") == MISSING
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


def test_refuse_writes_forwarding_private_files_and_bad_responses(pair, caplog):
    host, owner = pair
    caplog.set_level(logging.DEBUG, logger="nontainer.apps")
    with host.dashboard() as ws:
        for action in [
            "db.write('changed')",
            "open('saved', 'w').write('changed')",
            "open('secret.txt').read()",
            "from host import services; services.get('staff', '/api/records')",
            "raise RuntimeError('confidential')",
            "raise HttpError(404, 'confidential')",
            "return Response(302, {}, {'location': '/api/records'})",
            "return 'confidential'",
            "return Response(body='NaN', headers={'content-type':'application/json'})",
            "return ['x' * (1 << 20)]",
        ]:
            owner.files.write(
                RECORDS,
                f"""def get(req):
    print("confidential")
    {action}
    return ["unexpected success"]
""",
            )
            assert call(ws) == FAILED, action
        assert host.db.read() == "provider"
    assert "confidential" not in caplog.text


def test_refuse_a_mutable_or_overprivileged_reader(pair):
    host, owner = pair

    @contextmanager
    def mutable(*_):
        yield owner

    @contextmanager
    def extra(*_):
        cfg = PythonConfig(
            isolation="process",
            host_objects={"db": Reader(host.db), "services": host.calls()},
        )
        with host.store.resolve(owner.ref, cache=False, python=cfg) as ws:
            yield ws

    for factory in (mutable, extra):
        with host.dashboard(open_reader=factory) as ws:
            assert call(ws) == DENIED
    assert not host.db.reading.is_set()


def test_reader_failure_discards_result_and_releases_capacity(pair):
    host, _ = pair

    @contextmanager
    def fails_on_close(*args):
        with host.open_reader(*args) as reader:
            yield reader
        raise OSError("private database information")

    with host.dashboard(open_reader=fails_on_close) as ws:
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
        with host.open_reader(*args) as reader:
            yield reader

    old = owner.head
    with host.dashboard(open_reader=paused) as ws, ThreadPoolExecutor() as pool:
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
    assert [commit for _, _, commit in host.opened] == [old, owner.head]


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
                assert pool.submit(call, other).result(timeout=3) == FAILED
                assert len(host.opened) == 1
            # Stopping the caller alone doesn't interrupt the provider.
            assert ws.runtime.interrupt()
            assert host.active.runtime.interrupt()
        finally:
            host.db.resume.set()
        result = pending.result(timeout=4)
        assert "cancelled" in result.error.lower()
        assert host.active is None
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
        assert host.active is None
        owner.files.write(RECORDS, READ)
        assert call(ws) == "['provider', {}, {}, 0]"

    @contextmanager
    def delayed(*args):
        with host.open_reader(*args) as reader:
            time.sleep(0.15)
            yield reader

    host.db.reading.clear()
    with host.dashboard(timeout=0.1, open_reader=delayed) as ws:
        assert call(ws) == EXPIRED
        assert not host.db.reading.is_set()
