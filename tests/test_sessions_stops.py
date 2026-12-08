"""A delegate's run is a call in the call table, so the stops that reach
calls reach it: a ``ws-ps kill`` of its row, the stop of the turn that
asked, and a quiet cancel of that turn's run, which unsays the delegate
it asked for."""

from __future__ import annotations

import threading

import pytest
from delegate_notes import heard

from nontainer import Store
from nontainer.adapters.tools import NOT_RUN, Toolset
from nontainer.inbox import Inbox
from nontainer.sessions import Sessions


class Gated:
    """Answers ``did <task>`` once ``gate`` opens (at once when unset)."""

    def __init__(self) -> None:
        self.gate: threading.Event | None = threading.Event()
        self.started = threading.Semaphore(0)

    def run(self, session, task, *, budget=None):
        self.started.release()
        if self.gate is not None:
            assert self.gate.wait(10), "the test never opened the gate"
        return f"did {task}"


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store")
    yield s
    s.close()


@pytest.fixture
def ws(store):
    w = store.open("lead")
    w.files.write("/workspace/notes.md", "# notes\n")
    w.commit()
    yield w
    w.close()


@pytest.fixture
def made(ws):
    """``make(runner)``: a toolset whose sessions helper runs ``runner``,
    closed with the test."""
    built: list[Toolset] = []

    def make(runner) -> Toolset:
        inbox = Inbox()
        toolset = Toolset(ws, sessions=Sessions(ws, runner, inbox=inbox), inbox=inbox)
        built.append(toolset)
        return toolset

    yield make
    for toolset in built:
        toolset.sessions.close()


def _ask(toolset: Toolset, task: str, **arguments) -> str:
    """Ask a delegate through the tool, as the agent does; the child's
    name."""
    before = {job.name for job in toolset.sessions.list()}
    out = toolset.sessions_action("ask", task=task, **arguments)
    assert not out.is_error, out.text
    if "resume" in arguments:
        return arguments["resume"]
    (name,) = {job.name for job in toolset.sessions.list()} - before
    return name


def _child(toolset: Toolset, name: str):
    return toolset.call_table.records.rows().children[name]


def _settle(toolset: Toolset, call_id: str) -> None:
    toolset.call_table.wait(call_id, timeout=10)


def test_a_delegates_row_records_the_turn_that_asked(ws, made):
    runner = Gated()
    runner.gate = None
    toolset = made(runner)
    turn = ws.turns.begin("r1")
    name = _ask(toolset, "read the notes")
    turn.end("completed")
    (row,) = toolset.call_table.calls()
    assert (row.scope, row.run) == (turn.scope, "r1")
    assert _child(toolset, name).run == "r1"
    (job,) = toolset.sessions.list()
    assert job.call == row.id


def test_a_stop_of_the_turn_stops_its_delegates_and_not_earlier_ones(ws, made):
    runner = Gated()
    toolset = made(runner)
    first = ws.turns.begin("r1")
    earlier = _ask(toolset, "survey the repo")
    first.end("completed")
    second = ws.turns.begin("r2")
    later = _ask(toolset, "draft the plan")
    assert runner.started.acquire(timeout=10)
    assert runner.started.acquire(timeout=10)
    second.end("cancelled")
    table = toolset.call_table
    assert table.get("t2").kill_requested and not table.get("t1").kill_requested
    runner.gate.set()
    _settle(toolset, "t1")
    _settle(toolset, "t2")
    jobs = {job.name: job for job in toolset.sessions.list()}
    assert jobs[earlier].status == "answered" and jobs[later].status == "killed"
    assert (table.get("t1").state, table.get("t2").state) == ("done", "killed")
    heard(toolset.sessions, at_least=2)
    told = {note.answer.branch: note for note in toolset.inbox.pending()}
    assert told[earlier].answer.text == "did survey the repo"
    assert "was stopped before it answered" in told[later].answer.text


def test_a_forked_only_stop_leaves_the_turns_delegates_to_its_end(ws, made):
    """A harness stopping a turn's forked calls at once
    (``stop="forked"``) closes the turn's scope, so a later ask runs
    nothing, but leaves the delegate running until the turn ends: its
    run is stopped then, and the agent is told so."""
    runner = Gated()
    toolset = made(runner)
    turn = ws.turns.begin("r1")
    name = _ask(toolset, "draft the plan")
    assert runner.started.acquire(timeout=10)
    table = toolset.call_table
    assert table.cancel(scopes=[turn.scope], stop="forked") == []
    assert not table.get("t1").kill_requested
    (job,) = toolset.sessions.list()
    assert job.status == "running"
    out = toolset.sessions_action("ask", task="and the tests")
    assert out.is_error and out.text == NOT_RUN
    turn.end("cancelled")
    assert table.get("t1").kill_requested
    runner.gate.set()
    _settle(toolset, "t1")
    (job,) = toolset.sessions.list()
    assert job.name == name and job.status == "killed"
    heard(toolset.sessions, at_least=1)
    (note,) = toolset.inbox.pending()
    assert "was stopped before it answered" in note.answer.text


def test_a_waited_ask_ends_with_the_stop_of_its_turn(ws, made):
    runner = Gated()
    toolset = made(runner)
    turn = ws.turns.begin("r1")
    box: dict[str, object] = {}

    def wait() -> None:
        box["out"] = toolset.sessions_action("ask", task="survey", wait=True)

    thread = threading.Thread(target=wait, daemon=True)
    thread.start()
    assert runner.started.acquire(timeout=10)
    toolset.call_table.cancel(scopes=[turn.scope])
    thread.join(5)
    assert not thread.is_alive()
    assert "was stopped before it answered" in box["out"].text
    runner.gate.set()
    turn.end("cancelled")


def test_an_ask_in_a_stopped_turn_runs_nothing(ws, made, store):
    runner = Gated()
    runner.gate = None
    toolset = made(runner)
    turn = ws.turns.begin("r1")
    turn.end("cancelled")  # an ask still on its way finds the scope closed
    before = set(store.sessions())
    out = toolset.sessions_action("ask", task="read the notes")
    assert out.is_error and out.text == NOT_RUN
    assert toolset.sessions.list() == []
    assert toolset.call_table.calls() == []
    assert toolset.call_table.records.rows().children == {}
    assert set(store.sessions()) == before  # nothing was forked


def test_a_stop_while_the_fork_is_made_leaves_no_branch(ws, made, store, monkeypatch):
    runner = Gated()
    runner.gate = None
    toolset = made(runner)
    turn = ws.turns.begin("r1")
    fork = Sessions._fork

    def forking(self, *args, **kwargs):
        forked = fork(self, *args, **kwargs)
        toolset.call_table.cancel(scopes=[turn.scope])  # the stop comes now
        return forked

    monkeypatch.setattr(Sessions, "_fork", forking)
    before = set(store.sessions())
    out = toolset.sessions_action("ask", task="read the notes", name="late")
    assert out.is_error and out.text == NOT_RUN
    assert set(store.sessions()) == before
    assert toolset.call_table.calls() == []
    assert toolset.call_table.records.rows().children == {}
    turn.end("cancelled")


def test_a_run_named_late_is_recorded_on_the_child(ws, made):
    """A loop that learns its run's id once the run has started binds it
    then; a delegate asked before that gets the run with its rows."""
    runner = Gated()
    runner.gate = None
    toolset = made(runner)
    turn = ws.turns.begin()
    name = _ask(toolset, "survey the repo")
    assert _child(toolset, name).run is None
    turn.bind("r1")
    assert _child(toolset, name).run == "r1"
    assert toolset.call_table.get("t1").run == "r1"
    _settle(toolset, "t1")
    turn.end("completed")
    toolset.call_table.cancel(runs=["r1"], quiet=True)
    assert _child(toolset, name).unsaid
    assert toolset.sessions.list() == []


def test_a_resume_in_a_stopped_turn_leaves_the_delegate_as_it_was(ws, made):
    runner = Gated()
    runner.gate = None
    toolset = made(runner)
    name = _ask(toolset, "read the notes", wait=True)
    before = _child(toolset, name)
    turn = ws.turns.begin("r1")
    turn.end("interrupted")
    out = toolset.sessions_action("ask", task="and the docs", resume=name)
    assert out.is_error and out.text == NOT_RUN
    assert len(toolset.call_table.calls()) == 1
    assert _child(toolset, name) == before


def test_a_follow_up_whose_turn_stops_as_its_note_goes_in_is_refused(
    ws, made, store, monkeypatch
):
    """The stop lands between the note going into the delegate's inbox
    and the ask being recorded on its run: the ask is refused, and its
    note taken back."""
    runner = Gated()
    toolset = made(runner)
    first = ws.turns.begin("r1")
    name = _ask(toolset, "one", name="editor")
    first.end("completed")
    assert runner.started.acquire(timeout=10)
    second = ws.turns.begin("r2")
    put = Inbox.put

    def putting(self, *args, **kwargs):
        note = put(self, *args, **kwargs)
        if self.name == name:
            # the follow-up is in the delegate's inbox: the turn asking stops
            toolset.call_table.cancel(scopes=[second.scope])
        return note

    monkeypatch.setattr(Inbox, "put", putting)
    out = toolset.sessions_action("ask", task="two", resume=name)
    monkeypatch.undo()
    assert out.is_error and out.text == NOT_RUN
    (row,) = toolset.call_table.calls()
    assert row.asks == ()
    assert store.inbox(name).pending() == []
    runner.gate.set()
    _settle(toolset, row.id)
    second.end("cancelled")
    assert toolset.sessions.result(name).text == "did one"


def test_a_quiet_cancel_unsays_a_running_delegate(ws, made):
    runner = Gated()
    toolset = made(runner)
    turn = ws.turns.begin("r1")
    name = _ask(toolset, "survey the repo")
    assert runner.started.acquire(timeout=10)
    turn.end("completed")
    assert toolset.call_table.cancel(runs=["r1"], quiet=True) == ["t1"]
    assert _child(toolset, name).unsaid
    assert toolset.sessions.list() == []
    runner.gate.set()
    _settle(toolset, "t1")
    row = toolset.call_table.get("t1")
    assert row.state == "killed" and row.quiet
    assert toolset.inbox.pending() == []


def test_a_quiet_cancel_takes_back_a_finished_delegates_note(ws, made):
    runner = Gated()
    runner.gate = None
    toolset = made(runner)
    turn = ws.turns.begin("r1")
    name = _ask(toolset, "survey the repo")
    _settle(toolset, "t1")
    assert heard(toolset.sessions) == [name]
    turn.end("completed")
    assert toolset.call_table.cancel(runs=["r1"], quiet=True) == []
    assert toolset.inbox.pending() == []
    assert toolset.sessions.list() == []


def test_a_resume_says_an_unsaid_delegate_again(ws, made):
    runner = Gated()
    runner.gate = None
    toolset = made(runner)
    first = ws.turns.begin("r1")
    name = _ask(toolset, "survey the repo")
    _settle(toolset, "t1")
    first.end("completed")
    toolset.call_table.cancel(runs=["r1"], quiet=True)
    second = ws.turns.begin("r2")
    _ask(toolset, "again, briefly", resume=name, wait=True)
    second.end("completed")
    child = _child(toolset, name)
    assert not child.unsaid and child.run == "r2"
    assert [job.name for job in toolset.sessions.list()] == [name]


def test_a_cut_of_a_later_turn_keeps_a_delegate_asked_earlier(ws, made):
    runner = Gated()
    runner.gate = None
    toolset = made(runner)
    first = ws.turns.begin("r1")
    name = _ask(toolset, "survey the repo", wait=True)
    first.end("completed")
    third = ws.turns.begin("r3")
    _ask(toolset, "again, briefly", resume=name, wait=True)
    third.end("completed")
    toolset.call_table.cancel(runs=["r3"], quiet=True)
    child = _child(toolset, name)
    assert not child.unsaid and child.run == "r1"
    assert [job.name for job in toolset.sessions.list()] == [name]


def test_a_kill_tells_the_stopped_run_in_a_note(ws, made):
    runner = Gated()
    toolset = made(runner)
    name = _ask(toolset, "survey the repo")
    assert runner.started.acquire(timeout=10)
    said = toolset.terminal("ws-ps kill t1").text
    assert "t1: stopping lead." in said
    runner.gate.set()
    _settle(toolset, "t1")
    assert heard(toolset.sessions) == [name]
    (note,) = toolset.inbox.pending()
    assert note.call == "t1"
    assert "was stopped before it answered" in note.answer.text
    assert note.answer.provenance["killed"]
