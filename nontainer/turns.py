"""A turn on a workspace, and what it streams.

**The turn.** ``ws.turn(run_id)`` opens one turn: the span in which one
run of a harness's loop drives the session. A workspace has one open at
a time, and ending it does what every ending needs, whatever the loop:
the run is stored (when the harness hands its body over), the inbox's
delivered notes are settled, and ONE commit lands, stamped with the run
and how it ended. A harness that owns its loop uses the context
manager; one built on hooks, whose start and end happen in different
callbacks, uses ``ws.turns.begin`` and :meth:`Turn.end`::

    with ws.turn(run_id, inbox=inbox, harness="mine") as turn:
        ...                               # the loop: model calls, tools
        turn.complete(body=run)           # or leave the block normally
    # cancelled (CancelledError) or failed (any other exception) on the
    # way out, and the exception goes on; turn.interrupt(message) for an
    # error the harness will resume from with ws.turn(run_id, resume=True)

    async with ws.turn(run_id) as turn:   # the same object, async
        ...

**What a turn streams.** A harness that owns its loop yields
turn events directly; one built on hooks (the agno adapter)
maps its own events onto them in its driver. Either way a consumer — a
UI, a transcript, the conformance runner — reads one shape whatever
loop produced it. Most events mark the contract's own moments: a run
starting and how it ended, a tool call and its result, notes delivered
on that result, a fold. The deltas and the usage report are here so
that a consumer can follow any loop the same way.

Every event is a frozen dataclass whose ``kind`` is its class name, so
a JSON reader can tell them apart without the class
(:func:`event_from_dict` is the reverse of ``dataclasses.asdict``).
Stored formats stay the harness's own: this is the live stream only.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import threading
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, Union

from . import conversation
from .conversation import Index
from .errors import NotSupportedError, TurnInProgress
from .inbox import Inbox, Note, NoteKind
from .protocol import Answer

if TYPE_CHECKING:
    from .compaction import Fold
    from .workspace import Workspace
    from .wswatch import WatchUpdate

_logger = logging.getLogger(__name__)

__all__ = [
    "RUN_STATUSES",
    "Compacted",
    "Delivered",
    "DeliveredNote",
    "RunEnded",
    "RunStarted",
    "RunStatus",
    "TURN_EVENTS",
    "TextDelta",
    "ThinkingDelta",
    "ToolEnded",
    "ToolStarted",
    "Turn",
    "TurnEvent",
    "Turns",
    "Usage",
    "event_from_dict",
]

RunStatus = Literal["completed", "cancelled", "interrupted", "failed"]
"""How a run ended.

``completed`` ran to its end. ``cancelled`` was stopped from outside.
``interrupted`` hit an error the harness may resume from (a provider
failure): the run is kept as it stood, and resuming continues it in
place. ``failed`` hit any other error. A cancelled or failed run is
kept with a closing note, so the model remembers the work it did before
the cut."""

RUN_STATUSES: tuple[RunStatus, ...] = (
    "completed",
    "cancelled",
    "interrupted",
    "failed",
)


@dataclass(frozen=True, kw_only=True)
class RunStarted:
    """First, always. ``run_id`` is the handle a cancel names."""

    kind: Literal["RunStarted"] = "RunStarted"
    run_id: str


@dataclass(frozen=True, kw_only=True)
class TextDelta:
    """A piece of the model's reply, as it streams."""

    kind: Literal["TextDelta"] = "TextDelta"
    text: str


@dataclass(frozen=True, kw_only=True)
class ThinkingDelta:
    """A piece of the model's reasoning, as it streams."""

    kind: Literal["ThinkingDelta"] = "ThinkingDelta"
    text: str


@dataclass(frozen=True, kw_only=True)
class ToolStarted:
    """Before a tool runs. ``call_id`` is the provider's id for the
    call, and the matching :class:`ToolEnded` carries the same one."""

    kind: Literal["ToolStarted"] = "ToolStarted"
    call_id: str
    name: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class DeliveredNote:
    """One note as it reached the model: the fields of
    :class:`~nontainer.inbox.Note` a reader needs. ``answer`` is the
    structured answer behind a delegate's note, so a transcript can
    show what the delegate said and did without asking its job table;
    ``None`` for any other note."""

    id: str
    text: str
    kind: NoteKind = "principal"
    label: str = ""
    call: str | None = None
    answer: Answer | None = None

    @classmethod
    def of(cls, note: Note) -> DeliveredNote:
        """``note`` as it reached the model."""
        return cls(
            id=note.id,
            text=note.text,
            kind=note.kind,
            label=note.label,
            call=note.call,
            answer=note.answer,
        )


@dataclass(frozen=True, kw_only=True)
class Delivered:
    """Notes that rode out on a tool result: queued messages, or
    delegate answers. Comes before that result's :class:`ToolEnded`."""

    kind: Literal["Delivered"] = "Delivered"
    notes: tuple[DeliveredNote, ...]


@dataclass(frozen=True, kw_only=True)
class ToolEnded:
    """After a tool returns. ``result`` is the tool's own output, with
    any delivered notes left out (they are the :class:`Delivered` event
    before this one). ``is_error`` says the call failed."""

    kind: Literal["ToolEnded"] = "ToolEnded"
    call_id: str
    name: str
    result: str = ""
    is_error: bool = False


@dataclass(frozen=True, kw_only=True)
class Usage:
    """Once per model call, where the harness reports it: the size of
    the request, and how much of it the provider read from its cache."""

    kind: Literal["Usage"] = "Usage"
    input_tokens: int
    cached_tokens: int = 0


@dataclass(frozen=True, kw_only=True)
class Compacted:
    """A new fold (:class:`~nontainer.compaction.Fold`): the turns up to
    message ``through`` are replaced by ``summary`` in what the model is
    sent from here on. ``tokens_before`` is the request that crossed the
    budget, ``tokens_after`` the same request folded (estimated)."""

    kind: Literal["Compacted"] = "Compacted"
    through: str
    runs: int = 0
    first: str | None = None
    summary: str = ""
    tokens_before: int = 0
    tokens_after: int = 0

    @classmethod
    def of(cls, fold: Fold) -> Compacted:
        """The event for ``fold``."""
        return cls(
            through=fold.through,
            runs=fold.runs,
            first=fold.first,
            summary=fold.summary,
            tokens_before=fold.tokens_before,
            tokens_after=fold.tokens_after,
        )


@dataclass(frozen=True, kw_only=True)
class RunEnded:
    """Last, always: how the run ended, and why when it did not
    complete."""

    kind: Literal["RunEnded"] = "RunEnded"
    status: RunStatus
    message: str | None = None


TurnEvent = Union[
    RunStarted,
    TextDelta,
    ThinkingDelta,
    ToolStarted,
    Delivered,
    ToolEnded,
    Usage,
    Compacted,
    RunEnded,
]

TURN_EVENTS: tuple[type, ...] = (
    RunStarted,
    TextDelta,
    ThinkingDelta,
    ToolStarted,
    Delivered,
    ToolEnded,
    Usage,
    Compacted,
    RunEnded,
)


def event_from_dict(data: Mapping[str, Any]) -> TurnEvent:
    """The event a ``dataclasses.asdict`` of one reads back to, picked
    by its ``kind``. Raises ``ValueError`` for an unknown kind or a
    field that does not fit."""
    from .conformance.codec import load

    return load(TurnEvent, data)


# -- the turn -------------------------------------------------------------------

_KEEP: Any = object()


class Turn:
    """One turn on a workspace, from :meth:`Turns.begin` to :meth:`end`.

    ``run_id`` names the run. A loop that learns the id only once the
    run has started opens the turn without one and binds it then
    (:meth:`bind`). ``inbox`` is the session's :class:`~nontainer.inbox.Inbox`,
    whose notes :meth:`deliver` hands the model and the end settles.
    ``harness`` names the harness, which storing a run
    body needs (see :mod:`nontainer.conversation`).

    A turn is a context manager, sync or async. Leaving the block
    normally completes it; a ``CancelledError`` (or any other exception
    that is not an ``Exception``) cancels it, any other exception fails
    it, and the exception goes on either way. A block that ended the
    turn itself (:meth:`complete`, :meth:`interrupt`, :meth:`end`) is
    left alone on the way out. The async form ends the turn on a worker
    thread, except for a cancel: the loop may be closing under it, so
    that one ends inline.
    """

    def __init__(
        self,
        turns: Turns,
        run_id: str | None,
        *,
        resume: bool,
        inbox: Inbox | None,
        harness: str | None,
    ) -> None:
        self._turns = turns
        self._run_id = run_id
        self.resume = resume
        self.inbox = inbox
        self.harness = harness
        self.status: RunStatus | None = None
        """How the turn ended; ``None`` while it is open."""
        self.commit: str | None = None
        """The commit the end landed, if it landed one."""
        self.opened: list[Note] = []
        """The notes :meth:`opening` delivered, for a harness that sends
        the images they carry (``note.images``) with the opening."""
        self._opening_attempts: dict[str, bool] = {}
        watches = self._ws._watches
        self._watch_update: WatchUpdate | None = (
            watches.presented.get() if watches else None
        )
        self.scope = f"turn-{secrets.token_hex(6)}"
        """This attempt's scope, fresh for every turn (a resume of the
        same run included): the calls it starts are recorded under it
        (:attr:`Call.scope <nontainer.calltable.Call.scope>`), and
        ``CallTable.cancel(scopes=[turn.scope])`` stops them. A turn that
        ends cancelled or interrupted closes it itself."""
        self._ending = False
        self._unsent_ids: set[str] = set()
        self._unsent_lock = threading.Lock()

    def __repr__(self) -> str:
        state = self.status or "open"
        return f"<turn {self._run_id or '(unnamed)'} on {self._ws.session!r}: {state}>"

    @property
    def _ws(self) -> Workspace:
        return self._turns._ws

    @property
    def run_id(self) -> str | None:
        return self._run_id

    @property
    def open(self) -> bool:
        return self.status is None

    def bind(self, run_id: str) -> None:
        """Name the run, once: for a loop that mints the id itself."""
        if self._run_id is not None and self._run_id != run_id:
            raise ValueError(
                f"this turn's run is {self._run_id!r}; it cannot become {run_id!r}"
            )
        self._run_id = run_id
        table = self._ws._call_table
        if table is not None:
            try:
                table._bind_run(self.scope, run_id)
            except Exception:  # noqa: BLE001 - the calls stay findable by scope
                _logger.warning(
                    "naming run %s on its calls failed", run_id, exc_info=True
                )

    # -- delivery -----------------------------------------------------------

    def collect(self) -> list[Note]:
        """The notes to deliver on the tool result landing now: the
        inbox's queue. They are delivered from here, not settled. Empty
        without an inbox.

        To place the notes some other way, call this, render them
        yourself (``inbox.render(notes)``), and ``inbox.restore(notes)``
        if they cannot be sent; otherwise use :meth:`deliver`. Either
        way the notes from the person count as :attr:`unsent` until
        :meth:`sending`.
        """
        inbox = self.inbox
        if inbox is None:
            return []
        notes = inbox.drain()
        for attempt in self._opening_attempts:
            inbox._hold(attempt)
        self._mark_unsent(notes)
        return notes

    def _mark_unsent(self, notes: list[Note]) -> None:
        ids = {note.id for note in notes if note.kind == "principal"}
        if ids:
            with self._unsent_lock:
                self._unsent_ids |= ids

    def opening(self, *, vision: bool = True, woken: bool = True) -> str | None:
        """The message a WOKEN turn opens with: what is waiting to be
        delivered now, including held notes, rendered by the inbox; ``None``
        when nothing is. A turn started for its delegates' answers or a
        queued note, rather than by a prompt, sends this as its first
        message.

        The notes are delivered from here, as :meth:`deliver` delivers
        them: ``on_delivered`` is told, and they settle with the turn.
        Notes that cannot be rendered (a frame that raises) go back to
        the queue for the next turn, and this returns ``None``.

        The notes are kept as :attr:`opened`: a harness sends the images
        they carry with the message. ``vision=False`` is for a model that
        takes none, and the text then says they were left out. Pass
        ``woken=False`` when the person starts the turn to take only the
        held notes and include them alongside the person's prompt."""
        text, notes = self._open(vision, woken)
        if notes and self.inbox is not None:
            self.inbox.announce(notes, allow_async=False)
        return text

    async def aopening(self, *, vision: bool = True, woken: bool = True) -> str | None:
        """:meth:`opening`, awaiting what ``on_delivered`` returns. A
        cancel that lands while it waits puts the notes back, as
        :meth:`adeliver` does."""
        text, notes = self._open(vision, woken)
        if notes and self.inbox is not None:
            outcome = self.inbox.announce(notes, allow_async=True)
            if outcome is not None:
                try:
                    await outcome
                except Exception:  # noqa: BLE001 - the opening wins
                    _logger.warning("inbox on_delivered raised", exc_info=True)
                except BaseException:
                    self.inbox.restore(notes)
                    self.opened = []
                    self._watch_update = None
                    raise
        return text

    def _open(self, vision: bool, woken: bool) -> tuple[str | None, list[Note]]:
        self.opened = []
        inbox = self.inbox
        if inbox is None:
            return None, []
        ws = self._ws
        store = ws.store

        def origins() -> set[str]:
            assert store is not None
            _, specs, errors = store.schedules(ws.session, root=ws.root)
            return set(specs) | set(errors)

        attempt, notes = inbox._claim(
            held_only=not woken,
            require_trigger=woken,
            schedule_origins=origins
            if inbox._schedule_origins is None
            and store is not None
            and store.supports_schedules
            and not ws.frozen
            else None,
        )
        # Watches accompany a real opening only. They are regenerated from
        # conversation history, never queued or settled as inbox receipts.
        if ws._watches and self._watch_update is None and (notes or not woken):
            self._watch_update = ws._watches.opening()
            notes.extend(self._watch_update.notes)
        if not notes:
            return None, []
        try:
            text = inbox.render(notes, vision=vision)
            self._opening_attempts[attempt] = woken
            self.opened = notes
            self._mark_unsent(notes)
            return text, notes
        except Exception:  # noqa: BLE001 - the notes wait for the next turn
            self._watch_update = None
            _logger.warning(
                "%d note(s) could not be rendered for a woken turn; they stay "
                "queued for the next one",
                len(notes),
                exc_info=True,
            )
            inbox._requeue(attempt=attempt)
            return None, []

    def deliver(self, *, vision: bool = True) -> tuple[str, list[Note]]:
        """The notes queued now, rendered for a message of their own, and
        those notes; ``("", [])`` when there are none.

        A tool result is where a running agent reads new text, so this
        is where notes queued mid-turn reach it: call it as each tool
        result lands (not on one that raised, so the notes wait for the
        next), and send what it returns in a user message after the
        round's tool results (the text of several results joined, then
        the images the notes carry, ``note.images``). That is the slot a
        model reads as someone speaking, where text inside a tool result
        can read as the tool's output, or as an injection.

        The notes are delivered, not settled: the turn's end settles
        them, or puts them back for the next turn when it can't store
        the run. Notes that cannot be rendered (a frame that
        raises) go back to the queue. The inbox's ``on_delivered`` hears
        of the notes; an awaitable it returns is discarded here, so use
        :meth:`adeliver` from a loop.

        Until :meth:`sending`, the notes from the person count as
        :attr:`unsent`: the model is sent them only once the round's
        other calls end, so one detaches those calls, and ends a
        delegate wait, as one still queued does. ``vision=False`` is for
        a model that takes no images, and the text then says they were
        left out.
        """
        text, notes = self._attach(vision)
        if notes and self.inbox is not None:
            self.inbox.announce(notes, allow_async=False)
        return text, notes

    async def adeliver(self, *, vision: bool = True) -> tuple[str, list[Note]]:
        """:meth:`deliver`, awaiting what ``on_delivered`` returns.

        A cancel that lands while it waits on the callback puts the notes
        back in the queue before it goes on: the message carrying them was
        never sent, so the model has not read them, and the turn's end
        must not settle them.
        """
        text, notes = self._attach(vision)
        if notes and self.inbox is not None:
            outcome = self.inbox.announce(notes, allow_async=True)
            if outcome is not None:
                try:
                    await outcome
                except Exception:  # noqa: BLE001 - the tool result wins
                    _logger.warning("inbox on_delivered raised", exc_info=True)
                except BaseException:
                    self.inbox.restore(notes)
                    raise
        return text, notes

    def sending(self) -> None:
        """The model is being sent every note delivered so far: call it
        as each model request goes out, the first included. None of them
        counts as :attr:`unsent` any more."""
        with self._unsent_lock:
            self._unsent_ids.clear()

    @property
    def unsent(self) -> frozenset[str]:
        """The ids of the notes from the person (``principal`` notes)
        this turn delivered that the model has not been sent yet: they
        still count as waiting, so a forked call detaches for them and a
        delegate wait ends, as for a queued one. Delivered since the
        last :meth:`sending`."""
        with self._unsent_lock:
            return frozenset(self._unsent_ids)

    def _attach(self, vision: bool) -> tuple[str, list[Note]]:
        notes = self.collect()
        if not notes or self.inbox is None:
            return "", []
        try:
            return self.inbox.render(notes, vision=vision, marked=False), notes
        except Exception:  # noqa: BLE001 - the tool result wins
            _logger.warning(
                "%d note(s) could not be rendered for a tool result; they stay "
                "queued for the next one",
                len(notes),
                exc_info=True,
            )
            self.inbox.restore(notes)
            return "", []

    # -- ending -------------------------------------------------------------------

    def complete(self, *, body: Any = None, record: Any = _KEEP) -> str | None:
        """End the turn ``completed``. See :meth:`end`."""
        return self.end("completed", body=body, record=record)

    def interrupt(
        self, message: str, *, body: Any = None, record: Any = _KEEP
    ) -> str | None:
        """End the turn ``interrupted``: an error the harness will resume
        from, with ``ws.turn(run_id, resume=True)``. See :meth:`end`."""
        return self.end("interrupted", body=body, record=record, message=message)

    def end(
        self,
        status: RunStatus,
        *,
        body: Any = None,
        record: Any = _KEEP,
        message: str | None = None,
    ) -> str | None:
        """End the turn; the id of the commit that landed, or ``None``.

        In order: the run's ``body`` is stored under the run's id when
        one is given (and the harness's session ``record`` with it, or
        removed with ``None``), the run joining the conversation's index;
        the inbox's delivered notes are settled; and one commit lands
        with everything the turn left staged, stamped ``{"tool":
        "turn", "runs": {run_id: status}}`` (with ``"message"`` when one
        is given). Nothing is committed when nothing changed, or on a
        workspace that takes no commits.

        When storing the run raises, the stored conversation is left as
        it was, and the delivered notes go back in the queue rather
        than being settled: no stored run holds them, so
        the next delivery carries them again. The error is raised as
        before.

        A cancelled or failed run should be kept with a closing note,
        so the model remembers the work it did before the cut. The note
        is in the harness's own format, so the harness adds it to the
        body (or its own storage) before ending.

        A status that is not a :data:`RunStatus` is refused before
        anything happens, and the turn stays open for a valid end. A turn
        ends once: a second end is refused, including one racing the
        first from another thread. Once the end has begun, the
        workspace's turn slot is released whatever happens, so an end
        that raises does not leave the workspace refusing turns. The
        slot is released before the workspace lock is, so whatever waits
        on that lock sees the turn gone.
        """
        if status not in RUN_STATUSES:
            raise ValueError(f"not a run status: {status!r}")
        with self._turns._lock:
            if self.status is not None:
                raise RuntimeError(f"this turn already ended {self.status!r}")
            if self._ending:
                raise RuntimeError("this turn already ended: another end is landing it")
            self._ending = True
        ws = self._ws
        if status in ("cancelled", "interrupted"):
            # Before the lock: a call running in place holds it until a
            # kill stops it.
            self._close_scope()
        with ws.lock:
            try:
                if body is not None or record is not _KEEP:
                    try:
                        self._store(body, record)
                    except BaseException:
                        # No stored run holds what the model was told,
                        # so the next delivery tells it again.
                        if self.inbox is not None:
                            self.inbox._requeue()
                            self._finish_opening(status, stored=False)
                        raise
                if self.inbox is not None:
                    self.inbox.settle()
                    self._finish_opening(status)
                info: dict[str, Any] = {"tool": "turn"}
                if self._run_id is not None:
                    info["runs"] = {self._run_id: status}
                if message:
                    info["message"] = message
                update = self._watch_update if status == "completed" else None
                with update.stage(ws) if update else nullcontext():
                    if not ws.frozen and ws.caps.versioned and ws.uncommitted:
                        self.commit = ws.commit(info=info)
            finally:
                self.status = status
                self._turns._release(self)
        return self.commit

    def _finish_opening(self, status: RunStatus, *, stored: bool = True) -> None:
        """Settle or restore the notes held in the run's own message."""
        inbox = self.inbox
        assert inbox is not None
        table = self._ws.call_table
        tool_calls = None
        if status == "failed" and any(self._opening_attempts.values()):
            tool_calls = (
                sum(row.scope == self.scope for row in table.calls()) if table else 0
            )
        for attempt, woken in self._opening_attempts.items():
            if not stored or (woken and status == "failed"):
                inbox._requeue(
                    attempt=attempt, tool_calls=tool_calls if woken else None
                )
            else:
                inbox.settle(attempt=attempt)

    def _close_scope(self) -> None:
        """Stop the calls this attempt started, and refuse any it starts
        from now on (``CallTable.cancel``)."""
        table = self._ws._call_table
        if table is None:
            return
        try:
            table.cancel(scopes=[self.scope])
        except Exception:  # noqa: BLE001 - the turn ends regardless
            _logger.warning(
                "closing turn %s's scope failed", self._run_id, exc_info=True
            )

    def _store(self, body: Any, record: Any) -> None:
        if self._run_id is None:
            raise ValueError("storing a run needs its id: bind it first")
        kv = self._ws.provider.kv
        kwargs: dict[str, Any] = {}
        if record is not _KEEP:
            kwargs["record"] = record
        previous = conversation._for_upsert(kv, [self._run_id])
        index = previous
        harness = self.harness or (index.harness if index is not None else None)
        if harness is None:
            raise ValueError("storing a run needs the harness's name: harness=")
        if index is not None and index.harness != harness:
            raise NotSupportedError(
                f"this branch holds a conversation {index.harness!r} wrote; "
                f"{harness!r} cannot add a run to it"
            )
        if index is None:
            index = Index(harness=harness, session=self._ws.session)
        runs = index.runs
        if self._run_id not in runs:
            runs = (*runs, self._run_id)
        index = replace(index, harness=harness, session=self._ws.session, runs=runs)
        conversation._write_upsert(
            kv,
            previous,
            index,
            runs={self._run_id: body} if body is not None else None,
            **kwargs,
        )

    # -- the context manager --------------------------------------------------

    def __enter__(self) -> Turn:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        if self.status is not None or self._ending:
            return False
        if exc_type is None:
            status: RunStatus = "completed"
            message = None
        elif not issubclass(exc_type, Exception):
            status, message = "cancelled", "cancelled"
        else:
            status, message = "failed", f"{exc_type.__name__}: {exc}"
        try:
            self.end(status, message=message)
        except Exception:
            if exc_type is None:
                raise
            # the block's own exception is the one to see
            _logger.warning("ending turn %s failed too", self._run_id, exc_info=True)
        return False

    async def __aenter__(self) -> Turn:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        if self.status is not None or self._ending:
            return False
        if exc_type is not None and not issubclass(exc_type, Exception):
            return self.__exit__(exc_type, exc, tb)
        await asyncio.to_thread(self.__exit__, exc_type, exc, tb)
        return False


class Turns:
    """A workspace's turns (``ws.turns``): at most one open at a time."""

    def __init__(self, ws: Workspace) -> None:
        self._ws = ws
        self._lock = threading.Lock()
        self._current: Turn | None = None
        self._stopped: Turn | None = None

    @property
    def current(self) -> Turn | None:
        """The open turn, or ``None``."""
        return self._current

    def for_call(self) -> Turn | None:
        """The turn a call starting now belongs to, whose scope and run
        its row records: the open turn; with none open, the last turn if
        it was stopped (ended cancelled or interrupted), so a tool call
        still on its way from it finds that scope closed rather than
        running outside any turn; else ``None``."""
        with self._lock:
            return self._current if self._current is not None else self._stopped

    def begin(
        self,
        run_id: str | None = None,
        *,
        resume: bool = False,
        inbox: Inbox | None = None,
        harness: str | None = None,
    ) -> Turn:
        """Open a turn; see :class:`Turn`.

        Refused with :class:`~nontainer.TurnInProgress` while another
        turn is open on this workspace. ``resume`` continues the run
        ``run_id`` in place, which the conversation must hold: an
        interrupted run keeps its id and what it had recorded.
        """
        ws = self._ws
        ws._check_open()
        if resume:
            if run_id is None:
                raise ValueError("resuming a run names it: run_id=")
            index = conversation.read_index(ws.provider.kv)
            if index is None or run_id not in index.runs:
                raise ValueError(
                    f"session {ws.session!r} holds no run {run_id!r} to resume"
                )
        with self._lock:
            if self._current is not None:
                raise TurnInProgress(
                    f"turn {self._current.run_id or '(unnamed)'} is still open on "
                    f"session {ws.session!r}; end it before beginning another"
                )
            self._current = Turn(
                self,
                run_id,
                resume=resume,
                inbox=inbox,
                harness=harness,
            )
            self._stopped = None
            return self._current

    def _release(self, turn: Turn) -> None:
        with self._lock:
            if self._current is turn:
                self._current = None
                stopped = turn.status in ("cancelled", "interrupted")
                self._stopped = turn if stopped else None
