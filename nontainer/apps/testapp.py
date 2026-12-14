"""test_app: headless verification of the agent's app.

Two halves meet here. This one is neutral: what an action MEANS, which
frame of a stack is the agent's, how a refusal reads, where a
screenshot is written, what makes a run PASS. The other drives a
browser, behind :class:`~nontainer.apps.driver.AppDriver` — one
``run(spec) -> report`` call, with the default driver a headless
Chromium on the host (``driver_playwright.py``, the ``[apps]`` extra
plus ``playwright install chromium``).

The workspace IS the origin: the driver answers every request from the
app's own ``dispatch`` — the same one the curl builtin and the
published router use — and denies external hosts except the script-host
allowlist (``AppsConfig.script_hosts``, default esm.sh and friends for
the no-build frontend tiers, the same declaration the served CSP
derives from). No port, no server.

Relocatability is enforced here by construction (docs/apps.md): the
app is served under a synthetic prefix (``/apps/t-test/``), so a
frontend that hardcodes absolute URLs (``fetch('/api/x')``) gets an
instructive 404 during verification instead of breaking at delivery.

A run writes nothing of its own to the workspace: only the app's
handlers write. Its captures come back in the result as PNG bytes,
numbered in capture order (``capture 1``, ``capture 2``), and each
request's handler diagnostics come back with it. A request that failed
carries its handler's error, and the whole log of the run's requests
comes back when the run asks for it (``log=True``). A worker that
verifies a pinned, read-only input returns all of it in one payload
(:meth:`TestAppResult.to_dict`; docs/apps.md, "Verifying in a worker").

Locking: nothing here holds ``ws.lock`` across a run. Each dispatched
request takes it inside ``AppRuntime.dispatch`` (so a page's parallel
fetches don't reenter the sandbox, and can't race ordinary tool calls),
and the reads that follow the run (the source line behind a stack
frame) take it one at a time.
"""

from __future__ import annotations

import asyncio
import base64
import json
import posixpath
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from .contract import (
    WireResponse,
    filter_headers,
    filter_response_headers,
    make_request,
)
from .csp import (
    blocked_script_note,
    blocks_code,
    csp_directive_for,
    csp_note,
    csp_script_origins,
)
from .dispatch import check_bind  # noqa: F401 - re-exported for callers
from .driver import (
    LAST_LOOK,
    ActionOutcome,
    DriveReport,
    DriveSpec,
    PageError,
    Refusal,
    adrive,
    pick_driver,
)

if TYPE_CHECKING:
    from .dispatch import AppRuntime, AppsConfig

_HOST = "nontainer.test"
_TOKEN = "t-test"
_PREFIX = f"/apps/{_TOKEN}"
_BASE_URL = f"https://{_HOST}{_PREFIX}/"

VIEWPORTS = {
    "desktop": {"width": 1280, "height": 800},
    "tablet": {"width": 768, "height": 1024},
    "mobile": {"width": 390, "height": 844},
    # A fixed 1920x1080 stage (a video composition, a slide) seen whole:
    # at "desktop" its right third is cut off every screenshot.
    "hd": {"width": 1920, "height": 1080},
}

#: The bounds a sized viewport must fall in. Below the floor nothing
#: lays out; above the ceiling one screenshot is a very large image in
#: the model's context.
_VIEWPORT_MIN = 200
_VIEWPORT_MAX = (3840, 2400)

# JSON (not plain text): the app's own res.json() error path can then
# actually read and display it
_ABSOLUTE_PATH_HINT = (
    '{"error": "nontainer: absolute path -- apps are served under a '
    "prefix and must use RELATIVE urls (fetch('api/x'), not "
    "fetch('/api/x'))\"}"
)


def coerce_actions(actions: Any) -> list[dict[str, Any]]:
    """Normalize loosely-typed model arguments: JSON strings decode,
    a bare dict becomes a one-action list. Raises ValueError with an
    agent-actionable message otherwise."""
    import json

    if isinstance(actions, str):
        try:
            actions = json.loads(actions)
        except ValueError as e:
            raise ValueError(
                f"actions must be a JSON list of action objects ({e})"
            ) from e
    if isinstance(actions, dict):
        actions = [actions]
    if actions is None:
        return []
    if not isinstance(actions, list) or not all(isinstance(a, dict) for a in actions):
        raise ValueError(
            'actions must be a list of objects like {"click": "#sel"} — '
            f"got {type(actions).__name__}"
        )
    return actions


def coerce_viewport(viewport: Any) -> dict[str, int]:
    """A viewport as the model sent it, resolved to a size: a preset
    name, ``"WIDTHxHEIGHT"``, or ``{"width": .., "height": ..}`` (also
    as a JSON string, which is how models tend to send an object).
    Raises ValueError with an agent-actionable message otherwise, rather
    than quietly testing at a size nobody asked for."""
    import json

    usage = (
        f"viewport must be one of {', '.join(repr(k) for k in VIEWPORTS)}, "
        '"WIDTHxHEIGHT" (e.g. "1920x1080") or {"width": W, "height": H}'
    )
    if viewport is None:
        return dict(VIEWPORTS["desktop"])
    if isinstance(viewport, str):
        text = viewport.strip()
        if text.startswith("{"):
            try:
                viewport = json.loads(text)
            except ValueError as e:
                raise ValueError(f"{usage} ({e})") from e
        elif text.lower() in VIEWPORTS:
            return dict(VIEWPORTS[text.lower()])
        else:
            m = re.fullmatch(r"(\d+)\s*[x×]\s*(\d+)", text.lower())
            if m is None:
                raise ValueError(f"{usage} — got {viewport!r}")
            viewport = {"width": int(m.group(1)), "height": int(m.group(2))}
    if not isinstance(viewport, dict):
        raise ValueError(f"{usage} — got {type(viewport).__name__}")
    # Both keys, no defaults: {"widht": 1920, "height": 1080} filled in
    # from desktop would test at 1280x1080 and pass.
    missing = [k for k in ("width", "height") if k not in viewport]
    if missing:
        raise ValueError(f"{usage} — missing {' and '.join(missing)}")
    try:
        width = int(viewport["width"])
        height = int(viewport["height"])
    except (TypeError, ValueError) as e:
        raise ValueError(f"{usage} ({e})") from e
    max_w, max_h = _VIEWPORT_MAX
    if not (_VIEWPORT_MIN <= width <= max_w and _VIEWPORT_MIN <= height <= max_h):
        raise ValueError(
            f"viewport {width}x{height} is out of range: width "
            f"{_VIEWPORT_MIN}-{max_w}, height {_VIEWPORT_MIN}-{max_h}"
        )
    return {"width": width, "height": height}


# ---------------------------------------------------------------------------
# page errors: which frame is the agent's, and what is on that line
# ---------------------------------------------------------------------------
#
# A stack is mostly other people's code. With a component library in
# play the top frame is thirty deep in a vendored bundle, and the one
# line the agent can act on is below it — so reporting the FIRST frame
# reports the least useful one. And a line number alone still costs a
# call to go look, on the file the agent just wrote.
#
# These are pure functions over the stack text (the fs read is injected)
# so they can be tested without a browser.

_LOCATION_RE = re.compile(r"^(?P<url>.+):(?P<line>\d+):(?P<col>\d+)$")

_MAX_QUOTED_LINE = 200
"""Cap on the quoted source line. The file-size guard is not enough on
its own: one minified or generated line can be most of a file, and
page errors are not truncated downstream — so a single error could eat
the whole observation budget and push out the diagnostics around it."""

_MAX_ANNOTATED_BYTES = 512_000
"""Don't slurp a bundle to quote one line; agent-authored files are small
and anything this size is not what the agent is debugging."""


@dataclass(frozen=True)
class Frame:
    """One parsed stack frame. ``rel`` is the app-relative path when the
    frame names a file this workspace serves, else ``None``."""

    raw: str
    fn: str | None
    url: str
    line: int
    col: int
    rel: str | None
    kind: str
    """``"agent"`` (a file the agent authored), ``"vendor"`` (a declared
    static asset or a third-party host), or ``"opaque"`` (blob:/data:,
    eval'd code — nothing the agent can open)."""


def parse_frames(stack: str) -> list[Frame]:
    """Parse a V8 stack into frames, unclassified (``kind="opaque"``,
    ``rel=None``). Lines that are not frames are skipped.

    The location is taken from the LAST parenthesised group, not the
    first: a function name can itself contain parentheses (``at weird
    (name) (app.js:1:2)``, and V8's nested-eval frames), and splitting
    on the first one puts half the name into the url — which then reads
    as third-party code and loses the agent its own frame."""
    out: list[Frame] = []
    for raw in (stack or "").splitlines():
        line = raw.strip()
        if not line.startswith("at "):
            continue
        body, fn = line[3:].strip(), None
        if body.endswith(")") and "(" in body:
            cut = body.rfind("(")
            fn = body[:cut].strip() or None
            body = body[cut + 1 : -1]
        m = _LOCATION_RE.match(body)
        if not m:
            continue
        out.append(
            Frame(
                raw=line,
                fn=fn,
                url=m.group("url"),
                line=int(m.group("line")),
                col=int(m.group("col")),
                rel=None,
                kind="opaque",
            )
        )
    return out


def classify_frame(frame: Frame, asset_prefixes: tuple[str, ...] = ()) -> Frame:
    """Locate a frame against the app being served.

    Two URL shapes name a served file: the synthetic test_app origin
    (``https://nontainer.test/apps/t-test/app.js``), and a bare name with
    no scheme — which is how a ``//# sourceURL=app.jsx`` comment surfaces,
    the convention a browser-side transpiler uses to keep its output
    attributable. Everything else is somebody else's code.
    """
    url = frame.url
    rel: str | None = None
    if any(c in url for c in " \t()"):
        # Not a URL we can attribute — V8's nested-eval frames
        # ("eval at fn (app.js:1:2), <anonymous>:1:1") survive the
        # parse but name no single file. Better opaque than pointed at
        # a path that doesn't exist.
        return Frame(**{**vars(frame), "rel": None, "kind": "opaque"})
    if url.startswith(_BASE_URL):
        rel = url[len(_BASE_URL) :]
    elif url.rstrip("/") == _BASE_URL.rstrip("/"):
        rel = ""
    elif "://" not in url and not url.startswith(("blob:", "data:")):
        rel = url.lstrip("/")
    if rel is not None:
        rel = rel.split("?", 1)[0].split("#", 1)[0]
        # An error thrown from an inline <script> reports the DOCUMENT
        # url, which is the app root — and its line numbers are
        # index.html's. Resolving it the same way _dispatch_static does
        # is what keeps the most common case (a script in the page the
        # agent just wrote) attributable at all.
        rel = posixpath.normpath(rel or "index.html")
        if rel in (".", "") or rel.startswith(".."):
            rel = None
    if rel is None:
        # A third-party host is vendor code; blob:/data:/eval is opaque
        # (there is no file to open, so naming a line would mislead).
        kind = "opaque" if url.startswith(("blob:", "data:")) else "vendor"
        if "://" not in url:
            kind = "opaque"
        return Frame(**{**vars(frame), "rel": None, "kind": kind})
    if any(rel == p or rel.startswith(p + "/") for p in asset_prefixes):
        return Frame(**{**vars(frame), "rel": rel, "kind": "vendor"})
    return Frame(**{**vars(frame), "rel": rel, "kind": "agent"})


def describe_page_error(
    name: str,
    message: str,
    stack: str,
    *,
    asset_prefixes: tuple[str, ...] = (),
    read_line: Any = None,
) -> str:
    """Render one page error the way an agent can act on it.

    Picks the first frame in the agent's OWN files, says how many frames
    were skipped to reach it, and quotes the offending source line
    (``read_line(rel, lineno) -> str | None``). When no frame names a
    file the agent wrote, it says so rather than printing a location
    from a bundle — the same rule as the parse-error branch below: a
    misleading diagnostic is worse than an absent one.
    """
    text = f"{name or 'Error'}: {message}"
    frames = [classify_frame(f, asset_prefixes) for f in parse_frames(stack)]
    if not frames:
        if name == "SyntaxError":
            # Parse errors carry NOTHING through pageerror.
            return text + (
                " (parse error: the browser reports no line — bisect the "
                "<script> blocks to find it)"
            )
        return text

    agent = next((f for f in frames if f.kind == "agent"), None)
    if agent is None:
        elsewhere = _describe_elsewhere(frames)
        return f"{text} (no frame in your own files — {elsewhere})"

    skipped = frames.index(agent)
    where = (
        f"at {agent.fn} ({agent.rel}:{agent.line}:{agent.col})"
        if agent.fn
        else (f"at {agent.rel}:{agent.line}:{agent.col}")
    )
    if skipped:
        where += f", +{_frames(skipped)} above it in library code"
    out = f"{text} ({where})"
    try:
        source = read_line(agent.rel, agent.line) if read_line else None
    except Exception:
        source = None  # a diagnostic must never break the run
    if source:
        out += f"\n     {agent.line} | {_clip(source, agent.col)}"
    return out


def _clip(source: str, col: int, limit: int = _MAX_QUOTED_LINE) -> str:
    """Keep the quoted line to a glanceable size, windowed on the error
    column. A generated or minified line can be most of a file, and the
    first ``limit`` characters of one say nothing about a fault 200k
    columns in — so slide the window to where the error actually is."""
    if len(source) <= limit:
        return source
    if col <= limit:
        return source[:limit] + " …"
    start = max(0, col - limit // 2)
    return "… " + source[start : start + limit] + " …"


def _frames(n: int) -> str:
    return f"{n} frame" + ("" if n == 1 else "s")


def _describe_elsewhere(frames: list[Frame]) -> str:
    """Where the error DID come from, when none of it is the agent's."""
    vendor = sum(1 for f in frames if f.kind == "vendor")
    opaque = len(frames) - vendor
    generated = "generated code (blob:/eval), which has no file to open"
    if vendor and not opaque:
        return (
            "its only frame is in library code"
            if vendor == 1
            else f"all {vendor} frames are in library code"
        )
    if opaque and not vendor:
        return (
            f"its only frame is in {generated}"
            if opaque == 1
            else f"all {opaque} frames are in {generated}"
        )
    return f"{_frames(vendor)} in library code, {opaque} in {generated}"


def _line_reader(runtime: "AppRuntime") -> Any:
    """``(rel, lineno) -> source line | None``, read from the workspace.

    Takes the workspace lock for each read, which is why it runs once
    the drive is over: dispatch holds the same lock for every request a
    page makes."""

    def read_line(rel: str, lineno: int) -> str | None:
        ws = runtime.workspace
        path = f"{runtime._app_root}/{rel}"
        try:
            with ws.lock:
                if not ws.files.fs.exists(path) or not ws.files.fs.isfile(path):
                    return None
                data = ws.files.fs.read(path)
            if len(data) > _MAX_ANNOTATED_BYTES:
                return None
            lines = data.decode("utf-8", errors="replace").splitlines()
            if not 1 <= lineno <= len(lines):
                return None
            return lines[lineno - 1].strip() or None
        except Exception:
            return None  # a diagnostic must never break the run

    return read_line


def _asset_prefixes(runtime: "AppRuntime") -> tuple[str, ...]:
    return tuple(
        str(p).strip("/") for p in getattr(runtime.config, "static_assets", {})
    )


def _annotate_page_errors(
    runtime: "AppRuntime", records: tuple[PageError, ...]
) -> tuple[str, ...]:
    """Render the page errors a run collected, reading the agent's own
    source for the offending line. Done once the run is over: a driver
    reports a stack unparsed because deciding which frame matters means
    reading the workspace, which is the host's to do and not the
    browser's."""
    prefixes = _asset_prefixes(runtime)
    read_line = _line_reader(runtime)
    return tuple(
        describe_page_error(
            error.name,
            error.message,
            error.stack,
            asset_prefixes=prefixes,
            read_line=read_line,
        )
        for error in records[:20]
    )


@dataclass(frozen=True)
class ActionResult:
    index: int
    action: dict[str, Any]
    ok: bool
    value: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe: see :meth:`TestAppResult.to_dict`."""
        return {
            "index": self.index,
            "action": dict(self.action),
            "ok": self.ok,
            "value": self.value,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ActionResult":
        return cls(
            index=int(data["index"]),
            action=dict(data["action"]),
            ok=bool(data["ok"]),
            value=data.get("value"),
            error=data.get("error"),
        )


@dataclass(frozen=True)
class Capture:
    """One page a run captured. ``name`` is the driver's
    (:func:`~nontainer.apps.driver.capture_name`); the agent knows the
    capture by its place in :attr:`TestAppResult.captures`
    (``capture 1`` is the first)."""

    name: str
    png: bytes = field(repr=False)


@dataclass(frozen=True)
class TestAppResult:
    ok: bool
    """Load succeeded, no action errored, no assert was falsy, and no
    Content-Security-Policy violation stopped code running.

    That last clause is not bookkeeping: reporting a refused script while
    still printing PASS would leave the false green intact one layer up.
    A refused image or font stays a warning — a blemish on a page that
    otherwise works."""

    results: tuple[ActionResult, ...] = ()
    console: tuple[str, ...] = ()
    page_errors: tuple[str, ...] = ()
    captures: tuple[Capture, ...] = ()
    """The pages the run captured, in capture order: the screenshots
    its actions asked for, a grid's tiled frames, the page at a failure.
    Nothing is written to the workspace."""

    rejected: tuple[str, ...] = ()
    """Requests the harness refused (absolute paths, blocked scripts),
    each with WHY and the fix — the browser console only shows the
    symptom (a truncated JSON parse error, an anonymous ERR_FAILED)."""

    load_error: str | None = None

    bound: tuple[tuple[str, str], ...] = ()
    """The run's binding (``check_bind``): what its requests' handlers
    read in place of what. Reported so a run against a test store
    never passes for one against the live one."""

    failed_requests: tuple[str, ...] = ()
    """Requests the app answered with an error status, ``"GET
    missing.js -> 404"``, each with its handler's diagnostics (the
    traceback of a handler that raised) indented beneath it, and each
    once with a count when repeated. The browser's console reports
    these without saying which; an API call a check expects to fail is
    here too, and is not a failure of the run by itself."""

    log: tuple[str, ...] | None = None
    """The run's whole log when it asked for one (``log=True``): every
    ``/api`` request as ``"GET api/scores -> 200"``, with what its
    handler printed or raised just above it, in the order they were
    answered. ``None`` when the run did not ask."""

    environment: str | None = None
    """Selected execution environment, if the workspace opted in."""

    def __bool__(self) -> bool:
        return self.ok

    def to_dict(self) -> dict[str, Any]:
        """The result as JSON-safe data: what a worker that ran the
        verification sends its owner, captures included (base64).
        :meth:`from_dict` gives back an equal result, so
        :func:`render_test_app` reads it exactly as it reads a direct
        run's."""
        return {
            "ok": self.ok,
            "results": [r.to_dict() for r in self.results],
            "console": list(self.console),
            "page_errors": list(self.page_errors),
            "captures": [
                {"name": c.name, "png": base64.b64encode(c.png).decode("ascii")}
                for c in self.captures
            ],
            "rejected": list(self.rejected),
            "load_error": self.load_error,
            "bound": [list(pair) for pair in self.bound],
            **({"environment": self.environment} if self.environment else {}),
            "failed_requests": list(self.failed_requests),
            "log": None if self.log is None else list(self.log),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TestAppResult":
        """The result :meth:`to_dict` encoded. A key it does not know is
        ignored and a missing one takes its default, so an owner and a
        worker a release apart still read each other."""
        return cls(
            ok=bool(data["ok"]),
            results=tuple(ActionResult.from_dict(r) for r in data.get("results", ())),
            console=tuple(data.get("console", ())),
            page_errors=tuple(data.get("page_errors", ())),
            captures=tuple(
                Capture(str(c["name"]), base64.b64decode(c["png"]))
                for c in data.get("captures", ())
            ),
            rejected=tuple(data.get("rejected", ())),
            load_error=data.get("load_error"),
            bound=tuple((str(a), str(b)) for a, b in data.get("bound", ())),
            environment=data.get("environment"),
            failed_requests=tuple(data.get("failed_requests", ())),
            log=None if data.get("log") is None else tuple(data["log"]),
        )


# ---------------------------------------------------------------------------
# the drive: a spec out, a report back
# ---------------------------------------------------------------------------

#: Resource types a run accepts from ANY https host, over and above what
#: the served policy names. Data apps legitimately pull map tiles,
#: remote imagery and third-party APIs, and the derived policy is
#: written wide for exactly those — so verification has to be too, or an
#: app verifies red and serves fine.
_OPEN_HTTPS_TYPES = ("image", "xhr", "fetch", "stylesheet", "font")


def coerce_bind(bind: Any) -> "dict[str, str] | None":
    """A tool's ``bind`` argument as a mapping, or ``None`` for none.
    Models send an object as a JSON string as often as not, so a string
    is parsed rather than refused."""
    if bind is None or (isinstance(bind, str) and not bind.strip()):
        return None
    if isinstance(bind, str):
        try:
            bind = json.loads(bind)
        except ValueError as e:
            raise ValueError(f'bind must be an object like {{"db": "testdb"}}: {e}')
    if not isinstance(bind, Mapping):
        raise ValueError(
            f'bind must be an object like {{"db": "testdb"}}, not {type(bind).__name__}'
        )
    return dict(bind)


def coerce_log(log: Any) -> bool:
    """A tool's ``log`` argument as a flag. Models send ``"true"`` as
    often as ``true``, so the two spellings of each answer are taken."""
    if log is None:
        return False
    if isinstance(log, bool):
        return log
    if isinstance(log, str) and log.strip().lower() in ("true", "false", ""):
        return log.strip().lower() == "true"
    raise ValueError(f"log must be true or false, not {log!r}")


#: The answer to a request the run is over for: it never reaches a
#: handler, and its page is gone, so nobody reads it.
_DECLINED = WireResponse(503, b"", "text/plain")


def _serve(
    runtime: "AppRuntime",
    csp: str,
    bind: tuple[tuple[str, str], ...] = (),
    failed: "list[tuple[str, tuple[str, ...]]] | None" = None,
    run_over: "threading.Event | None" = None,
    run_log: "list[str] | None" = None,
) -> Any:
    """How the app is served for a run: the same ``dispatch`` the curl
    builtin and the published router use. This is the invariant the
    driver seam is for — what verifies green is served by the code that
    will serve the visitor. ``bind`` is the run's binding, applied to
    its own requests only (see ``check_bind``).

    Each request is dispatched with a log of its own, so its handler's
    diagnostics are the run's to report and go nowhere else. ``failed``
    collects every request answered with an error status, by path, with
    those diagnostics: the browser's console says only "Failed to load
    resource: 404", and the report names what it was and why.
    ``run_log``, when given, collects every ``/api`` request's line with
    its diagnostics above it, in the order they were answered."""
    binding = dict(bind)
    lock = threading.Lock()

    def serve(method: str, url: str, body: bytes, headers: Any) -> Any:
        request = make_request(method, url, body=body, headers=filter_headers(headers))
        said: list[str] = []
        if run_over is None:
            wire = runtime.dispatch(request, bind=binding, log=said.append)
        elif runtime.frozen:
            # Frozen dispatch takes no lock and runs requests side by
            # side, so a request is declined only if it starts late.
            if run_over.is_set():
                return _DECLINED
            wire = runtime.dispatch(request, bind=binding, log=said.append)
        else:
            # Decided under the lock dispatch then takes again (an
            # RLock): a request still waiting for it when the run ended,
            # behind another workspace call, never reaches a handler,
            # so nothing it would write lands after the result.
            with runtime.workspace.lock:
                if run_over.is_set():
                    return _DECLINED
                wire = runtime.dispatch(request, bind=binding, log=said.append)
        # Verification must see the wire the router would produce, so
        # the same response-header allowlist applies: a handler setting
        # Set-Cookie or Access-Control-Allow-Origin has to fail HERE
        # rather than depend on a header it will never be served.
        out = filter_response_headers(wire.headers)
        # Send the SERVED policy on HTML. Interception reproduces a
        # policy's ORIGIN rules, but a policy also governs BEHAVIOUR —
        # eval, new Function, blob workers, blob module scripts — and
        # none of those involve a request to intercept. Without the real
        # header those pass here and fail only once published, silently:
        # a blocked blob script never throws into the page, so a
        # try/catch around it sees nothing. It is the CONFIGURED policy,
        # assigned rather than deferred, because that is what the app
        # will be served.
        if csp and wire.content_type.startswith("text/html"):
            out["content-security-policy"] = csp
        path = url[len(_BASE_URL) :] if url.startswith(_BASE_URL) else url
        path = path.lstrip("/")  # as the page names it, relative
        line = f"{method.upper()} {path or 'index.html'} -> {wire.status}"
        if run_log is not None:
            with lock:  # a request's diagnostics stay above its own line
                run_log.extend(said)
                if request.path.startswith("/api/"):
                    run_log.append(line)
        if failed is not None and wire.status >= 400:
            failed.append((line, tuple(said)))
        return replace(wire, headers=out)

    return serve


#: How much longer than a handler's own per-request limit a run that has
#: ended waits for the next of the requests its page left behind: a
#: handler's ``request_deadline`` when it has one, which nothing pauses,
#: and its ``request_timeout`` otherwise.
_DRAIN_MARGIN_MS = 5_000


def _per_request_ms(config: "AppsConfig") -> int:
    limit = config.request_deadline
    if limit is None:
        limit = config.request_timeout
    return int(limit * 1000)


def build_spec(
    runtime: "AppRuntime",
    actions: list[dict[str, Any]] | None,
    *,
    viewport: str | dict[str, int] = "desktop",
    max_screenshots: int = 5,
    load_timeout_ms: int = 10_000,
    action_timeout_ms: int = 5_000,
    assert_timeout_ms: int = 2_000,
    eval_timeout_ms: int = 10_000,
    run_timeout_ms: int = 60_000,
    settle_cap: float = 5.0,
    bind: tuple[tuple[str, str], ...] = (),
    failed: "list[tuple[str, tuple[str, ...]]] | None" = None,
    cancelled: "Callable[[], bool] | None" = None,
    run_over: "threading.Event | None" = None,
    run_log: "list[str] | None" = None,
) -> DriveSpec:
    """Everything one run has been decided to be, before a browser is
    involved.

    Every wait is bounded: an action waits ``action_timeout_ms`` for its
    element, an ``eval`` gets ``eval_timeout_ms`` to settle, and the run
    as a whole stops at ``run_timeout_ms`` and reports what it has.
    ``cancelled`` stops it the same way when it answers true. A run that
    has ended waits for the requests its page left with the handlers,
    so what they write lands before the result does. It waits while they
    keep finishing, and gives up once none has finished in the handlers'
    own time limit plus a margin. Given ``run_over``, a request that has
    not reached a handler when the run ends is declined and never runs.
    ``failed`` and ``run_log`` collect what the run's requests said (see
    :func:`_serve`).
    """
    vp = coerce_viewport(viewport)
    # One declaration (AppsConfig.script_hosts) drives interception AND
    # the served CSP: what verifies headlessly matches what serves.
    from .serve import resolve_csp

    csp = resolve_csp(runtime.config)
    # Interception must agree with the policy actually enforced. With
    # the derived policy these are the same list; with a custom one, its
    # script origins join in, so a host the served policy allows is not
    # aborted (a false red, and the same divergence pointed the other
    # way).
    script_hosts = tuple(
        dict.fromkeys((*runtime.config.script_hosts, *csp_script_origins(csp)))
    )
    # A run whose first action is a goto opens that page (DriveSpec.start)
    # rather than loading the index only to leave it.
    first = actions[0] if actions else None
    start = (
        str(first["goto"]).lstrip("/")
        if isinstance(first, dict) and "goto" in first
        else ""
    )
    return DriveSpec(
        serve=_serve(runtime, csp, bind, failed, run_over, run_log),
        base_url=_BASE_URL,
        actions=tuple(actions or ()),
        start=start,
        width=vp["width"],
        height=vp["height"],
        csp=csp,
        script_hosts=script_hosts,
        open_https_types=_OPEN_HTTPS_TYPES,
        load_timeout_ms=load_timeout_ms,
        action_timeout_ms=action_timeout_ms,
        assert_timeout_ms=assert_timeout_ms,
        eval_timeout_ms=eval_timeout_ms,
        run_timeout_ms=run_timeout_ms,
        cancelled=cancelled,
        run_over=run_over,
        drain_timeout_ms=_per_request_ms(runtime.config) + _DRAIN_MARGIN_MS,
        settle_cap_ms=int(settle_cap * 1000),
        max_screenshots=max_screenshots,
        off_base_body=_ABSOLUTE_PATH_HINT,
    )


def _refusal_note(refusal: Refusal, spec: DriveSpec) -> str:
    """One thing the page did not get, phrased as the fix. The browser
    console only shows the symptom (a truncated JSON parse error, an
    anonymous ERR_FAILED)."""
    if refusal.kind == "off-base":
        return (
            f"{refusal.url} -> 404: absolute path (apps serve under "
            "a prefix — use relative URLs: fetch('api/x'), not "
            "fetch('/api/x'))"
        )
    if refusal.kind == "policy":
        return csp_note(refusal.directive, refusal.url, spec.script_hosts)
    if refusal.kind == "script":
        return blocked_script_note(refusal.url, spec.script_hosts)
    if spec.csp:
        # Name the directive that would have to allow it: the fix is a
        # source on that directive, and a note saying only "blocked"
        # sends the repair looking at the app.
        return (
            f"{refusal.url} -> blocked ({refusal.resource_type}: not "
            "permitted by the served policy's "
            f"{csp_directive_for(refusal.resource_type)}; https hosts "
            "are allowed, anything else needs AppsConfig.csp_extend "
            "or csp)"
        )
    return f"{refusal.url} -> blocked ({refusal.resource_type}; https-only environment)"


def _action_value(action: dict[str, Any], outcome: ActionOutcome) -> str | None:
    """The action's result as the agent reads it. ``eval`` is repr'd
    because it answers with a VALUE — a count, an attribute, a computed
    style — and ``'2'`` and ``2`` are different answers."""
    if "assert" in action:
        return str(outcome.value)
    if "eval" in action:
        return repr(outcome.value)
    value = outcome.value
    return value if value is None or isinstance(value, str) else str(value)


def _action_result(
    action: dict[str, Any], outcome: ActionOutcome, told: Mapping[str, str]
) -> ActionResult:
    """One action's result as the agent reads it, a capture the driver
    quotes told by its number (``capture 2``): a screenshot's own value,
    and the page at a failure (:data:`~nontainer.apps.driver.LAST_LOOK`).
    Nothing else is rewritten: a read, an eval or an error can quote the
    page, whatever it says."""
    value = _action_value(action, outcome)
    if "screenshot" in action and value in told:
        value = told[value]
    error = outcome.error
    if error:
        head, sep, name = error.rpartition(LAST_LOOK)
        if sep and name in told:
            error = f"{head}{sep}{told[name]}"
    return ActionResult(outcome.index, action, ok=outcome.ok, value=value, error=error)


#: How many lines of one diagnostic a failed request carries in the
#: result: the end of a traceback, where the error and the agent's own
#: frames are. The run's whole log (``log=True``) carries them all.
_DIAGNOSTIC_LINES = 15


def _failure(line: str, said: tuple[str, ...]) -> str:
    """A failed request's entry: its line, with each diagnostic its
    handler left indented beneath it, the long ones cut to their end."""
    parts = [line]
    for message in said:
        rows = message.splitlines()
        if len(rows) > _DIAGNOSTIC_LINES:
            cut = len(rows) - _DIAGNOSTIC_LINES + 1
            rows = [rows[0], f"… {cut} lines …", *rows[-(_DIAGNOSTIC_LINES - 2) :]]
        parts.extend(f"  {row}" for row in rows)
    return "\n".join(parts)


def build_result(
    runtime: "AppRuntime",
    spec: DriveSpec,
    report: DriveReport,
    bound: tuple[tuple[str, str], ...] = (),
    failed: "list[tuple[str, tuple[str, ...]]] | None" = None,
    run_log: "list[str] | None" = None,
) -> TestAppResult:
    """One report, read against the workspace it ran on: stacks
    annotated with the agent's own source, refusals phrased as fixes,
    captures numbered, and the one verdict the agent acts on."""
    rejected: dict[str, None] = {}  # ordered de-dupe
    blocked_code = False  # a policy refusal that stopped code running
    relocatable = True  # an absolute url is always an app bug
    for refusal in report.refusals:
        if refusal.kind == "off-base":
            relocatable = False
        elif refusal.kind == "policy" and blocks_code(refusal.directive):
            blocked_code = True
        rejected.setdefault(_refusal_note(refusal, spec))
    captures = tuple(
        Capture(name, png) for name, png in report.screenshots.items() if png
    )
    told = {c.name: f"capture {i}" for i, c in enumerate(captures, 1)}
    page_errors = _annotate_page_errors(runtime, report.page_errors)
    console = tuple(line if n == 1 else f"{line} (x{n})" for line, n in report.console)
    failed_requests = _failed_requests(failed)
    log = None if run_log is None else tuple(run_log)
    # A report that did not load is a load failure whether or not the
    # driver phrased one: the verdict below reads actions, and a page
    # that never loaded has none to read, which must not pass as green.
    if report.load_error is not None or not report.loaded:
        return TestAppResult(
            ok=False,
            console=console,
            page_errors=page_errors,
            captures=captures,
            rejected=tuple(rejected),
            load_error=report.load_error or "the page did not load",
            bound=bound,
            failed_requests=failed_requests,
            log=log,
        )
    results = tuple(
        _action_result(spec.actions[outcome.index], outcome, told)
        for outcome in report.actions
    )
    return TestAppResult(
        # A run whose code was refused is not a PASS: reporting a
        # refused script while still printing PASS would leave the false
        # green intact one layer up.
        ok=all(r.ok for r in results)
        and not page_errors
        and not blocked_code
        and relocatable,
        results=results,
        console=console,
        page_errors=page_errors,
        captures=captures,
        rejected=tuple(rejected),
        bound=bound,
        failed_requests=failed_requests,
        log=log,
    )


def _failed_requests(
    failed: "list[tuple[str, tuple[str, ...]]] | None",
) -> tuple[str, ...]:
    """Each failed request once, in first-seen order, with ``(xN)``
    when repeated and the first one's diagnostics beneath it. A page
    that polls a broken endpoint fails it the same way each time, and
    each traceback names its own execution, so the request line is what
    identifies a repeat."""
    first: dict[str, tuple[str, ...]] = {}
    counts: dict[str, int] = {}
    for line, said in failed or ():
        first.setdefault(line, said)
        counts[line] = counts.get(line, 0) + 1
    return tuple(
        _failure(line if counts[line] == 1 else f"{line} (x{counts[line]})", said)
        for line, said in first.items()
    )


def _driver_failed(driver: Any, error: Exception) -> DriveReport:
    """A driver that could not run at all is a load error, not a raise:
    test_app answers with a result for app problems and for browser
    problems alike."""
    return DriveReport(load_error=f"{type(driver).__name__} failed: {error}")


def run_test_app(
    runtime: "AppRuntime",
    actions: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> TestAppResult:
    """Blocking entry: drive the app and read the report against the
    workspace. A browser/launch failure comes back as ``load_error``
    (test_app never raises for app problems); a driver whose dependency
    is missing raises ImportError. ``log=True`` keeps the run's whole
    log in the result (:attr:`TestAppResult.log`)."""
    name = kwargs.pop("environment", None)
    if name is None:
        name = runtime.config.test_environment
    with runtime._selected(name) as selected:
        result = _run_test_app(selected, actions, **kwargs)
    return replace(result, environment=name) if name else result


def _run_test_app(
    runtime: "AppRuntime", actions: list[dict[str, Any]] | None, **kwargs: Any
) -> TestAppResult:
    bound = check_bind(runtime, kwargs.pop("bind", None))
    run_log: list[str] | None = [] if kwargs.pop("log", False) else None
    failed: list[tuple[str, tuple[str, ...]]] = []
    driver = pick_driver(runtime.config, runtime.workspace)
    run_over = threading.Event()
    spec = build_spec(
        runtime,
        actions,
        bind=bound,
        failed=failed,
        run_over=run_over,
        run_log=run_log,
        **kwargs,
    )
    try:
        report = driver.run(spec)
    except ImportError:
        raise
    except Exception as e:
        report = _driver_failed(driver, e)
    finally:
        run_over.set()  # whatever the driver did, the run is over
    return build_result(runtime, spec, report, bound, failed, run_log)


async def arun_test_app(
    runtime: "AppRuntime",
    actions: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> TestAppResult:
    """Async entry for event-loop hosts (MCP): awaits the drive without
    burning a waiting thread, and reads the report in a thread —
    assembly touches the workspace under its lock, which is not the
    caller's loop's business to block on."""
    name = kwargs.pop("environment", None)
    if name is None:
        name = runtime.config.test_environment
    with runtime._selected(name) as selected:
        result = await _arun_test_app(selected, actions, **kwargs)
    return replace(result, environment=name) if name else result


async def _arun_test_app(
    runtime: "AppRuntime", actions: list[dict[str, Any]] | None, **kwargs: Any
) -> TestAppResult:
    bound = check_bind(runtime, kwargs.pop("bind", None))
    run_log: list[str] | None = [] if kwargs.pop("log", False) else None
    failed: list[tuple[str, tuple[str, ...]]] = []
    driver = pick_driver(runtime.config, runtime.workspace)
    run_over = threading.Event()
    spec = build_spec(
        runtime,
        actions,
        bind=bound,
        failed=failed,
        run_over=run_over,
        run_log=run_log,
        **kwargs,
    )
    try:
        report = await adrive(driver, spec)
    except ImportError:
        raise
    except Exception as e:
        report = _driver_failed(driver, e)
    finally:
        run_over.set()  # whatever the driver did, the run is over
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None, build_result, runtime, spec, report, bound, failed, run_log
    )


def _console_excerpt(console: tuple[str, ...], tail: int = 10) -> list[str]:
    """The last few lines, plus any earlier error/warning they buried.

    A chatty page pushes the one line that explains the failure out of a
    plain tail — and console noise is exactly what a chatty page has a
    lot of. Errors keep their chronological position; they are simply
    not allowed to fall off the end."""
    kept = list(console[-tail:])
    earlier = [
        line
        for line in console[:-tail]
        if line.startswith(("[error]", "[warning]")) and line not in kept
    ]
    if not earlier:
        return kept
    promoted = earlier[-5:]
    # Count what is actually missing from the output, not what fell out
    # of the tail: the promoted lines are on screen. A diagnostic that
    # overstates its own elision is one an agent cannot reason from.
    omitted = len(console) - len(kept) - len(promoted)
    middle = [f"… {omitted} more lines …"] if omitted > 0 else []
    return [*promoted, *middle, *kept]


def render_test_app(result: TestAppResult) -> str:
    """The text the agent reads. The captures travel beside it as
    images, in the order this text numbers them."""
    parts: list[str] = [f"test_app: {'PASS' if result.ok else 'FAIL'}"]
    if result.environment:
        parts.append(f"[environment: {result.environment}]")
    if result.bound:
        swaps = ", ".join(f"{name} as {other}" for name, other in result.bound)
        parts.append(
            f"(this run's handlers read {swaps}: what it wrote is there, not in "
            "the real one)"
        )
    if result.load_error:
        parts.append(f"[load error] {result.load_error}")
    for r in result.results:
        if isinstance(r.action, dict) and r.action:
            key, val = next(iter(r.action.items()))
            desc = f"{key}({val!r})"
        else:
            desc = repr(r.action)
        line = f"  {r.index}. {desc}: {'ok' if r.ok else 'FAILED'}"
        if r.value not in (None, "None"):
            line += f" -> {r.value}"
        if r.error:
            line += f" [{r.error}]"
        parts.append(line)
    if result.captures:
        n = len(result.captures)
        parts.append(
            "captures: capture 1 (one image)"
            if n == 1
            else f"captures: capture 1 to capture {n} ({n} images, in this order)"
        )
    if result.rejected:
        parts.append("[rejected requests]\n" + "\n".join(result.rejected))
    if result.failed_requests:
        parts.append("[failed requests]\n" + "\n".join(result.failed_requests))
    if result.page_errors:
        parts.append("[page errors]\n" + "\n".join(result.page_errors))
    if result.console:
        parts.append("[console tail]\n" + "\n".join(_console_excerpt(result.console)))
    if result.log is not None:
        parts.append(
            "[run log]\n" + "\n".join(result.log)
            if result.log
            else "[run log] no request reached the app's api"
        )
    return "\n".join(parts)
