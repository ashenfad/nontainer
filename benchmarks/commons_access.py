"""Offline Commons access counters. Run with the target SDK on PYTHONPATH.

    PYTHONPATH=. python benchmarks/commons_access.py > access.csv

In-memory store only. Compare counters first. Timing includes instrumentation.
"""

import argparse
import csv
import json
import os
import sys
from collections import Counter
from contextlib import closing, contextmanager
from importlib.util import find_spec
from statistics import median
from time import perf_counter
from unittest.mock import patch

from kvgit import Snapshot
from monkeyfs import VirtualFS

from nontainer import Store, _collection
from nontainer.commons import Commons

FIELDS = (
    "snapshots",
    "providers",
    "keys",
    "markers",
    "marker_bytes",
    "payloads",
    "payload_bytes",
    "private_reads",
    "hashes",
    "held",
    "after_close",
)


def seed(store, size):
    ids = [f"project{i:03}" for i in range(size)]
    for sid in ids:
        with store.open(sid, autocommit=False) as ws:
            ws.files.write("shared/kit/ABOUT.md", f"Kit from {sid}")
            ws.files.write("shared/kit/__init__.py", f"owner = '{sid}'\n")
            ws.files.write("shared/kit/short.md", "hello")
            ws.files.write("shared/kit/long.md", "line\n" * 600)
            ws.files.write("shared/kit/large.bin", b"x" * 262144)
            for n in range(32):
                ws.files.write(f"private/{n}.bin", b"p" * 8192)
            ws.commit()
    with (
        closing(Commons(store, sessions=ids[:1], viewer="pinned")) as view,
        store.open("pinned", mounts=view.mounts) as ws,
    ):
        view.register(ws)
        assert ws.terminal("ws-lib install kit")
    return ids


@contextmanager
def instrument(heads, counts):
    """Observe actual provider snapshot requests, key iteration and returned blobs."""
    init, iterate, raw, revision = (
        Snapshot.__init__,
        Snapshot.__iter__,
        Snapshot._raw_many,
        _collection.revision,
    )
    seen = set()

    def opened(self, *a, **kw):
        init(self, *a, **kw)
        if self.commit in heads:
            seen.add(self.commit)
            counts["snapshots"] += 1
            counts["providers"] = len(seen)

    def keys(self):
        for key in iterate(self):
            if self.commit in heads:
                counts["keys"] += 1
            yield key

    def reads(self, keys):
        result = raw(self, keys)
        if self.commit in heads:
            for key, packed in result.items():
                if VirtualFS._is_vfs_key(key):
                    path = VirtualFS._decode_path(key)
                    if "/private/" in path:
                        counts["private_reads"] += 1
                    field = "marker" if path.endswith("/ABOUT.md") else "payload"
                    counts[field + "s"] += 1
                    counts[field + "_bytes"] += len(self._repo._codec.decode(packed))
        return result

    def hashes(files):
        counts["hashes"] += 1
        return revision(files)

    with (
        patch.object(Snapshot, "__init__", opened),
        patch.object(Snapshot, "__iter__", keys),
        patch.object(Snapshot, "_raw_many", reads),
        patch.object(_collection, "revision", hashes),
    ):
        yield


def holds(store):
    return sum(name.startswith("@store/commons/") for name in store.repo.branches)


def exercise(store, peers, heads, case, serial):
    viewer = "pinned" if case in ("pin", "deps", "deps-all") else f"read-{serial}"
    rows = []
    with (
        closing(Commons(store, sessions=peers, viewer=viewer)) as view,
        store.open(viewer, mounts=view.mounts) as ws,
    ):
        view.register(ws)
        if case.startswith("watch-"):
            leaf = case.removeprefix("watch-")
            source = f"{peers[0]}:shared/kit/{leaf}.md"
            ws.files.write("ws-watch.toml", f'paths = ["{source}"]\n')
        for phase in ("cold", "repeat"):
            counts = Counter()
            with instrument(heads, counts):
                start = perf_counter()
                if case == "list":
                    assert len(ws.files.fs.list("/commons")) == len(peers)
                elif case == "leaf":
                    assert ws.files.fs.read("/commons/kit/short.md") == b"hello"
                elif case == "metadata":
                    data = json.loads(ws.files.fs.read("/commons/kit/.source.json"))
                    assert data["commit"] in heads
                elif case in ("deps", "deps-all"):
                    report = view.dependencies(
                        consumer=viewer if case == "deps" else None
                    )
                    assert len(report.edges) == 1 and not report.incomplete
                else:
                    with ws.turn(inbox=ws.inbox()) as turn:
                        preview = turn.opening(woken=False) or ""
                        if case.startswith("watch-") and phase == "cold":
                            assert "Initial contents" in preview
                            if case == "watch-long":
                                assert "[truncated, run: " in preview
                        else:
                            assert not preview
                elapsed = (perf_counter() - start) * 1000
            counts["held"] = holds(store)
            rows.append((phase, counts, elapsed))
    after = holds(store)
    for _, counts, _ in rows:
        counts["after_close"] = after
        assert not after and not counts["private_reads"], (case, counts)
        if case in ("idle", "deps"):
            assert not counts["snapshots"]
        if case == "deps-all":
            assert counts["providers"] == len(peers)
            assert not (counts["keys"] or counts["markers"] or counts["payloads"])
        if case in ("list", "leaf", "watch-short", "watch-long"):
            assert counts["payload_bytes"] < 262144
        if case in ("pin", "watch-short"):
            assert counts["providers"] <= 1
    return rows


def run(size, trials):
    with Store(memory=True) as store:
        peers = seed(store, size)
        heads = {store.repo.branches.get(sid) for sid in peers}
        assert len(heads) == size
        cases = ["idle", "list", "leaf", "metadata", "pin"]
        if hasattr(Commons, "dependencies"):
            cases.extend(("deps", "deps-all"))
        if find_spec("nontainer.wswatch") is not None:
            cases.extend(("watch-short", "watch-long"))
        for index, case in enumerate(cases):
            samples = [
                exercise(store, peers, heads, case, index * trials + i)
                for i in range(trials)
            ]
            for group in zip(*samples, strict=True):
                phase, counts, _ = group[0]
                assert all(c == counts for _, c, _ in group), group
                yield [
                    size,
                    case,
                    phase,
                    *(counts[k] for k in FIELDS),
                    round(median(elapsed for _, _, elapsed in group), 3),
                ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[1, 30, 300])
    parser.add_argument("--trials", type=int, default=3)
    args = parser.parse_args()
    if os.environ.get("NONTAINER_KV") or min(args.sizes + [args.trials]) < 1:
        parser.error("Unset NONTAINER_KV and use positive sizes and trial counts")
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(["projects", "case", "phase", *FIELDS, "median_ms"])
    for size in args.sizes:
        writer.writerows(run(size, args.trials))
