"""KvgitStoreDb: one agno db over a whole kvgit store, a branch per session.

The embedder's registry is a dict of live workspaces over one disk
store; the db routes each session call to a view over the live
workspace and lists sessions by reading branch heads.
"""

import importlib.util

import pytest

from nontainer import Store, workspace
from nontainer.errors import NotSupportedError

pytest.importorskip("agno")

from agno.agent import Agent  # noqa: E402
from agno.session import AgentSession  # noqa: E402
from test_agno_db import ScriptedModel, run_turn, write_turn  # noqa: E402

from nontainer import conversation  # noqa: E402
from nontainer.adapters.agno import WorkspaceTools  # noqa: E402
from nontainer.adapters.agno_db import (  # noqa: E402
    KvgitStoreDb,
    fork_session,
)
from nontainer.planes import (  # noqa: E402
    CONVERSATION_INDEX_KEY,
    CONVERSATION_RECORD_KEY,
)
from nontainer.planes import CONVERSATION_RUN_PREFIX as RUN_PREFIX  # noqa: E402


class Registry:
    """The embedder's half: live workspaces over one store, by session."""

    def __init__(self, store):
        self.store = store
        self.live = {}

    def open(self, session_id):
        ws = self.live.get(session_id)
        if ws is None:
            ws = self.live[session_id] = (
                self.store.open(session_id)
                if isinstance(self.store, Store)
                else workspace(session_id, store=self.store)
            )
        return ws

    def close(self):
        for ws in self.live.values():
            ws.close()
        self.live.clear()


@pytest.fixture
def registry(tmp_path):
    reg = Registry(tmp_path / "store")
    yield reg
    reg.close()


def build(registry, tmp_path, session_id, *, user_id=None):
    """A store db plus an agent on one of its sessions, wired as documented."""
    db = KvgitStoreDb(
        registry.store, open=registry.open, db_path=str(tmp_path / "agno")
    )
    ws = registry.open(session_id)
    tk = WorkspaceTools(ws, commit="turn", session_db=db)
    agent = Agent(
        model=ScriptedModel(),
        db=db,
        session_id=session_id,
        user_id=user_id,
        tools=[tk],
        post_hooks=[tk.end_turn],
        add_history_to_context=True,
        telemetry=False,
    )
    return db, ws, agent


def kv_of(ws):
    return ws._provider.kv


# -- routing -------------------------------------------------------------------


def test_turns_route_to_the_live_workspace_and_commit_once(registry, tmp_path):
    db, ws, agent = build(registry, tmp_path, "chat-1")
    before = len(list(ws.log()))

    run_turn(agent, write_turn("a.txt", "A"))

    assert len(list(ws.log())) == before + 1
    assert not ws.uncommitted
    assert ws.files.fs.read("a.txt") == b"A"
    assert len(db.get_session("chat-1").runs) == 1


def test_get_session_fetches_only_the_requested_runs(registry, tmp_path, monkeypatch):
    db, ws, agent = build(registry, tmp_path, "chat-1")
    run_turn(agent, write_turn("a.txt", "A"))
    run_turn(agent, write_turn("b.txt", "B"))
    full = db.get_session(ws.session)
    assert len(full.runs) == 2
    batches = []
    read_runs = conversation.read_runs

    def capture(kv, run_ids, index=None):
        ids = list(run_ids)
        batches.append(ids)
        return read_runs(kv, ids, index)

    monkeypatch.setattr(conversation, "read_runs", capture)
    limited = db.get_session(ws.session, runs_limit=1)
    latest = full.runs[-1].run_id
    assert [r.run_id for r in limited.runs] == [latest]
    assert batches == [[latest]]


def test_get_session_of_an_unknown_id_creates_nothing(registry, tmp_path):
    db, ws, agent = build(registry, tmp_path, "chat-1")
    assert db.get_session("never-opened") is None
    assert "never-opened" not in registry.live
    assert "never-opened" not in db._branches()


def test_the_toolkit_accepts_a_store_db_that_owns_its_workspace(registry, tmp_path):
    db = KvgitStoreDb(
        registry.store, open=registry.open, db_path=str(tmp_path / "agno")
    )
    ws = registry.open("chat-1")
    tk = WorkspaceTools(ws, commit="turn", session_db=db)
    assert tk.end_turn() is None

    stranger = workspace("chat-1", store=tmp_path / "elsewhere")
    with pytest.raises(ValueError, match="same workspace"):
        WorkspaceTools(stranger, commit="turn", session_db=db)
    stranger.close()


# -- listing -------------------------------------------------------------------


def test_a_store_db_reads_the_backend_of_the_store_it_is_handed(tmp_path):
    """Built from the embedder's Store, the db reads the repository that
    store's workspaces write through, whatever backend it is on — not
    a disk store it would find under the path."""
    from kvgit.kv.memory import Memory

    from nontainer import Store

    st = Store(tmp_path / "store", kv=Memory())
    with st.open("chat-1") as ws:
        ws.files.write("a.txt", "A")
        ws.commit()
    db = KvgitStoreDb(st, open=st.open, db_path=str(tmp_path / "agno"))
    assert db._exists("chat-1")
    assert not (tmp_path / "store" / "kvgit").exists()


def test_get_sessions_lists_every_branch_in_the_store(registry, tmp_path):
    db, ws1, agent1 = build(registry, tmp_path, "chat-1", user_id="ann")
    run_turn(agent1, write_turn("a.txt", "A"))
    _, ws2, agent2 = build(registry, tmp_path, "chat-2", user_id="bob")
    run_turn(agent2, write_turn("b.txt", "B"))

    sessions = db.get_sessions()
    assert sorted(s.session_id for s in sessions) == ["chat-1", "chat-2"]
    assert all(isinstance(s, AgentSession) and s.runs for s in sessions)

    assert [s.session_id for s in db.get_sessions(user_id="ann")] == ["chat-1"]

    rows, total = db.get_sessions(deserialize=False, limit=1, sort_by="created_at")
    assert total == 2 and len(rows) == 1
    assert rows[0]["runs"] and rows[0]["runs"][0]["run_id"]


def test_listing_reads_committed_heads_without_opening(registry, tmp_path):
    db, ws, agent = build(registry, tmp_path, "chat-1")
    run_turn(agent, write_turn("a.txt", "A"))
    registry.close()  # nothing open now

    listed = db.get_sessions()
    assert [s.session_id for s in listed] == ["chat-1"]
    assert len(listed[0].runs) == 1
    assert registry.live == {}  # listing opened no workspace


@pytest.mark.skipif(
    importlib.util.find_spec("agno.agent._default_tools") is None,
    reason="the past-sessions tool arrived after the declared agno floor",
)
def test_search_past_sessions_sees_the_other_sessions(registry, tmp_path):
    """agno's own tool, through the store: the current session is
    skipped and the others come back with previews."""
    db, ws1, agent1 = build(registry, tmp_path, "chat-1", user_id="ann")
    run_turn(agent1, write_turn("a.txt", "A"))
    _, ws2, agent2 = build(registry, tmp_path, "chat-2", user_id="ann")
    run_turn(agent2, write_turn("b.txt", "B"))

    from agno.agent._default_tools import get_search_past_sessions_function

    tool = get_search_past_sessions_function(
        agent2, user_id="ann", current_session_id="chat-2"
    )
    import json

    previews = json.loads(tool())
    assert [p["session_id"] for p in previews] == ["chat-1"]


def test_listing_ignores_a_branch_whose_record_names_another_session(
    registry, tmp_path
):
    """Only a branch whose record names IT holds a session. A branch
    carrying a record from elsewhere — copied in by hand, say — is not
    a second copy of the session that record names."""
    db, ws, agent = build(registry, tmp_path, "chat-1")
    run_turn(agent, write_turn("a.txt", "A"))
    stray = ws.fork("stray-1", inherit="fresh")
    registry.live["stray-1"] = stray
    for key in (CONVERSATION_INDEX_KEY, CONVERSATION_RECORD_KEY):
        kv_of(stray)[key] = dict(kv_of(ws)[key])
    stray.commit(info={"tool": "test"})

    rows, total = db.get_sessions(deserialize=False)
    assert total == 1 and [row["session_id"] for row in rows] == ["chat-1"]
    assert db.get_session("stray-1") is None


def test_a_full_fork_is_the_childs_own_session(registry, tmp_path):
    """The whole point of a full-inherit fork: the child is the agent
    that was there. The db reads the inherited runs for the CHILD's id
    and takes the child's next turn beside them — neither of which a
    record still naming the parent allows."""
    db, ws, agent = build(registry, tmp_path, "chat-1")
    run_turn(agent, write_turn("a.txt", "A"))
    run_turn(agent, write_turn("b.txt", "B"))
    parent_runs = [r.run_id for r in db.get_session("chat-1").runs]

    child = ws.fork("chat-1.what-if")
    registry.live["chat-1.what-if"] = child

    session = db.get_session("chat-1.what-if")
    assert session is not None
    assert [r.run_id for r in session.runs] == parent_runs
    assert session.session_data["forked_from_session_id"] == "chat-1"

    tk = WorkspaceTools(child, commit="turn", session_db=db)
    child_agent = Agent(
        model=ScriptedModel(),
        db=db,
        session_id="chat-1.what-if",
        tools=[tk],
        post_hooks=[tk.end_turn],
        add_history_to_context=True,
        telemetry=False,
    )
    run_turn(child_agent, write_turn("c.txt", "C"))

    assert len(db.get_session("chat-1.what-if").runs) == 3
    assert child.files.fs.read("c.txt") == b"C"
    assert len(db.get_session("chat-1").runs) == 2  # the parent is untouched
    rows, total = db.get_sessions(deserialize=False)
    assert total == 2
    assert {row["session_id"] for row in rows} == {"chat-1", "chat-1.what-if"}


# -- fork ----------------------------------------------------------------------


@pytest.mark.skipif(
    not hasattr(Agent, "fork_session"),
    reason="Agent.fork_session arrived after the declared agno floor",
)
def test_agno_fork_session_forks_the_files_and_copies_the_chat(registry, tmp_path):
    db, ws, agent = build(registry, tmp_path, "chat-1", user_id="ann")
    run_turn(agent, write_turn("a.txt", "A"))
    run_turn(agent, write_turn("b.txt", "B"))
    parent_ids = [r.run_id for r in db.get_session("chat-1").runs]

    child_id = agent.fork_session()

    assert child_id in db._branches()
    child = registry.open(child_id)
    assert child.files.fs.read("a.txt") == b"A" and child.files.fs.read("b.txt") == b"B"
    assert not child.uncommitted

    session = db.get_session(child_id)
    assert session.session_data["forked_from_session_id"] == "chat-1"
    assert len(session.runs) == 2
    assert [r.run_id for r in session.runs] != parent_ids  # agno's copy, re-keyed
    assert all(r.forked_from_session_id == "chat-1" for r in session.runs)
    assert len(db.get_session("chat-1").runs) == 2  # the parent is untouched

    # the fork carries on as an ordinary session
    tk = WorkspaceTools(child, commit="turn", session_db=db)
    child_agent = Agent(
        model=ScriptedModel(),
        db=db,
        session_id=child_id,
        tools=[tk],
        add_history_to_context=True,
        telemetry=False,
    )
    run_turn(child_agent, write_turn("c.txt", "C"))
    assert len(db.get_session(child_id).runs) == 3
    assert child.files.fs.read("c.txt") == b"C"


def test_the_workspace_fork_shows_its_lineage_in_the_listing(registry, tmp_path):
    db, ws, agent = build(registry, tmp_path, "chat-1")
    run_turn(agent, write_turn("a.txt", "A"))

    child = fork_session(ws, "what-if")
    registry.live["what-if"] = child

    rows, _ = db.get_sessions(deserialize=False)
    by_id = {row["session_id"]: row for row in rows}
    assert by_id["what-if"]["session_data"]["forked_from_session_id"] == "chat-1"
    assert len(by_id["what-if"]["runs"]) == 1


def test_a_new_id_without_lineage_opens_a_fresh_branch(registry, tmp_path):
    db, ws, agent = build(registry, tmp_path, "chat-1")
    db.upsert_session(AgentSession(session_id="brand-new", agent_id="a"))
    assert "brand-new" in registry.live
    assert db.get_session("brand-new") is not None
    assert kv_of(registry.open("brand-new")).get(RUN_PREFIX + "x") is None


# -- the rest of the session table --------------------------------------------


def test_delete_clears_the_conversation_and_leaves_the_branch(registry, tmp_path):
    db, ws, agent = build(registry, tmp_path, "chat-1")
    run_turn(agent, write_turn("a.txt", "A"))

    assert db.delete_session("chat-1") is True
    assert conversation.read_index(kv_of(ws)) is None
    assert ws.files.fs.read("a.txt") == b"A"
    assert "chat-1" in db._branches()
    assert db.delete_session("nope") is False

    # committed, so the listing (committed heads) and a reopen agree
    assert not ws.uncommitted
    assert db.get_sessions() == []
    registry.close()
    assert db.get_session("chat-1") is None


def test_rename_between_turns_commits_and_shows_in_the_listing(registry, tmp_path):
    db, ws, agent = build(registry, tmp_path, "chat-1")
    run_turn(agent, write_turn("a.txt", "A"))

    db.rename_session("chat-1", None, "The plan")
    assert not ws.uncommitted
    rows, _ = db.get_sessions(deserialize=False)
    assert rows[0]["session_data"]["session_name"] == "The plan"


def test_rename_mid_turn_stays_staged(registry, tmp_path):
    """A management write while a turn has staged work must not commit
    that work as if the turn were done."""
    db, ws, agent = build(registry, tmp_path, "chat-1")
    run_turn(agent, write_turn("a.txt", "A"))
    head = ws.head
    ws.files.fs.write("in-flight.txt", b"...")
    assert ws.uncommitted

    db.rename_session("chat-1", None, "Mid-turn")
    assert ws.uncommitted and ws.head == head


def test_rename_routes_to_the_branch(registry, tmp_path):
    db, ws, agent = build(registry, tmp_path, "chat-1")
    run_turn(agent, write_turn("a.txt", "A"))
    renamed = db.rename_session("chat-1", None, "The plan")
    assert renamed.session_data["session_name"] == "The plan"
    assert db.rename_session("nope", None, "x") is None


def test_team_sessions_are_refused_before_anything_opens(registry, tmp_path):
    from agno.session import TeamSession

    db = KvgitStoreDb(
        registry.store, open=registry.open, db_path=str(tmp_path / "agno")
    )
    with pytest.raises(NotSupportedError):
        db.upsert_session(TeamSession(session_id="t1", team_id="team"))
    assert registry.live == {}


# -- listing without reading everything ----------------------------------------


def count_calls(monkeypatch, module, name):
    """Wrap ``module.name`` to count its calls; returns the counter."""
    calls = []
    real = getattr(module, name)

    def counted(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, counted)
    return calls


def test_include_runs_false_lists_without_reading_a_run(
    registry, tmp_path, monkeypatch
):
    db, ws, agent = build(registry, tmp_path, "chat-1")
    run_turn(agent, write_turn("a.txt", "A"))
    reads = count_calls(monkeypatch, conversation, "read_runs")

    rows, total = db.get_sessions(deserialize=False, include_runs=False)
    assert total == 1 and rows[0]["session_id"] == "chat-1"
    assert rows[0]["runs"] is None
    [session] = db.get_sessions(include_runs=False)
    assert session.session_id == "chat-1" and not session.runs
    assert reads == []

    # the default is unchanged: the whole history
    [session] = db.get_sessions()
    assert len(session.runs) == 1


def test_the_single_branch_db_honors_include_runs(tmp_path, monkeypatch):
    from test_agno_db import build as build_one

    ws, db, _tk, agent = build_one(tmp_path)
    run_turn(agent, write_turn("a.txt", "A"))
    reads = count_calls(monkeypatch, conversation, "read_runs")

    rows, total = db.get_sessions(deserialize=False, include_runs=False)
    assert total == 1 and rows[0]["runs"] is None
    assert reads == []
    assert len(db.get_sessions()[0].runs) == 1


def test_a_warm_listing_reads_records_only_for_its_page(
    registry, tmp_path, monkeypatch
):
    """Filtering, sorting and the count read each head once; after
    that, a listing reads whole records for the page it returns and
    for the branches that moved, and nothing else — however large the
    others' histories and session data."""
    from nontainer.adapters import agno_db

    db = KvgitStoreDb(
        registry.store, open=registry.open, db_path=str(tmp_path / "agno")
    )
    big = {"session_state": {"blob": "x" * 100_000}}
    for i in range(6):
        db.upsert_session(
            AgentSession(
                session_id=f"chat-{i}",
                agent_id="a",
                created_at=1000 + i,
                session_data=dict(big),
            )
        )
        registry.open(f"chat-{i}").commit(info={"tool": "test"})
    peeks = count_calls(monkeypatch, agno_db, "_read_agno")
    runs = count_calls(monkeypatch, conversation, "read_runs")

    rows, total = db.get_sessions(deserialize=False, limit=2, include_runs=False)
    assert total == 6 and [r["session_id"] for r in rows] == ["chat-5", "chat-4"]
    assert len(peeks) == 6 + 2  # cold: every head, then the page

    peeks.clear()
    rows, total = db.get_sessions(
        deserialize=False, limit=2, page=2, include_runs=False
    )
    assert total == 6 and [r["session_id"] for r in rows] == ["chat-3", "chat-2"]
    assert len(peeks) == 2  # the page alone
    assert rows[0]["session_data"]["session_state"] == big["session_state"]

    db.rename_session("chat-0", None, "renamed")
    peeks.clear()
    runs.clear()
    rows, _ = db.get_sessions(
        deserialize=False, session_name="renamed", include_runs=False
    )
    assert [r["session_id"] for r in rows] == ["chat-0"]
    assert len(peeks) == 1 + 1  # the head that moved, then the page
    assert runs == []  # include_runs=False, and sessions with no runs


def test_equal_times_list_in_session_id_order_both_ways(registry, tmp_path):
    db = KvgitStoreDb(
        registry.store, open=registry.open, db_path=str(tmp_path / "agno")
    )
    for sid in ("c", "a", "b"):
        db.upsert_session(AgentSession(session_id=sid, agent_id="x", created_at=7))
        registry.open(sid).commit(info={"tool": "test"})

    def ids(**kwargs):
        rows, _ = db.get_sessions(deserialize=False, **kwargs)
        return [r["session_id"] for r in rows]

    assert ids() == ["a", "b", "c"]
    assert ids(sort_order="asc") == ["a", "b", "c"]
    pages = [ids(limit=1, page=p) for p in (1, 2, 3)]
    assert pages == [["a"], ["b"], ["c"]]


def test_the_listing_follows_a_checkout_and_a_deleted_branch(registry, tmp_path):
    """Rows are kept by commit, so a rewind lists what the rewound-to
    commit holds and a deleted branch lists nothing, with nothing told."""
    from nontainer import Store

    db, ws, agent = build(registry, tmp_path, "chat-1")
    run_turn(agent, write_turn("a.txt", "A"))
    db.rename_session("chat-1", None, "first")
    before = ws.provider.head
    db.rename_session("chat-1", None, "second")

    def names():
        rows, _ = db.get_sessions(deserialize=False)
        return [r["session_data"].get("session_name") for r in rows]

    assert names() == ["second"]
    ws.checkout(before)
    assert names() == ["first"]

    _, _ws2, agent2 = build(registry, tmp_path, "chat-2")
    run_turn(agent2, write_turn("b.txt", "B"))
    assert sorted(r["session_id"] for r in db.get_sessions(deserialize=False)[0]) == [
        "chat-1",
        "chat-2",
    ]
    registry.live.pop("chat-2").close()
    Store(registry.store).delete("chat-2")
    assert [r["session_id"] for r in db.get_sessions(deserialize=False)[0]] == [
        "chat-1"
    ]


def test_custom_store_discovery_and_resume(tmp_path, monkeypatch):
    from dict_provider import DictStore, DictWorkspace

    histories = {}
    reader = DictStore(histories)
    a = Registry(Store(provider=DictStore(histories)))
    b = Registry(Store(provider=reader))
    try:
        _, one, agent = build(a, tmp_path, "one", user_id="ann")
        first = run_turn(agent, write_turn("a.txt", "A"))
        _, _, other = build(a, tmp_path, "two", user_id="bob")
        run_turn(other, write_turn("b.txt", "B"))
        # A raw copy shares the parent's head and still names its conversation.
        histories["copy"] = histories["one"].copy()
        db = KvgitStoreDb(b.store, open=b.open, db_path=str(tmp_path / "reader"))
        assert db.get_session("absent") is None
        assert "absent" not in histories
        with monkeypatch.context() as m:
            # Neither the summary nor the selected page needs a filesystem.
            m.setattr(DictWorkspace, "fs", property(lambda _: pytest.fail("read fs")))
            rows, total = db.get_sessions(
                deserialize=False, include_runs=False, page=2, limit=1
            )
            assert total == 2 and len(rows) == 1 and rows[0]["runs"] is None
            [row] = db.get_sessions(user_id="ann")
            assert row.session_id == "one" and row.runs[0].run_id == first.run_id
            assert len(db.get_runs(deserialize=False)[0]) == 2
        assert not b.live
        assert all(s._closed for s in reader.snapshots)

        old = one.ref
        db, resumed, agent = build(b, tmp_path, "one", user_id="ann")
        assert db.get_run(first.run_id, deserialize=False)["session_id"] == "one"
        second = run_turn(agent, write_turn("new.txt", "new"))
        with a.store.resolve(resumed.ref) as snapshot:
            assert snapshot.files.read("new.txt") == b"new"
            assert conversation.index_of(snapshot).runs == (first.run_id, second.run_id)
        assert resumed.log(limit=1, kind="all")[0].parents == (old.commit,)
        resumed.checkout(old.commit)
        assert not resumed.files.exists("new.txt")
        assert len(db.get_session("one").runs) == 1
        assert db.delete_session("one")
        assert [s.session_id for s in db.get_sessions()] == ["two"]
        assert b.store.exists("one")
    finally:
        a.close()
        b.close()


def test_page_reads_the_filtered_commit_after_another_turn(tmp_path, monkeypatch):
    from dict_provider import DictStore

    data = {}
    a = Registry(Store(provider=DictStore(data)))
    provider = DictStore(data)
    b = Registry(Store(provider=provider))
    try:
        _, ws, agent = build(a, tmp_path, "chat")
        first = run_turn(agent, write_turn("one.txt", "one"))
        before = ws.ref
        db = KvgitStoreDb(b.store, open=b.open, db_path=str(tmp_path / "reader"))
        read_rows = db._listed_rows

        def advance_after_selection():
            selected = read_rows()
            run_turn(agent, write_turn("two.txt", "two"))
            return selected

        with monkeypatch.context() as m:
            m.setattr(db, "_listed_rows", advance_after_selection)
            [session] = db.get_sessions()
        assert ws.ref != before
        assert [r.run_id for r in session.runs] == [first.run_id]
        assert len(db.get_sessions()[0].runs) == 2
        assert all(s._closed for s in provider.snapshots)
    finally:
        a.close()
        b.close()
