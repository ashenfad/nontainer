"""Compare and commit a workspace decision, then refresh a clean handle."""

import subprocess
import sys

import pytest
from dict_provider import DictStore

from nontainer import HeadMoved, NotSupportedError, Ref, Store, WorkspaceError


def test_commit_whole_buffer_or_check_without_creating_a_revision():
    with Store(memory=True) as store, store.open("ledger", autocommit=False) as ws:
        base = ws.ref
        count = len(ws.log(kind="all"))
        assert ws.commit({"tool": "noop"}, expect_head=base) == base.commit
        assert len(ws.log(kind="all")) == count
        ws.files.write("a", "changed")
        ws.cache["number"] = 3
        head = ws.commit({"tool": "guarded"}, expect_head=base.commit[:9])
        assert head != base.commit and not ws.uncommitted
        assert ws.log(limit=1)[0].info["tool"] == "guarded"
        assert len(ws.log(kind="all")) == count + 1
        with store.open("ledger") as fresh:
            assert fresh.head == head
            assert fresh.files.read("a") == b"changed"
            assert fresh.cache["number"] == 3
        with pytest.raises(HeadMoved) as error:
            ws.commit(expect_head=base)
        assert (error.value.expected, error.value.head) == (base.commit, head)


def test_guard_rejects_unrelated_refs_and_reserved_info():
    with Store(memory=True) as store, store.open("ledger", autocommit=False) as ws:
        base = ws.ref
        ws.cache["entry"] = 1
        for ref in (
            Ref("other", ws.head),
            Ref.at_tag("snapshot", ws.head),
            Ref("ledger", ws.head, "a"),
            "",
        ):
            with pytest.raises(ValueError):
                ws.commit(expect_head=ref)
        with pytest.raises(ValueError):
            ws.commit({"tool": "ws-git"}, expect_head=base)
        assert ws.ref == base and ws.uncommitted


@pytest.mark.parametrize("dirty", [True, False])
def test_guard_across_processes_and_retry(tmp_path, dirty):
    with Store(tmp_path) as store, store.open("ledger", autocommit=False) as ws:
        base = ws.ref
        if dirty:
            ws.files.write("a", "local")
            ws.cache["local"] = 1
        code = """
from nontainer import Store
import sys
with Store(sys.argv[1]) as store, store.open("ledger",create=False,autocommit=False) as ws:
    ws.files.write("b","other")
    ws.cache["other"]=2
    print(ws.commit(expect_head=ws.ref))
"""
        tip = subprocess.check_output(
            [sys.executable, "-c", code, str(tmp_path)], text=True, timeout=30
        ).strip()
        with pytest.raises(HeadMoved) as error:
            ws.commit(expect_head=base)
        assert (error.value.expected, error.value.head) == (base.commit, tip)
        assert ws.ref == base and ws.uncommitted == dirty
        # Learning the tip can't turn changes based on a stale read into a valid decision.
        with pytest.raises(HeadMoved):
            ws.commit(expect_head=tip)
        with store.open("ledger") as observer:
            assert observer.head == tip and not observer.files.exists("a")
            assert "local" not in observer.cache
        if dirty:
            with pytest.raises(WorkspaceError, match="uncommitted"):
                ws.refresh()
            assert ws.files.read("a") == b"local" and ws.cache["local"] == 1
            assert ws.ref == base
            ws.discard()
        assert ws.refresh() == tip
        assert ws.files.read("b") == b"other" and ws.cache["other"] == 2
        ws.cache["sum"] = ws.cache["other"] + 1
        assert ws.commit(expect_head=tip) != tip


def test_writer_at_publish_time_cannot_slip_past_guard(monkeypatch):
    with (
        Store(memory=True) as store,
        store.open("a", autocommit=False) as ws,
        store.open("a") as peer,
    ):
        base = ws.head
        ws.files.write("ours", "keep")
        wt = ws.provider._wt
        original = type(wt).commit

        def inject(self, **kwargs):
            if self is wt:
                peer.files.write("unrelated", "theirs")
            return original(self, **kwargs)

        monkeypatch.setattr(type(wt), "commit", inject)
        with pytest.raises(HeadMoved) as exc:
            ws.commit(expect_head=base)
        assert exc.value.head == peer.head
        assert ws.head == base and ws.files.read("ours") == b"keep"
        assert not peer.files.exists("ours")


def test_unguarded_commit_can_still_merge_disjoint_writes():
    with (
        Store(memory=True) as store,
        store.open("a", autocommit=False) as ws,
        store.open("a", autocommit=False) as peer,
    ):
        ws.cache["a"] = 1
        peer.cache["b"] = 2
        peer.commit()
        ws.commit()
        assert ws.cache["a"] == 1 and ws.cache["b"] == 2


def test_refresh_preserves_handles_and_invalidates_cached_reads(monkeypatch):
    with Store(memory=True) as store, store.open("a") as ws:
        ws.files.write("one", "old")
        files, cache = ws.files, ws.cache
        assert files.read("one") == b"old"
        assert "two" not in files.list()
        calls = []
        mark = ws.runtime.mark_stale

        def stale():
            calls.append(True)
            mark()

        monkeypatch.setattr(ws.runtime, "mark_stale", stale)
        assert ws.refresh() == ws.head and not calls
        with store.open("a", autocommit=False) as second:
            second.files.write("one", "new")
            second.files.write("two", "second")
            second.cache["answer"] = 42
            head = second.commit()
        assert files.read("one") == b"old"
        assert ws.refresh() == head
        assert calls == [True]
        assert cache["answer"] == 42 and files.read("one") == b"new"
        assert "two" in files.list()
        assert ws.terminal("cat one").stdout == "new"


def test_refresh_follows_view_growth_without_exposing_hidden_paths():
    with Store(memory=True) as store, store.open("parent") as parent:
        parent.files.write("visible", "yes")
        parent.files.write("hidden", "no")
        with parent.fork("child", paths=["visible"]) as ws, store.open("child") as peer:
            peer.files.write("new", "shared")
            assert not ws.files.exists("new")
            assert ws.refresh() == peer.head
            assert ws.files.read("new") == b"shared"
            assert not ws.files.exists("hidden")


def test_refresh_never_discards_even_with_unchanged_head():
    with Store(memory=True) as store, store.open("a", autocommit=False) as ws:
        ws.cache["dirty"] = 42
        with pytest.raises(WorkspaceError, match="uncommitted"):
            ws.refresh()
        assert ws.cache["dirty"] == 42


def test_frozen_closed_and_deleted():
    with Store(memory=True) as store, store.open("a", autocommit=False) as ws:
        base = ws.head
        with store.resolve(ws.ref) as snapshot:
            with pytest.raises(NotSupportedError, match="frozen"):
                snapshot.refresh()
            with pytest.raises(NotSupportedError, match="frozen"):
                snapshot.commit(expect_head=base)
        store.delete("a")
        for dirty in (False, True):
            if dirty:
                ws.cache["pending"] = 1
            with pytest.raises(HeadMoved) as exc:
                ws.commit(expect_head=base)
            assert exc.value.head is None and ws.uncommitted == dirty
        ws.discard()
        with pytest.raises(WorkspaceError, match="deleted"):
            ws.refresh()
        assert not store.exists("a")
    with pytest.raises(WorkspaceError, match="closed"):
        ws.refresh()
    with pytest.raises(WorkspaceError, match="closed"):
        ws.commit(expect_head=base)


def test_legacy_provider_no_unchecked_fallback():
    with (
        Store(provider=DictStore({})) as store,
        store.open("a", autocommit=False) as ws,
    ):
        base = ws.ref
        ws.cache["x"] = 1
        with pytest.raises(NotSupportedError, match="guarded"):
            ws.commit(expect_head=base)
        assert ws.uncommitted and ws.head == base.commit
        ws.commit()
        with pytest.raises(NotSupportedError, match="refresh"):
            ws.refresh()


def test_optional_provider_hooks_work_without_kvgit():
    from copy import deepcopy
    from threading import Lock

    from dict_provider import DictWorkspace

    from nontainer import Workspace

    # Independent provider handles share a linear history and publish under
    # the backend's lock. Ordinary commit keeps its original signature.
    lock = Lock()

    class Guarded(DictWorkspace):
        def commit_if_head(self, expected, info=None):
            with lock:
                tip = next(reversed(self._history))
                if expected != self.head or expected != tip:
                    raise HeadMoved("changed", expected=expected, head=tip)
                return self.commit(info) if self.dirty else tip

        def refresh(self):
            with lock:
                self._head = next(reversed(self._history))
                self.kv.clear()
                self.kv.update(deepcopy(self._history[self.head][1]))
                self.fs.invalidate()

    store = DictStore({})
    first = store.open("test")
    history = store.histories["test"]
    with (
        Workspace(Guarded("test", history, first.head), autocommit=False) as a,
        Workspace(Guarded("test", history, a.head), autocommit=False) as b,
    ):
        a.files.write("hello", "hello")
        head = a.commit({"writer": "a"}, expect_head=a.ref)
        b.cache["draft"] = 42
        with pytest.raises(HeadMoved):
            b.commit(expect_head=b.ref)
        with pytest.raises(WorkspaceError, match="uncommitted"):
            b.refresh()
        assert b.cache["draft"] == 42
        b.discard()
        assert b.refresh() == head
        assert b.files.read("hello") == b"hello"


def test_refresh_invalidates_a_warm_dud_guest(tmp_path):
    pytest.importorskip("dud")
    from nontainer.executor_dud import DudExecutor

    with (
        Store(tmp_path) as store,
        store.open(
            "a", executor_factory=lambda: DudExecutor(backend="subprocess")
        ) as ws,
    ):
        ws.files.write("first", "before")
        assert ws.terminal("cat first").stdout == "before"
        with store.open("a") as writer:
            writer.files.write("first", "after")
            head = writer.head
        assert ws.refresh() == head
        assert ws.terminal("cat first").stdout == "after"


def test_first_open_follows_a_concurrent_initializer(tmp_path):
    from nontainer import Workspace
    from nontainer.providers import KvgitProvider

    # Both handles see an empty branch. One has done work by the time
    # the other's constructor tries to publish the root directory.
    late = KvgitProvider.open(tmp_path, session="new")
    with Workspace(KvgitProvider.open(tmp_path, session="new")) as first:
        first.files.write("started", "yes")
        with Workspace(late) as second:
            assert second.head == first.head
            assert not second.uncommitted
            assert second.files.read("started") == b"yes"
            assert second.terminal("pwd").stdout.strip() == "/workspace"
