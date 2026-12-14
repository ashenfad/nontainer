"""Exercise pin discovery and delivery without a live model."""

import json
from contextlib import closing, contextmanager

import pytest
from kvgit import Snapshot
from monkeyfs import VirtualFS

from nontainer import Store
from nontainer.adapters.tools import Toolset
from nontainer.commons import Commons
from nontainer.wake import Idle, Wake, Woken


@contextmanager
def project(store, sid, peers):
    with (
        closing(Commons(store, sessions=peers, viewer=sid)) as view,
        store.open(sid, mounts=view.mounts) as ws,
    ):
        view.register(ws)
        yield ws


def publish(store, sid="owner", version="original"):
    with store.open(sid) as producer:
        producer.files.write("shared/kit/ABOUT.md", f"# Kit\nSlots {version}")
        producer.files.write("shared/kit/__init__.py", f"version = {version!r}")
        return producer.head


def opening(ws):
    with ws.turn(inbox=ws.inbox()) as turn:
        return turn.opening(woken=False)


@pytest.mark.parametrize("calls", ["fork", "in_place"])
def test_maintainer_can_find_pins_and_send_without_using_delegation(calls):
    with Store(memory=True) as store:
        publish(store)
        publish(store, "another")
        for sid in ["hidden", "game", "different"]:
            with project(
                store, sid, ["another" if sid == "different" else "owner"]
            ) as ws:
                assert ws.terminal("ws-lib install kit --as slots")
        with store.open("broken") as ws:
            ws.files.write("ws-libs.toml", "bad pin")
        peers = ["owner", "game", "different", "broken", "missing"]
        with project(store, "owner", peers) as owner:
            tk = Toolset(owner, calls=calls)
            assert "game slots " in tk.terminal("ws-lib consumers kit").text
            assert tk.terminal("ws-sessions send game hello").is_error
            assert not store.inbox("game").pending()
        with project(store, "owner", lambda: peers) as owner:
            tk = Toolset(owner, calls=calls, send_to=lambda: peers)
            assert "game slots " in tk.terminal("ws-lib consumers kit").text
            (row,) = json.loads(owner.terminal("ws-lib consumers kit --json").stdout)
            assert row["source"] == "owner:shared/kit"
            assert (row["session"], row["package"]) == ("game", "slots")
            assert (
                json.loads(owner.terminal("ws-lib consumers kit --jsonl").stdout) == row
            )
            assert not owner.terminal("ws-lib consumers another:shared/kit")
            assert not tk.terminal(
                'ws-sessions send game "Check the openings"'
            ).is_error
            peers.remove("game")
            result = owner.terminal("ws-lib consumers kit")
            assert result and not result.stdout
            assert tk.terminal("ws-sessions send game another").is_error
        with store.open("game") as consumer:
            assert isinstance(Wake().next(consumer.inbox()), Idle)
            assert "Check the openings" in opening(consumer)
            assert not opening(consumer)


def test_consumer_lookup_is_lazy_and_scoped_to_the_viewer():
    with Store(memory=True) as store:
        publish(store)
        with project(store, "game", ["owner"]) as game:
            assert game.terminal("ws-lib install kit")
        calls = []

        def peers():
            calls.append(True)
            return ["owner", "game"]

        with project(store, "owner", peers) as owner:
            assert "ws-lib consumers" in owner.terminal("ws-lib --help").stdout
            with owner.fork("delegate") as child:
                assert not child.terminal("ws-lib consumers kit")
            assert not calls
            assert "game kit " in owner.terminal("ws-lib consumers kit").stdout
            assert calls == [True]


def test_consumer_visibility_can_differ_from_discovery_and_notices(monkeypatch):
    with Store(memory=True) as store:
        publish(store)
        publish(store, "upstream")
        publish(store, "game")
        for sid in ("game", "upstream"):
            with project(store, sid, ["owner"]) as ws:
                assert ws.terminal("ws-lib install kit --as other")
        with (
            closing(Commons(store, viewer="owner", sessions=[])) as view,
            store.open("owner", mounts=view.mounts) as owner,
        ):
            audiences = {"consumers": {"game"}, "contributions": {"upstream"}}
            monkeypatch.setattr(view, "_eligible", audiences.__getitem__)
            view.register(owner)
            listings = json.loads(owner.terminal("ws-commons ls --json").stdout)
            assert [listing["id"] for listing in listings] == ["upstream"]
            assert owner.terminal("ws-lib install kit --as upstream_kit")
            publish(store, "upstream", version="new")
            assert "Slots new" in opening(owner)
            result = owner.terminal("ws-lib consumers kit --json")
            assert [row["session"] for row in json.loads(result.stdout)] == ["game"]
            audiences["consumers"].clear()
            assert owner.terminal("ws-lib consumers kit --json").stdout.strip() == "[]"
            assert "revision-changed" in owner.terminal("ws-lib outdated").stdout


def test_existing_pin_gets_notice_on_first_turn_without_discovery():
    with Store(memory=True) as store:
        publish(store)
        with project(store, "game", ["owner"]) as ws:
            assert ws.terminal("ws-lib install kit")
        publish(store, version="first fix")
        publish(store, version="latest fix")
        with project(store, "game", ["owner"]) as ws:
            assert isinstance(Wake().next(ws.inbox()), Idle)
            assert not ws.inbox().pending()
            text = opening(ws)
            assert "Slots latest fix" in text and "first fix" not in text
            assert not opening(ws)
            result = ws.terminal("ws-lib consumers kit --json")
            assert result and json.loads(result.stdout) == []
            assert "original" in ws.files.get("vendor/kit/__init__.py").decode()


def test_no_peer_lookup_for_a_manual_copy_or_invalid_lockfile():
    with Store(memory=True) as store:
        lookups = []

        def visible():
            lookups.append(True)
            return ["owner"]

        with project(store, "game", visible) as ws:
            ws.files.write("kit/__init__.py", "version = 'original'")
            assert not opening(ws)
            ws.provider.fs.write("/workspace/ws-libs.toml", b"bad pin")
            assert not opening(ws)
            assert not lookups


def test_seen_revision_is_independent_of_pin_and_survives_reopen(tmp_path):
    peers = ["owner"]
    with Store(tmp_path) as store:
        publish(store)
        with project(store, "game", lambda: peers) as ws:
            assert ws.terminal("ws-lib install kit --as slots")
            old = ws.files.get("ws-libs.toml")
            head = ws.head
            assert not opening(ws)
            publish(store, version="fixed")
            publish(store, "another")
            peers.insert(0, "another")
            assert not ws.inbox().pending()
            text = opening(ws)
            assert "event from ws-lib owner:shared/kit" in text
            assert "slots revision-changed" in text and "Slots fixed" in text
            assert ws.head == head and ws.files.get("ws-libs.toml") == old
            assert "original" in ws.files.get("vendor/slots/__init__.py").decode()
            assert "revision-changed" in ws.terminal("ws-lib outdated").stdout
            assert not opening(ws)
    with Store(tmp_path) as store, project(store, "game", peers) as ws:
        ws.inbox()._settled_ttl = 0
        assert not opening(ws)
        with store.open("owner") as producer:
            producer.files.write("unrelated", "no change")
            assert not opening(ws)
            producer.files.write(
                "shared/kit/CHANGELOG.md", "An opening overrides a busy period"
            )
        assert "An opening overrides" in opening(ws)
        assert ws.terminal("ws-lib update slots")
        assert "fixed" in ws.files.get("vendor/slots/__init__.py").decode()
        assert not opening(ws)
        assert not ws.inbox().store.rows()


def test_woken_turn_does_not_claim_library_notice_after_trigger_withdrawal():
    with Store(memory=True) as store:
        publish(store)
        with project(store, "game", ["owner"]) as ws:
            assert ws.terminal("ws-lib install kit")
            publish(store, version="fixed")
            box = ws.inbox()
            trigger = box.put("scheduled", kind="mechanism", hold=True)
            assert isinstance(Wake().next(box), Woken)
            box.withdraw(trigger.id)
            with ws.turn(inbox=box) as turn:
                assert turn.opening(woken=True) is None
            assert not box.store.rows()
            assert "Slots fixed" in opening(ws)
            assert not opening(ws)


def test_wake_retry_rechecks_visibility_and_never_wakes_for_a_notice():
    with Store(memory=True) as store:
        peers = ["owner"]
        publish(store)
        with project(store, "game", lambda: peers) as ws:
            assert ws.terminal("ws-lib install kit")
            publish(store, version="fixed")
            box = ws.inbox()
            wake = Wake()
            assert isinstance(wake.next(box), Idle)
            trigger = box.put("scheduled", kind="mechanism", hold=True)
            text, notes = wake.take(box, wake.next(box))
            assert "Slots fixed" in text and notes[0] == trigger
            wake.ended("failed")
            box.withdraw(trigger.id)
            assert isinstance(Wake().next(box), Idle)
            peers.clear()
            assert not opening(ws)
            assert not box.pending()
            peers.append("owner")
            assert "Slots fixed" in opening(ws)
            assert not opening(ws)
            store.delete("owner", min_age=0)
            assert not opening(ws)
            assert "missing-source" in ws.terminal("ws-lib outdated").stdout


def test_notices_do_not_open_unrelated_projects_or_read_unpinned_data(monkeypatch):
    with Store(memory=True) as store:
        publish(store)
        with store.open("owner") as owner:
            owner.files.write("shared/other/ABOUT.md", "unrelated")
            owner.files.write("shared/other/large", "x" * 50000)
        grants = []

        def peers():
            grants.append(True)
            return ["owner", "elsewhere"]

        with project(store, "game", peers) as ws:
            assert not opening(ws) and not grants
            assert ws.terminal("ws-lib install kit")
            unrelated = publish(store, "elsewhere")
            publish(store, version="new")
            reads = []
            original = Snapshot._raw_many

            def record(snapshot, keys):
                assert snapshot.commit != unrelated
                reads.extend(
                    VirtualFS._decode_path(k) for k in keys if VirtualFS._is_vfs_key(k)
                )
                return original(snapshot, keys)

            monkeypatch.setattr(Snapshot, "_raw_many", record)
            assert "Slots new" in opening(ws)
            assert not any("/other/" in path for path in reads)
            assert "workspace/shared/kit/ABOUT.md" in reads
            reads.clear()
            assert not opening(ws)
            assert not any("/shared/" in path for path in reads)
            assert not any(n.startswith("@store/commons/") for n in store.repo.branches)


def test_consumers_distinguish_owner_directories_and_ignore_consumer_listings():
    with Store(memory=True) as store:
        with store.open("calendar-37") as ws:
            for name in ("slots", "zones"):
                ws.files.write(f"shared/{name}/ABOUT.md", name)
                ws.files.write(f"shared/{name}/__init__.py", "")
        with project(store, "planner-22", ["calendar-37"]) as ws:
            for name in ("slots", "planner", "reports"):
                ws.files.write(f"shared/{name}/ABOUT.md", name)
            assert ws.terminal("ws-lib install slots --as free_time")
            assert ws.terminal("ws-lib install zones")
        with project(store, "calendar-37", ["planner-22"]) as owner:
            for name, package in (("slots", "free_time"), ("zones", "zones")):
                result = owner.terminal(f"ws-lib consumers {name} --json")
                (row,) = json.loads(result.stdout)
                assert row["source"] == f"calendar-37:shared/{name}"
                assert row["session"] == "planner-22" and row["package"] == package
            assert not owner.terminal("ws-lib consumers planner").stdout


def test_removing_last_pin_clears_notice_without_contacting_peers():
    with Store(memory=True) as store:
        publish(store)
        lookups = []

        def visible():
            lookups.append(True)
            return ["owner"]

        with project(store, "game", visible) as ws:
            assert ws.terminal("ws-lib install kit")
            publish(store, version="fixed")
            assert "Slots fixed" in opening(ws)
            lookups.clear()
            assert ws.terminal("ws-lib remove kit")
            assert not opening(ws)
            assert not lookups
            assert not ws.inbox().store.rows()
