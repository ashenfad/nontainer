"""Delegation, host-side: fork a session, hand it to a runner, keep
the job table.

A subagent is a branch. Everything delegation needs already exists —
``fork`` gives the child the whole world at a real commit,
``index.merge`` and ``take`` bring its work back, ``diff`` says what
it touched — and what was missing is the calling convention over them:
who mints the child's name, who hands it to the loop, who collects the
answer, and who makes the child's work mergeable.

That is this module. :class:`Sessions` is built by the embedder over a
parent workspace and a :class:`~nontainer.SessionRunner`, and the
adapters expose it to a model as the ``sessions`` tool. It runs
entirely on the host: nothing here enters an executor, so nothing about
it changes per rung and nothing is relayed.

Two rules earn their place here rather than in the runner:

- **The fork point is a commit, and the helper takes it.** ``fork``
  lands the parent's uncommitted writes first, so the child's base is
  a state that existed and the merge base is not older than the
  parent's own edits. The runner is handed that commit (``forked_at``)
  before the first turn, because the provenance header a delegate
  arrives with names it.
- **Everything a delegate wrote is its answer.** A delegate need not
  think about ws-git at all: autocommit puts every write on its branch,
  and a delegate that never touched ws-git answers at its branch head.
  One that did commit and then wrote more would otherwise answer with
  less than it did — its last commit — and leave its merge refused. So
  when it answers, the helper commits that remainder for it, as one
  commit whose message says the delegation mechanism made it, and the
  answer names that commit. Its own commits stay in its log as the
  checkpoints they were. Authoring output (app logs, test_app
  captures; see :mod:`nontainer.ignore`) is never part of it.

Delivery is a note: :meth:`Sessions.ask` returns a :class:`Job`, and
the answer, when it lands, is put in the session's inbox, which the
helper requires. The next tool result delivers it, or a woken turn
opens with it (:mod:`nontainer.wake`); :meth:`Sessions.result` reads it
again at any time. How a parent hears that a note is waiting while it
is idle (a dot in a rail, a turn started for it) is the embedder's.

An ask starts from this session unless it is told otherwise. ``fork_from``
names another fork point — a commit somebody else tends, spelled
``session@commit`` or named by a store tag — and the child is forked
THERE instead, with a conversation of its own, since a conversation
that is not the asker's cannot be continued. The branch it was forked
from is only read: every ask forks, and the child is what the runner
drives. What reaches the parent either way is the answer and a branch;
merging it, taking files out of it or leaving it alone is the parent's
own step, and nothing here takes it.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import logging
import random
import secrets
import threading
import time
import weakref
from collections.abc import Awaitable, Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

from .answers import (
    killed_answer,
    leave_unanswered,
    lost_answer,
    render_answer,
    unanswered_text,
)
from .calltable import (
    Call,
    CallRows,
    CallTable,
    Child,
    decode_answer,
    encode_answer,
    note_id,
    note_parts,
    summarize,
)
from .errors import (
    BranchExpired,
    CommitExpiredError,
    CommitNotFoundError,
    JobRunning,
    NotSupportedError,
    ScopeClosed,
    SessionsError,
    WorkspaceError,
)
from .ignore import Patterns, drop_ignored
from .inbox import WAKE_HINT
from .protocol import (
    SESSION_ID_RE,
    Answer,
    Ask,
    AsyncSessionRunner,
    Job,
    SessionRunner,
)

if TYPE_CHECKING:
    from .inbox import Inbox
    from .store import Ref
    from .workspace import Workspace

_logger = logging.getLogger("nontainer.sessions")

#: What joins a parent's name to a child's pet name. A slash would read
#: better and is what the design asked for, but a session id becomes a
#: branch name and a storage path, so ``SESSION_ID_RE`` allows no
#: separator at all; a dot is in the alphabet and keeps the scoping
#: visible and prefix-deletable ("every branch starting ``parent.``").
SEPARATOR = "."

#: How many names to try before giving up. Each miss appends a numeric
#: suffix, so this bounds the suffix too.
_MINT_TRIES = 8

#: The helpers open over each workspace, oldest first, so a host
#: object built for a world can find the one it delegates through
#: (:meth:`Sessions.of`). Weak both ways: a workspace or a helper
#: nobody holds any more is not kept alive by being listed.
_OPEN: "weakref.WeakKeyDictionary[Workspace, list[weakref.ref[Sessions]]]" = (
    weakref.WeakKeyDictionary()
)
_OPEN_LOCK = threading.Lock()

#: The pet-name vocabulary, kept in the module so delegation costs no
#: dependency. Two words is enough to be typable and quotable across a
#: turn ("merge sleepy-otter"); a numeric suffix settles collisions.
_ADJECTIVES = (
    "amber brave brisk calm clever curious dapper eager fond gentle glad "
    "keen lucky merry mild noble patient plucky quiet rapid ready sleepy "
    "snug solemn spry steady sunny swift tidy vivid warm wise"
).split()
_ANIMALS = (
    "badger bison crane cricket dingo falcon ferret finch gecko heron ibis "
    "jackal koala lemur lynx magpie marten mole narwhal otter owl panda "
    "puffin quail raven seal shrew stoat tapir tiger walrus wombat"
).split()


class _InFlight(SessionsError):
    """A run took the child between a resume's look and its install: the
    ask goes back to sending its task to that run."""


def pet_name(rng: "random.Random | None" = None) -> str:
    """Two words, hyphenated — a child's name as a human types it."""
    pick = (rng or random).choice
    return f"{pick(_ADJECTIVES)}-{pick(_ANIMALS)}"


def _first_line(*sources: str) -> str:
    """The first non-empty line of the first source that has one."""
    for source in sources:
        for line in source.splitlines():
            stripped = line.strip().lstrip("# ").strip()
            if stripped:
                return stripped[:72]
    return "delegated work"


def _error_text(exc: BaseException) -> str:
    """A runner's failure as the caller reads it: the exception, named.

    No traceback: the frames belong to the embedder's loop, and the
    text of an answer is read by a model that can act on "the runner
    raised TimeoutError" and cannot act on a stack.
    """
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def _running_loop() -> "asyncio.AbstractEventLoop | None":
    """The event loop running in this thread, if one is."""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _is_async(runner: Any) -> bool:
    """Whether ``runner.run`` is ``async def``."""
    return inspect.iscoroutinefunction(getattr(runner, "run", None))


# A helper constructed inside its own runner inherits attribution only.
# It still has its own table, turn scope, inbox and grants.
_RUN_ORIGIN: ContextVar[tuple[str, dict[str, Any] | None] | None] = ContextVar(
    "nontainer_run_origin", default=None
)


@dataclass(frozen=True)
class _RunOptions:
    allow_nothing: bool = False
    origin: dict[str, Any] | None = None

    @contextmanager
    def running(self, name: str) -> Iterator[None]:
        token = _RUN_ORIGIN.set((name, self.origin))
        try:
            yield
        finally:
            _RUN_ORIGIN.reset(token)

    def prepare(
        self, runner: Any, task: str, base: str | None
    ) -> tuple[str, dict[str, Any]]:
        """Only offer new keywords to runners that accept them."""
        try:
            params = inspect.signature(runner.run).parameters
        except (TypeError, ValueError):
            params = {}
        any_kwargs = any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        available = dict(
            forked_at=base,
            allow_nothing=self.allow_nothing,
            origin=dict(self.origin) if self.origin else None,
        )
        extra = {
            k: v
            for k, v in available.items()
            if any_kwargs
            or (
                k in params
                and params[k].kind
                in (
                    inspect.Parameter.KEYWORD_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                )
            )
        }
        if self.allow_nothing and "allow_nothing" not in extra:
            task += "\n\nIf there is nothing to report, answer NOTHING on the first line, then give a short reason."
        return task, extra

    def answer(self, out: Any, extra: dict[str, Any]) -> Answer:
        answer = out if isinstance(out, Answer) else Answer(text=str(out))
        if not self.allow_nothing and answer.status == "nothing":
            return replace(answer, status="answered")
        if (
            self.allow_nothing
            and "allow_nothing" not in extra
            and answer.status == "answered"
        ):
            first, _, rest = answer.text.partition("\n")
            if first.rstrip("\r") == "NOTHING":
                return replace(answer, status="nothing", text=rest.strip())
        return answer


class Sessions:
    """Delegation over one parent workspace.

    ``Sessions(ws, runner)`` gives the parent the four verbs a
    delegating agent needs — :meth:`ask`, :meth:`list`, :meth:`result`,
    :meth:`cancel` — plus :meth:`pin`. Every one is host-side and
    thread-safe: the parent workspace enforces a single writer, and
    this holds that lock exactly where it mutates the parent (the
    fork, and the diff that reads the child's changes back).

    ``budget`` is the default handed to the runner when :meth:`ask`
    names none; nontainer never interprets it. ``max_workers`` bounds
    how many delegates run at once, and ``chain`` is the provenance
    this session's OWN work descends from — a runner that builds a
    ``Sessions`` for a delegate passes the delegate's chain, so an
    answer three hops down still names every source.

    ``inbox`` is the session's :class:`~nontainer.inbox.Inbox`, and
    required: every answer is put there as a note the moment it lands,
    which is how it reaches the parent's model (a tool result delivers
    it, or a woken turn opens with it) and how an embedder hears of it
    (``inbox.await_pending()``, or a watcher of its own). The call table
    tells that inbox of its rows: a helper on a shared table needs the
    session's shared inbox (``store.inbox(session)``, which
    ``store.calls(session)`` tells already).

    **An async runner** (``run`` is ``async def``) runs on an event loop
    rather than a worker thread: ``loop``, or the loop the helper is
    built in. ``max_workers`` then bounds how many of its runs are in
    flight at once, and landing an answer, which does store work, runs
    on a thread so the loop never waits on it. :meth:`cancel` stops such
    a run, where a synchronous runner can only have its answer
    discarded. From a coroutine, :meth:`aask` asks.

    **The jobs are rows in a call table** (:mod:`nontainer.calltable`),
    ``calls``: each run of a delegate is a row there (tool ``sessions``),
    beside the calls the session's tools run, and what belongs to the
    child rather than to one run (its fork point, whether it is kept)
    is the table's record of the child. The answer is the run's row's
    output. By default the table is in memory and lasts as long as the
    helper. ``calls=store.calls(ws.session)`` keeps it in the store
    instead: a helper built later, in this process or another, finds the
    same jobs and their answers, and every helper on it sees the others'
    jobs. A run in flight then holds the table's lease on its row; one
    not renewed for the table's ``orphan_after`` (its process died, or
    stopped) is marked lost, and so is the job, with a note saying
    so, and the child is free to be resumed. A run that was only slow
    lands nothing once lost. Answers are then notes in the session's
    shared inbox, where every process sees them.

    Each run's answer is its own note. A follow-up the run did not read
    starts the next run when it lands, and a resume starts one too; the
    answer already given is not withdrawn or folded into the next.

    Not a context the parent workspace owns: build it, and
    :meth:`close` it (or use it as a context manager) when the session
    ends. Closing joins the workers; the branches stay. While it is
    open it is the workspace's helper, which :meth:`of` finds.
    """

    def __init__(
        self,
        workspace: "Workspace",
        runner: "SessionRunner | AsyncSessionRunner",
        *,
        budget: Any = None,
        max_workers: int = 4,
        chain: Iterable[str] = (),
        loop: "asyncio.AbstractEventLoop | None" = None,
        calls: "CallTable | None" = None,
        inbox: "Inbox | None" = None,
    ) -> None:
        if inbox is None:
            raise SessionsError(
                "sessions needs an inbox: an answer comes back as a note. Pass "
                f"inbox=store.inbox({workspace.session!r}), or an Inbox() the "
                "harness also hands to ws.turn(inbox=)"
            )
        named = inbox.name
        if named is not None and named != workspace.session:
            raise SessionsError(
                f"that inbox is session {named!r}'s, and these answers are "
                f"for {workspace.session!r}: pass "
                f"store.inbox({workspace.session!r})"
            )
        if calls is None:
            calls = CallTable(store=workspace.store, inbox=inbox)
        _check_table(calls, inbox, workspace.session)
        self._inbox: Inbox = inbox
        self._table: CallTable = calls
        #: Who this helper is in its runs' ids, unique across processes:
        #: a run id is ``<owner>.<token>``.
        self._owner = secrets.token_hex(6)
        self._ws = workspace
        self._terminal = threading.local()
        self._runner = runner
        parent = _RUN_ORIGIN.get()
        self._parent_origin = (
            parent[1] if parent and parent[0] == workspace.session else None
        )
        self._budget = budget
        self._max_workers = max_workers
        self._given_loop = loop
        self._chain = tuple(chain)
        self._pool = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="nontainer-sessions"
        )
        #: The loop async runs are scheduled on, and how many of them may
        #: be in flight; ``None`` until an async runner needs one. An
        #: async helper runner takes it here; an ask that brings an
        #: async runner of its own takes it then (see :meth:`_adopt`).
        self._loop: asyncio.AbstractEventLoop | None = None
        self._slots: asyncio.Semaphore | None = None
        self._lock = threading.Lock()
        if _is_async(runner):
            self._adopt(loop or _running_loop())
        #: Notified, under the lock, whenever an answer lands or a job
        #: stops running without one (a cancel, a close): what a wait
        #: for one job's answer waits for.
        self._settled = threading.Condition(self._lock)
        self._futures: dict[str, Future] = {}
        # The run token each child's future in _futures belongs to: after
        # a run lands and carries asks into the next, the child's future
        # is still the landed run's until the next one is scheduled.
        self._future_tokens: dict[str, int] = {}
        #: The child handle each run opened, by run token: a run closes
        #: its own and never one a later run on the same branch opened.
        self._children: dict[int, Workspace] = {}
        #: Each run's live handle in the call table, by run token: what
        #: the table renews the lease of, and what a kill reaches.
        self._lives: dict[int, Any] = {}
        #: The async runs, by token, and those a cancel stopped before
        #: they began: one of those returns at once when it starts.
        self._async_runs: set[int] = set()
        self._stillborn: set[int] = set()
        #: The branches with a run in flight in THIS helper, each held by
        #: the run that
        #: reserved it. A branch runs one job at a time: the runner
        #: cannot be interrupted, so a second run on one branch would
        #: drive the child the first is still driving and land its
        #: answer against the other's job. The value is the run's
        #: token, because a hold belongs to ONE run: a run that has
        #: recorded its answer still has its exit to make, and a
        #: resume that starts in between takes the branch over — the
        #: earlier run's exit must not then hand it away.
        self._busy: dict[str, int] = {}
        self._token = 0
        #: An async runner's runs in flight, by run token, so a cancel
        #: stops the run that holds the branch now and never one a
        #: resume has superseded.
        self._tasks: dict[int, asyncio.Task] = {}
        #: The coroutines waiting for one job's answer (``aask(wait=
        #: True)``): each one's loop and the event to set, under the
        #: lock, when :attr:`_settled` is notified.
        self._watchers: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
        self._closed = False
        #: Each child's shared inbox, opened on first use: where an ask
        #: to its running delegate goes.
        self._inboxes: dict[str, Inbox] = {}
        #: The runner and budget each run was started with, by token, so
        #: the run that carries its unread asks starts the same way.
        self._run_args: dict[int, tuple[Any, Any]] = {}
        #: Set once the close that set :attr:`_closed` has joined the
        #: workers and released the child handles; a later close waits
        #: for it.
        self._close_done = threading.Event()
        #: Marks a thread while it runs or lands a job of this helper: a
        #: close joins it, so it must never wait on a close.
        self._worker = threading.local()
        with _OPEN_LOCK:
            _OPEN.setdefault(workspace, []).append(weakref.ref(self))
        self._reconcile()

    @property
    def workspace(self) -> "Workspace":
        """The home workspace whose delegates this helper manages."""
        return self._ws

    @property
    def calls(self) -> "CallTable":
        """The call table this helper keeps its jobs in: each run a row,
        and each child a record."""
        return self._table

    @property
    def inbox(self) -> "Inbox":
        """The inbox answers are put into as they land."""
        return self._inbox

    @classmethod
    def of(cls, workspace: "Workspace") -> "Sessions | None":
        """The helper delegating for ``workspace``: the one built last
        over it that isn't closed, or ``None`` when there is none.

        A host object is built as its world opens (``HostObject(
        factory=)``), and the harness builds the world's helper after
        that, so a host object that delegates (a task's helper, say)
        finds the helper here, at the call: its jobs are then the
        world's delegates, listed and kept with the rest."""
        with _OPEN_LOCK:
            refs = _OPEN.get(workspace, ())
            for ref in reversed(refs):
                helper = ref()
                if helper is not None and not helper.closed:
                    return helper
        return None

    def _unlist(self) -> None:
        with _OPEN_LOCK:
            refs = _OPEN.get(self._ws)
            if refs is not None:
                refs[:] = [r for r in refs if r() not in (None, self)]

    def __repr__(self) -> str:
        rows = self._rows()
        running = sum(1 for c in rows.calls.values() if c.child and c.running)
        return (
            f"<sessions of {self._ws.session!r}: {len(rows.children)} job(s), "
            f"{running} running>"
        )

    # -- the verbs -----------------------------------------------------

    def ask(
        self,
        task: str,
        *,
        name: str | None = None,
        paths: "Iterable[str] | str | None" = None,
        inherit: 'Literal["full", "fresh"] | None' = None,
        fork_from: "str | Any | None" = None,
        resume: str | None = None,
        wait: bool = False,
        allow_nothing: bool = False,
        budget: Any = None,
        runner: "SessionRunner | AsyncSessionRunner | None" = None,
    ) -> "Job | Answer":
        """Delegate ``task`` to a fork of this session.

        Returns a :class:`Job` — the child's name, and the handle for
        every later verb — or, with ``wait=True``, blocks until the
        runner is done and returns the :class:`Answer`.

        With ``allow_nothing=True``, an answer of status ``nothing`` is
        retained for ``result`` but sends no note. Runners can accept
        ``allow_nothing`` to supply that status directly. Otherwise the task
        includes instructions for the first-line NOTHING convention.

        The child is a fork under a pet name scoped to this session
        (``parent.sleepy-otter``), taken at a real commit: uncommitted
        writes here land first and THAT commit is the merge base. An
        empty ``paths`` gives the child an empty view (no files of this
        session's, its own as it makes them) and forks it from the last
        commit, landing nothing: a child that sees none of the writes
        doesn't need them, and a fork taken mid-call would otherwise
        split that call's commit.
        ``name`` asks for a particular name, and one whose branch is
        already taken is REFUSED — a caller naming the child it means
        to address would otherwise be handed a different branch and
        send every later verb to the wrong one; the refusal says which
        branch, and that ``resume=`` is how the existing child gets its
        next task. A minted pet name carries no such intent, so a
        collision there is settled with a numeric suffix.
        ``paths`` narrows what the child's filesystem shows without
        narrowing its branch, and
        ``inherit`` decides whether the conversation at the fork point
        comes along. Unset, it follows where the child is forked: from
        this session it starts ``"fresh"``, doing work of its own on
        a brief; from anywhere else (``fork_from``) it is ``"full"``.

        ``fork_from`` starts the child somewhere else: another session as
        it is now, by its bare name; a commit named by a store tag; or
        one spelled ``session@commit`` (a short commit id and a
        session's own tag resolve here the way they do for every other
        verb). A store tag wins over a session of the same name. The
        child is forked THERE rather than here, and the branch it came
        from is only read. It arrives, unless told otherwise, with the
        conversation the fork point holds: the delegate is then the
        agent that was there, as of that commit, and the task is its
        next turn. That is what forking from elsewhere is for: another
        session's files are already in reach (``ws-git show``,
        ``checkout``, ``worktree``), and its agent's memory is not.
        ``inherit="fresh"`` gives it a conversation of its own over
        that state instead.

        ``resume`` gives a new task to a child this session already
        has: the same branch with its conversation kept, and no second
        fork. Everything that belongs to the CHILD carries over — where
        it was forked from, its base, whether it is kept — and only the
        run is new.

        A child runs one task at a time, so a resume of a child whose
        run is still in flight goes INTO that run: ``task`` is put into
        the child's shared inbox (``store.inbox(child)``) as a note from
        its principal, recorded on the job (:attr:`Job.asks`), and the
        run's :class:`Job` is returned. The delegate reads it at its next
        tool result, and the answer it gives covers both. A note the run
        never reads is taken back when it lands and starts the next run,
        with every other unread ask; a store with no shared inbox records
        the ask alone, and the next run takes it. Options that shape a
        new run (``paths``, ``inherit``, ``fork_from``, ``budget``,
        ``runner``) are refused then, and so is an ask to a run that was
        stopped and is still stopping, whose answer will be discarded.

        A resume of a finished job starts its next run, and an answer
        the parent has not heard yet stays its own note: the parent
        cannot tell whether its ask reached a run or just missed one,
        and either way no answer is lost. With ``wait=True`` the call
        blocks until the job stops running, through every run that goes
        on with it.

        ``runner`` runs this job in place of the helper's own, here and
        for this run only: a job of a different kind (a task's typed
        call, say) on a helper whose runner is another harness's. An
        async one runs on the helper's loop, the ``loop=`` it was built
        with, or the loop the ask is made from.

        The runner drives the child on a worker thread, and its answer
        comes back as a note in the session's inbox (:meth:`result`
        reads it again). A runner that raises does not
        lose the job: it resolves as ``failed`` with the exception's
        text as the answer. Whatever the child does stays on its
        branch: merging it, taking files from it or leaving it is the
        caller's own step.
        """
        self._check_open()
        self._reconcile()
        self._check_turn()
        options = dict(
            name=name,
            allow_nothing=allow_nothing,
            paths=paths,
            inherit=inherit,
            fork_from=fork_from,
            budget=budget,
            runner=runner,
        )
        if resume is not None:
            return self._ask_resume(task, resume, wait=wait, options=options)
        return self._ask(task, resume=None, wait=wait, **options)

    def _ask_resume(
        self, task: str, resume: str, *, wait: bool, options: dict[str, Any]
    ) -> "Job | Answer":
        """:meth:`ask` with ``resume``: into the run in flight on the
        child when there is one, else a run of its own. A run may start
        or land between the two looks, so each defers to the other a
        bounded number of times."""
        shaping = [
            key
            for key in ("paths", "inherit", "fork_from", "budget", "runner")
            if options[key] is not None
        ]
        if options["allow_nothing"]:
            shaping.append("allow_nothing")
        if wait and self._loop is not None and _running_loop() is self._loop:
            # Whichever run answers (the one in flight, or one it carries
            # the ask into) may be an async run on this loop, which a
            # blocking wait here would never let finish.
            raise SessionsError(
                "ask(wait=True) would block the loop its runner runs on: "
                "await sessions.aask(..., wait=True) instead"
            )
        for _ in range(_MINT_TRIES):
            sent = self._send(task, resume, wait=wait, shaping=shaping)
            if sent is not None:
                return sent
            try:
                return self._ask(task, resume=resume, wait=wait, **options)
            except _InFlight:
                # Brought up to date before the next look: a run whose
                # lease lapsed is reported lost first.
                self._reconcile()
                continue
        raise SessionsError(self._still_running(resume))

    def _ask(
        self,
        task: str,
        *,
        name: str | None,
        paths: "Iterable[str] | str | None",
        inherit: 'Literal["full", "fresh"] | None',
        fork_from: "str | Any | None",
        resume: str | None,
        wait: bool,
        allow_nothing: bool,
        budget: Any,
        runner: "SessionRunner | AsyncSessionRunner | None",
    ) -> "Job | Answer":
        """:meth:`ask` once it is known to start a run of its own."""
        runner = self._runner if runner is None else runner
        if _is_async(runner):
            self._adopt(self._given_loop or _running_loop())
        if wait and _is_async(runner) and _running_loop() is self._loop:
            raise SessionsError(
                "ask(wait=True) would block the loop its runner runs on: "
                "await sessions.aask(..., wait=True) instead"
            )
        started = time.time()
        if inherit is None:
            inherit = "full" if fork_from is not None and resume is None else "fresh"
        if inherit != "fresh" and resume is not None:
            raise SessionsError(
                "inherit must be 'fresh' when resuming: a child resumed keeps "
                "the conversation it already has, and there is no second fork "
                "to seed. A brief is content the task carries"
            )
        resuming = resume is not None
        source = None
        if resume is not None:
            previous, origin = self._resumed(resume, fork_from)
            child_name, base = previous.name, None
            # Opened only once the run is installed (see _submit): an
            # open would recreate a branch a sweep has just deleted.
            child = None
        else:
            source = point = None
            if fork_from is not None:
                given, commit, source, point = self._origin(fork_from)
                origin = (given, commit)
            else:
                origin = None
            try:
                child, child_name, base = self._fork(
                    name, paths=paths, inherit=inherit, at=point
                )
            except CommitExpiredError as exc:
                raise SessionsError(f"nothing to fork at {origin[0]!r}: {exc}") from exc
            except CommitNotFoundError as exc:
                # The funnel classifies the word; the store is what
                # knows whether it holds that commit, and it says so
                # with the commit alone.
                raise SessionsError(
                    f"{origin[0]!r} names commit {exc}, which this store does "
                    "not hold, so there is nothing to fork"
                ) from exc
        job = Job(
            name=child_name,
            task=task,
            status="running",
            started=started,
            touched=started,
            origin=origin,
        )
        try:
            job, future = self._submit(
                job,
                child,
                base,
                self._budget if budget is None else budget,
                resuming=resuming,
                allow_nothing=allow_nothing,
                runner=runner,
                source=source,
            )
        except BaseException as exc:
            # The branch was taken by another run between the check and
            # the reservation, the helper closed, or the pool is gone:
            # the handle opened for a run that will not happen is closed
            # here. The branch stays, as every branch does, unless the
            # turn that asked was stopped while it was being forked: then
            # nothing was asked, and the branch goes too.
            if child is not None:
                try:
                    child.close()
                except Exception:  # noqa: BLE001 - the refusal wins
                    pass
                if isinstance(exc, ScopeClosed):
                    self._discard_fork(child_name)
            raise
        if wait:
            return self._wait_job(child_name)
        return job

    @contextmanager
    def _from_terminal(self, call: Call) -> Iterator[None]:
        """Bind an ask to its enclosing terminal, even if it detached
        and another turn has since begun. Never pass this to a worker."""
        self._terminal.call = call
        try:
            yield
        finally:
            del self._terminal.call

    def _ask_owner(self) -> tuple[str | None, str | None]:
        call = getattr(self._terminal, "call", None)
        if call is not None:
            return call.scope, call.run
        turn = self._ws.turns.for_call()
        return (turn.scope, turn.run_id) if turn is not None else (None, None)

    def _check_turn(self) -> None:
        """Refuse an ask made in a turn attempt that was stopped, before
        anything is forked or sent: :class:`~nontainer.ScopeClosed`. The
        change that adds the run checks again, for a stop that comes
        while the fork is being made."""
        scope, _ = self._ask_owner()
        if scope is not None and self._table.closed(scope):
            raise ScopeClosed(
                f"turn attempt {scope!r} was stopped: sessions ask did not start"
            )

    def _discard_fork(self, name: str) -> None:
        """Delete the branch forked for an ask that was refused before
        any run of it started. Never raises: the refusal is what the
        caller hears."""
        store = self._ws.store
        if store is None:
            return
        try:
            store.delete([name])
        except Exception:  # noqa: BLE001 - a stray branch is the worst of it
            _logger.warning(
                "sessions: could not delete %s's branch", name, exc_info=True
            )

    async def aask(
        self, task: str, *, wait: bool = False, **options: Any
    ) -> "Job | Answer":
        """:meth:`ask`, from a coroutine: the fork, which takes the
        parent's lock and writes, runs on a thread, and ``wait=True``
        awaits the answer rather than blocking the loop."""
        if _is_async(options.get("runner") or self._runner):
            # The ask itself runs on a thread, where no loop is running.
            self._adopt(self._given_loop or _running_loop())
        job = await asyncio.to_thread(self.ask, task, wait=False, **options)
        assert isinstance(job, Job)
        if not wait:
            return job
        return await self._await_job(job.name)

    def list(self) -> list[Job]:
        """Every job this session has asked for, oldest first: each
        child as its latest run left it. A child an edit unsaid
        (:attr:`Child.unsaid <nontainer.calltable.Child.unsaid>`) is left
        out: as far as the agent knows, it never asked for it.

        A read: it changes nothing. A run whose owner died shows as
        running until something reconciles the table
        (:meth:`CallTable.reconcile <nontainer.calltable.CallTable.reconcile>`):
        an ask, a cancel, a wait, the beat of a table running calls, or
        the host."""
        return _jobs(self._rows())

    def result(self, name: str) -> Answer:
        """The answer for job ``name``: its latest run's.

        Raises :class:`~nontainer.JobRunning` while the delegate is
        still working — an unfinished job gives the turn back rather
        than blocking it —
        :class:`~nontainer.BranchExpired` for a job whose branch the
        sweep (:meth:`CallTable.sweep <nontainer.calltable.CallTable.sweep>`)
        has taken, and
        :class:`~nontainer.SessionsError` for a name no job has. A run
        that was lost, or stopped before it answered (:meth:`cancel`, a
        kill, a stop of the turn that asked), reads as a failed answer
        saying so.

        A read: it changes nothing, and the answer's note stays as it
        is. :meth:`collect` takes the note back when it is still
        pending, for a caller that hands the answer on itself.
        """
        return self._answer(name)[2]

    def _answer(self, name: str) -> "tuple[str, Call, Answer]":
        """Job ``name``'s key, latest run and answer, all from one read
        of the table; raises as :meth:`result` does."""
        rows = self._rows()
        key = self._resolve(name, rows)
        child = rows.children.get(key)
        row = rows.latest(key)
        if child is None or row is None:
            raise SessionsError(self._unknown(key, rows))
        if row.running and not row.kill_requested:
            raise JobRunning(
                f"job {key!r} is still running; ask again on a later turn "
                "(sessions list shows what is outstanding)"
            )
        if child.expired:
            raise BranchExpired(
                f"job {key!r} expired: its branch was swept after going "
                "idle long enough for the retention sweep to take it, so "
                "there is nothing left to read. Ask again (sessions ask), "
                "and pin the next one (sessions pin) if it should "
                "outlive that."
            )
        if row.state == "lost":
            return key, row, lost_answer(row)
        output = (
            self._table.records.outputs([row.id]).get(row.id)
            if row.state == "done"
            else None
        )
        if output is None:
            # Stopped (or being stopped) before it answered.
            return key, row, killed_answer(row)
        return key, row, decode_answer(output)

    def collect(self, name: str) -> Answer:
        """:meth:`result`, for a caller that hands the answer on itself:
        the answer's note is taken back while still pending, so the
        model doesn't read it twice. One already delivered is the
        caller's in its turn, and stays. The agent's ``sessions result``
        and an ask that waited collect this way, and so does a host
        that runs work on a delegate and returns its answer to the code
        that asked (a typed task run as a delegate, say). Raises as
        :meth:`result` does.

        The note is the one for the run whose answer is returned, which
        a resume landing meanwhile doesn't change. It is put first, in
        case the run's own put hasn't come yet or failed: a put of the
        same id later finds it here, withdrawn, and adds nothing. So is
        the note of a run being stopped whose runner has yet to return:
        the caller hands the model the stop now."""
        _, row, answer = self._answer(name)
        if row.quiet:
            # A scheduled answer belongs to the fire's buffered note until
            # a caller collects it. It never gets an independent inbox item.
            if not row.heard:

                def heard(rows, read):
                    current = rows.calls.get(row.id)
                    if current is not None and current.child_run == row.child_run:
                        rows.calls[row.id] = replace(current, heard=True)
                    return None, {}, set()

                self._table.records.change(heard)
            return answer
        # The collector can reach the inbox before the landing worker.
        # If that first put failed, a withdrawal found nothing, and the
        # worker (or reconciliation) would queue the answer again. Retry
        # once under the same note id while the row is still unnoted.
        for _ in range(2):
            if row.running:
                self._put_stopped(row)
            else:
                self._post(row.id)
            if self._withdraw(row) or row.noted:
                break
        return answer

    def _put_stopped(self, row: Call) -> None:
        """Put the note that tells run ``row`` was stopped, before the
        run has ended: under the row's note id, only if absent. Never
        raises: the run's end puts it later."""
        inbox = self._table.inbox
        if inbox is None:
            return
        try:
            text, label, extra = note_parts(row, None)
            inbox.put(
                text,
                id=note_id(row.id, row.owner),
                kind="mechanism",
                label=label,
                call=row.id,
                if_absent=True,
                **extra,
            )
        except Exception:  # noqa: BLE001 - the run's end puts it
            _logger.warning(
                "sessions: could not note run %s's stop", row.id, exc_info=True
            )

    def _outstanding(self) -> list[str]:
        """The jobs this session has not heard the end of: a run still
        going, or an answer whose note is not yet settled. Oldest ask
        first: what :func:`until_settled` asks of a delegate that has
        just replied."""
        self._reconcile()
        states = self._note_states()
        rows = self._rows()
        started: dict[str, float] = {}
        for call in rows.calls.values():
            if call.child is None or call.child not in rows.children:
                continue
            child = rows.children[call.child]
            if call.running or _unheard(call, child, states, pending_only=False):
                first = started.get(call.child)
                started[call.child] = (
                    call.started if first is None else min(first, call.started)
                )
        return sorted(started, key=lambda n: (started[n], n))

    @property
    def closed(self) -> bool:
        """Whether :meth:`close` has begun. A closed helper asks nothing
        more, and a wait on it ends at once."""
        with self._lock:
            return self._closed

    def _await_news(self, timeout: float) -> None:
        """Wait up to ``timeout`` seconds for news of this helper: an
        answer recorded (its note is in the inbox by then), a job
        cancelled, or a close. On a shared table, where another
        process's answer wakes nobody here, no longer than :data:`POLL`."""
        with self._settled:
            if self._closed or self._answer_pending():
                return
            self._settled.wait(self._nap(timeout))

    async def _aawait_news(self, timeout: float) -> None:
        """:meth:`_await_news`, from a coroutine: it awaits, and blocks
        nothing."""
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        watcher = (loop, event)
        with self._lock:
            if self._closed or self._answer_pending():
                return
            self._watchers.add(watcher)
        try:
            await asyncio.wait_for(event.wait(), self._nap(timeout))
        except asyncio.TimeoutError:
            pass
        finally:
            with self._lock:
                self._watchers.discard(watcher)

    def _answer_pending(self) -> bool:
        """Whether an answer's note is pending in the inbox."""
        return any(
            note.answer is not None for note in self._inbox.pending(include_held=False)
        )

    def _nap(self, left: float | None) -> float | None:
        """How long one wait for news may last: ``left``, or no longer
        than :data:`POLL` on a shared table, where news from another
        process wakes nobody here."""
        if not self._table.shared:
            return left
        return POLL if left is None else min(left, POLL)

    def _notify_locked(self) -> None:
        """Wake everything waiting for news, threads and coroutines.
        Under the lock."""
        self._settled.notify_all()
        for loop, event in self._watchers:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:  # its loop has closed: nothing to wake
                pass

    def base(self, name: str) -> str | None:
        """The commit job ``name`` was forked from.

        The parent's head at the moment the child was taken, which is
        the merge base for everything the delegate does; ``None`` when
        the parent's provider keeps no commits. The runner is handed
        the same value as ``forked_at``, and this is how a caller that
        holds only the job name asks for it.
        """
        rows = self._rows()
        child = rows.children.get(name)
        if child is None:
            raise SessionsError(self._unknown(name, rows))
        return child.base

    def cancel(self, name: str) -> Job:
        """Stop caring about job ``name``; returns the job.

        A synchronous runner that is already working cannot be
        interrupted — it is the embedder's loop, and nontainer has no
        handle on it — so cancel means this: the answer will be
        DISCARDED when it arrives, and the child's branch is left as it
        is. An async runner's run is a task on the helper's loop, and
        cancel also stops it; its branch is free once the run has ended,
        a moment later. Either way nothing is committed for it and
        nothing is deleted; ``ws-git diff <name>`` still shows whatever
        it managed to do.

        It is a kill of the job's running row in the call table, which
        ``ws-ps kill`` is too: the row says so at once, and the run, here
        or in another process on a shared table, stops (or is discarded)
        when it sees it. Cancelling and recording an answer are one
        state transition, so a cancel either wins outright — the answer
        is dropped — or finds a job that has already answered and
        returns it unchanged. There is nothing to undo in the second
        case: the helper writes nothing to the child's branch either way.

        Follow-ups the run was to answer are left unanswered
        (:attr:`Job.asks`), and their notes taken back. An answer an
        earlier run gave stays as it is, with its note.
        """
        return self._cancel(name)[0]

    def _cancel(self, name: str) -> "tuple[Job, bool | None]":
        """:meth:`cancel`, and whether it stops the run it caught
        (:meth:`_stops_locked`); ``None`` when that cannot be said here,
        and when the job had already finished."""
        self._reconcile()

        def stop(rows: CallRows, read: Any) -> Any:
            key = self._resolve(name, rows)
            child = rows.children.get(key)
            row = rows.latest(key)
            if child is None or row is None:
                raise SessionsError(self._unknown(key, rows))
            if not row.running or row.kill_requested:
                return (key, _job(child, row), None, []), {}, set()
            asks, unanswered = leave_unanswered(row.asks, row.child_run or "")
            row = replace(row, kill_requested=True, asks=asks)
            rows.calls[row.id] = row
            return (key, _job(child, row), row.id, unanswered), {}, set()

        with self._lock:
            key, job, row_id, unanswered = self._table.records.change(stop)
            stops = None
            if row_id is not None:
                self._notify_locked()
                stops = self._stops_locked(key)
        if row_id is None:
            return job, None
        self._retire(key, [ask.id for ask in unanswered])
        # A run here stops now; one another process runs is asked to,
        # through the row, which is already marked.
        try:
            self._table.kill(row_id)
        except KeyError:  # trimmed meanwhile: nothing left to stop
            pass
        return job, stops

    def _stops_locked(self, name: str) -> bool | None:
        """Whether a kill stops the run holding ``name`` in this helper,
        judged by that run's own runner (an ask can name one other than
        the helper's). ``True`` for an async run, a task the kill
        cancels, and for a run not scheduled yet, which never starts;
        ``False`` for a synchronous run a worker has begun, which cannot
        be interrupted. ``None`` when it cannot be said: a synchronous
        run still queued may be begun by a worker before the kill
        reaches it, and a run another helper drives is that helper's."""
        token = self._busy.get(name)
        if token is None:
            return None
        args = self._run_args.get(token)
        if args is None:
            # Holding the branch but not scheduled yet: the run finds
            # its row killed and starts nothing.
            return True
        if _is_async(args[0]):
            return True
        future = self._futures.get(name)
        if self._future_tokens.get(name) != token or future is None:
            return False
        return False if future.running() or future.done() else None

    def _kill_run(self, name: str, token: int) -> None:
        """A kill reached run ``token``'s row (:meth:`cancel`, ``ws-ps
        kill``, a request from another process): the job is cancelled,
        as :meth:`cancel` cancels it, and the run stopped. Never raises:
        it runs on whatever thread the kill came on."""
        run = self._run_id(token)
        try:

            def mark(rows: CallRows, read: Any) -> Any:
                row = _run_row(rows, name, run)
                if row is None or not row.running:
                    return [], {}, set()
                # A kill that came through the table (a cancel of the
                # turn, another process's request) marked the row first.
                asks, unanswered = leave_unanswered(row.asks, run)
                if row.kill_requested and not unanswered:
                    return [], {}, set()
                rows.calls[row.id] = replace(row, kill_requested=True, asks=asks)
                return unanswered, {}, set()

            with self._lock:
                unanswered = self._table.records.change(mark)
                self._notify_locked()
            self._retire(name, [ask.id for ask in unanswered])
            self._stop_run(name, token)
        except Exception:  # noqa: BLE001 - the run's own end settles the row
            _logger.warning("sessions: stopping %s failed", name, exc_info=True)

    def _stop_run(self, name: str, token: int) -> None:
        """Stop run ``token`` on ``name``, while it still holds the
        branch: an async run's task is cancelled, and a run not yet
        begun never begins. A synchronous run already working cannot be
        stopped; its answer is discarded when it lands."""
        with self._lock:
            if self._busy.get(name) != token:
                return
            future = self._futures.get(name)
            if self._future_tokens.get(name) != token:
                # The run holding the branch is not scheduled yet (it is
                # being started with asks the last run carried into it),
                # and the future is the landed run's: not the one to
                # stop. The run being started finds its row killed and
                # starts nothing.
                future = None
            task = self._tasks.get(token)
            stillborn = task is None and token in self._async_runs
            if stillborn:
                # An async run not yet begun. Its future cannot say so
                # (a coroutine's future cancels even once it runs), so
                # the run is marked, under the lock it begins under, and
                # returns at once when it starts.
                self._stillborn.add(token)
        if stillborn:
            self._stop_unbegun(name, token)
            return
        if task is not None and self._loop is not None:
            # An async run is stopped, not just disowned: it ends through
            # its own path, which discards the answer and frees the
            # branch.
            self._loop.call_soon_threadsafe(task.cancel)
            return
        if future is not None and future.cancel():
            # It bit: the worker never started.
            self._stop_unbegun(name, token)

    def _stop_unbegun(self, name: str, token: int) -> None:
        """Free what a run a cancel stopped before it began reserved: no
        run will land for it, and none will release the branch. The
        handle taken for it is closed; the branch itself is untouched,
        as it is for a cancel that comes too late."""
        with self._lock:
            self._release_locked(name, token)
            child = self._children.pop(token, None)
        self._close_run(name, token)
        if child is not None:
            try:
                child.close()
            except Exception:  # noqa: BLE001 - the cancel wins
                pass

    def pin(self, name: str, *, pinned: bool = True) -> Job:
        """Pin job ``name`` out of the retention sweep, or with
        ``pinned=False`` put it back in; returns the job.

        :meth:`CallTable.sweep <nontainer.calltable.CallTable.sweep>`
        deletes the branch of a finished job that has gone idle for long
        enough; a pin exempts one from it until it is
        taken back. A caller says so at the moment it decides — while it
        is reading the answer — rather than whenever a sweep happens to
        be scheduled, and the job is touched here too, because deciding
        whether to pin a delegate is dealing with it: un-pinned, its
        idle time counts from now.

        Pinning raises :class:`~nontainer.BranchExpired` for a job the
        sweep has already taken: its branch is gone, and recording a
        pin over nothing would read as a promise this cannot make.
        Un-pinning such a job changes nothing and returns it.

        The pin is the child's record in the call table
        (:meth:`CallTable.pin <nontainer.calltable.CallTable.pin>`), and
        lasts as long as it does, across restarts on a shared one. To
        spare a job from one sweep for reasons of the embedder's own,
        pass its full name to the sweep as ``spare`` instead.
        """
        rows = self._rows()
        key = self._resolve(name, rows)
        if key not in rows.children:
            raise SessionsError(self._unknown(key, rows))
        try:
            with self._lock:
                child = self._table.pin(key, pinned=pinned)
        except BranchExpired:
            raise BranchExpired(
                f"job {key!r} expired: its branch was already swept, so "
                "there is nothing to pin. Ask again (sessions ask) and "
                "pin the new job while its answer is fresh."
            ) from None
        return _job(child, self._rows().latest(key))

    # -- lifecycle -----------------------------------------------------

    def close(self) -> None:
        """Join the workers and release the child handles.

        The branches stay: a delegate's work is in the store, and
        closing the helper that asked for it must not throw it away.

        Once it returns, no worker is running, so the store can be
        closed. A close while another is in flight waits for that one
        to finish, except on a worker of this helper or on the loop its
        async runs use, where waiting would block what the first close
        is joining.
        """
        if self._loop is not None and _running_loop() is self._loop:
            if self._pending_runs():
                raise SessionsError(
                    "an async runner's runs are still in flight on this loop, "
                    "and closing joins them: await sessions.aclose() instead"
                )
        if not self._begin_close():
            if not self._joins_this_thread():
                self._close_done.wait()
            return
        try:
            concurrent.futures.wait(self._pending_runs())
            self._pool.shutdown(wait=True)
            self._close_children()
        finally:
            self._close_done.set()

    async def aclose(self) -> None:
        """:meth:`close`, from a coroutine: it awaits the runs in flight
        rather than blocking the loop they run on. A close in flight
        elsewhere is awaited the same way."""
        if not self._begin_close():
            if not self._joins_this_task():
                await asyncio.to_thread(self._close_done.wait)
            return
        try:
            for future in self._pending_runs():
                try:
                    await asyncio.wrap_future(future)
                except BaseException:  # noqa: BLE001 - closing waits, it does not judge
                    pass
            await asyncio.to_thread(self._pool.shutdown, wait=True)
            self._close_children()
        finally:
            self._close_done.set()

    def _begin_close(self) -> bool:
        """Mark the helper closed, ending every wait; ``False`` if a
        close already did."""
        with self._lock:
            if self._closed:
                return False
            self._closed = True
            self._notify_locked()
        self._unlist()
        return True

    @contextmanager
    def _as_worker(self) -> Iterator[None]:
        """Mark the calling thread as one a close joins, while a run or
        a landing is on it."""
        was = getattr(self._worker, "active", False)
        self._worker.active = True
        try:
            yield
        finally:
            self._worker.active = was

    def _joins_this_thread(self) -> bool:
        """Whether a close in flight joins the calling thread: one of
        this helper's workers, or the loop its async runs use."""
        if getattr(self._worker, "active", False):
            return True
        return self._loop is not None and _running_loop() is self._loop

    def _joins_this_task(self) -> bool:
        """Whether a close in flight joins the calling coroutine: a
        worker's, or one of this helper's async runs."""
        if getattr(self._worker, "active", False):
            return True
        with self._lock:
            return asyncio.current_task() in self._tasks.values()

    def _pending_runs(self) -> list[Future]:
        """An async runner's runs not yet done."""
        if self._loop is None:
            return []
        with self._lock:
            return [f for f in self._futures.values() if not f.done()]

    def _close_children(self) -> None:
        with self._lock:
            children = list(self._children.values())
            self._children.clear()
        for child in children:
            try:
                child.close()
            except Exception:  # noqa: BLE001 - closing the rest wins
                pass

    def __enter__(self) -> "Sessions":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- internals -----------------------------------------------------

    def _check_open(self) -> None:
        if self._closed:
            raise SessionsError(
                f"the sessions helper for {self._ws.session!r} is closed; "
                "its workers are joined and no new job can be asked"
            )

    def _rows(self) -> CallRows:
        """The call table's rows and child records, as of one read."""
        return self._table.records.rows()

    def _resolve(self, name: str, rows: CallRows) -> str:
        """The job ``name`` means: itself when a job has that name,
        else the child this session scoped under it.

        An agent that asked with ``name="backend"`` addresses the child
        it named, and the child is ``<session>.backend`` — so the name
        it gave works wherever a job's name is taken, rather than
        costing it a refusal that lists the full one."""
        name = str(name).strip()
        if name in rows.children:
            return name
        scoped = f"{self._ws.session}{SEPARATOR}{name}"
        return scoped if scoped in rows.children else name

    def _unknown(self, name: str, rows: CallRows) -> str:
        known = ", ".join(sorted(rows.children)) or "none"
        return f"no job named {name!r} on session {self._ws.session!r} (have: {known})"

    def _run_id(self, token: int) -> str:
        """This helper's id for its run ``token`` (:attr:`Call.child_run
        <nontainer.calltable.Call.child_run>`): unique across processes,
        because the owner is."""
        return f"{self._owner}.{token}"

    def _started(self, row: Call) -> bool:
        """Whether ``row`` is a run this helper started."""
        return (row.child_run or "").startswith(f"{self._owner}.")

    def _held(self, row: Call | None, now: float) -> bool:
        """Whether a run in another helper holds ``row``'s child: the row
        runs, and on a shared table its lease has not lapsed."""
        return (
            row is not None
            and row.running
            and not self._started(row)
            and not (self._table.shared and self._table.lapsed(row, now))
        )

    def _lapsed(self, row: Call | None, now: float) -> bool:
        """Whether ``row`` is a run in another process whose lease lapsed,
        which the next reconcile marks lost."""
        return (
            row is not None
            and self._table.shared
            and not self._started(row)
            and self._table.lapsed(row, now)
        )

    def _reconcile(self) -> None:
        """Bring the call table up to date before a verb reads it.

        On a shared table, a run whose lease lapsed is marked lost: its
        job is ``lost``, the session is told so in a note, and the
        child is free again. Never this helper's own runs, which the
        table renews while they run. And every run's end the session is
        owed a note about is told: an answer whose put a crash cut off,
        as well as a loss.

        A lost run's asks are left unanswered, and their notes taken
        back out of the child's inbox, by the table's reconcile itself,
        so a host that reconciles only the table gets the same.

        Not under the lock: it notifies waiters."""
        told = self._table.reconcile()
        if told:
            with self._lock:
                self._notify_locked()

    def _post(self, row_id: str) -> None:
        """Tell the session how run ``row_id`` ended, in a note, unless
        it was told already; then mark the row noted. The note's id is
        the row's, put only if absent, so a put made again adds nothing.
        Never raises: a reconcile puts it later."""
        try:
            self._table.tell([row_id])
        except Exception:  # noqa: BLE001 - the next reconcile puts it
            _logger.warning(
                "sessions: could not note run %s's answer", row_id, exc_info=True
            )

    def _withdraw(self, row: Call) -> bool:
        """Take ``row``'s note back out of the inbox while it is pending;
        whether it was. Never raises."""
        try:
            return self._inbox.withdraw(note_id(row.id, row.owner))
        except Exception:  # noqa: BLE001 - a stray note says what it is
            _logger.warning(
                "sessions: could not withdraw %s's note", row.child, exc_info=True
            )
            return False

    def _note_states(self) -> "dict[str, str]":
        """Every note's state in the inbox, by id."""
        return {row.id: row.state for row in self._inbox.store.rows()}

    def _fork(
        self,
        name: str | None,
        *,
        paths: "Iterable[str] | str | None",
        inherit: str,
        at: "Ref | None" = None,
    ) -> "tuple[Workspace, str, str | None]":
        """``(child, its name, the fork point)``.

        The name is minted and the fork taken under the parent's own
        lock, so two asks racing on one session cannot pick the same
        name — and the fork itself is the authority on collision, since
        a branch may exist that no job here remembers.

        ``at`` is a ref naming the commit to fork FROM, for a child
        that starts somewhere other than this session's head. Its
        commit is the child's base, and this session's uncommitted
        writes are left alone, because they are no part of where that
        child came from.

        A name the CALLER gave is refused when its branch is taken,
        rather than suffixed: the caller is naming the child it means to
        address, and handing back a different branch sends every later
        verb to the wrong one. A minted pet name has no such meaning, so
        a collision there is settled with a suffix and reported to
        nobody.
        """
        minted = name is None
        wanted = name or pet_name()
        with self._ws.lock:
            # A terminal is still composing its commit. An ordinary
            # fork would commit half the command in place, and scratch
            # edits would be invisible anyway. Always read home HEAD.
            if (
                at is None
                and hasattr(self._terminal, "call")
                and self._ws.caps.versioned
            ):
                at = self._ws.ref
            for attempt in range(_MINT_TRIES if minted else 1):
                candidate = self._scoped(wanted, attempt)
                try:
                    child = self._ws.fork(
                        candidate, at=at, inherit=inherit, paths=paths
                    )
                except WorkspaceError as exc:
                    if "already exists" not in str(exc):
                        raise
                    if not minted:
                        raise SessionsError(
                            f"session {candidate!r} already exists, so "
                            f"name={wanted!r} cannot start a new child there. "
                            f"To give that child its next task, "
                            f"resume={wanted!r}; to start another one, ask "
                            f"under a different name or leave name off and "
                            f"take a minted one."
                        ) from exc
                    continue
                child._schedule_delegate = True
                if child.store is not None and child.store.supports_schedules:
                    from .schedule_registry import ScheduleRegistry

                    ScheduleRegistry(child.store).mark_delegate(candidate)
                return child, candidate, self._ws.head if at is None else at.commit
        raise SessionsError(
            f"could not mint a free name for a child of {self._ws.session!r} "
            f"in {_MINT_TRIES} tries (last: {candidate!r})"
        )

    def _scoped(self, wanted: str, attempt: int) -> str:
        """``parent.pet`` — plus ``.2``, ``.3`` … past attempt zero."""
        candidate = f"{self._ws.session}{SEPARATOR}{wanted}"
        if attempt:
            candidate = f"{candidate}{SEPARATOR}{attempt + 1}"
        if not SESSION_ID_RE.match(candidate):
            raise SessionsError(
                f"{wanted!r} cannot name a child session: {candidate!r} is not "
                "a session id (letters, digits, '_', '-' and '.', and a "
                "session id is a branch name, so it holds no separators)"
            )
        return candidate

    def _adopt(self, loop: "asyncio.AbstractEventLoop | None") -> None:
        """Take ``loop`` for async runs, unless one is taken already: all
        of a helper's async runs share one loop and one bound on how many
        are in flight."""
        with self._lock:
            if self._loop is not None:
                return
            if loop is None:
                raise SessionsError(
                    "an async runner needs an event loop to run on: build the "
                    "helper (or ask) inside one, or pass loop="
                )
            self._loop = loop
            self._slots = asyncio.Semaphore(self._max_workers)

    def _submit(
        self,
        job: Job,
        child: "Workspace | None",
        base: str | None,
        budget: Any,
        *,
        resuming: bool = False,
        allow_nothing: bool = False,
        runner: "SessionRunner | AsyncSessionRunner | None" = None,
        source: str | None = None,
    ) -> "tuple[Job, Future]":
        """Reserve the job's branch, install its run, put it on a
        worker; returns the job as installed and its future.

        The reservation and the install are ONE critical section, which
        is what makes the handoff of a branch from one run to the next
        atomic: two callers resuming one child cannot both find it
        free, because the one that finds it free takes it in the same
        breath. The loser is refused rather than sharing the child.

        The run is a new row in the call table, and the child's record
        is written in the same change. The row records the turn attempt
        the ask came in (``ws.turns.for_call()``), so a stop of that turn
        stops the run, and an ask in an attempt already stopped is
        refused with :class:`~nontainer.ScopeClosed`. A resumed child
        keeps its record — where it was forked from, its base, whether a
        caller has kept it — READ HERE, in the change that adds the run,
        so a ``pin`` that lands while the resume is being prepared is
        not overwritten by a copy taken a moment earlier. An answer an earlier run gave
        stays that run's, with its note. On a shared table the same
        change refuses a child whose run another helper holds.

        A resumed child (``child`` None) is opened only after its run is
        installed. Until then a sweep, here or in another helper, may
        expire it and delete its branch, and opening a branch that is
        gone creates it again; once the run is installed no sweep takes
        it, and a child a sweep got to first is refused before anything
        is opened.
        """
        name = job.name
        prompt = job.task
        with self._lock:
            # Open is checked again here, in the section that installs
            # the run: an ask that passed the first check while a close
            # began must not start a run the close will not wait for.
            self._check_open()
            if name in self._busy:
                raise _InFlight(self._still_running(name))
            token = self._token + 1
            run = self._run_id(token)
            now = time.time()
            scope, turn_run = self._ask_owner()
            enclosing = getattr(self._terminal, "call", None)
            fire = enclosing.fire if enclosing is not None else None
            fire_id = fire["id"] if fire else None
            origin = self._parent_origin or {
                "session": self._ws.session,
                "run": turn_run,
            }
            if fire:
                origin = dict(
                    origin,
                    schedule=fire["name"],
                    fire=fire_id,
                    deadline=fire["deadline"],
                )

            def install(rows: CallRows, read: Any) -> Any:
                asked_in = self._table.admit(rows, scope, turn_run, "sessions ask")
                if fire_id is not None:
                    parent = rows.calls.get(fire_id)
                    if (
                        parent is None
                        or not parent.running
                        or parent.kill_requested
                        or parent.owner != enclosing.owner
                    ):
                        raise ScopeClosed("the fire stopped before delegation")
                current = rows.children.get(name)
                latest = rows.latest(name)
                if self._held(latest, now):
                    raise _InFlight(self._still_running(name))
                if resuming and self._lapsed(latest, now):
                    # A run whose lease lapsed since the ask reconciled:
                    # marked lost first, on the retry, so its loss is told.
                    raise _InFlight(self._still_running(name))
                # Checked again here, in the change that installs the run:
                # a sweep, here or in another helper, may have expired the
                # child since the resume looked, and be deleting its branch.
                if not resuming and current and current.expired and current.fire:
                    raise ScopeClosed(
                        "a scheduled branch with this name is being removed"
                    )
                if resuming and (current is None or current.expired):
                    raise BranchExpired(self._swept(name))
                if resuming and current is not None:
                    if fire_id != current.fire:
                        if fire_id is not None or (
                            current.fire in rows.calls
                            and rows.calls[current.fire].running
                        ):
                            raise SessionsError(
                                "a running fire can only resume its own child"
                            )
                    record = replace(
                        current,
                        touched=now,
                        origin=job.origin or current.origin,
                        fire=fire_id,
                    )
                    if record.unsaid:
                        # Asked for again: said, by this turn's run.
                        record = replace(
                            record, unsaid=False, run=asked_in, scope=scope
                        )
                else:
                    record = Child(
                        name,
                        base=base,
                        fire=fire_id,
                        source=source,
                        origin=job.origin,
                        touched=now,
                        run=asked_in,
                        scope=scope,
                    )
                rows.children[name] = record
                row = _run_call(
                    rows,
                    name,
                    run,
                    job.task,
                    self._table.owner,
                    now,
                    scope=scope,
                    turn_run=asked_in,
                    quiet=fire_id is not None,
                )
                return (
                    (_job(record, row), record.base, row.id, current),
                    {},
                    self._table.trim(rows),
                )

            job, base, row_id, previous = self._table.records.change(install)
            if child is None:
                try:
                    child = self._reopen(name)
                except BaseException:
                    self._table.records.change(
                        partial(_restore_row, name, row_id, previous)
                    )
                    raise
            self._token = token
            self._busy[name] = token
            self._children[token] = child
            self._lives[token] = self._table.adopt(
                row_id, partial(self._kill_run, name, token)
            )
            runner = self._runner if runner is None else runner
            try:
                future = self._schedule_locked(
                    name,
                    prompt,
                    budget,
                    token,
                    runner,
                    base,
                    _RunOptions(allow_nothing, origin),
                )
            except BaseException:
                self._children.pop(token, None)
                self._release_locked(name, token)
                live = self._lives.pop(token, None)
                if live is not None:
                    live.forget()
                self._table.records.change(
                    partial(_restore_row, name, row_id, previous)
                )
                if resuming:
                    try:
                        child.close()
                    except Exception:  # noqa: BLE001 - the refusal wins
                        pass
                raise
        # A kill between the row and its live handle found no handle to
        # reach, and left its request in the row.
        row = _run_row(self._rows(), name, run)
        if row is not None and row.kill_requested:
            self._kill_run(name, token)
        return job, future

    def _schedule_locked(
        self,
        name: str,
        prompt: str,
        budget: Any,
        token: int,
        runner: Any,
        base: str | None,
        options: _RunOptions,
    ) -> Future:
        """Put run ``token`` on a worker, or on the loop for an async
        runner; under the lock, in the section that reserved its branch,
        so a cancel never finds the branch reserved without the run's
        future: both only schedule, and the run itself starts by waiting
        on this lock."""
        self._run_args[token] = (runner, budget)
        try:
            if _is_async(runner):
                assert self._loop is not None
                self._async_runs.add(token)
                future = asyncio.run_coroutine_threadsafe(
                    self._awork(name, prompt, budget, token, runner, base, options),
                    self._loop,
                )
            else:
                future = self._pool.submit(
                    self._work, name, prompt, budget, token, runner, base, options
                )
        except BaseException:
            self._run_args.pop(token, None)
            self._async_runs.discard(token)
            raise
        self._futures[name] = future
        self._future_tokens[name] = token
        return future

    def _still_running(self, name: str) -> str:
        """Why a branch cannot take a task yet."""
        return (
            f"a run on {name!r} kept starting and landing while this ask tried "
            "to reach it; ask again in a moment (sessions list shows where it "
            "stands)"
        )

    def _in_flight(self, name: str, row: Call | None) -> bool:
        """Whether a run drives ``name`` now, here or in another helper.
        Not what the job's status says: ``cancel`` marks a job cancelled
        at once, and a runner it cannot interrupt goes on driving the
        child."""
        with self._lock:
            return name in self._busy or self._held(row, time.time())

    def _send(
        self, task: str, resume: str, *, wait: bool, shaping: "list[str]"
    ) -> "Job | Answer | None":
        """Send ``task`` to the run in flight on ``resume``; ``None`` when
        no run is in flight, and the ask starts one of its own.

        The note goes into the child's inbox first and the ask is
        recorded on the run's row second, in a change that checks the
        same run is still in flight: a note then always exists by the
        time anyone takes it back, so "not put yet" never reads as
        "read". When the record fails, the note is taken back with
        ``retire``, and its state before says what happened to it:
        unread, the ask goes to whatever is current; read, the run that
        landed covers it.

        The same change checks the turn attempt asking
        (``ws.turns.for_call()``) again: a stop of that turn that came
        while the note went in refuses the ask with
        :class:`~nontainer.ScopeClosed`, and the note is taken back.
        """
        scope, turn_run = self._ask_owner()
        rows = self._rows()
        name = self._resolve(resume, rows)
        for _ in range(_MINT_TRIES):
            row = rows.latest(name)
            if row is None or not self._in_flight(name, row):
                return None
            if row.running and row.kill_requested:
                raise SessionsError(self._stopping(name))
            if not row.running:
                return None
            if row.quiet or getattr(
                getattr(self._terminal, "call", None), "fire", None
            ):
                raise SessionsError(
                    "wait for the scheduled child to finish before resuming"
                )
            if shaping:
                raise SessionsError(
                    f"{name} is still working, so this ask goes into its current "
                    f"run, and {', '.join(shaping)} would shape a new run there "
                    "is none of: leave it out, or ask again once it has answered"
                )
            run = row.child_run or ""
            ask_id = _ask_id(run)
            inbox = self._child_inbox(name)
            if inbox is not None:
                inbox.put(
                    task,
                    id=ask_id,
                    kind="principal",
                    label=(
                        f"session {self._ws.session}, which delegated this task to you"
                    ),
                )
            now = time.time()

            def record(rows: CallRows, read: Any) -> Any:
                # A stop of the turn asking that came while the note went
                # in refuses the ask.
                self._table.admit(rows, scope, turn_run, "sessions ask")
                row = rows.latest(name)
                child = rows.children.get(name)
                if row is None or child is None or row.child_run != run:
                    return ("landed", None), {}, set()
                if row.state == "lost":
                    return ("lost", None), {}, set()
                if not row.running:
                    return ("landed", None), {}, set()
                if row.kill_requested:
                    return ("stopping", None), {}, set()
                row = replace(
                    row, asks=(*row.asks, Ask(ask_id, task, "sent", now, run))
                )
                child = replace(child, touched=now)
                rows.calls[row.id] = row
                rows.children[name] = child
                return ("sent", _job(child, row)), {}, set()

            try:
                with self._lock:
                    outcome, job = self._table.records.change(record)
            except BaseException:
                # Not recorded: the note is taken back, and the ask refused.
                if inbox is not None:
                    self._retire(name, [ask_id])
                raise
            if outcome == "sent":
                return self._wait_job(name) if wait else job
            before = self._retire(name, [ask_id]).get(ask_id) if inbox else None
            if outcome == "stopping":
                raise SessionsError(self._stopping(name))
            rows = self._rows()
            if outcome == "landed" and before in ("delivered", "settled"):
                # The run that just landed read it, and its answer covers
                # it.
                self._record_read(name, Ask(ask_id, task, "read", now, run))
                if wait:
                    return self._wait_job(name)
                rows = self._rows()
                return _job(rows.children[name], rows.latest(name))
            # Nobody read it (or a run that died did, which answers
            # nothing): ask again, into whatever is current now.
        raise SessionsError(self._still_running(name))

    def _record_read(self, name: str, ask: Ask) -> None:
        """Add ``ask``, which its run read before it landed, to that
        run's row. Never raises: the answer covers it either way, and
        only the record would be short of it."""
        run = ask.run

        def add(rows: CallRows, read: Any) -> Any:
            row = _run_row(rows, name, run)
            if row is not None:
                rows.calls[row.id] = replace(row, asks=(*row.asks, ask))
            return None, {}, set()

        try:
            self._table.records.change(add)
        except Exception:  # noqa: BLE001 - the answer covers it either way
            _logger.warning(
                "sessions: could not record an ask to %s", name, exc_info=True
            )

    def _stopping(self, name: str) -> str:
        """Why an ask to a run that was stopped (a cancel, a kill, a stop
        of the turn that asked) and is still stopping is refused."""
        return (
            f"{name}'s run was stopped and is still stopping: whatever it "
            "would have answered is discarded, so there is nothing to send "
            "this to. Ask again once it has stopped (sessions list shows when)"
        )

    def _ending(self, name: str, row: Call | None) -> Future | None:
        """The future of this helper's run whose answer ``row`` shows
        landed, while that run has yet to end; ``None`` when there is
        none to wait for.

        A run records its answer and then still gives up its branch. A
        wait that ended at the record would hand back an answer whose
        run is still in flight, which a close on the loop then refuses.
        Never for a killed or lost job: a sync runner cannot be
        stopped, and a wait on one must end with the cancel rather than
        with the runner. Never on a thread of this helper's either,
        which may be the very run it would wait on."""
        if row is None or row.state != "done":
            return None
        if getattr(self._worker, "active", False):
            return None
        with self._lock:
            future = self._futures.get(name)
            token = self._future_tokens.get(name)
        if future is None or future.done() or token is None:
            return None
        return future if self._run_id(token) == row.child_run else None

    def _wait_job(self, name: str) -> Answer:
        """Block until job ``name`` stops running, through every run that
        goes on with it, and return its answer. The table is brought up
        to date on every look: a run in another process whose lease
        lapses is reported lost only by a reconcile, and nothing
        else may come along to make one. An answer this helper's own run
        landed is returned once that run has ended. The answer's note is
        withdrawn: the waiter has it. Seeing a run end is a look like
        any other, bounded by
        :data:`POLL`: its branch is free by then, and a resume and a
        cancel there move the job on without it."""
        answer = self._wait_until(name, None)
        assert answer is not None
        return answer

    def _on_runner_loop(self) -> bool:
        """Whether this is the thread of the loop async runs run on."""
        return self._loop is not None and _running_loop() is self._loop

    def _wait_until(
        self, name: str, stop: "Callable[[], bool] | None"
    ) -> "Answer | None":
        """:meth:`_wait_job`, which also ends, returning ``None``, once
        ``stop`` answers true. It is asked on every look, after the look
        has found no answer to return, so an answer that is there wins.
        The job goes on: its answer comes back as a note, as if nobody
        had waited."""
        while True:
            self._reconcile()
            row = self._rows().latest(name)
            if row is None or not row.running or row.kill_requested:
                future = self._ending(name, row)
                if future is None:
                    return self.collect(name)
            else:
                with self._lock:
                    future = self._futures.get(name)
            if stop is not None and stop():
                return None
            if future is not None and not future.done():
                concurrent.futures.wait([future], timeout=POLL)
                continue
            with self._settled:
                if self._closed:
                    return self.result(name)  # raises JobRunning
                self._settled.wait(POLL)

    async def _await_job(self, name: str) -> Answer:
        """:meth:`_wait_job`, from a coroutine. It holds no thread while
        it waits: an async run needs the loop's default executor to
        start and to land, and a wait parked there for the job's whole
        life could take the last thread it has."""
        loop = asyncio.get_running_loop()
        watched: "tuple[Future, asyncio.Future] | None" = None
        while True:
            self._reconcile()
            row = self._rows().latest(name)
            if row is None or not row.running or row.kill_requested:
                future = self._ending(name, row)
                if future is None:
                    return self.collect(name)
            else:
                with self._lock:
                    future = self._futures.get(name)
            if future is not None and not future.done():
                if watched is None or watched[0] is not future:
                    watched = (future, asyncio.wrap_future(future))
                # asyncio.wait, so a cancel of this wait leaves the run be
                await asyncio.wait({watched[1]}, timeout=POLL)
                continue
            event = asyncio.Event()
            watcher = (loop, event)
            with self._lock:
                if self._closed:
                    return self.result(name)  # raises JobRunning
                self._watchers.add(watcher)
            try:
                await asyncio.wait_for(event.wait(), POLL)
            except asyncio.TimeoutError:
                pass  # look again: a shared table's poll
            finally:
                with self._lock:
                    self._watchers.discard(watcher)

    def _child_inbox(self, name: str) -> "Inbox | None":
        """Child ``name``'s shared inbox, where an ask to its running
        delegate is put; ``None`` where the store keeps none."""
        found = self._inboxes.get(name)
        if found is not None:
            return found
        store = self._ws.store
        if store is None:
            return None
        try:
            inbox = store.inbox(name)
        except NotSupportedError:
            return None
        return self._inboxes.setdefault(name, inbox)

    def _retire(self, name: str, ids: "Iterable[str]") -> "dict[str, str]":
        """End these notes in child ``name``'s inbox; their states before.
        Never raises: a note left behind is retired as a stray when the
        next run starts."""
        ids = list(ids)
        inbox = self._child_inbox(name) if ids else None
        if inbox is None:
            return {}
        try:
            return inbox.retire(ids)
        except Exception:  # noqa: BLE001 - the next run retires strays
            _logger.warning(
                "sessions: could not retire asks to %s", name, exc_info=True
            )
            return {}

    def _ask_states(self, name: str, run: str) -> dict[str, str] | None:
        """The state of every note sent to run ``run`` of ``name``, by id.
        None when the inbox cannot be read. Every recorded ask is
        then carried, which may repeat one and never loses one."""
        inbox = self._child_inbox(name)
        if inbox is None:
            return {}
        prefix = _ask_id_prefix(run)
        try:
            rows = inbox.store.rows()
        except Exception:  # noqa: BLE001 - carrying is the safe side
            _logger.warning("sessions: could not read %s's inbox", name, exc_info=True)
            return None
        return {row.id: row.state for row in rows if row.id.startswith(prefix)}

    def _retire_strays(self, name: str, run: str) -> None:
        """Retire every ask in ``name``'s inbox sent to a run other than
        ``run``, before ``run`` starts: one left by an asker that died
        between putting and recording it, or delivered to a run that has
        since died. Never raises."""
        inbox = self._child_inbox(name)
        if inbox is None:
            return
        own = _ask_id_prefix(run)
        try:
            strays = [
                row.id
                for row in inbox.store.rows()
                if row.id.startswith(_ASK_PREFIX)
                and not row.id.startswith(own)
                and row.state in ("pending", "delivered")
            ]
        except Exception:  # noqa: BLE001 - nothing to retire then
            _logger.warning("sessions: could not read %s's inbox", name, exc_info=True)
            return
        self._retire(name, strays)

    def _release(self, name: str, token: int) -> None:
        """Give up a branch — if this run is the one still holding it —
        and end the run's row and live handle (:meth:`_close_run`)."""
        with self._lock:
            self._release_locked(name, token)
        self._close_run(name, token)

    def _close_run(self, name: str, token: int) -> None:
        """Run ``token`` is over: a row it never recorded an end on (a
        run a cancel stopped before it began, or one that could not
        start) ends killed, and the table lets its live handle go, which
        ends its lease. Never raises."""
        run = self._run_id(token)
        now = time.time()

        def end(rows: CallRows, read: Any) -> Any:
            row = _run_row(rows, name, run)
            if row is None or not row.running:
                return None, {}, set()
            asks, _ = leave_unanswered(row.asks, run)
            rows.calls[row.id] = replace(row, state="killed", finished=now, asks=asks)
            return row.id, {}, set()

        ended: str | None = None
        try:
            ended = self._table.records.change(end)
        except Exception:  # noqa: BLE001 - the lease lapses on its own
            _logger.warning("sessions: could not end %s's run", name, exc_info=True)
        with self._lock:
            live = self._lives.pop(token, None)
        if live is not None:
            live.forget()
        if ended is not None:
            self._post(ended)

    def _release_locked(self, name: str, token: int) -> None:
        """:meth:`_release` for a caller already under the lock.

        A run releases the branch it reserved and no other: by the time
        a run exits, the branch may belong to the run that took it over
        when this one's answer landed, and freeing THAT would let a
        third run drive the same child.
        """
        if self._busy.get(name) == token:
            del self._busy[name]

    def _resumed(
        self, resume: str, fork_from: "str | Any | None"
    ) -> "tuple[Job, tuple[str, str] | None]":
        """``(the job on the child, where the child was forked from)``
        for an ask that continues a child this session already has.

        The job comes back whole because what belongs to the CHILD
        rather than to one run of it carries over to the run that
        continues it. A child carries the conversation of the state it
        was forked from, so it answers from there and nowhere else:
        naming a different fork point is refused rather than quietly
        answered by the child at hand.
        """
        rows = self._rows()
        resume = self._resolve(resume, rows)
        child = rows.children.get(resume)
        row = rows.latest(resume)
        with self._lock:
            # Whether a run is in flight, which is not what the job's
            # status says: ``cancel`` marks a job cancelled at once and
            # the runner it cannot interrupt goes on driving the child.
            running = resume in self._busy or self._held(row, time.time())
        if child is None:
            raise SessionsError(self._unknown(resume, rows))
        job = _job(child, row)
        if job.status == "expired":
            raise BranchExpired(self._swept(resume))
        if running:
            raise _InFlight(self._still_running(resume))
        if fork_from is not None:
            given = str(fork_from).strip()
            if job.origin is None:
                raise SessionsError(
                    f"{resume!r} was forked from this session, not from "
                    f"{given!r}: leave the fork point out to continue it, or "
                    f"ask afresh from {given!r}"
                )
            if given != job.origin[0]:
                raise SessionsError(
                    f"{resume!r} was forked from {job.origin[0]!r} and carries "
                    f"that state's conversation, so it cannot answer from "
                    f"{given!r}: leave the fork point out to continue it, or "
                    f"ask afresh from {given!r}"
                )
        return job, job.origin

    def _swept(self, name: str) -> str:
        """Why a swept child cannot be resumed."""
        return (
            f"{name!r} expired: its branch was swept, so there is "
            "nothing to resume — a resume continues a child, and the "
            "child is the branch. Ask afresh (sessions ask), and pin "
            "the next one (sessions pin) if it should outlive the sweep."
        )

    def _reopen(self, name: str) -> "Workspace":
        """A second handle on a branch this session forked earlier.

        The handle taken at the fork is closed once its answer lands —
        a job holds no store open between turns — so continuing a child
        opens the branch again. Reads only: the runner drives the child
        through a handle of its own, and this one reports what the
        branch holds afterwards. It carries the parent's ignore rules, as
        a fork does: what a delegate's answer counts as work (its
        changed paths, its remainder commit) is judged by them.
        """
        store = self._ws.store
        if store is None:
            raise SessionsError(
                f"cannot continue {name!r}: session {self._ws.session!r} was not "
                "opened from a store, so its branches cannot be opened again"
            )
        return store.open(name, root=self._ws.root, ignore=self._ws.ignore)

    def _origin(self, fork_from: "str | Any") -> "tuple[str, str, str, Ref]":
        """``(the fork point as the caller spelled it, its commit, the
        ref an answer from there descends from, the ref to fork at)``.

        A ``session@commit`` ref — or a :class:`~nontainer.Ref` —
        resolves the way every other cross-session read does, so a short
        commit id and a session's own tag are spellings this takes too.
        A bare name is a store tag, the name a commit outlives its
        session under, or else a session as it is now.

        The third part is settled here, with the name: a store tag
        enters a provenance chain as its bare commit (it belongs to no
        session), and a session as ``session@commit``. Reading the
        name again when the answer lands could classify it differently,
        if a tag or session of that name came or went during the run.

        The fourth is what ``fork(at=)`` is handed: a ref naming the
        session (or store tag) the commit is on, never a bare commit,
        which the fork would read as one of this session's own.
        """
        from .store import Ref

        given = str(fork_from).strip()
        if not given:
            raise SessionsError(
                "a fork point must be named: a store tag, or a 'session@commit' "
                "ref. Leave it out to fork this session"
            )
        if not self._ws.caps.versioned:
            raise SessionsError(
                f"session {self._ws.session!r} is on a provider that keeps no "
                "commits, and a fork point is a commit; forking from elsewhere "
                "needs a versioned provider"
            )
        if isinstance(fork_from, Ref) or "@" in given:
            with self._ws.lock:
                commit = self._ws.expand_ref(fork_from).commit
            point = Ref(Ref.parse(given).session, commit)
            return given, commit, str(point), point
        tags = self._store_tags()
        if given in tags:
            return given, tags[given], tags[given], Ref.at_tag(given, tags[given])
        head = self._session_head(given)
        if head is not None:
            return given, head, str(Ref(given, head)), Ref(given, head)
        known = ", ".join(sorted(tags)) or "none"
        sessions = self._session_names()
        shown = ", ".join(sessions[:12]) + (" …" if len(sessions) > 12 else "")
        raise SessionsError(
            f"nothing named {given!r} on this store (sessions: {shown or 'none'}; "
            f"store tags: {known}). A fork point is a session (as it is now), "
            "a store tag, or a commit spelled 'session@commit'"
        )

    def _store_tags(self) -> dict[str, str]:
        """The store's tags, name -> commit; empty with no store or a
        store that keeps none.

        A store tag belongs to no session and outlives the one that
        made it, which is what lets a commit be a fork point long after
        the session that reached it is gone.
        """
        from .errors import NotSupportedError

        store = self._ws.store
        if store is None:
            return {}
        try:
            return dict(store.tags.list())
        except NotSupportedError:
            return {}

    def _session_names(self) -> list[str]:
        store = self._ws.store
        if store is None:
            return []
        try:
            return sorted(store.sessions())
        except Exception:  # noqa: BLE001 - a listing for a message
            return []

    def _session_head(self, name: str) -> str | None:
        """Session ``name``'s latest commit, or None for a name no
        session has. The commit holds the session's files and its
        conversation alike, so a fork there with ``inherit="full"`` is
        its agent as of its last turn."""
        from .errors import NotSupportedError

        try:
            with self._ws.lock:
                return self._ws.provider.branch_head(name)
        except (ValueError, NotSupportedError):
            return None

    def _work(
        self,
        name: str,
        task: str,
        budget: Any,
        token: int,
        runner: Any,
        base: str | None,
        options: _RunOptions,
    ) -> Answer:
        """The worker body: run, then land. Never raises.

        A job that dies with its thread is a job the caller waits on
        forever, so both halves resolve into an :class:`Answer` — the
        runner's failure as ``failed`` with the exception's text, and a
        failure to land the answer as the answer plus what went wrong.
        """
        try:
            self._retire_strays(name, self._run_id(token))
            try:
                prompt, extra = options.prepare(runner, task, base)
                with self._as_worker(), options.running(name):
                    out = runner.run(name, prompt, budget=budget, **extra)
                answer = options.answer(out, extra)
            except BaseException as exc:  # noqa: BLE001 - the job must resolve
                answer = Answer(text=_error_text(exc), status="failed")
            return self._settle(name, task, answer, token)
        finally:
            # The branch is free again however this went, including the
            # ways that record no answer: a job the caller cancelled
            # releases the child when its runner finally stops, not
            # when the cancel is asked for. Already released, and
            # possibly taken over by a resume, when the answer landed —
            # so this frees the branch only while it is still this
            # run's to free.
            with self._lock:
                self._run_args.pop(token, None)
            self._release(name, token)

    async def _awork(
        self,
        name: str,
        task: str,
        budget: Any,
        token: int,
        runner: Any,
        base: str | None,
        options: _RunOptions,
    ) -> Answer:
        """:meth:`_work` for an async runner, on the helper's loop: the
        run awaits a slot (``max_workers``), and the landing, which does
        store work, runs on a thread. A cancel stops the run (see
        :meth:`cancel`); its answer is then discarded as any cancelled
        job's is. Never raises."""
        with self._lock:
            if token in self._stillborn:
                # Cancelled before it began; the cancel freed it.
                self._stillborn.discard(token)
                self._async_runs.discard(token)
                return Answer(text="the run was stopped", status="failed")
            current = asyncio.current_task()
            if current is not None:
                self._tasks[token] = current
        try:
            await asyncio.to_thread(self._retire_strays, name, self._run_id(token))
            try:
                prompt, extra = options.prepare(runner, task, base)
                assert self._slots is not None
                async with self._slots:
                    with options.running(name):
                        out = await runner.run(  # type: ignore[misc]
                            name, prompt, budget=budget, **extra
                        )
                answer = options.answer(out, extra)
            except asyncio.CancelledError:
                answer = Answer(text="the run was stopped", status="failed")
            except BaseException as exc:  # noqa: BLE001 - the job must resolve
                answer = Answer(text=_error_text(exc), status="failed")
            return await asyncio.to_thread(self._settle, name, task, answer, token)
        finally:
            with self._lock:
                self._tasks.pop(token, None)
                self._async_runs.discard(token)
                self._run_args.pop(token, None)
            self._release(name, token)

    def _settle(self, name: str, task: str, answer: Answer, token: int) -> Answer:
        """Land the run's answer. Never raises: a failure to land is the
        answer plus what went wrong. The thread counts as a worker
        throughout: a close in flight joins it."""
        with self._as_worker():
            try:
                settled = self._land(name, task, answer, token)
            except BaseException as exc:  # noqa: BLE001 - the landing must resolve
                settled = replace(
                    answer,
                    status="failed",
                    text=(
                        f"{answer.text}\n\n[the delegate answered, and its work "
                        f"could not be landed: {_error_text(exc)}]"
                    ),
                    branch=name,
                )
                settled = self._record(name, settled, token)
        return settled

    def _land(self, name: str, task: str, answer: Answer, token: int) -> Answer:
        """Describe what the delegate did and record the answer.

        Nothing is committed here. The runner drove the child through a
        handle of its own, so this one is re-read from the branch first
        and then only reports: the commit the answer names, the paths
        that changed, and whether the delegate left work its own merge
        would refuse.

        The child handle is closed either way: its branch is what the
        parent merges from, and holding a second handle on it past the
        job keeps a store open for nothing.
        """
        with self._lock:
            child = self._children.pop(token, None)
        if child is None:
            # a cancel freed the run before it began, and its handle with
            # it: the answer is discarded, as any cancelled job's is
            return answer
        try:
            rows = self._rows()
            row = _run_row(rows, name, self._run_id(token))
            record = rows.children.get(name)
            if row is None or record is None or not row.running or row.kill_requested:
                # Cancelled (discarded, and the branch left exactly as
                # the delegate left it), or no longer this run's to
                # land: _record says which, and records nothing.
                return self._record(name, answer, token)
            base = record.base
            self._commit_remainder(name, child)
            commit = self._landed(child)
            answer = replace(
                answer,
                ref=f"{child.session}@{commit}" if commit else None,
                branch=child.session,
                changed=self._changed(base, child),
                uncommitted=self._uncommitted(child),
                provenance=self._provenance(answer, child, record, row, commit),
            )
            return self._record(name, answer, token)
        finally:
            try:
                child.close()
            except Exception:  # noqa: BLE001 - recording the answer wins
                pass

    def _commit_remainder(self, name: str, child: "Workspace") -> None:
        """Commit what the delegate wrote past its own last ws-git
        commit, so its answer is everything it did.

        Only a delegate that used ws-git has a remainder: one that never
        did answers at its branch head, where autocommit already put
        every write. Authoring output is not work and never counts.

        Not while a merge of the delegate's own is unresolved: its
        conflict markers would go into the commit and on to whoever
        merges the answer, with nothing saying they were there. That
        remainder is left as it is, and the answer reports it as
        uncommitted, so the merge refuses it, as it always has. A
        commit that fails for any other reason is left the same way.
        """
        refresh = getattr(child.provider, "refresh", None)
        if refresh is not None and child.caps.versioned:
            refresh()
        if not child.caps.index or child.index.head is None:
            return
        try:
            status = child.index.status()
            if not (status.staged or status.unstaged):
                return
            if status.merge_unresolved:
                _logger.info(
                    "sessions: %s answered mid-merge; leaving its work uncommitted",
                    name,
                )
                return
            if status.unstaged:
                child.index.stage(status.unstaged)
            child.index.commit(
                "Work the delegate had not committed when it answered, "
                "committed by the delegation mechanism",
                info={"committed_for": name},
            )
        except Exception as e:  # noqa: BLE001 - the answer reports the rest
            _logger.warning(
                "sessions: could not commit what %s left uncommitted: %s", name, e
            )

    def _landed(self, child: "Workspace") -> str | None:
        """The commit the answer names: what the delegate LANDED.

        Its last ws-git commit when it made one, which by now holds
        everything it wrote (:meth:`_commit_remainder`). Its branch head
        when it never touched ws-git,
        because autocommit put every write there and the fiction reads
        such a session at its store head, which is the honest answer
        for it. Either way this is the same commit ``index.merge`` and
        ``take(<child>, paths)`` resolve the name to, so what the
        answer cites and what the terminal brings back cannot disagree.

        The runner used a handle of its own, so the branch is re-read
        before any of it is asked.
        """
        refresh = getattr(child.provider, "refresh", None)
        if refresh is not None and child.caps.versioned:
            refresh()
        if not child.caps.index:
            return child.head
        return child.index.head or child.head

    def _uncommitted(self, child: "Workspace") -> bool:
        """Whether the delegate wrote past its own last ws-git commit.
        Only when :meth:`_commit_remainder` could not commit the rest.

        Asked in the merge's own terms, so the answer cannot say one
        thing and ``ws-git merge <name>`` another: it is the same check
        that refuses a source with work its agent has not committed.
        False for a delegate that never used ws-git, which has no commit
        of its own to differ from.

        Read through the child's handle (which carries the parent's
        ignore rules), never the parent's. Landing reads committed
        history only, so it takes no lock of the parent's: agent code
        waiting for this answer inside a ``run_python`` call holds it.
        """
        if not self._ws.caps.index:
            return False
        from .agentgit import AgentGit

        return bool(AgentGit(child).source_uncommitted(child.session))

    def _changed(self, base: str | None, child: "Workspace") -> dict:
        """The child's changed paths, grouped seed vs elsewhere.

        Where the parent and child last met (the fork point, until the
        parent merges the child) against the child's head — one store,
        so a commit on either branch is legible from both — and grouped
        the way ``WorkspaceDiff`` groups: under what the child was
        seeded with, and everywhere else. A delegate that touched a
        caller in ``main.py`` is the common case, and the grouping is
        what keeps that from going unnoticed.

        Read through the child's handle, the parent's head included:
        see :meth:`_uncommitted`.
        """
        head = child.head
        if base is None or head is None:
            return {"seed": (), "elsewhere": ()}
        # From where the two last met, when that is since the fork: a
        # resumed delegate whose earlier answer was merged would
        # otherwise list that work again as what this task changed (the
        # base `ws-git diff <name>` and a merge use). A meeting point
        # that is not past the fork — a child forked from another
        # session's state shares little or nothing with this one —
        # leaves the fork point, which is ITS start.
        start = base
        find = getattr(child.provider, "merge_base", None)
        ours = self._parent_head(child)
        if find is not None and ours is not None:
            met = find(ours, head)
            if met and met != base and find(base, met) == base:
                start = met
        diff = child.diff(start, head)
        # the parent's rules, whatever handle the child was read through
        rules = Patterns(self._ws.ignore)
        kept = drop_ignored(diff.paths, self._ws.root, rules)
        return {
            "seed": tuple(sorted(diff.in_seed & kept)),
            "elsewhere": tuple(sorted(diff.elsewhere & kept)),
        }

    def _parent_head(self, reader: "Workspace") -> str | None:
        """This session's commit as the store has it, read through
        ``reader`` (a child's handle) rather than the parent's own."""
        branch_head = getattr(reader.provider, "branch_head", None)
        if branch_head is None:
            return None
        try:
            return branch_head(self._ws.session)
        except ValueError:
            return None

    def _provenance(
        self,
        answer: Answer,
        child: "Workspace",
        record: Child,
        row: Call,
        commit: str | None,
    ) -> dict:
        """Where the answer came from. The runner's own record (model,
        turns, tokens) is kept; what only the host knows is added.

        ``chain`` is the full path of refs and not the last hop: where
        the child came from, then the child at the commit it answered
        from, behind whatever chain this session's own work already
        carried. An answer must not be able to launder its sources by
        passing through one more delegate.

        Where the child came from is this session at the commit it
        delegated from, or the fork point it was given instead: an
        answer grown from somebody else's state says so rather than
        naming the asker. A fork point named by a store tag enters the
        chain as the bare commit, because a store tag belongs to no
        session and ``session@commit`` has no honest session half for
        it.
        """
        source = self._descends_from(record)
        hop = [source] if source else []
        if commit:
            hop.append(f"{child.session}@{commit}")
        extra: dict[str, Any] = {}
        if record.origin:
            extra["from"] = record.origin[0]
            if not self._holds(record.origin[1], child):
                extra["outside"] = True
        return {
            **answer.provenance,
            "session": child.session,
            "commit": commit,
            "started": row.started,
            "finished": time.time(),
            # a list: provenance is JSON data, read back the same
            "chain": [*self._chain, *hop],
            **extra,
        }

    def _holds(self, commit: str, reader: "Workspace") -> bool:
        """Whether ``commit`` is in this session's history, so that a
        child forked there merges back as any fork does. ``True`` where
        the provider cannot say: the ordinary guidance is the default.
        Read through ``reader``, as :meth:`_changed` reads."""
        find = getattr(reader.provider, "merge_base", None)
        if find is None:
            return True
        head = self._parent_head(reader)
        return head is not None and find(commit, head) == commit

    def _descends_from(self, record: Child) -> str | None:
        """The ref a child's answers descend FROM."""
        if record.origin is not None:
            # what the ask resolved, not the name read again now: a tag
            # or session made or removed during the run would change it
            return record.source or record.origin[1]
        return f"{self._ws.session}@{record.base}" if record.base else None

    def _record(
        self, name: str, answer: Answer, token: int, *, carry: bool = True
    ) -> Answer:
        """Store the answer and end the run's row, starting the next run
        when asks the run never read are left; returns the answer as
        recorded.

        Cancellation wins: a job the caller stopped caring about does
        not un-cancel because its runner finished a moment later. The
        check and the write are one change to the table, which is the
        whole of the race — nothing is written to the child's branch,
        so there is nothing else for a cancel to be too late for.

        So does losing the lease. A run lands its answer only while its
        row still runs: a run that was lost while it was slow (another
        process found its lease lapsed and marked it) lands nothing, and
        its answer is logged and dropped rather than written over the
        loss.

        **Asks.** The runner has returned, so nothing reads the child's
        inbox any more. Every ask sent to this run is read now if its
        note was delivered, and carried otherwise; one recorded after
        that read has a note it did not see, and is carried too. The
        answer lands either way, as this run's, with its note. Asks
        carried start the next run of the job, a new row under the same
        change. ``carry=False`` (the run could not start) leaves
        unanswered both those and the asks it was carrying, and the
        answer names them.
        """
        run = self._run_id(token)
        now = time.time()
        states = self._ask_states(name, run)
        seen = states or {}
        # The sender puts the note before recording the ask. A delegate
        # can read it and finish in between. Keep its answer visible if
        # it read a follow-up or we could not check the inbox.
        read_follow_up = states is None or any(
            state in ("delivered", "settled") for state in seen.values()
        )

        def land(rows: CallRows, read: Any) -> Any:
            row = _run_row(rows, name, run)
            if row is None:
                return ("superseded", answer, None, []), {}, set()
            if row.running and row.kill_requested:
                asks, _ = leave_unanswered(row.asks, run)
                rows.calls[row.id] = replace(
                    row, state="killed", finished=now, asks=asks
                )
                return ("killed", answer, row.id, []), {}, set()
            if not row.running:
                return ("fenced", answer, None, []), {}, set()
            asks, carried, unanswered = _mark_asks(
                row.asks, seen, run, next_run if carry else None
            )
            said = answer
            if unanswered:
                said = replace(answer, text=answer.text + unanswered_text(unanswered))
            if asks or read_follow_up:
                # A later follow-up never opted in to silence.
                if said.status == "nothing":
                    said = replace(said, status="answered")
                provenance = dict(said.provenance)
                provenance["asks"] = [{"task": a.task, "state": a.state} for a in asks]
                said = replace(said, provenance=provenance)
            rows.calls[row.id] = replace(
                row,
                state="done",
                finished=now,
                answered=said.status,
                quiet=row.quiet or said.status == "nothing",
                ref=said.ref,
                changed=dict(said.changed),
                uncommitted=said.uncommitted,
                asks=asks,
            )
            if carried:
                _run_call(
                    rows,
                    name,
                    next_run,
                    _carried_prompt(self._ws.session, carried),
                    self._table.owner,
                    now,
                    tuple(carried),
                    scope=row.scope,
                    turn_run=row.run,
                )
            return (
                ("recorded", said, row.id, carried),
                {row.id: encode_answer(said, full=True)},
                self._table.trim(rows),
            )

        with self._lock:
            next_token = self._token + 1
            next_run = self._run_id(next_token)
            outcome, recorded, row_id, carried = self._table.records.change(land)
            if outcome == "recorded":
                # Released with the answer, in the same critical section
                # that records it: a caller that reads a finished status
                # can give the child its next task at once.
                self._release_locked(name, token)
                if carried:
                    # The next run holds the branch from here, as the
                    # table says it does: no resume or ask can slip in
                    # between.
                    self._token = next_token
                    self._busy[name] = next_token
                    rows = self._rows()
                    following = _run_row(rows, name, next_run)
                    if following is not None:
                        self._lives[next_token] = self._table.adopt(
                            following.id, partial(self._kill_run, name, next_token)
                        )
                    runner, budget = self._run_args.get(
                        token, (self._runner, self._budget)
                    )
                # Noted before anyone is woken, so a waiter that looks
                # at the inbox finds the answer there.
                assert row_id is not None
                self._post(row_id)
                self._notify_locked()
            elif outcome == "killed":
                # Stopped before it answered: told so, unless the stop
                # was quiet.
                assert row_id is not None
                self._post(row_id)
                self._notify_locked()
        if outcome in ("fenced", "superseded"):
            _logger.warning(
                "sessions: %s answered after its run lost the lease (the job was "
                "reported lost); the answer is dropped: %r",
                name,
                answer,
            )
        # The run has returned, so nothing reads its notes any more: the
        # ones it read are settled, rather than left delivered for a
        # delivery lease to requeue to whoever reads the inbox next.
        self._retire(name, seen)
        if outcome == "recorded" and carried:
            self._retire(name, [ask.id for ask in carried])
            rows = self._rows()
            record = rows.children.get(name)
            base = None if record is None else record.base
            try:
                self._start_carried(
                    name,
                    next_token,
                    _carried_prompt(self._ws.session, carried),
                    runner,
                    budget,
                    base,
                )
            except BaseException:
                # Nothing was scheduled, so nothing else frees the
                # branch, and a lease the table keeps renewing never
                # lapses into a loss.
                self._release(name, next_token)
                raise
        return recorded

    def _start_carried(
        self,
        name: str,
        token: int,
        prompt: str,
        runner: Any,
        budget: Any,
        base: str | None,
    ) -> None:
        """Start run ``token``, whose row the table already has, with the
        asks the last run did not read. One that cannot start lands an
        answer saying so; a job cancelled meanwhile starts nothing."""
        run = self._run_id(token)
        try:
            child = self._reopen(name)
        except BaseException as exc:  # noqa: BLE001 - the job must resolve
            self._fail_unstarted(name, token, exc)
            return
        failure: BaseException | None = None
        with self._lock:
            row = _run_row(self._rows(), name, run)
            stale = row is None or not row.running or row.kill_requested
            closed = self._closed
            if not stale and not closed:
                self._children[token] = child
                try:
                    self._schedule_locked(
                        name,
                        prompt,
                        budget,
                        token,
                        runner,
                        base,
                        _RunOptions(
                            origin=self._parent_origin
                            or {"session": self._ws.session, "run": row.run}
                        ),
                    )
                except BaseException as exc:  # noqa: BLE001 - resolve it below
                    self._children.pop(token, None)
                    failure = exc
            if stale:
                self._release_locked(name, token)
        if stale or closed or failure is not None:
            try:
                child.close()
            except Exception:  # noqa: BLE001 - the outcome wins
                pass
        if stale:
            self._close_run(name, token)
        elif closed:
            self._fail_unstarted(
                name, token, SessionsError("the sessions helper closed first")
            )
        elif failure is not None:
            self._fail_unstarted(name, token, failure)

    def _fail_unstarted(self, name: str, token: int, exc: BaseException) -> None:
        """Land an answer for run ``token``, which could not start: what
        went wrong, with the asks it was to answer left unanswered and
        named. The branch is released however that goes: nothing else
        frees it, and a lease the table keeps renewing never lapses into
        a loss."""
        answer = Answer(
            text=(
                "the follow-ups sent after its last answer could not be "
                f"started: {_error_text(exc)}"
            ),
            status="failed",
            branch=name,
        )
        try:
            self._record(name, answer, token, carry=False)
        finally:
            self._release(name, token)


def _check_table(calls: CallTable, inbox: "Inbox", session: str) -> None:
    """Refuse a call table that would tell another inbox than the
    helper's, or that is another session's."""
    named = getattr(calls.records, "session", None)
    if named is not None and named != session:
        raise SessionsError(
            f"that call table is session {named!r}'s, and these jobs are "
            f"{session!r}'s: pass store.calls({session!r})"
        )
    theirs = calls.inbox
    if theirs is None:
        raise SessionsError(
            "that call table has no inbox, and a delegate's answer is its "
            "row's note: build it with inbox= (store.calls(session) has the "
            "session's)"
        )
    same = theirs is inbox or (
        theirs.store.shared and inbox.store.shared and theirs.name == inbox.name
    )
    if not same:
        raise SessionsError(
            "the call table tells another inbox than this helper's, so an "
            "answer would go where nothing reads it: build the table with "
            "the same inbox"
        )


def jobs(table: CallTable, *, unsaid: bool = False) -> list[Job]:
    """Every job recorded in ``table``, oldest first: each delegate's
    child as its latest run left it, as :meth:`Sessions.list` gives
    them. A child an edit unsaid is left out, unless ``unsaid=True``,
    for a reader that must know what a name is even then.

    For a reader that holds only a session's call table, such as
    ``store.calls(session)`` for a session no workspace has open: the
    table is the session's record of its calls and of the delegates
    they made. A read: it changes nothing."""
    return _jobs(table.records.rows(), unsaid=unsaid)


def _jobs(rows: CallRows, *, unsaid: bool = False) -> list[Job]:
    found = [
        _job(child, rows.latest(name))
        for name, child in rows.children.items()
        if unsaid or not child.unsaid
    ]
    return sorted(found, key=lambda j: (j.started, j.name))


def _job(child: Child, row: Call | None) -> Job:
    """Job ``child`` as the caller sees it: the child's record, and its
    latest run's row."""
    if row is None:
        return Job(
            name=child.name,
            task="",
            status="expired" if child.expired else "killed",
            started=child.touched,
            touched=child.touched,
            pinned=child.pinned,
            origin=child.origin,
        )
    asks = row.asks
    status: str
    if child.expired:
        status = "expired"
    elif row.running:
        status = "killed" if row.kill_requested else "running"
    elif row.state == "done":
        status = row.answered or "answered"
    elif row.state == "lost":
        status = "lost"
        asks, _ = leave_unanswered(asks, row.child_run or "")
    elif row.state == "killed":
        status = "killed"
    else:
        status = "failed"
    return Job(
        name=child.name,
        task=row.task,
        status=status,  # type: ignore[arg-type]
        ref=row.ref,
        started=row.started,
        finished=row.finished,
        touched=max(child.touched, row.finished or 0.0),
        changed=dict(row.changed),
        pinned=child.pinned,
        uncommitted=row.uncommitted,
        origin=child.origin,
        asks=asks,
        call=row.id,
    )


def _run_row(rows: CallRows, name: str, run: str) -> Call | None:
    """The row of child ``name``'s run ``run``, while the table keeps
    it."""
    for call in rows.calls.values():
        if call.child == name and call.child_run == run:
            return call
    return None


def _run_call(
    rows: CallRows,
    name: str,
    run: str,
    task: str,
    owner: str,
    now: float,
    asks: "tuple[Ask, ...]" = (),
    *,
    scope: str | None = None,
    turn_run: str | None = None,
    quiet: bool = False,
) -> Call:
    """Add a row for run ``run`` of child ``name``, asked ``task``,
    running under the table ``owner`` names, in turn attempt ``scope`` of
    the parent's run ``turn_run``; returns it. A run started by asks the
    last run never read holds them (``asks``, carried into it), so a
    cancel or a failed start leaves them unanswered."""
    row_id = f"t{rows.next}"
    rows.next += 1
    row = Call(
        id=row_id,
        tool="sessions",
        summary=summarize(f"{name}: {task}"),
        state="running",
        started=now,
        owner=owner,
        beat=now,
        child=name,
        child_run=run,
        task=task,
        asks=asks,
        scope=scope,
        run=turn_run,
        quiet=quiet,
    )
    rows.calls[row_id] = row
    return row


def _unheard(
    call: Call, child: Child, states: "dict[str, str]", *, pending_only: bool
) -> bool:
    """Whether the end of run ``call`` is still to reach its caller:
    over, and not yet told in a note, or its note pending (or, unless
    ``pending_only``, delivered and not yet settled)."""
    if call.quiet or child.expired or call.running:
        return False
    if not call.noted:
        return True
    state = states.get(note_id(call.id, call.owner))
    return state == "pending" or (not pending_only and state == "delivered")


def _restore_row(
    name: str,
    row_id: str,
    previous: "Child | None",
    rows: CallRows,
    read: Any,
) -> Any:
    """Take back the run a resume added, and put the child's record back
    as it was, for a run that could not be started: only while the row
    has not moved on."""
    row = rows.calls.get(row_id)
    if row is not None and row.running:
        del rows.calls[row_id]
        if previous is None:
            rows.children.pop(name, None)
        else:
            rows.children[name] = previous
    return None, {}, set()


#: What the id of every ask starts with: ``ask:<run>:<token>``.
_ASK_PREFIX = "ask:"


def _ask_id_prefix(run: str) -> str:
    """What the id of every ask sent to run ``run`` starts with."""
    return f"{_ASK_PREFIX}{run}:"


def _ask_id(run: str) -> str:
    """A fresh id for an ask sent to run ``run``; also its note's id.
    Run ids hold no colon, so the run reads back out of it."""
    return f"{_ask_id_prefix(run)}{secrets.token_hex(4)}"


def _mark_asks(
    asks: "tuple[Ask, ...]",
    seen: "dict[str, str]",
    run: str,
    next_run: str | None,
) -> "tuple[tuple[Ask, ...], list[Ask], list[Ask]]":
    """Settle every ask run ``run`` was to answer, now it has returned.

    One sent to it is ``read`` when its note was delivered, and else
    ``carried`` into ``next_run``. With no next run (``None``: the run
    could not start, so nothing will carry them), those, and the asks
    ``run`` itself was carrying, are left ``unanswered``. Returns the
    asks, the ones newly carried and the ones newly unanswered."""
    marked: list[Ask] = []
    carried: list[Ask] = []
    unanswered: list[Ask] = []
    for ask in asks:
        if ask.state == "sent":
            if seen.get(ask.id) in ("delivered", "settled"):
                ask = replace(ask, state="read")
            elif next_run is not None:
                ask = replace(ask, state="carried", run=next_run)
                carried.append(ask)
            else:
                ask = replace(ask, state="unanswered")
                unanswered.append(ask)
        elif ask.state == "carried" and ask.run == run and next_run is None:
            ask = replace(ask, state="unanswered")
            unanswered.append(ask)
        marked.append(ask)
    return tuple(marked), carried, unanswered


def _carried_prompt(parent: str, asks: "list[Ask]") -> str:
    """What a run started by asks the last run never read is given: the
    requests, numbered when there are several, framed as the parent's."""
    if len(asks) == 1:
        return (
            f"[a request from session {parent}, which delegated this task to "
            "you; it arrived after your last answer]\n" + asks[0].task
        )
    numbered = "\n\n".join(f"{n}. {ask.task}" for n, ask in enumerate(asks, 1))
    return (
        f"[{len(asks)} requests from session {parent}, which delegated this "
        "task to you; they arrived after your last answer]\n\n" + numbered
    )


# ======================================================================
# Settling: a delegate answers once nothing it waits on is outstanding
# ======================================================================


#: How often a settling loop looks at the inbox while it waits for an
#: answer: notes have no wait of their own.
POLL = 0.5


@dataclass(frozen=True)
class Settled:
    """How a delegate's turns ended: its last ``reply``, the woken turns
    it took (``wakes``), and what was still outstanding when it ran out
    of them: the delegates it had not heard back from (``unread``) and
    the notes left undelivered (``notes``)."""

    reply: str
    wakes: int = 0
    unread: tuple[str, ...] = ()
    notes: int = 0

    @property
    def text(self) -> str:
        """The reply as an answer: as it is, or saying which delegates
        it was given before hearing from. Their jobs are the delegate's
        own, so the asker's ``sessions`` verbs cannot reach them, and
        none is offered."""
        if not self.unread:
            return self.reply
        names = ", ".join(self.unread)
        return (
            f"{self.reply}\n\n[answered before hearing back from {names}, "
            "whose work is on their own branches]"
        )


def until_settled(
    run_turn: "Callable[[str | None], str]",
    sessions: "Sessions | None" = None,
    inbox: "Inbox | None" = None,
    *,
    prompt: str,
    max_wakes: int = 10,
    poll: float = POLL,
) -> Settled:
    """Run a delegate's turns until nothing it waits on is outstanding.

    ``run_turn(prompt)`` runs one turn and returns its reply;
    ``run_turn(None)`` is a WOKEN turn, which opens with what is waiting
    to be delivered (see :meth:`~nontainer.turns.Turn.opening`). The
    first turn is the task's. After each reply the delegate is settled
    when its own delegates (``sessions``) have nothing outstanding and
    its ``inbox`` holds no note: a reply given while either is pending is
    the delegate waiting, not its answer. A delegate's answer comes back
    as a note in ``sessions.inbox``, which is the default ``inbox`` and
    should be the delegate's own (``ws.inbox()``). While delegates are
    still running it waits for a note, for at most ``poll`` seconds at a
    time, then wakes the delegate to read what came.

    What wakes it is :class:`nontainer.wake.Wake`'s policy, with
    ``max_wakes`` as the budget and no refill: a delegate's principal is
    its parent, so every woken turn counts, a note from the parent's
    included. Once they are spent it stops waiting and returns the last
    reply, with what was left outstanding: :attr:`Settled.text` names the
    unread delegates. A ``sessions`` that closes while its delegates
    still run ends the wait the same way.

    What else a turn is (nudges, what counts as a reply, budgets) is the
    runner's: this is only the waiting every runner needs, done once.
    """
    from .wake import Message, Spent, Wake, Woken

    inbox = _settling_inbox(sessions, inbox)
    policy = Wake(max_wakes, refill=False)
    reply = run_turn(prompt)
    wakes = 0
    while True:
        decision = policy.next(inbox)
        if isinstance(decision, (Message, Woken)):
            reply = run_turn(None)
            wakes += 1
            continue
        outstanding = sessions._outstanding() if sessions is not None else []
        if isinstance(decision, Spent):
            return _spent(reply, wakes, outstanding, inbox)
        if not outstanding:
            return Settled(reply, wakes)
        assert sessions is not None
        if policy.left == 0 or sessions.closed:
            # Nothing that comes could wake it: spent, or a closed
            # helper, whose waits end at once.
            return _spent(reply, wakes, outstanding, inbox)
        _nap(sessions, inbox, poll)


def _settling_inbox(
    sessions: "Sessions | None", inbox: "Inbox | None"
) -> "Inbox | None":
    """The inbox a settling loop reads: ``inbox``, or the one ``sessions``
    puts answers in. Two in-memory inboxes are refused: an answer put in
    the helper's would never wake a loop reading the other."""
    if sessions is None:
        return inbox
    if inbox is None:
        return sessions.inbox
    if inbox is not sessions.inbox and not (
        inbox.store.shared and sessions.inbox.store.shared
    ):
        raise ValueError(
            "until_settled reads one inbox: the delegate's own, where its "
            "sessions helper puts the answers. Pass the helper's inbox, or "
            "leave inbox out."
        )
    return inbox


def _nap(sessions: "Sessions", inbox: "Inbox | None", poll: float) -> None:
    """Wait up to ``poll`` seconds for news: of the helper, while a
    delegate runs (an answer, a cancel, a close); otherwise a note from
    the caller (what is outstanding is then an answer a turn elsewhere
    is reading)."""
    if any(job.status == "running" for job in sessions.list()):
        sessions._await_news(poll)
    elif inbox is not None:
        inbox.wait(timeout=poll)
    else:
        time.sleep(poll)


async def auntil_settled(
    run_turn: "Callable[[str | None], Awaitable[str]]",
    sessions: "Sessions | None" = None,
    inbox: "Inbox | None" = None,
    *,
    prompt: str,
    max_wakes: int = 10,
    poll: float = POLL,
) -> Settled:
    """:func:`until_settled`, from a coroutine: ``run_turn`` is awaited,
    and so is the wait for an answer."""
    from .wake import Message, Spent, Wake, Woken

    inbox = _settling_inbox(sessions, inbox)
    policy = Wake(max_wakes, refill=False)
    reply = await run_turn(prompt)
    wakes = 0
    while True:
        decision = policy.next(inbox)
        if isinstance(decision, (Message, Woken)):
            reply = await run_turn(None)
            wakes += 1
            continue
        outstanding = sessions._outstanding() if sessions is not None else []
        if isinstance(decision, Spent):
            return _spent(reply, wakes, outstanding, inbox)
        if not outstanding:
            return Settled(reply, wakes)
        assert sessions is not None
        if policy.left == 0 or sessions.closed:
            return _spent(reply, wakes, outstanding, inbox)
        if any(job.status == "running" for job in sessions.list()):
            await sessions._aawait_news(poll)
        elif inbox is not None:
            await inbox.await_pending(timeout=poll)
        else:
            await asyncio.sleep(poll)


def _spent(
    reply: str, wakes: int, outstanding: "list[str]", inbox: "Inbox | None"
) -> Settled:
    return Settled(
        reply,
        wakes,
        unread=tuple(outstanding),
        # a passive note asks for no turn, so it isn't one left unread
        notes=sum(not note.passive for note in inbox.pending())
        if inbox is not None
        else 0,
    )


# ======================================================================
# The tool half: what a model sends, and what it reads back
# ======================================================================
#
# The adapters register ONE tool named ``sessions`` with an ``action``
# argument (the shape ``test_app`` has), so a model learns one spelling
# for delegation and one — ws-git, in the terminal — for versioning.
# Both adapters call the dispatch below, so the two surfaces cannot
# drift into saying different things about the same job.


def coerce_paths(paths: Any) -> "list[str] | None":
    """Normalize a loosely-typed ``paths`` argument.

    Models routinely send a list as a JSON string, and a single path as
    a bare string. Both mean what they look like; anything else raises
    ``ValueError`` with a message the model can act on.
    """
    import json

    if paths is None or paths == "":
        return None
    if isinstance(paths, str):
        text = paths.strip()
        if text.startswith("["):
            try:
                paths = json.loads(text)
            except ValueError as e:
                raise ValueError(f"paths must be a JSON list of paths ({e})") from e
        else:
            return [text]
    if isinstance(paths, (list, tuple)) and all(isinstance(p, str) for p in paths):
        return [p for p in paths if p]
    raise ValueError(
        'paths must be a list of workspace paths like ["report.md", "src/"] '
        f"— got {type(paths).__name__}"
    )


def _summary(task: str) -> str:
    """A task on one line, for a listing."""
    return _first_line(task)


def _wake(wakes: bool) -> str:
    return f" {WAKE_HINT}" if wakes else ""


def _as_call(job: Job) -> str:
    """The run's row id, as the ask names it."""
    return f" (call {job.call})" if job.call else ""


def render_sent(
    job: Job, task: str, *, wakes: bool = False, verb: str = "sessions"
) -> str:
    """What a caller reads once an ask has gone to a delegate it already
    has: the same either way, since which run answers is the helper's
    business, not the caller's. ``wakes``: the harness starts a turn for
    the answer's note, so the caller is told to end its turn rather than
    wait (:data:`~nontainer.inbox.WAKE_HINT`)."""
    return (
        f"sent to {job.name}{_as_call(job)}: {_summary(task)}\n"
        "a delegate still working reads it at its next tool result; otherwise "
        "it starts the next run. Either way its answer covers it, and "
        f"`{verb} result {job.name}` collects that once it lands." + _wake(wakes)
    )


def render_job(job: Job, *, wakes: bool = False, verb: str = "sessions") -> str:
    """The line a caller reads when a delegate is sent off; ``wakes`` as
    for :func:`render_sent`."""
    where = f", forked from {job.origin[0]}" if job.origin else ""
    return (
        f"delegated to {job.name}{where}{_as_call(job)}: {_summary(job.task)}\n"
        f"the answer arrives on a later turn; `{verb} list` shows progress "
        f"and `{verb} result {job.name}` collects it." + _wake(wakes)
    )


def render_unwaited(
    job: Job, task: str, why: str, *, sent: bool, wakes: bool = False
) -> str:
    """What a caller reads when it stopped waiting for a delegate before
    the answer: what the ask did, as it reads without a wait, and why
    the wait ended (``why`` goes on from "stopped waiting for it"). The
    delegate goes on working either way. ``wakes`` as for
    :func:`render_sent`."""
    head = (render_sent(job, task) if sent else render_job(job)).splitlines()[0]
    stop = f" (ws-ps kill {job.call} stops it)" if job.call else ""
    return (
        f"{head}\n[stopped waiting for it {why}. {job.name} goes on "
        f"working{stop}, and its answer arrives as a note when it lands: "
        f"don't assume what it says.{_wake(wakes)}]"
    )


def render_jobs(jobs: "list[Job]", *, verb: str = "sessions") -> str:
    """Every job this session has, one per line."""
    if not jobs:
        return (
            f"no delegated jobs yet. `{verb} ask` with a task forks this "
            "session and puts an agent on it."
        )
    lines = [f"{len(jobs)} job(s):"]
    for job in jobs:
        line = f"  {job.name}  {job.status}  {_summary(job.task)}"
        if job.asks:
            line += f" [+{len(job.asks)} follow-up(s)]"
        if job.status == "running":
            line += "  (no answer yet)"
        elif job.status == "killed":
            line += "  (answer discarded)"
        elif job.status == "expired":
            # Pointing at `sessions result` here would name a verb that
            # refuses: the answer went with the branch.
            line += f"  (branch swept; {verb} ask to run it again)"
        elif job.status == "lost":
            resume = (
                "ws-sessions ask --resume"
                if verb == "ws-sessions"
                else "sessions resume"
            )
            line += f"  (its run stopped; {resume} {job.name} to go on)"
        else:
            paths = sum(len(v) for v in job.changed.values())
            line += f"  ({paths} path(s); {verb} result {job.name})"
            if job.uncommitted:
                line += " [left work uncommitted]"
        if job.origin:
            line += f" [from {job.origin[0]}]"
        if job.pinned:
            line += " [pinned]"
        lines.append(line)
    return "\n".join(lines)


def run_action(
    sessions: Sessions,
    action: str,
    *,
    task: str = "",
    name: str = "",
    paths: Any = None,
    inherit: str = "",
    fork_from: str = "",
    resume: str = "",
    wait: bool = False,
    stop: "Callable[[], str | None] | None" = None,
    wakes: bool = False,
    terminal: bool = False,
    allow_nothing: bool = False,
    all_jobs: bool = False,
    output: Callable[[Answer | list[Job]], str] | None = None,
) -> str:
    """Dispatch one ``sessions`` tool call and render its result.

    A terminal can supply its own output renderer for answers and job lists.
    With terminal=True, refusals raise for a nonzero exit. Otherwise
    every refusal comes back as text rather than an exception: a tool
    result is what the model reads, and "no job named x" is something
    it can act on where a traceback is not. The one refusal that is not
    a failure — the delegate has not answered yet — says so in those
    words.

    ``stop`` lets an ask with ``wait`` give the turn back before the
    answer: it is asked while the ask waits, and a reason it returns
    (words that go on from "stopped waiting for it", such as "after
    41 s: the run was cancelled") ends the wait. The delegate goes on,
    and its answer comes back as a note, as if the ask had not waited.
    A kill of the delegate's row ends the wait with its run.

    :class:`~nontainer.ScopeClosed` is raised, not rendered: the turn
    that asked was stopped, and nothing was asked.

    ``wakes`` tells the caller to end its turn rather than wait for a
    delegate's answer that comes as a note, for a harness that starts a
    turn for one (:data:`~nontainer.inbox.WAKE_HINT`).
    """
    verb = "ws-sessions" if terminal else "sessions"
    try:
        if action == "resume":
            # What the description's `resume=<name>` reads as to a model
            # that has an action to fill in: the ask that continues a
            # delegate, under the name it typed in either field.
            resume = resume or name
            if not resume.strip():
                return (
                    "sessions resume needs the delegate's name: "
                    'action="ask", resume="<name>", task="..."'
                )
            action, name = "ask", ""
        if action == "ask":
            if not task.strip():
                return "sessions ask needs a task: what should the delegate do?"
            out = sessions.ask(
                task,
                name=name or None,
                paths=coerce_paths(paths),
                inherit=inherit or None,  # unset: follows fork_from
                fork_from=fork_from or None,
                resume=resume or None,
                wait=wait and stop is None,
                allow_nothing=allow_nothing,
            )
            if isinstance(out, Answer):
                if output:
                    return output(out)
                if terminal and out.status == "nothing":
                    return ""
                return render_answer(out, terminal=terminal)
            if wait and stop is not None:
                return _waited(
                    sessions,
                    out,
                    task,
                    stop,
                    sent=bool(resume),
                    wakes=wakes,
                    verb=verb,
                    output=output,
                )
            if allow_nothing:
                return f"Asked {out.name}. If it finds nothing, nothing wakes you. Read it with {verb} result {out.name}."
            if resume:
                return render_sent(out, task, wakes=wakes, verb=verb)
            return render_job(out, wakes=wakes, verb=verb)
        if action == "list":
            rows = sessions._rows()
            jobs = _jobs(rows)
            enclosing = getattr(sessions._terminal, "call", None)
            if enclosing is not None and enclosing.fire is not None:
                jobs = [j for j in jobs if rows.children[j.name].fire == enclosing.id]
            elif terminal and not all_jobs:
                jobs = [j for j in jobs if rows.children[j.name].fire is None]
            return output(jobs) if output else render_jobs(jobs, verb=verb)
        if action in ("result", "cancel", "pin"):
            if not name.strip():
                return f"sessions {action} needs a name (`sessions list` has them)."
            if action == "result":
                # Read here, the answer's pending note would only say it
                # again.
                answer = sessions.collect(name)
                return (
                    output(answer)
                    if output
                    else render_answer(answer, terminal=terminal)
                )
            # The job's own name, not the one typed: a short name finds
            # its child, and the verbs these lines suggest take the whole
            # branch name (ws-git knows no short one).
            if action == "cancel":
                job, stops = sessions._cancel(name)
                if job.status != "killed":
                    return (
                        f"{job.name} had already finished ({job.status}); "
                        "nothing to stop."
                    )
                unanswered = [a for a in job.asks if a.state == "unanswered"]
                # An async run is a task, which the cancel stops; a
                # synchronous one is the embedder's loop, which nothing
                # here can interrupt once begun. A run only asked to
                # stop (another helper's, or one still queued) goes as
                # its runner allows.
                how = {
                    True: "it is stopped",
                    False: "its runner can't be interrupted, so it runs on",
                    None: (
                        "its run is asked to stop (one whose runner can't "
                        "be interrupted runs on)"
                    ),
                }[stops]
                return (
                    f"{job.name} cancelled: {how}, and its answer will be "
                    "discarded. Its branch is left as it is (ws-git diff "
                    f"{job.name})." + unanswered_text(unanswered)
                )
            job = sessions.pin(name)
            return (
                f"{job.name} pinned: the retention sweep will leave its branch "
                "alone from now on."
            )
        return (
            f"unknown action {action!r} — sessions takes ask, list, result, "
            "cancel or pin. A delegate you already have gets its next task "
            'with action="ask", resume="<name>".'
        )
    except JobRunning as e:
        if terminal:
            raise
        return str(e)
    except ScopeClosed:
        # The turn that asked was stopped: the caller says so its way.
        raise
    except (SessionsError, ValueError, WorkspaceError) as e:
        if terminal:
            raise
        return f"sessions {action} failed: {e}"


def _waited(
    sessions: Sessions,
    job: Job,
    task: str,
    stop: "Callable[[], str | None]",
    *,
    sent: bool,
    wakes: bool = False,
    verb: str = "sessions",
    output: Callable[[Answer | list[Job]], str] | None = None,
) -> str:
    """The rest of an ask with ``wait`` that ``stop`` may cut short: the
    answer, or what the ask did and why the wait ended."""
    if sessions._on_runner_loop():
        # The answer may come from an async run on this very loop, which
        # a wait here would never let finish.
        _logger.warning(
            "sessions: not waiting for %s on the loop its runner runs on", job.name
        )
        if sent:
            return render_sent(job, task, wakes=wakes, verb=verb)
        return render_job(job, wakes=wakes, verb=verb)
    why: list[str] = []

    def look() -> bool:
        reason = stop()
        if reason:
            why.append(reason)
        return bool(reason)

    answer = sessions._wait_until(job.name, look)
    if answer is not None:
        if output:
            return output(answer)
        if verb == "ws-sessions" and answer.status == "nothing":
            return ""
        return render_answer(answer, terminal=verb == "ws-sessions")
    return render_unwaited(job, task, why[0], sent=sent, wakes=wakes)
