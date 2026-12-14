"""End-to-end tests from committed sources through a real consumer shell."""

import json
from contextlib import closing, contextmanager

import pytest

from nontainer import Store
from nontainer.commons import Commons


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
