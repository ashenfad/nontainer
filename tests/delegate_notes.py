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
    a turn takes them: drained, then settled."""
    notes = helper.inbox.drain()
    helper.inbox.settle()
    return [(n.job, n.answer) for n in notes if n.job is not None]


def answered(helper: Any) -> list[str]:
    """The jobs whose answer is pending in ``helper``'s inbox; reads
    only."""
    return [n.job for n in helper.inbox.pending() if n.job is not None]


def heard(helper: Any, timeout: float = 10.0) -> list[str]:
    """Wait up to ``timeout`` seconds for an answer to be pending in
    ``helper``'s inbox; the jobs whose answers are (``[]`` on a
    timeout)."""
    deadline = time.monotonic() + timeout
    while True:
        names = answered(helper)
        left = deadline - time.monotonic()
        if names or left <= 0:
            return names
        helper.inbox.wait(timeout=min(left, 0.05), poll=0.02)


async def aheard(helper: Any, timeout: float = 10.0) -> list[str]:
    """:func:`heard`, from a coroutine."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        names = answered(helper)
        left = deadline - loop.time()
        if names or left <= 0:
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
