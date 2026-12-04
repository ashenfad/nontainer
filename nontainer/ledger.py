"""A delegating session's job ledger: what it asked, and what came back.

:class:`~nontainer.sessions.Sessions` keeps one row per child it has
asked: the :class:`~nontainer.Job`, the run in flight on it, where it
was forked from, whether its answer has been collected, and who is
running it. The answer itself is kept beside the row, by run, and so
are the answers of earlier runs that are still to be folded into the
job's answer (:attr:`JobRow.prior`).

Where the rows live is a :class:`LedgerStore`. In memory
(:class:`MemoryLedgerStore`, the default) they last as long as the
helper. In the store's kvgit backend (:class:`KvLedgerStore`, opened
with ``store.ledger(session)``) they outlive the process and every
process opening the session sees the same jobs, so a restarted helper
finds its delegates, their answers and which of them it has already
read.

**Leases.** Once two processes can see one job, neither can tell a job
running in the other from one whose process died, from the row alone.
So a run holds a lease: the row names its ``owner`` (the helper running
it) and carries a ``beat`` the owner refreshes while the run is in
flight. A run whose beat is older than ``orphan_after`` is orphaned:
another helper marks it so and records an answer saying what happened,
which reaches the parent as any answer does. The owner is also a
fencing token: a run lands its answer only while its row still names
it, so a run that was merely slow (a process paused past the lease)
lands nothing over the orphaning, and its answer is logged and dropped.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Any, Protocol, runtime_checkable

from ._kvdoc import KvDocument, MemoryDocument, compact_json, drop_prefixes
from .protocol import Answer, Job

#: The prefix a shared ledger's keys sit under in its key-value store,
#: beside the store's own keys and outside every branch.
KEY_PREFIX = "__nontainer_jobs__/"

#: How often, in seconds, a helper refreshes the lease on the runs it
#: has in flight.
BEAT_EVERY = 30.0

#: How long, in seconds, a lease lasts without a beat before its run
#: counts as orphaned.
ORPHAN_AFTER = 300.0


@dataclass
class JobRow:
    """One child's place in a :class:`LedgerStore`: plain data. A store
    keeps rows and answers; :class:`~nontainer.sessions.Sessions`
    decides how they change."""

    job: Job
    """The job as the caller sees it."""

    run: str
    """The id of the job's latest run, unique across processes. Its
    answer, once there is one, is kept under this id."""

    base: str | None = None
    """The commit the child was forked from: the merge base for its
    work."""

    source: str | None = None
    """The ref the child's answers descend from, for a child forked
    somewhere other than the asking session."""

    answered: bool = False
    """Whether an answer is kept for :attr:`run`."""

    uncollected: bool = False
    """Whether that answer has landed and not yet been collected. For a
    helper with an inbox, an answer put there as a note (:attr:`noted`)
    is collected once its note is settled or withdrawn, whatever this
    says."""

    noted: bool = False
    """Whether the answer has been put into the helper's inbox as a
    note. Set after the put, so an answer whose put was cut off by a
    crash is put again."""

    owner: str | None = None
    """The helper whose run is in flight on the child, while one is."""

    beat: float = 0.0
    """When :attr:`owner` last refreshed its lease, unix epoch seconds."""

    prior: tuple[str, ...] = ()
    """Earlier runs of the job whose answers had not been heard when
    the job went on (a follow-up continued it), oldest first. Their
    answers are kept under their runs and folded into the answer the
    job ends with, so going on never loses one."""

    def held(self, now: float, orphan_after: float) -> bool:
        """Whether a run holds the child's lease at ``now``."""
        return self.owner is not None and now - self.beat < orphan_after

    def encode(self) -> dict[str, Any]:
        from .conformance.codec import dump

        return {
            "job": dump(self.job),
            "run": self.run,
            "base": self.base,
            "source": self.source,
            "answered": self.answered,
            "uncollected": self.uncollected,
            "noted": self.noted,
            "owner": self.owner,
            "beat": self.beat,
            "prior": list(self.prior),
        }

    @classmethod
    def decode(cls, data: dict[str, Any]) -> JobRow:
        from .conformance.codec import load

        return cls(
            job=load(Job, data["job"]),
            run=data["run"],
            base=data["base"],
            source=data["source"],
            answered=bool(data["answered"]),
            uncollected=bool(data["uncollected"]),
            noted=bool(data.get("noted", False)),
            owner=data["owner"],
            beat=float(data["beat"]),
            prior=tuple(data.get("prior", ())),
        )


#: Reads answers by run id inside a change, the way the store's own
#: transaction sees them; a run with no answer is left out.
ReadAnswers = Callable[[Iterable[str]], "dict[str, Answer]"]

#: A change to a ledger: given its rows by child name (a copy it may
#: edit in place) and a :data:`ReadAnswers`, return what the caller gets
#: back, the answers it adds by run id, and the run ids whose answers it
#: removes. It only decides: a store may run it more than once, when
#: another writer got there first.
LedgerChange = Callable[
    [dict[str, JobRow], ReadAnswers], "tuple[Any, dict[str, Answer], set[str]]"
]


@runtime_checkable
class LedgerStore(Protocol):
    """Where a :class:`~nontainer.sessions.Sessions` keeps its jobs:
    the seam for a backend of an embedder's own.

    Two implementations ship: :class:`MemoryLedgerStore`, the default,
    in this process; and :class:`KvLedgerStore`, in a kvgit key-value
    store that every process opening it shares. A store holds rows and
    answers and makes changes atomic; every rule about jobs is the
    helper's. ``tests/test_ledger.py`` is the contract.
    """

    shared: bool
    """Whether processes other than this one see the same jobs. Leases
    are kept, and orphans looked for, only when they can."""

    def rows(self) -> dict[str, JobRow]:
        """Every row by child name, as of one read."""
        ...

    def answers(self, runs: Iterable[str]) -> dict[str, Answer]:
        """The answers kept for these runs, by run id; a run with none
        is left out."""
        ...

    def change(self, decide: LedgerChange) -> Any:
        """Read the rows, run ``decide(rows, read)`` on a copy, and store
        the result atomically: the rows as ``decide`` left them, with
        the answers it added and without the ones it removed. Nothing
        is written when ``decide`` raises. When another writer changed
        the rows between the read and the write, read again and decide
        again; return what the final ``decide`` returned.

        ``read`` gives ``decide`` the answers it needs from inside the
        change. ``decide`` calls nothing else on the store, so a store
        may hold an ordinary lock or an open transaction while it runs.
        """
        ...


def _copy_rows(rows: dict[str, JobRow]) -> dict[str, JobRow]:
    return {name: replace(row) for name, row in rows.items()}


class MemoryLedgerStore:
    """A :class:`LedgerStore` in this process: the default."""

    shared = False

    def __init__(self) -> None:
        self._doc: MemoryDocument[dict[str, JobRow], Answer] = MemoryDocument(
            {}, _copy_rows
        )

    def rows(self) -> dict[str, JobRow]:
        return self._doc.state()

    def answers(self, runs: Iterable[str]) -> dict[str, Answer]:
        return self._doc.bodies(runs)

    def change(self, decide: LedgerChange) -> Any:
        return self._doc.change(decide)


class KvLedgerStore:
    """A :class:`LedgerStore` in a kvgit key-value store, which every
    process opening the same store and session shares.

    Two kinds of key under ``KEY_PREFIX + session + "/"``: ``state``,
    one JSON value holding every row, and ``answer/<run>``, each run's
    answer, written once. Every change is a compare-and-swap on
    ``state`` expecting the bytes it read, so it is atomic across
    threads, processes and hosts on every backend kvgit has.
    """

    shared = True

    def __init__(self, kv: Any, session: str) -> None:
        if not isinstance(session, str) or not session:
            raise ValueError("a shared ledger needs a session name")
        self.session = session
        self._doc: KvDocument[dict[str, JobRow], Answer] = KvDocument(
            kv,
            f"{KEY_PREFIX}{session}/",
            body_dir="answer/",
            empty=dict,
            encode=_encode_rows,
            decode=_decode_rows,
            dump=_answer_to_json,
            load=_answer_from_json,
            what="job ledger",
        )

    def rows(self) -> dict[str, JobRow]:
        return self._doc.state()

    def answers(self, runs: Iterable[str]) -> dict[str, Answer]:
        return self._doc.bodies(runs)

    def change(self, decide: LedgerChange) -> Any:
        return self._doc.change(decide)


def _encode_rows(rows: dict[str, JobRow]) -> bytes:
    return compact_json(
        {"v": 1, "rows": [[name, row.encode()] for name, row in sorted(rows.items())]}
    )


def _decode_rows(raw: bytes) -> dict[str, JobRow]:
    return {name: JobRow.decode(row) for name, row in json.loads(raw)["rows"]}


def _answer_to_json(answer: Answer) -> bytes:
    from .conformance.codec import dump

    return compact_json(dump(answer))


def _answer_from_json(raw: bytes) -> Answer:
    from .conformance.codec import load

    return load(Answer, json.loads(raw))


def drop_shared(kv: Any, sessions: Iterable[str]) -> None:
    """Remove the shared ledgers of these sessions from ``kv``, answers
    and all. What deleting a session does to its ledger."""
    drop_prefixes(kv, (f"{KEY_PREFIX}{name}/" for name in sessions))
