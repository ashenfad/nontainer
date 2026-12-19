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


def write(path, people, actor, count):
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
        Forge(store, sessions=people).register(ws)
        barrier.wait(timeout=30)
        numbers = []
        errors = []
        for i in range(count):
            result = ws.terminal(f"ws-gh issue create -R owner -t {actor}-{i} --json")
            if result.exit_code:
                errors.append(result.stderr)
            else:
                numbers.append(json.loads(result.stdout)["number"])
        return numbers, errors, retries


def trial(workers, count):
    actors = [f"reporter-{i}" for i in range(workers)]
    people = [*actors, "owner"]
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
                pool.submit(write, path, people, actor, count) for actor in actors
            ]
            results = [f.result(timeout=120) for f in futures]
        numbers = sorted(n for rows, _, _ in results for n in rows)
        errors = [e for _, errs, _ in results for e in errs]
        retries = sum((r for _, _, r in results), Counter())
        with Store(path) as store, store.open("owner") as owner:
            Forge(store, sessions=people).recover()
            with store.open(".forge") as journal:
                records = journal.cache.get("owner", [])
                pending = journal.cache.get(":notices", {})
            events = owner.inbox().pending()
            print(
                json.dumps(
                    dict(
                        workers=workers,
                        attempted=workers * count,
                        records=len(records),
                        notices=len(events),
                        conflicts=retries,
                        errors=Counter(errors),
                    )
                )
            )
            assert numbers == list(range(1, len(records) + 1))
            assert not pending and len(records) == len(events)
            assert len({r["title"] for r in records}) == len(records)
            assert not errors


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--count", type=int, default=25)
    args = parser.parse_args()
    trial(args.workers, args.count)
