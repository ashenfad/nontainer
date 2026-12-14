"""Static metadata and read-only inspection through the real terminal."""

import json
import tomllib
from contextlib import closing, contextmanager

import pytest

from nontainer import Store
from nontainer.commons import Commons
from nontainer.commons_metadata import Requirement, read_metadata

PROJECT = b"""[project]
name = "kit"
version = "1.2.0"
dependencies = ["zones>=1, <2"]

[tool.nontainer.sources]
zones = "calendar:shared/timezones"
"""


def metadata(files):
    return read_metadata(
        source="owner:shared/kit",
        alias="kit-1",
        commit="head",
        files=files,
        about="# Heading\nAvailability finder",
    )


def test_static_pyproject_metadata():
    files = {"SKILL.md": b"", "__init__.py": b"raise AssertionError"}
    result = metadata({**files, "pyproject.toml": PROJECT})
    assert result.capabilities == ("python", "skill")
    assert result.summary == "Availability finder"
    assert result.version == "1.2.0"
    assert result.requirements == (
        Requirement("zones", "calendar:shared/timezones", ">=1,<2"),
    )
    assert result.revision is None and result.error is None


def test_only_pyproject_supplies_metadata():
    other = {"commons.toml": b"invalid toml", "__init__.py": b""}
    unversioned = metadata(other)
    assert unversioned.capabilities == ("python",)
    assert unversioned.version is None and unversioned.error is None
    assert metadata({**other, "pyproject.toml": PROJECT}) == metadata(
        {"__init__.py": b"", "pyproject.toml": PROJECT}
    )


@pytest.mark.parametrize(
    "files",
    [
        {"pyproject.toml": PROJECT.replace(b'"kit"', b'"other"')},
        {"pyproject.toml": PROJECT.replace(b"1.2.0", b"1.2")},
        {"pyproject.toml": PROJECT.replace(b">=1, <2", b">=1")},
        {"pyproject.toml": PROJECT.replace(b">=1, <2", b">=2.0,<2")},
        {"pyproject.toml": PROJECT.replace(b"calendar:shared", b"../private")},
        {"pyproject.toml": b'[project]\nname="kit"\ndynamic=["dependencies"]'},
        {"pyproject.toml": b"\xff"},
    ],
)
def test_invalid_metadata_preserves_discovery(files):
    result = metadata(files)
    assert result.error and result.summary == "Availability finder"


@pytest.fixture
def store():
    with closing(Store(memory=True)) as store:
        yield store


def publish(store, version=None, *, session="owner", about="Kit"):
    with store.open(session) as ws:
        ws.files.write("shared/kit/ABOUT.md", about)
        ws.files.write("shared/kit/__init__.py", "value = 1")
        if version:
            ws.files.write(
                "shared/kit/pyproject.toml",
                f'[project]\nname="kit"\nversion="{version}"',
            )
        return ws.commit()


@contextmanager
def consumer(store, *sessions):
    with closing(Commons(store, viewer="user", sessions=sessions)) as view:
        with store.open("user", mounts=view.mounts) as ws:
            view.register(ws)
            yield ws


def test_local_name_requires_explicit_alias_and_notes_stay_discoverable(store):
    publish(store)
    with store.open("owner") as ws:
        ws.files.write("shared/notes/ABOUT.md", "How to use the commons")
    with consumer(store, "owner") as ws:
        ws.files.write("shared/kit/__init__.py", "local = True")
        assert "notes" in ws.terminal("ws-commons search commons").stdout
        assert "__init__.py" in ws.terminal("ws-lib install notes").stderr
        result = ws.terminal("ws-lib install kit")
        assert not result and "shared/kit/__init__.py" in result.stderr
        assert "ws-lib install kit --as my_kit" in result.stderr
        assert not ws.files.exists("vendor/kit")
        assert not ws.files.exists("ws-libs.toml")
        assert "import other" in ws.terminal("ws-lib install kit --as other").stdout


@pytest.mark.parametrize(
    ("version", "status"),
    [
        ("1.10.0", "compatible"),
        ("2.0.0", "breaking"),
        ("1.0.0", "breaking"),
        ("1.2.0", "revision-changed"),
    ],
)
def test_inspect_latest_by_source_without_installing(store, version, status):
    commit = publish(store, "1.2.0")
    with consumer(store, "owner") as ws:
        assert ws.terminal("ws-lib install kit")
        lock = ws.files.get("ws-libs.toml")
        pin = tomllib.loads(lock.decode())["libraries"]["kit"]
        assert pin["version"] == "1.2.0" and pin["commit"] == commit
        for flag in ("", " --jsonl"):
            out = ws.terminal("ws-lib outdated" + flag)
            assert out and out.stdout == ""
        assert json.loads(ws.terminal("ws-lib outdated --json").stdout) == []

    publish(store, "4.0.0", session="competitor")
    publish(store, version, about="Changed")
    with consumer(store, "owner", "competitor") as ws:
        result = json.loads(ws.terminal("ws-lib outdated --jsonl").stdout)
        assert result["source"] == pin["source"] and result["alias"] == "kit-1"
        assert result["status"] == status and not result["local_edits"]
        assert result["available_version"] == version
        assert result["available_revision"] != result["revision"] == pin["revision"]
        assert [result] == json.loads(ws.terminal("ws-lib outdated --json").stdout)
        assert ws.files.get("ws-libs.toml") == lock
        assert ws.files.get("vendor/kit/ABOUT.md") == b"Kit"
        assert ws.terminal("ws-lib update kit")
        assert ws.terminal("ws-lib outdated").stdout == ""


def test_legacy_pin_local_edits_and_missing_provider(store):
    publish(store)
    with consumer(store, "owner") as ws:
        assert ws.terminal("ws-lib install kit")
        pin = tomllib.loads(ws.files.get("ws-libs.toml").decode())["libraries"]["kit"]
        ws.provider.fs.write(
            "/workspace/ws-libs.toml",
            '[libraries.kit]\nsource="{source}"\nrevision="{revision}"\n'.format(
                **pin
            ).encode(),
        )
        assert ws.terminal("ws-lib outdated").stdout == ""
        ws.provider.fs.write("/workspace/vendor/kit/ABOUT.md", b"Mine")
        assert "local-edits" in ws.terminal("ws-lib outdated").stdout
    publish(store, about="New description")
    with consumer(store, "owner") as ws:
        result = json.loads(ws.terminal("ws-lib outdated --jsonl").stdout)
        assert result["status"] == "revision-changed" and result["local_edits"]
    with consumer(store) as ws:
        result = json.loads(ws.terminal("ws-lib outdated --jsonl").stdout)
        assert result["status"] == "missing-source" and result["local_edits"]
        assert result["available_revision"] is None


@pytest.mark.parametrize(
    ("manifest", "status"),
    [(PROJECT, "unsupported-requirements"), (b"???", "invalid-metadata")],
)
def test_unsupported_candidate_cannot_change_install_or_pin(store, manifest, status):
    publish(store)
    with consumer(store, "owner") as ws:
        assert ws.terminal("ws-lib install kit")
        lock = ws.files.get("ws-libs.toml")
    with store.open("owner") as ws:
        ws.files.write("shared/kit/pyproject.toml", manifest)
    with consumer(store, "owner") as ws:
        assert "kit" in ws.terminal("ws-commons ls").stdout
        assert status in ws.terminal("ws-lib outdated").stdout
        for command in ("install kit --as alt", "update kit"):
            assert status in ws.terminal("ws-lib " + command).stderr
        assert ws.files.get("ws-libs.toml") == lock
        assert not ws.files.exists("vendor/kit/pyproject.toml")
        assert not ws.files.exists("vendor/alt")
