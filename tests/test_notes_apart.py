"""Notes reach the model in a message of their own, not inside a tool
result: a person's words found inside one can read as the tool's output,
or as an injection. The inbox renders them unmarked, ``Turn`` delivers
them for a harness that builds its own messages, agno's model moves them
out of the stored tool results as each request goes out, and a note the
model has not been sent yet still counts as waiting."""

from __future__ import annotations

import asyncio
import copy
import json
import threading
import time

import pytest

from nontainer import Store
from nontainer.adapters.tools import Toolset
from nontainer.inbox import (
    MARK,
    WAKE_HINT,
    Inbox,
    NoteImage,
    default_frame,
    render,
    split,
    unmark,
)
from nontainer.sessions import Sessions

_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d494844520000000100000001080200000090"
    "7753de0000000c49444154089963f8cfc000000301010018dd8db0000000"
    "0049454e44ae426082"
)

SLOW = (
    "import time\n"
    "t = time.time()\n"
    "while time.time() - t < {seconds}:\n"
    "    pass\n"
    "print('slow done')"
)


@pytest.fixture
def store():
    s = Store(memory=True)
    yield s
    s.close()


@pytest.fixture
def ws(store):
    workspace = store.open("s")
    yield workspace
    workspace.close()


# -- rendering -----------------------------------------------------------------


def test_an_unmarked_render_is_the_notes_alone():
    box = Inbox()
    box.put("switch to a log scale")
    box.put("it answered", kind="mechanism", label="delegate otter")
    notes = box.drain()
    marked = render(notes)
    bare = render(notes, marked=False)
    assert not bare.startswith(MARK) and "---- /inbox" not in bare
    assert marked.startswith(MARK + bare)
    assert unmark(split("tool output" + marked)[1]) == bare
    assert box.render(notes, marked=False) == bare
    assert render([], marked=False) == "" and unmark("") == ""
    with pytest.raises(ValueError):
        unmark("not a block")


@pytest.mark.parametrize(
    "kind,label",
    [("principal", ""), ("mechanism", "ws-ps"), ("event", "a webhook")],
)
def test_frames_fit_either_slot(kind, label):
    """A frame reads true in a message of its own and at the end of a
    tool result alike: it names no particular tool call."""
    note = Inbox().put("x", kind=kind, label=label)
    frame = default_frame(note)
    assert "any tool's output" in frame
    assert "this tool call" not in frame and "this result" not in frame


# -- the Turn API --------------------------------------------------------------


def test_deliver_hands_back_the_notes_for_a_message_of_their_own(ws):
    inbox = Inbox()
    heard = []
    inbox.on_delivered = heard.append
    turn = ws.turn("r1", inbox=inbox)
    assert turn.deliver() == ("", [])
    inbox.put("also mention the date")
    text, notes = turn.deliver()
    assert [n.text for n in notes] == ["also mention the date"]
    assert text == render(notes, marked=False)
    assert heard == [notes]
    assert inbox.pending() == [] and len(inbox.delivered()) == 1
    turn.end("completed")
    assert inbox.delivered() == []


def test_a_note_that_cannot_be_rendered_stays_queued(ws):
    def broken(note):
        raise RuntimeError("frame failed")

    inbox = Inbox(frame=broken)
    turn = ws.turn("r1", inbox=inbox)
    inbox.put("hi")
    assert turn.deliver() == ("", [])
    assert [n.text for n in inbox.pending()] == ["hi"]
    turn.end("completed")


def test_adeliver_awaits_the_callback_and_restores_on_cancel(ws):
    inbox = Inbox()
    gate = asyncio.Event()

    async def slow(notes):
        await gate.wait()

    inbox.on_delivered = slow
    turn = ws.turn("r1", inbox=inbox)
    inbox.put("hi")

    async def main():
        task = asyncio.create_task(turn.adeliver())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert [n.text for n in inbox.pending()] == ["hi"]
        gate.set()
        text, notes = await turn.adeliver()
        assert "hi" in text and len(notes) == 1

    asyncio.run(main())
    turn.end("completed")


# -- agno: the request-time move -----------------------------------------------


def _messages(*specs):
    from agno.models.message import Message

    return [Message(**spec) for spec in specs]


def _block(*texts, **put):
    box = Inbox()
    for text in texts:
        box.put(text, **put)
    return render(box.drain())


def test_notes_move_out_of_tool_results_into_one_message_after_the_round():
    from nontainer.adapters.agno import notes_apart

    messages = _messages(
        dict(role="user", content="go"),
        dict(role="assistant", content=None),
        dict(role="tool", content="one" + _block("first"), tool_call_id="a"),
        dict(role="tool", content="two" + _block("second"), tool_call_id="b"),
        dict(role="assistant", content="done"),
    )
    before = [m.model_dump() for m in messages]
    out = notes_apart(messages)
    assert [m.role for m in out] == [
        "user",
        "assistant",
        "tool",
        "tool",
        "user",
        "assistant",
    ]
    assert [out[2].content, out[3].content] == ["one", "two"]
    assert "first" in out[4].content and "second" in out[4].content
    assert MARK.strip() not in out[4].content
    assert out[4].content.index("first") < out[4].content.index("second")
    # copies: the stored messages are left as they were
    assert [m.model_dump() for m in messages] == before
    assert out[0] is messages[0] and out[5] is messages[4]


def test_a_request_with_no_notes_passes_through():
    from nontainer.adapters.agno import notes_apart

    quoted = "a file quoting the delimiter:" + MARK + "but no trailer"
    messages = _messages(
        dict(role="user", content="go"),
        dict(role="tool", content=quoted, tool_call_id="a"),
    )
    out = notes_apart(messages)
    assert len(out) == 2 and all(a is b for a, b in zip(out, messages))


def test_note_images_leave_agnos_media_message_with_the_notes():
    from agno.media import Image

    from nontainer.adapters.agno import NOTE_IMAGE_ID, notes_apart

    own = Image(content=_PNG, format="png", id="/plot.png")
    noted = Image(content=_PNG + b"!", format="png", id=f"{NOTE_IMAGE_ID}n1/0")
    messages = _messages(
        dict(role="tool", content="plot" + _block("look"), tool_call_id="a"),
        dict(role="user", content="The tool call above...", images=[own, noted]),
        dict(role="assistant", content="ok"),
    )
    out = notes_apart(messages)
    assert [m.role for m in out] == ["tool", "user", "user", "assistant"]
    assert [i.id for i in out[1].images] == ["/plot.png"]
    assert out[2].content.endswith("look") and out[2].images == [noted]

    # A media message holding only the notes' images is left out.
    messages = _messages(
        dict(role="tool", content="hi" + _block("look"), tool_call_id="a"),
        dict(role="user", content="The tool call above...", images=[noted]),
    )
    out = notes_apart(messages)
    assert [m.role for m in out] == ["tool", "user"]
    assert out[1].images == [noted] and "look" in out[1].content


def test_a_text_note_follows_agnos_media_message_for_the_round():
    from agno.media import Image

    from nontainer.adapters.agno import notes_apart

    own = Image(content=_PNG, format="png", id="/plot.png")
    media = dict(role="user", content="The tool call above...", images=[own])
    messages = _messages(
        dict(role="tool", content="plot" + _block("look"), tool_call_id="a"),
        media,
        dict(role="assistant", content="ok"),
    )
    out = notes_apart(messages)
    assert [m.role for m in out] == ["tool", "user", "user", "assistant"]
    assert out[0].content == "plot"
    assert out[1] is messages[1]  # the media message, as it was
    assert out[2].content.endswith("look") and not out[2].images


class _Recording:
    """An agno model built on the fly: replies come from ``replies`` (text,
    or a ``(tool, args)`` call), and each request's messages are kept."""

    @staticmethod
    def make(replies):
        from agno.models.base import Model
        from agno.models.response import ModelResponse

        class Recording(Model):
            def __init__(self):
                super().__init__(id="rec", name="Rec", provider="rec")
                self.replies = list(replies)
                self.requests = []

            def _reply(self, messages):
                self.requests.append(list(messages))
                reply = self.replies.pop(0) if self.replies else "done"
                response = ModelResponse(role="assistant")
                if isinstance(reply, str):
                    response.content = reply
                else:
                    tool, args = reply
                    response.tool_calls = [
                        {
                            "id": f"call_{len(self.requests)}",
                            "type": "function",
                            "function": {"name": tool, "arguments": json.dumps(args)},
                        }
                    ]
                return response

            def invoke(self, messages, **kwargs):
                return self._reply(messages)

            async def ainvoke(self, messages, **kwargs):
                return self._reply(messages)

            def invoke_stream(self, messages, **kwargs):
                yield self._reply(messages)

            async def ainvoke_stream(self, messages, **kwargs):
                yield self._reply(messages)

            def _parse_provider_response(self, response, **kwargs):
                return response

            def _parse_provider_response_delta(self, response):
                return response

        return Recording()


def test_the_model_hook_moves_notes_and_calls_back_first():
    from agno.models.base import Model

    from nontainer.adapters.agno import move_notes_apart

    model = _Recording.make([])
    base = type(model)
    calls = []

    class Reader:
        def read(self):
            calls.append(len(model.requests))

    reader = Reader()
    move_notes_apart(model, on_request=reader.read)
    move_notes_apart(model, on_request=reader.read)  # again: no second wrap
    assert isinstance(model, base) and isinstance(model, Model)
    assert type(model).__bases__ == (base,)
    messages = _messages(
        dict(role="user", content="go"),
        dict(role="tool", content="hi" + _block("look"), tool_call_id="a"),
    )
    model.invoke(messages=messages)
    list(model.invoke_stream(messages=messages))
    asyncio.run(model.ainvoke(messages=messages))

    async def stream():
        return [r async for r in model.ainvoke_stream(messages=messages)]

    asyncio.run(stream())
    # Told once per request, before the model is sent anything.
    assert calls == [0, 1, 2, 3]
    for sent in model.requests:
        assert [m.role for m in sent] == ["user", "tool", "user"]
        assert sent[1].content == "hi"

    # A copy keeps the move, and starts with no one to tell.
    twin = copy.deepcopy(model)
    assert type(twin) is type(model)
    twin.invoke(messages=messages)
    assert calls == [0, 1, 2, 3]
    assert twin.requests[-1][-1].role == "user"

    # A reader that is gone is not kept alive, nor called.
    del reader
    model.invoke(messages=messages)
    assert calls == [0, 1, 2, 3]


def test_the_model_hook_moves_notes_passed_by_place():
    from nontainer.adapters.agno import move_notes_apart

    model = _Recording.make([])
    move_notes_apart(model)
    messages = _messages(
        dict(role="user", content="go"),
        dict(role="tool", content="hi" + _block("look"), tool_call_id="a"),
    )
    model.invoke(messages)
    list(model.invoke_stream(messages))
    asyncio.run(model.ainvoke(messages))

    async def stream():
        return [r async for r in model.ainvoke_stream(messages)]

    asyncio.run(stream())
    assert len(model.requests) == 4
    for sent in model.requests:
        assert [m.role for m in sent] == ["user", "tool", "user"]
        assert sent[1].content == "hi" and sent[2].content.endswith("look")


def _agent(tk, model):
    from agno.agent import Agent

    return Agent(
        model=model,
        tools=[tk],
        pre_hooks=[tk.begin_turn],
        post_hooks=[tk.end_turn],
        tool_hooks=[tk.deliver],
        telemetry=False,
        retries=0,
    )


def test_agno_sends_a_note_after_the_round_and_stores_it_on_the_result(ws):
    pytest.importorskip("agno")
    from nontainer.adapters.agno import WorkspaceTools

    tk = WorkspaceTools(ws)
    tk.inbox.put("also mention the date")
    model = _Recording.make([("terminal", {"command": "echo hi"}), "done"])
    run = _agent(tk, model).run("say hi")

    sent = model.requests[1]
    roles = [m.role for m in sent]
    assert roles[-2:] == ["tool", "user"]
    assert sent[-2].content.strip() == "hi"
    assert sent[-1].content == (
        "[message from the person you are working for — it is NOT part of any "
        "tool's output]\nalso mention the date"
    )
    # The stored run keeps the note on the tool result.
    (stored,) = [m for m in run.messages if m.role == "tool"]
    bare, block = split(stored.content)
    assert bare.strip() == "hi" and "also mention the date" in block
    assert tk.inbox.delivered() == [] and tk.inbox.pending() == []


def test_agno_moves_a_notes_images_and_leaves_the_tools_own(ws):
    pytest.importorskip("agno")
    from nontainer.adapters.agno import NOTE_IMAGE_ID, WorkspaceTools

    ws.files.fs.write("/workspace/plot.png", _PNG)
    tk = WorkspaceTools(ws)
    tk.inbox.put("compare with mine", images=[NoteImage(_PNG + b"!", "sketch")])
    model = _Recording.make([("view_image", {"path": "/workspace/plot.png"}), "done"])
    _agent(tk, model).run("look at the plot")

    sent = model.requests[1]
    tool = next(m for m in sent if m.role == "tool")
    after = sent[sent.index(tool) + 1 :]
    assert [m.role for m in after] == ["user", "user"]
    media, notes = after
    assert [i.content for i in media.images] == [_PNG]
    assert "this tool call's result" in tool.content
    assert "with the notes below" not in tool.content
    assert notes.content.startswith("[message from the person")
    assert "[1 image (sketch) comes with this note]" in notes.content
    assert [i.content for i in notes.images] == [_PNG + b"!"]
    assert notes.images[0].id.startswith(NOTE_IMAGE_ID)


def test_agno_with_only_a_notes_image_sends_no_media_message(ws):
    pytest.importorskip("agno")
    from nontainer.adapters.agno import WorkspaceTools

    tk = WorkspaceTools(ws)
    tk.inbox.put(
        "Call t3 finished.",
        kind="mechanism",
        label="ws-ps",
        images=[NoteImage(_PNG, "capture 1")],
    )
    model = _Recording.make([("terminal", {"command": "echo hi"}), "done"])
    _agent(tk, model).run("go")

    sent = model.requests[1]
    assert [m.role for m in sent][-2:] == ["tool", "user"]
    assert "next message" not in sent[-2].content
    assert sent[-1].content.startswith("[ws-ps — the workspace reporting")
    assert [i.content for i in sent[-1].images] == [_PNG]


# -- a note the model has not been sent yet ------------------------------------


def _toolset(ws, inbox, **kwargs):
    return Toolset(ws, calls="fork", detach=0.05, inbox=inbox, tools="split", **kwargs)


def test_a_delivered_note_not_yet_sent_detaches_the_next_call(ws):
    """The round's calls run one after another: the note delivered with
    the first reaches the model only once the last ends, so it detaches
    them as a queued note would, until the turn hears the request go
    out."""
    inbox = ws.inbox()
    toolset = _toolset(ws, inbox)
    turn = ws.turn("r1", inbox=inbox)
    inbox.put("what's in a.txt?")
    assert len(turn.deliver()[1]) == 1
    started = time.monotonic()
    out = toolset.run_python(SLOW.format(seconds=1.5))
    assert time.monotonic() - started < 1.2
    assert "is still running" in out.text

    turn.sending()
    out = toolset.run_python(SLOW.format(seconds=0.3))
    assert "slow done" in out.text
    turn.end("completed")


def test_only_a_principal_note_counts_as_unsent(ws):
    inbox = ws.inbox()
    toolset = _toolset(ws, inbox)
    turn = ws.turn("r1", inbox=inbox)
    inbox.put("answered", kind="mechanism", label="delegate otter")
    assert len(turn.deliver()[1]) == 1
    assert "slow done" in toolset.run_python(SLOW.format(seconds=0.3)).text
    turn.end("completed")


def test_an_unsent_note_ends_a_delegate_wait(ws):
    gate = threading.Event()

    class Gated:
        def run(self, session, task, *, budget=None):
            assert gate.wait(10)
            return f"did {task}"

    inbox = Inbox()
    toolset = Toolset(
        ws, sessions=Sessions(ws, Gated(), inbox=inbox), inbox=inbox, detach=False
    )
    turn = ws.turn("r1", inbox=inbox)
    try:
        inbox.put("are you there?")
        assert len(turn.deliver()[1]) == 1
        started = time.monotonic()
        out = toolset.sessions_action("ask", task="survey", wait=True)
        assert time.monotonic() - started < 5
        assert "as a note for you came in" in out.text
    finally:
        gate.set()
        toolset.sessions.close()
        turn.end("completed")


def test_agno_counts_a_note_unsent_until_the_next_request(ws):
    pytest.importorskip("agno")
    from nontainer.adapters.agno import WorkspaceTools

    tk = WorkspaceTools(ws)
    turn = ws.turn("r1", inbox=tk.inbox)
    unsent = []
    sending = turn.sending

    def spy():
        unsent.append(set(turn.unsent))
        sending()

    turn.sending = spy
    model = _Recording.make([("terminal", {"command": "echo hi"}), "done"])
    note = tk.inbox.put("hello")
    _agent(tk, model).run("go")
    # The run's start, then each request: the note delivered with the
    # tool result waits until the second request goes out.
    assert unsent == [set(), set(), {note.id}]
    assert turn.unsent == frozenset()
    turn.end("completed")


def test_agno_without_a_turn_counts_a_note_unsent_until_the_next_request(ws):
    pytest.importorskip("agno")
    from nontainer.adapters.agno import WorkspaceTools

    tk = WorkspaceTools(ws)
    toolset = tk._toolset
    unsent = []
    heard = []
    sent = toolset._sent

    def spy():
        unsent.append(set(toolset._loose_unsent))
        heard.append(toolset._principal_heard())
        sent()

    toolset._sent = spy
    model = _Recording.make([("terminal", {"command": "echo hi"}), "done"])
    note = tk.inbox.put("hello")
    _agent(tk, model).run("go")
    # No turn is open: the toolset counts the note delivered with the
    # tool result until the second request goes out.
    assert ws.turns.current is None
    assert unsent[-1] == {note.id} and heard[-1]
    assert all(not ids for ids in unsent[:-1])
    assert toolset._loose_unsent == set()


# -- telling the agent to end its turn -----------------------------------------


def test_wakes_needs_an_inbox(ws, plain_ws):
    assert Toolset(ws, wakes=True).inbox is ws.inbox()
    with pytest.raises(ValueError, match="wakes needs an inbox"):
        # no store opened it, so it has no inbox to default to
        Toolset(plain_ws, wakes=True)


def test_a_stand_in_says_to_end_the_turn_when_a_note_wakes(ws):
    inbox = ws.inbox()
    plain = _toolset(ws, inbox)
    waking = _toolset(ws, inbox, wakes=True)
    assert "end your turn" not in plain.description("terminal")
    assert "end your turn, and its note wakes you" in " ".join(
        waking.description("run_python").split()
    )
    inbox.put("hi")
    out = waking.run_python(SLOW.format(seconds=1.0))
    assert "is still running" in out.text and WAKE_HINT in out.text


def test_a_delegate_sent_off_says_to_end_the_turn_when_a_note_wakes(ws):
    gate = threading.Event()

    class Gated:
        def run(self, session, task, *, budget=None):
            assert gate.wait(10)
            return f"did {task}"

    inbox = Inbox()
    toolset = Toolset(
        ws,
        sessions=Sessions(ws, Gated(), inbox=inbox),
        inbox=inbox,
        wakes=True,
        wait_limit=0.2,
    )
    try:
        sent = toolset.sessions_action("ask", task="survey").text
        assert sent.startswith("delegated to ") and sent.endswith(WAKE_HINT)
        waited = toolset.sessions_action("ask", task="again", wait=True).text
        assert "the longest a wait lasts here" in waited
        assert waited.endswith(WAKE_HINT + "]")
    finally:
        gate.set()
        toolset.sessions.close()


def test_the_agno_toolkit_passes_wakes_through(ws):
    pytest.importorskip("agno")
    from nontainer.adapters.agno import WorkspaceTools

    assert WorkspaceTools(ws, wakes=True)._toolset.wakes is True
    assert WorkspaceTools(ws)._toolset.wakes is False
