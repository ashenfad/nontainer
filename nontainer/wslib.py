"""ws-lib copies reviewed contributions into the consumer's own history."""

from __future__ import annotations

import json
import keyword
import posixpath
import re
import tomllib
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from termish import CommandResult

from .commons import _Contribution, _revision, _tree

if TYPE_CHECKING:
    from .workspace import Workspace

_USAGE = "ws-lib install NAME [--as PACKAGE] | update PACKAGE | ls"


def _package(name: str) -> bool:
    return name.isascii() and name.isidentifier() and not keyword.iskeyword(name)


def _pins(data: bytes) -> dict[str, dict[str, str]]:
    doc = tomllib.loads(data.decode())
    if set(doc) != {"libraries"} or not isinstance(doc["libraries"], dict):
        raise ValueError("Invalid ws-libs.toml")
    for name, pin in doc["libraries"].items():
        if (
            not _package(name)
            or not isinstance(pin, dict)
            or set(pin) != {"source", "revision"}
            or not isinstance(pin["source"], str)
            or not isinstance(pin["revision"], str)
            or not re.fullmatch("[0-9a-f]{64}", pin["revision"])
        ):
            raise ValueError("Invalid library pin in ws-libs.toml")
    return doc["libraries"]


def _encode(pins: dict[str, dict[str, str]]) -> bytes:
    return "".join(
        f"[libraries.{name}]\nsource = {json.dumps(pin['source'])}\nrevision = {json.dumps(pin['revision'])}\n"
        for name, pin in sorted(pins.items())
    ).encode()


def _run(
    ws: Workspace, fs: Any, rows: dict[str, _Contribution], args: list[str]
) -> str:
    if args in ([], ["help"], ["--help"]):
        return _USAGE
    lock = posixpath.join(ws.root, "ws-libs.toml")
    vendor = posixpath.join(ws.root, "vendor")
    # Never write a pin or a package into a mount, even a writable one.
    for point in ws._mount_points():
        for path in (lock, vendor):
            if posixpath.commonpath([path, point]) in (path, point):
                raise ValueError(f"Library paths overlap mount {point}")
    pins = _pins(fs.read(lock)) if fs.exists(lock) else {}
    if args == ["ls"]:
        return "\n".join(
            f"{name} {p['source']} {p['revision']}" for name, p in sorted(pins.items())
        )
    match args:
        case ["install", name] | ["update", name]:
            package = name
        case ["install", name, "--as", package]:
            pass
        case _:
            raise ValueError(_USAGE)
    if not _package(package):
        raise ValueError("Use a Python package name (install NAME --as PACKAGE)")
    dest = f"{vendor}/{package}"
    old = {}
    if args[0] == "install":
        if name not in rows:
            raise ValueError("Unknown contribution")
        if package in pins or fs.exists(dest):
            raise ValueError("Already present. Use update for managed packages.")
        row = rows[name]
    else:
        if package not in pins:
            raise ValueError("Not installed")
        pin = pins[package]
        # Aliases are only meaningful in one snapshot.
        match_source = next(
            (r for r in rows.values() if r.source == pin["source"]), None
        )
        if match_source is None:
            raise ValueError("Source unavailable. Installed files left intact.")
        row = match_source
        old = _tree(fs, dest)
        if _revision(old) != pin["revision"]:
            raise ValueError("Local changes. Refusing to overwrite.")
    pins[package] = {"source": row.source, "revision": row.revision}
    # The kvgit VFS checks the entire batch before modifying any file.
    # In particular, file/directory conflicts fail before stale files go.
    writes = {f"{dest}/{path}": body for path, body in row.files.items()}
    writes[lock] = _encode(pins)
    fs.write_many(writes)
    for path in old.keys() - row.files.keys():
        fs.remove(f"{dest}/{path}")
    message = f"{args[0]} {package} from {row.source} at {row.revision[:12]} in vendor/{package}/"
    if "__init__.py" in row.files:
        message += f"\nPython: from vendor import {package} (sys.path is unavailable)"
    return message


def command(
    ws: Workspace, rows: dict[str, _Contribution]
) -> Callable[[Any], CommandResult | None]:
    def run(ctx: Any) -> CommandResult | None:
        try:
            text = _run(ws, ctx.fs, rows, list(ctx.args))
        except (OSError, ValueError) as exc:
            return CommandResult(exit_code=1, stderr=str(exc))
        if text:
            ctx.stdout.write(text + "\n")
        return None

    return run
