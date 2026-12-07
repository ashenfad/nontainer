"""Tool calls run on a fork of the session, and landed when they end.

A call that runs in place holds the workspace's lock for as long as it
runs, so nothing else can commit to the session meanwhile: a turn's end
storing the conversation, a delegate's change landing, a host-side
write. A forked call holds the lock only to start and to land.

:func:`run_forked` runs one call in a scratch session at the session's
head (:meth:`~nontainer.Store.scratch`: the commit's state as it is,
files, cache, the agent's ws-git state and a narrowed view alike).
When the call ends, its change lands on the session as one commit under
the call's own tool (:meth:`~nontainer.Workspace.land`), so the log, the
agent's ``ws-git status`` and the call's result read as they would had
it run in place. The scratch session is then closed and deleted, off the
call's path: the next forked call waits for it, and so does
:meth:`~nontainer.Workspace.close`. Its runtime stays linked to the
session's until the processes the call started are gone, so a
:meth:`~nontainer.Workspace.drain` after the call has returned still
waits for them.

A change that no longer applies, because the session changed the same
file or cache key since the call started, does not land. The scratch
session is kept with the call's work on it, and the :class:`Landing`
says so; nothing on the session changes.

**Machines.** A scratch session's executor is its own, built from the
session's ``executor_factory``. On ``DudExecutor`` that is a VM from
dud's pool, whose state affinity matches a parked machine by the commit
its tree holds. The scratch session's head IS the session's head, so a
machine parked under that commit resumes without a tree push. When the
call lands onto a session still where the call started, the landed
commit holds exactly the files the machine holds, so the
machine parks under that commit, which is where the next call starts.

**What runs in place instead** (:func:`unforkable` says why):

- a workspace that can't land a fork's change: not versioned, without
  ``caps.land``, not opened through a :class:`~nontainer.Store` that
  makes scratch sessions (the kvgit backend, without a
  ``provider_factory``), or frozen;
- a workspace whose calls don't commit (``autocommit`` off, the
  turn-granularity mode): a call's change is a commit to land, and a
  session holding staged work refuses one;
- a workspace with trees attached (``ws.files.attach``, ``ws-git
  worktree add``): an attachment belongs to the open workspace, not to
  its commit, so a scratch session would not see it;
- a terminal command that names ``ws-git``. The agent's git keeps its
  index and commit graph in the session's own bookkeeping, which a land
  leaves where it is, so a ws-git verb has to run on the session
  itself. A ``ws-git`` reached some other way inside a forked call (a
  script that calls it) refuses, and says to run it as a command of its
  own, rather than act on state the land would drop.
"""

from __future__ import annotations

import re
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar

from .errors import HeadMoved, LandConflict, WorkspaceError

if TYPE_CHECKING:
    from .calltable import LiveCall
    from .workspace import Workspace

__all__ = [
    "Landing",
    "names_ws_git",
    "run_forked",
    "run_in_place",
    "scratch_name",
    "unforkable",
]

T = TypeVar("T")

_WS_GIT = re.compile(r"(?<![\w-])ws-git(?![\w-])")

_WS_GIT_REFUSAL = (
    "ws-git: can't run inside this call, which runs on a fork of the session; "
    "the agent's git lives in the session itself. Run ws-git as a terminal "
    "command of its own."
)


@dataclass(frozen=True)
class Landing:
    """Where a forked call's change went.

    ``commit`` is the commit it landed as on the session, or ``None``
    when the call changed nothing (there was nothing to land) or the
    change did not land. ``kept`` names the scratch session holding the
    change when it did not land, and ``reason`` says why: the paths and
    cache keys the session changed differently since the call started
    (``conflicts``), or the error the land raised. ``killed`` says the
    call was stopped (:meth:`~nontainer.calltable.CallTable.kill`) and
    its change dropped with its scratch session.
    """

    commit: str | None = None
    kept: str | None = None
    reason: str | None = None
    conflicts: tuple[str, ...] = ()
    killed: bool = False

    @property
    def landed(self) -> bool:
        """The change is on the session, or there was none."""
        return self.kept is None and not self.killed


def names_ws_git(command: str) -> bool:
    """Whether a terminal command names the ``ws-git`` verb."""
    return bool(_WS_GIT.search(command))


def unforkable(ws: Workspace) -> str | None:
    """Why calls on ``ws`` can't run on a fork, or ``None`` when they can."""
    store = ws.store
    if store is None:
        return "the workspace was not opened through a Store"
    if store.backend != "kvgit" or getattr(store, "_provider_factory", None):
        return "the store can't make scratch sessions (Store.scratch)"
    caps = ws.caps
    if not (caps.versioned and caps.land):
        return "the workspace can't land a fork's change (caps.land)"
    if ws.frozen:
        return "the workspace is a frozen snapshot"
    if not ws.autocommit:
        return "the workspace's calls don't commit (autocommit is off)"
    if ws.files.attachments():
        return "the workspace has attached trees, which a scratch session lacks"
    return None


def run_forked(
    ws: Workspace,
    tool: str,
    call: Callable[[Workspace], T],
    *,
    live: LiveCall | None = None,
) -> tuple[T, Landing]:
    """Run ``call`` on a scratch session at ``ws``'s head, land its
    change on ``ws`` under ``{"tool": tool}``, and return what ``call``
    returned with where the change went.

    ``call`` gets the scratch session's workspace and must do its work
    there. Interrupting ``ws``'s runtime does not reach the call, which
    runs in the scratch session's runtime: killing ``live`` does.
    Draining ``ws`` drains the call's runtime too, and ``ws.close()``
    waits for the call to land. If ``call`` raises, or deciding what becomes of
    its change does (a call table that can't be read), nothing lands,
    the scratch session is deleted, and the error propagates. Refuses
    with :class:`ValueError` a workspace :func:`unforkable` names a
    reason for.

    ``live`` is the call's row in a call table
    (:meth:`~nontainer.calltable.CallTable.start`): the scratch session
    takes the name it was started with, its runtime is what a kill
    interrupts, and the change lands only if the table says so (a killed
    call's is dropped, a call found lost keeps its scratch session). The
    caller still records how the call ended.
    """
    why = unforkable(ws)
    if why is not None:
        raise ValueError(f"can't run a call on a fork: {why}")
    hold_close(ws)
    try:
        return _run_forked(ws, tool, call, live)
    finally:
        let_close(ws)


def hold_close(ws: Workspace) -> None:
    """Hold ``ws.close()`` off until a matching :func:`let_close`: for
    work that lands on ``ws``, or reports how one of its calls ended,
    after the code that started it has returned. Holds nest."""
    with ws._calls_idle:
        ws._calls_running += 1


def let_close(ws: Workspace) -> None:
    """End a hold :func:`hold_close` took."""
    with ws._calls_idle:
        ws._calls_running -= 1
        ws._calls_idle.notify_all()


def run_in_place(
    ws: Workspace, call: Callable[[Workspace], T], *, live: LiveCall | None = None
) -> T:
    """Run ``call`` on ``ws`` itself, as a call recorded in a call table
    when ``live`` is its row: ``ws``'s runtime is what a kill
    interrupts, and ``ws-ps`` run by the call knows it for its own."""
    if live is None:
        return call(ws)
    live.bind(ws.runtime)
    ws._call_id = live.id
    try:
        return call(ws)
    finally:
        ws._call_id = None
        # Before the caller lets the next call onto this runtime: a kill
        # of this call must not interrupt that one.
        live.release()


def scratch_name(ws: Workspace) -> str:
    """A name for a scratch session running a call for ``ws``."""
    return f"{ws.session}.call-{secrets.token_hex(3)}"


def _run_forked(
    ws: Workspace,
    tool: str,
    call: Callable[[Workspace], T],
    live: LiveCall | None,
) -> tuple[T, Landing]:
    _wait_settled(ws)
    store = ws.store
    assert store is not None  # unforkable() checked
    with ws.lock:
        ws._check_open()
        if ws.uncommitted:
            # A fork point is a commit: writes the session holds
            # uncommitted are committed first, so the call sees them.
            ws.commit({"tool": "fork", "call": tool})
        base = ws.head
    assert base is not None  # a versioned workspace has a head
    scratch = _open_scratch(
        ws, f"{ws.session}@{base}", name=live.fork if live is not None else None
    )
    try:
        if live is not None:
            if scratch.session != live.fork:
                live.moved(scratch.session)
            scratch._call_id = live.id
        # Linked until the scratch session settles with its processes
        # gone: draining ws reaches the call, and a drain after the call
        # returns still waits for what it started.
        ws.runtime._link(scratch.runtime)
        if live is not None:
            live.bind(scratch.runtime)
        result = call(scratch)
        # Inside the cleanup too: a call table that can't be read for the
        # verdict, or a land that fails outright, must still settle the
        # scratch session and let go of its runtime.
        landing = _conclude(ws, scratch, base, tool, live)
    except BaseException:
        _settle(ws, scratch, delete=True)
        raise
    _settle(ws, scratch, delete=landing.kept is None)
    return result, landing


def _conclude(
    ws: Workspace, scratch: Workspace, base: str, tool: str, live: LiveCall | None
) -> Landing:
    """Decide what becomes of a finished call's change, and land it on
    ``ws`` when it is to land."""
    verdict = live.decide() if live is not None else "land"
    if verdict == "drop":
        return Landing(killed=True)
    if scratch.uncommitted:
        # Writes the call left uncommitted (an app request's, which
        # commits nothing itself) are part of its change.
        with scratch.lock:
            scratch.commit({"tool": tool})
    head = scratch.head
    if head == base:
        return Landing()
    if verdict == "keep":
        return Landing(
            kept=scratch.session,
            reason=(
                "the call outlived its hold on the session: its call table "
                "marked it lost before it ended"
            ),
        )
    return _land(ws, scratch, base, head, tool)


def _land(
    ws: Workspace, scratch: Workspace, base: str, head: str, tool: str
) -> Landing:
    """Land the scratch session's change from ``base`` to ``head`` on
    ``ws``, and say where it went.

    Writes ``ws`` holds uncommitted by then (a request the host's
    preview served, a host-side write) are committed first, as at the
    fork point: a land needs a clean tree, and the call's change must
    not be kept off for writes it never touched. The lock is held from
    that commit to the land, so nothing writes between them."""
    name = scratch.session
    change = (f"{name}@{base}", f"{name}@{head}")
    info = {"tool": tool}
    try:
        with ws.lock:
            if ws.uncommitted:
                ws.commit({"tool": "land", "call": tool})
            try:
                commit = ws.land(*change, info=info, expect_head=base)
            except HeadMoved:
                # The session moved while the call ran: land onto where
                # it is now, which refuses a change that no longer
                # applies.
                return Landing(commit=ws.land(*change, info=info))
        if commit is not None:
            # The session was where the call started, so the landed
            # commit holds exactly the scratch session's files: its
            # machine parks under the commit the next call starts at.
            scratch._state_alias = (commit, head)
        return Landing(commit=commit)
    except LandConflict as e:
        return Landing(kept=name, reason=str(e), conflicts=e.conflicts)
    except WorkspaceError as e:
        return Landing(kept=name, reason=str(e))


def _open_scratch(ws: Workspace, at: str, *, name: str | None = None) -> Workspace:
    """A scratch session at ``at`` with ``ws``'s settings, commands and
    shell environment, its ws-* verbs bound to itself, named ``name``
    when that is free. Its ``ws-ps`` reads ``ws``'s call table."""
    store = ws.store
    assert store is not None
    for _ in range(5):
        name = name or scratch_name(ws)
        try:
            scratch = store.scratch(
                at,
                name,
                commands=ws.runtime.forkable_commands(),
                autocommit=True,
                **ws._settings.as_kwargs(),
            )
            break
        except WorkspaceError:
            if not store.exists(name):
                raise
            name = None
    else:
        raise WorkspaceError(f"no free scratch session name for {ws.session!r}")
    try:
        scratch.runtime.env.update(ws.runtime.env)
        scratch._call_table = ws._call_table
        ws._adopt_commands(scratch)
        if "ws-git" in scratch.runtime.commands:
            scratch.runtime.commands["ws-git"] = _refuse_ws_git
    except BaseException:
        _settle(ws, scratch, delete=True)
        raise
    return scratch


def _refuse_ws_git(ctx: Any) -> Any:
    from termish import CommandResult

    return CommandResult(exit_code=1, stderr=_WS_GIT_REFUSAL + "\n")


def _settle(ws: Workspace, scratch: Workspace, *, delete: bool) -> None:
    """Close the scratch session, and delete it when ``delete``, on a
    thread of its own. Closing parks its machine, which takes a moment
    the call's result need not wait for."""
    name = scratch.session
    store = ws.store

    def settle() -> None:
        try:
            # A drain that waits for nothing: it closes the session, and
            # says whether the processes the call started are gone. Ones
            # still ending (a supervised tree's grace), or out of reach,
            # keep the runtime linked, so a drain of ws answers for them.
            status = scratch.drain(timeout=0).status
            if status in ("confirmed", "unsupported"):
                ws.runtime._unlink(scratch.runtime)
        finally:
            if delete and store is not None:
                try:
                    store.delete(name)
                except Exception:  # noqa: BLE001 - a leftover session is harmless
                    pass

    thread = threading.Thread(target=settle, name=f"settle {name}", daemon=True)
    ws._settling.append(thread)
    thread.start()


def _wait_settled(ws: Workspace) -> None:
    """Wait for earlier scratch sessions to finish closing, so a machine
    one of them parks is in the pool for the next, and let go of the
    runtimes of earlier calls whose processes are gone by now."""
    for thread in list(ws._settling):
        thread.join(timeout=60)
        if not thread.is_alive():
            try:
                ws._settling.remove(thread)
            except ValueError:
                pass
    ws.runtime._prune_linked()
