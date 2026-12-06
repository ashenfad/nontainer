"""One small JSON document plus write-once bodies, changed atomically.

The shape the shared inbox and the delegate ledger both have: a state
value that every change reads and rewrites (rows in order, a few
fields each), and bodies too large to rewrite with it (a note's text,
a delegate's answer), each written once under an id and removed with
the row that names it.

:class:`KvDocument` keeps one in a kvgit key-value store, beside the
store's own keys and outside every branch: every change reads the
state, lets the caller decide, and writes back with a compare-and-swap
expecting the bytes it read, adding and removing bodies in the same
batch. So a change is atomic across threads, processes and hosts on
every backend kvgit has (SQLite, PostgreSQL, memory).
:class:`MemoryDocument` is the same contract in this process, under an
ordinary lock.

A body may carry blobs (:class:`Blobs`): raw bytes too large even for
the body's JSON (a note's images), each under a key of its own, written
with the body and removed with it.

``decide(state, read)`` gets a copy of the state to edit in place and
``read(ids)``, which reads bodies from inside the change; it returns
``(result, bodies added by id, ids removed)``. It may run more than
once, when another writer gets there first, and nothing is written
when it raises.
"""

from __future__ import annotations

import json
import random
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from .errors import WorkspaceError

S = TypeVar("S")
B = TypeVar("B")

#: How many times a change another writer overtook is retried before
#: giving up.
CHANGE_ATTEMPTS = 50

Read = Callable[[Iterable[str]], "dict[str, Any]"]
Decide = Callable[[Any, Read], "tuple[Any, dict[str, Any], set[str]]"]


@dataclass(frozen=True)
class Blobs(Generic[B]):
    """How a :class:`KvDocument` keeps the raw bytes a body carries
    beside it: blob ``n`` of body ``id`` under ``prefix + dir + id + "/"
    + n``. A directory of their own, not one under the body's key, since
    an id may hold a ``/`` and another body's key would then be a blob's.
    """

    dir: str
    of: Callable[[B], Sequence[bytes]]
    """The blobs a body carries, in order."""
    count: Callable[[bytes], int]
    """How many blobs a stored body (its dumped bytes) carries."""
    attach: Callable[[B, list[bytes]], B]
    """A loaded body with its blobs put back, in order."""


class MemoryDocument(Generic[S, B]):
    """The document in this process. ``copy`` copies the state, so a
    caller's edits never reach the held one until the change ends."""

    def __init__(self, empty: S, copy: Callable[[S], S]) -> None:
        self._lock = threading.Lock()
        self._copy = copy
        self._state = empty
        self._bodies: dict[str, B] = {}

    def state(self) -> S:
        with self._lock:
            return self._copy(self._state)

    def bodies(self, ids: Iterable[str]) -> dict[str, B]:
        with self._lock:
            return self._read_held(ids)

    def _read_held(self, ids: Iterable[str]) -> dict[str, B]:
        """:meth:`bodies` for a caller already holding the lock."""
        return {i: self._bodies[i] for i in ids if i in self._bodies}

    def change(self, decide: Decide) -> Any:
        with self._lock:
            state = self._copy(self._state)
            result, added, removed = decide(state, self._read_held)
            self._state = state
            self._bodies.update(added)
            for body_id in removed:
                if body_id not in added:
                    self._bodies.pop(body_id, None)
            return result


class KvDocument(Generic[S, B]):
    """The document in a kvgit key-value store, under ``prefix``:
    ``prefix + "state"`` holds the state and ``prefix + body_dir + id``
    each body.

    ``encode``/``decode`` turn the state into bytes and back, and must
    be deterministic: a change that leaves the encoding as it was
    writes nothing. ``dump``/``load`` do the same for a body. ``blobs``
    keeps raw bytes a body carries under keys of their own, out of the
    body's JSON. ``what`` names the document in an error.
    """

    def __init__(
        self,
        kv: Any,
        prefix: str,
        *,
        body_dir: str,
        empty: Callable[[], S],
        encode: Callable[[S], bytes],
        decode: Callable[[bytes], S],
        dump: Callable[[B], bytes],
        load: Callable[[bytes], B],
        what: str,
        blobs: "Blobs[B] | None" = None,
    ) -> None:
        self._kv = kv
        self._state_key = prefix + "state"
        self._body_prefix = prefix + body_dir
        self._empty = empty
        self._encode = encode
        self._decode = decode
        self._dump = dump
        self._load = load
        self._what = what
        self._blobs = blobs
        self._blob_prefix = prefix + blobs.dir if blobs is not None else ""

    def _body_key(self, body_id: str) -> str:
        return self._body_prefix + body_id

    def _blob_keys(self, body_id: str, count: int) -> list[str]:
        return [f"{self._blob_prefix}{body_id}/{n}" for n in range(count)]

    def _read(self) -> tuple[bytes | None, S]:
        raw = self._kv.get(self._state_key)
        if raw is None:
            return None, self._empty()
        return raw, self._decode(raw)

    def state(self) -> S:
        return self._read()[1]

    def bodies(self, ids: Iterable[str]) -> dict[str, B]:
        # Read every time rather than cached: once a row is forgotten
        # another process may write a new body under the same id.
        keys = {self._body_key(i): i for i in ids}
        if not keys:
            return {}
        found = self._kv.get_many(list(keys))
        raws = {keys[k]: raw for k, raw in found.items() if raw is not None}
        if self._blobs is None:
            return {i: self._load(raw) for i, raw in raws.items()}
        return self._with_blobs(raws)

    def _with_blobs(self, raws: dict[str, bytes]) -> dict[str, B]:
        """The bodies read as ``raws``, each with its blobs, or left out
        once gone. A body is read again after its blobs, in calls of
        their own so the reads come in that order, and its blobs are
        kept only when the body is still the bytes read before them: a
        body forgotten and replaced under the same id in between would
        otherwise lend its text to the new body's blobs. A replaced body
        is read again with its own blobs, up to :data:`CHANGE_ATTEMPTS`
        times."""
        assert self._blobs is not None
        out: dict[str, B] = {}
        for _ in range(CHANGE_ATTEMPTS):
            wanted = {
                i: self._blob_keys(i, self._blobs.count(raw)) for i, raw in raws.items()
            }
            blob_keys = [k for ks in wanted.values() for k in ks]
            blobs = self._kv.get_many(blob_keys) if blob_keys else {}
            again = self._kv.get_many([self._body_key(i) for i in raws])
            changed: dict[str, bytes] = {}
            for body_id, raw in raws.items():
                now = again.get(self._body_key(body_id))
                if now is None:
                    continue  # removed since it was read
                if now != raw:
                    changed[body_id] = now
                    continue
                held = [blobs.get(k) for k in wanted[body_id]]
                if any(blob is None for blob in held):
                    continue
                out[body_id] = self._blobs.attach(self._load(raw), held)  # type: ignore[arg-type]
            if not changed:
                break
            raws = changed
        return out

    def change(self, decide: Decide) -> Any:
        for attempt in range(CHANGE_ATTEMPTS):
            raw, state = self._read()
            before = self._encode(state)
            result, added, removed = decide(state, self.bodies)
            after = self._encode(state)
            if after == before and not added and not removed:
                return result
            expected: dict[str, bytes | None] = {self._state_key: raw}
            writes = {self._state_key: after}
            # A body may already sit under an added id: one whose row
            # was forgotten in this very change. No row holds it any
            # more, so it is replaced, expecting the bytes it holds now.
            existing = (
                self._kv.get_many([self._body_key(i) for i in added]) if added else {}
            )
            removes = [self._body_key(i) for i in removed if i not in added]
            for body_id, body in added.items():
                key = self._body_key(body_id)
                expected[key] = existing.get(key)
                writes[key] = self._dump(body)
                if self._blobs is not None:
                    held = list(self._blobs.of(body))
                    keys = self._blob_keys(body_id, len(held))
                    writes.update(zip(keys, held))
                    old = existing.get(key)
                    if old is not None:
                        # The body this one replaces may have carried more.
                        removes.extend(
                            self._blob_keys(body_id, self._blobs.count(old))[
                                len(held) :
                            ]
                        )
            if self._blobs is not None:
                removes.extend(self._removed_blobs(removed - added.keys()))
            if self._kv.cas_many(expected, writes, removes):
                return result
            # Another writer landed between the read and the write. Back
            # off a little, at random, so writers retrying together
            # spread out instead of colliding again.
            time.sleep(random.uniform(0, min(0.05, 0.001 * 2**attempt)))
        raise WorkspaceError(
            f"The {self._what} at {self._state_key!r} kept changing under this "
            f"call: {CHANGE_ATTEMPTS} attempts, each overtaken by another "
            "writer. Nothing was written."
        )

    def _removed_blobs(self, removed: Iterable[str]) -> list[str]:
        """The blob keys of bodies being removed, read off the bodies:
        under the state's compare-and-swap, so a body read here is the
        one the change removes."""
        assert self._blobs is not None
        keys = {self._body_key(i): i for i in removed}
        if not keys:
            return []
        found = self._kv.get_many(list(keys))
        return [
            blob
            for key, raw in found.items()
            if raw is not None
            for blob in self._blob_keys(keys[key], self._blobs.count(raw))
        ]


def compact_json(data: Any) -> bytes:
    """``data`` as compact JSON bytes, the same bytes every time."""
    return json.dumps(data, separators=(",", ":")).encode()


def drop_prefixes(kv: Any, prefixes: Iterable[str]) -> None:
    """Remove every key under these prefixes from ``kv``."""
    keys: list[str] = []
    for prefix in prefixes:
        keys.extend(kv.keys(prefix))
    if keys:
        kv.remove_many(keys)
