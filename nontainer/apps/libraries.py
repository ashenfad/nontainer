"""Opt-in browser exports. Only the local workspace owns the bytes we serve."""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from ..commons_metadata import CONTRIBUTION_NAME as _NAME
from ..commons_metadata import RESERVED_BROWSER_NAMES as _RESERVED
from .contract import HttpError, WireResponse

if TYPE_CHECKING:
    from ..workspace import Workspace

# The public subset deliberately excludes HTML, backend code, source maps and
# hidden files. Keep publication and dispatch on exactly the same predicate.
_ASSET = re.compile(
    r"(?:[\w-][\w.-]*/)*[\w-][\w.-]*\.(?:js|mjs|css|json|png|jpg|jpeg|webp|gif|woff2?)",
    re.ASCII,
)


@dataclass(frozen=True)
class BrowserLibraries:
    """Enable the _libs/ projection. Host imports are app-relative static assets.

    sucrase is an optional trusted ESM bundle exporting transform(). It is
    used only for author-side builds. Serving and installation need no compiler.
    """

    imports: Mapping[str, str] = field(default_factory=dict)
    sucrase: Path | None = None

    def __post_init__(self):
        for name, path in self.imports.items():
            if (
                not name
                or name in _RESERVED
                or not path.startswith("./")
                or not _ASSET.fullmatch(path[2:])
            ):
                raise ValueError(f"Invalid host import {name!r} -> {path!r}")
        object.__setattr__(self, "imports", MappingProxyType(dict(self.imports)))

    def reserved(self, name: str) -> bool:
        return name in self.imports or name in _RESERVED


def _local(ws: Workspace, path: str, *, listing: bool = False) -> bool:
    if any(
        posixpath.commonpath([path, point]) == point
        or (not listing and point.startswith(path + "/"))
        for point in ws.mount_points
    ):
        return False
    try:
        return ws.files.fs.realpath(path) == path
    except FileNotFoundError:
        # A sparse view refuses to resolve hidden roots and link targets.
        return False


def _roots(ws: Workspace, config: BrowserLibraries) -> dict[str, str]:
    """List entry points only. Never walk the Commons mount or read JS here."""
    fs = ws.files.fs
    found = {}
    for directory in ("shared", "vendor"):
        root = posixpath.join(ws.root, directory)
        if not _local(ws, root, listing=True) or not fs.isdir(root):
            continue
        for name in sorted(fs.list(root)):
            if not _NAME.fullmatch(name) or config.reserved(name):
                continue
            dist = f"{root}/{name}/dist"
            entry = dist + "/index.js"
            if _local(ws, dist) and _local(ws, entry) and fs.isfile(entry):
                found.setdefault(name, dist)
    return found


def import_map(ws: Workspace, config: BrowserLibraries) -> dict[str, str]:
    return dict(config.imports) | {
        name: f"./_libs/{name}/index.js" for name in _roots(ws, config)
    }


def bootstrap(ws: Workspace, config: BrowserLibraries) -> WireResponse:
    encoded = json.dumps({"imports": import_map(ws, config)})
    code = f"""(() => {{
  if (document.querySelector('script[type="importmap"]'))
    throw Error("Load _libs/imports.js before modules and remove the existing import map");
  const map = document.createElement("script");
  map.type = "importmap";
  map.textContent = {json.dumps(encoded)};
  document.head.appendChild(map);
}})();"""
    return WireResponse(
        200, code.encode(), "text/javascript", {"cache-control": "no-store"}
    )


def module_path(ws: Workspace, config: BrowserLibraries, rel: str) -> str:
    name, _, filename = rel.removeprefix("_libs/").partition("/")
    if (
        _NAME.fullmatch(name)
        and _ASSET.fullmatch(filename)
        and not config.reserved(name)
    ):
        fs = ws.files.fs
        for base in ("shared", "vendor"):
            dist = posixpath.join(ws.root, base, name, "dist")
            entry = dist + "/index.js"
            if not _local(ws, dist) or not _local(ws, entry) or not fs.isfile(entry):
                continue
            path = f"{dist}/{filename}"
            if _local(ws, path) and fs.isfile(path):
                return path
            break  # Never mix a local package and its shadowed vendor copy.
    raise HttpError(
        404, f"Unknown browser export {rel}. Check ws-lib ls and dist/index.js."
    )


def browser_paths(ws: Workspace, config: BrowserLibraries) -> tuple[str, ...]:
    """Store.publish paths for an app and the public part of every browser package."""
    paths = ["app/"]
    for dist in _roots(ws, config).values():
        for rel in sorted(ws.files.fs.list(dist, recursive=True)):
            if _ASSET.fullmatch(rel):
                path = f"{dist}/{rel}"
                if _local(ws, path) and ws.files.fs.isfile(path):
                    paths.append(posixpath.relpath(path, ws.root))
    return tuple(paths)


def build(ws: Workspace, fs, name: str, runtime) -> str:
    """Transform a single author entry in a fresh, offline browser context.

    The app never loads. Only trusted compiler code runs. The input is fetched
    as text and the output returns as a string, never as executable markup.
    """

    from .driver import DriveSpec, pick_driver

    config = runtime.config.browser_libraries if runtime else None
    if not config or not config.sucrase:
        raise ValueError("No compiler configured. Write plain ESM in dist/index.js.")
    root = posixpath.join(ws.root, "shared", name)
    if not _local(ws, root):
        raise ValueError("Build requires a local, unmounted contribution")
    entries = [
        f"src/index.{ext}"
        for ext in ("tsx", "jsx", "ts")
        if fs.isfile(f"{root}/src/index.{ext}")
    ]
    if len(entries) != 1:
        raise ValueError(f"Use one {root}/src/index.tsx, index.jsx or index.ts")
    entry = entries[0]
    src = f"{root}/{entry}"
    dest = f"{root}/dist/index.js"
    if not _local(ws, src) or not _local(ws, dest):
        raise ValueError("Cannot build through a link or mount")
    if fs.stat(src).size > 512_000:
        raise ValueError("Source exceeds 512 KB")
    if fs.exists(dest):
        if not fs.isfile(dest) or fs.stat(dest).size > 2_000_000:
            raise ValueError("Refusing to replace existing dist/index.js")
        header, _, body = fs.read(dest).partition(b"\n")
        if header != _header(body):
            raise ValueError(
                "Refusing to overwrite hand-edited dist/index.js. Move it first."
            )
    source = fs.read(src)
    source.decode("utf-8")
    transforms = {"tsx": ["typescript", "jsx"], "jsx": ["jsx"], "ts": ["typescript"]}[
        entry.split(".")[-1]
    ]
    opts = json.dumps(
        dict(
            transforms=transforms,
            jsxRuntime="automatic",
            production=True,
            filePath=entry,
        )
    )
    files = {
        "/": WireResponse(200, b"<!doctype html><title>Build</title>", "text/html"),
        "/compiler.js": WireResponse(
            200, config.sucrase.read_bytes(), "text/javascript"
        ),
        "/input": WireResponse(200, source, "text/plain; charset=utf-8"),
    }
    action = f"""(async () => {{
        const {{transform}} = await import('./compiler.js');
        const text = await (await fetch('./input')).text();
        const {{code}} = transform(text, {opts});
        if (code.length > 1900000) throw Error("Generated module too large");
        return code;
    }})()"""
    spec = DriveSpec(
        serve=lambda method, url, body, headers: files.get(
            url, WireResponse(404, b"", "text/plain")
        ),
        base_url="https://build.invalid/apps/compile/",
        csp="default-src 'none'; script-src 'self'; connect-src 'self'",
        actions=({"eval": action},),
        eval_timeout_ms=5000,
        run_timeout_ms=12000,
        settle_cap_ms=0,
    )
    try:
        report = pick_driver(runtime.config, ws).run(spec)
    except Exception as exc:
        raise ValueError(f"Compiler unavailable: {exc}") from exc
    result = report.actions[0] if report.actions else None
    if not result or not result.ok or not isinstance(result.value, str):
        detail = (
            report.load_error
            or (result.error if result else None)
            or "transform failed"
        )
        raise ValueError(f"{entry}: {detail}")
    body = result.value.encode()
    output = _header(body) + b"\n" + body
    if len(output) > 2_000_000:
        raise ValueError("Generated module exceeds 2 MB")
    fs.write_many({dest: output})
    return f"Built {dest} from {entry}. No bundling or type checking."


def _header(body: bytes) -> bytes:
    import hashlib

    return b"// ws-lib build " + hashlib.sha256(body).hexdigest().encode()
