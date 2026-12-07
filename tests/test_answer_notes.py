"""A delegate's answer lands in its parent's inbox as a note.

``Sessions(..., inbox=)`` puts every answer into the inbox the moment
it lands, under an id naming the run, so delivery is the inbox's: a
tool result drains it, a woken turn opens with it, and a turn's end
settles it. The note's state is then whether the answer has reached
the parent. ``result`` only reads; the agent's ``sessions result``
withdraws a note still pending, so the answer isn't said twice.
"""

from __future__ import annotations

import threading
import time

import pytest
from delegate_notes import answered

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
    assert answered(helper) == [job.name]
    assert helper._outstanding() == [job.name]

    helper.inbox.drain()  # delivered at a tool result
    assert answered(helper) == []
    assert helper._outstanding() == [job.name]  # the turn has not ended

    helper.inbox.settle()  # the turn ends
    assert helper._outstanding() == []


def test_the_result_verb_withdraws_the_note_so_it_is_not_delivered_too(helper):
    job = helper.ask("polish")
    landed(helper, job.name)
    assert "did polish" in run_action(helper, "result", name=job.name)
    assert helper.inbox.pending() == []
    assert helper._outstanding() == []


def test_result_is_a_read_and_leaves_the_note(helper):
    job = helper.ask("polish")
    landed(helper, job.name)
    assert str(helper.result(job.name)) == "did polish"
    assert answered(helper) == [job.name]


def test_the_result_verb_leaves_a_note_already_delivered(helper):
    job = helper.ask("polish")
    landed(helper, job.name)
    [delivered] = helper.inbox.drain()
    assert "did polish" in run_action(helper, "result", name=job.name)
    assert [n.id for n in helper.inbox.delivered()] == [delivered.id]


def test_the_result_verb_takes_back_the_note_of_the_answer_it_returns(helper):
    """A resume that lands while the verb reads leaves the new answer's
    note pending: the verb takes back only the note of the answer it
    hands over."""
    job = helper.ask("first")
    landed(helper, job.name)
    helper.inbox.drain()
    helper.inbox.settle()
    answers = helper._ledger.answers
    resumed: list[bool] = []

    def reading(runs):
        read = answers(runs)
        if not resumed:
            resumed.append(True)
            helper.ask("second", resume=job.name, wait=False)
            landed(helper, job.name)
        return read

    helper._ledger.answers = reading
    assert "did first" in run_action(helper, "result", name=job.name)
    [new] = helper.inbox.pending()
    assert str(new.answer) == "did second"


def test_the_result_verb_before_the_note_is_put_keeps_it_from_being_put(
    helper, monkeypatch
):
    """The verb can read an answer recorded and not yet noted; the
    run's own put that follows adds nothing, so the answer isn't said
    twice."""
    post = Sessions._post
    hooked: list[bool] = []
    collected: list[str] = []

    def posting(self, name, run, answer):
        if not hooked:  # the run's own put, before it goes in
            hooked.append(True)
            collected.append(str(self._collect(name)))
        return post(self, name, run, answer)

    monkeypatch.setattr(Sessions, "_post", posting)
    job = helper.ask("polish")
    landed(helper, job.name)
    assert collected == ["did polish"]
    assert helper.inbox.pending() == []
    assert helper._outstanding() == []


def test_the_result_verb_after_a_failed_put_keeps_a_reconcile_from_putting_it(
    store, parent
):
    inbox = Inbox()
    put = inbox.put
    failing = [True]

    def flaky(*args, **kwargs):
        if failing[0]:
            failing[0] = False
            raise OSError("the inbox is down")
        return put(*args, **kwargs)

    inbox.put = flaky
    with Sessions(parent, Echo(store), inbox=inbox) as helper:
        job = helper.ask("polish")
        # waited for in the ledger itself: every verb puts what is missing
        deadline = time.time() + 10
        while helper.ledger.rows()[job.name].job.status == "running":
            assert time.time() < deadline
            time.sleep(0.01)
        assert inbox.pending() == []  # the put failed when it landed
        assert "did polish" in run_action(helper, "result", name=job.name)
        helper._reconcile()
        assert inbox.pending() == []
        assert helper._outstanding() == []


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
    _age(helper, job.name, 120)
    assert helper.sweep(idle=60, min_age=0) == [job.name]
    assert helper.inbox.pending() == []


def _age(helper, name, seconds):
    from dataclasses import replace

    then = time.time() - seconds

    def rewind(rows, read):
        row = rows[name]
        finished = then if row.job.finished is not None else None
        rows[name] = replace(row, job=replace(row.job, touched=then, finished=finished))
        return None, {}, set()

    helper.ledger.change(rewind)


def test_an_answer_note_being_read_keeps_its_branch_from_the_sweep(helper, store):
    """A turn reading the answer may merge its branch next, so a note in
    flight is never swept. Once it is settled, the job's own idle clock
    (its last ask, keep or run) decides: hearing it changes nothing."""
    job = helper.ask("polish")
    landed(helper, job.name)
    _age(helper, job.name, 120)
    helper.inbox.drain()  # a turn is reading it now
    assert helper.sweep(idle=60, min_age=0) == []
    helper.inbox.settle()  # the turn ends
    assert helper._outstanding() == []
    assert helper.sweep(idle=60, min_age=0) == [job.name]


def test_a_child_with_a_long_name_still_gets_its_note(helper):
    long = "x" * 190
    job = helper.ask("polish", name=long)
    landed(helper, job.name)
    [note] = helper.inbox.pending()
    assert len(note.id) <= 200 and note.job == job.name
    assert "did polish" in run_action(helper, "result", name=job.name)
    assert helper.inbox.pending() == []  # withdrawn under the same id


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
        assert helper._outstanding() == [job.name]  # the next verb puts it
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
        real = helper._outstanding

        def counted():
            looks.append(1)
            return real()

        helper._outstanding = counted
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
