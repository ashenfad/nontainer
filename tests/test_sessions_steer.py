"""Asking a delegate that is still working (#369).

``ask(task, resume=name)`` on a delegate whose run is in flight puts the
task into the child's shared inbox as a principal note and records it
on the job. The run reads it at its next tool result; a note the run
never reads is taken back when it lands and starts the next run. A
run that lands with asks it never read starts the next run with them,
and each run's answer comes back as its own note, so no ask loses an
answer.
"""

from __future__ import annotations

import threading
import time

import pytest
from delegate_notes import answers, ghost, heard, latest

from nontainer import SessionsError, Store
from nontainer.inbox import Inbox
from nontainer.sessions import Sessions, run_action, until_settled
from nontainer.wsgit import register_wsgit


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


def runs(helper, name):
    """Job ``name``'s runs, oldest first: their rows in the call table."""
    rows = helper.calls.records.rows()
    return [c for c in rows.calls.values() if c.child == name]


def states(store, name):
    return {row.id: row.state for row in store.inbox(name).store.rows()}


def test_an_ask_reaches_the_running_delegate_at_its_next_tool_result(parent, store):
    runner = Runner(store, listen=True)
    runner.gate = threading.Event()
    with Sessions(parent, runner, inbox=Inbox()) as sessions:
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
    with Sessions(parent, runner, inbox=Inbox()) as sessions:
        job = sessions.ask("the report")
        runner.wait_started()
        sessions.ask("also the date", resume=job.name)
        sessions.ask("and a title", resume=job.name)
        runner.gate.set()
        done = landed(sessions, job.name)
        answer = sessions.result(job.name)
        first, second = runs(sessions, job.name)
    heard = [str(a) for _, a in answers(sessions)]

    assert asks(first) == [("also the date", "carried"), ("and a title", "carried")]
    assert len(runner.tasks) == 2
    carried = runner.tasks[1]
    assert carried.startswith("[2 requests from session analyst")
    assert "1. also the date" in carried and "2. and a title" in carried
    # the next run is the job's latest, and holds the asks it carries;
    # each run's answer is its own note
    assert second.task == carried and done.task == carried
    assert asks(done) == asks(first)
    assert {a.run for a in first.asks} == {second.child_run}
    assert str(answer) == f"did {carried}"
    assert heard == ["did the report", f"did {carried}"]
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
    with Sessions(parent, runner, inbox=Inbox()) as sessions:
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
    heard = [str(a) for _, a in answers(sessions)]

    assert runner.tasks == ["the report", "also the date"]
    assert done.task == "also the date"
    assert str(answer) == "did also the date"
    assert heard == ["did the report", "did also the date"]
    assert "withdrawn" in states(store, job.name).values()


@pytest.mark.parametrize("quiet", [False, True])
def test_an_ask_that_misses_the_run_after_it_was_read_is_covered(
    parent, store, monkeypatch, quiet
):
    """The run read the note and landed before the ask was recorded: its
    answer covers it, and no run starts for it."""

    class ReportingRunner(Runner):
        def run(self, session, task, *, budget=None, allow_nothing=False):
            from nontainer.sessions import Answer

            text = super().run(session, task, budget=budget)
            return Answer(text, status="nothing") if allow_nothing else text

    runner = ReportingRunner(store, listen=True)
    runner.gate = threading.Event()
    with Sessions(parent, runner, inbox=Inbox()) as sessions:
        job = sessions.ask("the report", allow_nothing=quiet)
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
        assert sessions.result(job.name).status == "answered"
        assert str(sessions.result(job.name)) == "did the report; and also the date"
        # recorded all the same: the delegate acted on it
        assert asks(sessions.list()[0]) == [("also the date", "read")]
    assert runner.tasks == ["the report"]
    assert [str(a) for _, a in answers(sessions)] == [
        "did the report; and also the date"
    ]


def test_an_ask_recorded_after_landing_read_the_notes_is_carried(
    parent, store, monkeypatch
):
    """Landing reads the notes, then records; an ask recorded in between
    has a note the read did not see, and nobody read it."""
    runner = Runner(store)
    runner.gate = threading.Event()
    with Sessions(parent, runner, inbox=Inbox()) as sessions:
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
        landed(sessions, job.name)
        first = runs(sessions, job.name)[0]
    assert asks(first) == [("late one", "carried")]
    assert "late one" in runner.tasks[1]


def test_without_a_shared_inbox_every_ask_is_carried(parent, store, monkeypatch):
    """A store that keeps no shared inbox has nowhere to put the note:
    the ask is recorded on the job alone, and starts the next run."""
    monkeypatch.setattr(Sessions, "_child_inbox", lambda self, name: None)
    runner = Runner(store, listen=False)
    runner.gate = threading.Event()
    with Sessions(parent, runner, inbox=Inbox()) as sessions:
        job = sessions.ask("the report")
        runner.wait_started()
        sessions.ask("also the date", resume=job.name)
        assert store.inbox(job.name).pending() == []
        runner.gate.set()
        landed(sessions, job.name)
        first = runs(sessions, job.name)[0]
    assert asks(first) == [("also the date", "carried")]
    assert "also the date" in runner.tasks[1]


def test_options_that_shape_a_new_run_are_refused_while_one_is_in_flight(parent, store):
    runner = Runner(store)
    runner.gate = threading.Event()
    with Sessions(parent, runner, inbox=Inbox()) as sessions:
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
    with Sessions(parent, runner, inbox=Inbox()) as sessions:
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


def test_a_cancel_leaves_an_earlier_answer_to_its_own_note(parent, store):
    """The earlier run's answer is finished work, told in its own note:
    a cancel of the run after it discards only that run's answer."""
    inbox = store.inbox(parent.session)
    runner = Runner(store)
    with Sessions(parent, runner, inbox=inbox) as sessions:
        job = sessions.ask("the report")
        landed(sessions, job.name)
        runner.gate = threading.Event()
        sessions.ask("now the summary", resume=job.name)  # a new run
        runner.wait_started(2)
        sessions.ask("and a title", resume=job.name)

        cancelled = sessions.cancel(job.name)
        assert cancelled.status == "killed"
        assert asks(cancelled) == [("and a title", "unanswered")]
        assert sessions.result(job.name).provenance["killed"]
        [note] = inbox.pending()  # the stopped run is told once it ends
        assert note.answer is not None and note.answer.text == "did the report"
        assert "(answer discarded)" in run_action(sessions, "list")

        runner.gate.set()  # the cancelled run returns, and lands nothing
        _idle(sessions)
        assert sessions.result(job.name).provenance["killed"]
        assert heard(sessions, at_least=2) == [job.name, job.name]
        earlier, stopped = inbox.pending()
        assert earlier.answer.text == "did the report"
        assert "was stopped before it answered" in stopped.answer.text
        assert "and a title" in stopped.answer.text
    assert [r.state for r in runs(sessions, job.name)] == ["done", "killed"]


def test_the_cancel_action_leaves_the_earlier_answer_in_its_note(parent, store):
    inbox = store.inbox(parent.session)
    runner = Runner(store)
    with Sessions(parent, runner, inbox=inbox) as sessions:
        job = sessions.ask("the report")
        landed(sessions, job.name)
        runner.gate = threading.Event()
        sessions.ask("now the summary", resume=job.name)
        runner.wait_started(2)
        out = run_action(sessions, "cancel", name=job.name)
        assert "its answer will be discarded" in out
        # a synchronous runner is the embedder's loop: it runs on
        assert "can't be interrupted, so it runs on" in out
        assert [n.answer.text for n in inbox.pending()] == ["did the report"]
        runner.gate.set()


def test_a_cancel_with_nothing_unheard_answers_as_stopped(parent, store):
    runner = Runner(store)
    runner.gate = threading.Event()
    with Sessions(parent, runner, inbox=Inbox()) as sessions:
        job = sessions.ask("the report")
        runner.wait_started()
        assert sessions.cancel(job.name).ref is None
        runner.gate.set()
        deadline = time.time() + 5
        while sessions._busy and time.time() < deadline:
            time.sleep(0.01)
        stopped = sessions.result(job.name)
        assert stopped.status == "failed" and stopped.provenance["killed"]


def test_a_lost_run_leaves_its_asks_unanswered_and_says_so(store, parent):
    from nontainer.protocol import Ask

    name = "analyst.ghost"
    parent.fork(name).close()
    child_inbox = store.inbox(name)
    child_inbox.put("also the date", id="ask:dead.1:aaaa", kind="principal")
    ghost(
        store.calls("analyst"),
        name,
        asks=[Ask("ask:dead.1:aaaa", "also the date", "sent", 0.0)],
    )
    helper = Sessions(
        parent,
        Runner(store),
        calls=store.calls("analyst"),
        inbox=store.inbox("analyst"),
    )
    try:
        [job] = helper.list()
        assert job.status == "lost"
        assert asks(job) == [("also the date", "unanswered")]
        answer = helper.result(name)
        assert "left unanswered" in answer.text and "1. also the date" in answer.text
        assert states(store, name) == {"ask:dead.1:aaaa": "withdrawn"}
    finally:
        helper.close()


def test_reconciling_only_the_table_settles_a_lost_runs_asks(store, parent):
    """A host hears of a dead process's calls through the table alone,
    with no helper open: the lost run's follow-ups are left unanswered
    and their notes taken back, in the same reconcile that finds it."""
    from nontainer.protocol import Ask

    name = "analyst.ghost"
    parent.fork(name).close()
    store.inbox(name).put("also the date", id="ask:dead.1:aaaa", kind="principal")
    table = store.calls("analyst")
    ghost(table, name, asks=[Ask("ask:dead.1:aaaa", "also the date", "sent", 0.0)])
    assert table.reconcile()
    row = table.get("t1")
    assert row.state == "lost"
    assert [(ask.task, ask.state) for ask in row.asks] == [
        ("also the date", "unanswered")
    ]
    assert states(store, name) == {"ask:dead.1:aaaa": "withdrawn"}


def test_a_run_starting_retires_asks_meant_for_another_run(parent, store):
    """Left by an asker that died between putting and recording, or read
    by a run that has since died: the run starting now never gets them."""
    runner = Runner(store, listen=True)
    with Sessions(parent, runner, inbox=Inbox()) as sessions:
        job = sessions.ask("the report")
        landed(sessions, job.name)
        answers(sessions)  # heard: the next ask starts a new run
        stray = store.inbox(job.name)
        stray.put("from a dead asker", id="ask:gone.1:aaaa")
        stray.put("read by a dead run", id="ask:gone.1:bbbb")
        stray._claim()  # delivered under an attempt nobody will settle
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
    with Sessions(parent, runner, inbox=Inbox()) as sessions:
        job = sessions.ask("the report")
        assert started.wait(10)
        sessions.ask("also the date", resume=job.name)
        gate.set()
        done = landed(sessions, job.name)
        answer = str(sessions.result(job.name))
        first = runs(sessions, job.name)[0]
    heard = [str(a) for _, a in answers(sessions)]
    if read:
        assert asks(done) == [("also the date", "read")]
        assert answer == "woken: also the date"
        assert len(runner.tasks) == 1
    else:
        assert asks(first) == [("also the date", "carried")]
        assert heard[0] == "did the report"
        assert answer == f"did {runner.tasks[1]}"
        assert len(runner.tasks) == 2


def test_an_ask_to_a_running_delegate_from_a_coroutine(parent, store):
    import asyncio

    runner = Runner(store, listen=True)
    runner.gate = threading.Event()

    async def main():
        sessions = Sessions(parent, runner, inbox=Inbox())
        try:
            job = await sessions.aask("the report")
            await asyncio.to_thread(runner.wait_started)
            sent = await sessions.aask("also the date", resume=job.name)
            assert asks(sent) == [("also the date", "sent")]
            waiting = asyncio.create_task(
                sessions.aask("and a title", resume=job.name, wait=True)
            )
            # the gate opens once both asks are sent, so the run reads both
            while len(sessions.list()[0].asks) < 2:
                await asyncio.sleep(0.01)
            runner.gate.set()
            return str(await asyncio.wait_for(waiting, 10))
        finally:
            await sessions.aclose()

    text = asyncio.run(main())
    assert text == "did the report; and also the date; and and a title"


class AsyncRunner:
    def __init__(self, inner):
        self.inner = inner

    async def run(self, session, task, *, budget=None):
        import asyncio

        return await asyncio.to_thread(self.inner.run, session, task, budget=budget)


def _cancel_in_carry_window(monkeypatch):
    """Cancel the job the moment the next run's child is opened: after
    the change that carried the asks into it, before it is scheduled."""
    real = Sessions._reopen
    fired = []

    def reopen(self, name):
        if not fired and len(runs(self, name)) > 1:
            fired.append(self.cancel(name))
        return real(self, name)

    monkeypatch.setattr(Sessions, "_reopen", reopen)
    return fired


def _idle(sessions, timeout=10):
    deadline = time.time() + timeout
    while sessions._busy and time.time() < deadline:
        time.sleep(0.01)
    assert not sessions._busy, sessions._busy


def test_a_cancel_between_carrying_and_starting_starts_nothing(
    parent, store, monkeypatch
):
    runner = Runner(store)
    runner.gate = threading.Event()
    with Sessions(parent, runner, inbox=Inbox()) as sessions:
        job = sessions.ask("the report")
        runner.wait_started()
        sessions.ask("also the date", resume=job.name)  # sent, never read
        fired = _cancel_in_carry_window(monkeypatch)
        runner.gate.set()
        deadline = time.time() + 10
        while not fired and time.time() < deadline:
            time.sleep(0.01)
        assert fired, "the cancel never fired"
        _idle(sessions)
        final = sessions.list()[0]
        assert sessions.result(job.name).provenance["killed"]
        first, second = runs(sessions, job.name)
        heard(sessions, at_least=2)
    told = [str(a) for _, a in answers(sessions)]
    assert runner.tasks == ["the report"]
    assert final.status == "killed" and second.state == "killed"
    # the run carrying it was cancelled, so nothing answered it
    assert asks(first) == [("also the date", "carried")]
    assert asks(final) == [("also the date", "unanswered")]
    assert told[0] == "did the report"
    assert "was stopped before it answered" in told[1]
    assert "also the date" in told[1]


def test_an_async_cancel_between_carrying_and_starting_starts_nothing(
    parent, store, monkeypatch
):
    import asyncio

    inner = Runner(store)
    inner.gate = threading.Event()

    async def main():
        sessions = Sessions(parent, AsyncRunner(inner), inbox=Inbox())
        try:
            job = await sessions.aask("the report")
            await asyncio.to_thread(inner.wait_started)
            await sessions.aask("also the date", resume=job.name)
            fired = _cancel_in_carry_window(monkeypatch)
            inner.gate.set()
            stopped = await asyncio.wait_for(
                asyncio.to_thread(sessions._wait_job, job.name), 10
            )
            assert stopped.provenance["killed"]
            await asyncio.to_thread(_idle, sessions)
            return fired, sessions.list()[0]
        finally:
            await sessions.aclose()

    fired, final = asyncio.run(main())
    assert fired and final.status == "killed"
    assert inner.tasks == ["the report"]
    assert asks(final) == [("also the date", "unanswered")]


def test_a_run_that_cannot_start_names_the_asks_it_leaves(parent, store, monkeypatch):
    runner = Runner(store)
    runner.gate = threading.Event()
    with Sessions(parent, runner, inbox=Inbox()) as sessions:
        job = sessions.ask("the report")
        runner.wait_started()
        sessions.ask("also the date", resume=job.name)

        def refuse(self, name):
            raise RuntimeError("no room")

        monkeypatch.setattr(Sessions, "_reopen", refuse)
        runner.gate.set()
        done = landed(sessions, job.name)
        _idle(sessions)
        answer = sessions.result(job.name)
    heard = [str(a) for _, a in answers(sessions)]
    assert done.status == "failed"
    assert asks(done) == [("also the date", "unanswered")]
    assert "could not be started" in answer.text and "no room" in answer.text
    assert "left unanswered" in answer.text and "1. also the date" in answer.text
    assert heard == ["did the report", answer.text]


def test_a_run_that_cannot_start_or_record_still_frees_the_branch(
    parent, store, monkeypatch
):
    """Recording that it could not start fails: the branch is freed and
    the run ended all the same, with the asks it carried left
    unanswered, rather than holding on forever."""
    runner = Runner(store)
    runner.gate = threading.Event()
    with Sessions(
        parent, runner, calls=store.calls("analyst"), inbox=store.inbox("analyst")
    ) as sessions:
        job = sessions.ask("the report")
        runner.wait_started()
        sessions.ask("also the date", resume=job.name)

        def refuse(self, name):
            raise RuntimeError("no room")

        real_record = Sessions._record

        def record(self, name, answer, token, *, carry=True):
            if not carry:
                raise RuntimeError("table down")
            return real_record(self, name, answer, token, carry=carry)

        monkeypatch.setattr(Sessions, "_reopen", refuse)
        monkeypatch.setattr(Sessions, "_record", record)
        runner.gate.set()
        deadline = time.time() + 10
        while time.time() < deadline:
            if not sessions._busy and not sessions.calls._live:
                break
            time.sleep(0.01)
        assert not sessions._busy and not sessions.calls._live
        row = latest(sessions, job.name)
        assert row.state == "killed"
        assert asks(row) == [("also the date", "unanswered")]


def test_a_resume_of_a_lost_run_leaves_its_report_to_its_note(store, parent):
    """A lost run's report is told in its own note; a resume starts a new
    run, and cancelling that run discards only its own answer."""
    name = "analyst.ghost"
    parent.fork(name).close()
    ghost(store.calls("analyst"), name)
    inbox = store.inbox("analyst")
    runner = Runner(store)
    runner.gate = threading.Event()
    helper = Sessions(parent, runner, calls=store.calls("analyst"), inbox=inbox)
    try:
        assert helper.list()[0].status == "lost"
        helper.ask("carry on", resume="ghost")
        runner.wait_started()
        said = run_action(helper, "cancel", name=name)
        runner.gate.set()
        _idle(helper)
        heard(helper, at_least=2)
        lost, stopped = inbox.pending()
    finally:
        helper.close()
    assert "will be discarded" in said
    assert "stopped without answering" in lost.answer.text
    assert "was stopped before it answered" in stopped.answer.text


def test_landing_settles_the_notes_its_run_read(parent, store):
    """A run that read a note and returned without settling it: landing
    settles it, so a delivery lease never requeues it to whoever reads
    the child's inbox next."""

    class Unsettled(Runner):
        def run(self, session, task, *, budget=None):
            self.tasks.append(task)
            self.started.release()
            assert self.gate.wait(10)
            notes = self.store.inbox(session).drain()  # read, never settled
            return f"did {task}" + "".join(f"; and {n.text}" for n in notes)

    runner = Unsettled(store)
    runner.gate = threading.Event()
    with Sessions(parent, runner, inbox=Inbox()) as sessions:
        job = sessions.ask("the report")
        runner.wait_started()
        sessions.ask("also the date", resume=job.name)
        runner.gate.set()
        done = landed(sessions, job.name)
    assert asks(done) == [("also the date", "read")]
    assert set(states(store, job.name).values()) == {"settled"}


def test_a_waiting_ask_from_the_runners_own_loop_is_refused(parent, store):
    """Blocking the loop the delegate runs on would never let it answer."""
    import asyncio

    inner = Runner(store)
    inner.gate = threading.Event()

    async def main():
        sessions = Sessions(parent, AsyncRunner(inner), inbox=Inbox())
        try:
            job = await sessions.aask("the report")
            await asyncio.to_thread(inner.wait_started)
            with pytest.raises(SessionsError, match="aask"):
                sessions.ask("also the date", resume=job.name, wait=True)
            inner.gate.set()
            return await sessions.aask("also the date", resume=job.name, wait=True)
        finally:
            await sessions.aclose()

    answer = asyncio.run(main())
    # answered by whichever run it reached: the first, or the next
    assert "also the date" in str(answer)


def test_a_waiting_ask_ends_when_the_run_elsewhere_is_lost(store, parent):
    """The run belongs to another process, which dies: its lease lapses,
    and the wait reports it lost instead of waiting forever."""
    name = "analyst.remote"
    parent.fork(name).close()
    ghost(store.calls("analyst"), name, task="far away", beat_age=0.0)
    helper = Sessions(
        parent,
        Runner(store),
        calls=store.calls("analyst", beat_every=0.1, orphan_after=1.0),
        inbox=store.inbox("analyst"),
    )
    out = []
    try:
        asker = threading.Thread(
            target=lambda: out.append(
                helper.ask("also the date", resume=name, wait=True)
            ),
            daemon=True,
        )
        asker.start()
        asker.join(timeout=15)
        assert not asker.is_alive(), "the wait never ended"
    finally:
        helper.close()
    [answer] = out
    assert answer.status == "failed" and "stopped without answering" in answer.text
    assert "1. also the date" in answer.text


def test_a_waiting_aask_holds_no_executor_thread(parent, store):
    """With one thread in the loop's default executor, a wait parked
    there would starve the async run, which needs it to start and land."""
    import asyncio
    import concurrent.futures

    class Quick:
        async def run(self, session, task, *, budget=None):
            await asyncio.sleep(0.05)
            return f"did {task}"

    async def main():
        asyncio.get_running_loop().set_default_executor(
            concurrent.futures.ThreadPoolExecutor(max_workers=1)
        )
        sessions = Sessions(parent, Quick(), inbox=Inbox())
        try:
            job = await sessions.aask("the report")
            first = await asyncio.wait_for(
                sessions.aask("also the date", resume=job.name, wait=True), 10
            )
            return job, first
        finally:
            await sessions.aclose()

    job, answer = asyncio.run(main())
    assert "did " in str(answer)
