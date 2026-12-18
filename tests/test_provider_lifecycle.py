import pytest
from provider_backend import Backend, Data

from nontainer import NotSupportedError, Ref, Store, WorkspaceError


def test_tags_snapshots_and_same_commit_replacement():
    shared = Data()
    with Store(provider=Backend(shared)) as a, Store(provider=Backend(shared)) as b:
        with a.open("s", autocommit=False, ignore=["tmp"]) as ws:
            ws.files.write("saved", "before")
            base = a.tags.add(ws, "release", info={"why": "keep"})
            first = ws.ref
        assert b.tags.list() == {"release": base}
        assert b.tags.info("release").info["why"] == "keep"
        with b.resolve(first) as held:
            with a.open("s", create=False) as live:
                live.files.write("saved", "later")
            a.delete("s")
            b.clean(min_age=0)
            assert not a.sessions()
            assert held.files.read("saved") == b"before"
            with b.tags.at("release") as snap:
                assert snap.ref == Ref.at_tag("release", base)
                assert list(snap.ignore) == ["tmp"]
                assert snap.files.read("saved") == b"before"
            with a.scratch(snap.ref, "s") as scratch:
                old = scratch.generation
                assert scratch.head == base
            with b.open("s", create=False) as other:
                assert other.generation == old
            assert a.delete("s", expect_generation=old, expect_head=base)
            with b.scratch(snap.ref, "s", autocommit=False) as replacement:
                assert replacement.generation != old and replacement.head == base
                assert not a.delete("s", expect_generation=old, expect_head=base)
                replacement.files.write("result", "ok")
                replacement.commit()
                assert replacement.log(kind="all")[0].parents == (base,)
                assert not a.delete(
                    "s", expect_generation=replacement.generation, expect_head=base
                )
                assert a.exists("s")
            b.tags.delete("release")
            a.tags.add(replacement.ref, "release")
            with pytest.raises(WorkspaceError):
                b.resolve(snap.ref)
            assert held.files.read("saved") == b"before"


def test_failed_scratch_and_conditional_refusal():
    with Store(provider=Backend(Data())) as st, st.open("source") as ws:
        with pytest.raises(ValueError, match="root"):
            st.scratch(ws.ref, "child", root="/missing")
        assert st.sessions() == ["source"]
        with st.scratch(ws.ref, "child"):
            with pytest.raises(WorkspaceError):
                st.scratch(ws.ref, "child")
        with pytest.raises(ValueError):
            st.delete(["source", "child"], expect_generation=ws.generation)
    with Store(memory=True) as st, st.open("s") as ws:
        with pytest.raises(NotSupportedError):
            st.delete("s", expect_generation="old")
        assert st.exists("s")
