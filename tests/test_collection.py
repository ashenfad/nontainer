"""The private reader has no recipe-specific marker or mount policy."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest
from kvgit import Snapshot
from monkeyfs import VirtualFS

from nontainer import Store
from nontainer._collection import Collection
from nontainer.commons import Commons
from nontainer.skills import frontmatter
from nontainer.workspace import Mount


@pytest.fixture
def store():
    with Store(memory=True) as store:
        yield store


def about(name, data):
    try:
        return data.decode().strip() or None
    except UnicodeDecodeError:
        return None


def offers(store, sessions, describe=about):
    return Collection(
        store,
        sessions=sessions,
        viewer="a",
        root="shared",
        marker="ABOUT.md",
        describe=describe,
    )


def publish(store, session, name="kit", body="original"):
    with store.open(session) as ws:
        ws.files.write(f"shared/{name}/ABOUT.md", "  Toolkit\n")
        ws.files.write(f"shared/{name}/nested/.hidden", body)
        return ws.head


def holds(store):
    return {b for b in store.repo.branches if b.startswith("@store/collection/")}


def test_aliases_and_bytes_match_commons(store):
    for sid in ["a", "b", "c"]:
        publish(store, sid)
    publish(store, "d", "kit-1")
    with store.open("b") as ws:
        for name, data in [
            ("empty", " "),
            ("malformed", b"\xff"),
            (".hidden", "hidden"),
            ("spoof", "bad"),
            ("inferred", "bad"),
        ]:
            ws.files.write(f"shared/{name}/ABOUT.md", data)
        ws.files.write("shared/spoof/.source.json", "{}")
        ws.files.write("shared/inferred/.source.json/file", "x")
        ws.files.write("shared/unlisted/child/ABOUT.md", "nested")
    sessions = ["c", "a", "b", "b", "missing", "d"]
    with (
        closing(offers(store, sessions)) as reader,
        closing(Commons(store, sessions=sessions, viewer="a")) as original,
    ):
        fs = original.mounts["/commons"].fs
        assert fs.list("/") == reader.fs.list("/") == ["kit-1", "kit-2", "kit-3"]
        assert [r.session for r in reader.rows.values()] == ["b", "c", "d"]
        for alias, row in reader.rows.items():
            assert row.description == "Toolkit"
            assert list(row.files) == ["ABOUT.md", "nested/.hidden"]
            with pytest.raises(KeyError):
                row.files["../empty/ABOUT.md"]
            for leaf in (*row.files, ".source.json"):
                path = f"/{alias}/{leaf}"
                assert reader.fs.read(path) == fs.read(path)


def test_skill_marker_and_sparse_files(store):
    def describe(name, data):
        fields = frontmatter(data)
        if fields.get("name") == name:
            return fields.get("description")

    with store.open("author", root="/project") as ws:
        for name in ("count", "mismatch", "private"):
            declared = "count" if name == "mismatch" else name
            ws.files.write(
                f"shared-skills/{name}/SKILL.md",
                f"---\nname: {declared}\ndescription: Count items\n---\nHow to count",
            )
        ws.files.write("shared-skills/count/.data", "example")
        ws.files.write("shared-skills/count/other", "private")
        ws.files.write("shared-skills/private/file", "x")
        with ws.fork(
            ".peer",
            paths=[
                "shared-skills/count/SKILL.md",
                "shared-skills/count/.data",
                "shared-skills/mismatch",
                "shared-skills/private/file",
            ],
        ):
            pass
    with (
        closing(
            Collection(
                store,
                sessions=[".peer"],
                viewer="home",
                root="shared-skills",
                marker="SKILL.md",
                describe=describe,
                workspace_root="/project/",
            )
        ) as reader,
        store.open("home", mounts={"/help": Mount(fs=reader.fs, readonly=True)}) as ws,
    ):
        assert list(reader.rows) == ["count"]
        row = reader.rows["count"]
        assert row.source == ".peer:shared-skills/count"
        assert row.description == "Count items"
        assert list(row.files) == [".data", "SKILL.md"]
        assert ws.terminal("cat /help/count/.data").stdout == "example"
        assert not ws.terminal("echo changed > /help/count/.data")
        with reader.lookup({row.source}) as found:
            assert list(found[row.source].files) == [".data", "SKILL.md"]


def test_targeted_lookup_and_lazy_revision(store, monkeypatch):
    publish(store, "b", "other")
    head = publish(store, "b")
    neighbor = publish(store, "c")
    reads = []
    original = Snapshot._raw_many

    def observe(snapshot, keys):
        if snapshot.commit in {head, neighbor}:
            reads.extend(
                (snapshot.commit, VirtualFS._decode_path(k))
                for k in keys
                if VirtualFS._is_vfs_key(k)
            )
        return original(snapshot, keys)

    monkeypatch.setattr(Snapshot, "_raw_many", observe)
    calls = []

    def visible():
        calls.append(True)
        return ["a", "b", "c"]

    source = "b:shared/kit"
    marker = (head, "workspace/shared/kit/ABOUT.md")
    leaf = (head, "workspace/shared/kit/nested/.hidden")
    with closing(offers(store, visible)) as reader:
        rows = reader.rows
        assert not reads and not calls
        sample = reader.eligible()
        heads = reader.heads({source}, eligible=sample)
        assert heads == {"b": head}
        with reader.lookup({source}, heads=heads) as found:
            assert len(holds(store)) == 1
            assert "nested/.hidden" in found[source].files and reads == [marker]
            assert found[source].files["nested/.hidden"] == b"original"
            assert reads == [marker, leaf]
        assert not holds(store) and len(calls) == 1
        reads.clear()
        assert rows["kit"].source == source and len(calls) == 2
        size = reader.fs.getsize("/kit/.source.json")
        assert len(reads) == 3 and all(p.endswith("ABOUT.md") for _, p in reads)
        reads.clear()
        data = reader.fs.read("/kit/.source.json")
        assert len(data) == size and set(reads) == {marker, leaf}
        reads.clear()
        assert rows["kit"].revision == json.loads(data)["revision"] and not reads


def test_refresh_and_lookup_recheck_visibility(store):
    grants = ["b"]
    source = "b:shared/kit"
    publish(store, "b")
    with closing(offers(store, lambda: grants)) as reader:
        assert reader.rows["kit"].source == source
        initial = holds(store)
        publish(store, "b", body="next")
        with reader.lookup({source}) as found:
            assert found[source].files["nested/.hidden"] == b"next"
        with reader.lookup({source}, exclude=["b"]) as found:
            assert not found
        grants.clear()
        with reader.lookup({source}) as found:
            assert not found
        assert reader.fs.read("/kit/nested/.hidden") == b"original"
        assert holds(store) == initial
        reader.refresh()
        assert not holds(store) and reader.fs.list("/") == []
    with pytest.raises(ValueError, match="Closed"):
        reader.fs.read("/kit/nested/.hidden")


def test_independent_lookups_survive_gc(tmp_path):
    with Store(tmp_path / "reader") as store:
        publish(store, "b")
        source = "b:shared/kit"
        ready = Barrier(2, timeout=10)
        released = Barrier(2, timeout=10)

        def read(reader):
            with reader.lookup({source}) as found:
                ready.wait()
                released.wait()
                return found[source].files["nested/.hidden"]

        with closing(offers(store, ["b"])) as reader, ThreadPoolExecutor(1) as pool:
            assert reader.fs.list("/") == ["kit"]
            future = pool.submit(read, reader)
            with reader.lookup({source}):
                ready.wait()
                assert len(holds(store)) == 3
            reader.refresh()
            store.delete("b", min_age=0)
            store.repo.gc(min_age=0, deep=True)
            assert len(holds(store)) == 1
            released.wait()
            assert future.result() == b"original"
            assert not holds(store)


def test_failed_capture_and_failed_lookup_release_all_holds(store):
    publish(store, "b")
    publish(store, "c", "broken")

    def reject(name, data):
        if name == "broken":
            raise RuntimeError("parser failed")
        return about(name, data)

    with closing(offers(store, ["b", "c"], reject)) as reader:
        with pytest.raises(RuntimeError, match="parser failed"):
            reader.fs.list("/")
        assert not holds(store)
        with pytest.raises(RuntimeError, match="parser failed"):
            with reader.lookup({"b:shared/kit", "c:shared/broken"}):
                pytest.fail("should fail on entry")
        assert not holds(store)
        with pytest.raises(RuntimeError, match="body failed"):
            with reader.lookup({"b:shared/kit"}):
                raise RuntimeError("body failed")
        assert not holds(store)


def test_only_requested_owners_open_with_presampled_heads(store, monkeypatch):
    publish(store, "a")
    wanted = publish(store, "b")
    publish(store, "c")
    opened = []
    original = type(store.repo).snapshot

    def snapshot(repo, *args, **kwargs):
        opened.append(kwargs.get("commit"))
        return original(repo, *args, **kwargs)

    monkeypatch.setattr(type(store.repo), "snapshot", snapshot)
    with closing(offers(store, ["a", "b", "c"])) as reader:
        src = "b:shared/kit"
        heads = reader.heads({"a:shared/kit", src, "c:shared/kit"})
        assert set(heads) == {"b", "c"}
        with reader.lookup({src}, heads=heads) as found:
            assert list(found) == [src]
            assert opened == [wanted]
        with reader.lookup({src}, heads=heads, exclude=["b"]) as found:
            assert not found and opened == [wanted]


def test_deleted_head_before_hold_is_absent(tmp_path):
    with Store(tmp_path / "reader") as store:
        publish(store, "b")
        with closing(offers(store, ["b"])) as reader:
            sources = {"b:shared/kit"}
            heads = reader.heads(sources)
            store.delete("b", min_age=0)
            store.repo.gc(min_age=0, deep=True)
            with reader.lookup(sources, heads=heads) as found:
                assert not found
            assert not holds(store)


def test_two_collections_refresh_without_displacing_notices(store):
    from nontainer.workspace.config import _combine_mounts, _MountPolicy

    def update(text):
        with store.open("author") as ws:
            ws.files.write("shared/kit/ABOUT.md", "Kit")
            ws.files.write("shared/kit/__init__.py", "")
            ws.files.write("shared/kit/notes", text)
            ws.files.write("shared-skills/count/SKILL.md", "Count")
            ws.files.write("shared-skills/count/example", text)

    update("first")
    with (
        closing(Commons(store, viewer="home", sessions=["author"])) as commons,
        closing(
            Collection(
                store,
                viewer="home",
                sessions=["author"],
                root="shared-skills",
                marker="SKILL.md",
                describe=about,
            )
        ) as skills,
    ):
        refreshes = []

        def refresh(ws):
            refreshes.append(ws.session)
            skills.refresh()

        mounts = _combine_mounts(
            commons.mounts,
            {"/procedures": Mount(fs=skills.fs, _policy=_MountPolicy(refresh=refresh))},
        )
        with store.open("home", mounts=mounts) as ws:
            commons.register(ws)
            assert ws.terminal("ws-lib install kit")
            assert ws.terminal("ws-watch add /commons/kit/notes")
            assert ws.terminal("cat /procedures/count/example").stdout == "first"
            with ws.turn(inbox=ws.inbox()) as turn:
                assert "first" in turn.opening(woken=False)
            update("second")
            with ws.turn(inbox=ws.inbox()) as turn:
                notes = turn.opening(woken=False)
                assert "event from ws-lib" in notes and "event from ws-watch" in notes
                assert "second" in notes
                assert ws.terminal("cat /commons/kit/notes").stdout == "second"
                assert ws.terminal("cat /procedures/count/example").stdout == "second"
                assert ws.run_python(
                    "assert open('/procedures/count/example').read() == 'second'"
                )
                assert not ws.terminal("echo changed > /procedures/count/example")
                assert not ws.terminal("echo changed > vendor/kit/notes")
                assert ws.terminal("mkdir skills && echo local > skills/example")
            assert refreshes == ["home", "home"]
