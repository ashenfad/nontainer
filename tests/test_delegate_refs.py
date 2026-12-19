"""Exact recorded fork and answer refs, including resumes and shared readers."""

import threading
from dataclasses import replace

import pytest

from nontainer import Ref, SessionsError, Store
from nontainer.sessions import Sessions


class Writer:
    def __init__(self, store):
        self.store = store
        self.release = threading.Event()

    def run(self, session, task, *, budget=None):
        if task == "fail":
            self.release.wait(5)
            raise RuntimeError("failed resume")
        with self.store.open(session, create=False) as ws:
            ws.files.write("answer", task)
            ws.index.commit(task)
        return task


def refs(table, name="fix", parent="reviewer", source="owner"):
    return table.delegate_refs(name, parent=parent, source=source)


@pytest.mark.parametrize("shared", [False, True])
def test_recorded_refs_survive_head_moves_and_follow_resumes(shared):
    with (
        Store(memory=True) as store,
        store.open("owner") as owner,
        store.open("reviewer") as reviewer,
        Sessions(
            reviewer,
            Writer(store),
            inbox=reviewer.inbox(),
            calls=store.calls("reviewer") if shared else None,
        ) as jobs,
    ):
        owner.files.write("a", "original")
        owner.index.commit("original")
        base = owner.ref
        first = jobs.ask("first", name="fix", fork_from="owner", wait=True)
        table = store.calls("reviewer") if shared else jobs.calls
        owner.files.write("a", "new")
        owner.index.commit("advance")
        with store.open(first.branch, create=False) as child:
            child.files.write("answer", "later")
            child.index.commit("advance too")
        assert refs(table) == (base, Ref.parse(first.ref))
        second = jobs.ask("second", resume="fix", wait=True)
        assert first.ref != second.ref
        assert refs(table, first.branch) == (base, Ref.parse(second.ref))
        with pytest.raises(SessionsError):
            refs(table, source="reviewer")
        with pytest.raises(SessionsError):
            refs(table, first.branch, parent="another")
        with pytest.raises(SessionsError):
            refs(table, first.ref)
        jobs.calls.sweep(idle=0, min_age=0)
        assert not store.exists(first.branch)
        with pytest.raises(SessionsError):
            refs(table)


def test_running_and_failed_resume_hide_previous_answer():
    with (
        Store(memory=True) as store,
        store.open("owner") as owner,
        store.open("reviewer") as reviewer,
        Sessions(reviewer, runner := Writer(store), inbox=reviewer.inbox()) as jobs,
    ):
        owner.files.write("a", "original")
        owner.commit()
        jobs.ask("first", name="fix", fork_from="owner", wait=True)
        assert refs(jobs.calls)[0] == owner.ref
        job = jobs.ask("fail", resume="fix")
        try:
            with pytest.raises(SessionsError):
                refs(jobs.calls)
        finally:
            runner.release.set()
        assert not jobs.calls.wait(job.call, timeout=5).running
        assert jobs.collect("fix").status == "failed"
        with pytest.raises(SessionsError):
            refs(jobs.calls)


def test_refuse_unowned_fork_points():
    with (
        Store(memory=True) as store,
        store.open("reviewer") as reviewer,
        Sessions(reviewer, Writer(store), inbox=reviewer.inbox()) as jobs,
    ):
        reviewer.files.write("a", "original")
        reviewer.commit()
        store.tags.add(reviewer, "owner")
        jobs.ask("first", name="fix", fork_from="owner", wait=True)
        jobs.ask("second", name="local", wait=True)
        with pytest.raises(SessionsError):
            refs(jobs.calls)
        with pytest.raises(SessionsError):
            refs(jobs.calls, "local", source="reviewer")


@pytest.mark.parametrize(
    "child, run",
    [
        ({"unsaid": True}, {}),
        ({"base": "different"}, {}),
        ({}, {"uncommitted": True}),
        ({}, {"ref": "other@commit"}),
        ({}, {"answered": "declined"}),
        ({}, {"quiet": True}),
    ],
)
def test_ineligible_records(child, run):
    with (
        Store(memory=True) as store,
        store.open("owner") as owner,
        store.open("reviewer") as reviewer,
        Sessions(reviewer, Writer(store), inbox=reviewer.inbox()) as jobs,
    ):
        owner.files.write("a", "original")
        owner.commit()
        answer = jobs.ask("first", name="fix", fork_from="owner", wait=True)
        assert refs(jobs.calls)[1] == Ref.parse(answer.ref)

        def alter(rows, read):
            name = answer.branch
            row = rows.latest(name)
            rows.children[name] = replace(rows.children[name], **child)
            rows.calls[row.id] = replace(row, **run)
            return None, {}, set()

        jobs.calls.records.change(alter)
        with pytest.raises(SessionsError):
            refs(jobs.calls)
