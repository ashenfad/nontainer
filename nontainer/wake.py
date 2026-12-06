"""What comes next after a turn ends: the wake policy, without a loop.

A session's inbox can hold notes nobody delivered: a message the person
sent after the agent's last tool call, a delegate's answer that landed
once the turn was over, an event. Something has to decide whether those
start another turn, and the rules turn out to be the same for every
embedder:

- **A message from the principal starts the next turn.** The person (or,
  for a delegate, the parent) said something the agent has not read; it
  is the next turn's message, and saying it refills the wake budget.
- **Answers and events alone wake the agent, within a budget.** A woken
  turn can delegate again, and that delegate's answer wakes it again,
  with nobody in the loop; ``budget`` bounds how many such turns run
  before the principal speaks. Running out is said once.
- **A turn that was stopped stays stopped.** After a turn ends without
  completing (cancelled, failed, interrupted) nothing starts another on
  the principal's behalf, queued messages included, until the principal
  speaks again.

:class:`Wake` holds that state and :meth:`Wake.next` reads the inbox and
says what comes next. It starts nothing: the embedder runs the turn it
is told to (opening it with ``turn.opening()``, which delivers the
notes and settles them with the turn, or sending what :meth:`Wake.take`
takes as the turn's own message), and tells the policy how that turn
ended. :func:`nontainer.sessions.until_settled` is one loop built
on it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .inbox import Inbox, Note

#: How many turns answers and events may start before the principal
#: speaks again, unless the policy is told otherwise.
WAKE_BUDGET = 10


@dataclass(frozen=True)
class Idle:
    """Nothing to start: nothing is waiting, or waking is off."""


@dataclass(frozen=True)
class Message:
    """The principal said something the agent has not read: start the
    next turn with it. ``notes`` is everything waiting, answers and
    events first, then the principal's notes; :attr:`text` is the
    principal's words alone. An embedder that sends the principal's
    words as the turn's own message takes the notes with
    :meth:`Wake.take`, so the turn's first tool result does not deliver
    them again."""

    notes: tuple[Note, ...] = field(default=())

    @property
    def text(self) -> str:
        return "\n\n".join(n.text for n in self.notes if n.kind == "principal")


@dataclass(frozen=True)
class Woken:
    """Only answers and events are waiting: start a woken turn for them,
    one of the budget's. ``notes`` is empty when what is waiting is
    outside the inbox (``answers_waiting``)."""

    notes: tuple[Note, ...] = field(default=())


@dataclass(frozen=True)
class Spent:
    """Answers or events are waiting and the budget is spent: they wait
    for the principal. ``say`` is true the first time since the budget
    was last refilled, so the embedder says so once."""

    notes: tuple[Note, ...] = field(default=())
    say: bool = False


Decision = Idle | Message | Woken | Spent


class Wake:
    """The wake policy for one session; see the module docs.

    ``budget`` is how many turns answers and events may start before the
    principal speaks again; ``0`` turns waking off, so they always wait
    for the principal. ``refill=False`` is for a loop whose principal is
    not a person (a delegate's, whose principal is its parent): a
    principal note does not refill the budget, and the turn it starts is
    one of the budget's too, so nothing that keeps leaving notes can
    keep the loop going. Not thread-safe: one session's turns run one at
    a time, and so do the calls a loop makes here between them.
    """

    def __init__(self, budget: int = WAKE_BUDGET, *, refill: bool = True) -> None:
        if budget < 0:
            raise ValueError(f"a wake budget is 0 or more: {budget}")
        self.budget = budget
        self.refill = refill
        self.left = budget
        self.on = True
        self._said = False

    def __repr__(self) -> str:
        state = "on" if self.on else "off"
        return f"<wake {state}: {self.left}/{self.budget} left>"

    def heard(self) -> None:
        """The principal spoke: waking is on again, with a full budget."""
        self.on = True
        self.left = self.budget
        self._said = False

    def ended(self, status: str) -> None:
        """A turn ended with ``status`` (a ``RunStatus``). A turn that did
        not complete (cancelled, failed, or interrupted and waiting to be
        resumed) turns waking off until the principal speaks: a stopped
        session must stay stopped, an answer arriving must not take the
        stop back, and a run to resume is not one to start afresh."""
        if status in ("cancelled", "failed", "interrupted"):
            self.on = False

    def next(self, inbox: Inbox | None, *, answers_waiting: bool = False) -> Decision:
        """What comes next, read off what ``inbox`` holds pending.

        ``answers_waiting`` says answers are waiting outside the inbox
        too (a ``Sessions`` built without one, whose answers ``take``
        collects): they count as the inbox's answers do. Taking a
        ``Message`` refills the budget, as the principal speaking does
        (with ``refill=False`` it spends one instead); taking a
        ``Woken`` spends one. Nothing is delivered here: the turn that
        follows does that.
        """
        if not self.on:
            return Idle()
        pending = inbox.pending() if inbox is not None else []
        principal = [n for n in pending if n.kind == "principal"]
        others = [n for n in pending if n.kind != "principal"]
        waiting = tuple(others + principal)
        if principal and self.refill:
            self.heard()
            return Message(waiting)
        if not waiting and not answers_waiting:
            return Idle()
        if self.left > 0:
            self.left -= 1
            return Message(waiting) if principal else Woken(waiting)
        if self.budget == 0 and self.refill:
            return Idle()  # waking is off by setting, not by a budget run out
        say, self._said = not self._said, True
        return Spent(waiting, say=say)

    def take(
        self, inbox: Inbox | None, decision: Decision, *, vision: bool = True
    ) -> tuple[str, list[Note]]:
        """Take what is waiting for a turn that sends it as its own
        message; returns the message's text and the notes taken.

        For ``Message`` and ``Woken``. What is pending now is drained and
        settled at once: the notes are the run's own message, which a
        retry of the run keeps, so no tool result delivers them and no
        ``inbox.begin()`` puts them back. The text is the answers and
        events rendered and framed as ``inbox.render`` does, then the
        principal's words as plain text: answers come first, and the
        message is the instruction. A ``Woken`` turn's text is its
        rendered notes alone, unless a principal note arrived since.

        The notes are what the drain got, not ``decision.notes``:
        another process may have delivered some in between, and more may
        have arrived. Taking a principal note is the principal speaking,
        so it refills the budget as :meth:`heard` does (unless
        ``refill=False``). ``on_delivered`` is not told: the notes ride
        on no tool result, and the embedder records the message it sends.

        ``("", [])`` when nothing is left, when ``inbox`` is ``None``,
        and for ``Idle`` and ``Spent``, which start nothing; a ``Woken``
        for answers outside the inbox (``answers_waiting``) takes nothing
        here either. Notes that cannot be rendered (a frame that raises)
        go back to the front of the queue and the error goes on.

        The text names the images the notes carry, which the embedder
        sends with the message (``note.images``); ``vision=False`` is for
        a model that takes none, and the text then says they were left
        out.
        """
        if inbox is None or not isinstance(decision, (Message, Woken)):
            return "", []
        attempt, notes = inbox.claim()
        if not notes:
            return "", []
        others = [n for n in notes if n.kind != "principal"]
        principal = [n for n in notes if n.kind == "principal"]
        try:
            rendered = inbox.render(others, vision=vision)
        except BaseException:
            inbox.requeue(attempt=attempt)
            raise
        inbox.settle(attempt=attempt)
        if principal and self.refill:
            self.heard()
        from .inbox import images_line

        words = "\n\n".join(
            "\n".join(part for part in (n.text, images_line(n, vision=vision)) if part)
            for n in principal
        )
        text = "\n\n".join(part for part in (rendered, words) if part)
        return text, others + principal
