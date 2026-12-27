"""Opt-in terminal delegation. Run lock-sensitive cases in a bounded process."""

import json
import subprocess
import sys
import threading
from contextlib import nullcontext
from pathlib import Path

import pytest

from nontainer import Answer, Job, Store
from nontainer.adapters.tools import Toolset
from nontainer.adapters.wssessions import _answer_output, _record
from nontainer.inbox import Inbox
from nontainer.protocol import Ask
from nontainer.sessions import Sessions

VECTORS = json.loads(
    (
        Path(__file__).parents[1] / "nontainer/conformance/sessions/output.json"
    ).read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case", VECTORS["cases"])
def test_shared_answer_contract(case):
    expected = dict(VECTORS["answer"], status=case["status"], text=case["text"])
    native = dict(expected)
    if case["status"] in ("killed", "lost"):
        native["status"] = "failed"
        native["provenance"] = {case["status"]: True, "started": 1700000000.25}
        expected["provenance"] = native["provenance"]
    answer = Answer(**native)
    for waited in (True, False):
        code, out, err = _answer_output(answer, "raw", waited)
        assert (code, out, bool(err)) == (case["exit"], case["raw"], bool(case["exit"]))
        code, out, err = _answer_output(answer, "json", waited)
        assert (code, json.loads(out), err) == (case["exit"], expected, "")
        assert _answer_output(answer, "human", waited)[0] == case["exit"]


def test_shared_job_contract():
    expected = VECTORS["job"]
    job = Job(
        **{**expected, "asks": tuple(Ask(**a) for a in expected["asks"]), "changed": {}}
    )
    assert json.loads(json.dumps(_record(job))) == expected


BRIEF = "Review the diff.\nReport conflicts.\n"
PIPE = r"printf 'Review the diff.\nReport conflicts.\n' | ws-sessions ask --wait -"


class Runner:
    def __init__(self):
        self.tasks = []
        self.started = threading.Event()
        self.gate = threading.Event()
        self.gate.set()

    def run(self, session, task, *, budget=None):
        self.tasks.append((session, task))
        self.started.set()
        assert self.gate.wait(10)
        return "CLEAR"


def _proof(root, mode, guest):
    import nontainer.adapters.tools as tools

    tools.DETACH_GRACE = 0.05
    options = {}
    if guest:
        from nontainer.executor_dud import DudExecutor

        options["executor_factory"] = lambda: DudExecutor(backend="subprocess")

    runner = Runner()
    with (
        Store(root) as store,
        store.open("lead", **options) as ws,
        Sessions(ws, runner, inbox=Inbox()) as sessions,
    ):
        tk = Toolset(
            ws,
            sessions=sessions,
            sessions_interface="terminal",
            calls=mode,
            detach=False if guest else None,
            wakes=True,
        )
        turn = ws.turns.begin("first")
        out = tk.terminal(PIPE)
        assert not out.is_error and out.text.count("CLEAR") == 1, out
        (job,) = sessions.list()
        assert runner.tasks == [(job.name, BRIEF)]
        assert not sessions.inbox.pending()
        row = sessions.calls.get(job.call)
        assert (row.scope, row.run, row.child) == (turn.scope, "first", job.name)
        assert job.name.startswith("lead.") and ".call-" not in job.name
        runner.gate.clear()
        runner.started.clear()
        results = []
        thread = threading.Thread(target=lambda: results.append(tk.terminal(PIPE)))
        thread.start()
        assert runner.started.wait(10)
        sessions.inbox.put("change of plan", kind="principal")
        thread.join(10)
        (early,) = results
        assert "stopped waiting" in early.text and "note for you" in early.text, early
        assert "ws-ps kill" in early.text and "CLEAR" not in early.text
        (running,) = [j for j in sessions.list() if j.status == "running"]
        assert running.name in tk.terminal("ws-sessions ls").text
        runner.gate.set()
        sessions.calls.wait(running.call, timeout=10)
        sessions.close()
        (note,) = [n for n in sessions.inbox.pending() if n.answer]
        assert note.answer.branch == running.name and note.answer.text == "CLEAR"
        assert runner.tasks[-1] == (running.name, BRIEF)
        turn.end("completed")


@pytest.mark.parametrize("mode", ["in_place", "fork"])
@pytest.mark.parametrize("guest", [False, True])
def test_piped_wait_and_interruption(tmp_path, mode, guest):
    if guest:
        pytest.importorskip("dud")
    done = subprocess.run(
        [sys.executable, __file__, str(tmp_path / "store"), mode, str(guest)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr


if __name__ == "__main__":
    _proof(sys.argv[1], sys.argv[2], sys.argv[3] == "True")


@pytest.fixture
def setup(tmp_path):
    runner = Runner()
    with (
        Store(tmp_path / "store") as store,
        store.open("lead") as ws,
        Sessions(ws, runner, inbox=Inbox()) as sessions,
    ):
        yield ws, runner, sessions
        runner.gate.set()


def terminal(setup, **options):
    ws, runner, sessions = setup
    return Toolset(ws, sessions=sessions, sessions_interface="terminal", **options)


def test_interface_is_scoped_to_this_toolset(setup):
    ws, runner, sessions = setup
    enabled = terminal(setup)
    legacy = Toolset(ws, sessions=sessions)
    disabled = Toolset(ws, sessions_interface="terminal")
    for tools in (enabled, legacy, disabled):
        assert ("sessions" in {t.name for t in tools.tools()}) == (tools is legacy)
        assert ("ws-sessions" in tools.description("terminal")) == (tools is enabled)
        out = tools.terminal("ws-sessions --help")
        assert out.is_error == (tools is not enabled)
    assert "ws-sessions" not in ws.runtime.commands
    assert ws.terminal("ws-sessions ask oops").exit_code
    assert not runner.tasks


@pytest.mark.parametrize("mode", ["in_place", "fork"])
def test_new_delegate_reads_committed_home_and_stdin_without_splitting_call(
    setup, mode
):
    ws, runner, sessions = setup
    tools = terminal(setup, calls=mode)
    ws.files.write("draft", "old")
    before = ws.head
    out = tools.terminal(
        "echo new > draft; cat draft | ws-sessions ask --name proof --wait - | cat > report; echo done > after"
    )
    assert not out.is_error and "excluding pending edits" in out.text, out
    assert runner.tasks == [("lead.proof", "new\n")]
    assert sessions.base("lead.proof") == before
    with ws.store.open("lead.proof") as child:
        assert child.files.read("draft") == b"old"
        assert "ws-sessions" not in child.runtime.commands
    assert ws.files.read("draft") == b"new\n"
    assert ws.files.read("after") == b"done\n"
    assert ws.files.read("report").count(b"CLEAR") == 1
    assert ws.log()[0].parents == (before,)
    assert not sessions.inbox.pending()


@pytest.mark.parametrize(
    "args",
    [
        "ask",
        *VECTORS["invalid"],
        "ask a b",
        "ask ''",
        "ask --allow-nothing --allow-nothing x",
        "ask --inherit maybe x",
        "ask --name a --resume b x",
        "ask --fork-from unknown x",
        "ask --paths '[bad' x",
        "ask --path a --paths '[]' x",
        "ask --wait --wait x",
        "ask --name bad/name x",
        "result missing",
        "cancel",
        "ls extra",
        "others",
        "published",
    ],
)
def test_refusals_are_nonzero_and_start_nothing(setup, args):
    tools = terminal(setup)
    assert tools.terminal("ws-sessions " + args).is_error
    assert not tools.sessions.list()


def test_empty_pipe_and_quoted_task_fork_view_pin_and_resume(setup):
    ws, runner, sessions = setup
    tools = terminal(setup)
    with ws.store.open("source") as source:
        source.files.write("one file", "one")
        source.files.write("secret", "secret")
    assert not tools.terminal("printf '' | ws-sessions ask -").is_error
    assert not sessions.list()
    out = tools.terminal(
        "ws-sessions ask --name reviewer --inherit fresh --fork-from source "
        "--path 'one file' 'sessions result ; $TASK'"
    )
    assert "ws-sessions result lead.reviewer" in out.text, out
    sessions.calls.wait(sessions.list()[0].call, timeout=10)
    with ws.store.open("lead.reviewer") as child:
        assert child.files.read("one file") == b"one"
        assert not child.files.exists("secret")
    assert tools.terminal("ws-sessions ask --name reviewer again").is_error
    assert "pinned" in tools.terminal("ws-sessions pin reviewer").text
    listing = tools.terminal("ws-sessions list").text
    assert "[pinned]" in listing and "[from source]" in listing
    assert "sessions result ; $TASK" in listing
    assert "ws-sessions result lead.reviewer" in listing
    assert "CLEAR" in tools.terminal("ws-sessions result reviewer").text
    assert (
        "CLEAR"
        in tools.terminal("ws-sessions ask --resume reviewer --wait -- '-again'").text
    )
    assert runner.tasks == [
        ("lead.reviewer", "sessions result ; $TASK"),
        ("lead.reviewer", "-again"),
    ]
    assert not sessions.inbox.pending()


def test_interrupted_json_wait_keeps_the_receipt_out_of_stdout(setup):
    ws, runner, sessions = setup
    tools = terminal(setup, wait_limit=0.01)
    runner.gate.clear()
    try:
        out = tools.terminal("ws-sessions ask --name job --wait --json work > receipt")
        assert out.is_error and "stopped waiting" in out.text
        assert ws.files.read("receipt") == b""
    finally:
        runner.gate.set()
    sessions.close()
    assert len(sessions.inbox.pending()) == 1


@pytest.mark.parametrize("stop", ["kill", "cancel", "turn"])
def test_end_wait_then_stop_delegate_or_owning_turn(setup, stop):
    ws, runner, sessions = setup
    tools = terminal(setup, wait_limit=0.01, wakes=True)
    runner.gate.clear()
    turn = ws.turns.begin("r1")
    out = tools.terminal("ws-sessions ask --name job --wait work")
    assert "longest a wait lasts" in out.text and "the note wakes you" in out.text
    assert tools.terminal("ws-sessions result job").is_error
    (job,) = sessions.list()
    assert job.status == "running"
    if stop == "turn":
        turn.end("cancelled")
    else:
        assert "cancelled" in tools.terminal(f"ws-sessions {stop} job").text
        turn.end("completed")
    runner.gate.set()
    sessions.calls.wait(job.call, timeout=10)
    assert sessions.calls.get(job.call).state == "killed"
    if stop != "turn":
        assert (
            "ws-sessions ask --resume lead.job"
            in tools.terminal("ws-sessions result job").text
        )


def test_schedule_preview_fire_and_publication_never_inherit_the_verb(setup):
    from nontainer.schedule_fires import run_fire
    from nontainer.schedule_registry import ScheduleRegistry

    ws, runner, sessions = setup
    tools = terminal(setup)
    ws.files.write(
        "cron/check.cron",
        "# home=lead since=2020-01-01T00:00:00Z\n@hourly ws-sessions ask forbidden\n",
    )
    preview = tools.terminal("ws-cron run check")
    assert preview.is_error and "ws-sessions" in preview.text, preview
    result = run_fire(
        ws.store,
        "lead",
        "check",
        registry=ScheduleRegistry(ws.store),
        open=lambda *_: nullcontext(ws),
        manual=True,
    )
    assert result.state == "failed" and "ws-sessions" in result.output_tail
    ws.files.write("app/api/probe.py", "def get(request):\n    return 'ok'\n")
    with ws.store.publish(ws, "demo").open() as published:
        assert "ws-sessions" not in published.runtime.commands
        assert published.terminal("ws-sessions ask forbidden").exit_code
        with pytest.raises(ValueError, match="ordinary writable"):
            Toolset(
                published, sessions=runner, inbox=Inbox(), sessions_interface="terminal"
            )
    assert not sessions.list()


def test_agno_exposes_only_terminal_delegation(setup):
    pytest.importorskip("agno")
    from nontainer.adapters.agno import WorkspaceTools

    ws, runner, sessions = setup
    tools = WorkspaceTools(ws, sessions=sessions, sessions_interface="terminal")
    assert "sessions" not in tools.functions
    assert "CLEAR" in tools.functions["terminal"].entrypoint(PIPE)


async def test_mcp_exposes_only_terminal_delegation(setup):
    pytest.importorskip("mcp")
    from nontainer.adapters.mcp import build_server

    ws, runner, sessions = setup
    server = build_server(ws, sessions=sessions, sessions_interface="terminal")
    tools = {t.name: t.description for t in await server.list_tools()}
    assert "sessions" not in tools and "ws-sessions" in tools["terminal"]
    out = await server.call_tool("terminal", {"command": PIPE})
    assert "CLEAR" in str(out)


def test_policy_can_refuse_before_fork_and_observe_collected_answers(setup):
    from nontainer.errors import SessionsError

    ws, runner, _ = setup
    delivered = []

    class Policy(Sessions):
        def ask(self, task, **options):
            if task == "denied":
                raise SessionsError("depth limit")
            return super().ask(task, **options)

        def collect(self, name):
            answer = super().collect(name)
            delivered.append(answer)
            return answer

    with Policy(ws, runner, inbox=Inbox()) as helper:
        tools = Toolset(ws, sessions=helper, sessions_interface="terminal")
        out = tools.terminal("ws-sessions ask --name blocked denied")
        assert out.is_error and "depth limit" in out.text
        assert not ws.store.exists("lead.blocked")
        assert not tools.terminal(PIPE + " > answer").is_error
        assert delivered == [helper.result(runner.tasks[0][0])]
        assert not helper.inbox.pending()


def test_cancelling_wait_leaves_answer_pending(setup):
    ws, runner, sessions = setup
    tools = terminal(setup)
    runner.gate.clear()
    out = tools.terminal(PIPE, cancelled=runner.started.is_set)
    assert "run was cancelled" in out.text
    runner.gate.set()
    sessions.close()
    (note,) = sessions.inbox.pending()
    assert note.answer.text == "CLEAR"


@pytest.mark.parametrize("mode", ["in_place", "fork"])
def test_guest_oversized_reply_survives_pipes_and_redirection(tmp_path, mode):
    pytest.importorskip("dud")
    from nontainer.answers import render_answer
    from nontainer.executor_dud import DudExecutor

    # Exercise the real frame limit without creating thousands of files.
    class ManyChanges(Sessions):
        def _changed(self, base, child):
            return {
                "seed": (),
                "elsewhere": tuple(f"{i:05d}" + "f" * 200 for i in range(5500)),
            }

    runner = Runner()
    with (
        Store(tmp_path / "store") as store,
        store.open(
            "lead", executor_factory=lambda: DudExecutor(backend="subprocess")
        ) as ws,
        ManyChanges(ws, runner, inbox=Inbox()) as sessions,
    ):
        tools = Toolset(
            ws, sessions=sessions, sessions_interface="terminal", calls=mode
        )
        for command in ("ask --name scout --wait review", "result scout"):
            out = tools.terminal(f"ws-sessions {command} | cat > report")
            assert not out.is_error, out
            answer = sessions.result("scout")
            expected = (render_answer(answer, terminal=True) + "\n").encode()
            assert len(expected) > 1024 * 1024
            assert ws.files.read("report") == expected
            assert not sessions.inbox.pending()
        out = tools.terminal("ws-sessions result --json scout > record")
        assert not out.is_error, out
        record = json.loads(ws.files.read("record"))
        assert len(record["changed"]["elsewhere"]) == 5500
        assert runner.tasks == [("lead.scout", "review")]
        assert not any("ws-sessions-" in name for name in ws.files.list())


def test_guest_large_text_is_exact_on_first_wait_and_result(tmp_path):
    pytest.importorskip("dud")
    from nontainer.executor_dud import DudExecutor

    text = 'α🙂"\\\n\0' * 151000 + "end\n\n"
    runner = Runner()
    runner.run = lambda *a, **kw: text
    with (
        Store(tmp_path / "store") as store,
        store.open(
            "lead", executor_factory=lambda: DudExecutor(backend="subprocess")
        ) as ws,
        Sessions(ws, runner, inbox=Inbox()) as sessions,
    ):
        tools = Toolset(ws, sessions=sessions, sessions_interface="terminal")
        for command in ("ask --wait --name scout --raw review", "result --raw scout"):
            out = tools.terminal(f"ws-sessions {command} | cat > report")
            assert not out.is_error, out
            assert ws.files.read("report") == text.encode()
        runner.run = lambda *a, **kw: Answer(text, status="failed")
        out = tools.terminal(
            "ws-sessions ask --wait --name problem --json check > failure"
        )
        assert out.is_error
        assert json.loads(ws.files.read("failure"))["text"] == text


def test_chunk_reads_are_bound_to_the_live_registration_and_consumed_once(monkeypatch):
    from types import SimpleNamespace

    from termish import CommandResult

    from nontainer.adapters.wssessions import _Replies
    from nontainer.wsverb import FerrySpec, WsVerbHostHandler, tag

    monkeypatch.setattr(_Replies, "SIZE", 3)
    streams = _Replies()
    commands = {}
    handler = WsVerbHostHandler(SimpleNamespace(_lock=threading.RLock()), commands)

    def register(replies):
        commands["demo"] = tag(lambda: None, FerrySpec("demo", read_chunk=replies.read))

    register(streams)
    token = streams.start(None, "abcdef", [], CommandResult())["more"]
    last = handler.read_chunk("demo", token)
    assert last == {"more": "", "piece": "ZGVm"}
    with pytest.raises(ValueError, match="expired"):
        handler.read_chunk("demo", token)
    token = streams.start(None, "unfinished", [], CommandResult())["more"]
    commands.clear()
    with pytest.raises(ValueError, match="active"):
        handler.read_chunk("demo", token)
    register(_Replies())
    with pytest.raises(ValueError, match="expired"):
        handler.read_chunk("demo", token)


def test_quiet_fallback_is_opt_in_and_leaves_no_newline(setup):
    ws, runner, sessions = setup
    tools = terminal(setup)

    def answer(session, task, *, budget):
        runner.tasks.append(task)
        return "NOTHING\nNo matching issue"

    runner.run = answer
    out = tools.terminal(
        "ws-sessions ask --wait --allow-nothing --name quiet check > report"
    )
    assert not out.is_error
    assert ws.files.read("report") == b""
    assert "NOTHING" in runner.tasks[0]
    assert sessions.result("quiet").text == "No matching issue"
    assert sessions.result("quiet").status == "nothing"
    assert not sessions.inbox.pending()
    out = tools.terminal("ws-sessions ask --wait --name loud check")
    assert "NOTHING" in out.text
    assert runner.tasks[1] == "check"
    assert sessions.result("loud").status == "answered"


def test_unrequested_typed_nothing_is_an_ordinary_answer(setup):
    from nontainer import Answer

    _, runner, sessions = setup
    runner.run = lambda *args, **kwargs: Answer("still deliver", status="nothing")
    job = sessions.ask("review")
    sessions.calls.wait(job.call, timeout=5)
    sessions.calls.reconcile()
    assert sessions.result(job.name).status == "answered"
    (note,) = sessions.inbox.pending()
    assert "still deliver" in note.text


@pytest.mark.parametrize("mode", ["fork", "in_place"])
def test_output_formats_through_shell(setup, mode):
    ws, runner, sessions = setup
    tools = terminal(setup, calls=mode)
    runner.run = lambda *a, **kw: "  hello\nworld  "
    assert not tools.terminal(
        "ws-sessions ask --wait --raw --name scout -- --json | cat > reply"
    ).is_error
    assert ws.files.read("reply") == b"  hello\nworld  "
    assert not tools.terminal(
        "ws-sessions result scout --json > saved && ws-sessions ls --json > jobs"
    ).is_error
    saved = json.loads(ws.files.read("saved"))
    assert saved["text"] == "  hello\nworld  "
    assert saved["status"] == "answered"
    assert saved["branch"] == "lead.scout"
    assert saved["provenance"]["started"] < 1e11
    assert json.loads(ws.files.read("jobs"))[0]["name"] == saved["branch"]
    runner.run = lambda *a, **kw: Answer("No findings", status="nothing")
    assert not tools.terminal(
        "ws-sessions ask --wait --json --name quiet --allow-nothing check > saved"
    ).is_error
    saved = json.loads(ws.files.read("saved"))
    assert (saved["status"], saved["text"]) == ("nothing", "No findings")
    assert not tools.terminal("ws-sessions result --raw quiet > empty").is_error
    assert ws.files.read("empty") == b""
    runner.run = lambda *a, **kw: Answer("bad", status="failed")
    assert tools.terminal(
        "ws-sessions ask --name bad --wait --json check > failure"
    ).is_error
    assert json.loads(ws.files.read("failure"))["status"] == "failed"
    failure = tools.terminal("ws-sessions result --raw bad > empty")
    assert failure.is_error and "failed" in failure.text
    assert ws.files.read("empty") == b""
    assert not sessions.inbox.pending()


@pytest.mark.parametrize("mode", ["in_place", "fork"])
@pytest.mark.parametrize("delegate", [False, True])
def test_send_without_waking_or_forking_recipient(tmp_path, mode, delegate):
    from nontainer.wake import Idle, Wake

    visible = {"planner", "missing", "home"}
    with Store(tmp_path) as store, store.open("home") as ws:
        with store.open("planner") as other:
            other.files.write("a", "unchanged")
            head = other.head
        with store.open("hidden"):
            pass
        runner = Runner()
        with Sessions(ws, runner, inbox=ws.inbox()) as helper:
            tk = Toolset(
                ws,
                sessions=helper if delegate else None,
                sessions_interface="terminal",
                send_to=lambda: visible,
                calls=mode,
                detach=False,
            )
            help_text = tk.terminal("ws-sessions --help").text
            assert "send SESSION" in help_text
            assert ("ask " in help_text) == delegate
            # what went wrong names every command there is
            assert "send SESSION" in tk.terminal("ws-sessions bogus").text
            for cmd in (
                "send missing hello",
                "send hidden hello",
                "send home hello",
                "send planner --wake hi",
                'send planner " "',
                "send planner " + "ü" * 2049,
            ):
                assert tk.terminal("ws-sessions " + cmd).is_error
            assert not tk.terminal("echo | ws-sessions send planner -").is_error
            assert not store.inbox("planner").pending()
            result = tk.terminal("printf 'fix details' | ws-sessions send planner -")
            assert not result.is_error, result
            visible.remove("planner")
            assert tk.terminal("ws-sessions send planner hi").is_error
            assert not runner.tasks
            assert not helper.list()
            assert not ws.terminal("ws-sessions send planner hi")
        ws.close()  # Join cleanup of the sender’s terminal scratch.
        assert set(store.sessions()) == {"home", "planner", "hidden"}
    with Store(tmp_path) as store, store.open("planner") as other:
        assert other.head == head
        box = other.inbox()
        (note,) = box.pending()
        assert (note.label, note.kind, note.text) == (
            "session home",
            "event",
            "fix details",
        )
        assert note.passive and not note.hold
        assert not box.wait(0)
        assert Wake().next(box) == Idle()
        with other.turn("human", inbox=box) as turn:
            text = turn.opening(woken=False)
            assert "event from session home" in text and "fix details" in text
        assert not box.pending() and not box.delivered()


def test_wake_peer_is_asked_once_the_note_is_queued():
    outcomes: list = []

    def wake(session):
        # what a host reads to decide: the note is already there
        (note,) = store.inbox(session).pending()
        assert not note.passive and not note.hold
        store.inbox(session).withdraw(note.id)
        return outcomes.pop(0)()

    def broken():
        raise RuntimeError("host trouble")

    with Store(memory=True) as store, store.open("home") as ws, store.open("peer"):
        with pytest.raises(ValueError, match="wake_peer needs send_to"):
            Toolset(ws, wake_peer=wake)
        tools = Toolset(ws, send_to=["peer"], wake_peer=wake)
        outcomes += [lambda: "waking", broken, lambda: None]
        for said in ("A turn is starting", "can't start one", "can't start one"):
            result = tools.terminal("ws-sessions send peer 'the app is down'")
            assert not result.is_error and said in result.text
        # refused or empty, and the host is not asked
        assert tools.terminal("ws-sessions send home hi").is_error
        assert not tools.terminal("echo | ws-sessions send peer -").is_error
        assert not outcomes and not store.inbox("peer").pending()
        # nor for a note that asks for no turn
        result = tools.terminal("ws-sessions send peer --no-wake 'no rush'")
        assert "current or next turn" in result.text
        assert [n.passive for n in store.inbox("peer").pending()] == [True]


def test_the_terminal_says_what_a_note_starts():
    with Store(memory=True) as store, store.open("home") as ws:

        def told(**kwargs):
            tools = {t.name: t for t in Toolset(ws, **kwargs).tools()}
            return tools["terminal"].description

        passive = told(send_to=["peer"])
        assert "an idle one when its next turn starts." in passive
        assert "--no-wake" not in passive and "starts a turn" not in passive
        waking = told(send_to=["peer"], wake_peer=lambda _: "waking")
        assert "an idle one starts a turn for it, if it may." in waking
        assert "--no-wake" in waking and "when its next turn starts" not in waking
        assert "ws-sessions send" not in told()


def test_a_wake_spends_the_recipients_budget():
    from nontainer.wake import Spent, Wake, Woken

    with Store(memory=True) as store, store.open("home") as ws, store.open("peer"):
        tools = Toolset(ws, send_to=["peer"], wake_peer=lambda _: "waking")
        box, policy = store.inbox("peer"), Wake(budget=1)
        tools.terminal("ws-sessions send peer one")
        decision = policy.next(box)
        assert isinstance(decision, Woken)
        policy.take(box, decision)
        policy.ended("completed")
        tools.terminal("ws-sessions send peer two")
        assert isinstance(policy.next(box), Spent)
