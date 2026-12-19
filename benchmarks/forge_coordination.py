"""Exercise concurrent issue creation with fresh disk stores and spawned workers.

Run from the repository root with python -m benchmarks.forge_coordination.
"""

import argparse
import json
import multiprocessing
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from nontainer import Store
from nontainer.recipes import Forge, forge


def init(start):
    global barrier
    barrier = start


def write(path, people, actor, owner, ledger, count):
    from unittest.mock import patch

    retries = Counter()
    commit = forge._commit

    def track(journal, info):
        try:
            commit(journal, info)
        except forge._Retry:
            retries[info["action"]] += 1
            raise

    with (
        Store(path) as store,
        store.open(actor, create=False) as ws,
        patch.object(forge, "_commit", track),
    ):
        Forge(store, sessions=people, ledger=ledger).register(ws)
        barrier.wait(timeout=30)
        numbers = []
        errors = []
        for i in range(count):
            result = ws.terminal(f"ws-gh issue create -R {owner} -t {actor}-{i} --json")
            if result.exit_code:
                errors.append(result.stderr)
            else:
                numbers.append(json.loads(result.stdout)["number"])
        return numbers, errors, retries


def trial(workers, count, projects=1, separate=False):
    if not 1 <= projects <= workers:
        raise ValueError("Expected between one project and the worker count")
    actors = [f"reporter-{i}" for i in range(workers)]
    owners = [f"owner-{i}" for i in range(projects)]
    people = [*actors, *owners]
    ledgers = [f".forge.{owner}" if separate else ".forge" for owner in owners]
    with TemporaryDirectory() as folder:
        path = Path(folder)
        with Store(path) as store:
            for actor in people:
                with store.open(actor):
                    pass
        ctx = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(
            workers, mp_context=ctx, initializer=init, initargs=(ctx.Barrier(workers),)
        ) as pool:
            futures = [
                pool.submit(
                    write,
                    path,
                    people,
                    actor,
                    owners[i % projects],
                    ledgers[i % projects],
                    count,
                )
                for i, actor in enumerate(actors)
            ]
            results = [f.result(timeout=120) for f in futures]
        errors = [e for _, errs, _ in results for e in errs]
        retries = sum((r for _, _, r in results), Counter())
        total = notices = 0
        with Store(path) as store:
            for ledger in sorted(set(ledgers)):
                Forge(store, sessions=people, ledger=ledger).recover()
            for i, owner in enumerate(owners):
                with store.open(ledgers[i], create=False) as journal:
                    assert not any(key.startswith(":notices") for key in journal.cache)
                    records = journal.cache.get(owner, [])
                numbers = sorted(n for rows, _, _ in results[i::projects] for n in rows)
                events = store.inbox(owner).pending()
                assert numbers == list(range(1, len(records) + 1))
                assert len(records) == len(events)
                assert len({r["title"] for r in records}) == len(records)
                assert all(r["repo"] == owner for r in records)
                total += len(records)
                notices += len(events)
            print(
                json.dumps(
                    dict(
                        workers=workers,
                        projects=projects,
                        ledgers=len(set(ledgers)),
                        attempted=workers * count,
                        records=total,
                        notices=notices,
                        conflicts=retries,
                        errors=Counter(errors),
                    )
                )
            )
            assert not errors and total == workers * count


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--count", type=int, default=25)
    parser.add_argument("--projects", type=int, default=1)
    parser.add_argument(
        "--separate-ledgers",
        action="store_true",
        help="Control run using a dedicated Forge instance and ledger per owner",
    )
    args = parser.parse_args()
    trial(args.workers, args.count, args.projects, args.separate_ledgers)
