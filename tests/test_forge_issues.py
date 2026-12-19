"""Portable issues and durable passive notifications."""

import json
import re

import pytest

from nontainer import Store, skills
from nontainer.adapters.render import toolkit_instructions
from nontainer.adapters.tools import Toolset
from nontainer.inbox import Inbox
from nontainer.recipes import Forge


def gh(ws, command, error=None):
    result = ws.terminal("ws-gh " + command)
    if error is None:
        assert not result.exit_code, result.stderr
        return result.stdout
    assert result.exit_code and error in result.stderr, result


def test_persistent_issues_and_passive_delivery(tmp_path):
    visible = ["auditor", "calendar", "other"]
    with (
        Store(tmp_path) as store,
        store.open("auditor") as author,
        store.open("calendar") as owner,
    ):
        forge = Forge(store, sessions=visible)
        forge.register(author)
        out = author.terminal(
            'printf "Line 1\\nLine 2" | ws-gh issue create -R calendar -t "Slots" -b - --json'
        )
        assert not out.exit_code, out
        assert json.loads(out.stdout)["number"] == 1
        assert not owner.inbox().drain()
        assert len(owner.inbox().pending()) == 1
        assert not owner.uncommitted

    with (
        Store(tmp_path) as store,
        store.open("other") as other,
        store.open("calendar") as owner,
    ):
        forge = Forge(store, sessions=lambda: visible, notify=False)
        forge.register(owner)
        forge.register(other)
        gh(other, "issue comment 1 -R calendar -b confirmed")
        gh(other, "issue close 1 -R calendar", "owner or author")
        result = json.loads(gh(owner, "issue view 1 --json"))
        assert result["body"] == "Line 1\nLine 2"
        assert result["comments"] == [{"author": "other", "body": "confirmed"}]
        gh(owner, "issue close 1")
        gh(owner, "issue comment 1 -b later", "Already closed")
        assert not gh(owner, "issue list")
        assert "#1  closed" in gh(owner, "issue list --state all")
        assert len(owner.inbox().pending()) == 1
        visible.remove("calendar")
        gh(other, "issue list -R calendar", "unavailable")
        gh(owner, "issue list", "unavailable")


def test_dud_verb(tmp_path):
    pytest.importorskip("dud")
    from nontainer.executor_dud import DudExecutor

    with (
        Store(tmp_path) as store,
        store.open(
            "calendar", executor_factory=lambda: DudExecutor(backend="subprocess")
        ) as owner,
    ):
        Forge(store, sessions=["calendar"]).register(owner)
        out = owner.terminal(
            'printf "details" | ws-gh issue create -t "Test" -b - --json'
        )
        assert not out.exit_code, out
        assert json.loads(out.stdout)["body"] == "details"
        assert "#1  open" in gh(owner, "issue list")


@pytest.mark.parametrize("root", ["/workspace", "/case", "/"])
def test_skill_is_readonly_and_independent_of_the_verb(root):
    with Store(memory=True) as store:
        forge = Forge(store, sessions=["owner"])
        with store.open("owner", root=root) as plain:
            forge.register(plain)
            assert not skills.catalog(plain)
            assert plain.terminal("ws-gh issue list").exit_code == 0

        mounts = forge.skill_mounts(root=root)
        with store.open("owner", root=root, mounts=mounts) as guided:
            instructions = toolkit_instructions(guided, split=True, turn_commits=True)
            assert instructions.count("- forge:") == 1
            assert "ws-gh" in instructions
            assert "ws-gh" not in guided.runtime.commands
            path = "skills/forge/SKILL.md"
            assert guided.files.exists(path)
            assert guided.terminal(f"echo override > {path}").exit_code
            assert b"ws-gh" in guided.files.read(path)


@pytest.mark.parametrize("mode", ["fork", "in_place"])
def test_issue_skill(mode):
    with (
        Store(memory=True) as store,
        store.open("audit", mounts=Forge.skill_mounts()) as author,
        store.open("reports") as owner,
    ):
        forge = Forge(store, sessions=["audit", "reports"])
        for ws in (author, owner):
            forge.register(ws)
        doc = author.files.read("skills/forge/SKILL.md").decode()
        for ws, block in zip(
            (author, owner),
            re.findall(r"```sh\n(.+?)```", doc.partition("## Offer a fix")[0], re.S),
            strict=True,
        ):
            tools = Toolset(ws, calls=mode, schedules=False)
            for command in block.splitlines():
                result = tools.terminal(command)
                assert not result.is_error, result.text
        assert "#1  closed" in gh(owner, "issue list --state all")
        with owner.fork("child") as child:
            assert "ws-gh" not in child.runtime.commands


@pytest.mark.parametrize("after", [False, True])
def test_delivery_failure_survives_restart(tmp_path, monkeypatch, after):
    participants = ["audit", "owner"]
    with (
        Store(tmp_path) as store,
        store.open("audit") as ws,
        store.open("owner") as owner,
    ):
        forge = Forge(store, sessions=participants)
        forge.register(ws)
        original = Inbox.put

        def fail(self, *args, **kwargs):
            if after:
                original(self, *args, **kwargs)
            raise OSError("delivery failed")

        with monkeypatch.context() as m:
            m.setattr(Inbox, "put", fail)
            assert "issue #1" in gh(ws, "issue create -R owner -t Bug")
            assert len(owner.inbox().pending()) == int(after)
    with Store(tmp_path) as store, store.open("owner") as owner:
        forge = Forge(store, sessions=participants)
        forge.register(owner)
        forge.recover()
        forge.recover()
        assert len(owner.inbox().pending()) == 1
        assert not owner.inbox().drain()
        assert len(json.loads(gh(owner, "issue list --json"))) == 1


def test_recovery_respects_revocation_and_failed_ack(tmp_path, monkeypatch):
    participants = ["audit", "owner"]
    with (
        Store(tmp_path) as store,
        store.open("audit") as ws,
        store.open("owner") as owner,
    ):
        forge = Forge(store, sessions=lambda: participants)
        forge.register(ws)
        original = type(ws).commit

        def fail(self, info=None, **kwargs):
            if (
                self.session == forge.ledger_for("owner")
                and info["action"] == "delivered"
            ):
                raise OSError("lost ack")
            return original(self, info, **kwargs)

        with monkeypatch.context() as m:
            m.setattr(type(ws), "commit", fail)
            assert "issue #1" in gh(ws, "issue create -R owner -t Bug")
        forge.recover()
        assert len(owner.inbox().pending()) == 1
        with monkeypatch.context() as m:

            def unavailable(*args, **kwargs):
                raise OSError("offline")

            m.setattr(Inbox, "put", unavailable)
            gh(ws, "issue comment 1 -R owner -b update")
        participants.remove("owner")
        forge.recover()
        participants.append("owner")
        forge.recover()
        assert len(owner.inbox().pending()) == 1


def test_validation_and_no_grants():
    with Store(memory=True) as store, store.open("audit") as ws:
        forge = Forge(store, sessions=["audit"])
        forge.register(ws)
        for command in ("issue create --help", "issue view --help", "--help"):
            assert "issue create" in gh(ws, command)
        assert not store.exists(forge.ledger_for("audit"))
        for command in (
            "issue create -t ''",
            "issue view 0",
            "issue create --title a -t b",
            "issue comment 1 -b ''",
            "issue create -t x -b " + "é" * 2049,
        ):
            assert not ws.terminal("ws-gh " + command)
        assert not store.exists(forge.ledger_for("audit"))
        with store.open(forge.ledger) as ledger, pytest.raises(ValueError):
            forge.register(ledger)


def test_project_id_with_reserved_cache_prefix():
    with (
        Store(memory=True) as store,
        store.open("audit") as author,
        store.open("__reports") as owner,
    ):
        forge = Forge(store, sessions=["audit", "__reports"])
        forge.register(author)
        forge.register(owner)
        gh(author, "issue create -R __reports -t Repro")
        assert "Repro" in gh(owner, "issue list")
        gh(owner, "issue close 1")
        assert "closed" in gh(author, "issue view 1 -R __reports")
