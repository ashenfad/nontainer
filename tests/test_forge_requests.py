"""Retried issues, comments and proposals across failures and workers."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from test_forge_recovery import CREATE, PEOPLE, gh, interrupt, project

from nontainer import Store
from nontainer.recipes import Forge, proposals
from nontainer.schedule_fires import fire_id

ISSUE = "issue create -R calendar -t Report"
ID = " --request-id audit/run:42"


@pytest.mark.parametrize("command", [ISSUE, CREATE])
@pytest.mark.parametrize("after", [False, True])
def test_interrupted_creation_retries_once(tmp_path, monkeypatch, command, after):
    with project(tmp_path) as (owner, author, jobs):
        with monkeypatch.context() as patch:
            interrupt(patch, owner, "create", after)
            assert "interrupted" in author.terminal("ws-gh " + command + ID).stderr
        if command == CREATE and not after:
            # The job is needed again if no durable create won.
            assert gh(author, command + ID)["number"] == 1
        jobs.calls.sweep(idle=0, min_age=0)

    with Store(tmp_path) as store, store.open("audit") as author:
        forge = Forge(store, sessions=PEOPLE)
        forge.register(author)
        row = gh(author, command + ID)
        assert row["number"] == 1
        assert gh(author, command + ID) == row
        forge.recover()
        assert forge.records("calendar") == [row]
        assert len(store.inbox("calendar").pending()) == 1
        assert len(proposals.pending(store, "calendar")) == int(command == CREATE)


@pytest.mark.parametrize("kind", ["issue", "pr"])
def test_lost_comment_reply_after_close(tmp_path, monkeypatch, kind):
    with project(tmp_path) as (owner, author, _):
        create = CREATE if kind == "pr" else ISSUE
        gh(author, create + ID)
        cmd = f"{kind} comment 1 -R calendar -b Hello --request-id two"
        with monkeypatch.context() as patch:
            interrupt(patch, owner, "comment", True)
            assert "interrupted" in author.terminal("ws-gh " + cmd).stderr
        closed = gh(owner, f"{kind} close 1")
        assert closed["comments"] == [dict(author="audit", body="Hello")]
        assert gh(author, cmd) == closed == gh(author, create + ID)
        assert len(owner.inbox().pending()) == 2
        assert not proposals.pending(owner.store, "calendar")


def test_scope_normalization_and_conflicting_reuse(tmp_path):
    with project(tmp_path) as (owner, author, _):
        first = gh(author, ISSUE + ID + " -b Hello")
        replay = author.terminal(
            "printf Hello | ws-gh issue create --repo calendar --title Report --body -"
            + ID
        )
        assert replay and "issue #1" in replay.stdout
        for changed in (
            ISSUE,
            ISSUE + " -b World",
            CREATE,
            "issue comment 1 -R calendar -b Hello",
        ):
            result = author.terminal("ws-gh " + changed + ID)
            assert result.exit_code and "request-id" in result.stderr
        assert not proposals.pending(owner.store, "calendar")
        assert gh(owner, "issue view 1") == first
        assert gh(owner, "issue create -t Another" + ID)["number"] == 2
        assert gh(author, "issue create -t Another" + ID)["number"] == 1
        assert gh(author, ISSUE + " -b Hello")["number"] == 3
        assert gh(author, ISSUE + " -b Hello")["number"] == 4


def test_schedule_fire_id_as_request_id(tmp_path):
    with project(tmp_path) as (owner, author, _):
        key = "audit/" + fire_id("review", 1700000000)
        author.runtime.env["CRON_FIRE"] = key
        cmd = 'ws-gh issue create -R calendar -t Report --request-id "$CRON_FIRE"'
        assert "issue #1" in author.terminal(cmd).stdout
        assert gh(author, ISSUE + " --request-id " + key)["number"] == 1
        assert len(owner.inbox().pending()) == 1


@pytest.mark.parametrize(
    "command",
    [
        "issue list --request-id x",
        "pr merge 1 --request-id x",
        "issue create -t Test --request-id ''",
        "issue create -t Test --request-id 'two words'",
        "issue create -t Test --request-id " + "x" * 257,
        "issue create -t Test --request-id x --request-id y",
    ],
)
def test_invalid_request_id_never_creates_a_ledger(command):
    with Store(memory=True) as store, store.open("audit") as author:
        forge = Forge(store, sessions=["audit"])
        forge.register(author)
        assert author.terminal("ws-gh " + command).exit_code
        assert not store.exists(forge.ledger_for("audit"))


def test_concurrent_issue_and_comment_retries(tmp_path):
    with Store(tmp_path) as store, store.open("audit"), store.open("calendar"):
        pass
    sync = Barrier(4, timeout=20)

    def writer(_):
        with Store(tmp_path) as store, store.open("audit") as author:
            Forge(store, sessions=PEOPLE).register(author)
            sync.wait()
            issue = gh(author, ISSUE + ID)
            sync.wait()
            comment = gh(author, "issue comment 1 -R calendar -b OK --request-id c")
            return issue, comment

    with ThreadPoolExecutor(4) as workers:
        results = list(workers.map(writer, range(4)))
    assert results == [results[0]] * 4
    assert results[0][1]["comments"] == [dict(author="audit", body="OK")]
    with Store(tmp_path) as store:
        forge = Forge(store, sessions=PEOPLE)
        forge.recover()
        assert forge.records("calendar") == [results[0][1]]
        assert len(store.inbox("calendar").pending()) == 2


@pytest.mark.parametrize("other", [CREATE, ISSUE])
def test_duplicate_arrives_between_pin_and_publication(tmp_path, monkeypatch, other):
    with project(tmp_path) as (owner, author, jobs):
        offer = proposals.offer

        def pause(*args, **kwargs):
            item = offer(*args, **kwargs)
            monkeypatch.setattr(proposals, "offer", offer)
            with owner.store.open("audit") as peer:
                Forge(owner.store, sessions=PEOPLE).register(peer, calls=jobs.calls)
                assert gh(peer, other + ID)["number"] == 1
            return item

        monkeypatch.setattr(proposals, "offer", pause)
        if other == CREATE:
            assert gh(author, CREATE + ID)["number"] == 1
        else:
            assert "request-id" in author.terminal("ws-gh " + CREATE + ID).stderr
        assert len(proposals.pending(owner.store, "calendar")) == int(other == CREATE)
        assert len(owner.inbox().pending()) == 1
        assert len(Forge(owner.store, sessions=PEOPLE).records("calendar")) == 1


def test_process_exits_after_commit_before_delivery(tmp_path):
    import subprocess
    import sys

    with Store(tmp_path) as store, store.open("audit"), store.open("calendar"):
        pass
    code = """
import os, sys
from nontainer import Store
from nontainer.recipes import Forge
with Store(sys.argv[1]) as store, store.open("audit") as ws:
    forge = Forge(store, sessions=["audit", "calendar"])
    forge.register(ws)
    forge._send = lambda repo: os._exit(72)
    ws.terminal("ws-gh " + sys.argv[2])
"""
    child = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path), ISSUE + ID], timeout=30, check=False
    )
    assert child.returncode == 72
    with Store(tmp_path) as store, store.open("audit") as author:
        forge = Forge(store, sessions=PEOPLE)
        forge.register(author)
        assert not store.inbox("calendar").pending()
        assert len(forge.records("calendar")) == 1
        assert gh(author, ISSUE + ID)["number"] == 1
        assert len(store.inbox("calendar").pending()) == 1
        before = store.provider.heads()
        assert gh(author, ISSUE + ID)["number"] == 1
        assert store.provider.heads() == before


def test_replay_requires_current_membership_and_original_target(tmp_path):
    with Store(tmp_path) as store, store.open("calendar"), store.open("audit") as ws:
        members = list(PEOPLE)
        forge = Forge(store, sessions=lambda: members)
        forge.register(ws)
        for title in ("One", "Two"):
            gh(ws, f"issue create -R calendar -t {title}")
        first = "issue comment 1 -b Hello -R calendar" + ID
        gh(ws, first)
        members.remove("calendar")
        assert "unavailable" in ws.terminal("ws-gh " + first).stderr
        members.append("calendar")
        second = first.replace("comment 1", "comment 2")
        assert "request-id" in ws.terminal("ws-gh " + second).stderr
        assert not forge.records("calendar")[1]["comments"]


def test_pr_replay_checks_submitted_delegate_and_root(tmp_path):
    with project(tmp_path) as (owner, author, _):
        original = gh(author, CREATE + ID)
        assert gh(author, CREATE.replace("--base", "-R") + ID) == original
        other = CREATE.replace("repair", "different")
        assert "request-id" in author.terminal("ws-gh " + other + ID).stderr
        with owner.store.open("audit", root="/") as other_root:
            Forge(owner.store, sessions=PEOPLE).register(other_root)
            assert "request-id" in other_root.terminal("ws-gh " + CREATE + ID).stderr
        assert len(proposals.pending(owner.store, "calendar")) == 1
