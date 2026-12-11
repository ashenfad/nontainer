"""Schedule notes expire, coalesce and cross only turn-opening seams."""

import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from kvgit.kv.memory import Memory

from nontainer import Store
from nontainer import inbox as inbox_module
from nontainer.adapters.tools import Toolset
from nontainer.inbox import Inbox, KvInboxStore, NoteImage
from nontainer.wake import Wake, Woken


@pytest.fixture(params=["memory", "shared"])
def open_inbox(request):
    if request.param == "memory":
        inbox = Inbox(settled_ttl=10)
        return lambda: inbox
    kv = Memory()
    return lambda: Inbox(store=KvInboxStore(kv, "s"), settled_ttl=10)


def test_fire_receipts_coalesce_and_outlive_delivery(open_inbox, monkeypatch):
    now = 100.0
    monkeypatch.setattr(
        inbox_module,
        "time",
        SimpleNamespace(time=lambda: now, monotonic=time.monotonic, sleep=time.sleep),
    )
    here = open_inbox()
    elsewhere = open_inbox()
    first = NoteImage(b"first screenshot", "first.png")
    second = NoteImage(b"second screenshot", "second.png")
    here.put_schedule("service A", origin="check", fire="1", images=(first,))
    now = 105
    here.put_schedule("service B", origin="check", fire="2", images=(second,))
    now = 120
    here.put_schedule("service B", origin="check", fire="3", images=(second,))
    assert (
        elsewhere.put_schedule("can never replace it", origin="check", fire="1") is None
    )
    assert here.drain() == []
    (note,) = elsewhere.drain_opening()
    assert note.origin == "check" and note.kind == "mechanism"
    assert "service A" in note.text and "1 earlier fire said the same" in note.text
    assert note.images == (first, second)
    assert here.put_schedule("retry", origin="check", fire="2") is None
    elsewhere.settle()
    now = 129
    assert here.put_schedule("retry", origin="check", fire="1") is None
    now = 131
    assert here.put_schedule("new note", origin="check", fire="1") is not None


def test_concurrent_fires_leave_one_pending_note_and_keep_each_receipt(open_inbox):
    keys = [str(i) for i in range(16)]

    def put(key):
        return open_inbox().put_schedule("check failed", origin="check", fire=key)

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(note is not None for note in pool.map(put, keys + keys)) == len(keys)
    inbox = open_inbox()
    (note,) = inbox.pending()
    assert "15 earlier fires said the same" in note.text
    inbox.drain_opening()
    inbox.settle()
    assert all(put(key) is None for key in keys)
    assert inbox.pending() == []


def test_returned_opening_notes_join_a_newer_pending_note(open_inbox):
    inbox = open_inbox()
    inbox.put_schedule("service A", origin="check", fire="first")
    attempt, _ = inbox._claim()
    inbox.put_schedule("service B", origin="check", fire="second")
    inbox._requeue(attempt=attempt, tool_calls=3)
    (requeued,) = inbox.pending()
    assert requeued.text == "service A\n\nservice B"
    assert "after 3 tool calls" in inbox.render([requeued])
    assert open_inbox().put_schedule("ignored", origin="check", fire="second") is None


def test_coalesced_text_keeps_its_command_and_frame(open_inbox):
    inbox = open_inbox()
    inbox.put_schedule(
        "from first command", origin="check", fire="1", label="ws-wake", command="first"
    )
    inbox.put_schedule(
        "from second command",
        origin="check",
        fire="2",
        label="ws-wake",
        command="second",
    )
    inbox.put_schedule("command failed", origin="check", fire="3")
    (note,) = inbox.drain_opening()
    text = inbox.render([note], marked=False)
    first, second, failure = text.split("\n\n")
    assert "'first'" in first and first.endswith("\nfrom first command")
    assert "'second'" in second and second.endswith("\nfrom second command")
    assert failure.startswith("[ws-cron") and failure.endswith("\ncommand failed")


def test_openings_filter_missing_schedules_once_and_keep_final_notes():
    reads = []

    def origins():
        reads.append(True)
        return {"active"}

    inbox = Inbox(schedule_origins=origins)
    inbox.put_schedule("gone", origin="gone", fire="gone")
    inbox.put_schedule("last words", origin="ended", fire="ended", final=True)
    inbox.put_schedule("still here", origin="active", fire="active")
    inbox.put("delegate's report", kind="mechanism", origin="active", hold=True)
    assert inbox.drain() == [] and not reads
    assert len(inbox.pending()) == 4 and not inbox.pending(include_held=False)
    wake = Wake()
    assert isinstance(wake.next(inbox), Woken)
    _, notes = wake.take(inbox, wake.next(inbox))
    assert [note.text for note in notes] == [
        "last words",
        "still here",
        "delegate's report",
    ]
    assert reads == [True]
    wake.ended("completed")
    assert not inbox.pending()


def test_person_start_and_failed_woken_turn_claim_only_at_the_opening():
    with Store(memory=True) as store:
        ws = store.open("s")
        try:
            ws.files.write("cron/build.cron", "@hourly true\n")
            inbox = ws.inbox()
            tools = Toolset(ws)
            with ws.turn("previous", inbox=inbox) as turn:
                inbox.put_schedule("nightly job", origin="build", fire="1")
                assert turn.collect() == []

            with ws.turn("person", inbox=inbox) as turn:
                assert "nightly job" in turn.opening(woken=False)

            inbox.put_schedule("new failure", origin="build", fire="2")
            with ws.turn("woken", inbox=inbox) as turn:
                assert "new failure" in turn.opening()
                tools.terminal("echo work")
                turn.end("failed")

            with ws.turn("retry", inbox=inbox) as turn:
                opening = turn.opening()
                assert "new failure" in opening and "after 1 tool call." in opening
            assert not inbox.pending()
        finally:
            ws.close()


def test_wswake_uses_stdin_and_its_home_inbox_in_a_forked_call():
    with Store(memory=True) as store:
        ws = store.open("s")
        try:
            inbox = ws.inbox()
            tools = Toolset(ws, calls="fork")
            with ws.turn("test", inbox=inbox) as turn:
                assert turn.opening(woken=False) is None
                assert not tools.terminal("printf '' | ws-wake -").is_error
                assert turn.collect() == []
                command = "printf 'build passed' | ws-wake -"
                assert not tools.terminal(command).is_error
                text, notes = turn.deliver()
                (note,) = notes
                assert note.text == "build passed" and note.command == command
                assert "ws-wake" in text and "your tool call" in text
                png = b"\x89PNG\r\n\x1a\n"
                ws.files.write("report.png", png)
                assert not tools.terminal(
                    "ws-wake 'with a report' --image report.png"
                ).is_error
                _, notes = turn.deliver()
                (note,) = notes
                assert note.images == (NoteImage(png, "report.png"),)
        finally:
            ws.close()
