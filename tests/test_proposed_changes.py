"""Offline contract for the example recipe. No Commons or model calls."""

from pathlib import Path

import pytest

from nontainer import ChangesTooLarge, HeadMoved, LandConflict, Store, WorkspaceError


@pytest.fixture
def demo(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "examples"))
    import proposed_changes

    return proposed_changes


def write(ws, content, name="slot"):
    ws.files.write(name, content)
    ws.commit()
    return ws.ref


def propose(demo, store, owner):
    base = write(owner, "old")
    with owner.fork("worker", inherit="fresh") as worker:
        tip = write(worker, "new")
        return demo.offer(store, base, tip, "fix")


def test_scripted_reviewer(demo, capsys):
    demo.main()
    output = capsys.readouterr().out
    assert "Delegate retained? False" in output
    assert "Checked adjacent and overlapping bookings" in output
    assert "New work since the review started" in output


def test_tag_is_the_offer_not_the_note_or_moving_branch(demo, tmp_path):
    with Store(tmp_path) as store, store.open("calendar") as owner:
        item = propose(demo, store, owner)
        with store.open("worker", create=False) as worker:
            write(worker, "unreviewed")
        demo.notify(store, item)
        demo.notify(store, item)
        inbox = owner.inbox()
        assert not inbox.drain()
        assert [n.id for n in inbox.drain_opening()] == [item.name]
        inbox.settle()
        assert owner.ref == item.base
        store.delete("worker", min_age=0)
    with Store(tmp_path) as store, store.open("calendar", create=False) as owner:
        assert not owner.inbox().pending()
        assert demo.pending(store, "other") == []
        assert demo.pending(store, "calendar") == [item]
        write(owner, "keep", "other")
        reviewed = demo.review(owner, item)
        assert [f.path for f in reviewed.changes.files] == ["/workspace/slot"]
        with demo.preview(store, reviewed.target, reviewed.changes) as trial:
            assert trial.files.read("slot") == b"new"
            assert trial.files.read("other") == b"keep"
            write(trial, "test output", "temporary")
        assert store.sessions() == ["calendar"]
        assert owner.files.read("slot") == b"old"
        assert demo.accept(owner, reviewed) == owner.head
        assert owner.files.read("slot") == b"new"
        assert owner.files.read("other") == b"keep"
        assert not owner.files.exists("temporary")
        assert owner.log(limit=1)[0].info["proposal"] == item.name
        demo.close(store, item)
        assert not demo.pending(store, "calendar")
        assert owner.files.read("slot") == b"new"


def test_stale_decision_requires_new_review(demo):
    with Store(memory=True) as store, store.open("calendar") as owner:
        item = propose(demo, store, owner)
        old = demo.review(owner, item)
        head = write(owner, "unrelated", "other")
        with pytest.raises(HeadMoved):
            demo.accept(owner, old)
        assert owner.ref == head
        assert demo.accept(owner, demo.review(owner, item))
        # A fresh inspection after a crash can recognize an already-applied edit.
        assert demo.accept(owner, demo.review(owner, item)) is None


def test_conflict_cannot_dirty_owner(demo):
    with Store(memory=True) as store, store.open("calendar") as owner:
        item = propose(demo, store, owner)
        head = write(owner, "competing")
        check = demo.review(owner, item)
        with (
            pytest.raises(LandConflict),
            demo.preview(store, check.target, check.changes),
        ):
            pytest.fail("conflicting preview")
        assert store.sessions() == ["calendar", "worker"]
        with pytest.raises(LandConflict):
            demo.accept(owner, check)
        assert owner.ref == head
        assert owner.files.read("slot") == b"competing"
        assert demo.pending(store, "calendar") == [item]


def test_decline_and_wrong_owner(demo):
    with Store(memory=True) as store, store.open("calendar") as owner:
        item = propose(demo, store, owner)
        check = demo.review(owner, item)
        with store.open("other") as other:
            with pytest.raises(ValueError):
                demo.review(other, item)
            with pytest.raises(ValueError):
                demo.accept(other, check)
        demo.close(store, item)
        assert not store.tags.list()
        with pytest.raises(ValueError):
            demo.accept(owner, check)
        assert owner.ref == item.base


def test_non_code_and_large_changes_are_refused_before_tagging(demo):
    with Store(memory=True) as store, store.open("calendar") as owner:
        base = write(owner, "old")
        with owner.fork("worker", inherit="fresh") as worker:
            with pytest.raises(ValueError):
                demo.offer(store, base, worker.ref, "empty")
            worker.cache["counter"] = 1
            with pytest.raises(ValueError):
                demo.offer(store, base, write(worker, "new"), "mixed")
            with pytest.raises(ChangesTooLarge):
                demo.offer(store, base, write(worker, "x" * 300000), "too big")
        assert not store.tags.list()


def test_owner_disappeared(demo):
    with Store(memory=True) as store:
        with store.open("calendar") as owner:
            item = propose(demo, store, owner)
        store.delete("calendar")
        with store.open("calendar") as replacement:
            write(replacement, "new incarnation")
            with pytest.raises(WorkspaceError):
                demo.review(replacement, item)
        demo.close(store, item)


def test_revision_is_a_new_offer_and_cancels_only_old_notice(demo):
    with Store(memory=True) as store, store.open("calendar") as owner:
        one = propose(demo, store, owner)
        demo.notify(store, one)
        stale = demo.review(owner, one)
        with store.open("worker", create=False) as worker:
            two = demo.offer(store, one.base, write(worker, "revised"), "v2")
        demo.notify(store, two)
        demo.close(store, one, inbox=owner.inbox())
        assert [n.id for n in owner.inbox().pending()] == [two.name]
        assert demo.pending(store, owner.session) == [two]
        with pytest.raises(ValueError):
            demo.accept(owner, stale)
        demo.accept(owner, demo.review(owner, two))
        assert owner.files.read("slot") == b"revised"


def test_dirty_owner_cannot_accept_or_preview_uncommitted_changes(demo):
    with Store(memory=True) as store, store.open("calendar", autocommit=False) as owner:
        item = propose(demo, store, owner)
        reviewed = demo.review(owner, item)
        owner.files.write("another", "unfinished")
        with pytest.raises(ValueError):
            demo.review(owner, item)
        with pytest.raises(WorkspaceError):
            demo.accept(owner, reviewed)
        assert owner.files.read("slot") == b"old"
        assert owner.files.read("another") == b"unfinished"


def test_script_can_rehearse_a_change_without_any_proposal(demo):
    with Store(memory=True) as store, store.open("app", root="/project") as owner:
        base = write(owner, "v1", "version.txt")
        with store.scratch(base, "update", root=owner.root) as worker:
            result = write(worker, "v2", "version.txt")
        changes = store.changes(base, result)
        current = write(owner, "other", "notes")
        with pytest.raises(RuntimeError, match="failed check"):
            with demo.preview(store, current, changes, root=owner.root) as trial:
                assert trial.files.read("version.txt") == b"v2"
                assert trial.files.read("notes") == b"other"
                raise RuntimeError("failed check")
        assert store.sessions() == ["app", "update"]
        assert not store.tags.list()
        assert owner.ref == current
        assert owner.files.read("version.txt") == b"v1"
