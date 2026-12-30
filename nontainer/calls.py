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
session holds the call's work, and the :class:`Landing`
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
- a terminal script naming a command registered with ``in_place=True``,
  such as ``ws-git``. The agent's git keeps its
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
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, TypeVar

from .environments import _borrow_live
from .errors import CallLost, HeadMoved, LandConflict, NotSupportedError, WorkspaceError

if TYPE_CHECKING:
    from .calltable import LiveCall
    from .store import Ref
    from .workspace import Mount, Workspace

__all__ = [
    "Landing",
    "land_call",
    "names_ws_git",
    "run_forked",
    "run_in_place",
    "scratch_name",
    "unforkable",
]

T = TypeVar("T")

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
    change did not land. ``held`` names the scratch session holding the
    change when it did not land, and ``reason`` says why: the paths and
    cache keys the session changed differently since the call started
    (``conflicts``), or the error the land raised. ``killed`` says the
    call was stopped (:meth:`~nontainer.calltable.CallTable.kill`) and
    its change dropped with its scratch session.
    """

    commit: str | None = None
    held: str | None = None
    reason: str | None = None
    conflicts: tuple[str, ...] = ()
    killed: bool = False

    @property
    def landed(self) -> bool:
        """The change is on the session, or there was none."""
        return self.held is None and not self.killed


def _names_command(command: str, name: str) -> bool:
    # Conservative text match across the whole script, including pipelines,
    # assignments and quoted arguments. Shell expansion can hide a name.
    return re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", command) is not None


def names_ws_git(command: str) -> bool:
    """Whether a terminal command names the ``ws-git`` verb."""
    return _names_command(command, "ws-git")


def unforkable(ws: Workspace, *, require_autocommit: bool = True) -> str | None:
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
    if require_autocommit and not ws.autocommit:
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
    call's is dropped, a call found lost keeps its scratch session, even
    when its table stopped it for that). The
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


def land_call(
    ws: Workspace,
    tool: str,
    base: str | Ref,
    theirs: str | Ref,
    *,
    live: LiveCall,
    info: Mapping[str, Any] | None = None,
    expect_head: str | Ref | None = None,
) -> Landing:
    """Publish a change made elsewhere as call ``live``'s result: land
    the change from ``base`` to ``theirs`` on ``ws`` under
    ``{"tool": tool, **info}``, once the call's table says it may.

    For work that already sits at a ref, such as a worker's validated
    result, which :func:`run_forked` would copy through a scratch
    session. The claim is the one :func:`run_forked` makes: a kill
    before it wins, and nothing is written (``Landing.killed``); a kill
    after it is too late. Then :meth:`~nontainer.Workspace.land` writes
    the change as one commit with ``info`` on it, so a retry after a
    crash finds the result in :meth:`~nontainer.Workspace.log` by what
    ``info`` names it.

    ``expect_head`` lands only onto that commit, even when the change
    would apply to the head as it is: a moved head raises
    :class:`~nontainer.errors.HeadMoved`. What can be checked without
    writing is checked before the claim, so a claim isn't spent on a
    land bound to fail: ``info`` names neither ``tool`` nor ``landed``,
    the workspace can land and holds no uncommitted writes, both states
    resolve, and the session's head is ``expect_head``. Another process
    can still move the head between that check and the land, which then
    raises :class:`~nontainer.errors.HeadMoved` (or, without
    ``expect_head``, :class:`~nontainer.errors.LandConflict`) after the
    claim, with nothing written: the caller finishes the call
    ``failed``.

    A call whose row was found lost before the claim (its lease lapsed)
    raises :class:`~nontainer.errors.CallLost`, with nothing written.
    The caller still records how the call ended.
    """
    given = dict(info or {})
    for key in ("tool", "landed"):
        if key in given:
            raise ValueError(
                f"info key {key!r} is land_call's own: name yours something else"
            )
    hold_close(ws)
    try:
        # Held from the checks to the land, so no writer here moves the
        # head between them.
        with ws.lock:
            ws._check_open()
            ws._check_writable("land")
            caps = ws.caps
            if not (caps.versioned and caps.land):
                raise NotSupportedError(
                    "the workspace can't land a change (caps.land): use the kvgit backend"
                )
            if ws.uncommitted:
                raise WorkspaceError(
                    f"session {ws.session!r} holds uncommitted writes; a land "
                    "needs a clean tree to land on: commit or discard them first"
                )
            ws._exact_state(base)
            ws._exact_state(theirs)
            if expect_head is not None:
                expected = ws._expand_commit(
                    str(getattr(expect_head, "commit", expect_head))
                )
                # The branch's own head: this handle's may lag another
                # process's commit, which the land would find.
                head = ws._provider.branch_head(ws.session)
                if head != expected:
                    raise HeadMoved(
                        f"session {ws.session!r} is at {head[:7]}, not "
                        f"{expected[:7]} as expected: nothing was landed",
                        expected=expected,
                        head=head,
                    )
            verdict = live._decide()
            if verdict == "drop":
                return Landing(killed=True)
            if verdict == "hold":
                raise CallLost(
                    f"call {live.id} was found lost before it claimed its "
                    "landing (its lease lapsed): nothing was landed"
                )
            commit = ws.land(
                base, theirs, info={"tool": tool, **given}, expect_head=expect_head
            )
        return Landing(commit=commit)
    finally:
        let_close(ws)


def run_in_place(
    ws: Workspace, call: Callable[[Workspace], T], *, live: LiveCall | None = None
) -> T:
    """Run ``call`` on ``ws`` itself, as a call recorded in a call table
    when ``live`` is its row: ``ws``'s runtime is what a kill
    interrupts, and ``ws-ps`` run by the call knows it for its own."""
    if live is None:
        return call(ws)
    live._bind(ws.runtime)
    ws._call_id = live.id
    try:
        return call(ws)
    finally:
        ws._call_id = None
        # Before the caller lets the next call onto this runtime: a kill
        # of this call must not interrupt that one.
        live._release()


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
    before = ws._scratch.files.changes if ws._scratch is not None else 0
    try:
        if live is not None:
            if scratch.session != live.fork:
                live._moved(scratch.session)
            scratch._call_id = live.id
        # Linked until the scratch session settles with its processes
        # gone: draining ws reaches the call, and a drain after the call
        # returns still waits for what it started.
        ws.runtime._link(scratch.runtime)
        if live is not None:
            live._bind(scratch.runtime)
        try:
            result = call(scratch)
        finally:
            if ws._scratch is not None and ws._scratch.files.changes != before:
                ws._scratch_moved()
        # Inside the cleanup too: a call table that can't be read for the
        # verdict, or a land that fails outright, must still settle the
        # scratch session and let go of its runtime.
        landing = _conclude(ws, scratch, base, tool, live)
    except BaseException:
        _settle(ws, scratch, delete=True)
        raise
    _settle(ws, scratch, delete=landing.held is None)
    return result, landing


def _conclude(
    ws: Workspace, scratch: Workspace, base: str, tool: str, live: LiveCall | None
) -> Landing:
    """Decide what becomes of a finished call's change, and land it on
    ``ws`` when it is to land."""
    verdict = live._decide() if live is not None else "land"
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
    if verdict == "hold":
        return Landing(
            held=scratch.session,
            reason=(
                "the call outlived its hold on the session: its call table "
                "marked it lost before it ended"
                + (", and stopped it" if live is not None and live.killed else "")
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
        return Landing(held=name, reason=str(e), conflicts=e.conflicts)
    except WorkspaceError as e:
        return Landing(held=name, reason=str(e))


def _open_scratch(
    ws: Workspace,
    at: str,
    *,
    name: str | None = None,
    schedule: bool = False,
    settings: dict[str, Any] | None = None,
) -> Workspace:
    """A scratch session at ``at`` with ``ws``'s settings, commands and
    shell environment, its ws-* verbs bound to itself, named ``name``
    when that is free. Its ``ws-ps`` reads ``ws``'s call table."""
    store = ws.store
    assert store is not None
    if settings is None:
        settings = ws._settings.as_kwargs()
        _borrow_live(ws, settings)
    for _ in range(5):
        name = name or scratch_name(ws)
        try:
            with _temp_directory() if schedule else nullcontext():
                scratch = store.scratch(
                    at,
                    name,
                    commands=ws.runtime.forkable_commands(),
                    autocommit=True,
                    **settings,
                )
            break
        except WorkspaceError:
            if not store.exists(name):
                raise
            name = None
    else:
        raise WorkspaceError(f"no free scratch session name for {ws.session!r}")
    try:
        _bind_scratch(ws, scratch, schedule=schedule)
    except BaseException:
        _settle(ws, scratch, delete=True, schedule=schedule)
        raise
    return scratch


def _bind_scratch(ws: Workspace, scratch: Workspace, *, schedule: bool) -> None:
    scratch.runtime.env.update(ws.runtime.env)
    scratch._call_table = ws._call_table
    scratch._schedule_home = getattr(ws, "_schedule_home", ws.session)
    for key in (
        "_schedule_inbox",
        "_schedule_registry",
        "_schedule_timezone",
        "_schedule_delegate",
        "_schedule_fire",
    ):
        if hasattr(ws, key):
            setattr(scratch, key, getattr(ws, key))
    ws._adopt_commands(scratch)
    if not schedule:
        ws._lend_scratch(scratch)
    if schedule:
        from .wscron import register_wscron
        from .wsgit import register_wsgit
        from .wsps import register_wsps
        from .wswake import register_wswake

        register_wsgit(scratch)
        register_wscron(scratch)
        register_wswake(scratch)
        if "ws-ps" not in scratch.runtime.commands:
            register_wsps(scratch)
    if "ws-git" in scratch.runtime.commands:
        scratch.runtime.commands["ws-git"] = (
            _schedule_ws_git(scratch) if schedule else _refuse_ws_git
        )


@contextmanager
def _temp_directory() -> Iterator[None]:
    from .runtime import _scratch_temp

    token = _scratch_temp.set(True)
    try:
        yield
    finally:
        _scratch_temp.reset(token)


def _fresh_mounts(mounts: Mapping[str, Mount], stack: ExitStack) -> dict[str, Mount]:
    """Acquire each scheduled view once. Never add an ungranted point."""
    result = dict(mounts)
    captures = {}
    for point, mount in mounts.items():
        policy = mount._policy
        if policy is None or policy.fresh is None:
            continue
        if policy not in captures:
            captures[policy] = policy.fresh(stack)
        replacement = captures[policy][point]
        if replacement.fs is None or not replacement.readonly:
            raise ValueError(f"Expected a read-only filesystem object at {point}")
        renewed = replacement._policy
        if (
            renewed is None
            or renewed.import_roots != policy.import_roots
            or renewed.protected != policy.protected
        ):
            raise ValueError(f"Scheduled capture changed workspace policy at {point}")
        result[point] = replacement
    return result


@contextmanager
def schedule_scratch(
    ws: Workspace,
    base: str,
    *,
    readonly: bool,
    live: LiveCall | None = None,
    working: bool = False,
    source_session: str | None = None,
) -> Iterator[tuple[Workspace, Callable[[], None]]]:
    """Run a schedule at an exact base, or test with staged changes."""
    store = ws.store
    if store is None:
        raise WorkspaceError("schedules need a workspace opened through a Store")
    hold_close(ws)
    with ExitStack() as staging:
        staging.callback(let_close, ws)
        _wait_settled(ws)
        if not readonly:
            why = unforkable(ws, require_autocommit=not working)
            if why is not None:
                raise WorkspaceError(f"can't run a writable schedule: {why}")
        session = source_session or ws.session
        if working:
            with ws.lock:
                if ws.uncommitted:
                    session, base = _draft_base(ws, base, staging, tool="ws-cron test")
        settings = ws._settings.as_kwargs()
        _borrow_live(ws, settings)
        settings["mounts"] = _fresh_mounts(settings["mounts"], staging)
        if readonly:
            settings["mounts"] = {
                point: replace(mount, readonly=True)
                for point, mount in settings["mounts"].items()
            }
            with _temp_directory():
                scratch = store._frozen_workspace(
                    store._provider_at_commit(session, base),
                    commands=ws.runtime.forkable_commands(),
                    **settings,
                )
        else:
            scratch = _open_scratch(
                ws,
                f"{session}@{base}",
                name=live.fork if live is not None else None,
                schedule=True,
                settings=settings,
            )
        keep = False

        def retain() -> None:
            nonlocal keep
            keep = True

        try:
            if readonly:
                _bind_scratch(ws, scratch, schedule=True)
            scratch.runtime.env["TMPDIR"] = "/tmp"
            if live is not None:
                fork = None if readonly else scratch.session
                if fork != live.fork:
                    live._moved(fork)
                scratch._call_id = live.id
                scratch._call_table = live._table
            ws.runtime._link(scratch.runtime)
            if live is not None:
                live._bind(scratch.runtime)
            yield scratch, retain
        finally:
            _settle(ws, scratch, delete=not (readonly or keep), schedule=True)


def _draft_base(
    ws: Workspace, base: str, cleanup: ExitStack, *, tool: str
) -> tuple[str, str]:
    """Snapshot the parent buffer into a disposable branch. Hold ws.lock."""
    from kvgit import BranchExistsError

    store = ws.store
    assert store is not None
    repo = store.repo
    worktree = ws._provider.worktree
    status = worktree.status()
    for _ in range(5):
        name = f"{ws.session}.call-{secrets.token_hex(16)}"
        try:
            repo.branches.create(name, at=base)
        except BranchExistsError:
            continue
        break
    else:
        raise WorkspaceError(f"no free draft branch name for {ws.session!r}")
    cleanup.callback(store.delete, name)
    if not status.updated and not status.removed:
        return name, base
    snapshot = repo.worktree(name)
    snapshot.update(worktree.get_many(*status.updated))
    for key in status.removed:
        del snapshot[key]
    snapshot.commit(info={"tool": tool})
    return name, snapshot.head


def _schedule_ws_git(ws: Workspace) -> Any:
    from termish import CommandResult

    from .wsgit import FERRY
    from .wsverb import tag

    command = ws.runtime.commands["ws-git"]

    def readonly_git(ctx: Any) -> Any:
        if ctx.args and ctx.args[0] in ("log", "diff", "show"):
            return command(ctx)
        return CommandResult(
            exit_code=1, stderr="schedules can only use ws-git log, diff, and show"
        )

    return tag(readonly_git, FERRY)


def _refuse_ws_git(ctx: Any) -> Any:
    from termish import CommandResult

    return CommandResult(exit_code=1, stderr=_WS_GIT_REFUSAL + "\n")


def _settle(
    ws: Workspace, scratch: Workspace, *, delete: bool, schedule: bool = False
) -> None:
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

    # Scoped views must outlive every scratch borrower, including nested
    # calls still settling. Close these local workspaces before stack exit.
    if schedule and any(
        mount._policy is not None and mount._policy.fresh is not None
        for mount in ws._settings.mounts.values()
    ):
        settle()
        return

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
