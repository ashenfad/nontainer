"""Drive deployment schedules with explicit Unix time and a real registry."""

import time
from contextlib import closing
from datetime import UTC, datetime
from threading import Event
from types import SimpleNamespace

import pytest

from nontainer import PythonConfig, Store
from nontainer.apps import AppRuntime, AppScheduleClock, AppScheduleRegistry, AppsConfig

NINE = datetime(2026, 1, 1, 9, tzinfo=UTC).timestamp()


def reminder(name, minutes=0, **extra):
    at = datetime.fromtimestamp(NINE + minutes * 60, UTC).isoformat()
    return dict(id=name, at=at, route="_post", **extra)


class Runtime:
    def __init__(self):
        self.config = AppsConfig(request_deadline=5)
        self.interrupted = Event()
        self.workspace = SimpleNamespace(
            ref="app@v1",
            runtime=SimpleNamespace(
                interrupt=self.interrupted.set,
                python_config=PythonConfig(),
            ),
        )
        self.entries = []
        self.reads = 0
        self.during_read = lambda: None
        self.calls = []

    def _require_scheduled_runtime(self):
        pass

    def discover_schedules(self, *, max_entries):
        self.reads += 1
        entries = list(self.entries)
        self.during_read()
        return entries

    def validate_scheduled_route(self, route):
        assert route in ("_post", "_edited")

    def dispatch_scheduled(self, route, **kwargs):
        self.calls.append((route, kwargs))
        return SimpleNamespace(status=204)


@pytest.fixture
def registry():
    with Store(memory=True) as store:
        yield AppScheduleRegistry(store)


@pytest.fixture
def app(registry):
    registry.bind("d", "v1", now=NINE)
    read, jobs = Runtime(), Runtime()
    with closing(AppScheduleClock(registry)) as clock:
        clock.watch("d", "v1", discovery=read, jobs=jobs)
        yield clock, read, jobs


def test_watch_rejects_mixed_revisions(app):
    clock, read, jobs = app
    jobs.workspace.ref = "app@v2"
    with pytest.raises(ValueError, match="same frozen revision"):
        clock.watch("d", "v2", discovery=read, jobs=jobs)


def test_one_read_per_due_batch_without_hint(app):
    clock, read, jobs = app
    read.entries = [reminder(name, 2) for name in ("move", "cancel", "edit", "same")]
    assert not clock.tick(NINE)
    read.entries = [
        reminder("move", 1),  # still due, but a different occurrence
        dict(reminder("edit", 2, body=42), route="_edited"),
        reminder("same", 2),
    ]
    assert not clock.tick(NINE + 60)
    runs = clock.tick(NINE + 120)
    clock.drain()
    assert read.reads == 2
    assert {r.id for r in runs} == {"edit", "same"}
    edited = next(data for route, data in jobs.calls if route == "_edited")
    assert edited["body"] == 42
    assert edited["due"].timestamp() == NINE + 120
    assert [r.id for r in clock.tick(NINE + 121)] == ["move"]
    clock.drain()
    assert not clock.tick(NINE + 122)
    assert read.reads == 3  # settled one-shots don't force another read


def test_lost_hint_short_window_and_delayed_digest(app, registry):
    clock, read, jobs = app
    clock.tick(NINE)
    read.entries = [reminder("alert", 1, late="1m")]
    assert not clock.tick(NINE + 299)
    assert not clock.tick(NINE + 300)
    assert registry.snapshot("d").history[0].state == "missed"
    read.entries.append(dict(id="digest", cron="0 9 * * *", route="_post"))
    assert not clock.tick(NINE + 1800)
    assert [r.id for r in clock.tick(NINE + 86400)] == ["digest"]


def test_coalesced_scoped_hints_and_change_during_discovery(app, registry):
    clock, read, jobs = app
    other = Runtime()
    registry.bind("other", "v1", now=NINE)
    clock.watch("other", "v1", discovery=other, jobs=Runtime())
    clock.tick(NINE)
    hint = clock.hint("d")
    for _ in range(50):
        hint.changed()
    read.entries = [reminder("obsolete")]

    def edit():
        read.entries = [reminder("new")]
        hint.changed()

    read.during_read = edit
    assert not clock.tick(NINE + 1)
    assert read.reads == 2
    read.during_read = lambda: None
    assert [r.id for r in clock.tick(NINE + 2)] == ["new"]
    assert other.reads == 1
    assert read.reads == 3


def test_failed_read_and_version_change_during_discovery(app, registry):
    clock, read, jobs = app
    read.entries = [reminder("a", 1)]
    clock.tick(NINE)

    def fail():
        raise RuntimeError("offline")

    read.during_read = fail
    assert not clock.tick(NINE + 60)
    assert registry.snapshot("d").discovery_error == "offline"
    read.during_read = lambda: registry.bind("d", "v2", now=NINE + 61)
    assert not clock.tick(NINE + 61)
    assert not clock.tick(NINE + 62)
    assert not jobs.calls
    assert registry.snapshot("d").version == "v2"


def test_restart_holds_and_reenable(app, registry):
    clock, read, jobs = app
    read.entries = [dict(id="digest", cron="* * * * *", route="_post")]
    clock.tick(NINE)
    clock.close()
    with closing(AppScheduleClock(registry)) as restarted:
        restarted.watch("d", "v1", discovery=read, jobs=jobs)
        registry.set_hold("d", "digest", "maintenance")
        assert not restarted.tick(NINE + 61)
        registry.set_hold("d", "digest", None)
        assert restarted.tick(NINE + 62)[0].due == NINE + 60
        restarted.drain()
        registry.bind("d", "v1", now=NINE + 63, enabled=False)
        registry.bind("d", "v1", now=NINE + 123)
        assert not restarted.tick(NINE + 124)
        assert restarted.tick(NINE + 181)[0].due == NINE + 180


def test_crash_never_steals_or_replays_a_claim(app, registry):
    clock, read, jobs = app
    read.entries = [reminder("a")]
    view = registry.reconcile(
        registry.snapshot("d"),
        read.entries,
        validate_route=jobs.validate_scheduled_route,
        now=NINE,
    )
    orphan = registry.admit(view, "a", NINE, now=NINE)
    assert not clock.tick(NINE + 2 * 86400)
    assert registry.snapshot("d").running["a"] == orphan
    # Only after independently confirming the owner cannot dispatch again.
    assert registry.finish(orphan, "unknown", now=NINE + 2 * 86400)
    assert not clock.tick(NINE + 3 * 86400)
    assert registry.snapshot("d").history[0].state == "unknown"


def test_no_admission_queue_and_overlaps_at_capacity(registry):
    registry.bind("d", "v1", now=NINE)
    read, jobs = Runtime(), Runtime()
    entered = Event()

    def block(*args, **kwargs):
        entered.set()
        jobs.interrupted.wait(5)
        return SimpleNamespace(status=500)

    jobs.dispatch_scheduled = block
    read.entries = [dict(id="slow", cron="* * * * *", route="_post")]
    with closing(AppScheduleClock(registry, max_workers=1)) as clock:
        clock.watch("d", "v1", discovery=read, jobs=jobs)
        clock.tick(NINE)
        clock.tick(NINE + 60)
        assert entered.wait(2)
        read.entries.append(reminder("other", 2))
        assert not clock.tick(NINE + 120)
        view = registry.snapshot("d")
        assert set(view.running) == {"slow"}
        assert view.history[0].state == "overlap"
        registry.bind("d", "v1", now=NINE + 121, enabled=False)
        clock.tick(NINE + 121)
        assert jobs.interrupted.is_set()
        clock.drain()
        assert registry.snapshot("d").history[0].state == "cancelled"


class Ledger:
    def __init__(self):
        self.writes = []
        self.entered = Event()

    def write(self, fire, due):
        self.writes.append((fire, due))
        self.entered.set()


@pytest.mark.parametrize("cancel", [False, True])
def test_headless_job_signals_change_then_stops(tmp_path, cancel):
    ledger = Ledger()
    with closing(Store(tmp_path)) as store:
        with closing(store.open("author")) as ws:
            ws.files.write("app/api/_cron.py", f"def get(): return {[reminder('a')]!r}")
            ws.files.write(
                "app/api/_post.py",
                """from host import ledger, cron
import time

def post(req):
    ledger.write(req.cron.fire, req.cron.due)
    cron.changed()
    while True:
        time.sleep(0.03)
""",
            )
            ws.commit()
            publication = store.publish(ws, "private")
        store.delete("author", min_age=0)
        branches = set(store._branches())
        registry = AppScheduleRegistry(store)
        version = publication.current
        registry.bind("d", version, now=NINE)
        clock = AppScheduleClock(registry)
        grants = PythonConfig(
            isolation="process",
            modules=[time],
            host_objects={"ledger": ledger, "cron": clock.hint("d")},
        )
        with (
            closing(
                publication.open(execute=True, python=PythonConfig(isolation="process"))
            ) as read,
            closing(publication.open(execute=True, python=grants)) as jobs,
            closing(clock),
        ):
            discovery = AppRuntime(read, AppsConfig(request_deadline=3), frozen=True)
            # Warm the jobs worker separately from discovery. A cold start
            # must not consume the POST deadline before the ledger write.
            warm = AppRuntime(jobs, AppsConfig(request_deadline=5), frozen=True)
            assert warm.discover_schedules() == [reminder("a")]
            posts = AppRuntime(jobs, AppsConfig(request_deadline=1), frozen=True)
            with pytest.raises(ValueError, match="deadline"):
                clock.watch(
                    "d", version, discovery=AppRuntime(read, frozen=True), jobs=posts
                )
            with pytest.raises(ValueError, match="host.cron"):
                clock.watch("d", version, discovery=posts, jobs=discovery)
            clock.watch("d", version, discovery=discovery, jobs=posts)
            (run,) = clock.tick(NINE)
            if cancel:
                assert ledger.entered.wait(3)
                registry.bind("d", version, now=NINE + 1, enabled=False)
                clock.tick(NINE + 1)
            clock.drain()
            assert ledger.writes == [(run.fire, "2026-01-01T09:00:00+00:00")]
            view = registry.snapshot("d")
            if cancel:
                assert view.history[0].state == "cancelled"
                clock.unwatch("d")
                return
            assert view.history[0].state == "failed"
            assert view.history[0].error == "HTTP 504"
            assert not clock.tick(NINE + 1)
            assert registry.snapshot("d").generation == view.generation + 1
            assert set(store._branches()) == branches


def test_disable_before_worker_start_skips_post(app, registry, monkeypatch):
    clock, read, jobs = app
    read.entries = [reminder("a"), reminder("b")]
    admit = registry.admit

    def disable(*args, **kwargs):
        run = admit(*args, **kwargs)
        registry.bind("d", "v1", now=NINE, enabled=False)
        return run

    monkeypatch.setattr(registry, "admit", disable)
    assert len(clock.tick(NINE)) == 1
    clock.close()
    assert not jobs.calls
    assert registry.snapshot("d").history[0].state == "cancelled"
    with pytest.raises(RuntimeError, match="closed"):
        clock.tick(NINE)


def test_elapsed_clock_restarts_and_resumes_on_original_grid(registry):
    reg = AppScheduleRegistry(registry.store, min_interval=10)
    reg.bind("d", "v1", now=NINE)
    read, jobs = Runtime(), Runtime()
    read.entries = [dict(id="pulse", every="10s", route="_post")]
    with closing(AppScheduleClock(reg)) as clock:
        clock.watch("d", "v1", discovery=read, jobs=jobs)
        assert not clock.tick(NINE)
        assert not clock.tick(NINE + 9.999)
        assert clock.tick(NINE + 10)[0].due == NINE + 10
        clock.drain()
    with closing(AppScheduleClock(reg)) as clock:
        clock.watch("d", "v1", discovery=read, jobs=jobs)
        (run,) = clock.tick(NINE + 45)
        assert run.due == NINE + 40 and run.coalesced == 2
        clock.drain()
        assert not clock.tick(NINE + 45)
        reg.bind("d", "v1", now=NINE + 46, enabled=False)
        reg.bind("d", "v1", now=NINE + 74)
        assert not clock.tick(NINE + 74)
        assert clock.tick(NINE + 80)[0].coalesced == 0
        clock.drain()
        assert [kw["due"].timestamp() - NINE for _, kw in jobs.calls] == [10, 40, 80]


def test_host_discovery_with_local_jobs(registry):
    jobs = Runtime()
    registry.bind("d", "v1", now=NINE)
    with closing(AppScheduleClock(registry)) as clock:
        clock.watch("d", "v1", discovery=lambda: [reminder("a")], jobs=jobs)
        (run,) = clock.tick(NINE)
        clock.drain()
        assert jobs.calls[0][1]["fire"] == run.fire
        assert registry.snapshot("d").history[0].state == "ok"
