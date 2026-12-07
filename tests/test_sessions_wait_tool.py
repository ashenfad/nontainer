"""The ``sessions`` tool's ``wait=true``: a call in the call table while
it waits, which a kill, the harness's cancel, an interrupt of the
workspace's runtime, a note from the person the agent works for, or
the toolset's wait limit ends early. The delegate goes on either way,
and its answer comes as it would have without the wait."""

from __future__ import annotations

import threading
import time

import pytest
from delegate_notes import aheard, heard

from nontainer import Store
from nontainer.adapters.tools import Toolset
from nontainer.inbox import Inbox
from nontainer.sessions import Sessions


class Gated:
    """Answers ``did <task>`` once ``gate`` opens (at once when unset)."""

    def __init__(self) -> None:
        self.gate: threading.Event | None = threading.Event()
        self.started = threading.Semaphore(0)

    def run(self, session, task, *, budget=None):
        self.started.release()
        if self.gate is not None:
            assert self.gate.wait(10), "the test never opened the gate"
        return f"did {task}"


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store")
    yield s
    s.close()


@pytest.fixture
def ws(store):
    w = store.open("lead")
    w.files.write("/workspace/notes.md", "# notes\n")
    w.commit()
    yield w
    w.close()


def _toolset(ws, runner, *, inbox=None, **options) -> Toolset:
    inbox = inbox if inbox is not None else Inbox()
    return Toolset(
        ws, sessions=Sessions(ws, runner, inbox=inbox), inbox=inbox, **options
    )


def _in_thread(fn, *args, **kwargs):
    """Run ``fn`` on a thread; the box holds its result once it ends."""
    box: dict[str, object] = {}

    def run() -> None:
        box["out"] = fn(*args, **kwargs)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, box


def _answer_note(inbox, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for note in inbox.pending():
            if note.kind == "mechanism" and "did " in note.text:
                return note
        time.sleep(0.02)
    raise AssertionError("no answer note arrived")


def test_a_wait_returns_the_answer_and_is_a_call(ws):
    runner = Gated()
    runner.gate = None
    inbox = Inbox()
    toolset = _toolset(ws, runner, inbox=inbox)
    try:
        out = toolset.sessions_action("ask", task="read the notes", wait=True)
        assert out.text.startswith("did read the notes")
        call, run = toolset.call_table.calls()
        assert (call.tool, call.summary, call.state) == (
            "sessions",
            "ask: read the notes",
            "done",
        )
        assert toolset.call_table.output(call.id) == out.text
        # the delegate's run is a row of the same table
        assert (run.tool, run.task, run.state) == ("sessions", "read the notes", "done")
        assert run.child is not None and run.summary.startswith(run.child)
        # Read here, so its note is not delivered too.
        assert not inbox.pending()
    finally:
        toolset.sessions.close()


def test_an_ask_that_does_not_wait_is_one_call_its_run(ws):
    runner = Gated()
    toolset = _toolset(ws, runner)
    try:
        out = toolset.sessions_action("ask", task="read the notes")
        assert out.text.startswith("delegated to ")
        (run,) = toolset.call_table.calls()
        assert run.child is not None and run.running and run.task == "read the notes"
        runner.gate.set()
    finally:
        toolset.sessions.close()


def test_a_kill_ends_the_wait_and_the_delegate_goes_on(ws):
    runner = Gated()
    inbox = Inbox()
    toolset = _toolset(ws, runner, inbox=inbox)
    try:
        thread, box = _in_thread(
            toolset.sessions_action, "ask", task="survey the repo", wait=True
        )
        runner.started.acquire(timeout=10)
        listing = toolset.terminal("ws-ps").text
        assert "sessions" in listing and "ask: survey the repo" in listing
        killed = toolset.terminal("ws-ps kill t1").text
        assert "t1: stopping the wait; the delegate goes on working" in killed
        thread.join(5)
        assert not thread.is_alive()
        text = box["out"].text
        assert text.startswith("delegated to lead.")
        assert "stopped waiting for it after" in text
        assert "call t1 was stopped (ws-ps kill)" in text
        assert "its answer arrives as a note when it lands" in text
        assert toolset.call_table.get("t1").state == "killed"
        (job,) = toolset.sessions.list()
        assert job.status == "running"

        runner.gate.set()
        note = _answer_note(inbox)
        assert "did survey the repo" in note.text
    finally:
        runner.gate.set()
        toolset.sessions.close()


def test_the_harness_cancel_ends_the_wait(ws):
    runner = Gated()
    toolset = _toolset(ws, runner)
    stop = threading.Event()
    try:
        thread, box = _in_thread(
            toolset.sessions_action,
            "ask",
            task="survey the repo",
            wait=True,
            cancelled=stop.is_set,
        )
        runner.started.acquire(timeout=10)
        stop.set()
        thread.join(5)
        text = box["out"].text
        assert "the run was cancelled" in text
        assert "its answer arrives as a note when it lands" in text
        assert toolset.call_table.get("t1").state == "done"
    finally:
        runner.gate.set()
        toolset.sessions.close()


def test_an_interrupt_of_the_workspace_ends_the_wait(ws):
    runner = Gated()
    toolset = _toolset(ws, runner)
    try:
        thread, box = _in_thread(
            toolset.sessions_action, "ask", task="survey the repo", wait=True
        )
        runner.started.acquire(timeout=10)
        ws.runtime.interrupt()
        thread.join(5)
        assert "the run was cancelled" in box["out"].text
    finally:
        runner.gate.set()
        toolset.sessions.close()


def test_a_note_for_the_agent_ends_the_wait(ws):
    """A principal note ends the wait after the grace window, with no
    ``calls="fork"`` or ``detach`` needed, and stays for the adapter to
    deliver with the result."""
    runner = Gated()
    inbox = Inbox()
    toolset = _toolset(ws, runner, inbox=inbox)
    try:
        thread, box = _in_thread(
            toolset.sessions_action, "ask", task="survey the repo", wait=True
        )
        runner.started.acquire(timeout=10)
        started = time.monotonic()
        inbox.put("are you there?")
        thread.join(10)
        assert time.monotonic() - started < 5
        assert "as a note for you came in" in box["out"].text
        assert [note.text for note in inbox.pending()] == ["are you there?"]
    finally:
        runner.gate.set()
        toolset.sessions.close()


def test_the_wait_limit_ends_the_wait(ws):
    runner = Gated()
    toolset = _toolset(ws, runner, wait_limit=0.2)
    try:
        out = toolset.sessions_action("ask", task="survey the repo", wait=True)
        assert "the longest a wait lasts here" in out.text
    finally:
        runner.gate.set()
        toolset.sessions.close()


def test_an_answer_that_is_there_wins_over_a_stop(ws):
    """The stop is asked only once a look has found no answer."""
    runner = Gated()
    runner.gate = None
    with Sessions(ws, runner, inbox=Inbox()) as sessions:
        job = sessions.ask("read the notes")
        assert heard(sessions) == [job.name]
        answer = sessions._wait_until(job.name, lambda: True)
        assert answer is not None and answer.text == "did read the notes"


def test_no_wait_is_made_on_the_loop_the_runner_needs(ws):
    """Called on the loop an async runner runs on, a wait would never
    let the run finish: the ask reads as one that did not wait."""
    import asyncio

    class Async:
        async def run(self, session, task, *, budget=None):
            return f"did {task}"

    async def main() -> None:
        sessions = Sessions(ws, Async(), inbox=Inbox())
        toolset = Toolset(ws, sessions=sessions)
        try:
            out = toolset.sessions_action("ask", task="read the notes", wait=True)
            assert out.text.startswith("delegated to ")
            assert "stopped waiting" not in out.text
            assert await aheard(sessions)
        finally:
            await sessions.aclose()

    asyncio.run(main())


def test_a_resume_into_a_running_delegate_reads_as_sent(ws):
    runner = Gated()
    toolset = _toolset(ws, runner, wait_limit=0.2)
    try:
        toolset.sessions_action("ask", task="survey the repo")
        runner.started.acquire(timeout=10)
        (job,) = toolset.sessions.list()
        out = toolset.sessions_action(
            "resume", name=job.name, task="and the docs", wait=True
        )
        assert out.text.startswith(f"sent to {job.name}: and the docs")
        assert "stopped waiting for it after" in out.text
        call = toolset.call_table.calls()[-1]
        assert call.summary == f"resume {job.name}: and the docs"
    finally:
        runner.gate.set()
        toolset.sessions.close()


def test_the_wait_limit_must_be_positive(ws):
    with pytest.raises(ValueError, match="wait_limit"):
        Toolset(ws, wait_limit=0)
    assert Toolset(ws, wait_limit=None).wait_limit is None


def test_the_description_frames_wait_by_dependency(ws):
    toolset = _toolset(ws, Gated())
    try:
        text = toolset.description("sessions")
        assert "wait=true when you need the answer before your next step" in " ".join(
            text.split()
        )
    finally:
        toolset.sessions.close()


def test_the_agno_tool_stops_waiting_when_its_run_is_cancelled(ws):
    from types import SimpleNamespace

    cancel = pytest.importorskip("agno.run.cancel")
    from nontainer.adapters.agno import WorkspaceTools

    runner = Gated()
    tk = WorkspaceTools(ws, sessions=runner)
    fc = SimpleNamespace(
        function=SimpleNamespace(_run_context=SimpleNamespace(run_id="r-wait"))
    )
    cancel.register_run("r-wait")
    try:
        thread, box = _in_thread(
            tk.functions["sessions"].entrypoint,
            action="ask",
            task="survey the repo",
            wait=True,
            fc=fc,
        )
        runner.started.acquire(timeout=10)
        cancel.cancel_run("r-wait")
        thread.join(5)
        assert "the run was cancelled" in box["out"]
    finally:
        cancel.cleanup_run("r-wait")
        runner.gate.set()
        tk.sessions.close()


def test_a_cancelled_mcp_request_ends_the_wait(ws):
    """A client's cancel (its tool-call timeout, say) ends the wait; the
    delegate goes on."""
    anyio = pytest.importorskip("anyio")
    pytest.importorskip("mcp")
    from nontainer.adapters.mcp import build_server
    from nontainer.calltable import CallTable

    runner = Gated()
    inbox = Inbox()
    table = CallTable(store=ws.store, inbox=inbox)
    helper = Sessions(ws, runner, inbox=inbox, calls=table)
    server = build_server(ws, sessions=helper, call_table=table)

    async def main() -> float:
        started = time.monotonic()
        with anyio.move_on_after(1.0):
            await server.call_tool(
                "sessions", {"action": "ask", "task": "survey the repo", "wait": True}
            )
        return time.monotonic() - started

    try:
        assert anyio.run(main) < 4
        call, run = table.calls()
        assert call.tool == "sessions" and call.state == "done"
        assert "the run was cancelled" in (table.output(call.id) or "")
        assert run.child is not None and run.running
        assert helper.list()[0].status == "running"
    finally:
        runner.gate.set()
        helper.close()
