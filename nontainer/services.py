"""Static service offers and bindings. Neither document grants access."""

from __future__ import annotations

import ast
import json
import posixpath
import re
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .commons_metadata import CONTRIBUTION_NAME
from .protocol import SESSION_ID_RE

if TYPE_CHECKING:
    from ._collection import Entry
    from .commons import Commons
    from .environments import EnvironmentContext
    from .workspace import PythonConfig, Workspace

BINDINGS_FILE = "ws-services.toml"
_MAX_BINDINGS = 1024 * 1024
_MAX_DECLARATION = 64 * 1024
_MAX_HANDLER = 256 * 1024
_MAX_ROUTES = 128
_ROUTE = re.compile(r"(GET|POST|PUT|DELETE|PATCH) /api/[A-Za-z0-9][A-Za-z0-9_-]*")


@dataclass(frozen=True)
class ServiceBinding:
    source: str
    routes: tuple[str, ...]


@dataclass(frozen=True)
class ServiceClients:
    """Host callbacks for normal Python sessions and single terminal requests.

    Keep both on the same factory so selecting or dropping the root client
    always applies to both. Child providers never receive this factory.
    """

    build: Callable[[EnvironmentContext, Workspace], Any]
    test_environment: Callable[[Workspace], str | None]
    call_once: Callable[[Workspace, ServiceBinding, str, str, Any, str], Any]

    def __call__(self, ctx: EnvironmentContext, ws: Workspace) -> Any:
        return self.build(ctx, ws)


@dataclass(frozen=True)
class Offer:
    routes: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()


def _routes(raw: Any, errors: list[str]) -> tuple[str, ...]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= _MAX_ROUTES:
        errors.append(f"Expected 1 to {_MAX_ROUTES} routes")
        return ()
    found = set()
    for i, route in enumerate(raw):
        if not isinstance(route, str) or not _ROUTE.fullmatch(route):
            detail = f" {route[:120]!r}" if isinstance(route, str) else ""
            errors.append(
                f"routes[{i}]{detail}: expected METHOD /api/NAME "
                "(GET, POST, PUT, DELETE or PATCH)"
            )
        elif route in found:
            errors.append(f"Duplicate route {route}")
        else:
            found.add(route)
    return tuple(sorted(found))


def handler_path(root: str, route: str) -> str:
    return posixpath.join(root, "app/api", route.partition(" /api/")[2] + ".py")


def check_offer(fs: Any, root: str, name: str) -> Offer:
    """Check all exact routes against one working tree or committed snapshot."""
    if not CONTRIBUTION_NAME.fullmatch(name):
        raise ValueError("Invalid contribution name")
    try:
        raw = fs.read(posixpath.join(root, "shared", name, "service.toml"))
    except OSError:
        return Offer(errors=("Missing service.toml",))
    if len(raw) > _MAX_DECLARATION:
        return Offer(errors=("service.toml exceeds 64 KiB",))
    try:
        doc = tomllib.loads(raw.decode())
    except (ValueError, RecursionError):
        return Offer(errors=("Invalid TOML in service.toml",))

    errors: list[str] = []
    service = doc.get("service")
    if not isinstance(service, dict):
        return Offer(errors=("Expected [service] with routes in service.toml",))
    if set(doc) != {"service"} or set(service) != {"routes"}:
        errors.append("Only [service] with routes is supported in service.toml")
    routes = _routes(service.get("routes"), errors)
    for route in routes:
        try:
            body = fs.read(handler_path(root, route))
        except OSError:
            errors.append(f"{route}: missing handler module")
            continue
        if len(body) > _MAX_HANDLER:
            errors.append(f"{route}: handler exceeds 256 KiB")
            continue
        try:
            source = body.decode()
            tree = ast.parse(source)
            # ast.parse alone accepts e.g. a return at module scope.
            compile(tree, "<service>", "exec", dont_inherit=True)
        except (SyntaxError, ValueError, RecursionError):
            errors.append(f"{route}: invalid Python module")
            continue
        verb = route.partition(" ")[0].lower()
        if not re.search(rf"^[ \t]*def[ \t]+{verb}[ \t]*\(", source, re.M) or not any(
            isinstance(fn, ast.FunctionDef) and fn.name == verb for fn in tree.body
        ):
            errors.append(f"{route}: missing top-level def {verb}")
    return Offer(routes, tuple(errors))


def read_bindings(data: bytes) -> dict[str, ServiceBinding]:
    """Revalidate the whole document, including after a checkout or merge."""
    if len(data) > _MAX_BINDINGS:
        raise ValueError(f"{BINDINGS_FILE} exceeds 1 MiB")
    try:
        doc = tomllib.loads(data.decode())
    except (ValueError, RecursionError):
        raise ValueError(f"Invalid TOML in {BINDINGS_FILE}") from None
    if (
        set(doc) != {"format", "services"}
        or type(doc["format"]) is not int
        or doc["format"] != 1
        or not isinstance(doc["services"], dict)
    ):
        raise ValueError(f"Invalid format in {BINDINGS_FILE}")
    bindings = {}
    for name, entry in doc["services"].items():
        if (
            not CONTRIBUTION_NAME.fullmatch(name)
            or not isinstance(entry, dict)
            or set(entry) != {"source", "routes"}
            or not isinstance(entry["source"], str)
        ):
            raise ValueError(f"Invalid binding in {BINDINGS_FILE}")
        source = entry["source"]
        session, _, original = source.partition(":shared/")
        if not SESSION_ID_RE.fullmatch(session) or not CONTRIBUTION_NAME.fullmatch(
            original
        ):
            raise ValueError(f"Invalid source in {BINDINGS_FILE}")
        errors: list[str] = []
        routes = _routes(entry["routes"], errors)
        if errors:
            raise ValueError(f"Invalid {BINDINGS_FILE}: {errors[0]}")
        bindings[name] = ServiceBinding(source, routes)
    return bindings


def encode_bindings(bindings: dict[str, ServiceBinding]) -> bytes:
    lines = ["format = 1\n"]
    if not bindings:
        lines.append("[services]\n")
    for local, binding in sorted(bindings.items()):
        lines.append(f"\n[services.{json.dumps(local)}]\n")
        lines.append(f"source = {json.dumps(binding.source)}\n")
        lines.append(f"routes = {json.dumps(binding.routes)}\n")
    data = "".join(lines).encode()
    if len(data) > _MAX_BINDINGS:
        raise ValueError(f"{BINDINGS_FILE} would exceed 1 MiB")
    return data


@dataclass(frozen=True)
class ServiceTarget:
    """One retained provider revision, including its own onward bindings."""

    session: str
    commit: str
    bindings: dict[str, ServiceBinding]


def _load(fs: Any, path: str) -> dict[str, ServiceBinding]:
    try:
        return read_bindings(fs.read(path))
    except FileNotFoundError:
        return {}


def capture_bindings(ws: Workspace, *, fs: Any = None) -> dict[str, ServiceBinding]:
    """Capture the working file under the calling execution's workspace lock.

    A synchronous worker callback must not try to acquire that lock again.
    Never retain a capture across executions, checkouts, or binding edits.
    """
    path = posixpath.join(ws.root, BINDINGS_FILE)
    for point in ws.mount_points:
        if posixpath.commonpath([path, point]) in (path, point):
            raise ValueError(f"{BINDINGS_FILE} overlaps mount {point}")
    try:
        return _load(ws.files.fs if fs is None else fs, path)
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"Conflicting or malformed {BINDINGS_FILE}. Contents preserved. {exc}"
        ) from None


@contextmanager
def current_sources(
    view: Commons, sources: set[str], caller: str
) -> Iterator[dict[str, Entry]]:
    """Look up durable sources against live visibility and pin their current heads."""
    with view._collection.lookup(sources, exclude={caller}) as entries:
        yield {
            source: row
            for source, row in entries.items()
            if "service.toml" in row.files
        }


@contextmanager
def resolve_binding(
    view: Commons, binding: ServiceBinding, route: str
) -> Iterator[ServiceTarget]:
    """Use the immediate caller's view. Hold until the frozen worker closes.

    Only dispatch the returned session@commit. A stale alias or captured
    Commons mount alone cannot keep a hidden service available.
    """
    if route not in binding.routes:
        raise PermissionError("Unbound service route")
    with current_sources(view, {binding.source}, view._viewer) as rows:
        row = rows.get(binding.source)
        if row is None:
            raise PermissionError("Service unavailable")
        fs = row.files.fs
        offer = check_offer(fs, view._root, posixpath.basename(row.path))
        if offer.errors or route not in offer.routes:
            raise PermissionError("Service route unavailable")
        bindings = _load(fs, posixpath.join(view._root, BINDINGS_FILE))
        yield ServiceTarget(row.session, row.commit, bindings)


def open_service_workspace(
    view: Commons, session: str, commit: str, python: PythonConfig
) -> Workspace:
    """Open a provider at the retained revision under its Commons tree root."""
    return view._store.resolve(
        f"{session}@{commit}", root=view._root, python=python, cache=False
    )
