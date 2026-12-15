"""Private collection mount policies and borrowed lifetimes."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from monkeyfs import VirtualFS

from nontainer import Mount, Store
from nontainer.calls import schedule_scratch
from nontainer.managed_fs import _installing
from nontainer.workspace.config import _combine_mounts, _MountPolicy


class View:
    """A host-owned view with zero or more scheduled, scoped captures."""

    def __init__(self, *points, value="original", **policy):
        self.fs = VirtualFS({})
        self.fs.write("/leaf", value.encode())
        self.refreshes = []
        self.children = []
        self.closed = False
        self.points = points
        self.options = policy
        self.policy = _MountPolicy(
            refresh=lambda ws: self.refreshes.append(ws.session),
            fresh=self.fresh,
            **policy,
        )

    @property
    def mounts(self):
        return {point: Mount(fs=self.fs, _policy=self.policy) for point in self.points}

    def fresh(self, stack):
        child = View(*self.points, value="fresh", **self.options)
        stack.callback(child.close)
        self.children.append(child)
        return child.mounts

    def close(self):
        assert not self.closed
        self.closed = True


def test_plain_commons_is_an_ordinary_borrowed_object():
    view = View("/commons")
    with (
        Store(memory=True) as store,
        store.open("home", mounts={"/commons": Mount(fs=view.fs)}) as ws,
    ):
        assert not ws._library_roots
        assert "ws-lib" not in ws.runtime.commands
        assert ws.terminal("echo mine > ws-libs.toml && mkdir vendor")
        assert ws.terminal("cat /commons/leaf").stdout == "original"
        assert not ws.terminal("echo changed > /commons/leaf")
        with schedule_scratch(ws, ws.head, readonly=True) as (scratch, _):
            assert scratch._settings.mounts["/commons"].fs is view.fs
    assert view.fs.read("/leaf") == b"original"


@pytest.mark.parametrize("other", ["/a", "/a/b", "/a/b/c"])
def test_combining_rejects_duplicates_and_shadowing(other):
    with pytest.raises(ValueError, match="Overlapping"):
        _combine_mounts(View("/a/b").mounts, View(other).mounts)


def test_composition_replay_and_independent_guards():
    first = View("/a", "/alias", import_roots=("lib",), protected={"lock": "first"})
    second = View("/b", protected={"data/guard": "second"})
    mounts = _combine_mounts(first.mounts, second.mounts)
    with Store(memory=True) as store, store.open("home", mounts=mounts) as ws:
        assert ws._library_roots == ("/workspace/lib",)
        ws.files.write("lib/offered.py", "value = 42")
        assert ws.run_python("import offered; assert offered.value == 42")
        assert not ws.terminal("echo changed > lock")
        assert not ws.terminal("mkdir -p data && echo changed > data/guard")
        fs = ws.files.fs
        with pytest.raises(PermissionError, match="second"):
            fs.write_many({"ok": b"1", "data/guard": b"2"})
        assert not fs.exists("ok")
        with pytest.raises(PermissionError, match="second"):
            fs.remove_many(["data"])
        with pytest.raises(PermissionError, match="first"):
            fs.symlink("lock", "link")
        with ws.fork("child") as child:
            assert child._library_roots == ws._library_roots
            assert child._settings.mounts["/a"].fs is first.fs
            assert child.terminal("cat /alias/leaf").stdout == "original"
            token = _installing.set(ws._managed_fs["/a"])
            try:
                fs.write("lock", b"owned")
                with pytest.raises(PermissionError, match="second"):
                    fs.write("data/guard", b"no")
                with pytest.raises(PermissionError, match="first"):
                    child.files.fs.write("lock", b"no")
            finally:
                _installing.reset(token)
        notices = []
        ws.inbox()._opening_events = lambda: notices.append(len(first.refreshes)) or {}
        for _ in range(2):
            with ws.turn(inbox=ws.inbox()) as turn:
                turn.opening(woken=False)
        assert notices == [1, 2]
        assert first.refreshes == second.refreshes == ["home", "home"]
    assert not first.children and not second.children
    assert not first.closed and not second.closed


@pytest.mark.parametrize("readonly", [True, False])
def test_scheduled_views_are_scoped_even_on_cancel(readonly):
    a, b = View("/a", "/also", "/omitted"), View("/b", protected={"lock": "host"})
    mounts = _combine_mounts(a.mounts, b.mounts)
    del mounts["/omitted"]
    with Store(memory=True) as store, store.open("home", mounts=mounts) as ws:
        with pytest.raises(asyncio.CancelledError):
            with schedule_scratch(ws, ws.head, readonly=readonly) as (scratch, _):
                assert scratch.frozen == readonly
                assert set(scratch._settings.mounts) == set(mounts)
                for point in mounts:
                    assert scratch.terminal(f"cat {point}/leaf").stdout == "fresh"
                    assert not scratch.terminal(f"echo bad > {point}/leaf")
                assert not scratch.terminal("echo bad > lock")
                if readonly:
                    assert not scratch.terminal("echo bad > ordinary")
                assert not a.children[0].closed and not b.children[0].closed
                raise asyncio.CancelledError
        assert scratch._closed
        for view in (a, b):
            (child,) = view.children
            assert child.closed and not view.closed
        assert ws.terminal("cat /a/leaf").stdout == "original"


def test_failed_scratch_construction_releases_both_views(monkeypatch):
    a, b = View("/a"), View("/b")
    with (
        Store(memory=True) as store,
        store.open("home", mounts=_combine_mounts(a.mounts, b.mounts)) as ws,
    ):

        def fail(*args, **kwargs):
            raise RuntimeError("construction failed")

        monkeypatch.setattr(store, "_provider_at_commit", fail)
        with pytest.raises(RuntimeError, match="construction failed"):
            with schedule_scratch(ws, ws.head, readonly=True):
                pytest.fail("never opened")
        assert a.children[0].closed and b.children[0].closed


def test_concurrent_schedules_borrow_separate_captures():
    view = View("/a")
    barrier = Barrier(2, timeout=10)
    with Store(memory=True) as store, store.open("home", mounts=view.mounts) as ws:
        head = ws.head

        def run():
            with schedule_scratch(ws, head, readonly=True) as (scratch, _):
                barrier.wait()
                fs = scratch._settings.mounts["/a"].fs
                assert fs.read("/leaf") == b"fresh"
                return fs

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(run), pool.submit(run)
            assert first.result() is not second.result()
        assert len(view.children) == 2 and all(v.closed for v in view.children)
        assert not view.closed


def test_changed_policy_fails_closed_and_releases_prior_views():
    a = View("/a")
    b = View("/b", protected={"lock": "guard"})
    with (
        Store(memory=True) as store,
        store.open("home", mounts=_combine_mounts(a.mounts, b.mounts)) as ws,
    ):
        b.options.clear()  # A misconfigured fresh view lost its protection.
        with pytest.raises(ValueError, match="changed workspace policy"):
            with schedule_scratch(ws, ws.head, readonly=True):
                pytest.fail("never opened")
        assert a.children[0].closed and b.children[0].closed
        assert not ws.terminal("echo bad > lock")
