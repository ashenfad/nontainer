"""Delegates on a shared call table: jobs that outlive a helper, and
leases on runs.

:class:`Sessions` runs on a store's shared call table
(``store.calls(session)``), where two helpers in one process stand in
for two processes: each has its own table and owner token, so each sees
the other's runs exactly as it would another process's. The last test
uses a real second process and kills it.
"""

from __future__ import annotations

import logging
import multiprocessing
import threading
import time

import pytest
from delegate_notes import age, answered, answers, ghost, heard, latest

from nontainer import BranchExpired, SessionsError, Store
from nontainer.calltable import CallTable, Child
from nontainer.sessions import Sessions, jobs, render_answer, render_jobs, run_action
from nontainer.wsgit import register_wsgit
from nontainer.wsps import _list as _wsps_list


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


class Gated:
    """A runner that waits for ``go`` (set at once unless ``gated``),
    writes a file in the child, and answers."""

    def __init__(self, store, text="done", *, gated=False):
        self.store = store
        self.text = text
        self.started = threading.Event()
        self.go = threading.Event()
        if not gated:
            self.go.set()

    def run(self, session, task, *, budget=None):
        self.started.set()
        assert self.go.wait(20), "the test never let the run finish"
        child = self.store.open(session)
        try:
            child.files.write("/workspace/notes.md", f"{task}\n")
        finally:
            child.close()
        return self.text


@pytest.fixture
def helpers(store, parent):
    """Builds helpers for ``analyst`` on its shared call table, each on a
    table of its own (``beat_every`` and ``orphan_after`` are the
    table's); closes them."""
    made: list[Sessions] = []

    def make(runner=None, *, beat_every=None, orphan_after=None, **kw) -> Sessions:
        settings = {"beat_every": beat_every, "orphan_after": orphan_after}
        helper = Sessions(
            parent,
            runner or Gated(store),
            calls=store.calls(
                "analyst", **{k: v for k, v in settings.items() if v is not None}
            ),
            **kw,
            inbox=store.inbox("analyst"),
        )
        made.append(helper)
        return helper

    yield make
    for helper in made:
        helper.close()


def landed(helper, name, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = next(j for j in helper.list() if j.name == name)
        if job.status != "running":
            return job
        time.sleep(0.01)
    raise AssertionError(f"job {name} never landed")


def status(helper, name):
    """Job ``name``'s status once ``helper``'s table has reconciled, as
    a host's would before it lists: :meth:`Sessions.list` is a pure
    read, so a lapsed lease reads as running until something does."""
    helper.calls.reconcile()
    return next(j for j in helper.list() if j.name == name).status


def test_a_restarted_helper_finds_its_jobs_and_answers(helpers, store):
    first = helpers(Gated(store, "found it"))
    job = first.ask("look")
    landed(first, job.name)
    base = first.base(job.name)
    first.close()

    second = helpers()
    [seen] = second.list()
    assert (seen.name, seen.status) == (job.name, "answered")
    assert second.base(job.name) == base
    assert second._outstanding() == [job.name]
    assert [(n, str(a)) for n, a in answers(second)] == [(job.name, "found it")]

    third = helpers()
    assert answers(third) == []  # heard once, across restarts
    assert third._outstanding() == []
    assert str(third.result(job.name)) == "found it"


def test_jobs_reads_a_sessions_delegates_from_the_store_alone(helpers, store):
    first = helpers(Gated(store, "found it"))
    job = first.ask("look")
    landed(first, job.name)
    first.close()

    [seen] = jobs(store.calls("analyst"))
    assert (seen.name, seen.status) == (job.name, "answered")
    assert [seen] == helpers().list()


def test_a_jobs_idle_time_counts_from_its_runs_end(helpers, store):
    helper = helpers(Gated(store))
    job = landed(helper, helper.ask("look").name)
    child = store.calls("analyst").children()[job.name]
    assert job.finished is not None
    assert job.touched == max(child.touched, job.finished) == job.finished


def test_jobs_keeps_an_unsaid_child_only_when_asked():
    table = CallTable()

    def add(rows, read):
        rows.children["s.kept"] = Child("s.kept", touched=1.0)
        rows.children["s.cut"] = Child("s.cut", touched=2.0, unsaid=True)
        return None, {}, set()

    table.records.change(add)
    assert [j.name for j in jobs(table)] == ["s.kept"]
    assert [j.name for j in jobs(table, unsaid=True)] == ["s.kept", "s.cut"]


def test_a_job_with_no_run_left_reads_when_it_was_last_dealt_with():
    table = CallTable()

    def add(rows, read):
        rows.children["s.kid"] = Child("s.kid", touched=42.0, expired=True)
        return None, {}, set()

    table.records.change(add)
    [job] = jobs(table)
    assert (job.status, job.started, job.touched) == ("expired", 42.0, 42.0)


def test_an_answer_is_heard_once_across_helpers(helpers, store):
    first = helpers(max_workers=4)
    names = [first.ask(f"task {i}").name for i in range(6)]
    for name in names:
        landed(first, name)
    others = [helpers() for _ in range(3)]
    got: list[list[str]] = [[] for _ in others]
    barrier = threading.Barrier(len(others))

    def take(i):
        barrier.wait()
        for _ in range(5):
            got[i].extend(name for name, _ in answers(others[i]))

    threads = [threading.Thread(target=take, args=(i,)) for i in range(len(others))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    taken = [name for each in got for name in each]
    assert sorted(taken) == sorted(names)


def test_a_lapsed_lease_is_reported_lost_once(helpers, store):
    ghost(store.calls("analyst"), "analyst.ghost")
    first = helpers()
    assert status(first, "analyst.ghost") == "lost"
    helpers()  # reconciles too
    [(name, answer)] = answers(first)
    assert name == "analyst.ghost" and answer.provenance["lost"]
    assert f"-- {name} lost" in render_answer(answer)
    assert "resume" in render_jobs(first.list())
    assert answers(first) == []


def test_two_helpers_reconciling_at_once_report_one_loss(helpers, store):
    ghost(store.calls("analyst"), "analyst.ghost")
    probe = helpers()
    barrier = threading.Barrier(4)

    def build():
        barrier.wait()
        helpers()

    threads = [threading.Thread(target=build) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert answered(probe) == ["analyst.ghost"]


def test_a_running_lease_still_held_is_not_lost(helpers, store):
    ghost(store.calls("analyst"), "analyst.alive", beat_age=1.0)
    other = helpers(orphan_after=60)
    assert status(other, "analyst.alive") == "running"
    assert other._outstanding() == ["analyst.alive"]


def test_listing_a_lapsed_lease_changes_nothing(helpers, store):
    """A listing is a read: a run whose owner died reads as running,
    and ``ws-ps`` says how long it has gone without a beat, until
    something reconciles the table. Then it reads as lost."""
    helper = helpers()
    ghost(store.calls("analyst"), "analyst.ghost")
    assert [job.status for job in helper.list()] == ["running"]
    assert helper.calls.get("t1").state == "running"
    listed, _ = _wsps_list(helper.calls, [])
    assert "running, no beat for" in listed
    helper.calls.reconcile()
    assert [job.status for job in helper.list()] == ["lost"]


def test_a_lost_run_can_be_resumed(helpers, store, parent):
    parent.fork("analyst.ghost").close()
    ghost(store.calls("analyst"), "analyst.ghost")
    runner = Gated(store, "carried on")
    helper = helpers(runner)
    assert status(helper, "analyst.ghost") == "lost"
    answer = helper.ask("carry on", resume="ghost", wait=True)
    assert str(answer) == "carried on"
    job = helper.list()[0]
    assert job.status == "answered" and job.task == "carry on"
    # the lost run's report is its own note, left for the turn to hear
    [(name, report)] = answers(helper)
    assert name == "analyst.ghost" and "stopped without answering" in str(report)


def test_a_slow_run_whose_lease_lapsed_lands_nothing(helpers, store, caplog):
    """The owner is a fencing token: once another helper has reported
    the run lost, the run's late answer does not overwrite that."""
    slow = Gated(store, "late", gated=True)
    first = helpers(slow, beat_every=10, orphan_after=20)
    job = first.ask("slow")
    assert slow.started.wait(10)
    second = helpers(orphan_after=0.2, beat_every=0.1)
    time.sleep(0.3)
    assert status(second, job.name) == "lost"

    with caplog.at_level(logging.WARNING, logger="nontainer.sessions"):
        slow.go.set()
        first.close()  # joins the run
    assert "lost the lease" in caplog.text
    assert status(second, job.name) == "lost"
    answer = second.result(job.name)
    assert answer.provenance.get("lost") and "late" not in str(answer)


def test_a_heartbeat_keeps_a_long_run_alive(helpers, store):
    """The run outlives the second helper's lease window twice over, so
    only renewals that go on through the run keep it from being
    lost. The window is twenty beats wide: on a loaded CI runner a
    disk write or a thread switch can hold a beat back for a few
    hundred milliseconds."""
    slow = Gated(store, "on time", gated=True)
    first = helpers(slow, beat_every=0.05, orphan_after=10)
    job = first.ask("slow")
    assert slow.started.wait(10)
    leased = time.time()  # the lease's first beat is no later than this
    window = 1.0
    second = helpers(orphan_after=window, beat_every=0.1)
    # Two windows after the lease was taken, the run reads as running
    # only if a renewal landed a whole window after the lease.
    time.sleep(max(0.0, leased + 2 * window - time.time()))
    assert status(second, job.name) == "running"
    slow.go.set()
    landed(second, job.name)
    assert str(second.result(job.name)) == "on time"


def test_an_ask_reaches_a_child_another_helper_runs(helpers, store):
    """The run holds its lease in the first helper; the second reaches it
    by name, through the child's inbox and the shared table. This runner
    reads no inbox, so the ask is carried into the next run, which the
    run's own helper starts with its own runner."""
    slow = Gated(store, "first", gated=True)
    first = helpers(slow)
    job = first.ask("one")
    assert slow.started.wait(10)
    second = helpers(Gated(store, "second"))
    sent = second.ask("two", resume=job.name)
    assert [(a.task, a.state) for a in sent.asks] == [("two", "sent")]
    note = store.inbox(job.name).pending()
    assert [n.text for n in note] == ["two"] and note[0].kind == "principal"
    slow.go.set()
    landed(second, job.name)
    assert str(second.result(job.name)) == "first"
    done = second.list()[0]
    assert "two" in done.task  # the next run, started by the ask
    assert [(a.task, a.state) for a in done.asks] == [("two", "carried")]
    assert store.inbox(job.name).pending() == []  # taken back, not left


def test_two_helpers_resuming_one_child_at_once_start_one_run(helpers, store):
    """Both may find the child free; the lease is taken in the same
    change that installs the run, so only one of them starts it, and the
    other's ask goes to that run instead of being refused."""
    first = helpers()
    job = first.ask("one")
    landed(first, job.name)
    for round_ in range(10):
        gates = [Gated(store, f"r{round_}", gated=True) for _ in range(2)]
        racers = [helpers(gate) for gate in gates]
        barrier = threading.Barrier(2)
        asked: list[int] = []

        def resume(i):
            barrier.wait()
            racers[i].ask(f"round {round_} from {i}", resume=job.name)
            asked.append(i)

        threads = [threading.Thread(target=resume, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert sorted(asked) == [0, 1]
        started = [i for i, gate in enumerate(gates) if gate.started.wait(0.5)]
        assert len(started) == 1, f"round {round_}: {len(started)} runs started"
        tasks = [a.task for a in first.list()[0].asks if a.state == "sent"]
        loser = 1 - started[0]
        assert tasks == [f"round {round_} from {loser}"]
        for gate in gates:
            gate.go.set()
        landed(first, job.name)


def test_a_cancel_from_another_helper_discards_the_answer(helpers, store):
    """The run's own helper ends its row, and its answer reads as a
    stopped run's from either helper."""
    slow = Gated(store, "unwanted", gated=True)
    first = helpers(slow)
    job = first.ask("one")
    assert slow.started.wait(10)
    second = helpers(Gated(store, "again"))
    assert second.cancel(job.name).status == "killed"
    # the run is still in flight in the first helper, so the child is
    # still held, cancelled or not, and an ask has nothing to reach
    with pytest.raises(SessionsError, match="still stopping"):
        second.ask("again", resume=job.name)
    slow.go.set()
    first.close()
    stopped = second.result(job.name)
    assert stopped.provenance["killed"] and "unwanted" not in stopped.text
    assert str(second.ask("again", resume=job.name, wait=True)) == "again"


def test_the_cancel_action_hedges_for_a_run_another_helper_drives(helpers, store):
    """This helper cannot see how the other helper's runner takes a
    kill, so the reply says the run is asked to stop, not that it
    stopped."""
    slow = Gated(store, "unwanted", gated=True)
    first = helpers(slow)
    job = first.ask("one")
    assert slow.started.wait(10)
    second = helpers(Gated(store, "again"))
    out = run_action(second, "cancel", name=job.name)
    assert out.startswith(f"{job.name} cancelled: its run is asked to stop")
    slow.go.set()


def test_the_cancel_action_hedges_for_a_synchronous_run_still_queued(helpers, store):
    """A queued synchronous run may be begun by a worker before the kill
    reaches it, and then it runs on: the reply cannot say it stopped."""
    busy = Gated(store, "first", gated=True)
    helper = helpers(busy, max_workers=1)
    helper.ask("one", name="busy")
    assert busy.started.wait(10)
    queued = helper.ask("two", name="queued")
    out = run_action(helper, "cancel", name=queued.name)
    assert out.startswith(f"{queued.name} cancelled: its run is asked to stop")
    busy.go.set()


def test_waiting_hears_an_answer_another_helper_lands(helpers, store):
    slow = Gated(store, "news", gated=True)
    first = helpers(slow)
    job = first.ask("one")
    assert slow.started.wait(10)
    second = helpers()
    got: list[list[str]] = []
    waiter = threading.Thread(target=lambda: got.append(heard(second, timeout=10)))
    waiter.start()
    time.sleep(0.1)
    slow.go.set()
    waiter.join(15)
    assert got == [[job.name]]


def test_a_restarted_helper_sweeps_what_the_table_records(helpers, store):
    first = helpers()
    job = first.ask("one")
    landed(first, job.name)
    first.close()

    second = helpers()
    age(second, job.name, 120)
    assert second.calls.sweep(idle=60, min_age=0) == [job.name]
    assert job.name not in store.sessions()
    assert status(helpers(), job.name) == "expired"
    row = latest(second, job.name)
    assert second.calls.records.outputs([row.id]) == {}


def test_a_pin_from_before_a_restart_can_be_taken_back(helpers, store):
    """On a shared table a pin outlives the helper that asked for it,
    so the helper after a restart is the one that takes it back, and
    the job is the sweep's again."""
    first = helpers()
    job = first.ask("one")
    landed(first, job.name)
    first.pin(job.name)
    first.close()

    second = helpers()
    age(second, job.name, 120)
    assert second.calls.sweep(idle=60, min_age=0) == []

    assert second.pin(job.name, pinned=False).pinned is False
    assert {j.name: j for j in helpers().list()}[job.name].pinned is False
    age(second, job.name, 120)
    assert second.calls.sweep(idle=60, min_age=0) == [job.name]


def test_a_resume_overtaken_by_a_sweep_is_refused(helpers, store):
    """A resume checks the child, then installs its run, then opens the
    child. A sweep in another helper that expires and deletes the child
    after the check must win, and the swept branch must not come back:
    opening a branch that is gone would create it again."""
    first = helpers()
    job = first.ask("one")
    landed(first, job.name)
    sweeper = helpers()
    age(sweeper, job.name, 120)
    resumer = helpers()
    check = resumer._resumed

    def check_then_sweep(*args):
        found = check(*args)
        assert sweeper.calls.sweep(idle=60, min_age=0) == [job.name]
        return found

    resumer._resumed = check_then_sweep
    with pytest.raises(BranchExpired):
        resumer.ask("two", resume=job.name)
    assert status(resumer, job.name) == "expired"
    assert job.name not in store.sessions()


def test_a_resume_whose_child_cannot_open_leaves_the_job_as_it_was(helpers, store):
    first = helpers(Gated(store, "kept"))
    job = first.ask("one")
    landed(first, job.name)

    def refuse(name):
        raise RuntimeError("store unavailable")

    first._reopen = refuse
    with pytest.raises(RuntimeError):
        first.ask("two", resume=job.name)
    assert status(first, job.name) == "answered"
    assert first._outstanding() == [job.name]
    assert str(first.result(job.name)) == "kept"


def test_a_failed_sweep_puts_the_jobs_back(helpers, store, monkeypatch):
    first = helpers(Gated(store, "kept"))
    job = first.ask("one")
    landed(first, job.name)
    heard(first)  # a sweep spares a job whose note isn't in yet
    age(first, job.name, 120)

    def refuse(*a, **kw):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(store, "delete", refuse)
    with pytest.raises(RuntimeError):
        first.calls.sweep(idle=60, min_age=0)
    assert status(first, job.name) == "answered"
    assert str(first.result(job.name)) == "kept"


def test_a_table_is_the_sessions_own(store, parent):
    with pytest.raises(SessionsError, match="store.calls\\('analyst'\\)"):
        Sessions(
            parent,
            Gated(store),
            calls=store.calls("someone-else"),
            inbox=store.inbox("analyst"),
        )


# -- across processes ----------------------------------------------------------------

# disk_only: the worker opens its own Store on the path, and the suite's
# Postgres mode swaps the disk backend in this process only.


@pytest.mark.disk_only
def test_a_delegate_whose_process_died_is_reported_lost(store, parent, tmp_path):
    from shared_workers import ask_and_hang

    ctx = multiprocessing.get_context("spawn")
    started = ctx.Event()
    proc = ctx.Process(target=ask_and_hang, args=(str(tmp_path / "store"), started))
    proc.start()
    try:
        assert started.wait(60), "the worker never started its delegate"
        time.sleep(0.2)  # a few beats land
    finally:
        proc.kill()
        proc.join(30)

    helper = Sessions(
        parent,
        Gated(store),
        calls=store.calls("analyst", beat_every=0.1, orphan_after=0.5),
        inbox=store.inbox("analyst"),
    )
    try:
        deadline = time.monotonic() + 10
        while status(helper, "analyst.doomed") != "lost":
            assert time.monotonic() < deadline, "the dead delegate was never found"
            time.sleep(0.05)
        assert answered(helper) == ["analyst.doomed"]
        answers(helper)  # the lost run's report, heard
        assert str(helper.ask("finish it", resume="doomed", wait=True)) == "done"
    finally:
        helper.close()
