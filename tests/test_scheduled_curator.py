"""Exercise the offline curator through real due occurrences and child jobs."""

import json
from functools import wraps
from pathlib import Path
from types import SimpleNamespace

import pytest

from nontainer import Store
from nontainer.schedule_registry import ScheduleRegistry
from nontainer.traces import NeutralTraces


@pytest.fixture
def demo(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "examples"))
    import scheduled_curator

    return scheduled_curator


@pytest.fixture
def requests(demo, monkeypatch):
    tasks = []
    run = demo.Maintainer.run

    @wraps(run)
    def record(self, session, task, **options):
        tasks.append(task)
        return run(self, session, task, **options)

    monkeypatch.setattr(demo.Maintainer, "run", record)
    return tasks


@pytest.fixture
def store():
    with Store(memory=True, traces={"neutral": NeutralTraces()}) as store:
        yield store


def accepted(store):
    with store.open("wiki", create=False) as wiki:
        if wiki.files.exists("passes.json"):
            return json.loads(wiki.files.read("passes.json"))


def test_quiet_then_idle_even_if_other_sessions_advance(demo, store, requests):
    worker = demo.work(store, "worker", "start", "Found it")
    for session in ("trial", "private"):
        demo.work(store, session, "start", "Rebuilt the index")
    calls = store.calls("coordinator")
    with demo.coordinator(store, ["worker", "trial"], ["trial"]) as tick:
        answers = []

        def approve(answer):
            assert accepted(store) is None
            answers.append(answer)
            return True

        first = tick(approve)
        assert first.state == "ok" and not first.wake
        (answer,) = answers
        assert answer.status == "nothing"
        assert accepted(store) == {
            "watermark": {"worker": worker.commit},
            "proposals": [],
        }
        (child,) = calls.children().values()
        assert child.fire and child.name == answer.branch
        for session in ("trial", "private"):
            demo.work(store, session, "more", "Rebuilt the index")
        idle = tick(approve)
        assert idle.state == "ok" and not idle.wake
        assert requests == [str(worker)]
        assert not calls.inbox.pending()


def test_worker_advances_before_mount_and_after_review(demo, store, monkeypatch):
    old = demo.work(store, "worker", "one", "Found it")
    inspect = demo.inspect_worker
    seen = []

    def advance(child, ref, since):
        if not seen:
            demo.work(store, "worker", "two", "Rebuilt the index")
        seen.append((ref, since))
        yield from inspect(child, ref, since)
        if ref == old:
            assert child.files.read("workers/worker/result.txt") == b"Found it"

    monkeypatch.setattr(demo, "inspect_worker", advance)
    with demo.coordinator(store, ["worker"], []) as tick:
        assert not tick(lambda answer: True).wake
        assert accepted(store)["watermark"] == {"worker": old.commit}
        with store.open("worker") as ws:
            second = ws.ref

        def approve(answer):
            assert answer.status == "answered"
            assert str(second) in answer.text and "002-two" in answer.text
            demo.work(store, "worker", "three", "Found it")
            return True

        assert tick(approve).wake
        assert accepted(store)["watermark"] == {"worker": second.commit}
        (note,) = store.inbox("coordinator").pending()
        assert note.origin == "review" and str(second) in note.text
        assert accepted(store)["proposals"][0] in note.text
        assert not tick(lambda answer: True).wake  # Old rebuild isn't new again.
        with store.open("worker") as ws:
            assert seen == [(old, None), (second, old.commit), (ws.ref, second.commit)]
            assert accepted(store)["watermark"] == {"worker": ws.head}


def test_failed_or_rejected_batch_retries_on_next_due_minute(demo, store, requests):
    first = demo.work(store, "a", "one", "Rebuilt the index")
    with store.open("b") as missing:
        missing.files.write("plain.txt", "no trace yet")
    with store.open("lib") as lib:
        lib.files.write("keep", "under host control")
        before = lib.head
    with demo.coordinator(store, ["a", "b"], []) as tick:
        failed = tick(lambda answer: pytest.fail("reviewing a failed fire"))
        assert failed.state == "failed" and "delegate" in failed.error
        assert accepted(store) is None  # Even a, already inspected.
        second = demo.work(store, "b", "two", "Rebuilt the index")
        assert tick(lambda answer: False).wake
        assert accepted(store) is None
        assert tick(lambda answer: True).wake
        state = accepted(store)
        assert state["watermark"] == {"a": first.commit, "b": second.commit}
        (text,) = state["proposals"]
        assert str(first) in text and str(second) in text
    with store.open("lib") as lib:
        assert lib.head == before
    with demo.coordinator(store, ["a", "b"], []) as tick:
        assert not tick(lambda answer: pytest.fail("replayed after restart")).wake
        assert len(requests) == 3
        assert requests[1] == requests[2] == f"{first}\n{second}"


@pytest.mark.parametrize("change", ["checkout", "replace", "unreadable"])
def test_unknown_coverage_fails_closed(demo, store, change):
    old = demo.work(store, "worker", "one", "Found it")
    with demo.coordinator(store, ["worker"], []) as tick:
        assert tick(lambda answer: True).state == "ok"
        before = accepted(store)
        demo.work(store, "worker", "two", "Rebuilt the index")
        if change == "checkout":
            with store.open("worker") as ws:
                ws.checkout(old.commit)
        elif change == "replace":
            store.delete("worker")
            demo.work(store, "worker", "fresh", "Found it")
        else:
            with store.open("worker") as ws:
                with ws.turn("bad", harness="neutral") as turn:
                    turn.complete(body={"unreadable": True})
        assert tick(lambda answer: pytest.fail("incomplete evidence")).state == "failed"
        assert accepted(store) == before


@pytest.mark.parametrize("offset", [-0.001, 0.0])
def test_first_tick_uses_the_next_due_minute(demo, store, monkeypatch, offset):
    minute = 1_800_000_000
    monkeypatch.setattr(demo, "time", SimpleNamespace(time=lambda: minute + offset))
    with demo.coordinator(store, [], []) as tick:
        assert tick(lambda answer: pytest.fail("no workers")).state == "ok"
        (fire,) = ScheduleRegistry(store).fires("coordinator", "review")
        assert fire.due == (minute if offset < 0 else minute + 60)
