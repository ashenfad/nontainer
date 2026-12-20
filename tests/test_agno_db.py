"""KvgitSessionDb: the conversation stored in the workspace branch.

Driven by a real agno ``Agent`` over a scripted model — the run loop,
the toolkit, the workspace and the sandbox all execute; only the LLM is
faked, so no key and no network.
"""

import copy
import inspect
import json
from typing import Any, AsyncIterator, Iterator, List

import pytest

from nontainer import Workspace
from nontainer.errors import NotSupportedError, WorkspaceError
from nontainer.providers import KvgitProvider

pytest.importorskip("agno")

from agno.agent import Agent  # noqa: E402
from agno.models.base import Model  # noqa: E402
from agno.models.message import Message  # noqa: E402
from agno.models.response import ModelResponse  # noqa: E402
from agno.session import AgentSession  # noqa: E402

from nontainer import conversation  # noqa: E402
from nontainer.adapters.agno import WorkspaceTools  # noqa: E402
from nontainer.adapters.agno_db import (  # noqa: E402
    KvgitSessionDb,
    fork_session,
)
from nontainer.planes import (  # noqa: E402
    CONVERSATION_INDEX_KEY,
    CONVERSATION_PREFIX,
    CONVERSATION_RECORD_KEY,
    LEGACY_CONVERSATION_PREFIX,
)
from nontainer.planes import CONVERSATION_RUN_PREFIX as RUN_PREFIX  # noqa: E402


class ScriptedModel(Model):
    """Canned responses, consumed in order.

    A step is either a string (the assistant's reply, ending the turn)
    or a ``(tool_name, args)`` pair (one tool call, after which the run
    loop re-invokes). An exhausted script answers "done", so a turn
    always terminates.
    """

    def __init__(self, script: List[Any] | None = None) -> None:
        super().__init__(id="scripted", name="Scripted", provider="scripted")
        self.script = list(script or [])
        self.seen: List[Message] = []

    def _next(self) -> ModelResponse:
        step = self.script.pop(0) if self.script else "done"
        response = ModelResponse(role="assistant")
        if isinstance(step, str):
            response.content = step
        else:
            name, args = step
            response.tool_calls = [
                {
                    "id": f"call_{name}_{len(self.script)}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ]
        return response

    def invoke(self, messages: List[Message], **kwargs: Any) -> ModelResponse:
        self.seen = list(messages)
        return self._next()

    async def ainvoke(self, messages: List[Message], **kwargs: Any) -> ModelResponse:
        return self._next()

    def invoke_stream(
        self, messages: List[Message], **kwargs: Any
    ) -> Iterator[ModelResponse]:
        yield self._next()

    async def ainvoke_stream(
        self, messages: List[Message], **kwargs: Any
    ) -> AsyncIterator[ModelResponse]:
        yield self._next()

    def _parse_provider_response(self, response: Any, **kwargs: Any) -> ModelResponse:
        return response

    def _parse_provider_response_delta(self, response: Any) -> ModelResponse:
        return response


def write_turn(path: str, content: str) -> list:
    """A turn that writes one file and then replies."""
    return [("file_write", {"path": path, "content": content}), f"wrote {path}"]


def make_ws(session: str = "chat") -> Workspace:
    return Workspace(KvgitProvider.open(None, session=session))


def build(tmp_path, *, commit: str = "turn", session: str = "chat"):
    """Workspace + session db + toolkit + agent, wired as documented."""
    ws = make_ws(session)
    db = KvgitSessionDb(ws, db_path=str(tmp_path / "agno"))
    tk = WorkspaceTools(ws, commit=commit, session_db=db)
    agent = Agent(
        model=ScriptedModel(),
        db=db,
        session_id=ws.session,
        tools=[tk],
        post_hooks=[tk.end_turn],
        # the point of storing the conversation in the branch is that the
        # model sees the branch's history, so put it in the context
        add_history_to_context=True,
        telemetry=False,
    )
    return ws, db, tk, agent


def run_turn(agent, script, message="go"):
    agent.model.script = list(script)
    return agent.run(message)


def kv_of(ws) -> Any:
    return ws._provider.kv


def index_of(ws) -> Any:
    return conversation.read_index(kv_of(ws))


def stored_conversation(ws) -> tuple:
    return (
        kv_of(ws).get(CONVERSATION_INDEX_KEY),
        kv_of(ws).get(CONVERSATION_RECORD_KEY),
    )


def run_keys(ws) -> list:
    return sorted(k for k in kv_of(ws).keys() if k.startswith(RUN_PREFIX))


# -- the commit trigger --------------------------------------------------------


def test_a_turn_is_one_commit_holding_files_and_conversation(tmp_path):
    ws, db, tk, agent = build(tmp_path)
    before = len(list(ws.log()))

    out = run_turn(agent, write_turn("a.txt", "A"))

    entries = list(ws.log())
    assert len(entries) == before + 1
    # the commit names the run it carried, and how that run ended
    assert entries[0].info == {"tool": "turn", "runs": {out.run_id: "COMPLETED"}}
    assert not ws.uncommitted  # the turn is fully committed, nothing left staged
    assert ws.files.fs.read("a.txt") == b"A"
    assert len(run_keys(ws)) == 1

    session = db.get_session(ws.session)
    assert len(session.runs) == 1

    # second turn: one more commit, one more run key
    run_turn(agent, write_turn("b.txt", "B"))
    assert len(list(ws.log())) == before + 2
    assert len(run_keys(ws)) == 2
    assert len(db.get_session(ws.session).runs) == 2
    ws.close()


def test_the_turn_commit_carries_the_run_key(tmp_path):
    """Files and conversation are in the SAME commit: rolling the turn
    back must lose both."""
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, write_turn("a.txt", "A"))
    head = ws.head

    run_turn(agent, write_turn("b.txt", "B"))
    assert len(run_keys(ws)) == 2

    ws.checkout(head)
    assert not ws.files.fs.exists("b.txt")
    assert len(run_keys(ws)) == 1
    assert len(db.get_session(ws.session).runs) == 1
    ws.close()


def test_the_turn_commit_leaves_an_agents_composition_alone(tmp_path):
    """The turn commit is the framework's own durability point: it
    commits the conversation the db just wrote, and everything else
    uncommitted with it. That costs the agent nothing — ws-git measures
    against the agent's own last commit — so an agent that composed
    across the turn boundary finds its index exactly as it left it."""
    ws, db, tk, agent = build(tmp_path)
    ws.files.fs.write("/workspace/staged.txt", b"staged")
    ws.files.fs.write("/workspace/loose.txt", b"work in progress")
    ws.index.stage(["/workspace/staged.txt"])
    before = ws.index.status()
    marks = len(list(ws.log()))

    out = run_turn(agent, ["thinking out loud"])

    entries = list(ws.log())
    assert len(entries) == marks + 1
    assert entries[0].info == {"tool": "turn", "runs": {out.run_id: "COMPLETED"}}
    # the conversation landed — the bug was that it did not
    assert len(run_keys(ws)) == 1
    assert len(db.get_session(ws.session).runs) == 1
    head = ws._provider.repo.snapshot(commit=ws.head)
    assert head.get(CONVERSATION_INDEX_KEY) is not None

    # the composition is untouched, and the agent's files are durable
    # rather than being withheld from the store
    assert ws.index.status() == before
    assert not ws.uncommitted
    assert head.get(ws._provider.fs._encode_path("/workspace/staged.txt"))
    assert head.get(ws._provider.fs._encode_path("/workspace/loose.txt"))

    # and the agent's own commit still lands what it composed, and only that
    commit = ws.index.commit("mine")
    tree = ws._provider.files_at(commit)
    assert tree["/workspace/staged.txt"] == b"staged"
    assert "/workspace/loose.txt" not in tree
    assert ws.index.status().staged == ()
    assert ws.index.status().unstaged == ("/workspace/loose.txt",)
    ws.close()


def test_end_turn_stands_down_when_a_session_db_is_wired(tmp_path):
    ws = make_ws()
    db = KvgitSessionDb(ws, db_path=str(tmp_path / "agno"))
    tk = WorkspaceTools(ws, commit="turn", session_db=db)

    tk.functions["file_write"].entrypoint(path="a.txt", content="A")
    assert ws.uncommitted
    assert tk.end_turn() is None  # the db owns the commit
    assert ws.uncommitted  # ... and it has not happened yet
    ws.close()


def test_session_db_must_be_over_the_same_workspace(tmp_path):
    ws = make_ws("chat")
    other = make_ws("other")
    db = KvgitSessionDb(other, db_path=str(tmp_path / "agno"))
    with pytest.raises(ValueError, match="same workspace"):
        WorkspaceTools(ws, commit="turn", session_db=db)
    ws.close()
    other.close()


def test_a_read_leaves_the_stored_run_as_it_was(tmp_path):
    """agno's from_dict rewrites the dicts it is handed in place; the
    db hands it copies, so reading a session cannot turn what the
    branch stores into agno objects."""
    ws, db, tk, agent = build(tmp_path)
    out = run_turn(agent, write_turn("a.txt", "A"))
    stored = kv_of(ws)[RUN_PREFIX + out.run_id]
    before = copy.deepcopy(stored)

    db.get_session(ws.session)

    assert kv_of(ws)[RUN_PREFIX + out.run_id] == before


def test_later_turns_leave_an_earlier_run_where_it_was(tmp_path):
    """agno writes a session back with its earlier runs; one it hands
    back unchanged is not stored again, so every later commit shares
    it rather than holding a copy of its own."""
    ws, db, tk, agent = build(tmp_path)
    first = run_turn(agent, write_turn("a.txt", "A"))
    stored = copy.deepcopy(kv_of(ws)[RUN_PREFIX + first.run_id])

    run_turn(agent, write_turn("b.txt", "B"))
    run_turn(agent, write_turn("c.txt", "C"))

    assert kv_of(ws)[RUN_PREFIX + first.run_id] == stored


def test_each_turn_commit_names_only_the_run_it_carried(tmp_path):
    """agno writes the session back with its earlier runs; the stamp
    names what that write changed, so a second turn's commit carries
    the second run and not the first."""
    ws, db, tk, agent = build(tmp_path)
    first = run_turn(agent, write_turn("a.txt", "A"))
    second = run_turn(agent, write_turn("b.txt", "B"))

    turns = [e for e in ws.log() if e.info.get("tool") == "turn"]
    assert [e.info["runs"] for e in turns[:2]] == [
        {second.run_id: "COMPLETED"},
        {first.run_id: "COMPLETED"},
    ]


def test_a_checkpointed_run_is_stamped_running_then_finished(tmp_path):
    """agno can persist a run before it ends; the commit that carries
    that checkpoint says so, and the one that lands the finished run
    names the same run again."""
    if "checkpoint" not in inspect.signature(Agent.__init__).parameters:
        pytest.skip("this agno has no checkpointing (agno 2.x)")
    ws, db, tk, agent = build(tmp_path)
    agent.checkpoint = "tool-batch"
    out = run_turn(agent, write_turn("a.txt", "A"))

    stamps = [e.info["runs"] for e in ws.log() if e.info.get("tool") == "turn"]
    assert stamps[0] == {out.run_id: "COMPLETED"}
    assert {out.run_id: "RUNNING"} in stamps[1:]


def test_per_call_mode_commits_its_trailing_write(tmp_path):
    """Every mutating call commits; the db's own write closes the turn,
    so the head at the next user message includes the conversation."""
    ws, db, tk, agent = build(tmp_path, commit="call")
    before = len(list(ws.log()))

    out = run_turn(agent, write_turn("a.txt", "A"))

    entries = list(ws.log())
    assert len(entries) == before + 2  # the file_write call, then the turn
    assert entries[0].info == {"tool": "turn", "runs": {out.run_id: "COMPLETED"}}
    assert entries[1].info["tool"] == "file_write"
    assert not ws.uncommitted
    assert len(db.get_session(ws.session).runs) == 1
    ws.close()


def test_a_session_write_with_no_run_does_not_commit(tmp_path):
    """agno creating the record before the first run stages, it does not
    commit; the write rides into the turn's commit."""
    ws = make_ws()
    db = KvgitSessionDb(ws, db_path=str(tmp_path / "agno"))
    before = len(list(ws.log()))

    db.upsert_session(AgentSession(session_id=ws.session, agent_id="a"))

    assert len(list(ws.log())) == before
    assert ws.uncommitted
    assert db.get_session(ws.session) is not None
    ws.close()


# -- rewind --------------------------------------------------------------------


def test_restore_rewinds_the_conversation_with_the_files(tmp_path):
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, write_turn("a.txt", "A"), message="first")
    head = ws.head
    kept = db.get_session(ws.session).runs[-1].run_id
    run_turn(agent, write_turn("b.txt", "B"), message="second")
    rewound = db.get_session(ws.session).runs[-1].run_id

    ws.checkout(head)
    run_turn(agent, write_turn("c.txt", "C"), message="third")

    run_ids = [r.run_id for r in db.get_session(ws.session).runs]
    assert len(run_ids) == 2
    assert run_ids[0] == kept
    assert rewound not in run_ids

    # what the model was shown on the third turn: no rewound turn in it
    said = [str(m.content) for m in agent.model.seen if m.role == "user"]
    assert "first" in said and "third" in said
    assert "second" not in said
    assert ws.files.fs.exists("a.txt") and ws.files.fs.exists("c.txt")
    assert not ws.files.fs.exists("b.txt")
    ws.close()


def test_a_stale_session_is_refused_and_writes_nothing(tmp_path):
    """The cache_session=True shape: restore, then a run written from a
    session object that still holds the rewound turn."""
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, write_turn("a.txt", "A"))
    head = ws.head
    run_turn(agent, write_turn("b.txt", "B"))

    stale = db.get_session(ws.session, deserialize=False)
    assert len(stale["runs"]) == 2
    ws.checkout(head)
    before = stored_conversation(ws)

    # the stale object appends a third run to its two
    third = dict(stale["runs"][-1])
    third["run_id"] = "run-from-the-future"
    stale["runs"] = [*stale["runs"], third]

    with pytest.raises(NotSupportedError, match="cache_session"):
        db.upsert_session(AgentSession.from_dict(stale))

    assert stored_conversation(ws) == before
    assert RUN_PREFIX + "run-from-the-future" not in kv_of(ws)
    assert len(db.get_session(ws.session).runs) == 1
    ws.close()


@pytest.mark.parametrize("limit", [None, 0, -1, -3, 1, 2, 3, 8])
def test_run_limit_slices_the_present_runs_in_order(tmp_path, limit):
    ws = make_ws()
    try:
        db = KvgitSessionDb(ws, db_path=str(tmp_path / "agno"))
        ids = ("a", "b", "missing", "c", "also-missing")
        runs = [{"run_id": rid} for rid in ("a", "b", "c")]
        conversation.write(
            kv_of(ws),
            conversation.Index(harness="agno", session=ws.session, runs=ids),
            runs={run["run_id"]: run for run in runs},
        )
        data = db.get_session(ws.session, deserialize=False, runs_limit=limit)
        expected = runs if limit is None else runs[-limit:]
        assert data["runs"] == (expected or None)
    finally:
        ws.close()


def test_a_limited_read_written_back_keeps_the_full_history(tmp_path):
    """agno 3.x reads the session with a run limit. The write after the
    turn then carries only the most recent runs plus the new one, and
    the branch must keep everything it held before."""
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, write_turn("a.txt", "A"))
    run_turn(agent, write_turn("b.txt", "B"))
    full = [r["run_id"] for r in db.get_session(ws.session, deserialize=False)["runs"]]
    assert len(full) == 2

    limited = db.get_session(ws.session, deserialize=False, runs_limit=1)
    assert [r["run_id"] for r in limited["runs"]] == full[-1:]

    head = ws.head
    third = dict(limited["runs"][-1])
    third["run_id"] = "run-3"
    limited["runs"] = [*limited["runs"], third]
    db.upsert_session(AgentSession.from_dict(limited))

    assert list(index_of(ws).runs) == [*full, "run-3"]
    assert len(db.get_session(ws.session).runs) == 3
    assert ws.head != head and not ws.uncommitted  # the turn committed
    ws.close()


def test_a_limited_stale_read_is_still_refused(tmp_path):
    """A run limit does not weaken the guard: after a restore, a limited
    view that still holds the rewound run is not a tail of the branch."""
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, write_turn("a.txt", "A"))
    head = ws.head
    run_turn(agent, write_turn("b.txt", "B"))
    stale = db.get_session(ws.session, deserialize=False, runs_limit=1)
    ws.checkout(head)

    third = dict(stale["runs"][-1])
    third["run_id"] = "run-from-the-future"
    stale["runs"] = [*stale["runs"], third]
    with pytest.raises(NotSupportedError, match="cache_session"):
        db.upsert_session(AgentSession.from_dict(stale))
    assert len(db.get_session(ws.session).runs) == 1
    ws.close()


# -- one session per workspace -------------------------------------------------


def test_a_foreign_session_id_is_refused(tmp_path):
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, ["hello"])

    with pytest.raises(NotSupportedError, match="fork_session"):
        db.upsert_session(AgentSession(session_id="somewhere-else", agent_id="a"))
    assert index_of(ws).session == ws.session
    ws.close()


@pytest.mark.skipif(
    not hasattr(Agent, "fork_session"),
    reason="Agent.fork_session arrived after the declared agno floor",
)
def test_agno_fork_session_cannot_write_a_second_session(tmp_path):
    """agno's own fork deep-copies the runs into a new session id
    through the SAME db, which assumes one db holding many sessions.
    The single-session guard refuses the write.

    agno logs and swallows exceptions from upsert_session, so the raise
    does not reach the caller — what the caller sees is that nothing
    was written."""
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, write_turn("a.txt", "A"))

    agent.fork_session()

    assert index_of(ws).session == ws.session
    assert len(run_keys(ws)) == 1
    ws.close()


def test_team_sessions_are_not_supported(tmp_path):
    from agno.session import TeamSession

    ws = make_ws()
    db = KvgitSessionDb(ws, db_path=str(tmp_path / "agno"))
    with pytest.raises(NotSupportedError, match="TeamSession"):
        db.upsert_session(TeamSession(session_id=ws.session, team_id="t"))
    assert index_of(ws) is None
    ws.close()


def test_a_run_without_a_run_id_is_refused(tmp_path):
    ws = make_ws()
    db = KvgitSessionDb(ws, db_path=str(tmp_path / "agno"))
    session = AgentSession.from_dict(
        {
            "session_id": ws.session,
            "agent_id": "a",
            "runs": [{"agent_id": "a", "run_id": None}],
        }
    )
    session.runs[0].run_id = None
    with pytest.raises(WorkspaceError, match="run_id"):
        db.upsert_session(session)
    ws.close()


# -- fork ----------------------------------------------------------------------


def test_fork_session_inherits_the_conversation(tmp_path):
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, write_turn("a.txt", "A"))
    run_turn(agent, write_turn("b.txt", "B"))
    parent_runs = [r.run_id for r in db.get_session(ws.session).runs]

    child = fork_session(ws, "what-if", conversation="inherit")
    child_db = KvgitSessionDb(child, db_path=str(tmp_path / "agno"))

    assert not child.uncommitted  # the rewrite is committed: the head is consistent
    session = child_db.get_session("what-if")
    assert session is not None
    assert [r.run_id for r in session.runs] == parent_runs
    assert index_of(child).forked_from == ws.session
    assert session.session_data["forked_from_session_id"] == ws.session
    assert child.files.fs.read("a.txt") == b"A" and child.files.fs.read("b.txt") == b"B"
    # the parent is untouched
    assert index_of(ws).session == ws.session
    child.close()
    ws.close()


def test_fork_session_fresh_keeps_the_files_and_drops_the_chat(tmp_path):
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, write_turn("a.txt", "A"))

    child = fork_session(ws, "clean-slate", conversation="fresh")
    child_db = KvgitSessionDb(child, db_path=str(tmp_path / "agno"))

    session = child_db.get_session("clean-slate")
    assert session.runs == []
    assert run_keys(child) == []
    assert child.files.fs.read("a.txt") == b"A"
    assert len(db.get_session(ws.session).runs) == 1  # parent keeps its chat
    child.close()
    ws.close()


def test_the_fork_marker_survives_the_next_turn(tmp_path):
    """The lineage lives in session_data, which agno round-trips, so the
    first upsert after a fork carries it rather than erasing it."""
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, write_turn("a.txt", "A"))
    child = fork_session(ws, "branch-b")

    child_db = KvgitSessionDb(child, db_path=str(tmp_path / "agno"))
    child_tk = WorkspaceTools(child, commit="turn", session_db=child_db)
    child_agent = Agent(
        model=ScriptedModel(),
        db=child_db,
        session_id="branch-b",
        tools=[child_tk],
        post_hooks=[child_tk.end_turn],
        add_history_to_context=True,
        telemetry=False,
    )
    run_turn(child_agent, write_turn("c.txt", "C"))

    record = index_of(child)
    assert record.forked_from == ws.session
    assert record.session == "branch-b"
    assert len(child_db.get_session("branch-b").runs) == 2
    child.close()
    ws.close()


def test_rewind_then_fork_branches_from_the_commit(tmp_path):
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, write_turn("a.txt", "A"))
    head = ws.head
    run_turn(agent, write_turn("b.txt", "B"))

    ws.checkout(head)
    child = fork_session(ws, "from-the-past")
    child_db = KvgitSessionDb(child, db_path=str(tmp_path / "agno"))

    assert len(child_db.get_session("from-the-past").runs) == 1
    assert not child.files.fs.exists("b.txt")
    child.close()
    ws.close()


def test_a_fork_rewinds_into_a_turn_it_inherited(tmp_path):
    """Truncating a fork's conversation to before it was forked: the
    checkout restores the parent's turn, and the session stays the
    fork's, so the db finds it and its next turn writes."""
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, write_turn("a.txt", "A"))
    before = ws.head
    run_turn(agent, write_turn("b.txt", "B"))
    child = fork_session(ws, "branch-b")

    child.checkout(before)
    child_db = KvgitSessionDb(child, db_path=str(tmp_path / "agno"))
    assert len(child_db.get_session("branch-b").runs) == 1
    child_tk = WorkspaceTools(child, commit="turn", session_db=child_db)
    child_agent = Agent(
        model=ScriptedModel(),
        db=child_db,
        session_id="branch-b",
        tools=[child_tk],
        post_hooks=[child_tk.end_turn],
        add_history_to_context=True,
        telemetry=False,
    )
    run_turn(child_agent, write_turn("c.txt", "C"))

    record = index_of(child)
    assert record.session == "branch-b"
    assert record.forked_from == ws.session
    assert len(child_db.get_session("branch-b").runs) == 2
    child.close()
    ws.close()


def test_fork_session_rejects_an_unknown_conversation_mode(tmp_path):
    ws = make_ws()
    with pytest.raises(ValueError, match="inherit"):
        fork_session(ws, "nope", conversation="maybe")
    ws.close()


# -- the rest of the sessions table --------------------------------------------


def test_get_session_only_answers_for_its_own_branch(tmp_path):
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, ["hello"])

    assert db.get_session(ws.session) is not None
    assert db.get_session("another-session") is None
    assert db.get_session(ws.session, user_id="nobody") is None
    raw = db.get_session(ws.session, deserialize=False)
    assert raw["session_id"] == ws.session and len(raw["runs"]) == 1
    assert "run_ids" not in raw
    ws.close()


def test_get_sessions_returns_at_most_one(tmp_path):
    ws, db, tk, agent = build(tmp_path)
    assert db.get_sessions() == []
    run_turn(agent, ["hello"])

    found = db.get_sessions()
    assert len(found) == 1 and found[0].session_id == ws.session
    rows, total = db.get_sessions(deserialize=False)
    assert total == 1 and rows[0]["session_id"] == ws.session
    assert db.get_sessions(user_id="nobody") == []
    ws.close()


def test_rename_and_delete(tmp_path):
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, ["hello"])

    renamed = db.rename_session(ws.session, None, "a better name")
    assert renamed.session_data["session_name"] == "a better name"
    assert db.rename_session("not-here", None, "x") is None

    assert db.delete_session("not-here") is False
    assert db.delete_session(ws.session) is True
    assert db.get_session(ws.session) is None
    assert run_keys(ws) == []
    ws.close()


def test_runs_are_stored_as_plain_dicts_one_key_each(tmp_path):
    """No pickled agno objects: a branch must not depend on agno's class
    layout, and dumping one to plain files must stay trivial."""
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, write_turn("a.txt", "A"))

    key = run_keys(ws)[0]
    run = kv_of(ws)[key]
    assert isinstance(run, dict)
    json.dumps(run)  # JSON-shaped, not an object graph
    assert list(index_of(ws).runs) == [run["run_id"]]
    record = kv_of(ws)[CONVERSATION_RECORD_KEY]
    assert "runs" not in record and "run_ids" not in record
    json.dumps(record)
    json.dumps(kv_of(ws)[CONVERSATION_INDEX_KEY])
    ws.close()


def test_the_conversation_is_out_of_the_agents_reach(tmp_path):
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, ["hello"])

    assert CONVERSATION_INDEX_KEY not in list(ws.cache)
    with pytest.raises(ValueError, match="__"):
        ws.cache[CONVERSATION_INDEX_KEY] = "nope"
    ws.close()


def test_the_inherited_tables_stay_on_disk(tmp_path):
    """Memories and the other cross-session tables are not versioned
    with the branch: they go to db_path, untouched."""
    from agno.db.schemas.memory import UserMemory

    ws = make_ws()
    db = KvgitSessionDb(ws, db_path=str(tmp_path / "agno"))
    db.upsert_user_memory(UserMemory(memory="likes tea", user_id="u1"))

    assert db.get_user_memories(user_id="u1")
    assert not any(
        k.startswith((CONVERSATION_PREFIX, LEGACY_CONVERSATION_PREFIX))
        for k in kv_of(ws).keys()
    )
    assert (tmp_path / "agno").is_dir()
    ws.close()


def test_seed_imports_a_whole_conversation_into_an_empty_branch(tmp_path):
    """The migration path: a session that lived in another agno db lands
    in the branch in one commit, and the branch carries on from it."""
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, write_turn("a.txt", "A"))
    run_turn(agent, write_turn("b.txt", "B"))
    exported = db.get_session(ws.session, deserialize=False)
    ws.close()

    fresh = make_ws("moved")
    fresh_db = KvgitSessionDb(fresh, db_path=str(tmp_path / "agno"))
    before = len(list(fresh.log()))
    # the exported record still names its source session; seed binds it
    # to the branch it lands in
    seeded = fresh_db.seed(AgentSession.from_dict(exported))

    assert seeded.session_id == "moved"
    assert len(list(fresh.log())) == before + 1
    assert not fresh.uncommitted
    moved = fresh_db.get_session("moved")
    assert [r.run_id for r in moved.runs] == [r["run_id"] for r in exported["runs"]]
    assert all(r.session_id == "moved" for r in moved.runs)
    assert fresh_db.get_session(ws.session) is None  # the old id names nothing here
    with pytest.raises(NotSupportedError, match="already holds"):
        fresh_db.seed(AgentSession.from_dict(exported))

    # and the conversation continues as an ordinary session
    tk2 = WorkspaceTools(fresh, commit="turn", session_db=fresh_db)
    moved_agent = Agent(
        model=ScriptedModel(),
        db=fresh_db,
        session_id="moved",
        tools=[tk2],
        add_history_to_context=True,
        telemetry=False,
    )
    run_turn(moved_agent, write_turn("c.txt", "C"))
    assert len(fresh_db.get_session("moved").runs) == 3
    fresh.close()


def test_fork_session_at_a_commit_carries_that_conversation(tmp_path):
    """Branch from where a publish happened: the child holds the files
    and the runs as they stood at that commit, under its own id, and the
    parent is not rewound to produce it."""
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, write_turn("a.txt", "A"))
    at = ws.head
    run_turn(agent, write_turn("b.txt", "B"))
    parent_head = ws.head

    child = fork_session(ws, "from-a", at=at)
    child_db = KvgitSessionDb(child, db_path=str(tmp_path / "agno"))
    session = child_db.get_session("from-a")
    assert session is not None and len(session.runs) == 1
    assert session.session_data["forked_from_session_id"] == ws.session
    assert child.files.fs.read("a.txt") == b"A" and not child.files.fs.exists("b.txt")
    assert ws.head == parent_head and len(db.get_session(ws.session).runs) == 2
    child.close()
    ws.close()


def test_fork_session_at_keeps_lineage_after_the_conversation_was_deleted(tmp_path):
    """The parent is the workspace's session even when its head no
    longer holds a conversation record."""
    ws, db, tk, agent = build(tmp_path)
    run_turn(agent, write_turn("a.txt", "A"))
    at = ws.head
    assert db.delete_session(ws.session) is True

    child = fork_session(ws, "revived", at=at)
    child_db = KvgitSessionDb(child, db_path=str(tmp_path / "agno"))
    session = child_db.get_session("revived")
    assert session is not None and len(session.runs) == 1
    assert session.session_data["forked_from_session_id"] == ws.session
    child.close()
    ws.close()
