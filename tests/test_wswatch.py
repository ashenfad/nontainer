"""Watched text is opening context, never a trigger or a tool result."""

import asyncio
import shlex
import tomllib
from contextlib import closing, contextmanager

import pytest
from kvgit import Snapshot
from monkeyfs import VirtualFS

from nontainer import Mount, Store
from nontainer.adapters.tools import Toolset
from nontainer.commons import Commons
from nontainer.wake import Idle, Wake
from nontainer.wswatch import register_wswatch, watch_opening

SOURCE = ".memory:shared/guide/MEMORY.md"


@contextmanager
def project(store, peers=(".memory",)):
    with (
        closing(Commons(store, sessions=peers, viewer="game")) as view,
        store.open("game", mounts=view.mounts) as ws,
    ):
        view.register(ws)
        yield ws


def publish(store, text, name=".memory"):
    with store.open(name) as owner:
        owner.files.write("shared/guide/ABOUT.md", "Guide")
        owner.files.write("shared/guide/MEMORY.md", text)
        owner.files.write("shared/guide/__init__.py", "")
        return owner.head


def opening(ws, *, status="completed", woken=False):
    with ws.turn(inbox=ws.inbox()) as turn:
        text = turn.opening(woken=woken)
        turn.end(status)
        return text


@pytest.mark.parametrize("calls", ["fork", "in_place"])
def test_terminal_to_real_turn_with_library_notices(calls):
    with Store(memory=True) as store, project(store) as ws:
        publish(store, "first\n")
        tools = Toolset(ws, inbox=ws.inbox(), calls=calls)
        with ws.turn(inbox=ws.inbox()) as turn:
            assert not turn.opening(woken=False)
            assert not tools.terminal("ws-lib install guide").is_error
            result = tools.terminal("ws-watch add /commons/guide/MEMORY.md")
            assert not result.is_error and SOURCE in result.text
            assert turn.deliver() == ("", [])
        assert tomllib.loads(ws.files.read("ws-watch.toml").decode())["paths"] == [
            SOURCE
        ]
        assert ws.terminal("ws-watch ls").stdout.strip() == SOURCE
        assert isinstance(Wake().next(ws.inbox()), Idle)
        assert not opening(ws, woken=True)
        with ws.turn("read", inbox=ws.inbox(), harness="test") as turn:
            initial = turn.opening(woken=False)
            assert f"event from ws-watch {SOURCE}" in initial and "first" in initial
            assert turn.opened[0].passive
            assert not turn.opening(woken=False)
            turn.complete(body={"input": initial})
        seen = ws.head
        assert not opening(ws) and ws.head == seen
        publish(store, "intermediate\n")
        publish(store, "second\n")
        assert not ws.inbox().pending()
        text = opening(ws)
        assert "event from ws-lib" in text and "-first\n+second" in text
        assert "intermediate" not in text
        assert not opening(ws)
        assert ws.terminal(f"ws-watch rm {SOURCE}")
        assert not ws.files.exists("ws-watch.toml")
        assert not opening(ws)
        assert not ws.terminal("ws-watch ls").stdout


def test_never_follows_a_reassigned_alias_or_quotes_withdrawn_content():
    peers = [".memory"]
    with Store(memory=True) as store, project(store, lambda: peers) as ws:
        publish(store, "original")
        assert ws.terminal("ws-watch add /commons/guide/MEMORY.md")
        assert "original" in opening(ws)
        publish(store, "wrong owner", ".another")
        peers.append(".another")
        publish(store, "new guide")
        assert "+new guide" in opening(ws)
        assert ws.terminal("cat /commons/guide/MEMORY.md").stdout == "wrong owner"
        peers.remove(".memory")
        text = opening(ws)
        assert "unavailable" in text and "new guide" not in text
        publish(store, "withdrawn update")
        assert not opening(ws)
        peers.append(".memory")
        text = opening(ws)
        assert "withdrawn update" in text and "new guide" not in text
        with store.open(".memory") as owner:
            owner.files.remove("shared/guide/ABOUT.md")
        assert "unavailable" in opening(ws)
        assert not opening(ws)
        assert ws.terminal(f"ws-watch rm {SOURCE}")


def test_baseline_travels_with_chat_not_inbox(tmp_path):
    with Store(tmp_path) as store, project(store) as ws:
        publish(store, "then\n")
        ws.files.write("ws-watch.toml", f'paths = ["{SOURCE}"]')
        assert "then" in opening(ws)
        old = ws.head
        with ws.fork("full") as full, ws.fork("fresh", inherit="fresh") as fresh:
            assert not opening(full)
            assert "Initial contents" in opening(fresh)
            publish(store, "now\n")
            assert "-then\n+now" in opening(full)
        assert "-then\n+now" in opening(ws)
        ws.checkout(old)
        assert "-then\n+now" in opening(ws)
    with Store(tmp_path) as store, project(store) as ws:
        head = ws.head
        assert not opening(ws) and ws.head == head
        publish(store, "next\n")
        assert "-now\n+next" in opening(ws)


def test_failed_openings_and_failed_commit_do_not_advance(monkeypatch):
    with Store(memory=True) as store, project(store) as ws:
        publish(store, "before\n")
        ws.files.write("ws-watch.toml", f'paths = ["{SOURCE}"]')
        for status in ("failed", "cancelled", "interrupted"):
            assert "before" in opening(ws, status=status)
        with pytest.raises(ValueError):
            with ws.turn(inbox=ws.inbox()) as turn:
                assert "before" in turn.opening(woken=False)
                turn.complete(body={"no": "run id"})

        def broken(*args, **kwargs):
            raise RuntimeError("boom")

        with monkeypatch.context() as patch:
            patch.setattr(ws, "commit", broken)
            with pytest.raises(RuntimeError, match="boom"):
                opening(ws)
        assert "before" in opening(ws)
        publish(store, "after\n")
        with monkeypatch.context() as patch:
            patch.setattr(ws.inbox(), "render", broken)
            assert not opening(ws)
        trigger = ws.inbox().put("scheduled", kind="mechanism", hold=True)
        assert "+after" in opening(ws, status="failed", woken=True)
        assert ws.inbox().pending()[0].id == trigger.id
        publish(store, "final\n")
        assert "-before\n+final" in opening(ws, woken=True)
        assert not opening(ws)


async def test_host_composes_opening_before_a_driver_runs():
    with Store(memory=True) as store, project(store) as ws:
        publish(store, "first\n")
        ws.files.write("ws-watch.toml", f'paths = ["{SOURCE}"]')

        async def driver(status, *, calls_opening):
            async with ws.turn(inbox=ws.inbox()) as turn:
                if calls_opening:
                    assert not await turn.aopening(woken=False)
                turn.end(status)

        with watch_opening(ws) as notes:
            assert len(notes) == 1 and "first" in notes[0].text
            await asyncio.create_task(driver("failed", calls_opening=False))
        with watch_opening(ws) as notes:
            assert len(notes) == 1
            await asyncio.create_task(driver("completed", calls_opening=False))
        assert not opening(ws)
        publish(store, "second\n")
        with watch_opening(ws) as notes:
            assert "-first\n+second" in notes[0].text
            await asyncio.create_task(driver("completed", calls_opening=True))
        assert not opening(ws)
        publish(store, "third\n")
        async with ws.turn(inbox=ws.inbox()) as turn:
            assert "-second\n+third" in await turn.aopening(woken=False)


def test_local_paths_caps_readd_and_sparse_views():
    with Store(memory=True) as store, store.open("game", root="/home") as ws:
        register_wswatch(ws)
        ws.files.write("notes/log.txt", "α" * 6000)
        assert ws.terminal("cd notes && ws-watch add log.txt")
        assert ws.terminal("ws-watch ls").stdout == "notes/log.txt\n"
        with ws.turn(inbox=ws.inbox()) as turn:
            assert "truncated" in turn.opening(woken=False)
            assert len(turn.opened[0].text) <= 2048
        assert not ws.terminal("ws-watch add ../outside")
        assert not ws.terminal("ws-watch add notes")
        assert ws.terminal("ws-watch add notes/log.txt")
        assert not opening(ws)
        with ws.fork("narrow", paths=["ws-watch.toml"]) as child:
            text = opening(child)
            assert "unavailable" in text and "α" not in text
            assert not opening(child)
        ws.files.write("notes/log.txt", "β" * 6000)
        assert "truncated" in opening(ws)
        assert not opening(ws)
        assert ws.terminal("ws-watch rm /home/notes/log.txt")
        assert ws.terminal("ws-watch add notes/log.txt")
        assert "Initial contents" in opening(ws)
        ws.files.write("binary", b"bad\x00text")
        ws.files.write("big", b"z" * 65537)
        assert not ws.terminal("ws-watch add binary")
        assert not ws.terminal("ws-watch add big")


def test_no_polling_no_catalog_read_and_malformed_config_is_inert(monkeypatch):
    lookups = []

    def visible():
        lookups.append(True)
        return [".memory", "unrelated"]

    with Store(memory=True) as store, project(store, visible) as ws:
        assert not opening(ws)
        for bad in [
            "bad",
            'paths = ["a", "a"]',
            "paths = [1]",
            'paths = ["a"]\n[ids]\nb = "unknown"',
            'paths = ["a"]\n[ids]\na = 2',
            'paths = ["a"]\n[modes]\nb = "snapshot"',
            'paths = ["a"]\n[modes]\na = "diff"\na = "snapshot"',
            'paths = ["a", "b", "c", "d", "e", "f", "g", "h", "i"]',
            'paths = ["../secret"]',
            'paths = [".memory:shared/guide/../private"]',
            'paths = ["/commons/guide/MEMORY.md"]',
        ]:
            ws.files.write("ws-watch.toml", bad)
            assert not opening(ws)
            assert not ws.terminal("ws-watch ls")
        publish(store, "watched" * 400)
        unrelated = publish(store, "irrelevant", "unrelated")
        ws.files.write("ws-watch.toml", f'paths = ["{SOURCE}"]')
        assert isinstance(Wake().next(ws.inbox()), Idle)
        assert not opening(ws, woken=True)
        assert not lookups
        reads = []
        original = Snapshot._raw_many

        def record(snapshot, keys):
            assert snapshot.commit != unrelated
            reads.extend(
                VirtualFS._decode_path(k) for k in keys if VirtualFS._is_vfs_key(k)
            )
            return original(snapshot, keys)

        monkeypatch.setattr(Snapshot, "_raw_many", record)
        command = f"ws-watch read {SOURCE}"
        assert f"[truncated, run: {command}]" in opening(ws)
        assert ws.terminal(command).stdout == "watched" * 400
        assert reads.count("workspace/shared/guide/MEMORY.md") == 1
        assert not any("__init__.py" in path for path in reads)
        reads.clear()
        assert not opening(ws)
        assert not any("/shared/" in path for path in reads)


@pytest.mark.parametrize("mode", ["diff", "snapshot", "additions"])
def test_change_mode_preserves_receipt_and_removal(mode):
    with Store(memory=True) as store, project(store) as ws:
        publish(store, "stable\nMonday\n")
        assert ws.terminal(f"ws-watch add --mode {mode} /commons/guide/MEMORY.md")
        assert "Initial contents\nstable\nMonday" in opening(ws)
        assert not opening(ws)
        publish(store, "stable\nThursday\n")
        text = opening(ws)
        assert "Thursday" in text
        assert ("Monday" in text) == (mode == "diff")
        assert ("stable" in text) == (mode != "additions")
        assert ws.terminal(f"ws-watch add --mode additions {SOURCE}")
        assert not opening(ws)
        publish(store, "stable\n")
        text = opening(ws)
        assert "Lines removed" in text and "Thursday" not in text
        assert not opening(ws)
        assert ws.terminal(f"ws-watch rm {SOURCE}")


@pytest.mark.parametrize("mount", ["cold", "warm", "stale", "renamed"])
def test_clipped_shared_watch_uses_stable_source(mount):
    peers = [".memory"]
    with Store(memory=True) as store, project(store, lambda: peers) as ws:
        current = "updated\n" * 300
        publish(store, current)
        ws.files.write("ws-watch.toml", f'paths = ["{SOURCE}"]')
        if mount == "renamed":
            publish(store, "other", ".another")
            peers.append(".another")
            assert ws.terminal("cat /commons/guide/MEMORY.md").stdout == "other"
        elif mount != "cold":
            assert ws.terminal("cat /commons/guide/MEMORY.md").stdout == current
        if mount == "stale":
            current = "z" * 3000
            publish(store, current)
        command = f"ws-watch read {SOURCE}"
        with watch_opening(ws) as notes:
            assert len(notes[0].text) == 2048
            assert notes[0].text.endswith(f"[truncated, run: {command}]")
        assert ws.terminal(command).stdout == current
        peers.remove(".memory")
        assert not ws.terminal(command)
        peers.append(".memory")
        assert ws.terminal(f"ws-watch rm {SOURCE}")
        assert not ws.terminal(command)


def test_mode_config_and_shell_quoting():
    with Store(memory=True) as store, store.open("test") as ws:
        register_wswatch(ws)
        ws.files.write("a b; echo bad", "a" * 2050)
        assert ws.terminal("ws-watch add --mode additions 'a b; echo bad'")
        with watch_opening(ws) as notes:
            body = notes[0].text
            assert len(body) == 2048
            command = body.split("[truncated, run: ")[1][:-1]
            assert ws.terminal(command).stdout == "a" * 2050
        assert "additions" in ws.terminal("ws-watch ls").stdout
        assert not ws.terminal("ws-watch add --mode unknown 'a b; echo bad'")
        ws.files.write("ws-watch.toml", 'paths = ["a"]\n[modes]\na = "bogus"\n')
        assert not ws.terminal("ws-watch ls")
        assert not opening(ws)


def test_long_quoted_path_fits_in_notice():
    with Store(memory=True) as store, store.open("test") as ws:
        register_wswatch(ws)
        path = "/".join(["'" * 160] * 3)
        ws.files.write(path, "a" * 3000)
        ws.files.write("ws-watch.toml", f'paths = ["{path}"]')
        with watch_opening(ws) as notes:
            body = notes[0].text
            assert len(body) == 2048
            command = body.split("[truncated, run: ")[1][:-1]
            assert ws.terminal(command).stdout == "a" * 3000


def test_mixed_declaration_round_trip_and_failed_edit():
    with Store(memory=True) as store, project(store) as ws:
        publish(store, "a")
        ws.files.write("notes/α b", "b")
        ws.files.write("ws-watch.toml", 'paths = ["notes/α b"]')
        assert ws.terminal(f"ws-watch add --mode additions {SOURCE}")
        first = tomllib.loads(ws.files.read("ws-watch.toml").decode())
        assert first["paths"] == ["notes/α b", SOURCE]
        assert first["modes"] == {SOURCE: "additions"}
        assert first["ids"][SOURCE]
        assert opening(ws).count("Initial contents") == 2
        assert ws.terminal("ws-watch add --mode snapshot 'notes/α b'")
        second = tomllib.loads(ws.files.read("ws-watch.toml").decode())
        assert second["ids"] == first["ids"]
        assert second["modes"] == {SOURCE: "additions", "notes/α b": "snapshot"}
        assert not opening(ws)
        bad = b'paths = ["a", "a"]'
        ws.files.write("ws-watch.toml", bad)
        assert not ws.terminal(f"ws-watch add {SOURCE}")
        assert ws.files.read("ws-watch.toml") == bad
        assert not opening(ws)
        ws.files.write("ws-watch.toml", f'paths = ["notes/α b", "{SOURCE}"]')
        assert opening(ws).count("Initial contents") == 1


@pytest.mark.parametrize("mode", ["diff", "snapshot", "additions"])
@pytest.mark.parametrize("extra", [0, 1])
def test_preview_bound_includes_recovery_command(mode, extra):
    with Store(memory=True) as store, store.open("game", root="/home") as ws:
        register_wswatch(ws)
        value = "α" * (2048 - len("Initial contents\n") + extra)
        ws.files.write("a b", value)
        assert ws.terminal(f"ws-watch add --mode {mode} 'a b'")
        with watch_opening(ws) as notes:
            body = notes[0].text
            assert len(body) == 2048
            if extra:
                assert body.endswith("[truncated, run: cat '/home/a b']")
            else:
                assert body == "Initial contents\n" + value


def test_shared_recovery_quotes_long_filename():
    with Store(memory=True) as store, project(store) as ws:
        publish(store, "other")
        leaf = "/".join(["'" * 155] * 3) + ' "$HOME"; echo bad'
        source = ".memory:shared/guide/" + leaf
        with store.open(".memory") as owner:
            owner.files.write("shared/guide/" + leaf, "long" * 1000)
        assert ws.terminal("ws-watch add " + shlex.quote(source))
        with watch_opening(ws) as notes:
            body = notes[0].text
            assert len(body) == 2048
            command = body.split("[truncated, run: ")[1][:-1]
            assert command.startswith("ws-watch read ")
            assert ws.terminal(command).stdout == "long" * 1000


async def test_edit_during_delivery_and_multiple_opening_consumers():
    with Store(memory=True) as store, project(store) as ws:
        publish(store, "shown\n")
        assert ws.terminal(f"ws-watch add {SOURCE}")
        with watch_opening(ws) as notes:
            assert "shown" in notes[0].text
            with watch_opening(ws) as nested:
                assert not nested
                async with ws.turn(inbox=ws.inbox()) as turn:
                    await asyncio.to_thread(publish, store, "later\n")
                    assert not await turn.aopening(woken=False)
                    assert not turn.opening(woken=False)
        with ws.turn(inbox=ws.inbox()) as turn:
            assert "-shown\n+later" in turn.opening(woken=False)
            assert not await turn.aopening(woken=False)
        assert not opening(ws)
        store.delete(".memory")
        assert "unavailable" in opening(ws)
        assert not opening(ws)


def test_read_only_browse_mount_does_not_grant_shared_watch_lookup():
    with Store(memory=True) as store:
        publish(store, "published")
        with closing(Commons(store, sessions=[".memory"], viewer="game")) as view:
            # Borrow just the filesystem without the host's Commons policy.
            mount = Mount(fs=view.mounts["/commons"].fs, readonly=True)
            with store.open("game", mounts={"/commons": mount}) as ws:
                register_wswatch(ws)
                assert ws.files.read("/commons/guide/MEMORY.md") == b"published"
                assert not ws.terminal(f"ws-watch read {SOURCE}")
                assert not ws.terminal("ws-watch add /commons/guide/MEMORY.md")
                with pytest.raises(ValueError, match="this view"):
                    view.register(ws)
