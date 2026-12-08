"""The agno adapter under the conformance corpus.

:class:`AgnoHarness` drives agno the way the adapter's documentation
tells an embedder to: :class:`~nontainer.adapters.agno.WorkspaceTools`
with its turn hooks and its delivery hook, the conversation in the
branch through :class:`~nontainer.adapters.agno_db.KvgitSessionDb`,
``Agent(retries=0)``, and a streamed ``arun``. The model is
:class:`ScriptedModel`, which asks the runner's clock for each reply.

Each run is a turn on the workspace (``ws.turn``): the db and the
toolkit's hooks stage their writes under it, and the turn's end lands
them in one commit. agno leaves the ending of a run that did not
complete to the embedder, so the driver here classifies it
(:func:`~nontainer.adapters.agno.status_of_error`: a provider error
interrupts the run, which a later turn may resume in place; anything
else fails it) and ends the turn with
:func:`~nontainer.adapters.agno.finish_turn`, which keeps a cancelled or
failed run with its closing note first. agno's stream events become
turn events.

    from nontainer.conformance import check, run
    from nontainer.conformance.harness import SCENARIOS

    harness = AgnoHarness()
    for scenario in SCENARIOS:
        print(scenario.name, check(scenario, run(scenario, harness)))
"""

from __future__ import annotations

import asyncio
import inspect
import json
import sys
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from typing import Any

from agno.agent import Agent
from agno.db.base import SessionType
from agno.exceptions import ModelProviderError
from agno.models.base import Model
from agno.models.response import ModelResponse

try:
    from agno.metrics import MessageMetrics as Metrics
except ImportError:  # agno before 2.6
    from agno.models.metrics import Metrics  # type: ignore[no-redef]

from ..compaction import Fold
from ..conformance.runner import Clock, RunView
from ..errors import NotSupportedError
from ..inbox import Inbox, Note, split
from ..turns import (
    Compacted,
    Delivered,
    DeliveredNote,
    RunEnded,
    RunStarted,
    RunStatus,
    TextDelta,
    ThinkingDelta,
    ToolEnded,
    ToolStarted,
    Turn,
    TurnEvent,
    Usage,
)
from ..workspace import Workspace
from .agno import WorkspaceTools, finish_turn, status_of_error, tool_failed
from .agno_db import KvgitSessionDb

__all__ = ["AgnoHarness", "AgnoSession", "ScriptedModel"]

#: How ``keep_aborted_run``'s closing note begins.
CLOSING_NOTE = "[turn aborted early:"

STOPPED = "stopped by the user"

#: How long a note from the person waits, in seconds, before a running
#: call comes back as a stand-in: short, since a scenario's gated call
#: runs until its script ends it, and nothing else runs long.
DETACH_GRACE = 0.05


def _modern_agno() -> bool:
    """Whether this agno stores a run that errored or was cancelled
    with the messages it had, and continues an errored run in place.
    agno 2.8 does both; 2.1 raises a run error out of ``arun``, stores
    a cancelled run with no messages, and continues only a paused run.
    ``continue_run`` gained ``continue_from`` with that change."""
    return "continue_from" in inspect.signature(Agent.acontinue_run).parameters


def _compacts() -> bool:
    """Whether this agno takes the compaction adapter (2.5 or later)."""
    try:
        from . import agno_compaction  # noqa: F401
    except ImportError:
        return False
    return True


class ScriptedModel(Model):
    """An agno ``Model`` whose replies come from a conformance
    :class:`~nontainer.conformance.runner.Clock`, one per call. It tells
    the clock what each request carried, and reports a step's
    ``input_tokens`` as the request's usage."""

    def __init__(self, clock: Clock) -> None:
        super().__init__(id="scripted", name="Scripted", provider="scripted")
        self.clock = clock
        self.calls = 0

    def _reply(self, messages: Any = ()) -> ModelResponse:
        sent = [
            (str(m.role), str(m.content))
            for m in messages or ()
            if getattr(m, "content", None)
        ]
        step = self.clock.next(sent)
        self.calls += 1
        if step.fail == "provider":
            raise ModelProviderError(
                "the scripted provider is unavailable", status_code=529
            )
        if step.fail == "error":
            raise RuntimeError("the scripted model failed")
        response = ModelResponse(role="assistant")
        if step.input_tokens:
            response.response_usage = Metrics(
                input_tokens=step.input_tokens, output_tokens=1
            )
        if step.text:
            response.content = step.text
        if step.thinking:
            response.reasoning_content = step.thinking
        if step.tool_calls:
            response.tool_calls = [
                {
                    "id": f"call_{self.calls}_{i}",
                    "type": "function",
                    "function": {"name": call.name, "arguments": json.dumps(call.args)},
                }
                for i, call in enumerate(step.tool_calls)
            ]
        return response

    def invoke(self, messages: Any, **kwargs: Any) -> ModelResponse:
        return self._reply(messages)

    async def ainvoke(self, messages: Any, **kwargs: Any) -> ModelResponse:
        return self._reply(messages)

    def invoke_stream(self, messages: Any, **kwargs: Any) -> Iterator[ModelResponse]:
        yield self._reply(messages)

    async def ainvoke_stream(
        self, messages: Any, **kwargs: Any
    ) -> AsyncIterator[ModelResponse]:
        yield self._reply(messages)

    def _parse_provider_response(self, response: Any, **kwargs: Any) -> ModelResponse:
        return response

    def _parse_provider_response_delta(self, response: Any) -> ModelResponse:
        return response


def _session_inbox(ws: Workspace) -> Inbox:
    """The session's own shared inbox, the one a parent's ask and every
    other process reach by its name; a private one only for a workspace
    with no store to share one."""
    try:
        return ws.inbox()
    except NotSupportedError:
        return Inbox()


class AgnoSession:
    """One session's workspace, driven by agno."""

    def __init__(
        self,
        ws: Workspace,
        clock: Clock,
        budget: int | None = None,
        sessions: Any = None,
    ) -> None:
        self.ws = ws
        self.sessions = sessions
        self.inbox = _session_inbox(ws)
        self.inbox.on_delivered = self._delivered
        self.db = KvgitSessionDb(ws)
        self.tk = WorkspaceTools(
            ws,
            session_db=self.db,
            inbox=self.inbox,
            sessions=sessions,
            calls="fork",
            detach=DETACH_GRACE,
        )
        compaction: dict[str, Any] = {}
        if budget is not None:
            from ..compaction import Policy
            from .agno_compaction import CompactingCompression

            compaction = {
                "compression_manager": CompactingCompression(
                    ws, Policy(budget=budget), on_fold=self._folded
                ),
                "num_history_runs": sys.maxsize,
            }
        self.agent = Agent(
            model=ScriptedModel(clock),
            db=self.db,
            session_id=ws.session,
            tools=[self.tk],
            pre_hooks=[self.tk.begin_turn],
            post_hooks=[self.tk.end_turn],
            tool_hooks=[self.tk.deliver],
            add_history_to_context=True,
            telemetry=False,
            retries=0,
            **compaction,
        )
        self._events: list[TurnEvent] = []
        self._run_id: str | None = None
        self._interrupted: str | None = None

    # -- the harness session ------------------------------------------------

    def turn(self, prompt: str) -> list[TurnEvent]:
        return self._drive(
            self.ws.turn(inbox=self.inbox),
            lambda: self.agent.arun(prompt, stream=True, stream_events=True),
        )

    def wake(self) -> list[TurnEvent]:
        """A woken turn: it opens with what is waiting, the answers the
        helper has landed among it."""
        from .agno import agno_images

        turn = self.ws.turn(inbox=self.inbox)
        opening = turn.opening() or ""
        images = agno_images(turn.opened) or None
        # The opening is the run's own user message, which an agno retry
        # keeps, so its notes are settled now: left delivered, the
        # toolkit's begin_turn would take them for an abandoned
        # attempt's and queue them again.
        self.inbox.settle()
        return self._drive(
            turn,
            lambda: self.agent.arun(
                opening, images=images, stream=True, stream_events=True
            ),
        )

    def resume(self) -> list[TurnEvent]:
        run_id = self._interrupted
        if run_id is None:
            raise RuntimeError("no interrupted run to resume")
        return self._drive(
            self.ws.turn(run_id, resume=True, inbox=self.inbox),
            lambda: self.agent.acontinue_run(
                run_id=run_id,
                session_id=self.ws.session,
                stream=True,
                stream_events=True,
            ),
        )

    def cancel(self) -> None:
        # a staticmethod on recent agno, an instance method on 2.1:
        # called through the instance, both take the run id alone
        self.agent.cancel_run(self._run_id)

    def runs(self) -> list[RunView]:
        session = self.db.get_session(
            session_id=self.ws.session, session_type=SessionType.AGENT
        )
        views = []
        for run in (getattr(session, "runs", None) or []) if session else []:
            # agno 2.1 stores the history it sent with each run, flagged
            messages = [
                m for m in (run.messages or []) if not getattr(m, "from_history", False)
            ]
            last = messages[-1] if messages else None
            closing = (
                last is not None
                and last.role == "assistant"
                and str(last.content or "").startswith(CLOSING_NOTE)
            )
            tools = sum(1 for m in messages if m.role == "tool")
            views.append(RunView(closing_note=closing, tool_results=tools))
        return views

    def run_statuses(self, info: Mapping[str, Any]) -> tuple[str, ...]:
        runs = info.get("runs")
        if not isinstance(runs, Mapping):
            return ()
        return tuple(str(getattr(s, "value", s)).lower() for s in runs.values())

    def close(self) -> None:
        pass

    # -- the driver ---------------------------------------------------------

    def _folded(self, fold: Fold) -> None:
        # Called inside the run, before the model call the fold is for.
        self._events.append(Compacted.of(fold))

    def _delivered(self, notes: list[Note]) -> None:
        # Called on the tool's thread while the run loop waits for the
        # tool, so it lands after the tool's start and before its end.
        self._events.append(Delivered(notes=tuple(DeliveredNote.of(n) for n in notes)))

    def _drive(self, turn: Turn, start: Callable[[], Any]) -> list[TurnEvent]:
        self._events = []
        self._run_id = None
        state: dict[str, Any] = {"cancelled": False, "error": None, "raised": None}

        async def follow() -> None:
            async for ev in start():
                self._observe(ev, state, turn)

        try:
            asyncio.run(follow())
        except Exception as e:  # noqa: BLE001 - agno 2.1 raises run errors
            state["raised"] = e
        self._events.append(self._end(state, turn))
        return list(self._events)

    def _observe(self, ev: Any, state: dict[str, Any], turn: Turn) -> None:
        run_id = getattr(ev, "run_id", None)
        if run_id and self._run_id is None:
            self._run_id = run_id
            turn.bind(run_id)
            self._events.append(RunStarted(run_id=run_id))
        kind = getattr(ev, "event", "")
        if kind == "RunContent":
            thinking = getattr(ev, "reasoning_content", None)
            if isinstance(thinking, str) and thinking:
                self._events.append(ThinkingDelta(text=thinking))
            text = getattr(ev, "content", None)
            if isinstance(text, str) and text:
                self._events.append(TextDelta(text=text))
        elif kind == "ReasoningContentDelta":
            thinking = getattr(ev, "reasoning_content", None)
            if isinstance(thinking, str) and thinking:
                self._events.append(ThinkingDelta(text=thinking))
        elif kind == "ToolCallStarted":
            tool = getattr(ev, "tool", None)
            self._events.append(
                ToolStarted(
                    call_id=str(getattr(tool, "tool_call_id", "") or ""),
                    name=str(getattr(tool, "tool_name", "") or ""),
                    args=dict(getattr(tool, "tool_args", None) or {}),
                )
            )
        elif kind == "ToolCallCompleted":
            tool = getattr(ev, "tool", None)
            result = getattr(tool, "result", "")
            result = split(result)[0] if isinstance(result, str) else str(result or "")
            self._events.append(
                ToolEnded(
                    call_id=str(getattr(tool, "tool_call_id", "") or ""),
                    name=str(getattr(tool, "tool_name", "") or ""),
                    result=result,
                    is_error=tool_failed(self.ws, tool),
                )
            )
        elif kind == "ModelRequestCompleted":
            tokens = getattr(ev, "input_tokens", None)
            if tokens:
                self._events.append(
                    Usage(
                        input_tokens=int(tokens),
                        cached_tokens=int(getattr(ev, "cache_read_tokens", 0) or 0),
                    )
                )
        elif kind == "RunCancelled":
            state["cancelled"] = True
        elif kind == "RunError":
            state["error"] = (
                getattr(ev, "content", None) or "run error",
                getattr(ev, "error_type", None),
            )

    def _end(self, state: dict[str, Any], turn: Turn) -> RunEnded:
        """How the run ended; ending its turn lands it."""
        status: RunStatus
        message: str | None = None
        raised = state["raised"]
        if raised is not None:
            status = (
                "interrupted" if isinstance(raised, ModelProviderError) else "failed"
            )
            message = str(raised)
        elif state["cancelled"]:
            status, message = "cancelled", STOPPED
        elif state["error"] is not None:
            text, error_type = state["error"]
            status, message = status_of_error(error_type), str(text)
        else:
            status = "completed"
        finish_turn(turn, self.db, self.ws.session, status, message)
        self._interrupted = self._run_id if status == "interrupted" else None
        return RunEnded(status=status, message=message)


class AgnoHarness:
    """The agno adapter as a conformance harness."""

    name = "agno"

    def __init__(self) -> None:
        has = set()
        if _modern_agno():
            has |= {"resume", "keeps-aborted-runs"}
        if _compacts():
            has.add("compaction")
        has |= {"delegation", "detach"}
        self.capabilities: frozenset[str] = frozenset(has)
        self.known_gaps: dict[str, dict[str, str]] = {}

    def open(
        self,
        ws: Workspace,
        clock: Clock,
        *,
        budget: int | None = None,
        sessions: Any = None,
    ) -> AgnoSession:
        return AgnoSession(ws, clock, budget, sessions)

    def delegation(self, store: Any, scenario: Any) -> Any:
        """What runs a scenario's delegates: agno sessions too."""
        from .corpus_delegates import CorpusDelegates

        return CorpusDelegates(self, store, scenario)
