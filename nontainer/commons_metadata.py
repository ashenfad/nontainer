"""Static contribution metadata. Neither authoring format runs build code."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .protocol import SESSION_ID_RE


@dataclass(frozen=True)
class Requirement:
    name: str
    source: str
    version: str


@dataclass(frozen=True)
class Metadata:
    source: str
    alias: str
    commit: str
    revision: str | None
    summary: str
    capabilities: tuple[str, ...]
    version: str | None = None
    requirements: tuple[Requirement, ...] = ()
    error: str | None = None


_NUMBER = r"(?:0|[1-9][0-9]{0,8})"
_BOUND = rf"{_NUMBER}(?:\.{_NUMBER}){{0,2}}"


def version_tuple(version: str) -> tuple[int, ...]:
    if not isinstance(version, str) or not re.fullmatch(
        rf"{_NUMBER}(?:\.{_NUMBER}){{2}}", version
    ):
        raise ValueError("Expected a three-component version")
    return tuple(map(int, version.split(".")))


def _requirement(name: str, source: Any, spec: Any) -> Requirement:
    if not name.isascii() or not name.isidentifier():
        raise ValueError("Invalid dependency name")
    session, _, path = (
        source.partition(":") if isinstance(source, str) else ("", "", "")
    )
    if not SESSION_ID_RE.fullmatch(session) or not re.fullmatch(
        r"shared/[A-Za-z0-9_][A-Za-z0-9_.-]*", path
    ):
        raise ValueError("Expected a dependency source like calendar:shared/timezones")
    bounds = (
        re.fullmatch(rf">=({_BOUND}),\s*<({_BOUND})", spec)
        if isinstance(spec, str)
        else None
    )
    if not bounds:
        raise ValueError("Expected a bounded dependency range like >=1,<2")
    low, high = bounds.groups()
    if version_tuple(low + ".0" * (2 - low.count("."))) >= version_tuple(
        high + ".0" * (2 - high.count("."))
    ):
        raise ValueError("Empty dependency range")
    return Requirement(name, source, f">={low},<{high}")


def _table(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("Expected a TOML table")
    return value


def _manifest(
    files: Mapping[str, bytes], name: str
) -> tuple[str | None, tuple[Requirement, ...]]:
    if "commons.toml" in files:
        if "pyproject.toml" in files:
            raise ValueError("Choose one contribution manifest")
        project = tomllib.loads(files["commons.toml"].decode())
        if project.get("kind") != "python" or project.keys() - {
            "name",
            "kind",
            "version",
            "dependencies",
        }:
            raise ValueError("Unsupported commons.toml")
        requirements = []
        for package, item in _table(project.get("dependencies", {})).items():
            if set(_table(item)) != {"source", "version"}:
                raise ValueError("Expected source and version for dependency")
            requirements.append(_requirement(package, item["source"], item["version"]))
    elif "pyproject.toml" in files:
        doc = tomllib.loads(files["pyproject.toml"].decode())
        project = _table(doc.get("project", {}))
        if not project:
            return None, ()
        if project.get("dynamic"):
            raise ValueError("Dynamic metadata is unsupported")
        config = _table(_table(doc.get("tool", {})).get("nontainer", {}))
        sources = _table(config.get("sources", {}))
        deps = project.get("dependencies", [])
        if not isinstance(deps, list):
            raise ValueError("Expected an array of dependencies")
        requirements = []
        for dep in deps:
            if not isinstance(dep, str):
                raise ValueError("Expected a dependency string")
            package, _, spec = dep.partition(">")
            package = package.strip()
            requirements.append(_requirement(package, sources.get(package), ">" + spec))
        if len(requirements) != len(sources):
            raise ValueError("Expected one source per dependency")
    else:
        return None, ()
    if project.get("name") != name:
        raise ValueError("Manifest name must match the original directory")
    version = project.get("version")
    if version is not None:
        version_tuple(version)
    if len({r.name for r in requirements}) != len(requirements):
        raise ValueError("Duplicate dependency")
    return version, tuple(sorted(requirements, key=lambda r: r.name))


def read_metadata(
    *,
    files: Mapping[str, bytes],
    about: str,
    source: str,
    alias: str,
    commit: str,
    revision: str | None = None,
) -> Metadata:
    """A bad manifest should block adoption but never hide a listing or its peers."""
    lines = [s.strip() for s in about.splitlines() if s.strip()]
    summary = next(
        (s for s in lines if not s.startswith("#")), lines[0] if lines else ""
    )
    capabilities = tuple(
        kind
        for path, kind in (("__init__.py", "python"), ("SKILL.md", "skill"))
        if path in files
    )
    identity = (
        source,
        alias,
        commit,
        revision,
        summary.replace("\t", " ")[:240],
        capabilities,
    )
    try:
        version, requirements = _manifest(files, source.rsplit("/", 1)[-1])
    except (ValueError, RecursionError) as exc:
        return Metadata(*identity, error=str(exc))
    return Metadata(*identity, version, requirements)
