"""Opt-in store operations over the independent dictionary provider."""

from copy import deepcopy
from threading import RLock
from time import time
from uuid import uuid4

from dict_provider import DictStore, DictWorkspace

from nontainer import CommitNotFoundError, TagInfo, WorkspaceError


class Data:
    def __init__(self):
        self.lock = RLock()
        self.histories = {}
        self.generations = {}
        self.tags = {}


class Backend(DictStore):
    def __init__(self, data):
        super().__init__(data.histories)
        self.data = data

    def open(self, session, *, create=True):
        with self.data.lock:
            handle = super().open(session, create=create)
            handle.generation = self.data.generations.setdefault(session, uuid4().hex)
            return handle

    def heads(self):
        with self.data.lock:
            return super().heads()

    def _history_at(self, ref):
        if ref.tag is not None:
            row = self.data.tags.get(ref.tag)
            if row is None or row[0].id != ref.commit:
                raise CommitNotFoundError(str(ref))
            return row[1]
        history = self.histories.get(ref.session, {})
        if ref.commit not in history:
            raise CommitNotFoundError(str(ref))
        keys = list(history)
        return {key: history[key] for key in keys[: keys.index(ref.commit) + 1]}

    def snapshot(self, ref):
        with self.data.lock:
            if ref.tag is None:
                return super().snapshot(ref)
            return DictWorkspace(
                "anchor", self._history_at(ref), ref.commit, frozen=True
            )

    def scratch(self, ref, name):
        with self.data.lock:
            if name in self.histories:
                raise WorkspaceError("Session already exists")
            self.histories[name] = self._history_at(ref).copy()
            return self.open(name, create=False)

    def delete(self, session, *, expect_generation, expect_head, min_age):
        with self.data.lock:
            history = self.histories.get(session)
            if not history:
                return False
            if expect_head is not None and next(reversed(history)) != expect_head:
                return False
            if (
                expect_generation is not None
                and self.data.generations[session] != expect_generation
            ):
                return False
            del self.histories[session]
            del self.data.generations[session]
            return True

    def clean(self, *, min_age):
        # Python owns the dictionaries as long as a tag or handle holds them.
        return 0

    def tags(self):
        with self.data.lock:
            return {name: deepcopy(row[0]) for name, row in self.data.tags.items()}

    def tag(self, ref, name, *, info):
        with self.data.lock:
            if name in self.data.tags:
                raise WorkspaceError("Tag already exists")
            tag = TagInfo(
                name, "store", ref.commit, None, time(), deepcopy(info), False
            )
            self.data.tags[name] = tag, self._history_at(ref)
            return ref.commit

    def delete_tag(self, name):
        with self.data.lock:
            del self.data.tags[name]
