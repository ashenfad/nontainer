"""The generic ``ws-*`` ferry: one relay, any registered verb.

A framework verb reaches a real-bash guest by being registered and
tagged — no per-verb shell function, host object or executor edit. The
corpus registers a verb the framework does not ship, so what is being
tested is the relay itself rather than any one verb's behaviour.

Requires the ``dud`` extra; skipped when it isn't installed. Pins
``backend="subprocess"`` explicitly (the only rung without a
hypervisor), except where a test says otherwise.
"""

import os
import shutil

import pytest
from termish import CommandResult

from nontainer import Workspace
from nontainer.providers import KvgitProvider
from nontainer.wsverb import FerrySpec, tag

pytest.importorskip("dud")

from nontainer.executor_dud import DudExecutor  # noqa: E402

DEMO = FerrySpec(verb="ws-demo", map_bare_paths=True, opaque_flags=("-m",))


def _make_demo():
    """Echo the argv the ferry delivered, plus the cwd it reported. A
    fresh closure per registration: the tag is an attribute of the
    function object, so one shared function could not be registered
    tagged in one workspace and untagged in another."""

    def demo(ctx):
        if ctx.args[:1] == ["fail"]:
            return CommandResult(exit_code=3, stderr="ws-demo: asked to fail\n")
        ctx.stdout.write(f"cwd={ctx.fs.getcwd()}\n")
        ctx.stdout.write(" ".join(ctx.args) + "\n")
        return None

    return demo


def _register(ws):
    ws.runtime.register_command("ws-demo", tag(_make_demo(), DEMO), rebind=_register)


@pytest.fixture
def ws():
    w = Workspace(
        KvgitProvider.open(None, session="wsverb-demo"),
        executor=DudExecutor(backend="subprocess"),
    )
    try:
        yield w
    finally:
        w.close()


def test_a_registered_verb_ferries_with_no_executor_edit(ws):
    _register(ws)
    r = ws.terminal("ws-demo status")
    assert r.exit_code == 0, r.stdout
    assert "cwd=/workspace" in r.stdout
    assert "status" in r.stdout


def test_the_ferry_maps_paths_and_leaves_opaque_values_alone(ws):
    _register(ws)
    ws.runtime.warm()  # the guest's own path exists once the guest does
    guest = ws.runtime.executor._work
    r = ws.terminal(f"ws-demo {guest}/a.txt -m {guest}/msg")
    assert r.exit_code == 0, r.stdout
    # The guest names its own tree; the command reads workspace paths.
    # The -m value is free text and crosses verbatim, path-shaped or not.
    assert f"/workspace/a.txt -m {guest}/msg" in r.stdout


def test_an_untagged_command_under_a_ws_name_is_not_ferried(ws):
    """The relay fronts framework registrations only: an embedder's own
    command under a ws- name stays a local-rung creature, so the guest
    has no such name at all."""
    ws.runtime.register_command("ws-demo", _make_demo(), rebind=_register)
    r = ws.terminal("ws-demo status")
    assert r.exit_code == 127
    assert "ws-demo: command not found" in r.stdout


# -- a verb's harvest replaces the workspace under the running shell ---------


def _replace_dir(path: str) -> None:
    """Swap a directory for a copy of itself at the same path.

    The same name and the same files, but a process whose cwd was
    inside the old directory is left in one that no longer exists.
    That is what the overlay rebase on dud's VM rungs does to the
    workspace mount whenever a verb's hostcall harvests the guest, and
    the subprocess rung, which harvests by copying, never does it on
    its own.
    """
    old = path.rstrip("/") + ".replaced"
    os.rename(path, old)
    shutil.copytree(old, path, symlinks=True)
    shutil.rmtree(old)


@pytest.fixture
def remounting_ws():
    """A dud workspace with ws-demo registered, whose every harvest
    replaces the guest workspace directory under the running shell.

    On the subprocess rung the replacement is simulated after each
    harvest, and the shell gets the VM guest's ``PYTHONPATH`` quirk: an
    empty entry, which python resolves against the cwd at startup, so a
    python started in a dead cwd fails here as it does on the VM. With
    ``DUD_BACKEND`` naming a VM rung (``vfkit``), the workspace runs
    there unmodified and the overlay rebase does it.
    """
    backend = os.environ.get("DUD_BACKEND", "subprocess")
    ex = DudExecutor(backend=backend)
    w = Workspace(KvgitProvider.open(None, session="wsverb-remount"), executor=ex)
    if backend == "subprocess":
        w.runtime.env["PYTHONPATH"] = os.pathsep
        harvest = ex.diff

        def harvest_and_replace():
            d = harvest()
            if ex._work:
                _replace_dir(ex._work)
            return d

        ex.diff = harvest_and_replace
    _register(w)
    w.files.fs.write("/workspace/a.txt", b"one\n")
    try:
        yield w
    finally:
        w.close()


def test_chained_verbs_each_reach_the_host(remounting_ws):
    """The first verb's harvest replaces the tree the shell stands in,
    and the second verb still starts and dispatches, whether each runs
    in the script's own shell or as a pipeline stage."""
    r = remounting_ws.terminal("ws-demo one && ws-demo two")
    assert r.exit_code == 0, r.stdout
    assert "one\n" in r.stdout and "two\n" in r.stdout
    assert "Traceback" not in r.stdout

    r = remounting_ws.terminal("ws-demo one | head -2 && ws-demo two | head -2")
    assert r.exit_code == 0, r.stdout
    assert "one\n" in r.stdout and "two\n" in r.stdout
    assert "Traceback" not in r.stdout


def test_the_shell_reads_and_writes_relative_paths_after_a_verb(remounting_ws):
    r = remounting_ws.terminal(
        "mkdir -p sub && cd sub && ws-demo && echo x > after.txt "
        "&& cat after.txt ../a.txt"
    )
    assert r.exit_code == 0, r.stdout
    assert "cwd=/workspace/sub\n" in r.stdout
    assert r.stdout.endswith("x\none\n")
    assert remounting_ws.files.fs.read("/workspace/sub/after.txt") == b"x\n"


def test_a_verb_after_a_verb_exits_with_its_own_code(remounting_ws):
    r = remounting_ws.terminal("ws-demo ok; ws-demo fail; echo rc=$?")
    assert "ws-demo: asked to fail" in r.stdout
    assert "rc=3" in r.stdout

    r = remounting_ws.terminal("set -e; ws-demo ok; ws-demo fail; echo not-reached")
    assert r.exit_code == 3
    assert "not-reached" not in r.stdout


def test_reentering_the_cwd_keeps_oldpwd(remounting_ws):
    """The re-entry is a ``cd`` the script never wrote, so ``cd -``
    still goes where the script's own last ``cd`` came from."""
    r = remounting_ws.terminal(
        "mkdir -p sub && cd sub && cd .. && ws-demo >/dev/null "
        '&& cd - >/dev/null && basename "$PWD"'
    )
    assert r.exit_code == 0, r.stdout
    assert r.stdout == "sub\n"


def test_a_failed_hostcall_exits_with_its_own_code(ws, monkeypatch):
    """A hostcall the host could not answer fails with dud-hostcall's
    own message and exit code, not a traceback from splitting an
    answer that never came."""
    _register(ws)

    def boom(verb):
        raise RuntimeError("the host fell over")

    monkeypatch.setattr(ws, "_absorb_before_verb", boom)
    r = ws.terminal("ws-demo status; echo rc=$?")
    assert "the host fell over" in r.stdout
    assert "rc=1" in r.stdout
    assert "Traceback" not in r.stdout
