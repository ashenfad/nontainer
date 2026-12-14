"""Static metadata and read-only inspection through the real terminal."""

import pytest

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
