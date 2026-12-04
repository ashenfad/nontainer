"""Asking a delegate that is still working (#369).

``ask(task, resume=name)`` on a delegate whose run is in flight puts the
task into the child's shared inbox as a principal note and records it
on the job. The run reads it at its next tool result; a note the run
never reads is taken back when it lands and starts the next run. A
resume of a job whose answer the parent has not heard goes on with the
job, and its answer carries the earlier one, so no ask loses an answer.
"""

from __future__ import annotations

import threading
import time

import pytest

from nontainer import SessionsError, Store
from nontainer.inbox import Inbox
from nontainer.ledger import JobRow
from nontainer.protocol import Job
from nontainer.sessions import Sessions, run_action, until_settled
from nontainer.wsgit import register_wsgit

FOLD = "\n\n[and then, asked again before that answer was read:]\n\n"


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store")
    yield s
    s.close()


@pytest.fixture
def parent(store):
    ws = store.open("analyst")
    register_wsgit(ws)
    ws.files.write("/workspace/report.md", "# Rates\n")
    ws.index.commit("seed")
    yield ws
    ws.close()


class Runner:
    """Answers ``did <task>``, writing a file in the child. With
    ``listen``, it reads the child's shared inbox the way an adapter does
    at a tool result, and its answer names what it read. A run waits at
    ``gate`` (if set) before that tool result."""

    def __init__(self, store, *, listen=False):
        self.store = store
        self.listen = listen
        self.gate: threading.Event | None = None
        self.started = threading.Semaphore(0)
        self.tasks: list[str] = []

    def run(self, session, task, *, budget=None):
        self.tasks.append(task)
        self.started.release()
        if self.gate is not None:
            assert self.gate.wait(10), "the test never opened the gate"
        heard = ""
        if self.listen:
            inbox = self.store.inbox(session)
            notes = inbox.drain()
            inbox.settle()
            heard = "".join(f"; and {note.text}" for note in notes)
        child = self.store.open(session)
        try:
            child.files.write("/workspace/notes.md", f"{task}\n")
        finally:
            child.close()
        return f"did {task}{heard}"

    def wait_started(self, n=1):
        for _ in range(n):
            assert self.started.acquire(timeout=10), "no run started"


def landed(helper, name, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = next(j for j in helper.list() if j.name == name)
        if job.status != "running":
            return job
        time.sleep(0.01)
    raise AssertionError(f"job {name} never landed")


def asks(job):
    return [(a.task, a.state) for a in job.asks]


def states(store, name):
    return {row.id: row.state for row in store.inbox(name).store.rows()}


def test_an_ask_reaches_the_running_delegate_at_its_next_tool_result(parent, store):
    runner = Runner(store, listen=True)
    runner.gate = threading.Event()
    with Sessions(parent, runner) as sessions:
        job = sessions.ask("the report")
        runner.wait_started()
        sent = sessions.ask("also the date", resume=job.name)
        assert asks(sent) == [("also the date", "sent")]
        [note] = store.inbox(job.name).pending()
        assert note.kind == "principal" and note.text == "also the date"
        assert "session analyst, which delegated this task to you" in note.label

        runner.gate.set()
        done = landed(sessions, job.name)
        assert str(sessions.result(job.name)) == "did the report; and also the date"
    assert asks(done) == [("also the date", "read")]
    assert runner.tasks == ["the report"]  # one run answered both
    answer = sessions.result(job.name)
    assert answer.provenance["asks"] == [{"task": "also the date", "state": "read"}]


def test_asks_the_run_never_read_start_the_next_one_together(parent, store):
    runner = Runner(store)
    runner.gate = threading.Event()
    with Sessions(parent, runner) as sessions:
        job = sessions.ask("the report")
        runner.wait_started()
        sessions.ask("also the date", resume=job.name)
        sessions.ask("and a title", resume=job.name)
        runner.gate.set()
        done = landed(sessions, job.name)
        answer = sessions.result(job.name)

    assert asks(done) == [("also the date", "carried"), ("and a title", "carried")]
    assert len(runner.tasks) == 2
    carried = runner.tasks[1]
    assert carried.startswith("[2 requests from session analyst")
    assert "1. also the date" in carried and "2. and a title" in carried
    assert str(answer) == f"did the report{FOLD}did {carried}"
    # the notes were taken back before the next run, never read twice
    assert set(states(store, job.name).values()) == {"withdrawn"}


def test_an_ask_that_misses_the_run_unread_goes_to_whatever_is_current(
    parent, store, monkeypatch
):
    """The record fails because the run landed between the put and the
    record, and nobody read the note: it is asked again, here by a
    resume that goes on with the job."""
    runner = Runner(store)
    runner.gate = threading.Event()
    with Sessions(parent, runner) as sessions:
        job = sessions.ask("the report")
        runner.wait_started()
        real = Inbox.put

        def put_then_land(self, text, **kw):
            note = real(self, text, **kw)
            if text == "also the date":
                runner.gate.set()
                landed(sessions, job.name)
            return note

        monkeypatch.setattr(Inbox, "put", put_then_land)
        sessions.ask("also the date", resume=job.name)
        monkeypatch.setattr(Inbox, "put", real)
        done = landed(sessions, job.name)
        answer = sessions.result(job.name)

    assert runner.tasks == ["the report", "also the date"]
    assert asks(done) == [("also the date", "carried")]
    assert str(answer) == f"did the report{FOLD}did also the date"
    assert "withdrawn" in states(store, job.name).values()


def test_an_ask_that_misses_the_run_after_it_was_read_is_covered(
    parent, store, monkeypatch
):
    """The run read the note and landed before the ask was recorded: its
    answer covers it, and no run starts for it."""
    runner = Runner(store, listen=True)
    runner.gate = threading.Event()
    with Sessions(parent, runner) as sessions:
        job = sessions.ask("the report")
        runner.wait_started()
        real = Inbox.put

        def put_then_land(self, text, **kw):
            note = real(self, text, **kw)
            if text == "also the date":
                runner.gate.set()
                landed(sessions, job.name)
            return note

        monkeypatch.setattr(Inbox, "put", put_then_land)
        returned = sessions.ask("also the date", resume=job.name)
        monkeypatch.setattr(Inbox, "put", real)
        assert returned.status == "answered"
        assert str(sessions.result(job.name)) == "did the report; and also the date"
    assert runner.tasks == ["the report"]


def test_an_ask_recorded_after_landing_read_the_notes_is_carried(
    parent, store, monkeypatch
):
    """Landing reads the notes, then records; an ask recorded in between
    has a note the read did not see, and nobody read it."""
    runner = Runner(store)
    runner.gate = threading.Event()
    with Sessions(parent, runner) as sessions:
        job = sessions.ask("the report")
        runner.wait_started()
        real = Sessions._ask_states
        sneaked = []

        def read_then_ask(self, name, run):
            seen = real(self, name, run)
            if not sneaked:
                sneaked.append(True)
                threading.Thread(
                    target=sessions.ask, args=("late one",), kwargs={"resume": name}
                ).start()
                deadline = time.time() + 5
                while time.time() < deadline:
                    if any(a.task == "late one" for a in sessions.list()[0].asks):
                        break
                    time.sleep(0.01)
            return seen

        monkeypatch.setattr(Sessions, "_ask_states", read_then_ask)
        runner.gate.set()
        done = landed(sessions, job.name)
    assert asks(done) == [("late one", "carried")]
    assert "late one" in runner.tasks[1]


def test_without_a_shared_inbox_every_ask_is_carried(parent, store, monkeypatch):
    """A store that keeps no shared inbox has nowhere to put the note:
    the ask is recorded on the job alone, and starts the next run."""
    monkeypatch.setattr(Sessions, "_child_inbox", lambda self, name: None)
    runner = Runner(store, listen=False)
    runner.gate = threading.Event()
    with Sessions(parent, runner) as sessions:
        job = sessions.ask("the report")
        runner.wait_started()
        sessions.ask("also the date", resume=job.name)
        assert store.inbox(job.name).pending() == []
        runner.gate.set()
        done = landed(sessions, job.name)
    assert asks(done) == [("also the date", "carried")]
    assert "also the date" in runner.tasks[1]


def test_options_that_shape_a_new_run_are_refused_while_one_is_in_flight(parent, store):
    runner = Runner(store)
    runner.gate = threading.Event()
    with Sessions(parent, runner) as sessions:
        job = sessions.ask("the report")
        runner.wait_started()
        with pytest.raises(SessionsError, match="budget would shape a new run"):
            sessions.ask("more", resume=job.name, budget=5)
        with pytest.raises(SessionsError, match="paths"):
            sessions.ask("more", resume=job.name, paths=["a"])
        runner.gate.set()


def test_a_cancel_leaves_sent_asks_unanswered_and_takes_their_notes_back(parent, store):
    runner = Runner(store)
    runner.gate = threading.Event()
    with Sessions(parent, runner) as sessions:
        job = sessions.ask("the report")
        runner.wait_started()
        sessions.ask("also the date", resume=job.name)
        out = run_action(sessions, "cancel", name=job.name)
        assert "left unanswered" in out and "1. also the date" in out
        [cancelled] = sessions.list()
        assert asks(cancelled) == [("also the date", "unanswered")]
        assert set(states(store, job.name).values()) == {"withdrawn"}
        runner.gate.set()
    assert runner.tasks == ["the report"]


def test_a_cancel_keeps_an_earlier_answer_the_parent_never_heard(parent, store):
    """That answer is finished work: it stays as the cancelled job's
    answer, delivered as any answer is, and the cancelled run's own
    landing writes nothing over it."""
    heard = []
    inbox = store.inbox(parent.session)
    runner = Runner(store)
    with Sessions(
        parent,
        runner,
        inbox=inbox,
        on_answer=lambda name, answer: heard.append(str(answer)),
    ) as sessions:
        job = sessions.ask("the report")
        landed(sessions, job.name)
        runner.gate = threading.Event()
        sessions.ask("now the summary", resume=job.name)  # goes on with the job
        runner.wait_started(2)
        sessions.ask("and a title", resume=job.name)

        cancelled = sessions.cancel(job.name)
        assert cancelled.status == "cancelled" and cancelled.ref is not None
        kept = sessions.result(job.name)
        assert kept.text.startswith("did the report\n\n[then cancelled")
        assert "1. and a title" in kept.text
        assert heard[-1] == kept.text
        assert "(earlier answer kept" in run_action(sessions, "list")

        runner.gate.set()  # the cancelled run returns, and lands nothing
        deadline = time.time() + 5
        while sessions._busy and time.time() < deadline:
            time.sleep(0.01)
        assert not sessions._busy
        assert sessions.result(job.name).text == kept.text
    assert [a.state for a in sessions.list()[0].asks] == ["carried", "unanswered"]


def test_the_cancel_action_hands_over_the_kept_answer_once(parent, store):
    """It collects the kept answer as it reports it, so an embedder woken
    by ``on_answer`` finds nothing left to deliver."""
    inbox = store.inbox(parent.session)
    runner = Runner(store)
    with Sessions(parent, runner, inbox=inbox) as sessions:
        job = sessions.ask("the report")
        landed(sessions, job.name)
        runner.gate = threading.Event()
        sessions.ask("now the summary", resume=job.name)
        runner.wait_started(2)
        out = run_action(sessions, "cancel", name=job.name)
        assert "you had not read that yet" in out and "did the report" in out
        assert inbox.pending() == []
        assert sessions.take() == []
        runner.gate.set()


def test_a_cancel_with_nothing_unheard_discards_as_before(parent, store):
    runner = Runner(store)
    runner.gate = threading.Event()
    with Sessions(parent, runner) as sessions:
        job = sessions.ask("the report")
        runner.wait_started()
        assert sessions.cancel(job.name).ref is None
        runner.gate.set()
        deadline = time.time() + 5
        while sessions._busy and time.time() < deadline:
            time.sleep(0.01)
        with pytest.raises(SessionsError, match="discarded"):
            sessions.result(job.name)


def test_an_orphan_leaves_its_asks_unanswered_and_says_so(store, parent):
    name = "analyst.ghost"
    parent.fork(name).close()
    stale = Sessions(parent, Runner(store), ledger=store.ledger("analyst"))
    child_inbox = store.inbox(name)
    child_inbox.put("also the date", id="ask:dead.1:aaaa", kind="principal")

    from nontainer.protocol import Ask

    def plant(rows, read):
        rows[name] = JobRow(
            Job(
                name=name,
                task="lost",
                started=time.time() - 1000,
                asks=(Ask("ask:dead.1:aaaa", "also the date", "sent", 0.0),),
            ),
            "dead.1",
            owner="dead",
            beat=time.time() - 1000,
        )
        return None, {}, set()

    stale.ledger.change(plant)
    stale.close()
    helper = Sessions(parent, Runner(store), ledger=store.ledger("analyst"))
    try:
        [job] = helper.list()
        assert job.status == "orphaned"
        assert asks(job) == [("also the date", "unanswered")]
        answer = helper.result(name)
        assert "left unanswered" in answer.text and "1. also the date" in answer.text
        assert states(store, name) == {"ask:dead.1:aaaa": "withdrawn"}
    finally:
        helper.close()


def test_a_run_starting_retires_asks_meant_for_another_run(parent, store):
    """Left by an asker that died between putting and recording, or read
    by a run that has since died: the run starting now never gets them."""
    runner = Runner(store, listen=True)
    with Sessions(parent, runner) as sessions:
        job = sessions.ask("the report")
        landed(sessions, job.name)
        sessions.result(job.name)
        stray = store.inbox(job.name)
        stray.put("from a dead asker", id="ask:gone.1:aaaa")
        stray.put("read by a dead run", id="ask:gone.1:bbbb")
        stray.claim()  # delivered under an attempt nobody will settle
        stray.put("from a dead asker, too", id="ask:gone.1:cccc")
        answer = sessions.ask("the summary", resume=job.name, wait=True)
    assert str(answer) == "did the summary"
    assert states(store, job.name) == {
        "ask:gone.1:aaaa": "settled",
        "ask:gone.1:bbbb": "settled",
        "ask:gone.1:cccc": "withdrawn",
    }


@pytest.mark.parametrize("wakes, read", [(1, True), (0, False)])
def test_a_note_after_the_last_tool_call_spends_a_wake(parent, store, wakes, read):
    """A note that arrives after the delegate's last tool call wakes it
    for another turn; with no wakes left the run ends with the note
    pending, and landing carries it into the next run."""
    gate = threading.Event()
    started = threading.Event()

    class Settling:
        tasks: list[str] = []

        def run(self, session, task, *, budget=None):
            self.tasks.append(task)
            inbox = store.inbox(session)

            def run_turn(prompt):
                if prompt is None:  # woken: open with what is waiting
                    notes = inbox.drain()
                    inbox.settle()
                    return "woken: " + "; ".join(n.text for n in notes)
                if not started.is_set():
                    started.set()
                    assert gate.wait(10)
                return f"did {prompt}"

            return until_settled(
                run_turn, None, inbox, prompt=task, max_wakes=wakes
            ).text

    runner = Settling()
    with Sessions(parent, runner) as sessions:
        job = sessions.ask("the report")
        assert started.wait(10)
        sessions.ask("also the date", resume=job.name)
        gate.set()
        done = landed(sessions, job.name)
        answer = str(sessions.result(job.name))
    if read:
        assert asks(done) == [("also the date", "read")]
        assert answer == "woken: also the date"
        assert len(runner.tasks) == 1
    else:
        assert asks(done) == [("also the date", "carried")]
        assert answer.startswith("did the report" + FOLD)
        assert len(runner.tasks) == 2


def test_an_ask_to_a_running_delegate_from_a_coroutine(parent, store):
    import asyncio

    runner = Runner(store, listen=True)
    runner.gate = threading.Event()

    async def main():
        sessions = Sessions(parent, runner)
        try:
            job = await sessions.aask("the report")
            await asyncio.to_thread(runner.wait_started)
            sent = await sessions.aask("also the date", resume=job.name)
            assert asks(sent) == [("also the date", "sent")]
            runner.gate.set()
            answer = await sessions.aask("and a title", resume=job.name, wait=True)
            return str(answer)
        finally:
            await sessions.aclose()

    text = asyncio.run(main())
    assert text.startswith("did the report; and also the date")
