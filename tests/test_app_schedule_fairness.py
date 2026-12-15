"""Fair turns, bounded work and fresh discovery with host-owned workers."""

from concurrent.futures import Future
from contextlib import closing
from threading import Event

import pytest

from nontainer import Store
from nontainer.apps import AppScheduleClock, AppScheduleRegistry, AppScheduleResult

START = 1_800_000_000
ROW = dict(id="job", every="1m", route="_work")


@pytest.fixture
def registry():
    with Store(memory=True) as store:
        yield AppScheduleRegistry(store)


def completed(run):
    future = Future()
    future.set_result(AppScheduleResult("ok"))
    return future


def attach(clock, name, read, version="v1"):
    clock.registry.bind(name, version, now=START)
    clock.watch(name, version, discovery=read, validate_route=lambda _: None)


@pytest.mark.parametrize(
    "option", ["max_discoveries", "max_admissions", "discovery_workers"]
)
@pytest.mark.parametrize("bad", [0, -1, True, 1.5])
def test_positive_limits(registry, option, bad):
    with pytest.raises(ValueError, match=option):
        AppScheduleClock(registry, **{option: bad})


@pytest.mark.parametrize("workers", [1, 2])
def test_hot_deployments_and_ids_get_turns_across_slot_changes(registry, workers):
    reads = []
    rows = [dict(ROW, id=name) for name in ("a", "b", "c")]

    def read(name):
        reads.append(name)
        return rows.copy()

    with closing(
        AppScheduleClock(
            registry,
            submit=completed,
            max_workers=1,
            max_discoveries=2,
            discovery_workers=workers,
        )
    ) as clock:
        for name in ("one", "two", "three"):
            attach(clock, name, lambda name=name: read(name))
        assert not clock.tick(START)
        assert sorted(reads) == ["one", "two"]
        assert not clock.tick(START)
        assert reads[-1] == "three"
        observed = []
        for step in range(1, 19):
            reads.clear()
            now = START + 60 * step
            (run,) = clock.tick(now)
            assert len(reads) <= 2 and run.deployment in reads
            assert run.due == now
            observed.append((run.deployment, run.id))
            rows.reverse()
            clock.drain()
        # A reader finishing first cannot jump ahead in the next round.
        assert len(set(observed[:9])) == 9
        assert observed[:9] == observed[9:]
        assert len({name for name, _ in observed[:3]}) == 3
        assert run.coalesced == 8


def test_shared_workers_take_one_from_each_deployment_first(registry):
    with closing(AppScheduleClock(registry, submit=completed)) as clock:
        attach(clock, "busy", lambda: [dict(ROW, id=str(i)) for i in range(5)])
        attach(clock, "peer", lambda: [ROW])
        clock.tick(START)
        assert [(r.deployment, r.id) for r in clock.tick(START + 60)] == [
            ("busy", "0"),
            ("peer", "job"),
        ]
        assert list(registry.snapshot("busy").candidates(START + 60)) == [
            "1",
            "2",
            "3",
            "4",
        ]
        clock.drain()
        assert [r.id for r in clock.tick(START + 61)] == ["1", "2"]


def test_admission_budget_counts_misses_and_never_queues_work(registry):
    rows = [dict(ROW, id=str(i), late="1s") for i in range(4)]
    with closing(
        AppScheduleClock(registry, submit=completed, max_admissions=1)
    ) as clock:
        attach(clock, "busy", lambda: rows)
        clock.tick(START)
        assert not clock.tick(START + 70)
        view = registry.snapshot("busy")
        assert [(r.id, r.state) for r in view.history] == [("0", "missed")]
        assert view.through == {"0": START + 60}
        rows.pop(1)
        rows[1]["body"] = "revised"
        (run,) = clock.tick(START + 180)
        assert (run.id, run.due, run.body, run.coalesced) == (
            "2",
            START + 180,
            "revised",
            2,
        )


def test_saturation_does_not_spend_waiting_turn_or_delay_cancellation(registry):
    pending = Future()
    reads = []

    def submit(run):
        return pending if run.deployment == "a" else completed(run)

    with closing(
        AppScheduleClock(registry, submit=submit, max_workers=1, max_discoveries=1)
    ) as clock:
        for name in "abc":
            attach(clock, name, lambda name=name: reads.append(name) or [ROW])
        for _ in "abc":
            clock.tick(START)
        try:
            (run,) = clock.tick(START + 60)
            assert run.deployment == "a"
            reads.clear()
            for _ in range(20):
                clock.hint("c").changed()
            assert not clock.tick(START + 61)
            assert reads == ["c"]
            assert not registry.snapshot("c").through
            registry.bind("a", "v1", now=START + 62, enabled=False)
            clock.hint("c").changed()
            clock.tick(START + 62)
            assert pending.cancelled()
            (run,) = clock.tick(START + 180)
            assert run.deployment == "b" and run.coalesced == 2
        finally:
            pending.cancel()


@pytest.mark.parametrize("bad", [None, "offline"])
def test_backoff_coalesces_hints_and_resets_after_recovery_or_rewatch(registry, bad):
    reads = []

    def read():
        reads.append(1)
        if len(reads) == 4:
            return []
        if bad:
            raise RuntimeError(bad)
        return None  # malformed discovery also suspends the registry

    with closing(AppScheduleClock(registry, submit=completed)) as clock:
        attach(clock, "broken", read)
        attach(clock, "healthy", lambda: [ROW])
        for second in range(8):
            clock.hint("broken").changed()
            clock.tick(START + second)
            assert len(reads) == sum(second >= t for t in (0, 1, 3, 7))
        assert not registry.snapshot("broken").discovery_error
        for second in (8, 9, 10):
            clock.hint("broken").changed()
            clock.tick(START + second)
        assert len(reads) == 6
        attach(clock, "broken", lambda: [ROW], "v2")
        clock.tick(START + 10)
        assert not registry.snapshot("broken").discovery_error
        assert [run.deployment for run in clock.tick(START + 60)] == ["healthy"]


def test_slow_reader_does_not_block_peer_and_racing_hint_discards_read(registry):
    peer = Event()

    def submit(run):
        if run.deployment == "peer":
            peer.set()
        return completed(run)

    with closing(
        AppScheduleClock(registry, submit=submit, discovery_workers=2)
    ) as clock:

        def slow():
            if registry.snapshot("slow").schedules:
                if not peer.wait(3):
                    raise TimeoutError("blocked healthy peer")
                clock.hint("slow").changed()
            return [ROW]

        attach(clock, "slow", slow)
        attach(clock, "peer", lambda: [ROW])
        clock.tick(START)
        assert [r.deployment for r in clock.tick(START + 60)] == ["peer"]
        view = registry.snapshot("slow")
        assert not view.discovery_error and not view.through
        assert view.candidates(START + 60) == {"job": START + 60}


def test_overlaps_rotate_while_full_with_a_single_decision_budget(registry):
    futures = [Future(), Future()]
    with closing(
        AppScheduleClock(
            registry,
            max_workers=2,
            max_admissions=1,
            submit=lambda run: futures[int(run.id)],
        )
    ) as clock:
        attach(clock, "busy", lambda: [dict(ROW, id="0"), dict(ROW, id="1")])
        clock.tick(START)
        try:
            assert clock.tick(START + 60)[0].id == "0"
            assert clock.tick(START + 61)[0].id == "1"
            for minute in range(2, 6):
                assert not clock.tick(START + minute * 60)
            history = registry.snapshot("busy").history
            assert [(r.id, r.state) for r in history] == [
                (key, "overlap") for key in "1010"
            ]
        finally:
            for future in futures:
                future.cancel()
