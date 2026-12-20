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


@pytest.mark.parametrize("minimum", [True, 0, 1023, 1024.5, "32768"])
def test_chunk_files_at_requires_a_supported_threshold(minimum):
    with pytest.raises(ValueError, match="chunk_files_at"):
        Store(memory=True, chunk_files_at=minimum)


def test_chunk_files_at_requires_a_builtin_kvgit_store(tmp_path):
    with pytest.raises(ValueError, match="chunk_files_at"):
        Store(tmp_path, backend="agentfs", chunk_files_at=1024)
    with pytest.raises(ValueError, match="chunk_files_at"):
        Store(tmp_path, provider_factory=lambda session: None, chunk_files_at=1024)


def test_threshold_only_applies_to_file_bytes():
    from nontainer import store

    with store(memory=True, chunk_files_at=32 * 1024) as st, st.open("main") as ws:
        ws.cache["payload"] = b"c" * 65536
        ws.cache["nested"] = {"blob": b"d" * 65536}
        ws.files.write("f", b"a" * 32767)
        ws.commit()
        assert not list(st.repo.store.keys("kvgit:chunk:"))
        ws.files.write("f", b"a" * 32768)
        first = ws.commit()
        chunks = set(st.repo.store.keys("kvgit:chunk:"))
        assert len(chunks) == 1
        ws.files.fs.write("f", b"tail", mode="a")
        second = ws.commit()
        assert set(st.repo.store.keys("kvgit:chunk:")) == chunks
        assert ws.provider.files_at(first)["/workspace/f"] == b"a" * 32768
        assert ws.provider.files_at(second)["/workspace/f"] == b"a" * 32768 + b"tail"


def test_enable_then_disable_keeps_old_heads_readable(tmp_path):
    from nontainer import workspace

    with workspace("main", store=tmp_path) as ws:
        ws.files.write("log", b"early" * 1000)
        old = ws.commit()
    with workspace("main", store=tmp_path, chunk_files_at=1024) as ws:
        assert not list(ws.provider.repo.store.keys("kvgit:chunk:"))
        ws.files.fs.write("log", b"more", mode="a")
        chunked = ws.commit()
        chunks = set(ws.provider.repo.store.keys("kvgit:chunk:"))
        assert chunks
    with Store(tmp_path) as st, st.open("main") as ws:
        ws.files.write("log", b"new" * 20000)
        ws.commit()
        st.repo.gc(min_age=0, deep=True)
        assert set(st.repo.store.keys("kvgit:chunk:")) == chunks
        assert ws.provider.files_at(old)["/workspace/log"] == b"early" * 1000
        assert (
            ws.provider.files_at(chunked)["/workspace/log"] == b"early" * 1000 + b"more"
        )
        assert ws.files.read("log") == b"new" * 20000


def test_bulk_reads_share_chunk_fetches_with_writes_disabled(tmp_path):
    class TracedMemory(Memory):
        def get_many(self, *args):
            found = super().get_many(*args)
            chunks = [key for key in found if key.startswith("kvgit:chunk:")]
            if chunks:
                reads.append(len(chunks))
            return found

    reads = []
    backend = TracedMemory()
    files = {f"/workspace/log{i}": bytes([i]) * 32768 for i in range(12)}
    with Store(tmp_path, kv=backend, chunk_files_at=32768) as store:
        with store.open("main") as ws:
            for path, value in files.items():
                ws.files.write(path, value)
            head = ws.commit()

    with Store(tmp_path, kv=backend) as store, store.open("main") as ws:
        reads.clear()
        assert ws.provider.fs.read_many(files) == files
        assert reads == [len(files)]
        reads.clear()
        historical = ws.provider.files_at(head)
        assert historical.get_many(files) == files
        assert reads == [len(files)]
