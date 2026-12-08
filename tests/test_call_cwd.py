"""Every call starts at the workspace root, or in the directory its
``cwd`` names, and its own ``cd`` lasts for the call only: calls never
inherit a directory another call left behind, and nothing stores a
cwd."""

import threading

import pytest

from nontainer import PythonConfig, Store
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


def test_a_call_given_a_cwd_starts_there_and_the_next_starts_at_the_root(ws):
    r = ws.terminal("pwd && cd sub && pwd", cwd="app")
    assert r.stdout.split() == ["/workspace/app", "/workspace/app/sub"]
    assert r.cwd == "/workspace/app/sub"
    assert ws.files.fs.getcwd() == "/workspace"
    assert ws.terminal("pwd").stdout.strip() == "/workspace"


def test_a_relative_cwd_is_read_from_the_workspace_root(ws):
    assert ws.terminal("pwd", cwd="app").stdout.strip() == "/workspace/app"
    assert ws.terminal("pwd", cwd="app/sub").stdout.strip() == "/workspace/app/sub"
    assert ws.terminal("pwd", cwd="/workspace/app/sub").stdout.strip() == (
        "/workspace/app/sub"
    )


def test_a_call_given_no_cwd_starts_at_the_root_and_its_cd_commits_nothing(ws):
    head = ws.head
    r = ws.terminal("cd app && pwd")
    assert r.stdout.strip() == "/workspace/app" and r.cwd == "/workspace/app"
    assert r.commit is None and ws.head == head
    assert ws.terminal("pwd").stdout.strip() == "/workspace"
    r = ws.run_python("import os\nos.chdir('app')\nprint(os.getcwd())")
    assert r.stdout.strip() == "/workspace/app" and r.cwd == "/workspace/app"
    assert ws.run_python("import os\nprint(os.getcwd())").stdout.strip() == (
        "/workspace"
    )
    assert ws.head == head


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
        ws.terminal("cd app && ls")
        assert ws.uncommitted
        assert ws.files.read("/workspace/staged.txt") == b"s"
    finally:
        ws.close()


def test_a_call_that_removes_the_directory_it_ended_in_leaves_the_next_at_the_root(
    ws,
):
    r = ws.terminal("cd app/sub && rm -rf /workspace/app")
    assert r.exit_code == 0, r.stderr
    assert not ws.files.exists("/workspace/app")
    assert ws.files.fs.getcwd() == "/workspace"
    assert ws.terminal("pwd").stdout.strip() == "/workspace"


def test_concurrent_forked_calls_that_cd_both_land(ws):
    """Two calls that change directory at once: no cwd is stored, so
    their changes cannot conflict on it."""
    ws.terminal("mkdir -p a b")
    started = threading.Barrier(2)
    landings = {}

    def call(name):
        def work(fork):
            started.wait(timeout=10)
            return fork.terminal(f"cd {name} && echo {name} > out.txt")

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


# -- calls nested inside a call ------------------------------------------------
#
# A host object or a terminal command may call back into the workspace while
# a call is running. The nested call starts where it says, like any call, and
# when it ends the enclosing call goes on in the directory it stood in.


class _Hook:
    """A host object that calls back into the workspace it is given to."""

    def __init__(self):
        self.ws = None

    def shell(self):
        return self.ws.terminal("pwd && cd / && pwd").stdout

    def python(self):
        return self.ws.run_python("import os\nos.chdir('/')\nprint(os.getcwd())").stdout

    def remove_app(self, cwd=None):
        return self.ws.terminal("rm -rf /workspace/app", cwd=cwd).exit_code


def _hooked(store, isolation="none"):
    hook = _Hook()
    ws = store.open(
        "hooked",
        python=PythonConfig(host_objects={"hook": hook}, isolation=isolation),
    )
    hook.ws = ws
    ws.terminal("mkdir -p app/sub")
    return ws


@pytest.mark.parametrize("isolation", ["none", "process"])
def test_a_host_object_running_a_nested_terminal_leaves_the_call_where_it_stood(
    store, isolation
):
    ws = _hooked(store, isolation)
    try:
        r = ws.run_python(
            "import os\n"
            "print(hook.shell())\n"
            "open('out.txt', 'w').write('x')\n"
            "print(os.getcwd())",
            cwd="app",
        )
        assert r.error is None, r.error
        # the nested call starts at the root, like any call naming no cwd
        assert r.stdout.split() == ["/workspace", "/", "/workspace/app"]
        assert r.cwd == "/workspace/app"
        assert ws.files.read("/workspace/app/out.txt") == b"x"
        assert not ws.files.exists("/workspace/out.txt")
        assert ws.files.fs.getcwd() == "/workspace"
        assert ws.terminal("pwd").stdout.strip() == "/workspace"
    finally:
        ws.close()


def test_a_host_object_running_a_nested_python_leaves_the_call_where_it_stood(store):
    ws = _hooked(store)
    try:
        r = ws.run_python(
            "import os\n"
            "os.chdir('sub')\n"
            "print(hook.python())\n"
            "open('out.txt', 'w').write('x')\n"
            "print(os.getcwd())",
            cwd="app",
        )
        assert r.error is None, r.error
        assert r.stdout.split() == ["/", "/workspace/app/sub"]
        assert r.cwd == "/workspace/app/sub"
        assert ws.files.read("/workspace/app/sub/out.txt") == b"x"
        assert not ws.files.exists("/workspace/out.txt")
        assert ws.files.fs.getcwd() == "/workspace"
        r = ws.run_python("import os\nprint(os.getcwd())")
        assert r.stdout.strip() == "/workspace"
    finally:
        ws.close()


def test_a_terminal_command_running_nested_calls_leaves_the_call_where_it_stood(
    store,
):
    holder = {}

    def nested(ctx):
        ws = holder["ws"]
        ws.terminal("cd / && echo t > t.txt")
        ws.run_python("import os\nos.chdir('/')\nopen('p.txt', 'w').write('p')")

    ws = store.open("commands", commands={"nested": nested})
    holder["ws"] = ws
    try:
        ws.terminal("mkdir -p app/sub")
        r = ws.terminal("cd sub && nested && echo x > out.txt && pwd", cwd="app")
        assert r.exit_code == 0, r.stderr
        assert r.stdout.strip() == "/workspace/app/sub"
        assert r.cwd == "/workspace/app/sub"
        assert ws.files.read("/workspace/app/sub/out.txt") == b"x\n"
        assert not ws.files.exists("/workspace/out.txt")
        # the nested calls wrote where they stood: the filesystem root
        assert ws.files.read("/t.txt") == b"t\n"
        assert ws.files.read("/p.txt") == b"p"
        assert ws.files.fs.getcwd() == "/workspace"
        assert ws.terminal("pwd").stdout.strip() == "/workspace"
    finally:
        ws.close()


@pytest.mark.parametrize(
    ("outer", "nested"),
    [
        ("app/sub", None),  # the nested call ends elsewhere
        ("app", "app"),  # it ends in the directory it removed
    ],
)
def test_a_nested_call_that_removes_the_enclosing_calls_directory_falls_back_to_the_root(
    store, outer, nested
):
    ws = _hooked(store)
    try:
        r = ws.run_python(
            "import os\nprint(hook.remove_app(nested))\nprint(os.getcwd())",
            inputs={"nested": nested},
            cwd=outer,
        )
        assert r.error is None, r.error
        assert r.stdout.split() == ["0", "/workspace"]
        assert not ws.files.exists("/workspace/app")
        assert ws.files.fs.getcwd() == "/workspace"
        assert ws.terminal("pwd").stdout.strip() == "/workspace"
    finally:
        ws.close()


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
        "[cwd isn't kept between calls: the next one starts at /workspace"
        " unless it passes `cwd`]" in moved.text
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
