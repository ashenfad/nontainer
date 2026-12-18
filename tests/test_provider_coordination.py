"""Generation-bound storage with the framework's real call and inbox logic."""

from dataclasses import replace

import pytest
from provider_backend import Backend, Data

from nontainer import NotSupportedError, Store, WorkspaceError
from nontainer.calltable import MemoryCallStore
from nontainer.inbox import MemoryInboxStore


class Calls(MemoryCallStore):
    shared = True


class Notes(MemoryInboxStore):
    shared = True


class Shared(Backend):
    def _records(self, session, generation):
        with self.data.lock:
            if self.data.generations.get(session) != generation:
                raise WorkspaceError("Session replaced")
            return self.data.records.setdefault(generation, (Calls(), Notes()))

    def call_store(self, session, *, generation):
        return self._records(session, generation)[0]

    def inbox_store(self, session, *, generation):
        return self._records(session, generation)[1]

    def delete(self, session, **guards):
        with self.data.lock:
            token = self.data.generations.get(session)
            if not super().delete(session, **guards):
                return False
            self.data.records.pop(token, None)
            return True


def test_calls_and_notes_outlive_checkout_but_stay_with_the_session():
    data = Data()
    data.records = {}
    with Store(provider=Shared(data)) as a, Store(provider=Shared(data)) as b:
        with a.open("team") as ws:
            first = ws.ref
            ws.files.write("file", "change")
            owner = a.calls("team")
            other = b.calls("team")
            live = owner.start("terminal", "make")
            assert other.get(live.id).running and other.kill(live.id)
            assert owner.get(live.id).kill_requested

            def lapse(rows, read):
                rows.calls[live.id] = replace(rows.calls[live.id], beat=0)
                return None, {}, set()

            owner.records.change(lapse)
            other.reconcile()
            assert owner.get(live.id).state == other.get(live.id).state == "lost"
            assert [note.call for note in ws.inbox().pending()] == [live.id]
            assert b.inbox("team").pending() == ws.inbox().pending()
            with a.scratch(ws.ref, "fork") as fork:
                assert not b.calls("fork").calls()
                assert not fork.inbox().pending()
            ws.checkout(first.commit)
            assert not ws.files.exists("file")
            assert a.calls("team").get(live.id).state == "lost"
            assert a.inbox("team").pending() == other.inbox.pending()
            live.finish("done", output="too late")


def test_same_name_replacement_isolated_even_during_binding(monkeypatch):
    data = Data()
    data.records = {}
    with Store(provider=Shared(data)) as a, Store(provider=Shared(data)) as b:
        with a.open("s") as old:
            prior = a.calls("s")
            late = prior.start("terminal", "slow")
            factory = a.provider.call_store

            def replace_between_factories(session, *, generation):
                records = factory(session, generation=generation)
                assert b.delete(session, expect_generation=generation)
                assert generation not in data.records
                with b.open(session):
                    pass
                return records

            monkeypatch.setattr(a.provider, "call_store", replace_between_factories)
            with pytest.raises(WorkspaceError, match="replaced"):
                a.calls("s")
            with pytest.raises(WorkspaceError, match="replaced"):
                old.inbox()
            fresh = b.calls("s")
            next_call = fresh.start("terminal", "new")
            assert late.id == next_call.id
            late.finish("done", output="late")
            prior.inbox.put("stale")
            assert not a.delete("s", expect_generation=old.generation)
            assert fresh.get(next_call.id).running
            assert not fresh.inbox.pending()
            next_call.finish("done", output="ok")


def test_minimal_provider_declines_shared_records():
    with Store(provider=Backend(Data())) as store:
        for method in (store.calls, store.inbox):
            with pytest.raises(NotSupportedError):
                method("absent")
        assert not store.sessions()
