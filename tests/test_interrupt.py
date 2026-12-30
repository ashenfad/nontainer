"""``ws.runtime.interrupt()``: the code running now ends early, as a
timeout would end it, and what it wrote before commits with it."""

import threading
import time

import pytest

from nontainer import PythonConfig, Workspace
from nontainer.providers import KvgitProvider

LOOP = "open('started.txt', 'w').write('x')\ni = 0\nwhile True:\n    i += 1\n"


def _interrupted(ws, call, *, wrote=None):
    """Run ``call`` on a thread and interrupt it until it ends, as a
    host stopping a turn does; its result, and whether an interrupt
    found it running. With ``wrote``, the first interrupt waits until
    the call has written that file."""
    box = {}
    thread = threading.Thread(target=lambda: box.update(result=call()))
    thread.start()
    if wrote is not None:
        _wrote(ws, wrote)
    found = False
    deadline = time.monotonic() + 30
    while thread.is_alive():
        assert time.monotonic() < deadline, "the interrupted call never ended"
        found = ws.runtime.interrupt() or found
        time.sleep(0.05)
    thread.join()
    return box["result"], found


def _wrote(ws, name):
    """Wait until the running call has written ``name``: an interrupt
    while its worker is still starting would stop the code before that."""
    path = f"{ws.root}/{name}"
    deadline = time.monotonic() + 30
    while not ws.provider.fs.exists(path):
        assert time.monotonic() < deadline, "the call never started"
        time.sleep(0.05)


@pytest.fixture(params=["none", "process"])
def ws(request):
    w = Workspace(
        KvgitProvider.open(None, session="interrupt"),
        python=PythonConfig(isolation=request.param, timeout=60),
    )
    try:
        yield w
    finally:
        w.close()


def test_an_interrupted_run_python_ends_and_keeps_its_writes(ws):
    result, found = _interrupted(ws, lambda: ws.run_python(LOOP), wrote="started.txt")
    assert found
    assert "cancelled" in result.error.lower()
    # the call's writes commit with it, as any failed call's do
    assert result.commit is not None
    assert ws.files.read("started.txt") == b"x"
    assert ws.run_python("x = 1").namespace["x"] == 1  # and it carries on


def test_an_interrupted_terminal_python_ends(ws):
    result, found = _interrupted(
        ws, lambda: ws.terminal("python -c 'while True: pass'")
    )
    assert found
    assert result.exit_code == 1 and "cancelled" in result.stderr.lower()


# Minutes inside one C call, which reaches no checkpoint.
STUCK = (
    "import re\nf = open('before.txt', 'w'); f.write('x'); f.close()\n"
    "print('started')\nre.match('(a+)+$', 'a' * 60 + 'b')\n"
)


@pytest.mark.parametrize("ws", ["process"], indirect=True)
def test_a_grace_ends_a_call_stuck_in_native_code(ws):
    """Its worker is killed: what it wrote before is kept, and the next
    call gets a fresh worker."""
    box = {}
    thread = threading.Thread(target=lambda: box.update(result=ws.run_python(STUCK)))
    thread.start()
    _wrote(ws, "before.txt")
    time.sleep(0.5)
    asked = time.monotonic()
    assert ws.runtime.interrupt(grace=0.3) is True
    thread.join(timeout=20)
    assert not thread.is_alive()
    assert time.monotonic() - asked < 10
    result = box["result"]
    assert "StCancelled" in result.error and "killed" in result.error
    assert ws.files.read("before.txt") == b"x"
    assert ws.run_python("x = 1").namespace["x"] == 1


def test_a_grace_is_not_spent_on_a_call_that_stops(ws):
    box = {}
    thread = threading.Thread(target=lambda: box.update(result=ws.run_python(LOOP)))
    thread.start()
    _wrote(ws, "started.txt")
    while thread.is_alive():
        ws.runtime.interrupt(grace=30)
        time.sleep(0.05)
    assert "cancelled" in box["result"].error.lower()
    assert "killed" not in box["result"].error
    assert ws.files.read("started.txt") == b"x"


def test_an_executor_without_grace_is_still_interrupted(ws, monkeypatch):
    """One written before ``grace`` existed takes no argument."""
    asked = []
    monkeypatch.setattr(
        ws.runtime._executor, "interrupt", lambda: asked.append(1) or True
    )
    assert ws.runtime.interrupt(grace=1.0) is True
    assert asked == [1]


def test_nothing_running_is_nothing_to_interrupt(ws):
    assert ws.runtime.interrupt() is False
    ws.runtime.close()
    assert ws.runtime.interrupt() is False


def _has_dud():
    import importlib.util

    return importlib.util.find_spec("dud") is not None


@pytest.mark.skipif(not _has_dud(), reason="needs the dud extra")
class TestOnDud:
    @pytest.fixture
    def ws(self):
        from nontainer.executor_dud import DudExecutor

        w = Workspace(
            KvgitProvider.open(None, session="interrupt-dud"),
            executor=DudExecutor(backend="subprocess"),
            python=PythonConfig(timeout=60),
        )
        try:
            yield w
        finally:
            w.close()

    def test_a_blocking_call_is_killed(self, ws):
        """The guest kills the process, so even a call that never
        reaches a checkpoint ends."""
        started = time.monotonic()
        result, found = _interrupted(
            ws, lambda: ws.run_python("import time\ntime.sleep(30)")
        )
        assert found and "Cancelled" in result.error
        assert time.monotonic() - started < 20

    def test_an_interrupted_script_says_so(self, ws):
        result, found = _interrupted(ws, lambda: ws.terminal("sleep 30"))
        assert found and result.exit_code == 130
        assert "interrupted" in result.stderr


class _Sandbox:
    """A sandbox that records whose call it served when cancelled."""

    def __init__(self):
        self.call = "the call running"
        self.cancelled_during: list[str] = []

    def cancel(self):
        self.cancelled_during.append(self.call)


def test_an_interrupt_never_cancels_a_sandbox_handed_on_meanwhile():
    """A call can end while an interrupt is cancelling, and its sandbox
    go back to the pool for another call: that call is not the one
    stopped, so the sandbox is cancelled for its own call or not at all."""
    from nontainer.executor import LocalExecutor

    executor = LocalExecutor()
    first, second = _Sandbox(), _Sandbox()
    first_call, second_call = object(), object()

    def second_call_ends_and_its_sandbox_is_reused():
        with executor._running_lock:  # as exec_python's own ending does
            del executor._running[second_call]
        second.call = "a call that picked it up since"

    def cancel_first():
        first.cancelled_during.append(first.call)
        ending = threading.Thread(target=second_call_ends_and_its_sandbox_is_reused)
        ending.start()
        ending.join(timeout=0.5)  # it may end now, if nothing holds it off

    first.cancel = cancel_first
    executor._running.update({first_call: first, second_call: second})
    assert executor.interrupt() is True
    assert second.cancelled_during in ([], ["the call running"])


@pytest.mark.skipif(not _has_dud(), reason="needs the dud extra")
def test_a_dud_interrupt_cancels_an_exec_and_not_a_guests_setup():
    """A guest is bound with requests of its own (a ping, the tree's
    push, a `cd` restoring its cwd); a cancel landing on one undoes it,
    and none is the call being stopped."""
    from nontainer.executor_dud import DudExecutor

    class Session:
        cancels = 0

        def cancel(self):
            self.cancels += 1
            return True

    executor = DudExecutor(backend="subprocess")
    executor._session = session = Session()
    assert executor.interrupt() is False  # binding, or nothing running
    assert session.cancels == 0
    assert executor._exec(executor.interrupt) is True  # an exec in flight
    assert session.cancels == 1
    assert executor.interrupt() is False  # and done


@pytest.mark.skipif(not _has_dud(), reason="needs the dud extra")
def test_a_dud_interrupt_cannot_cross_the_end_of_its_exec():
    """An exec that returns while a cancel of it is going out stays
    marked until the cancel has gone, so the cancel cannot land on
    whatever the session sends next (a harvest, a recovery's setup)."""
    from nontainer.executor_dud import DudExecutor

    cancelling, release = threading.Event(), threading.Event()
    order = []

    class Session:
        def cancel(self):
            cancelling.set()
            release.wait(5)
            order.append("cancel sent")
            return True

    executor = DudExecutor(backend="subprocess")
    executor._session = Session()

    def exec_():
        executor._exec(lambda: (cancelling.wait(5), order.append("exec returned")))
        order.append("unmarked")

    running = threading.Thread(target=exec_)
    running.start()
    interrupting = threading.Thread(target=executor.interrupt)
    interrupting.start()
    assert cancelling.wait(5)
    time.sleep(0.2)  # the exec has returned and wants to unmark
    release.set()
    running.join(5)
    interrupting.join(5)
    assert order == ["exec returned", "cancel sent", "unmarked"]
