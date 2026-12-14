"""Service diagnostics and workspace-local edits. No handler runs here."""

from __future__ import annotations

import json
import posixpath
import warnings
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from termish import CommandResult

from .commons import _NAME, Commons, _Contribution
from .managed_fs import _installing
from .protocol import read_files
from .services import (
    BINDINGS_FILE,
    Offer,
    ServiceBinding,
    capture_bindings,
    check_offer,
    current_sources,
    encode_bindings,
    handler_path,
    read_bindings,
)

if TYPE_CHECKING:
    from .workspace import Workspace

_HELP = """ws-service ls [--json | --jsonl] lists local bindings and effective routes.
ws-service use NAME [--as LOCAL] binds a Commons display name to a local name.
ws-service remove LOCAL removes just that binding, even offline.
ws-service check NAME checks your own shared/NAME against app/api/."""
_REFRESH = "Service offer changed or unavailable. Refresh Commons discovery."


def _current(
    view: Commons,
    caller: str,
    sources: set[str],
    captured: _Contribution | None = None,
) -> dict[str, Offer]:
    """Never silently bind changed terms from a retained discovery alias."""
    offers = {}
    with current_sources(view, sources, caller) as rows:
        for row in rows.values():
            name = posixpath.basename(row.path)
            if captured is not None and row.commit != captured.commit:
                if (
                    row.about != captured.about
                    or row.files["service.toml"] != captured.files["service.toml"]
                    or check_offer(captured.files.fs, view._root, name).errors
                ):
                    raise ValueError(_REFRESH)
            offers[row.source] = check_offer(row.files.fs, view._root, name)
    return offers


def _listing(
    bindings: dict[str, ServiceBinding], offers: dict[str, Offer], output: str
) -> str:
    rows = []
    for local, binding in sorted(bindings.items()):
        offer = offers.get(binding.source)
        effective = [
            r
            for r in binding.routes
            if offer and not offer.errors and r in offer.routes
        ]
        status = "ok"
        if not effective:
            status = "unavailable"
        elif len(effective) < len(binding.routes):
            status = "restricted"
        rows.append(
            dict(
                local=local,
                source=binding.source,
                routes=binding.routes,
                effective=effective,
                status=status,
            )
        )
    if output == "--json":
        return json.dumps(rows)
    if output == "--jsonl":
        return "\n".join(map(json.dumps, rows))
    return "\n".join(
        f"{r['local']} {r['source']} {r['status']} {', '.join(r['effective']) or '-'}"
        for r in rows
    )


def _check(ws: Workspace, fs: Any, name: str) -> str:
    folder = posixpath.join(ws.root, "shared", name)
    offer = check_offer(fs, ws.root, name)
    errors = list(offer.errors)
    about = posixpath.join(folder, "ABOUT.md")
    try:
        valid = fs.read(about).decode().strip()
    except (OSError, UnicodeError):
        valid = ""
    if not valid:
        errors.append("Missing or invalid ABOUT.md")
    if fs.exists(posixpath.join(folder, ".source.json")):
        errors.append(".source.json is reserved by Commons")
    declaration = posixpath.join(folder, "service.toml")
    paths = [about, declaration]
    paths.extend(handler_path(ws.root, route) for route in offer.routes)
    current = fs.read_many(paths)
    head = ws.head
    committed = (
        declaration in current
        and head is not None
        and read_files(ws.provider.files_at(head), paths) == current
    )
    lines = [f"shared/{name}: " + ("committed" if committed else "uncommitted")]
    lines.extend(offer.routes)
    if errors:
        raise ValueError("\n".join(lines + errors))
    return "\n".join(lines + ["Use ws-curl to test behavior. Commit to share changes."])


def _consumers(view: Commons, args: list[str]) -> tuple[str, bool]:
    if (
        len(args) not in (2, 3)
        or (len(args) == 3 and args[2] not in ("--json", "--jsonl"))
        or not _NAME.fullmatch(args[1])
    ):
        raise ValueError("ws-service consumers NAME [--json | --jsonl]")
    source = f"{view._viewer}:shared/{args[1]}"
    found = []
    incomplete = False
    for sid, data in view._pins_of_peers(BINDINGS_FILE):
        try:
            bindings = read_bindings(data)
        except ValueError:
            incomplete = True
            continue
        for local, binding in sorted(bindings.items()):
            if binding.source == source:
                found.append(
                    dict(
                        kind="session",
                        id=sid,
                        local=local,
                        source=source,
                        routes=binding.routes,
                    )
                )
    if args[2:] == ["--json"]:
        return json.dumps(found), incomplete
    if args[2:] == ["--jsonl"]:
        return "\n".join(map(json.dumps, found)), incomplete
    return "\n".join(
        f"{r['id']} {r['local']} {', '.join(r['routes'])}" for r in found
    ), incomplete


def _save(
    ws: Workspace, fs: Any, path: str, bindings: dict[str, ServiceBinding]
) -> None:
    token = _installing.set(ws._managed_fs)
    try:
        if bindings:
            fs.write_many({path: encode_bindings(bindings)})
        else:
            fs.remove_many([path])
    finally:
        _installing.reset(token)


def command(
    ws: Workspace, view: Commons, caller: str, *, consumers: bool
) -> Callable[[Any], CommandResult | None]:
    path = posixpath.join(ws.root, BINDINGS_FILE)
    # Warn the embedder on opt-in. Other Commons features stay usable and
    # every operation rechecks the working file, including after a rewind.
    try:
        capture_bindings(ws)
    except ValueError as exc:
        warnings.warn(str(exc), stacklevel=3)

    def execute(fs: Any, args: list[str]) -> str:
        if args in ([], ["help"], ["--help"]):
            if consumers:
                return (
                    _HELP
                    + "\nws-service consumers NAME [--json | --jsonl] lists visible bindings to your shared/NAME."
                )
            return _HELP
        if len(args) == 2 and args[0] == "check" and _NAME.fullmatch(args[1]):
            return _check(ws, fs, args[1])
        bindings = capture_bindings(ws, fs=fs)
        match args:
            case ["ls"] | ["ls", "--json" | "--jsonl"]:
                sources = {b.source for b in bindings.values()}
                offers = _current(view, caller, sources)
                return _listing(bindings, offers, args[-1])
            case ["remove", local]:
                if local not in bindings:
                    raise ValueError(
                        "Unknown local binding. Try ws-service ls or ws-commons search."
                    )
                del bindings[local]
                _save(ws, fs, path, bindings)
                return f"Removed {local}"
            case ["use", name]:
                local = name
            case ["use", name, "--as", local]:
                pass
            case _:
                raise ValueError(_HELP)
        if not _NAME.fullmatch(local):
            raise ValueError("Use a valid Commons name for the local binding")
        row = view._contributions.get(name)
        if row is None or "service.toml" not in row.files:
            raise ValueError("Unknown Commons service. Try ws-commons search.")
        current = _current(view, caller, {row.source}, row)
        offer = current.get(row.source)
        if not offer:
            raise ValueError(_REFRESH)
        if offer.errors:
            raise ValueError("Invalid service. " + "\n".join(offer.errors))
        binding = ServiceBinding(row.source, offer.routes)
        if local in bindings:
            if bindings[local] != binding:
                raise ValueError(
                    f"Local name in use. To rebind, run ws-service remove {local} && "
                    f"ws-service use {name} --as {local}"
                )
        else:
            bindings[local] = binding
            _save(ws, fs, path, bindings)
        return f"Bound {local} to {row.source}: {', '.join(binding.routes)}"

    def run(ctx: Any) -> CommandResult | None:
        try:
            incomplete = False
            args = list(ctx.args)
            if consumers and args[:1] == ["consumers"]:
                text, incomplete = _consumers(view, args)
            else:
                text = execute(ctx.fs, args)
        except (OSError, ValueError, RecursionError) as exc:
            return CommandResult(exit_code=1, stderr=str(exc))
        if text:
            ctx.stdout.write(text + "\n")
        if incomplete:
            return CommandResult(
                exit_code=1,
                stderr="Incomplete results. Skipped malformed service bindings.\n",
            )
        return None

    return run
