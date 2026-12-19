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
    with Store(memory=True) as store, store.open("s") as ws:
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
