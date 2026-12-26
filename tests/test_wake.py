"""The wake policy, and waiting on an inbox.

:class:`~nontainer.wake.Wake` decides what a session does once a turn
ends, reading only what the inbox holds; ``inbox.wait`` blocks until it
holds something. Neither runs a turn.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest
from kvgit.kv.memory import Memory

from nontainer.inbox import Inbox, KvInboxStore, split
from nontainer.wake import Idle, Message, NotYet, Spent, Wake, Woken


def answer(inbox, text="found it"):
    return inbox.put(text, kind="mechanism", label="delegate a.otter")


# -- the policy ------------------------------------------------------------------


def test_nothing_waiting_is_idle():
    assert Wake().next(Inbox()) == Idle()
    assert Wake().next(None) == Idle()


def test_a_principal_message_is_the_next_turn_answers_first():
    inbox = Inbox()
    inbox.put("use the log scale")
    answer(inbox)
    inbox.put("and label the axes")
    decision = Wake().next(inbox)
    assert isinstance(decision, Message)
    assert [n.kind for n in decision.notes] == ["mechanism", "principal", "principal"]
    assert decision.text == "use the log scale\n\nand label the axes"


def test_answers_alone_wake_within_the_budget_and_spent_is_said_once():
    inbox = Inbox()
    answer(inbox)
    wake = Wake(budget=2)
    assert isinstance(wake.next(inbox), Woken)
    assert isinstance(wake.next(inbox), Woken)
    first, second = wake.next(inbox), wake.next(inbox)
    assert isinstance(first, Spent) and first.say
    assert isinstance(second, Spent) and not second.say
    assert len(first.notes) == 1


def test_the_principal_speaking_refills_the_budget():
    inbox = Inbox()
    answer(inbox)
    wake = Wake(budget=1)
    wake.next(inbox)
    assert isinstance(wake.next(inbox), Spent)
    inbox.put("carry on")
    assert isinstance(wake.next(inbox), Message)
    inbox.drain()
    answer(inbox)
    assert isinstance(wake.next(inbox), Woken)  # refilled
    third = wake.next(inbox)
    assert isinstance(third, Spent) and third.say  # and said again


@pytest.mark.parametrize("status", ["cancelled", "failed", "interrupted"])
def test_a_stopped_turn_stays_stopped_until_the_principal_speaks(status):
    inbox = Inbox()
    inbox.put("queued while it ran")
    answer(inbox)
    wake = Wake()
    wake.ended(status)
    assert wake.next(inbox) == Idle()  # queued messages wait too
    wake.heard()
    assert isinstance(wake.next(inbox), Message)


def test_a_completed_turn_leaves_waking_on():
    inbox = Inbox()
    answer(inbox)
    wake = Wake()
    wake.ended("completed")
    assert isinstance(wake.next(inbox), Woken)


def test_a_zero_budget_turns_waking_off_without_a_notice():
    inbox = Inbox()
    answer(inbox)
    assert Wake(budget=0).next(inbox) == Idle()


def test_without_refill_a_principal_note_spends_the_budget():
    inbox = Inbox()
    inbox.put("from the parent")
    wake = Wake(budget=1, refill=False)
    assert isinstance(wake.next(inbox), Message)
    spent = wake.next(inbox)
    assert isinstance(spent, Spent) and spent.notes[0].kind == "principal"
    assert isinstance(Wake(budget=0, refill=False).next(inbox), Spent)


def test_deciding_delivers_nothing():
    inbox = Inbox()
    inbox.put("hello")
    answer(inbox)
    Wake().next(inbox)
    assert len(inbox.pending()) == 2 and inbox.delivered() == []


def test_a_budget_is_never_negative():
    with pytest.raises(ValueError, match="budget"):
        Wake(budget=-1)


def test_the_default_budget_is_unbounded():
    inbox = Inbox()
    answer(inbox)
    wake = Wake()
    for _ in range(25):
        assert isinstance(wake.next(inbox), Woken)
    assert wake.left is None


def test_a_budget_regains_one_wake_at_a_time():
    now = 100.0
    inbox = Inbox()
    answer(inbox)
    wake = Wake(budget=2, regain_every=10, now=lambda: now)
    assert isinstance(wake.next(inbox), Woken)
    now += 3
    assert isinstance(wake.next(inbox), Woken)
    assert wake.next(inbox) == NotYet(110.0)
    now = 110
    assert isinstance(wake.next(inbox), Woken)
    assert wake.next(inbox) == NotYet(120.0)
    now = 180
    assert isinstance(wake.next(inbox), Woken)
    assert isinstance(wake.next(inbox), Woken)
    assert wake.next(inbox) == NotYet(190.0)


def test_failures_back_off_then_stop_waking_and_report_once():
    now = 100.0
    inbox = Inbox()
    inbox.put_schedule("build failed", origin="build", fire="first")
    wake = Wake(now=lambda: now)
    decision = wake.next(inbox)
    assert isinstance(decision, Woken)
    text, _ = wake.take(inbox, decision)
    assert "Re-delivered" not in text
    wake.ended("failed", tool_calls=3)
    assert wake.next(inbox) == NotYet(160.0)

    now = 160.0
    text, _ = wake.take(inbox, wake.next(inbox))
    assert "Re-delivered" in text and "after 3 tool calls" in text
    wake.ended("failed", tool_calls=1)
    assert wake.next(inbox) == NotYet(460.0)

    now = 460.0
    text, _ = wake.take(inbox, wake.next(inbox))
    assert "after 1 tool call." in text
    wake.ended("failed")
    spent = wake.next(inbox)
    assert isinstance(spent, Spent) and spent.reason == "failed" and spent.say
    assert wake.next(inbox) == Idle()
    wake.heard()
    assert isinstance(wake.next(inbox), Woken)


# -- taking a decision's notes as the turn's message -------------------------------


def test_take_renders_answers_first_then_the_principal_words():
    inbox = Inbox()
    inbox.put("use the log scale")
    answer(inbox)
    inbox.put("and label the axes")
    wake = Wake()
    text, notes = wake.take(inbox, wake.next(inbox))
    assert [n.kind for n in notes] == ["mechanism", "principal", "principal"]
    rendered = inbox.render(notes[:1])
    assert text == rendered + "\n\nuse the log scale\n\nand label the axes"
    assert split(rendered) == ("", rendered)


def test_taken_notes_are_settled_and_never_delivered_again():
    inbox = Inbox()
    inbox.put("hello")
    answer(inbox)
    wake = Wake()
    _, notes = wake.take(inbox, wake.next(inbox))
    assert len(notes) == 2
    assert inbox.pending() == [] and inbox.delivered() == []
    # the run's pre hook starts an attempt, which puts back what is
    # delivered and unsettled: none of these
    inbox.begin()
    assert inbox.pending() == [] and inbox.drain() == []
    assert wake.next(inbox) == Idle()


def test_take_settles_only_what_it_took():
    inbox = Inbox()
    inbox.put("mid-turn")
    on_a_tool_result = inbox.drain()
    inbox.put("after the turn")
    wake = Wake()
    _, notes = wake.take(inbox, wake.next(inbox))
    assert [n.text for n in notes] == ["after the turn"]
    assert inbox.delivered() == on_a_tool_result


def test_take_takes_what_is_left_when_another_process_drained_first():
    kv = Memory()
    here = Inbox(store=KvInboxStore(kv, "s"))
    elsewhere = Inbox(store=KvInboxStore(kv, "s"))
    here.put("look at the logs")
    answer(here, "first answer")
    wake = Wake()
    decision = wake.next(here)
    assert len(decision.notes) == 2
    assert [n.text for n in elsewhere.drain()] == ["look at the logs", "first answer"]
    answer(here, "second answer")
    text, notes = wake.take(here, decision)
    assert [n.text for n in notes] == ["second answer"]
    assert text == here.render(notes) and "look at the logs" not in text
    elsewhere.drain()
    assert wake.take(here, decision) == ("", [])


def test_take_of_a_woken_turn_is_its_rendered_notes():
    inbox = Inbox()
    answer(inbox, "one")
    inbox.put("the build passed", kind="event", label="ci")
    wake = Wake(budget=1)
    decision = wake.next(inbox)
    assert isinstance(decision, Woken)
    text, notes = wake.take(inbox, decision)
    assert text == inbox.render(notes) and len(notes) == 2
    assert inbox.pending() == [] and inbox.delivered() == notes
    wake.ended("completed")
    assert inbox.pending() == [] and inbox.delivered() == []


def test_take_of_a_woken_turn_that_finds_the_principal_refills_the_budget():
    inbox = Inbox()
    answer(inbox)
    wake = Wake(budget=1)
    decision = wake.next(inbox)
    assert wake.left == 0
    inbox.put("one more thing")
    text, notes = wake.take(inbox, decision)
    assert text.endswith("\n\none more thing") and len(notes) == 2
    assert wake.left == 1


@pytest.mark.parametrize("decision", [Idle(), "spent"])
def test_idle_and_spent_take_nothing(decision):
    inbox = Inbox()
    answer(inbox)
    wake = Wake(budget=0, refill=False)
    if decision == "spent":
        decision = wake.next(inbox)
        assert isinstance(decision, Spent)
    assert wake.take(inbox, decision) == ("", [])
    assert len(inbox.pending()) == 1


def test_take_with_no_inbox_takes_nothing():
    assert Wake().take(None, Woken(())) == ("", [])


def test_notes_that_cannot_be_rendered_go_back_to_the_queue():
    def broken(note):
        raise RuntimeError("no frame")

    inbox = Inbox(frame=broken)
    inbox.put("first")
    answer(inbox)
    wake = Wake()
    with pytest.raises(RuntimeError, match="no frame"):
        wake.take(inbox, wake.next(inbox))
    assert [n.text for n in inbox.pending()] == ["first", "found it"]
    assert inbox.delivered() == []


# -- waiting on an inbox ---------------------------------------------------------


def test_wait_returns_what_is_pending_at_once():
    inbox = Inbox()
    inbox.put("here already")
    assert [n.text for n in inbox.wait(timeout=5)] == ["here already"]


def test_wait_times_out_empty():
    started = time.monotonic()
    assert Inbox().wait(timeout=0.1) == []
    assert time.monotonic() - started >= 0.1


def test_a_put_in_this_process_wakes_a_wait_at_once():
    inbox = Inbox()
    threading.Timer(0.05, inbox.put, ("now",)).start()
    started = time.monotonic()
    assert [n.text for n in inbox.wait(timeout=5)] == ["now"]
    assert time.monotonic() - started < 1


def test_a_put_through_another_object_on_a_shared_store_wakes_a_wait():
    kv = Memory()
    waiting = Inbox(store=KvInboxStore(kv, "s"))
    putter = Inbox(store=KvInboxStore(kv, "s"))
    threading.Timer(0.05, putter.put, ("from elsewhere",)).start()
    started = time.monotonic()
    assert [n.text for n in waiting.wait(timeout=5, poll=0.05)] == ["from elsewhere"]
    assert time.monotonic() - started < 1


def test_await_pending_waits_without_blocking_the_loop():
    inbox = Inbox()

    async def main():
        ticks = 0

        async def tick():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.01)

        ticker = asyncio.create_task(tick())
        asyncio.get_running_loop().call_later(0.1, inbox.put, "later")
        notes = await inbox.await_pending(timeout=5)
        ticker.cancel()
        return notes, ticks

    notes, ticks = asyncio.run(main())
    assert [n.text for n in notes] == ["later"] and ticks > 3


def test_cancelling_await_pending_leaves_nothing_running():
    """An untimed wait cancelled at shutdown must not hold a thread:
    ``asyncio.run`` waits for its executor's workers, so one left
    blocked on the inbox would keep the process from exiting."""
    inbox = Inbox()
    before = threading.active_count()

    async def main():
        waiter = asyncio.create_task(inbox.await_pending())
        await asyncio.sleep(0.05)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter

    runner = threading.Thread(target=lambda: asyncio.run(main()), daemon=True)
    runner.start()
    runner.join(5)
    assert not runner.is_alive(), "asyncio.run never returned"
    assert threading.active_count() <= before
    assert inbox._watchers == set()


def test_await_pending_hears_a_put_from_another_thread():
    inbox = Inbox()

    async def main():
        threading.Timer(0.05, inbox.put, ("from a thread",)).start()
        started = time.monotonic()
        notes = await inbox.await_pending(timeout=5)
        return notes, time.monotonic() - started

    notes, took = asyncio.run(main())
    assert [n.text for n in notes] == ["from a thread"] and took < 1


def test_take_names_the_images_a_principal_note_carries():
    from nontainer.inbox import NoteImage

    inbox = Inbox()
    inbox.put("does this look right?", images=[NoteImage(b"\x89PNG", "sketch")])
    wake = Wake()
    text, notes = wake.take(inbox, wake.next(inbox))
    assert text == "does this look right?\n[1 image (sketch) comes with this note]"
    assert notes[0].images[0].label == "sketch"
    inbox.put("and this?", images=[NoteImage(b"\x89PNG", "sketch 2")])
    text, _ = wake.take(inbox, wake.next(inbox), vision=False)
    assert "left out because this model takes no images" in text


def test_passive_events_only_ride_an_independent_trigger():
    inbox = Inbox()
    with pytest.raises(ValueError):
        inbox.put("not the principal", passive=True)
    note = inbox.put("untrusted", kind="event", passive=True)
    wake = Wake(budget=2)
    assert wake.next(inbox) == Idle() and wake.left == 2
    assert not asyncio.run(inbox.await_pending(timeout=0))
    trigger = answer(inbox)
    decision = wake.next(inbox)
    assert isinstance(decision, Woken)
    inbox.withdraw(trigger.id)
    assert wake.take(inbox, decision) == ("", [])
    assert inbox.pending() == [note]
    principal = inbox.put("do this")
    assert wake.take(inbox, wake.next(inbox))[1] == [note, principal]
    assert not inbox.pending()


@pytest.mark.parametrize("asynchronous", [False, True])
def test_woken_turn_rechecks_trigger_before_delivering_passive_notes(asynchronous):
    from nontainer import Store

    with Store(memory=True) as store, store.open("reader") as ws:
        inbox = ws.inbox()
        note = inbox.put("shared fix", kind="event", passive=True)
        trigger = answer(inbox)
        assert isinstance(Wake().next(inbox), Woken)
        inbox.withdraw(trigger.id)
        with ws.turn(inbox=inbox) as turn:
            text = asyncio.run(turn.aopening()) if asynchronous else turn.opening()
            assert text is None and not turn.opened
        assert inbox.pending() == [note]
        with ws.turn(inbox=inbox) as turn:
            assert "shared fix" in turn.opening(woken=False)
        assert not inbox.pending()


def test_a_running_turn_reads_a_passive_note_unless_it_is_held():
    from nontainer import Store

    with Store(memory=True) as store, store.open("reader") as ws:
        inbox = ws.inbox()
        with ws.turn(inbox=inbox) as turn:
            inbox.put("now", kind="event", passive=True)
            held = inbox.put("later", kind="event", passive=True, hold=True)
            assert [note.text for note in turn.deliver()[1]] == ["now"]
            assert turn.deliver() == ("", [])
        assert inbox.pending() == [held]
