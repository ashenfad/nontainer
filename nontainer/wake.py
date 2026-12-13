"""What comes next after a turn ends: the wake policy, without a loop.

A session's inbox can hold notes nobody delivered: a message the person
sent after the agent's last tool call, a delegate's answer that landed
once the turn was over, an event. Something has to decide whether those
start another turn, and the rules turn out to be the same for every
embedder:

- **A message from the principal starts the next turn.** The person (or,
  for a delegate, the parent) said something the agent has not read; it
  is the next turn's message, and saying it refills the wake budget.
- **Answers and events alone wake the agent.** A woken
  turn can delegate again, and that delegate's answer wakes it again,
  with nobody in the loop. An embedder can set a ``budget`` and choose
  whether it grows back with time. Running out is said once.
- **A turn that was stopped stays stopped.** A cancelled or interrupted
  turn disables waking until the principal speaks. A failed woken turn
  retries after a delay. Three failures in a row disable waking and
  leave the notes for the principal's next turn.

:class:`Wake` holds that state and :meth:`Wake.next` reads the inbox and
says what comes next. It starts nothing: the embedder runs the turn it
is told to (opening it with ``turn.opening()``, which delivers the
notes and settles them with the turn, or sending what :meth:`Wake.take`
takes as the turn's own message), and tells the policy how that turn
ended. :func:`nontainer.sessions.until_settled` is one loop built
on it.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .inbox import Inbox, Note

WAKE_BUDGET = None
_BACKOFF = (60, 300, 900)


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
    one of the budget's."""

    notes: tuple[Note, ...] = field(default=())


@dataclass(frozen=True)
class Spent:
    """The wake budget is spent or repeated failures turned waking off.

    ``say`` tells the embedder when to announce the reason once.
    """

    notes: tuple[Note, ...] = field(default=())
    say: bool = False
    reason: Literal["budget", "failed"] = "budget"


@dataclass(frozen=True)
class NotYet:
    """Notes are waiting and time can unblock them at ``at`` (Unix seconds)."""

    at: float


Decision = Idle | Message | Woken | Spent | NotYet


class Wake:
    """The wake policy for one session; see the module docs.

    The default ``budget=None`` is unbounded. A schedule that re-arms
    itself can start turns indefinitely, so a host offering schedules
    can set a budget to bound model spend. ``0`` turns waking off.
    ``regain_every`` gives one wake back per interval in seconds, up to
    the budget. ``refill=False`` is for a loop whose principal is
    not a person (a delegate's, whose principal is its parent): a
    principal note does not refill the budget, and the turn it starts is
    one of the budget's too, so nothing that keeps leaving notes can
    keep the loop going. Not thread-safe: one session's turns run one at
    a time, and so do the calls a loop makes here between them.
    """

    def __init__(
        self,
        budget: int | None = WAKE_BUDGET,
        *,
        refill: bool = True,
        regain_every: float | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        if budget is not None and budget < 0:
            raise ValueError(f"a wake budget is 0 or more: {budget}")
        if regain_every is not None and not (
            math.isfinite(regain_every) and regain_every > 0
        ):
            raise ValueError("regain_every must be finite and positive")
        self.budget = budget
        self.refill = refill
        self.regain_every = regain_every
        self._clock = now or time.time
        self.left = budget
        self.on = True
        self._said = False
        self._last_gain = self._clock()
        self._woken = False
        self._failures = 0
        self._retry_at = 0.0
        self._taken: tuple[Inbox, str] | None = None

    def __repr__(self) -> str:
        state = "on" if self.on else "off"
        left = "unbounded" if self.budget is None else f"{self.left}/{self.budget} left"
        return f"<wake {state}: {left}>"

    def heard(self) -> None:
        """The principal spoke: waking is on again, with a full budget."""
        self.on = True
        self.left = self.budget
        self._said = False
        self._last_gain = self._clock()
        self._woken = False
        self._failures = 0
        self._retry_at = 0.0

    def ended(
        self, status: str, *, tool_calls: int = 0, woken: bool | None = None
    ) -> None:
        """Report how the turn ended and finish any notes from :meth:`take`.

        ``woken`` is inferred from the most recent turn decision unless
        supplied by the host. ``tool_calls`` describes what a failed
        woken turn did so its notes can be marked on re-delivery.
        """
        was_woken = self._woken if woken is None else woken
        if self._taken is not None:
            inbox, attempt = self._taken
            if was_woken and status == "failed":
                inbox._requeue(attempt=attempt, tool_calls=tool_calls)
            else:
                inbox.settle(attempt=attempt)
            self._taken = None
        self._woken = False
        if was_woken and status == "failed":
            self._failures += 1
            if self._failures <= len(_BACKOFF):
                self._retry_at = self._clock() + _BACKOFF[self._failures - 1]
            if self._failures >= len(_BACKOFF):
                self.on = False
                self._said = False
        elif status in ("cancelled", "interrupted", "failed"):
            self._failures = 0
            self._retry_at = 0.0
            self.on = False
        elif status == "completed":
            self._failures = 0
            self._retry_at = 0.0

    def next(self, inbox: Inbox | None) -> Decision:
        """What comes next, read off what ``inbox`` holds pending.

        Taking a ``Message`` refills the budget, as the principal speaking does
        (with ``refill=False`` it spends one instead); taking a
        ``Woken`` spends one. Nothing is delivered here: the turn that
        follows does that.
        """
        if not self.on and (self._failures < len(_BACKOFF) or self._said):
            return Idle()
        pending = inbox.pending() if inbox is not None else []
        if pending and all(n.passive for n in pending):
            return Idle()
        principal = [n for n in pending if n.kind == "principal"]
        others = [n for n in pending if n.kind != "principal"]
        waiting = tuple(others + principal)
        if not self.on:
            self._said = True
            return Spent(waiting, say=True, reason="failed")
        if principal and self.refill:
            self.heard()
            return Message(waiting)
        if not waiting:
            return Idle()
        now = self._clock()
        self._regain(now)
        if self.budget == 0 and self.refill:
            return Idle()  # waking is off by setting, not by a budget run out
        ready_at = self._retry_at
        if self.left == 0:
            if self.regain_every is None or self.budget == 0:
                say, self._said = not self._said, True
                return Spent(waiting, say=say)
            ready_at = max(ready_at, self._last_gain + self.regain_every)
        if ready_at > now:
            return NotYet(ready_at)
        if self.left is not None:
            if self.left == self.budget:
                self._last_gain = now
            self.left -= 1
        self._woken = not principal
        return Woken(waiting) if self._woken else Message(waiting)

    def _regain(self, now: float) -> None:
        if self.regain_every is None or self.left is None or self.budget is None:
            return
        if self.left >= self.budget:
            return
        earned = int((now - self._last_gain) // self.regain_every)
        if earned > 0:
            self.left = min(self.budget, self.left + earned)
            self._last_gain += earned * self.regain_every

    def take(
        self, inbox: Inbox | None, decision: Decision, *, vision: bool = True
    ) -> tuple[str, list[Note]]:
        """Take what is waiting for a turn that sends it as its own
        message; returns the message's text and the notes taken.

        For ``Message`` and ``Woken``. What is pending now is drained
        into its own attempt, so a tool result or ``inbox.begin()``
        cannot take it. A ``Message`` settles at once. A woken turn's
        notes are kept until :meth:`ended` so a failure can requeue them.
        The text is the answers and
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
        and for ``Idle``, ``NotYet`` and ``Spent``, which start nothing. Notes that
        cannot be rendered (a frame that raises) go back in the queue,
        where they stood, and the error goes on.

        The text names the images the notes carry, which the embedder
        sends with the message (``note.images``); ``vision=False`` is for
        a model that takes none, and the text then says they were left
        out.
        """
        if inbox is None or not isinstance(decision, (Message, Woken)):
            return "", []
        attempt, notes = inbox._claim(require_trigger=True)
        if not notes:
            return "", []
        others = [n for n in notes if n.kind != "principal"]
        principal = [n for n in notes if n.kind == "principal"]
        try:
            rendered = inbox.render(others, vision=vision)
        except BaseException:
            inbox._requeue(attempt=attempt)
            raise
        if principal and self.refill:
            self.heard()
        if isinstance(decision, Woken) and not principal:
            self._woken = True
            self._taken = inbox, attempt
        else:
            self._woken = False
            inbox.settle(attempt=attempt)
        from .inbox import images_line

        words = "\n\n".join(
            "\n".join(part for part in (n.text, images_line(n, vision=vision)) if part)
            for n in principal
        )
        text = "\n\n".join(part for part in (rendered, words) if part)
        return text, others + principal
