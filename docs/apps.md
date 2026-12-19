# App handlers (the `[apps]` extra)

Three readers share this page: the agent, whose handler contract and
`test_app` DSL are here; the embedder, who configures and verifies the
loop; and whoever hosts the result. The surrounding pages are the
[quick start](quick-start.md) for wiring it up, the
[API reference](api.md) for every signature, and
[testing.md](testing.md) for the unit tier below a request.

The optional `[apps]` extra lets an agent author a full-stack app inside
its workspace — a no-build frontend plus Python request handlers — **verify
it headlessly** before any human sees it, and (optionally) serve it live.
This is the design and reference for that extra.

Serverless semantics throughout: there is no resident app process. A
"backend" is handler files on the (versioned) filesystem; requests are
dispatched into sandboxed executions on demand. No processes to babysit,
multi-tenancy reduces to routing, and the whole app — code and state —
forks and checks out with the session.

## Execution environments

Opt in by supplying named factories on `PythonConfig`. Existing
`host_objects` profiles keep their previous behavior. Choose one source
of host objects per profile. Each factory returns the complete mapping
for one target. Keep real external effects out of test factories.

```python
from nontainer import PythonConfig
from nontainer.apps import AppsConfig, enable_apps


def live(ctx):
    return {"db": databases.open_for(ctx.target)}

def trial(ctx):
    key = databases.identity(ctx.target)
    def create():
        # The host checks permission before copying any live data.
        return databases.test_copy(key) if ctx.scope.copy_live else databases.empty()
    return {"db": ctx.scope.resource(key, create, close=lambda db: db.close())}

profile = PythonConfig(isolation="process", environments={"live": live, "test": trial})
with store.open("planner", python=profile) as ws:
    runtime = enable_apps(ws, AppsConfig(test_environment="test"))
```

Here `databases` is the embedder's database manager. A missing resource or
failed factory fails the call. Context includes the environment, scope,
target session, immediate caller, revision and service route when applicable.
[Service bindings](commons.md#calling-services) propagate this selection
across providers. Use the underlying database identity as the key so
aliases and sessions sharing a database see the same test rows.

- Ordinary Python, preview and `ws-curl` use live data.
- `ws-curl --env test`, `ws-pytest` and `test_app` share a test scope.
  Capture pending edits once per invocation. Scratch file changes expire
  at the end of that invocation. Seed files needed by a later run in the
  author's workspace. The outer terminal command keeps its usual commit
  policy.
- `ws-env reset test` starts empty. With `--copy-live`, each database can
  be copied on first use. Copies may reflect different moments. Old
  in-flight requests finish against the previous generation.
- Use `runtime.dispatch(request, environment="test")` for host checks.
  For individual mocks, `bind` substitutes named objects within that
  environment. Binding only the local database leaves service calls in
  their selected environment.

For short-lived task helpers, `Profile.selected(ws)` returns the current
resources and per-workspace factories. It excludes the injected service
client and the environment registry. Keep the source invocation alive
until the helper finishes. `Profile.of(ws)` retains the configured factories
so a new session can obtain its own resources.

For scheduled apps, call `register_schedule_test(ws, factory)` from
`nontainer.apps` after enabling apps. The host function
`factory(draft, discovering)` returns `(PythonConfig, AppsConfig)` for
each phase. Use the selected test objects on `draft.runtime.python_config`,
restrict discovery to reads and give the POST its normal test grants.
Do not put live handles in either configuration. `ws-app-cron list`
validates the draft and prints its JSON. `ws-app-cron --help` describes
the timing rules and selected environment even before the draft exists.

- `ws-app-cron next ID [-n N]` prints the next three nominal times in UTC
  by default (1 to 100). A one-shot has at most one future time.
- `ws-app-cron test ID --next` resolves the next future time and dispatches
  one POST immediately against the same draft. For a specific occurrence,
  including a past one-shot, use `ws-app-cron test ID DUE` with an ISO
  timestamp and offset.

These commands use fresh schedule history. Test resources persist.
The supplied or selected time sets `req.cron.due`. The handler's wall
clock keeps running normally. Preview does not check deployment status.

### Reading live schedules

Pass `live_status=lookup` to `register_schedule_test` to offer
`ws-app-cron status ID`. The SDK validates the schedule ID and prints
the JSON object returned by `lookup(caller, id)`. Bind the active deployment
to the authoring workspace when registering the callback. Use `caller`
for draft reads, including edits in a temporary tool workspace. Return
only fields the caller can read, including which version is active and
whether scheduling is enabled. The command
never opens the test draft, dispatches a job or accepts a target app.
Separate session forks inherit only draft commands. Without the hook
the verb is absent from help and usage.

## Scope

Supported: the dispatch core, the handler contract, a `ws-curl` terminal
builtin, `ws-pytest` and `ws-vitest` ones ([testing.md](testing.md) —
the unit tier below a request, where a handler is reached with
`call(...)` and a frontend module runs in a browser page of its own),
`test_app` via Playwright, a mountable Starlette `Router` for live serving, and
embedder-supplied static assets served alongside the app
(`AppsConfig.static_assets` — vendored libraries, fonts; the air-gap
path).

For a quick handler probe, `from host import call` works in the entry
program passed to `run_python` or the built-in terminal `python`.
It uses the current resources, which may be live. See
[Calling a handler](testing.md#calling-a-handler) for its limits.

Deliberately out of scope: websockets/SSE/streaming, background tasks,
middleware/auth hooks, `llm()` inside handlers, dynamic route segments
(`[id].py`), multi-file frontend bundling (esbuild/JSX — the no-build
HTM+Preact path only).

## App anatomy (convention over registration)

```
/workspace/app/index.html          ← entry; served at /
/workspace/app/*.js, *.css, ...    ← static assets, served as-is
/workspace/app/api/scores.py       ← handlers: routes /api/scores
/workspace/app/api/_lib.py         ← _-prefixed: shared backend code —
                                     importable, never routable
```

The authoring loop writes nothing beside the app. A request's
diagnostics (its handler's traceback and `print` output, and notes
such as `BAD RETURN` or `NOTE:`) are its **log**, which goes to
whoever dispatched it; see [Request logs](#request-logs). test_app's
page captures come back in its result.

Older versions wrote both into the app tree, as `logs/api.log` and
`screenshots/`, and a session made then may still hold them. Like
`api/`, neither is ever served as static — not in the live preview, not
from a publication, whatever the spelling (`/./logs/api.log`,
`/x/../logs/api.log`, `/LOGS/api.log`) — and `store.publish` leaves both
out of what it copies. Nor are they ever work: ws-git's `status`,
`diff` and `commit` never list or take them, the check for uncommitted
work ignores them, and a merge or cherry-pick between sessions keeps
the receiving side's own (see `nontainer.ignore`, which also covers
everything outside the workspace root and the embedder's `ignore=`
patterns).

Shared backend code lives under `app/` as well: a module at
`/workspace/app/api/_data.py` imports as `from app.api._data import
load` from any handler, since imports resolve from the workspace root
and a bare `import _data` finds nothing. It goes there rather than in
`/workspace/helpers` because `app/` is what a publication carries — a
module outside it works while the agent previews the app and is
missing once the app is served. A `_`-prefixed file is never routed as
an endpoint and never served as static, so the source is not
fetchable.

Shared code takes its dependencies as arguments. A handler file is the
program dispatch executes, so injected host objects (`db`, `cache`) are
bound into its namespace and it names them free; a module it imports is
not that program and gets none of them, so a helper that reads `db` as a
bare name raises `NameError: name 'db' is not defined` at request time
and the request 500s. Pass them instead — which is also the shape a unit
test can call with a fake:

```python
# /workspace/app/api/_data.py
def load(db, limit):
    return db.query(limit)

# /workspace/app/api/scores.py
from app.api._data import load

def get(req):
    return {"scores": load(db, int(req.params.get("limit", 10)))}
```

A module that genuinely wants the ambient object imports it: `from host
import db` binds the same object the handler names free, and it works in
a module, in a handler and at the top level of `run_python` alike. That
makes the bare names sugar for the two places the code is a REPL, and
the import the one spelling that is always right. Arguments stay the
recommendation for code you want to test — a function that takes `db` is
called with a fake, while a module that imports it is patched at the
name the module itself reads. How to fake either shape — and a handler
itself, which `ws-pytest` reaches with `call("scores", db=fake)` — is in
[testing.md](testing.md).

## Handler contract

File-based routing + verb exports (the Next.js/SvelteKit idiom).
Routing is one level deep: `/api/<name>` runs `app/api/<name>.py`, and
nothing in a subdirectory of `api/` is routed. A method the file has no
function for answers 405, and a top-level function that is not a verb
gets a note in the request's log, since no request ever calls it.

```python
# /workspace/app/api/scores.py
import json

def get(req):
    with open("/workspace/app/data/scores.json") as f:
        rows = json.load(f)
    return {"scores": rows[: int(req.params.get("limit", 10))]}

def post(req):
    body = req.require("name", str)          # 400 on missing/wrong type
    ...
    return Response(status=201, body={"ok": True})
```

- **Request** is a frozen dataclass: `method`, `path`, `params`
  (query, str→str), `headers` (allowlisted subset, lowercased names), `body: bytes`,
  `json` (the body parsed host-side when it is JSON, else `None`), plus
  `require(name, type)` sugar → clean 400s. `require` is liberal in,
  and the same for a JSON body and query params: a string coerces
  through the type (`bool` takes `true`/`1`/`false`/`0`), an `int`
  passes for `float` and an integral float for `int` (JSON has one
  number type), and a bool is never a number.
  It is picklable data — it crosses the sandbox boundary as an input.
- **Liberal returns**: `dict`/`list` → JSON 200 · `str` →
  `text/plain` · `bytes` → octet-stream · `None` → 204 · a table (`DataFrame`,
  `Series`, pyarrow `Table`, anything with `__arrow_c_stream__`) → JSON
  rows, or an Arrow stream when the request asks for one (see [Table
  returns](#table-returns)) · `Response(status=, body=, headers=)` for
  control, including a `content-type` header for HTML or any other
  type · `raise HttpError(404, "msg")` for error paths, answered with a
  JSON `{"error": "msg"}` body. Anything
  else → 500 + logged. Response header names may use any casing and
  are lowercased on the wire, where a `content-type` the handler sets
  wins over the inferred type. Response headers are
  allowlisted on the way out (content/caching metadata plus `x-*`); see
  the CSP section below for what is dropped and why.
- **JSON encoding** (a `dict`/`list` return, or one as a `Response`
  body) takes the data stack's values at any depth, so a handler can
  return `{"rows": df, "total": len(df)}` as it is:

  | Value | JSON |
  |---|---|
  | numpy bool / integer / floating scalar | the native value |
  | numpy array | nested lists |
  | `datetime`, `date`, `time`, pandas `Timestamp`, numpy `datetime64` | ISO 8601 string, offset kept when present |
  | `timedelta`, pandas `Timedelta`, numpy `timedelta64` | total seconds (number) |
  | `Decimal` | number (a JavaScript client parses it to a double either way) |
  | NaN, ±Infinity (Python or numpy), `pd.NaT`, `pd.NA`, `None` | `null` |
  | tuple | array |
  | a table (`DataFrame`, `Series`, pyarrow `Table`, `__arrow_c_stream__`) | its rows: an array of objects (see [Table returns](#table-returns)) |
  | `set`, anything else | refused: 500 + logged |

  Durations are seconds rather than ISO 8601 (`PT1M30S`) because a
  browser adds seconds to a `Date` with arithmetic and needs a library
  to parse a duration string. Dict keys may be anything that encodes to
  a string, number or null (a `Timestamp` key from
  `series.to_dict()` becomes its ISO string). A refusal names the path
  to the value, in the response's `error` and the `BAD RETURN` line of
  the request's log: `$.rows[3].tags: set is not JSON-encodable (its order is
  unstable; return sorted(...))`.
- **Status**: a `Response` status must be an integer from 100 to 599,
  and an `HttpError`'s from 400 to 599 (a success is a `Response`);
  anything else is refused like an unencodable return (500 +
  `BAD RETURN` in the log).
- **Size**: a text body (JSON, `text/*`, XML, JavaScript) is capped at
  `max_response_bytes` (10 MB) and any other body at
  `max_binary_response_bytes` (32 MB); see [Response size](#response-size).
- **Structural REST (authoring)**: `get` handlers execute against a
  read-only filesystem view (`ReadOnlyFS`) — a GET that writes gets a
  `PermissionError`, which teaches the agent better than a style rule.
  During *authoring* (ws-curl / test_app) mutating verbs get staged writes,
  atomic per request (a raise discards them). But **serving is frozen**
  (see below): a served handler is read-only regardless of verb, so a
  VFS write is always a 500. `AppsConfig(readonly_handlers=True)` makes
  authoring answer the same way: every handler, whatever its verb, runs
  against the read-only filesystem and cache, through ws-curl, test_app,
  a preview and a direct `dispatch` alike, on every executor, and
  the request's log says why a write was refused. It is about the
  workspace only — a handler still calls the host objects it is
  granted, and a database's write method still writes — and the agent's
  own tools still write the workspace. The apps notes then tell the agent every handler is
  read-only.
- **App state guidance — this is the load-bearing convention.** The
  workspace (`cache`, files) is **not** the app's database. It's the
  agent's authoring scratchpad, and the served snapshot is read-only, so
  anything a served app must *remember or share* has to live in an
  **external store injected via `host_objects`** — a sqlite/postgres
  client the handlers call. `cache`/files are for single-session,
  authoring-time state only; shared mutable state goes to the store,
  which owns its own concurrency (serving is lock-free). Under
  `readonly_handlers` it is the only place a handler can keep state,
  while authoring too. Tell the agent about the injected store with a
  `handler_example` that uses it, since the example is what an agent
  copies, and a **primer** for the rest (see the adapters). The
  `webapp` example shows the whole pattern.

### Table returns

A handler may return a table as the whole response:

```python
def get(req):
    df = load_sales()
    return df.groupby("year")["revenue"].sum()   # a Series: columns year, revenue
```

| Returned | Request's `Accept` | Response |
|---|---|---|
| `DataFrame`, `Series`, pyarrow `Table` or `RecordBatch`, or an object with `__arrow_c_stream__` (polars, a DuckDB relation, ...) | lists `application/vnd.apache.arrow.stream` | an Arrow IPC **stream** (`application/vnd.apache.arrow.stream`) |
| the same | anything else, or none | JSON rows: `[{"year": 2023, "revenue": 1.5e6}, ...]`, the shape of `df.to_dict("records")`, encoded by the rules above (NaN → `null`, dates → ISO 8601) |
| a table nested in a `dict`/`list` (`{"rows": df, "total": 42}`) | any | JSON, the table as its rows; Arrow applies only to a table that is the whole return |

- **Negotiation** reads `Accept` as HTTP defines it: media ranges,
  `q` values, `*/*`. Arrow is chosen only when the Arrow type is named
  with `q` above 0 and JSON is not ranked above it, so `*/*` (what a
  browser's `fetch` sends by default) gets JSON. A `dict` return asked
  for as Arrow is still JSON: `Accept` is a preference.
- **`Vary: Accept`** is on every response to a table return, since
  its body depends on that header. A `Response(body=df, headers=...)`
  keeps its own `Vary` and gains `Accept`. Other returns do not vary.
- **The index** follows one rule for JSON rows and Arrow alike: an
  index that only numbers the rows is dropped, and any other becomes
  columns, named as `reset_index()` names them.

  | Index | Columns |
  |---|---|
  | unnamed `RangeIndex`, whatever its start or step (`df.iloc[10:]`, `df.iloc[::2]`) | dropped |
  | unnamed, integer dtype (int, uint, nullable `Int64`), as `df[df.score > 50]` leaves | dropped |
  | named, of any kind (`groupby("year")` gives `year`; `set_index("id")` keeps `id`) | one column, the index's name |
  | unnamed, not integer (dates, strings, floats) | one column, `index` |
  | `MultiIndex` | one column per level; unnamed levels `level_0`, `level_1`, ... |

  The name decides: a named index is data, and an unnamed integer one
  is row positions. That is pyarrow's own default
  (`preserve_index=None`) in two places reversed. pyarrow drops a
  named `RangeIndex` (pandas 3 makes one from `set_index("id")` over
  consecutive ids), and keeps an unnamed integer index as
  `__index_level_0__`, which after a filter holds only the surviving
  rows' old positions. Name an index to keep it.
  A `Series` is one column named after it; an unnamed one is named
  `0`, as `to_frame()` names it. JSON rows are built with pandas alone,
  so they never need pyarrow; Arrow converts the same frame, so both
  carry the same columns. A frame with duplicate column names, or
  `MultiIndex` columns, has no row form and is refused.

- **pyarrow** is needed for Arrow output, where the handler runs. When
  Arrow is requested and pyarrow cannot be imported there:
  - if the request's `Accept` also explicitly accepts JSON with q
    above 0 (`application/json`, `application/*` or `*/*`, the most
    specific range covering JSON deciding), the answer is JSON rows, a
    normal 200 with `Vary: Accept`, and the request's log gets a
    `NOTE:` line:
    `Arrow was requested, but pyarrow is not available to this app's
    handlers, so JSON was sent (the request accepts JSON too): install
    pyarrow where they run to serve Arrow`;
  - otherwise, with Arrow the only acceptable type, the answer is
    **406** with the error body and a `NOT ACCEPTABLE:` line in its log
    saying `Arrow was requested, but pyarrow is not available to this
    app's handlers: install pyarrow where they run, or request JSON`.

  Never JSON the request did not accept. JSON rows for a pandas
  `DataFrame`/`Series` work without pyarrow. An `__arrow_c_stream__` object needs pyarrow to be read at
  all, so returned without it and asked for as JSON, it is a bad return
  (500 + `BAD RETURN`) naming pyarrow.

A page asks for Arrow with the header, and decodes with the
[apache-arrow](https://www.npmjs.com/package/apache-arrow) JS library:

```js
import { tableFromIPC } from "apache-arrow";

const res = await fetch("api/sales", {
  headers: { Accept: "application/vnd.apache.arrow.stream" },
});
if (!res.ok) throw new Error((await res.json()).error);
const table = tableFromIPC(await res.arrayBuffer());
```

apache-arrow is not built in: the embedder provides it to pages, as a
[vendored
asset](#vendored-assets-files-served-with-the-app-absent-from-the-workspace)
or from an allowed script host, and says so in `frontend_notes`. `ws-curl` saves a stream with `-o`:
`ws-curl -H 'Accept: application/vnd.apache.arrow.stream' -o
sales.arrow $APP_ORIGIN/api/sales`.

### Response size

Two caps, both set by the embedder on `AppsConfig` and neither
reachable from handler code:

| Body | Cap | Default |
|---|---|---|
| text: `text/*`, JSON, XML, JavaScript (including `+json` / `+xml` types) | `max_response_bytes` | 10 MB |
| anything else: images, `application/octet-stream`, an Arrow stream | `max_binary_response_bytes` | 32 MB |

Text versus binary is decided by the media type, by the same rule
`ws-curl` uses to decide whether a body is text. The caps are enforced
inside the handler's sandbox, right after the return is encoded, so an
oversized body never crosses back; the host checks again, which holds a
handler that replaced the encoder to the same caps. Over a cap, the
request answers 500, and the message, in the response and in the
request's log, says what to do instead:

```
JSON response is 12.3 MB, over the 10 MB limit for text: aggregate or paginate on the server, or return a table and request Arrow (limit 32 MB)
Arrow response is 40 MB, over the 32 MB limit for binary responses: filter or paginate on the server
```

An executor may carry only so much back from one execution, and
declares it (`Runtime.view_result_limit`). The effective cap is the
smaller of the configured one and that ceiling, and the message names
the ceiling when it is the one that binds (`... over the 6.3 MB this
executor can carry ...`). `LocalExecutor` has no ceiling.
`DudExecutor` sizes its transport to the caps for each handler
execution, up to 64 MiB of body, so the defaults work there unchanged.

Declared `static_assets` are exempt; a static file from the workspace
is held to the caps like a handler's body. A file asked for a byte
range at a time is judged whole, so one too big to serve is not served
in pieces either.

Static files, from the workspace and from `static_assets` alike, answer
a single `Range: bytes=…` with `206 Partial Content`, read only the
bytes asked for, and say `Accept-Ranges: bytes` on a whole response.
That is what lets a browser seek an `<audio>` or `<video>` clip: without
it, a player started part-way into a clip plays it from its beginning,
or not at all. Several ranges, another unit, or a Range carrying
`If-Range` get the whole file; a range starting past the end gets `416`.
Media files carry their own content type (`audio/wav`, `audio/mpeg`,
`video/mp4`, …), as do `gif`, `webp` and `jpeg` images.

`ws-curl` on a `DudExecutor` prints at most 768 KiB of body to stdout,
which is the frame its answer rides back into the guest on. A larger
body, or any binary one, belongs in a file: `ws-curl -o out.json ...`
writes it to the workspace whatever its size.

## Execution model (how a handler actually runs)

One core function, three consumers:

```
dispatch(ws, Request) -> Response
```

Dispatch resolves `/api/<name>` → `/workspace/app/api/<name>.py`, loads the file
source from the workspace fs, and executes it via the workspace's
extension surface (`Runtime.exec_python`, no commit) with:

- the handler source prepended, the verb function invoked in a small
  trailer, `req` passed via the established `inputs=` channel
  (picklable dataclass), and the response **encoded in the sandbox**
  (below);
- the same sandbox policy as `run_python` — handlers can do exactly
  what interactive agent code can do, nothing more (the symmetry rule);
- a per-request tick/timeout budget tighter than the interactive one
  (config: `AppsConfig.request_timeout`, `request_tick_limit`), and,
  when the embedder sets one, a hard deadline that answers 504
  (`request_deadline`, [below](#a-hard-deadline-request_deadline));
- the handler's stdout and traceback as the request's log (see
  [Request logs](#request-logs)), never a file in the workspace.

### Request logs

A request's log is what its handler said: a tagged traceback when it
raised, what it printed, and notes about the endpoint (`BAD RETURN`,
`NOTE:`, `DEADLINE`, a function that is not a verb, an asset that
shadows a file). It goes to whoever dispatched the request, and nothing
is written to the workspace:

- **`ws-curl`** prints it on stderr, in the same call as the response,
  so the agent sees why an endpoint failed without a second step.
- **`test_app`** lists each failed request with its handler's log under
  it (the app's own frames, trimmed to the last rows of a long one).
  With `log: true` the result adds the run's whole log: each `/api`
  request as `METHOD path -> status`, after whatever its handler said.
  Recording the successes is what makes an empty log mean *no request
  reached the backend* rather than *logging is broken*.
- **Any other dispatch** (an embedder's live preview, a direct
  `runtime.dispatch`) sends it to the runtime's `log_sink`, else to the
  `nontainer.apps` logger: request lines at debug, everything else as a
  warning. `dispatch(request, log=callback)` takes one request's log
  for the caller instead, which is what the two above do.

Static assets are not logged; they would bury the tracebacks. Because
nothing is written, a read-only request leaves the workspace as it
found it, and per-request atomicity (below) holds for the next
mutating one.

### Where the response is encoded

The encoding above runs **inside the sandbox the handler ran in**,
right after the verb function returns: the trailer hands the return to
an encoder that dispatch binds into the sandbox beside the contract
classes (`nontainer.apps.contract.nt__Encoder`), and all that crosses
back to the host is one tuple of primitives:

```
("nt-response/1", status: int, content_type: str, headers: dict[str, str], body: bytes)
("nt-noted-response/1", status, content_type, headers, body, note: str)  # served, note logged
("nt-refused/1", message: str)         # a return the rules above refuse (500)
("nt-not-acceptable/1", message: str)  # Arrow asked for, pyarrow missing (406)
```

So a handler answers with the **same bytes on every executor** —
`LocalExecutor` under any isolation, `DudExecutor` on any rung.
Carrying the return value back and encoding it host-side would make the
answer depend on what each executor can carry: dud's codec has no form
for a `date` or a numpy scalar, so such a return would never reach the
host at all.

The encoder is bound as a name rather than imported because the
sandbox policy refuses an import of nontainer from handler code, and
granting one would let every handler import the module. The name is in
the `nt__` space dispatch reserves for its own scaffolding
(`nt__req`, `nt__wire`), and replacing it from handler code gains
nothing a `Response` does not already allow: the host validates what
comes back either way.

The host reads only that tuple, and checks it strictly: exact built-in
types throughout, a status from 100 to 599, headers `str` to `str`, a
`bytes` body. A noted response is served like a plain one, and its note
is logged as `NOTE: ...`; it is flat for the same reason the others are,
so an executor carries it the way it carries any response. A refusal
is logged as `BAD RETURN: ...` and answers 500
with the message; a not-acceptable is logged as `NOT ACCEPTABLE: ...`
and answers 406 with `Vary: Accept`; anything else that is not a
response (the tuple missing, or replaced by handler code) answers 500
with an `ERROR` line in the log, and is never an exception out of
dispatch. The size caps are checked again on the host, and header
filtering applies after, as for any response.

The trailer carries the request's `Accept` header and the size caps
into the encoder. The caps are literals in the trailer's source, not
inputs, so no name the handler can bind changes them.

An executor may have its own ceiling on what one execution carries
back. dud caps each value on the wire at 8 MiB by default, which a body
reaches base64-encoded, so about 6.29 MB of body. `DudExecutor` asks
dud for caps sized to the configured response caps on every handler
execution (`ViewSpec.result_bytes`), up to 64 MiB of body, and
declares that as its ceiling (see [Response size](#response-size)).

On a VM rung the guest has no nontainer installed, so the encoder
arrives the way the contract classes do: as the source of
`nontainer/apps/contract.py`, which the guest builds into a module. That
module imports only the standard library (numpy, pandas and pyarrow
only when encoding a value of theirs), and a test pins it.

While an app is authored, handler executions hold the same
per-workspace lock as tool calls — serialized per session, by design
(handlers are ms-scale). A frozen snapshot takes no lock, and its
requests run side by side ([below](#live-serving-frozen-snapshots)).

Consumers:

1. **`ws-curl` terminal builtin** (ships with `[apps]`; `enable_apps(ws,
   config)` registers it, whether or not an app tree exists yet): `ws-curl [-X POST] [-d body]
   $APP_ORIGIN/api/scores?limit=3` → dispatch → response rendered to the pipeline.
   Use `ws-curl --help` for options. `ws-curl --json @event.json
   $APP_ORIGIN/api/events` posts the workspace file as JSON (up to 1 MiB).
   Relative paths start at the shell's working directory.
2. **`test_app`** (headless verify): Playwright intercepts ALL requests
   from a fresh browser context via `page.route` — static paths served
   from the workspace fs, `/api/*` through dispatch, external scripts
   refused except from `AppsConfig.script_hosts` (default: esm.sh and
   friends for HTM/Preact), external data, imagery, styles and fonts
   let through from any https host as the served CSP allows. The
   workspace IS the origin; no port, no server.
3. **Live serving** (embedder opt-in): a Starlette `Router` mounted
   by the host app at `/apps/{token}/{path}`, resolving token →
   workspace via an embedder-supplied lookup. Same dispatch, same
   static serving.

### A hard deadline: `request_deadline`

`request_timeout` is a budget the handler's code is checked against as
it runs. A handler blocked in a call (`time.sleep`, a synchronous HTTP
client, a socket read) reaches no check until the call returns, so it
runs on past its timeout and can still answer 200, late. An embedder
that has to bound how long it waits for an answer sets a deadline too:

```python
AppsConfig(request_timeout=5.0, request_deadline=8.0)
```

The deadline is kept outside the handler and stops for nothing. When it
passes:

- the handler's worker is killed, and the request answers **504** with
  `{"error": "the handler did not answer within 8s"}`;
- the request's log gets a `DEADLINE` line that names the usual cause
  and its fix;
- a write the request staged is discarded, as on any handler error, and
  nothing the handler would have returned is sent.

It counts from when the executor takes the call, so starting a worker
for it counts too. A start that takes the whole deadline isn't cut
short, but the handler doesn't run, and a pooled worker is kept for the
next request. Each call has its own deadline: a request that runs past it
leaves the others, concurrent requests to the same published app
included, to finish as they would. Set it above `request_timeout`. A
handler that computes too long then still gets the 500 with its
traceback, and keeps its worker; only one stuck in a call is killed.

Two things can hold the 504 past the deadline itself:

- **A host object's call** runs in the host, where killing the worker
  can't reach it. The deadline lands as soon as the call returns, and
  the handler's answer is never sent, but a slow host object holds the
  request until then. Bound those yourself.
- **Cleanup.** The 504 returns once the killed worker is reaped and its
  pool slot is free. Under `PythonConfig.supervise_tree` it also waits
  until the processes that worker started are confirmed gone, for up to
  `tree_grace` plus a second; `drain()` accounts for any still being
  ended after that. So once the 504 is back, the capacity the request
  held can be reused.

The next request on that slot starts a fresh worker and pays for its
start: cheap for a stdlib policy, slow once pandas or plotly are
granted. Leave the deadline room for that start, or start workers ahead
of traffic (`PythonConfig.warm_view_workers`, `Runtime.warm`).

The deadline needs a worker to kill, which means the local executor
under process or kernel isolation. Anywhere else that runs handlers
(`isolation="none"`, `DudExecutor`), building the app runtime with one
raises `NotSupportedError` rather than serve handlers it can't bound.

## Frontend tooling

Structural constraint first: termish commands are pure-Python over the
`FileSystem` protocol — **external binaries (esbuild, node) cannot see
a virtual filesystem**. That wall sorts the options:

What works without a build, for an embedder that vendors nothing and
can reach the CDN allowlist. The built-in `frontend_notes` block
recommends plain DOM first and teaches (1) for components; an embedder
that ships its own stack replaces that block wholesale, including which
approach to prefer, so the list is not a ranking.

1. **HTM + Preact, no build** — `import from 'https://esm.sh/preact'`
   + `html\`...\`` templates. What the built-in block teaches.
2. **Vanilla ESM + import maps** — multi-file module structure with
   bare specifiers mapped to esm.sh in `index.html`. Just modern JS.
   An import map can also be injected by a loader script before it
   imports, so a page need not carry one.
3. **JSX transpiled in the browser** — real JSX, the most-trained
   frontend idiom, with zero server tooling.

   Two things about (3) are measured rather than assumed, because the
   obvious approach fails in a way nothing reports. `@babel/standalone`
   is ~3.1MB, and its `transformScriptTags` entry point compiles to a
   **Blob** the served CSP refuses — the case *Script hosts* below is
   written around; inject the compiled source INLINE instead. And a
   line-preserving transpiler (sucrase, ~200KB) keeps `Error.stack`
   pointing at the agent's own JSX line, which test_app then quotes;
   add `//# sourceURL=app.jsx` so the frame names the file at all
   (`sourceMappingURL` does not reach `Error.stack`).

Deliberately out of scope:

- **esbuild as a termish command** — needs real files; viable later
  as an opt-in injected command restricted to a writable `Mount`
  ("external binaries need real files" — the same
  rule as sqlite app state). The materialize-shuttle variant (export
  /workspace/app to a temp dir, build, re-import dist/) is explicitly rejected:
  mostly-works complexity of exactly the kind this design keeps
  killing.
- **Node toolchains** (vite/npm) — same verdict as run-ts; deferred.

The insight: agents don't need build *tooling*, they need build
*semantics* — and at agent-app scale the browser supplies those
itself.

test_app sends the served CSP, so an approach that only works without
one fails verification instead of passing and breaking published. That
is why the blob caveat above is a blocker rather than a preference.

### Browser libraries

Opt in with `BrowserLibraries`. The owner works in `shared/NAME/` and
peers install a [managed copy](commons.md#browser-libraries) in
`vendor/NAME/`. A page includes `<script src="_libs/imports.js"></script>`
once before any module or JSX loader. The synchronous script generates
one import map for both roots. Installing or removing a library takes
effect on reload. Existing pages with their own import map need to
consolidate it first. The example assumes an app-root page.

```python
from nontainer.apps import AppsConfig, BrowserLibraries, browser_paths, enable_apps

libraries = BrowserLibraries()
config = AppsConfig(browser_libraries=libraries)
runtime = enable_apps(ws, config)
# After committing, publish from the same clean workspace under its turn lock.
published = store.publish(ws, "daily", paths=browser_paths(ws, libraries))
```

Use the same config for `skill_mounts`, `enable_apps` and `build_router`.
Register [Commons](commons.md) for `ws-lib`. The generic `Store.publish`
default stays unchanged. Keep browser support enabled when serving the
snapshot. No peer, live mount or compiler is needed for replay.

- Treat every `dist/` with an `index.js` in either root as public,
  even without an `ABOUT.md` or a page import. Every visible library
  travels with the app. Publication includes JS, MJS, CSS, JSON, common
  raster images and WOFF fonts with simple filenames. Keep secrets out.
  Hidden files, source maps, Python and files outside dist stay off this
  surface. Library code runs with the page's privileges.
- The app-relative `_libs/` prefix is reserved. Existing host imports
  win, then the local shared package, then the installed one. A package
  owns its whole subtree. Host imports map bare names to app-relative
  static assets, for example `BrowserLibraries(imports={"react":
  "./vendor/react.min.js"})`. This URL is separate from workspace
  `vendor/`. The bootstrap requires a CSP permitting an inline import map.
- Optionally supply a trusted local Sucrase ESM bundle with
  `BrowserLibraries(sucrase=path)`. Run `ws-lib build charts` for one
  `shared/charts/src/index.tsx`, `.ts` or `.jsx` file. The command
  transforms source text in a separate offline browser page. It writes
  `dist/index.js` and refuses to overwrite handwritten or edited output.
  Commit the result with its source. Run the command again after edits.
  JSX uses the automatic runtime, so provide `react/jsx-runtime` in the
  host imports. The transform preserves module specifiers. It does no
  type checking or bundling.

### A read-only building-apps skill

Use the same configuration for authoring, serving and the guide. Mount
the guide when opening the workspace, before creating the agent's tools.

```python
from nontainer import apps, workspace

config = apps.AppsConfig()
ws = workspace("demo", memory=True, mounts=apps.skill_mounts(config))
runtime = apps.enable_apps(ws, config)
```

Pass `root=...` to both helpers when using a custom workspace root.
The agent sees one `skills/building-apps/SKILL.md` and can copy a working
HTML and JavaScript page, Python handler and test. The mounted guide
shortens the terminal primer. Explicit `frontend_notes`, `handler_example`
and `apps_primer` still apply. Keep them short and put detailed instructions
in the skill. Existing workspaces opt in by adding the mount.

#### Customize the skill

```python
from pathlib import Path

config = apps.AppsConfig(
    script_hosts=(),
    skill=apps.AppSkill(
        extensions=Path("app-guidance"),
        starter="dashboard",
        schedules=True,
    ),
)
mounts = apps.skill_mounts(config)
```

An extension directory can contain any of the following files.

```text
app-guidance/
  essentials.md
  frontend.md
  references/database.md
  starters/dashboard/
    ABOUT.md
    app/index.html
    app/api/summary.py
    tests/test_summary.py
```

- Put critical host rules in `essentials.md`. They appear before the
  starter instructions. For example, a host that provides a test store
  can explain how to bind it here and link to `host/references/database.md`.
- `frontend.md` replaces the short default frontend section. The SDK
  keeps the verification checklist, handler contract and testing guidance.
- Files under `references/` appear under `host/references/`. Link to
  them from your Markdown. Paths are relative to the skill root.
- Supplying starters replaces the vanilla collection. Each starter needs
  an `app/` tree and an `ABOUT.md` with a one-line `description` in
  frontmatter. Use letters, digits, underscores and internal hyphens for
  directory names. The default is the first starter in alphabetical order
  unless selected explicitly. The copy command includes the project's
  top-level files and directories except `ABOUT.md`.

```markdown
---
description: A dashboard with a filtered summary and a handler test.
---

Run ws-pytest before opening the page.
```

The host can pass a tuple of extension directories selected for a session.
Essentials appear in order. Duplicate references, multiple frontend sections,
symlinks and unknown extension paths are errors. Keep only agent-readable
material in these directories. Hidden files and Python caches are skipped.
A starter is ordinary source code. Run its tests before shipping it.

Set `schedules=True` only when the embedding runs live app schedules.
It includes the portable route contract and enables the cross-reference
from the workspace scheduling skill. Describe local activation and simulation
in your host guidance. This flag grants no new commands or access.

`skill_mounts` reuses a private temporary directory for each distinct
guide until process exit. Build once per host configuration. For hosts
that already build skill directories, `apps.skill_files(config)` returns
a fresh mapping of relative paths to bytes. Write that mapping under
`building-apps/` in your existing read-only skill set. Use one mounting
method per workspace.

### Vendored assets: files served with the app, absent from the workspace

`AppsConfig.static_assets` maps a URL prefix to a host directory:

```python
config = AppsConfig(static_assets={"vendor": "/srv/appassets"})
runtime = enable_apps(ws, config)
app.mount("/apps", build_router(resolve, config=config))   # the SAME config
```

`/srv/appassets/mui.js` then serves at `vendor/mui.js`, for the agent's
`ws-curl`, for test_app, for the live preview, and for a published
snapshot — all four go through `dispatch`, so one declaration covers
them. This is the air-gap answer, and the way to put a house component
library in front of an agent.

A source may also be files in memory rather than a directory, for an
asset the embedder builds instead of ships, such as a manifest composed
from its own settings at startup:

```python
config = AppsConfig(static_assets={
    "vendor": "/srv/appassets",
    "vendor/_generated": {"manifest.json": manifest_bytes},
})
```

The paths follow a directory's rules (relative, no `.` or `..`, no
path that is also another's directory), the bytes must be `bytes`, and
the config keeps its own read-only copy: different bytes are a new config. An
empty mapping is refused: it would claim its whole prefix and serve
nothing. No
file is written, so there is nothing for a temporary directory's
cleanup to take or for processes with different settings to overwrite.

**It is deliberately not a `Mount`.** A mount puts files in the
workspace, where the agent can read them and a remote executor ships
them to its guest. These bytes are not workspace state: they are fixed,
identical across every session, authored by nobody in the loop, and
consumed by the browser at request time. The right analogy is the
backend one — **static assets are to the browser what `host_objects`
are to handlers**: an embedder-supplied capability reached at request
time, outside the versioning plane. So they cost nothing in commits or
forks, never enter a guest tree, and a published snapshot needs no copy.

What follows from that:

- **The agent cannot `ls`, read, or edit them**, and is told so in the
  apps notes — a sentence derived from `static_assets` itself, not
  hand-written into `apps_primer`, so the two cannot drift. It *can*
  request one (`ws-curl $APP_ORIGIN/vendor/lib.js | head -c 300`), which is
  enough to confirm a bundle is really there.
- **No `script_hosts` entry is needed.** Vendored assets are
  same-origin, and `'self'` is always allowed by the served CSP. Adding
  a host for them would loosen the supply-chain pin for nothing.
- **`api/`, `logs/` and `screenshots/` cannot be claimed.** Static
  serving refuses those directories before it looks for an asset, so a
  prefix there could never serve, and `enable_apps` refuses it.
- **Prefixes may nest, and the most specific wins.** With `vendor` and
  `vendor/charts` both declared, `vendor/charts/plot.js` comes from the
  `vendor/charts` directory whatever order the mapping lists them in, as
  a path lands on its deepest mount point. That directory claims the
  whole of its prefix: a file missing there is a 404, not a look in
  `vendor`'s. Two spellings of one prefix (`vendor` and `vendor/`) are
  refused.
- **Assets win over a workspace file at the same path**, and the
  collision is noted in the request's log rather than shadowed silently — an
  agent that writes `app/vendor/lib.js` and sees no change would
  otherwise debug the app.
- **They are exempt from the response-size caps.** Those catch a
  handler returning something runaway; an asset's size is a decision the
  embedder already made.
- **Readable ≠ servable.** A minified bundle teaches an agent nothing,
  so if it needs to *understand* a private library, ship a curated API
  surface — a components manifest, a props cheatsheet, a working example
  page — as a seeded skill, where reference files are working files to
  copy. A few KB that helps, instead of a few MB that doesn't.
- The two mechanisms compose: an embedder wanting the real source
  readable can declare `static_assets` *and* mount the unminified
  source.

The one obligation: declare it on the **one** `AppsConfig` passed to
both `enable_apps` and `build_router`. Assets present while authoring
and missing while serving are an app that verifies green and 404s
published — see the delivery note below.

**And tell the agent where the libraries are** — `static_assets` puts
the bytes in place, `frontend_notes` says they exist. See below; a
vendored stack the prompt still describes as living on a CDN is only
half a deployment.

### Frontend libraries: `frontend_notes` (the embedder's, not ours)

Once an embedder can supply the libraries, the prompt can no longer
hardcode which approach to take or where the code comes from.
`AppsConfig.frontend_notes` is the one block that states **the default
frontend choice and its supply** — which approach to reach for, which
libraries exist, and how to import them — and it **replaces** rather
than appends:

```python
AppsConfig(
    static_assets={"vendor": "/srv/appassets"},
    frontend_notes=(
        "Charts: <script src='vendor/plotly.min.js'></script> (window.Plotly).\n"
        "Components: import { h, render } from 'vendor/preact.mjs'."
    ),
)
```

- `None` (default) keeps the built-in block — *plain DOM is the most
  reliable choice*, Preact/htm from esm.sh, plotly from jsdelivr. That
  is the right answer when nothing is vendored and the allowlist is
  reachable, so a plain install sees no change.
- `""` omits it, for an embedder that would rather say nothing.
- A string replaces it. Import
  `nontainer.adapters.render.DEFAULT_FRONTEND_NOTES` to extend the
  default instead of discarding it.

**Why replace, not append.** `apps_primer` appends, which is right for
additive guidance and wrong here: the built-in block says *copy this
known-good pattern exactly* and names a CDN. An embedder correcting it
from below would leave the wrong instruction both first and more
emphatic. For an air-gapped deployment the agent would follow it, and
the block that fails is precisely the one it was told to trust.

**What stays in the template regardless:** relative URLs, and the rule
against swapping a named import for a `<script src>` build or a guessed
global. Those describe the shape of the code rather than which approach
to take, they are true wherever the bytes come from, and agents get them
wrong often enough that no embedder should be able to drop them by
accident.

*"Plain DOM is the most reliable choice"* is **not** in that set, though
it reads like it. It is a default-CHOICE opinion, written when the only
alternative was Preact over a CDN — and for an embedder that vendors a
component library and wants every app to look like it came from the same
place, it is precisely wrong. A prompt cannot both recommend plain DOM
and steer at a design system; the emphatic sentence wins, and it should
be the embedder's.

The anti-guessing rule in particular belongs in the template *because*
of this seam, not despite it: a vendored `vendor/mui.js` gives an agent
no CDN URL to anchor on, so reaching for `window.MUI` from memory gets
more likely, not less. The guidance must not travel with the block an
embedder replaces.

Air-gapped deployments will usually also set `script_hosts=()`, which
states the rule positively — *scripts may load only from this app
itself* — rather than printing an empty allowlist.

### The handler example: `handler_example` (where state goes)

The notes show one handler before the rules, and that example is what
an agent copies for its first endpoint. Where a handler keeps state is
the embedder's question, the way the library list is:
`AppsConfig.handler_example` replaces the built-in block, for the same
reason `frontend_notes` does — a rule in `apps_primer` underneath an
example that shows the other store is a rule the copied code already
contradicts.

```python
AppsConfig(handler_example=(
    "Handlers export verb functions; example __WS__/app/api/notes.py:\n\n"
    "    from host import db\n\n"
    "    def get(req):\n"
    "        return {'notes': db.list()}\n"
))
```

- `None` (default) keeps the built-in `get`, which reads a file under
  `app/data/` and writes nothing. It keeps no state in `cache` or in
  workspace files because a published app can do neither: a
  publication carries `app/` and no cache, and its handlers are
  read-only for every verb.
- `""` omits it, leaving the rules with no worked example.
- A string replaces it. `__WS__` becomes the workspace root, as
  everywhere else in the notes, and the block carries its own opening
  line so a replacement can name its own file.

**What stays nontainer's either way:** only verb functions
(get/post/put/delete/patch) are routed, the return shapes, `HttpError`,
and the read-only filesystem and cache a GET handler runs under (every
handler, once published or under `readonly_handlers`). Those are the
dispatcher's contract, not a house style.

### Script hosts: one declaration, four surfaces

`AppsConfig.script_hosts` is the single statement of where browser
scripts may load from. Everything that used to be hand-synced derives
from it: test_app's request interception, the served-HTML CSP's
`script-src` (`serve.build_csp`), the allowlist sentence in the
agent-facing apps notes, and ws-curl's external-URL error. What verifies
headlessly, what serves published, and what the agent is *told* cannot
disagree.

**test_app sends the served policy, it doesn't just mimic it.**
Interception reproduces a CSP's *origin* rules faithfully, and for a
long time that was taken as equivalent. It isn't: a CSP also governs
*behaviour* — `eval`, `new Function`, blob workers, blob module
scripts — and none of that involves a request there is anything to
intercept. So test_app also sets the real `Content-Security-Policy`
header on served HTML, derived from `AppsConfig.csp` (which defaults to
`build_csp(script_hosts)`).

The case that forced it: `Babel.transformScriptTags()` — the obvious
entry point for browser-side JSX — compiles to a **blob** and loads it
as a module script. Under interception that passes; under the served
policy `script-src` has no `blob:` and it is refused. Worse, a refused
script does not throw, so a page-level `try`/`catch` sees nothing and
`page_errors` stays empty. The app verified green and was silently
broken once published.

Declare the policy on the config rather than only on
`build_router(csp=…)`: verification reads the config, so a policy passed
only to the router is one test_app never sees. `csp=""` disables it in
both places.

**`blob:` is allowed for images and media, and refused for code.** The
default policy carries `img-src 'self' https: data: blob:` and the same
list on `media-src`. A blob URL names bytes the page already holds, in
this document and on this origin — it reaches no other origin's data,
and as an image or a video it is *displayed*, never executed, which is
the risk class `data:` already had on those directives. Charting
libraries need it: plotly rasterizes by drawing a Blob-backed `<img>`
onto a canvas, so without it the modebar's *download as png* and
`Plotly.toImage()` fail, and only once published — an image violation
is a warning during verification, not a failure. A blob-loaded script or
worker is the opposite case, code from a source no allowlist can name,
so `script-src` still has no `blob:` and no `worker-src`/`child-src` is
added (they fall through to `default-src 'self'`).

**`'wasm-unsafe-eval'` is in the derived `script-src`.** Browsers gate
WebAssembly compilation on `script-src`, so without it a library with a
wasm core (duckdb-wasm, sql.js, pyodide) cannot load. It permits wasm
compilation only, not `eval`.

**`csp_extend` widens a directive; `csp` replaces the policy.**
`AppsConfig.csp_extend={"connect-src": ("http://api.internal",)}` appends
those sources to the derived policy (de-duplicated, derived sources
first), or adds a directive it does not
name at all. It cannot remove a source — a policy that must be *tighter*
is written out whole in `csp`, and setting both raises. The reason to
prefer it over a copied policy is the same one that put the CSP behind
`script_hosts`: a verbatim string is a snapshot, and it silently misses
whatever the derived policy gains later (`'wasm-unsafe-eval'` was such a
gain). The case it exists for is an intranet deployment where the
browser is the only network path an app has — handlers have no network —
and the tile server or API answers on plain `http://`, which
`connect-src 'self' https:` refuses.

Interception follows the resolved policy for those resources, not just
for scripts. It has its own rule — scripts from `script_hosts`; data,
imagery, styles and fonts from any https host — and a request the *policy* permits is
let through on top of it, so an http host in `img-src` or `connect-src`,
or a framed origin in `frame-src`, verifies the way it serves. Widening
a directive an embedder cannot verify against would be the divergence
this harness exists to close, pointed at a false red.

**The configured policy is the one that goes on the wire.** A handler
returning its own `Content-Security-Policy` header does not get it
served — contained code does not choose its own containment. That is
one case of a general rule: handler response headers are allowlisted
the way request headers are. `content-type`, `cache-control`, `vary`,
`etag`, `last-modified`, `content-disposition`, `location`,
`accept-ranges`, `content-range`, and any
`x-*` custom header reach the browser; everything else is dropped,
because the rest grant privileges on the *embedder's* serving origin —
`set-cookie` plants a cookie there, `access-control-allow-*` hands
other origins read access to responses the embedder isolated, and
`x-frame-options` decides embedding. test_app applies the same filter,
so an app cannot verify against a header it will never be served. An
embedder who needs one of those wraps the mountable router in
middleware of their own; there is no config flag, which is what keeps
the guarantee structural.

Two edges of that rule are worth naming. `vary` is allowed because it
cannot be split from `cache-control`: a handler may vary its output on
an allowlisted request header (`authorization`, or an `x-*` tenant id),
and a cacheable response that does not say what it varied on lets a
shared cache key on the URL alone and hand one caller's variant to the
next. And the `x-*` allowance is not blanket — that namespace also
carries commands a server in front *executes* rather than forwards, so
`x-accel-*` (nginx), `x-sendfile` and `x-lighttpd-send-file` are
refused; without that, a handler could reach an internal location
through the proxy. That list is not exhaustive, which leaves an
obligation on whoever deploys this — see **Hosting for real (the
embedder's half)**.

A violation is reported in `[rejected requests]` phrased as the fix, and
an external script the allowlist doesn't cover keeps the allowlist
wording it always had — the browser now refuses it before interception
can, and enforcing a policy must not *downgrade* a diagnostic.

`AppsConfig.apps_primer` is embedder guidance appended to those notes —
the place to teach a private component library's known-good import
block, in the same copy-this-exactly style as the built-in Preact
pattern:

```python
config = AppsConfig(
    script_hosts=(*DEFAULT_SCRIPT_HOSTS, "esm.corp.internal"),
    apps_primer=(
        "House design system: import { Button, DataGrid } from "
        "'https://esm.corp.internal/@acme/design-system@3' — "
        "copy this import exactly."
    ),
)
runtime = enable_apps(ws, config)
```

A private npm registry (Artifactory etc.) is not directly usable here:
registries serve package *tarballs* (CJS, bare specifiers), not
browser-loadable ES modules. The working pattern is a self-hosted
esm.sh instance configured with the private registry as its upstream,
added to `script_hosts` as above — or prebuilt ESM bundles served
same-origin, which need no `script_hosts` entry since `'self'` is
always allowed: declared as `static_assets`, or written into the app
tree (`app/vendor/lib.js`, imported by the relative URL
`vendor/lib.js`).

An air-gapped deployment today declares `static_assets`, replaces
`frontend_notes` to say where the libraries are, and sets
`script_hosts=()`. What it cannot yet do is catch the public URLs an
agent reaches for by reflex: rerouting those is a designed-for-later
shape (a `script_mirrors` host→mirror map: test_app reroutes
intercepted requests; served HTML gets an injected import map remapping
the URL prefixes). Where the deployment can manage split-horizon DNS
plus an internal CA, that solves it below nontainer with no config at
all — only the test_app browser's CA trust needs care.

## Namespace access from app code

Three tiers, three mechanisms (all reuse existing machinery):

1. **Handlers (backend) get the agent namespace by construction.**
   Dispatch runs through the same `exec_python` path as `run_python`:
   same policy, same injected `cache` and `host_objects`. A handler
   calling `db.query(...)` or reading `cache['scores']` needs no new
   mechanism. Purity refinement: GET handlers get a **read-only cache
   view** to match their read-only filesystem (a GET that writes cache
   raises, same lesson).
2. **Host objects do real I/O naturally when they're C-backed.** An
   embedder-provided sqlite client in `host_objects` works against
   real files with no grant: C extensions bypass monkeyfs's
   Python-level patches. Caveat: in-process, *Python-level* `open()`
   inside a host object's methods runs while the patch context is
   active and hits the VFS — C-level I/O is the clean path. Under
   process isolation a host object's methods run in the host process,
   outside the patch, so its `open()` reaches the real filesystem. (Known gap: no
   per-host-object grant flags yet, parallel to `ModuleGrant`; add a
   `HostObjectGrant` if a pure-Python host resource needs real fs.)
3. **Frontends get NO framework bridge — they talk to agent-written
   handlers, period.** A blanket "read a cache key from the frontend"
   bridge only makes sense when apps have no backend; here handlers are
   first-class, so it's unnecessary. An agent exposing cache data to
   its UI writes the two-line handler and
   thereby chooses *which* keys are visible, with what shaping — a
   deliberate API instead of a blanket cache-enumeration surface. No
   reserved routes, no exposure config, one fewer boundary to secure.

## test_app

Tool signature (exposed by adapters alongside terminal/run_python when
`[apps]` is installed and enabled):

```
test_app(actions: list[Action], viewport: str|dict = "desktop",
         bind: dict | None = None) -> TestAppResult
```

`bind={"db": "testdb"}` runs the page against a different host object
than the session binds under that name: for the requests this run makes,
a handler that reads `db` (bare, or `from host import db`) gets the host
object `testdb`. Nothing else changes: the handler's code is the code
that publishes, and only what it is handed differs, as with ws-pytest's
`call(..., db=testdb)`. Both names must be host objects the session
binds; anything else is refused before the browser starts, with the
names there are. Requests from outside the run (a person on the live
preview at the same moment) are untouched.

Nothing is bound unless a run asks: which names to bind, and when, is
the embedder's to teach (a studio whose handlers keep state in `db` and
which binds a test store as `testdb` teaches `bind={"db": "testdb"}` for a
browser check). The result says what a run bound (`TestAppResult.bound`),
so a run against a stand-in never reads as one against the real object.
nontainer does not reset or seed the bound object: it is the embedder's,
and whatever it holds when the run starts is what the page sees.

`ws-curl` takes the same binding for one request:
`ws-curl --bind db=testdb -X POST --json '{...}' $APP_ORIGIN/api/x`
(repeatable), and says what it bound on stderr.

Actions: `{"click": selector}`, `{"type": [selector, text]}`,
`{"select": [selector, value]}`, `{"read": selector}`, `{"eval": js}`,
`{"assert": js}`, `{"press": key}`, `{"goto": "about.html"}` (a page of
the app, by relative URL),
`{"screenshot": true}` (optionally with `"grid"` and `"label"`, below),
`{"wait": ms}`.

`press` sends real key events through the browser's keyboard
(Playwright key names: `"ArrowLeft"`, `" "`, `"Enter"`, `"a"`). They reach
the focused element and bubble to `document` and `window`, so a page
hears them wherever it listens, which a `KeyboardEvent` dispatched from
`eval` does not: it reaches only the target it is dispatched on, and a
game listening on `window` never hears one sent to `document`. A list
presses keys in order; `"hold": ms` keeps each key down that long (a
ship that moves while the arrow is held); `"on": selector` focuses an
element first.

`viewport` is a preset (`"desktop"` 1280×800, `"tablet"`, `"mobile"`,
`"hd"` 1920×1080), a size as `"WIDTHxHEIGHT"`, or `{"width": W,
"height": H}` (a JSON string of one is accepted too; models send objects
that way). Anything else is refused with the forms it accepts, rather
than silently run at the desktop size. A page built to a fixed size (a
slide, a video composition's 1920×1080 stage) needs a viewport that
holds it: at `"desktop"` every screenshot of it loses its right third.

- Waiting is two-tier. The idiom is OUTCOME-based — assertions that
  retry — and the `assert` action follows it, polled from the harness
  with `page.evaluate` until truthy or ~2s. (NOT Playwright's
  `wait_for_function`: it installs its poller into the page, which
  needs `'unsafe-eval'` — withheld by the CSP test_app now sends, so
  every retry died and a correct app that settles asynchronously
  failed. The deadline bounds each evaluation, since `evaluate` awaits
  a promise the expression returns.) But
  expectation-free `read` observations have no outcome to retry
  against (`networkidle` is sticky post-navigation and discouraged
  upstream), so the actions that change the page (`click`, `type`,
  `select`, `press`, `goto`) settle after acting, and `read` and `eval`
  before observing, via an idle-gap heuristic: track in-flight requests, wait for
  a 300ms quiet gap, capped (`settle_cap`, default 5s). Quiet counts
  only once a round trip to the page confirms it: the request events
  arrive through the Playwright driver, and a driver short of CPU
  delivers them late. A settle that
  exits via the cap attaches a stale-risk note to that action's result
  instead of silently passing — false-green is the failure an agent
  can't catch. Slow apps use `{"wait": ms}`, up to `action_timeout_ms`
  (5s). Prefer `assert` over
  `read`-and-check when a condition is known — it's the robust form
  (no heuristic can wait for a fetch that hasn't *started* yet; retry
  semantics can).
- Every wait is bounded, so no action can hold a run, and the tool
  call waiting on it, open. An `eval` whose expression has not settled
  within `eval_timeout_ms` (10s) fails as timed out, and a run still
  going at `run_timeout_ms` (60s) stops: the action in progress fails
  with the budget named, the actions before it keep their results, and
  the report comes back as any failed run's does. A page whose script
  never yields answers neither a screenshot nor an evaluate, so the
  failure screenshot and the policy-refusal harvest each get two
  seconds, and closing the run's context ends the page either way.
- A run can be stopped from outside. `test_app(cancelled=...)` takes a
  callable, the caller's and not part of the request, that is asked
  every 100ms; a true answer stops the run as its budget does, with the
  action in progress failed as cancelled. The check must answer
  promptly, as a flag read does: it is asked on a small pool of threads
  every run shares, and one that blocks holds a thread of it. The MCP adapter stops a run
  when the client cancels the request, and the agno adapter when the
  agno run is cancelled (`Agent.cancel_run`, read through
  `nontainer.adapters.agno.run_cancelled`). A cancelled
  `PlaywrightDriver.arun` stops its run the same way. The agent's
  `test_app` (the toolset's) also stops when the workspace's runtime is
  interrupted after the call began (`ws.runtime.interrupt()`, how a host
  stops the turn a call is running in).
- A run returns only once its page is closed and the requests that page
  sent have been answered. A handler runs in a thread that can't be
  stopped, so the run waits for it, and nothing a handler writes lands
  after the result. A workspace runs its handlers one at a time, so the
  run waits while they keep finishing and gives up only once none has
  finished in the handlers' own limit plus five seconds (a handler that
  outruns its own limit), with a warning in the log. That limit is
  `request_deadline` when one is set, since nothing pauses it, and
  `request_timeout` otherwise. A
  request that hasn't reached a handler when the run ends, one still
  waiting for the workspace's lock behind another call, is declined
  (503) and never runs, so it can't write after the result either. A
  cancel waits for the same cleanup before it propagates, and a run
  queued for a browser slot when it is cancelled stops there, without
  opening a page.
- `select` is separate from `type` because they are separate
  Playwright calls: `fill()` raises on a `<select>`. It matches the
  option by value, then by visible label — agents pass whichever the
  DOM showed them — and `type` aimed at a `<select>` names `select` in
  its error rather than leaving the agent to rediscover
  `dispatchEvent(new Event('change'))`.
- Repeated console lines collapse to one entry with an `(xN)` count.
  A chatty CDN warning otherwise crowds out the console tail, which is
  what an agent actually reads.
- **A page error is attributed to the agent's own code, and quotes it.**
  A stack is mostly somebody else's: with a component library in play
  the top frame is deep inside a bundle and the actionable line is
  below it, so reporting the *first* frame reports the least useful
  one. test_app picks the first frame in a file the agent authored,
  says how many it skipped, and prints that source line:

  ```
  TypeError: svae is not a function (at Dashboard (app.js:42:13), +4 frames above it in library code)
       42 | <Button onClick={svae}>Save</Button>
  ```

  Frames are classified against what is actually being served: the
  synthetic test_app origin and bare `//# sourceURL=` names resolve to
  workspace files; a declared `static_assets` prefix or a third-party
  host is *library* code; `blob:`/`data:`/eval is *generated* code with
  no file to open. An inline `<script>` reports the document URL, which
  resolves to `index.html` — the common case in a first app.

  When no frame is the agent's, it says so (`no frame in your own files
  — all 6 frames are in library code`) instead of printing a location
  from a bundle. Same rule as the parse-error branch: a misleading
  diagnostic is worse than an absent one, because it sends the repair
  loop somewhere the agent cannot fix.
- `TestAppResult.ok` is: loaded, no action errored, no assert falsy, no
  page error, no CSP violation stopped code running, and no request
  used an **absolute url**. A request the app answered with an error
  status is listed (`failed_requests`) but does not fail the run by
  itself, since a check may expect it. A refused image or font is a warning; refused *code* is a
  failure, and so is a relocatability bug — the harness 404s an absolute
  path with a JSON body, so an app that calls `.json()` without checking
  `.ok` renders as if fine while being broken in production.
- **`read` and `eval` both settle before observing** — they are the two
  expectation-free observations.
- **A failed action captures the page.** The run stops there, so it is
  the last look available; without it the agent re-runs the whole test
  to add a screenshot. A selector that missed also gets the ids and
  `data-key`s actually present — Playwright says only what it waited
  for, which leaves an agent re-guessing blind.
- `TestAppResult`: per-action results, console messages, page errors,
  refused requests phrased as fixes (`rejected`), requests answered
  with an error status and their handlers' logs (`failed_requests`),
  the run's binding (`bound`), a `load_error`, the run's whole log when
  asked for (`log`), and its captures (`captures`: a name and the PNG
  bytes each, in capture order). The run writes nothing to the
  workspace. The rendered text numbers the captures (`capture 1`,
  `capture 2`, ...) and says which action each followed; the bytes
  never go inline in model text, and the toolset returns them as the
  call's images, in the same order.
- Results are capped by count: 100 distinct console lines (the
  rendering shows the last 10, plus up to 5 earlier errors or warnings
  they would have buried), 20 refused requests, 20 page errors, and
  `max_screenshots` captures per run (default 5).
- **Grids: many frames for the context cost of one.** Screenshots that
  name the same `grid` are not returned one by one. When the run ends,
  each grid becomes one image: its frames tiled in the order they were
  taken, as wide as the viewport, each captioned with its `label` (or
  its position). A grid holds up to 12 frames and takes one slot of the
  screenshot cap, when its first frame is taken; past 12 a frame is
  skipped with a note, as a screenshot past the cap is. Anything can
  happen between frames — clicks, seeks, a `goto` — which is what makes
  a grid the way to look at many states of one app, or many moments of
  one video. A run that stops at a failure still returns the grids it
  started, with the frames taken before it. The driver tiles them in
  the browser, on a fresh context, so there is no imaging dependency.
- **One shared Chromium per process, a fresh context per call.** Sync
  Playwright pins a browser to one thread, so instead we run *async*
  Playwright on a dedicated loop-thread and marshal every call to it
  (`nontainer.apps.browser`). That means many sessions verify
  concurrently on one browser — a context per concurrent test, not a
  browser per test — so memory scales with concurrency, not with
  sessions. A semaphore bounds concurrent contexts (default 8;
  `configure_browser(max_concurrent=…)`). The browser is lazy-launched,
  relaunched transparently if Chromium crashes, and torn down at exit.
  The route dispatch is synchronous, so it's hopped off the browser
  loop into a thread and serialized per workspace, so a page's parallel
  fetches never reenter the sandbox.

### The driver seam

`test_app` is two halves with a protocol between them
(`nontainer.apps.driver`):

```python
class AppDriver(Protocol):
    def run(self, spec: DriveSpec) -> DriveReport: ...
```

The neutral half decides what an action means, which stack frame is the
agent's, how a refusal reads, how a capture is named and what makes a
run PASS. The driver half opens a page, runs the whole action list and
answers raw: per-action results, console lines with their repeat
counts, page errors with unparsed stacks, refused requests, policy
violations, screenshot bytes. It is a batch, not a conversation —
there is no `click()` method to implement, because a driver reached
over a socket or a postMessage bridge could not offer one.

`DriveSpec` carries what has already been decided: the coerced actions,
the resolved viewport, the policy string and script hosts, the
timeouts, and **how the app is served** — a callable answering
`(method, url, body, headers)` with a wire response. That callable is
the invariant the seam exists for: **the driver's dispatcher is the
dispatcher the publication will use.** Today's driver runs Playwright
on the host against server-side dispatch, which is what server-side
serving runs, so preview and publication share a runtime by
construction rather than by resemblance.

Who picks, in order: `AppsConfig.driver`; else the executor's, if it
offers one (`ws.runtime.app_driver`, probed the way
`supports_ws_verbs` is); else the Playwright driver. No executor offers
one yet, so every run ends up on the host's shared Chromium.

`ws-vitest` is the second consumer — the same driver, a different spec
(the harness page and the `app/`/`tests/` trees as its serve callable,
a hermetic policy, no settling). Two consumers are what keep the
protocol honest.

### Verifying in a worker

The whole run, not just the browser half, can run somewhere else: a
worker process that verifies a pinned state and answers with data. The
`DriveSpec` is not the thing to send, since its `serve` is a live
callable. Send the request instead: `test_app`'s own arguments, which
are all plain data (`actions`, `viewport`, `bind`, `max_screenshots`,
`log`, `load_timeout_ms`, `action_timeout_ms`, `assert_timeout_ms`,
`eval_timeout_ms`, `run_timeout_ms`, `settle_cap`). The worker rebuilds everything that isn't data from its
own trusted configuration, so no workspace object, client or browser
crosses.

```python
# owner: pin the state and send {ref, request}
with ws.lock:
    ws.commit({"tool": "verify"})
    ref = str(ws.ref)
request = {"actions": [{"click": "#load"}, {"screenshot": "after"}],
           "bind": {"db": "testdb"}}

# worker: the same store, a frozen read of the ref
with Store(path).resolve(ref, python=trusted_python_config) as snap:
    runtime = AppRuntime(snap, config)
    payload = runtime.test_app(**request).to_dict()   # JSON-safe
# ...answer with payload

# owner: decode, render
result = TestAppResult.from_dict(payload)
text = render_test_app(result)        # as a direct run renders
```

- **One payload.** `to_dict()` carries the captures, base64-encoded,
  and each failed request's handler log, so the worker answers with
  that alone; `from_dict` decodes the PNGs back to bytes. A run writes
  nothing to the workspace, the worker's or anyone's.
- **The owner decides what persists.** The captures are in the result
  and nowhere else. An owner that wants them kept stores them itself.
- **Host objects are the worker's.** The pinned read takes trusted
  settings (`python=PythonConfig(host_objects=...)`), so a
  `bind={"db": "testdb"}` swaps objects the worker built for itself.
- **Read-only parity.** A pinned input refuses writes, so a handler
  that writes would fail in the worker and pass in a direct authoring
  run. `AppsConfig(readonly_handlers=True)` on both sides makes every
  handler read-only in both places, which is what makes verifying a
  pinned input sound.
- **Routing the agent's tool.** The toolset uses two things from its
  `apps`: `.config`, for the tool description, and
  `.test_app(actions, viewport=, bind=)`, whose result's captures
  become the call's images. An object with those two members that
  forwards to a worker and returns the decoded result routes the
  agent's `test_app` without changing anything else. If its `test_app`
  also takes `cancelled=`, the toolset hands it the harness's cancel
  check (a cancelled MCP request, a cancelled agno run), which the
  object can pass on to stop its worker's run, and if it takes `log=`,
  the agent's `log: true` is passed on. One that takes neither is
  called as before.

Queueing, transport and artifact storage are the embedder's.

#### Stopping a worker

Inside one process, a run already ends cleanly. Every wait in it is
bounded (`run_timeout_ms`), `cancelled=` stops it early, and it returns
only after its page is closed and the requests that page sent have been
answered. Prefer that path when an owner wants a worker to stop: set the
worker's cancel flag, then wait for `test_app` to return. A worker whose
`test_app` has returned has nothing of the run still running, with two
exceptions:

- **A handler that outruns its own limit.** The run gives up on it,
  logs a warning (none of the requests finished in time), and returns
  while that handler's thread is still going. Such a worker isn't
  finished. Don't give it other work, and accept its result only once
  the process has exited.
- **A cancel check that blocks.** The run doesn't wait for a check still
  being asked when it ends, so a check that blocks goes on holding a
  thread of the small pool every run's checks share, and the process
  waits for that thread before it exits. Give a worker a check that
  reads a flag, such as a `threading.Event`'s `is_set`.

A handler thread can't be stopped from inside the process; the
executor's per-request limits (`request_timeout`, `request_tick_limit`,
and `request_deadline` when set) are what bound it. So the drain a run does is a wait, not a kill: an
owner that can't afford a handler's full limit has to stop the whole
worker.

Killing a worker process is where ownership matters:

- **The browser is not in the worker's process group.** On POSIX,
  Playwright starts Chromium in a process group of its own, so a signal
  to the worker's group (`killpg`) reaches the worker and Playwright's
  driver but not the browser, its renderers or its helpers. Those are
  reparented and keep running, along with the temporary profile
  directory each one holds.
- **On Linux, give each worker its own cgroup** (a delegated cgroup v2
  subtree, or `systemd-run --scope`) and stop it with `cgroup.kill` (Linux 5.14+).
  That kills every process in the cgroup at once, including any that
  called `setsid()` or double-forked out of the tree. Wait for the
  cgroup's `cgroup.events` to read `populated 0` before treating the
  worker as gone. Without cgroups, a supervisor that sets
  `PR_SET_CHILD_SUBREAPER` before starting the worker inherits any
  orphaned descendant, and it can then kill and reap them until none
  remain. Using pidfds (`os.pidfd_open`, `signal.pidfd_send_signal`)
  rather than bare PIDs rules out signalling a reused PID.
- **Without a cgroup, the worker closes its browser itself.** That
  covers macOS and other platforms, and Linux without a cgroup per
  worker. The call is `shutdown_browser()`, which `atexit` runs on a
  normal exit. Neither `SIGKILL` nor a `SIGTERM` the worker doesn't
  handle runs `atexit`, and `multiprocessing.Process.terminate()` sends
  the latter. So stop such a worker with a message it answers by
  shutting down, or give it a `SIGTERM` handler that calls
  `shutdown_browser()` and then exits. A hard kill can still leave a
  Chromium behind. If that matters, run the worker somewhere whose
  teardown takes everything with it, such as a VM or a container.
- **Accept a result after the worker is gone, never before.** A
  worker writes nothing to the session, so a killed worker's partial
  payload is simply dropped. Decode only a payload from a worker that
  answered and then exited, and bound what you accept:
  `max_screenshots` caps the captures, and the owner should cap the
  bytes it reads back.

## Delivery (where nontainer's concern ends)

nontainer's delivery surface is exactly: the `/workspace/app` convention, the
dispatch function, `store.publish` and its registry, the mountable
router, and the token shape. Hosting, TLS, domains, user auth,
deploy targets — the harness's. Some
of those are not merely yours to choose but load-bearing for the
guarantees above: **Hosting for real (the embedder's half)**, below,
says which and why. Composable paths that already exist with no new API:

- **Export**: `tar -czf app.tgz app` in the terminal + `ws.files.get(...)`
  — a frontend-only app is deliverable to any static host today.
  (No "freeze the API into static JSON" export: a degraded copy of
  an app masquerading as the app — rejected for the usual reason.)
- **Share-by-URL**: publish the app, mount the router, hand out the
  capability URL. See *Live serving*, below.

`static_assets` adds one obligation to both paths, the same class as
`host_objects` and CSP rather than a new one: the assets live on the
host, not in the snapshot, so a `tar -czf app.tgz app` export does not
contain them and a served snapshot needs the router configured with the
same `AppsConfig`.

The ONE delivery opinion nontainer owns, because it must be baked
into authoring: **apps are relocatable**. They are served under an
arbitrary prefix (`/apps/{token}/`), so the convention mandates
relative URLs — `fetch('api/scores')`, never `/api/scores`; relative
asset paths — and `test_app` serves under a synthetic prefix so
violations fail during verification, not at delivery.

## Live serving: frozen snapshots

Serving is **read-only by design.** The agent authors an app in its
mutable workspace; to share it, you publish a **frozen snapshot** — a
Workspace pinned to a commit — and the router serves that. Handlers may
READ the workspace and call injected `host_objects` (a read-only
telemetry client, say), but they cannot mutate the VFS: a write attempt
is a 500. Mutable app state belongs in an **external store** reached
through `host_objects` (a sqlite/postgres client), not the served VFS —
at which point you've graduated from "shared dashboard" to "small real
app," and the store owns its own concurrency.

**The snapshot carries the tree; you carry the objects.** A published
commit holds files, and a live sqlite handle is not a file — which is
precisely why it is injected rather than committed. So the frozen
opens take the execution settings at the call:
`pub.open(python=PythonConfig(host_objects={"db": db}))`, and the same
keywords (`mounts`, `commands`, `executor_factory`, `cache`,
`max_observation`, `ignore`, and `root` where the state is not a
publication) on `store.tags.at(name, ...)` and
`store.resolve(ref, ...)`. Serve a version twice with two databases and
they are two deployments of one app. The one exception is `ignore`: a
version records its author's ignore patterns, and serving it uses them
unless you pass `ignore=` yourself.

### `store.publish` makes the snapshot

The snapshot a router serves is a **publication**: a named, versioned
state produced by `store.publish(ws, name)` (see the [store API](api/store.md)).

```python
pub = store.publish(ws, "scoreboard")      # -> v1, and current
ws.files.write("app/index.html", "...")    # the agent keeps working
ws.commit()
pub = store.publish(ws, "scoreboard")      # -> v2, now current
store.set_current("scoreboard", "v1")      # roll the code back
snapshot = store.publication("scoreboard").open(   # frozen Workspace
    python=PythonConfig(host_objects={"db": db})   # the handlers' live db
)
```

Four rules make that snapshot worth serving:

- **The app, not the session.** The published commit holds the files
  under `paths` (`("app/",)` by default) and the filesystem rows that
  describe them, and nothing else — not the cache, not the working
  directory, not the ws-git blob, not the conversation record, not the
  uploads and scratch files sitting outside `app/` (why the commit is
  derived rather than tagged: [design.md](design.md#publications)). If
  your handlers read data outside `app/`, name it: `paths=("app/",
  "data/seed.csv")`. Backend modules the handlers import are the same
  rule read the other way: they belong under `app/api/` as
  `_`-prefixed files, where the publication carries them.
- **The authoring loop's files stay behind.** `exclude=` leaves paths
  out from under `paths`, and its default is `("app/logs/",
  "app/screenshots/")`, where older versions wrote the handler log and
  test_app's captures: the log holds every traceback and `print` from
  development — exception messages included, which can carry secrets —
  and the captures are the author's too. Pass
  `exclude=()` to publish everything under `paths`. A version published
  before this default still carries them, and serving refuses them
  regardless (see the security notes below).
- **The cache does not travel.** A publication carries file blobs and
  the filesystem rows describing them; a `cache` entry is neither, so
  a frozen open starts with an empty cache however full the session's
  was. Data an app needs precomputed belongs in a file under the
  published paths — write it out, commit it, publish it, and the
  handler reads it back.
- **Provenance is a soft reference.** `published_from` in the commit's
  info, not a parent pointer, names the session a version came from, so
  the session can be deleted with every version still serving, and a
  fork of a version starts as an app.

Rolling `current` back and forward is a **code** move. A version's data
lives in the external store its handlers reach through `host_objects`,
and does not roll back with it — v1's code against v3's schema is your
problem, not the registry's.

### Static publications: files only, and no executor

**Most published apps have no backend, and one that has none pays for
none.** A publication whose tree holds no handler under `app/api/` —
no `.py` file there whose name does not start with `_`, since those are
the helper modules handlers import and no URL routes to — has nothing
to execute, so `pub.open()` builds no executor for it: no sandbox, no
isolation worker, no warm view worker, nothing to size and nothing to
reap. The router serves the files, and the threat model is the one a
frontend always had, which is the origin you serve it from.

**This is the default.** A public handler under `app/api/` or an explicit
`pub.open(execute=True)` opts into the executor-backed tier. The latter
allows [scheduled app dispatch](#scheduled-app-dispatch) on a private-only
app. It starts no timer and changes no HTTP routes.

```python
snapshot = store.publication("chart").open()
snapshot.runtime.executes  # False -- this one is served as files
snapshot.files.read("app/index.html")  # reads work as they always do
snapshot.run_python("1 + 1")  # WorkspaceError naming the publication
```

`ws.runtime.executes` is how an embedder tells the two apart, and it is
the only thing that differs: reads, the index, tags and history are the
same workspace on either tier, and a `/api/` request against a static
one is the 404 that a path with no endpoint behind it has always been.
Every execution raises instead — `run_python`, `terminal`, a handler
dispatch — with one message that names the publication, says it opened
static because its tree holds no handler, and gives the ref to open if
you do want to run code against the tree.

**The settings still go at the open.** An embedder serves every
publication from one table and passes the same
`python=PythonConfig(host_objects=...)`, `executor_factory` and the
rest to every `pub.open()` in it. A static open accepts them and uses
none of them — the factory is never called, no sandbox policy is ever
built — rather than making a caller know a tree's tier before it can
open it. The day a version of that same app grows a handler, the
unchanged call opens it on the executor-backed tier with the settings
it was passing all along.

Only `Publication.open` decides this, because a publication is an app
by construction. `store.resolve(ref)` and `store.tags.at(name)` name an
arbitrary state, and a frozen snapshot of a session is a legitimate
thing to run code against whatever its tree happens to hold — which is
also the way out the refusal names: the version's ref, resolved, is a
frozen workspace with an executor like any other.

### Scheduled app dispatch

To drive discovery and dispatch together, use the [published app clock](app-schedule-clock.md).

A host can run a private handler after the authoring session is gone.
For the [two-file daily rollup](roadmap/app-schedules.md#what-the-app-author-writes),
assume the host already has the publication `pub`, its database grant
`db`, and a single known occurrence to run.

```python
import datetime
from contextlib import closing

from nontainer import PythonConfig
from nontainer.apps import AppRuntime, AppsConfig, ScheduleDiscoveryError

python = PythonConfig(isolation="process", modules=[datetime], host_objects={"db": db})
with closing(pub.open(execute=True, python=python)) as ws:
    discovery = AppRuntime(ws, AppsConfig(request_deadline=2), frozen=True)
    jobs = AppRuntime(ws, AppsConfig(request_deadline=10), frozen=True)
    try:
        (entry,) = discovery.discover_schedules()
    except ScheduleDiscoveryError as exc:
        raise RuntimeError("Cannot read the deployment's schedules") from exc
    if entry["id"] != "daily" or entry["route"] != "_rollup":
        raise ValueError("Expected the daily rollup")
    jobs.validate_scheduled_route(entry["route"])
    response = jobs.dispatch_scheduled(
        entry["route"], id=entry["id"], body=entry.get("body"),
        due=datetime.datetime(2026, 1, 2, 2, tzinfo=datetime.timezone.utc),
        fire="daily:2026-01-02T02:00:00Z",
    )
    if not 200 <= response.status < 300:
        raise RuntimeError(f"Rollup failed ({response.status})")
```

`discover_schedules(max_entries=1000)` calls `app/api/_cron.py`'s `get()`
without a request. A missing module or an empty list means no schedules.
A failed call, non-list return, or list exceeding the entry count,
`AppsConfig.max_response_bytes` or executor transport limit raises
`ScheduleDiscoveryError`. Stop dispatch until a complete read succeeds.
A complete JSON list preserves positions, duplicates and malformed rows
for the host to validate individually. The host owns timing, admission,
occurrence keys, deduplication and outcome recording.

`validate_scheduled_route` raises `ValueError` unless the route names a
single Python module under `app/api/` with a top-level `def post`. It
rejects `_cron`, paths and dotted names. Dispatch repeats the check.
The POST receives the JSON body in `req.json` and a `Cron` value in
`req.cron` with `id`, `fire` and `due` (an aware datetime converted to a
UTC ISO 8601 string). It receives no visitor credentials, headers or
query parameters. Public requests always have `req.cron = None`.
Only 2xx responses succeed. Check `WireResponse.status` directly because
`.ok` also accepts redirects. Handler exceptions return 500 and a hard
deadline returns 504. Diagnostics go to the runtime log.

Both calls require a frozen runtime and frozen workspace with an executor.
Files and cache remain read-only. Host grants can still write, so keep
discovery free of side effects or open the same version with narrower
grants. Close the workspace after its last use. Each runtime can set
`request_timeout` and `request_tick_limit` for executing Python. A hard
`request_deadline` also bounds blocked workers on local process and
kernel isolation. Bound host calls separately since they may outlive
the worker. Runtimes on one workspace share workers. Limit concurrency
and reserve visitor capacity at the host.

### Token, database, route: the embedder's table

The publication registry holds versions, the tag and ref of each, and
which one is current — no token, route or database path, which describe
a deployment rather than the app ([design.md](design.md#publications)).
An embedder that serves publications keeps those in its own table keyed
by name, and `resolve` is where the two meet:

```python
# the embedder's row: {token, publication name, db path, owner, ...}
def resolve(token):
    row = deployments.get(token)                  # the embedder's table
    if row is None:
        return None
    pub = store.publication(row["name"])          # nontainer's registry
    if pub is None:
        return None
    return snapshots.setdefault(                  # cache: it is immutable
        (row["name"], pub.current),
        pub.open(python=PythonConfig(host_objects={"db": Db(row["db"])})),
    )

app.mount("/apps", build_router(resolve))
```

The deployment's database arrives here, at the open, because that is
where the deployment is known: the registry holds a name and a tree,
the row holds everything about *this* serving of it. Pinning a
deployment to one version is `pub.open(row["version"], python=...)`;
following the pointer is `pub.open(python=...)`. Either way the router
gets a frozen `Workspace` and nothing else has to change.

Because a frozen snapshot is immutable, serving is **stateless** — the
router keeps nothing:

```python
from nontainer.apps import build_router, mint_token

router = build_router(
    resolve,          # (token) -> read-only Workspace @ commit | None
    on_log=None,      # handler stdout/errors sink (default: logging)
)
app.mount("/apps", router)      # serves /apps/{token}/...
```

- **Stateless: `resolve → dispatch`.** Each request calls `resolve` and
  dispatches on a read-only sandbox of its own — no session cache, no
  residency, no lifecycle. `resolve` is called per request and its
  result is NOT closed by the router; if resolving is expensive, cache
  the read-only Workspace *inside* `resolve` (safe — it's immutable).
- **Concurrent, no per-session lock.** A sandbox per in-flight request →
  no staged buffer, no shared instance to race, no durability surface.
  This is what the frozen guarantee buys. Cheap when `resolve` caches
  its Workspace: the built policy is memoized, and under
  `isolation="process"`/`"kernel"` a worker is kept resident (see
  `PythonConfig.warm_view_workers`) rather than started per request — so a
  request costs neither policy registration nor a worker start.
  Requests beyond `warm_view_workers` fall back to a per-call sandbox rather
  than queueing, so **raise it toward your concurrency if you serve
  under load** — the default of `1` is sized for the build-and-preview
  loop, not for traffic. Two corollaries: concurrency, not the cache
  size, decides how many workers exist at once (so bound concurrent
  traffic at your edge if worker memory matters), and what stays warm
  afterwards stays until you reap it: `ws.runtime.reap_idle(max_age)`
  on the workspace `resolve` caches, called from a timer, closes the
  workers idle that long (see [`Runtime`](api/runtime.md#runtime-wsruntime)).

  **Prefer `preload_grants=True` with `warm_view_workers=0` where your
  grants allow it.** Preloading puts the granted stack in the forkserver
  broker, which makes a worker start cheap — cheap enough to give
  *every* request a pristine worker. That is the simpler system and the
  better-behaved one: nothing stays resident, so there is no warm set to
  size and no memory floor to reason about, and each handler call gets a
  clean process rather than inheriting `sys.modules` and module globals
  from whatever ran before it (see the reuse caveat under
  `PythonConfig.warm_view_workers`).

  The cache exists for when that isn't available: `preload_grants` runs
  your grants' import-time code in the broker, so it is unsafe for a
  grant that starts threads on import, and without it a per-call worker
  is slow to start with a heavyweight stack. In that case keep a warm set
  and size it to your concurrency.
- **`{token}` is a capability** — long, unguessable, minted with
  `mint_token()`, mapped to snapshots in the embedder's storage.
- **Logs go off the VFS** (it's read-only): `on_log` receives handler
  stdout/errors, defaulting to the `nontainer.apps` logger.
- **Static requests are confined**: `.`/`..` collapse, the path must
  stay under `/workspace/app/`, and `/workspace/app/api/`,
  `/workspace/app/logs/` and `/workspace/app/screenshots/` are never
  served as files (compared without case, so a case-insensitive host
  filesystem cannot reopen them) — so backend source, the handler log's
  tracebacks and test_app's captures, and workspace internals can't
  leak. The refusal is by directory at serve time, so it covers a
  version published before `store.publish` began leaving `logs/` and
  `screenshots/` out.
- **Rate limiting / quotas are edge concerns** — put them at your
  gateway; the router doesn't presume to.
- **Threat framing:** anonymous HTTP triggers agent-authored code under
  your sandbox policy. The default posture keeps the BACKEND boring —
  read-only VFS, no network unless the PythonConfig granted it,
  per-request budgets. A publication with no handlers triggers nothing
  at all: it opened with no executor, so the backend half of this is
  absent rather than contained. The browser side is only as isolated as
  the origin you serve it from, which is yours to choose: see below.

## Hosting for real (the embedder's half)

Everything above describes what the library does. This describes what it
assumes you did, because several of its defaults are sound only under a
deployment condition it cannot see from the inside.

Read this before serving an app to anyone but yourself. A local testbed
that mounts the router next to its own API is fine as a testbed and is
not the shape to copy.

### Who owns what

**nontainer guarantees**, and an app cannot opt out:

- the CSP on the wire is the one you configured — a handler returning
  its own is dropped
- response headers are allowlisted, so an app cannot set a cookie on
  your origin or grant other origins read access to its responses, and
  cannot reach a proxy in front through the command headers that have a
  known convention (`x-accel-*`, `x-sendfile`, `x-lighttpd-send-file`).
  A custom `x-*` header *your* proxy consumes still passes — suppressing
  that one is yours, below
- frozen snapshots are read-only; handlers cannot mutate the VFS
- per-request time and output budgets, and a hard deadline when you
  set `request_deadline`; `{token}` is capability-grade

**You provide**, and nontainer cannot:

- **a dedicated origin for served apps** — the load-bearing one
- auth and cookies scoped to your control origin, never the app origin
- rate limits and quotas at your edge
- a tightened `connect-src` if egress matters
- `proxy_ignore_headers` if you front this with a proxy that consumes
  headers as commands

### Origins: the one that is not optional

An **origin** is scheme + host + port — `https://example.com` is a
different origin from `https://apps.example.com`, from
`http://example.com`, and from `https://example.com:8443`. **Path is not
part of it.** So mounting the router at `/apps` on the server that also
serves `/api/sessions` puts agent-authored code on *the same origin as
your control plane*, and the browser will treat it as your own first-party
code, because by that definition it is.

What follows from that, none of which nontainer can prevent:

- the app's JavaScript can `fetch('/api/sessions')` with the user's
  ambient credentials attached, and read the response
- nontainer's default `connect-src 'self'` **authorizes** it to, since
  `'self'` is that shared origin
- it shares `localStorage`, `sessionStorage` and IndexedDB with your
  control UI

Note what does *not* help. Binding to `127.0.0.1` is not a defence: the
attacker is a page in the user's own browser, and that page can reach
localhost. Neither is CORS — CORS governs whether a response can be
*read*, never whether a request is *sent*, and same-origin requests were
never subject to it in the first place.

The fix is not a header. It is an origin.

### Choosing a shape

Storage and cookies answer differently, so they get their own columns —
two apps can be unable to read each other's `localStorage` while still
sharing a cookie jar.

| shape | isolated from your control plane | apps' storage/DOM isolated | apps' cookies isolated |
|---|---|---|---|
| `example.com/apps/{token}` | ✗ | ✗ | ✗ |
| `localhost:9000/{token}` (second port, dev) | storage yes, cookies no | ✗ | ✗ |
| `apps.example.com/{token}` | ✓ | ✗ | ✗ |
| `{token}.apps.example.com` (wildcard DNS + cert) | ✓ | ✓ | ✗, unless the parent is a public suffix |
| `apps.example.com` on the Public Suffix List | ✓ | ✓ | ✓ |
| one registrable domain per app | ✓ | ✓ | ✓ (impractical past a handful) |

Three things worth knowing before you pick, all of which surprise people:

**Cookies do not respect ports.** A cookie set on `localhost:8000` is
sent to `localhost:9000` — the same-origin policy counts the port, the
cookie protocol does not. A second port is a real boundary for `fetch`
and storage, which makes it right for local development, but it is not
one for cookies. Keep session cookies off any host you also serve apps
from.

**A subdomain is a one-way boundary against the parent.** A cookie set
on `example.com` *without* a `Domain=` attribute is host-only and never
reaches `apps.example.com` — good. But a page on `apps.example.com` may
set a cookie *with* `Domain=example.com`, and the parent will receive
it. The response-header allowlist stops a handler doing this; nothing
stops the app's own JavaScript, which you are also not the author of.

**And sibling subdomains share a cookie jar.** The same mechanism runs
sideways: a page on `a.apps.example.com` can set `Domain=apps.example.com`,
and `b.apps.example.com` both receives that cookie and can read it from
`document.cookie`. Per-app subdomains separate storage, the DOM and
`fetch`; they do not by themselves separate cookies. So if your apps are
mutually untrusted, a wildcard alone is not the boundary you wanted.

**Making the sibling boundary real: the Public Suffix List.** A domain
on the PSL is treated by browsers as a registry-like boundary, so
nothing under it may set a cookie on it — which is exactly the missing
guarantee above, and exactly why `github.io`, `netlify.app` and
`vercel.app` are all on it. If you are hosting mutually untrusted apps
on subdomains at any scale, submitting your apps domain to the list's
PRIVATE section is the intended answer rather than an exotic one.

Go in knowing the cost: submission is reviewed by volunteers and takes
weeks, the boundary only exists for browsers that have shipped a list
including you, and removal is slower still — so use a domain dedicated
to this and never one you also serve your control plane from.

Until then, the honest fallback is that mutually untrusted apps want
mutually distinct registrable domains, and that this does not scale;
apps you are willing to treat as one trust domain (a single team's
dashboards, say) are fine on a shared parent.

### Auth and cookies

Give the app origin no ambient authority. The `{token}` in the URL is
the capability, and it is sufficient; a session cookie that also happens
to reach the app origin adds nothing except a credential the app can
spend. Requests reaching handlers already have `cookie` stripped by the
request allowlist, so this is about what the *browser* attaches on the
app's behalf, not about what your handlers can read.

### CSP

The default policy pins where executable code may come from
(`script_hosts`) and nothing more: `connect-src 'self' https:` permits
fetching **any HTTPS endpoint**, deliberately, because data apps need map
tiles, remote imagery and third-party APIs and handlers have no network
to proxy through. It is a supply-chain control, not an egress control.
If the app must not phone home, say so explicitly with
`AppsConfig(csp=...)` — on the config, so `test_app` verifies against
the policy that will actually ship.

### If something sits in front

nginx acts on `X-Accel-Redirect` in an upstream response by default,
and `X-Sendfile` is the same mechanism in Apache and lighttpd. Those
names are refused, but the list covers the conventions that exist rather
than every one that could — a proxy with its own is beyond what a
library can know about its deployment. If yours consumes headers as
commands, tell it not to trust these (`proxy_ignore_headers` in nginx),
and remember that a custom `x-*` command header of your own invention
reaches it unfiltered, because to this library it is indistinguishable
from the app metadata the `x-*` allowance exists to permit.

**If you serve apps on per-app subdomains**, the router still routes by
path: it matches `/{token}` and `/{token}/{path}`, so a request to
`https://<token>.apps.example.com/` arrives with a path of `/` and
matches nothing. Wildcard DNS and a certificate are necessary but not
sufficient — something has to move the token from the host into the
path. In nginx:

```nginx
server {
    server_name ~^(?<token>[^.]+)\.apps\.example\.com$;
    location / {
        proxy_pass http://backend/apps/$token$request_uri;
    }
}
```

or as ASGI middleware in front of the mounted router, rewriting
`scope["path"]` to `f"/{token}{path}"` from the `Host` header. Either
way the app still sees itself under a prefix, which is why the
relative-URL rule holds unchanged.

## Known gaps

- **No per-host-object fs grant.** Pure-Python host resources that need
  the real filesystem have no flag yet (parallel to `ModuleGrant`); a
  `HostObjectGrant` would fill it. C-backed clients (sqlite) already do
  real I/O and don't need one.
- **App state on a virtual filesystem.** Relational / high-tempo state
  wants sqlite, a C extension that bypasses the virtual fs — so it needs
  a writable `Mount`. A documented sharp edge, not
  a solvable one.
- **One driver.** The `AppDriver` seam exists and has two consumers,
  but only one implementation: a headless browser on the host. A driver
  that verifies an app where it will actually be served — a rung's own
  runtime rather than the host's — is the point of the seam and is not
  written yet.
- **`ws-vitest` does not read `AppsConfig.driver`.** The verb can be
  registered on a workspace with no app configuration at all, so it
  picks the executor's driver or the host browser. An embedder that
  sets a driver on the config gets it for `test_app` and not yet for
  the unit tier.

## Simulate a draft over time

`ws-app-cron simulate [ID] --for 35s [--from 2030-01-01T00:00Z]`
runs all jobs unless an ID is supplied. It freezes the draft once, uses
one temporary registry and shares the selected test resources across
all occurrences. Time starts at the supplied instant or now. Recurring
slots start strictly after activation and include the end. A one-shot
already due at activation follows its late window. A test-only warning
identifies intervals below the live minimum.

The simulator selects in due-time then ID order, dispatches serially and
rediscovers after writes. It exercises admission, claims, scheduled POSTs
and settlement. It does not model concurrent workers, handler elapsed
time, visitor traffic or deployment holds. Use `req.cron.due` in handlers
and check test resources for effects.

The command caps the window at 366 days, decisions at 100 and detailed
output at 20 rows. A 30-second budget is checked between calls. Each
in-flight request retains its host deadline. A limit or failed POST
ends the command with an error. Earlier test writes persist.
