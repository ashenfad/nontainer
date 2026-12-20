"""Default readers can follow mixed kvgit history during a rolling upgrade."""

import pytest
from kvgit import Repo
from kvgit.codecs import AppendBytesCodec, compose
from kvgit.kv.disk import Disk
from kvgit.kv.memory import Memory

from nontainer import Store, Workspace
from nontainer.providers import KvgitProvider


def _write_chunked(backend, content):
    with Repo(backend, codec=compose(AppendBytesCodec())) as repo:
        with Workspace(KvgitProvider.on(repo, "main")) as ws:
            ws.files.write("history.log", content)
            head = ws.commit()
        assert list(repo.store.keys("kvgit:chunk:"))
        return head


@pytest.mark.disk_only
@pytest.mark.parametrize("codecs", [None, "pickle"])
def test_mixed_history_reopens_through_store_and_provider(tmp_path, codecs):
    old = b"before"
    content = b"data" * 140_000 + b"tail"
    with Store(tmp_path) as store, store.open("main") as ws:
        ws.files.write("history.log", old)
        first = ws.commit()

    path = tmp_path / "kvgit"
    second = _write_chunked(Disk(str(path)), content)
    with Store(tmp_path) as store, store.open("main") as ws:
        assert ws.files.read("history.log") == content
        with ws.fork("child") as child:
            assert child.files.read("history.log") == content
        ws.checkout(first)
        assert ws.files.read("history.log") == old
        store.repo.gc(min_age=0, deep=True)

    KvgitProvider.delete(path, ["child"], min_age=0)
    with Workspace(KvgitProvider.open(path, session="main", codecs=codecs)) as ws:
        assert ws.files.read("history.log") == old
        assert ws.provider.files_at(second)["/workspace/history.log"] == content
        ws.checkout(second)
        assert ws.files.read("history.log") == content


def test_store_with_supplied_backend_reads_chunked_files(tmp_path):
    backend = Memory()
    content = b"x" * 65536
    _write_chunked(backend, content)
    with Store(tmp_path, kv=backend) as store, store.open("main") as ws:
        assert ws.files.read("history.log") == content


def test_default_writes_remain_readable_by_plain_pickle(tmp_path):
    backend = Memory()
    content = b"plain" * 100_000
    with Store(tmp_path, kv=backend) as store, store.open("main") as ws:
        ws.files.write("history.log", content)
        ws.commit()
    assert not list(backend.keys("kvgit:chunk:"))
    with Repo(backend) as repo, Workspace(KvgitProvider.on(repo, "main")) as ws:
        assert ws.files.read("history.log") == content


def test_explicit_bytes_codec_is_preserved():
    provider = KvgitProvider.open(None, session="main", codecs="bytes")
    try:
        provider.worktree["value"] = b"raw"
        head = provider.commit()
        assert provider.repo.snapshot(commit=head)["value"] == b"raw"
        provider.worktree["other"] = 42
        with pytest.raises(TypeError, match="bytes"):
            provider.commit()
    finally:
        provider.close()
