# Apps and unit tests — API reference

Part of the [API reference](../api.md).

## Apps (`nontainer.apps`, serving/test_app need the `[apps]` extra)

Design doc: [apps.md](../apps.md).

Apps is an **extension**, not a workspace feature. `Workspace`,
`Store.open` and `nontainer.workspace()` take no `AppsConfig` and know
nothing about handlers; `enable_apps(ws, config)` wires everything in
afterwards through the surface any extension may use —
`ws.runtime.register_command` for `ws-curl`, `ws.runtime.env` for
`$APP_ORIGIN`, `ws.runtime.exec_python(view=...)` for handler dispatch,
and `ws.lock` where its work mutates. No private attribute of
`Workspace` is reachable from `nontainer/apps/`, which is what makes
that surface the one an extension of your own can build on too.

```python
enable_apps(ws, config: AppsConfig | None = None) -> AppRuntime
    # builds handler sandboxes + registers the `ws-curl` terminal builtin
    # (injected commands, or the `ws-*` ferry on guests), and the
    # `ws-pytest` / `ws-vitest` unit-test verbs beside it
    # idempotent, and a fork of a workspace with an app is already
    # wired: the child rebuilds the loop bound to itself as part of the
    # fork, so this hands back that runtime and the config of the first
    # wiring is the one that stands
app_runtime(ws) -> AppRuntime | None    # what a workspace is wired with

AppsConfig(request_timeout=5.0, request_tick_limit=10_000_000,
           max_response_bytes=10_000_000,  # the largest TEXT body a
           #   handler may answer with: text/*, JSON, XML, JavaScript
           #   (+json/+xml types too; the rule ws-curl uses for text).
           #   Enforced in the handler's sandbox right after encoding,
           #   and again on the host; over it, 500 with a message (in
           #   the response and api.log) steering to aggregation,
           #   pagination, or a table requested as Arrow. Lowered to
           #   the executor's ws.runtime.view_result_limit when that is
           #   smaller. static_assets are exempt. Only the embedder sets
           #   it: handler code cannot raise it.
           script_hosts=DEFAULT_SCRIPT_HOSTS,  # where browser scripts may
           #   load from — drives test_app interception, the served CSP,
           #   and the agent-facing allowlist sentence (one declaration)
           apps_primer=None,  # embedder guidance APPENDED to the apps
           #   notes (available endpoints, house conventions)
           static_assets={},  # {url_prefix: AssetSource} — fixed files
           #   served WITH the app but absent from the workspace: a
           #   vendored component library, fonts, a charting bundle.
           #   {"vendor": "/srv/assets"} serves /srv/assets/mui.js at
           #   vendor/mui.js. To the browser what host_objects are to
           #   handlers: embedder-supplied, reached at request time,
           #   outside the versioning plane — so the agent cannot ls,
           #   read, or edit them (it is told so, in a sentence derived
           #   from this mapping; `ws-curl $APP_ORIGIN/vendor/mui.js` still works), and
           #   they add nothing to commits, forks, or a guest tree.
           #   Same-origin, so script_hosts needs no entry. Assets skip
           #   the response-size caps and win over a workspace file at
           #   the same path (noted in api.log). Prefixes may nest
           #   (vendor, vendor/charts): a path serves from the most
           #   specific prefix covering it, whatever the declared order;
           #   two spellings of one prefix (vendor, vendor/) are refused,
           #   as is a prefix under api/ or the authoring dirs. A source
           #   is a host dir or files in memory, {relative_path: bytes},
           #   for an asset built at startup (relative paths, no . or ..,
           #   bytes only); the config keeps a read-only copy. See apps.md.
           frontend_notes=None,  # which frontend approach to reach for,
           #   which libraries exist, and where they come from — the
           #   part of the notes only the embedder can know. None = the
           #   built-in block ("plain DOM is the most reliable choice",
           #   Preact/htm from esm.sh, plotly from jsdelivr); "" omits
           #   it; a string REPLACES it — including the plain-DOM
           #   recommendation, which is the point for an embedder
           #   vendoring a design system. Import
           #   render.DEFAULT_FRONTEND_NOTES to extend rather than
           #   discard. Replaces (not appends) because the built-in
           #   block says "copy this exactly" and names a CDN — a
           #   correction underneath it would lose. Air-gapped
           #   deployments set this alongside static_assets.
           csp=None,  # the Content-Security-Policy served HTML carries
           #   AND the one test_app enforces. None derives it from
           #   script_hosts (serve.build_csp); "" disables; a string is
           #   verbatim. Declare it HERE rather than only on
           #   build_router: verification reads the config, so a policy
           #   passed only to the router is one test_app never sees.
           csp_extend={},  # {directive: sources} ADDED to the derived
           #   policy: {"connect-src": ("http://tiles.internal",)} lets
           #   an intranet app reach a plain-http API without copying
           #   the whole policy into csp and losing its link to
           #   script_hosts. Appends (de-duplicated, derived sources
           #   first) or adds a directive the derived policy lacks;
           #   it cannot tighten one — that is what csp is for. Setting
           #   both csp and csp_extend raises ValueError. test_app's
           #   interception reads the RESOLVED policy, so an origin the
           #   extension permits (an http tile host in img-src, an
           #   intranet API in connect-src, a framed host in frame-src)
           #   verifies the way it serves instead of being aborted;
           #   script HOSTS still belong in script_hosts, which also
           #   drives ws-curl's message and the agent-facing allowlist
           #   sentence.
           origin="http://localhost",  # the app's canonical base URL.
           #   enable_apps exports it as $APP_ORIGIN — in the termish
           #   shell and in a dud guest's real bash — which is how the
           #   agent spells a request: `ws-curl $APP_ORIGIN/api/scores`.
           #   Fictional: no listener exists, dispatch is by path, so a
           #   port here is decorative.
           handler_example=None,  # the example handler the apps notes
           #   show — the code an agent copies for its first endpoint.
           #   None = the built-in get reading a file under app/data/,
           #   which keeps no state a publication drops; "" omits it; a
           #   string REPLACES it (__WS__ in it becomes the workspace
           #   root). For an embedder whose handlers keep state in a
           #   store it injects: an example that doesn't use it, with
           #   the real rule in apps_primer underneath, loses, because
           #   the example is what gets copied. nontainer's own contract
           #   stays either way — only verb functions are routed, the
           #   return shapes, HttpError, the read-only handlers, what a
           #   published app holds.
           driver=None,  # the AppDriver test_app runs through. None
           #   picks: this field, then the executor's own
           #   (ws.runtime.app_driver), then a headless Chromium on the
           #   host. A driver takes one DriveSpec — the actions, the
           #   viewport, the policy, and how the app is SERVED (a
           #   callable into this dispatch) — and answers a DriveReport.
           #   The invariant: the driver's dispatcher is the dispatcher
           #   the publication will use. See apps.md.
           max_binary_response_bytes=32_000_000,  # the largest body of
           #   any type max_response_bytes does not cover: images,
           #   octet-stream, the Arrow stream a table return answers
           #   with. Enforced the same way.
           readonly_handlers=False,  # True: every handler runs against
           #   a read-only filesystem and cache, whatever the verb, while
           #   authoring as once published — through ws-curl, test_app,
           #   a preview and dispatch alike, on every executor. A write
           #   raises PermissionError, the request 500s, api.log says
           #   why. Host objects stay writable (a db's insert writes),
           #   and so does the workspace through the agent's own tools;
           #   test_app still writes screenshots and the request log.
           #   The apps notes then say every handler is read-only;
           #   teach where state goes with handler_example.
           request_deadline=None)  # a hard limit on each handler call,
           #   in seconds: past it the worker is killed and the request
           #   answers 504 (api.log: DEADLINE; a staged write discarded).
           #   request_timeout is checked as the code runs, so a handler
           #   blocked in a call runs past it; nothing pauses this. Set
           #   it above request_timeout. Counts from when the executor
           #   takes the call (a worker start included); a host object's
           #   call in flight holds the 504 until it returns. Needs
           #   process/kernel isolation on the local executor; elsewhere
           #   building the app runtime raises NotSupportedError. See
           #   apps.md, "A hard deadline". Fields are declared in this
           #   order, so positional construction binds them this way.

AppRuntime(ws, config=None, *, frozen=False, log_sink=None, screenshot_sink=None)
# log_sink(line) / screenshot_sink(path, png): handler log lines and
# test_app captures, as data instead of workspace writes. With both, a
# run writes nothing, so it can verify a pinned, read-only input.
AppRuntime.dispatch(request: Request, *, bind=None) -> WireResponse
AppRuntime.test_app(actions=None, *, viewport="desktop", bind=None,
                    max_screenshots=5, load_timeout_ms=10_000,
                    action_timeout_ms=5_000, assert_timeout_ms=2_000,
                    eval_timeout_ms=10_000, run_timeout_ms=60_000,
                    settle_cap=5.0, cancelled=None) -> TestAppResult
# The arguments are the whole request, all plain data: a worker runs
# runtime.test_app(**request) (docs/apps.md, "Verifying in a worker").
# Every wait is bounded: an eval fails after eval_timeout_ms, a wait
# above action_timeout_ms is refused, and a run still going at
# run_timeout_ms stops, fails the action in progress, and returns.
# cancelled: the caller's, not part of the request: a callable asked
# while the run goes; a true answer stops it as its budget would. It
# must answer promptly (a flag read): a check that blocks holds a thread
# of the small pool every run's checks share. A run returns once its
# page is closed and the requests it sent are answered.
# bind: {"name": "other"} has handlers read host object `other` where
# they read `name`, for this run's (or this request's) requests only.
# Nothing is bound unless asked. ws-curl takes it as --bind NAME=OTHER.
AppRuntime.save_screenshots(shots: Mapping[str, bytes]) -> tuple[str, ...]
# a worker's captures, written to the paths a direct run writes
TestAppResult.to_dict() -> dict   /   TestAppResult.from_dict(d) -> TestAppResult
# JSON-safe and bytes-free; round-trips exactly, so render_test_app
# reads a decoded result as it reads a direct run's

request(method, url, *, body=b"", headers=None) -> Request  # convenience

# test_app shares one Chromium across all calls (async Playwright on a
# dedicated loop-thread); concurrent tests get their own contexts,
# bounded by a semaphore. Tune before the first test_app:
configure_browser(max_concurrent=8)
await arun_test_app(runtime, actions, ...)   # async entry (no waiting thread)
shutdown_browser()                           # close browser + loop (also atexit)
```

Handler contract (agent-authored files under `/workspace/app/api/`):

```python
Request(method, path, params, headers, body, json)
    .require(name, typ=str)     # HttpError(400) if missing/mistyped.
    # Liberal-in, symmetric across JSON body and query params: strings
    # coerce through typ (bool: true/1/false/0); JSON's single number
    # type means int passes for float and integral float for int;
    # bools are never numbers.
Response(status=200, body=None, headers={})
    # status: an integer from 100 to 599; any other is refused like an
    # unencodable return: 500 + BAD RETURN.
    # header keys may be any casing; normalized (lowercased) on the
    # wire, where an agent-set Content-Type wins over the inferred
    # type. Serving allowlists the rest: content-type, cache-control,
    # vary, etag, last-modified, content-disposition, location,
    # accept-ranges, content-range, and any x-* custom header.
    # Everything else is dropped — set-cookie, access-control-allow-*,
    # content-security-policy are the embedder's to set, not the app's —
    # and x-frame-options and the proxy commands x-accel-* / x-sendfile
    # / x-lighttpd-send-file are refused out of the x-* namespace, the
    # last so a handler cannot reach an internal location through a
    # server in front.
HttpError(status, message="")
    # status must be an error, 400 to 599 (a success is a Response);
    # any other is refused the same way: 500 + BAD RETURN.
```

Liberal returns: dict/list → JSON · str → text · bytes → blob · a
table (DataFrame, Series, Arrow) → JSON rows, or an Arrow stream when
the request's `Accept` asks for one · `Response` → as specified ·
None → 204. The encoding runs inside the
sandbox the handler ran in, and only `(status, content type, headers,
body bytes)` crosses back, so every executor answers with the same
bytes (see apps.md, "Where the response is encoded"). GET handlers run against a
read-only filesystem AND a read-only cache view. Failed mutating
handlers discard their staged writes when the provider was clean at
dispatch. Logs: `/workspace/app/logs/api.log`.

`test_app` actions: `{"click": sel}` · `{"type": [sel, text]}` ·
`{"select": [sel, value]}` (option value, then visible label) ·
`{"read": sel}` · `{"eval": js}` · `{"assert": js}` (retries ~2s) ·
`{"press": key}` (real key presses; a list, `"hold": ms`, `"on": sel`) ·
`{"goto": "about.html"}` (a page in the app, relative) ·
`{"screenshot": true}` (→ `/workspace/app/screenshots/`; with
`"grid"` and `"label"`, shots sharing a grid come back as one tiled
image) · `{"wait": ms}` (at most `action_timeout_ms`).
Viewports: `"desktop"`/`"tablet"`/`"mobile"`/`"hd"` (1920×1080),
`"WIDTHxHEIGHT"`, or `{"width": W, "height": H}`.

## Unit tests (`ws-pytest` and `ws-vitest`)

Agent-facing reference: [testing.md](../testing.md). One verb per language,
each the tool's shape rather than the tool. `ws-pytest` runs Python
through the workspace's own executor — tests run where the agent's code
runs, under the session's python config. `ws-vitest` runs JavaScript as
page code in a headless Chromium, host-side on every rung, against the
files the workspace holds (the asymmetry `test_app` has). `enable_apps`
registers both; a workspace without an app registers them directly.

```python
from nontainer.wspytest import register_wspytest, run_pytest, render_report

register_wspytest(ws)                  # the `ws-pytest` terminal verb
report = run_pytest(ws, argv=())       # the record; argv is the verb's own
                                       # (cwd=: what paths resolve against;
                                       # default the workspace's cwd)
print(render_report(report, verbosity=0, tb="short"))   # the terminal text
```

```python
from nontainer.wsvitest import register_wsvitest, run_vitest, render_report

register_wsvitest(ws)                  # the `ws-vitest` terminal verb
report = run_vitest(ws, argv=())       # the same record, tool="vitest"
print(render_report(report, verbose=False))             # vitest's shape
```

`ws-vitest` needs the `[apps]` extra plus `playwright install chromium`,
the same browser `test_app` drives. A missing browser comes back as a
failing report rather than an exception.

The record is the product and the text is a rendering of it — the same
division `TestAppResult` / `render_test_app` has, and for the same
reason: a UI or a script reads the counts and the outcomes rather than
parsing `3 passed, 1 failed`.

```python
TestReport(tool, ok, collected, passed, failed, errors, skipped,
           duration, exit_code, outcomes=(), stdout="",
           collection_error=None, notes=())
    # bool(report) is report.ok: truthy when the run was green
    # str(report) is the count line: "2 failed, 8 passed in 0.31s",
    #   for a caller that has to say how a run went in one line
    # tool: "pytest" | "vitest" — one record, so one consumer
    #   reads either
    # exit_code for pytest is pytest's: 0 passed · 1 failures · 2 a file
    #   that would not collect · 4 a bad argument (a flag, a path, or a
    #   test name nothing defines) · 5 nothing collected. For vitest it
    #   is 0 or 1, as vitest's is: a refused flag, a filter that matched
    #   nothing and a failing test all exit 1
    # notes: what the run refused to do silently — a test file under
    #   app/ (which publishes), a conftest.py nobody reads, a .test.js
    #   under app/api/ that could not load, a blocked request
    # stdout: handler stdout (pytest) · the page console (vitest)

TestOutcome(name, file, line, status, duration=0.0, message=None,
            traceback=None, frames=())
    # name is the test's id: "tests/test_scores.py::test_limit" for
    #   pytest, "tests/util.test.js > add > adds" for vitest
    # status: passed | failed | error, and skipped for vitest's
    #   .skip / .todo / .skipIf and the tests .only leaves out
    # traceback: pytest's short traceback / vitest's stack, agent frames
    #   only
    # frames: the same failure as data — TestFrame(path, line, function,
    #   source, column), each carrying the source it shows, so a report
    #   renders where the workspace that produced it is gone. column is
    #   0 where the language's frames carry none, as Python's do

render_report(report, *, verbosity=0, tb="short") -> str     # wspytest
    # verbosity: -1 (-q) · 0 · 1 (-v);  tb: "short" | "long" | "no"

render_report(report, *, verbose=False) -> str               # wsvitest
    # verbose: --reporter=verbose, a line per test rather than per file
```

A test reaches a handler through `call`, written `from host import
call`: the handler is composed into the test program so it runs where
the test's fakes are, and the import is rewritten to that closure
rather than executed — there is nothing for the `host` module to hand
out. A bare `call` with no import still resolves, and a handler that
imports it gets the ImportError a request would give it.
`ws-pytest --help` is where the agent reads this contract; the
signature is repeated here for the host-side reader.

```python
from host import call

call(module, method="GET", path=None, *, params=None, body=None,
     json=None, headers=None, **objects) -> TestResponse
    # module: the name under app/api/, as a string literal
    # **objects: optional. A name not passed binds as dispatch would,
    #   so a call with none runs against the session's own objects.
    #   A keyword substitutes one of the handler's dependencies under
    #   either spelling it reads them by — `from host import db` or
    #   the bare `db` — and a keyword the handler never reads is an
    #   error
TestResponse(status, content, content_type, headers)
    .text · .json · .ok
```

`nontainer.apps.contract.HANDLER_CONTRACT` is the tuple of classes a
handler may name without importing them (`Request`, `Response`,
`HttpError`): dispatch binds them for a request, and `ws-pytest` puts
them in scope of the test and of every handler module composed into it
— the ones a test `call`s, and the ones it imports.

`call` does not reproduce the read-only filesystem a real GET runs
under (and every handler, under `AppsConfig.readonly_handlers`) — a
read-only handler that writes passes there and 500s under `ws-curl`,
which is where structural REST is enforced.

Serving (frozen snapshots — read-only, concurrent):

```python
build_router(
    resolve: Callable[[str], Workspace | None],   # token → read-only ws @ commit
    *,
    config: AppsConfig | None = None,
    csp: str | None = None,  # None → config.csp, itself defaulting to
    #   build_csp(config.script_hosts) extended by config.csp_extend; a
    #   string overrides wholesale HERE ONLY (test_app reads the config,
    #   so prefer AppsConfig.csp / AppsConfig.csp_extend); "" disables.
    #   Whatever it resolves to is what served HTML carries: a handler
    #   returning its own Content-Security-Policy has it dropped.
    #   Carries 'wasm-unsafe-eval': browsers gate WebAssembly on
    #   script-src, and test_app enforces the allowlist by intercepting
    #   requests rather than sending this header — so without it a
    #   wasm-backed bundle verifies green and dies published.
    on_log: Callable[[str], None] | None = None,  # default: nontainer.apps logger
) -> Router                            # ASGI; app.mount("/apps", router)

mint_token(nbytes: int = 32) -> str    # capability-grade token
```

Serving is **stateless and read-only**: `resolve` is called per request
(cache inside it if expensive; the router does not close its result),
and handlers may read the workspace + call `host_objects` but cannot
mutate the VFS (a write → 500). Requests run **concurrently**, each on
a read-only sandbox of its own — no session cache, no per-session lock,
no lifecycle. Mutable app
state goes to an external store via `host_objects`. Rate limiting is an
edge concern.

