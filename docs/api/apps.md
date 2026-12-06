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
           max_response_bytes=10_000_000,  # the largest TEXT body (text/*,
           #   JSON, XML, JavaScript, +json/+xml); over it, a 500. Lowered
           #   to ws.runtime.view_result_limit when that is smaller.
           #   Handler code cannot raise it. See apps.md, "Response size"
           script_hosts=DEFAULT_SCRIPT_HOSTS,  # where browser scripts may
           #   load from — drives test_app interception, the served CSP,
           #   and the agent-facing allowlist sentence (one declaration)
           apps_primer=None,  # embedder guidance APPENDED to the apps
           #   notes (available endpoints, house conventions)
           static_assets={},  # {url_prefix: AssetSource}, a host dir or
           #   {relative_path: bytes}: fixed files served with the app,
           #   absent from the workspace. See apps.md, "Vendored assets"
           frontend_notes=None,  # the notes' frontend block: None = the
           #   built-in one, "" omits it, a string REPLACES it
           #   (render.DEFAULT_FRONTEND_NOTES to extend). See apps.md,
           #   "Frontend libraries"
           csp=None,  # the Content-Security-Policy served HTML carries AND
           #   test_app enforces: None derives it from script_hosts
           #   (serve.build_csp), "" disables, a string is verbatim
           csp_extend={},  # {directive: sources} ADDED to the derived
           #   policy; cannot tighten it. Setting both csp and csp_extend
           #   raises ValueError. See apps.md, "Script hosts"
           origin="http://localhost",  # the app's canonical base URL.
           #   enable_apps exports it as $APP_ORIGIN — in the termish
           #   shell and in a dud guest's real bash — which is how the
           #   agent spells a request: `ws-curl $APP_ORIGIN/api/scores`.
           #   Fictional: no listener exists, dispatch is by path, so a
           #   port here is decorative.
           handler_example=None,  # the example handler the apps notes
           #   show: None = the built-in get reading app/data/, "" omits
           #   it, a string REPLACES it (__WS__ = the workspace root).
           #   See apps.md, "The handler example"
           driver=None,  # the AppDriver test_app runs through; None picks
           #   the executor's (ws.runtime.app_driver), then a headless
           #   Chromium on the host. See apps.md, "The driver seam"
           max_binary_response_bytes=32_000_000,  # the largest body of
           #   any type max_response_bytes does not cover: images,
           #   octet-stream, the Arrow stream a table return answers
           #   with. Enforced the same way.
           readonly_handlers=False,  # True: every handler runs against a
           #   read-only filesystem and cache, whatever the verb, while
           #   authoring as once published. See apps.md, "Handler contract"
           request_deadline=None)  # seconds: a hard limit on each handler
           #   call; past it the worker is killed and the request answers
           #   504. Set it above request_timeout. Needs process/kernel
           #   isolation on the local executor, else NotSupportedError.
           #   See apps.md, "A hard deadline". Fields are declared in this
           #   order, so positional construction binds them this way.

AppRuntime(ws, config=None, *, frozen=False, log_sink=None)
# log_sink(line): the log of a request dispatched without one of its
# own; default the "nontainer.apps" logger (request lines at debug, the
# rest as warnings). Nothing is written to the workspace.
AppRuntime.dispatch(request: Request, *, bind=None, log=None) -> WireResponse
# log(line): this request's log (handler traceback, prints, notes) goes
# here and nowhere else; ws-curl and test_app pass one.
AppRuntime.test_app(actions=None, *, viewport="desktop", bind=None,
                    max_screenshots=5, log=False, load_timeout_ms=10_000,
                    action_timeout_ms=5_000, assert_timeout_ms=2_000,
                    eval_timeout_ms=10_000, run_timeout_ms=60_000,
                    settle_cap=5.0, cancelled=None) -> TestAppResult
# The arguments are the whole request, all plain data: a worker runs
# runtime.test_app(**request) (docs/apps.md, "Verifying in a worker").
# A run writes nothing to the workspace: result.captures holds its
# PNGs, failed_requests each failed request's handler log, and log=True
# adds the run's whole log (result.log).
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
Capture(name: str, png: bytes)  # one of TestAppResult.captures
TestAppResult.to_dict() -> dict   /   TestAppResult.from_dict(d) -> TestAppResult
# JSON-safe (captures as base64); round-trips exactly, so
# render_test_app reads a decoded result as it reads a direct run's

request(method, url, *, body=b"", headers=None) -> Request  # convenience

# test_app shares one Chromium across all calls (async Playwright on a
# dedicated loop-thread); concurrent tests get their own contexts,
# bounded by a semaphore. Tune before the first test_app:
configure_browser(max_concurrent=8)
await arun_test_app(runtime, actions, ...)   # async entry (no waiting thread)
shutdown_browser()                           # close browser + loop (also atexit)
```

Each `AppsConfig` field's behaviour, and why it is shaped that way, is
in the guide: [Response size](../apps.md#response-size),
[Vendored assets](../apps.md#vendored-assets-files-served-with-the-app-absent-from-the-workspace),
[`frontend_notes`](../apps.md#frontend-libraries-frontend_notes-the-embedders-not-ours),
[`handler_example`](../apps.md#the-handler-example-handler_example-where-state-goes),
[`csp` and `csp_extend`](../apps.md#script-hosts-one-declaration-four-surfaces),
[`driver`](../apps.md#the-driver-seam),
[`readonly_handlers`](../apps.md#handler-contract) and
[`request_deadline`](../apps.md#a-hard-deadline-request_deadline).

Handler contract (agent-authored files under `/workspace/app/api/`;
the behaviour and the reasons are in [apps.md](../apps.md#handler-contract)):

```python
Request(method, path, params, headers, body, json)
    .require(name, typ=str)     # HttpError(400) if missing/mistyped;
                                # strings coerce through typ
Response(status=200, body=None, headers={})
    # status: 100 to 599. Headers are allowlisted on the wire
    # (apps.md, "Script hosts"); an agent-set Content-Type wins
HttpError(status, message="")   # status: 400 to 599
# a status out of range is refused like an unencodable return: 500 + BAD RETURN
```

Liberal returns: dict/list → JSON · str → text · bytes → blob · a
table (DataFrame, Series, Arrow) → JSON rows, or an Arrow stream when
the request's `Accept` asks for one · `Response` → as specified ·
None → 204. Encoded in the handler's sandbox, so every executor answers
with the same bytes ([Where the response is
encoded](../apps.md#where-the-response-is-encoded)). GET handlers are
read-only (filesystem and cache). A request's log goes to whoever
dispatched it ([Request logs](../apps.md#request-logs)).

`test_app` actions ([apps.md](../apps.md#test_app)): `{"click": sel}` ·
`{"type": [sel, text]}` · `{"select": [sel, value]}` · `{"read": sel}` ·
`{"eval": js}` · `{"assert": js}` · `{"press": key}` (also a list;
`"hold": ms`, `"on": sel`) · `{"goto": "about.html"}` ·
`{"screenshot": true}` (`"grid"`, `"label"`) · `{"wait": ms}`.
Viewports: `"desktop"`/`"tablet"`/`"mobile"`/`"hd"`, `"WIDTHxHEIGHT"`,
or `{"width": W, "height": H}`.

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
                                       # default the workspace root)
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
            traceback=None, frames=(), when="")
    # name is the test's id: "tests/test_scores.py::test_limit" for
    #   pytest ("tests/test_scores.py::TestScores::test_limit" for a
    #   method of a test class), "tests/util.test.js > add > adds" for
    #   vitest
    # status: passed | failed | error, and skipped for vitest's
    #   .skip / .todo / .skipIf and the tests .only leaves out. A test
    #   class that cannot be built (an __init__, a base the file does not
    #   define, a unittest.TestCase, setup_class) is one error named for
    #   the class
    # when: "setup" | "teardown" for an error an xunit hook raised
    #   (setup_module, setup_function, setup_method, or a teardown),
    #   "" otherwise. A teardown error is an outcome of its own, beside
    #   the test's, as in pytest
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

A test reaches a handler through `call`; the contract, and what it does
not reproduce, are in [testing.md](../testing.md#calling-a-handler)
(the agent reads the same in `ws-pytest --help`).

```python
from host import call

call(module, method="GET", path=None, *, params=None, body=None,
     json=None, headers=None, **objects) -> TestResponse
    # module: the name under app/api/, as a string literal
    # **objects: fakes for the handler's dependencies; a name not
    #   passed binds as dispatch would
TestResponse(status, content, content_type, headers)
    .text · .json · .ok
```

`nontainer.apps.contract.HANDLER_CONTRACT` is the tuple of classes a
handler may name without importing them (`Request`, `Response`,
`HttpError`): dispatch binds them for a request, and `ws-pytest` puts
them in scope of the test and of every handler module composed into it
— the ones a test `call`s, and the ones it imports.

Serving (frozen snapshots — read-only, concurrent):

```python
build_router(
    resolve: Callable[[str], Workspace | None],   # token → read-only ws @ commit
    *,
    config: AppsConfig | None = None,
    csp: str | None = None,  # None → config.csp (by default derived
    #   from config.script_hosts and config.csp_extend); a string
    #   overrides HERE ONLY, which test_app never sees, so prefer
    #   AppsConfig.csp; "" disables
    on_log: Callable[[str], None] | None = None,  # default: nontainer.apps logger
) -> Router                            # ASGI; app.mount("/apps", router)

mint_token(nbytes: int = 32) -> str    # capability-grade token
```

Serving is **stateless and read-only**: `resolve` is called per request
and its result is not closed, handlers cannot mutate the VFS, and
requests run concurrently. See [apps.md](../apps.md#token-database-route-the-embedders-table).
