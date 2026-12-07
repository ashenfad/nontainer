"""Process entry points for the tests of delegates on a shared call
table.

A spawned process imports its target by module name, so these live in
a module of their own rather than in the test file.
"""

from __future__ import annotations

import time
from typing import Any

from nontainer.sessions import Sessions
from nontainer.store import Store


class _Hang:
    """A runner that says it started and then never answers."""

    def __init__(self, started: Any) -> None:
        self.started = started

    def run(self, session: str, task: str, *, budget: Any = None) -> str:
        self.started.set()
        time.sleep(120)
        return "never"


def ask_and_hang(path: str, started: Any) -> None:
    """Delegate a task from session ``analyst`` on its shared call table,
    renew its lease often, and hang until killed: a process that dies
    with a delegate in flight."""
    store = Store(path)
    ws = store.open("analyst")
    helper = Sessions(
        ws,
        _Hang(started),
        calls=store.calls("analyst", beat_every=0.05, orphan_after=60),
        inbox=store.inbox("analyst"),
    )
    helper.ask("go", name="doomed")
    time.sleep(120)
