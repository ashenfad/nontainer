"""The delegate ledger: jobs that outlive a helper, and leases on runs.

The first half holds every :class:`LedgerStore` to the store contract.
The rest runs :class:`Sessions` on a store's shared ledger
(``store.ledger(session)``), where two helpers in one process stand in
for two processes: each has its own owner token, so each sees the
other's runs exactly as it would another process's. The last test uses
a real second process and kills it.
"""

from __future__ import annotations

import logging
import multiprocessing
import threading
import time
from collections.abc import Callable
from dataclasses import replace

import pytest
from delegate_notes import answered, answers, heard
from kvgit.kv.memory import Memory

from nontainer import BranchExpired, SessionsError, Store
from nontainer.errors import NotSupportedError
from nontainer.inbox import Inbox
from nontainer.ledger import (
    JobRow,
    KvLedgerStore,
    LedgerStore,
    MemoryLedgerStore,
)
from nontainer.protocol import Answer, Job
from nontainer.sessions import Sessions, render_answer, render_jobs
from nontainer.wsgit import register_wsgit

# -- the store contract ------------------------------------------------------------


def _memory(tmp_path) -> Callable[[], LedgerStore]:
    store = MemoryLedgerStore()
    return lambda: store


def _kv(tmp_path) -> Callable[[], LedgerStore]:
    kv = Memory()
    return lambda: KvLedgerStore(kv, "s")


def _disk(tmp_path) -> Callable[[], LedgerStore]:
    path = str(tmp_path / "store")
    return lambda: Store(path).ledger("s")


STORES = {"memory": _memory, "kv": _kv, "disk": _disk}


@pytest.fixture(params=sorted(STORES))
def open_ledger(request, tmp_path):
    """Returns a new store object on the SAME ledger each call."""
    return STORES[request.param](tmp_path)


def _row(name: str, run: str = "r1", **kw) -> JobRow:
    return JobRow(Job(name=name, task="t", started=1.0, touched=1.0), run, **kw)


def _add(name: str, run: str, answer: Answer | None = None):
    def decide(rows, read):
        rows[name] = _row(name, run, answered=answer is not None)
        return name, ({run: answer} if answer else {}), set()

    return decide


def test_every_store_is_a_ledger_store(open_ledger):
    assert isinstance(open_ledger(), LedgerStore)


def test_a_change_keeps_rows_and_answers(open_ledger):
    answer = Answer(text="found it", provenance={"chain": ["a@1"]})
    assert open_ledger().change(_add("a.x", "r1", answer)) == "a.x"
    rows = open_ledger().rows()
    assert list(rows) == ["a.x"] and rows["a.x"].answered
    assert open_ledger().answers(["r1", "nope"]) == {"r1": answer}


def test_a_change_that_raises_writes_nothing(open_ledger):
    def boom(rows, read):
        rows["a.x"] = _row("a.x")
        raise RuntimeError("no")

    with pytest.raises(RuntimeError):
        open_ledger().change(boom)
    assert open_ledger().rows() == {}


def test_a_change_reads_answers_and_removes_them(open_ledger):
    open_ledger().change(_add("a.x", "r1", Answer(text="old")))

    def resume(rows, read):
        seen = read(["r1"])["r1"].text
        rows["a.x"] = _row("a.x", "r2")
        return seen, {}, {"r1"}

    assert open_ledger().change(resume) == "old"
    assert open_ledger().answers(["r1"]) == {}
    assert open_ledger().rows()["a.x"].run == "r2"


def test_racing_changes_all_land(open_ledger):
    """Each change reads, decides and writes atomically, so writers
    racing on one ledger lose none of each other's writes."""
    open_ledger().change(_add("a.x", "r1"))

    def bump(rows, read):
        row = rows["a.x"]
        rows["a.x"] = replace(row, beat=row.beat + 1)
        return None, {}, set()

    def work():
        ledger = open_ledger()
        for _ in range(25):
            ledger.change(bump)

    threads = [threading.Thread(target=work) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert open_ledger().rows()["a.x"].beat == 100


# -- Sessions on a shared ledger ---------------------------------------------------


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
    """Builds helpers for ``analyst`` on its shared ledger; closes them."""
    made: list[Sessions] = []

    def make(runner=None, **kw) -> Sessions:
        helper = Sessions(
            parent,
            runner or Gated(store),
            ledger=store.ledger("analyst"),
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
    return next(j for j in helper.list() if j.name == name).status


def age(helper, name, seconds):
    then = time.time() - seconds

    def rewind(rows, read):
        row = rows[name]
        finished = then if row.job.finished is not None else None
        rows[name] = replace(row, job=replace(row.job, touched=then, finished=finished))
        return None, {}, set()

    helper.ledger.change(rewind)


def ghost(helper, name, *, beat_age=1000.0):
    """A run some other process started and stopped renewing."""

    def plant(rows, read):
        rows[name] = JobRow(
            Job(name=name, task="lost", started=time.time() - beat_age),
            "dead.1",
            base=None,
            owner="dead",
            beat=time.time() - beat_age,
        )
        return None, {}, set()

    helper.ledger.change(plant)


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


def test_a_lapsed_lease_is_reported_once_as_an_orphan(helpers):
    probe = helpers()
    ghost(probe, "analyst.ghost")
    probe.close()

    first = helpers()
    assert status(first, "analyst.ghost") == "orphaned"
    helpers()  # reconciles too
    [(name, answer)] = answers(first)
    assert name == "analyst.ghost" and answer.provenance["orphaned"]
    assert "orphaned" in render_answer(answer)
    assert "resume" in render_jobs(first.list())
    assert answers(first) == []


def test_two_helpers_reconciling_at_once_report_one_orphan(helpers):
    probe = helpers()
    ghost(probe, "analyst.ghost")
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


def test_a_running_lease_still_held_is_not_orphaned(helpers):
    probe = helpers()
    ghost(probe, "analyst.alive", beat_age=1.0)
    other = helpers(orphan_after=60)
    assert status(other, "analyst.alive") == "running"
    assert other._outstanding() == ["analyst.alive"]


def test_an_orphan_can_be_resumed(helpers, store, parent):
    parent.fork("analyst.ghost").close()
    probe = helpers()
    ghost(probe, "analyst.ghost")
    runner = Gated(store, "carried on")
    helper = helpers(runner)
    assert status(helper, "analyst.ghost") == "orphaned"
    answer = helper.ask("carry on", resume="ghost", wait=True)
    # the orphan's report was never heard, so the job goes on and its
    # answer carries the report first
    assert str(answer).startswith("[an earlier run, which ended failed:]")
    assert "stopped without answering" in str(answer)
    assert str(answer).endswith("carried on")
    job = helper.list()[0]
    assert job.status == "answered" and job.task == "lost"
    assert [(a.task, a.state) for a in job.asks] == [("carry on", "carried")]


def test_a_slow_run_whose_lease_lapsed_lands_nothing(helpers, store, caplog):
    """The owner is a fencing token: once another helper has reported
    the run orphaned, the run's late answer does not overwrite that."""
    slow = Gated(store, "late", gated=True)
    first = helpers(slow, beat_every=10, orphan_after=20)
    job = first.ask("slow")
    assert slow.started.wait(10)
    second = helpers(orphan_after=0.2, beat_every=0.1)
    time.sleep(0.3)
    assert status(second, job.name) == "orphaned"

    with caplog.at_level(logging.WARNING, logger="nontainer.sessions"):
        slow.go.set()
        first.close()  # joins the run
    assert "lost the lease" in caplog.text
    assert status(second, job.name) == "orphaned"
    answer = second.result(job.name)
    assert answer.provenance.get("orphaned") and "late" not in str(answer)


def test_a_heartbeat_keeps_a_long_run_alive(helpers, store):
    """The run outlives the second helper's lease window twice over, so
    only renewals that go on through the run keep it from being
    orphaned. The window is twenty beats wide: on a loaded CI runner a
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
    by name, through the child's inbox and the shared ledger. This runner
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
    answer = second.result(job.name)
    assert str(answer) == (
        "first\n\n[and then, asked again before that answer was read:]\n\nfirst"
    )
    done = second.list()[0]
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
        first.result(job.name)  # heard: the next round starts a new job


def test_a_cancel_from_another_helper_discards_the_answer(helpers, store):
    slow = Gated(store, "unwanted", gated=True)
    first = helpers(slow)
    job = first.ask("one")
    assert slow.started.wait(10)
    second = helpers(Gated(store, "again"))
    assert second.cancel(job.name).status == "cancelled"
    # the run is still in flight in the first helper, so the child is
    # still held, cancelled or not, and an ask has nothing to reach
    with pytest.raises(SessionsError, match="still stopping"):
        second.ask("again", resume=job.name)
    slow.go.set()
    first.close()
    with pytest.raises(SessionsError, match="cancelled"):
        second.result(job.name)
    assert str(second.ask("again", resume=job.name, wait=True)) == "again"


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


def test_a_restarted_helper_sweeps_what_the_ledger_records(helpers, store):
    first = helpers()
    job = first.ask("one")
    landed(first, job.name)
    first.close()

    second = helpers()
    age(second, job.name, 120)
    assert second.sweep(idle=60, min_age=0) == [job.name]
    assert job.name not in store.sessions()
    assert status(helpers(), job.name) == "expired"
    assert second.ledger.answers([second.ledger.rows()[job.name].run]) == {}


def test_a_keep_from_before_a_restart_can_be_taken_back(helpers, store):
    """On a shared ledger a keep outlives the helper that asked for it,
    so the helper after a restart is the one that takes it back, and
    the job is the sweep's again."""
    first = helpers()
    job = first.ask("one")
    landed(first, job.name)
    first.keep(job.name)
    first.close()

    second = helpers()
    age(second, job.name, 120)
    assert second.sweep(idle=60, min_age=0) == []

    assert second.keep(job.name, kept=False).kept is False
    assert {j.name: j for j in helpers().list()}[job.name].kept is False
    age(second, job.name, 120)
    assert second.sweep(idle=60, min_age=0) == [job.name]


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
        assert sweeper.sweep(idle=60, min_age=0) == [job.name]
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
    age(first, job.name, 120)

    def refuse(*a, **kw):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(store, "delete", refuse)
    with pytest.raises(RuntimeError):
        first.sweep(idle=60, min_age=0)
    assert status(first, job.name) == "answered"
    assert str(first.result(job.name)) == "kept"


def test_deleting_a_session_deletes_its_ledger(helpers, store):
    first = helpers()
    landed(first, first.ask("one").name)
    first.close()
    with store.open("other"):
        pass
    store.ledger("other").change(_add("other.x", "r9"))
    store.delete("analyst")
    assert store.ledger("analyst").rows() == {}
    assert list(store.ledger("other").rows()) == ["other.x"]


def test_a_ledger_needs_the_kvgit_backend(tmp_path):
    with pytest.raises(NotSupportedError, match="kvgit"):
        Store(tmp_path / "store", backend="agentfs").ledger("s")


def test_a_ledger_needs_a_session_name(tmp_path):
    with pytest.raises(ValueError, match="session id"):
        Store(tmp_path / "store").ledger("@store/x")


def test_a_ledger_is_the_sessions_own(store, parent):
    with pytest.raises(SessionsError, match="store.ledger\\('analyst'\\)"):
        Sessions(
            parent,
            Gated(store),
            ledger=store.ledger("someone-else"),
            inbox=store.inbox("someone-else"),
        )


def test_a_lease_must_be_renewed_before_it_lapses(parent):
    with pytest.raises(ValueError, match="beat_every"):
        Sessions(parent, Gated(None), beat_every=5, orphan_after=5, inbox=Inbox())


# -- across processes ----------------------------------------------------------------

# disk_only: the worker opens its own Store on the path, and the suite's
# Postgres mode swaps the disk backend in this process only.


@pytest.mark.disk_only
def test_a_delegate_whose_process_died_is_reported_orphaned(store, parent, tmp_path):
    from ledger_workers import ask_and_hang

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
        ledger=store.ledger("analyst"),
        orphan_after=0.5,
        beat_every=0.1,
        inbox=store.inbox("analyst"),
    )
    try:
        deadline = time.monotonic() + 10
        while status(helper, "analyst.doomed") != "orphaned":  # list reconciles
            assert time.monotonic() < deadline, "the dead delegate was never found"
            time.sleep(0.05)
        assert answered(helper) == ["analyst.doomed"]
        answers(helper)  # the orphan's report, heard
        assert str(helper.ask("finish it", resume="doomed", wait=True)) == "done"
    finally:
        helper.close()
