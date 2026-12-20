"""Project routing, discovery without a registry and old handoffs."""

import pytest
from test_forge_recovery import CREATE, PEOPLE, gh, project

from nontainer import Store, WorkspaceError
from nontainer.recipes import Forge, proposals


def test_one_registration_routes_by_target_without_a_catalog(tmp_path):
    with Store(tmp_path) as store, store.open("audit") as author:
        forge = Forge(store, sessions=store.sessions)
        forge.register(author)
        for repo in ("calendar", "team.staff", ".private", "__reports"):
            with store.open(repo):
                pass
            before = store.provider.heads()
            assert forge.records(repo) == []
            assert gh(author, f"pr list -R {repo}") == []
            assert store.provider.heads() == before
            assert gh(author, f"issue create -R {repo} -t {repo}")["number"] == 1
            after = store.provider.heads()
            assert after.keys() - before.keys() == {f".forge.{repo}"}
            assert all(after[k] == value for k, value in before.items())
            rows = forge.records(repo)
            assert rows[0]["repo"] == repo
            rows[0]["comments"].append("host copy")
            assert forge.records(repo)[0]["comments"] == []
        assert not store.exists(".forge")

    with Store(tmp_path) as store, store.open("audit") as author:
        forge = Forge(store, sessions=store.sessions)
        forge.register(author)
        before = store.provider.heads()
        forge.recover()
        assert store.provider.heads() == before
        assert gh(author, "issue create -R calendar -t Second")["number"] == 2
        assert len(forge.records("team.staff")) == 1
        assert (
            "unavailable"
            in author.terminal("ws-gh issue list -R .forge.calendar").stderr
        )
        with store.open(".forge.calendar", root="/") as ledger:
            with pytest.raises(ValueError):
                forge.register(ledger)


def test_unrelated_session_is_never_adopted_or_swept(tmp_path):
    with (
        Store(tmp_path) as store,
        store.open("calendar") as owner,
        store.open(".forge.calendar") as collision,
    ):
        collision.files.write("notes", "not a ledger")
        head = collision.head
        forge = Forge(store, sessions=store.sessions)
        forge.register(owner)
        assert owner.terminal("ws-gh issue create -t Bad").exit_code
        with pytest.raises(WorkspaceError, match="Forge ledger"):
            forge.records("calendar")
        forge.recover()
        assert store.provider.heads()[collision.session] == head
        assert not collision.cache


def test_empty_namespace_and_dotted_names_do_not_alias(tmp_path):
    with Store(tmp_path) as store, store.open("team.app") as owner:
        first = Forge(store, sessions=store.sessions)
        second = Forge(store, sessions=store.sessions, ledger=".team")
        assert first.ledger_for("team.app") != second.ledger_for("app")
        first.register(owner)
        gh(owner, "issue create -t First")
        with store.open("team.app") as other:
            second.register(other)
            assert gh(other, "issue create -t Second")["number"] == 1
        assert first.records(owner.session)[0]["title"] == "First"
        assert second.records(owner.session)[0]["title"] == "Second"
        assert not store.exists(".team")
        with pytest.raises(ValueError, match="reserved"):
            Forge(store, sessions=[], ledger=first.ledger_for("team.app"))


def test_import_scoped_work_once_and_recover_without_visible_projects(tmp_path):
    with Store(tmp_path) as store, store.open("calendar"), store.open("audit"):
        with store.open(".forge") as old:
            old.cache["calendar"] = [
                dict(
                    kind="issue",
                    state="open",
                    number=1,
                    repo="calendar",
                    author="audit",
                    title="Imported",
                    comments=[],
                )
            ]
            old.cache["other"] = [{"title": "Unrelated"}]
            old.cache[":notices:calendar"] = {"event": ("calendar", "calendar", "old")}
            original = old.commit()
        forge = Forge(store, sessions=[])
        assert forge.records("calendar")[0]["title"] == "Imported"
        assert not store.exists(".forge.calendar")
        forge.recover()  # Revocation still retires undeliverable events.
        with store.open(".forge.calendar", root="/", create=False) as journal:
            assert "other" not in journal.cache
            assert ":notices:calendar" not in journal.cache

    with Store(tmp_path) as store, store.open("audit") as author:
        forge = Forge(store, sessions=PEOPLE)
        forge.register(author)
        forge.recover()
        assert not store.inbox("calendar").pending()
        assert gh(author, "issue create -R calendar -t New")["number"] == 2
        assert store.provider.heads()[".forge"] == original
        assert not store.exists(".forge.other")


def test_check_receipt_survives_import_from_shared_ledger(tmp_path):
    with project(tmp_path) as (owner, author, _):
        gh(author, CREATE)
        store = owner.store
        with store.open("calendar") as reviewer:
            forge = Forge(
                store, sessions=PEOPLE, review_policy="v1", check=lambda trial: True
            )
            forge.register(reviewer)
            gh(reviewer, "pr diff 1")
            gh(reviewer, "pr checks 1")
        with (
            store.open(".forge.calendar", root="/") as project_log,
            store.open(".forge") as old,
        ):
            old.cache["calendar"] = [project_log.cache[":record:1"]]
            old.cache[":reviews"] = {**project_log.cache[":reviews"], "foreign": {}}
            old.commit()
        store.delete(".forge.calendar")
        with store.open("calendar") as maintainer:
            forge.register(maintainer, merge=True)
            assert gh(maintainer, "pr merge 1")["state"] == "merged"
        assert not proposals.pending(store, "calendar")
        with store.open(".forge.calendar", root="/") as current:
            assert not current.cache.get(":reviews")


def test_restart_skips_broken_ledger_and_recovers_other_owner(tmp_path, monkeypatch):
    from nontainer.inbox import Inbox

    with Store(tmp_path) as store, store.open("audit") as author:
        forge = Forge(store, sessions=store.sessions)
        forge.register(author)

        def offline(*args, **kwargs):
            raise OSError("offline")

        with monkeypatch.context() as patch:
            patch.setattr(Inbox, "put", offline)
            for repo in ("calendar", "staffing"):
                with store.open(repo):
                    gh(author, f"issue create -R {repo} -t New")

    with Store(tmp_path) as store:
        forge = Forge(store, sessions=store.sessions)
        original = Store.open

        def blocked(self, session, **kwargs):
            if session == ".forge.calendar":
                raise OSError("offline")
            return original(self, session, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Store, "open", blocked)
            with pytest.raises(ExceptionGroup, match="calendar"):
                forge.recover()
            assert len(store.inbox("staffing").pending()) == 1
            assert not store.inbox("calendar").pending()
        forge.recover()
        assert len(store.inbox("staffing").pending()) == 1
        assert len(store.inbox("calendar").pending()) == 1


def test_missing_ledger_does_not_authorize_deleting_pin(tmp_path):
    with project(tmp_path) as (owner, author, _):
        gh(author, CREATE)
        store = owner.store
        store.delete(".forge.calendar")
        with store.open(".forge") as old:
            old.cache["staffing"] = []
            old.commit()
        with pytest.raises(ExceptionGroup, match="calendar"):
            Forge(store, sessions=PEOPLE).recover()
        assert len(proposals.pending(store, "calendar")) == 1
        assert not store.exists(".forge.calendar")


def test_interrupted_seed_never_tears_legacy_import(tmp_path, monkeypatch):
    with Store(tmp_path) as store, store.open("calendar") as owner:
        forge = Forge(store, sessions=PEOPLE)
        forge.register(owner)
        with store.open(".forge") as old:
            old.cache["calendar"] = [
                dict(
                    kind="issue",
                    state="open",
                    number=1,
                    repo="calendar",
                    author="audit",
                    title="Original",
                    comments=[],
                )
            ]
            old.commit()
        with monkeypatch.context() as patch:

            def fail(*args, **kwargs):
                raise OSError("interrupted")

            patch.setattr(type(owner), "commit", fail)
            assert owner.terminal("ws-gh issue list").exit_code
        assert forge.records("calendar")[0]["title"] == "Original"
        assert gh(owner, "issue create -t Second")["number"] == 2
        assert [r["title"] for r in forge.records("calendar")] == ["Original", "Second"]


def test_numbered_operations_leave_unrelated_records_alone(tmp_path, monkeypatch):
    from nontainer.cache import Cache

    with project(tmp_path) as (owner, author, _):
        forge = Forge(owner.store, sessions=PEOPLE)
        gh(author, "issue create -R calendar -t First")

        def trace(method):
            def wrapped(cache, key, *args):
                assert key != ":record:1", "accessed unrelated issue"
                return method(cache, key, *args)

            return wrapped

        with monkeypatch.context() as patch:
            patch.setattr(Cache, "__getitem__", trace(Cache.__getitem__))
            patch.setattr(Cache, "__setitem__", trace(Cache.__setitem__))
            assert gh(author, CREATE)["number"] == 2
            comment = "pr comment 2 -R calendar -b Hello --request-id once"
            assert gh(author, comment) == gh(author, comment)
            assert len(gh(owner, "pr view 2")["comments"]) == 1
            forge.recover()
            gh(owner, "pr close 2")
            assert gh(author, "issue create -R calendar -t Third")["number"] == 3
        assert [r["number"] for r in forge.records("calendar")] == [1, 2, 3]
        assert [r["number"] for r in gh(owner, "issue list")] == [1, 3]


def test_project_list_upgrade_preserves_receipts_and_open_proposals(tmp_path):
    with project(tmp_path) as (owner, author, _):
        forge = Forge(owner.store, sessions=PEOPLE)
        create = CREATE + " --request-id original"
        original = gh(author, create)
        name = forge.ledger_for("calendar")
        # Reproduce the previous per-owner journal with its request receipt.
        with owner.store.open(name, root="/") as ledger:
            ledger.cache[":forge"] = (1, ".forge", "calendar")
            ledger.cache["calendar"] = [ledger.cache.pop(":record:1")]
            del ledger.cache[":count"]
            for key in list(ledger.cache):
                if key.startswith(":open:"):
                    del ledger.cache[key]
            ledger.commit()
            head = ledger.head
        assert forge.records("calendar") == [original]
        assert owner.store.provider.heads()[name] == head
        assert gh(author, create) == original
        forge.recover()
        assert "already covers" in author.terminal("ws-gh " + CREATE).stderr
        gh(owner, "pr close 1")
        assert gh(author, CREATE)["number"] == 2
        gh(owner, "pr comment 1 -b Thanks")
        assert "already covers" in author.terminal("ws-gh " + CREATE).stderr
        assert gh(author, create)["state"] == "closed"
        with owner.store.open(name, root="/") as ledger:
            assert "calendar" not in ledger.cache
            assert ledger.cache[":count"] == 2
