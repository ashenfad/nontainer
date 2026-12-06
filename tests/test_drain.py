"""``PythonConfig.supervise_tree`` and ``Runtime.drain``: a host that runs
one job at a time learns when everything the last job's workers started is
gone, while sandtrap's broker stays warm for the next."""

import multiprocessing.forkserver
import os
import re
import signal
import sys
import threading
import time

import pytest
import tree_state

from nontainer import (
    DrainResult,
    ModuleGrant,
    NotSupportedError,
    PythonConfig,
    Runtime,
    Store,
    ViewSpec,
    Workspace,
    WorkspaceError,
)
from nontainer.adapters.tools import Toolset
from nontainer.providers.kvgit import KvgitProvider

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="supervise_tree is Linux-only"
)

VIEW = ViewSpec(readonly_fs=True, readonly_cache=True, timeout=10.0)


def _ws(session, **cfg):
    cfg.setdefault("isolation", "process")
    # host_fs: the helper's subprocess opens /dev/null on the real
    # filesystem, not the workspace's.
    cfg.setdefault("modules", [ModuleGrant(tree_state, host_fs=True)])
    return Workspace(
        KvgitProvider.open(None, session=session), python=PythonConfig(**cfg)
    )


def _supervised(session, **cfg):
    return _ws(session, supervise_tree=True, tree_grace=0.2, **cfg)


def _running(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            state = f.read().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):  # gone, or going
        return False
    return state != "Z"


def _call(ws, expr, view=None):
    result = ws.runtime.exec_python(
        f"import tree_state\nprint({expr})", view=view, echo="none"
    )
    assert result.error is None, result.error
    return int(result.stdout)


@pytest.fixture
def helpers():
    """Pids of helpers a test started; any still running are killed after it."""
    pids = []
    yield pids
    for pid in pids:
        if _running(pid):
            os.kill(pid, signal.SIGKILL)


@linux_only
def test_drain_confirms_what_the_session_worker_started_is_gone(helpers):
    ws = _supervised("drain-session")
    try:
        helpers.append(_call(ws, "tree_state.spawn(60, ignore_term=True)"))
        result = ws.runtime.drain()
    finally:
        ws.close()
    assert result == DrainResult("confirmed", workers=1, helpers=1, killed=1)
    assert not _running(helpers[0])


class _Pids:
    """A host object a call reports the helpers it started to."""

    def __init__(self):
        self.pids = []

    def add(self, pid: int) -> None:
        self.pids.append(pid)


@linux_only
def test_a_call_past_its_deadline_returns_once_its_tree_is_gone(helpers):
    """A view call killed at its deadline returns once its worker's
    helpers are gone, so the capacity it held is free when it returns."""
    pids = _Pids()
    ws = _supervised("drain-deadline", host_objects={"pids": pids})
    try:
        result = ws.runtime.exec_python(
            "import time, tree_state\n"
            "pids.add(tree_state.spawn(60, ignore_term=True))\n"
            "time.sleep(30)",
            view=ViewSpec(
                readonly_fs=True, readonly_cache=True, timeout=10.0, deadline=1.0
            ),
            echo="none",
        )
        helpers.extend(pids.pids)
        assert result.deadline_exceeded, result.error
        assert len(pids.pids) == 1
        assert not _running(pids.pids[0])
        drained = ws.runtime.drain()
    finally:
        ws.close()
    assert drained == DrainResult("confirmed", workers=1, helpers=1, killed=1)


def _in_thread(fn):
    """Start ``fn`` on a thread; the thread, and a list its result lands in."""
    out = []
    thread = threading.Thread(target=lambda: out.append(fn()), daemon=True)
    thread.start()
    return thread, out


def _finish(ws, worker):
    """The job ends with its last call returning."""


def _cancel(ws, worker):
    """The job ends with its last call stopped, as a host stops a turn."""
    thread, out = _in_thread(
        lambda: ws.runtime.exec_python("while True:\n    pass", echo="none")
    )
    # A stop that lands before the call reaches its sandbox is not
    # applied, so it is repeated while the call runs.
    deadline = time.monotonic() + 10
    while thread.is_alive() and time.monotonic() < deadline:
        ws.runtime.interrupt()
        thread.join(0.05)
    assert not thread.is_alive()
    assert out[0].error is not None


def _lose_worker(ws, worker):
    """The job ends with its worker dying under it."""
    os.kill(worker, signal.SIGKILL)


@linux_only
@pytest.mark.parametrize(
    "end",
    [_finish, _cancel, _lose_worker],
    ids=["finished", "cancelled", "worker-lost"],
)
def test_two_jobs_share_the_broker_with_fresh_workers(helpers, end):
    seen = []
    for job in range(2):
        ws = _supervised(f"drain-job-{end.__name__}-{job}")
        try:
            worker = _call(ws, "tree_state.me()")
            helpers.append(_call(ws, "tree_state.spawn(60, ignore_term=True)"))
            broker = multiprocessing.forkserver._forkserver._forkserver_pid
            end(ws, worker)
            assert ws.runtime.drain().confirmed
        finally:
            ws.close()
        assert not _running(helpers[-1])
        seen.append((broker, worker))
    (broker_1, worker_1), (broker_2, worker_2) = seen
    if broker_1 is None:
        pytest.skip("workers here do not come from a forkserver broker")
    assert broker_1 == broker_2
    assert worker_1 != worker_2


@linux_only
def test_view_workers_are_drained_with_the_session(helpers):
    ws = _supervised("drain-views")
    try:
        helpers.append(_call(ws, "tree_state.spawn(60)", view=VIEW))
        helpers.append(_call(ws, "tree_state.spawn(60)"))
        result = ws.runtime.drain()
    finally:
        ws.close()
    # One pooled view worker and the session worker.
    assert result == DrainResult("confirmed", workers=2, helpers=2, killed=0)
    assert not any(_running(pid) for pid in helpers)


@linux_only
def test_a_replaced_session_worker_is_still_accounted_for(helpers):
    ws = _supervised("drain-replaced")
    try:
        helpers.append(_call(ws, "tree_state.spawn(60)"))
        os.kill(_call(ws, "tree_state.me()"), signal.SIGKILL)
        deadline = time.monotonic() + 5
        while _running(helpers[0]) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not _running(helpers[0])  # ended when its worker died
        assert _call(ws, "1") == 1  # on a fresh worker
        result = ws.runtime.drain()
    finally:
        ws.close()
    assert result == DrainResult("confirmed", workers=2, helpers=1, killed=0)


@linux_only
def test_a_drain_ends_a_call_a_stop_cannot_reach(helpers, tmp_path):
    ws = _supervised("drain-in-flight")
    try:
        helpers.append(_call(ws, "tree_state.spawn(60)"))
        started = tmp_path / "started"
        thread, out = _in_thread(
            lambda: ws.runtime.exec_python(
                f"import tree_state\ntree_state.block({str(started)!r}, 60)",
                echo="none",
            )
        )
        deadline = time.monotonic() + 10
        while not started.exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        # The host stops the turn, but the call is inside one blocking
        # call, which a stop waits out.
        assert ws.runtime.interrupt()
        thread.join(0.3)
        assert thread.is_alive()
        result = ws.runtime.drain()
        thread.join(10)
        assert not thread.is_alive()
    finally:
        ws.close()
    assert result.confirmed
    assert out[0].error is not None
    assert not _running(helpers[0])


@linux_only
def test_ws_drain_ends_a_stuck_call_rather_than_waiting_it_out(helpers, tmp_path):
    ws = _supervised("drain-ws-stuck")
    helpers.append(_call(ws, "tree_state.spawn(60)"))
    started = tmp_path / "started"
    # Through the workspace, so the call holds the lock ws.close() takes.
    thread, out = _in_thread(
        lambda: ws.run_python(
            f"import tree_state\ntree_state.block({str(started)!r}, 60)"
        )
    )
    deadline = time.monotonic() + 10
    while not started.exists():
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert ws.runtime.interrupt()  # the stop lands, but the call is stuck
    began = time.monotonic()
    result = ws.drain()
    took = time.monotonic() - began
    thread.join(10)
    assert not thread.is_alive()
    assert took < 15  # ended, not waited out (60 s)
    assert result.confirmed
    assert out[0].error is not None
    assert not _running(helpers[0])
    with pytest.raises(WorkspaceError, match="closed"):
        ws.run_python("x = 1")


@linux_only
def test_drain_after_close_still_confirms(helpers):
    ws = _supervised("drain-after-close")
    helpers.append(_call(ws, "tree_state.spawn(60)"))
    ws.close()
    assert ws.runtime.drain().confirmed
    assert not _running(helpers[0])


@linux_only
def test_a_forked_call_s_helpers_are_drained_after_it_returns(helpers):
    """A call run on a fork (``Toolset(calls="fork")``) can return with
    helpers still running; draining the session afterwards still answers
    for them, though the fork's own runtime closed when the call ended."""
    store = Store(memory=True)
    ws = store.open(
        "drain-fork",
        python=PythonConfig(
            isolation="process",
            modules=[ModuleGrant(tree_state, host_fs=True)],
            supervise_tree=True,
            tree_grace=2.0,
        ),
    )
    try:
        out = Toolset(ws, calls="fork", tools="split").run_python(
            "import tree_state\nprint(tree_state.spawn(60, ignore_term=True))"
        )
        assert not out.is_error, out.text
        helpers.append(int(re.search(r"\d+", out.text).group()))
        for settling in list(ws._settling):  # the fork's runtime is closed
            settling.join(timeout=10)
        result = ws.drain(timeout=30)
    finally:
        ws.close()
        store.close()
    assert result.confirmed, result
    assert (result.helpers, result.killed) == (1, 1)
    assert not _running(helpers[0])


_EXECUTIONS = {
    "session": lambda rt: rt.exec_python("x = 1"),
    "view": lambda rt: rt.exec_python("x = 1", view=VIEW),
    "shell": lambda rt: rt.exec_shell("echo hi"),
}


@linux_only
@pytest.mark.parametrize("execute", _EXECUTIONS.values(), ids=_EXECUTIONS.keys())
def test_a_drained_runtime_runs_nothing(execute):
    ws = _supervised("drain-closed")
    try:
        assert ws.runtime.drain().confirmed
        with pytest.raises(RuntimeError, match="closed"):
            execute(ws.runtime)
    finally:
        ws.close()


@pytest.mark.parametrize("execute", _EXECUTIONS.values(), ids=_EXECUTIONS.keys())
def test_a_closed_runtime_runs_nothing(execute):
    ws = _ws("closed-runtime")
    try:
        ws.runtime.close()
        with pytest.raises(RuntimeError, match="closed"):
            execute(ws.runtime)
    finally:
        ws.close()


@pytest.mark.parametrize("isolation", ["process", "none"])
@pytest.mark.parametrize("execute", _EXECUTIONS.values(), ids=_EXECUTIONS.keys())
def test_a_closed_executor_runs_nothing(execute, isolation):
    # Reached directly, as a call that passed the runtime's check before
    # the close would reach it.
    ws = _ws(f"closed-executor-{isolation}", isolation=isolation)
    executor = ws.runtime.executor
    try:
        ws.runtime.close()
        with pytest.raises(RuntimeError, match="LocalExecutor is closed"):
            execute(executor)
    finally:
        ws.close()


@linux_only
def test_a_view_sandbox_built_as_a_drain_begins_starts_no_worker(monkeypatch):
    import sandtrap

    ws = _supervised("drain-mid-build")
    executor = ws.runtime.executor
    real = sandtrap.sandbox
    drained = []

    def build_then_drain(*args, **kwargs):
        # The build passed the executor's closed check; a drain begins on
        # another thread before the sandbox is accounted for.
        built = real(*args, **kwargs)
        drainer = threading.Thread(
            target=lambda: drained.append(ws.runtime.drain()), daemon=True
        )
        drainer.start()
        deadline = time.monotonic() + 10
        while not executor._trees._closed and time.monotonic() < deadline:
            time.sleep(0.01)
        built_sandboxes.append(built)
        return built

    built_sandboxes = []
    monkeypatch.setattr(sandtrap, "sandbox", build_then_drain)
    try:
        with pytest.raises(RuntimeError, match="LocalExecutor is closed"):
            executor.exec_python("x = 1", view=VIEW)
        deadline = time.monotonic() + 10
        while not drained and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        ws.close()
    assert drained == [DrainResult("confirmed")]
    (built,) = built_sandboxes
    assert not built.worker_alive
    assert built.generation == 0


def test_drain_is_unsupported_without_supervise_tree():
    ws = _ws("drain-unsupervised")
    try:
        assert _call(ws, "1") == 1
        assert ws.runtime.drain() == DrainResult("unsupported")
    finally:
        ws.close()


def test_ws_drain_closes_the_workspace_and_answers_for_its_runtime():
    ws = _ws("drain-ws-unsupervised")
    assert _call(ws, "1") == 1
    assert ws.drain() == DrainResult("unsupported")
    with pytest.raises(WorkspaceError, match="closed"):
        ws.run_python("x = 1")
    # Again, and after close: the same answer.
    assert ws.drain() == DrainResult("unsupported")


def test_drain_is_unsupported_in_process():
    ws = Workspace(KvgitProvider.open(None, session="drain-in-process"))
    try:
        assert ws.runtime.drain() == DrainResult("unsupported")
    finally:
        ws.close()


def test_supervise_tree_in_process_is_refused():
    with pytest.raises(NotSupportedError, match="supervise_tree"):
        _ws("drain-refused", isolation="none", supervise_tree=True)


@pytest.mark.skipif(sys.platform.startswith("linux"), reason="Linux supports it")
def test_supervise_tree_off_linux_fails_at_open():
    from sandtrap import IsolationUnavailable

    with pytest.raises(IsolationUnavailable, match="needs Linux"):
        _ws("drain-off-linux", supervise_tree=True)


def test_a_runtime_that_does_not_execute_confirms_at_once():
    from nontainer.executor import NoExecutor

    ws = Workspace(KvgitProvider.open(None, session="drain-no-exec"))
    rt = Runtime(ws, executor=NoExecutor("files only"))
    try:
        assert rt.drain() == DrainResult("confirmed")
    finally:
        rt.close()
        ws.close()
