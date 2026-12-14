"""The ``ws-curl`` terminal builtin: the agent's fast inner loop.

``ws-curl [-X METHOD] [-d BODY] [-H 'K: V']... URL`` hits the dispatch
directly — no server, no browser. Body → stdout (composes in
pipelines: ``ws-curl $APP_ORIGIN/api/scores | jq .``); status >= 400 reads as a
response unless ``-f/--fail`` turns it into exit code 22 with
``HTTP <status>`` on stderr (real curl's convention). What the handler
logged (its traceback, what it printed, a note about the endpoint) goes
to stderr too, so a failing endpoint shows why in the same call.

Real-curl reflexes are absorbed rather than rejected: ``-i`` prints
the status line + headers, ``-o FILE`` writes the body to the
workspace fs, ``-w`` substitutes ``%{http_code}``/``%{size_download}``,
``-L`` follows redirects within the app, and network-only spellings
that change nothing observable (``-s``, ``-k``, ...) are silent
no-ops. What WOULD change the response (``-v``, ``--max-time``) is
refused outright — an agent debugging its app shouldn't discover our
flag surface by silent failure.
"""

from __future__ import annotations

from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

from ..wscurl import FERRY
from ..wsverb import abspath, tag
from .contract import is_text_type, make_request

if TYPE_CHECKING:
    from .dispatch import AppRuntime

# Silent no-ops: no network, no TLS, no globbing, no IPv6 here, so
# these change nothing observable and are swallowed.
_SILENT_NOOP = {
    "-s",
    "--silent",
    "-S",
    "--show-error",
    "-k",
    "--insecure",
    "-g",
    "--globoff",
    "--compressed",
    "-4",
    "-6",
}
# Refused: honoring these WOULD change the response the agent sees
# (timeouts, verbose chatter), and this shell cannot honor them — use
# real curl where the shell provides it.
_REFUSED = {
    "-v",
    "--verbose",
}
_REFUSED_VALUED = {
    "--max-time",
    "--connect-timeout",
    "-m",
    "--retry",
}

_JSON_FILE_LIMIT = 1024 * 1024

_HELP = """Usage: ws-curl [options] $APP_ORIGIN/path
Dispatch directly to the workspace app without a network connection.

  -X METHOD         Override GET (POST with a request body)
  -d, --data BODY   Send literal data
  --json JSON       Send JSON with JSON content-type and accept headers
  --json @file      Read up to 1 MiB from a workspace file relative to cwd
  -H 'Name: value'  Set a request header (repeatable)
  -A USER_AGENT     Set the user agent
  -i, --include     Include response status and headers
  -o, --output FILE Save the response body in the workspace
  -w, --write-out F Print a format with %{http_code} or %{size_download}
  -f, --fail        Exit 22 on HTTP errors
  -L, --location    Follow up to five redirects within the app
  --env NAME        Select a configured test environment for this request
  --bind NAME=OTHER Substitute a binding for this request (repeatable)
  -h, --help        Show this help
"""

_SUPPORTED = (
    "supported: -X -d/--data --json -H -A -i -o -w -f -L --bind NAME=OTHER "
    "(plus silent "
    "no-ops: -s -S -k -g --compressed -4 -6) — this command dispatches "
    "straight into the workspace app; there is no network"
)


def _strip_origin(url: str, extra_host: str | None = None) -> str | None:
    """localhost http(s) URLs to their path; ``None`` for anything
    genuinely external. Any localhost port matches — no listener
    exists, so the port is fictional; the host is what matters. The
    configured origin's host is accepted too, so the taught
    ``$APP_ORIGIN`` form works for embedders that set one."""
    if url.startswith("//"):
        url = "http:" + url
    if url.startswith(("http://", "https://")):
        from urllib.parse import urlsplit

        parts = urlsplit(url)
        allowed = {"localhost", "127.0.0.1"}
        if extra_host:
            allowed.add(extra_host)
        if (parts.hostname or "") not in allowed:
            return None
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        return path
    if not url.startswith("/"):
        url = "/" + url
    return url


def _resolve_redirect(
    path: str, location: str, extra_host: str | None = None
) -> str | None:
    """A redirect Location to the next request path; ``None`` when it
    leaves the app (refused like any external URL). Location resolves
    as a URL reference against the request path — so ``?page=2`` keeps
    it and ``../sibling`` walks it — while absolute URLs strip to
    their path when same-origin, any port."""
    if location.startswith(("http://", "https://", "//")):
        return _strip_origin(location, extra_host)
    from urllib.parse import urljoin, urlsplit

    parts = urlsplit(urljoin(f"http://localhost{path}", location))
    ref = parts.path or "/"
    if parts.query:
        ref += "?" + parts.query
    return ref


def make_curl_command(runtime: "AppRuntime") -> Any:
    def curl(ctx: Any) -> Any:
        from termish import CommandResult

        method = None
        body = b""
        json_body = False
        headers: dict[str, str] = {}
        url = None
        include_headers = False
        out_file = None
        write_fmt = None
        fail = False
        follow = False
        bind: dict[str, str] = {}
        environment = None

        args = list(ctx.args)
        i = 0
        while i < len(args):
            a = args[i]
            if a in ("-h", "--help"):
                ctx.stdout.write(_HELP)
                return None
            if a == "-X" and i + 1 < len(args):
                method = args[i + 1]
                i += 2
            elif a in ("-d", "--data", "--data-raw", "--data-binary") and i + 1 < len(
                args
            ):
                # repeated -d concatenates with '&', like real curl
                chunk = args[i + 1].encode()
                body = body + b"&" + chunk if body else chunk
                i += 2
            elif a == "--json" and i + 1 < len(args):
                json_body = True
                value = args[i + 1]
                if value.startswith("@"):
                    ws = runtime.workspace
                    path = abspath(ctx.fs.getcwd(), value[1:])
                    if value in ("@", "@-") or not path.startswith(
                        ws.root.rstrip("/") + "/"
                    ):
                        return CommandResult(
                            exit_code=2,
                            stderr="ws-curl: --json @file requires a workspace file\n",
                        )
                    try:
                        body = ws.files.read(path, size=_JSON_FILE_LIMIT + 1)
                    except (OSError, ValueError):
                        return CommandResult(
                            exit_code=26, stderr=f"ws-curl: cannot read {value[1:]!r}\n"
                        )
                    if len(body) > _JSON_FILE_LIMIT:
                        return CommandResult(
                            exit_code=26, stderr="ws-curl: --json file exceeds 1 MiB\n"
                        )
                else:
                    body = value.encode()
                headers["content-type"] = "application/json"
                headers.setdefault("accept", "application/json")
                i += 2
            elif a in ("-A", "--user-agent") and i + 1 < len(args):
                headers["user-agent"] = args[i + 1]
                i += 2
            elif a in ("-f", "--fail"):
                fail = True
                i += 1
            elif a in ("-L", "--location"):
                follow = True
                i += 1
            elif a == "-H" and i + 1 < len(args):
                if ":" in args[i + 1]:
                    k, v = args[i + 1].split(":", 1)
                    headers[k.strip().lower()] = v.strip()
                i += 2
            elif a in ("-i", "--include"):
                include_headers = True
                i += 1
            elif a == "--env" and i + 1 < len(args):
                if environment is not None:
                    return CommandResult(
                        exit_code=2, stderr="ws-curl: pass --env only once\n"
                    )
                environment = args[i + 1]
                if environment not in ("live", runtime.config.test_environment):
                    return CommandResult(
                        exit_code=2,
                        stderr=f"ws-curl: unknown environment {environment!r}\n",
                    )
                i += 2
            elif a == "--bind" and i + 1 < len(args):
                # handlers read the host object OTHER where they read
                # NAME, for this request (test_app's bind, in curl's
                # shape); repeatable
                name, eq, other = args[i + 1].partition("=")
                if not eq:
                    return CommandResult(
                        exit_code=2,
                        stderr=f"ws-curl: --bind takes NAME=OTHER, not {args[i + 1]!r}\n",
                    )
                bind[name.strip()] = other.strip()
                i += 2
            elif a in ("-o", "--output") and i + 1 < len(args):
                out_file = args[i + 1]
                i += 2
            elif a in ("-w", "--write-out") and i + 1 < len(args):
                write_fmt = args[i + 1]
                i += 2
            elif a in _SILENT_NOOP:
                i += 1
            elif a in _REFUSED:
                return CommandResult(
                    exit_code=2,
                    stderr=(
                        f"ws-curl: {a} is not supported here; use real curl "
                        f"where the shell provides it ({_SUPPORTED})\n"
                    ),
                )
            elif a in _REFUSED_VALUED and i + 1 < len(args):
                return CommandResult(
                    exit_code=2,
                    stderr=(
                        f"ws-curl: {a} is not supported here; use real curl "
                        f"where the shell provides it ({_SUPPORTED})\n"
                    ),
                )
            elif not a.startswith("-"):
                url = a
                i += 1
            else:
                return CommandResult(
                    exit_code=2,
                    stderr=f"ws-curl: unknown flag {a} ({_SUPPORTED})\n",
                )

        if url is None:
            return CommandResult(
                exit_code=2, stderr=f"ws-curl: no URL ({_SUPPORTED})\n"
            )
        origin = runtime.config.origin
        from urllib.parse import urlsplit as _urlsplit

        origin_host = (
            _urlsplit(origin).hostname
            if origin.startswith(("http://", "https://"))
            else None
        )
        was_origin = url.startswith(("http://", "https://"))
        url = _strip_origin(url, origin_host)
        if url is None:
            # The single most expensive discovery an agent can make by
            # trial and error — say it outright instead (curl exit 6:
            # could not resolve host).
            return CommandResult(
                exit_code=6,
                stderr="ws-curl: external URLs are unreachable — this command "
                "dispatches only into the workspace app (try: ws-curl "
                "$APP_ORIGIN/api/...). The workspace has no internet access; "
                "BROWSER-side code may load scripts from the CDN "
                f"allowlist ({', '.join(runtime.config.script_hosts)}).\n",
            )
        notes: list[str] = []
        if not was_origin:
            # Bare paths keep working for one release, noisily: the
            # canonical form names the origin.
            notes.append(
                f"ws-curl: prefer {origin}/api/... over bare paths (deprecated)"
            )
        try:
            run = (
                runtime._selected(environment)
                if environment is not None
                else nullcontext(runtime)
            )
            with run as selected:
                explicit_method = method is not None
                if method is None:
                    method = "POST" if body or json_body else "GET"
                if environment is not None or (
                    runtime.config.test_environment and method.upper() != "GET"
                ):
                    notes.append(f"ws-curl: environment {environment or 'live'}")
                # Unbound, the request is what it always was; a binding asked
                # for is checked first, so a name nothing binds is refused
                # before the handler runs.
                binding: tuple[tuple[str, str], ...] = ()
                if bind:
                    from .testapp import check_bind

                    binding = check_bind(selected, bind)
                if binding:
                    # said every time, so a bound request never reads as one
                    # against what the session binds
                    swaps = ", ".join(f"{n} as {o}" for n, o in binding)
                    notes.append(f"ws-curl: handlers read {swaps}")
                hops = 0
                while True:
                    request = make_request(method, url, body=body, headers=headers)
                    # Each request's diagnostics come back here rather than
                    # going to the runtime's log: the agent reads them on
                    # stderr, in this call's output.
                    said: list[str] = []
                    resp = selected.dispatch(
                        request,
                        bind=dict(binding) if binding else None,
                        log=said.append,
                    )
                    notes.extend(said)
                    if (
                        not follow
                        or resp.status not in (301, 302, 303, 307, 308)
                        or hops >= 5
                    ):
                        break
                    location = resp.headers.get("location")
                    if not location:
                        break
                    nxt = _resolve_redirect(url, location, origin_host)
                    if nxt is None:
                        return CommandResult(
                            exit_code=6,
                            stderr="ws-curl: redirect outside the workspace app is "
                            "unreachable — the app has no internet access.\n",
                        )
                    url = nxt
                    if (
                        resp.status in (301, 302, 303)
                        and method == "POST"
                        and not explicit_method
                    ):
                        # curl's convention: an inferred POST (from -d) becomes
                        # a GET on these statuses; only explicit -X POST — and
                        # always 307/308 — resend the body.
                        method = "GET"
                        body = b""
                    hops += 1

        except (ValueError, PermissionError) as exc:
            return CommandResult(exit_code=2, stderr=f"ws-curl: {exc}\n")

        if include_headers:
            ctx.stdout.write(f"HTTP/1.1 {resp.status}\n")
            shown = dict(resp.headers)
            shown.setdefault("content-type", resp.content_type)
            for k, v in shown.items():
                ctx.stdout.write(f"{k}: {v}\n")
            ctx.stdout.write("\n")

        if out_file is not None:
            path = out_file
            ctx.fs.write(abspath(ctx.fs.getcwd(), path), resp.content)
        else:
            # The body goes out as bytes. Decoding it to write it back
            # would turn every byte that is not valid UTF-8 into U+FFFD,
            # so `ws-curl $APP_ORIGIN/logo.png > logo.png` would write a
            # transliteration of the PNG rather than the PNG. Flush
            # first: a header block written above is text, and the two
            # views of one stream must land in the order they were
            # written.
            ctx.stdout.flush()
            ctx.stdout.buffer.write(resp.content)
            # The terminating newline is a convenience for a transcript
            # of text, and a payload that is not text has no lines to
            # terminate — adding a byte to it would corrupt the file it
            # was redirected into. The media type decides, never the
            # bytes: a blob can be valid UTF-8 and still be a blob.
            if (
                resp.content
                and is_text_type(resp.content_type)
                and not resp.content.endswith(b"\n")
            ):
                ctx.stdout.buffer.write(b"\n")

        if write_fmt is not None:
            out = (
                write_fmt.replace("%{http_code}", str(resp.status))
                .replace("%{size_download}", str(len(resp.content)))
                .replace("\\n", "\n")
                .replace("\\t", "\t")
            )
            ctx.stdout.write(out)
            if out and not out.endswith("\n"):
                ctx.stdout.write("\n")

        if resp.status >= 400 and fail:
            # --fail honored (real curl's convention): without it the
            # response reads as a response, status line and all.
            err = f"HTTP {resp.status}"
            stderr = "\n".join([err, *notes]) if notes else err
            return CommandResult(exit_code=22, stderr=stderr + "\n")
        if notes:
            # Exit-0 stderr rides the transcript on both rungs (termish
            # merges it; the dud guest re-emits it), so the deprecation
            # teaches exactly where the old habit runs. Terminated: on
            # the dud rung the transcript merges both streams, and an
            # unterminated line would glue onto whatever prints next.
            return CommandResult(exit_code=0, stderr="\n".join(notes) + "\n")
        return None

    curl.__doc__ = (
        "Test your app's endpoints without a server: "
        "ws-curl [-X METHOD] [-d BODY] [-i] [-o FILE] [-w '%{http_code}'] "
        "[--bind NAME=OTHER] URL "
        "(e.g. ws-curl $APP_ORIGIN/api/scores?limit=3)"
    )
    # Tags OUR registration and carries the ferry spec: the dud relay
    # fronts only the framework command under this name, and reads from
    # the spec which of these arguments are paths.
    return tag(curl, FERRY)
