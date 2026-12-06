"""The workspace root knob: one agent-visible path contract.

Files live under ``ws.root`` (default ``/workspace``); cwd starts
there; skills/apps derive their trees from it; VFS imports resolve
from it; DudExecutor maps host ``<root>/x`` to guest ``<work>/x``.
``root="/"`` is the flat legacy layout and must keep working — it's a
knob, not a migration.
"""

import pytest

from nontainer import Workspace
from nontainer.providers import KvgitProvider


def _kv_ws(**kwargs) -> Workspace:
    return Workspace(KvgitProvider.open(None, session="s1"), **kwargs)


def test_default_root_is_workspace():
    ws = _kv_ws()
    try:
        assert ws.root == "/workspace"
        assert ws.files.fs.isdir("/workspace")
        assert ws.files.fs.getcwd() == "/workspace"
        # relative writes land under the root
        r = ws.terminal("echo hi > f.txt")
        assert r
        assert ws.files.fs.read("/workspace/f.txt").strip() == b"hi"
    finally:
        ws.close()


def test_root_slash_is_the_legacy_layout():
    ws = _kv_ws(root="/")
    try:
        assert ws.root == "/"
        assert ws.files.fs.getcwd() == "/"
        r = ws.terminal("echo hi > f.txt")
        assert r
        assert ws.files.fs.read("/f.txt").strip() == b"hi"
    finally:
        ws.close()


def test_root_must_be_absolute():
    with pytest.raises(ValueError, match="absolute"):
        _kv_ws(root="workspace")
    with pytest.raises(ValueError, match="absolute"):
        _kv_ws(root="")


@pytest.mark.parametrize(
    "given,want",
    [
        ("/workspace/", "/workspace"),  # trailing
        ("//", "/"),  # would rstrip to "" — the bug
        ("///", "/"),
        ("//deep//nest//", "/deep/nest"),  # interior doubles
    ],
)
def test_root_normalizes_by_segment(given, want):
    """Anything a guest kernel would collapse must collapse here too.

    "//" is the one that bites: rstrip("/") leaves "", which reads
    falsy downstream, and the executors then disagree — the local side
    composes "/skills" (flat layout) while the guest falls back to
    dud's own /workspace default. Silent divergence, which is the exact
    failure the root contract exists to prevent."""
    ws = _kv_ws(root=given)
    try:
        assert ws.root == want
    finally:
        ws.close()


@pytest.mark.parametrize("bad", ["/a/../b", "/./a", "/.."])
def test_root_rejects_dot_segments(bad):
    """Rejected, not resolved: a guest normalizes these and the VFS
    doesn't, which reopens the same split."""
    with pytest.raises(ValueError, match=r"\.\."):
        _kv_ws(root=bad)


def test_custom_root_and_fork_inherits_it():
    ws = _kv_ws(root="/mnt/ws")
    try:
        assert ws.root == "/mnt/ws"
        assert ws.files.fs.getcwd() == "/mnt/ws"
        ws.terminal("echo x > f.txt")
        child = ws.fork("s2")
        try:
            assert child.root == "/mnt/ws"
            assert child.files.fs.read("/mnt/ws/f.txt").strip() == b"x"
        finally:
            child.close()
    finally:
        ws.close()


def test_vfs_imports_resolve_from_the_root():
    """`from helpers import mod` finds <root>/helpers/mod.py — the
    sandtrap module_root knob, threaded through ExecutionContext."""
    ws = _kv_ws()
    try:
        ws.files.fs.makedirs("/workspace/helpers", exist_ok=True)
        ws.files.fs.write("/workspace/helpers/util.py", b"def triple(x): return x * 3")
        r = ws.run_python("from helpers import util\nout = util.triple(3)")
        assert r, r.error
        assert r.namespace["out"] == 9
    finally:
        ws.close()


def test_vfs_import_error_names_the_root():
    ws = _kv_ws()
    try:
        ws.files.fs.makedirs("/workspace/helpers", exist_ok=True)
        ws.files.fs.write("/workspace/helpers/util.py", b"x = 1")
        r = ws.run_python("import util")
        assert not r
        assert "resolve from '/workspace'" in r.error
        assert "from helpers import util" in r.error
        # never a dotted path that rides the prefix itself
        assert "workspace.helpers" not in r.error
    finally:
        ws.close()


def test_skills_ride_the_root():
    """Skills live under <root>/skills and the catalog names it."""
    from nontainer import skills

    ws = _kv_ws()
    try:
        assert skills.skills_root(ws) == "/workspace/skills"
        ws.files.fs.makedirs("/workspace/skills/probe", exist_ok=True)
        ws.files.fs.write(
            "/workspace/skills/probe/SKILL.md", b"---\nname: probe\n---\nbody"
        )
        assert "/workspace/skills" in skills.catalog(ws)
    finally:
        ws.close()


def test_apps_dispatch_serves_from_the_root():
    from nontainer.apps import enable_apps, request

    ws = _kv_ws()
    try:
        runtime = enable_apps(ws)
        ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
        ws.files.fs.write(
            "/workspace/app/api/ping.py",
            b"def get(req):\n    return {'pong': True}\n",
        )
        r = runtime.dispatch(request("GET", "/api/ping"))
        assert r.status == 200
        # a failing handler under the root reports its error to the
        # request
        ws.files.fs.write(
            "/workspace/app/api/boom.py", b"def get(req):\n    raise ValueError('x')\n"
        )
        said = []
        r = runtime.dispatch(request("GET", "/api/boom"), log=said.append)
        assert r.status == 500
        assert "ValueError" in "\n".join(said)
    finally:
        ws.close()


def test_apps_notes_are_written_against_the_root():
    from nontainer.adapters.render import apps_notes

    default = apps_notes()
    assert "/workspace/app/index.html" in default
    assert "__WS__" not in default
    legacy = apps_notes(root="/")
    assert "/app/index.html" in legacy
    assert "/workspace" not in legacy
