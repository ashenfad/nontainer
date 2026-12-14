"""Static metadata and read-only inspection through the real terminal."""

import pytest

from nontainer.commons_metadata import Requirement, read_metadata

COMMONS = b"""name = "kit"
kind = "python"
version = "1.2.0"

[dependencies]
zones = {source = "calendar:shared/timezones", version = ">=1,<2"}
"""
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


def test_same_static_metadata_in_both_trials():
    files = {"SKILL.md": b"", "__init__.py": b"raise AssertionError"}
    one = metadata({**files, "commons.toml": COMMONS})
    two = metadata({**files, "pyproject.toml": PROJECT})
    assert one == two
    assert one.capabilities == ("python", "skill")
    assert one.summary == "Availability finder"
    assert one.version == "1.2.0"
    assert one.requirements == (
        Requirement("zones", "calendar:shared/timezones", ">=1,<2"),
    )
    assert one.revision is None and one.error is None


@pytest.mark.parametrize(
    "files",
    [
        {"commons.toml": COMMONS, "pyproject.toml": PROJECT},
        {"commons.toml": COMMONS.replace(b"1.2.0", b"1.2")},
        {"commons.toml": COMMONS.replace(b">=1,<2", b">=1")},
        {"commons.toml": COMMONS.replace(b">=1,<2", b">=2.0,<2")},
        {"pyproject.toml": PROJECT.replace(b"calendar:shared", b"../private")},
        {"pyproject.toml": b'[project]\nname="kit"\ndynamic=["dependencies"]'},
        {"pyproject.toml": b"\xff"},
    ],
)
def test_invalid_metadata_preserves_discovery(files):
    result = metadata(files)
    assert result.error and result.summary == "Availability finder"
