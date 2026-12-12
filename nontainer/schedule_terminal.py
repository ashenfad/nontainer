"""Shell pipeline status for scheduled commands, scoped to one terminal call."""

from __future__ import annotations

from contextvars import ContextVar

pipefail = ContextVar("nontainer_pipefail", default=False)


def fire_terminal(ws, command):
    """Run through the ordinary terminal entry point with pipefail enabled."""
    token = pipefail.set(True)
    try:
        return ws.terminal(command)
    finally:
        pipefail.reset(token)
