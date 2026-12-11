"""Running a scenario on a harness, and checking what came of it.

The runner owns the world (a memory store, the starting files), the
timing of outside events (through the :class:`Clock` the harness's
scripted model reads), and the observations. A harness owns its loop:
it implements :class:`Harness` and :class:`HarnessSession`, and maps the
neutral model steps onto a scripted model of its own.

    observed = run(scenario, harness)
    failures = check(scenario, observed)   # {check name: what differed}
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..compaction import Fold, folds
from ..inbox import Inbox
from ..planes import CONVERSATION_PREFIXES
from ..store import Store
from ..turns import (
    RunEnded,
    RunStarted,
    TextDelta,
    ThinkingDelta,
    ToolEnded,
    TurnEvent,
    Usage,
)
from ..workspace import Workspace
from .corpus import (
    CAPABILITIES,
    Checkout,
    EventStep,
    Fork,
    ModelStep,
    RunExp,
    Scenario,
    Step,
    Turn,
)

__all__ = [
    "CALL_PATIENCE",
    "END_NOTE",
    "HELD_LINE",
    "CallView",
    "Clock",
    "CommitView",
    "Gates",
    "Harness",
    "HarnessSession",
    "Observed",
    "RunView",
    "Sent",
    "applies",
    "check",
    "event_names",
    "run",
]

#: One message of a model request as a harness reports it to the clock:
#: its role (``"system"``, ``"user"``, ``"assistant"`` or ``"tool"``)
#: and its text.
Sent = tuple[str, str]

#: How long the runner waits, in seconds, for a gated call to end once
#: an event asked it to, and how long a gate stays shut before it gives
#: up: a harness that runs a gated call in its own turn's way never
#: reaches the event that would release it.
CALL_PATIENCE = 30.0

#: How every harness opens the note telling a detached call's end: the
#: call's id, its tool, its command (cut short as a row's summary is),
#: how it ended, and how long it took. A host parses it to show the end.
END_NOTE = re.compile(
    r"^Call (\S+) \(([^:]+): (.*)\) "
    r"(finished|ended with an error|was stopped|failed) after (\d+(?:\.\d+)? s)"
    r"(?:\. Its result:\n| and returned no result: )"
)

#: The line a held call's note carries: where its change is kept.
HELD_LINE = re.compile(
    r"^\[this call's changes were NOT applied to the workspace: .*"
    r" They are held on session (\S+)\.\]$",
    re.MULTILINE,
)

#: What the clock answers once a turn's script has run out: a reply that
#: ends the turn, so a harness that asks once too often stops rather
#: than hangs. The observation records that it happened.
EXHAUSTED = ModelStep(text="(the script ran out)")


class Clock:
    """The scripted model's side of a scenario.

    A harness's scripted model calls :meth:`next` once per model call.
    It fires the outside events queued ahead of the next reply, through
    ``fire``, and then hands that reply over. The runner loads each
    turn's steps before running it.
    """

    def __init__(self, fire: Callable[[EventStep], None]) -> None:
        self._fire = fire
        self._steps: list[Step] = []
        self.exhausted = False
        self.sent: tuple[Sent, ...] | None = None

    def load(self, steps: Sequence[Step]) -> None:
        self._steps = list(steps)
        self.sent = None

    @property
    def unused(self) -> int:
        """How many of the loaded steps no model call has reached yet:
        after a turn, the replies the harness never asked for."""
        return len(self._steps)

    def next(self, sent: Sequence[Sent] | None = None) -> ModelStep:
        """The next reply. ``sent`` is each message the request carried,
        as ``(role, text)``, when the harness passes it: what a scenario
        checks to see whether a fold is in force (``TurnExp.folded``) and
        where notes went (``TurnExp.notes_apart``). The role is
        ``"system"``, ``"user"``, ``"assistant"`` or ``"tool"`` (a tool
        result); a message holding parts of several roles is one entry
        per part."""
        if sent is not None:
            self.sent = tuple((str(role), str(text)) for role, text in sent)
        while self._steps and isinstance(self._steps[0], EventStep):
            self._fire(self._steps.pop(0))  # type: ignore[arg-type]
        if not self._steps:
            self.exhausted = True
            return EXHAUSTED
        return self._steps.pop(0)  # type: ignore[return-value]


class Gates:
    """The ``gate <name>`` terminal command, and what opens it.

    ``gate <name>`` blocks until :meth:`release` opens ``name``, then
    prints ``<name> done``. A stop of the call running it (an interrupt
    of the runtime it runs in, which is how a kill reaches a call) ends
    it first, exit code 130; so does :data:`CALL_PATIENCE` going by with
    the gate still shut, exit code 124. A fork of the workspace gets
    the command bound to its own runtime, so a call run on a fork is
    stopped by a kill of that call."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._gates: dict[str, threading.Event] = {}

    def _gate(self, name: str) -> threading.Event:
        with self._lock:
            return self._gates.setdefault(name, threading.Event())

    @property
    def names(self) -> list[str]:
        """Every gate a call ran or an event opened, in that order."""
        with self._lock:
            return list(self._gates)

    def release(self, name: str) -> None:
        self._gate(name).set()

    def release_all(self) -> None:
        for name in self.names:
            self.release(name)

    def install(self, ws: Workspace) -> None:
        """Give ``ws``'s terminal the ``gate`` command."""

        def gate(ctx: Any) -> Any:
            from termish import CommandResult

            if len(ctx.args) != 1:
                return CommandResult(exit_code=2, stderr="usage: gate NAME\n")
            name = ctx.args[0]
            opened = self._gate(name)
            start = ws.runtime.interrupts
            deadline = time.monotonic() + CALL_PATIENCE
            while not opened.wait(0.02):
                if ws.runtime.interrupts != start:
                    return CommandResult(exit_code=130, stderr=f"{name} stopped\n")
                if time.monotonic() > deadline:
                    return CommandResult(
                        exit_code=124, stderr=f"{name} was never opened\n"
                    )
            ctx.stdout.write(f"{name} done\n")
            return None

        ws.runtime.register_command("gate", gate, rebind=self.install)


@dataclass(frozen=True)
class CallView:
    """One gated call as the scenario saw it once it ended: its row's id
    and ``state``, whether the row says it was ``detached`` and that its
    end was told in a note (``noted``), and that note's text (empty when
    the inbox held none for it)."""

    id: str
    state: str
    detached: bool
    noted: bool
    note: str = ""


@dataclass(frozen=True)
class RunView:
    """One stored run, as the harness reads its own format."""

    closing_note: bool
    tool_results: int


@dataclass(frozen=True)
class CommitView:
    """One commit: the tool its stamp names, and the run statuses it
    records."""

    tool: str
    runs: tuple[str, ...] = ()


class HarnessSession(Protocol):
    """A harness driving one session's workspace."""

    inbox: Inbox

    def turn(self, prompt: str) -> list[TurnEvent]:
        """Run one turn to its end; what it streamed."""

    def resume(self) -> list[TurnEvent]:
        """Continue the last turn's interrupted run in place."""

    def wake(self) -> list[TurnEvent]:
        """Run a WOKEN turn: one with no prompt, which opens with what is
        waiting to be delivered (:meth:`~nontainer.turns.Turn.opening`),
        the answers its ``sessions`` helper has landed among it and the
        notes telling of calls that ended. Needed with ``delegation`` and
        with ``detach``."""

    def cancel(self) -> None:
        """Stop the run in flight. Called from inside a model call."""

    def runs(self) -> list[RunView]:
        """The stored conversation, oldest run first."""

    def run_statuses(self, info: Mapping[str, Any]) -> tuple[str, ...]:
        """The run statuses a commit's stamp records, as
        :data:`~nontainer.turns.RunStatus` values; empty for a commit
        that records no run."""

    def close(self) -> None: ...


class Harness(Protocol):
    """A harness under test.

    ``capabilities`` are the :data:`~nontainer.conformance.corpus.
    CAPABILITIES` it has. ``known_gaps`` maps a scenario name to the
    checks (as :func:`check` names them) the harness is known to fail
    today, each with the reason: a test runner expects exactly those to
    fail, so a gap that closes is noticed.
    """

    name: str
    capabilities: frozenset[str]
    known_gaps: Mapping[str, Mapping[str, str]]

    def open(self, ws: Workspace, clock: Clock) -> HarnessSession:
        """A session on ``ws``. A harness with ``compaction`` also takes
        ``budget=`` (tokens), passed for a scenario that sets one; one
        with ``delegation`` takes ``sessions=``, the helper its
        ``sessions`` tool asks through and whose answers it delivers,
        passed for a scenario with delegates. That harness also has
        ``delegation(store, scenario)``, which returns the
        :class:`Delegation` running the scenario's delegates. One with
        ``detach`` runs ``terminal`` calls on forks of ``ws``, recorded
        on the call table attached to it, and detaches them."""
        ...


@dataclass(frozen=True)
class Observed:
    """What came of a scenario, normalized for :func:`check`."""

    turns: tuple[tuple[TurnEvent, ...], ...]
    files: dict[str, str | None]
    runs: tuple[RunView, ...]
    commits: tuple[CommitView, ...]
    inbox: tuple[int, int]
    exhausted: bool = False
    sent: tuple[tuple[Sent, ...] | None, ...] = ()
    """Per turn, what its last model request carried, as the harness
    passed it to the clock (``None``: it passed nothing)."""
    folds: tuple[Fold, ...] = ()
    """The folds the final workspace records, oldest first."""
    stored_summary: str | None = None
    """A fold's summary found in the stored conversation, which must
    never hold one; ``None`` when none was."""
    summaries: tuple[str, ...] = ()
    """Every fold summary recorded along the way, a rewind's included."""
    delegates: dict[str, DelegateView] = field(default_factory=dict)
    """Every delegate asked in the scenario, at any depth, by the name
    it was asked under."""
    in_force: tuple[str | None, ...] = ()
    """Per turn, the summary of the fold in force as it ended: the
    latest the workspace records then (a rewind takes later ones away),
    or ``None`` when it records none."""
    unused: tuple[int, ...] = ()
    """Per turn, how many steps of its script were left when it ended."""
    calls: dict[str, CallView] = field(default_factory=dict)
    """Every gated call that ran on the session's call table, by its
    gate's name, as it was once it ended."""


@dataclass(frozen=True)
class DelegateView:
    """One delegate as the scenario saw it: the answer its asker got
    (``status`` empty when none came, ``unsaid`` for one a checkout's
    cut took back), how many woken turns it took, the
    delegates of its own it answered without hearing from (by the names
    they were asked under), whether it left writes uncommitted when
    its runner returned, and how many steps of its script it left
    unused."""

    status: str = ""
    text: str = ""
    wakes: int = 0
    unread: tuple[str, ...] = ()
    uncommitted: bool = False
    unused: int = 0


class Delegation(Protocol):
    """What runs a scenario's delegates, from the harness that has
    ``delegation`` (``Harness.delegation``): it builds the ``sessions``
    helper each session asks through, fires the events a script holds,
    and at the end says how each delegate came back. Core cannot build
    a helper itself; ``nontainer.adapters.corpus_delegates`` is the
    implementation a harness hands over."""

    exhausted: bool

    def helper(self, ws: Workspace) -> Any: ...

    def fire(
        self, step: EventStep, session: HarnessSession, helper: Any, *, name: str
    ) -> None:
        """Fire ``step`` for ``session``, whose workspace is session
        ``name`` and whose helper is ``helper``."""

    def finish(self) -> dict[str, DelegateView]: ...


def applies(scenario: Scenario, harness: Harness) -> bool:
    """Whether the harness has every capability the scenario needs."""
    return set(scenario.needs) <= set(harness.capabilities)


def _read(ws: Workspace, path: str) -> str | None:
    try:
        return ws.files.read(path).decode()
    except (FileNotFoundError, IsADirectoryError):
        return None


def run(scenario: Scenario, harness: Harness) -> Observed:
    """Run ``scenario`` on ``harness``, in a memory store of its own."""
    unknown = set(harness.capabilities) - set(CAPABILITIES)
    if unknown:
        raise ValueError(f"{harness.name}: unknown capabilities {sorted(unknown)}")
    store = Store(memory=True)
    ws = store.open("scenario")
    gates = Gates()
    gates.install(ws)
    holder: dict[str, Any] = {}
    calls: dict[str, CallView] = {}

    def ended(name: str) -> None:
        """Wait for the call through gate ``name`` to end, and record it."""
        table = _table(ws, holder.get("helper"))
        row = _await_end(table, name) if table is not None else None
        if row is not None and name not in calls:
            calls[name] = _call_view(row, holder["session"].inbox)

    delegates: Delegation | None = (
        harness.delegation(store, scenario)  # type: ignore[attr-defined]
        if "delegation" in scenario.needs
        else None
    )

    def fire(step: EventStep) -> None:
        if step.what == "call_ends":
            gates.release(step.text)
            ended(step.text)
        elif step.what == "stop_call":
            table = _table(ws, holder.get("helper"))
            row = _gated_row(table, step.text) if table is not None else None
            if row is not None and row.running:
                table.kill(row.id)  # type: ignore[union-attr]
            ended(step.text)
        elif step.what in ("schedule_failure", "schedule_wake"):
            failure = step.what == "schedule_failure"
            store.inbox(ws.session).put_schedule(
                step.text,
                origin="check",
                fire=f"check/{step.what}/{step.text}",
                label="ws-cron" if failure else "ws-wake",
                command="python check.py | ws-wake -",
            )
        elif delegates is not None:
            delegates.fire(
                step, holder["session"], holder.get("helper"), name=ws.session
            )
        elif step.what == "cancel":
            holder["session"].cancel()
        elif step.what == "queue_note":
            # By the session's name, as another process would put it: a
            # harness reads the session's own shared inbox.
            store.inbox(ws.session).put(step.text)
        else:  # pragma: no cover - the format refuses others
            raise ValueError(f"unknown event {step.what!r}")

    clock = Clock(fire)

    def open_session(ws: Workspace) -> HarnessSession:
        options: dict[str, Any] = {}
        if scenario.budget is not None:
            options["budget"] = scenario.budget
        if delegates is not None:
            options["sessions"] = holder["helper"] = delegates.helper(ws)
        return harness.open(ws, clock, **options)

    # The harness session and the workspace it drives are closed on the
    # way out however the scenario ended: a failure is what the runner
    # exists to expose, and a harness may own threads or a loop.
    try:
        for path, text in scenario.world.files.items():
            ws.files.write(path, text)
        if ws.uncommitted:
            ws.commit(info={"tool": "world"})
        start = ws.head
        holder["session"] = open_session(ws)
        turns: list[tuple[TurnEvent, ...]] = []
        run_ids: list[str | None] = []
        sent: list[tuple[Sent, ...] | None] = []
        unused: list[int] = []
        ended_at: list[str] = []
        stored_summary: str | None = None
        summaries: list[str] = []
        in_force: list[str | None] = []
        for act in scenario.acts:
            session = holder["session"]
            if isinstance(act, Turn):
                clock.load(act.steps)
                if act.woken:
                    events = session.wake()
                elif act.resume:
                    events = session.resume()
                else:
                    events = session.turn(act.prompt)
                turns.append(tuple(events))
                run_ids.append(
                    next((e.run_id for e in events if isinstance(e, RunStarted)), None)
                )
                sent.append(clock.sent)
                unused.append(clock.unused)
                ended_at.append(ws.head)
                stored_summary = stored_summary or _stored_summary(ws)
                recorded = folds(ws)
                summaries.extend(
                    f.summary for f in recorded if f.summary not in summaries
                )
                in_force.append(recorded[-1].summary if recorded else None)
            elif isinstance(act, Checkout):
                _unsay(ws, holder.get("helper"), run_ids, act.after_turn)
                ws.checkout(ended_at[act.after_turn - 1])
            elif isinstance(act, Fork):
                child = ws.fork(act.name, inherit=act.inherit)
                holder.pop("session").close()
                parent, ws = ws, child
                parent.close()
                holder["session"] = open_session(ws)
            elif isinstance(act, EventStep):
                fire(act)
        # Every gated call still running ends here, so none outlives the
        # scenario; how each ended is part of what came of it.
        gates.release_all()
        for name in gates.names:
            ended(name)
        session = holder["session"]
        delegated: dict[str, DelegateView] = {}
        delegates_ran_out = False
        if delegates is not None:
            delegated = delegates.finish()
            delegates_ran_out = delegates.exhausted
            delegates = None  # finished: the way out has nothing left to do
        expect = scenario.expect
        paths = list(expect.files) + [p for p in expect.absent if p not in expect.files]
        commits = []
        for entry in ws.log():
            if entry.id == start:
                break
            info = entry.info or {}
            commits.append(
                CommitView(
                    tool=str(info.get("tool", "")), runs=session.run_statuses(info)
                )
            )
        return Observed(
            turns=tuple(turns),
            files={p: _read(ws, p) for p in paths},
            runs=tuple(session.runs()),
            commits=tuple(reversed(commits)),
            inbox=(len(session.inbox.pending()), len(session.inbox.delivered())),
            exhausted=clock.exhausted or delegates_ran_out,
            unused=tuple(unused),
            sent=tuple(sent),
            folds=tuple(folds(ws)),
            stored_summary=stored_summary,
            summaries=tuple(summaries),
            in_force=tuple(in_force),
            delegates=delegated,
            calls=dict(calls),
        )
    finally:
        # A gate left shut would hold a call, and the workspace's close
        # that waits for it, until it gave up.
        gates.release_all()
        try:
            if delegates is not None:
                delegates.finish()  # a scenario that failed: release and join
            if "session" in holder:
                holder.pop("session").close()
        finally:
            ws.close()
            store.close()


def _table(ws: Workspace, helper: Any) -> Any:
    """The call table a session's calls are recorded on: its ``sessions``
    helper's when it has one, else the one attached to its workspace."""
    return helper.calls if helper is not None else ws.call_table


def _gated_row(table: Any, name: str) -> Any:
    """The latest ``terminal`` call on ``table`` that runs gate ``name``."""
    head = f"gate {name}"
    rows = [
        c
        for c in table.calls()
        if c.tool == "terminal"
        and (c.summary == head or c.summary.startswith(head + " "))
    ]
    return rows[-1] if rows else None


def _await_end(table: Any, name: str) -> Any:
    """The row of the call through gate ``name`` once it has ended, or
    ``None`` for a gate no call on ``table`` ran."""
    deadline = time.monotonic() + CALL_PATIENCE
    while True:
        row = _gated_row(table, name)
        if row is None or not row.running:
            return row
        if time.monotonic() > deadline:
            raise RuntimeError(
                f"the call through gate {name!r} did not end in {CALL_PATIENCE}s"
            )
        time.sleep(0.02)


def _call_view(row: Any, inbox: Inbox) -> CallView:
    notes = [*inbox.pending(), *inbox.delivered()]
    note = next((n.text for n in notes if n.call == row.id), "")
    return CallView(
        id=row.id,
        state=row.state,
        detached=row.detached,
        noted=row.noted,
        note=note,
    )


def _end_note(seen: CallView) -> str | None:
    """What is wrong with the note that told of a gated call's end, or
    ``None``: it opens as :data:`END_NOTE` says, names the call and its
    tool, says ``was stopped`` exactly when the call was stopped, and
    carries :data:`HELD_LINE` exactly when its change was held."""
    if not seen.note:
        return "its row says its end was told, but the inbox held no note for it"
    m = END_NOTE.match(seen.note)
    if m is None:
        return f"its note doesn't open as a call's end note does: {seen.note[:100]!r}"
    if m.group(1) != seen.id:
        return f"its note names call {m.group(1)!r}, not {seen.id!r}"
    if m.group(2) != "terminal":
        return f"its note names tool {m.group(2)!r}, not 'terminal'"
    if (m.group(4) == "was stopped") != (seen.state == "killed"):
        return f"its note says it {m.group(4)}, but its row says {seen.state!r}"
    if (HELD_LINE.search(seen.note) is not None) != (seen.state == "held"):
        return (
            f"its note says where its change is held, but its row says {seen.state!r}"
            if seen.state != "held"
            else "its note doesn't say where its change is held"
        )
    return None


def _unsay(
    ws: Workspace, helper: Any, run_ids: Sequence[str | None], after_turn: int
) -> None:
    """Unsay the turns after the ``after_turn``-th, as a host's edit
    that cuts them does: ``unsay`` of their runs on the session's
    call table, the ``sessions`` helper's when there is one. A run a
    kept turn also ran under (a resume continues one in place) is not
    cut."""
    kept = set(run_ids[:after_turn])
    cut = {r for r in run_ids[after_turn:] if r is not None and r not in kept}
    table = helper.calls if helper is not None else ws.call_table
    if cut and table is not None:
        table.unsay(sorted(cut))


def _folded(
    want: bool,
    sent: tuple[Sent, ...] | None,
    summaries: Sequence[str],
    current: str | None,
    first: str,
) -> str | None:
    """What is wrong with whether a turn's last request was folded: a
    folded one carries the summary of the fold in force (``current``)
    and no other, in place of the first turn; one that isn't carries no
    summary."""
    if sent is None:
        return "the harness didn't pass the clock what it sent"
    text = "\n".join(part for _, part in sent)
    carried = [s for s in summaries if s and s in text]
    if not want:
        return "its last request carried a fold's summary" if carried else None
    if current is None:
        return "no fold is recorded to be in force"
    if current not in carried:
        return "its last request didn't carry the summary of the fold in force"
    if len(carried) > 1:
        return "its last request carried another fold's summary too"
    if first and first in text:
        return f"its last request still carried the first turn ({first!r})"
    return None


def _apart(want: Sequence[str], sent: tuple[Sent, ...] | None) -> str | None:
    """What is wrong with where a turn's last request put its notes:
    each of ``want`` belongs in a user or system message, and in no
    tool result."""
    if sent is None:
        return "the harness didn't pass the clock what it sent"
    for note in want:
        if any(note in text for role, text in sent if role == "tool"):
            return f"note {note!r} reached the model inside a tool result"
        if not any(note in text for role, text in sent if role in ("user", "system")):
            return f"note {note!r} didn't reach the model in a message of its own"
    return None


def _stored_summary(ws: Workspace) -> str | None:
    """A summary of one of ``ws``'s folds that its stored conversation
    holds, whatever format the harness stores runs in; ``None`` when it
    holds none, as it never should."""
    summaries = [f.summary for f in folds(ws) if f.summary]
    if not summaries:
        return None
    kv = ws.provider.kv
    for key in list(kv.keys()):
        if isinstance(key, str) and key.startswith(CONVERSATION_PREFIXES):
            stored = json.dumps(kv.get(key), default=str)
            for summary in summaries:
                if json.dumps(summary)[1:-1] in stored:
                    return summary
    return None


def event_names(events: Sequence[TurnEvent]) -> tuple[str, ...]:
    """A turn's events as :class:`~nontainer.conformance.corpus.TurnExp`
    compares them: kinds in order, consecutive deltas of one kind merged,
    ``Usage`` left out, ``ToolEnded:error`` for a failed tool, and the
    ending as ``RunEnded:<status>``."""
    names: list[str] = []
    for ev in events:
        if isinstance(ev, Usage):
            continue
        if isinstance(ev, (TextDelta, ThinkingDelta)):
            if names and names[-1] == ev.kind:
                continue
            names.append(ev.kind)
        elif isinstance(ev, ToolEnded):
            names.append("ToolEnded:error" if ev.is_error else "ToolEnded")
        elif isinstance(ev, RunEnded):
            names.append(f"RunEnded:{ev.status}")
        else:
            names.append(ev.kind)
    return tuple(names)


def _misshapen(events: Sequence[TurnEvent]) -> str | None:
    """What is wrong with a turn's stream as a whole, or ``None``: every
    turn opens with one ``RunStarted`` and closes with one ``RunEnded``,
    whatever else it streams in between."""
    if not events:
        return "the turn streamed nothing"
    starts = sum(isinstance(ev, RunStarted) for ev in events)
    ends = sum(isinstance(ev, RunEnded) for ev in events)
    if (
        starts == 1
        and ends == 1
        and isinstance(events[0], RunStarted)
        and isinstance(events[-1], RunEnded)
    ):
        return None
    return (
        f"{starts} RunStarted and {ends} RunEnded; it opened with "
        f"{events[0].kind} and closed with {events[-1].kind}"
    )


def _ending(events: Sequence[TurnEvent]) -> str | None:
    ends = [ev for ev in events if isinstance(ev, RunEnded)]
    return ends[-1].status if ends else None


def check(scenario: Scenario, observed: Observed) -> dict[str, str]:
    """Every way ``observed`` differs from the scenario's expectations,
    by check name: ``turn<N>.stream`` (N from 1; the stream opens with
    ``RunStarted`` and closes with ``RunEnded``, checked for every turn),
    ``turn<N>.status``, ``turn<N>.events``, ``turn<N>.folded``,
    ``turn<N>.script`` (the turn left replies unasked for, checked
    always), ``files``, ``runs``, ``commits``, ``inbox``, ``folds``,
    ``delegate.<name>.<part>`` (and ``.uncommitted`` and ``.script``,
    checked always), ``call.<name>.<part>`` (``.note`` for a call whose
    end was told, its note against :data:`END_NOTE`), ``summary``
    (a fold's summary in the stored conversation, checked always) and
    ``script`` (the harness asked for more than a script holds). Empty
    when everything holds."""
    expect = scenario.expect
    failures: dict[str, str] = {}
    first = next((a.prompt for a in scenario.acts if isinstance(a, Turn)), "")
    pad = len(observed.turns)
    sent = list(observed.sent) + [None] * (pad - len(observed.sent))
    current = list(observed.in_force) + [None] * (pad - len(observed.in_force))
    unused = list(observed.unused) + [0] * (pad - len(observed.unused))
    for n, (want, got, request, summary, left) in enumerate(
        zip(expect.turns, observed.turns, sent, current, unused), start=1
    ):
        if left:
            failures[f"turn{n}.script"] = (
                f"it ended with {left} step(s) of its script unused"
            )
        if want.folded is not None:
            problem = _folded(want.folded, request, observed.summaries, summary, first)
            if problem:
                failures[f"turn{n}.folded"] = problem
        if want.notes_apart:
            problem = _apart(want.notes_apart, request)
            if problem:
                failures[f"turn{n}.notes_apart"] = problem
        shape = _misshapen(got)
        if shape is not None:
            failures[f"turn{n}.stream"] = shape
        status = _ending(got)
        if status != want.status:
            failures[f"turn{n}.status"] = f"ended {status!r}, not {want.status!r}"
        if want.events is not None:
            names = event_names(got)
            if names != tuple(want.events):
                failures[f"turn{n}.events"] = f"{list(names)} != {list(want.events)}"
    if len(observed.turns) != len(expect.turns):
        failures["turns"] = f"{len(observed.turns)} turn(s) ran"
    wrong = {
        path: got
        for path, got in observed.files.items()
        if (path in expect.files and got != expect.files[path])
        or (path in expect.absent and path not in expect.files and got is not None)
    }
    if wrong:
        failures["files"] = f"{wrong}"
    if expect.runs is not None:

        def fits(got: RunView, want: RunExp) -> bool:
            return got.closing_note == want.closing_note and (
                want.tool_results is None or got.tool_results == want.tool_results
            )

        if len(observed.runs) != len(expect.runs) or not all(
            map(fits, observed.runs, expect.runs)
        ):
            failures["runs"] = f"{list(observed.runs)} != {list(expect.runs)}"
    if expect.commits is not None:
        got_commits = [(c.tool, tuple(c.runs)) for c in observed.commits]
        want_commits = [(c.tool, tuple(c.runs)) for c in expect.commits]
        if got_commits != want_commits:
            failures["commits"] = f"{got_commits} != {want_commits}"
    if expect.inbox is not None:
        want_inbox = (expect.inbox.pending, expect.inbox.delivered)
        if observed.inbox != want_inbox:
            failures["inbox"] = f"(pending, delivered) {observed.inbox} != {want_inbox}"
    if expect.folds is not None:
        got_folds = [(f.runs, f.first is not None) for f in observed.folds]
        want_folds = [(f.runs, f.ranged) for f in expect.folds]
        if got_folds != want_folds:
            failures["folds"] = f"(runs, ranged) {got_folds} != {want_folds}"
    if expect.delegates is not None:
        for name, want in expect.delegates.items():
            seen = observed.delegates.get(name)
            if seen is None:
                failures[f"delegate.{name}"] = "it was never asked"
                continue
            if seen.status != want.status:
                failures[f"delegate.{name}.status"] = (
                    f"{seen.status or 'no answer'!r}, not {want.status!r}"
                )
            missing = [w for w in want.mentions if w not in seen.text]
            if missing:
                failures[f"delegate.{name}.mentions"] = (
                    f"its answer doesn't say {missing}: {seen.text[:120]!r}"
                )
            if want.wakes is not None and seen.wakes != want.wakes:
                failures[f"delegate.{name}.wakes"] = (
                    f"{seen.wakes} woken turn(s), not {want.wakes}"
                )
            if tuple(sorted(seen.unread)) != tuple(sorted(want.unread)):
                failures[f"delegate.{name}.unread"] = (
                    f"answered without {list(seen.unread)}, not {list(want.unread)}"
                )
    if expect.calls is not None:
        for name, want in expect.calls.items():
            seen_call = observed.calls.get(name)
            if seen_call is None:
                failures[f"call.{name}"] = "it never ran on the session's call table"
                continue
            if seen_call.state != want.state:
                failures[f"call.{name}.state"] = (
                    f"{seen_call.state!r}, not {want.state!r}"
                )
            if seen_call.detached != want.detached:
                failures[f"call.{name}.detached"] = (
                    "it came back as a stand-in"
                    if seen_call.detached
                    else "it never came back as a stand-in"
                )
            if seen_call.noted != want.told:
                failures[f"call.{name}.told"] = (
                    "the agent was told how it ended"
                    if seen_call.noted
                    else "the agent was never told how it ended"
                )
            if seen_call.noted:
                problem = _end_note(seen_call)
                if problem:
                    failures[f"call.{name}.note"] = problem
    for name, seen in observed.delegates.items():
        if seen.uncommitted:
            failures[f"delegate.{name}.uncommitted"] = (
                "its runner returned with writes uncommitted"
            )
        if seen.unused:
            failures[f"delegate.{name}.script"] = (
                f"it answered with {seen.unused} step(s) of its script unused"
            )
    if observed.stored_summary is not None:
        failures["summary"] = (
            f"the stored conversation holds a fold's summary: "
            f"{observed.stored_summary[:80]!r}"
        )
    if observed.exhausted:
        failures["script"] = (
            "the harness asked the model for more than the script holds"
        )
    return failures
