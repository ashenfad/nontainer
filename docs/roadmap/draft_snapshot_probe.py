"""Probe the existing schedule scratch mechanism, not a public snapshot API."""

import argparse
import json
from contextlib import closing
from statistics import median
from time import perf_counter

from nontainer import PythonConfig, Store
from nontainer.apps import request
from nontainer.apps.dispatch import AppRuntime
from nontainer.calls import _wait_settled, schedule_scratch

HANDLER = "app/api/status.py"


def code(version):
    return f"def get(req): return {{'version': {version}}}"


def read(runtime):
    response = runtime.dispatch(request("GET", "/api/status"))
    assert response.status == 200, response.content
    return json.loads(response.content)["version"]


def verify(ws):
    base = ws.head
    ws.files.write(HANDLER, code(2))
    ws.files.write("app/data/new", "added")
    ws.files.remove("app/data/old")
    for expected in (2, 3):
        with (
            schedule_scratch(ws, base, readonly=True, working=True) as (snap, _),
            closing(AppRuntime(snap, frozen=True)) as runtime,
        ):
            assert snap.files.exists("app/data/new")
            assert not snap.files.exists("app/data/old")
            assert read(runtime) == expected
            if expected == 2:
                ws.files.write(HANDLER, code(3))
            assert read(runtime) == expected
        _wait_settled(ws)
        assert ws.head == base and ws.uncommitted
        assert ws.files.read(HANDLER) == code(3).encode()
        assert ws.store.sessions() == [ws.session]
    print("Run one saw 2 twice. Run two saw 3 twice. Author still dirty at 1.")


def measure(ws, expected, count):
    # Include the background close before starting the next sample.
    samples = []
    for _ in range(count + 2):
        start = perf_counter()
        with (
            schedule_scratch(ws, ws.head, readonly=True, working=True) as (snap, _),
            closing(AppRuntime(snap, frozen=True)) as runtime,
        ):
            opened = perf_counter()
            assert read(runtime) == expected
            first = perf_counter()
            assert read(runtime) == expected
            second = perf_counter()
        _wait_settled(ws)
        end = perf_counter()
        samples.append((opened - start, first - opened, second - first, end - start))
    ms = [round(1000 * median(column), 2) for column in zip(*samples[2:])]
    print("Median ms (open, first GET, second GET, total including close)", ms)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--heavy", action="store_true")
    parser.add_argument("--preload", action="store_true")
    parser.add_argument("--samples", type=int, default=0)
    args = parser.parse_args()
    modules = []
    if args.heavy:
        from nontainer.presets import dataframes, plotting

        modules = [dataframes(), plotting()]
    python = PythonConfig(
        isolation="process", modules=modules, preload_grants=args.preload
    )
    with (
        Store(memory=True) as store,
        store.open("author", python=python, autocommit=False) as ws,
    ):
        ws.files.write(HANDLER, code(1))
        ws.files.write("app/data/old", "old")
        ws.commit()
        if args.samples:
            print("Clean")
            measure(ws, 1, args.samples)
        verify(ws)
        if args.samples:
            print("Dirty")
            measure(ws, 3, args.samples)


if __name__ == "__main__":
    main()
