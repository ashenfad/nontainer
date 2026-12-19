"""Forked calls: a tool call run on a scratch session at the session's
head, its change landed when the call ends (``Toolset(calls="fork")``)."""

import threading
import time

import pytest

from nontainer import DrainResult, PythonConfig, Store, Workspace
from nontainer.adapters.tools import Toolset
from nontainer.calls import Landing, names_ws_git, run_forked, unforkable
from nontainer.executor import LocalExecutor
from nontainer.wsgit import register_wsgit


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


def _calls(store):
    return [n for n in store.sessions() if ".call-" in n]


def _settled(ws):
    for thread in list(ws._settling):
        thread.join(timeout=10)


# -- what a forked call does ---------------------------------------------------


def test_a_forked_terminal_call_lands_its_files_and_not_its_cd(ws, store):
    toolset = Toolset(ws, calls="fork")
    out = toolset.terminal("mkdir -p d && cd d && echo hi > a.txt && pwd")
    assert not out.is_error
    assert "/workspace/d" in out.text and "cwd isn't kept" in out.text
    assert ws.files.read("/workspace/d/a.txt") == b"hi\n"
    assert ws.terminal("pwd").stdout.strip() == "/workspace"
    entry = ws.log(limit=1)[0]
    assert entry.info["tool"] == "terminal"
    assert entry.info["landed"][0].split("@")[0].startswith("s.call-")
    _settled(ws)
    assert _calls(store) == []


def test_a_forked_call_that_only_changes_directory_lands_nothing(ws):
    ws.terminal("mkdir d")
    head = ws.head
    result, landing = run_forked(ws, "terminal", lambda fork: fork.terminal("cd d"))
    assert result.cwd == "/workspace/d"
    assert ws.head == head and landing.commit is None
    assert ws.terminal("pwd").stdout.strip() == "/workspace"


def test_a_forked_python_call_lands_its_cache_and_ui(ws):
    toolset = Toolset(ws, calls="fork", tools="split")
    out = toolset.run_python(
        "cache['n'] = 41 + 1\nui = {'stats': [{'label': 'n', 'value': 42}]}\nprint('ok')"
    )
    assert not out.is_error, out.text
    assert "ok" in out.text and "[ui note" not in out.text
    assert ws.cache["n"] == 42
    assert ws.log(limit=1)[0].info["tool"] == "run_python"
    # the artifact the call saved is on the session
    assert any(name.startswith("stats") for name in ws.files.fs.list("/workspace/ui"))


def test_a_call_that_changes_nothing_lands_nothing(ws):
    before = ws.head
    out = Toolset(ws, calls="fork").terminal("echo hello")
    assert out.text.strip() == "hello"
    assert ws.head == before


def test_writes_a_call_leaves_uncommitted_on_its_fork_land_with_it(ws):
    """An app request served on the fork writes and commits nothing
    itself; its writes are still the call's change."""

    def work(scratch):
        with scratch.lock:
            scratch.cache["notes"] = ["hi"]
        assert scratch.uncommitted

    _, landing = run_forked(ws, "test_app", work)
    assert landing.commit is not None
    assert ws.cache["notes"] == ["hi"]


def test_uncommitted_writes_are_committed_first_and_seen_by_the_call(ws):
    ws.files.fs.write("/workspace/raw.txt", b"raw\n")
    assert ws.uncommitted
    out = Toolset(ws, calls="fork").terminal("cat /workspace/raw.txt")
    assert out.text.strip() == "raw"
    assert not ws.uncommitted


def test_the_session_lock_is_free_while_a_forked_call_runs(ws):
    toolset = Toolset(ws, calls="fork", tools="split")
    started = threading.Event()
    box = {}

    def slow():
        started.set()
        box["out"] = toolset.run_python(
            "import time\ntime.sleep(0.6)\nopen('/workspace/slow.txt', 'w').write('x')"
        )

    t = threading.Thread(target=slow)
    t.start()
    started.wait()
    time.sleep(0.1)
    t0 = time.perf_counter()
    ws.files.write("/workspace/other.txt", "meanwhile")  # takes the session lock
    waited = time.perf_counter() - t0
    t.join()
    assert waited < 0.3
    assert not box["out"].is_error
    assert ws.files.read("/workspace/slow.txt") == b"x"
    assert ws.files.read("/workspace/other.txt") == b"meanwhile"


def test_a_change_that_no_longer_applies_is_held_not_landed(ws, store):
    ws.files.write("/workspace/a.txt", "base\n")
    toolset = Toolset(ws, calls="fork", tools="split")
    started = threading.Event()
    box = {}

    def call():
        started.set()
        box["out"] = toolset.run_python(
            "import time\ntime.sleep(0.4)\nopen('/workspace/a.txt', 'w').write('call\\n')"
        )

    t = threading.Thread(target=call)
    t.start()
    started.wait()
    time.sleep(0.1)
    ws.files.write("/workspace/a.txt", "session\n")
    t.join()
    out = box["out"]
    assert out.is_error
    assert "NOT applied" in out.text and "/workspace/a.txt" in out.text
    assert ws.files.read("/workspace/a.txt") == b"session\n"
    held = out.text.rsplit("held on session ", 1)[1].rstrip(".]\n")
    _settled(ws)
    assert held in store.sessions()
    with store.open(held) as scratch:
        assert scratch.files.read("/workspace/a.txt") == b"call\n"


def test_a_session_that_moved_elsewhere_still_takes_the_change(ws):
    toolset = Toolset(ws, calls="fork", tools="split")
    started = threading.Event()
    box = {}

    def call():
        started.set()
        box["out"] = toolset.run_python(
            "import time\ntime.sleep(0.4)\nopen('/workspace/mine.txt', 'w').write('m')"
        )

    t = threading.Thread(target=call)
    t.start()
    started.wait()
    time.sleep(0.1)
    ws.files.write("/workspace/theirs.txt", "t")
    t.join()
    assert not box["out"].is_error
    assert ws.files.read("/workspace/mine.txt") == b"m"
    assert ws.files.read("/workspace/theirs.txt") == b"t"


def _while_a_call_writes(store, toolset, path, meanwhile):
    """Run a forked call that writes ``path`` after a pause, run
    ``meanwhile`` once the call has forked, and return the call's
    result."""
    box = {}
    code = f"import time\ntime.sleep(0.4)\nopen('{path}', 'w').write('call\\n')"
    t = threading.Thread(target=lambda: box.setdefault("out", toolset.run_python(code)))
    t.start()
    deadline = time.monotonic() + 10
    while not _calls(store):  # forked: what meanwhile writes is after the fork point
        assert time.monotonic() < deadline, "the call never forked"
        time.sleep(0.01)
    meanwhile()
    t.join()
    return box["out"]


def test_writes_the_session_holds_uncommitted_when_a_call_lands_are_committed_first(
    ws, store
):
    toolset = Toolset(ws, calls="fork", tools="split")
    out = _while_a_call_writes(
        store,
        toolset,
        "/workspace/mine.txt",
        lambda: ws.files.fs.write("/workspace/raw.txt", b"raw\n"),
    )
    assert not out.is_error, out.text
    assert ws.files.read("/workspace/mine.txt") == b"call\n"
    assert ws.files.read("/workspace/raw.txt") == b"raw\n"
    assert not ws.uncommitted
    landed, before = ws.log(limit=2)
    assert landed.info["tool"] == "run_python"
    assert before.info["tool"] == "land" and before.info["call"] == "run_python"


def test_an_uncommitted_write_to_a_file_the_call_changed_keeps_the_call_off(ws, store):
    ws.files.write("/workspace/a.txt", "base\n")
    toolset = Toolset(ws, calls="fork", tools="split")
    out = _while_a_call_writes(
        store,
        toolset,
        "/workspace/a.txt",
        lambda: ws.files.fs.write("/workspace/a.txt", b"session\n"),
    )
    assert out.is_error
    assert "NOT applied" in out.text and "/workspace/a.txt" in out.text
    assert ws.files.read("/workspace/a.txt") == b"session\n"
    assert not ws.uncommitted


@pytest.mark.parametrize("request_", ["handler error", "post"])
def test_a_preview_request_during_a_forked_call_leaves_it_free_to_land(
    ws, store, request_
):
    """A preview request dispatched on the session itself: a handler
    error leaves nothing behind, and a request that succeeds keeps its
    handler's writes staged, uncommitted, which the landing commits
    before it lands."""
    from nontainer.apps import enable_apps
    from nontainer.apps.contract import make_request

    ws.files.write("/workspace/app/index.html", "<p>hi</p>")
    ws.files.write(
        "/workspace/app/api/bad.py", "def get(req):\n    raise ValueError('no')\n"
    )
    ws.files.write(
        "/workspace/app/api/save.py",
        "def post(req):\n    open('/workspace/saved.txt', 'w').write('s')\n"
        "    return {'ok': 1}\n",
    )
    runtime = enable_apps(ws)
    toolset = Toolset(ws, calls="fork", tools="split")

    def preview():
        if request_ == "post":
            wire = runtime.dispatch(make_request("POST", "/api/save", body=b"{}"))
            assert wire.status == 200
            assert ws.uncommitted
        else:
            assert runtime.dispatch(make_request("GET", "/api/bad")).status == 500
            assert not ws.uncommitted

    out = _while_a_call_writes(store, toolset, "/workspace/mine.txt", preview)
    assert not out.is_error, out.text
    assert ws.files.read("/workspace/mine.txt") == b"call\n"
    if request_ == "post":
        assert ws.files.read("/workspace/saved.txt") == b"s"
    assert not ws.uncommitted


# -- what runs in place ----------------------------------------------------------


def test_registered_in_place_command_is_local_and_matches_literal_names(ws):
    tools = Toolset(ws, calls="fork")

    def local(ctx):
        ctx.stdout.write("local result\n")

    ws.runtime.register_command("host.report", local, in_place=True)
    out = tools.terminal("echo ready && host.report | cat > result")
    assert not out.is_error, out.text
    assert ws.files.read("result") == b"local result\n"
    assert "landed" not in ws.log(limit=1)[0].info

    out = tools.terminal("echo hostXreport host.report-more my-host.report > other")
    assert not out.is_error, out.text
    assert "landed" in ws.log(limit=1)[0].info
    with ws.fork("child") as child:
        assert "host.report" not in child.runtime.commands


def test_a_command_naming_ws_git_runs_in_place(ws):
    register_wsgit(ws)
    toolset = Toolset(ws, calls="fork")
    out = toolset.terminal(
        "echo a > a.txt && ws-git add a.txt && ws-git commit -m first"
    )
    assert not out.is_error, out.text
    assert [c.info.get("message") for c in ws.log(kind="agent")] == ["first"]
    assert "landed" not in ws.log(limit=1, kind="all")[0].info


def test_ws_git_reached_inside_a_forked_call_refuses(ws):
    register_wsgit(ws)
    result, landing = run_forked(ws, "terminal", lambda f: f.terminal("ws-git status"))
    assert result.exit_code == 1
    assert "Run ws-git as a terminal command of its own" in result.stderr
    assert landing == Landing()


@pytest.mark.parametrize(
    "command,named",
    [
        ("ws-git status", True),
        ("echo x && ws-git commit -m y", True),
        ("cmd=ws-git", True),
        ("echo ws-github", False),
        ("my-ws-git status", False),
        ("ls", False),
    ],
)
def test_names_ws_git(command, named):
    assert names_ws_git(command) is named


def test_turn_granularity_calls_run_in_place(ws, store):
    ws.autocommit = False
    assert "autocommit" in unforkable(ws)
    Toolset(ws, calls="fork").terminal("echo x > x.txt")
    assert _calls(store) == []
    assert ws.uncommitted
    with pytest.raises(ValueError, match="autocommit"):
        run_forked(ws, "terminal", lambda f: f.terminal("true"))


def test_a_workspace_without_a_store_runs_in_place(ws):
    bare = Workspace(ws.provider.fork("bare"))
    try:
        assert "Store" in unforkable(bare)
        out = Toolset(bare, calls="fork").terminal("echo y > y.txt")
        assert not out.is_error
        assert bare.files.read("y.txt") == b"y\n"
    finally:
        bare.close()


def test_calls_must_be_in_place_or_fork(ws):
    with pytest.raises(ValueError, match="in_place"):
        Toolset(ws, calls="background")


# -- stopping, machines, failures --------------------------------------------------


def test_interrupting_the_session_leaves_a_forked_call_to_its_kill(ws):
    """A forked call may be an earlier turn's, left running in the
    background: interrupting the session's runtime does not reach it,
    and killing its row does."""
    toolset = Toolset(ws, calls="fork", tools="split")
    box = {}
    t = threading.Thread(
        target=lambda: box.setdefault(
            "out", toolset.run_python("while True:\n    pass")
        )
    )
    t.start()
    _wait_executing(ws)
    for _ in range(10):
        ws.runtime.interrupt()
        time.sleep(0.05)
    assert t.is_alive(), "interrupting the session stopped a forked call"
    (call,) = toolset.call_table.calls()
    assert toolset.call_table.kill(call.id)
    t.join(timeout=10)
    assert not t.is_alive()
    assert box["out"].is_error
    assert toolset.call_table.get(call.id).state == "killed"


class _Recording(LocalExecutor):
    """Records the state identity its context names when it closes,
    which is the tag a pooled machine would park under."""

    parked: list = []

    def open(self, context):
        self._context = context
        super().open(context)

    def close(self):
        _Recording.parked.append(self._context.head())
        super().close()


def test_a_landed_call_parks_its_machine_under_the_landed_commit(store):
    _Recording.parked = []
    ws = store.open("s", executor_factory=_Recording)
    try:
        toolset = Toolset(ws, calls="fork")
        toolset.terminal("echo one > one.txt")
        _settled(ws)
        assert _Recording.parked[-1] == ws.head
        toolset.terminal("echo nothing")
        _settled(ws)
        assert _Recording.parked[-1] == ws.head
    finally:
        ws.close()


def test_a_call_that_raises_lands_nothing_and_leaves_no_session(ws, store):
    before = ws.head

    def boom(fork):
        fork.terminal("echo x > x.txt")
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        run_forked(ws, "terminal", boom)
    _settled(ws)
    assert ws.head == before
    assert _calls(store) == []


def test_closing_the_session_waits_for_scratch_sessions_to_settle(store):
    ws = store.open("s")
    Toolset(ws, calls="fork").terminal("echo z > z.txt")
    ws.close()
    assert _calls(store) == []


def _wait_running(ws):
    deadline = time.monotonic() + 10
    while not ws.runtime._linked:
        assert time.monotonic() < deadline, "the forked call never started"
        time.sleep(0.02)


def _wait_executing(ws):
    """Until a forked call's code is running in its sandbox, past the
    point where a closed runtime would refuse it."""
    deadline = time.monotonic() + 10
    while not any(
        getattr(rt.executor, "_running", None) for rt in list(ws.runtime._linked)
    ):
        assert time.monotonic() < deadline, "the forked call never ran"
        time.sleep(0.02)


def test_draining_the_session_ends_a_running_forked_call(store):
    ws = store.open("s", python=PythonConfig(isolation="process", timeout=120))
    toolset = Toolset(ws, calls="fork", tools="split")
    box = {}
    t = threading.Thread(
        target=lambda: box.setdefault(
            "out", toolset.run_python("import time\nwhile True:\n    time.sleep(0.01)")
        )
    )
    t.start()
    _wait_executing(ws)
    started = time.monotonic()
    ws.drain(timeout=5)
    assert time.monotonic() - started < 20, "drain waited the forked call out"
    t.join(timeout=10)
    assert not t.is_alive(), "drain left the forked call running"
    assert box["out"].is_error


def test_closing_the_session_waits_for_a_running_forked_call_to_land(store):
    ws = store.open("s")
    toolset = Toolset(ws, calls="fork", tools="split")
    t = threading.Thread(
        target=lambda: toolset.run_python(
            "import time\ntime.sleep(0.4)\nopen('/workspace/late.txt', 'w').write('x')"
        )
    )
    t.start()
    _wait_running(ws)
    ws.close()
    # The close waited for the landing and for the row to record the
    # call's end; the thread has only its return left.
    (call,) = toolset.call_table.calls()
    assert call.state == "done" and not call.error
    t.join(10)
    assert not t.is_alive()
    with store.open("s") as again:
        assert again.files.read("/workspace/late.txt") == b"x"
    assert _calls(store) == []


def test_a_workspace_with_an_attached_tree_runs_in_place(ws, store):
    with store.open("other") as other:
        other.files.write("/workspace/answer.md", "42\n")
        ref = f"other@{other.head}"
    ws.files.attach(ref, "/workspace/theirs")
    assert "attached" in unforkable(ws)
    out = Toolset(ws, calls="fork").terminal("cat /workspace/theirs/answer.md")
    assert out.text.strip() == "42", out.text
    assert _calls(store) == []


class _Lingering(LocalExecutor):
    """Says the processes its calls started are still ending, as a
    supervised tree in its grace period does, until told they're gone."""

    lingering = True

    def drain(self, timeout=10.0):
        super().drain(timeout)
        return DrainResult("timed_out" if self.lingering else "confirmed")


def test_a_call_whose_processes_outlive_it_is_drained_with_the_session(store):
    _Lingering.lingering = True
    ws = store.open("s", executor_factory=_Lingering)
    ws.runtime.executor.lingering = False  # the session's own runs nothing
    toolset = Toolset(ws, calls="fork")
    toolset.terminal("echo a > a.txt")
    _settled(ws)
    assert len(ws.runtime._linked) == 1, "a call still ending was let go"
    toolset.terminal("echo b > b.txt")
    _settled(ws)
    assert len(ws.runtime._linked) == 2
    assert ws.drain(timeout=0).status == "timed_out"
    _Lingering.lingering = False
    assert ws.drain(timeout=0).status == "confirmed"


def test_a_call_whose_processes_are_gone_is_let_go(store):
    _Lingering.lingering = True
    ws = store.open("s", executor_factory=_Lingering)
    try:
        toolset = Toolset(ws, calls="fork")
        toolset.terminal("echo a > a.txt")
        _settled(ws)
        assert len(ws.runtime._linked) == 1
        _Lingering.lingering = False
        toolset.terminal("echo b > b.txt")
        _settled(ws)
        # the first was let go when the second started, the second when
        # it settled
        assert ws.runtime._linked == set()
    finally:
        ws.close()
