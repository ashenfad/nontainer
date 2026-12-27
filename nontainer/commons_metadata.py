"""Static contribution metadata. Read pyproject.toml without executing build code."""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .protocol import SESSION_ID_RE

CONTRIBUTION_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
RESERVED_BROWSER_NAMES = frozenset({"vitest", "__proto__"})


@dataclass(frozen=True)
class BrowserHooks:
    """Workspace-local hooks supplied by an optional browser integration."""

    reserved: Callable[[str], bool]
    build: Callable[[Any, str], str] | None = None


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
    if "pyproject.toml" not in files:
        return None, ()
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
    if project.get("name") != name:
        raise ValueError("Manifest name must match the original directory")
    version = project.get("version")
    if version is not None:
        version_tuple(version)
    if len({r.name for r in requirements}) != len(requirements):
        raise ValueError("Duplicate dependency")
    return version, tuple(sorted(requirements, key=lambda r: r.name))


def summarize(about: str) -> str:
    """The first line of an ABOUT.md that is not a heading, or its first
    heading with no other line."""
    lines = [s.strip() for s in about.splitlines() if s.strip()]
    summary = next(
        (s for s in lines if not s.startswith("#")), lines[0] if lines else ""
    )
    return summary.replace("\t", " ")[:240]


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
    capabilities = tuple(
        kind
        for path, kind in (
            ("__init__.py", "python"),
            ("dist/index.js", "browser"),
            ("SKILL.md", "skill"),
        )
        if path in files
    )
    identity = (
        source,
        alias,
        commit,
        revision,
        summarize(about),
        capabilities,
    )
    try:
        original = source.rsplit("/", 1)[-1]
        version, requirements = _manifest(files, original)
        if "browser" in capabilities and "package.json" in files:
            raw = files["package.json"]
            if len(raw) > 65536:
                raise ValueError("package.json exceeds 64 KiB")
            doc = json.loads(raw)
            if not isinstance(doc, dict) or doc.get("name", original) != original:
                raise ValueError("package.json name must match the original directory")
            if doc.get("type", "module") != "module":
                raise ValueError("Browser libraries require ES modules")
            if "version" in doc:
                version_tuple(doc["version"])
                if version and version != doc["version"]:
                    raise ValueError(
                        "Use one version in pyproject.toml and package.json"
                    )
                version = doc["version"]
    except (ValueError, RecursionError) as exc:
        return Metadata(*identity, error=str(exc))
    return Metadata(*identity, version, requirements)
