"""Shell pipeline status for scheduled commands, scoped to one terminal call."""

from __future__ import annotations

from contextvars import ContextVar
from threading import Event

pipefail = ContextVar("nontainer_pipefail", default=False)


def fire_terminal(ws, command):
    """Run through the ordinary terminal entry point with pipefail enabled."""
    token = pipefail.set(True)
    try:
        return ws.terminal(command)
    finally:
        pipefail.reset(token)


def delegated_terminal(ws, execution, sessions, live):
    """Hold the fire's lease through all its asks, without holding home.lock.

    Scheduled runs are quiet in the ordinary call-table notifier. Uncollected
    answers join this fire's one durable note only after a successful land.
    """
    from .adapters.wssessions import terminal_sessions
    from .calltable import note_parts
    from .errors import WorkspaceError

    fire = execution.fire
    calls = sessions.calls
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
        with terminal_sessions(ws, sessions, lambda: stopped, False, Event()):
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
            if any(row.running and not row.kill_requested for row in runs):
                with sessions._settled:
                    sessions._settled.wait(0.1)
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
