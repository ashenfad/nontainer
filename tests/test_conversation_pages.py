"""An opt-in ID layout. Run bodies and the public full Index stay the same."""

from dataclasses import replace

import pytest

from nontainer import HeadMoved, Store, WorkspaceError
from nontainer import conversation as cv
from nontainer.planes import (
    CONVERSATION_INDEX_KEY as HEAD,
)
from nontainer.planes import (
    CONVERSATION_PAGE_PREFIX as PAGE,
)
from nontainer.planes import (
    CONVERSATION_RUN_PREFIX as RUN,
)
from nontainer.planes import (
    LEGACY_RUN_PREFIX,
    LEGACY_SESSION_KEY,
)


def seed(kv, count, *, paged=True, harness="mine", missing=()):
    ids = tuple(f"r{i}" for i in range(count))
    index = cv.Index(harness, "s", ids)
    runs = {rid: {"run_id": rid} for rid in ids if rid not in missing}
    cv.write(kv, index, record={"agent_id": "a"}, runs=runs, paged=paged)
    return index


@pytest.mark.parametrize("n", [0, 1, 127, 128, 129, 255, 256, 257])
def test_tail_across_pages(n):
    kv = {}
    index = seed(kv, n)
    assert len(kv[HEAD]["tail"]) == n % 128
    assert cv.read_index(kv) == index
    for limit in (1, 2, 127, 128, 129, 512):
        tail = cv.read_index(kv, limit=limit)
        assert tail.runs == index.runs[-limit:]
        assert tail.partial == (n > limit)
        if tail.partial:
            with pytest.raises(ValueError, match="partial"):
                cv.write(kv, tail)
            assert cv.read_index(kv) == index


def test_missing_page_fails_loudly_and_unneeded_pages_are_not_read():
    kv = {}
    index = seed(kv, 259)
    del kv[PAGE + "0"]
    assert cv.read_index(kv, limit=10).runs == index.runs[-10:]
    with pytest.raises(ValueError, match="conversation page"):
        cv.read_index(kv)


def test_append_and_checkpoint_do_not_rewrite_sealed_pages(tmp_path, monkeypatch):
    with Store(tmp_path) as store, store.open("s") as ws:
        kv = ws.provider.kv
        index = seed(kv, 255)
        ws.commit()
        reads, writes = [], []
        get_many = type(kv).get_many
        put = type(kv).__setitem__

        def batch(self, *keys):
            reads.extend(keys)
            return get_many(self, *keys)

        def save(self, key, value):
            writes.append(key)
            return put(self, key, value)

        monkeypatch.setattr(type(kv), "get_many", batch)
        monkeypatch.setattr(type(kv), "__setitem__", save)
        first = ws.turn("new").interrupt("pause", body={"half": 1})
        assert PAGE + "0" not in reads
        assert PAGE + "0" not in writes
        assert PAGE + "1" in writes
        writes.clear()
        ws.turn("new", resume=True).complete(body={"done": 1})
        assert not any(k.startswith(PAGE) for k in writes)
        assert cv.index_of(ws).runs == (*index.runs, "new")
        assert ws.provider.key_at(first, RUN + "new") == {"half": 1}
        assert kv[RUN + "new"] == {"done": 1}


def test_migrate_fork_rewind_and_downgrade(tmp_path):
    with Store(tmp_path) as store, store.open("s") as ws:
        kv = ws.provider.kv
        index = seed(kv, 260, paged=False)
        flat = ws.commit()
        assert cv.stage_paging(ws)
        assert not cv.stage_paging(ws)
        assert ws.head == flat and ws.uncommitted
        paged = ws.commit()
        assert (
            cv.index_at(ws.provider, flat) == cv.index_at(ws.provider, paged) == index
        )
        assert ws.provider.key_at(flat, PAGE + "0") is None
        with ws.fork("child") as child:
            assert cv.index_of(child) == replace(
                index, session="child", forked_from="s"
            )
            child.turn("child-run").complete(body={})
            assert cv.index_of(child).runs[-1] == "child-run"
        assert cv.index_of(ws) == index
        with ws.fork("fresh", inherit="fresh") as child:
            assert cv.index_of(child) is None
            assert PAGE + "0" not in child.provider.kv
        assert cv.stage_paging(ws, False)
        assert not cv.stage_paging(ws, False)
        ws.commit()
        assert kv[HEAD] == index.to_dict()
        assert PAGE + "0" not in kv and PAGE + "1" not in kv
        ws.checkout(paged)
        assert cv.index_of(ws) == index
        assert ws.provider.kv[HEAD]["format"] == cv.PAGED_FORMAT
        ws.checkout(flat)
        assert cv.index_of(ws) == index
        ws.turn("later").complete(body={})
        assert ws.provider.kv[HEAD]["format"] == cv.FORMAT


def test_legacy_agno_converts_and_keeps_missing_run_ids():
    kv = {
        LEGACY_SESSION_KEY: {"run_ids": ["a", "b"], "session_id": "s", "agent_id": "a"},
        LEGACY_RUN_PREFIX + "a": {"run_id": "a"},
    }
    cv.write(kv, cv.read_index(kv), paged=True)
    assert LEGACY_SESSION_KEY not in kv and LEGACY_RUN_PREFIX + "a" not in kv
    assert cv.read_index(kv) == cv.Index("agno", "s", ("a", "b"))
    assert cv.read_record(kv)["agent_id"] == "a"
    assert cv.read_runs(kv, ["a", "b"]) == {"a": {"run_id": "a"}}


def test_a_missing_body_can_land_later_without_duplicating_its_id(tmp_path):
    with Store(tmp_path) as store, store.open("s") as ws:
        index = seed(ws.provider.kv, 130, missing={"r0"})
        ws.commit()
        ws.turn("r0").complete(body={"new": 1})
        assert cv.index_of(ws) == index
        assert ws.provider.kv[RUN + "r0"] == {"new": 1}


def test_failed_migration_leaves_the_flat_index_intact():
    class Full(dict):
        def __setitem__(self, key, value):
            if key == HEAD:
                raise OSError("full")
            super().__setitem__(key, value)

    kv = {}
    index = seed(kv, 261, paged=False)
    broken = Full(kv)
    with pytest.raises(OSError, match="full"):
        cv.write(broken, index, paged=True)
    assert broken == kv


def test_agno_tail_with_gaps_and_deletion_across_page_boundary(tmp_path):
    pytest.importorskip("agno")
    from nontainer.adapters.agno_db import KvgitSessionDb

    with Store(tmp_path) as store, store.open("s") as ws:
        kv = ws.provider.kv
        index = seed(kv, 257, harness="agno", missing={"r256"})
        before = ws.commit()
        db = KvgitSessionDb(ws, db_path=str(tmp_path / "agno"))
        data = db.get_session("s", deserialize=False, runs_limit=3)
        assert [r["run_id"] for r in data["runs"]] == ["r253", "r254", "r255"]
        db.delete_runs(["r0", "r128"])
        after = cv.index_of(ws)
        assert after.runs == tuple(r for r in index.runs if r not in ("r0", "r128"))
        assert PAGE + "1" not in kv and RUN + "r0" not in kv and RUN + "r128" not in kv
        assert cv.index_at(ws.provider, before) == index
        assert cv.clear(kv)
        assert PAGE + "0" not in kv


def test_agno_limited_writeback_and_checkpoint(tmp_path):
    pytest.importorskip("agno")
    from agno.run.agent import RunOutput
    from agno.session import AgentSession

    from nontainer.adapters.agno_db import KvgitSessionDb

    with Store(tmp_path) as store, store.open("s") as ws:
        kv = ws.provider.kv
        db = KvgitSessionDb(ws, db_path=str(tmp_path / "agno"))
        db.seed(
            AgentSession(
                session_id="s",
                agent_id="a",
                runs=[
                    RunOutput(run_id=f"r{i}", session_id="s", agent_id="a")
                    for i in range(129)
                ],
            )
        )
        cv.write(kv, cv.index_of(ws), paged=True)
        ws.commit()
        limited = db.get_session("s", runs_limit=2, deserialize=False)
        assert [r["run_id"] for r in limited["runs"]] == ["r127", "r128"]
        latest = dict(limited["runs"][-1], run_id="r129")
        limited["runs"].append(latest)
        db.upsert_session(AgentSession.from_dict(limited))
        db.upsert_run(dict(latest, content="finished"), session_id="s")
        assert kv[RUN + "r129"]["content"] == "finished"
        assert cv.index_of(ws).runs == tuple(f"r{i}" for i in range(130))
        assert kv[HEAD]["format"] == cv.PAGED_FORMAT


def test_unknown_format_is_not_silently_overwritten():
    kv = {HEAD: {"format": 999}}
    with pytest.raises(ValueError):
        cv.read_index(kv)
    with pytest.raises(ValueError):
        cv.write(kv, cv.Index("mine", "s"), runs={"r": 1})
    assert kv == {HEAD: {"format": 999}}


def test_new_paged_conversation_and_discard(tmp_path):
    with Store(tmp_path) as store, store.open("s") as ws:
        with pytest.raises(ValueError, match="harness"):
            cv.stage_paging(ws)
        assert not cv.stage_paging(ws, False)
        assert cv.stage_paging(ws, harness="mine")
        with pytest.raises(ValueError, match="mine"):
            cv.stage_paging(ws, harness="other")
        ws.discard()
        assert cv.index_of(ws) is None
        cv.stage_paging(ws, harness="mine")
        ws.turn("one").complete(body={"one": 1})
        assert cv.index_of(ws) == cv.Index("mine", "s", ("one",))
        assert ws.provider.kv[HEAD]["format"] == cv.PAGED_FORMAT


def test_page_keys_do_not_merge_from_a_delegate(tmp_path):
    with Store(tmp_path) as store, store.open("s") as ws:
        original = seed(ws.provider.kv, 127)
        ws.commit()
        with ws.fork("child") as child:
            child.files.write("result", "done")
            child.turn("child-run").complete(body={})
            assert PAGE + "0" in child.provider.kv
        ws.index.merge("child")
        assert ws.files.read("result") == b"done"
        assert cv.index_of(ws) == original
        assert PAGE + "0" not in ws.provider.kv
        assert RUN + "child-run" not in ws.provider.kv


def test_history_and_legacy_migration_survive_gc(tmp_path):
    with Store(tmp_path) as store, store.open("s") as ws:
        kv = ws.provider.kv
        ids = [str(i) for i in range(130)]
        kv[LEGACY_SESSION_KEY] = {"session_id": "s", "run_ids": ids}
        for rid in ids:
            kv[LEGACY_RUN_PREFIX + rid] = {"id": rid}
        old = ws.commit()
        cv.stage_paging(ws)
        paged = ws.commit()
        assert LEGACY_SESSION_KEY not in kv
        cv.stage_paging(ws, False)
        flat = ws.commit()
        store.repo.gc(min_age=0, deep=True)
    with Store(tmp_path) as store:
        for head in (old, paged, flat):
            snap = store.repo.snapshot(commit=head)
            assert cv.read_index(snap).runs == tuple(ids)
            assert cv.read_runs(snap, ["1"]) == {"1": {"id": "1"}}
            assert (PAGE + "0" in snap) == (head == paged)


def test_concurrent_rollover_requires_an_explicit_retry(tmp_path):
    with Store(tmp_path) as store, store.open("s") as ws:
        index = seed(ws.provider.kv, 127)
        ws.commit()
        with store.open("s", autocommit=False) as peer:
            ws.turn("winner").complete(body={})
            with pytest.raises(HeadMoved):
                peer.turn("other").complete(body={})
            assert peer.uncommitted
            assert cv.index_of(ws).runs == (*index.runs, "winner")
            peer.discard()
            peer.refresh()
            peer.turn("other").complete(body={})
            assert cv.index_of(peer).runs == (*index.runs, "winner", "other")


def test_keyed_commit_cannot_split_or_rebase_a_staged_migration(tmp_path):
    with Store(tmp_path) as store, store.open("s", autocommit=False) as ws:
        seed(ws.provider.kv, 128, paged=False)
        ws.commit()
        cv.stage_paging(ws)
        with pytest.raises(WorkspaceError, match="part"):
            ws.provider.commit_keys(keys=[HEAD])
        ws.files.write("local", "text")
        with store.open("s") as peer:
            peer.turn("other").complete(body={})
        with pytest.raises(WorkspaceError, match="concurrent"):
            ws.provider.commit_keys(keys=["/workspace/local"])
        with pytest.raises(HeadMoved):
            ws.commit()
        ws.discard()
        ws.refresh()
        assert cv.index_of(ws).runs[-1] == "other"


def test_agno_suffix_write_avoids_earlier_pages_and_rejects_stale_input(
    tmp_path, monkeypatch
):
    pytest.importorskip("agno")
    from agno.run.agent import RunOutput
    from agno.session import AgentSession

    from nontainer import NotSupportedError
    from nontainer.adapters.agno_db import KvgitSessionDb

    def run(rid):
        return RunOutput(run_id=rid, session_id="s", agent_id="a")

    with Store(tmp_path) as store, store.open("s") as ws:
        kv = ws.provider.kv
        index = seed(kv, 260, harness="agno")
        ws.commit()
        db = KvgitSessionDb(ws, db_path=str(tmp_path / "agno"))
        reads = []
        original = type(kv).get_many

        def batch(self, *keys):
            reads.extend(keys)
            return original(self, *keys)

        monkeypatch.setattr(type(kv), "get_many", batch)
        db.upsert_session(
            AgentSession(session_id="s", agent_id="a", runs=[run("r259"), run("new")])
        )
        assert not any(k.startswith(PAGE) for k in reads)
        with pytest.raises(NotSupportedError, match="does not lead"):
            db.upsert_session(
                AgentSession(session_id="s", agent_id="a", runs=[run("r0")])
            )
        assert cv.index_of(ws).runs == (*index.runs, "new")


def test_failed_rollover_restores_body_record_and_page(tmp_path, monkeypatch):
    with Store(tmp_path) as store, store.open("s") as ws:
        kv = ws.provider.kv
        index = seed(kv, 127)
        ws.commit()
        original = type(kv).__setitem__

        def fail(self, key, value):
            if key == HEAD:
                raise OSError("full")
            original(self, key, value)

        monkeypatch.setattr(type(kv), "__setitem__", fail)
        with pytest.raises(OSError, match="full"):
            ws.turn("new").complete(body={"changed": 1}, record={"changed": 1})
        assert cv.index_of(ws) == index
        assert cv.read_record(kv) == {"agent_id": "a"}
        assert RUN + "new" not in kv and PAGE + "0" not in kv


def test_middle_deletion_and_resumed_body_preserve_order_across_pages(tmp_path):
    with Store(tmp_path) as store, store.open("s") as ws:
        kv = ws.provider.kv
        index = seed(kv, 385)
        ws.commit()
        ws.turn("r7", resume=True).complete(body={"updated": 1})
        assert cv.index_of(ws) == index
        assert kv[RUN + "r7"] == {"updated": 1}
        kept = index.runs[:150] + index.runs[310:]
        cv.write(kv, replace(index, runs=kept), drop=index.runs[150:310])
        ws.commit()
        assert cv.index_of(ws).runs == kept
        assert PAGE + "1" not in kv and PAGE + "2" not in kv
        assert RUN + "r309" not in kv and RUN + "r310" in kv
        assert cv.read_index(kv, limit=100).runs == kept[-100:]
