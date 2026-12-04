"""A delegate's answer lands in its parent's inbox as a note.

``Sessions(..., inbox=)`` puts every answer into the inbox the moment
it lands, under an id naming the run, so delivery is the inbox's: a
tool result drains it, a woken turn opens with it, and a turn's end
settles it. The note's state is then whether the answer has reached
the parent, and ``take`` and ``result`` withdraw a note still pending
so an answer is never handed over twice.
"""

from __future__ import annotations

import threading
import time

import pytest

from nontainer import SessionsError, Store
from nontainer.inbox import Inbox
from nontainer.sessions import Sessions, answer_notes, until_settled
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


class Echo:
    """Writes a file named for the task and answers ``did <task>``."""

    def __init__(self, store):
        self.store = store
        self.gate: threading.Event | None = None

    def run(self, session, task, *, budget=None):
        if self.gate is not None:
            assert self.gate.wait(10), "the test never opened the gate"
        child = self.store.open(session)
        try:
            child.files.write("/workspace/notes.md", f"{task}\n")
        finally:
            child.close()
        return f"did {task}"


def landed(helper, name, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = next(j for j in helper.list() if j.name == name)
        if job.status != "running":
            return job
        time.sleep(0.01)
    raise AssertionError(f"job {name} never landed")


@pytest.fixture
def helper(store, parent):
    inbox = Inbox()
    with Sessions(parent, Echo(store), inbox=inbox) as sessions:
        yield sessions


def test_an_answer_lands_as_a_mechanism_note(helper):
    job = helper.ask("polish")
    landed(helper, job.name)
    [note] = helper.inbox.pending()
    assert note.kind == "mechanism" and note.label == f"delegate {job.name}"
    assert note.job == job.name and str(note.answer) == "did polish"
    assert note.id.startswith(f"answer:{job.name}:")
    assert "did polish" in note.text and "ws-git" in note.text


def test_the_notes_state_is_whether_the_answer_reached_the_parent(helper):
    job = helper.ask("polish")
    landed(helper, job.name)
    assert helper.wait(timeout=0) == [job.name]
    assert helper.outstanding() == [job.name]

    helper.inbox.drain()  # delivered at a tool result
    assert helper.wait(timeout=0) == []  # nothing left to collect
    assert helper.take() == []
    assert helper.outstanding() == [job.name]  # the turn has not ended

    helper.inbox.settle()  # the turn ends
    assert helper.outstanding() == []


def test_take_withdraws_the_note_so_it_is_not_delivered_too(helper):
    job = helper.ask("polish")
    landed(helper, job.name)
    assert [(n, str(a)) for n, a in helper.take()] == [(job.name, "did polish")]
    assert helper.inbox.pending() == []
    assert helper.take() == []
    assert helper.outstanding() == []


def test_take_and_a_tool_result_racing_hand_the_answer_over_once(store, parent):
    for _ in range(20):
        inbox = Inbox()
        with Sessions(parent, Echo(store), inbox=inbox) as helper:
            job = helper.ask("polish")
            landed(helper, job.name)
            barrier = threading.Barrier(2)
            got: list[str] = []

            def take():
                barrier.wait()
                got.extend(n for n, _ in helper.take())

            def drain():
                barrier.wait()
                got.extend(note.job for note in inbox.drain())

            threads = [threading.Thread(target=f) for f in (take, drain)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            assert got == [job.name]


def test_a_tool_result_delivering_mid_take_wins(helper):
    """``take`` reads the note pending, and a tool result drains it
    before ``take`` withdraws it: the delivery wins, and ``take`` hands
    over nothing."""
    job = helper.ask("polish")
    landed(helper, job.name)
    inbox = helper.inbox
    real_withdraw = inbox.withdraw
    delivered: list[str] = []

    def drain_first(note_id):
        delivered.extend(note.job for note in inbox.drain())
        return real_withdraw(note_id)

    inbox.withdraw = drain_first
    assert helper.take() == []
    assert delivered == [job.name]


def test_result_withdraws_a_pending_note(helper):
    job = helper.ask("polish")
    landed(helper, job.name)
    assert str(helper.result(job.name)) == "did polish"
    assert helper.inbox.pending() == []
    assert helper.outstanding() == []


def test_result_leaves_a_note_already_delivered(helper):
    job = helper.ask("polish")
    landed(helper, job.name)
    [delivered] = helper.inbox.drain()
    assert str(helper.result(job.name)) == "did polish"
    assert [n.id for n in helper.inbox.delivered()] == [delivered.id]


def test_a_resume_withdraws_the_answer_it_carries(helper):
    """The unread answer is kept as a prior first, its note withdrawn
    second, and the job's next answer carries it."""
    job = helper.ask("first")
    landed(helper, job.name)
    [old] = helper.inbox.pending()
    helper.ask("second", resume=job.name, wait=False)
    states = {row.id: row.state for row in helper.inbox.store.rows()}
    assert states[old.id] == "withdrawn"
    landed(helper, job.name)
    [new] = helper.inbox.pending()
    assert new.id != old.id
    assert str(new.answer).startswith("did first") and str(new.answer).endswith(
        "did second"
    )


def test_an_answer_read_while_the_job_went_on_is_not_carried_again(helper):
    """Heard is decided when the folding run lands: an answer whose note
    a turn got to first is left out of the fold."""
    job = helper.ask("first")
    landed(helper, job.name)
    gate = threading.Event()
    helper._runner.gate = gate
    helper.ask("second", resume=job.name, wait=False)
    # the resume withdrew the note; put it back as delivered, as if a
    # turn had drained it just before the withdrawal
    [old] = [r for r in helper.inbox.store.rows() if r.state == "withdrawn"]

    def deliver(rows, read):
        for row in rows:
            if row.id == old.id:
                row.state, row.attempt = "delivered", "a-turn"
        return None, {}, set()

    helper.inbox.store.change(deliver)
    gate.set()
    landed(helper, job.name)
    [new] = helper.inbox.pending()
    assert str(new.answer) == "did second"


def test_a_sweep_withdraws_the_answers_it_expires(helper, store):
    job = helper.ask("polish")
    landed(helper, job.name)
    then = time.time() - 120

    def rewind(rows, read):
        from dataclasses import replace

        row = rows[job.name]
        rows[job.name] = replace(row, job=replace(row.job, touched=then))
        return None, {}, set()

    helper.ledger.change(rewind)
    assert helper.sweep(idle=60, min_age=0) == [job.name]
    assert helper.inbox.pending() == []


def _age(helper, name, seconds):
    from dataclasses import replace

    then = time.time() - seconds

    def rewind(rows, read):
        row = rows[name]
        rows[name] = replace(row, job=replace(row.job, touched=then))
        return None, {}, set()

    helper.ledger.change(rewind)


def test_receiving_an_answer_note_keeps_its_branch_from_the_sweep(helper, store):
    """Retention is an idle TTL from when the caller last dealt with the
    job, and receiving the answer is dealing with it: a note in flight
    is never swept, and settling it touches the job."""
    job = helper.ask("polish")
    landed(helper, job.name)
    _age(helper, job.name, 120)  # it ran longer than the idle TTL
    helper.inbox.drain()  # a turn is reading it now
    assert helper.sweep(idle=60, min_age=0) == []
    helper.inbox.settle()  # the turn ends
    assert helper.sweep(idle=60, min_age=0) == []
    [seen] = helper.list()
    assert seen.touched > time.time() - 5
    assert helper.outstanding() == []
    _age(helper, job.name, 120)
    assert helper.sweep(idle=60, min_age=0) == [job.name]


def test_a_child_with_a_long_name_still_gets_its_note(helper):
    long = "x" * 190
    job = helper.ask("polish", name=long)
    landed(helper, job.name)
    [note] = helper.inbox.pending()
    assert len(note.id) <= 200 and note.job == job.name
    assert str(helper.result(job.name)) == "did polish"
    assert helper.inbox.pending() == []  # withdrawn under the same id


def test_answer_notes_has_nothing_for_a_helper_with_an_inbox(helper):
    job = helper.ask("polish")
    landed(helper, job.name)
    assert answer_notes(helper, helper.inbox) == []
    assert [n.job for n in helper.inbox.pending()] == [job.name]


def test_an_answer_whose_note_could_not_be_put_is_put_later(store, parent):
    inbox = Inbox()
    real_put = inbox.put
    failures = [RuntimeError("inbox unavailable")]

    def flaky_put(*args, **kwargs):
        if failures:
            raise failures.pop()
        return real_put(*args, **kwargs)

    inbox.put = flaky_put
    with Sessions(parent, Echo(store), inbox=inbox) as helper:
        job = helper.ask("polish")
        # waited for in the ledger itself: every verb puts what is missing
        deadline = time.time() + 10
        while helper.ledger.rows()[job.name].job.status == "running":
            assert time.time() < deadline
            time.sleep(0.01)
        assert inbox.pending() == []  # the put failed when it landed
        assert helper.outstanding() == [job.name]  # the next verb puts it
        [note] = inbox.pending()
        assert str(note.answer) == "did polish"
        helper.list()
        assert len(inbox.pending()) == 1  # put once


def test_a_delegate_is_woken_by_an_answer_note(store, parent):
    inbox = Inbox()
    with Sessions(parent, Echo(store), inbox=inbox) as helper:
        seen: list[str] = []

        def run_turn(prompt):
            if prompt is not None:
                helper.ask("polish")
                return "waiting"
            seen.extend(str(note.answer) for note in inbox.drain())
            inbox.settle()
            return "read it"

        settled = until_settled(run_turn, helper, inbox, prompt="go", poll=0.05)
    assert settled.reply == "read it" and seen == ["did polish"]


def test_settling_waits_out_an_answer_another_turn_is_reading(store, parent):
    """An answer delivered under another attempt is outstanding until
    that turn settles it, with no delegate running to wait on: the loop
    waits on the inbox rather than spinning."""
    inbox = Inbox()
    with Sessions(parent, Echo(store), inbox=inbox) as helper:
        job = helper.ask("polish")
        landed(helper, job.name)
        elsewhere = Inbox(store=inbox.store)
        elsewhere.drain()  # another turn is reading the answer
        looks = []
        real = helper.outstanding

        def counted():
            looks.append(1)
            return real()

        helper.outstanding = counted
        threading.Timer(0.3, elsewhere.settle).start()
        started = time.monotonic()
        settled = until_settled(
            lambda prompt: "done", helper, inbox, prompt="go", poll=0.05
        )
    assert settled.reply == "done" and settled.wakes == 0
    assert time.monotonic() - started >= 0.3
    assert len(looks) < 30  # a wait each look, not a spin


def test_an_inbox_is_the_sessions_own(store, parent):
    with pytest.raises(SessionsError, match="store.inbox\\('analyst'\\)"):
        Sessions(parent, Echo(store), inbox=store.inbox("someone-else"))


def test_a_shared_ledger_needs_a_shared_inbox(store, parent):
    with pytest.raises(SessionsError, match="shared inbox"):
        Sessions(
            parent,
            Echo(store),
            ledger=store.ledger("analyst"),
            inbox=Inbox(),
        )


def test_an_orphan_is_noted_once_in_a_shared_inbox(store, parent):
    from nontainer.ledger import JobRow
    from nontainer.protocol import Job

    def plant(rows, read):
        rows["analyst.ghost"] = JobRow(
            Job(name="analyst.ghost", task="lost", started=1.0),
            "dead.1",
            owner="dead",
            beat=1.0,
        )
        return None, {}, set()

    store.ledger("analyst").change(plant)
    helpers = [
        Sessions(
            parent,
            Echo(store),
            ledger=store.ledger("analyst"),
            inbox=store.inbox("analyst"),
        )
        for _ in range(3)
    ]
    try:
        notes = store.inbox("analyst").pending()
        assert [n.job for n in notes] == ["analyst.ghost"]
        assert notes[0].answer.provenance["orphaned"]
    finally:
        for h in helpers:
            h.close()


def test_the_agno_toolset_puts_its_helpers_answers_in_its_inbox(parent, store):
    from nontainer.adapters.tools import Toolset

    inbox = Inbox()
    toolset = Toolset(parent, sessions=Echo(store), inbox=inbox)
    try:
        assert toolset.sessions.inbox is inbox
    finally:
        toolset.sessions.close()
