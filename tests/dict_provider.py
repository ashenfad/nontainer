"""Small independent, versioned store for the StoreProvider tests.

Each session has a linear history of dictionaries. Two instances can share
the same histories. Frozen reads borrow a committed dictionary directly.
"""

from copy import deepcopy
from time import time
from types import MappingProxyType
from uuid import uuid4

from monkeyfs import VirtualFS
from plain_provider import PlainProvider

from nontainer import Capabilities, CommitInfo, CommitNotFoundError, WorkspaceError


class DictStore:
    def __init__(self, histories):
        self.histories = histories
        self.snapshots = []

    def open(self, session, *, create=True):
        if session not in self.histories:
            if not create:
                raise WorkspaceError(f"Missing session {session}")
            root = CommitInfo(uuid4().hex, time())
            self.histories[session] = {root.id: (root, {})}
        history = self.histories[session]
        return DictWorkspace(session, history, next(reversed(history)))

    def heads(self):
        return {name: next(reversed(rows)) for name, rows in self.histories.items()}

    def snapshot(self, ref):
        history = self.histories.get(ref.session, {})
        matches = [key for key in history if key.startswith(ref.commit)]
        if len(matches) != 1:
            raise CommitNotFoundError(str(ref))
        handle = DictWorkspace(ref.session, history, matches[0], frozen=True)
        self.snapshots.append(handle)
        return handle


class DictWorkspace(PlainProvider):
    """Reuse the plain provider's refusals for unsupported operations."""

    caps = Capabilities(versioned=True, staging=True)

    def __init__(self, session, history, head, *, frozen=False):
        self._session = session
        self._history = history
        self._head = head
        self._frozen = frozen
        self._closed = False
        state = history[head][1]
        self._kv = MappingProxyType(state) if frozen else deepcopy(state)
        self._fs = VirtualFS(self._kv)

    @property
    def frozen(self):
        return self._frozen

    @property
    def head(self):
        return self._head

    @property
    def dirty(self):
        return self._kv != self._history[self.head][1]

    def commit(self, info=None):
        if self.frozen:
            raise self._unsupported("commit")
        commit = CommitInfo(uuid4().hex, time(), info or {}, parents=(self.head,))
        self._history[commit.id] = commit, deepcopy(self._kv)
        self._head = commit.id
        return self.head

    def history(self, *, limit=None):
        ids = list(self._history)
        return [
            self._history[key][0] for key in reversed(ids[: ids.index(self.head) + 1])
        ][:limit]

    def checkout(self, commit_id, *, info=None, adjust=None):
        if self.frozen:
            raise self._unsupported("checkout")
        self._kv.clear()
        self._kv.update(deepcopy(self._history[commit_id][1]))
        if adjust:
            adjust(self._kv)
        return self.commit(info)

    def discard(self):
        if not self.frozen:
            self._kv.clear()
            self._kv.update(deepcopy(self._history[self.head][1]))
