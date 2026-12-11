"""The scenario format: what a harness is asked to do, and what must
come of it.

A :class:`Scenario` runs a harness on a real nontainer workspace with a
scripted model in place of the LLM. Its acts are turns (each a prompt
and the model's script), checkouts and forks between them. Its
expectations are normalized observations: how each turn ended and the
kinds of event it streamed, the files, the stored runs, the commits,
the inbox. Exact text, token counts and timing are not asserted,
because they legitimately differ between harnesses.

**The scripted model is the clock.** A turn's ``steps`` are model
replies (:class:`ModelStep`) with outside events (:class:`EventStep`)
between them. An event fires when the model is asked for the reply
after it, before that reply is returned: "cancel after the first tool
call" is a cancel step after the step that calls the tool. An event can
also be an act of its own, fired between turns. No threads, no sleeps,
and every harness gets the same timing.

**A gated call ends when the script says.** The runner gives every
session a ``gate <name>`` terminal command that blocks until a
``call_ends`` event releases it (or the scenario ends), and exits 130
once the call running it is stopped. A call that runs one is still
running for as long as the script wants, which is how a scenario puts a
call in the background and decides when it ends.

Scenarios are written here in Python, with the builders below, and
exported as JSON (one file per scenario, by
``nontainer.conformance.export``) for harnesses in other languages.
Every member of a union carries a ``kind``, because JSON loses the
class; :mod:`~nontainer.conformance.codec` reads them back.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from ..turns import RunStatus

__all__ = [
    "CAPABILITIES",
    "Checkout",
    "CommitExp",
    "CallExp",
    "Delegate",
    "DelegateExp",
    "EventStep",
    "Expect",
    "FoldExp",
    "Fork",
    "InboxExp",
    "ModelStep",
    "RunExp",
    "Scenario",
    "ToolCall",
    "Turn",
    "TurnExp",
    "World",
    "asks",
    "call_ends",
    "calls",
    "cancel",
    "checkout",
    "delegate",
    "delegate_answers",
    "fails",
    "fork",
    "gated",
    "queue_note",
    "queue_schedule_note",
    "resume",
    "says",
    "stop_call",
    "summarizes",
    "thinks",
    "turn",
    "wake",
    "writes",
]

CAPABILITIES: dict[str, str] = {
    "resume": "continues an interrupted run in place, keeping what it holds",
    "keeps-aborted-runs": (
        "stores a cancelled or failed run with the messages it had, so it "
        "can be kept with a closing note"
    ),
    "compaction": (
        "past a token budget, folds earlier turns into a summary in what the "
        "model is sent, recording each fold in __compaction__/"
    ),
    "delegation": (
        "exposes the sessions tool over a helper the runner builds, delivers "
        "a delegate's answer on the next tool result, and runs a woken turn "
        "that opens with what is waiting"
    ),
    "detach": (
        "runs a terminal call on a fork that comes back as a stand-in once a "
        "note from the person has waited while it runs, delivers that note "
        "with the stand-in, tells how the call ended in a note in the inbox, "
        "and runs a woken turn that opens with what is waiting"
    ),
}
"""What a scenario may need beyond the base contract, by name. A
harness declares the ones it has; a scenario that needs one it lacks
does not apply to it."""


# -- the model's script ---------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class ToolCall:
    """One tool call in a model reply."""

    name: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class ModelStep:
    """One model reply: text, reasoning, tool calls, or a failure.

    ``fail`` makes the call raise instead of replying: ``"provider"``
    with a provider error (an overloaded endpoint, say), which a
    harness may resume from; ``"error"`` with any other exception.

    ``input_tokens`` is the size of the request this reply answers, as
    a provider reports it (0 reports nothing): how a scenario puts a
    conversation over a compaction budget.
    """

    kind: Literal["model"] = "model"
    text: str = ""
    thinking: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    fail: Literal["", "provider", "error"] = ""
    input_tokens: int = 0


@dataclass(frozen=True, kw_only=True)
class EventStep:
    """Something from outside the loop, fired when the model is asked
    for the next reply.

    ``cancel`` stops the run in flight. ``queue_note`` queues ``text``
    in the session's inbox, as a person typing mid-turn does.
    ``schedule_failure`` and ``schedule_wake`` queue held notes from a
    fire of the scenario's ``check`` schedule, one in each frame.
    ``delegate_answers`` releases the delegate named ``text`` and waits
    until its answer lands, so the next tool result is where it arrives.
    ``call_ends`` releases the gate named ``text`` and waits until the
    call running it has ended on the session's call table, which puts
    the note telling of a detached call's end in the inbox first.
    ``stop_call`` kills that call through the call table, as ``ws-ps
    kill`` or a host's stop button does, and waits the same way.

    As an act of its own, an event fires between turns; ``cancel`` has
    no run to stop there, and is refused.
    """

    kind: Literal["event"] = "event"
    what: Literal[
        "cancel",
        "queue_note",
        "delegate_answers",
        "call_ends",
        "stop_call",
        "schedule_failure",
        "schedule_wake",
    ]
    text: str = ""


Step = ModelStep | EventStep


@dataclass(frozen=True, kw_only=True)
class Delegate:
    """A delegate's script: its model's replies in order, across the
    task's turn and every woken turn after it, and how many woken turns
    it may take (``wakes``) before it answers with what it has.

    A delegate starts held: it runs once a ``delegate_answers`` event
    releases it (or when the scenario ends), so where its answer lands
    in its asker's turn is fixed by the script, not by timing."""

    steps: tuple[Step, ...] = ()
    wakes: int = 3


# -- acts -----------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class Turn:
    """One turn: ``prompt`` and the model's script for it.

    With ``resume``, the turn continues the last turn's interrupted run
    in place instead of starting a new one, and has no prompt. With
    ``woken``, it is a woken turn: no prompt, and it opens with what is
    waiting to be delivered (``HarnessSession.wake``).
    """

    kind: Literal["turn"] = "turn"
    prompt: str = ""
    resume: bool = False
    woken: bool = False
    steps: tuple[Step, ...] = ()


@dataclass(frozen=True, kw_only=True)
class Checkout:
    """Check out the commit the ``after_turn``-th turn (counting from 1)
    ended on: the files and the conversation as they stood then.

    The turns after it are cut, as a host's edit cuts them, and the
    runner (the host here) first unsays them on the session's call
    table (``CallTable.unsay(runs)``), by the run ids their ``RunStarted`` events named,
    leaving out any a kept turn also ran under (a resume continues a
    run in place). A call or delegate they started is stopped without
    a note, and a note one left pending is withdrawn."""

    kind: Literal["checkout"] = "checkout"
    after_turn: int


@dataclass(frozen=True, kw_only=True)
class Fork:
    """Fork the session as ``name`` and carry on in the fork. ``full``
    carries the conversation, ``fresh`` starts the fork without one."""

    kind: Literal["fork"] = "fork"
    name: str
    inherit: Literal["full", "fresh"] = "full"


Act = Turn | Checkout | Fork | EventStep


# -- the world --------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class World:
    """The workspace a scenario starts in: files by path."""

    files: dict[str, str] = field(default_factory=dict)


# -- expectations -------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class TurnExp:
    """How one turn ended, and what it streamed.

    ``events`` are :class:`~nontainer.turns.TurnEvent` kinds in order,
    normalized: consecutive deltas of one kind are one entry, ``Usage``
    is left out (not every harness reports it), a failed tool reads
    ``ToolEnded:error``, and the last entry names the ending, as in
    ``RunEnded:cancelled``. ``None`` leaves the stream unchecked.
    """

    status: RunStatus
    events: tuple[str, ...] | None = None
    folded: bool | None = None
    """Whether the turn's last model request was sent the summary of the
    fold in force (and no other) in place of the turns it covers, the
    first turn's prompt among them, or no summary at all; ``None``
    leaves it unchecked."""
    notes_apart: tuple[str, ...] = ()
    """Texts of notes the turn's last model request carries outside the
    tool results: in a user or system message, and in no tool result.
    A note delivered mid-turn goes in a message of its own after the
    round's tool results, where a model reads it as someone speaking."""


@dataclass(frozen=True, kw_only=True)
class RunExp:
    """One run of the stored conversation: whether it closes with a
    note saying the turn ended early, and how many tool results it
    keeps (``None``: unchecked)."""

    closing_note: bool = False
    tool_results: int | None = None


@dataclass(frozen=True, kw_only=True)
class CommitExp:
    """One commit: the tool its stamp names, and the statuses of the
    runs it records (a run commit's; empty for a tool's commit)."""

    tool: str
    runs: tuple[RunStatus, ...] = ()


@dataclass(frozen=True, kw_only=True)
class InboxExp:
    """The session's inbox at the end: notes still queued, and notes
    delivered but not yet settled."""

    pending: int = 0
    delivered: int = 0


@dataclass(frozen=True, kw_only=True)
class DelegateExp:
    """One delegate, by the name it was asked under: how its answer
    came back (its ``status``, and words its text must hold), and how
    its turns ended: the woken turns it took (``None``: unchecked) and
    the delegates of its own it answered without hearing from.

    ``killed`` is a delegate a stop reached (a kill of its row, or the
    stop of the turn that asked); its asker was told, in a note, that
    it stopped before it answered. ``unsaid`` is one asked in a turn a
    checkout cut: no answer came back, and its helper no longer lists
    it."""

    status: Literal["answered", "declined", "capped", "failed", "killed", "unsaid"] = (
        "answered"
    )
    mentions: tuple[str, ...] = ()
    wakes: int | None = None
    unread: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class CallExp:
    """One gated call, by its gate's name: what became of its row on the
    session's call table (``state``), whether it came back to the agent
    as a stand-in while it ran (``detached``), and whether the agent was
    told how it ended in a note (``told``).

    A note that was told must read as every harness writes it, which is
    what a host parses to show how a call ended::

        Call <id> (<tool>: <command>) <how> after <took>. Its result:
        <its result>

    ``<how>`` is ``finished``, ``ended with an error``, ``was stopped``
    (a stopped call's), or ``failed`` (whose head goes on ``and returned
    no result: <error>``); ``<took>`` is seconds, as ``1.2 s``. A held
    call's note carries a line of its own saying where its change is
    kept: ``[this call's changes were NOT applied to the workspace: …
    They are held on session <name>.]``."""

    state: Literal["done", "held", "killed", "failed"] = "done"
    detached: bool = True
    told: bool = True


@dataclass(frozen=True, kw_only=True)
class FoldExp:
    """One fold recorded in the workspace's ``__compaction__/`` plane:
    how many turns it covers, and whether it is over a range in the
    middle (``first`` set) rather than from the start."""

    runs: int
    ranged: bool = False


@dataclass(frozen=True, kw_only=True)
class Expect:
    """What must come of a scenario. ``turns`` has one entry per
    :class:`Turn` act, in order. ``files`` maps a path to its content at
    the end, and ``absent`` names paths that must not exist. ``runs``
    is the stored conversation of the session the scenario ends in,
    oldest first; ``commits`` the commits it made on that session's
    branch, oldest first; ``folds`` the folds its workspace records,
    oldest first; ``delegates`` the delegates asked anywhere in the
    scenario, by name; ``calls`` the gated calls the session ran, by
    their gates' names. ``None`` leaves a part unchecked."""

    turns: tuple[TurnExp, ...]
    files: dict[str, str] = field(default_factory=dict)
    absent: tuple[str, ...] = ()
    runs: tuple[RunExp, ...] | None = None
    commits: tuple[CommitExp, ...] | None = None
    inbox: InboxExp | None = None
    folds: tuple[FoldExp, ...] | None = None
    delegates: dict[str, DelegateExp] | None = None
    calls: dict[str, CallExp] | None = None


@dataclass(frozen=True, kw_only=True)
class Scenario:
    """One scenario: a world, the acts run in it, and what must come of
    them. ``tiers`` are the contract tiers it pins; ``needs`` are the
    :data:`CAPABILITIES` a harness must have for it to apply.
    ``budget`` is the compaction budget, in tokens, a harness opens the
    session with; it needs ``compaction``. ``delegates`` are the scripts
    of the delegates its sessions ask for, by the name each is asked
    under (``asks``); they need ``delegation``."""

    name: str
    summary: str
    tiers: tuple[int, ...]
    needs: tuple[str, ...] = ()
    world: World = field(default_factory=World)
    budget: int | None = None
    delegates: dict[str, Delegate] = field(default_factory=dict)
    acts: tuple[Act, ...]
    expect: Expect

    def __post_init__(self) -> None:
        unknown = set(self.needs) - set(CAPABILITIES)
        if unknown:
            raise ValueError(f"{self.name}: unknown capabilities {sorted(unknown)}")
        if self.budget is not None and "compaction" not in self.needs:
            raise ValueError(f"{self.name}: a budget needs 'compaction'")
        if self.delegates and "delegation" not in self.needs:
            raise ValueError(f"{self.name}: delegates need 'delegation'")
        if self.expect.calls and "detach" not in self.needs:
            raise ValueError(f"{self.name}: gated calls need 'detach'")
        for act in self.acts:
            if isinstance(act, EventStep) and act.what == "cancel":
                raise ValueError(f"{self.name}: a cancel between turns stops nothing")
            if isinstance(act, Turn) and act.woken and (act.prompt or act.resume):
                raise ValueError(f"{self.name}: a woken turn has no prompt to resume")
        # A script ends on a reply: an event after the last one would
        # never fire, and the runner could not tell a harness that used
        # every reply from one that stopped short. An empty one would
        # pass a harness that never asked the model at all.
        acts = [a for a in self.acts if isinstance(a, Turn)]
        scripts = [(f"turn {n}", a.steps) for n, a in enumerate(acts, start=1)]
        scripts += [(f"delegate {k!r}", d.steps) for k, d in self.delegates.items()]
        for where, steps in scripts:
            if not steps or not isinstance(steps[-1], ModelStep):
                raise ValueError(
                    f"{self.name}: {where}'s script doesn't end on a reply"
                )
        turns = len(acts)
        if len(self.expect.turns) != turns:
            raise ValueError(
                f"{self.name}: {turns} turn(s) but {len(self.expect.turns)} "
                "turn expectation(s)"
            )


# -- builders --------------------------------------------------------------------


def says(text: str, *, input_tokens: int = 0) -> ModelStep:
    """A reply of text alone, which ends the turn; ``input_tokens`` is
    the size the provider reports for the request it answers."""
    return ModelStep(text=text, input_tokens=input_tokens)


def summarizes(summary: str) -> ModelStep:
    """The reply to a harness's request for a summary, when it folds:
    the model asked for one is the scripted model like any other."""
    return ModelStep(text=summary)


def thinks(thinking: str, text: str = "") -> ModelStep:
    """A reply that reasons first."""
    return ModelStep(thinking=thinking, text=text)


def calls(name: str, **args: Any) -> ModelStep:
    """A reply that calls one tool."""
    return ModelStep(tool_calls=(ToolCall(name=name, args=args),))


def writes(path: str, content: str) -> ModelStep:
    """A reply that writes one file."""
    return calls("file_write", path=path, content=content)


def fails(how: Literal["provider", "error"] = "provider") -> ModelStep:
    """A model call that raises instead of replying."""
    return ModelStep(fail=how)


def cancel() -> EventStep:
    """Stop the run in flight."""
    return EventStep(what="cancel")


def queue_note(text: str) -> EventStep:
    """Queue a note in the session's inbox, put by the session's name
    (``store.inbox(session)``) as another process would put it: so a
    harness passes only if it reads the session's own shared inbox."""
    return EventStep(what="queue_note", text=text)


def queue_schedule_note(text: str, *, failure: bool = False) -> EventStep:
    """Queue a fire's note now, whether between turns or in one."""
    return EventStep(what="schedule_failure" if failure else "schedule_wake", text=text)


def asks(name: str, task: str) -> ModelStep:
    """A reply that asks the delegate ``name`` to do ``task``."""
    args = {"action": "ask", "task": task, "name": name}
    return ModelStep(tool_calls=(ToolCall(name="sessions", args=args),))


def delegate_answers(name: str) -> EventStep:
    """Release the delegate ``name`` and wait for its answer to land."""
    return EventStep(what="delegate_answers", text=name)


def gated(name: str, then: str = "") -> ModelStep:
    """A reply that calls ``terminal`` on ``gate <name>``, and then on
    ``then`` once the gate opens: a call that runs until ``call_ends``
    releases it."""
    command = f"gate {name}" + (f" && {then}" if then else "")
    return calls("terminal", command=command)


def call_ends(name: str) -> EventStep:
    """Release the gate ``name`` and wait for its call to end."""
    return EventStep(what="call_ends", text=name)


def stop_call(name: str) -> EventStep:
    """Stop the call running the gate ``name``, and wait for it to end."""
    return EventStep(what="stop_call", text=name)


def delegate(*steps: Step, wakes: int = 3) -> Delegate:
    """A delegate's script: its replies, across all of its turns."""
    return Delegate(steps=steps, wakes=wakes)


def turn(prompt: str, *steps: Step) -> Turn:
    """A turn: the prompt, then the model's script."""
    return Turn(prompt=prompt, steps=steps)


def resume(*steps: Step) -> Turn:
    """A turn that continues the last turn's interrupted run."""
    return Turn(resume=True, steps=steps)


def wake(*steps: Step) -> Turn:
    """A woken turn: it opens with what is waiting to be delivered."""
    return Turn(woken=True, steps=steps)


def checkout(after_turn: int) -> Checkout:
    """Back to where the ``after_turn``-th turn ended."""
    return Checkout(after_turn=after_turn)


def fork(name: str, inherit: Literal["full", "fresh"] = "full") -> Fork:
    """Fork the session and carry on in the fork."""
    return Fork(name=name, inherit=inherit)
