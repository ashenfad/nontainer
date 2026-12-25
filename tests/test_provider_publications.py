"""Two independent stores sharing publication state and immutable file trees."""

from contextlib import contextmanager
from copy import deepcopy
from time import time
from uuid import uuid4

import pytest
from dict_provider import DictWorkspace
from monkeyfs import VirtualFS
from provider_backend import Backend, Data

from nontainer import CommitInfo, NotSupportedError, Ref, Store, TagInfo, WorkspaceError


class PublishedData(Data):
    def __init__(self):
        super().__init__()
        self.registry = None
        self.versions = {}
        self.trees = {}
        self.staged = set()


class Publishing(Backend):
    def publication_registry(self):
        with self.data.lock:
            return self.data.registry

    @contextmanager
    def stage_publication(self, files, *, info):
        state = {}
        fs = VirtualFS(state)
        for path, body in files.items():
            fs.makedirs(path.rpartition("/")[0] or "/", exist_ok=True)
            fs.write(path, body)
        commit = CommitInfo(uuid4().hex, time(), deepcopy(info))
        with self.data.lock:
            self.data.trees[commit.id] = {commit.id: (commit, state)}
            self.data.staged.add(commit.id)
        try:
            yield commit.id
        finally:
            with self.data.lock:
                self.data.staged.remove(commit.id)

    def compare_publications(self, expected, updated, *, versions):
        data = self.data
        with data.lock:
            if expected != data.registry:
                return False
            tags = {k: v for k, v in data.tags.items() if k not in data.versions}
            for name, ref in versions.items():
                if name in tags:
                    raise WorkspaceError("Tag already exists")
                history = data.trees[ref.commit]
                commit, _ = history[ref.commit]
                tag = TagInfo(
                    name, "store", commit.id, None, commit.time, commit.info, False
                )
                tags[name] = tag, history
            data.tags, data.versions, data.registry = tags, versions, updated
            return True

    def snapshot(self, ref):
        with self.data.lock:
            if ref in self.data.versions.values():
                return DictWorkspace(
                    ref.session, self.data.trees[ref.commit], ref.commit, frozen=True
                )
            return super().snapshot(ref)

    def clean(self, *, min_age):
        # Open readers retain the history directly until their last reference goes.
        with self.data.lock:
            pinned = self.data.staged | {r.commit for r in self.data.versions.values()}
            unused = self.data.trees.keys() - pinned
            for commit in unused:
                del self.data.trees[commit]
            return len(unused)


class Reusing(Publishing):
    """Model a backend linking immutable blobs by source ref and absolute path."""

    def snapshot(self, ref):
        self.source = super().snapshot(ref)
        return self.source

    @contextmanager
    def stage_publication(self, files, *, info):
        ref = Ref.parse(info["published_from"])
        handle = self.source
        assert ref == Ref(handle.session, handle.head)
        assert not handle._closed
        assert "/workspace/app/data.bin" in files
        assert len(files) == (3 if info["name"] == "candidate" else 2)
        excluded = (
            "/workspace/app/private.txt"
            if info["name"] == "candidate"
            else "/workspace/app/review.txt"
        )
        assert excluded not in files.keys()
        with pytest.raises(KeyError):
            files[excluded]

        # Link the selected immutable blobs from the exact source commit.
        with self.data.lock:
            history = (
                self.data.trees[ref.commit]
                if ref in self.data.versions.values()
                else self.histories[ref.session]
            )
            state = history[ref.commit][1]
            blobs = {path: state[handle.fs._encode_path(path)] for path in files.keys()}
        with super().stage_publication(blobs, info=info) as commit:
            yield commit
            assert not handle._closed


def test_promote_without_host_body_reads(monkeypatch):
    def refuse_read(fs, path, *args, **kwargs):
        pytest.fail(f"Host read a file body during publication: {path}")

    data = PublishedData()
    payload = b"x" * (16 * 1024 * 1024)
    with Store(provider=Reusing(data)) as a, Store(provider=Reusing(data)) as b:
        with a.open("author") as ws:
            ws.files.write("app/index.html", "hello")
            ws.files.write("app/data.bin", payload)
            ws.files.write("app/private.txt", "secret")
            ws.files.write("app/review.txt", "candidate only")
            with monkeypatch.context() as patch:
                patch.setattr(VirtualFS, "read", refuse_read)
                candidate = a.publish(ws, "candidate", exclude="app/private.txt")
            assert a.provider.source._closed
        with b.publication("candidate").open() as frozen:
            assert frozen.files.exists("app/review.txt")
            assert not frozen.files.exists("app/private.txt")
            with monkeypatch.context() as patch:
                patch.setattr(VirtualFS, "read", refuse_read)
                release = b.publish(frozen, "release", exclude="app/review.txt")
            assert b.provider.source._closed
            assert (
                release.current_version.published_from == candidate.current_version.ref
            )

        a.delete("author")
        b.unpublish("candidate", "v1")
        a.clean(min_age=0)
        assert not data.histories
        assert set(data.trees) == {release.current_version.ref.commit}
        with a.publication("release").open() as view:
            assert view.files.read("app/index.html") == b"hello"
            assert view.files.read("app/data.bin") == payload
            assert not view.files.exists("app/private.txt")
            assert not view.files.exists("app/review.txt")


def test_lazy_value_lookup_and_failed_stage_close_the_source(monkeypatch):
    data = PublishedData()
    with Store(provider=Publishing(data)) as store, store.open("author") as ws:
        ws.files.write("app/a", "one")
        ws.files.write("app/b", "two")
        reads = []
        read = VirtualFS.read

        def observe(fs, path, *args, **kwargs):
            reads.append(path)
            return read(fs, path, *args, **kwargs)

        def interrupt(files, *, info):
            assert not reads
            assert files["/workspace/app/b"] == b"two"
            assert reads == ["/workspace/app/b"]
            raise InterruptedError

        monkeypatch.setattr(VirtualFS, "read", observe)
        monkeypatch.setattr(store.provider, "stage_publication", interrupt)
        with pytest.raises(InterruptedError):
            store.publish(ws, "web")
        assert store.provider.snapshots[-1]._closed
        assert store.publication("web") is None


def test_selection_current_and_reader_lifetime():
    data = PublishedData()
    with Store(provider=Publishing(data)) as a, Store(provider=Publishing(data)) as b:
        with a.open("author", ignore=["*.tmp"]) as ws:
            ws.files.write("site/index", "one")
            ws.files.write("site/internal/key", "hidden")
            ws.files.write("notes", "private")
            ws.cache["secret"] = "no"
            ws.commit()
            options = dict(paths=["site/"], exclude="site/internal")
            first = a.publish(ws, "web", **options, info={"build": 1}).current_version
            pub = b.publication("web")
            assert pub.current_version == first and first.info["build"] == 1
            with pub.open() as view:
                assert view.frozen and view.ref == first.ref
                assert view.files.read("site/index") == b"one"
                assert not view.files.exists("notes")
                assert not view.files.exists("site/internal/key")
                assert "secret" not in view.cache
                assert list(view.ignore) == ["*.tmp"]
            ws.files.write("site/index", "two")
            ws.commit()
            a.publish(ws, "web", **options)
            assert b.publication("web").current == "v2"
            b.set_current("web", "v1")
            assert a.publication("web").current == "v1"
        a.delete("author")
        b.clean(min_age=0)
        with a.tags.at(first.tag) as tagged:
            assert tagged.files.read("site/index") == b"one"
        with b.resolve(first.ref) as view:
            assert view.files.read("site/index") == b"one"
        with pub.open() as held:
            b.set_current("web", "v2")
            a.unpublish("web", "v1")
            b.clean(min_age=0)
            assert held.files.read("site/index") == b"one"
            with pytest.raises(WorkspaceError, match="No longer published"):
                pub.open()
            with pytest.raises(WorkspaceError):
                b.resolve(first.ref)
        assert first.ref.commit not in data.trees
        with a.publication("web").open() as view:
            assert view.files.read("site/index") == b"two"


def test_preempted_activation_and_interrupted_stage(monkeypatch):
    data = PublishedData()
    with Store(provider=Publishing(data)) as a, Store(provider=Publishing(data)) as b:
        with a.open("author") as ws, b.open("winner") as other:
            ws.files.write("app/a", "loser")
            other.files.write("app/a", "winner")
            compare = a.provider.compare_publications

            def race(expected, updated, *, versions):
                if versions:
                    assert b.publication("web") is None
                    assert not b.tags.list()
                    b.clean(min_age=0)
                    assert data.staged == data.trees.keys()
                    with pytest.raises(WorkspaceError):
                        b.publish(other, "web", version="v1")
                    b.unpublish("web", "v1", min_age=0)
                    b.publish(other, "web", version="v1")
                return compare(expected, updated, versions=versions)

            with monkeypatch.context() as patch:
                patch.setattr(a.provider, "compare_publications", race)
                with pytest.raises(WorkspaceError, match="another commit"):
                    a.publish(ws, "web", version="v1")
            assert not data.staged
            assert b.clean(min_age=0) == 1
            with a.publication("web").open() as frozen:
                assert frozen.files.read("app/a") == b"winner"

            def interrupt(expected, updated, *, versions):
                if "web/v2" in versions:
                    raise InterruptedError
                return compare(expected, updated, versions=versions)

            with monkeypatch.context() as patch:
                patch.setattr(a.provider, "compare_publications", interrupt)
                with pytest.raises(InterruptedError):
                    a.publish(ws, "web", version="v2")
            assert not data.staged
            assert b.publication("web").version("v2") is None
            assert b.clean(min_age=0) == 1
            assert a.publish(ws, "web").current == "v2"


def test_store_without_publication_hooks():
    with Store(provider=Backend(Data())) as store, store.open("s") as ws:
        with pytest.raises(NotSupportedError):
            store.publish(ws, "web")
        with pytest.raises(NotSupportedError):
            store.unpublish("web", "v1")


def test_store_tag_titles_come_from_a_providers_publications():
    with Store(provider=Publishing(PublishedData())) as store:
        with store.open("author") as ws:
            ws.files.write("app/index.html", "hello")
            store.publish(ws, "board")
        store.set_meta("board", {"title": "Scores"})
        assert store._store_tag_titles() == {"board/v1": "Scores"}
    with Store(provider=Backend(PublishedData())) as store:
        assert store._store_tag_titles() == {}
