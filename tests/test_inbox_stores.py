"""The inbox's contract, on every store it ships with.

Each test runs against three stores: this process's memory (the
default), a kvgit in-memory key-value store, and a nontainer store on
disk (kvgit's SQLite). ``open_inbox()`` returns a new ``Inbox`` object
on the SAME notes each time it is called, the way a second worker
would open it, so a test can tell one object's attempts from
another's. A store of an embedder's own is held to the same contract
by adding it to ``STORES``.

The cross-process tests at the end use the disk store only: two
spawned processes, each with its own ``Store`` and ``Inbox``.
"""

from __future__ import annotations

import multiprocessing
import threading
import time
from collections.abc import Callable

import pytest
from kvgit.kv.memory import Memory

from nontainer.errors import NotSupportedError
from nontainer.inbox import (
    KEY_PREFIX,
    Inbox,
    InboxStore,
    KvInboxStore,
    MemoryInboxStore,
    NoteImage,
)
from nontainer.protocol import Answer
from nontainer.store import Store


def _memory(tmp_path, **kw) -> Callable[[], Inbox]:
    store = MemoryInboxStore()
    return lambda: Inbox(store=store, **kw)


def _kv(tmp_path, **kw) -> Callable[[], Inbox]:
    kv = Memory()
    return lambda: Inbox(store=KvInboxStore(kv, "s"), **kw)


def _disk(tmp_path, **kw) -> Callable[[], Inbox]:
    path = str(tmp_path / "store")
    return lambda: Store(path).inbox("s", **kw)


STORES = {"memory": _memory, "kv": _kv, "disk": _disk}


@pytest.fixture(params=sorted(STORES))
def make(request, tmp_path):
    """A factory taking Inbox settings and returning ``open_inbox``."""
    return lambda **kw: STORES[request.param](tmp_path, **kw)


@pytest.fixture
def open_inbox(make):
    return make()


def test_every_store_is_an_inbox_store(open_inbox):
    assert isinstance(open_inbox().store, InboxStore)


def test_notes_keep_arrival_order_across_objects(open_inbox):
    a, b = open_inbox(), open_inbox()
    a.put("first")
    b.put("second")
    a.put("third")
    assert [n.text for n in b.pending()] == ["first", "second", "third"]
    assert [n.text for n in a.drain()] == ["first", "second", "third"]
    assert b.pending() == []


def test_a_retried_put_returns_the_note_already_there(open_inbox):
    a, b = open_inbox(), open_inbox()
    first = a.put("use Boston instead", id="msg-1")
    again = b.put("use Boston instead", id="msg-1")
    assert again == first
    assert [n.id for n in a.pending()] == ["msg-1"]

    a.drain()
    # delivered now: the retry still finds it, and queues nothing
    assert b.put("use Boston instead", id="msg-1") == first
    assert a.pending() == []
    assert [n.id for n in a.delivered()] == ["msg-1"]


def test_an_id_reused_for_a_different_note_is_refused(open_inbox):
    inbox = open_inbox()
    inbox.put("use Boston instead", id="msg-1")
    with pytest.raises(ValueError, match="different text"):
        inbox.put("use Denver instead", id="msg-1")
    with pytest.raises(ValueError, match="different kind"):
        inbox.put("use Boston instead", id="msg-1", kind="event")
    assert [n.text for n in inbox.pending()] == ["use Boston instead"]


def test_an_if_absent_put_keeps_whichever_note_came_first(open_inbox):
    a, b = open_inbox(), open_inbox()
    first = a.put("call t1 ended", id="call-t1.x", call="t1", if_absent=True)
    # a second producer telling of the same thing, differently
    other = b.put("call t1 was lost", id="call-t1.x", call="t1", if_absent=True)
    assert other == first
    assert [n.text for n in a.pending()] == ["call t1 ended"]
    a.drain()
    a.settle()
    # settled, it still stands: the second word queues nothing
    assert b.put("call t1 was lost", id="call-t1.x", if_absent=True) == first
    assert a.pending() == [] and a.delivered() == []


def test_an_if_absent_put_needs_an_id(open_inbox):
    with pytest.raises(ValueError, match="needs the note's id"):
        open_inbox().put("hi", if_absent=True)


def test_a_note_reused_with_a_different_call_is_refused(open_inbox):
    inbox = open_inbox()
    inbox.put("ended", id="call-t1.x", call="t1")
    with pytest.raises(ValueError, match="different call"):
        inbox.put("ended", id="call-t1.x", call="t2")


@pytest.mark.parametrize("bad", ["", "has space", "tab\there", "x" * 201, 7])
def test_a_note_id_must_be_a_short_printable_token(open_inbox, bad):
    with pytest.raises(ValueError):
        open_inbox().put("hi", id=bad)


def test_a_settled_named_note_is_remembered(open_inbox):
    inbox = open_inbox()
    inbox.put("once", id="msg-1")
    inbox.drain()
    inbox.settle()
    # a producer retrying after the note settled must not queue it again
    inbox.put("once", id="msg-1")
    assert inbox.pending() == [] and inbox.delivered() == []


def test_a_settled_named_note_is_forgotten_after_its_ttl(make):
    inbox = make(settled_ttl=0)()
    inbox.put("once", id="msg-1")
    inbox.drain()
    inbox.settle()
    inbox.put("once", id="msg-1")
    assert [n.id for n in inbox.pending()] == ["msg-1"]


def test_a_named_note_can_be_put_again_once_its_window_passes(make):
    """The settled row is forgotten in the same change that puts the id
    again, so the old body must give way to the new one."""
    inbox = make(settled_ttl=60)()
    inbox.put("once", id="msg-1")
    inbox.drain()
    inbox.settle()
    inbox.put("once", id="msg-1")
    assert inbox.pending() == []  # still inside the window
    # The window passes. Each change reads settled_ttl afresh, so the
    # settled row outlives the settle and is forgotten only by this put.
    inbox.settled_ttl = 0
    again = inbox.put("a different note now", id="msg-1")
    assert [n.text for n in inbox.pending()] == ["a different note now"]
    assert inbox.pending()[0] == again


def test_a_minted_note_is_forgotten_once_settled(open_inbox):
    inbox = open_inbox()
    inbox.put("one")
    inbox.drain()
    inbox.settle()
    assert inbox.store.rows() == []


def test_a_withdrawn_named_note_does_not_come_back(open_inbox):
    inbox = open_inbox()
    inbox.put("never mind", id="msg-1")
    assert inbox.withdraw("msg-1") is True
    inbox.put("never mind", id="msg-1")
    assert inbox.pending() == []
    assert inbox.withdraw("msg-1") is False


def test_a_withdrawn_note_ends_withdrawn_not_settled(open_inbox):
    """Taken back unread is its own end state, so a reader can tell it
    from a note that was read and done."""
    a, b = open_inbox(), open_inbox()
    a.put("never mind", id="msg-1")
    a.put("read this", id="msg-2")
    a.withdraw("msg-1")
    b.drain()
    b.settle()
    states = {row.id: row.state for row in a.store.rows()}
    assert states == {"msg-1": "withdrawn", "msg-2": "settled"}
    assert a.pending() == [] and a.delivered() == []


def test_a_minted_note_is_forgotten_once_withdrawn(open_inbox):
    inbox = open_inbox()
    note = inbox.put("one")
    assert inbox.withdraw(note.id) is True
    assert inbox.store.rows() == []


def test_a_withdrawn_named_note_is_forgotten_after_its_ttl(make):
    inbox = make(settled_ttl=0)()
    inbox.put("once", id="msg-1")
    inbox.withdraw("msg-1")
    inbox.put("once", id="msg-1")
    assert [n.id for n in inbox.pending()] == ["msg-1"]


def test_retire_ends_notes_and_says_what_each_was(open_inbox):
    a, b = open_inbox(), open_inbox()
    a.put("pending", id="p")
    a.put("delivered", id="d")
    b.drain()  # takes p and d
    a.put("still pending", id="q")
    a.put("settled", id="s")
    a.drain()
    a.settle()  # takes q and s, then settles them
    a.put("withdrawn", id="w")
    a.withdraw("w")
    a.put("left alone", id="x")
    b.restore([n for n in b.delivered() if n.id == "p"])  # p pending again

    before = a.retire(["p", "d", "s", "w", "q", "missing"])
    assert before == {
        "p": "pending",
        "d": "delivered",
        "q": "settled",
        "s": "settled",
        "w": "withdrawn",
    }
    states = {row.id: row.state for row in a.store.rows()}
    assert states == {
        "p": "withdrawn",
        "d": "settled",
        "q": "settled",
        "s": "settled",
        "w": "withdrawn",
        "x": "pending",
    }
    assert [n.id for n in a.pending()] == ["x"]


def test_withdraw_all_takes_notes_back_together_or_none_while_one_is_delivered(
    open_inbox,
):
    inbox = open_inbox()
    inbox.put("a", id="a")
    inbox.put("b", id="b")
    inbox.drain()
    inbox.put("c", id="c")
    assert inbox.withdraw_all(["b", "c"]) is False
    assert {row.id: row.state for row in inbox.store.rows()}["c"] == "pending"
    inbox.settle()
    inbox.put("d", id="d")
    assert inbox.withdraw_all(["a", "c", "d", "missing"]) is True
    states = {row.id: row.state for row in inbox.store.rows()}
    assert states == {
        "a": "settled",
        "b": "settled",
        "c": "withdrawn",
        "d": "withdrawn",
    }
    assert inbox.withdraw_all([]) is True


def test_a_retired_note_is_never_delivered_again(open_inbox):
    """Retired while delivered under an attempt that is then thrown away
    or abandoned: no requeue, recover or begin brings it back."""
    holder, producer = open_inbox(), open_inbox()
    producer.put("for the old reader", id="m")
    holder.drain()
    assert producer.retire(["m"]) == {"m": "delivered"}
    assert holder.requeue() == 0
    holder.begin()
    assert producer.recover() == 0
    assert holder.drain() == [] and producer.pending() == []


def test_a_retried_put_of_a_retired_note_does_not_bring_it_back(open_inbox):
    inbox = open_inbox()
    inbox.put("once", id="m")
    inbox.retire(["m"])
    assert inbox.put("once", id="m").id == "m"
    assert inbox.pending() == []


def test_retiring_nothing_writes_nothing(open_inbox):
    inbox = open_inbox()
    assert inbox.retire([]) == {}
    assert inbox.retire(["nobody"]) == {}


def test_settle_and_requeue_touch_only_their_own_attempt(open_inbox):
    """Two workers delivering from one inbox: one throwing its attempt
    away must not take back what the other delivered."""
    tool, other = open_inbox(), open_inbox()
    tool.put("for the tool")
    tool.drain()
    other.put("for the other")
    other.drain()

    assert other.requeue() == 1
    assert [n.text for n in tool.pending()] == ["for the other"]
    assert [n.text for n in tool.delivered(attempt=tool.attempt)] == ["for the tool"]

    tool.settle()
    assert [n.text for n in other.delivered()] == []
    assert [n.text for n in other.pending()] == ["for the other"]


def test_requeue_puts_delivered_notes_ahead_of_newer_ones(open_inbox):
    inbox = open_inbox()
    inbox.put("early")
    inbox.drain()
    inbox.put("late")
    assert inbox.requeue() == 1
    assert [n.text for n in inbox.pending()] == ["early", "late"]


def test_requeue_puts_a_note_back_behind_one_pending_from_before(open_inbox):
    """Two attempts handed back in either order leave the queue in the
    order the notes were said."""
    inbox = open_inbox()
    inbox.put("said first")
    inbox.drain()
    inbox.put("said second")
    attempt, _ = inbox.claim()
    inbox.put("said third")
    assert inbox.requeue() == 1
    assert inbox.requeue(attempt=attempt) == 1
    assert [n.text for n in inbox.pending()] == [
        "said first",
        "said second",
        "said third",
    ]


def test_restore_puts_just_these_notes_back_in_the_order_given(open_inbox):
    inbox = open_inbox()
    earlier = inbox.put("delivered earlier")
    inbox.drain()
    a = inbox.put("a")
    b = inbox.put("b")
    inbox.put("queued since")
    notes = inbox.drain()
    inbox.restore([b, a])
    assert [n.text for n in inbox.pending()] == ["b", "a"]
    assert {n.id for n in inbox.delivered()} == {earlier.id, notes[2].id}


def test_begin_puts_back_what_the_last_attempt_delivered(open_inbox):
    inbox = open_inbox()
    first = inbox.attempt
    inbox.put("seen by a thrown-away attempt")
    inbox.drain()
    second = inbox.begin()
    assert second != first and inbox.attempt == second
    assert [n.text for n in inbox.pending()] == ["seen by a thrown-away attempt"]
    inbox.drain()
    assert [n.text for n in inbox.delivered(attempt=second)] == [
        "seen by a thrown-away attempt"
    ]


def test_a_claim_is_its_own_attempt_until_begun(open_inbox):
    host = open_inbox()
    host.put("for the follow-up")
    current = host.attempt
    attempt, notes = host.claim()
    assert attempt != current and host.attempt == current
    assert [n.text for n in notes] == ["for the follow-up"]

    # the turn that ended before the claim settles nothing of it
    host.settle()
    assert [n.text for n in host.delivered(attempt=attempt)] == ["for the follow-up"]

    # the follow-up turn adopts the claim, and its end settles it
    host.begin(attempt)
    host.settle()
    assert host.delivered() == []


def test_a_claim_not_taken_up_can_be_handed_back(open_inbox):
    host = open_inbox()
    host.put("wait for the human")
    attempt, _ = host.claim()
    assert host.requeue(attempt=attempt) == 1
    assert [n.text for n in host.pending()] == ["wait for the human"]


def test_a_claim_by_id_takes_only_that_note(open_inbox):
    host = open_inbox()
    a = host.put("a")
    host.put("b")
    attempt, notes = host.claim([a.id])
    assert [n.id for n in notes] == [a.id]
    assert [n.text for n in host.pending()] == ["b"]
    assert [n.text for n in host.delivered(attempt=attempt)] == ["a"]
    host.begin(attempt)
    host.settle()
    assert host.delivered() == [] and [n.text for n in host.pending()] == ["b"]


def test_a_claim_by_id_returns_what_was_pending_in_queue_order(open_inbox):
    host = open_inbox()
    a, b, c = host.put("a"), host.put("b"), host.put("c")
    _, notes = host.claim([c.id, a.id, "never-here"])
    assert [n.id for n in notes] == [a.id, c.id]
    assert [n.id for n in host.pending()] == [b.id]


def test_a_claim_by_id_reports_a_note_taken_first(open_inbox):
    """Another worker took the note: the claim gets nothing, and the
    note behind it stays pending."""
    host, other = open_inbox(), open_inbox()
    a = host.put("a")
    other.drain()
    b = host.put("b")
    attempt, notes = host.claim([a.id])
    assert notes == []
    assert [n.id for n in host.pending()] == [b.id]
    assert host.delivered(attempt=attempt) == []
    withdrawn = host.put("c")
    assert host.withdraw(withdrawn.id)
    assert host.claim([withdrawn.id])[1] == []


def test_a_note_claimed_out_of_order_goes_back_behind_the_earlier_one(open_inbox):
    host = open_inbox()
    host.put("said first")
    second = host.put("said second")
    attempt, _ = host.claim([second.id])
    host.put("said third")
    assert host.requeue(attempt=attempt) == 1
    assert [n.text for n in host.pending()] == [
        "said first",
        "said second",
        "said third",
    ]


def test_a_claim_of_no_ids_takes_nothing(open_inbox):
    host = open_inbox()
    host.put("a")
    attempt, notes = host.claim([])
    assert notes == [] and host.delivered(attempt=attempt) == []
    assert [n.text for n in host.pending()] == ["a"]


def test_a_claim_wants_note_ids(open_inbox):
    host = open_inbox()
    note = host.put("a")
    with pytest.raises(TypeError, match="collection of note ids"):
        host.claim(note.id)
    with pytest.raises(ValueError, match="note id is a string"):
        host.claim([note])
    assert [n.id for n in host.pending()] == [note.id]


def test_deliver_now_belongs_to_the_attempt(open_inbox):
    inbox = open_inbox()
    note = inbox.deliver_now("an answer", kind="mechanism", label="delegate otter")
    assert [n.id for n in inbox.delivered(attempt=inbox.attempt)] == [note.id]
    assert inbox.requeue() == 1
    assert [n.id for n in inbox.pending()] == [note.id]


def test_a_note_keeps_its_fields_and_answer(open_inbox):
    answer = Answer(
        text="rates are monthly",
        status="answered",
        ref="s.otter@abc123",
        branch="s.otter",
        changed={"seed": ("notes.md",), "elsewhere": ()},
        artifacts=(("chart", "out/chart.png"),),
        provenance={"chain": ["s", "s.otter"]},
    )
    a, b = open_inbox(), open_inbox()
    put = a.put(
        "it answered",
        kind="mechanism",
        label="delegate otter",
        call="t4",
        answer=answer,
    )
    got = b.pending()[0]
    assert got == put
    assert got.call == "t4"
    assert got.answer == answer
    assert got.created == put.created


PNG = b"\x89PNG\r\n\x1a\n" + b"pixels" * 16


def test_a_note_keeps_its_images(open_inbox):
    a, b = open_inbox(), open_inbox()
    images = (NoteImage(PNG, "capture 1"), NoteImage(PNG + b"2", "capture 2"))
    put = a.put("it ended", kind="mechanism", label="ws-ps", images=images)
    got = b.pending()[0]
    assert got.images == images
    assert got == put


def test_a_retried_put_must_carry_the_same_images(open_inbox):
    inbox = open_inbox()
    inbox.put("shot", id="m-1", images=[NoteImage(PNG, "capture 1")])
    again = inbox.put("shot", id="m-1", images=[NoteImage(PNG, "capture 1")])
    assert again.images == (NoteImage(PNG, "capture 1"),)
    with pytest.raises(ValueError, match="images"):
        inbox.put("shot", id="m-1", images=[NoteImage(PNG + b"!", "capture 1")])


def test_a_note_image_is_png_bytes(open_inbox):
    with pytest.raises(ValueError, match="NoteImage"):
        open_inbox().put("shot", images=["capture-1.png"])


def test_notes_whose_ids_nest_keep_their_own_images(open_inbox):
    """Image keys sit in a directory of their own, so an id holding a
    ``/`` never lands on another note's image."""
    inbox = open_inbox()
    inbox.put("outer", id="x", images=[NoteImage(PNG, "outer")])
    inbox.put("inner", id="x/0", images=[NoteImage(PNG + b"i", "inner")])
    got = {n.id: n.images for n in inbox.pending()}
    assert got == {
        "x": (NoteImage(PNG, "outer"),),
        "x/0": (NoteImage(PNG + b"i", "inner"),),
    }


def test_a_shared_inbox_keeps_images_out_of_its_state_and_bodies():
    kv = Memory()
    inbox = Inbox(store=KvInboxStore(kv, "s"))
    inbox.put("shot", images=[NoteImage(PNG, "capture 1"), NoteImage(PNG, "capture 2")])
    prefix = f"{KEY_PREFIX}s/"
    images = sorted(kv.keys(prefix + "image/"))
    assert len(images) == 2 and all(kv.get(k) == PNG for k in images)
    assert PNG not in kv.get(prefix + "state")
    (body,) = kv.keys(prefix + "note/")
    assert PNG not in kv.get(body)
    # A minted note is forgotten as it settles, its images with it.
    inbox.drain()
    inbox.settle()
    assert list(kv.keys(prefix + "image/")) == []
    assert list(kv.keys(prefix + "note/")) == []


def test_a_note_put_again_under_a_forgotten_id_drops_the_old_images():
    kv = Memory()
    inbox = Inbox(store=KvInboxStore(kv, "s"), settled_ttl=60)
    two = [NoteImage(PNG, "capture 1"), NoteImage(PNG, "capture 2")]
    inbox.put("first run", id="run", images=two)
    inbox.drain()
    inbox.settle()
    inbox.settled_ttl = 0  # the settled row is forgotten by the next put
    inbox.put("second run", id="run", images=[NoteImage(PNG + b"2", "capture 1")])
    assert len(list(kv.keys(f"{KEY_PREFIX}s/image/"))) == 1
    assert inbox.pending()[0].images == (NoteImage(PNG + b"2", "capture 1"),)


class _ImagesGap(Memory):
    """A key-value store that runs ``gap`` once, just before the first
    read of image keys: another writer getting in between a note's body
    and its images, on cue."""

    gap: Callable[[], object] | None = None

    def get_many(self, *args):
        keys = self._normalize_keys(args)
        if self.gap is not None and any("/image/" in k for k in keys):
            gap, self.gap = self.gap, None
            gap()
        return super().get_many(keys)


def test_a_note_replaced_while_its_images_are_read_is_never_mixed():
    """The old note's text must never come back with the new one's
    images: its id forgotten and put again between the two reads."""
    kv = _ImagesGap()
    reader = Inbox(store=KvInboxStore(kv, "s"), settled_ttl=0)
    writer = Inbox(store=KvInboxStore(kv, "s"), settled_ttl=0)
    reader.put("first", id="shot", images=[NoteImage(PNG, "capture 1")])

    def replace_it():
        writer.withdraw("shot")
        writer.put("second", id="shot", images=[NoteImage(PNG + b"2", "capture 1")])

    kv.gap = replace_it
    (got,) = reader.pending()
    assert (got.text, got.images[0].png) == ("second", PNG + b"2")


class _GapStore(MemoryInboxStore):
    """A memory store that runs ``gap`` once, just after a change has
    been written and before it returns: another thread getting in
    between, on cue."""

    gap: Callable[[], object] | None = None

    def change(self, decide):
        result = super().change(decide)
        gap, self.gap = self.gap, None
        if gap is not None:
            gap()
        return result


def test_a_drain_returns_its_notes_whatever_happens_after_it_lands():
    """Settling the attempt right after a drain wrote its rows forgets
    the notes' bodies; the drain must already hold them, or the notes
    are delivered to no one."""
    store = _GapStore()
    inbox = Inbox(store=store)
    inbox.put("use Boston instead")
    store.gap = inbox.settle
    assert [n.text for n in inbox.drain()] == ["use Boston instead"]


def test_a_store_may_hold_a_plain_lock_while_it_decides():
    """``decide`` reads bodies through the ``read`` it is handed, never
    through the store's public methods, so a store that takes the same
    non-reentrant lock in ``notes`` and ``change`` does not deadlock on
    a retried put or a drain."""

    class Strict(MemoryInboxStore):
        def notes(self, ids):
            with self._lock:  # a plain Lock: re-entering it would hang
                return self._read_held(ids)

    inbox = Inbox(store=Strict())

    def exercise() -> None:
        inbox.put("once", id="msg-1")
        inbox.put("once", id="msg-1")
        assert [n.text for n in inbox.drain()] == ["once"]

    worker = threading.Thread(target=exercise, daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive(), "the inbox re-entered its store from decide"


def test_tool_delivery_and_a_claim_never_both_take_a_note(open_inbox):
    """#351's race, in threads: each note goes to exactly one side."""
    tool, host = open_inbox(), open_inbox()
    for i in range(100):
        note = tool.put(f"note {i}")
        barrier = threading.Barrier(2)
        got: dict[str, list[str]] = {}

        def drain() -> None:
            barrier.wait()
            got["tool"] = [n.id for n in tool.drain()]

        def claim() -> None:
            barrier.wait()
            got["host"] = [n.id for n in host.claim()[1]]

        threads = [threading.Thread(target=drain), threading.Thread(target=claim)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sorted(got["tool"] + got["host"]) == [note.id], i


def test_tool_delivery_and_a_claim_by_id_never_both_take_a_note(open_inbox):
    """The same race for a claim of one note: the note goes to one
    side, and the note behind it to the tool or to nobody."""
    tool, host = open_inbox(), open_inbox()
    for i in range(100):
        wanted = tool.put(f"wanted {i}")
        behind = tool.put(f"behind {i}")
        barrier = threading.Barrier(2)
        got: dict[str, list[str]] = {}

        def drain() -> None:
            barrier.wait()
            got["tool"] = [n.id for n in tool.drain()]

        def claim() -> None:
            barrier.wait()
            got["host"] = [n.id for n in host.claim([wanted.id])[1]]

        threads = [threading.Thread(target=drain), threading.Thread(target=claim)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert behind.id not in got["host"], i
        assert sorted(
            got["tool"] + got["host"] + [n.id for n in tool.pending()]
        ) == sorted([wanted.id, behind.id]), i


# -- the session's inbox on a store ---------------------------------------------


def test_a_session_inbox_is_shared_by_workspaces_on_the_store(tmp_path):
    store = Store(tmp_path / "store")
    with store.open("s") as ws:
        ws.inbox().put("hello", id="msg-1")
        assert ws.inbox() is ws.inbox()
    other = Store(tmp_path / "store")
    assert [n.id for n in other.inbox("s").pending()] == ["msg-1"]


def test_deleting_a_session_deletes_its_inbox(tmp_path):
    store = Store(tmp_path / "store")
    with store.open("s"):
        pass
    store.inbox("s").put("hello")
    store.inbox("t").put("kept")
    store.delete("s")
    assert store.inbox("s").pending() == []
    assert [n.text for n in store.inbox("t").pending()] == ["kept"]


def test_a_store_tag_snapshot_has_no_inbox(tmp_path):
    """A snapshot at a store tag reads through a borrowed branch: its
    ``session`` is another session's name, whose inbox it must not
    reach."""
    store = Store(tmp_path / "store")
    with store.open("author") as ws:
        ws.terminal("echo one > a.txt")
        store.tags.add(ws, "v1")
    store.inbox("author").put("for the author only")
    with store.tags.at("v1") as snap, pytest.raises(NotSupportedError, match="frozen"):
        snap.inbox()


def test_a_store_without_a_kvgit_backend_has_no_shared_inbox(tmp_path):
    with pytest.raises(NotSupportedError):
        Store(tmp_path / "store", backend="agentfs").inbox("s")


def test_an_inbox_needs_a_session_name(tmp_path):
    with pytest.raises(ValueError, match="session id"):
        Store(tmp_path / "store").inbox("@store/x")


# -- leases on deliveries ----------------------------------------------------------

# A lease window wide enough that a CI runner stalling on a disk write
# or a thread switch for a few hundred milliseconds does not lapse a live
# holder, with twenty beats inside it.
LEASE = {"beat_every": 0.05, "orphan_after": 1.0}


def _abandon(open_inbox, *texts):
    """Notes delivered by an inbox object that is then dropped: a turn
    whose process died. Returns their ids."""
    import gc

    holder = open_inbox()
    for text in texts:
        holder.put(text)
    ids = [note.id for note in holder.drain()]
    del holder
    gc.collect()
    _until_lapsed(open_inbox, ids)
    return ids


def _until_lapsed(open_inbox, ids, timeout=10.0):
    """Wait until the deliveries of ``ids`` have gone a lease window
    without a beat. Timed from the rows, not from the drop: a beat
    already under way when its holder was dropped can land after it."""
    store = open_inbox().store
    deadline = time.time() + timeout
    while True:
        rows = [row for row in store.rows() if row.id in ids]
        now = time.time()
        if len(rows) == len(ids) and all(
            now - row.at >= LEASE["orphan_after"] for row in rows
        ):
            return
        assert now < deadline, f"the deliveries of {ids} were never left to lapse"
        time.sleep(0.05)


def test_recover_puts_an_abandoned_delivery_back_where_it_stood(make):
    open_inbox = make(**LEASE)
    ids = _abandon(open_inbox, "first", "second")
    other = open_inbox()
    other.put("later")
    assert other.recover() == 2
    assert [n.text for n in other.pending()] == ["first", "second", "later"]
    assert [n.id for n in other.drain()][:2] == ids


def test_an_inbox_never_recovers_its_own_attempt(make):
    inbox = make(**LEASE)()
    inbox.put("mine")
    inbox.drain()
    time.sleep(LEASE["orphan_after"] + 0.1)
    assert inbox.recover() == 0
    assert [n.text for n in inbox.delivered()] == ["mine"]


def test_a_settled_attempt_has_nothing_to_recover(make):
    open_inbox = make(**LEASE)
    holder = open_inbox()
    holder.put("done")
    holder.drain()
    holder.settle()
    time.sleep(LEASE["orphan_after"] + 0.1)
    assert open_inbox().recover() == 0


def test_a_lease_must_be_renewed_before_it_lapses():
    with pytest.raises(ValueError, match="beat_every"):
        Inbox(beat_every=5, orphan_after=5)


@pytest.fixture
def make_shared(request, tmp_path):
    """``make``, for the stores other processes share."""
    return lambda **kw: STORES[request.param](tmp_path, **kw)


@pytest.mark.parametrize("make_shared", ["kv", "disk"], indirect=True)
def test_a_live_holder_keeps_its_lease(make_shared):
    open_inbox = make_shared(**LEASE)
    holder = open_inbox()
    holder.put("still reading")
    holder.drain()
    time.sleep(LEASE["orphan_after"] * 1.5)
    other = open_inbox()
    assert other.recover() == 0
    assert other.pending() == []
    assert [n.text for n in holder.delivered()] == ["still reading"]


@pytest.mark.parametrize("make_shared", ["kv", "disk"], indirect=True)
def test_a_shared_inbox_recovers_as_it_drains(make_shared):
    open_inbox = make_shared(**LEASE)
    _abandon(open_inbox, "lost")
    assert [n.text for n in open_inbox().drain()] == ["lost"]


@pytest.mark.parametrize("make_shared", ["kv", "disk"], indirect=True)
def test_a_shared_inbox_counts_an_abandoned_delivery_as_pending(make_shared):
    """What a delegate's settling loop asks before it decides to wake."""
    open_inbox = make_shared(**LEASE)
    _abandon(open_inbox, "lost")
    assert [n.text for n in open_inbox().pending()] == ["lost"]


@pytest.mark.parametrize("make_shared", ["kv", "disk"], indirect=True)
def test_a_shared_claim_takes_an_abandoned_delivery(make_shared):
    open_inbox = make_shared(**LEASE)
    _abandon(open_inbox, "lost")
    attempt, notes = open_inbox().claim()
    assert [n.text for n in notes] == ["lost"]


@pytest.mark.parametrize("make_shared", ["kv", "disk"], indirect=True)
def test_a_stuck_holder_stops_renewing_after_max_hold(make_shared):
    """The holder lives and its heartbeat runs, but its turn makes no
    progress: past ``max_hold`` its lease lapses like a dead one's."""
    open_inbox = make_shared(**LEASE, max_hold=0.3)
    holder = open_inbox()
    holder.put("stuck")
    holder.drain()
    other = open_inbox()
    time.sleep(0.2)
    assert other.recover() == 0  # still within max_hold
    # Past max_hold the beats stop, and the lease lapses a window after
    # the last one landed. A beat held back on a loaded runner lands
    # late, so wait for the lapse rather than for a fixed time.
    deadline = time.time() + 10
    while (recovered := other.recover()) == 0:
        assert time.time() < deadline, "the stuck holder's lease never lapsed"
        time.sleep(0.05)
    assert recovered == 1
    assert [n.text for n in other.drain()] == ["stuck"]
    assert holder.recover() == 0  # nothing of its own is left to recover


@pytest.mark.parametrize("make_shared", ["kv", "disk"], indirect=True)
def test_a_turn_that_keeps_draining_keeps_its_lease(make_shared):
    """A drain at each tool result is progress, even with nothing new
    to deliver, so a long turn that keeps working is never recovered."""
    open_inbox = make_shared(**LEASE, max_hold=0.3)
    holder = open_inbox()
    holder.put("long turn")
    holder.drain()
    other = open_inbox()
    # past the point a holder that stopped draining would have lapsed
    deadline = time.time() + 0.3 + LEASE["orphan_after"] + 0.3
    while time.time() < deadline:
        assert holder.drain() == []
        assert other.recover() == 0
        time.sleep(0.05)


@pytest.mark.parametrize("make_shared", ["kv", "disk"], indirect=True)
def test_an_adopted_claim_is_held_by_its_adopter(make_shared):
    """A host claims, another object's turn adopts the claim and works
    on, and the claimer goes away: the adopter renews the delivery."""
    import gc

    open_inbox = make_shared(**LEASE)
    claimer, adopter, other = open_inbox(), open_inbox(), open_inbox()
    claimer.put("read by the adopted turn")
    attempt, notes = claimer.claim()
    assert len(notes) == 1
    adopter.begin(attempt)
    del claimer
    gc.collect()
    deadline = time.time() + LEASE["orphan_after"] * 1.5
    while time.time() < deadline:
        assert adopter.drain() == []  # the turn's tool results go on
        assert other.recover() == 0
        time.sleep(0.05)
    adopter.settle()
    assert other.recover() == 0 and other.pending() == []


def test_max_hold_must_be_positive():
    with pytest.raises(ValueError, match="max_hold"):
        Inbox(max_hold=0)


def test_a_memory_inbox_recovers_only_when_asked():
    """Nothing renews a lease in memory, so a long turn's deliveries
    would read as abandoned: drain never recovers there."""
    store = MemoryInboxStore()
    holder = Inbox(store=store, **LEASE)
    holder.put("long turn")
    holder.drain()
    time.sleep(LEASE["orphan_after"] + 0.1)
    other = Inbox(store=store, **LEASE)
    assert other.drain() == [] and other.pending() == []
    assert [n.text for n in holder.delivered()] == ["long turn"]


# -- across processes -------------------------------------------------------------
#
# disk_only: a spawned worker opens its own Store, and the suite's
# PostgreSQL run patches Store in this process only, so under it the
# workers would open the store on disk while the test reads PostgreSQL.


def _spawn() -> multiprocessing.context.SpawnContext:
    return multiprocessing.get_context("spawn")


@pytest.mark.disk_only
def test_two_processes_putting_one_id_make_one_note(tmp_path):
    from inbox_workers import put_ids

    path = str(tmp_path / "store")
    Store(path).inbox("s")  # create the store before the race
    ctx = _spawn()
    ids = [f"msg-{i}" for i in range(40)]
    barrier = ctx.Barrier(2)
    procs = [ctx.Process(target=put_ids, args=(path, ids, barrier)) for _ in range(2)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    assert [n.id for n in Store(path).inbox("s").pending()] == ids


@pytest.mark.disk_only
def test_tool_delivery_races_a_claim_across_processes(tmp_path):
    """#351's conformance test: a producer puts notes while one process
    delivers them with tool results and another claims them for a
    follow-up turn. Every note goes to exactly one of the two, and
    reopening the inbox shows which attempt took it."""
    from inbox_workers import put_ids, take

    path = str(tmp_path / "store")
    Store(path).inbox("s")
    ctx = _spawn()
    ids = [f"msg-{i}" for i in range(150)]
    barrier = ctx.Barrier(3)
    done = ctx.Event()
    out = ctx.Queue()
    takers = [
        ctx.Process(target=take, args=(path, role, barrier, done, out))
        for role in ("tool", "host")
    ]
    producer = ctx.Process(target=put_ids, args=(path, ids, barrier, 0.002))
    for p in (*takers, producer):
        p.start()
    producer.join(60)
    assert producer.exitcode == 0
    done.set()
    results = dict(out.get(timeout=60) for _ in takers)
    for p in takers:
        p.join(60)
        assert p.exitcode == 0

    taken = results["tool"] + results["host"]
    assert sorted(i for i, _ in taken) == sorted(ids)
    assert len({i for i, _ in taken}) == len(ids)

    reopened = Store(path).inbox("s")
    rows = {row.id: row for row in reopened.store.rows()}
    for note_id, attempt in taken:
        assert rows[note_id].state == "delivered"
        assert rows[note_id].attempt == attempt


@pytest.mark.disk_only
def test_a_delivery_whose_process_died_is_delivered_again(tmp_path):
    """A process delivers notes and is killed before its turn ends;
    once its lease lapses, another process's drain takes them."""
    from inbox_workers import drain_and_hang

    path = str(tmp_path / "store")
    Store(path).inbox("s").put("for the dead turn", id="n-dead")
    ctx = _spawn()
    drained = ctx.Event()
    proc = ctx.Process(target=drain_and_hang, args=(path, drained))
    proc.start()
    try:
        assert drained.wait(60), "the worker never drained"
        time.sleep(0.2)  # a few beats land
    finally:
        proc.kill()
        proc.join(30)

    inbox = Store(path).inbox("s", **LEASE)
    assert inbox.drain() == []  # its lease has not lapsed yet
    deadline = time.time() + 10
    while not (notes := inbox.drain()):
        assert time.time() < deadline, "the dead turn's delivery never came back"
        time.sleep(0.05)
    assert [n.id for n in notes] == ["n-dead"]
