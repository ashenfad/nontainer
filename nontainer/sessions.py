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

Delivery is pull: :meth:`Sessions.ask` returns a :class:`Job` and the
answer is collected later with :meth:`Sessions.result`. How a parent
LEARNS that a delegate finished — a dot in a rail, a message injected
into the next turn — is the embedder's, not nontainer's.
:meth:`Sessions.take` is the collection point for an embedder that
pushes: every answer that landed and has not been collected, so the
same answer never arrives twice however it is read.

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
import hashlib
import inspect
import logging
import random
import secrets
import threading
import time
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, get_args

from .errors import (
    BranchExpired,
    CommitNotFoundError,
    JobRunning,
    NotSupportedError,
    SessionsError,
    WorkspaceError,
)
from .ignore import Patterns, drop_ignored
from .inbox import MAX_ID_LENGTH, WAKE_HINT
from .ledger import (
    BEAT_EVERY,
    ORPHAN_AFTER,
    JobRow,
    LedgerStore,
    MemoryLedgerStore,
    ReadAnswers,
)
from .protocol import (
    SESSION_ID_RE,
    Answer,
    AnswerStatus,
    Ask,
    AsyncSessionRunner,
    Job,
    SessionRunner,
)

if TYPE_CHECKING:
    from .inbox import Inbox, Note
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

#: The job statuses a run's own landing writes: what its answer came to.
#: Not ``cancelled`` or ``orphaned``, which are written over a run that
#: may still be going, nor ``expired``.
_LANDED = frozenset(get_args(AnswerStatus))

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


def _accepts_forked_at(runner: "SessionRunner") -> bool:
    """Whether ``runner.run`` takes the fork point.

    A runner belongs to the embedder, and one written against a
    signature that has no ``forked_at`` must keep working — so the fork
    point is passed only where the signature accepts it, by name or
    through ``**kwargs``. A signature does not change, so this is read
    once per runner rather than once per job.
    """
    try:
        params = inspect.signature(runner.run).parameters
    except (TypeError, ValueError):
        return False  # no signature to read: the call without it is safe
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return True
    found = params.get("forked_at")
    return found is not None and found.kind in (
        inspect.Parameter.KEYWORD_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    )


class Sessions:
    """Delegation over one parent workspace.

    ``Sessions(ws, runner)`` gives the parent the four verbs a
    delegating agent needs — :meth:`ask`, :meth:`list`, :meth:`result`,
    :meth:`cancel` — plus :meth:`keep`. Every one is host-side and
    thread-safe: the parent workspace enforces a single writer, and
    this holds that lock exactly where it mutates the parent (the
    fork, and the diff that reads the child's changes back).

    ``budget`` is the default handed to the runner when :meth:`ask`
    names none; nontainer never interprets it. ``max_workers`` bounds
    how many delegates run at once, and ``chain`` is the provenance
    this session's OWN work descends from — a runner that builds a
    ``Sessions`` for a delegate passes the delegate's chain, so an
    answer three hops down still names every source.

    ``on_answer(name, answer)`` is called once for every answer that is
    recorded, on the worker thread that ran the job, once the job has
    settled: the answer is collectable, the branch is free for a
    resume, and the child handle is closed. An answer a resume has
    replaced by then is still reported: it was recorded. It is how an
    embedder hears that an answer landed without polling — to start
    the parent's next turn, say, when nobody is talking to it. A cancelled job's answer
    is discarded rather than recorded, so it calls nothing, unless the
    job kept an earlier answer the parent had not heard: that one is
    reported as the cancel records it. The hook
    may also be set after construction; one that raises is logged and
    the job is unaffected. :meth:`wait` is the same news for a caller
    that would rather block for it.

    **An async runner** (``run`` is ``async def``) runs on an event loop
    rather than a worker thread: ``loop``, or the loop the helper is
    built in. ``max_workers`` then bounds how many of its runs are in
    flight at once, and landing an answer, which does store work, runs
    on a thread so the loop never waits on it. :meth:`cancel` stops such
    a run, where a synchronous runner can only have its answer
    discarded. From a coroutine, :meth:`aask` asks, :meth:`await_ready`
    is :meth:`wait`, and :meth:`answers` yields every answer as it
    lands.

    **The job table is a ledger** (:mod:`nontainer.ledger`). By default
    it is in memory and lasts as long as the helper. ``ledger=
    store.ledger(ws.session)`` keeps it in the store instead: a helper
    built later, in this process or another, finds the same jobs, their
    answers and which of them were collected, and every helper on it
    sees the others' jobs. A run in flight then holds a lease, renewed
    every ``beat_every`` seconds; one not renewed for ``orphan_after``
    seconds (its process died, or stopped) is reported as an answer
    saying so, with the job ``orphaned``, and the child is free to be
    resumed. A run that was only slow lands nothing once orphaned.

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
        on_answer: "Callable[[str, Answer], None] | None" = None,
        loop: "asyncio.AbstractEventLoop | None" = None,
        ledger: "LedgerStore | None" = None,
        beat_every: float = BEAT_EVERY,
        orphan_after: float = ORPHAN_AFTER,
        inbox: "Inbox | None" = None,
    ) -> None:
        if not 0 < beat_every < orphan_after:
            raise ValueError(
                f"beat_every ({beat_every}) must be positive and shorter than "
                f"orphan_after ({orphan_after}), or every lease lapses between beats"
            )
        named = getattr(ledger, "session", None)
        if named is not None and named != workspace.session:
            raise SessionsError(
                f"that ledger is session {named!r}'s, and these jobs are "
                f"{workspace.session!r}'s: pass store.ledger({workspace.session!r})"
            )
        if inbox is not None:
            named = inbox.name
            if named is not None and named != workspace.session:
                raise SessionsError(
                    f"that inbox is session {named!r}'s, and these answers are "
                    f"for {workspace.session!r}: pass "
                    f"store.inbox({workspace.session!r})"
                )
            if ledger is not None and ledger.shared and not inbox.store.shared:
                raise SessionsError(
                    "a shared ledger needs a shared inbox: another helper on "
                    "the ledger would record answers into an inbox this "
                    "process cannot see. Pass store.inbox(session) too"
                )
        self.on_answer = on_answer
        self._inbox = inbox
        self._ledger: LedgerStore = MemoryLedgerStore() if ledger is None else ledger
        self._beat_every = beat_every
        self._orphan_after = orphan_after
        #: Who this helper is in the ledger: the owner its runs' leases
        #: name, unique across processes.
        self._owner = secrets.token_hex(6)
        self._ws = workspace
        self._runner = runner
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
        #: Notified, under the lock, whenever an answer becomes
        #: collectable or a job stops running without one (a cancel, a
        #: close), which is everything :meth:`wait` waits for.
        self._settled = threading.Condition(self._lock)
        self._futures: dict[str, Future] = {}
        # The run token each child's future in _futures belongs to: after
        # a run lands and carries asks into the next, the child's future
        # is still the landed run's until the next one is scheduled.
        self._future_tokens: dict[str, int] = {}
        #: The child handle each run opened, by run token: a run closes
        #: its own and never one a later run on the same branch opened.
        self._children: dict[int, Workspace] = {}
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
        #: The runs whose answer ``_record`` recorded, by token, until
        #: ``on_answer`` has been told. Kept apart from ``_answers``,
        #: which a resume may already have emptied by then.
        self._recorded: set[int] = set()
        #: An async runner's runs in flight, by run token, so a cancel
        #: stops the run that holds the branch now and never one a
        #: resume has superseded.
        self._tasks: dict[int, asyncio.Task] = {}
        #: The coroutines waiting for news (:meth:`await_ready`,
        #: :meth:`answers`): each one's loop and the event to set, under
        #: the lock, when :attr:`_settled` is notified.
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
        self._stop_beating = threading.Event()
        with _OPEN_LOCK:
            _OPEN.setdefault(workspace, []).append(weakref.ref(self))
        if self._ledger.shared:
            threading.Thread(
                target=_beat_while_open,
                args=(weakref.ref(self), self._stop_beating, beat_every),
                name="nontainer-sessions-beat",
                daemon=True,
            ).start()
        self._reconcile()

    @property
    def ledger(self) -> "LedgerStore":
        """The ledger this helper keeps its jobs in."""
        return self._ledger

    @property
    def inbox(self) -> "Inbox | None":
        """The inbox answers are put into as they land, if the helper
        was given one."""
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
        rows = self._ledger.rows()
        running = sum(1 for r in rows.values() if r.job.status == "running")
        return (
            f"<sessions of {self._ws.session!r}: {len(rows)} job(s), {running} running>"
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
        budget: Any = None,
        runner: "SessionRunner | AsyncSessionRunner | None" = None,
    ) -> "Job | Answer":
        """Delegate ``task`` to a fork of this session.

        Returns a :class:`Job` — the child's name, and the handle for
        every later verb — or, with ``wait=True``, blocks until the
        runner is done and returns the :class:`Answer`.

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
        ``runner``) are refused then, and so is an ask to a cancelled run
        still stopping, whose answer will be discarded.

        A resume of a job whose answer has not been heard yet (not
        collected, its note not delivered) goes on with the JOB: its
        first task stays, ``task`` is recorded as a carried ask, and the
        unheard answer is kept and carried by the answer the job ends
        with. The parent cannot tell whether its ask reached a run or
        just missed one, so no resume loses an answer it has not seen.
        One after the answer was heard starts a new job on the child.
        With ``wait=True`` the call blocks until the job stops running,
        through every run that goes on with it.

        ``runner`` runs this job in place of the helper's own, here and
        for this run only: a job of a different kind (a task's typed
        call, say) on a helper whose runner is another harness's. An
        async one runs on the helper's loop, the ``loop=`` it was built
        with, or the loop the ask is made from.

        The runner drives the child on a worker thread and its answer
        is collected with :meth:`result`. A runner that raises does not
        lose the job: it resolves as ``failed`` with the exception's
        text as the answer. Whatever the child does stays on its
        branch: merging it, taking files from it or leaving it is the
        caller's own step.
        """
        self._check_open()
        self._reconcile()
        options = dict(
            name=name,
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
                # lease lapsed is reported orphaned first.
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
                runner=runner,
                source=source,
            )
        except BaseException:
            # The branch was taken by another run between the check and
            # the reservation, the helper closed, or the pool is gone:
            # the handle opened for a run that will not happen is closed
            # here. The branch stays, as every branch does.
            if child is not None:
                try:
                    child.close()
                except Exception:  # noqa: BLE001 - the refusal wins
                    pass
            raise
        if wait:
            return self._wait_job(child_name)
        return job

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
        """Every job this session has asked for, oldest first."""
        self._reconcile()
        jobs = [row.job for row in self._ledger.rows().values()]
        return sorted(jobs, key=lambda j: (j.started, j.name))

    def result(self, name: str) -> Answer:
        """The answer for job ``name``.

        Raises :class:`~nontainer.JobRunning` while the delegate is
        still working — delivery is pull, so an unfinished job gives
        the turn back rather than blocking it —
        :class:`~nontainer.BranchExpired` for a job whose branch
        :meth:`sweep` has taken, and
        :class:`~nontainer.SessionsError` for a name no job has, or a
        job whose answer was discarded by :meth:`cancel`.

        Reading an answer TOUCHES the job. Retention for a delegate's
        branch is an idle TTL, and collecting the answer is the caller
        dealing with the job, so the branch of a delegate whose answer
        is read every turn is never idle however long ago its run
        ended.
        """
        self._reconcile()
        now = time.time()

        def collect(rows: dict[str, JobRow], read: ReadAnswers) -> Any:
            key = self._resolve(name, rows)
            row = rows.get(key)
            if row is None:
                raise SessionsError(self._unknown(key, rows))
            if row.job.status == "running":
                raise JobRunning(
                    f"job {key!r} is still running; ask again on a later turn "
                    "(sessions list shows what is outstanding)"
                )
            if row.job.status == "expired":
                raise BranchExpired(
                    f"job {key!r} expired: its branch was swept after going "
                    "unread long enough for the retention sweep to take it, so "
                    "there is nothing left to read. Ask again (sessions ask), "
                    "and keep the next one (sessions keep) if it should "
                    "outlive that."
                )
            answer = self._answer_of(row, read)
            if answer is None:
                raise SessionsError(
                    f"job {key!r} was cancelled, so its answer was discarded. "
                    f"The branch is still there as the delegate left it: "
                    f"ws-git diff {key} shows what it had done."
                )
            rows[key] = replace(
                row, uncollected=False, job=replace(row.job, touched=now)
            )
            return (answer, key, row.run if row.noted else None), {}, set()

        with self._lock:
            answer, key, noted = self._ledger.change(collect)
        if noted is not None:
            # Read here, so not delivered too; a note already delivered
            # is the caller's in its turn, and stays.
            self._withdraw(key, noted)
        return answer

    def take(self) -> "list[tuple[str, Answer]]":
        """Every answer that landed and has not been collected yet, as
        ``(job name, answer)`` pairs in landing order.

        The push half of delivery, for a caller that wants to hand
        answers to the parent the moment they exist rather than
        waiting for it to ask: an embedder polls this where it can
        reach the model. Taking never blocks; ``on_answer`` and
        :meth:`wait` are how a caller learns there is something to take.
        For a helper with an inbox, the answers are notes there already,
        delivered when it is drained; taking one withdraws its note
        while the note is still pending, so it is not delivered too.

        Collecting through this TOUCHES each job exactly as
        :meth:`result` does, and marks it collected, so an answer is
        taken once — by one caller, however many helpers share the
        ledger. A job whose delegate is asked again (``resume``)
        records a new answer and appears again. A job resumed before its
        answer was read has nothing to take until the job's next answer
        lands, and that one carries the earlier. A cancelled job appears
        only with an earlier answer it kept (see :meth:`cancel`), and an
        expired one drops out with its branch.
        """
        self._reconcile()
        states = self._note_states()
        rows = self._ledger.rows()
        ready = self._ready(rows, states)
        if not ready:
            return []  # nothing to take: no change, and so no write
        # An answer that is a note is taken by withdrawing the note: the
        # inbox settles a race with a tool result delivering it, and the
        # withdrawal is this caller's alone. Any other is taken in the
        # ledger change below, which settles a race between helpers.
        withdrawn = {
            name
            for name in ready
            if states is not None
            and rows[name].noted
            and self._withdraw(name, rows[name].run)
        }
        runs = {name: rows[name].run for name in ready}
        now = time.time()

        def collect(rows: dict[str, JobRow], read: ReadAnswers) -> Any:
            taken: list[tuple[str, Answer]] = []
            for key in ready:
                row = rows.get(key)
                if row is None or row.run != runs[key] or not row.answered:
                    continue
                if key not in withdrawn and (row.noted or not row.uncollected):
                    continue
                answer = self._answer_of(row, read)
                rows[key] = replace(
                    row, uncollected=False, job=replace(row.job, touched=now)
                )
                if answer is not None:
                    taken.append((key, answer))
            return taken, {}, set()

        with self._lock:
            return self._ledger.change(collect)

    def outstanding(self) -> list[str]:
        """The jobs this session has not heard the end of: still
        running, or answered and not yet collected. Oldest ask first.

        A runner asks this of a child that has just replied. A reply
        given while the child's own delegates are outstanding is the
        child waiting for them, not its answer (see ``SessionRunner``).
        """
        self._reconcile()
        states = self._note_states()
        rows = self._ledger.rows()
        names = [
            name
            for name, row in rows.items()
            if row.job.status == "running"
            or self._unheard(name, row, states, pending_only=False)
        ]
        return sorted(names, key=lambda n: (rows[n].job.started, n))

    def wait(self, timeout: float | None = None) -> list[str]:
        """Block until an answer is waiting to be collected, or until no
        job is running; the names with an answer waiting, in landing
        order.

        Collects nothing: :meth:`take` or :meth:`result` does that, and
        the names returned are the ones they will hand over. An empty
        list means there is nothing to wait for (no job running and
        none answered), or that ``timeout`` seconds passed first, or
        that the helper closed. A job cancelled while this waits stops
        counting as running, so a wait on it alone ends. On a shared
        ledger, where another process may land an answer, the ledger is
        read again every :data:`POLL` seconds.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            self._reconcile()
            with self._settled:
                rows = self._ledger.rows()
                ready = self._ready(rows, self._note_states())
                if ready or not self._waiting_locked(rows):
                    return ready
                left = None if deadline is None else deadline - time.monotonic()
                if left is not None and left <= 0:
                    return []
                self._settled.wait(self._nap(left))

    async def await_ready(self, timeout: float | None = None) -> list[str]:
        """:meth:`wait`, from a coroutine: it awaits, and blocks nothing."""
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        while True:
            self._reconcile()
            event = asyncio.Event()
            watcher = (loop, event)
            with self._lock:
                rows = self._ledger.rows()
                ready = self._ready(rows, self._note_states())
                if ready or not self._waiting_locked(rows):
                    return ready
                self._watchers.add(watcher)
            try:
                left = None if deadline is None else deadline - loop.time()
                if left is not None and left <= 0:
                    return []
                try:
                    await asyncio.wait_for(event.wait(), self._nap(left))
                except asyncio.TimeoutError:
                    pass  # look again: the deadline, or a shared ledger's poll
            finally:
                with self._lock:
                    self._watchers.discard(watcher)

    async def answers(self) -> "AsyncIterator[tuple[str, Answer]]":
        """Every answer as it lands, as ``(job name, answer)`` pairs,
        for as long as the helper is open: the push half of delivery,
        from a coroutine. Each is collected as :meth:`take` collects it,
        so an answer is handed over once however it is read."""
        loop = asyncio.get_running_loop()
        while True:
            event = asyncio.Event()
            watcher = (loop, event)
            with self._lock:
                closed = self._closed
                self._watchers.add(watcher)
            try:
                for pair in self.take():
                    yield pair
                if closed:
                    return
                try:
                    await asyncio.wait_for(event.wait(), self._nap(None))
                except asyncio.TimeoutError:
                    pass  # a shared ledger: look again
            finally:
                with self._lock:
                    self._watchers.discard(watcher)

    @property
    def closed(self) -> bool:
        """Whether :meth:`close` has begun. A closed helper asks nothing
        more, and a wait on it ends at once."""
        with self._lock:
            return self._closed

    def _nap(self, left: float | None) -> float | None:
        """How long one wait for news may last: ``left``, or no longer
        than :data:`POLL` on a shared ledger, where news from another
        process wakes nobody here."""
        if not self._ledger.shared:
            return left
        return POLL if left is None else min(left, POLL)

    @staticmethod
    def _ready(
        rows: dict[str, JobRow], states: "dict[str, str] | None" = None
    ) -> list[str]:
        """The jobs with an answer waiting, in landing order: with an
        inbox, an answer whose note is still pending."""
        ready = [
            name
            for name, row in rows.items()
            if Sessions._unheard(name, row, states, pending_only=True)
        ]
        return sorted(ready, key=lambda n: (rows[n].job.finished or 0.0, n))

    def _waiting_locked(self, rows: dict[str, JobRow]) -> bool:
        """Whether there is anything to wait for: a job running, on a
        helper still open. Under the lock."""
        running = any(row.job.status == "running" for row in rows.values())
        return running and not self._closed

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
        rows = self._ledger.rows()
        if name not in rows:
            raise SessionsError(self._unknown(name, rows))
        return rows[name].base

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

        Cancelling and recording an answer are one state transition, taken
        under one lock, so a cancel either wins outright — the answer is
        dropped — or finds a job that has already answered and returns
        it unchanged. There is nothing to undo in the second case: the
        helper writes nothing to the child's branch either way.

        Follow-ups the run was to answer, sent to it or carried into it,
        are left unanswered (:attr:`Job.asks`), and their notes taken
        back. An earlier answer the job was carrying, one the parent
        never heard, is finished work and is not discarded: it becomes
        the cancelled job's answer, with what was left unanswered after
        it (:attr:`Job.answer_kept` says so), and :meth:`result`,
        :meth:`take` and the inbox hand it over as they hand over any
        answer.
        """
        self._reconcile()
        now = time.time()
        states = self._settle_priors(self._resolve(name, self._ledger.rows()))

        def stop(rows: dict[str, JobRow], read: ReadAnswers) -> Any:
            key = self._resolve(name, rows)
            row = rows.get(key)
            if row is None:
                raise SessionsError(self._unknown(key, rows))
            if row.job.status != "running":
                return (key, row.job, False, [], None, ()), {}, set()
            asks, unanswered = _leave_unanswered(row.job.asks, row.run)
            job = replace(row.job, status="cancelled", finished=now, asks=asks)
            carried = _unheard_priors(key, row.prior, states, read)
            if not carried:
                rows[key] = replace(row, job=job, prior=())
                return (key, job, True, unanswered, None, ()), {}, set(row.prior)
            # Answers the parent never heard are finished work: they stay
            # as the job's answer, kept under the run in flight, whose own
            # landing finds the job cancelled and writes nothing.
            kept = _kept_on_cancel(carried, asks, unanswered)
            job = replace(
                job,
                ref=kept.ref,
                changed=dict(kept.changed),
                uncommitted=kept.uncommitted,
                answer_kept=True,
            )
            rows[key] = replace(
                row,
                job=job,
                answered=True,
                uncollected=True,
                noted=False,
                prior=(),
            )
            return (
                (key, job, True, unanswered, kept, row.prior),
                {row.run: kept},
                set(row.prior),
            )

        with self._lock:
            name, job, stopped, unanswered, kept, prior = self._ledger.change(stop)
            if not stopped:
                return job
            if kept is not None and self._inbox is not None:
                self._post(name, self._ledger.rows()[name].run, kept)
            self._notify_locked()
            token = self._busy.get(name)
            future = self._futures.get(name)
            if self._future_tokens.get(name) != token:
                # The run holding the branch is not scheduled yet (it is
                # being started with asks the last run carried into it),
                # and the future is the landed run's: not the one to
                # stop. The run being started finds the job cancelled
                # and starts nothing.
                future = None
            task = None if token is None else self._tasks.get(token)
            stillborn = task is None and token in self._async_runs
            if stillborn:
                # An async run not yet begun. Its future cannot say so
                # (a coroutine's future cancels even once it runs), so
                # the run is marked, under the lock it begins under, and
                # returns at once when it starts.
                self._stillborn.add(token)
        self._retire(name, [ask.id for ask in unanswered])
        self._withdraw_priors(name, prior, states)
        if kept is not None:
            self._tell(name, kept)
        if stillborn:
            self._stop_unbegun(name, token)
            return job
        if task is not None and self._loop is not None:
            # An async run is stopped, not just disowned: it ends through
            # its own path, which discards the answer and frees the
            # branch.
            self._loop.call_soon_threadsafe(task.cancel)
            return job
        if future is not None and future.cancel() and token is not None:
            # It bit: the worker never started.
            self._stop_unbegun(name, token)
        return job

    def _stop_unbegun(self, name: str, token: int) -> None:
        """Free what a run a cancel stopped before it began reserved: no
        run will land for it, and none will release the branch. The
        handle taken for it is closed; the branch itself is untouched,
        as it is for a cancel that comes too late."""
        with self._lock:
            self._release_locked(name, token)
            child = self._children.pop(token, None)
        self._drop_lease(name, token)
        if child is not None:
            try:
                child.close()
            except Exception:  # noqa: BLE001 - the cancel wins
                pass

    def keep(self, name: str, *, kept: bool = True) -> Job:
        """Promote job ``name`` out of the retention sweep, or with
        ``kept=False`` put it back in; returns the job.

        :meth:`sweep` deletes the branch of a finished job that has
        gone unread for long enough; this is the flag that exempts one
        from it until it is taken back. A caller says so at the moment
        it decides — while it is reading the answer — rather than
        whenever a sweep happens to be scheduled, and the job is
        touched here too, because deciding whether to keep a delegate
        is dealing with it: taken back, its idle time counts from now.

        Keeping raises :class:`~nontainer.BranchExpired` for a job the
        sweep has already taken: its branch is gone, and recording a
        flag over nothing would read as a promise this cannot make.
        Taking the keep back from such a job changes nothing and
        returns it.

        The flag lasts as long as the ledger does, across restarts on a
        shared one. To spare a job from one sweep for reasons of the
        embedder's own, pass it to :meth:`sweep` as ``spare`` instead.
        """
        now = time.time()

        def mark(rows: dict[str, JobRow], read: ReadAnswers) -> Any:
            key = self._resolve(name, rows)
            row = rows.get(key)
            if row is None:
                raise SessionsError(self._unknown(key, rows))
            if row.job.status == "expired":
                if not kept:
                    return row.job, {}, set()
                raise BranchExpired(
                    f"job {key!r} expired: its branch was already swept, so "
                    "there is nothing to keep. Ask again (sessions ask) and "
                    "keep the new job while its answer is fresh."
                )
            job = replace(row.job, kept=kept, touched=now)
            rows[key] = replace(row, job=job)
            return job, {}, set()

        with self._lock:
            return self._ledger.change(mark)

    def sweep(
        self, idle: float, *, min_age: float = 3600, spare: Iterable[str] = ()
    ) -> list[str]:
        """Delete the branches of jobs idle for ``idle`` seconds;
        returns the names swept, sorted.

        Retention for a delegate's branch is an idle TTL, and this is
        the reaper the embedder schedules for it — a
        ``sessions.sweep(idle=24 * 3600)`` beside ``store.clean()`` and
        whatever else it sweeps on a timer. Nothing calls it for the
        embedder: an ask that swept would make the retention of one
        delegate depend on how often another is asked for.

        A branch goes when all of this holds: its job has finished (a
        run still driving it is not idle, whatever the clock says), no
        caller has asked to :meth:`keep` it, and ``Job.touched`` — the
        moment the caller last dealt with it, moved by :meth:`result` and
        :meth:`keep` — is at least ``idle`` seconds ago. The job's row
        stays and its status becomes ``expired``, keeping the time its
        run finished; its answer is dropped, since the branch the
        answer describes is gone. :meth:`base` still answers, because
        the fork point is recorded here rather than read off the
        branch.

        **Only this session's own jobs**: the ones in its ledger, which
        on a shared ledger includes jobs other helpers asked for it. A
        delegate's own delegates — ``<child>.<pet>`` — are in that
        child's ledger, and are the helper the runner built for it to
        sweep. Ownership is what the ledger records, never inferred from
        the dot in a name: a human may create ``foo.notes`` beside
        ``foo``, and a sweep that deleted by prefix would take it. A run
        in flight anywhere holds its child, cancelled or not.

        ``spare`` names jobs this sweep leaves alone, spelled as any
        verb takes a job's name; one no job has is ignored. It is for
        an embedder that decides retention by rules of its own — a
        delegate whose own delegates are still in use, say — where
        :meth:`keep` would outlast the reason: the flag stays until it
        is taken back, and a shared ledger keeps it across restarts.

        ``min_age`` is :meth:`Store.delete`'s grace period for the
        orphan commits a deleted branch leaves behind.
        """
        store = self._ws.store
        if store is None:
            raise SessionsError(
                f"cannot sweep the branches of {self._ws.session!r}: that "
                "session was not opened from a store, so there is no store to "
                "delete them from"
            )
        self._reconcile()
        now = time.time()
        cutoff = now - idle
        # An answer whose note a turn is reading right now is being
        # collected: its branch is what the turn may merge next.
        states = self._note_states() or {}

        spared = [spare] if isinstance(spare, str) else list(spare)

        def mark(rows: dict[str, JobRow], read: ReadAnswers) -> Any:
            left = {self._resolve(name, rows) for name in spared}
            names = sorted(
                name
                for name, row in rows.items()
                if name not in left
                and row.job.status not in ("running", "expired")
                and name not in self._busy
                and not row.held(now, self._orphan_after)
                and not row.job.kept
                and row.job.touched <= cutoff
                and not (
                    row.noted and states.get(_note_id(name, row.run)) == "delivered"
                )
            )
            before = {name: replace(rows[name]) for name in names}
            for name in names:
                row = rows[name]
                rows[name] = replace(
                    row, uncollected=False, job=replace(row.job, status="expired")
                )
            return before, {}, set()

        # The rows are marked expired first and the branches deleted
        # second, all in one critical section: once marked, no resume
        # here or in another process starts on a branch this is about to
        # delete. A delete that fails puts the rows back as they were.
        with self._lock:
            before = self._ledger.change(mark)
            if not before:
                return []
            names = sorted(before)
            try:
                store.delete(names, min_age=min_age)
            except BaseException:
                self._ledger.change(partial(_unexpire, before))
                raise
            for name, row in before.items():
                if row.noted:
                    self._withdraw(name, row.run)
            # The answers go with the branches they describe.
            self._ledger.change(partial(_drop_answers, names))
            return names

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
            self._stop_beating.set()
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
            self._stop_beating.set()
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

    def _resolve(self, name: str, rows: dict[str, JobRow]) -> str:
        """The job ``name`` means: itself when a job has that name,
        else the child this session scoped under it.

        An agent that asked with ``name="backend"`` addresses the child
        it named, and the child is ``<session>.backend`` — so the name
        it gave works wherever a job's name is taken, rather than
        costing it a refusal that lists the full one."""
        name = str(name).strip()
        if name in rows:
            return name
        scoped = f"{self._ws.session}{SEPARATOR}{name}"
        return scoped if scoped in rows else name

    def _unknown(self, name: str, rows: dict[str, JobRow]) -> str:
        known = ", ".join(sorted(rows)) or "none"
        return f"no job named {name!r} on session {self._ws.session!r} (have: {known})"

    def _run_id(self, token: int) -> str:
        """The ledger's id for this helper's run ``token``: unique across
        processes, because the owner is."""
        return f"{self._owner}.{token}"

    def _answer_of(self, row: JobRow, read: ReadAnswers) -> Answer | None:
        """The answer kept for ``row``'s run, if it has one."""
        if not row.answered:
            return None
        return read([row.run]).get(row.run)

    def _elsewhere(self, row: JobRow | None, now: float) -> bool:
        """Whether a run in another helper holds ``row``'s child."""
        return (
            row is not None
            and row.owner != self._owner
            and row.held(now, self._orphan_after)
        )

    def _reconcile(self) -> None:
        """Bring the ledger up to date before a verb reads it.

        On a shared ledger, report the runs whose lease lapsed: a job
        still ``running`` whose owner stopped renewing it becomes
        ``orphaned``, with an answer saying so that is collected like
        any other, and the child is free again. Never this helper's own
        runs, which it renews while they run.

        With an inbox, put every answer not yet there into it as a
        note: an orphan's, and one whose put a crash cut off. And mark
        collected every answer whose note has settled, touching its job
        as of the settling, as :meth:`take` would have.

        Not under the lock: it notifies waiters and calls
        ``on_answer``."""
        found = self._orphan_lapsed() if self._ledger.shared else []
        posted = self._post_unnoted()
        self._sync_collected()
        if found or posted:
            with self._lock:
                self._notify_locked()
        for name, answer in found:
            self._tell(name, answer)

    def _orphan_lapsed(self) -> "list[tuple[str, Answer]]":
        """Mark every lapsed run orphaned; the answers recorded for them."""
        now = time.time()
        lapsed = [
            name for name, row in self._ledger.rows().items() if self._lapsed(row, now)
        ]
        if not lapsed:
            return []
        states = self._settle_priors(*lapsed)

        def orphan(rows: dict[str, JobRow], read: ReadAnswers) -> Any:
            found: list[tuple[str, Answer]] = []
            added: dict[str, Answer] = {}
            gone: set[str] = set()
            left: list[tuple[str, list[Ask], tuple[str, ...]]] = []
            for name, row in rows.items():
                if not self._lapsed(row, now):
                    continue
                asks, unanswered = _leave_unanswered(row.job.asks, row.run)
                answer, dropped = _fold(
                    name,
                    row.prior,
                    states,
                    read,
                    _orphan_answer(name, row, unanswered),
                    asks,
                )
                rows[name] = replace(
                    row,
                    job=replace(row.job, status="orphaned", finished=now, asks=asks),
                    answered=True,
                    uncollected=True,
                    noted=False,
                    owner=None,
                    prior=(),
                )
                added[row.run] = answer
                gone |= dropped
                found.append((name, answer))
                left.append((name, unanswered, row.prior))
            return (found, left), added, gone

        found, left = self._ledger.change(orphan)
        # Recorded unanswered first, then taken back: the dead run may
        # live on and read a note at a tool result, and must not get one
        # requeued to it when its delivery lease lapses.
        for name, unanswered, prior in left:
            self._retire(name, [ask.id for ask in unanswered])
            self._withdraw_priors(name, prior, states)
        return found

    def _post_unnoted(self) -> bool:
        """Put every uncollected answer the inbox lacks into it; whether
        any was put."""
        if self._inbox is None:
            return False
        rows = self._ledger.rows()
        due = [
            (name, row)
            for name, row in rows.items()
            if row.answered
            and row.uncollected
            and not row.noted
            and row.job.status != "expired"
        ]
        if not due:
            return False
        answers = self._ledger.answers([row.run for _, row in due])
        posted = False
        for name, row in due:
            answer = answers.get(row.run)
            if answer is not None and self._post(name, row.run, answer):
                posted = True
        return posted

    def _sync_collected(self) -> None:
        """Mark collected the answers whose notes have settled (a turn
        read them and ended), were withdrawn, or are gone, and touch their jobs then:
        retention is an idle TTL from when the caller last dealt with a
        job, and receiving its answer is dealing with it."""
        if self._inbox is None:
            return
        rows = self._ledger.rows()
        notes = {note.id: note for note in self._inbox.store.rows()}
        now = time.time()
        done: dict[str, tuple[str, float]] = {}
        for name, row in rows.items():
            if not (row.noted and row.uncollected and row.answered):
                continue
            note = notes.get(_note_id(name, row.run))
            if note is None:
                done[name] = (row.run, now)
            elif note.state in ("settled", "withdrawn"):
                # Read and done, or taken back: the caller took the
                # answer another way (``take``, ``result``).
                done[name] = (row.run, note.at)
        if not done:
            return

        def collect(rows: dict[str, JobRow], read: ReadAnswers) -> Any:
            for name, (run, at) in done.items():
                row = rows.get(name)
                if row is None or row.run != run or not row.uncollected:
                    continue
                touched = max(row.job.touched, at)
                rows[name] = replace(
                    row, uncollected=False, job=replace(row.job, touched=touched)
                )
            return None, {}, set()

        try:
            self._ledger.change(collect)
        except Exception:  # noqa: BLE001 - the next verb tries again
            _logger.warning("sessions: could not mark answers collected", exc_info=True)

    def _post(self, name: str, run: str, answer: Answer) -> bool:
        """Put run ``run``'s answer into the inbox as a note, then mark
        the row noted; whether the note stands.

        Two steps, because the ledger and the inbox are two stores: the
        answer is recorded first, and a put a crash cuts off is made
        again (the note's id makes that idempotent). A row collected
        meanwhile (``take`` or ``result`` before the note existed) gets
        no note: the one just put is withdrawn. Never raises."""
        note_id = _note_id(name, run)
        try:
            self._inbox.put(  # type: ignore[union-attr]
                render_answer(answer),
                id=note_id,
                kind="mechanism",
                label=f"delegate {name}",
                job=name,
                answer=answer,
            )
        except Exception:  # noqa: BLE001 - the next verb puts it again
            _logger.warning("sessions: could not note %s's answer", name, exc_info=True)
            return False

        def mark(rows: dict[str, JobRow], read: ReadAnswers) -> Any:
            row = rows.get(name)
            if row is None or row.run != run or not row.uncollected:
                return False, {}, set()
            if not row.noted:
                rows[name] = replace(row, noted=True)
            return True, {}, set()

        try:
            stands = self._ledger.change(mark)
        except Exception:  # noqa: BLE001 - a later put finds the note there
            _logger.warning("sessions: could not mark %s noted", name, exc_info=True)
            return True
        if not stands:
            self._withdraw(name, run)
        return stands

    def _withdraw(self, name: str, run: str) -> bool:
        """Take run ``run``'s answer note back out of the inbox while it
        is pending; whether it was. Never raises."""
        if self._inbox is None:
            return False
        try:
            return self._inbox.withdraw(_note_id(name, run))
        except Exception:  # noqa: BLE001 - a stray note says what it is
            _logger.warning(
                "sessions: could not withdraw %s's note", name, exc_info=True
            )
            return False

    def _note_states(self) -> "dict[str, str] | None":
        """Every note's state in the inbox, by id; ``None`` without one."""
        if self._inbox is None:
            return None
        return {row.id: row.state for row in self._inbox.store.rows()}

    @staticmethod
    def _unheard(
        name: str, row: JobRow, states: "dict[str, str] | None", *, pending_only: bool
    ) -> bool:
        """Whether ``row``'s answer is still to reach its caller: landed,
        not collected, and, once it is a note, that note pending (or,
        unless ``pending_only``, delivered and not yet settled)."""
        if not (row.answered and row.uncollected and row.job.status != "expired"):
            return False
        if states is None or not row.noted:
            return True
        state = states.get(_note_id(name, row.run))
        return state == "pending" or (not pending_only and state == "delivered")

    def _lapsed(self, row: JobRow, now: float) -> bool:
        return (
            row.job.status == "running"
            and row.owner != self._owner
            and not row.held(now, self._orphan_after)
        )

    def _renew_leases(self) -> None:
        """Renew the lease on every run this helper has in flight."""
        with self._lock:
            if not self._busy:
                return
        now = time.time()

        def renew(rows: dict[str, JobRow], read: ReadAnswers) -> Any:
            for name, row in rows.items():
                if row.owner == self._owner:
                    rows[name] = replace(row, beat=now)
            return None, {}, set()

        self._ledger.change(renew)

    def _drop_lease(self, name: str, token: int) -> None:
        """Give up the lease run ``token`` held on ``name``, if it still
        holds it. Never raises: the run is over either way, and a lease
        left behind lapses."""
        run = self._run_id(token)

        def drop(rows: dict[str, JobRow], read: ReadAnswers) -> Any:
            row = rows.get(name)
            if row is not None and row.run == run and row.owner == self._owner:
                rows[name] = replace(row, owner=None)
            return None, {}, set()

        try:
            self._ledger.change(drop)
        except Exception:  # noqa: BLE001 - the lease lapses on its own
            _logger.warning("sessions: could not release %s", name, exc_info=True)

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
        runner: "SessionRunner | AsyncSessionRunner | None" = None,
        source: str | None = None,
    ) -> "tuple[Job, Future]":
        """Reserve the job's branch, install the job, put it on a
        worker; returns the job as installed and its future.

        The reservation and the install are ONE critical section, which
        is what makes the handoff of a branch from one run to the next
        atomic: two callers resuming one child cannot both find it
        free, because the one that finds it free takes it in the same
        breath. The loser is refused rather than sharing the child.

        A resumed branch keeps everything of the child's and replaces
        everything of the run's: the previous answer goes, because it
        is not the answer to this task, and ``result`` says the job is
        running until the new one lands. What the child's own row
        holds — where it was forked from, its base, whether a caller
        has kept it — is READ HERE, in the section that installs the
        replacement, so a ``keep`` that lands while the resume is being
        prepared is not overwritten by a copy taken a moment earlier.
        On a shared ledger the same section refuses a child whose run
        another helper holds.

        A resumed child (``child`` None) is opened only after its run is
        installed. Until then a sweep, here or in another helper, may
        expire it and delete its branch, and opening a branch that is
        gone creates it again; once the run is installed no sweep takes
        it, and a child a sweep got to first is refused before anything
        is opened.

        A resume of a job whose answer has not been heard yet (landed,
        not collected, its note not yet delivered) does not discard that
        answer: the job goes on. Its first task stays, the new one is
        recorded as a carried ask, and the answer is kept as a prior,
        folded into the answer the job ends with. The parent cannot tell
        whether its ask reached a run that had just landed, so no
        resume may lose an answer it has not seen.
        """
        name = job.name
        prompt = job.task
        states = self._note_states()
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

            def install(rows: dict[str, JobRow], read: ReadAnswers) -> Any:
                current = rows.get(name)
                if self._elsewhere(current, now):
                    raise _InFlight(self._still_running(name))
                if resuming and current is not None and self._lapsed(current, now):
                    # A run whose lease lapsed since the ask reconciled:
                    # reported orphaned first, on the retry, so the
                    # answers it was carrying are folded into that report
                    # rather than dropped with the row.
                    raise _InFlight(self._still_running(name))
                # Checked again here, in the change that installs the run:
                # a sweep, here or in another helper, may have expired the
                # child since the resume looked, and be deleting its branch.
                if resuming and (current is None or current.job.status == "expired"):
                    raise BranchExpired(self._swept(name))
                installed, at, src = job, base, source
                previous = None if current is None else replace(current)
                if (
                    resuming
                    and current is not None
                    and self._unheard(name, current, states, pending_only=True)
                ):
                    installed = replace(
                        current.job,
                        status="running",
                        ref=None,
                        finished=None,
                        changed={},
                        uncommitted=False,
                        touched=now,
                        asks=(
                            *current.job.asks,
                            Ask(_ask_id(run), job.task, "carried", now, run),
                        ),
                    )
                    rows[name] = JobRow(
                        installed,
                        run,
                        base=current.base,
                        source=current.source,
                        owner=self._owner,
                        beat=now,
                        prior=(*current.prior, current.run),
                    )
                    return (installed, current.base, previous, set(), True), {}, set()
                if resuming and current is not None:
                    installed = replace(
                        job,
                        kept=current.job.kept,
                        origin=job.origin or current.job.origin,
                    )
                    at, src = current.base, current.source
                # The previous answer goes with its uncollected mark: a
                # resumed job has nothing to take until the new one lands.
                # A resume removes it once its child is open, so a failed
                # open can put the row back whole.
                gone = set(current.prior) if current is not None else set()
                if current is not None and current.answered:
                    gone.add(current.run)
                rows[name] = JobRow(
                    installed, run, base=at, source=src, owner=self._owner, beat=now
                )
                if resuming:
                    return (installed, at, previous, gone, False), {}, set()
                return (installed, at, previous, set(), False), {}, gone

            job, base, previous, stale, continued = self._ledger.change(install)
            if child is None:
                try:
                    child = self._reopen(name)
                except BaseException:
                    self._ledger.change(partial(_restore_row, name, run, previous))
                    raise
            if stale:
                self._ledger.change(partial(_drop_runs, stale))
            if previous is not None and previous.noted and (stale or continued):
                # Discarded, or kept as a prior the job's answer carries:
                # either way its note is not to be delivered too, if it
                # has not been yet. The prior was recorded first, so a
                # crash between the two loses nothing.
                self._withdraw(name, previous.run)
            self._token = token
            self._busy[name] = token
            self._children[token] = child
            runner = self._runner if runner is None else runner
            try:
                future = self._schedule_locked(
                    name, prompt, budget, token, runner, base
                )
            except BaseException:
                self._children.pop(token, None)
                self._release_locked(name, token)
                self._drop_lease(name, token)
                if resuming:
                    try:
                        child.close()
                    except Exception:  # noqa: BLE001 - the refusal wins
                        pass
                raise
        return job, future

    def _schedule_locked(
        self,
        name: str,
        prompt: str,
        budget: Any,
        token: int,
        runner: Any,
        base: str | None,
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
                    self._awork(name, prompt, budget, token, runner, base),
                    self._loop,
                )
            else:
                future = self._pool.submit(
                    self._work, name, prompt, budget, token, runner, base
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

    def _in_flight(self, name: str, row: JobRow | None) -> bool:
        """Whether a run drives ``name`` now, here or in another helper.
        Not what the job's status says: ``cancel`` marks a job cancelled
        at once, and a runner it cannot interrupt goes on driving the
        child."""
        with self._lock:
            return name in self._busy or self._elsewhere(row, time.time())

    def _send(
        self, task: str, resume: str, *, wait: bool, shaping: "list[str]"
    ) -> "Job | Answer | None":
        """Send ``task`` to the run in flight on ``resume``; ``None`` when
        no run is in flight, and the ask starts one of its own.

        The note goes into the child's inbox first and the ask is
        recorded on the job second, in a change that checks the same run
        is still in flight: a note then always exists by the time anyone
        takes it back, so "not put yet" never reads as "read". When the
        record fails, the note is taken back with ``retire``, and its
        state before says what happened to it: unread, the ask goes to
        whatever is current; read, the run that landed covers it.
        """
        rows = self._ledger.rows()
        name = self._resolve(resume, rows)
        for _ in range(_MINT_TRIES):
            row = rows.get(name)
            if row is None or not self._in_flight(name, row):
                return None
            if row.job.status == "cancelled":
                raise SessionsError(self._cancelled_in_flight(name))
            if row.job.status != "running":
                return None
            if shaping:
                raise SessionsError(
                    f"{name} is still working, so this ask goes into its current "
                    f"run, and {', '.join(shaping)} would shape a new run there "
                    "is none of: leave it out, or ask again once it has answered"
                )
            run = row.run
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

            def record(rows: dict[str, JobRow], read: ReadAnswers) -> Any:
                row = rows.get(name)
                if row is None or row.run != run:
                    return ("landed", None), {}, set()
                if row.job.status == "cancelled":
                    return ("cancelled", None), {}, set()
                if row.job.status == "orphaned":
                    return ("orphaned", None), {}, set()
                if row.job.status != "running":
                    return ("landed", None), {}, set()
                job = replace(
                    row.job,
                    asks=(*row.job.asks, Ask(ask_id, task, "sent", now, run)),
                    touched=now,
                )
                rows[name] = replace(row, job=job)
                return ("sent", job), {}, set()

            with self._lock:
                outcome, job = self._ledger.change(record)
            if outcome == "sent":
                return self._wait_job(name) if wait else job
            before = self._retire(name, [ask_id]).get(ask_id) if inbox else None
            if outcome == "cancelled":
                raise SessionsError(self._cancelled_in_flight(name))
            rows = self._ledger.rows()
            if outcome == "landed" and before in ("delivered", "settled"):
                # The run that just landed read it, and its answer, which
                # the job's answer carries, covers it.
                self._record_read(name, Ask(ask_id, task, "read", now, run))
                return self._wait_job(name) if wait else self._ledger.rows()[name].job
            # Nobody read it (or a run that died did, which answers
            # nothing): ask again, into whatever is current now.
        raise SessionsError(self._still_running(name))

    def _record_read(self, name: str, ask: Ask) -> None:
        """Add ``ask``, which its run read before it landed, to the job
        that run belongs to: still its row's latest run, or one the job
        went on from. Never raises: the answer covers it either way, and
        only the record would be short of it."""
        run = ask.run

        def add(rows: dict[str, JobRow], read: ReadAnswers) -> Any:
            row = rows.get(name)
            if row is not None and (row.run == run or run in row.prior):
                job = replace(row.job, asks=(*row.job.asks, ask))
                rows[name] = replace(row, job=job)
            return None, {}, set()

        try:
            self._ledger.change(add)
        except Exception:  # noqa: BLE001 - the answer covers it either way
            _logger.warning(
                "sessions: could not record an ask to %s", name, exc_info=True
            )

    def _cancelled_in_flight(self, name: str) -> str:
        """Why an ask to a cancelled run that is still stopping is refused."""
        return (
            f"{name} was cancelled, and its run is still stopping: its answer "
            "will be discarded, so there is nothing to send this to. Ask again "
            "once it has stopped (sessions list shows when)"
        )

    def _ending(self, name: str, row: JobRow | None) -> Future | None:
        """The future of this helper's run whose answer ``row`` shows
        landed, while that run has yet to end; ``None`` when there is
        none to wait for.

        A run records its answer and then still tells ``on_answer`` and
        gives up its branch. A wait that ended at the record would hand
        back an answer whose run is still in flight, which a close on
        the loop then refuses. Never for a cancelled or orphaned job: a
        sync runner cannot be stopped, and a wait on one must end with
        the cancel rather than with the runner. Never on a thread of
        this helper's either (``on_answer`` itself, say), which may be
        the very run it would wait on."""
        if row is None or row.job.status not in _LANDED:
            return None
        if getattr(self._worker, "active", False):
            return None
        with self._lock:
            future = self._futures.get(name)
            token = self._future_tokens.get(name)
        if future is None or future.done() or token is None:
            return None
        return future if self._run_id(token) == row.run else None

    def _wait_job(self, name: str) -> Answer:
        """Block until job ``name`` stops running, through every run that
        goes on with it, and return its answer. The ledger is brought up
        to date on every look: a run in another process whose lease
        lapses is reported orphaned only by a reconcile, and nothing
        else may come along to make one. An answer this helper's own run
        landed is returned once that run has ended, ``on_answer``
        included. Seeing a run end is a look like any other, bounded by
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
        The job goes on: its answer is collected, or delivered as a note,
        as if nobody had waited."""
        while True:
            self._reconcile()
            rows = self._ledger.rows()
            row = rows.get(name)
            if row is None or row.job.status != "running":
                future = self._ending(name, row)
                if future is None:
                    return self.result(name)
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
            row = self._ledger.rows().get(name)
            if row is None or row.job.status != "running":
                future = self._ending(name, row)
                if future is None:
                    return self.result(name)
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
                pass  # look again: a shared ledger's poll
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

    def _ask_states(self, name: str, run: str) -> "dict[str, str]":
        """The state of every note sent to run ``run`` of ``name``, by id.
        Empty where there is no inbox, or it cannot be read: every ask is
        then carried, which may repeat one and never loses one."""
        inbox = self._child_inbox(name)
        if inbox is None:
            return {}
        prefix = _ask_id_prefix(run)
        try:
            rows = inbox.store.rows()
        except Exception:  # noqa: BLE001 - carrying is the safe side
            _logger.warning("sessions: could not read %s's inbox", name, exc_info=True)
            return {}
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
        here and in the ledger."""
        with self._lock:
            self._release_locked(name, token)
        self._drop_lease(name, token)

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
        rows = self._ledger.rows()
        resume = self._resolve(resume, rows)
        row = rows.get(resume)
        with self._lock:
            # Whether a run is in flight, which is not what the job's
            # status says: ``cancel`` marks a job cancelled at once and
            # the runner it cannot interrupt goes on driving the child.
            running = resume in self._busy or self._elsewhere(row, time.time())
        if row is None:
            raise SessionsError(self._unknown(resume, rows))
        job = row.job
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
            "child is the branch. Ask afresh (sessions ask), and keep "
            "the next one (sessions keep) if it should outlive the sweep."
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
        base: str | None = None,
    ) -> Answer:
        """The worker body: run, then land. Never raises.

        A job that dies with its thread is a job the caller waits on
        forever, so both halves resolve into an :class:`Answer` — the
        runner's failure as ``failed`` with the exception's text, and a
        failure to land the answer as the answer plus what went wrong.
        """
        extra = self._extra(runner, base)
        try:
            self._retire_strays(name, self._run_id(token))
            try:
                with self._as_worker():
                    out = runner.run(name, task, budget=budget, **extra)
                answer = out if isinstance(out, Answer) else Answer(text=str(out))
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
        base: str | None = None,
    ) -> Answer:
        """:meth:`_work` for an async runner, on the helper's loop: the
        run awaits a slot (``max_workers``), and the landing, which does
        store work, runs on a thread. A cancel stops the run (see
        :meth:`cancel`); its answer is then discarded as any cancelled
        job's is. Never raises."""
        extra = self._extra(runner, base)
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
                assert self._slots is not None
                async with self._slots:
                    out = await runner.run(  # type: ignore[misc]
                        name, task, budget=budget, **extra
                    )
                answer = out if isinstance(out, Answer) else Answer(text=str(out))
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

    def _extra(self, runner: Any, base: str | None) -> dict[str, Any]:
        """The fork point, for a runner whose signature accepts it: an
        embedder's runner written without the parameter gets the call it
        was written for."""
        if not _accepts_forked_at(runner):
            return {}
        return {"forked_at": base}

    def _settle(self, name: str, task: str, answer: Answer, token: int) -> Answer:
        """Land the run's answer and announce it. Never raises: a failure
        to land is the answer plus what went wrong. The thread counts as
        a worker throughout, ``on_answer`` included: a close in flight
        joins it, so a close from the callback must not wait on that."""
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
            self._announce(name, settled, token)
        return settled

    def _announce(self, name: str, answer: Answer, token: int) -> None:
        """Call ``on_answer`` for an answer this run recorded. Not for a
        job cancelled first: its answer was discarded, and that is not
        news. Asked of the run rather than of the job's current answer,
        because a resume between the recording and here has already
        replaced that, and the answer was recorded all the same. Never
        raises, because the job has already resolved."""
        with self._lock:
            if token not in self._recorded:
                return
            self._recorded.discard(token)
        self._tell(name, answer)

    def _tell(self, name: str, answer: Answer) -> None:
        """Call ``on_answer``. Never raises."""
        callback = self.on_answer
        if callback is None:
            return
        try:
            callback(name, answer)
        except Exception:  # noqa: BLE001 - the job is settled either way
            _logger.warning("sessions: on_answer raised for %s", name, exc_info=True)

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
            row = self._ledger.rows().get(name)
            if (
                row is None
                or row.run != self._run_id(token)
                or row.job.status != "running"
            ):
                # Cancelled (discarded, and the branch left exactly as
                # the delegate left it), or no longer this run's to
                # land: _record says which, and records nothing.
                return self._record(name, answer, token)
            base = row.base
            self._commit_remainder(name, child)
            commit = self._landed(child)
            answer = replace(
                answer,
                ref=f"{child.session}@{commit}" if commit else None,
                branch=child.session,
                changed=self._changed(base, child),
                uncommitted=self._uncommitted(child),
                provenance=self._provenance(answer, child, row, commit),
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
        row: JobRow,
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
        job = row.job
        source = self._descends_from(row)
        hop = [source] if source else []
        if commit:
            hop.append(f"{child.session}@{commit}")
        extra: dict[str, Any] = {}
        if job.origin:
            extra["from"] = job.origin[0]
            if not self._holds(job.origin[1], child):
                extra["outside"] = True
        return {
            **answer.provenance,
            "session": child.session,
            "commit": commit,
            "started": job.started,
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

    def _descends_from(self, row: JobRow) -> str | None:
        """The ref a job's answer descends FROM."""
        if row.job.origin is not None:
            # what the ask resolved, not the name read again now: a tag
            # or session made or removed during the run would change it
            return row.source or row.job.origin[1]
        return f"{self._ws.session}@{row.base}" if row.base else None

    def _record(
        self, name: str, answer: Answer, token: int, *, carry: bool = True
    ) -> Answer:
        """Store the answer and close the job out, or carry its unread
        asks into the next run; returns the answer as recorded.

        Cancellation wins: a job the caller stopped caring about does
        not un-cancel because its runner finished a moment later. The
        check and the write are one change to the ledger, which is the
        whole of the race — nothing is written to the child's branch,
        so there is nothing else for a cancel to be too late for.

        So does losing the lease. A run lands its answer only while the
        job's row still names it as the owner: a run that was orphaned
        while it was slow (another helper found its lease lapsed and
        reported the job) lands nothing, and its answer is logged and
        dropped rather than written over that report.

        **Asks.** The runner has returned, so nothing reads the child's
        inbox any more. Every ask sent to this run is read now if its
        note was delivered, and carried otherwise; one recorded after
        that read has a note it did not see, and is carried too. With
        none carried, the answer lands, carrying every prior answer the
        parent has not heard. With some, it is kept as a prior, and the
        carried asks start the next run of the job, under a lease taken
        in the same change. ``carry=False`` (the run could not start)
        leaves unanswered both those and the asks it was carrying, and
        the answer names them.
        """
        run = self._run_id(token)
        now = time.time()
        seen = self._ask_states(name, run)
        states = self._settle_priors(name)

        def land(rows: dict[str, JobRow], read: ReadAnswers) -> Any:
            row = rows.get(name)
            if row is None or row.run != run:
                return ("superseded", answer, ()), {}, set()
            if row.job.status == "cancelled":
                return ("cancelled", answer, ()), {}, set()
            if row.owner != self._owner or row.job.status != "running":
                return ("fenced", answer, ()), {}, set()
            asks, carried, unanswered = _mark_asks(
                row.job.asks, seen, run, next_run if carry else None
            )
            if carried:
                job = replace(row.job, asks=asks)
                rows[name] = replace(
                    row,
                    job=job,
                    run=next_run,
                    owner=self._owner,
                    beat=now,
                    prior=(*row.prior, run),
                )
                return ("carried", answer, (carried, row.base)), {run: answer}, set()
            said = answer
            if unanswered:
                said = replace(answer, text=answer.text + _unanswered_text(unanswered))
            folded, gone = _fold(name, row.prior, states, read, said, asks)
            rows[name] = replace(
                row,
                job=replace(
                    row.job,
                    status=folded.status,
                    ref=folded.ref,
                    finished=now,
                    changed=dict(folded.changed),
                    uncommitted=folded.uncommitted,
                    asks=asks,
                ),
                answered=True,
                uncollected=True,
                owner=None,
                prior=(),
            )
            return ("recorded", folded, row.prior), {run: folded}, gone

        with self._lock:
            next_token = self._token + 1
            next_run = self._run_id(next_token)
            outcome, recorded, carried = self._ledger.change(land)
            if outcome == "recorded":
                # Released with the answer, in the same critical section
                # that records it: a caller that reads a finished status
                # can give the child its next task at once.
                self._release_locked(name, token)
                self._recorded.add(token)
                if self._inbox is not None:
                    # Noted before anyone is woken, so a waiter that
                    # looks at the inbox finds the answer there.
                    self._post(name, run, recorded)
                self._notify_locked()
            elif outcome == "carried":
                # The next run holds the branch from here, as the ledger
                # says it does: no resume or ask can slip in between.
                self._release_locked(name, token)
                self._token = next_token
                self._busy[name] = next_token
                runner, budget = self._run_args.get(token, (self._runner, self._budget))
        if outcome in ("fenced", "superseded"):
            _logger.warning(
                "sessions: %s answered after its run lost the lease (the job was "
                "reported orphaned); the answer is dropped: %r",
                name,
                answer,
            )
        # The run has returned, so nothing reads its notes any more: the
        # ones it read are settled, rather than left delivered for a
        # delivery lease to requeue to whoever reads the inbox next.
        self._retire(name, seen)
        if outcome == "recorded":
            self._withdraw_priors(name, carried, states)
        if outcome == "carried":
            carried, base = carried
            self._retire(name, [ask.id for ask in carried])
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
                # branch, and a lease this helper keeps renewing never
                # lapses into an orphan.
                self._release(name, next_token)
                raise
        return recorded

    def _settle_priors(self, *names: str) -> "dict[str, str] | None":
        """Take back every prior answer of these children whose note is
        still pending, then read the parent's inbox: the states a fold
        decides by. A prior taken back here was never heard, and is
        carried; one a turn got to first is heard, and is not."""
        if self._inbox is None:
            return None
        rows = self._ledger.rows()
        priors = [
            (name, prior)
            for name in names
            if (row := rows.get(name)) is not None
            for prior in row.prior
        ]
        if priors:
            states = self._note_states() or {}
            for name, prior in priors:
                if states.get(_note_id(name, prior)) == "pending":
                    self._withdraw(name, prior)
        return self._note_states()

    def _withdraw_priors(
        self, name: str, prior: "tuple[str, ...]", states: "dict[str, str] | None"
    ) -> None:
        """Take back, again, the notes of priors a fold carried that were
        still pending: a withdrawal that failed before the fold must not
        deliver the answer twice. Never raises."""
        for run in prior:
            if states and states.get(_note_id(name, run)) == "pending":
                self._withdraw(name, run)

    def _start_carried(
        self,
        name: str,
        token: int,
        prompt: str,
        runner: Any,
        budget: Any,
        base: str | None,
    ) -> None:
        """Start run ``token``, which the ledger already names, with the
        asks the last run did not read. One that cannot start lands an
        answer saying so, carrying what the job had; a job cancelled
        meanwhile starts nothing."""
        run = self._run_id(token)
        try:
            child = self._reopen(name)
        except BaseException as exc:  # noqa: BLE001 - the job must resolve
            self._fail_unstarted(name, token, exc)
            return
        failure: BaseException | None = None
        with self._lock:
            row = self._ledger.rows().get(name)
            stale = row is None or row.run != run or row.job.status != "running"
            closed = self._closed
            if not stale and not closed:
                self._children[token] = child
                try:
                    self._schedule_locked(name, prompt, budget, token, runner, base)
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
            self._drop_lease(name, token)
        elif closed:
            self._fail_unstarted(
                name, token, SessionsError("the sessions helper closed first")
            )
        elif failure is not None:
            self._fail_unstarted(name, token, failure)

    def _fail_unstarted(self, name: str, token: int, exc: BaseException) -> None:
        """Land an answer for run ``token``, which could not start: what
        went wrong, after the answers it would have carried, with the
        asks it was to answer left unanswered and named. The branch is
        released however that goes: nothing else frees it, and a lease
        this helper keeps renewing never lapses into an orphan."""
        answer = Answer(
            text=(
                "the follow-ups sent after its last answer could not be "
                f"started: {_error_text(exc)}"
            ),
            status="failed",
            branch=name,
        )
        try:
            recorded = self._record(name, answer, token, carry=False)
            self._announce(name, recorded, token)
        finally:
            self._release(name, token)


def _beat_while_open(
    ref: "weakref.ref[Sessions]", stop: threading.Event, every: float
) -> None:
    """A shared ledger's heartbeat: renew the helper's leases every
    ``every`` seconds until it closes, or nobody holds it any more. It
    holds the helper weakly, so a helper dropped without a close is
    not kept alive by its own heartbeat."""
    while not stop.wait(every):
        helper = ref()
        if helper is None:
            return
        try:
            helper._renew_leases()
        except Exception:  # noqa: BLE001 - the next beat tries again
            _logger.warning("sessions: a lease renewal failed", exc_info=True)
        del helper


def _orphan_answer(name: str, row: JobRow, unanswered: "Iterable[Ask]" = ()) -> Answer:
    """What the parent reads for a run whose lease lapsed."""
    return Answer(
        text=(
            f"{name} stopped without answering: the process running it ended, "
            "or stopped renewing its hold on the job, before it finished. Its "
            "branch holds whatever it did by then." + _unanswered_text(list(unanswered))
        ),
        status="failed",
        branch=name,
        provenance={"orphaned": True, "started": row.job.started},
    )


def _unexpire(
    before: "dict[str, JobRow]", rows: "dict[str, JobRow]", read: ReadAnswers
) -> Any:
    """Put rows a sweep marked back as they were, for a sweep whose
    delete failed."""
    for name, old in before.items():
        row = rows.get(name)
        if row is not None and row.run == old.run and row.job.status == "expired":
            rows[name] = old
    return None, {}, set()


def _restore_row(
    name: str,
    run: str,
    previous: "JobRow | None",
    rows: "dict[str, JobRow]",
    read: ReadAnswers,
) -> Any:
    """Put back the row a resume replaced, for a resume whose child
    could not be opened: only while the resume's run is still the row's."""
    row = rows.get(name)
    if row is not None and row.run == run:
        if previous is None:
            del rows[name]
        else:
            rows[name] = previous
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


def _note_id(name: str, run: str) -> str:
    """The inbox note id for run ``run``'s answer: one note per run,
    however many times it is put. Readable when it fits an inbox id; a
    digest of the two when the child's name is too long for that, so
    every valid name gets a note."""
    readable = f"answer:{name}:{run}"
    if len(readable) <= MAX_ID_LENGTH:
        return readable
    digest = hashlib.sha256(f"{name}\0{run}".encode()).hexdigest()[:40]
    return f"answer:{digest}"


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


def _leave_unanswered(
    asks: "tuple[Ask, ...]", run: str
) -> "tuple[tuple[Ask, ...], list[Ask]]":
    """Every ask run ``run`` was to answer, left unanswered: the run was
    cancelled, or orphaned. Returns the asks and the ones newly left."""
    marked: list[Ask] = []
    left: list[Ask] = []
    for ask in asks:
        if ask.state == "sent" or (ask.state == "carried" and ask.run == run):
            ask = replace(ask, state="unanswered")
            left.append(ask)
        marked.append(ask)
    return tuple(marked), left


def _fold(
    name: str,
    prior: "tuple[str, ...]",
    states: "dict[str, str] | None",
    read: ReadAnswers,
    answer: Answer,
    asks: "tuple[Ask, ...]" = (),
) -> "tuple[Answer, set[str]]":
    """``answer``, carrying every prior answer the parent has not heard;
    and the prior runs, whose answers are dropped now.

    A prior is heard once its note was delivered: the parent's model read
    it while the job went on, and it is not carried again. One with no
    note, or one taken back (withdrawn), is carried, oldest first. The
    text, artifacts and the earlier statuses come from every carried
    answer; everything else (status, ref, changed paths, which a merge
    base already measures across every run) from the latest."""
    carried = _unheard_priors(name, prior, states, read)
    provenance = dict(answer.provenance)
    if asks:
        provenance["asks"] = [{"task": a.task, "state": a.state} for a in asks]
    if not carried:
        return replace(answer, provenance=provenance), set(prior)
    parts: list[str] = []
    for earlier in carried:
        if earlier.status != "answered":
            parts.append(f"[an earlier run, which ended {earlier.status}:]")
        parts.append(earlier.text.rstrip())
        parts.append("[and then, asked again before that answer was read:]")
    parts.append(answer.text)
    artifacts = list(dict.fromkeys(a for earlier in carried for a in earlier.artifacts))
    artifacts += [a for a in answer.artifacts if a not in artifacts]
    provenance["earlier"] = [
        {"status": earlier.status, "ref": earlier.ref} for earlier in carried
    ]
    folded = replace(
        answer,
        text="\n\n".join(parts),
        artifacts=tuple(artifacts),
        provenance=provenance,
    )
    return folded, set(prior)


def _unheard_priors(
    name: str,
    prior: "tuple[str, ...]",
    states: "dict[str, str] | None",
    read: ReadAnswers,
) -> "list[Answer]":
    """The prior answers the parent has not heard, oldest first: those
    whose note was never delivered (none, or taken back)."""
    found = read(prior) if prior else {}
    return [
        found[run]
        for run in prior
        if run in found
        and (
            states is None
            or states.get(_note_id(name, run)) not in ("delivered", "settled")
        )
    ]


def _kept_on_cancel(
    carried: "list[Answer]", asks: "tuple[Ask, ...]", unanswered: "list[Ask]"
) -> Answer:
    """What a cancelled job keeps of the answers it had not delivered:
    their text, then what the cancel left unanswered."""
    latest = carried[-1]
    parts: list[str] = []
    for n, earlier in enumerate(carried):
        if n:
            parts.append("[and then, asked again before that answer was read:]")
        if earlier.status != "answered":
            parts.append(f"[an earlier run, which ended {earlier.status}:]")
        parts.append(earlier.text.rstrip())
    parts.append(
        "[then cancelled, before it answered what it was asked next]"
        + _unanswered_text(unanswered)
    )
    artifacts = list(dict.fromkeys(a for e in carried for a in e.artifacts))
    provenance = dict(latest.provenance)
    provenance["asks"] = [{"task": a.task, "state": a.state} for a in asks]
    provenance["earlier"] = [{"status": e.status, "ref": e.ref} for e in carried]
    return replace(
        latest,
        text="\n\n".join(parts),
        artifacts=tuple(artifacts),
        provenance=provenance,
    )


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


def _unanswered_text(asks: "list[Ask]") -> str:
    """The asks left unanswered, as a parent reads them."""
    if not asks:
        return ""
    listed = "\n".join(f"{n}. {ask.task}" for n, ask in enumerate(asks, 1))
    return (
        "\n\nThese follow-ups you sent it were left unanswered; ask again "
        f"if they still matter:\n{listed}"
    )


def _drop_runs(runs: "set[str]", rows: "dict[str, JobRow]", read: ReadAnswers) -> Any:
    """Remove the answers of runs no row names any more."""
    return None, {}, {r for r in runs if all(row.run != r for row in rows.values())}


def _drop_answers(
    names: "list[str]", rows: "dict[str, JobRow]", read: ReadAnswers
) -> Any:
    """Drop the answers of rows a sweep expired: their branches are gone."""
    gone: set[str] = set()
    for name in names:
        row = rows.get(name)
        if row is not None and row.job.status == "expired" and row.answered:
            gone.add(row.run)
            rows[name] = replace(row, answered=False)
    return None, {}, gone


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
    the delegate waiting, not its answer. While delegates are still
    running it waits for one to answer, looking at the inbox every
    ``poll`` seconds, since a note from the delegate's caller counts too;
    then it wakes the delegate to read what came.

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

    policy = Wake(max_wakes, refill=False)
    reply = run_turn(prompt)
    wakes = 0
    while True:
        ready = sessions.wait(timeout=0) if sessions is not None else []
        decision = policy.next(inbox, answers_waiting=bool(ready))
        if isinstance(decision, (Message, Woken)):
            reply = run_turn(None)
            wakes += 1
            continue
        outstanding = sessions.outstanding() if sessions is not None else []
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


def _nap(sessions: "Sessions", inbox: "Inbox | None", poll: float) -> None:
    """Wait up to ``poll`` seconds for news: an answer, while a delegate
    runs; otherwise a note (what is outstanding is then an answer a turn
    elsewhere is reading)."""
    if any(job.status == "running" for job in sessions.list()):
        sessions.wait(timeout=poll)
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

    policy = Wake(max_wakes, refill=False)
    reply = await run_turn(prompt)
    wakes = 0
    while True:
        ready = sessions.wait(timeout=0) if sessions is not None else []
        decision = policy.next(inbox, answers_waiting=bool(ready))
        if isinstance(decision, (Message, Woken)):
            reply = await run_turn(None)
            wakes += 1
            continue
        outstanding = sessions.outstanding() if sessions is not None else []
        if isinstance(decision, Spent):
            return _spent(reply, wakes, outstanding, inbox)
        if not outstanding:
            return Settled(reply, wakes)
        assert sessions is not None
        if policy.left == 0 or sessions.closed:
            return _spent(reply, wakes, outstanding, inbox)
        if any(job.status == "running" for job in sessions.list()):
            await sessions.await_ready(timeout=poll)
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
        notes=len(inbox.pending()) if inbox is not None else 0,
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


def render_sent(job: Job, task: str, *, wakes: bool = False) -> str:
    """What a caller reads once an ask has gone to a delegate it already
    has: the same either way, since which run answers is the helper's
    business, not the caller's. ``wakes``: the harness starts a turn for
    the answer's note, so the caller is told to end its turn rather than
    wait (:data:`~nontainer.inbox.WAKE_HINT`)."""
    return (
        f"sent to {job.name}: {_summary(task)}\n"
        "a delegate still working reads it at its next tool result; otherwise "
        "it starts the next run. Either way its answer covers it, and "
        f"`sessions result {job.name}` collects that once it lands." + _wake(wakes)
    )


def render_job(job: Job, *, wakes: bool = False) -> str:
    """The line a caller reads when a delegate is sent off; ``wakes`` as
    for :func:`render_sent`."""
    where = f", forked from {job.origin[0]}" if job.origin else ""
    return (
        f"delegated to {job.name}{where}: {_summary(job.task)}\n"
        "the answer arrives on a later turn; `sessions list` shows progress "
        f"and `sessions result {job.name}` collects it." + _wake(wakes)
    )


def render_unwaited(
    job: Job, task: str, why: str, *, sent: bool, noted: bool, wakes: bool = False
) -> str:
    """What a caller reads when it stopped waiting for a delegate before
    the answer: what the ask did, as it reads without a wait, and why
    the wait ended (``why`` goes on from "stopped waiting for it"). The
    delegate goes on working either way. ``wakes`` as for
    :func:`render_sent`, where the answer comes as a note (``noted``)."""
    head = (render_sent(job, task) if sent else render_job(job)).splitlines()[0]
    then = (
        "its answer arrives as a note when it lands"
        if noted
        else f"`sessions result {job.name}` collects its answer once it lands"
    )
    return (
        f"{head}\n[stopped waiting for it {why}. {job.name} goes on working, "
        f"and {then}: don't assume what it says.{_wake(wakes and noted)}]"
    )


def render_jobs(jobs: "list[Job]") -> str:
    """Every job this session has, one per line."""
    if not jobs:
        return (
            "no delegated jobs yet. `sessions ask` with a task forks this "
            "session and puts an agent on it."
        )
    lines = [f"{len(jobs)} job(s):"]
    for job in jobs:
        line = f"  {job.name}  {job.status}  {_summary(job.task)}"
        if job.asks:
            line += f" [+{len(job.asks)} follow-up(s)]"
        if job.status == "running":
            line += "  (no answer yet)"
        elif job.status == "cancelled":
            line += (
                f"  (earlier answer kept; sessions result {job.name})"
                if job.answer_kept
                else "  (answer discarded)"
            )
        elif job.status == "expired":
            # Pointing at `sessions result` here would name a verb that
            # refuses: the answer went with the branch.
            line += "  (branch swept; sessions ask to run it again)"
        elif job.status == "orphaned":
            line += f"  (its run stopped; sessions resume {job.name} to go on)"
        else:
            paths = sum(len(v) for v in job.changed.values())
            line += f"  ({paths} path(s); sessions result {job.name})"
            if job.uncommitted:
                line += " [left work uncommitted]"
        if job.origin:
            line += f" [from {job.origin[0]}]"
        if job.kept:
            line += " [kept]"
        lines.append(line)
    return "\n".join(lines)


def answer_notes(helper: Any, inbox: Inbox) -> list[Note]:
    """Every delegate answer that has landed since the last collection,
    as notes being delivered (``inbox.deliver_now``), in landing order.

    Nothing, for a helper built with an inbox (``Sessions(...,
    inbox=)``): its answers are put there as notes the moment they land,
    and draining the inbox delivers them.

    ``helper`` is the session's :class:`Sessions` (anything with its
    ``take()``). A delegate's answer is framed as the mechanism rather
    than the principal, because that is what it is: prose another model
    wrote, evidence rather than instruction. Taking it here, at a tool
    result, is what makes an answer arrive mid-turn at all; the
    ``sessions`` tool's ``result`` action still reads answers on demand,
    and neither hands over the same answer twice. Recorded as delivered,
    the notes are settled with the turn or put back by a requeue, like
    any other.

    A turn takes this as a source: ``ws.turn(..., sources=[lambda inbox:
    answer_notes(helper, inbox)])``.
    """
    if getattr(helper, "inbox", None) is not None:
        return []
    return [
        inbox.deliver_now(
            render_answer(answer),
            kind="mechanism",
            label=f"delegate {name}",
            job=name,
            answer=answer,
        )
        for name, answer in helper.take()
    ]


def render_answer(answer: Answer) -> str:
    """The delegate's reply, then what it changed, then the terminal
    verb that brings the work back.

    The changed paths come after the prose and before the next step
    because that is the order the decision is made in: what it says,
    what it touched, what to do about it. Nothing is merged here — the
    parent decides, in the terminal.
    """
    name = answer.branch or "the delegate"
    if answer.provenance.get("orphaned"):
        # No run finished, so nothing was landed or described: the
        # branch is as the run left it, and resuming continues it.
        return (
            f"{answer.text.rstrip()}\n\n-- {name} orphaned\n"
            f"next: ws-git diff {name} --stat (what it got done), then "
            f'sessions ask with resume="{name}" to have it carry on, or '
            "ask afresh"
        )
    seed = answer.changed.get("seed", ())
    elsewhere = answer.changed.get("elsewhere", ())
    lines = [answer.text.rstrip(), "", f"-- {name} {answer.status} at {answer.ref}"]
    if not seed and not elsewhere:
        lines.append("it changed no files; its answer is the whole result.")
        return "\n".join(lines)
    if seed:
        lines.append(f"changed, in what you sent it to do: {', '.join(seed)}")
    if elsewhere:
        lines.append(f"changed, elsewhere: {', '.join(elsewhere)}")
    if answer.uncommitted:
        # Say what will happen, not what would be nice: the delegate
        # committed some of this and wrote past it, and a merge refuses
        # a source in that state rather than bringing back a version it
        # has moved on from.
        lines.append(
            f"{name} left work uncommitted, so what it committed is not "
            f"everything it did; ws-git merge will refuse it — take paths "
            f"with ws-git checkout {name} -- <paths>, or ask again."
        )
    elif answer.provenance.get("outside"):
        # Forked from a state this session never held: a merge brings
        # that state's files along with the delegate's work, which is
        # rarely what an asker means by taking the answer.
        source = answer.provenance.get("from", "another session")
        lines.append(
            f"next, in the terminal: ws-git diff {name} --stat (what it "
            f"touched), then ws-git diff {name} -- <paths> (read it) | "
            f"ws-git checkout {name} -- <paths> (take it). It began at "
            f"{source}, which your history does not hold: ws-git merge "
            f"{name} would bring {source}'s files too"
        )
    else:
        lines.append(
            # The summary first: a delegate's whole diff, or several
            # of them in one call, is cut off long before it is read.
            f"next, in the terminal: ws-git diff {name} --stat (what it "
            f"touched), then ws-git diff {name} -- <paths> (read it) | "
            f"ws-git merge {name} (take all of it) | "
            f"ws-git checkout {name} -- <paths> (take some)"
        )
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
) -> str:
    """Dispatch one ``sessions`` tool call and render its result.

    Every refusal comes back as text rather than an exception: a tool
    result is what the model reads, and "no job named x" is something
    it can act on where a traceback is not. The one refusal that is not
    a failure — the delegate has not answered yet — says so in those
    words.

    ``stop`` lets an ask with ``wait`` give the turn back before the
    answer: it is asked while the ask waits, and a reason it returns
    (words that go on from "stopped waiting for it", such as "after
    41 s: the run was cancelled") ends the wait. The delegate goes on,
    and its answer is collected, or delivered as a note, as if the ask
    had not waited.

    ``wakes`` tells the caller to end its turn rather than wait for a
    delegate's answer that comes as a note, for a harness that starts a
    turn for one (:data:`~nontainer.inbox.WAKE_HINT`).
    """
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
            )
            if isinstance(out, Answer):
                return render_answer(out)
            noted = wakes and sessions.inbox is not None
            if wait and stop is not None:
                return _waited(
                    sessions, out, task, stop, sent=bool(resume), wakes=noted
                )
            if resume:
                return render_sent(out, task, wakes=noted)
            return render_job(out, wakes=noted)
        if action == "list":
            return render_jobs(sessions.list())
        if action in ("result", "cancel", "keep"):
            if not name.strip():
                return f"sessions {action} needs a name (`sessions list` has them)."
            if action == "result":
                return render_answer(sessions.result(name))
            # The job's own name, not the one typed: a short name finds
            # its child, and the verbs these lines suggest take the whole
            # branch name (ws-git knows no short one).
            if action == "cancel":
                job = sessions.cancel(name)
                if job.status != "cancelled":
                    return (
                        f"{job.name} had already finished ({job.status}); "
                        "nothing to stop."
                    )
                if job.answer_kept:
                    # It kept answers you had not read: collected here, so
                    # they reach you once, in this result.
                    try:
                        kept = sessions.result(job.name)
                    except SessionsError:
                        kept = None
                    if kept is not None:
                        return (
                            f"{job.name} cancelled. It had answered before, and "
                            "you had not read that yet:\n\n" + render_answer(kept)
                        )
                unanswered = [a for a in job.asks if a.state == "unanswered"]
                return (
                    f"{job.name} cancelled: its answer will be discarded. A "
                    "delegate already working cannot be interrupted, and its "
                    f"branch is left as it is (ws-git diff {job.name})."
                    + _unanswered_text(unanswered)
                )
            job = sessions.keep(name)
            return (
                f"{job.name} kept: the retention sweep will leave its branch "
                "alone from now on."
            )
        return (
            f"unknown action {action!r} — sessions takes ask, list, result, "
            "cancel or keep. A delegate you already have gets its next task "
            'with action="ask", resume="<name>".'
        )
    except JobRunning as e:
        return str(e)
    except (SessionsError, ValueError, WorkspaceError) as e:
        return f"sessions {action} failed: {e}"


def _waited(
    sessions: Sessions,
    job: Job,
    task: str,
    stop: "Callable[[], str | None]",
    *,
    sent: bool,
    wakes: bool = False,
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
            return render_sent(job, task, wakes=wakes)
        return render_job(job, wakes=wakes)
    why: list[str] = []

    def look() -> bool:
        reason = stop()
        if reason:
            why.append(reason)
        return bool(reason)

    answer = sessions._wait_until(job.name, look)
    if answer is not None:
        return render_answer(answer)
    return render_unwaited(
        job, task, why[0], sent=sent, noted=sessions.inbox is not None, wakes=wakes
    )
