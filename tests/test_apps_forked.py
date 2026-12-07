"""The agent's ``test_app`` as a call: a row in the call table, run on a
fork with ``Toolset(calls="fork")``, stopped by ``ws-ps kill``, and
detached with ``detach=``, its captures arriving with the note telling
of its end."""

import threading
import time

import pytest

from nontainer import Store
from nontainer.adapters.tools import Toolset, _actions_summary
from nontainer.apps import enable_apps
from nontainer.apps.testapp import TestAppResult

PAGE = """<!doctype html>
<html><body>
<p id="status">idle</p>
<button id="add">add</button>
<script>
document.querySelector('#add').addEventListener('click', async () => {
  const r = await fetch('api/notes', {method: 'POST',
    body: JSON.stringify({text: 'hi'})});
  document.querySelector('#status').textContent = 'saved:' + r.status;
});
</script>
</body></html>
"""

HANDLER = """
def post(req):
    cache["notes"] = list(cache.get("notes", [])) + [req.require("text")]
    return {"ok": True}
"""

SAVED = "document.querySelector('#status').textContent === 'saved:200'"
HANG = {"eval": "new Promise(r => setTimeout(r, 8000))"}


@pytest.fixture
def store():
    s = Store(memory=True)
    yield s
    s.close()


@pytest.fixture
def app(store):
    ws = store.open("s")
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.write("/workspace/app/index.html", PAGE.encode())
    ws.files.fs.write("/workspace/app/api/notes.py", HANDLER.encode())
    ws.commit()
    yield ws, rt
    ws.close()


def _end_note(inbox, call_id, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for note in inbox.pending():
            if note.id.startswith(f"call-{call_id}-end."):
                return note
        time.sleep(0.05)
    raise AssertionError(f"no note told of {call_id}'s end")


# -- without a browser ---------------------------------------------------------


def test_a_run_is_summed_up_in_one_line():
    assert _actions_summary(
        [
            {"goto": "other.html"},
            {"type": ["#name", "carol"]},
            {"click": "#add"},
            {"screenshot": True, "grid": "g", "label": "after"},
            {"assert": "document.querySelectorAll('#list li').length === 3"},
            {"press": ["ArrowLeft", "ArrowRight"], "hold": 50},
            {"wait": 200},
        ]
    ) == (
        "goto other.html, type #name, click #add, screenshot, "
        "assert document.querySelectorA…, press ArrowLeft, wait 200"
    )
    assert _actions_summary([]) == "(no actions)"


def test_an_embedders_apps_runs_in_place_as_a_call(store, monkeypatch):
    """An ``apps`` that is not an AppRuntime over this workspace (one
    that forwards runs to a worker) can't be pointed at a fork: it runs
    in place, still a row in the call table."""
    ws = store.open("s")
    try:

        class Forwarding:
            config = enable_apps(ws).config

            def test_app(self, actions, viewport="desktop", bind=None):
                return TestAppResult(ok=True)

        toolset = Toolset(ws, apps=Forwarding(), calls="fork")
        assert not toolset.test_app([{"click": "#add"}]).is_error
        (call,) = toolset.call_table.calls()
        assert (call.tool, call.summary, call.fork) == ("test_app", "click #add", None)
    finally:
        ws.close()


# -- in a browser --------------------------------------------------------------


def test_a_forked_run_is_a_call_and_lands_its_writes(app, chromium_available):
    ws, rt = app
    toolset = Toolset(ws, apps=rt, calls="fork", vision=False)
    out = toolset.test_app([{"click": "#add"}, {"assert": SAVED}, {"screenshot": True}])
    assert not out.is_error, out.text
    assert ws.cache["notes"] == ["hi"]
    assert [image.label for image in out.images] == ["capture 1"]
    (call,) = toolset.call_table.calls()
    assert call.tool == "test_app" and call.state == "done"
    assert call.commit is not None  # landed from its fork
    assert call.summary.startswith("click #add, assert document")
    listing = toolset.terminal("ws-ps").text
    assert "test_app" in listing and "click #add" in listing
    assert toolset.terminal("ws-ps out t1").text.strip() == out.text.strip()


def test_killing_a_forked_run_stops_it_and_lands_nothing(app, chromium_available):
    ws, rt = app
    toolset = Toolset(ws, apps=rt, calls="fork", vision=False)
    threading.Timer(1.5, toolset.call_table.kill, args=("t1",)).start()
    started = time.monotonic()
    out = toolset.test_app([{"click": "#add"}, {"assert": SAVED}, HANG])
    assert time.monotonic() - started < 7
    assert out.is_error
    assert "stopped (ws-ps kill). Nothing it changed was applied" in out.text
    assert "notes" not in ws.cache
    assert toolset.call_table.calls()[0].state == "killed"


def test_a_host_interrupt_leaves_a_forked_run_to_its_kill(app, chromium_available):
    """A forked run may be an earlier turn's, left running in the
    background: interrupting the workspace's runtime does not stop it,
    and killing its row does."""
    ws, rt = app
    toolset = Toolset(ws, apps=rt, calls="fork", vision=False)
    threading.Timer(1.0, ws.runtime.interrupt).start()
    threading.Timer(3.0, toolset.call_table.kill, args=("t1",)).start()
    started = time.monotonic()
    out = toolset.test_app([HANG])
    took = time.monotonic() - started
    assert 2.5 < took < 7, f"the run stopped after {took:.1f}s"
    assert out.is_error and "stopped (ws-ps kill)" in out.text
    assert toolset.call_table.calls()[0].state == "killed"


def test_a_detached_run_sends_its_captures_with_its_end_note(app, chromium_available):
    ws, rt = app
    inbox = ws.inbox()
    toolset = Toolset(ws, apps=rt, calls="fork", detach=0.05, inbox=inbox)
    assert "come back" in toolset.description("test_app")
    inbox.put("are you there?")
    out = toolset.test_app(
        [
            {"click": "#add"},
            {"eval": "new Promise(r => setTimeout(r, 1500))"},
            {"screenshot": True},
        ]
    )
    assert "[call t1 (test_app: click #add, eval new Promise" in out.text
    assert "is still running" in out.text and not out.images
    note = _end_note(inbox, "t1")
    assert "finished after" in note.text and "capture 1" in note.text
    assert [image.label for image in note.images] == ["capture 1"]
    assert note.images[0].png.startswith(b"\x89PNG")
    assert ws.cache["notes"] == ["hi"]
