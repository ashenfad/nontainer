"""Lifetimes and I/O of the local Commons mount."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext

import pytest
from kvgit import Snapshot
from monkeyfs import VirtualFS

from nontainer import Store
from nontainer.commons import Commons
from nontainer.schedule_fires import run_fire
from nontainer.schedule_registry import ScheduleRegistry


def publish(store, version, session="owner"):
    with store.open(session) as ws:
        ws.files.write("shared/kit/ABOUT.md", f"Calendar {version}")
        ws.files.write("shared/kit/body", version)
        ws.files.write("shared/kit/nested/large", "x" * 50000)
        ws.files.write("private", "secret")
        return ws.head


def retained(store):
    return {n for n in store.repo.branches if n.startswith("@store/commons/")}


def test_dormant_view_and_one_file_read(monkeypatch):
    with Store(memory=True) as store:
        publish(store, "old")
        grants = []

        def visible():
            grants.append(True)
            return ["owner"]

        with (
            closing(Commons(store, sessions=visible, viewer="home")) as view,
            store.open("home", mounts=view.mounts) as ws,
        ):
            view.register(ws)
            assert ws.terminal("echo ready")
            assert not grants and not retained(store)
            head = publish(store, "new")

            reads = []
            original = Snapshot._raw_many

            def observe(snapshot, keys):
                if snapshot.commit == head:
                    reads.extend(
                        VirtualFS._decode_path(k)
                        for k in keys
                        if VirtualFS._is_vfs_key(k)
                    )
                return original(snapshot, keys)

            monkeypatch.setattr(Snapshot, "_raw_many", observe)

            assert ws.terminal("ls -la /commons/kit").stdout
            assert "Calendar new" in ws.terminal("ws-commons search calendar").stdout
            assert reads == ["workspace/shared/kit/ABOUT.md"]
            assert ws.terminal("cat /commons/kit/body").stdout == "new"
            assert set(reads) == {
                "workspace/shared/kit/ABOUT.md",
                "workspace/shared/kit/body",
            }
            assert grants == [True]
            assert (
                json.loads(ws.terminal("cat /commons/kit/.source.json").stdout)[
                    "commit"
                ]
                == head
            )
            assert "workspace/shared/kit/nested/large" in reads
            assert "workspace/private" not in reads


def test_deleted_provider_survives_deep_gc_until_release(tmp_path):
    with Store(tmp_path / "store") as store:
        head = publish(store, "original")
        with closing(Commons(store, sessions=["owner"], viewer="home")) as view:
            fs = view.mounts["/commons"].fs
            assert fs.list("/") == ["kit"]
            assert len(retained(store)) == 1
            store.delete("owner", min_age=0)
            store.repo.gc(min_age=0, deep=True)
            assert store.sessions() == []
            assert fs.read("/kit/nested/large") == b"x" * 50000
            assert json.loads(fs.read("/kit/.source.json"))["commit"] == head
            with closing(view.fresh()) as fresh:
                assert fresh.mounts["/commons"].fs.list("/") == []
        assert not retained(store)
        assert store.repo.gc(min_age=0, deep=True) > 0
        with pytest.raises(ValueError, match="Closed commons"):
            fs.read("/kit/body")


def test_shared_capture_during_concurrent_edits():
    with Store(memory=True) as store:
        publish(store, "before")
        grants = []

        def visible():
            grants.append(True)
            return ["owner"]

        with (
            closing(Commons(store, sessions=visible, viewer="home")) as view,
            ThreadPoolExecutor(max_workers=5) as pool,
        ):
            fs = view.mounts["/commons"].fs
            writer = pool.submit(publish, store, "after")
            observed = list(pool.map(lambda _: fs.read("/kit/body"), range(12)))
            writer.result()
            assert len(set(observed)) == 1 and grants == [True]
            assert fs.read("/kit/body") == observed[0]
            assert len(retained(store)) == 1


@pytest.mark.parametrize("when", ["@hourly", "* * * * *"])
def test_fires_recheck_grants_and_heads_without_moving_open_view(when):
    with Store(memory=True) as store:
        publish(store, "original")
        grants = ["owner"]
        registry = ScheduleRegistry(store)
        with (
            closing(Commons(store, sessions=lambda: grants, viewer="home")) as view,
            store.open("home", mounts=view.mounts) as ws,
        ):
            view.register(ws)
            ws.files.write(
                "cron/check.cron",
                "# home=home since=2020-01-01T00:00:00Z\n"
                f"{when} ws-commons ls && cat /commons/kit/body\n",
            )
            assert ws.terminal("cat /commons/kit/body").stdout == "original"
            holds = retained(store)

            def fire(hour):
                due = 1800000000 + hour * 3600
                result = run_fire(
                    store,
                    "home",
                    "check",
                    registry=registry,
                    open=lambda *_: nullcontext(ws),
                    due=due,
                    now=due + 1,
                )
                assert retained(store) == holds
                return result

            publish(store, "second")
            result = fire(0)
            assert result.state == "ok", result
            assert (
                "Calendar second" in result.output_tail
                and result.output_tail.endswith("second")
            )
            publish(store, "third")
            publish(store, "rival", session="a")
            grants.append("a")
            result = fire(1)
            assert "/commons/kit-1/\towner\tCalendar third" in result.output_tail
            assert result.output_tail.endswith("rival")
            grants.clear()
            result = fire(2)
            assert result.state == "failed" and "Calendar" not in result.output_tail
            assert ws.terminal("cat /commons/kit/body").stdout == "original"
        assert not retained(store)


def test_abandoned_view_does_not_reenter_storage_from_gc(tmp_path):
    # Collection may happen while another capture holds the KV backend lock.
    # No branch deletion is safe at that point.
    import gc
    import weakref

    path = tmp_path / "store"
    with Store(path) as store:
        publish(store, "first")
        view = Commons(store, sessions=["owner"], viewer="home")
        assert view.mounts["/commons"].fs.list("/") == ["kit"]
        before = retained(store)
        old = weakref.ref(view)
        del view
        gc.collect()
        assert old() is None and retained(store) == before

        later = Commons(store, sessions=["owner"], viewer="home")
        assert later.mounts["/commons"].fs.list("/") == ["kit"]
        assert not before.intersection(retained(store))
        assert len(retained(store)) == 1
    with Store(path) as reopened:
        assert not retained(reopened)
