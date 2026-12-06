"""DudExecutor delta suite: the dud-backed workspace.

Two kinds of assertion live here: (1) the executor seam holds — the
same Workspace contract (results, commits, history, checkout,
fork) over a real machine; (2) the INTENDED divergences from
LocalExecutor are pinned as facts, not left as surprises (merged
stderr, codec-narrowed namespace, opaque-bytes cache host-side,
real-bash constructs termish rejects).

Requires the ``dud`` extra; skipped when it isn't installed.

These pin ``backend="subprocess"`` explicitly. It is NOT the default
(that's ``"vm"``, a real boundary) — it's the only rung that runs
without a hypervisor, which is what makes the seam testable in CI. The
choice is spelled out at every site so no test quietly depends on a
zero-isolation default.
"""

import json
import os

import pytest

from nontainer import ArtifactPath, Mount, Workspace
from nontainer.providers import KvgitProvider

pytest.importorskip("dud")

from nontainer.executor_dud import DudExecutor  # noqa: E402


@pytest.fixture
def ws():
    w = Workspace(
        KvgitProvider.open(None, session="dud-test"),
        executor=DudExecutor(backend="subprocess"),
    )
    try:
        yield w
    finally:
        w.close()


# -- terminal basics ---------------------------------------------------------


def test_terminal_basics(ws):
    r = ws.terminal("echo hello > greet.txt; cat greet.txt")
    assert r, r.stdout
    assert r.stdout.strip() == "hello"
    assert r.exit_code == 0
    # the guest write landed in the PROVIDER (diff absorbed), not just
    # in the guest scratch dir
    assert ws.files.fs.read("/workspace/greet.txt").strip() == b"hello"
    # ...and was committed by the normal autocommit flow
    assert r.commit is not None


def test_terminal_failure_contract(ws):
    """Match LocalExecutor's failure contract: command failure is a
    result, never an exception — exit codes carry through (127 for
    not-found, bash and termish agree). Delta: the message rides the
    merged transcript (stdout), not stderr."""
    r = ws.terminal("definitely_not_a_command_xyz")
    assert not r
    assert r.exit_code == 127
    assert "not found" in (r.stdout + r.stderr)


def test_real_bash_upgrade_command_substitution(ws):
    """The fidelity dividend: $(...) is real bash, which termish's
    parser rejects — the exact class of construct dud exists for."""
    r = ws.terminal("echo $(printf up)grade")
    assert r, r.stdout
    assert r.stdout.strip() == "upgrade"


def test_a_cd_lasts_for_its_call_only(ws):
    r = ws.terminal("mkdir -p sub && cd sub && echo x > here.txt")
    assert r.cwd == "/workspace/sub"  # the mirror, once sub/ holds a file
    assert ws.files.fs.read("/workspace/sub/here.txt").strip() == b"x"
    root = ws.terminal("pwd").stdout.strip()
    assert not root.endswith("/sub")
    assert ws.files.fs.getcwd() == "/workspace"


def test_a_call_given_a_cwd_starts_there_and_the_next_starts_at_the_root(ws):
    ws.terminal("mkdir -p a/b && echo x > a/b/f.txt")
    r = ws.terminal("pwd && cd b && pwd", cwd="a")
    first, second = r.stdout.split()
    assert first.endswith("/a") and second.endswith("/a/b")
    assert r.cwd == "/workspace/a/b"
    assert ws.files.fs.getcwd() == "/workspace"
    # the guest shell was left in a/b; the next call starts at the root,
    # and so does a python call, which starts wherever the guest shell
    # stands
    root = ws.terminal("pwd").stdout.strip()
    assert not root.endswith(("/a", "/b"))
    ws.terminal("cd b", cwd="a")
    here = ws.run_python("import os\nprint(os.getcwd())").stdout.strip()
    # python reports the resolved path (macOS: /var is /private/var)
    assert os.path.realpath(here) == os.path.realpath(root)


def test_python_reports_where_its_chdir_took_it(ws):
    """The runner's os.chdir never moves the host fs, so the guest says
    where it ended, on a binding the agent can't write."""
    from nontainer.adapters.tools import Toolset

    ws.terminal("mkdir -p a && echo x > a/f.txt")
    r = ws.run_python("import os\nos.chdir('a')")
    assert r, r.error
    assert r.cwd == "/workspace/a"
    assert "__nt_cwd__" not in r.namespace
    r = ws.run_python("__nt_cwd__ = '/etc'\nimport os")
    assert r.cwd == "/workspace"
    here = ws.run_python("import os\nprint(os.getcwd())").stdout.strip()
    assert not here.endswith("/a")
    out = Toolset(ws).run_python("import os\nos.chdir('a')")
    assert "cwd isn't kept between calls" in out.text


def test_python_given_a_cwd_starts_there_on_the_guest(ws):
    # a file, so the directory reaches the host: an empty one made on the
    # guest is not in the harvest
    ws.terminal("mkdir -p a/b && echo x > a/b/f.txt")
    r = ws.run_python("import os\nprint(os.getcwd())", cwd="a/b")
    assert r, r.error
    assert r.stdout.strip().endswith("/a/b")
    assert ws.files.fs.getcwd() == "/workspace"


def test_a_cd_into_a_new_empty_directory_lasts_for_its_call_only(ws):
    """The host never sees the empty directory, so it cannot follow the
    guest into it; the guest is moved back before the next call."""
    root = os.path.realpath(ws.terminal("pwd").stdout.strip())
    r = ws.terminal("mkdir e && cd e && pwd")
    assert r.stdout.strip().endswith("/e") and r.cwd == "/workspace/e"
    assert os.path.realpath(ws.terminal("pwd").stdout.strip()) == root
    here = ws.run_python("import os\nprint(os.getcwd())").stdout.strip()
    assert os.path.realpath(here) == os.path.realpath(root)


# -- python ------------------------------------------------------------------


def test_run_python_namespace_roundtrip(ws):
    r = ws.run_python("x = {'a': 1}\ny = [1, 2, 3]\nz = 'hi'\nprint(z)")
    assert r, r.error
    assert "hi" in r.stdout
    assert r.namespace["x"] == {"a": 1}
    assert r.namespace["y"] == [1, 2, 3]
    assert r.namespace["z"] == "hi"


def test_python_error_is_a_result(ws):
    r = ws.run_python("boom = 1\nraise ValueError('nope')")
    assert not r
    assert r.error is not None and "ValueError" in r.error and "nope" in r.error


def test_files_shared_between_shell_and_python(ws):
    ws.terminal("echo data > in.txt")
    r = ws.run_python("content = open('in.txt').read().strip()")
    assert r, r.error
    assert r.namespace["content"] == "data"
    r2 = ws.run_python("open('out.txt', 'w').write('py')")
    assert r2, r2.error
    assert r2.commit is not None  # the write dirtied the provider
    assert ws.terminal("cat out.txt").stdout.strip() == "py"
    assert ws.files.fs.read("/workspace/out.txt") == b"py"


def test_host_write_visible_in_guest(ws):
    """write_file goes behind the executor's back; sync() re-materializes."""
    ws.files.write("seeded.txt", "from host")
    r = ws.terminal("cat seeded.txt")
    assert r.stdout.strip() == "from host"


def test_raw_fs_write_visible_in_guest(ws):
    """The ``ws.files.fs`` escape hatch syncs too — no intervening write.

    ``ws.files.fs`` writes straight into the provider, so before the syncing
    wrapper the guest kept serving its stale baseline and this ``cat``
    reported "No such file or directory". It surfaced only if some
    OTHER path happened to sync first, which made it nondeterministic
    (see ``_SyncingFS``). LocalExecutor cannot catch this — it holds no
    second copy — so the test has to live on a dud rung."""
    ws.files.fs.write("/workspace/raw.txt", b"straight to the provider")
    r = ws.terminal("cat raw.txt")
    assert r.stdout.strip() == "straight to the provider"


def test_raw_fs_write_visible_to_python_too(ws):
    """Same guarantee on the python chokepoint, not just the shell."""
    ws.files.fs.write("/workspace/raw2.txt", b"seen by python")
    r = ws.run_python("print(open('raw2.txt').read())")
    assert r, r.error
    assert "seen by python" in r.stdout


def test_host_writes_sync_once_not_per_write(ws):
    """Laziness is the point: sync() re-pushes the WHOLE tree, so an
    N-file seeding loop must cost one push, not N. Guards against a
    well-meaning revert to eager syncing on every write."""
    calls = []
    real_sync = ws.runtime.executor.sync
    ws.runtime.executor.sync = lambda: (calls.append(1), real_sync())[1]
    try:
        for i in range(5):
            ws.files.fs.write(f"/workspace/seed{i}.txt", b"x")
        ws.files.write("seed5.txt", "x")
        assert calls == []  # nothing pushed yet
        r = ws.terminal("ls seed*.txt | wc -l")
        assert len(calls) == 1  # exactly one, at first use
        assert r.stdout.strip() == "6"
        ws.terminal("true")
        assert len(calls) == 1  # and not again while clean
    finally:
        ws.runtime.executor.sync = real_sync


def test_failed_sync_stays_stale_and_retries(ws):
    """A sync that raises must not consume the stale mark.

    The flag clears BEFORE the push (so a write landing mid-sync
    re-flags and earns its own). If the push then fails, the guest is
    exactly as stale as it was — leaving the flag clear would make the
    caller's retry skip the sync and run against the old tree,
    believing itself current. DudExecutor.sync recovers a LOST session
    itself; what reaches here is the harder class (tree read, archive,
    wire), where retrying is the whole point (PR #23 review)."""
    ws.files.fs.write("/workspace/late.txt", b"arrived")
    assert ws.runtime.stale

    boom = RuntimeError("push failed")
    real_sync = ws.runtime.executor.sync
    ws.runtime.executor.sync = lambda: (_ for _ in ()).throw(boom)
    try:
        with pytest.raises(RuntimeError, match="push failed"):
            ws.terminal("cat late.txt")
        assert ws.runtime.stale, "a failed sync consumed the mark"
    finally:
        ws.runtime.executor.sync = real_sync

    # the retry syncs for real and sees the write
    assert ws.terminal("cat late.txt").stdout.strip() == "arrived"


def test_failed_close_sync_parks_without_an_affinity_tag():
    """A diverged tree must never park under a valid head tag.

    close() swallows a failing sync by contract (close must not
    raise), so without this guard the guest would park diverged while
    _head() named a real commit — the provider is clean after
    write_file's autocommit. A later affinity resume would trust
    that tag, skip the push, and serve stale files with no error
    anywhere. Untagged costs one push instead (PR #23 review)."""
    ex = DudExecutor(backend="subprocess")
    ws = Workspace(KvgitProvider.open(None, session="dud-park-guard"), executor=ex)
    ws.terminal("echo base > f.txt")  # clean, committed, tree in sync

    ws.files.write("host.txt", "never pushed")  # marks stale
    assert ws.head is not None  # committed: _head() would yield a real tag
    # Fail at the WIRE, inside the real _push_tree — patching the whole
    # method out would skip the very marking under test.
    session = ex._session
    session.push_tree = lambda _payload: (_ for _ in ()).throw(
        RuntimeError("wire down")
    )

    ws.close()  # must not raise, despite the failing sync

    assert ex._tree_stale, "a failed push must leave the tree marked"
    assert getattr(session, "park_state", "unset") is None, (
        f"diverged tree parked under tag {session.park_state!r} — a future "
        "affinity resume would skip the push and serve stale files"
    )


# -- versioning over dud diffs (the point of the whole design) ---------------


def test_commit_restore_history(ws):
    r1 = ws.terminal("echo one > f.txt")
    cp1 = r1.commit
    assert cp1 is not None
    r2 = ws.terminal("echo two > f.txt")
    assert r2.commit is not None and r2.commit != cp1
    entries = list(ws.log())
    assert entries[0].id == r2.commit
    assert any(e.info.get("tool") == "terminal" for e in entries)

    landed = ws.checkout(cp1)
    # the checkout APPENDED: the head moved forward to reach the past,
    # and the turn it stepped off is still in the log
    assert landed == ws.head and landed != cp1
    assert {cp1, r2.commit} <= {e.id for e in ws.log()}
    # provider is back...
    assert ws.files.fs.read("/workspace/f.txt").strip() == b"one"
    # ...and so is the GUEST's view (sync re-materialized it)
    assert ws.terminal("cat f.txt").stdout.strip() == "one"


def test_read_only_calls_do_not_commit(ws):
    ws.terminal("echo x > f.txt")
    head = ws.head
    r = ws.terminal("ls")
    assert r.commit is None
    assert ws.head == head


def test_fork():
    """Fork = provider branch + a fresh dud session pointed at it
    (workspaces own their executor, so the fork gets its own guest)."""
    provider = KvgitProvider.open(None, session="dud-fork")
    ws = Workspace(provider, executor=DudExecutor(backend="subprocess"))
    try:
        ws.terminal("echo base > shared.txt")
        child_provider = provider.fork("dud-fork-child")
        child = Workspace(child_provider, executor=DudExecutor(backend="subprocess"))
        try:
            assert child.terminal("cat shared.txt").stdout.strip() == "base"
            child.terminal("echo kid > kid.txt")
            assert child.files.fs.exists("/workspace/kid.txt")
            assert not ws.files.fs.exists("/workspace/kid.txt")  # branches independent
        finally:
            child.close()
    finally:
        ws.close()


def test_fork_inherits_executor_factory(tmp_path):
    """With ``executor_factory``, ``ws.fork()`` builds the fork on the
    SAME executor kind (a fresh dud guest), so a whole session lineage
    runs on dud — what studio's fork-a-session needs. Contrast with
    ``test_fork``, which wires each side by hand. ``store=tmp_path``
    keeps this off the default on-disk store."""
    from nontainer import workspace

    ws = workspace(
        "dud-factory-parent",
        store=tmp_path,
        executor_factory=lambda: DudExecutor(backend="subprocess"),
    )
    try:
        ws.terminal("echo base > shared.txt")
        # real-bash construct termish rejects — proves the fork is dud,
        # not a silent LocalExecutor fallback
        child = ws.fork("dud-factory-child")
        try:
            assert child.terminal("cat shared.txt").stdout.strip() == "base"
            r = child.terminal("echo $(echo nested)")  # command substitution
            assert r.stdout.strip() == "nested"
            child.terminal("echo kid > kid.txt")
            assert not ws.files.fs.exists("/workspace/kid.txt")
        finally:
            child.close()
    finally:
        ws.close()


# -- cache: same keyspace, opaque bytes host-side ----------------------------


def test_cache_guest_roundtrip_and_host_opacity(ws):
    r = ws.run_python("cache['k'] = {'a': 1}")
    assert r, r.error
    assert r.commit is not None  # cache write-back is staged + committed
    # guest round-trips its own pickle
    r2 = ws.run_python("w = cache['k']['a']")
    assert r2, r2.error
    assert r2.namespace["w"] == 1
    # INTENDED delta: host-side reads of guest-written keys are opaque
    # pickle bytes — the host never unpickles guest bytes (dud DESIGN,
    # "no pickle ever crosses this boundary" — host-bound direction)
    assert isinstance(ws.cache["k"], bytes)


def test_cache_host_seeded_value_reaches_guest(ws):
    ws.cache["seed"] = {"n": 5}  # host-side rich value
    r = ws.run_python("v = cache['seed']['n']")
    assert r, r.error
    assert r.namespace["v"] == 5


def test_cache_survives_restore(ws):
    r1 = ws.run_python("cache['stage'] = 'first'")
    r2 = ws.run_python("cache['stage'] = 'second'")
    assert r1.commit and r2.commit
    ws.checkout(r1.commit)
    r = ws.run_python("s = cache['stage']")
    assert r.namespace["s"] == "first"


# -- surfaces that stay local-only --------------------------------------------


# -- apps under dud (the webapp loop): full dispatch over a real machine -----
#
# What crosses the executor boundary: Request rides IN as a host→guest
# pickle (the safe direction); a Response return crosses OUT reconstructed
# from the view's contract classes; cache read-through works; read-only
# GET is enforced (cache write raises; a fs write is rejected via the
# diff); a mutating handler's writes are absorbed into the provider. The
# apps.md-recommended pattern — state in cache/an external store, not the
# VFS — works fully. (Absolute VFS paths like ``/app/x`` in a handler's
# own fs writes are a rung-1 limitation: no chroot, so ``/app`` hits the
# real root; the VM rungs mount the workspace at ``/``. Relative writes
# resolve against the guest cwd and work — see below.)

_APP_HANDLER = b"""
def get(req):
    return {"names": cache.get("names", []), "path": req.path, "q": req.params.get("q")}

def post(req):
    names = cache.get("names", [])
    names.append(req.require("name"))
    cache["names"] = names
    return Response(status=201, body={"n": len(names)})
"""


def _seed_app(ws, name="names.py", src=_APP_HANDLER):
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.write(f"/workspace/app/api/{name}", src)
    ws.commit()


def test_apps_dispatch_under_dud(ws):
    """The whole cache-based apps loop over a real machine: Request in,
    Response out, read-only GET, mutating POST — all across the boundary."""
    import json

    from nontainer.apps import enable_apps, request

    _seed_app(ws)
    runtime = enable_apps(ws)
    try:
        r = runtime.dispatch(request("POST", "/api/names", body=b'{"name": "amy"}'))
        assert r.status == 201, r.content  # Response(status=201) crossed back
        assert json.loads(r.content) == {"n": 1}

        r = runtime.dispatch(request("GET", "/api/names?q=hi"))
        assert r.status == 200
        body = json.loads(r.content)
        assert body["names"] == ["amy"]  # POST's cache write persisted
        assert body["path"] == "/api/names" and body["q"] == "hi"  # Request fields
    finally:
        runtime.close()


class _Rows:
    """A host object a handler writes to: one public method."""

    def __init__(self):
        self.rows = []

    def add(self, value):
        self.rows.append(value)
        return len(self.rows)


def test_a_bound_request_reaches_the_other_host_object_under_dud():
    """test_app's bind on this rung: the guest global is rebound before
    the host module is built from the globals, so the bare name and the
    import hand the handler the same (other) object, and the next
    request reads the real one again."""
    from nontainer import PythonConfig
    from nontainer.apps import enable_apps, request

    stores = {"db": _Rows(), "testdb": _Rows()}
    w = Workspace(
        KvgitProvider.open(None, session="dud-bind"),
        executor=DudExecutor(backend="subprocess"),
        python=PythonConfig(host_objects=stores),
    )
    try:
        _seed_app(
            w,
            "b.py",
            b"from host import db as imported\n"
            b"def post(req):\n"
            b"    db.add('bare')\n"
            b"    imported.add('import')\n"
            b"    return {'ok': True}\n",
        )
        runtime = enable_apps(w)
        r = runtime.dispatch(request("POST", "/api/b"), bind={"db": "testdb"})
        assert r.status == 200, r.content
        assert stores["testdb"].rows == ["bare", "import"]
        assert stores["db"].rows == []
        assert runtime.dispatch(request("POST", "/api/b")).status == 200
        assert stores["db"].rows == ["bare", "import"]
        runtime.close()
    finally:
        w.close()


def test_apps_readonly_get_rejects_cache_write(ws):
    """A GET that writes the cache hits the read-only view → 500."""
    from nontainer.apps import enable_apps, request

    _seed_app(ws, "w.py", b"def get(req):\n    cache['x'] = 1\n    return {}\n")
    runtime = enable_apps(ws)
    try:
        assert runtime.dispatch(request("GET", "/api/w")).status == 500
        assert "x" not in ws.cache  # nothing leaked
    finally:
        runtime.close()


def test_apps_readonly_get_rejects_fs_write(ws):
    """A GET that writes the fs (relative path): the write lands in the
    guest, dispatch rejects the non-empty diff → 500, nothing absorbed."""
    from nontainer.apps import enable_apps, request

    _seed_app(
        ws,
        "w.py",
        b"def get(req):\n    open('sneak.txt','w').write('x')\n    return {}\n",
    )
    runtime = enable_apps(ws)
    try:
        assert runtime.dispatch(request("GET", "/api/w")).status == 500
        assert not ws.files.fs.exists("/sneak.txt")  # discarded, not absorbed
    finally:
        runtime.close()


def test_apps_readonly_handlers_refuse_a_posts_writes(ws):
    """Under AppsConfig.readonly_handlers a POST gets the view a GET
    does: a cache write raises in the guest, a file write is rejected
    after the call, and neither lands. A granted host object still
    writes."""
    from nontainer import PythonConfig
    from nontainer.apps import AppsConfig, enable_apps, request

    class Db:
        def __init__(self):
            self.names = []

        def add(self, name: str) -> None:
            self.names.append(name)

    db = Db()
    w = Workspace(
        KvgitProvider.open(None, session="dud-readonly"),
        executor=DudExecutor(backend="subprocess"),
        python=PythonConfig(host_objects={"db": db}),
    )
    try:
        _seed_app(w, "c.py", b"def post(req):\n    cache['x'] = 1\n    return {}\n")
        _seed_app(
            w,
            "f.py",
            b"def post(req):\n    open('sneak.txt','w').write('x')\n    return {}\n",
        )
        _seed_app(
            w,
            "d.py",
            b"def post(req):\n    db.add('ada')\n    return {'ok': True}\n",
        )
        runtime = enable_apps(w, AppsConfig(readonly_handlers=True))
        assert runtime.dispatch(request("POST", "/api/c")).status == 500
        assert "x" not in w.cache
        assert runtime.dispatch(request("POST", "/api/f")).status == 500
        assert not w.files.fs.exists("/workspace/sneak.txt")
        assert runtime.dispatch(request("POST", "/api/d")).status == 200
        assert db.names == ["ada"]
        log = w.files.fs.read("/workspace/app/logs/api.log").decode()
        assert log.count("whatever the verb") == 2
    finally:
        w.close()


def test_apps_mutating_handler_absorbs_fs_write(ws):
    """A POST writing a relative path lands in the provider, like
    LocalExecutor's write-through (visible in ws.files.fs afterward)."""
    from nontainer.apps import enable_apps, request

    _seed_app(
        ws,
        "mk.py",
        b"def post(req):\n    open('made.txt','w').write('hi')\n    return {'ok': True}\n",
    )
    runtime = enable_apps(ws)
    try:
        assert runtime.dispatch(request("POST", "/api/mk")).status == 200
        assert ws.files.fs.read("/workspace/made.txt") == b"hi"
    finally:
        runtime.close()


def test_handler_traceback_names_the_handler_line(ws):
    """The twin of the local rung's `line 3`: a guest exec compiles
    scaffolding ahead of the handler — the pickled-inputs prelude, the
    contract-class bootstrap, the host module — and the line numbers it
    reports run that far ahead of the ones the agent counted in the
    file. The api.log entry is the agent's documented repair loop, so it
    names the agent's line."""
    from nontainer.apps import enable_apps, request

    _seed_app(
        ws,
        "boom.py",
        b"def get(req):\n    rows = []\n    return rows[0]\n",
    )
    runtime = enable_apps(ws)
    try:
        assert runtime.dispatch(request("GET", "/api/boom")).status == 500
        log = ws.files.fs.read("/workspace/app/logs/api.log").decode()
        assert "IndexError" in log
        assert "line 3" in log, log  # `return rows[0]`, as written
    finally:
        runtime.close()


def test_handler_traceback_is_readable_from_the_terminal(ws):
    """The audited regression, end to end.

    ``AppRuntime._log`` writes through ``ws.files.fs``, so under a remote
    executor the traceback landed in the host VFS while ``cat
    app/logs/api.log`` from the guest reported "No such file or
    directory" — the agent's documented repair loop, blind, and
    nondeterministically so (any unrelated write in between made it
    work). In the session that surfaced this, the log held a one-line
    IndexError fix; the agent asked for it five times, never saw it,
    and rewrote the whole app instead.

    The assertion that matters is the NO INTERVENING WRITE part: the
    only thing between the failing request and the read is the read.
    """
    from nontainer.apps import enable_apps, request

    _seed_app(
        ws,
        "boom.py",
        b"def get(req):\n    raise IndexError('list index out of range')\n",
    )
    runtime = enable_apps(ws)
    try:
        assert runtime.dispatch(request("GET", "/api/boom")).status == 500
        r = ws.terminal("cat app/logs/api.log")
        assert r, r.stderr
        assert "IndexError" in r.stdout
        assert "list index out of range" in r.stdout
    finally:
        runtime.close()


def test_successful_requests_are_readable_from_the_terminal(ws):
    """The other half of the same repair loop, on a remote executor.

    A handler that never errors used to write NOTHING, so `cat
    app/logs/api.log` failed with "No such file or directory" whether
    logging was broken or the app was simply fine — indistinguishable,
    and the first reading is the one that costs turns. A success now
    leaves a request line, and it has to survive the host→guest sync
    like any other VFS write.

    Read-only lines buffer while the workspace is clean, so this flushes
    the way ``test_app`` does when a run ends — the agent-facing path on
    a dud rung, where the ``curl`` builtin does not exist.
    """
    from nontainer.apps import enable_apps, request

    _seed_app(ws, "ok.py", b"def get(req):\n    return {'ok': True}\n")
    runtime = enable_apps(ws)
    try:
        assert runtime.dispatch(request("GET", "/api/ok?limit=5")).status == 200
        runtime.flush_log()
        r = ws.terminal("cat app/logs/api.log")  # no intervening write
        assert r, r.stderr
        assert "GET /api/ok?limit=5 -> 200" in r.stdout
        assert "NOT that logging is broken" in r.stdout
    finally:
        runtime.close()


def test_exec_python_stdin_argv_fail_loud(ws):
    from nontainer.errors import NotSupportedError

    with pytest.raises(NotSupportedError):
        ws.runtime.exec_python("pass", stdin="data")


def test_a_view_deadline_is_refused(ws):
    """A deadline isn't wired for the guest yet, so a view call with one
    is refused rather than run unbounded, and an app runtime refuses
    ``request_deadline`` when it is built."""
    from nontainer import ViewSpec
    from nontainer.apps import AppsConfig, enable_apps
    from nontainer.errors import NotSupportedError

    assert not ws.runtime.view_deadline
    with pytest.raises(NotSupportedError, match="deadline"):
        ws.runtime.exec_python("pass", view=ViewSpec(deadline=1.0))
    with pytest.raises(NotSupportedError, match="request_deadline"):
        enable_apps(ws, AppsConfig(request_deadline=1.0))


def test_bad_inputs_raise_typeerror(ws):
    with pytest.raises(TypeError):
        ws.run_python("pass", inputs={"obj": object()})


# -- backend selection (subprocess vs vfkit VM rung) -------------------------


def test_make_session_vfkit_uses_shared_pool(monkeypatch):
    """backend='vfkit' acquires from dud's shared pool by default (VMs are
    fungible across same-spec sessions), passing VM config + the common
    host_objects/cache kwargs. No VM is booted (dud.session is faked)."""
    import dud

    captured = {}

    def fake_session(backend, **kw):
        captured.update(kw, backend=backend)
        return "pooled-session"

    monkeypatch.setattr(dud, "session", fake_session)
    ex = DudExecutor(backend="vfkit", vm={"image": "python:3.12-slim", "cpus": 4})
    s = ex._make_session({"obj": object()}, {"c": b"x"})
    assert s == "pooled-session"
    assert captured["backend"] == "vfkit" and captured["pooled"] is True
    assert captured["image"] == "python:3.12-slim" and captured["cpus"] == 4
    assert "host_objects" in captured and "cache" in captured


def test_make_session_vfkit_unpooled_constructs_directly(monkeypatch):
    captured = {}

    class FakeVfkit:
        def __init__(self, **kw):
            captured.update(kw)

    monkeypatch.setattr("dud.backends.vfkit.VfkitSession", FakeVfkit)
    ex = DudExecutor(backend="vfkit", vm={"pooled": False, "cpus": 2})
    s = ex._make_session({}, {})
    assert isinstance(s, FakeVfkit)
    assert captured["cpus"] == 2 and "pooled" not in captured


def test_make_session_selects_subprocess(monkeypatch):
    import dud

    captured = {}

    def fake_session(backend, **kw):
        captured.update(kw, backend=backend)
        return "sub-session"

    monkeypatch.setattr(dud, "session", fake_session)
    ex = DudExecutor(backend="subprocess", root="/tmp/scratch")
    s = ex._make_session({}, {})
    assert s == "sub-session"
    assert captured["backend"] == "subprocess" and captured["root"] == "/tmp/scratch"


def test_make_session_unknown_backend():
    with pytest.raises(ValueError):
        DudExecutor(backend="nope")._make_session({}, {})


def test_view_contract_crosses_without_guest_install(ws, tmp_path):
    """The VM-rung scenario: extra_classes whose module the GUEST cannot
    import. The contract must cross by source (bootstrap synthesizes the
    module before the unpickle) — instance in, methods callable, instance
    back out. Pinned on the subprocess rung by loading the module from a
    tmp file the guest's sys.path can't see."""
    import importlib.util
    import sys

    from nontainer.executor import ViewSpec

    src = (
        "from dataclasses import dataclass\n"
        "@dataclass\n"
        "class Ping:\n"
        "    tag: str\n"
        "    def loud(self):\n"
        "        return self.tag.upper()\n"
    )
    p = tmp_path / "ghost_contract.py"
    p.write_text(src)
    spec = importlib.util.spec_from_file_location("ghost_contract", p)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ghost_contract"] = mod
    try:
        spec.loader.exec_module(mod)
        Ping = mod.Ping
        r = ws.runtime.exec_python(
            "out = {'loud': ping.loud()}\nresp = Ping(tag='pong')",
            inputs={"ping": Ping(tag="hi")},
            view=ViewSpec(extra_classes=(Ping,)),
        )
        assert r.error is None, r.error
        assert r.namespace["out"] == {"loud": "HI"}
        resp = r.namespace["resp"]
        assert isinstance(resp, Ping) and resp.tag == "pong"
    finally:
        del sys.modules["ghost_contract"]


def test_state_identity_guard():
    """head names the commit the fs EQUALS: None while staging is dirty,
    None without commit identity — a reusable-substrate executor must
    never tag a tree with a state it doesn't hold."""
    from nontainer.workspace import _state_identity

    class Clean:
        dirty = False

        def head(self):
            return "c1"

    class Dirty:
        dirty = True

        def head(self):  # pragma: no cover — must not be consulted
            return "c1"

    assert _state_identity(Clean())() == "c1"
    assert _state_identity(Dirty())() is None
    assert _state_identity(object()) is None


# -- death recovery ----------------------------------------------------------


def test_dead_guest_recovers_with_state_and_retries():
    """Kill the guest under a live workspace: the next call raises
    SessionLost inside the executor, which reopens a session, re-pushes
    the provider tree, and retries — the caller sees a normal result
    with committed state intact (the disposable thesis as resilience)."""
    ex = DudExecutor(backend="subprocess")
    ws = Workspace(KvgitProvider.open(None, session="dud-recover"), executor=ex)
    try:
        ws.terminal(
            "echo sturdy > f.txt && mkdir -p sub && cd sub && echo x > here.txt"
        )
        ex._session._proc.kill()  # VM crash / pool reclaim, guest's view
        r = ws.terminal("cat ../f.txt", cwd="sub")
        assert r, r.stdout + (r.stderr or "")
        assert r.stdout.strip() == "sturdy"
        # recovery put the new guest where the call started, not just
        # the tree back
        assert ws.terminal("pwd", cwd="sub").stdout.strip().endswith("/sub")
        assert not ws.terminal("pwd").stdout.strip().endswith("/sub")
    finally:
        ws.close()


def test_dead_guest_recovers_python_namespace():
    ex = DudExecutor(backend="subprocess")
    ws = Workspace(KvgitProvider.open(None, session="dud-recover-py"), executor=ex)
    try:
        ws.run_python("open('n.txt', 'w').write('42')")
        ex._session._proc.kill()
        r = ws.run_python("n = int(open('n.txt').read())")
        assert r, r.error
        assert r.namespace["n"] == 42
    finally:
        ws.close()


def test_harvest_loss_is_an_error_not_a_silent_success():
    """The torn-call window: dud applies cache write-backs inside a
    successful exec, fs writes cross only via the follow-up diff(). A
    guest lost in between (pool reclaim of a quiet VM) must surface as
    an errored call with pre-call state restored — NOT as an empty
    diff committed alongside the cache half."""
    from dud.backends.base import SessionLost

    ex = DudExecutor(backend="subprocess")
    ws = Workspace(KvgitProvider.open(None, session="dud-harvest-loss"), executor=ex)
    try:
        ws.run_python("cache['pre'] = 'committed'")  # clean baseline
        head = ws.head
        sess = ex._session

        def dying_diff(**kw):
            sess._proc.kill()  # the realism
            raise SessionLost("reclaimed mid-harvest")  # the determinism

        sess.diff = dying_diff
        r = ws.run_python("cache['torn'] = 1\nopen('lost.txt', 'w').write('x')")
        assert not r  # errored result, never silent success
        assert r.error is not None and "harvest" in r.error
        assert "rolled back" in r.error  # entry-clean staging unwound
        assert r.commit is None
        # zero-times semantics: neither plane of the torn call survives
        assert not ws.files.fs.exists("/workspace/lost.txt")
        assert "torn" not in ws.cache
        assert ws.head == head
        # and the recovered guest carries on normally
        r2 = ws.run_python("ok = 1")
        assert r2, r2.error
        assert r2.namespace["ok"] == 1
    finally:
        ws.close()


def test_a_failed_boot_closes_the_session_and_the_next_call_retries(monkeypatch):
    """A failure after session construction but before it is bound
    (boot race, bad tree) must close the session it just made —
    otherwise the guest is orphaned (and a pooled one would linger in
    the pool's bound set past teardown). The guest boots on first use,
    so that is where the failure arrives; opening costs nothing and
    cannot fail this way."""
    closed = []
    made = []

    class DoomedSession:
        def ping(self):
            raise RuntimeError("boot race")

        def close(self):
            closed.append(True)

    ex = DudExecutor(backend="subprocess")
    monkeypatch.setattr(
        ex, "_make_session", lambda live, cache: made.append(1) or DoomedSession()
    )
    provider = KvgitProvider.open(None, session="dud-open-fail")
    w = Workspace(provider, executor=ex)
    try:
        assert made == []  # open booted nothing
        with pytest.raises(RuntimeError, match="boot race"):
            w.runtime.warm()
        assert closed == [True]
        assert ex._session is None
        with pytest.raises(RuntimeError, match="boot race"):
            w.runtime.warm()  # cleared, so the next call boots afresh
        assert made == [1, 1]
    finally:
        w.close()


def test_sync_recovery_pushes_the_tree_once():
    """sync() on a dead guest: the failed push routes into _recover(),
    whose rebuild pushes the tree itself — no retry on top (the
    wholesale push is the expensive path; it must not run twice)."""
    ex = DudExecutor(backend="subprocess")
    ws = Workspace(KvgitProvider.open(None, session="dud-sync-once"), executor=ex)
    try:
        ws.terminal("echo x > f.txt")
        ex._session._proc.kill()
        calls = []
        orig = ex._push_tree

        def counting():
            calls.append(1)
            return orig()

        ex._push_tree = counting
        ws.files.write("g.txt", "host")  # marks stale; the sync is lazy
        assert calls == []
        ex.sync()  # drive it directly: this test is about sync's retry shape
        # 1: sync's own push (dies on the dead guest); 2: recovery's.
        # The old shape retried on top for a third, double-pushing.
        assert len(calls) == 2
        assert ws.terminal("cat g.txt").stdout.strip() == "host"
    finally:
        ws.close()


# -- concurrency: the frozen-serving path --------------------------------------


def test_concurrent_view_calls_are_safe(ws):
    """Frozen app serving dispatches exec_python(view=) WITHOUT the
    workspace lock (the seam's one sanctioned concurrent path). dud
    multiplexes one session channel, so the executor must serialize
    internally — without its lock, concurrent calls interleave frames
    on the socket and corrupt the protocol."""
    import threading

    from nontainer.executor import ViewSpec

    view = ViewSpec(readonly_fs=True, readonly_cache=True)
    errs: list[BaseException] = []

    def worker(i: int) -> None:
        try:
            for j in range(4):
                r = ws.runtime.exec_python(f"v = {i} * 100 + {j}", view=view)
                assert r.error is None, r.error
                assert r.namespace["v"] == i * 100 + j
        except BaseException as e:  # noqa: BLE001 — collected for the assert
            errs.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errs, errs


def test_view_inputs_do_not_ride_back(ws):
    """Parity with LocalExecutor, which drops injected names from the
    outgoing namespace: a view call's inputs (the pickled-in Request in
    apps dispatch) must not be marshaled back across the wire."""
    from nontainer.executor import ViewSpec

    r = ws.runtime.exec_python("out = ping * 2", inputs={"ping": 21}, view=ViewSpec())
    assert r.error is None, r.error
    assert r.namespace["out"] == 42
    assert "ping" not in r.namespace


def test_host_files_outside_the_root_never_reach_the_guest(ws):
    """The push covers the <root> subtree only: state an embedder parks
    beside the root (manifests, secrets) is host-only by contract."""
    with ws.lock:
        ws.files.fs.write("/host-only.txt", b"secret")
        ws.files.fs.write("/workspace/inside.txt", b"visible")
    ws.runtime.executor.sync()  # raw fs writes bypass the tool-call sync
    r = ws.terminal("ls")
    assert "inside.txt" in r.stdout
    assert "host-only.txt" not in r.stdout


# -- attachments: a frozen tree the guest holds an ordinary copy of ----------


def _attached(tmp_path, name, *, executor_factory=None, **kw):
    """A store with ``reviewer`` (holding ``note.md``) attached into a
    reader session at ``peek``."""
    from nontainer import Store

    store = Store(tmp_path / name)
    other = store.open("reviewer")
    other.files.write("/workspace/note.md", "original\n")
    other.commit(info={"tool": "test"})
    other.close()
    reader = store.open("reader", executor_factory=executor_factory, **kw)
    reader.files.attach("reviewer", "peek")
    return store, reader


def test_a_guest_write_into_an_attachment_is_refused_not_raised(tmp_path):
    """An attachment reaches the guest as a plain copy, so the write
    succeeds there and the harvest is the first thing that can refuse
    it. It has to refuse it as a RESULT: absorbing it raised
    ``PermissionError`` out of ``ws.terminal()``, which no caller of a
    tool that "never raises for command failure" is watching for.
    """
    store, ws = _attached(
        tmp_path, "store", executor_factory=lambda: DudExecutor(backend="subprocess")
    )
    try:
        r = ws.terminal("echo x > peek/note.md; echo sib > outside.txt")
        assert not r
        assert "Read-only filesystem" in r.stderr
        assert "/workspace/peek/note.md" in r.stderr
        # The attachment is untouched on the host...
        assert ws.files.fs.read("/workspace/peek/note.md") == b"original\n"
        # ...and in the guest, which is re-pushed over what it wrote.
        assert ws.terminal("cat peek/note.md").stdout == "original\n"
        # The write beside it is nothing the rule has to say about.
        assert ws.files.fs.read("/workspace/outside.txt") == b"sib\n"
    finally:
        ws.close()
        store.close()


def test_every_write_kind_into_an_attachment_is_refused(tmp_path):
    """Create, modify, delete and makedirs all reach the harvest as
    writes or deletes under the mount point, and each is named."""
    store, ws = _attached(
        tmp_path, "store", executor_factory=lambda: DudExecutor(backend="subprocess")
    )
    try:
        for script, op in (
            ("echo new > peek/fresh.md", "write"),
            ("echo x >> peek/note.md", "write"),
            ("rm peek/note.md", "remove"),
            ("mkdir -p peek/sub && echo deep > peek/sub/f.txt", "write"),
        ):
            r = ws.terminal(script)
            assert not r, script
            assert f"{op}() modifies the filesystem" in r.stderr, script
        assert ws.files.fs.read("/workspace/peek/note.md") == b"original\n"
        assert not ws.files.fs.exists("/workspace/peek/fresh.md")
        assert not ws.files.fs.exists("/workspace/peek/sub/f.txt")
    finally:
        ws.close()
        store.close()


def test_a_guest_python_write_into_an_attachment_is_refused(tmp_path):
    """Guest-side Python reaches the attachment the same way the shell
    does — one harvest, one rule — and the refusal rides the errored
    result rather than escaping the call."""
    store, ws = _attached(
        tmp_path, "store", executor_factory=lambda: DudExecutor(backend="subprocess")
    )
    try:
        r = ws.run_python("open('peek/note.md', 'w').write('x')\nkept = 1\n")
        assert not r
        assert "Read-only filesystem" in r.error
        assert ws.files.fs.read("/workspace/peek/note.md") == b"original\n"
    finally:
        ws.close()
        store.close()


def test_the_writes_a_refusal_accepted_commit_with_the_call(tmp_path):
    """A refusal is an errored result, not an early exit. The writes
    outside the attachment are this call's work: under autocommit they
    ride this call's commit, under this call's tool, and the session is
    clean afterwards. Left staged instead, they read as a call that
    committed nothing while a later read-only call carried them home
    under its own name — or a close lost them."""
    store, ws = _attached(
        tmp_path, "store", executor_factory=lambda: DudExecutor(backend="subprocess")
    )
    try:
        r = ws.terminal("echo x > peek/note.md; echo sib > outside.txt")
        assert not r
        assert "Read-only filesystem" in r.stderr
        assert r.commit is not None, "the accepted writes were left staged"
        assert not ws.uncommitted
        entry = next(e for e in ws.log() if e.id == r.commit)
        assert entry.info.get("tool") == "terminal"
        assert ws.files.fs.read("/workspace/outside.txt") == b"sib\n"
        assert ws.files.fs.read("/workspace/peek/note.md") == b"original\n"
    finally:
        ws.close()
        store.close()


def test_a_refusal_commits_nothing_of_its_own_without_autocommit(tmp_path):
    """Autocommit off is the caller's commit flow: the accepted writes
    stay staged for whoever owns the turn, exactly as an ordinary
    call's would, and the result names no commit."""
    store, ws = _attached(
        tmp_path,
        "store",
        executor_factory=lambda: DudExecutor(backend="subprocess"),
        autocommit=False,
    )
    try:
        r = ws.terminal("echo x > peek/note.md; echo sib > outside.txt")
        assert not r
        assert "Read-only filesystem" in r.stderr
        assert r.commit is None
        assert ws.uncommitted
        assert ws.files.fs.read("/workspace/outside.txt") == b"sib\n"
    finally:
        ws.close()
        store.close()


def test_both_rungs_refuse_an_attachment_write_the_same_way(tmp_path):
    """The parity claim, asserted on one input: in-process the
    read-only wrapper refuses the write where it happens, on the dud
    rung the harvest refuses it afterwards, and the agent reads the
    same refusal either way. Neither rung raises, and neither lets the
    attachment change."""
    local_store, local = _attached(tmp_path, "local")
    dud_store, dud = _attached(
        tmp_path, "dud", executor_factory=lambda: DudExecutor(backend="subprocess")
    )
    try:
        messages = []
        for ws in (local, dud):
            r = ws.terminal("echo x > peek/note.md")
            messages.append(r.stdout + r.stderr)
            assert ws.files.fs.read("/workspace/peek/note.md") == b"original\n"
        assert all(
            "Read-only filesystem: write() modifies the filesystem" in m
            for m in messages
        ), messages
    finally:
        local.close()
        local_store.close()
        dud.close()
        dud_store.close()


# -- read-only mounts: a host directory the session may only read -----------


def _mounted(tmp_path, name, *, readonly=True, executor_factory=None, **kw):
    """A workspace with a host directory (holding ``data.csv``) mounted
    at ``<root>/ro``. Returns the host directory and the workspace."""
    src = tmp_path / f"{name}-src"
    src.mkdir()
    (src / "data.csv").write_text("x,y\n")
    ws = Workspace(
        KvgitProvider.open(None, session=name),
        mounts={"/workspace/ro": Mount(src, readonly=readonly)},
        executor_factory=executor_factory,
        **kw,
    )
    return src, ws


def test_a_guest_write_into_a_read_only_mount_is_refused_not_raised(tmp_path):
    """A read-only mount is the other kind of read-only point in the
    composed filesystem, and a guest reaches it the way it reaches an
    attachment: as a plain copy it can write. The harvest refuses it as
    a RESULT — absorbing it raised ``PermissionError`` out of
    ``ws.terminal()``, which never raises for command failure — and
    names it as a mount rather than as an attachment.
    """
    src, ws = _mounted(
        tmp_path,
        "mount-refusal",
        executor_factory=lambda: DudExecutor(backend="subprocess"),
    )
    try:
        r = ws.terminal("echo x > ro/note.md; echo sib > outside.txt")
        assert not r
        assert "Read-only filesystem: write() modifies the filesystem" in r.stderr
        assert "/workspace/ro/note.md is inside the read-only mount" in r.stderr
        # The host directory is untouched...
        assert not (src / "note.md").exists()
        assert (src / "data.csv").read_text() == "x,y\n"
        # ...and so is the guest, which is re-pushed over what it wrote.
        assert ws.terminal("ls ro").stdout.split() == ["data.csv"]
        # The write beside it is this call's work: it lands, and it
        # commits under this call's tool like any other write it made.
        assert ws.files.fs.read("/workspace/outside.txt") == b"sib\n"
        assert r.commit is not None, "the accepted writes were left staged"
        assert not ws.uncommitted
        entry = next(e for e in ws.log() if e.id == r.commit)
        assert entry.info.get("tool") == "terminal"
    finally:
        ws.close()


def test_a_guest_python_write_into_a_read_only_mount_is_refused(tmp_path):
    """Guest-side Python reaches the mount the same way the shell does
    — one harvest, one rule — and the refusal rides the errored result
    rather than escaping the call."""
    src, ws = _mounted(
        tmp_path,
        "mount-python",
        executor_factory=lambda: DudExecutor(backend="subprocess"),
    )
    try:
        r = ws.run_python("open('ro/note.md', 'w').write('x')\nkept = 1\n")
        assert not r
        assert "Read-only filesystem" in r.error
        assert "read-only mount at /workspace/ro" in r.error
        assert not (src / "note.md").exists()
    finally:
        ws.close()


def test_a_writable_mount_still_takes_guest_writes(tmp_path):
    """The rule is about read-only points, not about mounts: a mount
    the session may write reaches the host directory it names, from the
    guest as from anywhere else."""
    src, ws = _mounted(
        tmp_path,
        "mount-writable",
        readonly=False,
        executor_factory=lambda: DudExecutor(backend="subprocess"),
    )
    try:
        r = ws.terminal("echo hi > ro/out.txt")
        assert r, r.stderr
        assert (src / "out.txt").read_text().strip() == "hi"
    finally:
        ws.close()


def _nested(tmp_path, name, *, executor_factory=None):
    """A mount table that nests: a read-only host directory at
    ``<root>/data`` with a writable one inside it at
    ``<root>/data/out``. Returns both host directories and the
    workspace."""
    ro = tmp_path / f"{name}-ro"
    ro.mkdir()
    (ro / "in.csv").write_text("x,y\n")
    out = tmp_path / f"{name}-out"
    out.mkdir()
    (out / "seed.txt").write_text("seeded\n")
    ws = Workspace(
        KvgitProvider.open(None, session=name),
        mounts={
            "/workspace/data": Mount(ro),
            "/workspace/data/out": Mount(out, readonly=False),
        },
        executor_factory=executor_factory,
    )
    return ro, out, ws


# The guest starts with the nested mount's contents in place, the way
# the composed listing serves them, so the script reads before it
# writes. Where each write lands is the point being pinned.
_NESTED_SCRIPT = (
    "cat data/in.csv data/out/seed.txt; "
    "echo hi > data/out/r.txt; echo x > data/nope.txt"
)


def test_a_writable_mount_nested_in_a_read_only_one_still_takes_writes(tmp_path):
    """A mount table may nest, and the composition routes a write to
    the MOST SPECIFIC point over it: a writable directory inside a
    read-only one takes writes, while the tree around it does not. The
    harvest has to route by the same point, or the dud rung discards
    writes the filesystem itself accepts — and says it refused them
    over a mount that was never the one in charge of that path.
    """
    ro, out, ws = _nested(
        tmp_path,
        "nested",
        executor_factory=lambda: DudExecutor(backend="subprocess"),
    )
    try:
        r = ws.terminal(_NESTED_SCRIPT)
        assert not r
        # both levels of the table reached the guest
        assert r.stdout == "x,y\nseeded\n"
        assert "/workspace/data/nope.txt is inside the read-only mount" in r.stderr
        assert "r.txt" not in r.stderr  # the writable child refuses nothing
        assert (out / "r.txt").read_text().strip() == "hi"
        assert sorted(p.name for p in ro.iterdir()) == ["in.csv"]
    finally:
        ws.close()


def test_a_read_only_mount_nested_in_a_writable_one_is_refused(tmp_path):
    """The nesting the other way round, decided the same way: the inner
    read-only mount answers for what it covers, and the writable mount
    around it keeps taking the writes beside it."""
    src = tmp_path / "rev-w"
    src.mkdir()
    inner = tmp_path / "rev-r"
    inner.mkdir()
    (inner / "x.txt").write_text("keep\n")
    ws = Workspace(
        KvgitProvider.open(None, session="nested-rev"),
        mounts={
            "/workspace/w": Mount(src, readonly=False),
            "/workspace/w/r": Mount(inner),
        },
        executor_factory=lambda: DudExecutor(backend="subprocess"),
    )
    try:
        r = ws.terminal("cat w/r/x.txt; echo hi > w/ok.txt; echo x > w/r/nope.txt")
        assert not r
        assert r.stdout == "keep\n"  # the nested read-only mount reached the guest
        assert "/workspace/w/r/nope.txt is inside the read-only mount" in r.stderr
        assert (src / "ok.txt").read_text().strip() == "hi"
        assert sorted(p.name for p in inner.iterdir()) == ["x.txt"]
    finally:
        ws.close()


def test_both_rungs_agree_on_a_nested_mount_table(tmp_path):
    """The parity claim for a nested table: the same script over the
    same mounts leaves the same files on the host and names the same
    path in the same refusal, whether the write was refused where it
    happened or at the harvest."""
    local_ro, local_out, local = _nested(tmp_path, "local-nested")
    dud_ro, dud_out, dud = _nested(
        tmp_path,
        "dud-nested",
        executor_factory=lambda: DudExecutor(backend="subprocess"),
    )
    try:
        for out, ro, ws in ((local_out, local_ro, local), (dud_out, dud_ro, dud)):
            r = ws.terminal(_NESTED_SCRIPT)
            assert not r
            assert "Read-only filesystem: write() modifies the filesystem" in (
                r.stdout + r.stderr
            )
            assert (out / "r.txt").read_text().strip() == "hi"
            assert not (ro / "nope.txt").exists()
    finally:
        local.close()
        dud.close()


def test_both_rungs_refuse_a_read_only_mount_write_the_same_way(tmp_path):
    """The parity claim for the other kind of point: in-process the
    read-only wrapper refuses the write where it happens, on the dud
    rung the harvest refuses it afterwards, and the agent reads the
    same refusal either way. Neither rung raises, and neither lets the
    host directory change."""
    local_src, local = _mounted(tmp_path, "local-mount")
    dud_src, dud = _mounted(
        tmp_path,
        "dud-mount",
        executor_factory=lambda: DudExecutor(backend="subprocess"),
    )
    try:
        messages = []
        for src, ws in ((local_src, local), (dud_src, dud)):
            r = ws.terminal("echo x > ro/note.md")
            messages.append(r.stdout + r.stderr)
            assert not (src / "note.md").exists()
        assert all(
            "Read-only filesystem: write() modifies the filesystem" in m
            for m in messages
        ), messages
    finally:
        local.close()
        dud.close()


# -- apps: a handler's write into a read-only point -------------------------


_POINT_HANDLER = b"""
def post(req):
    open('sib.txt', 'w').write('s')
    open('%s/note.md', 'w').write('x')
    return {'ok': True}
"""


def _dispatch_post(ws, source):
    """Seed ``/api/w`` with ``source``, POST to it, and return the
    response with what the request wrote to api.log."""
    from nontainer.apps import enable_apps, request

    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.write("/workspace/app/api/w.py", source)
    ws.commit()
    runtime = enable_apps(ws)
    try:
        resp = runtime.dispatch(request("POST", "/api/w"))
        log = ws.files.fs.read("/workspace/app/logs/api.log").decode()
        return resp, log
    finally:
        runtime.close()


def _error_block(log):
    """The body of the last ERROR entry in api.log — the lines after
    its timestamped header, up to the next entry."""
    lines = log.splitlines()
    start = max(n for n, line in enumerate(lines) if line.endswith("ERROR:"))
    body = []
    for line in lines[start + 1 :]:
        if line.startswith("["):  # the next timestamped entry
            break
        body.append(line)
    return body


def test_a_handler_write_into_an_attachment_is_refused_on_both_rungs(tmp_path):
    """A mutating handler is dispatched, not called: an app request
    returns a response, and the handler's collision with a read-only
    point is a 500 whose message the agent reads in api.log. In-process
    the write raises inside the handler and dispatch renders that; the
    dud rung applied the harvest straight to the workspace filesystem
    instead, so the ``PermissionError`` came out of ``dispatch()`` and
    the request never got an answer at all.
    """
    source = _POINT_HANDLER % b"peek"
    local_store, local = _attached(tmp_path, "local-app")
    dud_store, dud = _attached(
        tmp_path,
        "dud-app",
        executor_factory=lambda: DudExecutor(backend="subprocess"),
    )
    try:
        answers = [_dispatch_post(ws, source) for ws in (local, dud)]
        for (resp, log), ws in zip(answers, (local, dud)):
            assert resp.status == 500
            assert "[w:post] ERROR:" in log
            assert "PermissionError: Read-only filesystem" in log
            assert ws.files.fs.read("/workspace/peek/note.md") == b"original\n"
            # The write beside it went the way a failed request's writes
            # go on either rung: back out, under dispatch's per-request
            # atomicity.
            assert not ws.files.fs.exists("/workspace/sib.txt")
        assert answers[0][0].status == answers[1][0].status
        assert answers[0][0].content == answers[1][0].content
    finally:
        local.close()
        local_store.close()
        dud.close()
        dud_store.close()


def test_a_refused_handler_write_leads_over_a_later_handler_error(tmp_path):
    """In-process the handler STOPS at the write into the attachment,
    so the refusal is the whole failure and the only thing dispatch
    reports. In the guest the write succeeds and the handler runs on to
    a failure of its own, which is not the same news: reporting that
    one instead makes the same handler fail two different ways
    depending on the rung, and an agent reading api.log never learns
    the attachment refused it. The refusal leads, and the later
    exception is kept underneath it — it did happen.
    """
    source = (
        b"def post(req):\n"
        b"    open('peek/note.md', 'w').write('x')\n"
        b"    raise ValueError('and then this')\n"
    )
    local_store, local = _attached(tmp_path, "local-late")
    dud_store, dud = _attached(
        tmp_path,
        "dud-late",
        executor_factory=lambda: DudExecutor(backend="subprocess"),
    )
    try:
        local_resp, local_log = _dispatch_post(local, source)
        dud_resp, dud_log = _dispatch_post(dud, source)
        assert local_resp.status == dud_resp.status == 500
        assert local_resp.content == dud_resp.content
        # The in-process failure IS the comparison: the line its
        # traceback ends on is what the dud entry has to lead with.
        lead = next(
            line
            for line in local_log.splitlines()
            if line.startswith("PermissionError")
        )
        assert _error_block(dud_log)[0].startswith(lead)
        # The handler's own later failure is kept, under the refusal —
        # and in-process it never happened at all.
        assert "ValueError: and then this" in dud_log
        assert "ValueError" not in local_log
        assert dud.files.fs.read("/workspace/peek/note.md") == b"original\n"
    finally:
        local.close()
        local_store.close()
        dud.close()
        dud_store.close()


def test_a_handler_write_into_a_read_only_mount_is_refused_on_both_rungs(tmp_path):
    """The other kind of point, through the same dispatch: a 500 with
    the refusal in api.log, and the host directory untouched."""
    source = _POINT_HANDLER % b"ro"
    local_src, local = _mounted(tmp_path, "local-mount-app")
    dud_src, dud = _mounted(
        tmp_path,
        "dud-mount-app",
        executor_factory=lambda: DudExecutor(backend="subprocess"),
    )
    try:
        answers = [_dispatch_post(ws, source) for ws in (local, dud)]
        for (resp, log), src in zip(answers, (local_src, dud_src)):
            assert resp.status == 500
            assert "[w:post] ERROR:" in log
            assert "PermissionError: Read-only filesystem" in log
            assert not (src / "note.md").exists()
        assert answers[0][0].status == answers[1][0].status
        assert answers[0][0].content == answers[1][0].content
    finally:
        local.close()
        dud.close()


def test_a_handler_write_outside_the_points_still_lands(tmp_path):
    """The split is about the points and nothing else: a handler
    writing beside one gets its ordinary response, and its write is in
    the workspace filesystem afterwards, exactly as a session with
    nothing mounted read-only would give it."""
    src, ws = _mounted(
        tmp_path,
        "dud-mount-ok",
        executor_factory=lambda: DudExecutor(backend="subprocess"),
    )
    try:
        resp, _ = _dispatch_post(
            ws,
            b"def post(req):\n"
            b"    open('made.txt', 'w').write('hi')\n"
            b"    return {'ok': True}\n",
        )
        assert resp.status == 200, resp.content
        assert ws.files.fs.read("/workspace/made.txt") == b"hi"
    finally:
        ws.close()


# -- backend selection -------------------------------------------------------
#
# Which rung to open is dud's decision, not ours: DudExecutor routes
# every backend through ``dud.session()``, so a rung landing in dud
# needs no edit here. These pin the routing without booting anything —
# a VM rung wants a VMM, a kernel, and ~1s, none of which belongs in a
# unit suite.


@pytest.fixture
def spy(monkeypatch):
    """Capture the (backend, kwargs) DudExecutor hands to dud.session."""
    import dud

    calls = []
    monkeypatch.setattr(
        dud, "session", lambda backend, **kw: calls.append((backend, kw)) or "session"
    )
    return calls


def test_vm_alias_is_duds_to_resolve(spy):
    """backend="vm" reaches dud verbatim. Resolving it here (to vfkit,
    say) would bake macOS into the one config whose whole purpose is
    surviving a platform change."""
    DudExecutor(backend="vm")._make_session({}, {})
    assert spy[0][0] == "vm"


def test_firecracker_is_reachable(spy):
    """It shipped in dud 0.2; nontainer used to reject it outright with
    'unknown dud backend'."""
    DudExecutor(backend="firecracker")._make_session({}, {})
    backend, kw = spy[0]
    assert backend == "firecracker"
    assert kw["pooled"] is True


def test_vm_rungs_pool_with_state_affinity(spy):
    """Pooled by default and tagged with the provider head, so a parked
    VM already holding this tree can skip the push."""
    ex = DudExecutor(backend="vfkit", vm={"cpus": 4})
    ex._head = lambda: "commit-abc"
    ex._make_session({}, {})
    _, kw = spy[0]
    assert kw["pooled"] is True
    assert kw["state"] == "commit-abc"
    assert kw["cpus"] == 4  # vm config still rides through


def test_pooling_can_be_declined(spy):
    """vm={"pooled": False} opts out — and state must go with it, since
    dud rejects park affinity on an unpooled session."""
    ex = DudExecutor(backend="vfkit", vm={"pooled": False})
    ex._head = lambda: "commit-abc"
    ex._make_session({}, {})
    _, kw = spy[0]
    assert kw["pooled"] is False
    assert kw["state"] is None


def test_subprocess_never_asks_for_pooling(spy):
    """There's no boot to skip on rung 1, and dud raises if asked."""
    DudExecutor(backend="subprocess", root="/tmp/scratch")._make_session({}, {})
    backend, kw = spy[0]
    assert backend == "subprocess"
    assert kw["root"] == "/tmp/scratch"
    assert "pooled" not in kw and "state" not in kw


def test_workspace_root_rides_to_the_guest(spy):
    """The guest mounts its workspace AT the host-side root — that's the
    one-absolute-path contract, and it has to survive a custom root."""
    ex = DudExecutor(backend="vfkit")
    ex._ws_root = "/wörk"
    ex._make_session({}, {})
    assert spy[0][1]["workspace"] == "/wörk"


def test_explicit_workspace_wins_over_the_root(spy):
    """setdefault, not assignment: an embedder pinning the guest mount
    point keeps it."""
    ex = DudExecutor(backend="vfkit", vm={"workspace": "/mine"})
    ex._ws_root = "/wörk"
    ex._make_session({}, {})
    assert spy[0][1]["workspace"] == "/mine"


def test_unknown_backend_names_the_valid_set():
    """Fail closed — and let dud own the message so it stays accurate as
    rungs land, rather than drifting in a copy here."""
    with pytest.raises(ValueError, match="firecracker"):
        DudExecutor(backend="nope")._make_session({}, {})


def test_default_backend_is_a_real_boundary(spy):
    """The default must never be the zero-isolation rung.

    Someone reaching for DudExecutor is reaching for a real machine and
    reasonably assumes a real boundary. 'subprocess' gives real bash and
    real files with NO containment — weaker than the LocalExecutor they
    left — so it has to be an explicit, informed choice."""
    DudExecutor()._make_session({}, {})
    assert spy[0][0] == "vm"


def test_zero_isolation_rung_is_opt_in_only():
    """Belt and braces on the above: assert the signature default
    directly, so this can't regress via a refactor of _make_session."""
    import inspect

    default = inspect.signature(DudExecutor.__init__).parameters["backend"].default
    assert default == "vm"
    assert default != "subprocess"


# -- dud's host-object allowlist ---------------------------------------------


class _AllowProbe:
    """A host object with a public method and a private one."""

    def query(self, sql):
        return [{"n": 1}]

    def _secret(self):
        return "leaked"


def test_session_grants_host_objects_their_public_methods(monkeypatch):
    """dud 0.3 requires an explicit allowlist per host object — registering one
    without a grant is a PolicyError, not an implicit "everything public".

    Public methods is the grant that matches what LocalExecutor exposes: its
    rpc handler rejects underscored names and non-callables, so both rungs
    reach the same surface.
    """
    import dud

    captured = {}

    def fake_session(backend, **kw):
        captured.update(kw, backend=backend)
        return "session"

    monkeypatch.setattr(dud, "session", fake_session)
    ex = DudExecutor(backend="subprocess")
    ex._make_session({"db": _AllowProbe()}, {})

    assert captured["allow"] == {"db": frozenset({"query"})}
    assert "_secret" not in captured["allow"]["db"]


def test_vm_rung_grants_the_allowlist_too(monkeypatch):
    """Both branches of _make_session build the session, so both must pass it."""
    import dud

    captured = {}

    def fake_session(backend, **kw):
        captured.update(kw, backend=backend)
        return "session"

    monkeypatch.setattr(dud, "session", fake_session)
    ex = DudExecutor(backend="vfkit", vm={"image": "python:3.12-slim"})
    ex._make_session({"db": _AllowProbe()}, {})

    assert captured["allow"] == {"db": frozenset({"query"})}


def test_no_host_objects_means_an_empty_allowlist(monkeypatch):
    import dud

    captured = {}
    monkeypatch.setattr(
        dud, "session", lambda backend, **kw: captured.update(kw) or "s"
    )
    DudExecutor(backend="subprocess")._make_session({}, {})
    assert captured["allow"] == {}


def test_rich_ui_flattens_through_the_dud_boundary(ws):
    """The end-to-end gap that let a breaking change land unnoticed.

    A DataFrame cannot cross dud's codec, so before 0.4.0 dud itself
    serialized it guest-side. 0.4.0 moved that out to a hook the host
    names, and nothing here covered it — so the suite passed against a
    dud that had stopped doing it, and the failure was not a missing
    artifact but `ui` returning None with its plain siblings gone.
    """
    pd = pytest.importorskip("pandas")
    assert pd  # the guest imports its own copy; this just gates the test

    r = ws.run_python(
        "import pandas as pd\n"
        "ui = {'table': pd.DataFrame({'a': [1, 2, 3]}), 'note': 'plain'}\n"
    )
    assert r, r.error
    # The rich value became a file...
    assert ws.files.fs.exists("/workspace/ui/table.table.json")
    payload = json.loads(ws.files.fs.read("/workspace/ui/table.table.json"))
    assert payload["total"] == 3
    # ...and the binding names where it went, with the same type the
    # in-process executor produces. The name used to be deleted here,
    # which is how a re-run stopped being noticed (issue #46).
    art = r.namespace["ui"]["table"]
    assert isinstance(art, ArtifactPath)
    assert art == "/workspace/ui/table.table.json"
    assert art.kind == "table"
    assert r.namespace["ui"]["note"] == "plain"

    # Run it again: the artifact is overwritten rather than created, so
    # anything keyed on "files that appeared" would miss it.
    r2 = ws.run_python(
        "import pandas as pd\n"
        "ui = {'table': pd.DataFrame({'a': [1, 2]}), 'note': 'plain'}\n"
    )
    assert r2, r2.error
    assert isinstance(r2.namespace["ui"]["table"], ArtifactPath)


# -- config honesty: refuse what a rung cannot honour ------------------------


def _cfg(**kw):
    from nontainer.workspace import PythonConfig

    return PythonConfig(**kw)


@pytest.mark.parametrize("backend", ["subprocess", "vfkit"])
def test_every_rung_refuses_a_worker_setup(backend):
    from nontainer.errors import NotSupportedError
    from nontainer.workspace import WorkerSetup

    with pytest.raises(NotSupportedError, match="no start hook"):
        DudExecutor(backend=backend)._prepare_config(
            _cfg(worker_setup=WorkerSetup("x = 1"))
        )


def test_vm_rung_refuses_network():
    from nontainer.errors import NotSupportedError

    with pytest.raises(NotSupportedError, match="no network interface"):
        DudExecutor(backend="vfkit")._prepare_config(_cfg(network=True))


def test_vm_rung_refuses_a_network_grant():
    import json

    from nontainer.errors import NotSupportedError
    from nontainer.workspace import ModuleGrant

    with pytest.raises(NotSupportedError, match="ModuleGrant\\(json, network=True\\)"):
        DudExecutor(backend="firecracker")._prepare_config(
            _cfg(modules=[ModuleGrant(json, network=True)])
        )


def test_vm_rung_refuses_withholding_the_stdlib():
    from nontainer.errors import NotSupportedError

    with pytest.raises(NotSupportedError, match="stdlib=False"):
        DudExecutor(backend="vfkit")._prepare_config(_cfg(stdlib=False))


def test_vm_rung_accepts_any_isolation():
    assert DudExecutor(backend="vfkit")._prepare_config(_cfg(isolation="kernel")) == []


def test_subprocess_rung_enforces_nothing_but_refuses_an_isolation_ask():
    from nontainer.errors import NotSupportedError

    ex = DudExecutor(backend="subprocess")
    assert ex._prepare_config(_cfg(network=True)) == []
    assert ex._prepare_config(_cfg(network=False, stdlib=False)) == []
    with pytest.raises(NotSupportedError, match="subprocess rung"):
        ex._prepare_config(_cfg(isolation="process"))


def test_grants_become_pinned_guest_packages():
    """A granted module's distribution, pinned to the host's version;
    stdlib grants add nothing."""
    import json
    from importlib import metadata

    packages = DudExecutor(backend="vfkit")._prepare_config(
        _cfg(modules=[json, pytest])
    )
    assert packages == [f"pytest=={metadata.version('pytest')}"]


def test_a_local_module_grant_cannot_be_layered_in():
    import types

    from nontainer.errors import NotSupportedError

    helper = types.ModuleType("local_helper")
    with pytest.raises(NotSupportedError, match="local_helper"):
        DudExecutor(backend="vfkit")._prepare_config(_cfg(modules=[helper]))


def test_packages_from_grants_can_be_turned_off_for_a_custom_image():
    import types

    helper = types.ModuleType("local_helper")
    ex = DudExecutor(backend="vfkit", vm={"packages_from_grants": False})
    assert ex._prepare_config(_cfg(modules=[helper, pytest])) == []


def test_explicit_vm_packages_win_over_derived_pins(monkeypatch):
    import dud

    captured = {}

    def fake_session(backend, **kw):
        captured.update(kw, backend=backend)
        return "pooled-session"

    monkeypatch.setattr(dud, "session", fake_session)
    ex = DudExecutor(backend="vfkit", vm={"packages": ["pytest>=1", "extra-pkg"]})
    ex._packages = ex._prepare_config(_cfg(modules=[pytest]))
    ex._make_session({}, {})
    assert captured["packages"] == ["pytest>=1", "extra-pkg"]
    assert "packages_from_grants" not in captured


def test_preset_lists_flatten_before_derivation_and_checks():
    """``PythonConfig(modules=[preset()])`` is a nested list; the grants
    inside must be derived and validated like top-level ones."""
    import json

    from nontainer.errors import NotSupportedError
    from nontainer.workspace import ModuleGrant

    packages = DudExecutor(backend="vfkit")._prepare_config(
        _cfg(modules=[[ModuleGrant(pytest)], json])
    )
    assert packages and packages[0].startswith("pytest==")
    with pytest.raises(NotSupportedError, match="network=True"):
        DudExecutor(backend="vfkit")._prepare_config(
            _cfg(modules=[[ModuleGrant(json, network=True)]])
        )


def test_merge_compares_distribution_names_the_way_packaging_does():
    from nontainer.executor_dud import _merge_packages

    merged = _merge_packages(
        ["typing_extensions==4.0", "Some.Pkg==1"],
        ["typing-extensions>=5", "some-pkg[extra]"],
    )
    assert merged == ["typing-extensions>=5", "some-pkg[extra]"]


def test_a_namespace_grant_installs_only_its_owning_distribution(monkeypatch, tmp_path):
    """Several distributions can populate one top-level namespace; only
    the one that ships the granted module's file is layered in."""
    import types
    from importlib import metadata

    from nontainer import executor_dud
    from nontainer.executor_dud import _packages_from_grants

    monkeypatch.setattr(executor_dud, "_dists_by_module_cache", None)
    owned = tmp_path / "ns" / "storage" / "__init__.py"
    owned.parent.mkdir(parents=True)
    owned.write_text("")
    module = types.ModuleType("ns.storage")
    module.__file__ = str(owned)

    class FakeDist:
        def __init__(self, files):
            self._files = files

        @property
        def files(self):
            return self._files

        def locate_file(self, f):
            return tmp_path / f

    dists = {
        "ns-storage": FakeDist(["ns/storage/__init__.py"]),
        "ns-other": FakeDist(["ns/other/__init__.py"]),
    }
    monkeypatch.setattr(
        metadata, "packages_distributions", lambda: {"ns": ["ns-other", "ns-storage"]}
    )
    monkeypatch.setattr(metadata, "distribution", lambda name: dists[name])
    monkeypatch.setattr(metadata, "version", lambda name: "9.9")

    assert _packages_from_grants([module]) == ["ns-storage==9.9"]


def _count_distribution_scans(monkeypatch, result=None):
    """Patch the distribution scan to count its calls; return the count."""
    from importlib import metadata

    from nontainer import executor_dud

    monkeypatch.setattr(executor_dud, "_dists_by_module_cache", None)
    real = metadata.packages_distributions
    calls = []

    def scan():
        calls.append(1)
        return real() if result is None else result

    monkeypatch.setattr(metadata, "packages_distributions", scan)
    return calls


def test_an_open_without_package_grants_reads_no_distributions(monkeypatch):
    """Only a grant outside the standard library needs the distribution
    map, so an executor open with none skips the scan."""
    calls = _count_distribution_scans(monkeypatch)
    assert DudExecutor(backend="vfkit")._prepare_config(_cfg(modules=[json])) == []
    assert DudExecutor(backend="vfkit")._prepare_config(_cfg()) == []
    assert calls == []


def test_the_distribution_map_is_read_once_per_process(monkeypatch):
    calls = _count_distribution_scans(monkeypatch)
    for _ in range(3):
        packages = DudExecutor(backend="vfkit")._prepare_config(_cfg(modules=[pytest]))
        assert packages and packages[0].startswith("pytest==")
    assert calls == [1]


def _install(site, dist, module_file):
    """Write a minimal installed distribution that ships one module file."""
    path = site / module_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    info = site / f"{dist.replace('-', '_')}-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {dist}\nVersion: 1.0\n"
    )
    (info / "RECORD").write_text(f"{module_file},,\n")
    return path


def test_an_install_into_a_known_namespace_rebuilds_the_map(monkeypatch, tmp_path):
    """A distribution installed after the map was built is found, even
    when it joins a namespace the map already lists: the install changes
    a directory on the import path, which rebuilds the map."""
    import os
    import time
    import types

    from nontainer.executor_dud import _packages_from_grants

    calls = _count_distribution_scans(monkeypatch)
    site = tmp_path / "site"
    site.mkdir()
    monkeypatch.syspath_prepend(str(site))

    other = types.ModuleType("nsx.other")
    other.__file__ = str(_install(site, "nsx-other", "nsx/other/__init__.py"))
    # An old time, so the next install changes it even on a filesystem
    # with coarse timestamps.
    old = time.time() - 100
    os.utime(site, (old, old))
    assert _packages_from_grants([other]) == ["nsx-other==1.0"]
    assert _packages_from_grants([other]) == ["nsx-other==1.0"]
    assert calls == [1]

    storage = types.ModuleType("nsx.storage")
    storage.__file__ = str(_install(site, "nsx-storage", "nsx/storage/__init__.py"))
    assert _packages_from_grants([storage]) == ["nsx-storage==1.0"]
    assert calls == [1, 1]


def test_reap_idle_is_zero_and_harmless(ws):
    """One guest serves every call, so there is no idle worker to reap —
    but an embedder reaping every open workspace on a timer may call it
    here too, and the guest must keep working."""
    assert ws.runtime.reap_idle(0) == 0
    r = ws.run_python("x = 41 + 1")
    assert r.error is None and r.namespace["x"] == 42


# -- the guest boots on first use (#160) ---------------------------------------


def _counted(ex):
    """Count the sessions an executor makes, leaving it real."""
    made = []
    real = ex._make_session

    def make(live, cache):
        made.append(1)
        return real(live, cache)

    ex._make_session = make
    return made


def _lazy_ws(session):
    ex = DudExecutor(backend="subprocess")
    made = _counted(ex)
    w = Workspace(KvgitProvider.open(None, session=session), executor=ex)
    return w, ex, made


def test_opening_boots_no_guest_and_file_work_never_does():
    w, ex, made = _lazy_ws("dud-lazy-open")
    try:
        w.files.write("a.txt", b"a")
        w.commit()
        assert w.files.read("a.txt") == b"a"
        assert len(list(w.log())) >= 1
        w.runtime.sync_if_stale()  # a host write marked it stale
        assert made == [] and ex._session is None
    finally:
        w.close()


def test_the_first_execution_boots_with_the_tree_as_it_is_then():
    """Host writes made before the guest exists, committed or not,
    reach it: the boot pushes the tree as it is at that moment."""
    w, ex, made = _lazy_ws("dud-lazy-first")
    try:
        w.files.write("committed.txt", b"one\n")
        w.commit()
        w.files.write("pending.txt", b"two\n")  # not committed
        r = w.terminal("cat committed.txt pending.txt")
        assert r.stdout.split() == ["one", "two"]
        assert made == [1]
        w.run_python("print(open('pending.txt').read())")
        assert made == [1]  # later executions reuse the guest
    finally:
        w.close()


def test_warm_boots_once_and_close_without_executing_is_clean():
    w, ex, made = _lazy_ws("dud-lazy-warm")
    try:
        w.runtime.warm()
        w.runtime.warm()
        assert made == [1] and ex._session is not None
    finally:
        w.close()

    w2, ex2, made2 = _lazy_ws("dud-lazy-close")
    w2.close()
    w2.runtime.warm()  # closed runtime: nothing to do
    ex2.warm()  # closed executor, reached directly: nothing either
    assert made2 == [] and ex2._session is None
    with pytest.raises(RuntimeError, match="closed"):
        ex2.exec_shell("true")


def test_a_frozen_snapshot_boots_no_guest_until_it_runs_code(tmp_path):
    from nontainer import Store

    st = Store(tmp_path)
    factory = lambda: DudExecutor(backend="subprocess")  # noqa: E731
    ws = st.open("a", executor_factory=factory)
    ws.files.write("x.txt", b"x")
    ws.commit()
    st.tags.add(ws, "t1")
    frozen = st.tags.at("t1", executor_factory=factory)
    try:
        assert frozen.files.read("x.txt") == b"x"
        assert frozen.runtime.executor._session is None
        assert ws.runtime.executor._session is None
        assert frozen.terminal("cat x.txt").stdout == "x"
        assert frozen.runtime.executor._session is not None
    finally:
        frozen.close()
        ws.close()
        st.close()


def test_racing_warms_boot_one_guest():
    import threading

    w, ex, made = _lazy_ws("dud-lazy-race")
    gate = threading.Barrier(5)
    errors = []

    def go():
        try:
            gate.wait()
            w.runtime.warm()
        except Exception as e:  # noqa: BLE001 - reported below
            errors.append(e)

    threads = [threading.Thread(target=go) for _ in range(5)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert errors == [] and made == [1]
    finally:
        w.close()
