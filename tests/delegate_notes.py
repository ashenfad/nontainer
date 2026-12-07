"""Hearing a delegate's answer in a test: it comes back as a note in the
helper's inbox, and a test reads it there as a turn would."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

from nontainer import Answer


def answers(helper: Any) -> list[tuple[str, Answer]]:
    """The answers pending in ``helper``'s inbox, oldest first, taken as
    a turn takes them: drained, then settled. Each is named by its job,
    the branch the answer is from."""
    notes = helper.inbox.drain()
    helper.inbox.settle()
    return [(n.answer.branch, n.answer) for n in notes if n.answer is not None]


def answered(helper: Any) -> list[str]:
    """The jobs whose answer is pending in ``helper``'s inbox; reads
    only."""
    return [n.answer.branch for n in helper.inbox.pending() if n.answer is not None]


def heard(helper: Any, timeout: float = 10.0, at_least: int = 1) -> list[str]:
    """Wait up to ``timeout`` seconds for ``at_least`` answers to be
    pending in ``helper``'s inbox; the jobs whose answers are (fewer on
    a timeout)."""
    deadline = time.monotonic() + timeout
    while True:
        names = answered(helper)
        left = deadline - time.monotonic()
        if len(names) >= at_least or left <= 0:
            return names
        helper.inbox.wait(timeout=min(left, 0.05), poll=0.02)


async def aheard(helper: Any, timeout: float = 10.0, at_least: int = 1) -> list[str]:
    """:func:`heard`, from a coroutine."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        names = answered(helper)
        left = deadline - loop.time()
        if len(names) >= at_least or left <= 0:
            return names
        await helper.inbox.await_pending(timeout=min(left, 0.05), poll=0.02)


def after_recording(monkeypatch: Any, then: Any) -> None:
    """Call ``then(helper, name)`` on a run's own thread once it has
    recorded its answer, and before the run ends: the gap where the
    job's branch is already free."""
    from nontainer.sessions import Sessions

    retire = Sessions._retire

    def retiring(self: Any, name: str, ids: Any) -> None:
        retire(self, name, ids)
        if getattr(self._worker, "active", False):
            then(self, name)

    monkeypatch.setattr(Sessions, "_retire", retiring)


def hold_after_recording(monkeypatch: Any) -> tuple[threading.Event, threading.Event]:
    """Hold the first run between recording its answer and ending:
    ``(entered, release)``."""
    entered, release = threading.Event(), threading.Event()
    held: list[str] = []

    def hold(helper: Any, name: str) -> None:
        if not held:
            held.append(name)
            entered.set()
            release.wait(10)

    after_recording(monkeypatch, hold)
    return entered, release


def age(helper: Any, name: str, seconds: float) -> None:
    """Rewind when job ``name`` was last in use: its child's record and
    the end of its latest run, both ``seconds`` ago. A sweep measures
    idleness from the later of the two."""
    from dataclasses import replace

    then = time.time() - seconds

    def rewind(rows: Any, read: Any) -> Any:
        rows.children[name] = replace(rows.children[name], touched=then)
        row = rows.latest(name)
        if row is not None and row.finished is not None:
            rows.calls[row.id] = replace(row, finished=then)
        return None, {}, set()

    helper.calls.records.change(rewind)


def ghost(
    table: Any,
    name: str,
    *,
    beat_age: float = 1000.0,
    task: str = "lost",
    asks: Any = (),
) -> None:
    """Plant job ``name`` in call table ``table``, its run started by a
    process that last renewed its lease ``beat_age`` seconds ago."""
    from nontainer.calltable import Call, Child

    beat = time.time() - beat_age

    def plant(rows: Any, read: Any) -> Any:
        rows.children[name] = Child(name, touched=beat)
        row_id = f"t{rows.next}"
        rows.next += 1
        rows.calls[row_id] = Call(
            id=row_id,
            tool="sessions",
            summary=f"{name}: {task}",
            state="running",
            started=beat,
            owner="dead",
            beat=beat,
            child=name,
            child_run="dead.1",
            task=task,
            asks=tuple(asks),
        )
        return None, {}, set()

    table.records.change(plant)


def latest(helper: Any, name: str) -> Any:
    """Job ``name``'s latest run: its row in the helper's call table."""
    return helper.calls.records.rows().latest(name)
