"""A mounted session's calls start where an unmounted one's do.

Nothing stores a cwd: every call starts at the workspace root, or in
the directory its ``cwd`` names, mounted or not, and every way of
opening a commit (a reopen, a frozen read, a fork) starts at the root.
A cwd key an older commit holds is not read.
"""

import pytest

from nontainer import Mount, Store

CWD = "__vfs_cwd__"


@pytest.fixture
def reference(tmp_path):
    ref = tmp_path / "reference"
    (ref / "sub").mkdir(parents=True)
    (ref / "sub" / "notes.txt").write_text("from the mount\n")
    return ref


@pytest.fixture
def store(tmp_path):
    st = Store(tmp_path / "store")
    yield st
    st.close()


def _mounts(reference):
    return {"mounts": {"/workspace/reference": Mount(reference, readonly=True)}}


@pytest.mark.parametrize("mounted", [False, True], ids=["unmounted", "mounted"])
def test_nothing_stores_a_cwd_with_or_without_a_mount(store, reference, mounted):
    settings = _mounts(reference) if mounted else {}
    ws = store.open("demo", autocommit=False, **settings)
    try:
        r = ws.terminal("mkdir -p work && cd work && echo hi > here.txt")
        assert r and r.cwd == "/workspace/work"
        dispatch = ws.commit({"tool": "dispatch"})
        assert ws.files.read("/workspace/work/here.txt") == b"hi\n"
        assert ws.files.fs.getcwd() == "/workspace"
        assert CWD not in ws.provider.kv

        with store.resolve(ws.ref) as frozen:
            assert frozen.files.fs.getcwd() == "/workspace"
            assert frozen.terminal("cat work/here.txt").stdout == "hi\n"
        with store.fork("demo", "task", at=dispatch, **settings) as child:
            assert child.files.fs.getcwd() == "/workspace"
            assert child.terminal("cat here.txt", cwd="work").stdout == "hi\n"
    finally:
        ws.close()

    with store.open("demo", **settings) as again:
        assert again.files.fs.getcwd() == "/workspace"
        r = again.run_python("text = open('here.txt').read()", cwd="work")
        assert r, r.error
        assert r.namespace["text"] == "hi\n"
        assert not again.uncommitted


def test_relative_paths_name_the_same_files_from_any_cwd(store, reference):
    """The filesystem underneath does not sit at the root, so a relative
    path through the composition must not be resolved twice."""
    ws = store.open("demo", **_mounts(reference))
    try:
        assert ws.terminal("mkdir -p a/b && cd a && echo x > b/f.txt")
        assert ws.files.read("/workspace/a/b/f.txt") == b"x\n"
        assert not ws.files.exists("/workspace/a/a")
        r = ws.terminal(
            "cd b && cat f.txt && cat ../../reference/sub/notes.txt", cwd="a"
        )
        assert r, r.stderr
        assert r.cwd == "/workspace/a/b"
        r = ws.run_python(
            "import os; here = os.getcwd(); os.listdir('.')", cwd="/workspace/a/b"
        )
        assert r, r.error
        assert r.namespace["here"] == "/workspace/a/b"
        assert ws.files.fs.getcwd() == "/workspace"
    finally:
        ws.close()


def test_a_call_can_start_inside_a_mount(store, reference):
    ws = store.open("demo", **_mounts(reference))
    try:
        r = ws.terminal("pwd && cat notes.txt", cwd="reference/sub")
        assert r.stdout == "/workspace/reference/sub\nfrom the mount\n"
        assert not ws.terminal("echo no > new.txt", cwd="reference/sub")
        assert not (reference / "sub" / "new.txt").exists()
        assert ws.files.fs.getcwd() == "/workspace"
    finally:
        ws.close()

    # Without the mount the directory is not there, and a call that
    # names it fails without running.
    with store.open("demo") as bare:
        r = bare.terminal("echo x > ran.txt", cwd="reference/sub")
        assert r.exit_code == 1 and "no such directory" in r.stderr
        assert not bare.files.exists("/workspace/reference/sub/ran.txt")


@pytest.mark.parametrize("mounted", [False, True], ids=["unmounted", "mounted"])
def test_a_cwd_an_older_commit_stored_is_not_read(store, reference, mounted):
    """Commits made before calls stopped carrying a cwd hold one under
    the filesystem's key. It is ignored: the workspace root, with
    nothing written."""
    with store.open("demo") as ws:
        ws.terminal("mkdir -p work && echo a > work/a.txt")
        ws.provider.kv[CWD] = "/workspace/work"
        ws.commit({"tool": "older"})
        head = ws.provider.head

    settings = _mounts(reference) if mounted else {}
    with store.open("demo", **settings) as again:
        assert again.files.fs.getcwd() == "/workspace"
        assert again.terminal("pwd").stdout.strip() == "/workspace"
        assert again.terminal("cat work/a.txt").stdout == "a\n"
        assert again.provider.head == head and not again.uncommitted
    with store.resolve(f"demo@{head}", **settings) as frozen:
        assert frozen.files.fs.getcwd() == "/workspace"


def test_a_call_can_change_into_an_attachment(store):
    with store.open("reviewer") as other:
        other.files.write("/workspace/review.md", "ok\n")
        other.commit({"tool": "test"})

    ws = store.open("main")
    try:
        assert ws.terminal("mkdir -p deep")
        ws.files.attach("reviewer", "reviews")
        assert ws.terminal("cat ../reviews/review.md", cwd="deep").stdout == "ok\n"
        r = ws.terminal("cd ../reviews && cat review.md", cwd="deep")
        assert r.stdout == "ok\n" and r.cwd == "/workspace/reviews"
        assert ws.files.fs.getcwd() == "/workspace"
        ws.files.detach("reviews")
        assert ws.terminal("pwd").stdout.strip() == "/workspace"
        assert CWD not in ws.provider.kv
    finally:
        ws.close()
