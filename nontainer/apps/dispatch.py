"""AppRuntime: dispatch requests into agent-authored handlers.

One core function, three consumers (the curl builtin, test_app, and
the live router); see docs/apps.md. Handlers execute through the
workspace's EXTENSION SURFACE (``exec_python(view=...)`` / ``lock`` —
no private access), the ``view`` declaring a restricted, budgeted
execution the executor realizes its own way:

- GET → a read-only fs + read-only cache view (a GET that writes
  raises — structural REST);
- mutating verbs → a normal view; when the provider supports staging
  AND had no pending changes, a handler that raises gets its staged
  writes discarded (per-request atomicity). Requests never mint
  commits.

A request's diagnostics (its handler's traceback, what it printed, a
note about the endpoint) go to whoever dispatched it when the request
carries a log of its own (``dispatch(log=...)``: a ``test_app`` run, the
curl builtin), which tells the agent; otherwise to the runtime's
``log_sink``, else the ``nontainer.apps`` logger. Nothing is written to
the workspace.
"""

from __future__ import annotations

import ast
import json
import keyword
import logging
import math
import posixpath
import re
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from ..commons_metadata import BrowserHooks
from ..errors import NotSupportedError
from ..executor import ViewSpec
from ..workspace import Profile, Workspace
from .contract import (
    HANDLER_CONTRACT,
    WIRE_NOT_ACCEPTABLE,
    WIRE_NOTED_RESPONSE,
    WIRE_REFUSED,
    WIRE_RESPONSE,
    Cron,
    HttpError,
    Request,
    WireResponse,
    error_body,
    make_request,
    nt__Encoder,
    size_refusal,
)
from .libraries import BrowserLibraries, bootstrap, build, module_path
from .skill import AppSkill

if TYPE_CHECKING:
    from .testapp import TestAppResult

_logger = logging.getLogger("nontainer.apps")

# Fixed names under the workspace root (ws.root, default /workspace):
# the app tree is <root>/app, handlers <root>/app/api. AppRuntime
# derives the absolute paths.
APP_DIR = "app"
API_DIR = "api"
LOG_DIR = "logs"
SCREENSHOT_DIR = "screenshots"

# Where the authoring loop once wrote for the agent to read back: the
# handler log (tracebacks and prints, which can carry secrets from
# exception messages) and test_app's captures. Nothing writes there
# now, but a session made before may still hold them, so they stay
# unserved, unpublished and out of the agent's git (``ignore``).
AUTHORING_DIRS = (LOG_DIR, SCREENSHOT_DIR)

# Top-level directories of the app tree that static serving refuses, in
# the live preview and in a publication alike: backend source, and the
# authoring artifacts above. The refusal is by directory name, so it
# also covers a publication made before those were left out of one.
UNSERVED_DIRS = (API_DIR, *AUTHORING_DIRS)

# The same, as workspace paths relative to the root, in the spelling
# ``Store.publish(exclude=...)`` takes.
PUBLISH_EXCLUDE = tuple(f"{APP_DIR}/{name}/" for name in AUTHORING_DIRS)


def app_root(ws: Workspace) -> str:
    """The app tree's absolute path in this workspace."""
    base = "" if ws.root == "/" else ws.root
    return f"{base}/{APP_DIR}"


_VERBS = frozenset({"get", "post", "put", "delete", "patch"})


def _query_string(request: Request) -> str:
    """The request's params re-encoded, for log correlation."""
    from urllib.parse import urlencode

    return urlencode(request.params) if request.params else ""


def _error_response(status: int, message: str, **extra: str) -> WireResponse:
    """An error response in the one shape every error takes, whether
    dispatch or a handler's ``HttpError`` raised it: a JSON body (see
    :func:`~nontainer.apps.contract.error_body`)."""
    return WireResponse(int(status), error_body(message, **extra), "application/json")


def _refused_write(error: str) -> bool:
    """Whether a handler's error is a write its read-only view refused.
    Each executor phrases the refusal its own way, but every one is a
    ``PermissionError`` saying "read-only"."""
    return "PermissionError" in error and "read-only" in error.lower()


_STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".ico": "image/x-icon",
    # Media an app plays. The browser sniffs most of these whatever the
    # type says, but a named type is what a reader of the response, and
    # a strict client, goes by.
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".pdf": "application/pdf",
    ".csv": "text/csv; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    # Vendored bundles bring these. A font survives the octet-stream
    # fallback; wasm does NOT — WebAssembly.instantiateStreaming refuses
    # anything but application/wasm, so a library with a wasm core would
    # fail with nothing in the log to explain it.
    ".wasm": "application/wasm",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".map": "application/json",
}


def _unserved_top(rel: str) -> str | None:
    """The entry of ``UNSERVED_DIRS`` that a canonical path relative to
    the app root sits in (or names), else ``None``.

    Compared without case: a workspace over a case-insensitive host
    filesystem opens ``LOGS/api.log`` as ``logs/api.log``, so an
    exact-case check would refuse one spelling and serve the other."""
    top = rel.split("/", 1)[0].casefold()
    for name in UNSERVED_DIRS:
        if top == name.casefold():
            return name
    return None


#: A ``static_assets`` source: a host directory, or files in memory.
AssetSource = str | Path | Mapping[str, bytes]


def _frozen_assets(
    static_assets: Mapping[str, AssetSource],
) -> Mapping[str, AssetSource]:
    """``static_assets`` as a config keeps it: a read-only copy, with
    each in-memory source checked and copied too, so bytes the caller
    changes afterwards are not what a later runtime serves."""
    return MappingProxyType(
        {
            prefix: (
                _frozen_files(prefix, source) if isinstance(source, Mapping) else source
            )
            for prefix, source in static_assets.items()
        }
    )


def _frozen_files(prefix: Any, files: Mapping[Any, Any]) -> Mapping[str, bytes]:
    """An in-memory source, checked and copied. Its paths follow the
    rules a directory's files do: relative, with no ``.``, ``..`` or
    empty segments, and no path that is also another's directory,
    since directories are implied by the paths."""
    if not files:
        # It would claim the whole prefix and 404 every request.
        raise ValueError(f"static_assets prefix {prefix!r} has no files")
    out: dict[str, bytes] = {}
    for path, body in files.items():
        if not isinstance(path, str) or any(
            part in (".", "..", "") for part in path.split("/")
        ):
            raise ValueError(
                f"static_assets file under {prefix!r} must be a relative path: {path!r}"
            )
        if not isinstance(body, bytes):
            raise ValueError(
                f"static_assets file {path!r} under {prefix!r} must be bytes, "
                f"not {type(body).__name__} (encode text first)"
            )
        out[path] = body
    for path in out:
        parts = path.split("/")
        for depth in range(1, len(parts)):
            parent = "/".join(parts[:depth])
            if parent in out:
                raise ValueError(
                    f"static_assets file {parent!r} under {prefix!r} is also the "
                    f"directory of {path!r}"
                )
    return MappingProxyType(out)


def _build_assets(static_assets: Mapping[str, AssetSource]) -> dict[str, Any]:
    """URL prefix -> read-only, confined filesystem over a host
    directory, or over files held in memory. A directory reuses the
    composition a read-only ``Mount`` gets (``ReadOnlyFS(IsolatedFS(dir))``)
    — same confinement primitive, a different plane: this one never
    touches the workspace. Files in memory are a ``VirtualFS`` holding
    the config's own bytes, so a runtime copies none of them."""
    if not static_assets:
        return {}
    from monkeyfs import IsolatedFS, ReadOnlyFS, VirtualFS

    out: dict[str, Any] = {}
    spelled: dict[str, Any] = {}
    for raw, source in static_assets.items():
        prefix = str(raw).strip("/")
        if not prefix or any(p in (".", "..", "") for p in prefix.split("/")):
            raise ValueError(f"static_assets prefix must be a relative path: {raw!r}")
        if prefix in spelled:
            # `vendor` and `vendor/` are one prefix, and the later
            # source would silently replace the earlier.
            raise ValueError(
                f"static_assets prefixes {spelled[prefix]!r} and {raw!r} are the "
                f"same prefix, {prefix!r}"
            )
        spelled[prefix] = raw
        top = _unserved_top(prefix)
        if top == API_DIR:
            # /api/ routes to handlers before static ever runs, so an
            # asset there would be silently unreachable.
            raise ValueError(
                f"static_assets prefix {raw!r} is unreachable: /api/ routes to handlers"
            )
        if top is not None:
            # Static serving refuses these directories before it looks
            # for an asset, so an asset there would never be served.
            raise ValueError(
                f"static_assets prefix {raw!r} is unreachable: {top}/ holds the "
                "app's authoring artifacts, which are never served"
            )
        if isinstance(source, Mapping):
            files = VirtualFS({})
            # checked when the config was built (`_frozen_files`)
            for path, body in source.items():
                files.write(path, body)
            out[prefix] = ReadOnlyFS(files)
            continue
        real = Path(source).expanduser().resolve()
        if not real.is_dir():
            raise ValueError(f"static_assets source is not a directory: {real}")
        out[prefix] = ReadOnlyFS(IsolatedFS(str(real)))
    return out


# One range: ASCII digits only (``str.isdigit`` also takes digits
# ``int`` refuses), and no more of them than any file size needs, so a
# position thousands of digits long is not converted at all.
_RANGE_SPEC = re.compile(r"([0-9]{0,18})-([0-9]{0,18})")


def _byte_range(request: Request, size: int) -> tuple[int, int] | str | None:
    """The single byte range ``request`` asks of a ``size``-byte file, as
    ``(first, last)`` inclusive; ``"unsatisfiable"`` for one that lies
    outside it; ``None`` to answer with the whole file.

    The whole file answers a request with no ``Range``, one in a form
    this does not take (several ranges, another unit, bad syntax: a
    server may ignore a Range it does not support), and one carrying
    ``If-Range``: these responses carry no validator, so a client's
    condition cannot be confirmed, and the spec's answer to that is the
    whole representation.
    """
    headers = {str(k).lower(): str(v) for k, v in (request.headers or {}).items()}
    spec = headers.get("range", "").strip()
    if not spec or "if-range" in headers:
        return None
    unit, _, ranges = spec.partition("=")
    if unit.strip().lower() != "bytes" or "," in ranges:
        return None
    m = _RANGE_SPEC.fullmatch(ranges.strip())
    if m is None or m.group(1) == m.group(2) == "":
        return None
    first_s, last_s = m.groups()
    if first_s == "":  # a suffix: the last N bytes
        n = int(last_s)
        if n == 0 or size == 0:
            return "unsatisfiable"
        return max(0, size - n), size - 1
    first = int(first_s)
    if last_s and int(last_s) < first:
        return None  # malformed: ignored, as a Range a server does not take
    if first >= size:
        return "unsatisfiable"
    last = int(last_s) if last_s else size - 1
    return first, min(last, size - 1)


def _static_file(fs: Any, path: str, request: Request) -> WireResponse:
    """A static file, whole or the byte range the request asks for.

    Ranges are what let a media element seek. Without them a browser
    can only seek within what it already holds, and an audio or video
    clip that a player starts part-way through (a scrubbed video) plays
    from its beginning instead, or not at all. Only the asked-for bytes
    are read.
    """
    content_type = _content_type(path)
    size = fs.getsize(path)
    wanted = _byte_range(request, size)
    if wanted == "unsatisfiable":
        return WireResponse(
            416,
            b"",
            content_type,
            {"content-range": f"bytes */{size}", "accept-ranges": "bytes"},
        )
    if wanted is None:
        return WireResponse(
            200, fs.read(path), content_type, {"accept-ranges": "bytes"}
        )
    first, last = wanted
    return WireResponse(
        206,
        fs.read(path, first, last - first + 1),
        content_type,
        {"content-range": f"bytes {first}-{last}/{size}", "accept-ranges": "bytes"},
    )


def _full_size(resp: WireResponse) -> int:
    """The size of the whole file behind a static response: a range
    answers with part of it, and the caps judge the file, not the
    part, so a file too big to serve is not served a piece at a time."""
    total = resp.headers.get("content-range", "").rpartition("/")[2]
    return int(total) if total.isdigit() else len(resp.content)


def _content_type(path: str) -> str:
    """Content type by extension, octet-stream when unknown."""
    name = path.rsplit("/", 1)[-1]
    ext = "." + name.rsplit(".", 1)[-1] if "." in name else ""
    return _STATIC_TYPES.get(ext, "application/octet-stream")


# Trailer appended to handler source. The return is encoded here, in
# the sandbox, into the wire tuple the host reads back (see
# contract.nt__Encoder); an HttpError becomes a response the same way,
# so intentional errors come back structured rather than as tracebacks.
# The return value itself is never bound, so nothing but the tuple is
# left in the namespace for the executor to carry back.
#
# The size limits are literals in the trailer's source rather than
# inputs, so no binding the handler can reach changes them. That keeps
# an honest handler's oversized body from leaving the sandbox; one that
# replaces the encoder is still held to the same limits by the host.
_WIRE = "nt__wire"
_DISCOVERY_TRAILER = """

nt__entries = get()
if not isinstance(nt__entries, list):
    nt__wire = ({refused!r}, "_cron.get() must return a list")
elif len(nt__entries) > {max_entries}:
    nt__wire = ({refused!r}, "_cron.get() exceeded {max_entries} entries")
else:
    nt__wire = nt__Encoder.respond(
        nt__entries,
        text_limit={text_limit!r},
        binary_limit={text_limit!r},
        carry_limit={carry_limit!r},
    )
"""
_TRAILER = """

try:
    nt__wire = nt__Encoder.respond(
        {verb}(nt__req),
        nt__req.headers.get("accept"),
        text_limit={text_limit!r},
        binary_limit={binary_limit!r},
        carry_limit={carry_limit!r},
    )
except HttpError as nt__e:
    nt__wire = nt__Encoder.error(
        nt__e.status,
        nt__e.message,
        text_limit={text_limit!r},
        binary_limit={binary_limit!r},
        carry_limit={carry_limit!r},
    )
"""


def _trailer(
    verb: str,
    text_limit: int | None = None,
    binary_limit: int | None = None,
    carry_limit: int | None = None,
) -> str:
    """The trailer calling ``verb``, with the size limits written in."""
    return _TRAILER.format(
        verb=verb,
        text_limit=None if text_limit is None else int(text_limit),
        binary_limit=None if binary_limit is None else int(binary_limit),
        carry_limit=None if carry_limit is None else int(carry_limit),
    )


class _Refused(Exception):
    """The wire carried a refusal: the handler returned something the
    liberal-return rules reject. The message says what."""


class _Unacceptable(Exception):
    """The wire said the request asked for a format the handler's
    sandbox cannot produce (Arrow without pyarrow). The message says
    what, and how to fix it."""


class _Malformed(Exception):
    """The wire value is not one of the shapes the encoder produces."""


def _read_wire(value: Any) -> tuple[WireResponse, str | None]:
    """The response one handler execution handed back, and the note
    for the handler log a noted response carries (``None`` for a plain
    one).

    The value came out of the sandbox, so nothing about it is trusted:
    each element's EXACT type is checked (a subclass of ``str`` or
    ``dict`` would carry methods of the handler's making into the code
    that reads it), and the status must be one HTTP can carry. Raises
    :class:`_Refused` for the encoder's refusal marker,
    :class:`_Unacceptable` for its not-acceptable marker, and
    :class:`_Malformed` for anything else that is not a response."""
    if type(value) is not tuple or not value or type(value[0]) is not str:
        raise _Malformed(f"expected a wire tuple, got {type(value).__name__}")
    tag = value[0]
    if tag == WIRE_REFUSED:
        if len(value) != 2 or type(value[1]) is not str:
            raise _Malformed("a refusal must be (tag, message: str)")
        raise _Refused(value[1])
    if tag == WIRE_NOT_ACCEPTABLE:
        if len(value) != 2 or type(value[1]) is not str:
            raise _Malformed("a not-acceptable must be (tag, message: str)")
        raise _Unacceptable(value[1])
    note = None
    if tag == WIRE_NOTED_RESPONSE:
        if len(value) != 6:
            raise _Malformed(f"a noted response has 6 elements, got {len(value)}")
        note = value[5]
        if type(note) is not str:
            raise _Malformed("a response's note must be a str")
    elif tag != WIRE_RESPONSE:
        raise _Malformed(f"unknown wire tag {tag[:40]!r}")
    elif len(value) != 5:
        raise _Malformed(f"a response has 5 elements, got {len(value)}")
    _, status, content_type, headers, body = value[:5]
    if type(status) is not int or not 100 <= status <= 599:
        raise _Malformed("status must be an int from 100 to 599")
    if type(content_type) is not str:
        raise _Malformed("content type must be a str")
    if type(headers) is not dict or not all(
        type(k) is str and type(v) is str for k, v in headers.items()
    ):
        raise _Malformed("headers must be a dict of str to str")
    if type(body) is not bytes:
        raise _Malformed("body must be bytes")
    return WireResponse(status, body, content_type, dict(headers)), note


# Where browser SCRIPTS may load from. One declaration drives all four
# surfaces that used to be hand-synced: test_app's request interception,
# the served-HTML CSP script-src, the agent-facing APPS_NOTES sentence,
# and curl's external-URL error message — so what verifies headlessly,
# what serves published, and what the agent is TOLD can never disagree.
DEFAULT_SCRIPT_HOSTS = (
    "esm.sh",
    "unpkg.com",
    "cdn.jsdelivr.net",
    "cdn.plot.ly",
    "cdn.tailwindcss.com",
)


def _is_csp_token(text: str) -> bool:
    """A CSP directive name or source with nothing in it that could
    splice the policy: non-empty, no whitespace, no ``;``."""
    return bool(text) and ";" not in text and not any(c.isspace() for c in text)


def check_bind(
    runtime: "AppRuntime", bind: "Mapping[str, str] | None"
) -> tuple[tuple[str, str], ...]:
    """``bind`` as a run's binding, checked against the host objects
    the session binds: what ``dispatch(bind=)`` — and so test_app and
    ``ws-curl --bind`` — hand a handler in place of what. Nothing is bound unless asked; which
    names to bind, and when, is the embedder's to teach. A name nothing
    binds is refused before anything runs, with the names there are."""
    chosen = bind or {}
    have = set(runtime.workspace.runtime.python_config.host_objects)
    known = ", ".join(sorted(have)) or "nothing"
    out = []
    for name, other in dict(chosen).items():
        for word in (name, other):
            if not isinstance(word, str) or word not in have:
                raise ValueError(
                    f"bind {name!r} -> {other!r}: {word!r} is not a host object "
                    f"this session binds (it binds: {known})"
                )
        if name == other:
            raise ValueError(f"bind {name!r} -> {other!r} binds a name to itself")
        out.append((name, other))
    return tuple(sorted(out))


@dataclass(frozen=True)
class AppsConfig:
    request_timeout: float = 5.0
    # request_timeout is the real per-request guard (same sandbox
    # commit checks both); the tick limit only backstops it and
    # must not fire on an honest handler looping over a big frame.
    request_tick_limit: int = 10_000_000
    max_response_bytes: int = 10_000_000
    """The largest TEXT body a handler may answer with: JSON, ``text/*``,
    XML and JavaScript types (the rule ``ws-curl`` uses to decide what is
    text). Any other body is held to ``max_binary_response_bytes``.

    Enforced where the handler ran, right after its return is encoded,
    so an oversized body never crosses the sandbox boundary; the host
    checks again. Over it, the request answers 500 with a message, also
    in the request's log, that says what to do instead. An executor that can
    carry less back from one execution lowers it (see
    ``Runtime.view_result_limit``). Declared ``static_assets`` are
    exempt; a static file from the workspace is not. Only the embedder
    sets it: nothing in handler code can raise it."""
    script_hosts: tuple[str, ...] = DEFAULT_SCRIPT_HOSTS
    """Hosts browser scripts may load from (test_app enforcement, served
    CSP, and the agent guidance all derive from this one tuple)."""
    apps_primer: str | None = None
    """Embedder guidance APPENDED to the apps notes in the tool
    description — available endpoints, house conventions, anything
    additive. To change what the agent is told about frontend
    libraries, use ``frontend_notes``: that replaces, and appending a
    correction underneath the built-in block leaves the wrong
    instruction both first and more emphatic."""
    static_assets: Mapping[str, AssetSource] = field(default_factory=dict)
    """URL prefix -> host directory of fixed files served WITH the app
    but absent from the workspace: a vendored component library, fonts,
    a charting bundle. ``{"vendor": "/srv/appassets"}`` serves
    ``/srv/appassets/mui.js`` at ``vendor/mui.js``.

    A source may instead be files in memory, relative path -> bytes, for
    an asset the embedder builds rather than ships:
    ``{"vendor/_generated": {"manifest.json": body}}`` serves ``body`` at
    ``vendor/_generated/manifest.json`` with no file on disk. The paths
    follow a directory's rules (relative, no ``.`` or ``..``), and the
    config keeps a copy: different bytes are a new config.

    This is to the browser what ``host_objects`` is to handlers — an
    embedder-supplied capability reached at request time, not workspace
    state. So it is deliberately NOT a :class:`~nontainer.Mount`: the
    agent cannot read, edit, or list these files (it is told as much,
    and ``curl vendor/x.js`` still works for a peek), they never enter
    the versioning plane or a remote executor's guest tree, and a
    published snapshot needs no copy of them.

    They are same-origin, so ``script_hosts`` needs no entry — ``'self'``
    is always allowed by the served CSP. The two exemptions assets get
    from handler rules are deliberate: no response-size cap
    (the embedder chose these bytes; the caps exist to catch runaway
    handler output), and precedence over a workspace file at the same
    path, which is noted in the request's log rather than shadowed
    silently.

    Prefixes may nest (``vendor`` and ``vendor/charts``): a path is
    served from the most specific prefix that covers it, whatever order
    they are declared in, as mount points nest. Two spellings of one
    prefix (``vendor`` and ``vendor/``) are refused.

    Declare it on the ONE config an embedder passes to both
    ``enable_apps`` and ``build_router``: assets missing from the
    serving side are an app that verifies green and 404s published."""
    frontend_notes: str | None = None
    """What libraries the app can use and where they come from —
    the one part of the apps notes that is a statement about SUPPLY,
    which only the embedder knows.

    ``None`` keeps the default block (Preact/htm from esm.sh, plotly
    from jsdelivr — the right answer when nothing is vendored and the
    CDN allowlist is reachable). ``""`` omits it. A string REPLACES it:

        AppsConfig(
            static_assets={"vendor": assets},
            frontend_notes=(
                "Charts: <script src='vendor/plotly.min.js'></script>.\\n"
                "Components: import from 'vendor/preact.mjs'."
            ),
        )

    Replacing matters most for an air-gapped deployment, where the
    default block would tell the agent — emphatically, and by example —
    to fetch from hosts that do not resolve. Import
    ``nontainer.adapters.render.DEFAULT_FRONTEND_NOTES`` to extend the
    default rather than discard it.

    It also carries the default CHOICE — "plain DOM is the most reliable
    choice" is the first line of the built-in block, not template prose —
    so an embedder that vendors a design system is not contradicted by
    the library it embeds. Overriding this therefore replaces the
    recommended APPROACH as well as the library list.

    What stays regardless, because it is about the SHAPE of the code
    rather than which approach to take: relative URLs, and the rule
    against swapping a named import for a ``<script src>`` build or a
    guessed global.

    Declared before ``static_assets`` so the 0.3.3 positional signature
    still binds that one sixth."""
    csp: str | None = None
    """The Content-Security-Policy served HTML carries — and, since
    0.3.5, the one ``test_app`` enforces during verification.

    ``None`` derives it from ``script_hosts`` via ``serve.build_csp``;
    ``""`` disables it; a string is used verbatim.

    The resolved policy is what goes on the wire, unconditionally: a
    handler that returns its own ``Content-Security-Policy`` header has
    it dropped, because contained code choosing its own containment is
    not a policy an embedder configured.

    It lives here rather than only on ``build_router`` because a policy
    declared in one place and verified against another is the divergence
    this config exists to prevent. test_app reproduces the ORIGIN rules
    by intercepting requests, but a CSP also governs BEHAVIOUR — `eval`,
    `new Function`, blob workers, blob module scripts — and none of that
    involves a request to intercept. Sending the real header is the only
    way verification sees those.

    ``build_router(csp=...)`` still wins where an embedder passes it,
    for compatibility; prefer setting it here so both halves agree.

    Setting this AND a non-empty ``csp_extend`` is a configuration
    error: a verbatim policy has nothing to extend."""
    csp_extend: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    """Sources to ADD to individual directives of the DERIVED policy::

        AppsConfig(csp_extend={
            "img-src": ("blob:",),
            "connect-src": ("http://tiles.internal", "wss:"),
        })

    The case this exists for is an intranet deployment where the only
    network path an app has is the browser's: a tile server or API on
    plain ``http://`` is refused by ``connect-src 'self' https:`` and
    ``img-src 'self' https:``, and the alternative — copying the whole
    policy into ``csp`` — silently drops its link to ``script_hosts``
    and ``'wasm-unsafe-eval'``, so anything later added to the derived
    policy is missing from the copy with nothing to say so.

    EXTEND-ONLY, deliberately. Each entry appends its sources to that
    directive of the derived policy (de-duplicated, derived sources
    first, directive names matched case-insensitively), or adds the
    directive when the derived policy has none (``frame-src``,
    ``worker-src``). Removing a source, or making a directive stricter,
    is not expressible here — declare the whole policy in ``csp`` for
    that.

    Extending ``script-src`` is allowed (an embedder may need
    ``'unsafe-eval'``), but ``script_hosts`` remains the declaration for
    script HOSTS: it also drives curl's external-URL message and the
    allowlist sentence the agent reads, neither of which a policy
    string reaches.

    Verification follows the extension either way: test_app reads the
    RESOLVED policy, taking script origins from ``script-src`` and, for
    every other resource, asking whether the policy permits the request
    before aborting it. So an intranet host added to ``img-src`` or
    ``connect-src`` verifies the way it serves rather than being
    aborted as a false red.

    Declared last: see ``frontend_notes``."""
    origin: str = "http://localhost"
    """Canonical base URL of the app, taught to agents as ``$APP_ORIGIN``.

    Fictional — no listener exists — so the port, if any, is decorative
    and any localhost port dispatches by path. The origin form is what
    reads identically on every rung.

    Appended after ``csp_extend`` so the 0.3.3 positional order still
    binds (see ``test_positional_construction_matches_0_3_3``).
    """
    handler_example: str | None = None
    """The example handler the apps notes show — the code an agent
    copies when it writes its first endpoint.

    ``None`` keeps the default block (a ``get`` that reads a file under
    ``app/data/`` and writes nothing). ``""`` omits it. A string REPLACES it::

        AppsConfig(handler_example=(
            "Handlers export verb functions; example "
            "__WS__/app/api/notes.py:\\n\\n"
            "    from host import db\\n\\n"
            "    def get(req):\\n"
            "        return {'notes': db.list()}\\n"
        ))

    ``__WS__`` in it is substituted with the workspace root, as
    elsewhere in the notes, so the path reads the way the agent would
    type it.

    Replacing rather than appending is the point: an embedder whose
    handlers must keep state somewhere else (a database it injects)
    would otherwise have its rule sitting in ``apps_primer`` UNDER an
    example that shows the other store, and the example is what gets
    copied. One declaration, one store.

    What stays regardless, because it is nontainer's own contract: only
    verb functions are routed, the return shapes, ``HttpError``, and the
    read-only filesystem and cache a GET handler runs under.

    Declared last: see ``frontend_notes``."""
    driver: Any = None
    """The :class:`~nontainer.apps.driver.AppDriver` ``test_app`` runs
    through, or ``None`` to let the run choose.

    The choice, in order: this field, then the executor's own
    (``Runtime.app_driver``), then a headless Chromium on the host. An
    embedder sets this to verify somewhere other than the host — the
    invariant a driver keeps is that the dispatcher it serves the page
    from is the dispatcher the publication will use, so the driver that
    matches how an app will be SERVED is the one that can catch what
    would otherwise fail only after publishing.

    Declared last: see ``frontend_notes``."""
    max_binary_response_bytes: int = 32_000_000
    """The largest body of any type ``max_response_bytes`` does not
    cover: images, ``application/octet-stream``, an Arrow stream a
    table return answers with. Enforced the same way.

    Larger than the text cap because a binary body is already compact:
    the same rows as an Arrow stream are a fraction of their size as
    JSON, which is why the text refusal suggests asking for Arrow.

    Declared last: see ``frontend_notes``."""
    readonly_handlers: bool = False
    """Every handler runs against a read-only filesystem and cache,
    whatever its verb, while the app is authored as well as once it is
    published.

    By default only a GET is read-only while authoring, and a POST, PUT,
    PATCH or DELETE handler may write the workspace's files and cache,
    though a published app's handlers can write neither. With this set,
    authoring answers the way serving will: a handler's write raises
    ``PermissionError`` where it happens, the request answers 500, and
    its log says why. It holds wherever a request is dispatched —
    ``ws-curl``, ``test_app``'s page, an embedder's preview, a direct
    ``dispatch`` — on every executor, since each realizes the read-only
    view a GET already gets.

    It concerns the workspace alone. Every verb is still a valid HTTP
    method, and a handler can still call a host object it is granted,
    so a database's write method writes: that is where an app's state
    belongs under this policy, and nothing here makes it read-only or
    transactional. The agent's own tools (``run_python``, the terminal,
    the file tools) write the workspace as before.

    The apps notes say every handler is read-only. Teach where an app's
    state goes instead with ``handler_example``.

    Declared last: see ``frontend_notes``."""
    request_deadline: float | None = None
    """A hard limit on each handler call, in seconds: past it the request
    answers 504, whatever the handler is doing. ``None``, the default,
    sets none.

    ``request_timeout`` is a budget the handler's code is checked against
    as it runs, so a handler blocked in a call (``time.sleep``, a
    synchronous HTTP client, a socket read) runs on past it and can still
    answer 200. The deadline is kept outside the handler and stops for
    nothing. When it passes, the handler's worker is killed, the request
    answers 504, its log says why, and a write the request staged is
    discarded, as on any handler error. Nothing the handler would have
    returned is sent. Set it above ``request_timeout``: a handler that
    computes too long then still gets the 500 with its traceback, and
    keeps its worker, and only one stuck in a call is killed.

    It counts from when the executor takes the call, so starting a worker
    for it counts too. Each call has its own: a request that runs past
    it leaves the others, concurrent requests to the same published app
    included, to finish as they would. A call to a host object runs in
    this process and can't be killed with the worker, so the 504 waits
    for one in flight to return; bound slow host objects yourself.

    When the 504 is returned, the killed worker is reaped and its pool
    slot is free. Under ``PythonConfig.supervise_tree`` the 504 also
    waits until the processes that worker started are confirmed gone,
    for up to ``tree_grace`` plus a second; ``drain()`` accounts for any
    still being ended after that. The next request on that slot starts
    a fresh worker and pays for its start.

    It needs a worker to kill: the local executor under process or
    kernel isolation. Any other workspace that runs handlers refuses it
    when its app runtime is built (``NotSupportedError``), rather than
    serve handlers it can't bound.

    Declared last: see ``frontend_notes``."""

    skill: AppSkill | None = None
    """Guidance and starters used by skill_mounts and skill_files.
    Supplying this alone does not mount a guide or enable capabilities."""

    browser_libraries: BrowserLibraries | None = None
    """Serve workspace browser exports at _libs/ and compose an import map."""

    test_environment: str | None = None
    """Name of the shared test scope for test_app, ws-pytest and explicit
    ws-curl checks. None retains the workspace's ordinary execution."""

    def __post_init__(self) -> None:
        """Copy ``static_assets`` and check its in-memory files, and
        validate ``csp_extend`` and ``request_deadline``, at
        construction: the traceback then points at the embedder's own
        call."""
        object.__setattr__(self, "static_assets", _frozen_assets(self.static_assets))
        if self.browser_libraries and any(
            prefix.strip("/").split("/")[0] == "_libs" for prefix in self.static_assets
        ):
            raise ValueError("_libs is reserved for browser libraries")
        self._check_csp_extend()
        self._check_request_deadline()

    def _check_request_deadline(self) -> None:
        value = self.request_deadline
        if value is None:
            return
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(
                "request_deadline must be a number of seconds, not "
                f"{type(value).__name__}"
            )
        if not math.isfinite(value) or value <= 0:
            raise ValueError(
                f"request_deadline must be positive and finite, got {value!r}"
            )

    def _check_csp_extend(self) -> None:
        """A malformed directive must not ship into a served header: a
        stray ``;`` or space would splice a new directive into the
        policy."""
        if not self.csp_extend:
            return
        if self.csp is not None:
            raise ValueError(
                "csp_extend cannot be combined with csp: a verbatim policy has "
                "nothing to extend. Put the added sources in the csp string, or "
                "drop csp and let the policy derive from script_hosts."
            )
        for name, sources in self.csp_extend.items():
            if (
                not isinstance(name, str)
                or not _is_csp_token(name)
                or name.lower() != name
            ):
                raise ValueError(
                    f"csp_extend directive must be a lowercase name with no "
                    f"whitespace or ';': {name!r}"
                )
            if isinstance(sources, str) or not isinstance(sources, (tuple, list)):
                raise ValueError(
                    f"csp_extend[{name!r}] must be a tuple or list of source "
                    f"strings, not {sources!r}"
                )
            for src in sources:
                if not isinstance(src, str) or not _is_csp_token(src):
                    raise ValueError(
                        f"csp_extend[{name!r}] source must be a non-empty string "
                        f"with no whitespace or ';': {src!r}"
                    )


class ScheduleDiscoveryError(Exception):
    """Discovery failed as a whole. Do not infer removals or run stale jobs."""


class AppRuntime:
    """Dispatch for one workspace's ``<root>/app``. Build once, reuse."""

    def __init__(
        self,
        ws: Workspace,
        config: AppsConfig | None = None,
        *,
        frozen: bool = False,
        log_sink: "Callable[[str], None] | None" = None,
    ) -> None:
        """``frozen=True`` (live serving of a published snapshot): every
        verb runs read-only — no mutation, so requests are concurrent
        and need no lock.

        ``log_sink`` takes the diagnostics of a request that carries no
        log of its own (see :meth:`dispatch`): its handler's traceback
        and prints, endpoint notes, and a line per ``/api`` request.
        Without one they go to the ``nontainer.apps`` logger, the
        request lines at debug and the rest as warnings. Nothing is
        written to the workspace either way.

        Handler executions are ``exec_python(view=...)`` calls: the
        executor gives each call a restricted sandbox of its own (policy
        memoized, worker pooled under process/kernel isolation, so it's
        cheap) and realizes the read-only view / budget / contract
        classes its own way. This runtime holds no sandbox objects —
        nothing to build here, nothing to reap in ``close``."""
        self._ws = ws
        self._config = config or AppsConfig()
        name = self._config.test_environment
        if name is not None and (
            name == "live" or name not in Profile.of(ws).python.environments
        ):
            raise ValueError(f"unknown test environment {name!r}")
        if (
            self._config.request_deadline is not None
            and ws.runtime.executes
            and not ws.runtime.view_deadline
        ):
            raise NotSupportedError(
                "AppsConfig.request_deadline needs a handler's worker to kill, "
                f"and this workspace's executor ({type(ws.runtime.executor).__name__}"
                f", isolation={ws.runtime.python_config.isolation!r}) has none: "
                "use process or kernel isolation on the local executor, or "
                "leave request_deadline unset"
            )
        self._frozen = frozen
        self._log_sink = log_sink
        self._log_broken = False  # warn once when logging fails
        # The log of the request this thread is dispatching, when it
        # carries one (dispatch(log=...)).
        self._request_log = threading.local()
        self._verb_notes: dict[str, int] = {}  # module -> source hash noted
        self._shadow_notes: set[str] = set()  # asset collisions noted
        self._assets = _build_assets(self._config.static_assets)
        # The names a handler may use, plus the encoder its trailer
        # calls (bound the same way, so every executor that carries the
        # contract classes carries the encoder too).
        self._contract = (*HANDLER_CONTRACT, nt__Encoder)
        # Path layout, derived once from the workspace root.
        self._app_root = app_root(ws)
        self._api_root = f"{self._app_root}/{API_DIR}"

    @property
    def config(self) -> AppsConfig:
        """The runtime's config — adapters read ``script_hosts`` /
        ``apps_primer`` from here to build tool descriptions."""
        return self._config

    @property
    def workspace(self) -> Workspace:
        """The workspace this runtime serves handlers from. What
        ``test_app`` reads sources through: the same session, under the
        same lock."""
        return self._ws

    @property
    def frozen(self) -> bool:
        """Whether this runtime serves a frozen snapshot: a read-only
        filesystem and no workspace lock, so its requests run side by
        side rather than one at a time."""
        return self._frozen

    def close(self) -> None:
        """No-op, retained for API stability (embedders call it): the
        runtime no longer holds long-lived sandbox workers — each
        handler call mints and reaps its own via ``exec_python(view=)``.
        """

    # -- the core --------------------------------------------------------

    @contextmanager
    def _selected(self, name: str | None) -> Iterator[AppRuntime]:
        """One worker for a whole browser run or curl redirect chain."""
        if name is None:
            yield self
            return
        if name not in Profile.of(self._ws).python.environments:
            raise ValueError(f"unknown environment {name!r}")
        if name == "live":
            if self._ws.environment_context.environment != "live":
                raise ValueError("cannot switch a test worker to live")
            yield self
            return
        if self._frozen:
            raise ValueError("a frozen runtime cannot select a draft environment")
        from ..environments import draft_workspace

        with draft_workspace(self._ws, name) as draft:
            yield AppRuntime(
                draft,
                replace(self._config, test_environment=None),
                log_sink=self._log_sink,
            )

    def dispatch(
        self,
        request: Request,
        *,
        environment: str | None = None,
        bind: "Mapping[str, str] | None" = None,
        log: "Callable[[str], None] | None" = None,
    ) -> WireResponse:
        """Serve one request. ``bind`` hands a handler one host object
        under another's name for this request (``{"db": "testdb"}``),
        which is how test_app runs a page against a test store; see
        ``ViewSpec.bind``. A name the session does not bind is refused
        here, with ``ValueError``, before anything runs (``check_bind``).

        ``log``, when given, is called with each of this request's
        diagnostics (its handler's traceback, what it printed, a note
        about the endpoint), which then go nowhere else: the caller
        reports them, as ``test_app`` and the curl builtin do. Without
        it they go to the runtime's ``log_sink`` or logger."""
        if request.cron is not None:
            raise ValueError("only dispatch_scheduled may supply cron metadata")
        if environment is not None:
            with self._selected(environment) as runtime:
                return runtime.dispatch(request, bind=bind, log=log)
        binding = check_bind(self, bind) if bind else ()
        held = getattr(self._request_log, "log", None)
        self._request_log.log = log
        try:
            if self._frozen:
                # Frozen serving: read-only VFS, no workspace lock — the
                # executor makes concurrency safe its own way
                # (LocalExecutor: a fresh per-request sandbox, genuinely
                # parallel; DudExecutor: one guest channel, internally
                # serialized).
                return self._dispatch(request, binding)
            # Mutable (authoring) dispatch is a mutating workspace call
            # and serializes like one, under the workspace's own
            # single-writer lock: with ordinary tool calls and with
            # test_app's concurrent route callbacks. RLock — the curl
            # builtin dispatches from inside a locked terminal() call.
            with self._ws.lock:
                return self._dispatch(request, binding)
        finally:
            self._request_log.log = held

    def _dispatch(
        self, request: Request, binding: tuple[tuple[str, str], ...] = ()
    ) -> WireResponse:
        api = request.path.startswith("/api/")
        asset = False
        try:
            if api:
                resp = self._dispatch_api(request, binding)
            else:
                resp, asset = self._dispatch_static(request)
        except HttpError as e:
            resp = _error_response(e.status, e.message)
        # A handler's response was held to the caps where it was encoded
        # and again in _dispatch_api. A static file from the workspace is
        # held to them here. Declared assets skip them: the caps exist
        # to catch runaway output, and an asset's size is a decision the
        # embedder already made.
        if not api and not asset:
            refusal = size_refusal(
                _full_size(resp),
                resp.content_type,
                self._config.max_response_bytes,
                self._config.max_binary_response_bytes,
                advise=False,
            )
            if refusal is not None:
                resp = _error_response(500, refusal)
        # Only /api requests: static assets are high-volume and
        # low-signal, and would bury the tracebacks the log exists for.
        # A request that carries its own log isn't told its own line:
        # its caller knows the request it made.
        if api and not self._telling():
            self._emit(self._request_line(request, resp.status), request_line=True)
        return resp

    # -- host-driven scheduling ------------------------------------------

    def _require_scheduled_runtime(self) -> None:
        if not (self._frozen and self._ws.frozen and self._ws.runtime.executes):
            raise ValueError(
                "scheduled calls need a frozen AppRuntime over a frozen workspace "
                "with an executor (open the publication with execute=True)"
            )

    def discover_schedules(self, *, max_entries: int = 1000) -> list[Any]:
        """Run ``_cron.get()`` without a request. Return the complete JSON
        list, including invalid entries in place for per-ID validation.
        A missing module means no schedules. A failed read raises
        ScheduleDiscoveryError. AppsConfig.max_response_bytes bounds the list.
        """
        self._require_scheduled_runtime()
        if type(max_entries) is not int or max_entries < 0:
            raise ValueError("max_entries must be a nonnegative integer")
        path = f"{self._api_root}/_cron.py"
        fs = self._ws.files.fs
        try:
            if not fs.isfile(path):
                return []
            source = fs.read(path).decode("utf-8")
            resp = self._run_handler(
                "_cron", "get", source, None, max_entries=max_entries
            )
            if resp.status != 200:
                raise ScheduleDiscoveryError(f"_cron.get(): {resp.status} {resp.text}")
            entries = json.loads(resp.content)
        except ScheduleDiscoveryError:
            raise
        except Exception as exc:
            raise ScheduleDiscoveryError(f"_cron.get(): {exc}") from exc
        # Check the returned wire independently of the sandbox trailer.
        if not isinstance(entries, list) or len(entries) > max_entries:
            raise ScheduleDiscoveryError("invalid or oversized schedule list")
        return entries

    def validate_scheduled_route(self, route: str) -> None:
        """Raise ValueError unless this snapshot declares a POST target."""
        self._scheduled_source(route)

    def _scheduled_source(self, route: str) -> str:
        self._require_scheduled_runtime()
        if (
            not isinstance(route, str)
            or not route.isidentifier()
            or keyword.iskeyword(route)
            or route == "_cron"
        ):
            raise ValueError(f"invalid scheduled route: {route!r}")
        path = f"{self._api_root}/{route}.py"
        fs = self._ws.files.fs
        if not fs.isfile(path):
            raise ValueError(f"no such scheduled route: {route}")
        try:
            source = fs.read(path).decode("utf-8")
            declarations = ast.parse(source).body
        except (SyntaxError, UnicodeError, RecursionError) as exc:
            raise ValueError(f"invalid scheduled module: {route}") from exc
        if not any(
            isinstance(fn, ast.FunctionDef) and fn.name == "post" for fn in declarations
        ):
            raise ValueError(f"no post handler in {route}")
        return source

    def dispatch_scheduled(
        self, route: str, *, id: str, due: datetime, fire: str, body: Any = None
    ) -> WireResponse:
        """Invoke one scheduled POST. The caller supplies an aware nominal
        due time and occurrence key and treats only 2xx as success.
        No public path lookup, visitor headers, credentials or query parameters.
        """
        source = self._scheduled_source(route)
        if due.utcoffset() is None:
            raise ValueError("due must be timezone-aware")
        if not isinstance(id, str) or not id or not isinstance(fire, str) or not fire:
            raise ValueError("id and fire must be nonempty strings")
        cron = Cron(id, due.astimezone(timezone.utc).isoformat(), fire)
        data = json.dumps(body, allow_nan=False).encode("utf-8")
        req = make_request("POST", f"/api/{route}", body=data)
        return self._run_handler(route, "post", source, replace(req, cron=cron))

    # -- api -------------------------------------------------------------

    def _dispatch_api(
        self, request: Request, binding: tuple[tuple[str, str], ...] = ()
    ) -> WireResponse:
        # A workspace with no executor is one served as files: its tree
        # held no handler when it was opened, so no /api path here has
        # an endpoint behind it and the lookup below has nothing to
        # find. Answered first so that serving a files-only tree never
        # reaches for an executor that was deliberately not built.
        if not self._ws.runtime.executes:
            raise HttpError(404, f"no such endpoint: {request.path}")
        name = request.path[len("/api/") :].strip("/")
        if not name or "/" in name or name.startswith("_"):
            raise HttpError(404, f"no such endpoint: {request.path}")
        handler_path = f"{self._api_root}/{name}.py"
        fs = self._ws.files.fs
        # A handler is a file. A directory carrying the name is not an
        # endpoint, and answering 404 here is what keeps it from being
        # read as source below.
        if not fs.isfile(handler_path):
            # agents mirror the FILENAME into the url
            # (fetch('api/explorer.py')) and then debug the backend for
            # an hour — label the door
            if name.endswith(".py"):
                bare = name[:-3]
                if bare and fs.isfile(f"{self._api_root}/{bare}.py"):
                    raise HttpError(
                        404,
                        f"no such endpoint: {request.path} — endpoints are"
                        f" module names WITHOUT .py: try /api/{bare}",
                    )
                raise HttpError(
                    404,
                    f"no such endpoint: {request.path} — endpoints are"
                    " module names WITHOUT the .py extension",
                )
            raise HttpError(404, f"no such endpoint: {request.path}")

        verb = request.method.lower()
        if verb not in _VERBS:
            raise HttpError(405, f"unsupported method: {request.method}")
        source = fs.read(handler_path).decode("utf-8")
        self._note_nonverb_functions(name, source)
        # Cheap verb check before spending a sandbox execution.
        if not re.search(rf"^[ \t]*def[ \t]+{verb}[ \t]*\(", source, re.M):
            raise HttpError(405, f"{request.method} not supported by {name}")

        if self._frozen or verb == "get" or self._config.readonly_handlers:
            return self._run_handler(name, verb, source, request, binding)
        with self._ws.rollback_if_clean() as rollback:
            return self._run_handler(
                name, verb, source, request, binding, readonly=False, rollback=rollback
            )

    def _run_handler(
        self,
        name: str,
        verb: str,
        source: str,
        request: Request | None,
        binding: tuple[tuple[str, str], ...] = (),
        *,
        max_entries: int | None = None,
        readonly: bool = True,
        rollback: Callable[[], None] | None = None,
    ) -> WireResponse:
        # Scheduled and frozen requests always use the read-only default.
        ws = self._ws

        # The view declares the intent; the executor realizes it (a
        # restricted sandbox held exclusively for this call — so a
        # read-only GET can't mutate, contract classes are in scope,
        # and the per-request budget applies, whichever executor runs
        # it). No sandbox object crosses back here.
        #
        # The size caps travel into the sandbox with the trailer, and the
        # executor is told the largest body it must carry back: one with
        # a transport limit sizes it to fit, up to its own ceiling, which
        # then lowers both caps.
        text_limit = self._config.max_response_bytes
        binary_limit = self._config.max_binary_response_bytes
        carry_limit = ws.runtime.view_result_limit
        if request is None:
            binary_limit = text_limit
            trailer = _DISCOVERY_TRAILER.format(
                refused=WIRE_REFUSED,
                max_entries=max_entries,
                text_limit=int(text_limit),
                carry_limit=None if carry_limit is None else int(carry_limit),
            )
        else:
            trailer = _trailer(verb, text_limit, binary_limit, carry_limit)
        largest = max(text_limit, binary_limit)
        if carry_limit is not None:
            largest = min(largest, carry_limit)
        view = ViewSpec(
            readonly_fs=readonly,
            readonly_cache=readonly,
            timeout=self._config.request_timeout,
            tick_limit=self._config.request_tick_limit,
            extra_classes=self._contract,
            result_bytes=largest,
            bind=binding,
            deadline=self._config.request_deadline,
        )
        result = ws.runtime.exec_python(
            source + trailer,
            inputs={} if request is None else {"nt__req": request},
            view=view,
            # handlers are scripts: a stray module-level bare
            # expression must not echo reprs into the log
            echo="none",
            # the response is all that is read back
            keep=(_WIRE,),
        )

        # The query string in the tag is what lets an agent correlate
        # log entries with requests — identical bare error lines read
        # as "stale log" and send the repair loop chasing phantoms.
        qs = _query_string(request) if request is not None else ""
        where = f"{name}:{verb}" + (f" ?{qs}" if qs else "")
        if result.stdout:
            self._log(f"[{where}] stdout:\n{result.stdout}")
        if result.deadline_exceeded:
            if rollback is not None:
                rollback()
            deadline = self._config.request_deadline
            self._log(
                f"[{where}] DEADLINE: stopped at the {deadline:g}s request "
                "deadline. The usual cause is a handler blocked in a call (a "
                "sleep, a socket, a request to another service): give that "
                "call a timeout of its own."
            )
            return _error_response(
                504, f"the handler did not answer within {deadline:g}s"
            )
        if result.error is not None:
            if rollback is not None:
                rollback()
            from ..hints import error_hint

            hint = error_hint(result.error)
            suffix = f"\n[hint: {hint}]" if hint else ""
            if readonly and _refused_write(result.error):
                suffix += f"\n[hint: {self._readonly_why(verb)}]"
            self._log(f"[{where}] ERROR:\n{result.error}{suffix}")
            return _error_response(500, "internal error")

        try:
            resp, note = _read_wire(result.namespace.get(_WIRE))
        except _Refused as e:
            if rollback is not None:
                rollback()
            self._log(f"[{where}] BAD RETURN: {e}")
            return _error_response(500, str(e))
        except _Unacceptable as e:
            # The response depended on the request's Accept, so it says
            # so: a cache must not answer a JSON request with this.
            if rollback is not None:
                rollback()
            self._log(f"[{where}] NOT ACCEPTABLE: {e}")
            return WireResponse(
                406, error_body(str(e)), "application/json", {"vary": "Accept"}
            )
        except _Malformed as e:
            # Not something a handler's return produces: the encoder
            # always hands back a well-formed tuple or a refusal. So the
            # tuple was replaced, or never arrived (an executor that
            # drops a value it cannot carry, such as one over its size
            # limit, drops it silently).
            if rollback is not None:
                rollback()
            reason = (
                "no response came back from the handler's execution (an "
                "executor leaves out a value it cannot carry, such as a "
                "response body over its size limit)"
                if _WIRE not in result.namespace
                else f"the handler's response came back malformed: {e}"
            )
            self._log(f"[{where}] ERROR: {reason}")
            return _error_response(500, "internal error")

        if note is not None:
            self._log(f"[{where}] NOTE: {note}")
        # The encoder refused an oversized body before it crossed; this
        # holds a handler that replaced the encoder to the same caps.
        refusal = size_refusal(
            len(resp.content), resp.content_type, text_limit, binary_limit, carry_limit
        )
        if refusal is not None:
            if rollback is not None:
                rollback()
            self._log(f"[{where}] BAD RETURN: {refusal}")
            return _error_response(500, refusal)
        return resp

    def _readonly_why(self, verb: str) -> str:
        """Why a handler's write was refused, for its log entry.
        The refusal itself is the executor's and names no reason: the
        same read-only view serves a GET, a published app, and an app
        whose embedder made every handler read-only."""
        if self._frozen:
            why = "a published app's handlers can't write files or the cache"
        elif self._config.readonly_handlers:
            why = (
                "this app's handlers can't write files or the cache, whatever the verb"
            )
        else:
            why = f"a {verb.upper()} handler can't write files or the cache"
        return (
            f"{why}; anything an app must remember between requests "
            "belongs in an object the host gives you"
        )

    def test_app(
        self,
        actions: list[dict[str, Any]] | None = None,
        *,
        viewport: str | dict[str, int] = "desktop",
        bind: "Mapping[str, str] | None" = None,
        environment: str | None = None,
        max_screenshots: int = 5,
        log: bool = False,
        load_timeout_ms: int = 10_000,
        action_timeout_ms: int = 5_000,
        assert_timeout_ms: int = 2_000,
        eval_timeout_ms: int = 10_000,
        run_timeout_ms: int = 60_000,
        settle_cap: float = 5.0,
        cancelled: "Callable[[], bool] | None" = None,
    ) -> "TestAppResult":
        """Headless verification via Playwright (see testapp.py).
        Requires the [apps] extra + `playwright install chromium`.

        The arguments are the whole request, and all of them are plain
        data (JSON as it stands): ``actions``, a ``viewport`` name or
        ``{"width", "height"}``, a ``bind``, the screenshot cap, ``log``
        and the time budgets. So a run can be sent to a worker as they
        are and made there with ``runtime.test_app(**request)``, against
        a runtime the worker builds over the same state (see "Verifying
        in a worker" in docs/apps.md). The result encodes with
        :meth:`TestAppResult.to_dict`, captures included.

        A run writes nothing of its own to the workspace: its captures
        come back in the result, and so does each failed request's
        handler error. ``log=True`` adds the run's whole log, every
        ``/api`` request and what its handler printed.

        Every wait is bounded. An ``eval`` that has not settled within
        ``eval_timeout_ms`` fails, a ``wait`` longer than
        ``action_timeout_ms`` is refused, and a run still going at
        ``run_timeout_ms`` stops, fails the action in progress and
        returns what it has. A run returns only after the requests its
        page sent have been answered, so nothing a handler writes lands
        after the result.

        ``cancelled`` is the caller's, not part of the request: asked
        while the run goes, a true answer stops the run as its budget
        would, with the action in progress failed as cancelled. It must
        answer promptly (see ``DriveSpec.cancelled``).

        ``bind={"db": "testdb"}`` runs the page's requests against a
        different host object than the session binds under that name,
        for this run only (see ``check_bind``). Nothing is bound unless
        a run says so."""
        from .testapp import run_test_app

        return run_test_app(
            self,
            actions,
            viewport=viewport,
            bind=bind,
            environment=environment,
            max_screenshots=max_screenshots,
            log=log,
            load_timeout_ms=load_timeout_ms,
            action_timeout_ms=action_timeout_ms,
            assert_timeout_ms=assert_timeout_ms,
            eval_timeout_ms=eval_timeout_ms,
            run_timeout_ms=run_timeout_ms,
            settle_cap=settle_cap,
            cancelled=cancelled,
        )

    # -- static ------------------------------------------------------------

    def _unit_asset(self, rel: str) -> WireResponse | None:
        """Resolve browser imports while the unit test driver holds the lock.

        Allow dependencies under declared static roots. Never dispatch handlers.
        """
        libraries = self._config.browser_libraries
        if not libraries or posixpath.normpath(rel) != rel:
            return None
        if (
            rel.startswith("_libs/")
            or "./" + rel in libraries.imports.values()
            or any(rel.startswith(prefix + "/") for prefix in self._assets)
        ):
            req = make_request("GET", "/" + rel)
            if req.path == "/" + rel and not req.path.startswith("/api/"):
                return self._dispatch(req)
        return None

    def _dispatch_static(self, request: Request) -> tuple[WireResponse, bool]:
        """Serve a static path. The flag says the bytes came from a
        declared ``static_assets`` directory, which exempts them from
        the response-size caps (see :meth:`_dispatch`)."""
        if request.method.upper() != "GET":
            raise HttpError(405, "static paths are GET-only")
        # Normalize `.`/`..` and confine to the app root FIRST, before
        # anything reads the path. Without this, traversal segments
        # escape: `/../secret.md` reads any workspace file and
        # `/./api/h.py` serves backend source (defeating the /api/ split
        # and the _-prefix non-routable rule). normpath collapses the
        # segments; the path must then sit strictly under /app/ (so
        # `/app` itself and a sibling like `/apple` are both rejected).
        #
        # Asset matching happens on the CANONICAL path for the same
        # reason it happens at all: `/x/../vendor/lib.js` must not miss
        # the prefix and fall through to a workspace file, which would
        # quietly break the asset-over-workspace precedence for any
        # caller that preserves dot segments.
        path = posixpath.normpath(
            f"{self._app_root}/{request.path.strip('/') or 'index.html'}"
        )
        if not path.startswith(self._app_root + "/"):
            raise HttpError(404, f"not found: {request.path}")
        rel = path[len(self._app_root) + 1 :]
        # Backend source and the authoring directories are never served
        # as static, and the check runs on the canonical path. The /api/
        # URL prefix routes to handlers, but a static request that
        # normalizes INTO api/ (e.g. `/./api/h.py`, `/x/../api/_shared.py`)
        # would otherwise serve raw handler source — the frontend/backend
        # boundary — and one that reaches logs/ or screenshots/ (left
        # behind by older versions) would serve the author's tracebacks
        # and captures to any visitor.
        # Refused before the asset lookup, so no declared prefix can
        # reopen these paths whatever the config holds.
        if _unserved_top(rel) is not None:
            raise HttpError(404, f"not found: {request.path}")
        libraries = self._config.browser_libraries
        if libraries and rel.split("/")[0] == "_libs":
            if rel == "_libs/imports.js":
                return bootstrap(self._ws, libraries), False
            path = module_path(self._ws, libraries, rel)
            fs = self._ws.files.fs
            refusal = size_refusal(
                fs.stat(path).size,
                _content_type(path),
                self._config.max_response_bytes,
                self._config.max_binary_response_bytes,
                advise=False,
            )
            if refusal:
                raise HttpError(413, refusal)
            response = _static_file(fs, path, request)
            return replace(
                response, headers={**response.headers, "cache-control": "no-store"}
            ), False
        asset = self._asset_response(rel, request)
        if asset is not None:
            return asset, True
        fs = self._ws.files.fs
        if not fs.exists(path) or not fs.isfile(path):
            raise HttpError(404, f"not found: {request.path}")
        return _static_file(fs, path, request), False

    def _asset_response(self, rel: str, request: Request) -> WireResponse | None:
        """Serve ``rel`` from a declared asset directory, or ``None`` if
        no prefix claims it. Assets take precedence over a workspace file
        at the same path — predictable, and it stops an agent shadowing
        the design system by accident — but silent shadowing is its own
        failure mode, so the collision is noted in the request's log.

        Prefixes nest, and the most specific one that covers ``rel``
        claims it, whatever order they were declared in: the rule mounts
        follow. The claim is whole, so a file missing there is a 404,
        not a look in a shorter prefix's directory."""
        prefix = None
        for candidate in self._assets:
            if rel == candidate or rel.startswith(candidate + "/"):
                if prefix is None or len(candidate) > len(prefix):
                    prefix = candidate
        if prefix is None:
            return None
        fs = self._assets[prefix]
        # `rel` is already canonical (see _dispatch_static), so this
        # cannot contain dot segments — but the guard is cheap and
        # this method must not depend on its caller for confinement.
        inner = posixpath.normpath(rel[len(prefix) :].lstrip("/") or ".")
        if inner in (".", "") or inner.startswith(".."):
            raise HttpError(404, f"not found: {request.path}")
        if not fs.exists(inner) or not fs.isfile(inner):
            raise HttpError(404, f"not found: {request.path}")
        self._note_shadowed_asset(rel)
        return _static_file(fs, inner, request)

    def _note_shadowed_asset(self, rel: str) -> None:
        """An agent that writes app/vendor/x.js and then cannot see its
        change would debug the app; say what happened instead. A request
        that carries its own log is told every time, since its caller
        reports to the agent; the runtime's own log hears it once per
        path, as a page reloads its scripts on every visit."""
        telling = self._telling()
        if not telling and rel in self._shadow_notes:
            return
        path = posixpath.normpath(f"{self._app_root}/{rel}")
        if not self._ws.files.fs.exists(path):
            return
        if not telling:
            self._shadow_notes.add(rel)
        self._log(
            f"[assets] note: {path} is shadowed — {rel!r} is served from a "
            "read-only asset directory supplied by the host, so your file is "
            "NOT being served. Use a different path."
        )

    _TOP_DEF_RE = re.compile(r"^def[ \t]+([A-Za-z]\w*)[ \t]*\(", re.M)

    def _note_nonverb_functions(self, name: str, source: str) -> None:
        """Agents write RPC-style handlers (``def query(req)``) that
        dispatch never routes — silently dead endpoints they then debug
        from the frontend. Note it in the request's log: every time for a
        request that carries its own log, and once per module version
        in the runtime's own log."""
        if not self._telling():
            marker = hash(source)
            if self._verb_notes.get(name) == marker:
                return
            self._verb_notes[name] = marker
        stray = [
            fn
            for fn in self._TOP_DEF_RE.findall(source)
            if fn not in _VERBS and not fn.startswith("_")
        ]
        if stray:
            listing = ", ".join(f"{fn}()" for fn in dict.fromkeys(stray))
            self._log(
                f"[{name}] note: {listing} defined but not an HTTP verb — "
                f"requests only ever call {'/'.join(sorted(_VERBS))}; an "
                "endpoint action must live inside a verb function (or its "
                "own api file)"
            )

    # -- logging -------------------------------------------------------------

    def _request_line(self, request: Request, status: int) -> str:
        """One line per /api request, whatever happened. Errors already
        log a tagged traceback before this line; recording the SUCCESSES
        is what makes an empty log mean "no request arrived" instead of
        "logging is broken"."""
        qs = _query_string(request)
        path = request.path + (f"?{qs}" if qs else "")
        return f"{request.method.upper()} {path} -> {status}"

    def _telling(self) -> bool:
        """Whether the request being dispatched carries its own log
        (``dispatch(log=...)``), whose caller tells the agent."""
        return getattr(self._request_log, "log", None) is not None

    def _log(self, message: str) -> None:
        """Log one of the current request's diagnostics."""
        self._emit(message, request_line=False)

    def _emit(self, message: str, *, request_line: bool) -> None:
        """Send a log line where it goes: to the log the request carries
        (``dispatch(log=...)``), else to ``log_sink``, else to the
        ``nontainer.apps`` logger, a request line at debug and anything
        else as a warning."""
        message = message.rstrip()
        try:
            told = getattr(self._request_log, "log", None)
            if told is not None:
                told(message)
            elif self._log_sink is not None:
                self._log_sink(message)
            elif request_line:
                _logger.debug("%s", message)
            else:
                _logger.warning("%s", message)
        except Exception as e:
            # Logging must never break dispatch, but going silently
            # blind is worse: the diagnostics are how a broken handler
            # gets fixed. Warn the host once per runtime, so a raising
            # sink is visible.
            if not self._log_broken:
                self._log_broken = True
                import warnings

                warnings.warn(
                    f"apps: handler log write failed ({e!r}); further "
                    "handler diagnostics from this runtime may be dropped",
                    RuntimeWarning,
                    stacklevel=2,
                )


def app_runtime(ws: Workspace) -> "AppRuntime | None":
    """The app runtime this workspace is wired with, or ``None``.

    Read off the ``ws-curl`` command registered on the workspace's
    runtime, which is where the association lives: the command closure
    holds the runtime, the workspace holds its commands, and nothing
    else holds either. So a workspace dropped by its embedder takes its
    runtime with it, where a registry keyed on workspaces would keep
    both alive through the runtime's own reference back. A fork
    rebuilds the loop bound to itself, so a child has one without
    anybody having called ``enable_apps`` on it.
    """
    command = ws.runtime.commands.get("ws-curl")
    return getattr(command, "app_runtime", None)


def enable_apps(ws: Workspace, config: AppsConfig | None = None) -> AppRuntime:
    """Wire the apps runtime into a workspace: builds the AppRuntime
    and registers the ``ws-curl`` fetch and the ``ws-pytest`` /
    ``ws-vitest`` unit-test terminal builtins. Returns the runtime (also
    the live router's dispatch source).

    Idempotent, and a fork counts as already wired: the child of a
    workspace with an app rebuilds the loop bound to itself as part of
    the fork, so this returns that runtime rather than building a
    second one over a ``ws-curl`` already registered. Which means the
    ``config`` of the first wiring is the one that stands — a workspace
    already carrying an app is not reconfigured by asking for one
    again.
    """
    from ..wspytest import register_wspytest, run_with_call
    from ..wsvitest import register_wsvitest
    from .wscurl import make_curl_command

    # Framework-owned: a fork/snapshot rebuilds its own runtime bound
    # to itself instead of inheriting the parent-bound closure.
    def _register(target: Workspace) -> AppRuntime:
        existing = app_runtime(target)
        if existing is not None:
            return existing
        target_runtime = AppRuntime(target, config)
        curl = make_curl_command(target_runtime)
        curl.app_runtime = target_runtime
        if libraries := target_runtime.config.browser_libraries:
            curl.browser_hooks = BrowserHooks(
                libraries.reserved,
                (lambda fs, name: build(target, fs, name, target_runtime))
                if libraries.sucrase
                else None,
            )
        target.runtime.register_command("ws-curl", curl, rebind=_register)
        # The canonical origin form needs the value in the shell, on
        # every rung: termish expands it, dud guests get it exported.
        origin = config.origin if config is not None else AppsConfig.origin
        target.runtime.env["APP_ORIGIN"] = origin
        # The unit tier, beside the wire tier: a workspace with an app
        # gets all three verbs. Both register themselves on a workspace
        # without an app too, which is why this is a no-op when already
        # there.
        register_wspytest(target)
        if (
            not target.frozen
            and target.runtime.python_entry is None
            and "call" not in target.runtime.python_config.host_objects
        ):
            target.runtime.python_entry = run_with_call
        register_wsvitest(target)
        if test := target_runtime.config.test_environment:
            from ..environments import register_wsenv

            register_wsenv(target, test, _register)
        return target_runtime

    return _register(ws)


def request(method: str, url: str, **kwargs: Any) -> Request:
    """Convenience re-export of :func:`make_request`."""
    return make_request(method, url, **kwargs)
