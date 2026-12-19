"""Optional, offline Forge recipe. No Commons or live agent required."""

import json

import pytest

from examples.proposed_changes import Repair
from examples.ws_gh import main
from nontainer import Store
from nontainer.adapters.tools import Toolset
from nontainer.recipes import Forge, compose, proposals
from nontainer.sessions import Sessions
from nontainer.traces import TraceEvent, TraceRun
from nontainer.wsgit import register_wsgit


def gh(ws, command, error=None):
    result = ws.terminal("ws-gh " + command)
    if error is None:
        assert not result.exit_code, result.stderr
        return result.stdout
    assert result.exit_code and error in result.stderr, result


def test_offline_agent_handoff(capsys):
    main()
    output = capsys.readouterr().out
    assert "Review calendar for regressions" in output
    assert "Delegate retained? False" in output
    assert "Checks passed on calendar@" in output
    assert "calendar pr #2 merged" in output
    assert "calendar issue #1 closed" in output
    assert "return end <= start" in output and "Work continued overnight" in output


CREATE = "pr create --base calendar --head repair -t Fix"


@pytest.fixture
def flow():
    with (
        Store(memory=True) as store,
        store.open("calendar") as owner,
        store.open("audit") as author,
        Sessions(author, Repair(store), inbox=author.inbox()) as jobs,
    ):
        owner.files.write("slots.py", "old")
        owner.commit()
        forge = Forge(store, sessions=["calendar", "audit"])
        forge.register(author, calls=jobs.calls)
        answer = jobs.ask(
            "Fix", name="repair", fork_from="calendar", inherit="fresh", wait=True
        )
        assert answer.status == "answered"
        yield forge, author, owner


@pytest.mark.parametrize("flag", ["-R", "--repo"])
def test_pr_owner_selectors_must_agree(flow, flag):
    _, author, owner = flow
    gh(author, f"{CREATE} {flag} audit", "same owner session")
    gh(author, f"{CREATE} {flag} calendar -R calendar", "Duplicate --repo")
    gh(author, f"{CREATE} --base calendar", "Duplicate --base")
    gh(author, "issue create --base calendar -t Fix", "ws-gh issue create")
    assert not owner.inbox().pending()
    result = json.loads(gh(author, f"{CREATE} {flag} calendar --json"))
    assert result["repo"] == "calendar" and result["number"] == 1


def test_action_help_does_not_execute_commands(flow):
    _, author, owner = flow
    assert "--head DELEGATE" in gh(author, "pr create --help")
    assert "same session" in gh(author, f"{CREATE} --help")
    assert "issue create" in gh(author, "issue create -R calendar -t Fix --help")
    assert "checks NUMBER" in gh(author, "pr checks --help")
    gh(author, "issue merge --help", "ws-gh issue create")
    assert not owner.inbox().pending()
    assert not proposals.pending(owner.store, owner.session)
    result = json.loads(gh(author, f"{CREATE} -b --help --json"))
    assert result["body"] == "--help" and result["number"] == 1


def test_fork_provenance_and_decline(flow):
    forge, author, owner = flow
    forge.register(owner, merge=True)
    gh(author, "pr create --head repair -t Wrong", "did not fork")
    gh(owner, CREATE, "your completed")
    gh(author, CREATE)
    gh(author, CREATE, "already covers")
    gh(author, "pr merge 1 -R calendar", "Only the owner")
    gh(owner, "pr merge 1", "pr diff 1")
    assert "return end <= start" in json.loads(gh(owner, "pr diff 1 --json"))["diff"]
    gh(author, "pr close 1 -R calendar")
    gh(owner, "pr merge 1", "Already closed")
    assert not proposals.pending(owner.store, owner.session)
    assert owner.files.read("slots.py") == b"old"


@pytest.mark.parametrize("action", ["close", "merge"])
def test_historical_diff_reads_exact_original_refs_without_approval(flow, action):
    forge, author, owner = flow
    forge.register(owner, merge=True)
    row = json.loads(gh(author, CREATE + " --json"))
    expected = gh(owner, "pr diff 1")
    gh(owner, f"pr {action} 1")
    assert not proposals.pending(owner.store, owner.session)
    owner.files.write("slots.py", "later owner edit")
    owner.commit()
    with owner.store.open("audit.repair", create=False) as child:
        child.files.write("slots.py", "later delegate edit")
        child.commit()
    heads = owner.store.provider.heads()
    assert gh(author, "pr diff 1 -R calendar") == expected
    assert json.loads(gh(owner, "pr diff 1 --json"))["diff"] == expected
    assert owner.store.provider.heads() == heads
    with owner.store.open(
        forge.ledger_for(owner.session), root="/", create=False
    ) as journal:
        assert row["tag"] not in journal.cache.get(":reviews", {})
    gh(owner, "pr checks 1", "Already closed")
    if action == "close":
        gh(owner, "pr merge 1", "Already closed")
    else:
        assert "merged" in gh(owner, "pr merge 1")
        assert owner.store.provider.heads() == heads
    owner.store.delete("audit.repair")
    gh(author, "pr diff 1 -R calendar", "ws-gh pr view 1 -R calendar")
    before = owner.ref
    count = len(author.inbox().pending())
    gh(owner, "pr comment 1 -b Correction")
    assert len(author.inbox().pending()) == count + 1
    assert not author.inbox().drain()
    gh(author, "pr comment 1 -R calendar -b Thanks")
    history = json.loads(gh(owner, "pr view 1 --json"))
    assert history["title"] == row["title"]
    assert history["state"] == ("closed" if action == "close" else "merged")
    assert history["comments"] == [
        {"author": "calendar", "body": "Correction"},
        {"author": "audit", "body": "Thanks"},
    ]
    assert owner.ref == before
    assert not proposals.pending(owner.store, owner.session)
    with owner.store.open(
        forge.ledger_for(owner.session), root="/", create=False
    ) as journal:
        assert row["tag"] not in journal.cache.get(":reviews", {})
    if action == "close":
        gh(owner, "pr merge 1", "Already closed")
    else:
        assert json.loads(gh(owner, "pr merge 1 --json")) == history
        assert owner.ref == before


def test_no_implicit_grant_or_inheritance(flow):
    forge, author, owner = flow
    forge.register(owner)
    gh(author, CREATE)
    gh(owner, "pr diff 1")
    gh(owner, "pr checks 1", "No host check")
    gh(owner, "pr merge 1", "Host approval")
    forked = Toolset(
        owner,
        calls="fork",
        schedules=False,
        terminal_primer=compose(forge.primer, forge.maintainer_primer),
    )
    reply = forked.terminal("ws-gh issue list")
    assert not reply.is_error, reply.text
    reply = forked.terminal("echo details | ws-gh issue create -t Bug -b -")
    assert not reply.is_error, reply.text
    assert "details" in gh(owner, "issue view 2")
    reply = forked.terminal("ws-gh pr merge 1")
    assert reply.is_error and "Host approval" in reply.text
    with owner.fork("copy") as child:
        assert child.terminal("ws-gh --help").exit_code
    assert owner.files.read("slots.py") == b"old"


def test_stale_checks_failed_recheck_and_isolation(flow):
    forge, author, owner = flow

    def check(trial):
        trial.files.write("test-output", "not part of the fix")
        return next(results)

    results = iter([True, False, True])
    forge.check = check
    forge.register(owner, merge=True)
    gh(author, CREATE)
    gh(owner, "pr diff 1")
    gh(owner, "pr merge 1", "pr checks")
    gh(owner, "pr checks 1")
    gh(owner, "pr checks 1", "Checks failed")
    gh(owner, "pr merge 1", "pr checks")
    owner.files.write("unrelated", "keep")
    owner.commit()
    gh(owner, "pr merge 1", "pr diff")
    gh(owner, "pr diff 1")
    gh(owner, "pr checks 1")
    assert json.loads(gh(owner, "pr merge 1 --json"))["state"] == "merged"
    assert owner.files.read("unrelated") == b"keep"
    assert not owner.files.exists("test-output")
    assert not proposals.pending(owner.store, owner.session)


def test_conversation_only_review_survives_reopening_without_grant(flow):
    forge, author, owner = flow
    forge.check = lambda trial: True
    forge.register(owner, merge=True)
    gh(author, CREATE)
    for action in ("diff", "checks"):
        with owner.turn(action, harness="neutral") as turn:
            reviewed = owner.ref
            result = json.loads(gh(owner, f"pr {action} 1 --json"))
            if action == "checks":
                assert result["target"] == str(reviewed)
            turn.complete(
                body=TraceRun(
                    id=action,
                    status="completed",
                    events=(
                        TraceEvent("user", action),
                        TraceEvent("assistant", "Merge this?"),
                    ),
                ).to_dict()
            )
        delta = owner.store.changes(reviewed, owner.ref)
        assert (
            delta.bookkeeping == {"conversation"}
            and not delta.files
            and not delta.cache
        )

    owner.close()
    with forge.store.open("calendar") as reopened:
        forge.register(reopened)
        gh(reopened, "pr merge 1", "Host approval")
    with forge.store.open("calendar") as approved:
        forge.register(approved, merge=True)
        gh(approved, "pr merge 1")
        assert b"return end <= start" in approved.files.read("slots.py")


def test_dirty_owner_and_committed_cache_drift(flow):
    forge, author, owner = flow
    forge.register(owner, merge=True)
    forge.check = lambda trial: True
    gh(author, CREATE)
    gh(owner, "pr diff 1")
    gh(owner, "pr checks 1")
    forge.check = lambda trial: False
    gh(owner, "pr merge 1", "pr checks")
    owner.autocommit = False
    owner.cache["key"] = "changed"
    for action in ("diff", "checks", "merge"):
        gh(owner, f"pr {action} 1", "clean revision")
    owner.commit()
    for action in ("checks", "merge"):
        gh(owner, f"pr {action} 1", "pr diff")
    assert owner.files.read("slots.py") == b"old"


def test_reused_tag_cannot_transfer_review_to_changed_offer(flow):
    forge, author, owner = flow
    forge.register(owner, merge=True)
    gh(author, CREATE)
    gh(owner, "pr diff 1")
    store = forge.store
    (item,) = proposals.pending(store, owner.session)
    info = dict(store.tags.info(item.name).info, summary="Replacement")
    store.tags.delete(item.name)
    store.tags.add(item.result, item.name, info=info)
    gh(owner, "pr merge 1", "closed or changed")
    with store.open(forge.ledger_for(owner.session), root="/", create=False) as journal:
        records = journal.cache[owner.session]
        records[0]["title"] = info["summary"]
        journal.cache[owner.session] = records
        journal.commit()
    gh(owner, "pr merge 1", "pr diff")
    assert owner.files.read("slots.py") == b"old"


def test_merge_refuses_race_after_freshness_check(flow, monkeypatch):
    forge, author, owner = flow
    forge.register(owner, merge=True)
    gh(author, CREATE)
    gh(owner, "pr diff 1")
    accept = proposals.accept

    def race(ws, reviewed):
        ws.files.write("new", "concurrent change")
        ws.commit()
        return accept(ws, reviewed)

    monkeypatch.setattr(proposals, "accept", race)
    assert owner.terminal("ws-gh pr merge 1").exit_code
    assert owner.files.read("new") == b"concurrent change"
    assert owner.files.read("slots.py") == b"old"
    assert "#1  open" in gh(owner, "pr list")


def test_conflict_leaves_owner_clean_and_offer_open(flow):
    forge, author, owner = flow
    forge.register(owner, merge=True)
    gh(author, CREATE)
    owner.files.write("slots.py", "independent work")
    owner.commit()
    head = owner.ref
    gh(owner, "pr diff 1")
    assert owner.terminal("ws-gh pr merge 1").exit_code
    assert owner.ref == head and not owner.uncommitted
    assert owner.files.read("slots.py") == b"independent work"
    assert "#1  open" in gh(owner, "pr list")
    assert proposals.pending(owner.store, owner.session)


def test_restart_preserves_diff_and_discussion_but_requires_review_again(tmp_path):
    people = ["calendar", "audit"]
    with (
        Store(tmp_path) as store,
        store.open("calendar") as owner,
        store.open("audit") as author,
        Sessions(author, Repair(store), inbox=author.inbox()) as jobs,
    ):
        owner.files.write("slots.py", "original")
        owner.index.commit("base")
        forge = Forge(store, sessions=people)
        forge.register(author, calls=jobs.calls)
        forge.register(owner, merge=True)
        answer = jobs.ask(
            "Fix", name="repair", fork_from="calendar", inherit="fresh", wait=True
        )
        gh(author, CREATE)
        jobs.calls.sweep(idle=0, min_age=0)
        assert not store.exists(answer.branch)
        gh(owner, "pr comment 1 -b LGTM")
        original = gh(owner, "pr diff 1")

    with Store(tmp_path) as store, store.open("calendar") as owner:
        forge = Forge(store, sessions=people)
        forge.register(owner, merge=True)
        register_wsgit(owner)
        tag = json.loads(gh(owner, "pr view 1 --json"))["tag"]
        summary = gh(owner, "pr view 1")
        assert "LGTM" in summary and tag in summary
        assert owner.terminal(f"ws-git worktree add inspect {tag}").exit_code == 0
        assert b"end <= start" in owner.files.read("inspect/slots.py")
        assert owner.files.read("slots.py") == b"original"
        assert owner.terminal("ws-git worktree remove inspect").exit_code == 0
        gh(owner, "pr merge 1", "pr diff")
        assert original == gh(owner, "pr diff 1")
        gh(owner, "pr merge 1")
        assert "slots.py" in owner.terminal("ws-git status").stdout
        assert owner.files.read("slots.py").endswith(b"end <= start\n")


def test_author_environment_check_and_owner_receipt(flow):
    from nontainer import EnvironmentRunner, Profile
    from nontainer.apps import enable_apps

    forge, author, owner = flow
    contexts = []

    def profile(ctx):
        contexts.append(ctx)
        return Profile() if ctx.target == "calendar" else None

    forge.check = EnvironmentRunner(profile, configure=enable_apps).check(
        "ws-pytest", "-q"
    )
    forge.register(owner, merge=True)
    gh(author, CREATE)
    owner.files.write(
        "tests/test_owner.py",
        """from slots import available
def test_owner():
    assert available(9,9)
    assert open('status').read() == 'ready'
    open('trial-only','w').write('ok')
""",
    )
    owner.files.write("status", "broken")
    owner.commit()
    before = owner.ref
    failed = author.terminal("ws-gh pr checks 1 -R calendar --json")
    assert failed.exit_code
    result = json.loads(failed.stdout)
    assert result["checks"] == "failed" and result["target"] == str(before)
    assert "test_owner" in result["stdout"]
    assert owner.ref == before and owner.files.read("slots.py") == b"old"
    owner.files.write("status", "ready")
    owner.commit()
    gh(owner, "pr diff 1")
    output = gh(author, "pr checks 1 -R calendar")
    assert "2 passed" in output
    assert contexts[-1].caller == "audit"
    assert contexts[-1].target == "calendar"
    assert contexts[-1].revision == owner.head
    assert not author.terminal("ws-env run true")
    gh(author, "pr merge 1 -R calendar", "Only the owner")
    gh(owner, "pr merge 1", "pr checks")
    gh(owner, "pr checks 1")
    assert contexts[-1].caller == "calendar"
    assert not owner.files.exists("trial-only")
    gh(author, "pr checks 1 -R calendar")
    gh(owner, "pr merge 1")
    assert not owner.files.exists("trial-only")


def test_author_cannot_exercise_legacy_check_or_check_someone_elses_pr(flow):
    from nontainer import EnvironmentRunner, Profile

    forge, author, owner = flow
    forge.check = lambda trial: pytest.fail("legacy check must be owner-only")
    gh(author, CREATE)
    gh(author, "pr checks 1 -R calendar", "Only the owner")
    with owner.store.open("other") as other:
        forge.sessions = (*forge.sessions, "other")
        forge.check = EnvironmentRunner(lambda ctx: Profile()).check("true")
        forge.register(other)
        gh(other, "pr checks 1 -R calendar", "Only the owner")


@pytest.mark.parametrize("sweep", [False, True])
def test_project_snapshot_preserves_external_files(tmp_path, sweep):
    root = "/root/task"

    class MixedRepair:
        def run(self, session, task, *, budget=None):
            with store.open(session, root=root, autocommit=False) as child:
                child.files.write("slots.py", "fixed")
                child.files.remove("obsolete")
                child.files.write("tests/regression", "test")
                child.files.write("/tmp/output", b"\0" * 300_000)
                child.files.write("/dev/null", "discard")
                child.files.write("/root/task-extra/file", "sibling")
                child.files.remove("/other/keep")
                child.commit()
            return "Fixed"

    def check(trial):
        assert trial.files.read("slots.py") == b"fixed"
        assert not trial.files.exists("obsolete")
        assert trial.files.read("tests/regression") == b"test"
        assert trial.files.read("/tmp/output") == b"owner"
        assert trial.files.read("/other/keep") == b"keep"
        assert not trial.files.exists("/dev/null")
        assert not trial.files.exists("/root/task-extra/file")
        return True

    people = ["calendar", "audit"]
    with (
        Store(tmp_path) as store,
        store.open("calendar", root=root) as owner,
        store.open("audit", root=root) as author,
        Sessions(author, MixedRepair(), inbox=author.inbox()) as jobs,
    ):
        owner.files.write("slots.py", "old")
        owner.files.write("obsolete", "remove")
        owner.files.write("/tmp/output", "base")
        owner.files.write("/other/keep", "keep")
        owner.commit()
        forge = Forge(store, sessions=people)
        forge.register(author, calls=jobs.calls)
        answer = jobs.ask(
            "Fix", name="repair", fork_from="calendar", inherit="fresh", wait=True
        )
        assert answer.status == "answered"
        owner.files.write("/tmp/output", "owner")
        owner.commit()
        assert root in gh(author, CREATE)
        gh(author, CREATE, "already covers")
        if sweep:
            jobs.calls.sweep(idle=0, min_age=0)
            assert not store.exists(answer.branch)
        expected = {*people, forge.ledger_for(owner.session)}
        if not sweep:
            expected.add(answer.branch)
        assert set(store.sessions()) == expected

    with Store(tmp_path) as store, store.open("calendar", root=root) as owner:
        forge = Forge(store, sessions=people, check=check)
        forge.register(owner, merge=True)
        row = json.loads(gh(owner, "pr view 1 --json"))
        (item,) = proposals.pending(store, owner.session)
        assert row["root"] == root
        assert row["head"] == str(item.result) == answer.ref
        assert row["snapshot"] == item.tip.commit != item.result.commit
        with store.resolve(item.tip, root=root) as frozen:
            assert frozen.files.read("/tmp/output") == b"base"
            assert frozen.files.read("/other/keep") == b"keep"
            assert not frozen.files.exists("/dev/null")
        diff = gh(owner, "pr diff 1")
        assert "fixed" in diff and "removed /root/task/obsolete" in diff
        assert "/tmp/output" not in diff and "sibling" not in diff
        gh(owner, "pr checks 1")
        gh(owner, "pr merge 1")
        assert check(owner)
        assert owner.log(limit=1)[0].info["source"] == answer.ref
        assert not store.tags.list()
        if sweep:
            gh(owner, "pr diff 1", "Historical diff unavailable")
        else:
            assert gh(owner, "pr diff 1") == diff


def test_project_rejects_empty_cache_and_failed_projection_without_pins(monkeypatch):
    with Store(memory=True) as store, store.open("owner") as owner:
        base = owner.ref
        with owner.fork("delegate") as worker:
            worker.files.write("/tmp/log", "log")
            with pytest.raises(ValueError, match="No file changes"):
                proposals.offer(store, base, worker.ref, "empty", root=owner.root)
            worker.files.write("fix", "new")
            mixed = worker.ref
            worker.cache["key"] = "value"
            worker.commit()
            with pytest.raises(ValueError, match="cache edits"):
                proposals.offer(store, base, worker.ref, "cache", root=owner.root)

            def failed_tag(*args, **kwargs):
                raise ValueError("Tag unavailable")

            monkeypatch.setattr(type(store.tags), "add", failed_tag)
            with pytest.raises(ValueError, match="Tag unavailable"):
                proposals.offer(store, base, mixed, "fix", root=owner.root)
        assert store.sessions() == ["delegate", "owner"]
        assert not store.tags.list()
        assert owner.ref == base


def test_failed_ledger_write_releases_new_proposal(flow, monkeypatch):
    forge, author, owner = flow
    commit = type(owner).commit

    def fail_ledger(ws, *args, **kwargs):
        if (
            ws.session == forge.ledger_for(owner.session)
            and args[0].get("action") == "prepare-pin"
        ):
            raise OSError("Ledger unavailable")
        return commit(ws, *args, **kwargs)

    monkeypatch.setattr(type(owner), "commit", fail_ledger)
    gh(author, CREATE, "Ledger unavailable")
    assert not proposals.pending(forge.store, owner.session)
    assert not gh(author, "pr list -R calendar")


def test_pr_run_requires_separate_owner_grant(flow):
    from nontainer import EnvironmentRunner, Profile

    forge, author, owner = flow
    forge.check = lambda _: True
    with pytest.raises(ValueError, match="environment check"):
        forge.register(owner, pr_run=True)
    forge.check = EnvironmentRunner(lambda ctx: Profile()).check("true")
    forge.register(owner, merge=True)
    gh(author, CREATE)
    gh(owner, "pr diff 1")
    assert "pr run" not in gh(owner, "--help")
    gh(owner, "pr run 1 -- true", "unavailable")
    with owner.store.open("other") as peer:
        forge.sessions = (*forge.sessions, "other")
        forge.register(peer, pr_run=True)
        gh(peer, "pr run 1 -R calendar -- true", "Only the owner")
        assert "pr run" not in gh(peer, "pr view 1 -R calendar")
    with owner.store.open("calendar") as reader:
        forge.register(reader, pr_run=True)
        assert gh(reader, "pr run 1 -- cat slots.py").startswith("def available")
        gh(reader, "pr merge 1", "Host approval")
        forge.check = None
        gh(reader, "pr run 1 -- true", "environment check")


def test_owner_probe_runs_reviewed_candidate_after_delegate_sweep(flow):
    from nontainer import EnvironmentRunner, Profile

    forge, author, owner = flow
    seen = []

    def profile(ctx):
        seen.append((ctx.target, ctx.caller, ctx.revision, ctx.scope.copy_live))
        return Profile()

    forge.check = EnvironmentRunner(profile).check("true", copy_live=True)
    forge.register(owner, merge=True, pr_run=True)
    gh(author, CREATE)
    owner.store.delete("audit.repair")
    assert "pr run NUMBER -- COMMAND" in gh(owner, "pr run --help")
    assert "pr run 1 -- python -" in gh(owner, "pr view 1")
    gh(owner, "pr run 1 --", "COMMAND")
    gh(owner, "pr run 1 python", "number")
    gh(owner, "pr run 1 -- true", "pr diff")
    assert not seen
    gh(owner, "pr diff 1")
    owner.autocommit = False
    owner.files.write("owner.txt", "new")
    gh(owner, "pr run 1 -- true", "clean revision")
    owner.commit()
    gh(owner, "pr run 1 -- true", "pr diff")
    gh(owner, "pr diff 1")
    before = owner.ref
    heads = owner.store.provider.heads()
    out = gh(
        owner,
        """pr run 1 -- python - <<'PY'
from slots import available
assert available(9, 9)
print(open("owner.txt").read())
open("owner.txt", "w").write("scratch")
PY""",
    )
    assert out == "new\n"
    assert seen == [("calendar", "calendar", before.commit, True)]
    # A probe now records the invalidation of any prior check receipt.
    after = owner.store.provider.heads()
    assert after.pop(forge.ledger_for(owner.session)) != heads.pop(
        forge.ledger_for(owner.session)
    )
    assert after == heads
    assert owner.files.read("owner.txt") == b"new"
    assert owner.files.read("slots.py") == b"old"
    gh(owner, "pr merge 1", "pr checks")
    gh(owner, "pr checks 1")
    # A failed probe must stop a subsequent unconditional merge.
    failed = owner.terminal("ws-gh pr run 1 -- cat missing")
    assert failed.exit_code and failed.stderr
    gh(owner, "pr merge 1", "pr checks")
    gh(owner, "pr checks 1")
    blocked = owner.terminal("ws-gh pr run 1 -- false; ws-gh pr merge 1")
    assert blocked.exit_code and "pr checks" in blocked.stderr
    assert owner.ref == before and not owner.uncommitted
    gh(owner, "pr checks 1")
    out = json.loads(gh(owner, "pr run 1 --json -- echo --help --json -R 'a;b'"))
    assert out["stdout"] == "--help --json -R a;b\n"
    assert out["target"] == str(before)
    assert out["exit_code"] == 0 and "checks" not in out
    gh(owner, "pr merge 1")
    assert owner.files.read("slots.py").startswith(b"def available")
    assert "pr run" not in gh(owner, "pr view 1")
    gh(owner, "pr run 1 -- true", "Already closed")


def test_dud_probe_accepts_piped_input_without_dash(tmp_path):
    pytest.importorskip("dud")
    from nontainer import EnvironmentRunner, Profile
    from nontainer.executor_dud import DudExecutor

    with (
        Store(tmp_path) as store,
        store.open(
            "calendar", executor_factory=lambda: DudExecutor(backend="subprocess")
        ) as owner,
        store.open("audit") as author,
        Sessions(author, Repair(store), inbox=author.inbox()) as jobs,
    ):
        owner.files.write("slots.py", "original")
        owner.commit()
        check = EnvironmentRunner(lambda ctx: Profile()).check("true")
        forge = Forge(store, sessions=["calendar", "audit"], check=check)
        forge.register(author, calls=jobs.calls)
        forge.register(owner, pr_run=True)
        jobs.ask("Fix", name="repair", fork_from="calendar", inherit="fresh", wait=True)
        gh(author, CREATE)
        gh(owner, "pr diff 1")
        result = owner.terminal("printf 'example' | ws-gh pr run 1 -- cat")
        assert result.exit_code == 0 and result.stdout == "example", result


def test_owner_view_tracks_the_next_review_step(flow):
    forge, author, owner = flow
    forge.check = lambda _: True
    forge.register(owner, merge=True)
    gh(author, CREATE)
    assert "review" not in json.loads(gh(author, "pr view 1 -R calendar --json"))
    assert "pr diff 1" in gh(owner, "pr view 1")
    gh(owner, "pr diff 1")
    assert "pr checks 1" in gh(owner, "pr view 1")
    gh(owner, "pr checks 1")
    assert "pr merge 1" in gh(owner, "pr view 1")
    owner.files.write("more.txt", "later work")
    owner.commit()
    assert "pr diff 1" in gh(owner, "pr view 1")
