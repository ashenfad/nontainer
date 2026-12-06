"""A call given a cwd: it starts there, its own ``cd`` lasts for the
call only, and the session's cwd is where it was when the call ends.
The agent's tools give every call one, so calls never inherit a
directory another call left behind."""

import threading

import pytest

from nontainer import Store
from nontainer.adapters.tools import Toolset
from nontainer.calls import run_forked


@pytest.fixture
def store():
    s = Store(memory=True)
    yield s
    s.close()


@pytest.fixture
def ws(store):
    workspace = store.open("s")
    workspace.terminal("mkdir -p app/sub && echo hi > app/f.txt")
    yield workspace
    workspace.close()


def test_a_call_given_a_cwd_starts_there_and_leaves_the_session_where_it_was(ws):
    r = ws.terminal("pwd && cd sub && pwd", cwd="app")
    assert r.stdout.split() == ["/workspace/app", "/workspace/app/sub"]
    assert r.cwd == "/workspace/app/sub"
    assert ws.files.fs.getcwd() == "/workspace"
    assert ws.terminal("pwd").stdout.strip() == "/workspace"


def test_a_relative_cwd_is_read_from_the_workspace_root(ws):
    ws.terminal("cd app")
    assert ws.terminal("pwd", cwd="app").stdout.strip() == "/workspace/app"
    assert ws.terminal("pwd", cwd="/workspace/app/sub").stdout.strip() == (
        "/workspace/app/sub"
    )
    # the session's own cwd, which the stateful call moved, is untouched
    assert ws.files.fs.getcwd() == "/workspace/app"


def test_a_call_given_no_cwd_still_moves_the_session(ws):
    head = ws.head
    r = ws.terminal("cd app")
    # a cwd that moved is a change, committed like any other
    assert r.commit is not None and ws.head != head
    assert ws.terminal("pwd").stdout.strip() == "/workspace/app"


def test_a_cwd_that_is_not_a_directory_fails_the_call_without_running_it(ws):
    head = ws.head
    r = ws.terminal("echo x > ran.txt", cwd="nope")
    assert r.exit_code == 1 and "no such directory: nope" in r.stderr
    p = ws.run_python("open('ran.txt', 'w').write('x')", cwd="app/f.txt")
    assert p.error is not None and "no such directory" in p.error
    assert not ws.files.exists("/workspace/ran.txt")
    assert not ws.files.exists("/workspace/app/ran.txt")
    assert ws.head == head


def test_a_call_that_only_reads_commits_nothing_wherever_it_went(ws):
    head = ws.head
    ws.terminal("ls", cwd="app")
    ws.terminal("cd sub && ls", cwd="app")
    ws.run_python("import os\nos.chdir('sub')", cwd="app")
    assert ws.head == head
    assert not ws.uncommitted


def test_a_call_given_a_cwd_commits_its_writes_and_not_its_cwd(ws):
    before = ws.head
    r = ws.terminal("cd sub && echo x > g.txt", cwd="app")
    assert r.commit is not None
    assert ws.files.read("/workspace/app/sub/g.txt") == b"x\n"
    diff = ws.diff(before, r.commit)
    assert diff.added == {"/workspace/app/sub/g.txt"}
    assert ws.files.fs.getcwd() == "/workspace"


def test_python_given_a_cwd_starts_there_and_its_chdir_lasts_for_the_call(ws):
    r = ws.run_python(
        "import os\nprint(os.getcwd())\nos.chdir('sub')\nprint(open('../f.txt').read())",
        cwd="app",
    )
    assert r.error is None, r.error
    assert r.stdout.split() == ["/workspace/app", "hi"]
    assert r.cwd == "/workspace/app/sub"
    assert ws.files.fs.getcwd() == "/workspace"


def test_writes_staged_before_the_call_are_kept(store):
    ws = store.open("turns", autocommit=False)
    try:
        ws.terminal("mkdir -p app")
        ws.files.write("/workspace/staged.txt", "s")
        ws.terminal("cd app && ls", cwd="/workspace")
        assert ws.uncommitted
        assert ws.files.read("/workspace/staged.txt") == b"s"
    finally:
        ws.close()


def test_a_session_cwd_the_call_removed_puts_the_session_at_the_root(ws):
    ws.terminal("cd app/sub")
    ws.terminal("rm -rf app", cwd="/workspace")
    assert ws.files.fs.getcwd() == "/workspace"


def test_concurrent_forked_calls_that_cd_both_land(ws):
    """Two calls that change directory at once: neither moves the
    session's cwd, so their changes do not conflict on it."""
    ws.terminal("mkdir -p a b")
    started = threading.Barrier(2)
    landings = {}

    def call(name):
        def work(fork):
            started.wait(timeout=10)
            return fork.terminal(
                f"cd {name} && echo {name} > out.txt", cwd="/workspace"
            )

        _, landings[name] = run_forked(ws, "terminal", work)

    threads = [threading.Thread(target=call, args=(n,)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert all(landing.landed for landing in landings.values()), landings
    assert ws.files.read("/workspace/a/out.txt") == b"a\n"
    assert ws.files.read("/workspace/b/out.txt") == b"b\n"
    assert ws.files.fs.getcwd() == "/workspace"


# -- the agent's tools ---------------------------------------------------------


def test_every_tool_call_starts_at_the_root_whatever_the_last_one_did(ws):
    toolset = Toolset(ws, tools="split")
    toolset.terminal("cd app")
    assert toolset.terminal("pwd").text.strip() == "/workspace"
    toolset.run_python("import os\nos.chdir('app')")
    assert toolset.run_python("import os\nprint(os.getcwd())").text == "/workspace"


def test_a_tool_call_names_its_cwd(ws):
    toolset = Toolset(ws, tools="split")
    out = toolset.terminal("pwd", cwd="app")
    assert out.text.strip() == "/workspace/app"
    out = toolset.run_python("import os\nprint(os.getcwd())", cwd="app/sub")
    assert "/workspace/app/sub" in out.text


def test_a_tool_call_that_ends_elsewhere_says_the_cwd_is_not_kept(ws):
    toolset = Toolset(ws, calls="fork", tools="split")
    moved = toolset.terminal("cd app && ls")
    assert (
        "cwd isn't kept between calls: the next one starts at /workspace" in moved.text
    )
    assert not moved.is_error
    stayed = toolset.terminal("ls", cwd="app")
    assert "cwd isn't kept" not in stayed.text
    moved = toolset.run_python("import os\nos.chdir('sub')", cwd="app")
    assert "cwd isn't kept" in moved.text


def test_a_tool_call_with_a_missing_cwd_is_an_error(ws):
    out = Toolset(ws).terminal("ls", cwd="nope")
    assert out.is_error and "no such directory: nope" in out.text


def test_the_cwd_argument_is_in_the_tool_schemas(ws):
    tools = {t.name: t for t in Toolset(ws, tools="split").tools()}
    for name in ("terminal", "run_python"):
        params = tools[name].parameters
        assert params["properties"]["cwd"] == {"type": "string"}
        assert "cwd" not in params["required"]
