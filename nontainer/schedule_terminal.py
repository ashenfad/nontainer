"""Shell pipeline status for scheduled commands, scoped to one terminal call."""

from __future__ import annotations

import sys
from collections.abc import Callable
from contextlib import AbstractContextManager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .calltable import CallTable
    from .workspace import Workspace

pipefail = ContextVar("nontainer_pipefail", default=False)
#: Set where a command runs another terminal and passes its output on: the
#: outer shell sends it to a pipe or a file, or cuts it for the reader.
passed_on = ContextVar("nontainer_passed_on", default=False)


def shown(max_observation: int) -> int:
    """The most characters a terminal call returns now."""
    return sys.maxsize if passed_on.get() else max_observation


def fire_terminal(ws, command):
    """Run through the ordinary terminal entry point with pipefail enabled."""
    token = pipefail.set(True)
    try:
        return ws.terminal(command)
    finally:
        pipefail.reset(token)


@dataclass(frozen=True)
class FireTerminal:
    """A grant to mount an adapter's command for one scheduled invocation."""

    workspace: Workspace
    calls: CallTable
    mount: Callable[[Workspace, Callable[[], str | None]], AbstractContextManager]


def delegated_terminal(ws, execution, terminal: FireTerminal, live):
    """Hold the fire's lease through all its asks, without holding home.lock.

    Scheduled runs are quiet in the ordinary call-table notifier. Uncollected
    answers join this fire's one durable note only after a successful land.
    """
    from .calltable import note_parts
    from .errors import WorkspaceError

    fire = execution.fire
    calls = terminal.calls
    parent = calls.records.rows().calls.get(fire.id)
    if parent is None or parent.owner != live._table.owner:
        raise WorkspaceError("fire delegation needs the home store's shared call table")

    def cancel():
        # A stop already fences new asks at installation. Kill by row id
        # so a later run of a resumed child is never caught by name.
        for row in calls.calls():
            if (
                row.child
                and row.run == fire.id
                and row.scope == fire.scope
                and row.running
            ):
                calls.kill(row.id)

    def stopped():
        return "because the fire stopped" if live.killed else None

    live.on_kill(cancel)
    try:
        with terminal.mount(ws, stopped):
            outcome = fire_terminal(ws, fire.command)
        while not live.killed:
            rows = calls.records.rows()
            parent = rows.calls.get(fire.id)
            if parent is None or not parent.running or parent.kill_requested:
                live._kill()
                break
            runs = [
                row
                for row in rows.calls.values()
                if row.child and row.run == fire.id and row.scope == fire.scope
            ]
            pending = next(
                (r for r in runs if r.running and not r.kill_requested), None
            )
            if pending is not None:
                calls.wait(pending.id, timeout=0.1)
                continue
            unread = [
                row for row in runs if not row.heard and row.answered != "nothing"
            ]
            outputs = calls.records.outputs([row.id for row in unread])
            for row in unread:
                text, label, _ = note_parts(row, outputs.get(row.id))
                execution.notes.append(
                    (f"{label} (evidence from a delegate):\n{text}", ())
                )
                if row.answered == "failed" or row.state == "lost":
                    execution.delegate_error = (
                        f"delegate {row.child} {row.answered or row.state}"
                    )
            break
        return outcome
    except BaseException:
        cancel()
        raise
