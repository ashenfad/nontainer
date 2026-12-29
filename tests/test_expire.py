"""``Store.expire``: old commits keep their log entry and lose their files.

What ws-git keeps and says is in the shared script corpus
(``expir*`` under ``conformance/wsgit``). These are the store's half.
"""

import time

import pytest
from kvgit import UnknownCommitError

from nontainer import (
    CommitExpiredError,
    CommitNotFoundError,
    NotSupportedError,
    Ref,
    SessionsError,
    Store,
)
from nontainer.schedule_registry import ScheduleRegistry
from nontainer.scheduler import reconcile
from nontainer.sessions import Sessions

DAY = 86400


@pytest.fixture
def store():
    with Store(memory=True) as st:
        yield st


def write(ws, *texts, path="a.txt"):
    """One commit per text; their ids."""
    out = []
    for text in texts:
        ws.files.write(path, text)
        out.append(ws.head)
    return out


def expired(store, session):
    return {c.hash for c in store.repo.log(branch=session) if c.expired}


def test_an_old_commit_keeps_its_entry_and_loses_its_files(store):
    with store.open("main") as ws:
        first, second, third, last = write(ws, "1", "2", "3", "4")
        assert store.expire(older_than=0) >= 2
        assert {first, second} <= expired(store, "main")
        entries = {e.id: e for e in ws.log(kind="all")}
        assert entries[first].expired and not entries[last].expired
        assert ws.files.read("a.txt") == b"4"

        refused = f"commit {first[:7]} has expired: only its log entry is left"
        for read in (
            lambda: ws.checkout(first),
            lambda: ws.diff(first, last),
            lambda: ws.diff(last, first),
            lambda: ws.take(f"main@{first}", paths=["a.txt"]),
            lambda: ws.fork("copy", at=first),
            lambda: store.resolve(f"main@{first}"),
            lambda: store.scratch(f"main@{first}", "copy"),
            lambda: store.changes(f"main@{first}", f"main@{last}"),
            lambda: store.schedules("main", commit=first),
        ):
            with pytest.raises(CommitExpiredError) as said:
                read()
            assert str(said.value) == refused
        assert store.sessions() == ["main"]
        assert issubclass(CommitExpiredError, CommitNotFoundError)


def test_nothing_goes_until_the_session_moved_on_long_enough_ago(store, monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(store.repo, "_now", lambda: now[0])
    with store.open("main") as ws:
        made = []
        for day in range(10):
            made += write(ws, str(day))
            now[0] += DAY
        # Day 9's commit is current. Day 2's gave way to day 3's over a week ago.
        now[0] += 1
        store.expire(older_than=7 * DAY)
        gone = expired(store, "main")
        assert [commit in gone for commit in made] == [True] * 3 + [False] * 7
        ws.checkout(made[3])
        assert ws.files.read("a.txt") == b"3"


def test_keep_takes_every_spelling_of_a_commit(store):
    with store.open("main") as ws:
        a, b, c, d, *_ = write(ws, *"abcdefg")
        keep = [f"main@{a}", f"main@{b[:9]}", Ref("main", c)]
        store.expire(older_than=0, keep=keep)
        store.expire(older_than=0, keep=[*keep[:2], c])
        assert not {a, b, c} & expired(store, "main")
        assert d in expired(store, "main")
        with store.resolve(f"main@{a}") as old:
            assert old.files.read("a.txt") == b"a"
        # It holds for the one call.
        store.expire(older_than=0)
        assert {a, b, c} <= expired(store, "main")


def test_keep_passes_over_what_is_gone_and_refuses_what_is_no_commit(store):
    with store.open("main") as ws:
        first, *_ = write(ws, *"abcd")
        store.expire(older_than=0)
        gone = [f"main@{first}", f"deleted@{first[:7]}", "main@0123456", "0" * 40]
        store.expire(older_than=0, keep=gone)
        for word in ("main", "main@v1", first[:7]):
            with pytest.raises(ValueError):
                store.expire(older_than=0, keep=[word])
        with pytest.raises(TypeError):
            store.expire(older_than=0, keep=f"main@{first}")


@pytest.mark.parametrize("age", [-1, None, "7d", True, float("nan")])
def test_the_age_is_a_number_of_seconds(store, age):
    with store.open("main"), pytest.raises(ValueError):
        store.expire(older_than=age)


def test_releases_and_tags_stay_whole(store):
    with store.open("lib") as ws:
        write(ws, "v1", path="lib/x.txt")
        store.publish(ws, "lib", version="v1", paths=["lib"])
        write(ws, "v2", path="lib/x.txt")
        store.tags.add(ws, "second")
        write(ws, *"345", path="lib/x.txt")
        store.expire(older_than=0)
        with store.tags.at("lib/v1") as old:
            assert old.files.read("lib/x.txt") == b"v1"
        with store.tags.at("second") as old:
            assert old.files.read("lib/x.txt") == b"v2"


def test_a_delegate_can_be_read_and_resumed_after_its_owner_moved_on(store):
    seen = []

    class Runner:
        def run(self, session, task, *, budget=None):
            with store.open(session, create=False) as ws:
                seen.append(ws.files.read("a.txt"))
                write(ws, "draft", task, path="answer.txt")
                ws.index.commit(task)
            return task

    with store.open("other") as other, store.open("home") as ws:
        point, *_ = write(other, "start", "later", "latest")
        write(ws, "mine")
        calls = store.calls("home")
        with Sessions(ws, Runner(), calls=calls, inbox=ws.inbox()) as helper:
            job = helper.ask("look", name="fix", fork_from=f"other@{point}", wait=True)
            write(ws, *"xyz")
            write(other, *"xyz")
            with store.open(job.branch, create=False) as child:
                for text in "pqr":
                    write(child, text, path="after.txt")
                    child.index.commit(text)
            for _ in range(2):
                store.expire(older_than=0)
            assert point not in expired(store, "other")
            base, tip = calls.delegate_refs("fix", parent="home", source="other")
            changed = store.changes(base, tip)
            assert "/workspace/answer.txt" in {f.path for f in changed.files}
            assert helper.ask("again", resume="fix", wait=True).status == "answered"
            assert seen == [b"start", b"start"]


def test_an_offer_can_be_reviewed_after_its_worker_is_gone(store):
    """A tag and the session it was forked from: kvgit keeps where they met."""
    with store.open("owner") as owner:
        write(owner, "old")
        base = owner.ref
        with owner.fork("worker") as worker:
            write(worker, "new")
            store.tags.add(worker, "offer")
            offer = Ref.at_tag("offer", worker.head)
        store.delete("worker", min_age=0)
        write(owner, *"abc", path="other.txt")
        store.expire(older_than=0)
        changed = store.changes(base, offer)
        assert [f.path for f in changed.files] == ["/workspace/a.txt"]


def test_where_a_session_that_went_back_would_merge_from_stays_whole(store):
    with store.open("main") as ws:
        start = write(ws, "start")[0]
        ws.index.commit("start")
        base = ws.head
        with ws.fork("side") as side:
            write(side, "side", path="side.txt")
            side.index.commit("side")
        ws.index.merge("side")
        ws.checkout(base)
        write(ws, *"xyz", path="mine.txt")
        ws.index.commit("mine")
        for _ in range(2):
            store.expire(older_than=0, min_age=0)
        assert start in expired(store, "main")
        assert base not in expired(store, "main")
        out = ws.index.merge("side")
        assert out.auto_merged == ("/workspace/side.txt",)


def test_a_delegate_from_an_expired_commit_says_so(store):
    with store.open("home") as ws:
        first, *_ = write(ws, *"abcd")
        store.expire(older_than=0)
        with Sessions(ws, lambda *_: "ok", inbox=ws.inbox()) as helper:
            with pytest.raises(SessionsError, match="has expired"):
                helper.ask("look", fork_from=f"home@{first}", wait=True)


def test_the_schedules_last_read_are_compared_with_after_expiry(store):
    registry = ScheduleRegistry(store)
    with store.open("home") as ws:
        ws.files.write("cron/job", "every: 1h\ncommand: echo hi\n")
        reconcile(store, "home", registry=registry)
        at = registry.reconciled("home")
        write(ws, *"abcd")
        store.expire(older_than=0)
        assert at not in expired(store, "home")
        store.schedules("home", commit=at)


def test_it_sweeps_what_nothing_reaches(store):
    with store.open("main") as ws, store.open("gone") as gone:
        write(ws, "a")
        head = write(gone, *"abc")[-1]
    store.repo.branches.delete("gone")
    store.expire(older_than=7 * DAY)
    assert store.repo.get_commit(head)  # younger than min_age
    store.expire(older_than=7 * DAY, min_age=0)
    with pytest.raises(UnknownCommitError):
        store.repo.get_commit(head)


def test_backends_with_no_history_have_nothing_to_expire(tmp_path):
    pytest.importorskip("agentfs_sdk")
    with Store(tmp_path, backend="agentfs") as st:
        assert st.expire(older_than=0) == 0


def test_a_store_it_does_not_lay_out_is_refused():
    with Store(provider_factory=lambda name: None) as st:
        with pytest.raises(NotSupportedError):
            st.expire(older_than=0)


def test_a_store_never_written_stays_unwritten(tmp_path):
    with Store(tmp_path / "none") as st:
        assert st.expire(older_than=0) == 0
    assert not (tmp_path / "none").exists()


def ws_git_works(ws, ref):
    """Restore ``ref``, then see that the agent's git still works there."""
    ws.checkout(ref)
    ws.index.status()
    write(ws, "z", path="z.txt")
    ws.index.commit("z")
    status = ws.index.status()
    assert not (status.staged or status.unstaged)


def test_ws_git_works_at_a_restored_tag_or_kept_commit(store):
    with store.open("main") as ws:
        states = {}
        for text in "abcdefgh":
            write(ws, text)
            ws.index.commit(text)
            states[text] = ws.head
            if text == "b":
                ws.tags.add("saved")
        store.expire(older_than=0, keep=[states["d"]])
        ws_git_works(ws, states["b"])
        ws_git_works(ws, states["d"])


@pytest.mark.parametrize("forked", [False, True])
def test_ws_git_works_at_a_recent_state_whose_last_commit_is_old(
    store, monkeypatch, forked
):
    now = [1_800_000_000.0]
    monkeypatch.setattr(store.repo, "_now", lambda: now[0])
    monkeypatch.setattr(time, "time", lambda: now[0])
    with store.open("home") as home:
        write(home, "start", path="start.txt")
        with home.fork("fork") if forked else store.open("main") as ws:
            now[0] += DAY
            write(ws, "1")
            ws.index.commit("one")
            now[0] += 5 * DAY
            recent = write(ws, "m", path="n.txt")[0]
            now[0] += 5 * DAY
            for text in "xyz":
                write(ws, text)
                ws.index.commit(text)
            now[0] += DAY
            write(ws, "n", path="n.txt")
            assert store.expire(older_than=7 * DAY)
            ws_git_works(ws, recent)
