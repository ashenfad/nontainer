"""Declared, direct dependencies between visible sessions."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Literal

from termish import CommandResult

from .commons_metadata import CONTRIBUTION_NAME
from .protocol import SESSION_ID_RE
from .services import BINDINGS_FILE, read_bindings

if TYPE_CHECKING:
    from .commons import Commons

LIBRARIES = "ws-libs.toml"


@dataclass(frozen=True)
class Dependency:
    """One committed declaration. A pin and a binding may share a local name."""

    consumer: str
    kind: Literal["library", "service"]
    local: str
    source: str
    revision: str | None = None
    version: str | None = None
    routes: tuple[str, ...] = ()
    consumer_kind: Literal["session"] = "session"


@dataclass(frozen=True)
class Dependencies:
    """Visible declarations and whether any selected manifest could not be read."""

    edges: tuple[Dependency, ...]
    incomplete: bool

    def __iter__(self) -> Iterator[Dependency]:
        return iter(self.edges)


def _decode(session: str, filename: str, data: bytes) -> Iterator[Dependency]:
    from .wslib import _pins

    if filename == LIBRARIES:
        for local, pin in sorted(_pins(data).items()):
            owner, _, name = pin["source"].partition(":shared/")
            if not SESSION_ID_RE.fullmatch(owner) or not CONTRIBUTION_NAME.fullmatch(
                name
            ):
                raise ValueError("Invalid library source")
            yield Dependency(
                session,
                "library",
                local,
                pin["source"],
                pin["revision"],
                pin.get("version"),
            )
    else:
        for local, binding in sorted(read_bindings(data).items()):
            yield Dependency(
                session, "service", local, binding.source, routes=binding.routes
            )


def collect(
    view: Commons,
    *,
    consumer: str | None = None,
    source: str | None = None,
    provider: str | None = None,
    filename: str | None = None,
) -> Dependencies:
    """Restrict identities before reading any committed files."""
    if view._collection.closed:
        raise ValueError("Closed commons view")
    me = view._viewer
    if source is not None:
        owner = source.partition(":")[0]
        if provider is not None and owner != provider:
            return Dependencies((), False)
        provider = owner
    if provider is not None and provider == consumer:
        return Dependencies((), False)
    # Separate callbacks could join two endpoints that were never
    # visible to the viewer at the same time.
    audiences = view._audiences()
    providers = audiences["contributions"] | {me}
    if provider is not None:
        providers &= {provider}
    if not providers:
        return Dependencies((), False)
    consumers = audiences["consumers"] | {me}
    if consumer is not None:
        consumers &= {consumer}
    if provider is not None:
        consumers.discard(provider)
    files = (filename,) if filename else (LIBRARIES, BINDINGS_FILE)
    edges = []
    incomplete = False
    for sid, path, data in view._manifests(consumers, files):
        if data is None:
            incomplete = True
            continue
        try:
            decoded = list(_decode(sid, path, data))
        except (ValueError, RecursionError):
            incomplete = True
            continue
        for edge in decoded:
            owner = edge.source.partition(":")[0]
            if (
                owner in providers
                and owner != sid
                and (source is None or source == edge.source)
            ):
                edges.append(edge)
    return Dependencies(tuple(edges), incomplete)


def show(
    view: Commons, ctx: Any, *, incoming: bool, output: str | None
) -> CommandResult | None:
    report = (
        view.dependencies(provider=view._viewer)
        if incoming
        else view.dependencies(consumer=view._viewer)
    )
    if output == "--json":
        ctx.stdout.write(json.dumps([asdict(edge) for edge in report]) + "\n")
    else:
        for edge in report:
            if output:
                line = json.dumps(asdict(edge))
            else:
                detail = edge.revision[:12] if edge.revision else ", ".join(edge.routes)
                line = f"{edge.consumer} {edge.kind} {edge.local} -> {edge.source} {detail}"
            ctx.stdout.write(line + "\n")
    if report.incomplete:
        return CommandResult(
            exit_code=1,
            stderr="Incomplete results. Could not read some dependency manifests.\n",
        )
    return None
