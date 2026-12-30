"""The call table (``nontainer.calltable``) and ``ws-ps``: the calls a
session's tools run, listed, waited on, read back and stopped, in this
process or across processes on one store."""

import threading
import time

import pytest

from nontainer import (
    CallLost,
    HeadMoved,
    NotSupportedError,
    PythonConfig,
    ScopeClosed,
    Store,
    WorkspaceError,
)
from nontainer.adapters.tools import Toolset
from nontainer.calls import land_call, run_forked
from nontainer.calltable import CallTable, note_id, summarize

LOOP = "import time\nopen('/workspace/k.txt', 'w').write('x')\nwhile True:\n    time.sleep(0.01)"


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


def _scratch(store):
    return [n for n in store.sessions() if ".call-" in n]


def _settled(ws):
    for thread in list(ws._settling):
        thread.join(timeout=10)


def _running(table, tool="run_python", timeout=10):
    """The id of the first running call of ``tool``, once there is one."""
    deadline = time.monotonic() + timeout
    while True:
        found = [c.id for c in table.calls() if c.running and c.tool == tool]
        if found:
            return found[0]
        assert time.monotonic() < deadline, "the call never started"
        time.sleep(0.02)


def _forked(ws, timeout=10):
    """Until a forked call's scratch session is open: past its fork
    point, so a write to the session from here on is one it lacks."""
    deadline = time.monotonic() + timeout
    while not ws.runtime._linked:
        assert time.monotonic() < deadline, "the call never forked"
        time.sleep(0.02)


def _in_background(fn):
    box = {}
    thread = threading.Thread(target=lambda: box.setdefault("out", fn()))
    thread.start()
    return thread, box


# -- what the table records ------------------------------------------------------


@pytest.mark.parametrize("calls", ["in_place", "fork"])
def test_every_terminal_and_python_call_is_recorded(ws, calls):
    toolset = Toolset(ws, calls=calls, tools="split")
    toolset.terminal("echo hi > a.txt\ncat a.txt")
    toolset.run_python("print(6 * 7)")
    toolset.terminal("exit 3")
    first, second, third = toolset.call_table.calls()
    assert (first.id, first.tool, first.summary, first.state) == (
        "t1",
        "terminal",
        "echo hi > a.txt …",
        "done",
    )
    assert (second.id, second.tool, second.state) == ("t2", "run_python", "done")
    assert third.error and third.state == "done"
    assert toolset.call_table.output("t2").strip() == "42"
    assert first.finished >= first.started and not first.running
    if calls == "fork":
        assert first.commit is not None and first.fork is None
    file_write = toolset.file_write("/workspace/b.txt", "b")
    assert not file_write.is_error
    assert len(toolset.call_table.calls()) == 3  # file tools are not calls


def test_a_call_that_raises_is_recorded_failed(ws, monkeypatch):
    toolset = Toolset(ws)

    def boom(command, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(ws, "terminal", boom)
    with pytest.raises(RuntimeError, match="boom"):
        toolset.terminal("echo x")
    (call,) = toolset.call_table.calls()
    assert call.state == "failed" and call.error
    assert toolset.call_table.output(call.id) == "RuntimeError: boom"


def test_a_verdict_that_raises_settles_the_scratch_session(ws, store, monkeypatch):
    toolset = Toolset(ws, calls="fork")
    before = ws.head

    def unreadable(call_id):
        raise OSError("the call table can't be read")

    monkeypatch.setattr(toolset.call_table, "_verdict", unreadable)
    with pytest.raises(OSError, match="can't be read"):
        toolset.terminal("echo x > x.txt")
    _settled(ws)
    assert not ws.runtime._linked
    assert _scratch(store) == []
    assert ws.head == before
    (call,) = toolset.call_table.calls()
    assert call.state == "failed" and call.fork is None


def test_a_failure_that_cant_be_recorded_still_raises_the_calls_error(ws, monkeypatch):
    toolset = Toolset(ws)

    def boom(command, **kwargs):
        raise RuntimeError("boom")

    def unwritable(*args, **kwargs):
        raise OSError("the call table can't be written")

    monkeypatch.setattr(ws, "terminal", boom)
    monkeypatch.setattr(toolset.call_table, "_finish", unwritable)
    with pytest.raises(RuntimeError, match="boom"):
        toolset.terminal("echo x")


def test_a_change_that_no_longer_applies_is_recorded_held(ws, store):
    ws.files.write("/workspace/a.txt", "base\n")
    toolset = Toolset(ws, calls="fork", tools="split")
    thread, box = _in_background(
        lambda: toolset.run_python(
            "import time\ntime.sleep(0.4)\nopen('/workspace/a.txt', 'w').write('call')"
        )
    )
    _forked(ws)
    ws.files.write("/workspace/a.txt", "session\n")
    thread.join()
    (call,) = toolset.call_table.calls()
    assert call.state == "held" and call.error
    assert call.fork in box["out"].text
    _settled(ws)
    assert call.fork in store.sessions()


def test_summaries_keep_the_first_line_cut_short():
    assert summarize("  ls -la  ") == "ls -la"
    assert summarize("\n\nmake\nmake test") == "make …"
    long = "x" * 200
    assert summarize(long).endswith(" …") and len(summarize(long)) <= 82
    assert summarize("") == ""


def test_only_the_newest_finished_calls_are_kept(ws):
    CallTable(keep=2).attach(ws)
    toolset = Toolset(ws)
    for n in range(4):
        toolset.terminal(f"echo {n}")
    calls = toolset.call_table.calls()
    assert [c.id for c in calls] == ["t3", "t4"]
    with pytest.raises(KeyError):
        toolset.call_table.output("t1")
    assert toolset.call_table.output("t3").strip() == "2"


def test_the_calls_kept_are_those_that_finished_last_not_started_last():
    """A long call isn't forgotten as it finishes because a shorter one
    started after it."""
    table = CallTable(keep=1)
    long = table.start("terminal", "sleep 9")
    short = table.start("terminal", "ls")
    short.finish("done", output="short")
    time.sleep(0.01)
    long.finish("done", output="long")
    assert [c.id for c in table.calls()] == [long.id]
    assert table.output(long.id) == "long"


def test_the_table_refuses_settings_that_cannot_work():
    with pytest.raises(ValueError, match="beat_every"):
        CallTable(beat_every=10, orphan_after=5)
    with pytest.raises(ValueError, match="poll_every"):
        CallTable(poll_every=0)
    with pytest.raises(ValueError, match="keep"):
        CallTable(keep=-1)


# -- ws-ps -------------------------------------------------------------------------


def test_ws_ps_lists_calls_and_reads_a_result_back(ws):
    toolset = Toolset(ws, calls="fork")
    toolset.terminal("echo one")
    toolset.terminal("false")
    listing = toolset.terminal("ws-ps").text
    lines = listing.splitlines()
    assert lines[0].split() == ["ID", "STATE", "TIME", "TOOL", "COMMAND"]
    assert lines[1].split()[:2] == ["t1", "done"] and lines[1].endswith("echo one")
    assert lines[2].split()[:2] == ["t2", "error"]
    # the call running ws-ps is itself a call, still running
    assert lines[3].split()[:2] == ["t3", "running"]
    assert toolset.terminal("ws-ps out t1").text.strip() == "one"


def test_ws_ps_limits_its_listing(ws):
    toolset = Toolset(ws)
    for n in range(3):
        toolset.terminal(f"echo {n}")
    out = toolset.terminal("ws-ps -n 2").text
    # ws-ps is call t4 itself, so the last two are t3 and t4
    assert "\nt1 " not in out and "\nt3 " in out
    assert "(2 earlier; ws-ps -a lists them)" in out
    assert "t1 " in toolset.terminal("ws-ps -a").text
    assert "t1 " in toolset.terminal("ws-ps list --all").text


@pytest.mark.parametrize(
    "command,message",
    [
        ("ws-ps bogus", "unknown subcommand"),
        ("ws-ps -n", "-n needs a number"),
        ("ws-ps kill", "kill needs a call id"),
        ("ws-ps wait t1", "unknown subcommand"),
        ("ws-ps out", "out takes one call id"),
    ],
)
def test_ws_ps_refuses_what_it_cannot_parse(ws, command, message):
    out = Toolset(ws).terminal(command)
    assert out.is_error and message in out.text and "usage: ws-ps" in out.text


def test_ws_ps_names_a_call_it_does_not_keep(ws):
    out = Toolset(ws).terminal("ws-ps out t99")
    assert out.is_error and "no call 't99'" in out.text


def test_ws_ps_will_not_kill_itself(ws):
    toolset = Toolset(ws, calls="fork")
    out = toolset.terminal("ws-ps kill t1")
    assert out.is_error and "that is this call" in out.text


def test_ws_ps_in_place_knows_its_own_call_too(ws):
    out = Toolset(ws).terminal("ws-ps kill t1")
    assert out.is_error and "that is this call" in out.text


def test_ws_ps_says_when_a_call_has_ended(ws):
    toolset = Toolset(ws)
    toolset.terminal("true")
    assert "already ended (done)" in toolset.terminal("ws-ps kill t1").text


def test_ws_ps_without_a_table_says_so(store):
    from nontainer.wsps import register_wsps

    with store.open("bare") as bare:
        register_wsps(bare)
        out = bare.terminal("ws-ps")
    assert out.exit_code == 1 and "no calls are recorded" in out.stderr


def test_ws_ps_help(ws):
    out = Toolset(ws).terminal("ws-ps --help").text
    assert "usage: ws-ps" in out and "ws-ps kill ID" in out


# -- stopping calls --------------------------------------------------------------


def test_killing_a_forked_call_drops_its_change(ws, store):
    toolset = Toolset(ws, calls="fork", tools="split")
    thread, box = _in_background(lambda: toolset.run_python(LOOP))
    call_id = _running(toolset.call_table)
    time.sleep(0.2)
    assert toolset.call_table.kill(call_id)
    thread.join(timeout=10)
    assert not thread.is_alive()
    out = box["out"]
    assert out.is_error and f"call {call_id} was stopped" in out.text
    assert "Nothing it changed was applied" in out.text
    assert not ws.files.exists("/workspace/k.txt")
    assert toolset.call_table.get(call_id).state == "killed"
    _settled(ws)
    assert _scratch(store) == []
    assert not toolset.call_table.kill(call_id)  # already ended


def test_killing_a_call_ends_it_inside_a_long_sleep(ws):
    toolset = Toolset(ws, tools="split")
    started = time.monotonic()
    thread, box = _in_background(
        lambda: toolset.run_python("import time\ntime.sleep(60)")
    )
    call_id = _running(toolset.call_table)
    time.sleep(0.2)
    assert toolset.call_table.kill(call_id)
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert box["out"].is_error and f"call {call_id} was stopped" in box["out"].text
    assert time.monotonic() - started < 10


def test_a_timeout_ends_a_call_inside_a_long_sleep(store):
    with store.open("slow", python=PythonConfig(timeout=1)) as slow:
        started = time.monotonic()
        result = slow.run_python("import time\ntime.sleep(60)")
    assert result.error and time.monotonic() - started < 10


def test_killing_a_call_running_in_place_interrupts_it(ws):
    toolset = Toolset(ws, tools="split")
    thread, box = _in_background(lambda: toolset.run_python(LOOP))
    call_id = _running(toolset.call_table)
    assert toolset.call_table.kill(call_id)
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert box["out"].is_error and f"call {call_id} was stopped" in box["out"].text
    assert "Nothing it changed" not in box["out"].text
    assert toolset.call_table.get(call_id).state == "killed"


def test_a_kill_before_the_call_reaches_its_sandbox_still_stops_it(ws):
    """An interrupt touches only code already running: the table keeps
    interrupting a killed call until it ends."""
    table = CallTable(poll_every=0.05)
    table.attach(ws)
    toolset = Toolset(ws, calls="fork", tools="split")
    started = threading.Event()
    real_start = table.start

    def start_then_kill(*args, **kwargs):
        live = real_start(*args, **kwargs)
        started.set()
        live._kill()
        return live

    table.start = start_then_kill
    thread, box = _in_background(lambda: toolset.run_python(LOOP))
    started.wait(10)
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert box["out"].is_error and not ws.files.exists("/workspace/k.txt")


def test_a_kill_comes_too_late_once_the_change_lands(ws):
    table = CallTable()
    live = table.start("terminal", "echo x")
    assert live._decide() == "land"
    assert not live._kill() and not table.kill(live.id)
    live.finish("done")
    assert table.get(live.id).state == "done"


def test_waiting_for_a_call(ws):
    toolset = Toolset(ws, tools="split")
    thread, _ = _in_background(
        lambda: toolset.run_python("import time\ntime.sleep(0.3)")
    )
    call_id = _running(toolset.call_table)
    assert toolset.call_table.wait(call_id, timeout=0.01).running
    assert toolset.call_table.wait(call_id, timeout=10).state == "done"
    thread.join()


# -- one table every process sees ----------------------------------------------


def test_a_shared_table_is_the_same_calls_for_every_table_on_the_store(tmp_path):
    store = Store(tmp_path)
    try:
        with store.open("s") as ws:
            store.calls("s").attach(ws)
            toolset = Toolset(ws, calls="fork")
            toolset.terminal("echo shared")
        assert store.calls("s").calls()[0].summary == "echo shared"
    finally:
        store.close()
    # and it outlives the process: a new Store on the same path reads it
    again = Store(tmp_path)
    try:
        table = again.calls("s")
        (call,) = table.calls()
        assert call.state == "done" and table.output("t1").strip() == "shared"
    finally:
        again.close()


def test_another_table_can_wait_for_and_stop_a_call(store, ws):
    store.calls("s", poll_every=0.05).attach(ws)
    toolset = Toolset(ws, calls="fork", tools="split")
    other = store.calls("s", poll_every=0.05)
    thread, box = _in_background(lambda: toolset.run_python(LOOP))
    call_id = _running(other)
    time.sleep(0.2)
    assert other.wait(call_id, timeout=0.01).running
    assert other.kill(call_id)  # a request the owner carries out
    assert other.get(call_id).kill_requested
    ended = other.wait(call_id, timeout=10)
    assert ended.state == "killed"
    thread.join(timeout=10)
    assert box["out"].is_error and not ws.files.exists("/workspace/k.txt")


def test_a_call_whose_process_stopped_is_lost_and_the_agent_told(store, ws):
    owner = store.calls("s")
    live = owner.start("terminal", "make build", fork="s.call-abcdef")
    # another table that counts a lease as lapsed at once: as if the
    # owner had stopped renewing it long ago
    other = store.calls("s", beat_every=0.01, orphan_after=0.02)
    time.sleep(0.05)
    # reading changes nothing: the call reads as running until a reconcile
    assert other.get(live.id).running and other.calls()[0].running
    assert not ws.inbox().pending()
    other.reconcile()
    (call,) = other.calls()
    assert call.state == "lost" and call.fork == "s.call-abcdef" and call.noted
    notes = ws.inbox().pending()
    assert [n.id for n in notes] == [note_id(live.id, owner.owner)]
    assert notes[0].call == live.id
    assert "s.call-abcdef" in notes[0].text and notes[0].kind == "mechanism"
    other.reconcile()
    assert len(ws.inbox().pending()) == 1  # told once
    # the owner's own record of the end does not overwrite the loss
    live.finish("done", output="late")
    assert other.get(live.id).state == "lost"
    assert other.output(live.id) is None


def test_a_call_told_of_before_it_was_lost_is_not_told_of_again(store, ws):
    owner = store.calls("s")
    live = owner.start("terminal", "make build", fork="s.call-abcdef")
    # its end note went in, and then its process died before the row ended
    ws.inbox().put(
        "Call t1 finished.",
        id=note_id(live.id, owner.owner),
        kind="mechanism",
        label="ws-ps",
        call=live.id,
        if_absent=True,
    )
    other = store.calls("s", beat_every=0.01, orphan_after=0.02)
    time.sleep(0.05)
    other.reconcile()
    assert other.get(live.id).state == "lost" and other.get(live.id).noted
    assert [n.text for n in ws.inbox().pending()] == ["Call t1 finished."]


def test_a_wait_on_a_call_whose_process_stopped_ends_with_it_lost(store, ws):
    owner = store.calls("s")
    live = owner.start("terminal", "make build")
    other = store.calls("s", beat_every=0.01, orphan_after=0.02)
    time.sleep(0.05)
    started = time.monotonic()
    assert other.wait(live.id, timeout=10).state == "lost"
    assert time.monotonic() - started < 5
    assert [n.id for n in ws.inbox().pending()] == [note_id(live.id, owner.owner)]


def test_a_tables_own_wait_ends_on_a_call_another_table_found_lost(store, ws):
    """As a suspended process: its lease lapsed while it slept, and
    another table marked its call lost. Its own wait ends with that."""
    owner = store.calls("s", poll_every=0.05)
    live = owner.start("terminal", "make build")
    other = store.calls("s", beat_every=0.01, orphan_after=0.02)
    time.sleep(0.05)
    assert other.reconcile()
    started = time.monotonic()
    assert owner.wait(live.id, timeout=10).state == "lost"
    assert time.monotonic() - started < 5
    live.finish("done")


def test_a_kill_of_a_call_whose_process_stopped_finds_it_lost(store, ws):
    live = store.calls("s").start("terminal", "make build")
    other = store.calls("s", beat_every=0.01, orphan_after=0.02)
    time.sleep(0.05)
    assert not other.kill(live.id)  # nobody is left to carry a kill out
    call = other.get(live.id)
    assert call.state == "lost" and not call.kill_requested


def test_a_running_table_reconciles_on_its_beat(store, ws):
    dead = store.calls("s").start("terminal", "make build")
    owner = store.calls("s", beat_every=0.05, orphan_after=0.1, poll_every=0.02)
    live = owner.start("terminal", "sleep 1")
    try:
        deadline = time.monotonic() + 10
        while store.calls("s").get(dead.id).running:
            assert time.monotonic() < deadline, "the beat never reconciled"
            time.sleep(0.02)
        assert store.calls("s").get(dead.id).state == "lost"
    finally:
        live.finish("done")


def test_reconciling_a_memory_table_changes_nothing():
    table = CallTable()
    live = table.start("terminal", "sleep 1")
    table.reconcile()
    assert table.get(live.id).running
    live.finish("done")


def test_a_lost_wait_for_a_delegate_says_it_only_waited(store, ws):
    store.calls("s").start("sessions", "ask: survey the repo")
    other = store.calls("s", beat_every=0.01, orphan_after=0.02)
    time.sleep(0.05)
    other.reconcile()
    assert other.calls()[0].state == "lost"
    (note,) = ws.inbox().pending()
    assert "It only waited: sessions list shows what became of the delegate" in (
        note.text
    )


# Writes a file, says so, and runs on until the test lets it end.
GATED = """import time
open('/workspace/early.txt', 'w').write('x')
started()
while not released():
    time.sleep(0.01)
open('/workspace/late.txt', 'w').write('x')
"""


def _lost_while_running(store, *, poll_every, calls="fork", code=GATED):
    """A call of a new session, found lost by another table once its
    script says it has started: its toolset, its id, the thread running
    it, its result's box, and the event that lets the script end."""
    started, go = threading.Event(), threading.Event()
    ws = store.open(
        "gated",
        python=PythonConfig(
            host_objects={"started": started.set, "released": go.is_set}
        ),
    )
    store.calls("gated", poll_every=poll_every).attach(ws)
    toolset = Toolset(ws, calls=calls, tools="split")
    thread, box = _in_background(lambda: toolset.run_python(code))
    assert started.wait(30), "the script never started"
    # the owner never counts its own call lost, so it is looked up there
    call_id = _running(toolset.call_table)
    other = store.calls("gated", beat_every=0.01, orphan_after=0.02)
    time.sleep(0.05)
    other.reconcile()
    assert other.get(call_id).state == "lost"
    return ws, call_id, thread, box, go


def test_a_forked_call_found_lost_keeps_its_change(store):
    # The owner doesn't look at its row before the call ends.
    ws, call_id, thread, box, go = _lost_while_running(store, poll_every=30)
    with ws:
        go.set()
        thread.join(timeout=30)
        out = box["out"]
        assert out.is_error and "NOT applied" in out.text
        assert not ws.files.exists("/workspace/late.txt")
        fork = ws._call_table.get(call_id).fork
        _settled(ws)
        with store.open(fork) as kept:
            assert kept.files.read("/workspace/late.txt") == b"x"


def test_a_forked_call_stopped_because_it_was_lost_keeps_its_change(store):
    """The owner finds the loss while the call runs, and stops it, since
    it can't land. The agent was told where the call's work is, so it is
    still there, and nobody is said to have killed the call."""
    ws, call_id, thread, box, _ = _lost_while_running(store, poll_every=0.05)
    with ws:
        thread.join(timeout=30)
        assert not thread.is_alive(), "the lost call was not stopped"
        out = box["out"]
        assert out.is_error and "NOT applied" in out.text
        assert "ws-ps kill" not in out.text
        assert not ws.files.exists("/workspace/early.txt")
        call = ws._call_table.get(call_id)
        assert call.state == "lost" and call.fork in out.text
        (note,) = ws.inbox().pending()
        assert call.fork in note.text
        _settled(ws)
        with store.open(call.fork) as kept:
            assert kept.files.read("/workspace/early.txt") == b"x"
            assert not kept.files.exists("/workspace/late.txt")


@pytest.mark.parametrize("calls", ["in_place", "fork"])
def test_a_lost_call_with_nothing_to_keep_says_why_it_was_stopped(store, calls):
    ws, call_id, thread, box, _ = _lost_while_running(
        store,
        poll_every=0.05,
        calls=calls,
        code="import time\nstarted()\nwhile True:\n    time.sleep(0.01)",
    )
    with ws:
        thread.join(timeout=30)
        assert not thread.is_alive(), "the lost call was not stopped"
        text = box["out"].text
        assert f"call {call_id} was stopped" in text and "marked it lost" in text
        assert "ws-ps kill" not in text


def test_a_kill_of_a_call_already_found_lost_keeps_its_change(store):
    """The agent has been told the call's work is on its scratch session
    by then, so the kill stops the call and leaves the work."""
    ws, call_id, thread, box, _ = _lost_while_running(store, poll_every=30)
    with ws:
        ws._call_table.kill(call_id)
        thread.join(timeout=30)
        assert not thread.is_alive()
        _settled(ws)
        with store.open(ws._call_table.get(call_id).fork) as kept:
            assert kept.files.read("/workspace/early.txt") == b"x"


def test_a_sweep_deletes_the_sessions_held_and_lost_calls_left(store, ws):
    table = store.calls("s")
    table.attach(ws)
    toolset = Toolset(ws, calls="fork", tools="split")
    ws.files.write("/workspace/a.txt", "base\n")
    thread, _ = _in_background(
        lambda: toolset.run_python(
            "import time\ntime.sleep(0.3)\nopen('/workspace/a.txt', 'w').write('call')"
        )
    )
    call_id = _running(table)
    _forked(ws)
    ws.files.write("/workspace/a.txt", "session\n")
    thread.join()
    _settled(ws)
    fork = table.get(call_id).fork
    assert fork in store.sessions()
    assert table.sweep(idle=3600) == []
    assert table.sweep(idle=0) == [fork]
    assert fork not in store.sessions() and table.get(call_id).fork is None


def test_a_table_without_a_store_has_nothing_to_sweep():
    with pytest.raises(ValueError, match="store="):
        CallTable().sweep(idle=0)


def test_deleting_a_session_deletes_its_calls(store):
    with store.open("gone") as ws:
        store.calls("gone").attach(ws)
        Toolset(ws).terminal("true")
    assert store.calls("gone").calls()
    store.delete("gone")
    assert store.calls("gone").calls() == []


def test_a_store_without_shared_state_has_no_shared_table(tmp_path):
    store = Store(tmp_path, backend="agentfs")
    try:
        with pytest.raises(NotSupportedError, match="CallTable"):
            store.calls("s")
    finally:
        store.close()


# -- forks and scratch sessions ------------------------------------------------


def test_a_scratch_session_whose_name_is_taken_takes_another(store, ws):
    table = CallTable()
    with store.open("s.call-taken"):
        pass
    ws._call_table = table
    live = table.start("terminal", "echo x > x.txt", fork="s.call-taken")
    result, landing = run_forked(
        ws, "terminal", lambda f: f.terminal("echo x > x.txt"), live=live
    )
    assert result.exit_code == 0 and landing.landed
    assert live.fork != "s.call-taken" and table.get(live.id).fork == live.fork


def test_a_delegate_fork_has_its_own_ws_ps(ws):
    Toolset(ws).terminal("echo parent")
    child = ws.fork("child")
    try:
        out = child.terminal("ws-ps")
        assert out.exit_code == 1 and "no calls are recorded" in out.stderr
        Toolset(child).terminal("echo child")
        assert "echo child" in child.terminal("ws-ps").stdout
        assert "echo parent" not in child.terminal("ws-ps").stdout
    finally:
        child.close()


def test_the_process_rung_records_calls_too(store):
    ws = store.open("p", python=PythonConfig(isolation="process"))
    try:
        toolset = Toolset(ws, calls="fork", tools="split")
        toolset.run_python("print('worker')")
        assert toolset.call_table.output("t1").strip() == "worker"
    finally:
        ws.close()


def test_the_agno_toolkit_records_into_the_table_it_is_given(ws):
    pytest.importorskip("agno")
    from nontainer.adapters.agno import WorkspaceTools

    table = CallTable()
    table.attach(ws)
    toolkit = WorkspaceTools(ws)
    assert toolkit.call_table is table
    assert ws.terminal("ws-ps").stdout == "no calls\n"


def test_the_agno_toolkit_listens_where_the_attached_table_tells(store, ws):
    pytest.importorskip("agno")
    from nontainer.adapters.agno import WorkspaceTools

    class Runner:
        def run(self, session, task, *, budget=None):  # pragma: no cover
            return "unused"

    table = store.calls("s")
    table.attach(ws)
    toolkit = WorkspaceTools(ws, sessions=Runner())
    assert toolkit.inbox is table.inbox
    assert toolkit.call_table is table
    toolkit._toolset.sessions.close()


def test_the_mcp_server_records_into_the_table_attached(ws):
    pytest.importorskip("mcp")
    from nontainer.adapters.mcp import build_server

    table = CallTable()
    table.attach(ws)
    build_server(ws)
    table.start("terminal", "echo from elsewhere").finish("done")
    assert "echo from elsewhere" in ws.terminal("ws-ps").stdout


def test_a_call_that_ran_in_place_lets_go_of_the_runtime_before_the_next(
    ws, monkeypatch
):
    """The result is rendered after the fence is released, while the next
    call may already be running in place: killing the first then must not
    interrupt the second."""
    import nontainer.adapters.tools as tools

    toolset = Toolset(ws, tools="split")
    rendering, go_on = threading.Event(), threading.Event()
    real = tools.render_terminal

    def slow_render(result):
        if not rendering.is_set():
            rendering.set()
            go_on.wait(10)
        return real(result)

    monkeypatch.setattr(tools, "render_terminal", slow_render)
    first, _ = _in_background(lambda: toolset.terminal("echo first"))
    assert rendering.wait(10)
    second, box = _in_background(
        lambda: toolset.run_python(
            "import time\nfor _ in range(40):\n    time.sleep(0.01)"
        )
    )
    _running(toolset.call_table)
    deadline = time.monotonic() + 10
    while not ws.runtime.executor._running:
        assert time.monotonic() < deadline, "the second call never ran"
        time.sleep(0.01)
    assert not toolset.call_table.kill("t1")  # it has ended: too late
    go_on.set()
    first.join(timeout=10)
    second.join(timeout=10)
    assert not box["out"].is_error, box["out"].text
    assert toolset.call_table.get("t1").state == "done"


def test_a_table_that_keeps_no_calls_keeps_no_outputs():
    table = CallTable(keep=0)
    for n in range(3):
        table.start("terminal", f"echo {n}").finish("done", output=str(n))
    assert table.calls() == []
    assert table._records.outputs(["t1", "t2", "t3"]) == {}


def test_a_loss_found_after_the_landing_was_claimed_says_it_may_have_landed(store, ws):
    """The landing is claimed in one compare-and-swap with the check that
    the call is still running and the owner's: a loss found after the
    claim can't say how the call ended, and the owner's end replaces it."""
    owner = store.calls("s")
    live = owner.start("run_python", "work()", fork="s.call-landing")
    assert live._decide() == "land"
    other = store.calls("s", beat_every=0.01, orphan_after=0.02)
    time.sleep(0.05)
    other.reconcile()
    lost = other.get(live.id)
    assert lost.state == "lost" and lost.landing
    (note,) = ws.inbox().pending()
    assert "may already be in the workspace" in note.text
    assert not other.kill(live.id)  # too late, and not running anyway
    live.finish("done", output="landed", commit="c0ffee")
    ended = other.get(live.id)
    assert (ended.state, ended.commit) == ("done", "c0ffee")
    assert other.output(live.id) == "landed"


def test_a_kill_asked_for_after_the_landing_was_claimed_is_too_late(store):
    owner = store.calls("s")
    live = owner.start("run_python", "work()", fork="s.call-claimed")
    assert live._decide() == "land"
    assert not store.calls("s").kill(live.id)
    assert owner.get(live.id).landing and not owner.get(live.id).kill_requested
    live.finish("done")


def test_leases_are_renewed_on_the_beat_whatever_the_polling(store):
    owner = store.calls("s", beat_every=0.05, orphan_after=0.3, poll_every=30)
    live = owner.start("terminal", "sleep 1")
    try:
        time.sleep(0.6)
        other = store.calls("s", beat_every=0.05, orphan_after=0.3)
        other.reconcile()
        assert other.get(live.id).running, "a healthy call was counted lost"
    finally:
        live.finish("done")


# -- a hook for what an interrupt doesn't reach --------------------------------


def test_a_kill_hands_the_stop_to_the_calls_hooks_once():
    table = CallTable()
    stops = []
    live = table.start("worker", "apply")
    live.on_kill(lambda: stops.append("first"))
    live.on_kill(lambda: stops.append("second"))
    assert table.kill(live.id) and table.kill(live.id)
    assert stops == ["first", "second"] and live.killed
    live.finish("killed")
    assert not table.kill(live.id) and stops == ["first", "second"]


def test_a_hook_registered_after_the_kill_is_called_at_once():
    """A kill that came before the work was handed on still reaches it."""
    table = CallTable()
    live = table.start("worker", "apply")
    assert table.kill(live.id)
    stops = []
    live.on_kill(lambda: stops.append(1))
    assert stops == [1]
    assert table.kill(live.id) and stops == [1]  # once, not again
    live.finish("killed")


def test_another_tables_kill_reaches_a_worker_the_call_waits_on(store, ws):
    """A worker in another process is past the scratch session's
    runtime: the hook is what tells it to stop, and the change it was
    staging lands nothing."""
    owner = store.calls("s", poll_every=0.05)
    owner.attach(ws)
    other = store.calls("s", poll_every=0.05)
    stopped, waiting = threading.Event(), threading.Event()
    live = owner.start("worker", "apply the worker's files")

    def apply(scratch):
        scratch.files.write("/workspace/w.txt", "staged")
        live.on_kill(stopped.set)  # the work is handed on: it can be stopped
        waiting.set()
        return stopped.wait(10)  # a stand-in for waiting on the worker

    started = time.monotonic()
    thread, box = _in_background(lambda: run_forked(ws, "worker", apply, live=live))
    assert waiting.wait(10)
    assert other.kill(live.id)
    thread.join(timeout=10)
    assert not thread.is_alive() and time.monotonic() - started < 5
    told, landing = box["out"]
    assert told and landing.killed and live.killed
    live.finish("killed")
    assert other.wait(live.id, 5).state == "killed"
    assert not ws.files.exists("/workspace/w.txt")


def test_a_kill_after_the_landing_is_claimed_reaches_no_hook(ws):
    table = CallTable()
    stops = []
    live = table.start("worker", "apply")
    live.on_kill(lambda: stops.append(1))
    _, landing = run_forked(
        ws, "worker", lambda f: f.files.write("/workspace/w.txt", "x"), live=live
    )
    assert landing.landed and landing.commit is not None
    assert not table.kill(live.id)  # too late: the change landed
    live.finish("done", commit=landing.commit)
    assert stops == [] and table.get(live.id).state == "done"
    assert ws.files.exists("/workspace/w.txt")


def test_cancelling_a_turn_hands_the_stop_to_its_calls_hooks():
    table = CallTable()
    stops = []
    live = table.start("worker", "apply", scope="turn-a", run="r1")
    live.on_kill(lambda: stops.append(1))
    assert table.cancel(scopes=["turn-a"]) == [live.id]
    assert stops == [1] and live.killed
    live.finish("killed")


def test_a_hook_that_raises_still_kills_the_call(caplog):
    table = CallTable()

    def broken():
        raise RuntimeError("the worker is unreachable")

    live = table.start("worker", "apply")
    live.on_kill(broken)
    with caplog.at_level("WARNING", logger="nontainer.calltable"):
        assert table.kill(live.id)
        assert live.killed and "unreachable" in caplog.text
        caplog.clear()
        live.on_kill(broken)  # called at once, and logged the same way
        assert "unreachable" in caplog.text
    assert live._decide() == "drop"
    live.finish("killed")


def test_a_call_with_a_hook_is_interrupted_until_it_ends(ws):
    """The hook is besides the interrupt, not instead of it: a call
    killed before its code reaches the sandbox is still stopped."""
    table = CallTable(poll_every=0.05)
    stops = []
    live = table.start("run_python", "loop")
    live.on_kill(lambda: stops.append(1))
    assert table.kill(live.id)
    thread, box = _in_background(
        lambda: run_forked(ws, "run_python", lambda f: f.run_python(LOOP), live=live)
    )
    thread.join(timeout=10)
    assert not thread.is_alive()
    _, landing = box["out"]
    assert landing.killed and stops == [1]
    live.finish("killed")
    assert not ws.files.exists("/workspace/k.txt")


# -- publishing a result made elsewhere ------------------------------------------


def _worker_result(ws, name="worker", files=None):
    """A worker's result: a session forked at ``ws``'s head, with its
    files committed. Returns ``(parent, result)``."""
    parent = ws.ref
    worker = ws.fork(name)
    try:
        for path, text in (files or {"/workspace/r.txt": "result"}).items():
            worker.files.write(path, text)
        return parent, worker.ref
    finally:
        worker.close()


def test_land_call_publishes_with_its_info_on_the_commit(store, ws):
    table = CallTable()
    live = table.start("worker", "publish")
    parent, result = _worker_result(ws)
    landing = land_call(
        ws,
        "worker",
        parent,
        result,
        live=live,
        info={"op": "op-1", "result": "r-1"},
        expect_head=parent.commit,
    )
    assert landing.landed and landing.commit == ws.head
    (entry,) = ws.log(limit=1)
    assert entry.info["op"] == "op-1" and entry.info["result"] == "r-1"
    assert entry.info["tool"] == "worker" and len(entry.info["landed"]) == 2
    assert ws.files.read("/workspace/r.txt") == b"result"
    assert not table.kill(live.id)  # too late: claimed
    live.finish("done", commit=landing.commit)


def test_land_call_after_a_winning_stop_writes_nothing(store, ws):
    owner = store.calls("s", poll_every=0.05)
    other = store.calls("s", poll_every=0.05)
    live = owner.start("worker", "publish")
    parent, result = _worker_result(ws)
    assert other.kill(live.id)
    landing = land_call(
        ws, "worker", parent, result, live=live, expect_head=parent.commit
    )
    assert landing.killed and not landing.landed and landing.commit is None
    assert ws.head == parent.commit and not ws.files.exists("/workspace/r.txt")
    live.finish("killed")
    assert other.wait(live.id, 5).state == "killed"


def test_land_call_refuses_a_moved_head_before_the_claim(store, ws):
    table = store.calls("s")  # shared: the claim is in the row
    live = table.start("worker", "publish")
    parent, result = _worker_result(ws)
    with store.open("s") as other_handle:  # an unrelated edit, elsewhere
        other_handle.files.write("/workspace/other.txt", "x")
    with pytest.raises(HeadMoved) as moved:
        land_call(ws, "worker", parent, result, live=live, expect_head=parent.commit)
    assert moved.value.expected == parent.commit
    assert not table.get(live.id).landing  # no claim spent
    assert not ws.files.exists("/workspace/r.txt")
    assert table.kill(live.id)  # still stoppable
    live.finish("killed")


def test_land_call_refuses_a_head_moved_after_the_claim(store, ws):
    """Another process can move the head between the check and the land:
    the claim was made, and nothing is written."""
    table = store.calls("s")  # shared: the claim is in the row
    live = table.start("worker", "publish")
    parent, result = _worker_result(ws)
    claim = live._decide

    def claim_then_move():
        verdict = claim()
        with store.open("s") as other_handle:
            other_handle.files.write("/workspace/other.txt", "x")
        return verdict

    live._decide = claim_then_move
    with pytest.raises(HeadMoved):
        land_call(ws, "worker", parent, result, live=live, expect_head=parent.commit)
    assert table.get(live.id).landing and not table.kill(live.id)
    assert not ws.files.exists("/workspace/r.txt")
    live.finish("failed", output="HeadMoved", error=True)
    assert table.get(live.id).state == "failed"


def test_land_call_for_a_call_found_lost_raises_call_lost(store, ws):
    owner = store.calls("s")
    live = owner.start("worker", "publish")
    parent, result = _worker_result(ws)
    other = store.calls("s", beat_every=0.01, orphan_after=0.02)
    time.sleep(0.1)
    other.reconcile()
    assert other.get(live.id).state == "lost"
    with pytest.raises(CallLost):
        land_call(ws, "worker", parent, result, live=live, expect_head=parent.commit)
    assert ws.head == parent.commit and not ws.files.exists("/workspace/r.txt")
    live.finish("failed", error=True)  # recorded over nothing: lost stands
    assert other.get(live.id).state == "lost"


@pytest.mark.parametrize("key", ["tool", "landed"])
def test_land_call_refuses_info_it_owns_before_the_claim(store, ws, key):
    table = store.calls("s")  # shared: the claim is in the row
    live = table.start("worker", "publish")
    parent, result = _worker_result(ws)
    with pytest.raises(ValueError, match=key):
        land_call(ws, "worker", parent, result, live=live, info={key: "x"})
    assert not table.get(live.id).landing
    live.finish("failed", error=True)


def test_land_call_refuses_uncommitted_writes_before_the_claim(store):
    with store.open("s", autocommit=False) as ws:
        ws.files.write("/workspace/a.txt", "a")
        ws.commit({"tool": "seed"})
        table = store.calls("s")  # shared: the claim is in the row
        live = table.start("worker", "publish")
        parent, result = _worker_result(ws)
        ws.files.write("/workspace/pending.txt", "p")
        with pytest.raises(WorkspaceError, match="uncommitted"):
            land_call(ws, "worker", parent, result, live=live)
        assert not table.get(live.id).landing
        live.finish("failed", error=True)


# -- scopes and cancel ---------------------------------------------------------


def test_cancel_stops_a_scopes_calls_and_refuses_its_later_starts():
    table = CallTable()
    mine = table.start("terminal", "sleep 9", scope="turn-a", run="r1")
    theirs = table.start("terminal", "sleep 9", scope="turn-b", run="r2")
    unscoped = table.start("terminal", "sleep 9")
    assert table.cancel(scopes=["turn-a"]) == [mine.id]
    assert mine.killed and not theirs.killed and not unscoped.killed
    with pytest.raises(ScopeClosed):
        table.start("terminal", "echo late", scope="turn-a")
    # nothing was recorded for the refused start
    assert [c.id for c in table.calls()] == [mine.id, theirs.id, unscoped.id]
    table.start("terminal", "echo", scope="turn-b").finish("done")
    table.start("terminal", "echo").finish("done")
    for live in (mine, theirs, unscoped):
        live.finish("killed" if live.killed else "done")


def test_cancel_closes_a_scope_before_any_call_starts_in_it():
    table = CallTable()
    assert table.cancel(scopes=["turn-a"]) == []
    with pytest.raises(ScopeClosed):
        table.start("terminal", "echo", scope="turn-a")


@pytest.mark.parametrize("shared", [False, True])
def test_a_forked_only_cancel_closes_the_scope_and_stops_just_its_forked_calls(
    store, shared
):
    table = store.calls("s") if shared else CallTable()
    in_place = table.start("terminal", "sleep 9", scope="turn-a", run="r1")
    forked = table.start("run_python", "spin", scope="turn-a", run="r1", fork="s.c1")
    other = table.start("run_python", "spin", scope="turn-b", run="r2", fork="s.c2")
    assert table.cancel(scopes=["turn-a"], stop="forked") == [forked.id]
    assert forked.killed and not in_place.killed and not other.killed
    assert table.get(forked.id).kill_requested
    assert not table.get(in_place.id).kill_requested
    # closed all the same: a call on its way finds it so, forked or not
    for fork in ("s.c3", None):
        with pytest.raises(ScopeClosed):
            table.start("run_python", "late", scope="turn-a", fork=fork)
    assert [c.id for c in table.calls()] == [in_place.id, forked.id, other.id]
    # the turn's own cancel, as it ends, stops the rest
    assert in_place.id in table.cancel(scopes=["turn-a"])
    assert in_place.killed and not other.killed
    for live in (in_place, forked, other):
        live.finish("killed" if live.killed else "done")


def test_cancel_refuses_a_stop_it_does_not_know():
    table = CallTable()
    with pytest.raises(ValueError, match="'all' or 'forked'"):
        table.cancel(scopes=["turn-a"], stop="fork")
    # refused before anything changed
    table.start("terminal", "echo", scope="turn-a").finish("done")


def test_unsay_takes_run_ids_not_one_id():
    table = CallTable()
    with pytest.raises(TypeError, match="collection of run ids"):
        table.unsay("r1")


def test_unsay_reaches_every_attempt_of_a_run():
    table = CallTable()
    first = table.start("terminal", "sleep 9", scope="turn-a", run="r1")
    first.finish("done")
    second = table.start("terminal", "sleep 9", scope="turn-b", run="r1")
    other = table.start("terminal", "sleep 9", scope="turn-c", run="r2")
    assert table.unsay(["r1"]) == [second.id]
    assert second.killed and not other.killed
    for scope in ("turn-a", "turn-b"):
        with pytest.raises(ScopeClosed):
            table.start("terminal", "echo", scope=scope)
    second.finish("killed")
    other.finish("done")


def test_a_closed_scope_is_forgotten_after_orphan_after():
    table = CallTable(beat_every=0.01, orphan_after=0.05)
    table.cancel(scopes=["turn-a"])
    with pytest.raises(ScopeClosed):
        table.start("terminal", "echo", scope="turn-a")
    time.sleep(0.1)
    table.start("terminal", "echo", scope="turn-a").finish("done")


def test_unsay_marks_finished_and_running_calls_quiet():
    table = CallTable()
    done = table.start("terminal", "echo", scope="turn-a", run="r1")
    done.finish("done")
    running = table.start("terminal", "sleep 9", scope="turn-a", run="r1")
    assert table.unsay(["r1"]) == [running.id]
    running.finish("killed")
    assert table.get(done.id).quiet and table.get(running.id).quiet
    assert table.get(running.id).state == "killed"


def test_a_told_call_is_kept_while_its_note_is_queued_so_an_unsay_takes_it_back():
    from nontainer.inbox import Inbox

    inbox = Inbox()
    table = CallTable(inbox=inbox, keep=0)
    live = table.start("terminal", "slow", scope="turn-a", run="r1")
    live.finish("done", output="slow done", detached=True)
    assert table.tell() == 1
    # later calls finish, and trim: the row stays while its note is queued
    table.start("terminal", "echo").finish("done")
    assert not table.reconcile()
    row = table.get(live.id)
    assert row.noted and not row.heard
    table.unsay(["r1"])
    assert inbox.pending() == []
    # unsaid, its note taken back: the next trim lets it go
    table.start("terminal", "echo").finish("done")
    with pytest.raises(KeyError):
        table.get(live.id)


def test_a_told_call_goes_once_its_note_was_read_in_a_turn_that_ended():
    from nontainer.inbox import Inbox

    inbox = Inbox()
    table = CallTable(inbox=inbox, keep=0)
    live = table.start("terminal", "slow")
    live.finish("done", detached=True)
    table.tell()
    inbox.drain()
    # delivered, not settled: an attempt thrown away would queue it again
    assert not table.reconcile()
    assert not table.get(live.id).heard
    inbox.settle()
    assert not table.reconcile()
    with pytest.raises(KeyError):
        table.get(live.id)


def test_a_cancel_from_another_table_asks_the_owner_to_stop(store):
    owner = store.calls("s", poll_every=0.05)
    live = owner.start("terminal", "sleep 9", scope="turn-a", run="r1")
    other = store.calls("s")
    assert other.cancel(scopes=["turn-a"]) == [live.id]
    assert other.get(live.id).kill_requested
    deadline = time.monotonic() + 5
    while not live.killed:
        assert time.monotonic() < deadline, "the owner never stopped its call"
        time.sleep(0.02)
    live.finish("killed")
    # the closed scope is in the shared rows: the owner refuses it too
    with pytest.raises(ScopeClosed):
        owner.start("terminal", "echo", scope="turn-a")


def test_a_run_named_late_reaches_the_calls_already_started():
    table = CallTable()
    live = table.start("terminal", "sleep 9", scope="turn-a")
    assert table.get(live.id).run is None
    table._bind_run("turn-a", "r1")
    assert table.get(live.id).run == "r1"
    assert table.unsay(["r1"]) == [live.id]
    live.finish("killed")


def test_a_run_named_late_reaches_a_call_that_starts_after(store):
    # The turn's run is read before the bind, and the row goes in after.
    table = CallTable()
    table._bind_run("turn-a", "r1")
    live = table.start("terminal", "echo", scope="turn-a")
    assert table.get(live.id).run == "r1"
    live.finish("done")
    # On a shared table, the bind's change can find no row to name
    # because the call's row is not in yet, after the call read no run.
    shared = store.calls("s")
    change = shared._records.change

    def bind_midway(decide):
        def add(rows, read):
            out = decide(rows, read)
            with shared._lock:
                shared._bound["turn-b"] = "r2"  # the bind, finding nothing
            return out

        return change(add)

    shared._records.change = bind_midway
    live = shared.start("terminal", "echo", scope="turn-b")
    shared._records.change = change
    assert shared.get(live.id).run == "r2"
    live.finish("done")


def test_a_cancel_before_the_handle_is_registered_still_kills(store):
    for table in (CallTable(), store.calls("s")):
        change = table._records.change
        calls = []

        def cancel_after_insert(decide, table=table, change=change, calls=calls):
            out = change(decide)
            if not calls:
                calls.append(out)
                table._records.change = change
                # The row is in; the live handle is not registered yet.
                assert table.cancel(scopes=["turn-a"]) == [out[0]]
            return out

        table._records.change = cancel_after_insert
        live = table.start("terminal", "sleep 9", scope="turn-a", run="r1")
        assert live.killed
        assert live._decide() == "drop"
        live.finish("killed")


def test_scopes_and_quiet_survive_the_shared_encoding(store):
    table = store.calls("s")
    live = table.start("terminal", "echo", scope="turn-a", run="r1")
    live.finish("done")
    table.unsay(["r1"])
    again = store.calls("s").get(live.id)
    assert (again.scope, again.run, again.quiet) == ("turn-a", "r1", True)


def test_another_table_on_the_store_finds_a_told_call_heard(store, ws):
    table = store.calls("s")
    live = table.start("terminal", "slow")
    live.finish("done", detached=True)
    assert table.tell() == 1
    inbox = ws.inbox()
    inbox.drain()
    assert not store.calls("s").reconcile()
    assert not store.calls("s").get(live.id).heard
    inbox.settle()
    store.calls("s").reconcile()
    assert store.calls("s").get(live.id).heard


def _delegate_row(row_id, child, *, state="done", finished=2.0, **kw):
    from nontainer.calltable import Call

    return Call(
        id=row_id,
        tool="sessions",
        summary=f"{child}: go",
        state=state,
        started=1.0,
        finished=None if state == "running" else finished,
        child=child,
        child_run=f"r.{row_id}",
        task="go",
        **kw,
    )


def test_a_child_and_its_runs_survive_the_shared_encoding(store):
    from nontainer.calltable import Child
    from nontainer.protocol import Ask

    ask = Ask("ask:r.1:aaaa", "also the date", "carried", 5.0, "r.t2")
    kid = Child(
        "s.kid",
        base="abc",
        source="refs/x",
        origin=("main~1", "abc"),
        pinned=True,
        touched=3.0,
        run="r1",
        unsaid=True,
    )
    row = _delegate_row(
        "t1",
        "s.kid",
        asks=(ask,),
        answered="answered",
        ref="def",
        changed={"seed": ("/workspace/a.md",), "elsewhere": ()},
        uncommitted=True,
    )

    def plant(rows, read):
        rows.children[kid.name] = kid
        rows.calls[row.id] = row
        rows.next = 2
        return None, {row.id: "the answer"}, set()

    store.calls("s").records.change(plant)
    again = store.calls("s").records
    rows = again.rows()
    assert rows.children == {kid.name: kid}
    assert rows.calls["t1"] == row
    assert rows.latest("s.kid") == row
    assert again.outputs(["t1"]) == {"t1": "the answer"}


def test_a_delegates_latest_run_outlasts_the_trim():
    from nontainer.calltable import Child

    table = CallTable(keep=1)

    def plant(rows, read):
        rows.children["s.kid"] = Child("s.kid")
        for n in (1, 2, 3, 4):
            rows.calls[f"t{n}"] = _delegate_row(f"t{n}", "s.kid" if n < 3 else None)
        rows.next = 5
        return None, {}, table.trim(rows)

    table.records.change(plant)
    # t2 is the child's latest run; of the rest, only the newest stays
    assert sorted(table.records.rows().calls) == ["t2", "t4"]


def test_large_answer_keeps_a_bounded_preview_and_lossless_body():
    from nontainer import Answer
    from nontainer.calltable import MAX_OUTPUT, decode_answer, encode_answer

    long = Answer(text='"quoted"\n' * (MAX_OUTPUT // 4), branch="s.kid")
    text = encode_answer(long)
    assert len(text) <= MAX_OUTPUT
    back = decode_answer(text)
    assert back.branch == "s.kid"
    assert "Preview shortened" in back.text
    assert decode_answer(encode_answer(long, full=True)) == long
    short = Answer(text="done", branch="s.kid")
    assert decode_answer(encode_answer(short)) == short
