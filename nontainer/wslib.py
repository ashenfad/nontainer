"""ws-lib copies reviewed contributions into the consumer's own history."""

from __future__ import annotations

import hashlib
import json
import keyword
import posixpath
import re
import tomllib
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from termish import CommandResult

from .commons import _NAME, Commons, _Contribution, _revision
from .commons_metadata import (
    RESERVED_BROWSER_NAMES,
    BrowserHooks,
    Metadata,
    read_metadata,
    version_tuple,
)
from .executor import flatten_grants

if TYPE_CHECKING:
    from .workspace import Workspace

_USAGE = "ws-lib install NAME [--as PACKAGE] | update PACKAGE | remove PACKAGE | ls | outdated [--json | --jsonl]"


def _package(name: str) -> bool:
    return name.isascii() and name.isidentifier() and not keyword.iskeyword(name)


def _pins(data: bytes) -> dict[str, dict[str, str]]:
    doc = tomllib.loads(data.decode())
    if set(doc) != {"libraries"} or not isinstance(doc["libraries"], dict):
        raise ValueError("Invalid ws-libs.toml")
    for name, pin in doc["libraries"].items():
        if (
            not _NAME.fullmatch(name)
            or not isinstance(pin, dict)
            or not {"source", "revision"}
            <= pin.keys()
            <= {"source", "revision", "commit", "version"}
            or not isinstance(pin.get("commit", ""), str)
            or not isinstance(pin["source"], str)
            or not isinstance(pin["revision"], str)
            or not re.fullmatch("[0-9a-f]{64}", pin["revision"])
        ):
            raise ValueError("Invalid library pin in ws-libs.toml")
        if "version" in pin:
            version_tuple(pin["version"])
    return doc["libraries"]


def _encode(pins: dict[str, dict[str, str]]) -> bytes:
    lines = []
    for name, pin in sorted(pins.items()):
        key = name if _package(name) else json.dumps(name)
        lines.append(f"[libraries.{key}]\n")
        lines.extend(f"{key} = {json.dumps(value)}\n" for key, value in pin.items())
    return "".join(lines).encode()


def _metadata(alias: str, row: _Contribution) -> Metadata:
    return read_metadata(
        files=row.files,
        about=row.about,
        source=row.source,
        alias=alias,
        commit=row.commit,
        revision=row.revision,
    )


def _blocked(candidate: Metadata) -> str | None:
    if candidate.error or not ({"python", "browser"} & set(candidate.capabilities)):
        return "invalid-metadata"
    if candidate.requirements:
        return "unsupported-requirements"
    return None


def _status(pin: dict[str, str], candidate: Metadata | None) -> str | None:
    if candidate is None:
        return "missing-source"
    if problem := _blocked(candidate):
        return problem
    if pin["revision"] == candidate.revision:
        return None
    old, new = pin.get("version"), candidate.version
    if not old or not new or old == new:
        return "revision-changed"
    before, after = version_tuple(old), version_tuple(new)
    if after > before and after[0] == before[0]:
        return "compatible"
    return "breaking"


def _tree(fs: Any, root: str) -> dict[str, bytes]:
    prefix = root + "/"
    data = fs.read_many([prefix + p for p in fs.list(root, recursive=True)])
    return {path.removeprefix(prefix): body for path, body in data.items()}


def _local(fs: Any, dest: str) -> dict[str, bytes]:
    return _tree(fs, dest) if fs.isdir(dest) else {}


def _outdated(
    fs: Any,
    vendor: str,
    pins: dict[str, dict[str, str]],
    rows: Mapping[str, _Contribution],
    output: str = "",
) -> str:
    by_source = (
        {row.source: (alias, row) for alias, row in rows.items()} if pins else {}
    )
    changes = []
    for name, pin in sorted(pins.items()):
        match = by_source.get(pin["source"])
        candidate = _metadata(*match) if match else None
        status = _status(pin, candidate)
        edited = _revision(_local(fs, f"{vendor}/{name}")) != pin["revision"]
        if status or edited:
            changes.append(
                dict(
                    package=name,
                    source=pin["source"],
                    status=status or "local-edits",
                    local_edits=edited,
                    version=pin.get("version"),
                    revision=pin["revision"],
                    available_version=candidate.version if candidate else None,
                    available_revision=candidate.revision if candidate else None,
                    alias=candidate.alias if candidate else None,
                )
            )
    if output == "--json":
        return json.dumps(changes)
    if output == "--jsonl":
        return "\n".join(map(json.dumps, changes))
    return "\n".join(
        f"{c['package']} {c['source']} {c['status']}"
        + (" local-edits" if c["local_edits"] and c["status"] != "local-edits" else "")
        + f" {c['version'] or '-'}@{c['revision'][:12]} -> "
        + f"{c['available_version'] or '-'}@{(c['available_revision'] or '-')[:12]}"
        for c in changes
    )


def _shadow(ws: Workspace, fs: Any, name: str) -> str | None:
    cfg = ws.runtime.python_config
    modules = (
        cfg.policy.modules
        if cfg.policy is not None
        else (grant.name or grant.module.__name__ for grant in flatten_grants(cfg))
    )
    if name == "host" or any(m.partition(".")[0] == name for m in modules):
        return "a granted module"
    for folder in ("", "shared/"):
        for suffix in ("/__init__.py", ".py"):
            path = folder + name + suffix
            if fs.exists(posixpath.join(ws.root, path)):
                return path
    return None


def _browser_hooks(ws: Workspace) -> BrowserHooks | None:
    # Like the curl command, these hooks are rebound for each fork.
    return getattr(ws.runtime.commands.get("ws-curl"), "browser_hooks", None)


def _browser_conflict(ws: Workspace, fs: Any, name: str) -> str | None:
    libraries = _browser_hooks(ws)
    if name in RESERVED_BROWSER_NAMES or (libraries and libraries.reserved(name)):
        return "a host import"
    if fs.isfile(posixpath.join(ws.root, "shared", name, "dist/index.js")):
        return "a local browser library"
    return None


def _own_import(name: str) -> str:
    return (
        f'Your app can import directly from "{name}". No install or copy needed. '
        'Put <script src="_libs/imports.js"></script> before modules in app/index.html.'
    )


def _check(ws: Workspace, fs: Any, name: str) -> str:
    folder = posixpath.join(ws.root, "shared", name)
    files = _local(fs, folder)
    meta = read_metadata(
        files=files,
        about="",
        source=f"{ws.session}:shared/{name}",
        alias=name,
        commit="",
    )
    if problem := _blocked(meta):
        raise ValueError(
            meta.error
            or f"{problem}: check __init__.py, dist/index.js and requirements"
        )
    lines = [
        f"{name}: {', '.join(meta.capabilities)} {meta.version or '(unversioned)'}"
    ]
    if not files.get("ABOUT.md", b"").strip():
        lines.append(
            "Missing ABOUT.md. Other sessions cannot discover this contribution."
        )
    if "browser" in meta.capabilities:
        libraries = _browser_hooks(ws)
        if libraries and libraries.reserved(name):
            raise ValueError("Browser name reserved by host. Rename the contribution.")
        lines.append(_own_import(name) if libraries else "Entry found.")
        lines.append("Run ws-vitest or test_app to verify imports.")
    return "\n".join(lines)


def _alternative(
    ws: Workspace, fs: Any, vendor: str, pins: Mapping[str, Any], name: str
) -> str:
    """Suggest a command using an available import name for this listing."""
    stem = "my_" + re.sub(r"[^a-zA-Z0-9_]", "_", name)
    alias = stem
    index = 1
    while True:
        dest = f"{vendor}/{alias}"
        if (
            alias not in pins
            and not fs.exists(dest)
            and not fs.exists(dest + ".py")
            and not _shadow(ws, fs, alias)
            and not _browser_conflict(ws, fs, alias)
        ):
            return f"ws-lib install {name} --as {alias}"
        index += 1
        alias = f"{stem}_{index}"


def _remove(
    ws: Workspace,
    fs: Any,
    vendor: str,
    lock: str,
    pins: dict[str, dict[str, str]],
    package: str,
) -> str:
    """Remove only an intact pin. No provider access, even if the owner is gone."""
    from .managed_fs import _installing

    if package not in pins:
        raise ValueError("Not installed")
    dest = f"{vendor}/{package}"
    old = _local(fs, dest)
    if not old or _revision(old) != pins[package]["revision"]:
        raise ValueError("Local changes. Refusing to remove.")
    del pins[package]
    token = _installing.set(ws._managed_fs)
    try:
        files = [f"{dest}/{path}" for path in old]
        if pins:
            fs.write_many({lock: _encode(pins)})
        else:
            files.append(lock)
        fs.remove_many(files)
    finally:
        _installing.reset(token)
    return f"Removed {package}"


def _run(
    ws: Workspace, fs: Any, rows: Mapping[str, _Contribution], args: list[str]
) -> str:
    if args in ([], ["help"], ["--help"]):
        libraries = _browser_hooks(ws)
        help_text = (
            _USAGE
            + "\nws-lib check NAME inspects shared/NAME. Packages use __init__.py or dist/index.js or both."
        )
        if libraries and libraries.build:
            help_text += "\nws-lib build NAME transforms shared/NAME/src/index.{jsx,ts,tsx} into dist/index.js"
        return help_text
    if len(args) == 2 and args[0] in ("check", "build") and _NAME.fullmatch(args[1]):
        if args[0] == "check":
            return _check(ws, fs, args[1])
        libraries = _browser_hooks(ws)
        if not libraries or not libraries.build:
            raise ValueError(
                "No compiler configured. Write plain ESM in dist/index.js."
            )
        return libraries.build(fs, args[1])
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
        case ["outdated"] | ["outdated", "--json" | "--jsonl"]:
            return _outdated(fs, vendor, pins, rows, *args[1:])
        case ["remove", package]:
            return _remove(ws, fs, vendor, lock, pins, package)
        case ["install", name] | ["update", name]:
            package = name
        case ["install", name, "--as", package]:
            pass
        case _:
            raise ValueError(_USAGE)
    if args[0] == "install" and name not in rows:
        if _NAME.fullmatch(name) and fs.isfile(
            posixpath.join(ws.root, "shared", name, "dist/index.js")
        ):
            raise ValueError(_own_import(name))
        raise ValueError("Unknown contribution")
    if not _NAME.fullmatch(package):
        raise ValueError("Use a valid Commons package name")
    dest = f"{vendor}/{package}"
    old = {}
    if args[0] == "install":
        row = rows[name]
        if package in pins and pins[package]["source"] == row.source:
            raise ValueError(f"Already installed. Use ws-lib update {package}")
        if package in pins or fs.exists(dest):
            raise ValueError(
                f"Package name already in use. Try {_alternative(ws, fs, vendor, pins, name)}"
            )
    else:
        if package not in pins:
            raise ValueError("Not installed")
        pin = pins[package]
        # Aliases are only meaningful in one snapshot.
        match_source = next(
            ((alias, r) for alias, r in rows.items() if r.source == pin["source"]), None
        )
        if match_source is None:
            raise ValueError("Source unavailable. Installed files left intact.")
        name, row = match_source
        old = _local(fs, dest)
        if _revision(old) != pin["revision"]:
            raise ValueError("Local changes. Refusing to overwrite.")
    candidate = _metadata(name, row)
    if problem := _blocked(candidate):
        detail = candidate.error or (
            "Dependency installation is unsupported"
            if candidate.requirements
            else "Managed packages require __init__.py or dist/index.js"
        )
        raise ValueError(f"{problem}: {detail}")
    python = "python" in candidate.capabilities
    browser = "browser" in candidate.capabilities
    if python and not _package(package):
        raise ValueError(
            f"Invalid Python package name. Try {_alternative(ws, fs, vendor, pins, name)}"
        )
    if browser and (occupied := _browser_conflict(ws, fs, package)):
        raise ValueError(
            f"Browser name {package} conflicts with {occupied}. Try {_alternative(ws, fs, vendor, pins, name)}"
        )
    shadow = _shadow(ws, fs, package) if python else None
    warning = ""
    if shadow:
        alternative = _alternative(ws, fs, vendor, pins, name)
        conflict = f"Python resolves {package} to {shadow}."
        if args[0] == "install":
            raise ValueError(f"{conflict} Try {alternative}")
        # A local file can appear after installation. The pin still identifies
        # the source to update, even if a bare import now finds the local file.
        warning = f"Warning: {conflict} To use a separate alias, try {alternative}"
    pins[package] = {
        "source": row.source,
        "revision": row.revision,
        "commit": row.commit,
    }
    if candidate.version:
        pins[package]["version"] = candidate.version
    # The kvgit VFS checks the entire batch before modifying any file.
    # In particular, file/directory conflicts fail before stale files go.
    writes = {f"{dest}/{path}": body for path, body in row.files.items()}
    writes[lock] = _encode(pins)
    from .managed_fs import _installing

    token = _installing.set(ws._managed_fs)
    try:
        fs.write_many(writes)
        for path in old.keys() - row.files.keys():
            fs.remove(f"{dest}/{path}")
    finally:
        _installing.reset(token)
    message = f"{args[0]} {package} from {row.source} at {row.revision[:12]} in vendor/{package}/"
    if python:
        message += "\n" + (warning or f"Python: import {package}")
    if browser:
        message += f'\nJavaScript: import {{ ... }} from "{package}"'
    return message


def notices(
    pins: dict[str, dict[str, str]], rows: dict[str, _Contribution]
) -> dict[str, tuple[str, str]]:
    events = {}
    for package, pin in sorted(pins.items()):
        row = rows.get(pin["source"])
        if row is None or pin["revision"] == row.revision:
            continue
        candidate = _metadata(posixpath.basename(row.path), row)
        status = _status(pin, candidate)
        detail = candidate.summary
        if "CHANGELOG.md" in row.files:
            detail = (
                " ".join(
                    row.files["CHANGELOG.md"][:1024].decode(errors="replace").split()
                )[:360]
                or detail
            )
        identity = [package, row.source, pin["revision"], row.revision]
        key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        events[key] = (
            f"ws-lib {row.source}",
            f"{package} {status}: {pin.get('version', '-')}@{pin['revision'][:12]} -> "
            f"{candidate.version or '-'}@{row.revision[:12]}. Installed files unchanged. "
            f"Check with ws-lib outdated.\nProvider description: {detail}",
        )
    return events


def _consumers(view: Commons, args: list[str]) -> str:
    if (
        len(args) not in (2, 3)
        or (len(args) == 3 and args[2] not in ("--json", "--jsonl"))
        or not _NAME.fullmatch(args[1])
    ):
        raise ValueError("ws-lib consumers NAME [--json | --jsonl]")
    source = f"{view._viewer}:shared/{args[1]}"
    found = []
    for sid, data in view._pins_of_peers():
        try:
            pins = _pins(data)
        except (ValueError, RecursionError):
            continue
        for name, pin in sorted(pins.items()):
            if pin["source"] == source:
                found.append(
                    dict(
                        session=sid,
                        package=name,
                        source=source,
                        revision=pin["revision"],
                        version=pin.get("version"),
                    )
                )
    if args[2:] == ["--json"]:
        return json.dumps(found)
    if args[2:] == ["--jsonl"]:
        return "\n".join(map(json.dumps, found))
    return "\n".join(
        f"{r['session']} {r['package']} {r['revision'][:12]}" for r in found
    )


def command(
    ws: Workspace, rows: Mapping[str, _Contribution], consumers: Commons | None = None
) -> Callable[[Any], CommandResult | None]:
    def run(ctx: Any) -> CommandResult | None:
        try:
            args = list(ctx.args)
            if consumers is not None and args[:1] == ["consumers"]:
                text = _consumers(consumers, args)
            else:
                text = _run(ws, ctx.fs, rows, args)
                if consumers is not None and args in ([], ["help"], ["--help"]):
                    text += "\nws-lib consumers NAME [--json | --jsonl] lists visible pins of your shared/NAME"
        except (OSError, ValueError, RecursionError) as exc:
            return CommandResult(exit_code=1, stderr=str(exc))
        if text:
            ctx.stdout.write(text + "\n")
        return None

    return run
