"""Interrupt each write boundary, discard the coordinator and reopen on disk."""

import json
from contextlib import contextmanager

import pytest

from examples.proposed_changes import Repair
from nontainer import Store
from nontainer.recipes import Forge, proposals
from nontainer.sessions import Sessions

PEOPLE = ["audit", "calendar"]
CREATE = "pr create --base calendar --head repair -t Fix"


def gh(ws, args):
    result = ws.terminal("ws-gh " + args + " --json")
    assert not result.exit_code, result.stderr
    return json.loads(result.stdout)


@contextmanager
def project(path):
    with (
        Store(path) as store,
        store.open("calendar") as owner,
        store.open("audit") as author,
        Sessions(author, Repair(store), inbox=author.inbox()) as jobs,
    ):
        owner.files.write("slots.py", "original")
        owner.index.commit("base")
        forge = Forge(store, sessions=PEOPLE)
        forge.register(author, calls=jobs.calls)
        forge.register(owner, merge=True)
        answer = jobs.ask(
            "Fix", name="repair", fork_from="calendar", inherit="fresh", wait=True
        )
        assert answer.status == "answered"
        yield owner, author, jobs


def interrupt(monkeypatch, owner, action, after):
    if action in ("add", "delete"):
        cls, method = type(owner.store.tags), action
    elif action == "land":
        cls, method = type(owner), "land"
    else:
        cls, method = type(owner), "commit"
    write = getattr(cls, method)

    def fault(obj, *args, **kwargs):
        if method == "commit" and (
            obj.session != ".forge.calendar"
            or not args
            or args[0].get("action") != action
        ):
            return write(obj, *args, **kwargs)
        if after:
            write(obj, *args, **kwargs)
        raise OSError("interrupted " + action)

    monkeypatch.setattr(cls, method, fault)


@pytest.mark.parametrize(
    "action", ["prepare-merge", "land", "merge", "delete", "released"]
)
@pytest.mark.parametrize("after", [False, True])
def test_interrupted_merge(tmp_path, monkeypatch, action, after):
    with project(tmp_path) as (owner, author, jobs):
        gh(author, CREATE)
        jobs.calls.sweep(idle=0, min_age=0)
        assert not owner.store.exists("audit.repair")
        gh(owner, "pr diff 1")
        with monkeypatch.context() as m:
            interrupt(m, owner, action, after)
            result = owner.terminal("ws-gh pr merge 1")
            assert result.exit_code and "interrupted" in result.stderr, result
        applied = action != "prepare-merge" and (action != "land" or after)
        head = owner.head
        # Newer work is neither evidence of a landing nor a reason to reapply.
        owner.files.write("later", "preserve")
        owner.commit()

    with Store(tmp_path) as store, store.open("calendar") as owner:
        forge = Forge(store, sessions=PEOPLE)
        forge.register(owner, merge=True)
        latest = owner.head
        if not applied:
            assert gh(owner, "pr view 1")["state"] == "open"
            assert owner.terminal("ws-gh pr merge 1").exit_code
            assert owner.files.read("slots.py") == b"original"
            assert owner.head == latest
            assert len(proposals.pending(store, "calendar")) == 1
            gh(owner, "pr diff 1")
        row = gh(owner, "pr merge 1")
        if applied:
            assert owner.head == latest and row["commit"] == head
        forge.recover()
        assert gh(owner, "pr merge 1") == row
        assert row["state"] == "merged"
        assert owner.files.read("later") == b"preserve"
        assert b"end <= start" in owner.files.read("slots.py")
        landed = [c for c in owner.log(kind="all") if "proposal" in c.info]
        assert [c.id for c in landed] == [row["commit"]]
        assert landed[0].info["decision"] == row["decision"]
        assert not proposals.pending(store, "calendar")
        assert len(store.inbox("audit").pending()) == 1
        with store.open(forge.ledger_for("calendar"), root="/", create=False) as ledger:
            assert sum(c.info.get("action") == "merge" for c in ledger.log()) == 1


@pytest.mark.parametrize("action", ["prepare-pin", "add", "create", "close"])
@pytest.mark.parametrize("after", [False, True])
def test_pin_tracks_durable_record(tmp_path, monkeypatch, action, after):
    with project(tmp_path) as (owner, author, _):
        if action == "close":
            gh(author, CREATE)
        with monkeypatch.context() as m:
            interrupt(m, owner, action, after)
            command = "pr close 1 -R calendar" if action == "close" else CREATE
            result = author.terminal("ws-gh " + command)
            assert result.exit_code and "interrupted" in result.stderr
    with Store(tmp_path) as store, store.open("calendar") as owner:
        forge = Forge(store, sessions=PEOPLE)
        forge.recover()
        forge.recover()
        forge.register(owner)
        opened = (action == "create" and after) or (action == "close" and not after)
        assert len(proposals.pending(store, "calendar")) == int(opened)
        assert len(gh(owner, "pr list")) == int(opened)
        if opened:
            assert gh(owner, "pr diff 1")["diff"]


@pytest.mark.parametrize("lost", [False, True])
def test_already_applied_change_has_no_new_owner_commit(tmp_path, monkeypatch, lost):
    with project(tmp_path) as (owner, author, _):
        gh(author, CREATE)
        (item,) = proposals.pending(owner.store, "calendar")
        owner.land(item.base, item.tip)
        head = owner.head
        gh(owner, "pr diff 1")
        if lost:
            with monkeypatch.context() as m:
                interrupt(m, owner, "merge", False)
                assert owner.terminal("ws-gh pr merge 1").exit_code
        else:
            assert gh(owner, "pr merge 1")["commit"] is None
    with Store(tmp_path) as store, store.open("calendar") as owner:
        forge = Forge(store, sessions=PEOPLE)
        forge.register(owner, merge=True)
        forge.recover()
        row = gh(owner, "pr merge 1")
        assert row["state"] == "merged" and row["commit"] is None
        assert owner.head == head
        assert len(store.inbox("audit").pending()) == 1
        assert not proposals.pending(store, "calendar")
