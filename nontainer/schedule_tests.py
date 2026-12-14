"""Host-routed, synchronous tests of workspace schedule commands."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .errors import WorkspaceError
from .workspace import TerminalResult

if TYPE_CHECKING:
    from .schedule_specs import ScheduleSpec
    from .workspace import Workspace

__all__ = ["ScheduleTest", "ScheduleTests"]


@dataclass(frozen=True)
class ScheduleTest:
    """A disposable preview on a shared store, valid during the host callback.

    Send dataclasses.asdict(request) over a trusted channel. On the worker,
    rebuild ScheduleTest(**data) and run it once on a fresh workspace opened
    for ``session`` with the host's profile and ``root``. Await the result before
    returning from the callback. No workspace, credentials or commands travel
    in the request.
    """

    session: str
    root: str
    name: str
    revision: str
    snapshot: str
    commit: str
    now: float
    last_due: float | None

    def run(self, ws: Workspace) -> TerminalResult:
        """Execute the exact working copy on a disposable fork on this worker."""
        from .schedule_fires import run_schedule_test

        if ws.store is None or ws.session != self.session or ws.root != self.root:
            raise WorkspaceError("schedule test needs the original session and root")
        head, specs, _ = ws.store.schedules(self.snapshot, root=self.root)
        if head != self.commit:
            raise WorkspaceError("schedule test snapshot expired or changed")
        schedule = specs.get(self.name)
        if schedule is None or schedule.revision != self.revision:
            raise WorkspaceError("schedule test definition does not match the snapshot")
        return run_schedule_test(ws, schedule, request=self)


ScheduleTests = bool | Callable[[ScheduleTest], TerminalResult]


def _dispatch(
    ws: Workspace,
    schedule: ScheduleSpec,
    callback: Callable[[ScheduleTest], TerminalResult],
) -> TerminalResult:
    from .calls import _draft_base, unforkable
    from .schedule_fires import _test_inputs

    why = unforkable(ws, require_autocommit=False)
    if why is not None:
        raise WorkspaceError(f"can't route a schedule test: {why}")
    with ExitStack() as cleanup:
        with ws.lock:
            session, base, now, last_due = _test_inputs(ws, schedule)
            # Pin even a clean tree so a late delivery cannot use the home branch.
            snapshot, commit = _draft_base(ws, base, cleanup, tool="ws-cron test")
        request = ScheduleTest(
            session,
            ws.root,
            schedule.name,
            schedule.revision,
            snapshot,
            commit,
            now,
            last_due,
        )
        try:
            result = callback(request)
        except Exception as exc:
            raise WorkspaceError("schedule test dispatch failed") from exc
        if not isinstance(result, TerminalResult):
            raise WorkspaceError("schedule test callback must return a TerminalResult")
        return result
