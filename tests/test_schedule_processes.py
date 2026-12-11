"""Two independent clocks can admit the same occurrence on a shared store."""

import multiprocessing
import time
from contextlib import closing, contextmanager
from uuid import uuid4

from nontainer import Store
from nontainer.schedule_fires import run_fire
from nontainer.schedule_registry import ScheduleRegistry


@contextmanager
def _open_store(path, dsn, table):
    if dsn is None:
        with Store(path) as store:
            yield store
        return

    from kvgit.kv.postgres import Postgres

    with (
        closing(Postgres(dsn, table=table, max_size=2)) as kv,
        Store(path, kv=kv) as store,
    ):
        yield store


def _run_in_process(connection, started, due, ready, outcomes):
    def record_start(ctx):
        with started.open("a") as log:
            log.write("ran\n")

    with _open_store(*connection) as store:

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


def test_independent_processes_claim_once_and_land(tmp_path, store_postgres_dsn):
    connection = (tmp_path / "store", store_postgres_dsn, f"t_{uuid4().hex}")
    started = tmp_path / "starts"
    due = int(time.time() // 3600) * 3600
    with _open_store(*connection) as store, store.open("home") as ws:
        ws.files.write(
            "cron/check.cron",
            "# home=home since=2020-01-01T00:00:00Z\n@hourly record-start && echo landed > result\n",
        )

    ctx = multiprocessing.get_context("spawn")
    ready, outcomes = ctx.Barrier(2), ctx.Queue()
    workers = [
        ctx.Process(
            target=_run_in_process, args=(connection, started, due, ready, outcomes)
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
    with _open_store(*connection) as store, store.open("home", create=False) as ws:
        assert ws.files.read("result") == b"landed\n"
        assert len(ScheduleRegistry(store).fires("home", "check")) == 1
