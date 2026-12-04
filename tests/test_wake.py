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

from nontainer.inbox import Inbox, KvInboxStore
from nontainer.wake import Idle, Message, Spent, Wake, Woken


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


def test_answers_waiting_outside_the_inbox_count():
    wake = Wake(budget=1)
    assert wake.next(Inbox(), answers_waiting=True) == Woken(())
    assert isinstance(wake.next(Inbox(), answers_waiting=True), Spent)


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
