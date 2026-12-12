"""Retention for delegate branches: idle TTL and pins.

A delegate leaves a branch behind and nothing here deletes one on its
own — the embedder schedules the call table's ``sweep(idle=...)``
beside its other reapers, the way it schedules ``store.clean()``. What
the file asserts is which branches that sweep may take (finished,
unpinned, idle for long enough), what it leaves alone (a running job, a
pinned one, a job the caller just read, and every branch the table does
not name), and how a job whose branch is gone answers afterwards. The
same sweep takes the scratch sessions held and lost calls left.
"""

import threading
import time
from dataclasses import replace

import pytest
from delegate_notes import age, heard

from nontainer import BranchExpired, Store, Workspace
from nontainer.calltable import Call
from nontainer.inbox import Inbox
from nontainer.providers import KvgitProvider
from nontainer.sessions import Sessions, render_jobs, run_action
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
    ws.files.write("/workspace/report.md", "# Rates\n\nnorth 4, south 7\n")
    ws.index.commit("seed")
    yield ws
    ws.close()


class Scripted:
    """A runner that opens the child, writes one file, and answers."""

    def __init__(self, store, text="done"):
        self.store = store
        self.text = text

    def run(self, session, task, *, budget=None):
        child = self.store.open(session)
        try:
            child.files.write("/workspace/notes.md", f"{task}\n")
        finally:
            child.close()
        return self.text


def test_a_finished_unpinned_job_past_idle_is_swept(parent, store):
    """The branch goes, the job stays and says why it has nothing to
    read."""
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        answer = sessions.ask("write notes", wait=True)
        name = answer.branch
        assert name in store.sessions()

        age(sessions, name, 120)
        swept = sessions.calls.sweep(idle=60, min_age=0)

        assert swept == [name]
        assert name not in store.sessions()
        job = sessions.list()[0]
        assert job.status == "expired"
        assert job.finished is not None  # when the run ended, not when it went
        with pytest.raises(BranchExpired, match="sessions ask"):
            sessions.result(name)


def test_a_pinned_job_is_spared_by_the_sweep(parent, store):
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        name = sessions.ask("write notes", wait=True).branch
        sessions.pin(name)
        age(sessions, name, 120)

        assert sessions.calls.sweep(idle=60, min_age=0) == []
        assert name in store.sessions()
        assert sessions.result(name).text == "done"


def test_a_running_job_is_not_swept(parent, store):
    """A branch a run is driving is not idle, whatever the clock says:
    the runner is still writing to it."""
    started = threading.Event()
    release = threading.Event()

    class Slow:
        def run(self, session, task, *, budget=None):
            started.set()
            release.wait(5)
            return "late"

    with Sessions(parent, Slow(), inbox=Inbox()) as sessions:
        job = sessions.ask("go")
        started.wait(5)
        age(sessions, job.name, 120)

        assert sessions.calls.sweep(idle=60, min_age=0) == []
        assert job.name in store.sessions()

        release.set()
        sessions.close()


def test_reading_an_answer_leaves_the_idle_clock_alone(parent, store):
    """A read changes nothing: idleness runs from the job's last ask,
    pin or run, and reading its answer is none of those."""
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        name = sessions.ask("write notes", wait=True).branch
        age(sessions, name, 120)

        sessions.result(name)

        assert sessions.calls.sweep(idle=60, min_age=0) == [name]


def test_a_pin_after_the_sweep_is_refused(parent, store):
    """There is nothing left to pin, and saying so beats recording a
    flag over a branch that is gone."""
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        name = sessions.ask("write notes", wait=True).branch
        age(sessions, name, 120)
        sessions.calls.sweep(idle=60, min_age=0)

        with pytest.raises(BranchExpired, match="already swept"):
            sessions.pin(name)
        assert sessions.list()[0].pinned is False


def test_an_unpin_puts_the_job_back_in_the_sweep(parent, store):
    """A pin lasts until it is taken back, and taking it back is
    dealing with the delegate: its idle time counts from then."""
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        name = sessions.ask("write notes", wait=True).branch
        sessions.pin(name)
        age(sessions, name, 120)
        assert sessions.calls.sweep(idle=60, min_age=0) == []

        job = sessions.pin(name, pinned=False)
        assert job.pinned is False
        assert sessions.list()[0].pinned is False
        assert sessions.calls.sweep(idle=60, min_age=0) == []  # touched just now

        age(sessions, name, 120)
        assert sessions.calls.sweep(idle=60, min_age=0) == [name]


def test_unpinning_a_swept_job_changes_nothing(parent, store):
    """The branch is already gone, so there is no pin to take back:
    the job comes back as it is, still expired."""
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        name = sessions.ask("write notes", wait=True).branch
        age(sessions, name, 120)
        sessions.calls.sweep(idle=60, min_age=0)

        job = sessions.pin(name, pinned=False)
        assert job.status == "expired"
        assert job.pinned is False


def test_a_spared_job_waits_for_the_next_sweep(parent, store):
    """``spare`` holds a job back from one sweep without flagging it:
    the next sweep that does not spare it takes it."""
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        first = sessions.ask("one", name="beta", wait=True).branch
        second = sessions.ask("two", name="alpha", wait=True).branch
        for name in (first, second):
            age(sessions, name, 120)

        assert sessions.calls.sweep(idle=60, min_age=0, spare=[first]) == [second]
        assert first in store.sessions()
        jobs = {job.name: job for job in sessions.list()}
        assert jobs[first].status != "expired"
        assert jobs[first].pinned is False

        assert sessions.calls.sweep(idle=60, min_age=0) == [first]


def test_spare_names_children_in_full(parent, store):
    """The table knows its children by their full names, as
    ``store.sessions()`` lists them: one name as well as a list, and a
    name no child has is ignored."""
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        name = sessions.ask("write notes", name="backend", wait=True).branch
        assert name == "analyst.backend"
        age(sessions, name, 120)

        assert sessions.calls.sweep(idle=60, min_age=0, spare=[name, "nobody"]) == []
        assert sessions.calls.sweep(idle=60, min_age=0, spare=name) == []
        assert sessions.calls.sweep(idle=60, min_age=0) == [name]


def test_resuming_an_expired_job_is_refused(parent, store):
    """A resume needs the branch, and the branch is what the sweep
    took."""
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        name = sessions.ask("write notes", wait=True).branch
        age(sessions, name, 120)
        sessions.calls.sweep(idle=60, min_age=0)

        with pytest.raises(BranchExpired, match="nothing to resume"):
            sessions.ask("more notes", resume=name)


def test_base_still_answers_for_an_expired_job(parent, store):
    """The fork point is recorded, not read off the branch, so where a
    delegate started survives the branch it worked on."""
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        name = sessions.ask("write notes", wait=True).branch
        base = sessions.base(name)
        age(sessions, name, 120)
        sessions.calls.sweep(idle=60, min_age=0)

        assert sessions.base(name) == base


def test_the_sweep_returns_every_name_it_took_sorted(parent, store):
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        first = sessions.ask("one", name="beta", wait=True).branch
        second = sessions.ask("two", name="alpha", wait=True).branch
        third = sessions.ask("three", name="gamma", wait=True).branch
        for name in (first, second):
            age(sessions, name, 120)

        assert sessions.calls.sweep(idle=60, min_age=0) == sorted([first, second])
        assert third in store.sessions()


def test_a_helper_without_a_store_cannot_sweep():
    """Deletion is a store verb, and a workspace built straight from a
    provider belongs to no store to ask."""
    ws = Workspace(KvgitProvider.open(None, session="solo"))
    try:
        with Sessions(ws, Scripted(None), inbox=Inbox()) as sessions:
            with pytest.raises(ValueError, match="without store="):
                sessions.calls.sweep(idle=0)
    finally:
        ws.close()


def test_a_delegates_own_delegate_is_not_the_parents_to_sweep(parent, store):
    """Ownership is what the embedder recorded, never what a name looks
    like: the dot in ``analyst.otter.finch`` is a scoping convention,
    and a branch beside a job is nobody's to guess at."""
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        name = sessions.ask("write notes", wait=True).branch
        grandchild = store.fork(name, f"{name}.finch")
        grandchild.close()
        beside = store.open(f"{name}-notes")
        beside.files.write("/workspace/mine.md", "a human's\n")
        beside.close()

        age(sessions, name, 120)
        assert sessions.calls.sweep(idle=60, min_age=0) == [name]

        assert name not in store.sessions()
        assert f"{name}.finch" in store.sessions()
        assert f"{name}-notes" in store.sessions()


def test_a_second_sweep_leaves_an_expired_job_alone(parent, store):
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        name = sessions.ask("write notes", wait=True).branch
        age(sessions, name, 120)
        assert sessions.calls.sweep(idle=60, min_age=0) == [name]

        age(sessions, name, 120)
        assert sessions.calls.sweep(idle=60, min_age=0) == []


def test_the_tool_surface_reads_an_expired_job(parent, store):
    """What the model sees: the status in the listing, and a refusal in
    prose rather than a traceback."""
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        name = sessions.ask("write notes", wait=True).branch
        age(sessions, name, 120)
        sessions.calls.sweep(idle=60, min_age=0)

        assert "expired" in render_jobs(sessions.list())
        text = run_action(sessions, "result", name=name)
        assert "expired" in text and "sessions ask" in text
        assert "Traceback" not in text


def test_one_sweep_takes_a_held_calls_session_and_an_idle_delegate(parent, store):
    """Calls and delegates share the table, so one sweep covers both:
    the scratch session a held call left, once the call has been over
    for ``idle`` seconds, and an idle delegate's branch."""
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        name = sessions.ask("write notes", wait=True).branch
        age(sessions, name, 120)
        held = store.fork("analyst", "analyst.call-t9")
        held.close()
        then = time.time() - 120

        def plant(rows, read):
            rows.calls["t9"] = Call(
                id="t9",
                tool="run_python",
                summary="print(1)",
                state="held",
                started=then,
                finished=then,
                fork="analyst.call-t9",
            )
            return None, {}, set()

        sessions.calls.records.change(plant)

        assert sessions.calls.sweep(idle=60, min_age=0) == sorted(
            [name, "analyst.call-t9"]
        )
        assert "analyst.call-t9" not in store.sessions()
        assert sessions.calls.get("t9").fork is None
        assert name not in store.sessions()


def test_a_delegate_whose_runner_still_holds_it_is_not_swept(parent, store):
    """A run's row can read finished while its runner is still letting
    go of the branch: the table's live handle says so, and the sweep
    leaves it."""
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        name = sessions.ask("write notes", wait=True).branch
        age(sessions, name, 120)
        row = sessions.calls.records.rows().latest(name)
        live = sessions.calls.adopt(row.id, lambda: None)
        try:
            assert sessions.calls.sweep(idle=60, min_age=0) == []
        finally:
            live.forget()
        assert sessions.calls.sweep(idle=60, min_age=0) == [name]


def test_a_job_whose_answer_a_turn_began_reading_as_the_sweep_went_is_left(
    parent, store, monkeypatch
):
    """The sweep looked at the answer's note while it was pending, and a
    turn drained it before the branch went: the branch it is reading
    stays, until a later sweep finds the note settled."""
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        job = sessions.ask("polish", name="scout")
        assert heard(sessions) == [job.name]
        age(sessions, job.name, 120)
        table = sessions.calls
        looked = table._note_states

        def looking():
            states = looked()
            sessions.inbox.drain()  # a turn starts reading after the sweep looked
            return states

        monkeypatch.setattr(table, "_note_states", looking)
        assert table.sweep(idle=60, min_age=0) == []
        monkeypatch.undo()
        assert job.name in store.sessions()
        assert sessions.list()[0].status == "answered"
        assert len(sessions.inbox.delivered()) == 1
        sessions.inbox.settle()
        assert table.sweep(idle=60, min_age=0) == [job.name]


def test_a_branch_already_gone_counts_as_swept(parent, store):
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        first = sessions.ask("one", name="alpha", wait=True).branch
        second = sessions.ask("two", name="beta", wait=True).branch
        for name in (first, second):
            age(sessions, name, 120)
        store.delete(first, min_age=0)

        assert sessions.calls.sweep(idle=60, min_age=0) == [first, second]
        assert [job.status for job in sessions.list()] == ["expired", "expired"]
        assert sessions.calls.sweep(idle=60, min_age=0) == []


def test_a_job_stays_expired_when_the_delete_failed_after_its_branch_went(
    parent, store, monkeypatch
):
    """Put back as it was, the job would read as answered over a branch
    that is gone, and a resume would open it anew."""
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        name = sessions.ask("write notes", wait=True).branch
        age(sessions, name, 120)
        remove = store.delete

        def failing(names, **kwargs):
            remove(names, **kwargs)
            raise RuntimeError("gc failed")

        monkeypatch.setattr(store, "delete", failing)
        with pytest.raises(RuntimeError, match="gc failed"):
            sessions.calls.sweep(idle=60, min_age=0)
        monkeypatch.undo()
        assert name not in store.sessions()
        assert sessions.list()[0].status == "expired"
        assert sessions.calls.sweep(idle=60, min_age=0) == []


def test_a_job_whose_run_the_agent_has_yet_to_hear_of_is_not_swept(
    parent, store, monkeypatch
):
    """Its answer's note is made from the run's row and describes the
    branch: the sweep waits for the telling."""
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        name = sessions.ask("write notes", wait=True).branch

        def untold(rows, read):
            run = rows.latest(name)
            rows.calls[run.id] = replace(run, noted=False)
            return None, {}, set()

        sessions.calls.records.change(untold)
        monkeypatch.setattr(sessions.calls, "reconcile", lambda: False)
        age(sessions, name, 120)

        assert sessions.calls.sweep(idle=60, min_age=0) == []
        assert name in store.sessions()


def test_putting_a_job_back_keeps_what_an_unsay_wrote_meanwhile(
    parent, store, monkeypatch
):
    """The sweep marked the job expired, a turn began reading its answer,
    and the run that asked for it was cut before the sweep put the job
    back: it stays unsaid."""
    with Sessions(parent, Scripted(store), inbox=Inbox()) as sessions:
        turn = parent.turns.begin("r1")
        job = sessions.ask("polish", name="scout")
        assert heard(sessions) == [job.name]
        turn.end("completed")
        age(sessions, job.name, 120)
        table = sessions.calls
        withdraw_all = sessions.inbox._withdraw_all

        def withdrawing(ids):
            sessions.inbox.drain()  # a turn starts reading after the mark
            table.unsay(["r1"])  # and its run is cut
            return withdraw_all(ids)

        monkeypatch.setattr(sessions.inbox, "_withdraw_all", withdrawing)
        assert table.sweep(idle=60, min_age=0) == []
        monkeypatch.undo()
        child = table.children()[job.name]
        assert child.unsaid and not child.expired
        assert sessions.list() == []


def test_large_answer_reopens_losslessly_with_bounded_notes_then_sweeps(parent, store):
    from nontainer.calltable import MAX_OUTPUT
    from nontainer.adapters.tools import Toolset

    text = 'α🙂"quoted"\n' * 40000 + "END\n\n"
    calls = store.calls(parent.session)
    with Sessions(
        parent, Scripted(store, text), inbox=calls.inbox, calls=calls
    ) as first:
        job = first.ask("write", name="large")
        assert heard(first) == [job.name]
        (note,) = first.inbox.pending()
        assert "Preview shortened" in note.text and len(note.text) < MAX_OUTPUT
        assert "END" not in note.answer.text
        assert len(calls.output(job.call)) <= MAX_OUTPUT

    other = store.calls(parent.session)
    with Sessions(parent, Scripted(store), inbox=other.inbox, calls=other) as second:
        assert second.result(job.name).text == text
        tools = Toolset(parent, sessions=second, sessions_interface="terminal")
        out = tools.terminal("ws-sessions result --raw large | cat > copy")
        assert not out.is_error
        assert parent.files.read("copy") == text.encode()
        assert not second.inbox.pending()
        age(second, job.name, 120)
        assert second.calls.sweep(idle=60, min_age=0) == [job.name]
        assert not other.records.outputs([job.call])
