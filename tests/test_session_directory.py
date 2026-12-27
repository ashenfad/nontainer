"""Host-selected peers and cheap polling, independently of delegation."""

import json
from collections.abc import Mapping
from contextlib import nullcontext

import pytest
from monkeyfs import VirtualFS

from nontainer import SessionIdError, Store, conversation
from nontainer.adapters.tools import Toolset
from nontainer.adapters.wssessions import (
    SessionPeer,
    scheduled_directory,
    scheduled_sessions,
)
from nontainer.planes import CONVERSATION_INDEX_KEY, LEGACY_SESSION_KEY
from nontainer.schedule_fires import run_fire
from nontainer.schedule_registry import ScheduleRegistry
from nontainer.sessions import Sessions
from nontainer.views import VIEW_KEY
from nontainer.wsgit import register_wsgit


def record(ws, *ids, harness="agex"):
    conversation.write(
        ws.provider.kv,
        conversation.Index(harness, ws.session, ids),
        runs={rid: {"text": "private"} for rid in ids},
    )
    ws.commit({"tool": "turn"})


@pytest.mark.parametrize("calls", ["fork", "in_place"])
def test_directory_scope_and_formats(calls):
    with (
        Store(memory=True) as store,
        store.open("home") as ws,
        store.open(".memory") as memory,
        store.open("worker") as worker,
        store.open("worker.child"),
    ):
        peers = [
            SessionPeer("worker", "Étage", "line 1\nline 2"),
            SessionPeer("gone"),
            SessionPeer(".memory"),
        ]
        tools = Toolset(ws, calls=calls, session_directory=lambda: peers)
        assert "ws-sessions directory" in tools.description("terminal")
        assert "ask" not in tools.terminal("ws-sessions --help").text
        result = tools.terminal("ws-sessions directory --jsonl")
        assert not result.is_error
        rows = [json.loads(line) for line in result.text.splitlines()]
        assert rows == [
            dict(
                session="worker",
                title="Étage",
                description="line 1\nline 2",
                head=worker.head,
                activity=None,
                hidden=False,
                self=False,
                offers=[],
            ),
            dict(
                session=".memory",
                title=None,
                description=None,
                head=memory.head,
                activity=None,
                hidden=True,
                self=False,
                offers=[],
            ),
        ]
        assert json.loads(tools.terminal("ws-sessions directory --json").text) == rows
        human = tools.terminal("ws-sessions directory").text
        assert f"worker@{worker.head}" in human and "Étage" in human
        assert f".memory@{memory.head} [hidden]" in human
        for args in (
            "ask task",
            "send worker hi",
            "list -a",
            "directory --json --jsonl",
            "directory worker.child",
        ):
            assert tools.terminal(f"ws-sessions {args}").is_error
        peers.clear()
        assert tools.terminal("ws-sessions directory --json").text == "[]"
        assert not store.exists("gone")
        assert "ws-sessions" not in ws.runtime.commands
        with pytest.raises(SessionIdError):
            SessionPeer("@store/anchor")


@pytest.mark.parametrize("harness", ["agno", "agex"])
def test_directory_reads_only_the_index_and_offers_at_the_returned_commit(
    monkeypatch, harness
):
    with (
        Store(memory=True) as store,
        store.open("home") as ws,
        store.open("worker") as worker,
    ):
        worker.files.write("private.txt", "never read")
        worker.files.write("shared/kit/ABOUT.md", "A kit")
        worker.files.write("shared/kit/kit.py", "never read either")
        record(worker, "first", harness=harness)
        about = VirtualFS({})._encode_path("/workspace/shared/kit/ABOUT.md")
        tools = Toolset(ws, session_directory=lambda: [SessionPeer("worker")])
        snapshot = store.repo.snapshot
        head = worker.head

        def pinned(*, commit):
            assert commit == head
            record(worker, "first", "new", harness=harness)
            state = snapshot(commit=commit)

            class IndexAndOffers(Mapping):
                """Names any path. Reads only what the directory shows."""

                def __getitem__(self, key):
                    assert key in (
                        CONVERSATION_INDEX_KEY,
                        LEGACY_SESSION_KEY,
                        VIEW_KEY,
                        about,
                    )
                    return state[key]

                def __iter__(self):
                    return iter(state)

                def __len__(self):
                    return len(state)

                def __contains__(self, key):
                    return key in state

            return IndexAndOffers()

        def read():
            return json.loads(tools.terminal("ws-sessions directory --jsonl").text)

        with monkeypatch.context() as m:
            m.setattr(store.repo, "snapshot", pinned)
            before = read()
        after = read()
        assert before["head"] == head and after["head"] == worker.head
        assert before["offers"] == [dict(source="worker:shared/kit", summary="A kit")]
        assert before["activity"] and before["activity"] != after["activity"]
        worker.files.write("scratch.txt", "work in progress")
        assert read() == dict(after, head=worker.head)
        assert worker.head != after["head"]
        conversation.write(
            worker.provider.kv,
            conversation.index_of(worker),
            runs={"new": {"status": "COMPLETED"}},
        )
        worker.commit({"tool": "turn"})
        assert read() == dict(after, head=worker.head)


def fire(ws, grant):
    return run_fire(
        ws.store,
        ws.session,
        "poll",
        registry=ScheduleRegistry(ws.store),
        open=lambda *_: nullcontext(grant),
        manual=True,
    )


def define(ws, command):
    ws.files.write(
        "cron/poll.cron",
        f"# home={ws.session} since=2020-01-01T00:00:00Z\n* * * * * {command}\n",
    )


def test_scheduled_poll_with_no_runner_or_sender(tmp_path):
    with (
        Store(tmp_path / "db") as store,
        store.open(".memory") as ws,
        store.open("worker") as worker,
    ):
        polls = []

        def peers():
            polls.append(True)
            return [SessionPeer("worker")]

        tools = Toolset(ws, session_directory=peers, send_to=["worker"])
        grant = scheduled_directory(ws, peers)
        record(worker, "first")
        seen = json.loads(tools.terminal("ws-sessions directory --jsonl").text)
        ws.files.write("seen", seen["activity"])
        ws.files.write(
            "check.py",
            """import json, sys
for line in sys.stdin:
    row = json.loads(line)
    if row["activity"] and row["activity"] != open("seen").read():
        print(row["session"] + "@" + row["head"])
""",
        )
        define(ws, "ws-sessions directory --jsonl | python check.py | ws-wake -")
        assert fire(ws, tools).state == "failed"
        assert tools.terminal("ws-cron run poll").is_error
        assert len(polls) == 1  # Only the interactive read, never the preview.
        worker.files.write("scratch", "file change")
        quiet = fire(ws, grant)
        assert quiet.state == "ok" and not quiet.wake
        assert len(polls) == 2
        record(worker, "first", "second")
        changed = fire(ws, grant)
        assert changed.state == "ok" and changed.wake
        assert any(str(worker.ref) in note.text for note in ws.inbox().pending())
        for action in ("ask task", "send worker hello", "list -a"):
            define(ws, "ws-sessions " + action)
            assert fire(ws, grant).state == "failed"
        define(ws, "ws-sessions directory --json > seen")
        assert fire(ws, grant).state == "failed"
        assert ws.files.read("seen").decode() == seen["activity"]
        assert not worker.inbox().pending()
        assert "ws-sessions" not in ws.runtime.commands


def test_directory_and_delegation_are_independent():
    with Store(memory=True) as store, store.open("home") as ws, store.open("worker"):
        calls = store.calls("home")
        with Sessions(ws, lambda *_: "ok", calls=calls, inbox=calls.inbox) as helper:
            peers = lambda: [SessionPeer("worker")]
            define(ws, "ws-sessions directory --jsonl && ws-sessions list -a --json")
            assert fire(ws, scheduled_sessions(helper)).state == "failed"
            outcome = fire(ws, scheduled_sessions(helper, session_directory=peers))
            assert outcome.state == "ok"
            peer, jobs = outcome.output_tail.splitlines()
            assert json.loads(peer)["session"] == "worker"
            assert json.loads(jobs) == []


@pytest.mark.parametrize("when", ["before", "after"])
def test_directory_skips_peer_deleted_during_snapshot(monkeypatch, when):
    with Store(memory=True) as store, store.open("home") as ws, store.open("other"):
        with store.open("gone") as gone:
            record(gone, "unique")
            head = gone.head
        snapshot = store.repo.snapshot

        def disappearing(*, commit):
            if commit != head:
                return snapshot(commit=commit)
            if when == "before":
                store.delete("gone", min_age=0)
            state = snapshot(commit=commit)
            if when == "after":
                store.delete("gone", min_age=0)
            return state

        monkeypatch.setattr(store.repo, "snapshot", disappearing)
        peers = lambda: [SessionPeer("gone"), SessionPeer("other")]
        result = Toolset(ws, session_directory=peers).terminal(
            "ws-sessions directory --json"
        )
        assert not result.is_error
        assert [row["session"] for row in json.loads(result.text)] == ["other"]
        assert not store.exists("gone")


def test_directory_includes_selected_user_fork_while_list_reports_jobs():
    class Runner:
        def run(self, session, task, *, budget=None):
            return "ok"

    with Store(memory=True) as store, store.open("home") as ws:
        record(ws, "first")
        with (
            ws.fork("home.copy") as copy,
            Sessions(ws, Runner(), inbox=ws.inbox()) as helper,
        ):
            tools = Toolset(
                ws,
                sessions=helper,
                sessions_interface="terminal",
                session_directory=lambda: [SessionPeer(copy.session)],
            )
            assert not tools.terminal("ws-sessions ask --wait check").is_error
            (job,) = helper.list()
            (peer,) = json.loads(tools.terminal("ws-sessions directory --json").text)
            assert peer["session"] == copy.session and peer["activity"]
            assert peer["head"] == copy.head
            (listed,) = json.loads(tools.terminal("ws-sessions list -a --json").text)
            assert listed["name"] == job.name != copy.session


def test_offers_are_committed_readable_and_in_view():
    with Store(memory=True) as store, store.open("home") as ws:
        with store.open("kit", autocommit=False) as kit:
            shown = {"session": "kit"}
            tools = Toolset(
                ws, session_directory=lambda: [SessionPeer(shown["session"])]
            )

            def offers(session="kit"):
                shown["session"] = session
                result = tools.terminal("ws-sessions directory --json")
                return json.loads(result.text)[0]["offers"]

            assert offers() == []
            kit.files.write("shared/poses/ABOUT.md", "Twelve poses")
            assert offers() == []
            kit.files.write("shared/bad/ABOUT.md", b"\xff\xfe")
            kit.files.write("shared/folder/ABOUT.md/x.md", "ABOUT.md is a folder")
            kit.files.write("shared/later/notes.md", "x")
            kit.commit()
            poses = dict(source="kit:shared/poses", summary="Twelve poses")
            assert offers() == [poses]

            with kit.fork("narrowed", paths=["shared/later"]):
                assert offers("narrowed") == []

            kit.files.remove("shared/poses/ABOUT.md")
            kit.commit()
            assert offers() == []


def test_an_offer_is_named_as_ws_git_reads_it():
    with Store(memory=True) as store, store.open("home") as ws:
        register_wsgit(ws)
        with store.open("kit") as kit:
            kit.files.write("shared/poses/ABOUT.md", "# Poses\n\nTwelve poses")
            kit.commit()
        tools = Toolset(ws, session_directory=lambda: [SessionPeer("kit")])
        listed = tools.terminal("ws-sessions directory").text
        assert '  kit:shared/poses "Twelve poses"' in listed
        shown = tools.terminal("ws-git show kit:shared/poses/ABOUT.md").text
        assert "# Poses" in shown
