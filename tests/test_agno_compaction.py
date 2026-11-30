"""CompactingCompression: compaction for agno, through agno's real run loop.

A scripted model stands in for the provider and reports usage: each
call's input tokens are 1000 plus the number of messages it was sent,
so a budget of 1000 is crossed by any request that follows a reported
call, and a budget of a million never is. The model's script is shared
by the agent's calls and the summary calls compaction makes, in the
order they happen.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator, Iterator, List

import pytest

pytest.importorskip("agno.compression.manager")

from agno.agent import Agent  # noqa: E402

try:  # agno 2.6 and later; earlier, a message's metrics are models.metrics'
    from agno.metrics import MessageMetrics  # noqa: E402
except ImportError:  # pragma: no cover - exercised on agno 2.4 and 2.5
    from agno.models.metrics import Metrics as MessageMetrics  # noqa: E402
from agno.models.base import Model  # noqa: E402
from agno.models.message import Message  # noqa: E402
from agno.models.response import ModelResponse  # noqa: E402

from nontainer import Workspace  # noqa: E402
from nontainer.adapters.agno import WorkspaceTools  # noqa: E402
from nontainer.adapters.agno_compaction import CompactingCompression  # noqa: E402
from nontainer.adapters.agno_db import KvgitSessionDb  # noqa: E402
from nontainer.compaction import MARK, Policy, folds  # noqa: E402
from nontainer.providers.kvgit import KvgitProvider  # noqa: E402

HUGE = 10**6


class Scripted(Model):
    def __init__(self) -> None:
        super().__init__(id="scripted", name="Scripted", provider="scripted")
        self.script: List[Any] = []
        self.calls: List[dict] = []  # {"messages": [(role, text)], "kwargs": {...}}
        self.fail_when_tools_forbidden = False

    def _next(self, messages: List[Message], kwargs: dict) -> ModelResponse:
        self.calls.append(
            {"messages": [(m.role, str(m.content)) for m in messages], "kwargs": kwargs}
        )
        if self.fail_when_tools_forbidden and kwargs.get("tool_choice") == "none":
            raise RuntimeError("prompt is too long")
        step = self.script.pop(0) if self.script else "done"
        response = ModelResponse(role="assistant")
        response.response_usage = MessageMetrics(
            input_tokens=1000 + len(messages), output_tokens=1
        )
        if isinstance(step, str):
            response.content = step
        else:
            name, args = step
            response.tool_calls = [
                {
                    "id": f"call_{len(self.calls)}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ]
        return response

    def invoke(self, messages, **kwargs):
        return self._next(messages, kwargs)

    async def ainvoke(self, messages, **kwargs):
        return self._next(messages, kwargs)

    def invoke_stream(self, messages, **kwargs) -> Iterator[ModelResponse]:
        yield self._next(messages, kwargs)

    async def ainvoke_stream(self, messages, **kwargs) -> AsyncIterator[ModelResponse]:
        yield self._next(messages, kwargs)

    def _parse_provider_response(self, response: Any, **kwargs: Any) -> ModelResponse:
        return response

    def _parse_provider_response_delta(self, response: Any) -> ModelResponse:
        return response

    # -- reading what happened --

    def agent_calls(self) -> List[dict]:
        return [c for c in self.calls if c["kwargs"].get("tool_choice") != "none"]

    def summary_calls(self) -> List[dict]:
        return [c for c in self.calls if c["kwargs"].get("tool_choice") == "none"]


def build(tmp_path, policy: Policy, *, store_history: bool = False, **kw):
    ws = Workspace(KvgitProvider.open(None, session="chat"))
    db = KvgitSessionDb(ws, db_path=str(tmp_path / "agno"))
    tk = WorkspaceTools(ws, commit="turn", session_db=db)
    seen: list = []
    compaction = CompactingCompression(ws, policy, on_fold=seen.append, **kw)
    agent = Agent(
        model=Scripted(),
        db=db,
        session_id=ws.session,
        tools=[tk],
        post_hooks=[tk.end_turn],
        add_history_to_context=True,
        num_history_runs=HUGE,
        store_history_messages=store_history,
        compression_manager=compaction,
    )
    return ws, db, agent, seen


def run_sync(agent, script, message):
    agent.model.script = list(script)
    agent.run(message)


def run_streaming(agent, script, message):
    agent.model.script = list(script)

    async def drive():
        async for _ in agent.arun(message, stream=True, stream_events=True):
            pass

    asyncio.run(drive())


PATHS = pytest.mark.parametrize(
    "run", [run_sync, run_streaming], ids=["sync", "stream"]
)
TOOL_TURN = [("file_write", {"path": "/a.txt", "content": "A"}), "wrote it"]


def sent(call: dict) -> List[tuple]:
    return [(r, t) for r, t in call["messages"] if r != "system"]


def stored(db, ws) -> List[List[str]]:
    runs = db.get_session(ws.session).runs
    return [
        [str(m.content) for m in run.messages if m.role != "system"] for run in runs
    ]


# -- under budget ------------------------------------------------------------------


@PATHS
def test_under_budget_nothing_changes(tmp_path, run):
    ws, db, agent, seen = build(tmp_path, Policy(budget=HUGE))
    run(agent, ["one"], "turn 1")
    run(agent, ["two"], "turn 2")
    assert folds(ws) == [] and seen == []
    assert agent.model.summary_calls() == []
    assert sent(agent.model.calls[-1]) == [
        ("user", "turn 1"),
        ("assistant", "one"),
        ("user", "turn 2"),
    ]


# -- a fold ---------------------------------------------------------------------


@PATHS
def test_over_budget_every_earlier_run_is_folded(tmp_path, run):
    ws, db, agent, seen = build(tmp_path, Policy(budget=1000))
    run(agent, ["one"], "turn 1")
    run(agent, ["SUMMARY ONE", "two"], "turn 2")

    [fold] = folds(ws)
    assert fold.summary == "SUMMARY ONE" and fold.runs == 1
    assert fold.tokens_before >= 1000 and fold.model == "scripted"
    assert seen == [fold]

    # the summary request: the agent's own messages, its own tools, no calls
    [summary] = agent.model.summary_calls()
    assert sent(summary)[:2] == [("user", "turn 1"), ("assistant", "one")]
    assert sent(summary)[-1][1].startswith("Your context is nearly full")
    agent_call = agent.model.agent_calls()[-1]
    assert summary["kwargs"]["tools"] == agent_call["kwargs"]["tools"]
    assert agent_call["kwargs"]["tools"]

    # the agent's request: the summary in place of turn 1
    texts = sent(agent_call)
    assert texts[0][0] == "user" and texts[0][1].endswith("SUMMARY ONE")
    assert texts[1] == ("assistant", "Understood. I'll continue from this summary.")
    assert texts[2] == ("user", "turn 2")
    assert not any(t in ("turn 1", "one") for _, t in texts)


def _png_header(width: int, height: int) -> bytes:
    """A PNG's signature and IHDR: all a size is read from."""
    import struct

    return b"\x89PNG\r\n\x1a\n" + struct.pack(
        ">I4sIIBBBBB", 13, b"IHDR", width, height, 8, 2, 0, 0, 0
    )


def test_an_image_counts_toward_a_requests_size():
    """Claude's most for a desktop screenshot, Gemini's tiles for a large
    one, Claude's most for one whose size isn't known; and one sent after
    the last reported call counts toward the request."""
    from agno.media import Image

    from nontainer.adapters.agno_compaction import (
        IMAGE_TOKENS,
        _measure,
        _size,
        image_tokens,
    )

    desktop = Image(content=_png_header(1280, 800), format="png")
    large = Image(content=_png_header(3840, 2400), format="png")
    assert image_tokens(desktop) == IMAGE_TOKENS
    assert image_tokens(large) == 258 * 5 * 4
    assert image_tokens(Image(url="https://example.com/a.png")) == IMAGE_TOKENS

    text = Message(
        role="user", content="The tool call above generated the attached media."
    )
    with_images = text.model_copy(update={"images": [desktop, large]})
    assert _size([with_images]) == _size([text]) + IMAGE_TOKENS + 258 * 20
    history = [Message(role="user", content="look"), _reply(input_tokens=1000)]
    assert (
        _measure([*history, with_images], None, Scripted())
        == _measure([*history, text], None, Scripted()) + IMAGE_TOKENS + 258 * 20
    )


def test_an_images_size_is_read_from_its_header():
    import struct

    from nontainer.adapters.agno_compaction import image_size

    gif = b"GIF89a" + struct.pack("<HH", 640, 480)
    vp8x = (
        b"RIFF\0\0\0\0WEBPVP8X"
        + b"\0" * 8
        + (1279).to_bytes(3, "little")
        + (799).to_bytes(3, "little")
    )
    vp8l = (
        b"RIFF\0\0\0\0WEBPVP8L\0\0\0\0\x2f"
        + (1279 | (799 << 14)).to_bytes(4, "little")
        + b"\0" * 5
    )
    vp8 = (
        b"RIFF\0\0\0\0WEBPVP8 \0\0\0\0"
        + b"\0\0\0\x9d\x01\x2a"
        + struct.pack("<HH", 1280, 800)
    )
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\0" + b"\0" * 9
    sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, 800, 1280, 3)
    jpeg = b"\xff\xd8" + app0 + sof0 + b"\0" * 9
    for data, size in [
        (_png_header(1280, 800), (1280, 800)),
        (gif, (640, 480)),
        (vp8x, (1280, 800)),
        (vp8l, (1280, 800)),
        (vp8, (1280, 800)),
        (jpeg, (1280, 800)),
        (b"\x89PNG\r\n", None),
        (b"plain text", None),
    ]:
        assert image_size(data) == size


@PATHS
def test_the_stored_conversation_keeps_everything(tmp_path, run):
    ws, db, agent, _ = build(tmp_path, Policy(budget=1000))
    run(agent, ["one"], "turn 1")
    run(agent, ["S", "two"], "turn 2")
    run(agent, ["S2", "three"], "turn 3")  # over budget again: a second fold
    assert len(folds(ws)) == 2
    assert stored(db, ws) == [["turn 1", "one"], ["turn 2", "two"], ["turn 3", "three"]]


@PATHS
def test_a_fold_is_applied_again_without_another_summary(tmp_path, run):
    """Under budget after the fold, the next turn reuses it: no summary
    call, and one summary pair however many calls the run makes."""
    ws, db, agent, _ = build(tmp_path, Policy(budget=1000))
    run(agent, ["one"], "turn 1")
    run(agent, ["S", "two"], "turn 2")
    agent.compression_manager.policy = Policy(budget=HUGE)
    before = len(agent.model.calls)
    run(agent, TOOL_TURN, "turn 3")

    calls = agent.model.calls[before:]
    assert (
        len(calls) == 2
        and agent.model.summary_calls() == agent.model.summary_calls()[:1]
    )
    for call in calls:
        texts = sent(call)
        assert texts[0][1].endswith("S")
        assert sum(1 for _, t in texts if t.endswith("S") and t.startswith("[")) == 1
        assert ("user", "turn 2") in texts and ("assistant", "two") in texts
        assert ("user", "turn 1") not in texts


@PATHS
def test_a_second_fold_takes_in_the_first(tmp_path, run):
    ws, db, agent, seen = build(tmp_path, Policy(budget=1000))
    run(agent, ["one"], "turn 1")
    run(agent, ["SUMMARY ONE", "two"], "turn 2")
    run(agent, ["SUMMARY TWO", "three"], "turn 3")

    first, second = folds(ws)
    assert (first.runs, second.runs) == (1, 2)
    # the second summary was written from the first and turn 2
    request = sent(agent.model.summary_calls()[-1])
    assert request[0][1].endswith("SUMMARY ONE")
    assert ("user", "turn 2") in request
    texts = sent(agent.model.agent_calls()[-1])
    assert texts[0][1].endswith("SUMMARY TWO")
    assert not any(t.endswith("SUMMARY ONE") for _, t in texts)


@PATHS
def test_a_fold_mid_run_leaves_the_run_and_it_returns_once(tmp_path, run):
    """Crossing the budget between a run's calls folds the earlier runs
    and keeps the run in progress whole. On the next turn that run is
    an earlier run, sent in full after the summary."""
    ws, db, agent, _ = build(tmp_path, Policy(budget=HUGE))
    run(agent, ["one"], "turn 1")
    # make the budget fall between turn 2's two calls
    compaction = agent.compression_manager
    original = compaction._compact

    def cross_after_first_call(messages):
        if any(m.role == "tool" and not m.from_history for m in messages):
            compaction.policy = Policy(budget=1000)
        original(messages)

    compaction._compact = cross_after_first_call
    run(agent, [TOOL_TURN[0], "MID SUMMARY", "wrote it"], "turn 2")

    [fold] = folds(ws)
    assert fold.summary == "MID SUMMARY" and fold.runs == 1
    last = sent(agent.model.agent_calls()[-1])
    assert last[0][1].endswith("MID SUMMARY")
    assert last[2] == ("user", "turn 2")
    assert any(r == "tool" for r, _ in last)

    compaction._compact = original
    compaction.policy = Policy(budget=HUGE)
    run(agent, ["three"], "turn 3")
    texts = sent(agent.model.agent_calls()[-1])
    assert texts[0][1].endswith("MID SUMMARY")
    assert ("user", "turn 2") in texts and ("assistant", "wrote it") in texts


@PATHS
def test_a_run_alone_over_budget_folds_nothing(tmp_path, run):
    ws, db, agent, _ = build(tmp_path, Policy(budget=1000))
    run(agent, TOOL_TURN, "turn 1")
    assert folds(ws) == [] and agent.model.summary_calls() == []


# -- failing open ------------------------------------------------------------------


def test_a_rewind_to_before_the_fold_sends_the_full_history(tmp_path):
    ws, db, agent, _ = build(tmp_path, Policy(budget=1000))
    run_sync(agent, ["one"], "turn 1")
    before_fold = ws.provider.head
    run_sync(agent, ["S", "two"], "turn 2")
    assert len(folds(ws)) == 1

    ws.checkout(before_fold)
    assert folds(ws) == []
    agent.compression_manager.policy = Policy(budget=HUGE)
    run_sync(agent, ["two again"], "turn 2, edited")
    texts = sent(agent.model.calls[-1])
    assert texts[:2] == [("user", "turn 1"), ("assistant", "one")]


# -- a fold too large for one request ---------------------------------------------


@PATHS
def test_a_summary_request_that_fails_falls_back_to_a_transcript(tmp_path, run):
    ws, db, agent, _ = build(tmp_path, Policy(budget=1000))
    run(agent, ["one"], "turn 1")
    agent.model.fail_when_tools_forbidden = True
    run(agent, ["FROM TRANSCRIPT", "two"], "turn 2")

    [fold] = folds(ws)
    assert fold.summary == "FROM TRANSCRIPT"
    [request] = [c for c in agent.model.calls if "<transcript>" in c["messages"][-1][1]]
    assert len(request["messages"]) == 1
    assert request["kwargs"].get("tool_choice") != "none"
    assert "[user]\nturn 1" in request["messages"][0][1]


@PATHS
def test_a_history_past_the_window_is_summarised_in_chunks(tmp_path, run):
    """Where the plain request would not fit the model's window, the
    history goes as a reduced transcript, in chunks when even that is
    too large, each folded into the summary so far."""
    ws, db, agent, _ = build(tmp_path, Policy(budget=HUGE))
    for n in range(4):
        run(agent, [f"reply {n} " + "x" * 600], f"turn {n} " + "y" * 600)
    agent.compression_manager.policy = Policy(budget=1000, window=1200)
    run(agent, ["PART 1", "PART 2", "PART 3", "PART 4", "done"], "turn 4")

    [fold] = folds(ws)
    chunked = [
        c["messages"][-1][1]
        for c in agent.model.calls
        if c["messages"] and "<transcript>" in c["messages"][-1][1]
    ]
    assert len(chunked) > 1
    assert "part 1 of" in chunked[0] and "<summary>" not in chunked[0]
    assert "<summary>\nPART 1\n</summary>" in chunked[1]
    assert fold.summary == f"PART {len(chunked)}"
    assert agent.model.summary_calls() == []  # the plain request never went


def test_a_separate_summary_model_gets_a_transcript(tmp_path):
    writer = Scripted()
    writer.script = ["WRITTEN ELSEWHERE"]
    ws, db, agent, _ = build(tmp_path, Policy(budget=1000), summary_model=writer)
    run_sync(agent, ["one"], "turn 1")
    run_sync(agent, ["two"], "turn 2")
    [fold] = folds(ws)
    assert fold.summary == "WRITTEN ELSEWHERE" and fold.model == "scripted"
    [call] = writer.calls
    assert "<transcript>" in call["messages"][0][1]
    assert agent.model.summary_calls() == []


# -- the stored conversation, whatever the agent's flags ---------------------------


def test_the_summary_pair_is_never_stored_even_with_history_stored(tmp_path):
    ws, db, agent, _ = build(tmp_path, Policy(budget=1000), store_history=True)
    run_sync(agent, ["one"], "turn 1")
    run_sync(agent, ["S", "two"], "turn 2")
    runs = db.get_session(ws.session).runs
    ids = [m.id for run in runs for m in run.messages]
    assert not any(isinstance(i, str) and i.startswith(MARK) for i in ids)


def test_a_failure_inside_compaction_never_fails_the_agents_call(tmp_path):
    ws, db, agent, _ = build(tmp_path, Policy(budget=1000))
    run_sync(agent, ["one"], "turn 1")

    def broken(*a, **k):
        raise RuntimeError("store unavailable")

    agent.compression_manager._apply = broken
    run_sync(agent, ["two"], "turn 2")
    assert stored(db, ws)[-1] == ["turn 2", "two"]


# -- measuring ---------------------------------------------------------------------


def _anthropic_like():
    """A model whose class descends from one agno's Claude module
    defines, without needing the anthropic SDK."""
    base = type("Claude", (Scripted,), {"__module__": "agno.models.anthropic.claude"})
    return type("BedrockClaude", (base,), {})()


def _reply(**usage) -> Message:
    m = Message(role="assistant", content="ok")
    m.metrics = MessageMetrics(**usage)
    return m


def test_anthropic_cache_tokens_count_toward_the_request():
    """Anthropic reports cached input apart from ``input_tokens``; a
    mostly cached request must still measure as large."""
    from nontainer.adapters.agno_compaction import _measure

    history = [
        Message(role="user", content="hi"),
        _reply(input_tokens=500, cache_read_tokens=90_000, cache_write_tokens=2_000),
    ]
    assert _measure(history, None, _anthropic_like()) >= 92_500
    # elsewhere input_tokens already includes the cached part
    assert _measure(history, None, Scripted()) < 1_000


@PATHS
def test_a_mostly_cached_claude_request_still_folds(tmp_path, run):
    ws, db, agent, _ = build(tmp_path, Policy(budget=50_000))
    agent.model = _anthropic_like()
    original = agent.model._next

    def cached(messages, kwargs):
        response = original(messages, kwargs)
        response.response_usage = MessageMetrics(
            input_tokens=200, cache_read_tokens=60_000, output_tokens=1
        )
        return response

    agent.model._next = cached
    run(agent, ["one"], "turn 1")
    run(agent, ["SUMMARY", "two"], "turn 2")
    assert [f.summary for f in folds(ws)] == ["SUMMARY"]
