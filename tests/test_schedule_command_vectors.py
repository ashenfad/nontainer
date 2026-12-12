"""Shared ws-cron command cases, also exercised by @agex-ts/world."""

import json
from datetime import datetime
from importlib.resources import files

import pytest

from nontainer import Store
from nontainer.schedule_registry import ScheduleRegistry
from nontainer.wscron import register_wscron

CASES = json.loads(
    files("nontainer").joinpath("conformance", "schedules", "commands.json").read_text()
)["cases"]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_schedule_commands(case, monkeypatch):
    now = datetime.fromisoformat(case["now"]).timestamp()
    monkeypatch.setattr("nontainer.wscron.time", lambda: now)
    with Store(memory=True) as store, store.open("main", root="/jobs") as ws:
        register_wscron(ws)
        ws.files.write("cron/watch.cron", case["raw"])
        registry = ScheduleRegistry(store)
        registry.mark_reconciled("main", ws.head)
        if "hold" in case:
            registry.set_hold("main", "watch", case["hold"])
        before = ws.head
        preview = ws.terminal(case["command"])
        assert preview.exit_code == 0, preview.stderr
        assert preview.stdout.splitlines() == case["preview"]
        listing = ws.terminal("ws-cron ls")
        assert listing.exit_code == 0, listing.stderr
        assert listing.stdout.splitlines()[1].split("  ")[3] == case["next"]
        assert ws.head == before
