"""The calls a session's tools run, as every process on its store sees them.

A :class:`CallTable` keeps one row per ``terminal``, ``run_python`` and
``test_app`` call a :class:`~nontainer.adapters.tools.Toolset` runs,
and per run of a delegate (:class:`~nontainer.sessions.Sessions`): its id (``t1``, ``t2`` and on),
the tool, the start of the command, when it started and ended, what
became of it, and the output the agent read (for a delegate's run, its
answer). Beside the rows it keeps a record of each delegate's child
session (:class:`Child`). It is what the
``ws-ps`` verb reads, and what a host's stop button calls:
:meth:`CallTable.kill` stops a running call, and a call running on a
fork (``Toolset(calls="fork")``) is then not landed, so nothing it
wrote reaches the session. A killed wait for a delegate ends, and the
delegate goes on. A loop that runs calls of its own records them with
:meth:`CallTable.start`.

Where the rows live is a :class:`CallStore`. In memory
(:class:`MemoryCallStore`, the default, ``CallTable()``) they last as
long as the table. In the store's kvgit backend
(:class:`KvCallStore`, opened with ``store.calls(session)``) they
outlive the process, and every process opening the session sees the
same calls: another process lists them, waits for one and reads its
output, and its :meth:`~CallTable.kill` is a request that the process
running the call carries out.

**Leases.** A running call's row names its ``owner`` (the table
running it) and
carries a ``beat`` the owner renews while the call runs. A shared table
that reconciles (:meth:`CallTable.reconcile`) and finds a call whose
beat is older than ``orphan_after`` marks it ``lost`` and, with an
inbox, tells the session's agent in a note that names the scratch
session holding the call's work. Reading the table never does:
:meth:`~CallTable.calls`, :meth:`~CallTable.get` and
:meth:`~CallTable.output` change nothing, so a listing from any process
is only a listing. A table reconciles when it starts a call, kills or
waits for one, sweeps, and on its watcher's beat while it runs calls;
a host reconciles on its own when it wants news of calls nobody here
is running (opening a session after a restart, say). The owner is a
fencing token: a forked call lands only while its row is still running
and still names its owner, so a call that was merely slow (its process
paused past the lease) lands nothing over the loss.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
import weakref
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from ._kvdoc import KvDocument, MemoryDocument, compact_json, drop_prefixes
from .errors import BranchExpired, NotSupportedError, ScopeClosed, SessionsError

if TYPE_CHECKING:
    from .inbox import Inbox
    from .protocol import Answer, Ask
    from .runtime import Runtime
    from .store import Ref, Store
    from .workspace import Workspace

__all__ = [
    "Call",
    "CallRows",
    "CallState",
    "CallStore",
    "CallTable",
    "Child",
    "KvCallStore",
    "LiveCall",
    "MemoryCallStore",
    "note_id",
]

_logger = logging.getLogger(__name__)

#: The prefix a shared call table's keys sit under in its key-value
#: store, beside the store's own keys and outside every branch.
KEY_PREFIX = "__nontainer_calls__/"

#: How often, in seconds, a table renews the leases of the calls it
#: runs.
BEAT_EVERY = 30.0

#: How long, in seconds, a lease lasts without a beat before its call
#: counts as lost.
ORPHAN_AFTER = 300.0

#: How often, in seconds, a table running calls on a shared store looks
#: for kill requests from other processes, and re-interrupts a killed
#: call that has not stopped yet.
POLL_EVERY = 0.5

#: How many runs named late a table remembers, by turn attempt: a
#: workspace has one turn open at a time.
BOUND_RUNS = 8

#: How many finished calls a table keeps: those that finished last.
#: Running calls, and calls whose work is held on a scratch session, are
#: kept besides.
KEEP = 100

#: Character budget for ordinary call output and delegate previews.
MAX_OUTPUT = 256 * 1024

#: The most of a command a call's summary keeps, in characters.
MAX_SUMMARY = 80


def note_id(call_id: str, owner: str) -> str:
    """The id of the one note that tells of call ``call_id`` (run by the
    table ``owner`` names): its end, for a detached call, or its loss.
    The two share it, so whichever is put first stands
    (``Inbox.put(if_absent=True)``) and the agent hears of a call once.
    The owner is in it because a memory table numbers its calls from
    ``t1`` again in the next process, while a shared inbox remembers a
    settled note's id for days."""
    return f"call-{call_id}.{owner}"


CallState = Literal[
    "running", "done", "held", "killed", "failed", "lost", "skipped", "waiting"
]
"""What became of a call:

- ``running``: it has not ended;
- ``done``: it ended, and its change (if any) is on the session;
- ``held``: it ended on a fork, and its change no longer applied to the
  session, so it is held on the scratch session :attr:`Call.fork` names;
- ``killed``: :meth:`CallTable.kill` stopped it; a forked call's change
  was dropped;
- ``failed``: running it raised, so it returned no result;
- ``lost``: the process running it ended, or stopped renewing its lease,
  before it did.
- ``skipped``: a scheduled occurrence was settled without starting;
- ``waiting``: a one-shot is waiting to be unpaused before it expires.
"""


@dataclass(frozen=True)
class Call:
    """One call in a :class:`CallTable`: plain data."""

    id: str
    """``t1``, ``t2`` and on, unique within the session."""

    tool: str
    """The tool that ran it: ``terminal``, ``run_python``, ``test_app``
    or ``sessions`` (a delegate's run)."""

    summary: str
    """The start of the command or code: its first line, cut short."""

    state: CallState
    """What became of it: one of :data:`CallState`."""

    started: float
    """When it started, unix epoch seconds."""

    finished: float | None = None
    """When it ended, or when it was found lost; ``None`` while it runs."""

    error: bool = False
    """Whether its result was an error (a command's non-zero exit, a
    raised exception, a change not applied)."""

    commit: str | None = None
    """The commit its change landed as, for a forked call that landed one."""

    fork: str | None = None
    """The scratch session it runs on (forked calls), and, once it is
    ``held`` or ``lost``, the one holding its work, until a
    :meth:`CallTable.sweep` deletes it."""

    owner: str = ""
    """The table that runs it, or ran it."""

    beat: float = 0.0
    """When its owner last renewed its lease, unix epoch seconds."""

    kill_requested: bool = False
    """Whether a kill was asked for while it ran."""

    landing: bool = False
    """Whether its owner claimed the landing of its change (a forked call
    at its end): from then on a kill is too late, and a loss found
    afterwards can't say whether the change landed."""

    detached: bool = False
    """Whether the call came back to the agent as a stand-in while it
    ran, so that the agent hears how it ended in a note. Set as it comes
    back: a row that is running and detached runs on in the background."""

    noted: bool = False
    """Whether the session's agent was told how the call ended in a
    note: a ``detached`` call's end, a ``lost`` call's loss, or a
    delegate's run ending. A call's note is put before its row ends; a
    delegate run's after, so a run that reads finished may not be
    noted yet."""

    heard: bool = False
    """Whether that note has left the inbox's queue for good: settled by
    the end of a turn that read it, or taken back. Until a reconcile
    finds it so, a table with an inbox keeps the row, so unsaying its
    turn (:meth:`CallTable.unsay`) can still find the note and take it
    back."""

    scope: str | None = None
    """The turn attempt it started in
    (:attr:`Turn.scope <nontainer.turns.Turn.scope>`), which
    :meth:`CallTable.cancel` selects by; ``None`` for a call started
    outside any turn."""

    run: str | None = None
    """The run of the turn it started in, which :meth:`CallTable.unsay`
    selects by; ``None`` outside a turn, or until the turn's loop names
    its run."""

    quiet: bool = False
    """Whether the agent is never to be told of it: unsaying its turn
    (:meth:`CallTable.unsay`) withdrew any note about it, and no note
    about it is put afterwards. Also set for scheduled delegates (the
    fire delivers their answers) and opt-in ``nothing`` replies."""

    child: str | None = None
    """For a delegate's run (tool ``sessions``): the child session it
    drives, whose record is :attr:`CallRows.children`'s; ``None`` for
    every other call."""

    child_run: str | None = None
    """For a delegate's run: the run's own id, unique across processes,
    which an answer lands under only while the row still names it."""

    task: str = ""
    """For a delegate's run: what it was asked, verbatim."""

    asks: tuple[Ask, ...] = ()
    """For a delegate's run: the follow-ups sent to it while it ran,
    and those the last run never read that it was started to answer
    (``carried`` into it), each with what became of it."""

    answered: str | None = None
    """For a delegate's run that answered: how the answer resolved
    (``answered``, ``declined``, ``capped`` or ``failed``). The answer
    itself is the row's output."""

    ref: str | None = None
    """For a delegate's run that answered: ``session@commit`` the answer
    came from."""

    changed: dict[str, tuple[str, ...]] = field(default_factory=dict)
    """For a delegate's run that answered: the paths the child changed,
    grouped as :attr:`Job.changed <nontainer.Job.changed>` groups them."""

    uncommitted: bool = False
    """For a delegate's run that answered: whether it left work its own
    ws-git head does not hold."""

    fire: dict[str, Any] | None = None
    """A scheduled occurrence's durable execution and notification data."""

    recorded: bool = False
    """Whether the schedule registry has recorded this fire's result."""

    @property
    def running(self) -> bool:
        return self.state == "running"

    def encode(self) -> dict[str, Any]:
        data = asdict(self)
        if self.fire is None:
            del data["fire"]
            del data["recorded"]
        data["asks"] = [asdict(ask) for ask in self.asks]
        data["changed"] = {k: list(v) for k, v in self.changed.items()}
        return data

    @classmethod
    def decode(cls, data: dict[str, Any]) -> Call:
        from .protocol import Ask

        data = dict(data)
        data["asks"] = tuple(Ask(**ask) for ask in data.get("asks", ()))
        data["changed"] = {k: tuple(v) for k, v in data.get("changed", {}).items()}
        return cls(**data)


@dataclass(frozen=True)
class Child:
    """A delegate's child session, as the table that runs its delegate's
    runs keeps it: what belongs to the child rather than to one run of
    it. Plain data, which :class:`~nontainer.sessions.Sessions` gives
    meaning to."""

    name: str
    """The child session: ``parent.sleepy-otter``."""

    base: str | None = None
    """The commit the child was forked from: the merge base for its
    work."""

    source: str | None = None
    """The ref the child's answers descend from, for a child forked
    somewhere other than the asking session."""

    origin: tuple[str, str] | None = None
    """Where the child was forked from when that was not the asking
    session: the fork point as spelled, and the commit it resolved to."""

    pinned: bool = False
    """Whether a sweep spares the child's branch until this is taken
    back."""

    touched: float = 0.0
    """When the child was last asked something, or pinned or unpinned,
    unix epoch seconds: with the end of its last run, where its idle
    time counts from."""

    expired: bool = False
    """Whether a sweep took the child's branch. The record stays, so a
    later resume is told so."""

    run: str | None = None
    """The turn's run that asked for the child (:attr:`Call.run`), or
    that resumed it once it was unsaid; ``None`` for one asked outside a
    turn. :meth:`CallTable.unsay` of that run unsays it."""

    scope: str | None = None
    """The turn attempt that asked for the child (:attr:`Call.scope`),
    so a run the turn's loop names only later is recorded as
    :attr:`run` then, as it is on the attempt's rows."""

    unsaid: bool = False
    """Whether an edit cut the run that asked for the child
    (:attr:`run`): the agent never asked for it, as far as it knows, so
    it is not listed. A resume says it again."""

    fire: str | None = None
    """Occurrence that owns this child and its retention, separate from its fork point."""

    def encode(self) -> dict[str, Any]:
        data = asdict(self)
        if self.fire is None:
            del data["fire"]
        data["origin"] = None if self.origin is None else list(self.origin)
        return data

    @classmethod
    def decode(cls, data: dict[str, Any]) -> Child:
        data = dict(data)
        origin = data.get("origin")
        data["origin"] = None if origin is None else (origin[0], origin[1])
        return cls(**data)


@dataclass
class CallRows:
    """What a :class:`CallStore` holds besides outputs: every call by id,
    oldest first, and the number the next call takes."""

    next: int = 1
    calls: dict[str, Call] = field(default_factory=dict)
    closed: dict[str, float] = field(default_factory=dict)
    """The scopes :meth:`CallTable.cancel` closed, with when."""
    children: dict[str, Child] = field(default_factory=dict)
    """Every delegate's child session by name, kept until the table
    goes: :class:`Child`."""

    fire_claims: dict[str, float] = field(default_factory=dict)
    """Settled occurrence ids with their deduplication expiry."""

    failure_notices: dict[str, tuple[float, str]] = field(default_factory=dict)
    """Last automatic failure notice per recurring job (due, fingerprint)."""

    def runs(self, child: str) -> list[Call]:
        """Child ``child``'s runs the table still holds, oldest first."""
        return sorted(
            (call for call in self.calls.values() if call.child == child),
            key=_number,
        )

    def latest(self, child: str) -> Call | None:
        """Child ``child``'s latest run, or ``None`` when no row names it."""
        found: Call | None = None
        for call in self.calls.values():
            if call.child == child and (
                found is None or _number(call) > _number(found)
            ):
                found = call
        return found


@runtime_checkable
class CallStore(Protocol):
    """Where a :class:`CallTable` keeps its rows and the calls' outputs.

    ``change(decide)`` runs ``decide(rows, read)`` on a copy of the rows
    and keeps the result atomically, ``read(ids)`` reading outputs from
    inside the change; ``decide`` returns ``(result, outputs added by
    id, ids whose outputs are removed)`` and may run more than once.
    ``shared`` says whether other processes see the same rows.
    """

    shared: bool

    def rows(self) -> CallRows: ...

    def outputs(self, ids: Iterable[str]) -> dict[str, str]: ...

    def change(self, decide: Callable[..., Any]) -> Any: ...


def _copy_rows(rows: CallRows) -> CallRows:
    return CallRows(
        rows.next,
        dict(rows.calls),
        dict(rows.closed),
        dict(rows.children),
        dict(rows.fire_claims),
        dict(rows.failure_notices),
    )


def _number(call: Call) -> int:
    """A row's place in the order calls started: ``t12`` is 12."""
    return int(call.id[1:])


class MemoryCallStore:
    """A :class:`CallStore` in this process: rows that last as long as
    it does, seen by no other."""

    shared = False

    def __init__(self) -> None:
        self._doc: MemoryDocument[CallRows, str] = MemoryDocument(
            CallRows(), _copy_rows
        )

    def rows(self) -> CallRows:
        return self._doc.state()

    def outputs(self, ids: Iterable[str]) -> dict[str, str]:
        return self._doc.bodies(ids)

    def change(self, decide: Callable[..., Any]) -> Any:
        return self._doc.change(decide)


class KvCallStore:
    """A :class:`CallStore` in a kvgit key-value store, which every
    process opening the same store and session shares.

    Two kinds of key under ``KEY_PREFIX + session + "/"``: ``state``,
    one JSON value holding rows and compact fire claims, and ``out/<id>``,
    each call's output. Every change is a compare-and-swap on
    ``state``, atomic across threads, processes and hosts.
    """

    shared = True

    def __init__(self, kv: Any, session: str) -> None:
        if not isinstance(session, str) or not session:
            raise ValueError("a shared call table needs a session name")
        self.session = session
        self._doc: KvDocument[CallRows, str] = KvDocument(
            kv,
            f"{KEY_PREFIX}{session}/",
            body_dir="out/",
            empty=CallRows,
            encode=_encode_rows,
            decode=_decode_rows,
            dump=lambda text: text.encode(),
            load=lambda raw: raw.decode(),
            what="call table",
        )

    def rows(self) -> CallRows:
        return self._doc.state()

    def outputs(self, ids: Iterable[str]) -> dict[str, str]:
        return self._doc.bodies(ids)

    def change(self, decide: Callable[..., Any]) -> Any:
        return self._doc.change(decide)


def _shared_call_state_key(session: str) -> str:
    return f"{KEY_PREFIX}{session}/state"


def _encode_rows(rows: CallRows) -> bytes:
    calls = [c.encode() for c in rows.calls.values()]
    children = [c.encode() for c in rows.children.values()]
    return compact_json(
        {
            "next": rows.next,
            "calls": calls,
            "closed": rows.closed,
            "children": children,
            "fire_claims": rows.fire_claims,
            "failure_notices": rows.failure_notices,
        }
    )


def _decode_rows(raw: bytes) -> CallRows:
    data = json.loads(raw)
    calls = (Call.decode(c) for c in data["calls"])
    children = (Child.decode(c) for c in data.get("children", ()))
    return CallRows(
        data["next"],
        {c.id: c for c in calls},
        data.get("closed", {}),
        {c.name: c for c in children},
        data.get("fire_claims", {}),
        {name: tuple(pair) for name, pair in data.get("failure_notices", {}).items()},
    )


def encode_answer(answer: Answer, *, full: bool = False) -> str:
    """Encode a delegate preview, or the lossless body stored outside the rows."""
    from .conformance.codec import dump

    text = json.dumps(dump(answer), separators=(",", ":"))
    if full:
        return text
    over = len(text) - MAX_OUTPUT
    if over <= 0:
        return text
    marker = f"\n[Preview shortened. Read the full reply with result for {answer.branch or 'the delegate'}.]"
    keep = max(0, len(answer.text) - over - len(marker) - 64)
    cut = replace(answer, text=answer.text[:keep] + marker)
    # Changed paths alone can exceed the budget. Replacing a short
    # reply with a longer truncation marker would lose text and grow it.
    return min(text, json.dumps(dump(cut), separators=(",", ":")), key=len)


def _preview(output: str) -> str:
    if len(output) <= MAX_OUTPUT:
        return output
    return encode_answer(decode_answer(output))


def decode_answer(text: str) -> Answer:
    """The answer :func:`encode_answer` kept."""
    from .conformance.codec import load
    from .protocol import Answer

    return load(Answer, json.loads(text))


def drop_shared(kv: Any, sessions: Iterable[str]) -> None:
    """Remove the shared call tables of ``sessions`` from ``kv``."""
    drop_prefixes(kv, [f"{KEY_PREFIX}{s}/" for s in sessions])


def summarize(command: str) -> str:
    """A call's :attr:`Call.summary`: the first non-blank line of
    ``command``, cut to :data:`MAX_SUMMARY` characters, with ``…`` where
    anything was left out."""
    lines = [line.strip() for line in command.strip().splitlines()]
    lines = [line for line in lines if line] or [""]
    first = lines[0]
    more = len(lines) > 1
    if len(first) > MAX_SUMMARY:
        first, more = first[: MAX_SUMMARY - 1].rstrip(), True
    return first + (" …" if more else "")


Verdict = Literal["land", "drop", "hold"]


class LiveCall:
    """A call this process is running, as its :class:`CallTable` holds it
    (:meth:`CallTable.start`): the handle that stops it, and where its
    end is recorded.

    The loop running the call hands it the runtime the call executes in
    (:meth:`_bind`), so a kill can interrupt it, and records how it ended
    (:meth:`finish`). A forked call asks :meth:`_decide` whether its
    change lands before landing it. What the call waits on beyond that
    runtime, such as a worker in another process, hears of a kill
    through :meth:`on_kill`.
    """

    def __init__(
        self,
        table: CallTable,
        call_id: str,
        fork: str | None,
        *,
        on_kill: Callable[[], None] | None = None,
        adopted: bool = False,
    ) -> None:
        self._table = table
        self.id = call_id
        self.fork = fork
        #: What stops the call's work beyond the runtime it is bound to
        #: (a delegate's run, an external worker): called once, by the
        #: first kill.
        self._hooks: list[Callable[[], None]] = [] if on_kill is None else [on_kill]
        #: Run by its own runner (a delegate's run): never bound to a
        #: runtime of the table's, so nothing is interrupted again.
        self._adopted = adopted
        self._runtime: Runtime | None = None
        self._killed = False
        self._lost = False
        self._landing = False
        self._released = False
        self._done = threading.Event()
        self._lock = threading.Lock()

    @property
    def killed(self) -> bool:
        """Whether this call was stopped: by a kill, or by its own table
        once another had marked it lost (:attr:`lost` tells them apart)."""
        return self._killed

    @property
    def lost(self) -> bool:
        """Whether its own table has seen that another marked it lost."""
        return self._lost

    def on_kill(self, hook: Callable[[], None]) -> None:
        """Have the first kill call ``hook``: what stops the call's work
        where an interrupt of its runtime doesn't reach, such as a worker
        in another process the call waits on. Register it once there is
        work to stop. A call already killed calls it at once, so a kill
        that came before the work was handed on still reaches it.

        A kill calls it on the thread that kills (the table's watcher,
        for another table's request). It hands the stop on and returns,
        without waiting for the call to end. A hook that raises is
        logged, and the kill stands. A kill too late to stop the call
        (its change has begun to land) calls nothing."""
        with self._lock:
            killed = self._killed
            if not killed:
                self._hooks.append(hook)
        if killed:
            self._stop_work(hook)

    def _stop_work(self, hook: Callable[[], None]) -> None:
        try:
            hook()
        except Exception:  # noqa: BLE001 - the kill stands all the same
            _logger.warning(
                "calltable: stopping call %s's work failed", self.id, exc_info=True
            )

    def _bind(self, runtime: Runtime) -> None:
        """The runtime the call executes in: what a kill interrupts. A
        kill that came first interrupts it at once."""
        with self._lock:
            self._runtime = runtime
            if self._killed:
                runtime.interrupt()

    def _release(self) -> None:
        """The call's work has returned on a runtime other calls run on
        (a call run in place): nothing interrupts that runtime for this
        call from now on, since the next call may already be running
        there, and a kill comes too late. Called before the next call
        can start."""
        with self._lock:
            self._released = True
            self._runtime = None

    def _kill(self, *, lost: bool = False) -> bool:
        """Stop the call: interrupt it, and see that a forked one lands
        nothing. False once it has ended, begun to land, or let go of a
        runtime it shared. ``lost`` when it is stopped because another
        table marked it lost, so it could land nothing anyway."""
        with self._lock:
            if self._landing or self._released or self._done.is_set():
                return False
            hooks, self._hooks = self._hooks, []
            self._killed = True
            self._lost = self._lost or lost
            # Under the lock, so a release can't hand the runtime to the
            # next call between this check and the interrupt.
            if self._runtime is not None:
                self._runtime.interrupt()
        # Outside the lock: what stops the call may wait on it. Only the
        # first kill finds hooks: a later one is registered too late for
        # it and is called at once.
        for hook in hooks:
            self._stop_work(hook)
        if not self._adopted:
            # A call not yet in its sandbox is not touched by an
            # interrupt: the table keeps interrupting until the call ends.
            self._table._watch()
        return True

    def _interrupt_again(self) -> None:
        """Interrupt a killed call that is still bound to its runtime."""
        with self._lock:
            if self._killed and not self._done.is_set() and self._runtime is not None:
                self._runtime.interrupt()

    def _decide(self) -> Verdict:
        """At the end of a forked call: ``"land"`` its change, ``"drop"``
        it (the call was killed), or ``"hold"`` it on its scratch session
        (its row was found lost, or no longer names this table). A call
        found lost is held even when it was stopped: the agent has been
        told that its work is on that session. Once this has said
        ``"land"``, a kill comes too late."""
        with self._lock:
            killed = self._killed
            if not killed:
                self._landing = True
        verdict: Verdict = "drop" if killed else self._table._verdict(self.id)
        # A change that lands costs no second read of the rows.
        lost = verdict != "land" and self._table._found_lost(self.id)
        if lost:
            verdict = "hold"
        with self._lock:
            self._lost = self._lost or lost
            if verdict == "drop":
                self._killed = True
        return verdict

    def _moved(self, fork: str | None) -> None:
        """The call runs on scratch session ``fork``, not the one it was
        started with: the name was taken when the session was made."""
        self.fork = fork
        self._table._set_fork(self.id, fork)

    def mark_detached(self) -> None:
        """The call came back to the agent as a stand-in and runs on: its
        row says so from now on, not only once it ends."""
        self._table._set_detached(self.id)

    def finish(
        self,
        state: CallState,
        *,
        output: str = "",
        error: bool = False,
        commit: str | None = None,
        held: str | None = None,
        detached: bool = False,
        noted: bool = False,
    ) -> None:
        """Record how the call ended: its ``state``, the ``output`` the
        agent read, whether that was an ``error``, the ``commit`` a
        landed change made, and the scratch session a ``held`` change
        is on. A ``detached`` call's end is told in a note, put before
        this so that a reader who finds the call ended finds the note
        too; ``noted`` says whether that put went in. Nothing is
        recorded over a row another table has marked lost."""
        try:
            self._table._finish(
                self,
                state,
                output=output,
                error=error,
                commit=commit,
                held=held,
                detached=detached,
                noted=noted,
            )
        finally:
            self._done.set()
            self._table._forget(self.id)

    def _wait(self, timeout: float | None = None) -> bool:
        """Wait for :meth:`finish`; whether it came within ``timeout``."""
        return self._done.wait(timeout)

    def forget(self) -> None:
        """The call's end was recorded in a row change of its runner's
        own (a delegate's run, handed over by :meth:`CallTable.adopt`):
        wake its waiters, and let the table forget it, which ends its
        lease."""
        self._done.set()
        self._table._forget(self.id)


class CallTable:
    """One session's record of the calls its tools run and of the
    delegates they made: see :mod:`nontainer.calltable`. Both live in
    one set of rows, changed together, and anyone holding the store can
    read them (``store.calls(session)``) without opening the session.

    ``records`` is where the rows live (in memory by default;
    ``store.calls(session)`` builds a table on the store's shared one).
    ``store`` is the :class:`~nontainer.Store` holding the session, which
    :meth:`sweep` deletes scratch sessions and delegates' branches from.
    ``inbox`` is the session's, where a shared table tells the agent
    about a lost call.
    ``keep`` finished calls are kept; ``beat_every``, ``orphan_after``
    and ``poll_every`` are the lease and polling periods, in seconds.
    """

    def __init__(
        self,
        records: CallStore | None = None,
        *,
        store: Store | None = None,
        inbox: Inbox | None = None,
        keep: int = KEEP,
        beat_every: float = BEAT_EVERY,
        orphan_after: float = ORPHAN_AFTER,
        poll_every: float = POLL_EVERY,
    ) -> None:
        if not 0 < beat_every < orphan_after:
            raise ValueError(
                f"beat_every ({beat_every}) must be positive and shorter than "
                f"orphan_after ({orphan_after}), or every lease lapses between beats"
            )
        if poll_every <= 0:
            raise ValueError(f"poll_every must be positive: {poll_every}")
        if keep < 0:
            raise ValueError(f"keep must not be negative: {keep}")
        self._records: CallStore = MemoryCallStore() if records is None else records
        self._store = store
        self._inbox = inbox
        self._keep = keep
        self._beat_every = beat_every
        self._orphan_after = orphan_after
        self._poll_every = poll_every
        #: Who this table is in the rows: the owner its calls' leases
        #: name, unique across processes.
        self._owner = secrets.token_hex(6)
        self._lock = threading.Lock()
        self._live: dict[str, LiveCall] = {}
        #: The runs turns named late (:meth:`_bind_run`), by scope, for
        #: a call whose row goes in after the naming. Only the newest
        #: few: a workspace has one turn open at a time.
        self._bound: dict[str, str] = {}
        self._watcher: threading.Thread | None = None
        self._beaten = 0.0

    def __repr__(self) -> str:
        where = "shared" if self.shared else "memory"
        return f"CallTable({where}, {len(self._live)} running here)"

    @property
    def shared(self) -> bool:
        """Whether other processes see these calls."""
        return self._records.shared

    @property
    def owner(self) -> str:
        """This table's name in the rows' ``owner``."""
        return self._owner

    @property
    def records(self) -> CallStore:
        """Where the rows live. A runner that keeps rows of its own here
        (:class:`~nontainer.sessions.Sessions`, for a delegate's runs and
        its :class:`Child` records) changes them through it, trims in the
        same change (:meth:`trim`) and tells of an end with :meth:`tell`."""
        return self._records

    @property
    def inbox(self) -> Inbox | None:
        """The inbox the table tells the agent in, if it has one."""
        return self._inbox

    def attach(self, ws: Workspace) -> None:
        """Make this the table ``ws``'s ``ws-ps`` verb reads, registering
        the verb where the executor runs or ferries commands. The verb
        reads the workspace's table when it runs, so a call running on
        a fork for ``ws`` reads this one too."""
        from .wsps import register_wsps

        ws._call_table = self
        register_wsps(ws)

    # ------------------------------------------------------------------
    # recording calls
    # ------------------------------------------------------------------

    def start(
        self,
        tool: str,
        command: str,
        *,
        fork: str | None = None,
        scope: str | None = None,
        run: str | None = None,
    ) -> LiveCall:
        """Record a call starting: ``tool`` runs ``command`` (summarized
        with :func:`summarize`), on scratch session ``fork`` when it runs
        on one, in turn attempt ``scope`` of run ``run`` when a turn
        started it. Returns the live handle the loop running it binds,
        finishes, and (for a forked call) asks whether its change lands.

        Refused with :class:`~nontainer.ScopeClosed` when :meth:`cancel`
        closed ``scope``: the turn was stopped, and the call runs
        nothing."""
        now = time.time()

        def add(rows: CallRows, read: Any) -> Any:
            owed, left = self._mark_lapsed(rows, now)
            named = self.admit(rows, scope, run, tool)
            call_id = f"t{rows.next}"
            rows.next += 1
            rows.calls[call_id] = Call(
                id=call_id,
                tool=tool,
                summary=summarize(command),
                state="running",
                started=now,
                fork=fork,
                owner=self._owner,
                beat=now,
                scope=scope,
                run=named,
            )
            return (call_id, owed, left), {}, self.trim(rows)

        call_id, owed, left = self._records.change(add)
        self._retire_asks(left)
        live = LiveCall(self, call_id, fork)
        with self._lock:
            self._live[call_id] = live
            bound = self._bound.get(scope) if scope is not None else None
        row = self._records.rows().calls.get(call_id)
        if row is not None:
            # A kill or cancel between the row and the handle found no
            # handle to stop, and left its request in the row.
            if row.kill_requested:
                live._kill()
            # A run named while the row went in: the naming missed the
            # row, or this missed the naming; whichever came second
            # names it.
            if row.run is None and scope is not None and bound is not None:
                self._bind_run(scope, bound)
        if self.shared:
            self._watch()
        if owed:
            self._tell_owed()
        return live

    def _finish(
        self,
        live: LiveCall,
        state: CallState,
        *,
        output: str,
        error: bool,
        commit: str | None,
        held: str | None,
        detached: bool,
        noted: bool,
    ) -> None:
        now = time.time()
        text = output if len(output) <= MAX_OUTPUT else output[:MAX_OUTPUT]

        def end(rows: CallRows, read: Any) -> Any:
            row = rows.calls.get(live.id)
            claimed = row is not None and row.state == "lost" and row.landing
            if row is None or row.owner != self._owner or not (row.running or claimed):
                # Marked lost by another table before its landing was
                # claimed (or forgotten): what it says stands. A loss
                # found after the claim couldn't say how the call ended,
                # so the owner's word on that replaces it.
                return None, {}, set()
            rows.calls[live.id] = replace(
                row,
                state=state,
                finished=now,
                error=error,
                commit=commit,
                fork=held if state == "held" else None,
                detached=detached,
                noted=noted,
            )
            trimmed = self.trim(rows)
            # A row trimmed as it finishes (keep=0) takes no output with
            # it: an output no row names would never be removed.
            added = {} if live.id in trimmed else {live.id: text}
            return None, added, trimmed

        self._records.change(end)

    def claim_fire(
        self, call: Call, *, overlap: str, now: float
    ) -> tuple[Call | None, LiveCall | None, tuple[str, ...]]:
        """Claim an occurrence, including skips, with its overlap decision."""

        def claim(rows: CallRows, read: Any) -> Any:
            owed, left = self._mark_lapsed(rows, now)
            previous = rows.calls.get(call.id)
            if call.id in rows.fire_claims or (
                previous is not None
                and (previous.state != "waiting" or call.state == "waiting")
            ):
                return (None, (), owed, left), {}, set()

            assert call.fire is not None
            active = [
                row
                for row in rows.calls.values()
                if row.id != call.id
                and row.running
                and row.fire is not None
                and row.fire["name"] == call.fire["name"]
            ]
            chosen = replace(call, owner=self._owner)
            if previous is not None:
                chosen = replace(chosen, fire={**call.fire, "was_waiting": True})
            stopped = []
            if chosen.running and active and overlap == "skip":
                chosen = replace(
                    chosen,
                    state="skipped",
                    finished=now,
                    fork=None,
                    fire={
                        **chosen.fire,
                        "result": {"state": "skipped", "error": "already running"},
                    },
                )
            elif chosen.running and overlap == "replace":
                for row in active:
                    if not row.landing and not row.kill_requested:
                        rows.calls[row.id] = replace(row, kill_requested=True)
                        stopped.append(row.id)
            rows.calls[call.id] = chosen
            return (chosen, tuple(stopped), owed, left), {}, set()

        row, stopped, owed, left = self._records.change(claim)
        self._retire_asks(left)
        if owed:
            self._tell_owed()
        for call_id in stopped:
            with self._lock:
                other = self._live.get(call_id)
            if other is not None:
                other._kill()
        if row is None or not row.running:
            return row, None, stopped
        live = LiveCall(self, row.id, row.fork)
        with self._lock:
            self._live[row.id] = live
        current = self._records.rows().calls.get(row.id)
        if current is None or current.kill_requested or not current.running:
            live._kill()
        if self.shared:
            self._watch()
        return row, live, stopped

    def _forget(self, call_id: str) -> None:
        with self._lock:
            self._live.pop(call_id, None)

    def closed(self, scope: str | None) -> bool:
        """Whether :meth:`cancel` or :meth:`unsay` closed turn attempt
        ``scope``, so that a call starting in it is refused. A read, for
        a runner that checks before it prepares anything; :meth:`admit`
        checks again in the change that adds the row."""
        return scope is not None and scope in self._records.rows().closed

    def admit(
        self, rows: CallRows, scope: str | None, run: str | None, what: str
    ) -> str | None:
        """For a row about to be added to ``rows`` in turn attempt
        ``scope`` of run ``run``, inside a change of :attr:`records`:
        the run it records (``run``, or the one the turn's loop named
        after the attempt began). Refused with
        :class:`~nontainer.ScopeClosed` when :meth:`cancel` or
        :meth:`unsay` closed ``scope``, naming ``what`` did not start."""
        if scope is not None and scope in rows.closed:
            raise ScopeClosed(
                f"turn attempt {scope!r} was stopped: {what} did not start"
            )
        if run is not None or scope is None:
            return run
        with self._lock:
            return self._bound.get(scope)

    def adopt(self, call_id: str, on_kill: Callable[[], None]) -> LiveCall:
        """The live handle for row ``call_id``, which its runner put in
        itself with :attr:`records` (a delegate's run, by
        :class:`~nontainer.sessions.Sessions`): the table renews its
        lease while it runs and hands a kill to ``on_kill``. The runner
        records the end in its own row change, then calls
        :meth:`LiveCall.forget`."""
        live = LiveCall(self, call_id, None, on_kill=on_kill, adopted=True)
        with self._lock:
            self._live[call_id] = live
        if self.shared:
            self._watch()
        return live

    def _set_fork(self, call_id: str, fork: str | None) -> None:
        def move(rows: CallRows, read: Any) -> Any:
            row = rows.calls.get(call_id)
            if row is not None and row.owner == self._owner and row.running:
                rows.calls[call_id] = replace(row, fork=fork)
            return None, {}, set()

        self._records.change(move)

    def _set_detached(self, call_id: str) -> None:
        def mark(rows: CallRows, read: Any) -> Any:
            row = rows.calls.get(call_id)
            if row is not None and row.owner == self._owner and row.running:
                rows.calls[call_id] = replace(row, detached=True)
            return None, {}, set()

        self._records.change(mark)

    def _found_lost(self, call_id: str) -> bool:
        """Whether another table marked the call lost."""
        if not self.shared:
            return False
        row = self._records.rows().calls.get(call_id)
        return row is not None and row.state == "lost"

    def _verdict(self, call_id: str) -> Verdict:
        """Whether a forked call's change lands. On a shared table the
        landing is claimed in the same compare-and-swap that checks the
        row is still running and this table's, so a loss and a kill are
        decided either before it (and the change does not land) or after
        it (and they know the change may have)."""
        if not self.shared:
            return "land"

        def claim(rows: CallRows, read: Any) -> Any:
            row = rows.calls.get(call_id)
            if row is None or row.owner != self._owner or not row.running:
                return "hold", {}, set()
            if row.kill_requested:
                return "drop", {}, set()
            rows.calls[call_id] = replace(row, landing=True)
            return "land", {}, set()

        return self._records.change(claim)

    def trim(self, rows: CallRows) -> set[str]:
        """Forget the calls in ``rows`` that finished longest ago, past
        ``keep``, for a change to return as the outputs it removes: the
        ids whose outputs go with them. Oldest by when each ended, not
        when it started, so a long call isn't forgotten as it finishes.
        A call whose work is kept on a scratch session stays until a
        sweep lets that session go, and a delegate's latest run as long
        as its child's record. With an inbox, a call the agent is still
        owed a note about stays until a reconcile has told it (the note
        is made from the row), and a told call whose note is still
        queued stays until a reconcile finds the note gone (an unsay
        finds the note by the row)."""
        latest: dict[str, Call] = {}
        for c in rows.calls.values():
            if c.child is not None:
                found = latest.get(c.child)
                if found is None or _number(c) > _number(found):
                    latest[c.child] = c
        kept = {c.id for c in latest.values()}
        finished = [
            c
            for c in rows.calls.values()
            if not c.running
            and c.fire is None
            and c.fork is None
            and c.id not in kept
            and not (c.child and c.run in rows.calls and rows.calls[c.run].fire)
            and not (self._inbox is not None and (_owed(c) or _unheard(c)))
        ]
        # Stable: calls that ended together go in the order they started.
        finished.sort(key=lambda c: c.started if c.finished is None else c.finished)
        doomed = finished[: max(0, len(finished) - self._keep)]
        for call in doomed:
            del rows.calls[call.id]
        return {c.id for c in doomed}

    # ------------------------------------------------------------------
    # reading and stopping calls
    # ------------------------------------------------------------------

    def calls(self) -> list[Call]:
        """Every call kept, oldest first. A read: a call whose process
        died shows as running until a :meth:`reconcile` finds it."""
        return list(self._records.rows().calls.values())

    def get(self, call_id: str) -> Call:
        """The call ``call_id``; ``KeyError`` for one not kept. A read,
        as :meth:`calls` is."""
        rows = self._records.rows().calls
        if call_id not in rows:
            raise KeyError(_unknown(call_id))
        return rows[call_id]

    def output(self, call_id: str) -> str | None:
        """What the agent read as call ``call_id``'s result, once it has
        ended; ``None`` while it runs, and for a call that never
        returned one. ``KeyError`` for a call not kept."""
        row = self.get(call_id)
        if row.running and row.fire is not None:
            return None  # The output body may contain a draft awaiting land.
        body = self._records.outputs([call_id]).get(call_id)
        return _preview(body) if row.child and body else body

    def children(self) -> dict[str, Child]:
        """Every delegate's child the table records, by name. A read."""
        return dict(self._records.rows().children)

    def delegate_refs(self, name: str, *, parent: str, source: str) -> tuple[Ref, Ref]:
        """Original fork point and latest committed answer for a delegate.

        Pass the asking session as ``parent``, the expected fork session as
        ``source``, and either the short or full child name. Only explicit
        session forks qualify. Raises :class:`~nontainer.SessionsError`
        if the child is unavailable or the latest run cannot supply the
        pair. Reads one table snapshot, without following or pinning heads.
        """
        from .store import Ref

        if getattr(self._records, "session", parent) != parent or (
            self._inbox is not None and self._inbox.name not in (None, parent)
        ):
            raise SessionsError("Call table belongs to another session")
        rows = self._records.rows()
        name = name.strip()
        prefix = f"{parent}."
        key = name if name in rows.children else prefix + name
        child = rows.children.get(key)
        if (
            not name
            or not key.startswith(prefix)
            or not child
            or child.name != key
            or child.expired
            or child.unsaid
            or not child.source
        ):
            raise SessionsError("Expected your completed delegate with a fork source")
        run = rows.latest(key)
        if (
            not run
            or run.tool != "sessions"
            or run.state != "done"
            or run.answered != "answered"
            or run.quiet
            or not run.ref
            or run.uncommitted
        ):
            raise SessionsError("Expected a completed, committed delegate answer")
        try:
            base, tip = Ref.parse(child.source), Ref.parse(run.ref)
        except ValueError as exc:
            raise SessionsError("Expected session refs for fork and answer") from exc
        if (
            base.tag is not None
            or base.session != source
            or base.path is not None
            or base.commit != child.base
        ):
            raise SessionsError("Delegate did not fork from this owner")
        if tip.session != key or tip.path is not None:
            raise SessionsError("Answer does not name the delegate session")
        return base, tip

    def pin(self, name: str, *, pinned: bool = True) -> Child:
        """Spare child ``name``'s branch from the sweep until it is
        un-pinned (``pinned=False``); returns its record. Either way the
        child is touched: un-pinned, it is idle from now.

        Pinning a child the sweep already took raises
        :class:`~nontainer.BranchExpired`: there is no branch left to
        spare. Un-pinning one changes nothing. ``KeyError`` for a child
        the table has no record of."""
        now = time.time()

        def mark(rows: CallRows, read: Any) -> Any:
            child = rows.children.get(name)
            if child is None:
                raise KeyError(f"no delegate {name!r} is recorded here")
            if child.expired:
                if pinned:
                    raise BranchExpired(
                        f"delegate {name!r} expired: its branch was swept, so "
                        "there is nothing to pin"
                    )
                return child, {}, set()
            child = replace(child, pinned=pinned, touched=now)
            rows.children[name] = child
            return child, {}, set()

        return self._records.change(mark)

    def kill(self, call_id: str) -> bool:
        """Stop call ``call_id``; whether it was running to be stopped.

        A call this table runs is interrupted at once, and once more
        until it ends; one running on a fork then lands nothing. Too late
        once its change has begun to land. A call another table runs (a
        shared table, another process) is asked to stop: its owner
        interrupts it within ``poll_every`` and drops its change, unless
        it has already begun landing. Either way :meth:`wait` says what
        became of it. ``KeyError`` for a call not kept.
        """
        with self._lock:
            live = self._live.get(call_id)
        if live is not None:
            if not live._kill():
                return False
            if self.shared:
                self._request_kill(call_id)
            return True
        # A call whose owner died is lost, not stopping: settle that
        # before asking an owner that will never answer.
        self.reconcile()
        self.get(call_id)  # refuses an unknown id
        return self._request_kill(call_id)

    def _request_kill(self, call_id: str, *, timed_out: bool = False) -> bool:
        def request(rows: CallRows, read: Any) -> Any:
            row = rows.calls.get(call_id)
            if row is None:
                raise KeyError(_unknown(call_id))
            if not row.running or row.landing:
                return False, {}, set()
            if row.kill_requested:
                return not timed_out, {}, set()
            fire = row.fire
            if timed_out and fire is not None:
                fire = {**fire, "timed_out": True}
            rows.calls[call_id] = replace(row, kill_requested=True, fire=fire)
            return True, {}, set()

        return self._records.change(request)

    def cancel(
        self,
        *,
        scopes: Iterable[str] = (),
        stop: Literal["all", "forked"] = "all",
    ) -> list[str]:
        """Stop the calls started in turn attempts ``scopes``
        (:attr:`Turn.scope <nontainer.turns.Turn.scope>`); the ids of the
        running ones it stopped, or asked another table to stop.

        Each running call selected is killed as :meth:`kill` kills it.
        The scopes are closed: a :meth:`start` in one raises
        :class:`~nontainer.ScopeClosed`, so a tool call already on its
        way when the stop came runs nothing, whichever of the two comes
        first. A closed scope is forgotten after ``orphan_after``. A
        turn that ends cancelled or interrupted closes its own scope
        this way, so a host stops a turn by stopping its loop; calls of
        earlier turns, left running in the background, are in other
        scopes and go on.

        ``stop="forked"`` stops only the selected calls running on a
        fork (:attr:`Call.fork`); the rest, delegates' runs among them,
        go on, and the scopes close all the same. A harness stopping a
        turn uses it to stop the turn's forked calls at once, so none
        starting meanwhile can run and land unseen, and leaves the rest
        to the cancel its turn makes as it ends.
        """
        if stop not in ("all", "forked"):
            raise ValueError(f"stop must be 'all' or 'forked': {stop!r}")
        return self._stop(set(scopes), set(), quiet=False, forked_only=stop == "forked")

    def unsay(self, runs: Iterable[str]) -> list[str]:
        """Take back what runs ``runs`` started, as an edit that cuts
        them from the conversation does; the ids of the running calls it
        stopped, or asked another table to stop.

        The agent is never told of a call started in one of ``runs``, in
        any attempt: a running one is killed as :meth:`kill` kills it
        and puts no note when it ends, and a finished one's note, if
        still pending in the table's inbox, is withdrawn. The calls'
        scopes are closed, so nothing more starts in them. A delegate's
        child asked in one of ``runs`` (:attr:`Child.run`) is unsaid
        (:attr:`Child.unsaid`).
        """
        if isinstance(runs, str):
            raise TypeError("unsay takes a collection of run ids, not one id")
        return self._stop(set(), set(runs), quiet=True, forked_only=False)

    def _stop(
        self, scopes: set[str], runs: set[str], *, quiet: bool, forked_only: bool
    ) -> list[str]:
        """Close ``scopes`` and those of the calls in them or in
        ``runs``, and stop the running ones; ``quiet`` unsays them."""
        now = time.time()

        def close(rows: CallRows, read: Any) -> Any:
            picked = [
                c
                for c in rows.calls.values()
                if (c.scope is not None and c.scope in scopes)
                or (c.run is not None and c.run in runs)
            ]
            for scope in scopes | {c.scope for c in picked if c.scope is not None}:
                rows.closed[scope] = now
            stopping: list[str] = []
            for call in picked:
                row = replace(call, quiet=True) if quiet else call
                stops = not forked_only or call.fork is not None
                if call.running and not call.landing and stops:
                    stopping.append(call.id)
                    row = replace(row, kill_requested=True)
                rows.calls[call.id] = row
            if quiet:
                for name, child in rows.children.items():
                    if child.run is not None and child.run in runs:
                        rows.children[name] = replace(child, unsaid=True)
            return (picked, stopping), {}, set()

        picked, stopping = self._records.change(close)
        stopped: list[str] = []
        for call_id in stopping:
            with self._lock:
                live = self._live.get(call_id)
            # Another table's call: the request in the row is its stop.
            if live is None or live._kill():
                stopped.append(call_id)
        if quiet:
            self._withdraw(picked)
        return stopped

    def _withdraw(self, calls: Iterable[Call]) -> None:
        """Take back the notes about ``calls`` still pending."""
        if self._inbox is None:
            return
        for call in calls:
            try:
                self._inbox.withdraw(note_id(call.id, call.owner))
            except Exception:  # noqa: BLE001 - one note left is no reason to stop
                _logger.warning(
                    "calltable: withdrawing call %s's note failed",
                    call.id,
                    exc_info=True,
                )

    def _bind_run(self, scope: str, run: str) -> None:
        """Name run ``run`` on the calls of turn attempt ``scope`` that
        started before the turn's loop named it, and on those that start
        after."""
        with self._lock:
            self._bound.pop(scope, None)
            self._bound[scope] = run
            while len(self._bound) > BOUND_RUNS:
                del self._bound[next(iter(self._bound))]

        def name(rows: CallRows, read: Any) -> Any:
            for call_id, call in rows.calls.items():
                if call.scope == scope and call.run is None:
                    rows.calls[call_id] = replace(call, run=run)
            for child_name, child in rows.children.items():
                if child.scope == scope and child.run is None:
                    rows.children[child_name] = replace(child, run=run)
            return None, {}, set()

        rows = self._records.rows()
        if any(c.scope == scope and c.run is None for c in rows.calls.values()) or any(
            c.scope == scope and c.run is None for c in rows.children.values()
        ):
            self._records.change(name)

    def wait(self, call_id: str, timeout: float | None = None) -> Call:
        """Wait up to ``timeout`` seconds (``None``: for as long as it
        takes) for call ``call_id`` to end; the call as it is then,
        still ``running`` if it did not. ``KeyError`` for a call not
        kept. On a shared table, a wait on a call this table runs also
        ends once another table marks it lost."""
        with self._lock:
            live = self._live.get(call_id)
        if live is not None and not self.shared:
            live._wait(timeout)
            return self.get(call_id)
        deadline = None if timeout is None else time.monotonic() + timeout
        if live is not None:
            # Another table may find it lost (its lease lapsed while this
            # process was paused): its row is looked at between waits.
            while True:
                left = None if deadline is None else deadline - time.monotonic()
                nap = self._poll_every if left is None else min(left, self._poll_every)
                if live._wait(max(nap, 0.0)):
                    return self.get(call_id)
                call = self.get(call_id)
                if not call.running:
                    return call
                if deadline is not None and time.monotonic() >= deadline:
                    return call
        while True:
            # A call whose process died would otherwise be waited on
            # for ever: reconciling ends the wait with it lost.
            self.reconcile()
            call = self.get(call_id)
            if not call.running:
                return call
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                return call
            time.sleep(
                self._poll_every if left is None else min(left, self._poll_every)
            )

    def sweep(
        self,
        *,
        idle: float,
        spare: Iterable[str] | str = (),
        min_age: float = 3600,
    ) -> list[str]:
        """Delete the sessions the table's finished work left behind once
        they have gone ``idle`` seconds unused; returns the sessions
        deleted, sorted. Needs the ``store`` the table was built with.

        Two kinds go. The scratch session of a call that ended ``held``
        or ``lost``, holding work that never landed, ``idle`` seconds
        after the call ended; its row stays, without a :attr:`Call.fork`,
        until the table forgets it. And the branch of a delegate's child
        that is not pinned (:meth:`pin`), has no run in flight (anywhere
        on a shared table, or here until its runner lets go), has no
        answer a turn is reading (its note delivered and not yet
        settled), and has gone ``idle`` seconds since the latest of its
        last ask, pin or un-pin (:attr:`Child.touched`) and the end of
        its last run. Reads change nothing of that. The child's record
        stays, marked :attr:`Child.expired`, so a later resume is told
        why it cannot; its runs' answers go with the branch they
        describe, and so do their notes while pending.

        Only what the table records is swept: a delegate's own delegates
        are in its child's table, and a session whose name merely looks
        like a child's is not one. ``spare`` names children this sweep
        leaves alone, for an embedder with retention rules of its own,
        where a pin would outlast the reason. ``min_age`` is
        :meth:`Store.delete`'s grace period for the orphan commits a
        deleted branch leaves behind.

        A child is marked expired before its branch is deleted, in one
        change, so no run starts on a branch about to go: a run starting
        meanwhile is found in flight and spares it. Its answers' notes
        are then taken back together (:meth:`Inbox._withdraw_all
        <nontainer.inbox.Inbox._withdraw_all>`), unless a turn has begun
        reading one, which spares it too. A child whose run the agent
        has yet to be told of waits for the telling. A branch already
        gone counts as swept. A delete that fails takes back the expiry
        of the children whose branches are still there (their notes stay
        taken back; their answers stay readable) and raises. Taking an
        expiry back clears only the flag, so what an unsay or a
        late run's naming wrote to the record meanwhile stays."""
        store = self._store
        if store is None:
            raise ValueError(
                "this call table was built without store=, so it has no "
                "sessions to sweep"
            )
        self.reconcile()
        cutoff = time.time() - idle
        spared = {spare} if isinstance(spare, str) else set(spare)
        states = self._note_states()

        def mark(rows: CallRows, read: Any) -> Any:
            # Taken after the read, so a run whose row reads finished
            # but whose runner is still letting go of its branch counts
            # as in flight.
            with self._lock:
                live = set(self._live)
            forks = {
                c.id: c.fork
                for c in rows.calls.values()
                if c.state in ("held", "lost")
                and c.fork is not None
                and c.finished is not None
                and c.finished <= cutoff
            }
            before: dict[str, Child] = {}
            for name, child in rows.children.items():
                runs = rows.runs(name)
                if (
                    name in spared
                    or child.expired
                    or child.pinned
                    or child.fire is not None
                    or not runs
                    or any(r.running or r.id in live for r in runs)
                    # its answer's note, made from the row, is still to go in
                    or (self._inbox is not None and any(_owed(r) for r in runs))
                    or max(child.touched, runs[-1].finished or 0.0) > cutoff
                    or any(
                        states.get(note_id(r.id, r.owner)) == "delivered" for r in runs
                    )
                ):
                    continue
                before[name] = child
            for name, child in before.items():
                rows.children[name] = replace(child, expired=True)
            return (forks, before), {}, set()

        forks, before = self._records.change(mark)
        swept: list[str] = []
        for fork in forks.values():
            assert fork is not None
            try:
                if store.exists(fork):
                    store.delete(fork)
                swept.append(fork)
            except Exception:  # noqa: BLE001 - the next sweep tries again
                continue

        def let_go(rows: CallRows, read: Any) -> Any:
            for call_id, fork in forks.items():
                row = rows.calls.get(call_id)
                if row is not None and row.fork == fork and fork in swept:
                    rows.calls[call_id] = replace(row, fork=None)
            return None, {}, self.trim(rows)

        if forks:
            self._records.change(let_go)
        if before:
            swept.extend(self._expire(store, sorted(before), min_age))
        return sorted(swept)

    def _expire(self, store: Store, names: list[str], min_age: float) -> list[str]:
        """Delete the branches of children ``names``, which a sweep marked
        expired; the names whose branches are gone."""

        def unexpire(names: Iterable[str]) -> None:
            self._records.change(partial(_unexpire, list(names)))

        rows = self._records.rows()
        # A turn may have begun reading an answer since the sweep looked:
        # each child's notes are taken back in one step, or it stays.
        doomed: list[str] = []
        reading: list[str] = []
        try:
            for name in names:
                ids = [note_id(r.id, r.owner) for r in rows.runs(name)]
                if self._inbox is None or self._inbox._withdraw_all(ids):
                    doomed.append(name)
                else:
                    reading.append(name)
        except BaseException:
            unexpire(names)
            raise
        if reading:
            unexpire(reading)
        if not doomed:
            return []
        failure: BaseException | None = None
        try:
            existing = set(store.sessions())
            present = [name for name in doomed if name in existing]
            if present:
                store.delete(present, min_age=min_age)
        except BaseException as exc:
            failure = exc
        # A branch that is gone is swept, however it went (deleted by
        # hand, or by a delete that failed afterwards); one still there
        # stays the child it was.
        gone, left = doomed, []
        if failure is not None:
            try:
                existing = set(store.sessions())
            except Exception:  # noqa: BLE001 - can't tell: put them all back
                existing = set(doomed)
            gone = [name for name in doomed if name not in existing]
            left = [name for name in doomed if name in existing]
        if left:
            unexpire(left)
        if gone:
            after = self._records.rows()
            outputs = {r.id for name in gone for r in after.runs(name)}
            self._records.change(lambda rows, read: (None, {}, outputs))
        if failure is not None:
            raise failure
        return gone

    def _note_states(self) -> dict[str, str]:
        """Every note's state in the table's inbox, by id."""
        if self._inbox is None:
            return {}
        return {row.id: row.state for row in self._inbox.store.rows()}

    # ------------------------------------------------------------------
    # leases
    # ------------------------------------------------------------------

    def lapsed(self, call: Call, now: float | None = None) -> bool:
        """Whether ``call`` runs under another table whose lease on it
        went ``orphan_after`` seconds without a beat (at ``now``,
        default the present): a call the next reconcile marks lost."""
        now = time.time() if now is None else now
        lease = self._orphan_after
        if call.fire is not None:
            lease = min(lease, call.fire["lease"])
        return call.running and call.owner != self._owner and now - call.beat >= lease

    def _mark_lapsed(
        self, rows: CallRows, now: float
    ) -> tuple[bool, list[tuple[str, list[str]]]]:
        """Mark lost every call whose lease lapsed, on a shared table,
        and forget scopes closed longer ago than ``orphan_after``.
        Returns whether the agent is owed a note about a call it has
        not had, and the asks to take back out of children's inboxes
        (:meth:`_retire_asks`), by child.

        A delegate's run marked lost leaves the follow-ups it was to
        answer unanswered (:attr:`Call.asks`), in the same change."""
        from .answers import leave_unanswered

        for scope, at in list(rows.closed.items()):
            if now - at >= self._orphan_after:
                del rows.closed[scope]
        left: list[tuple[str, list[str]]] = []
        if self.shared:
            for call_id, call in rows.calls.items():
                if not self.lapsed(call, now):
                    continue
                lost = replace(call, state="lost", finished=now, error=True)
                if call.child is not None and call.child_run is not None:
                    asks, unanswered = leave_unanswered(call.asks, call.child_run)
                    lost = replace(lost, asks=asks)
                    if unanswered:
                        left.append((call.child, [ask.id for ask in unanswered]))
                rows.calls[call_id] = lost
        return any(_owed(c) for c in rows.calls.values()), left

    def _retire_asks(self, left: list[tuple[str, list[str]]]) -> None:
        """End the notes of asks a lost run left unanswered, in each
        child's inbox: the dead run may live on and read a note at a
        tool result, and must not get one requeued to it when its
        delivery lease lapses. Needs the ``store`` the table was built
        with. Never raises: a note left behind is retired as a stray
        when the child's next run starts."""
        if not left or self._store is None:
            return
        for child, ids in left:
            try:
                self._store.inbox(child).retire(ids)
            except NotSupportedError:
                continue  # a store with no shared inboxes holds no asks
            except Exception:  # noqa: BLE001 - the next run retires strays
                _logger.warning(
                    "calltable: could not retire %s's unanswered asks",
                    child,
                    exc_info=True,
                )

    def reconcile(self) -> bool:
        """On a shared table, mark lost the calls whose lease lapsed; on
        any table, tell the agent about every call it is owed a note
        about (a lost call, a delegate's answer, or a detached call
        whose own note telling of its end did not go in), mark heard
        the told calls whose notes have left the inbox's queue
        (:attr:`Call.heard`), and forget scopes closed longer ago than
        ``orphan_after``. Whether it marked a call lost or told of one.
        A delegate's run found lost leaves the follow-ups sent to it
        unanswered, and their notes are taken back out of the child's
        inbox.

        The one way rows change without a call running here. The table
        does it when it starts a call, kills or waits for one, sweeps,
        and on its watcher's beat; a host calls it to hear about calls
        another process was running when it died, which no call here
        would otherwise look at (on opening a session after a restart,
        say)."""
        now = time.time()
        rows = self._records.rows()
        if not any(
            self.lapsed(c, now) or _owed(c) for c in rows.calls.values()
        ) and not any(now - at >= self._orphan_after for at in rows.closed.values()):
            self._mark_heard(rows.calls.values())
            return False
        lapsed = any(self.lapsed(c, now) for c in rows.calls.values())

        def mark(rows: CallRows, read: Any) -> Any:
            return self._mark_lapsed(rows, now), {}, set()

        owed, left = self._records.change(mark)
        self._retire_asks(left)
        told = self.tell() if owed else 0
        self._mark_heard(self._records.rows().calls.values())
        return lapsed or told > 0

    def _mark_heard(self, calls: Iterable[Call]) -> None:
        """Mark heard the told calls among ``calls`` whose notes have
        left the inbox's queue for good, and trim in the same change, so
        the trim may forget them. A delivered note has not left: an
        attempt thrown away queues it again. Never raises: the next
        reconcile looks again."""
        waiting = [c for c in calls if _unheard(c)]
        if self._inbox is None or not waiting:
            return
        try:
            queued = {
                row.id
                for row in self._inbox.store.rows()
                if row.state in ("pending", "delivered")
            }
            heard = {c.id for c in waiting if note_id(c.id, c.owner) not in queued}
            if not heard:
                return

            def mark(rows: CallRows, read: Any) -> Any:
                for call_id in heard:
                    row = rows.calls.get(call_id)
                    if row is not None and _unheard(row):
                        rows.calls[call_id] = replace(row, heard=True)
                return None, {}, self.trim(rows)

            self._records.change(mark)
        except Exception:  # noqa: BLE001 - the next reconcile looks again
            _logger.warning("calltable: marking told calls heard failed", exc_info=True)

    def _tell_owed(self) -> None:
        """Put a note in the inbox for every call the agent is owed one
        about, then mark those calls noted. The note's id is the call's
        (:func:`note_id`) and goes in only if absent: a put that a crash
        repeats queues one note, and a call whose end was told before it
        was found lost is not told of again."""
        self.tell()

    def tell(self, ids: Iterable[str] | None = None) -> int:
        """Put the notes the agent is owed, as :meth:`reconcile` does,
        for calls ``ids`` only (``None``: every call); how many went in.
        A runner that records a row's end itself (a delegate's run)
        tells of it with this."""
        if self._inbox is None:
            return 0
        wanted = None if ids is None else set(ids)
        owed = [
            c
            for c in self._records.rows().calls.values()
            if _owed(c) and (wanted is None or c.id in wanted)
        ]
        outputs = self._records.outputs(
            [c.id for c in owed if c.child is not None and c.state == "done"]
        )
        told: list[Call] = []
        for call in owed:
            try:
                text, label, extra = note_parts(call, outputs.get(call.id))
                self._inbox.put(
                    text,
                    id=note_id(call.id, call.owner),
                    kind="mechanism",
                    label=label,
                    call=call.id,
                    if_absent=True,
                    **extra,
                )
            except Exception:  # noqa: BLE001 - the next reconcile tries again
                _logger.warning(
                    "calltable: noting call %s failed", call.id, exc_info=True
                )
                continue
            told.append(call)

        def noted(rows: CallRows, read: Any) -> Any:
            unsaid: list[Call] = []
            for call in told:
                row = rows.calls.get(call.id)
                if row is not None and row.quiet:
                    unsaid.append(row)
                elif row is not None and row.state == call.state and _owed(row):
                    rows.calls[call.id] = replace(row, noted=True)
            return unsaid, {}, set()

        if told:
            # An unsay that reached a call while its note went in may have
            # looked for the note before it was there: take it back here.
            self._withdraw(self._records.change(noted))
        return len(told)

    def _renew(self, now: float) -> None:
        with self._lock:
            mine = set(self._live)

        def beat(rows: CallRows, read: Any) -> Any:
            for call_id in mine:
                row = rows.calls.get(call_id)
                if row is not None and row.owner == self._owner and row.running:
                    rows.calls[call_id] = replace(row, beat=now)
            return None, {}, set()

        self._records.change(beat)

    def _watch(self) -> None:
        """Run the watcher while this table has calls running: it renews
        their leases and carries out kill requests (shared tables), and
        keeps interrupting killed calls until they end."""
        with self._lock:
            if self._watcher is not None or not self._live:
                return
            self._beaten = time.time()
            self._watcher = threading.Thread(
                target=_watch_while_running,
                # Often enough to renew leases on time, too.
                args=(weakref.ref(self), min(self._poll_every, self._beat_every)),
                name="nontainer-calls",
                daemon=True,
            )
            self._watcher.start()

    def _tick(self) -> bool:
        """One watcher round; False once no call runs here."""
        with self._lock:
            live = list(self._live.values())
            if not live:
                self._watcher = None
                return False
        if self.shared:
            now = time.time()
            rows = self._records.rows().calls
            beat_every = self._beat_every
            for call in live:
                row = rows.get(call.id)
                if row is not None and row.fire is not None:
                    beat_every = min(beat_every, row.fire["lease"] / 3)
                if (
                    row is None or row.kill_requested or not row.running
                ) and not call.killed:
                    call._kill(lost=row is not None and row.state == "lost")
            if now - self._beaten >= beat_every:
                self._renew(now)
                self._beaten = now
                # Another process's calls lapse while this one runs its
                # own: its beat is a reconcile too.
                self.reconcile()
        for call in live:
            call._interrupt_again()
        return True


def _watch_while_running(ref: weakref.ref[CallTable], every: float) -> None:
    """A table's watcher: a round every ``every`` seconds until no call
    runs there, or nobody holds the table any more. The first round
    waits too, so a call that ends sooner costs no read of the rows."""
    while True:
        time.sleep(every)
        table = ref()
        if table is None:
            return
        try:
            if not table._tick():
                return
        except Exception:  # noqa: BLE001 - the next round tries again
            pass
        del table


def _unknown(call_id: str) -> str:
    return f"no call {call_id!r} is kept here (ws-ps lists them)"


def _owed(call: Call) -> bool:
    """Whether the agent is owed a note about ``call`` it has not had: a
    lost call, a delegate's run that ended, or a detached call that
    ended, none of them told of yet."""
    if call.fire is not None or call.noted or call.quiet:
        return False
    if call.state == "lost":
        return True
    if call.child is not None:
        return not call.running
    return call.detached and not call.running


def _unheard(call: Call) -> bool:
    """Whether ``call``'s note went in and may still be queued, so a
    :meth:`CallTable.unsay` of its turn would take it back."""
    return call.fire is None and call.noted and not call.heard and not call.quiet


def note_parts(call: Call, output: str | None) -> tuple[str, str, dict[str, Any]]:
    """The note that tells of ``call``'s end or loss, given its output:
    its text, its label, and the rest of what the inbox puts with it. A
    delegate's run is told of with its answer: the one it gave, or, for
    one lost or stopped, an answer saying so."""
    from .inbox import CALLS_LABEL

    if call.child is None:
        return _owed_text(call), CALLS_LABEL, {}
    from .answers import killed_answer, lost_answer, render_answer

    if call.state == "done" and output is not None:
        answer = decode_answer(_preview(output))
    elif call.state == "lost":
        answer = lost_answer(call)
    else:
        answer = killed_answer(call)
    return (
        render_answer(answer),
        f"delegate {call.child}",
        {"answer": answer},
    )


def _unexpire(names: Iterable[str], rows: CallRows, read: Any) -> Any:
    """Take back the expiry a sweep marked on children ``names``, for a
    sweep that spares them after all. Only the flag: anything written to
    a record since the mark (an unsay's ``unsaid``, a run named
    late) stays."""
    for name in names:
        child = rows.children.get(name)
        if child is not None and child.expired:
            rows.children[name] = replace(child, expired=False)
    return None, {}, set()


def _owed_text(call: Call) -> str:
    if call.state == "lost":
        return _lost_text(call)
    what = f"Call {call.id} ({call.tool}: {call.summary})"
    if call.state == "killed":
        how = "was stopped"
    elif call.state == "failed":
        how = "failed"
    elif call.state == "held":
        how = (
            "finished, but its change was not applied to the workspace; it is "
            f"on session {call.fork}"
        )
    elif call.error:
        how = "ended with an error"
    else:
        how = "finished"
    return f"{what} {how}. `ws-ps out {call.id}` prints its result."


def _lost_text(call: Call) -> str:
    if call.landing:
        where = (
            " It was landing its change by then, so the change may already be "
            "in the workspace (ws-git log shows it); if it is not, it is on "
            f"session {call.fork}."
        )
    elif call.fork:
        where = (
            " Nothing it did was applied to the workspace; anything it did is on "
            f"session {call.fork} (ws-git diff {call.fork} shows it)."
        )
    elif call.tool == "sessions":
        where = " It only waited: sessions list shows what became of the delegate."
    else:
        where = " Whatever it wrote before then may be partly in the workspace."
    return (
        f"Call {call.id} ({call.tool}: {call.summary}) was lost: the process "
        "running it ended, or stopped renewing its hold on the call, before it "
        f"finished.{where}"
    )
