"""A remote filesystem can answer a frozen batch using only its file index."""

from hashlib import sha256

import pytest
from dict_provider import DictStore
from monkeyfs import VirtualFS

from nontainer import FileDescription, Mount, NotSupportedError, Store, WorkspaceError
from nontainer.views import VIEW_KEY, encode_view


def description(body):
    return FileDescription(len(body), sha256(body).hexdigest())


class IndexedFS(VirtualFS):
    def __init__(self, state, index):
        super().__init__(state)
        self.index = index
        self.batches = []

    def describe_many(self, paths):
        self.batches.append(tuple(paths))
        return {
            path: self.index[key]
            for path in paths
            if (key := self.resolve_path(path)) in self.index
        }

    def read(self, *args, **kwargs):
        pytest.fail("unexpected file read")

    def read_many(self, *args, **kwargs):
        pytest.fail("unexpected batch read")


class IndexedStore(DictStore):
    def __init__(self):
        super().__init__({})
        self.indexes = {}

    def save(self, ws, files):
        index = self.indexes.get(ws.head, {}).copy()
        for path, data in files.items():
            ws.files.write(path, data)
            index[ws.provider.fs.resolve_path(path)] = description(data)
        ws.commit()
        self.indexes[ws.head] = index
        return ws.ref

    def snapshot(self, ref):
        handle = super().snapshot(ref)
        handle._fs = IndexedFS(handle.kv, self.indexes[handle.head])
        return handle


def test_one_batch_at_the_frozen_revision():
    backend = IndexedStore()
    with Store(provider=backend) as store, store.open("s", autocommit=False) as ws:
        payload = b"\x00\xff" * (8 * 1024**2)
        first = backend.save(ws, {"app/data": payload, "app/empty": b""})
        with store.resolve(first) as frozen:
            backend.save(ws, {"app/data": b"new"})
            paths = ["app/data", "/workspace/app/empty", "app", "missing", "./app/data"]
            rows = frozen.files.describe_many(iter(paths + ["app/data"]))
            assert frozen.provider.fs.batches == [tuple(paths)]
            assert rows == {
                "app/data": description(payload),
                "./app/data": description(payload),
                "/workspace/app/empty": description(b""),
            }
            with store.resolve(ws.ref) as later:
                assert later.files.describe_many("app/data") == {
                    "app/data": description(b"new")
                }
                later.files.fs.chdir("app")
                assert later.files.describe_many(["data", "empty"]) == {
                    "data": description(b"new"),
                    "empty": description(b""),
                }
        with pytest.raises(WorkspaceError, match="closed"):
            frozen.files.describe_many(paths)


def test_sparse_view_filters_names_and_resolved_targets(monkeypatch):
    backend = IndexedStore()
    with Store(provider=backend) as store, store.open("s", autocommit=False) as ws:
        ws.provider.kv[VIEW_KEY] = encode_view(["/workspace/app"])
        ref = backend.save(ws, {"app/page": b"public", "private": b"secret"})
        with store.resolve(ref) as frozen:
            fs = frozen.provider.fs
            realpath = fs.realpath
            monkeypatch.setattr(
                fs,
                "realpath",
                lambda path: (
                    "/workspace/private" if path == "app/link" else realpath(path)
                ),
            )
            # Even an overbroad reply cannot put a hidden name in the result.
            batch = fs.describe_many
            monkeypatch.setattr(
                fs,
                "describe_many",
                lambda paths: {
                    **batch(paths),
                    "private": description(b"secret"),
                    "extra": description(b""),
                },
            )
            paths = ["app/page", "private", "app/../private", "app/link"]
            assert frozen.files.describe_many(paths) == {
                "app/page": description(b"public")
            }
            assert fs.batches == [("app/page",)]


def test_unsupported_never_falls_back_to_reading(monkeypatch):
    with Store(provider=DictStore({})) as store, store.open("s") as ws:
        ws.files.write("file", b"body")
        with store.resolve(ws.ref) as frozen:

            def refuse(*args, **kwargs):
                pytest.fail("unexpected fallback")

            monkeypatch.setattr(frozen.provider.fs, "read", refuse)
            monkeypatch.setattr(frozen.provider.fs, "read_many", refuse)
            with pytest.raises(NotSupportedError, match="describe_many"):
                frozen.files.describe_many(["file"])


def test_no_live_or_shadowed_results(tmp_path):
    backend = IndexedStore()
    with Store(provider=backend) as store, store.open("s", autocommit=False) as ws:
        ref = backend.save(ws, {"app/page": b"underneath"})
        with pytest.raises(NotSupportedError, match="frozen"):
            ws.files.describe_many(["app/page"])
        (tmp_path / "page").write_bytes(b"mounted")
        with store.resolve(ref, mounts={"/workspace/app": Mount(tmp_path)}) as frozen:
            assert frozen.files.read("app/page") == b"mounted"
            with pytest.raises(NotSupportedError):
                frozen.files.describe_many(["app/page"])
            assert not frozen.provider.fs.batches


def guard_snapshot(monkeypatch, frozen):
    """Catch even direct provider body lookups and tree enumeration."""
    snapshot = frozen.provider.kv.snapshot
    on_tree = snapshot._on_tree
    batches = []

    def check(op, **kwargs):
        if op == "wt_lookup":
            keys = kwargs["keys"]
            if keys != [VirtualFS.METADATA_KEY]:
                assert all(VirtualFS.is_metadata_key(key) for key in keys)
                batches.append(keys)
        else:
            assert op == "wt_contains"
        return on_tree(op, **kwargs)

    monkeypatch.setattr(snapshot, "_on_tree", check)
    return batches


def test_kvgit_batches_only_metadata_at_the_pinned_revision(monkeypatch):
    with Store(memory=True) as store, store.open("s", autocommit=False) as ws:
        payload = b"\x00\xff" * (1024**2)
        ws.files.write("dir/data", payload)
        ws.files.write("dir/empty", b"")
        ws.files.write("other", b"unrelated")
        ws.commit()
        first = ws.ref
        ws.files.write("dir/data", payload[::-1])
        ws.commit()
        with store.resolve(first) as frozen:
            batches = guard_snapshot(monkeypatch, frozen)
            paths = ["dir/data", "/workspace/dir/empty", "dir", "missing", "./dir/data"]
            assert frozen.files.describe_many(iter(paths + ["dir/data"])) == {
                "dir/data": description(payload),
                "./dir/data": description(payload),
                "/workspace/dir/empty": description(b""),
            }
            assert len(batches) == 1
            assert sorted(batches[0]) == sorted(
                frozen.provider.fs.metadata_key(path) for path in paths[:4]
            )
        with store.resolve(ws.ref) as later:
            later.files.fs.chdir("dir")
            assert later.files.describe_many("data") == {
                "data": description(payload[::-1])
            }


@pytest.mark.parametrize("defect", ["legacy", "missing", "bad_digest", "bad_size"])
def test_unindexed_file_refuses_the_batch_without_reading(monkeypatch, defect):
    import json

    with Store(memory=True) as store, store.open("s", autocommit=False) as ws:
        ws.files.write("new", b"ok")
        ws.files.write("old", b"still readable")
        kv = ws.provider.kv
        key = ws.provider.fs.metadata_key("old")
        row = json.loads(kv.pop(key))
        if defect == "legacy":
            del row["sha256"]
        elif defect == "bad_digest":
            row["sha256"] = "x" * 64
        elif defect == "bad_size":
            row["size"] = -1
        if defect != "missing":
            kv[key] = json.dumps(row).encode()
        ws.commit()
        with store.resolve(ws.ref) as frozen:
            assert frozen.files.read("old") == b"still readable"
            guard_snapshot(monkeypatch, frozen)
            assert frozen.files.describe_many(["new", "absent"]) == {
                "new": description(b"ok")
            }
            with pytest.raises(NotSupportedError, match="old"):
                frozen.files.describe_many(["new", "old"])


def test_kvgit_sparse_view_never_requests_hidden_rows(monkeypatch):
    with Store(memory=True) as store, store.open("s", autocommit=False) as ws:
        ws.files.write("app/page", b"public")
        ws.files.write("private", b"hidden")
        ws.provider.kv[VIEW_KEY] = encode_view(["/workspace/app"])
        ws.commit()
        with store.resolve(ws.ref) as frozen:
            batches = guard_snapshot(monkeypatch, frozen)
            assert frozen.files.describe_many(
                ["app/page", "private", "app/../private"]
            ) == {"app/page": description(b"public")}
            assert batches == [[frozen.provider.fs.metadata_key("app/page")]]


@pytest.mark.parametrize("touch_first", [True, False])
def test_commit_retry_merges_timestamp_and_content(touch_first):
    with Store(memory=True) as store, store.open("s", autocommit=False) as writer:
        writer.files.write("file", b"old")
        writer.commit()
        with store.open("s", autocommit=False) as toucher:
            writer.files.write("file", b"new content")
            toucher.files.fs.utime("file", (2_000_000_000, 2_000_000_000))
            first, last = (toucher, writer) if touch_first else (writer, toucher)
            first.commit()
            last.commit()
            with store.resolve(last.ref) as frozen:
                assert frozen.files.read("file") == b"new content"
                assert frozen.files.describe_many("file") == {
                    "file": description(b"new content")
                }
