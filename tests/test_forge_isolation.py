"""One project's unfinished work must not take the others offline."""

from contextlib import contextmanager

import pytest
from test_forge_recovery import CREATE, gh, project

from nontainer import Store
from nontainer.inbox import Inbox
from nontainer.recipes import Forge, proposals

PEOPLE = ["audit", "calendar", "staffing"]


@contextmanager
def two_projects(path):
    with (
        project(path) as (calendar, author, jobs),
        calendar.store.open("staffing") as staffing,
        calendar.store.open("audit") as reviewer,
    ):
        staffing.files.write("slots.py", "original")
        staffing.index.commit("base")
        answer = jobs.ask(
            "Fix", name="shift", fork_from="staffing", inherit="fresh", wait=True
        )
        assert answer.status == "answered"
        forge = Forge(calendar.store, sessions=PEOPLE)
        forge.register(reviewer, calls=jobs.calls)
        forge.register(staffing, merge=True)
        gh(author, CREATE)
        gh(calendar, "pr diff 1")
        yield calendar, staffing, reviewer


SHIFT = "pr create --base staffing --head shift -t Fix"


@pytest.mark.parametrize("stage", ["land", "release"])
def test_unavailable_project_does_not_block_another(tmp_path, monkeypatch, stage):
    with two_projects(tmp_path) as (calendar, staffing, author):
        original = proposals.accept if stage == "land" else proposals.close
        attempts = []

        def unavailable(target, arg):
            repo = target.session if stage == "land" else arg.base.session
            if repo == "calendar":
                attempts.append(repo)
                raise OSError("calendar offline")
            return original(target, arg)

        with monkeypatch.context() as patch:
            patch.setattr(proposals, original.__name__, unavailable)
            assert "calendar offline" in calendar.terminal("ws-gh pr merge 1").stderr
            assert gh(author, SHIFT)["number"] == 1
            assert gh(author, "issue create -R staffing -t Report")["number"] == 2
            gh(staffing, "pr diff 1")
            assert gh(staffing, "pr merge 1")["state"] == "merged"
            assert gh(staffing, "issue list")[0]["title"] == "Report"
            assert attempts == ["calendar"]
            assert len(staffing.inbox().pending()) == 2
            assert len(proposals.pending(calendar.store, "calendar")) == 1
            assert not proposals.pending(calendar.store, "staffing")

    with Store(tmp_path) as store:
        forge = Forge(store, sessions=PEOPLE)
        forge.recover()
        forge.recover()
        for repo in ("calendar", "staffing"):
            with store.open(repo) as owner:
                forge.register(owner)
                row = gh(owner, "pr view 1")
                assert row["state"] == "merged" and row["commit"] == owner.head
                assert sum("proposal" in c.info for c in owner.log()) == 1
                assert not proposals.pending(store, repo)
        assert len(store.inbox("audit").pending()) == 2


def test_recovery_finishes_other_decisions_and_reports_failure(tmp_path, monkeypatch):
    with two_projects(tmp_path) as (calendar, staffing, author):
        gh(author, SHIFT)
        gh(staffing, "pr diff 1")
        accept = proposals.accept
        offline = {"calendar", "staffing"}

        def blocked(ws, review):
            if ws.session in offline:
                raise OSError("owner offline")
            return accept(ws, review)

        monkeypatch.setattr(proposals, "accept", blocked)
        for ws in (calendar, staffing):
            assert "owner offline" in ws.terminal("ws-gh pr merge 1").stderr

    with Store(tmp_path) as store:
        forge = Forge(store, sessions=PEOPLE)
        offline.remove("staffing")
        with pytest.raises(ExceptionGroup, match="calendar") as exc:
            forge.recover()
        assert len(exc.value.exceptions) == 1
        assert not proposals.pending(store, "staffing")
        assert len(proposals.pending(store, "calendar")) == 1
        assert len(store.inbox("audit").pending()) == 1
        offline.clear()
        forge.recover()
        assert not proposals.pending(store, "calendar")
        assert len(store.inbox("audit").pending()) == 2


def test_commands_only_retry_their_own_notices(tmp_path, monkeypatch):
    with (
        Store(tmp_path) as store,
        store.open("calendar") as calendar,
        store.open("staffing") as staffing,
        store.open("audit") as author,
    ):
        forge = Forge(store, sessions=PEOPLE)
        forge.register(author)
        put = Inbox.put
        attempts = []

        def fail(self, text, **kwargs):
            if "calendar" in text:
                attempts.append(text)
                raise OSError("offline")
            return put(self, text, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Inbox, "put", fail)
            gh(author, "issue create -R calendar -t Test")
            gh(author, "issue create -R staffing -t Test")
            gh(author, "issue list -R staffing")
            assert len(attempts) == 1
            assert len(staffing.inbox().pending()) == 1
        forge.recover()
        assert len(calendar.inbox().pending()) == 1


def test_other_project_lands_between_prepare_and_commit(tmp_path, monkeypatch):
    with two_projects(tmp_path) as (calendar, _, author):
        gh(author, SHIFT)
        accept = proposals.accept
        calls = []

        def pause(ws, review):
            calls.append(ws.session)
            if ws.session == "calendar":
                assert calls == ["calendar"]
                with Store(tmp_path) as other, other.open("staffing") as staff:
                    Forge(other, sessions=PEOPLE).register(staff, merge=True)
                    gh(staff, "pr diff 1")
                    gh(staff, "pr merge 1")
            return accept(ws, review)

        monkeypatch.setattr(proposals, "accept", pause)
        assert gh(calendar, "pr merge 1")["commit"] == calendar.head
        assert calls == ["calendar", "staffing"]
        for repo in ("calendar", "staffing"):
            with calendar.store.open(repo) as fresh:
                assert gh(author, f"pr view 1 -R {repo}")["commit"] == fresh.head
                assert sum("proposal" in c.info for c in fresh.log()) == 1
            assert not proposals.pending(calendar.store, repo)
        assert len(author.inbox().pending()) == 2


def test_legacy_pending_work_splits_without_helping_unrelated_owner(tmp_path):
    with two_projects(tmp_path) as (calendar, staffing, author):
        row = gh(author, "pr view 1 -R calendar")
        store = calendar.store
        # Recreate a handoff from the single-ledger version.
        store.delete(".forge.calendar")
        with store.open(".forge", autocommit=False) as journal:
            journal.cache["calendar"] = [row]
            journal.cache[":intent"] = {
                "repo": "calendar",
                "number": 1,
                "tag": row["tag"],
                "target": calendar.head,
                "decision": "existing",
                "authorized": True,
            }
            journal.cache[":notices"] = {
                "a": ("staffing", "staffing", "one"),
                "b": ("audit", "calendar", "two"),
            }
            journal.commit()

        assert gh(staffing, "issue list") == []
        assert len(staffing.inbox().pending()) == 1
        assert not author.inbox().pending()
        with store.open("calendar") as fresh:
            assert fresh.head == calendar.head

    with Store(tmp_path) as store, store.open("audit") as author:
        forge = Forge(store, sessions=PEOPLE)
        forge.recover()
        forge.recover()
        forge.register(author)
        assert gh(author, "pr view 1 -R calendar")["decision"] == "existing"
        assert len(author.inbox().pending()) == 2
        assert len(store.inbox("staffing").pending()) == 1
        with store.open(".forge") as old:
            assert old.cache[":intent"]["decision"] == "existing"
        for repo in ("staffing", "calendar"):
            with store.open(forge.ledger_for(repo), root="/", create=False) as journal:
                assert not any(
                    k.startswith((":intent", ":notices")) for k in journal.cache
                )


def test_recovery_continues_scanning_pins_when_owner_fails(tmp_path, monkeypatch):
    with two_projects(tmp_path) as (calendar, _, author):
        with monkeypatch.context() as patch:

            def stop(*args):
                raise OSError("interrupted")

            patch.setattr(Forge, "_publish", stop)
            assert "interrupted" in author.terminal("ws-gh " + SHIFT).stderr
        assert len(proposals.pending(calendar.store, "staffing")) == 1
        with monkeypatch.context() as patch:
            patch.setattr(proposals, "accept", stop)
            assert "interrupted" in calendar.terminal("ws-gh pr merge 1").stderr
            with pytest.raises(ExceptionGroup, match="calendar"):
                Forge(calendar.store, sessions=PEOPLE).recover()
            assert not proposals.pending(calendar.store, "staffing")
            assert len(proposals.pending(calendar.store, "calendar")) == 1


def test_command_does_not_open_an_unavailable_owner(tmp_path, monkeypatch):
    with two_projects(tmp_path) as (calendar, _, _):
        with monkeypatch.context() as patch:

            def offline(*args):
                raise OSError("interrupted before landing")

            patch.setattr(proposals, "accept", offline)
            assert "interrupted" in calendar.terminal("ws-gh pr merge 1").stderr

    opened = []
    original = Store.open

    def refuse_calendar(store, session, **kwargs):
        if session == "calendar":
            opened.append(session)
            raise OSError("cannot open calendar")
        return original(store, session, **kwargs)

    with Store(tmp_path) as store, store.open("audit") as author:
        forge = Forge(store, sessions=PEOPLE)
        forge.register(author)
        with monkeypatch.context() as patch:
            patch.setattr(Store, "open", refuse_calendar)
            assert gh(author, "issue create -R staffing -t Test")["number"] == 1
            assert not opened
            with pytest.raises(ExceptionGroup, match="calendar"):
                forge.recover()
            assert opened == ["calendar"]
            assert gh(author, "issue list -R staffing")[0]["number"] == 1
        forge.recover()
        assert gh(author, "pr view 1 -R calendar")["state"] == "merged"
