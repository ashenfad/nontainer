"""A turn's calls are recorded under its scope, and a stopped turn stops
them: the toolset, the call table and the turn together."""

import threading
import time

import pytest

from nontainer import Store
from nontainer.adapters.tools import NOT_RUN, Toolset

# Runs until interrupted (a busy loop: an interrupt reaches python
# between steps).
LOOP = "import time\nwhile True:\n    time.sleep(0.01)"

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


@pytest.fixture
def inbox(ws):
    return ws.inbox()


def _running(table, timeout=10):
    deadline = time.monotonic() + timeout
    while True:
        found = [c.id for c in table.calls() if c.running]
        if found:
            return found[0]
        assert time.monotonic() < deadline, "the call never started"
        time.sleep(0.02)


def _ended(table, call_id, timeout=15):
    deadline = time.monotonic() + timeout
    while table.get(call_id).running:
        assert time.monotonic() < deadline, f"{call_id} still running"
        time.sleep(0.02)
    return table.get(call_id)


def _end_note(inbox, call_id, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for note in inbox.pending():
            if note.call == call_id:
                return note
        time.sleep(0.02)
    raise AssertionError(f"no note told of {call_id}'s end")


def _in_background(fn):
    box = {}
    thread = threading.Thread(target=lambda: box.setdefault("out", fn()))
    thread.start()
    return thread, box


def _detaching(ws, inbox):
    return Toolset(ws, calls="fork", detach=0.05, inbox=inbox, tools="split")


# -- what a call records -------------------------------------------------------


def test_a_turns_calls_carry_its_scope_and_run(ws):
    toolset = Toolset(ws, calls="fork", tools="split")
    with ws.turn("r1") as turn:
        toolset.terminal("echo hi")
    (call,) = toolset.call_table.calls()
    assert (call.scope, call.run) == (turn.scope, "r1")
    # outside any turn: no scope, and no turn's stop reaches it
    toolset.terminal("echo outside")
    assert toolset.call_table.calls()[-1].scope is None


def test_every_turn_attempt_has_a_scope_of_its_own(ws):
    one = ws.turn("r1")
    one.end("completed")
    two = ws.turn("r2")
    two.end("completed")
    assert one.scope.startswith("turn-") and one.scope != two.scope


def test_a_run_named_late_is_recorded_on_its_calls(ws):
    toolset = Toolset(ws, calls="fork", tools="split")
    turn = ws.turn()
    toolset.terminal("echo hi")
    assert toolset.call_table.calls()[0].run is None
    turn.bind("r9")
    assert toolset.call_table.calls()[0].run == "r9"
    turn.end("completed")


# -- a stopped turn ------------------------------------------------------------


@pytest.mark.parametrize("status", ["cancelled", "interrupted"])
def test_a_stopped_turn_stops_its_running_call(ws, status):
    toolset = Toolset(ws, calls="fork", tools="split")
    turn = ws.turn("r1")
    thread, box = _in_background(lambda: toolset.run_python(LOOP))
    call_id = _running(toolset.call_table)
    turn.end(status)
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert toolset.call_table.get(call_id).state == "killed"
    assert box["out"].is_error


def test_a_tool_call_after_its_turn_was_stopped_runs_nothing(ws):
    toolset = Toolset(ws, calls="fork", tools="split")
    turn = ws.turn("r1")
    turn.end("cancelled")
    # a tool call that was on its way when the stop came
    out = toolset.terminal("echo late > late.txt")
    assert out.text == NOT_RUN and out.is_error
    assert not ws.files.exists("/workspace/late.txt")
    assert toolset.call_table.calls() == []
    # the next turn, a resume of the run included, has a scope of its own
    with ws.turn("r2"):
        assert toolset.terminal("echo hi").text.strip() == "hi"


def test_a_completed_turn_leaves_later_calls_unscoped(ws):
    toolset = Toolset(ws, calls="fork", tools="split")
    ws.turn("r1").end("completed")
    assert toolset.terminal("echo hi").text.strip() == "hi"
    assert toolset.call_table.calls()[0].scope is None


def test_a_stop_leaves_an_earlier_turns_detached_call_running(ws, inbox):
    toolset = _detaching(ws, inbox)
    table = toolset.call_table
    first = ws.turn("r1")
    inbox.put("go on")
    assert "still running" in toolset.run_python(SLOW.format(seconds=1.0)).text
    inbox.drain()
    first.end("completed")
    ws.turn("r2").end("cancelled")
    note = _end_note(inbox, "t1")
    assert table.get("t1").state == "done" and "slow done" in note.text


# -- unsaying a turn -----------------------------------------------------------


def test_a_quiet_cancel_unsays_a_cut_turns_detached_calls(ws, inbox):
    toolset = _detaching(ws, inbox)
    table = toolset.call_table
    first = ws.turn("r1")
    inbox.put("go on")
    assert "still running" in toolset.run_python(SLOW.format(seconds=0.3)).text
    inbox.drain()
    first.end("completed")
    _end_note(inbox, "t1")  # its end is told, and the note is pending
    second = ws.turn("r2")
    inbox.put("go on")
    assert "still running" in toolset.run_python(SLOW.format(seconds=30)).text
    inbox.drain()
    second.end("completed")

    # an edit cuts both turns from the conversation
    assert table.cancel(runs=["r1", "r2"], quiet=True) == ["t2"]
    assert _ended(table, "t2").state == "killed"
    assert not any(n.call for n in inbox.pending())
    assert table.get("t1").quiet and table.get("t2").quiet
    table.reconcile()
    assert not any(n.call for n in inbox.pending())


def test_ws_ps_leaves_out_the_calls_a_cut_turn_made(ws, inbox):
    """As far as the agent knows, a call an edit unsaid never ran, so
    its listing has no row for it; the table still keeps the row."""
    toolset = Toolset(ws, inbox=inbox)
    first = ws.turn("r1")
    toolset.terminal("echo cut")
    first.end("completed")
    second = ws.turn("r2")
    toolset.terminal("echo kept")
    second.end("completed")
    table = toolset.call_table
    assert table.cancel(runs=["r1"], quiet=True) == []
    assert table.get("t1").quiet
    listing = toolset.terminal("ws-ps -a").text
    assert "echo kept" in listing and "echo cut" not in listing
    assert "\nt1 " not in listing


def test_a_call_unsaid_as_its_note_goes_in_takes_the_note_back(ws, inbox, monkeypatch):
    toolset = _detaching(ws, inbox)
    table = toolset.call_table
    put = inbox.put

    def put_then_cut(text, **kwargs):
        note = put(text, **kwargs)
        if kwargs.get("call"):
            # the cancel looked for the note just before it went in
            monkeypatch.setattr(table, "_withdraw", lambda calls: None)
            table.cancel(runs=["r1"], quiet=True)
        return note

    monkeypatch.setattr(inbox, "put", put_then_cut)
    turn = ws.turn("r1")
    inbox.put("go on")
    assert "still running" in toolset.run_python(SLOW.format(seconds=0.3)).text
    inbox.drain()
    turn.end("completed")
    row = _ended(table, "t1")
    assert row.quiet and not row.noted
    assert not any(n.call for n in inbox.pending())


def test_a_kill_that_is_not_quiet_still_tells_of_the_end(ws, inbox):
    toolset = _detaching(ws, inbox)
    table = toolset.call_table
    turn = ws.turn("r1")
    inbox.put("go on")
    assert "still running" in toolset.run_python(SLOW.format(seconds=30)).text
    inbox.drain()
    turn.end("completed")
    assert table.cancel(runs=["r1"]) == ["t1"]
    note = _end_note(inbox, "t1")
    assert "was stopped" in note.text
