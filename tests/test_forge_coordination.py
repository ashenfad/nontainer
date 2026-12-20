"""Interleave independent hosts at the actual persistence boundaries."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest
from test_forge_recovery import CREATE, PEOPLE, gh, interrupt, project

from nontainer import Store
from nontainer.recipes import Forge, proposals


def peer(path, command):
    code = """
import sys
from nontainer import Store
from nontainer.recipes import Forge
with Store(sys.argv[1]) as store, store.open("audit", create=False) as ws:
    Forge(store, sessions=["audit","calendar"]).register(ws)
    result=ws.terminal("ws-gh "+sys.argv[2]+" --json")
    assert not result.exit_code, result
    print(result.stdout)
"""
    return json.loads(
        subprocess.check_output(
            [sys.executable, "-c", code, str(path), command], timeout=30
        )
    )


@pytest.mark.parametrize("after", [False, True])
def test_list_from_another_process_during_merge(tmp_path, monkeypatch, after):
    with project(tmp_path) as (owner, author, jobs):
        gh(author, CREATE)
        jobs.calls.sweep(idle=0, min_age=0)
        gh(owner, "pr diff 1")
        accept = proposals.accept

        def pause(ws, review):
            if after:
                commit = accept(ws, review)
            rows = peer(tmp_path, "pr list -R calendar --state all")
            assert rows[0]["state"] == "merged"
            return commit if after else accept(ws, review)

        monkeypatch.setattr(proposals, "accept", pause)
        row = gh(owner, "pr merge 1")
        assert row["state"] == "merged" and row["commit"] == owner.head
        assert b"end <= start" in owner.files.read("slots.py")
        assert b"end <= start" in owner.terminal("cat slots.py").stdout.encode()
        assert sum("proposal" in c.info for c in owner.log()) == 1
        assert len(author.inbox().pending()) == 1
        assert not proposals.pending(owner.store, "calendar")


def test_prepared_is_a_durable_decision(tmp_path, monkeypatch):
    with project(tmp_path) as (owner, author, _):
        gh(author, CREATE)
        gh(owner, "pr diff 1")
        with monkeypatch.context() as patch:
            interrupt(patch, owner, "land", False)
            assert owner.terminal("ws-gh pr merge 1").exit_code
        assert owner.files.read("slots.py") == b"original"
    row = peer(tmp_path, "pr view 1 -R calendar")
    assert row["state"] == "merged"
    with Store(tmp_path) as store, store.open("calendar") as owner:
        assert owner.head == row["commit"]
        assert sum("proposal" in c.info for c in owner.log()) == 1
        assert len(store.inbox("audit").pending()) == 1


def test_dirty_handle_does_not_lose_pending_work(tmp_path):
    with project(tmp_path) as (owner, author, _):
        gh(author, CREATE)
        owner.autocommit = False
        owner.files.write("my-edits", "draft")
        with Store(tmp_path) as store, store.open("calendar") as second:
            Forge(store, sessions=PEOPLE).register(second, merge=True)
            gh(second, "pr diff 1")
            result = gh(second, "pr merge 1")
        assert gh(owner, "pr merge 1") == result
        assert owner.uncommitted and owner.files.read("my-edits") == b"draft"
        owner.discard()


def test_receipts_follow_policy_not_process(tmp_path):
    with project(tmp_path) as (_, author, _):
        gh(author, CREATE)

    def step(command, policy="v1", grant=False):
        with Store(tmp_path) as store, store.open("calendar") as owner:
            Forge(
                store, sessions=PEOPLE, check=lambda trial: True, review_policy=policy
            ).register(owner, merge=grant)
            return owner.terminal("ws-gh pr " + command + " 1")

    assert not step("diff").exit_code
    assert not step("checks").exit_code
    assert "pr diff" in step("merge", policy="v2", grant=True).stderr
    assert "approval" in step("merge").stderr
    assert "merged" in step("merge", grant=True).stdout


def test_slow_success_cannot_restore_superseded_checks(tmp_path):
    with project(tmp_path) as (_, author, _):
        gh(author, CREATE)
        calls = []

        def check(trial):
            calls.append(trial.session)
            with Store(tmp_path) as remote, remote.open("calendar") as other:
                Forge(
                    remote, sessions=PEOPLE, check=lambda _: False, review_policy="v1"
                ).register(other)
                assert other.terminal("ws-gh pr checks 1").exit_code
            return True

        with Store(tmp_path) as store, store.open("calendar") as owner:
            Forge(store, sessions=PEOPLE, check=check, review_policy="v1").register(
                owner, merge=True
            )
            gh(owner, "pr diff 1")
            assert "superseded" in owner.terminal("ws-gh pr checks 1").stderr
            assert len(calls) == 1
            assert "pr checks" in owner.terminal("ws-gh pr merge 1").stderr


def test_two_workers_claim_the_same_merge(tmp_path, monkeypatch):
    with project(tmp_path) as (_, author, _):
        gh(author, CREATE)
    with Store(tmp_path) as store, store.open("calendar") as owner:
        Forge(store, sessions=PEOPLE, review_policy="v1").register(owner)
        gh(owner, "pr diff 1")
    sync = Barrier(2, timeout=10)
    original = proposals.accept

    def race(ws, review):
        sync.wait()
        return original(ws, review)

    monkeypatch.setattr(proposals, "accept", race)

    def worker(_):
        with Store(tmp_path) as store, store.open("calendar") as owner:
            Forge(store, sessions=PEOPLE, review_policy="v1").register(
                owner, merge=True
            )
            return gh(owner, "pr merge 1")

    with ThreadPoolExecutor(2) as workers:
        a, b = workers.map(worker, range(2))
    assert a == b
    with Store(tmp_path) as store, store.open("calendar") as owner:
        assert owner.head == a["commit"]
        assert sum("proposal" in c.info for c in owner.log()) == 1
        assert len(store.inbox("audit").pending()) == 1


def test_concurrent_issues(tmp_path):
    people = ["a", "b", "c", "d", "owner"]
    with Store(tmp_path) as store:
        for actor in people:
            with store.open(actor):
                pass
    sync = Barrier(4, timeout=10)

    def writer(actor):
        with Store(tmp_path) as store, store.open(actor) as author:
            forge = Forge(store, sessions=people)
            forge.register(author)
            sync.wait()
            return [
                gh(author, f"issue create -R owner -t {actor}{n}")["number"]
                for n in range(5)
            ]

    with ThreadPoolExecutor(4) as workers:
        counts = list(workers.map(writer, people[:-1]))
    assert sorted(sum(counts, [])) == list(range(1, 21))
    with Store(tmp_path) as store, store.open("owner") as owner:
        forge = Forge(store, sessions=people)
        forge.recover()
        forge.register(owner)
        assert len({r["title"] for r in gh(owner, "issue list")}) == 20
        assert len(owner.inbox().pending()) == 20


def test_close_wins_before_prepare(tmp_path, monkeypatch):
    """A decision calculated from an open record must CAS against that record."""
    with project(tmp_path) as (owner, author, _):
        gh(author, CREATE)
        gh(owner, "pr diff 1")
        commit = type(owner).commit

        def pause(ws, info=None, **kwargs):
            if (
                ws.session == ".forge.calendar"
                and info
                and info.get("action") == "prepare-merge"
            ):
                assert peer(tmp_path, "pr close 1 -R calendar")["state"] == "closed"
            return commit(ws, info, **kwargs)

        monkeypatch.setattr(type(owner), "commit", pause)
        assert "closed" in owner.terminal("ws-gh pr merge 1").stderr
        assert gh(owner, "pr view 1")["state"] == "closed"
        assert owner.files.read("slots.py") == b"original"
        assert not proposals.pending(owner.store, "calendar")


def test_duplicate_proposal_race(tmp_path, monkeypatch):
    with project(tmp_path) as (owner, author, jobs):
        publish = Forge._publish

        def pause(forge, journal, row, item, submission):
            monkeypatch.setattr(Forge, "_publish", publish)
            with owner.store.open("audit") as second:
                Forge(owner.store, sessions=PEOPLE).register(second, calls=jobs.calls)
                gh(second, CREATE)
            return publish(forge, journal, row, item, submission)

        monkeypatch.setattr(Forge, "_publish", pause)
        assert "already covers" in author.terminal("ws-gh " + CREATE).stderr
        row = gh(owner, "pr view 1")
        assert [p.name for p in proposals.pending(owner.store, "calendar")] == [
            row["tag"]
        ]
        assert len(owner.inbox().pending()) == 1


def test_recover_can_cancel_in_flight_pin_without_publishing_a_dangling_tag(
    tmp_path, monkeypatch
):
    with project(tmp_path) as (owner, author, _):
        offer = proposals.offer

        def paused(*args, **kwargs):
            item = offer(*args, **kwargs)
            with Store(tmp_path) as store:
                Forge(store, sessions=PEOPLE).recover()
            return item

        with monkeypatch.context() as patch:
            patch.setattr(proposals, "offer", paused)
            assert "cancelled" in author.terminal("ws-gh " + CREATE).stderr
        assert gh(owner, "pr list") == []
        assert not proposals.pending(owner.store, "calendar")
        assert gh(author, CREATE)["number"] == 1


def test_missing_tag_metadata_is_not_a_valid_proposal(tmp_path):
    with project(tmp_path) as (owner, author, _):
        row = gh(author, CREATE)
        tag = owner.store.tags.info(row["tag"])

        with pytest.raises(ValueError, match="closed or changed"):
            proposals.proposal(replace(tag, info=None))


def test_unapproved_legacy_intent_is_never_applied(tmp_path):
    with project(tmp_path) as (owner, author, _):
        row = gh(author, CREATE)
        # Restore the old single-ledger layout, including a pending decision.
        owner.store.delete(".forge.calendar")
        with owner.store.open(".forge") as journal:
            journal.cache["calendar"] = [row]
            journal.cache[":intent"] = dict(
                repo="calendar",
                number=1,
                tag=row["tag"],
                target=owner.head,
                decision="legacy",
            )
            journal.commit()
        Forge(owner.store, sessions=PEOPLE).recover()
        assert gh(owner, "pr view 1")["state"] == "open"
        with owner.store.open("calendar") as fresh:
            assert fresh.files.read("slots.py") == b"original"


def test_orphan_sweep_respects_ledger_namespace(tmp_path, monkeypatch):
    with project(tmp_path) as (owner, author, _):
        with monkeypatch.context() as patch:
            interrupt(patch, owner, "create", False)
            assert author.terminal("ws-gh " + CREATE).exit_code
        store = owner.store
        with store.open(".other"):
            pass
        Forge(store, sessions=PEOPLE, ledger=".other").recover()
        assert len(proposals.pending(store, "calendar")) == 1
        Forge(store, sessions=PEOPLE).recover()
        assert not proposals.pending(store, "calendar")
