"""Service diagnostics, workspace-local edits and one-off calls."""

from __future__ import annotations

import json
import posixpath
import warnings
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from termish import CommandResult

from ._collection import Entry
from .commons import Commons
from .commons_metadata import CONTRIBUTION_NAME as _NAME
from .dependencies import collect
from .managed_fs import _installing
from .protocol import read_files
from .services import (
    BINDINGS_FILE,
    Offer,
    ServiceBinding,
    ServiceClients,
    capture_bindings,
    check_offer,
    current_sources,
    encode_bindings,
    handler_path,
)
from .wsverb import abspath

if TYPE_CHECKING:
    from .workspace import Workspace

_CALL = "ws-service call NAME METHOD /api/PATH[?QUERY] [--json JSON|@file]"
_HELP = """ws-service ls [--json | --jsonl] lists local bindings, effective routes and available additions.
ws-service use NAME [--as LOCAL] binds a Commons display name to a local name.
ws-service refresh LOCAL adopts the current routes from the same source.
ws-service remove LOCAL removes just that binding, even offline.
ws-service check NAME checks your own shared/NAME against app/api/."""
_REFRESH = "Service offer changed or unavailable. Refresh Commons discovery."


def _current(
    view: Commons,
    caller: str,
    sources: set[str],
    captured: Entry | None = None,
    *,
    stale_message: str = _REFRESH,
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
                    raise ValueError(stale_message)
            offers[row.source] = check_offer(row.files.fs, view._root, name)
    return offers


def _listing(
    bindings: dict[str, ServiceBinding], offers: dict[str, Offer], output: str
) -> str:
    rows = []
    for local, binding in sorted(bindings.items()):
        offer = offers.get(binding.source)
        offered = offer.routes if offer and not offer.errors else ()
        effective = [r for r in binding.routes if r in offered]
        additions = [r for r in offered if r not in binding.routes]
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
                additions=additions,
                status=status,
            )
        )
    if output == "--json":
        return json.dumps(rows)
    if output == "--jsonl":
        return "\n".join(map(json.dumps, rows))
    return "\n".join(
        f"{r['local']} {r['source']} {r['status']} {', '.join(r['effective']) or '-'}"
        + (
            f" | available: {', '.join(r['additions'])} (ws-service refresh {r['local']})"
            if r["additions"]
            else ""
        )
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
    report = collect(view, source=source, filename=BINDINGS_FILE)
    incomplete = report.incomplete
    found = [
        dict(
            kind=edge.consumer_kind,
            id=edge.consumer,
            local=edge.local,
            source=source,
            routes=edge.routes,
        )
        for edge in report
    ]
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
    token = _installing.set(ws._managed_fs["/commons"])
    try:
        if bindings:
            fs.write_many({path: encode_bindings(bindings)})
        else:
            fs.remove_many([path])
    finally:
        _installing.reset(token)


def _binding(
    view: Commons,
    caller: str,
    name: str,
    existing: ServiceBinding | None = None,
    local: str = "",
) -> ServiceBinding:
    row = view._collection.rows.get(name)
    if row is None or "service.toml" not in row.files:
        raise ValueError(
            "Unknown Commons service. Use the display name from ws-commons search. "
            "Local aliases apply to bound Python calls."
        )
    same_source = existing is not None and existing.source == row.source
    hint = f"Review ws-service ls, then run ws-service refresh {local}."
    current = _current(
        view,
        caller,
        {row.source},
        row,
        stale_message=f"{_REFRESH} {hint}" if same_source else _REFRESH,
    )
    offer = current.get(row.source)
    if not offer:
        raise ValueError(_REFRESH)
    if offer.errors:
        raise ValueError("Invalid service. " + "\n".join(offer.errors))
    binding = ServiceBinding(row.source, offer.routes)
    if same_source and binding != existing:
        raise ValueError(f"Bound routes changed. {hint}")
    return binding


def _body(ws: Workspace, fs: Any, value: str) -> Any:
    limit = 1 << 20
    if value.startswith("@"):
        path = abspath(fs.getcwd(), value[1:])
        if value in ("@", "@-") or not path.startswith(ws.root.rstrip("/") + "/"):
            raise ValueError("--json @file requires a workspace file")
        try:
            raw = ws.files.read(path, size=limit + 1)
        except (OSError, ValueError):
            raise ValueError("Cannot read --json file") from None
    else:
        raw = value.encode()
    if len(raw) > limit:
        raise ValueError("--json exceeds 1 MiB")
    try:
        return json.loads(raw.decode())
    except (ValueError, RecursionError):
        raise ValueError("Invalid --json body") from None


def _usage(ws: Workspace, factory: ServiceClients) -> str:
    test = factory.test_environment(ws)
    return _CALL + (f" [--env {test}]" if test else "")


def _call(ws: Workspace, fs: Any, view: Commons, caller: str, args: list[str]) -> str:
    factory = ws._settings.python._services_factory
    if not isinstance(factory, ServiceClients):
        raise ValueError("Service calls require with_services enabled")
    usage = _usage(ws, factory)
    if args in (["call", "--help"], ["call", "help"]):
        return (
            usage + "\nUse the Commons display name from ws-commons search. "
            "Calls default to live and create no binding. "
            "Check ABOUT.md before writes. GET takes a query string. "
            "POST, PUT, PATCH and DELETE also accept --json. "
            "HTTP errors report the status on stderr and exit nonzero."
        )
    if len(args) < 4 or len(args) % 2:
        raise ValueError(usage)
    _, name, method, path, *flags = args
    options = dict(zip(flags[::2], flags[1::2]))
    if len(options) * 2 != len(flags) or options.keys() - {"--env", "--json"}:
        raise ValueError(usage)
    method = method.upper()
    if method == "GET" and "--json" in options:
        raise ValueError("GET takes a query string, not --json")
    body = _body(ws, fs, options["--json"]) if "--json" in options else None
    binding = _binding(view, caller, name)
    try:
        value = factory.call_once(
            ws, binding, method, path, body, options.get("--env", "live")
        )
    except (RuntimeError, LookupError) as exc:
        raise ValueError(str(exc)) from None
    return json.dumps(value)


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

    def help_text() -> str:
        text = _HELP
        if consumers:
            text += "\nws-service consumers NAME [--json | --jsonl] lists visible bindings to your shared/NAME."
        factory = ws._settings.python._services_factory
        if isinstance(factory, ServiceClients):
            text += (
                f"\n{_usage(ws, factory)} uses a Commons display name once (default live), printing JSON."
                "\nIn Python use the bound local name with from host import services and "
                'services.get("LOCAL", "/api/events"). Catch services.ServiceError for HTTP status via exc.status.'
            )
        return text

    def execute(fs: Any, args: list[str]) -> str:
        if args in ([], ["help"], ["--help"]):
            return help_text()
        if len(args) == 2 and args[0] == "check" and _NAME.fullmatch(args[1]):
            return _check(ws, fs, args[1])
        if args[0] == "call":
            return _call(ws, fs, view, caller, args)
        bindings = capture_bindings(ws, fs=fs)
        match args:
            case ["ls"] | ["ls", "--json" | "--jsonl"]:
                sources = {b.source for b in bindings.values()}
                offers = _current(view, caller, sources)
                return _listing(bindings, offers, args[-1])
            case ["remove" | "refresh", local]:
                if local not in bindings:
                    raise ValueError(
                        "Unknown local binding. Try ws-service ls or ws-commons search."
                    )
                if args[0] == "refresh":
                    old = bindings[local]
                    offer = _current(view, caller, {old.source}).get(old.source)
                    if not offer:
                        raise ValueError(f"Service unavailable for {local}")
                    if offer.errors:
                        raise ValueError("Invalid service. " + "\n".join(offer.errors))
                    if offer.routes == old.routes:
                        return f"{local} is up to date"
                    diff = [f"+ {r}" for r in offer.routes if r not in old.routes]
                    diff.extend(f"- {r}" for r in old.routes if r not in offer.routes)
                    bindings[local] = ServiceBinding(old.source, offer.routes)
                    _save(ws, fs, path, bindings)
                    return "\n".join([f"Refreshed {local} from {old.source}", *diff])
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
        existing = bindings.get(local)
        binding = _binding(view, caller, name, existing, local)
        if existing is not None:
            if existing != binding:
                raise ValueError(
                    f"Local name in use. To rebind, run ws-service remove {local} && "
                    f"ws-service use {name} --as {local}"
                )
        else:
            bindings[local] = binding
            _save(ws, fs, path, bindings)
        return f"Bound {local} to {binding.source}: {', '.join(binding.routes)}"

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
