"""Compare flat and paged indexes using real SQLite commits and cold reads.

Run with python -m benchmarks.conversation_pages [turns].
"""

import random
import sys
import tempfile
from statistics import median
from time import perf_counter

from kvgit import Repo
from kvgit.kv.disk import Disk

from nontainer import Workspace, conversation
from nontainer.providers.kvgit import KvgitProvider


class Meter(Disk):
    received = 0

    def get(self, key):
        result = super().get(key)
        self.received += len(result or b"")
        return result

    def get_many(self, *keys):
        result = super().get_many(*keys)
        self.received += sum(map(len, result.values()))
        return result

    def size(self):
        with self._use() as conn:
            return conn.execute(
                "SELECT coalesce(sum(length(cast(k as blob)) + length(v)), 0) FROM kv"
            ).fetchone()[0]


def open_workspace(root):
    store = Meter(root)
    repo = Repo(store)
    provider = KvgitProvider(repo, repo.worktree("home", create=True), session="home")
    return store, Workspace(provider)


def compare(root, n, paged):
    random_source = random.Random(87)
    commits = {}
    bodies = {}
    times = []
    db, ws = open_workspace(root)
    with ws:
        base = db.size()
        if paged:
            conversation.stage_paging(ws, harness="example")
        for step in range(1, n + 1):
            rid = random_source.randbytes(16).hex()
            body = {"run_id": rid, "text": random_source.randbytes(512).hex()}
            bodies[rid] = body
            start = perf_counter()
            head = ws.turn(rid, harness="example").complete(body=body)
            times.append((perf_counter() - start) * 1000)
            assert head
            if step in (1, n // 2, n):
                commits[head] = step
        ws.provider._repo.gc(min_age=0, deep=True)
        growth = (db.size() - base) / 2**20

    with Repo(Meter(root)) as repo:
        for commit, step in commits.items():
            snap = repo.snapshot(commit=commit)
            ids = conversation.read_index(snap).runs
            assert ids == tuple(bodies)[:step]
            assert conversation.read_runs(snap, ids) == {
                rid: bodies[rid] for rid in ids
            }

    print(
        f"{paged=} {n=} growth={growth:.2f} MiB last100={median(times[-100:]):.2f} ms"
    )
    for limit in (10, None):
        reads = []
        for _ in range(5):
            db, ws = open_workspace(root)
            with ws:
                kv = ws.provider.kv
                db.received = 0
                start = perf_counter()
                index = conversation.read_index(kv, limit=limit)
                result = conversation.read_runs(kv, index.runs, index)
                reads.append((perf_counter() - start) * 1000)
                assert index.runs == tuple(bodies)[-(limit or n) :]
                assert result == {rid: bodies[rid] for rid in index.runs}
        print(f"  {limit=} {median(reads):.2f} ms {db.received / 1024:.2f} KiB")


if __name__ == "__main__":
    for paged in (False, True):
        with tempfile.TemporaryDirectory() as root:
            compare(root, int(sys.argv[1]) if len(sys.argv) > 1 else 2000, paged)
