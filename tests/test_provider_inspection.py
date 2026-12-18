"""A store with exact inspection and guarded landing, without general merge."""

import hashlib
import json
import pickle
from copy import deepcopy

import pytest
from dict_provider import DictWorkspace
from monkeyfs import VirtualFS
from provider_backend import Backend, Data

from nontainer import (
    CacheChange,
    Capabilities,
    ChangesTooLarge,
    CommitNotFoundError,
    FileChange,
    HeadMoved,
    Ref,
    StateChanges,
    Store,
    WorkspaceError,
)
from nontainer.planes import CACHE_PREFIX, CONVERSATION_RECORD_KEY


class Worker(DictWorkspace):
    caps = Capabilities(staging=True, land=True, inspect=True)

    def branch_head(self, session):
        return self.backend.heads()[session]

    def commit_at(self, commit, *, session=None):
        histories = self.backend.histories
        for line in histories.values() if session is None else [histories[session]]:
            if commit in line:
                return line[commit][0]
        return None

    def commit(self, info=None):
        with self.backend.data.lock:
            head = super().commit(info)
            # Persist sizes and fingerprints alongside each commit at write time.
            index = {}
            for key, value in self.kv.items():
                raw = value if isinstance(value, bytes) else pickle.dumps(value)
                index[key] = (hashlib.sha256(raw).digest(), len(raw))
            self.backend.data.index[head] = index
            return head

    def land(self, base, theirs, *, expect_head=None, info=None, admit=None):
        with self.backend.data.lock:
            tip = self.branch_head(self.session)
            if tip != expect_head:
                raise HeadMoved("moved", expected=expect_head, head=tip)
            if self.dirty or base != tip or tip != self.head:
                raise WorkspaceError("test worker requires a clean fast-forward")
            result = next(
                line[theirs][1]
                for line in self.backend.histories.values()
                if theirs in line
            )
            for key in self.kv.keys() | result.keys():
                if not key.startswith(
                    (VirtualFS.PREFIX, VirtualFS.META_PREFIX, CACHE_PREFIX)
                ):
                    continue
                if key in result:
                    self.kv[key] = deepcopy(result[key])
                else:
                    self.kv.pop(key, None)
            return self.commit(info) if self.dirty else None


class Inspectable(Backend):
    def open(self, session, *, create=True):
        live = super().open(session, create=create)
        worker = Worker(session, self.histories[session], live.head)
        worker.generation = live.generation
        worker.backend = self
        return worker

    def changes(self, base, theirs, *, max_entries, max_bytes):
        # This fixture handles additions, including empty directories.
        before, after = (self.data.index[r.commit] for r in (base, theirs))
        files, cache, bookkeeping = {}, [], set()
        stored = 0
        for key, (digest, size) in after.items():
            if before.get(key) == (digest, size):
                continue
            if key.startswith(CACHE_PREFIX):
                cache.append(CacheChange(key[len(CACHE_PREFIX) :], "set", size))
                stored += size
            elif VirtualFS.is_metadata_key(key):
                files["/" + VirtualFS.path_for_metadata_key(key).lstrip("/")] = key
            elif key.startswith(VirtualFS.PREFIX):
                stored += size
            else:
                bookkeeping.add("conversation")
        count = len(files) + len(cache)
        if (max_entries is not None and count > max_entries) or (
            max_bytes is not None and stored > max_bytes
        ):
            raise ChangesTooLarge("budget", entries=count, stored_bytes=stored)
        rows = []
        for path, key in sorted(files.items()):
            row = json.loads(self.histories[theirs.session][theirs.commit][1][key])
            rows.append(
                FileChange(
                    path,
                    "added",
                    is_dir=row["is_dir"],
                    size=None if row["is_dir"] else row["size"],
                )
            )
        return StateChanges(
            base, theirs, tuple(rows), tuple(cache), frozenset(bookkeeping), stored
        )


class MetadataOnly(dict):
    """Fail inspection if it fetches any file body or cache value."""

    def __getitem__(self, key):
        assert VirtualFS.is_metadata_key(key)
        return super().__getitem__(key)


def test_inspect_and_land_without_merge(monkeypatch):
    data = Data()
    data.index = {}
    a, b = Store(provider=Inspectable(data)), Store(provider=Inspectable(data))
    with a.open("main", autocommit=False) as dst:
        dst.files.write("large", "z" * 1000000)
        dst.provider.kv[CONVERSATION_RECORD_KEY] = {"owner": "parent"}
        dst.commit()
        base = dst.ref
        with b.scratch(base, "job", autocommit=False) as job:
            job.files.write("out", "ok")
            job.files.fs.makedirs("/workspace/empty")
            job.cache["item"] = 42
            job.provider.kv[CONVERSATION_RECORD_KEY] = {"owner": "child"}
            job.commit({"attempt": 42})
            result = job.ref
        assert not dst.caps.merge
        record = dst.provider.commit_at(result.commit, session="job")
        assert record.parents == (base.commit,) and record.info["attempt"] == 42
        assert dst.provider.branch_head("job") == record.id
        bad = Ref("main", result.commit)
        with pytest.raises(CommitNotFoundError):
            dst.land(base, bad, expect_head=base)
        with pytest.raises(CommitNotFoundError):
            a.changes(base, bad)
        with monkeypatch.context() as patch:
            for ref in (base, result):
                history = data.histories[ref.session]
                info, state = history[ref.commit]
                patch.setitem(history, ref.commit, (info, MetadataOnly(state)))
            for limit in ({"max_entries": 0}, {"max_bytes": 1}):
                with pytest.raises(ChangesTooLarge):
                    a.changes(base, result, **limit)
            changes = a.changes(base, result)
        assert {f.path for f in changes.files} >= {"/workspace/out", "/workspace/empty"}
        assert changes.cache[0].key == "item" and changes.bookkeeping == {
            "conversation"
        }
        assert dst.land(base, base, expect_head=base) is None
        dst.land(base, result, expect_head=base, info={"request": 7})
        assert dst.provider.commit_at(dst.head).info["request"] == 7
        assert dst.files.read("out") == b"ok" and dst.cache["item"] == 42
        assert dst.provider.kv[CONVERSATION_RECORD_KEY] == {"owner": "parent"}
        with b.open("job") as later:
            later.files.write("more", "later")
        assert dst.provider.commit_at(result.commit, session="job") == record
        assert dst.provider.branch_head("job") != result.commit
        with a.scratch(dst.ref, "other") as child:
            child.files.write("refuse", "no")
            second = child.ref
        expected = dst.ref
        a.changes(expected, second)
        with b.open("main") as newer:
            newer.files.write("move", "changed")
        with pytest.raises(HeadMoved):
            dst.land(expected, second, expect_head=expected)
        with b.open("main") as check:
            assert not check.files.exists("refuse")
