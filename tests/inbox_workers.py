"""Process entry points for the shared-inbox tests.

A spawned process imports its target by module name, so these live in
a module of their own rather than in the test file. Each opens the
session ``s``'s inbox on the store at ``path`` the way a separate
worker would: its own ``Store``, its own ``Inbox`` object, its own
attempts.
"""

from __future__ import annotations

import time
from typing import Any

from nontainer.store import Store


def _inbox(path: str) -> Any:
    return Store(path).inbox("s")


def put_ids(path: str, ids: list[str], barrier: Any, pace: float = 0.0) -> None:
    """Put a note for each id, starting when every worker is ready, and
    ``pace`` seconds apart: notes arriving one by one, as a person's
    messages do, give both takers a chance at each."""
    inbox = _inbox(path)
    barrier.wait()
    for note_id in ids:
        inbox.put(f"note {note_id}", id=note_id)
        if pace:
            time.sleep(pace)


def take(path: str, role: str, barrier: Any, done: Any, out: Any) -> None:
    """Take notes until the producer is done and none are pending:
    ``tool`` drains them under this object's attempt, as a tool result
    would; ``host`` claims them into fresh attempts, as a host ending a
    run would. Reports ``(role, [(note id, attempt), ...])``."""
    inbox = _inbox(path)
    got: list[tuple[str, str]] = []
    barrier.wait()
    while True:
        finished = done.is_set()
        if role == "tool":
            attempt = inbox._attempt
            notes = inbox.drain()
        else:
            attempt, notes = inbox._claim()
        got.extend((note.id, attempt) for note in notes)
        if finished and not notes and not inbox.pending():
            break
        time.sleep(0.001)
    out.put((role, got))


def drain_and_hang(path: str, drained: Any) -> None:
    """Drain the inbox under a short lease, say so, and hang until
    killed: a turn whose process dies holding a delivery."""
    inbox = Store(path).inbox("s", beat_every=0.05, orphan_after=0.5)
    inbox.drain()
    drained.set()
    time.sleep(120)
