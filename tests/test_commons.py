"""End-to-end tests from committed sources through a real consumer shell."""

import json
import tomllib
from contextlib import closing, contextmanager

import pytest

from nontainer import Mount, Store
from nontainer.commons import Commons


def test_primer_teaches_discovery_data_access_and_sharing():
    primer = Commons.primer
    assert "run ws-commons search" in primer
    assert primer.index("ws-service ls") < primer.index("ws-service use")
    assert "ws-service help" in primer
    assert "ws-service call" not in primer and "services.get" not in primer
    assert "/commons/NAME/ABOUT.md" in primer
    assert "grants no access to the author's live data" in primer
    assert "If the read fails, report the error" in primer
    assert "consider sharing independently useful work" in primer
    assert "shared/NAME/ABOUT.md" in primer
    assert "including hidden files" in primer


@pytest.fixture
def store():
    with closing(Store(memory=True)) as s:
        yield s


def publish(store, sid, name="kit", version="one"):
    with store.open(sid) as ws:
        prefix = f"shared/{name}/"
        ws.files.write(
            prefix + "ABOUT.md", f"# Kit\nCalendar toolkit {version}\nTime zones"
        )
        ws.files.write(prefix + "__init__.py", f"version = {version!r}")
        ws.files.write(prefix + "nested/data", "internal")
        ws.files.write("other", "private")
        return ws.commit()


@contextmanager
def consumer(store, *sessions, **kwargs):
    view = Commons(store, sessions=sessions, viewer="viewer")
    with closing(view), store.open("viewer", mounts=view.mounts, **kwargs) as ws:
        view.register(ws)
        yield ws


def test_only_opted_in_committed_files_from_eligible_sessions(store):
    publish(store, "owner")
    publish(store, "child", "child")
    publish(store, "viewer", "mine")
    with store.open("owner") as owner:
        owner.files.write("shared/empty/ABOUT.md", " ")
        owner.files.write("shared/unlisted/data", "hidden")
        owner.files.write("shared/spoof/ABOUT.md", "spoof")
        owner.files.write("shared/spoof/.source.json", "{}")
        owner.files.write("shared/bad/ABOUT.md", b"\xff")
        owner.files.write("shared/extra/ABOUT.md", "More")
        head = owner.commit()
        owner.files.fs.write("shared/staged/ABOUT.md", b"draft")
        view = Commons(
            store, sessions=["viewer", "unknown", "owner", "owner"], viewer="viewer"
        )
        assert view.mounts["/commons"].fs.list("/") == ["extra", "kit"]
        owner.commit()
    store.delete("owner", min_age=0)
    with store.open("viewer", mounts=view.mounts) as ws:
        view.register(ws)
        assert ws.terminal("ls /commons").stdout.split() == ["extra", "kit"]
        meta = json.loads(ws.terminal("cat /commons/kit/.source.json").stdout)
        assert meta["session"] == "owner" and meta["commit"] == head
        assert meta["path"] == "shared/kit" and len(meta["revision"]) == 64
        assert not ws.terminal("cat /commons/kit/other")
        assert not ws.terminal("echo modified > /commons/kit/ABOUT.md")
        assert not ws.terminal("""python -c 'open("/commons/kit/x","w").write("x")'""")
        assert ws.terminal("cat /commons/kit/nested/data").stdout.strip() == "internal"
        assert ws.terminal("ws-lib ls")


def test_text_listing_uses_mounted_alias_and_keeps_script_names(store):
    publish(store, "first", version="one")
    publish(store, "second", version="two")
    with consumer(store, "first", "second") as ws:
        listing = ws.terminal("ws-commons ls | grep second")
        assert listing.stdout.startswith(
            "/commons/kit-1/\tsecond\tCalendar toolkit two"
        )
        mounted = listing.stdout.split("\t")[0]
        assert "toolkit two" in ws.terminal(f"cat {mounted}ABOUT.md").stdout
        aliases = ws.terminal("ws-commons ls --json | jq -r '.[].name'")
        assert aliases and aliases.stdout.splitlines() == ["kit", "kit-1"]
        item = json.loads(ws.terminal("ws-commons ls --jsonl | grep second").stdout)
        assert item["name"] == "kit-1" and item["path"] == "shared/kit"
        assert item == json.loads(ws.terminal("ws-commons ls --json").stdout)[1]
        assert ws.terminal(f"ws-commons info {item['name']}").stdout.startswith(
            "kit-1\tsecond:shared/kit\t"
        )
        assert ws.terminal("ws-commons search two").stdout.startswith("kit-1\tsecond\t")


def test_aliases_reserved_before_hiding_self_and_lookup(store):
    for sid in ("viewer", "x", "y"):
        publish(store, sid)
    publish(store, "z", "kit-1")
    with consumer(store, "z", "y", "x", "viewer") as ws:
        rows = json.loads(ws.terminal("ws-commons ls --json").stdout)
        assert {r["name"]: r["id"] for r in rows} == {
            "kit-1": "z",
            "kit-2": "x",
            "kit-3": "y",
        }
        assert ws.terminal("ws-commons search 'time ZONES'").stdout.startswith(
            "kit-2\tx\tCalendar toolkit"
        )
        assert json.loads(ws.terminal("ws-commons search --json absent").stdout) == []
        info = json.loads(ws.terminal("ws-commons info kit-2 --json").stdout)
        assert info["path"] == "shared/kit" and "Time zones" in info["about"]
        assert not ws.terminal("ws-commons info x")
        assert ws.terminal("ws-commons nope").exit_code == 2
        conflict = ws.terminal("ws-lib install kit-2")
        assert not conflict and "ws-lib install kit-2 --as my_kit_2" in conflict.stderr
        assert ws.terminal("ws-lib install kit-2 --as local")
        assert "local x:shared/kit " in ws.terminal("ws-lib ls").stdout


def test_update_tracks_original_source_across_rename_and_rewind(store):
    publish(store, "b")
    with consumer(store, "b") as ws:
        first = ws.terminal("ws-lib install kit")
        assert first and first.commit
        lock = ws.files.get("ws-libs.toml")
        assert not ws.terminal("ws-lib install kit")
    publish(store, "a", version="other")
    publish(store, "b", version="two")
    with store.open("b") as ws:
        ws.files.remove("shared/kit/nested/data")
        ws.files.write("shared/kit/new.txt", "new")
        ws.commit()
    with consumer(store, "b", "a") as ws:
        assert ws.terminal("ws-lib update kit")
        assert not ws.files.exists("vendor/kit/nested/data")
        assert ws.files.exists("vendor/kit/new.txt")
        assert (
            ws.terminal(
                "python -c 'from vendor.kit import version; print(version)'"
            ).stdout
            == "two\n"
        )
        pin = tomllib.loads(ws.files.get("ws-libs.toml").decode())["libraries"]["kit"]
        assert pin["source"] == "b:shared/kit"
        ws.checkout(first.commit)
        assert ws.files.get("ws-libs.toml") == lock and ws.files.exists(
            "vendor/kit/nested/data"
        )
    store.delete("b", min_age=0)
    with consumer(store, "a", "b") as ws:
        assert "unavailable" in ws.terminal("ws-lib update kit").stderr
        assert ws.files.get("ws-libs.toml") == lock
    with store.open("viewer") as ws:
        assert (
            ws.terminal(
                "python -c 'from vendor.kit import version; print(version)'"
            ).stdout
            == "one\n"
        )
        assert not ws.terminal("ws-commons ls")


@pytest.mark.parametrize("action", ["edit", "delete", "add"])
def test_local_changes_abort_before_writes(store, action):
    publish(store, "a")
    with consumer(store, "a") as ws:
        assert ws.terminal("ws-lib install kit")
        if action == "delete":
            ws.provider.fs.remove("/workspace/vendor/kit/nested/data")
        else:
            ws.provider.fs.write(
                "/workspace/vendor/kit/"
                + ("ABOUT.md" if action == "edit" else "extra"),
                b"mine",
            )
        lock = ws.files.get("ws-libs.toml")
        ws.commit()
    publish(store, "a", version="two")
    with consumer(store, "a") as ws:
        assert "Local changes" in ws.terminal("ws-lib update kit").stderr
        assert ws.files.get("ws-libs.toml") == lock
        assert b"one" in ws.files.get("vendor/kit/__init__.py")


def test_fork_writes_only_its_own_workspace_and_uses_root(store):
    publish(store, "owner")
    with consumer(store, "owner", root="/root/task") as ws, ws.fork("child") as child:
        assert child.terminal("cd /commons && ws-lib install kit")
        assert child.files.exists("vendor/kit/__init__.py")
        assert not ws.files.exists("ws-libs.toml")
        assert not ws.files.exists("vendor/kit")


def test_reject_clobber_and_invalid_paths(store):
    publish(store, "a")
    with consumer(store, "a") as ws:
        for bad in ("../other", "class", "a/b"):
            assert not ws.terminal(f"ws-lib install kit --as {bad}")
        ws.provider.fs.write("/workspace/vendor/kit/note", b"mine")
        assert not ws.terminal("ws-lib install kit")
        assert ws.files.get("vendor/kit/note") == b"mine"
        ws.provider.fs.write("/workspace/ws-libs.toml", b"[bad]")
        assert not ws.terminal("ws-lib install kit --as ok")
        assert not ws.files.exists("vendor/ok")


def test_no_install_on_writable_mount(store, tmp_path):
    publish(store, "a")
    view = Commons(store, sessions=["a"], viewer="viewer")
    with store.open(
        "viewer",
        mounts={
            **view.mounts,
            "/workspace/vendor": Mount(str(tmp_path), readonly=False),
        },
    ) as ws:
        view.register(ws)
        assert "overlap" in ws.terminal("ws-lib install kit").stderr
        assert not ws.files.exists("ws-libs.toml")
        assert not list(tmp_path.iterdir())


def test_source_script_and_consumer_agree_on_mounted_path(store):
    with store.open("owner", root="/task") as ws:
        ws.files.write("shared/echo/ABOUT.md", "Read a file beside a script")
        ws.files.write(
            "shared/echo/main.py",
            "import sys\nfrom pathlib import Path\nprint(Path(sys.argv[0]).with_name('ABOUT.md').read_text())",
        )
    view = Commons(store, sessions=["owner"], viewer="test", root="/task")
    with store.open("test", mounts=view.mounts) as ws:
        view.register(ws)
        assert (
            ws.terminal("python /commons/echo/main.py").stdout
            == "Read a file beside a script\n"
        )
    with store.open("other") as ws, pytest.raises(ValueError, match="mount"):
        view.register(ws)


def test_file_directory_conflict_does_not_advance_pin(store):
    publish(store, "a")
    with consumer(store, "a") as ws:
        assert ws.terminal("ws-lib install kit")
        lock = ws.files.get("ws-libs.toml")
    with store.open("a") as ws:
        assert ws.terminal("rm -r shared/kit/nested")
        ws.files.write("shared/kit/nested", "now a file")
        ws.files.write("shared/kit/ABOUT.md", "new version")
    with consumer(store, "a") as ws:
        assert not ws.terminal("ws-lib update kit")
        assert ws.files.get("ws-libs.toml") == lock
        assert ws.files.get("vendor/kit/nested/data") == b"internal"
        assert ws.files.get("vendor/kit/ABOUT.md").startswith(b"# Kit")


def test_json_lines_match_json_and_filter_individually(store):
    publish(store, "a", "first")
    publish(store, "b", "second")
    with consumer(store, "a", "b") as ws:
        for verb in ("ls", "search calendar", "info first"):
            single = json.loads(ws.terminal(f"ws-commons {verb} --json").stdout)
            out = ws.terminal(f"ws-commons --jsonl {verb}")
            assert out and out.stdout.endswith("\n")
            expected = [single] if verb.startswith("info") else single
            assert [json.loads(line) for line in out.stdout.splitlines()] == expected
        result = ws.terminal("ws-commons ls --jsonl | grep second")
        assert result and json.loads(result.stdout)["id"] == "b"
        empty = ws.terminal("ws-commons search absent --jsonl")
        assert empty and empty.stdout == ""
        for flags in ("--json --jsonl", "--jsonl --jsonl"):
            refused = ws.terminal(f"ws-commons search calendar {flags}")
            assert refused.exit_code == 2 and not refused.stdout


def test_listing_capabilities_and_version_do_not_need_installation(store):
    publish(store, "owner")
    with store.open("owner") as owner:
        owner.files.write("shared/kit/SKILL.md", "How to use this package")
        owner.files.write(
            "shared/kit/pyproject.toml",
            '[project]\nname="kit"\nversion="1.2.0"\n'
            'dependencies=["tz>=1,<2"]\n[tool.nontainer.sources]\ntz="clock:shared/tz"',
        )
        owner.files.write("shared/news/ABOUT.md", "News bulletin")
    with consumer(store, "owner") as ws:
        kit, news = json.loads(ws.terminal("ws-commons ls --json").stdout)
        assert kit["capabilities"] == ["python", "skill"]
        assert kit["version"] == "1.2.0" and "revision" not in kit
        assert news["capabilities"] == [] and news["version"] is None
        assert "1.2.0" in ws.terminal("ws-commons search calendar").stdout
        info = json.loads(ws.terminal("ws-commons info kit --json").stdout)
        assert info["requirements"] == [
            {"name": "tz", "version": ">=1,<2", "source": "clock:shared/tz"}
        ]
        assert not ws.files.exists("ws-libs.toml")
