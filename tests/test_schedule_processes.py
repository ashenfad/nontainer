"""Two independent clocks can admit the same Disk-backed occurrence."""

import multiprocessing
import time

from nontainer import Store
from nontainer.schedule_fires import run_fire
from nontainer.schedule_registry import ScheduleRegistry


def _run_in_process(database, started, due, ready, outcomes):
    def record_start(ctx):
        with started.open("a") as log:
            log.write("ran\n")

    with Store(database) as store:

        def open_existing(session, fire):
            return store.open(
                session, create=False, commands={"record-start": record_start}
            )

        ready.wait(timeout=30)
        result = run_fire(
            store,
            "home",
            "check",
            registry=ScheduleRegistry(store),
            open=open_existing,
            due=due,
            now=due + 1,
        )
        outcomes.put(result.state)


def test_independent_processes_claim_once_and_land(tmp_path):
    database = tmp_path / "store"
    started = tmp_path / "starts"
    due = int(time.time() // 3600) * 3600
    with Store(database) as store, store.open("home") as ws:
        ws.files.write(
            "cron/check.cron",
            "# home=home since=2020-01-01T00:00:00Z\n@hourly record-start && echo landed > result\n",
        )

    ctx = multiprocessing.get_context("spawn")
    ready, outcomes = ctx.Barrier(2), ctx.Queue()
    workers = [
        ctx.Process(
            target=_run_in_process, args=(database, started, due, ready, outcomes)
        )
        for _ in range(2)
    ]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(40)
            assert worker.exitcode == 0
        assert sorted(outcomes.get(timeout=5) for _ in workers) == ["duplicate", "ok"]
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join()
        outcomes.close()
    assert started.read_text() == "ran\n"
    with Store(database) as store, store.open("home", create=False) as ws:
        assert ws.files.read("result") == b"landed\n"
        assert len(ScheduleRegistry(store).fires("home", "check")) == 1
