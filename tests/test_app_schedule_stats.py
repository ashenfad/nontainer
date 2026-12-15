"""Schedule diagnostics beyond the shared history window."""

from concurrent.futures import Future
from contextlib import closing

import pytest

from nontainer import Store
from nontainer.apps import AppScheduleClock, AppScheduleRegistry, AppScheduleResult

START = 1800000000
ROWS = [dict(id=name, every="1m", route="_tick") for name in ("quiet", "busy")]


def reconcile(reg, rows=ROWS):
    view = reg.bind("app", "v1", now=START)
    return reg.reconcile(view, rows, validate_route=lambda _: None, now=START)


def test_settlement_stats_survive_eviction_and_restart_without_retaining_removed_ids(
    tmp_path,
):
    with Store(tmp_path) as store:
        reg = AppScheduleRegistry(store, history=1)
        view = reconcile(reg)
        for i in (1, 2):
            due = START + 60 * i
            run = reg.admit(view, "quiet", due, now=due + 3, waited=2)
            assert reg.finish(run, "failed", now=due + 4, error="no", duration=62)
            assert not reg.finish(run, "failed", now=due + 4)
        busy = reg.admit(view, "busy", START + 180, now=START + 180)
        assert not reg.admit(view, "busy", START + 240, now=START + 240)
        reg.finish(busy, "ok", now=START + 241)
    with Store(tmp_path) as store:
        reg = AppScheduleRegistry(store, history=1)
        view = reg.snapshot("app")
        assert view.claim_bytes > 2
        assert [r.id for r in view.history] == ["busy"]
        stats = view.stats["quiet"]
        assert (
            stats.runs
            == stats.failures
            == stats.consecutive_failures
            == stats.overruns
            == 2
        )
        assert stats.last.error == "no"
        assert (stats.last_duration, stats.last_lag, stats.last_wait) == (62, 3, 2)
        assert view.stats["busy"].coalesced == 2
        assert view.stats["busy"].overlaps == 1
        run = reg.admit(view, "quiet", START + 300, now=START + 300)
        reg.finish(run, "ok", now=START + 301)
        assert reg.snapshot("app").stats["quiet"].consecutive_failures == 0
        removed = reconcile(reg, [])
        assert not removed.stats and removed.claims


@pytest.mark.parametrize("workers", [1, 2])
def test_watch_retries_and_capacity_wait_have_separate_lifetimes(workers):
    with Store(memory=True) as store:
        reg = AppScheduleRegistry(store)
        reg.bind("app", "v1", now=START)
        attempts = []

        def read():
            attempts.append(True)
            if len(attempts) in (1, 2, 5, 6):
                raise RuntimeError("offline")
            return ROWS

        def submit(run):
            f = Future()
            f.set_result(AppScheduleResult("ok"))
            return f

        with closing(
            AppScheduleClock(
                reg, submit=submit, max_workers=1, discovery_workers=workers
            )
        ) as clock:
            clock.watch("app", "v1", discovery=read, validate_route=lambda _: None)
            for offset in (0, 1, 2):
                clock.tick(START + offset)
            stats = clock.discovery_stats("app")
            assert stats.reads == stats.failures == stats.consecutive_failures == 2
            assert stats.retries == 1 and stats.retry_at == START + 3
            clock.tick(START + 3)
            stats = clock.discovery_stats("app")
            assert stats.reads == 3 and stats.retries == 2 and stats.last_duration >= 0
            assert stats.consecutive_failures == 0 and stats.retry_at is None
            clock.tick(START + 63)
            assert clock.deferred(reg.snapshot("app"))["busy"].since == START + 63
            # Two failed reads must not reset the pending occurrence's wait.
            for offset in (64, 65):
                assert not clock.tick(START + offset)
                view = reg.snapshot("app")
                assert view.discovery_error and not clock.deferred(view)
            (run,) = clock.tick(START + 67)
            assert run.waited == 4 and reg.snapshot("app").stats["busy"].last_wait == 4
            clock.drain()
            clock.unwatch("app")
            assert clock.discovery_stats("app") is None
