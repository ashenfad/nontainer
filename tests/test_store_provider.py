"""StoreProvider needs no kvgit repository behind it."""

import pytest
from dict_provider import DictStore

from nontainer import (
    CommitNotFoundError,
    NotSupportedError,
    Ref,
    Store,
    StoreProvider,
    WorkspaceError,
    store,
)


def test_two_handles_and_frozen_history(monkeypatch):
    monkeypatch.setenv("NONTAINER_KV", "must never be opened")
    data = {}
    reader = DictStore(data)
    assert isinstance(reader, StoreProvider)
    with Store(provider=DictStore(data)) as a, store(provider=reader) as b:
        assert b.path is None and b.backend == "custom"
        assert not b.exists("s")
        with pytest.raises(WorkspaceError):
            b.open("s", create=False)
        with pytest.raises(CommitNotFoundError):
            b.resolve("s@abcdef0")
        assert data == {}

        with a.open("s", autocommit=False) as ws:
            ws.files.write("file", "one")
            ws.cache["n"] = 1
            ws.commit()
            first = ws.ref
            ws.files.write("file", "two")
            with b.open("s", create=False) as resumed:
                assert resumed.files.read("file") == b"one"
            with b.resolve(f"s@{first.commit[:7]}") as frozen:
                assert frozen.frozen and frozen.ref == first
                ws.cache["n"] = 2
                ws.commit()
                assert frozen.cache["n"] == 1
                with pytest.raises(PermissionError):
                    frozen.cache["n"] = 9
                with b.resolve(first) as previous:
                    assert previous.files.read("file") == b"one"
                with b.resolve(ws.ref) as latest:
                    assert latest.files.read("file") == b"two"
            assert all(s._closed for s in reader.snapshots)

        with a.open("a") as other:
            with pytest.raises(CommitNotFoundError):
                b.resolve(Ref(other.session, first.commit))
        assert b.sessions() == ["a", "s"] and b.exists("s")
        with b.resolve(first) as held:
            del data["s"]
            assert held.files.read("file") == b"one"
            assert not b.exists("s")


@pytest.mark.parametrize(
    "options",
    [
        {"memory": True},
        {"backend": "agentfs"},
        {"path": "other"},
        {"kv": object()},
        {"provider_factory": lambda s: None},
    ],
)
def test_one_source_of_storage(options):
    with pytest.raises(ValueError, match="provider"):
        Store(provider=DictStore({}), **options)


def test_custom_store_never_falls_back(monkeypatch):
    monkeypatch.setenv("NONTAINER_KV", "must never be opened")
    provider = DictStore({})
    with Store(provider=provider) as st:
        for op in (
            lambda: st.repo,
            lambda: st.tags,
            lambda: st.delete("s"),
            st.clean,
            lambda: st.scratch("s@abcdef0", "t"),
            lambda: st.inbox("s"),
            lambda: st.calls("s"),
            lambda: st.resolve(Ref.at_tag("tag", "abcdef0")),
            lambda: st.changes("s@abcdef0", "s@abcdef1"),
        ):
            with pytest.raises(NotSupportedError):
                op()
        assert not st.supports_schedules
        assert provider.heads() == {}


def test_invalid_snapshot_is_closed(monkeypatch):
    provider = DictStore({})
    with Store(provider=provider) as st, st.open("s") as ws:
        live = provider.open("s")
        monkeypatch.setattr(provider, "snapshot", lambda ref: live)
        with pytest.raises(WorkspaceError, match="frozen"):
            st.resolve(ws.ref)
        assert live._closed


@pytest.mark.parametrize("custom", [False, True])
def test_session_provider_contract(custom):
    from contextlib import closing
    from typing import get_type_hints

    assert get_type_hints(StoreProvider.snapshot)["ref"] is Ref
    instance = Store(provider=DictStore({})) if custom else Store(memory=True)
    with instance as st:
        backend = st.provider
        assert isinstance(backend, StoreProvider)
        with pytest.raises(WorkspaceError):
            backend.open("missing", create=False)
        assert backend.heads() == {}
        with st.open("s", autocommit=False) as ws:
            ws.files.write("input.txt", "one")
            ws.commit()
            first = ws.ref
            ws.files.write("input.txt", "two")
            ws.commit()
            assert backend.heads() == {"s": ws.head}
            with closing(backend.open("s", create=False)) as live:
                assert live.head == ws.head and not live.frozen
            with closing(backend.snapshot(first)) as frozen:
                assert frozen.frozen and frozen.head == first.commit
                assert frozen.fs.read("/workspace/input.txt") == b"one"
            if not custom:
                st.tags.add(first, "kept")
            with st.open("other"):
                with pytest.raises(CommitNotFoundError):
                    backend.snapshot(Ref("other", first.commit))


def test_legacy_factory_is_open_only():
    provider = DictStore({})
    with Store(provider_factory=provider.open) as st:
        with st.open("s"):
            pass
        with pytest.raises(NotSupportedError):
            st.open("absent", create=False)
        with pytest.raises(NotSupportedError):
            st.resolve("s@abcdef0")
        with pytest.raises(NotSupportedError):
            _ = st.provider
        assert set(provider.heads()) == {"s"}
