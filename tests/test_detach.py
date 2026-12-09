"""Detaching a running call when the person the agent works for speaks
(``Toolset(detach=...)``): the call comes back as a stand-in, runs on in
the background, lands when it ends, and its end arrives as a note."""

import threading
import time

import pytest

from nontainer import Store
from nontainer.adapters.tools import DETACH_GRACE, END_INLINE, Toolset
from nontainer.calltable import CallTable, note_id
from nontainer.inbox import Inbox, default_frame, split

# A call that runs long enough for a note to detach it, and stops at once
# when interrupted (a busy loop, not a sleep: an interrupt reaches python
# between steps).
SLOW = (
    "import time\n"
    "open('slow.txt', 'w').write('slow')\n"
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


@pytest.fixture
def inbox(ws):
    return ws.inbox()


def _toolset(ws, inbox, grace=0.05, **kwargs):
    return Toolset(ws, calls="fork", detach=grace, inbox=inbox, tools="split", **kwargs)


def _finished(table, call_id, timeout=15.0):
    deadline = time.monotonic() + timeout
    while table.get(call_id).running:
        assert time.monotonic() < deadline, f"{call_id} still running"
        time.sleep(0.02)


def _end_note(inbox, call_id, timeout=15.0):
    """The note telling of call ``call_id``'s end, once it is pending.
    Other notes pending are taken out of the way first, as a delivery
    would."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for note in inbox.pending():
            if note.call == call_id:
                return note
        time.sleep(0.02)
    raise AssertionError(f"no note told of {call_id}'s end")


# -- nobody speaks -------------------------------------------------------------


def test_with_nobody_speaking_every_call_returns_its_own_result(ws, inbox):
    toolset = _toolset(ws, inbox)
    out = toolset.run_python(SLOW.format(seconds=0.3))
    assert "slow done" in out.text and not out.is_error
    assert ws.files.read("/workspace/slow.txt") == b"slow"
    assert inbox.pending() == []
    assert [(c.state, c.detached) for c in toolset.call_table.calls()] == [
        ("done", False)
    ]


def test_a_note_that_arrives_during_a_quick_call_waits_for_its_result(ws, inbox):
    toolset = _toolset(ws, inbox, grace=5.0)
    inbox.put("hello")
    out = toolset.terminal("echo hi")
    assert out.text.strip() == "hi"
    assert [n.text for n in inbox.pending()] == ["hello"]


@pytest.mark.parametrize("kind", ["mechanism", "event"])
def test_only_a_note_from_the_principal_detaches_a_call(ws, inbox, kind):
    toolset = _toolset(ws, inbox)
    inbox.put("not for detaching", kind=kind, label="someone")
    out = toolset.run_python(SLOW.format(seconds=0.5))
    assert "slow done" in out.text


# -- a person speaks -----------------------------------------------------------


def test_a_principal_note_detaches_the_running_call(ws, inbox):
    toolset = _toolset(ws, inbox)
    inbox.put("what's in a.txt?")
    started = time.monotonic()
    out = toolset.run_python(SLOW.format(seconds=1.5))
    assert time.monotonic() - started < 1.2
    assert not out.is_error
    assert out.text.startswith("[call t1 (run_python: import time …) is still running")
    assert "`ws-ps kill t1`" in out.text
    # The toolset delivers nothing itself: the note is the adapter's.
    assert [n.text for n in inbox.pending()] == ["what's in a.txt?"]
    # its row says it runs on in the background, not only once it ends
    running = toolset.call_table.get("t1")
    assert (running.state, running.detached) == ("running", True)
    inbox.drain()

    note = _end_note(inbox, "t1")
    assert note.kind == "mechanism" and note.label == "ws-ps"
    assert note.text.startswith("Call t1 (run_python: import time …) finished after")
    assert note.text.endswith("Its result:\nslow done")
    assert ws.files.read("/workspace/slow.txt") == b"slow"
    call = toolset.call_table.get("t1")
    assert call.state == "done" and call.commit == ws.head
    assert toolset.call_table.output("t1") == "slow done"


def test_a_row_that_cannot_be_marked_detached_still_comes_back(ws, inbox, monkeypatch):
    """Marking the row is for a host to show; a store that refuses it
    leaves the agent its stand-in, and the call's end marks the row."""
    toolset = _toolset(ws, inbox)

    def refuse(call_id):
        raise OSError("the store is away")

    monkeypatch.setattr(toolset.call_table, "_set_detached", refuse)
    inbox.put("what's in a.txt?")
    out = toolset.run_python(SLOW.format(seconds=1.0))
    assert out.text.startswith("[call t1 (run_python: import time …) is still running")
    assert not toolset.call_table.get("t1").detached
    inbox.drain()
    _end_note(inbox, "t1")
    _finished(toolset.call_table, "t1")
    assert toolset.call_table.get("t1").detached


def test_a_detached_call_is_told_of_before_its_row_ends(ws, inbox, monkeypatch):
    toolset = _toolset(ws, inbox)
    table = toolset.call_table
    seen = []
    finish = table._finish

    def watched(live, state, **kwargs):
        seen.append(
            (state, kwargs["detached"], kwargs["noted"])
            + (any(n.call == live.id for n in inbox.pending()),)
        )
        return finish(live, state, **kwargs)

    monkeypatch.setattr(table, "_finish", watched)
    inbox.put("go on")
    assert "still running" in toolset.run_python(SLOW.format(seconds=0.6)).text
    inbox.drain()
    note = _end_note(inbox, "t1")
    _finished(table, "t1")
    # the note was pending as the row was recorded, and the row says so
    assert seen == [("done", True, True, True)]
    assert note.id == note_id("t1", table.owner)
    row = table.get("t1")
    assert row.detached and row.noted


def test_a_detached_call_whose_note_failed_is_told_by_a_reconcile(
    ws, inbox, monkeypatch
):
    toolset = _toolset(ws, inbox)
    put = inbox.put

    def failing_put(text, **kwargs):
        if kwargs.get("call"):
            raise OSError("inbox unreachable")
        return put(text, **kwargs)

    monkeypatch.setattr(inbox, "put", failing_put)
    inbox.put("go on")
    assert "still running" in toolset.run_python(SLOW.format(seconds=0.3)).text
    inbox.drain()
    _finished(toolset.call_table, "t1")
    row = toolset.call_table.get("t1")
    assert row.state == "done" and row.detached and not row.noted
    assert not any(n.call for n in inbox.pending())

    monkeypatch.setattr(inbox, "put", put)
    toolset.call_table.reconcile()
    note = _end_note(inbox, "t1")
    assert note.id == note_id("t1", toolset.call_table.owner)
    assert note.text.startswith("Call t1 (run_python: import time …) finished.")
    assert "`ws-ps out t1`" in note.text
    assert toolset.call_table.get("t1").noted
    toolset.call_table.reconcile()
    assert [n.call for n in inbox.pending()] == ["t1"]  # told once


def test_a_call_owed_a_note_is_not_trimmed_before_it_is_told(ws, inbox, monkeypatch):
    from nontainer.calltable import CallTable

    table = CallTable(store=ws.store, inbox=inbox, keep=0)
    table.attach(ws)
    toolset = _toolset(ws, inbox)
    put = inbox.put

    def failing_put(text, **kwargs):
        if kwargs.get("call"):
            raise OSError("inbox unreachable")
        return put(text, **kwargs)

    monkeypatch.setattr(inbox, "put", failing_put)
    inbox.put("go on")
    assert "still running" in toolset.run_python(SLOW.format(seconds=0.3)).text
    inbox.drain()
    _finished(table, "t1")
    toolset.terminal("echo later")  # finishes, and trims to keep=0
    assert [c.id for c in table.calls()] == ["t1"]

    monkeypatch.setattr(inbox, "put", put)
    table.reconcile()
    assert _end_note(inbox, "t1").call == "t1"
    toolset.terminal("echo after")
    # told, its note still queued: it stays until the note is read
    assert [c.id for c in table.calls()] == ["t1"]
    inbox.drain()
    inbox.settle()
    table.reconcile()
    assert table.calls() == []


def test_a_quick_call_is_never_told_of_in_a_note(ws, inbox):
    toolset = _toolset(ws, inbox, grace=5.0)
    toolset.terminal("echo hi")
    row = toolset.call_table.get("t1")
    assert not row.detached and not row.noted
    toolset.call_table.reconcile()
    assert inbox.pending() == []


def test_calls_after_a_detach_run_beside_it_and_land(ws, inbox):
    toolset = _toolset(ws, inbox)
    inbox.put("meanwhile, write b.txt")
    out = toolset.run_python(SLOW.format(seconds=1.5))
    assert "still running" in out.text
    inbox.drain()

    # The fence is free: this call runs while t1 still does.
    started = time.monotonic()
    listing = toolset.terminal("echo b > b.txt && ws-ps")
    assert time.monotonic() - started < 1.0
    assert "t1  running" in listing.text
    assert ws.files.read("/workspace/b.txt") == b"b\n"
    assert not ws.files.exists("/workspace/slow.txt")

    _end_note(inbox, "t1")
    assert ws.files.read("/workspace/slow.txt") == b"slow"
    assert [c.state for c in toolset.call_table.calls()] == ["done", "done"]


def test_a_detached_call_whose_change_no_longer_applies_is_held(ws, inbox):
    ws.files.write("/workspace/shared.txt", "base")
    ws.commit({"tool": "seed"})
    toolset = _toolset(ws, inbox)
    inbox.put("change shared.txt now")
    code = (
        "import time\nt = time.time()\nwhile time.time() - t < 1.0:\n    pass\n"
        "open('shared.txt', 'w').write('from t1')"
    )
    assert "still running" in toolset.run_python(code).text
    inbox.drain()
    assert not toolset.terminal("echo from t2 > shared.txt").is_error

    note = _end_note(inbox, "t1")
    assert "ended with an error" in note.text
    assert "NOT applied to the workspace" in note.text
    assert ws.files.read("/workspace/shared.txt") == b"from t2\n"
    call = toolset.call_table.get("t1")
    assert call.state == "held" and call.fork is not None


def test_killing_a_detached_call_drops_its_change(ws, inbox):
    toolset = _toolset(ws, inbox)
    inbox.put("stop that")
    assert "still running" in toolset.run_python(SLOW.format(seconds=30)).text
    inbox.drain()
    killed = toolset.terminal("ws-ps kill t1")
    assert not killed.is_error, killed.text

    note = _end_note(inbox, "t1")
    assert "was stopped after" in note.text
    assert "Nothing it changed was applied" in note.text
    assert not ws.files.exists("/workspace/slow.txt")
    assert toolset.call_table.get("t1").state == "killed"


def test_a_long_result_is_cut_in_the_note_and_read_whole_with_ws_ps_out(ws, inbox):
    toolset = _toolset(ws, inbox)
    inbox.put("go on")
    code = SLOW.format(seconds=0.8) + f"\nprint('x' * {END_INLINE * 2})"
    assert "still running" in toolset.run_python(code).text
    inbox.drain()

    note = _end_note(inbox, "t1")
    assert note.text.endswith("… [`ws-ps out t1` prints all of it]")
    assert len(note.text) < END_INLINE + 300
    whole = toolset.terminal("ws-ps out t1").text
    assert "x" * (END_INLINE * 2) in whole


def test_a_detached_call_that_raises_says_so(ws, inbox):
    toolset = _toolset(ws, inbox)
    inbox.put("go on")

    def work(fork):
        time.sleep(0.6)
        raise RuntimeError("the executor went away")

    out = toolset._call("terminal", "make", work, lambda *a: None)
    assert "still running" in out.text
    inbox.drain()
    note = _end_note(inbox, "t1")
    assert note.text.startswith("Call t1 (terminal: make) failed after")
    assert note.text.endswith("RuntimeError: the executor went away")
    assert toolset.call_table.get("t1").state == "failed"


def test_a_call_that_raises_before_any_note_raises_as_it_did(ws, inbox):
    toolset = _toolset(ws, inbox)

    def work(fork):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        toolset._call("terminal", "make", work, lambda *a: None)
    assert toolset.call_table.get("t1").state == "failed"


def test_closing_the_session_waits_for_a_detached_call_to_land_and_be_told(
    store, monkeypatch
):
    ws = store.open("closing")
    inbox = ws.inbox()
    toolset = _toolset(ws, inbox)
    put = inbox.put

    def slow_put(text, **kwargs):
        # The call has landed by now: only the note is left to write.
        if kwargs.get("label") == "ws-ps":
            time.sleep(0.5)
        return put(text, **kwargs)

    monkeypatch.setattr(inbox, "put", slow_put)
    inbox.put("go on")
    assert "still running" in toolset.run_python(SLOW.format(seconds=0.8)).text
    inbox.drain()
    ws.close()
    [note] = store.inbox("closing").pending()
    assert note.call == "t1" and "slow done" in note.text
    assert note.id == note_id("t1", toolset.call_table.owner)
    assert toolset.call_table.get("t1").state == "done"
    with store.open("closing") as again:
        assert again.files.read("/workspace/slow.txt") == b"slow"


# -- what never detaches -------------------------------------------------------


def test_a_call_that_runs_in_place_never_detaches(ws, inbox):
    from nontainer.wsgit import register_wsgit

    register_wsgit(ws)
    toolset = _toolset(ws, inbox)
    inbox.put("hello")
    out = toolset.terminal(
        "ws-git status >/dev/null; python -c 'import time; time.sleep(0.5)'; echo done"
    )
    assert out.text.strip() == "done"


def test_detach_needs_forked_calls_and_an_inbox(ws, inbox, plain_ws):
    with pytest.raises(ValueError, match="calls='fork'"):
        Toolset(ws, detach=True, inbox=inbox)
    with pytest.raises(ValueError, match="needs an inbox"):
        # no store opened it, so it has no inbox to default to
        Toolset(plain_ws, calls="fork", detach=True)
    with pytest.raises(ValueError, match="detach must be"):
        Toolset(ws, calls="fork", detach=-1, inbox=inbox)
    assert Toolset(ws, calls="fork", detach=True, inbox=inbox).detach == 1.5
    assert Toolset(ws, calls="fork", detach=False).detach is None


def test_forked_calls_detach_over_the_sessions_inbox_by_default(ws, plain_ws):
    forked = Toolset(ws, calls="fork")
    assert forked.detach == DETACH_GRACE and forked.inbox is ws.inbox()
    # the table it made and attached tells the same inbox
    assert ws._call_table is forked.call_table
    assert forked.call_table.inbox is ws.inbox()
    in_place = Toolset(plain_ws)
    assert in_place.detach is None and in_place.inbox is None
    # with no inbox to default to, the default doesn't detach
    assert Toolset(plain_ws, calls="fork").detach is None


def test_calls_detach_by_default_only_where_the_table_tells_the_same_inbox(ws):
    # A detached call's end note goes in the toolset's inbox, and a quiet
    # cancel takes it back from the table's.
    Toolset(ws)  # attaches a table that tells no inbox
    assert Toolset(ws, calls="fork").detach is None
    assert Toolset(ws, calls="fork", detach=True).detach == DETACH_GRACE
    CallTable(store=ws.store, inbox=Inbox()).attach(ws)
    assert Toolset(ws, calls="fork", inbox=ws.inbox()).detach is None
    assert Toolset(ws, calls="fork").detach == DETACH_GRACE


def test_a_toolset_records_in_the_table_attached(store, ws):
    table = store.calls("s")
    table.attach(ws)
    toolset = Toolset(ws, calls="fork")
    assert toolset.call_table is table and toolset.inbox is table.inbox


# -- what the agent is told ----------------------------------------------------


def test_the_descriptions_say_a_call_can_come_back_still_running(ws, inbox):
    plain = Toolset(ws, calls="fork", tools="split", detach=False)
    detaching = _toolset(ws, inbox)
    for name in ("terminal", "run_python"):
        assert "still running" not in plain.description(name)
        text = detaching.description(name)
        assert 'A call can come back "still running"' in text
        assert "`ws-ps kill ID`" in text
    # The same tools either way: detaching changes no tool list.
    assert [t.name for t in plain.tools()] == [t.name for t in detaching.tools()]


def test_a_call_note_is_framed_as_the_workspace_reporting(inbox):
    note = inbox.put("Call t1 finished.", kind="mechanism", label="ws-ps")
    frame = default_frame(note)
    assert frame.startswith("[ws-ps — the workspace reporting on your own tool calls")
    assert "delegation" not in frame
    answer = inbox.put("done", kind="mechanism", label="delegate otter")
    assert "the delegation mechanism speaking" in default_frame(answer)


# -- the agno toolkit ----------------------------------------------------------


def test_agno_delivers_the_note_with_the_stand_in(ws):
    from agno.tools.function import Function, FunctionCall

    from nontainer.adapters.agno import WorkspaceTools

    tk = WorkspaceTools(ws, calls="fork", detach=0.05, tools="split")
    tk.inbox.put("what's the status?")
    entry = tk.functions["run_python"].entrypoint
    fn = Function(name="run_python", entrypoint=entry, tool_hooks=[tk.deliver])
    out = FunctionCall(
        function=fn, arguments={"code": SLOW.format(seconds=1.0)}
    ).execute()
    bare, notes = split(out.result)
    assert bare.startswith("[call t1 (run_python: import time …) is still running")
    assert "what's the status?" in notes
    assert tk.inbox.pending() == []

    note = _end_note(tk.inbox, "t1")
    assert "slow done" in note.text


def test_an_inbox_in_memory_detaches_too(ws):
    inbox = Inbox()
    toolset = _toolset(ws, inbox, grace=0.1)
    threading.Timer(0.2, lambda: inbox.put("hi")).start()
    out = toolset.run_python(SLOW.format(seconds=2.0))
    assert "still running" in out.text
    inbox.drain()
    assert "slow done" in _end_note(inbox, "t1").text
