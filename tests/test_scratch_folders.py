"""Scratch folders, whose files are never saved, and /tmp, which is always
there (nontainer/scratch.py)."""

import errno

import pytest

from nontainer import NotSupportedError, PythonConfig, Store
from nontainer.calls import run_forked
from nontainer.ignore import Patterns
from nontainer.providers.kvgit import KvgitProvider
from nontainer.scratch import ScratchFiles, ScratchFS, ScratchState

SCRATCH = {"scratch": ["tmp/"]}


@pytest.fixture
def store():
    with Store(memory=True) as s:
        yield s


@pytest.fixture
def ws(store):
    with store.open("s", **SCRATCH) as w:
        yield w


def sh(ws, script):
    out = ws.terminal(script)
    assert out.exit_code == 0, out.stderr
    return out.stdout


def ever_saved(store, session):
    """Every file or folder any commit of ``session`` ever held."""
    from nontainer.scratch import _path_of

    repo = store.repo
    return {
        path
        for commit in repo.log(branch=session)
        for key in repo.snapshot(commit=commit.hash)
        if (path := _path_of(key))
    }


# -- /tmp ----------------------------------------------------------------


@pytest.mark.parametrize("settings", [{}, SCRATCH])
def test_tmp_is_there_from_the_start_and_in_no_commit(store, settings):
    with store.open("s", **settings) as ws:
        head = ws.head
        assert sh(ws, "ls -d /tmp; ls /; cd /tmp && pwd") == (
            "/tmp\ntmp\nworkspace\n/tmp\n"
        )
        code = "import os; print(os.path.isdir('/tmp'), os.listdir('/tmp'))"
        assert ws.run_python(code).stdout == "True []\n"
        assert sh(ws, "mkdir -p /tmp; rmdir /tmp; ls -d /tmp") == "/tmp\n"
        assert ws.head == head
        assert not ws.uncommitted
        assert "/tmp" not in ever_saved(store, "s")
        sh(ws, "echo hi > /tmp/a")
        assert sh(ws, "cat /tmp/a; rm -r /tmp; ls -d /tmp") == "hi\n/tmp\n"


def test_tmp_is_saved_where_it_is_no_scratch_folder(store):
    with store.open("s") as ws:
        sh(ws, "echo hi > /tmp/a")
    with store.open("s") as ws:
        assert sh(ws, "cat /tmp/a") == "hi\n"


def test_the_flat_layout_has_no_tmp_among_the_agents_files(store):
    with store.open("s", root="/") as ws:
        assert not ws.files.fs.exists("/tmp")
        assert "/tmp" not in sh(ws, "ls /")


def test_a_frozen_snapshot_has_tmp(store):
    with store.open("s", **SCRATCH) as ws:
        ref = ws.ref
    with store.resolve(ref) as snapshot:
        assert snapshot.files.fs.isdir("/tmp")


# -- scratch folders -----------------------------------------------------


def test_scratch_files_read_back_and_are_in_no_commit(store, ws):
    sh(ws, "mkdir -p app/tmp")
    head = ws.head
    for i in range(3):
        ws.files.write("app/tmp/out.js", f"v{i}")
    sh(ws, "mkdir -p /tmp/deep && echo hi > /tmp/deep/a.txt")
    ws.run_python("open('tmp.txt', 'w').write('work')").error is None
    ws.run_python("open('app/tmp/py', 'w').write('from python')")
    assert ws.files.read("app/tmp/out.js") == b"v2"
    assert sh(ws, "cat /tmp/deep/a.txt app/tmp/py; ls app/tmp") == (
        "hi\nfrom pythonout.js\npy\n"
    )
    assert ws.head != head  # tmp.txt is work
    assert not ws.uncommitted
    saved = ever_saved(store, "s")
    assert "/workspace/app/tmp" in saved and "/workspace/tmp.txt" in saved
    assert not [path for path in saved if "/tmp/" in path]


def test_a_call_that_only_wrote_there_makes_no_commit(ws):
    sh(ws, "mkdir tmp")
    head = ws.head
    sh(ws, "echo 1 > tmp/a; echo 2 >> tmp/a; mv tmp/a tmp/b; cp tmp/b tmp/c; rm tmp/b")
    assert ws.head == head
    assert sh(ws, "cat tmp/c; ls tmp") == "1\n2\nc\n"


def test_what_is_moved_or_copied_out_is_saved(store, ws):
    sh(ws, "mkdir -p tmp/d && echo done > tmp/d/x && mv tmp/d kept && cp kept/x tmp/x")
    assert "/workspace/kept/x" in ever_saved(store, "s")
    assert not ws.files.fs.exists("/workspace/tmp/d")


def test_they_go_when_the_session_closes_and_the_folder_stays(store):
    with store.open("s", **SCRATCH) as ws:
        sh(ws, "mkdir -p tmp && echo 1 > tmp/a && echo 1 > /tmp/a")
    with store.open("s", **SCRATCH) as ws:
        assert ws.files.fs.list("/workspace/tmp") == []
        assert ws.files.fs.list("/tmp") == []


def test_a_file_saved_before_is_taken_out_when_it_is_written(store):
    with store.open("s") as plain:
        sh(plain, "mkdir -p tmp && echo old > tmp/a && echo old > tmp/b")
    with store.open("s", **SCRATCH) as ws:
        assert sh(ws, "cat tmp/a") == "old\n"
        sh(ws, "echo new > tmp/a")
        assert sh(ws, "cat tmp/a tmp/b") == "new\nold\n"
    with store.open("s", **SCRATCH) as ws:
        assert ws.files.fs.list("/workspace/tmp") == ["b"]


def test_a_fork_starts_without_them_and_a_checkout_leaves_them(ws):
    sh(ws, "mkdir -p tmp && echo 1 > a.txt && echo 1 > tmp/a")
    at = ws.head
    sh(ws, "echo 2 > a.txt; echo 2 > tmp/a")
    with ws.fork("child") as child:
        assert child.scratch == ("tmp/",)
        assert child.files.fs.list("/workspace/tmp") == []
    ws.checkout(at)
    assert sh(ws, "cat a.txt tmp/a") == "1\n2\n"
    assert "/workspace/tmp/a" not in ws.index.status().added
    with pytest.raises(ValueError, match="scratch folder"):
        ws.index.stage(["/workspace/tmp/a"])


def test_a_merge_and_a_landed_change_bring_none(store):
    with store.open("s") as plain:
        sh(plain, "mkdir -p tmp && echo x > base")
        base = plain.head
        with plain.fork("loose") as loose:
            sh(loose, "echo in > tmp/a && echo in > landed")
            change = loose.head
            loose.index.stage(["/workspace/landed"])
            loose.index.commit("work")
            with store.open("s", **SCRATCH) as ws:
                ws.land(f"s@{base}", f"loose@{change}")
                assert ws.files.exists("landed")
                assert ws.files.fs.list("/workspace/tmp") == []
                sh(loose, "echo in > merged && echo in > tmp/b")
                loose.index.stage(["/workspace/merged", "/workspace/tmp/b"])
                loose.index.commit("more")
                ws.index.stage(["/workspace/base", "/workspace/landed"])
                ws.index.commit("landed")
                ws.index.merge("loose")
                assert ws.files.exists("merged")
                assert ws.files.fs.list("/workspace/tmp") == []


def test_a_file_in_the_folders_place_lets_them_go(ws):
    sh(ws, "echo file > tmp")
    at = ws.head
    sh(ws, "rm tmp && mkdir tmp && echo 1 > tmp/a")
    ws.checkout(at)
    assert sh(ws, "cat tmp") == "file\n"
    sh(ws, "rm tmp && mkdir tmp")
    assert ws.files.fs.list("/workspace/tmp") == []


def test_a_file_named_tmp_is_work(store, ws):
    ws.files.write("tmp", "a file")
    assert "/workspace/tmp" in ever_saved(store, "s")


def test_a_narrowed_session_sees_its_own_without_widening_its_view(ws):
    sh(ws, "mkdir -p tmp && echo a > a.txt && echo b > b.txt && echo p > tmp/p")
    with ws.fork("child", paths=["a.txt"]) as child:
        head, view = child.head, child._view
        assert sh(child, "echo mine > /tmp/mine; cat /tmp/mine; ls /tmp") == (
            "mine\nmine\n"
        )
        sh(child, "echo mine > tmp/mine")
        assert sh(child, "ls; ls tmp") == "a.txt\ntmp\nmine\n"
        assert child.head == head
        assert child._view == view


# -- calls that run on a session of their own ----------------------------


@pytest.mark.parametrize("isolation", ["none", "process"])
def test_a_call_on_a_session_of_its_own_shares_them(store, isolation):
    config = PythonConfig(isolation=isolation)
    with store.open("s", python=config, **SCRATCH) as ws:
        sh(ws, "mkdir -p tmp && echo 1 > tmp/in && ls tmp")
        head = ws.head
        result, landing = run_forked(
            ws,
            "terminal",
            lambda fork: fork.terminal("cat tmp/in && echo 2 > tmp/out && rm tmp/in"),
        )
        assert result.stdout == "1\n" and landing.held is None
        assert sh(ws, "cat tmp/out; ls tmp") == "2\nout\n"
        out = ws.run_python(
            "import os; print(os.listdir('tmp'), open('tmp/out').read())"
        )
        assert out.stdout == "['out'] 2\n\n"
        run_forked(
            ws, "python", lambda fork: fork.run_python("open('/tmp/p','w').write('p')")
        )
        assert sh(ws, "cat /tmp/p") == "p"
        assert ws.head == head


def test_such_a_call_takes_out_a_saved_file_it_writes(store):
    with store.open("s") as plain:
        sh(plain, "mkdir -p tmp && echo old > tmp/a")
    with store.open("s", **SCRATCH) as ws:
        run_forked(ws, "terminal", lambda fork: fork.terminal("echo new > tmp/a"))
        assert sh(ws, "cat tmp/a") == "new\n"
    with store.open("s", **SCRATCH) as ws:
        assert ws.files.fs.list("/workspace/tmp") == []


def test_a_folder_such_a_call_makes_comes_back_with_it(store, ws):
    run_forked(
        ws, "terminal", lambda f: f.terminal("mkdir -p app/tmp && echo 1 > app/tmp/a")
    )
    assert sh(ws, "echo 2 > app/tmp/b && ls app/tmp") == "a\nb\n"
    assert not [path for path in ever_saved(store, "s") if "/tmp/" in path]


def test_a_trial_run_gets_a_copy_and_changes_nothing(ws):
    from nontainer.environments import draft_workspace
    from nontainer.workspace import Profile
    from nontainer.wsenv import EnvironmentRunner

    EnvironmentRunner(lambda ctx: Profile()).register(ws)
    sh(ws, "mkdir -p tmp && echo mine > tmp/a && echo one > kept")
    run = "ws-env run sh -c 'cat tmp/a; echo theirs > tmp/a; cat tmp/a'"
    assert sh(ws, run) == "mine\ntheirs\n"
    # In /tmp too, where such a run has a folder of its own.
    sh(ws, "mkdir -p /tmp/d/empty && echo mine > /tmp/d/a")
    run = "ws-env run sh -c 'cat /tmp/d/a; ls /tmp/d; echo theirs > /tmp/d/a'"
    assert sh(ws, run) == "mine\na\nempty\n"
    assert sh(ws, "cat /tmp/d/a") == "mine\n"
    # Another revision is run as it was saved.
    assert ws.terminal("ws-env run --from s cat tmp/a").exit_code != 0
    assert sh(ws, "cat tmp/a") == "mine\n"

    config = PythonConfig(environments={"live": lambda _: {}, "test": lambda _: {}})
    with ws.fork("drafted") as other:
        settings = Profile.of(other)
    with ws.store.open(
        "drafted", python=config, root=settings.root, **SCRATCH
    ) as author:
        sh(author, "mkdir -p tmp && echo mine > tmp/a && echo mine > /tmp/a")
        for readonly in (True, False):
            with draft_workspace(author, "test", readonly=readonly) as draft:
                both = draft.terminal("cat tmp/a /tmp/a; echo new > /tmp/b; ls /tmp")
                assert both.stdout == "mine\nmine\na\nb\n"
        assert sh(author, "cat tmp/a") == "mine\n"


def test_a_trial_run_gets_a_scratch_folder_within_tmp(store):
    from nontainer.workspace import Profile
    from nontainer.wsenv import EnvironmentRunner

    with store.open("s", scratch=["/tmp/cache/"]) as ws:
        EnvironmentRunner(lambda ctx: Profile()).register(ws)
        sh(ws, "mkdir -p /tmp/cache/d && echo mine > /tmp/cache/d/a")
        assert sh(ws, "ws-env run cat /tmp/cache/d/a") == "mine\n"


def test_a_guest_holding_them_is_not_kept_for_another_session(ws):
    """An executor keeps a finished machine under the commit its files
    are, and no commit holds these."""
    from nontainer.workspace import _state_identity

    head = _state_identity(ws.provider, ws)
    sh(ws, "echo 1 > /tmp/a && mkdir tmp")  # outside the root: no guest has it
    assert head() == ws.head
    sh(ws, "echo 1 > tmp/a")
    assert head() is None
    sh(ws, "rm tmp/a")
    assert head() == ws.head


# -- the limit, and providers that can't ---------------------------------


def test_what_does_not_fit_is_refused_and_nothing_is_lost():
    state = ScratchState({})
    state.patterns, state.files, state.tmp = Patterns(["tmp/"]), ScratchFiles(10), True
    fs = ScratchFS(state)
    fs.write("/tmp/a", b"12345678")
    with pytest.raises(OSError, match="doesn't fit") as refused:
        fs.write("/tmp/b", b"123")
    assert refused.value.errno == errno.ENOSPC
    assert not fs.exists("/tmp/b")
    # What is moved in stays where it was, a folder whole.
    fs.write("/d/1", b"1")
    fs.write("/d/2", b"22")
    for src, dst in (("/d", "/tmp/d"), ("d", "tmp/d")):
        with pytest.raises(OSError, match="doesn't fit"):
            fs.rename(src, dst)
    assert fs.list("/d") == ["1", "2"]
    assert fs.list("/tmp") == ["a"]
    fs.write("/big", b"123")
    with pytest.raises(OSError, match="doesn't fit"):
        fs.rename("/big", "/tmp/big")
    assert fs.read("/big") == b"123"
    # Within the folder it takes no more than before.
    fs.rename("/tmp/a", "/tmp/deep/a")
    fs.rename("/tmp/deep", "/tmp/deeper")
    fs.remove("/tmp/deeper/a")
    fs.rmdir("/tmp/deeper")
    fs.rename("/d", "/tmp/d")
    assert fs.list("/tmp", recursive=True) == ["d", "d/1", "d/2"]


class NoScratch(KvgitProvider):
    keep_scratch = None


def test_a_provider_that_cannot_keep_them_apart_refuses_but_has_tmp():
    make = lambda session: NoScratch.open(None, session=session)  # noqa: E731
    with Store(provider_factory=make) as store:
        with pytest.raises(NotSupportedError, match="scratch="):
            store.open("s", **SCRATCH)
        with store.open("s") as ws:
            assert sh(ws, "echo hi > /tmp/a; cat /tmp/a; ls -d /tmp") == "hi\n/tmp\n"


# -- what an agent is told -----------------------------------------------


def test_the_agent_is_told_what_to_expect_of_tmp(store, ws):
    from nontainer.adapters.render import terminal_description

    assert "Count on it\nonly for this turn" in terminal_description(ws, split=False)
    with store.open("flat", root="/") as flat:
        assert "/tmp" not in terminal_description(flat, split=False)
