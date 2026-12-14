"""Schedule commands and claims across processes on a shared store."""

import json
import multiprocessing
import time
from concurrent.futures import Future, ProcessPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from nontainer import Store, TerminalResult, WorkspaceError
from nontainer.adapters.tools import Toolset
from nontainer.schedule_fires import run_fire
from nontainer.schedule_registry import ScheduleRegistry
from nontainer.schedule_tests import ScheduleTest
from nontainer.scheduler import ScheduleOccurrence, Scheduler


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


def _preview_worker(connection, payload):
    request = ScheduleTest(**json.loads(payload))
    with (
        _open_store(*connection) as store,
        store.open(request.session, root=request.root, create=False) as ws,
    ):
        return asdict(request.run(ws))


def test_worker_sees_pending_files_and_cache_and_discards_effects(
    tmp_path, store_postgres_dsn
):
    connection = (tmp_path / "store", store_postgres_dsn, f"t_{uuid4().hex}")
    with (
        _open_store(*connection) as store,
        store.open("home", root="/work") as ws,
        ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool,
    ):
        ws.files.write("old", "gone")
        before = ws.head
        ws.autocommit = False
        ws.cache["key"] = "pending"
        ws.files.write("report.py", 'print(cache["key"]); cache["key"] = "scratch"')
        ws.runtime.env["PRIVATE"] = "must-not-travel"
        requests = []

        def dispatch(request):
            requests.append(request)
            payload = json.dumps(asdict(request))
            assert "must-not-travel" not in payload
            return TerminalResult(
                **pool.submit(_preview_worker, connection, payload).result(30)
            )

        Toolset(ws, schedule_tests=dispatch)
        result = ws.terminal(
            "rm old && echo input > data && ws-cron add --name report @daily "
            """'echo "$CRON_ID $CRON_FIRE"; cat data; python report.py; """
            "echo test > temporary; ws-wake ignored; cat old' && ws-cron run report"
        )
        assert "report home/manual:report." in result.stdout, result
        assert "input\npending" in result.stdout
        assert result.exit_code != 0 and "old" in result.stderr, result
        assert len(requests) == 1
        assert ws.head == before and ws.uncommitted
        assert ws.files.read("data") == b"input\n"
        assert ws.cache["key"] == "pending"
        assert not ws.files.exists("temporary")
        assert not ws.inbox().pending()
        assert store.sessions() == ["home"]
        assert "no fires" in ws.terminal("ws-cron log report").stdout
        with pytest.raises(WorkspaceError, match="expired"):
            requests[0].run(ws)


def _occurrence_worker(connection, payload):
    occurrence = ScheduleOccurrence(**json.loads(payload))
    with _open_store(*connection) as store:

        def open_existing(session, fire):
            return store.open(session, create=False, root=occurrence.root)

        return occurrence.run(
            store,
            registry=ScheduleRegistry(store),
            open=open_existing,
            now=occurrence.due + 1,
        )


def test_lost_worker_reply_recovers_wake_without_repeating_command(
    tmp_path, store_postgres_dsn
):
    due = int(time.time() // 3600) * 3600
    since = datetime.fromtimestamp(due - 3600, UTC).isoformat()
    connection = (tmp_path / "shared", store_postgres_dsn, f"t_{uuid4().hex}")
    with _open_store(*connection) as store:
        with store.open("staffing", root="/shop") as ws:
            ws.files.write(
                "cron/report.cron",
                f"# home=staffing since={since}\n"
                "@hourly echo once >> tally && ws-wake 'report ready'\n",
            )
        requests = []
        wakes = []
        outcomes = []

        def submit(job):
            reply = Future()
            requests.append((json.dumps(asdict(job)), reply))
            return reply

        clock = Scheduler(
            store,
            ["staffing"],
            root="/shop",
            submit=submit,
            on_wake=wakes.append,
            on_result=lambda session, result: outcomes.append((session, result.state)),
        )
        try:
            clock.tick(now=due - 1)
            clock.tick(now=due)
            ((payload, reply),) = requests
            with ProcessPoolExecutor(
                max_workers=1, mp_context=multiprocessing.get_context("spawn")
            ) as pool:
                result = pool.submit(_occurrence_worker, connection, payload).result(
                    timeout=30
                )
                assert result.state == "ok", result
                assert result.wake
                # Execution completed but the transport lost its first response.
                reply.set_exception(TimeoutError("worker reply lost"))
                clock.tick(now=due + 2)
                # A queue may also redeliver the exact payload independently.
                again = pool.submit(_occurrence_worker, connection, payload).result(
                    timeout=30
                )
                assert again.state == "duplicate"
                clock.tick(now=due + 3)
            assert requests == [(payload, reply)]
            assert outcomes == [("staffing", "ok")]
            assert wakes == ["staffing"]
            assert len(clock.registry.fires("staffing", "report")) == 1
            assert len(store.inbox("staffing", root="/shop").pending()) == 1
            with store.open("staffing", create=False, root="/shop") as ws:
                assert ws.files.read("tally") == b"once\n"
        finally:
            clock.close()
