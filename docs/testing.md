# Unit tests: `ws-pytest` and `ws-vitest`

For a disposable test with fresh resources, see [`ws-env run`](disposable-commands.md).

What the agent types, and the host-side record behind it. The request
tier above these is [apps.md](apps.md); every signature named here is
in the [API reference](api.md).

Two terminal builtins, one per language, for the tier below a request.
`ws-curl` asks one request of the app and `test_app` drives a page; these
two ask a question of a *function* and answer with the assertion that
failed.

```
ws-pytest   a function, in the sandbox your code runs in
ws-vitest   a module, in a browser page with nothing else reachable
ws-curl     one request, through the real dispatch path
test_app    a browser, a page, the app's own fetches
```

This page is the human-readable twin of `ws-pytest --help` and
`ws-vitest --help`. The host's half is `run_pytest(ws)` /
`run_vitest(ws)`, each returning a
[`TestReport`](api/apps.md#unit-tests-ws-pytest-and-ws-vitest) — the run as
a record, and the thing the terminal text is a rendering of. The two
verbs produce the same record, with `report.tool` telling them apart,
so one consumer reads either.

A report is truthy when it is green, and it prints its own count line,
for a caller that has to say how a run went in one line.

```python
from nontainer.wspytest import register_wspytest
from nontainer.wsvitest import register_wsvitest

register_wspytest(ws)     # now the shell answers `ws-pytest`
register_wsvitest(ws)     # ... and `ws-vitest`
```

`enable_apps(ws)` already calls both, so a workspace with an app has the
verbs with no second step; a workspace without one registers them
directly. Until someone does, the agent gets `command not found`.

Both are the tool's **shape**, not the tool: the discovery rule, the
report, the exit codes, and the flags worth having. Everything else is
refused with a message naming what to do instead.

**Where each one runs.** Python tests run *where your code runs*: in the
sandbox on a local rung, in the guest on a VM rung, under the session's
own python config. JavaScript tests run in a browser **on the host on
every rung**, against the files this workspace holds — the same
asymmetry `test_app` has. `ws-vitest --help` says so; the report does
not.

---

# `ws-pytest`

`ws-pytest` runs the workspace's Python unit tests through the same
executor its `python` calls run in, so a test imports workspace modules
exactly as the app does.

## Where tests live

```
/workspace/tests/test_scores.py    ← collected
/workspace/tests/util/test_fmt.py  ← collected (any depth under tests/)
/workspace/app/api/scores.py       ← a handler; never a test
/workspace/app/test_thing.py       ← NOT collected, and the run says so
/workspace/examples/test_demo.py   ← NOT collected, and the run names it
```

With no paths, `ws-pytest` collects `test_*.py` under `tests/` and
nowhere else. `app/` is refused for a reason that is not taste: it is
what publishes, so a test there ships in every deployment and is
fetchable from the served app. `tests/` sits outside the published
subtree, which is the whole reason to put it there. Everywhere else is
left out so the suite is the workspace's own: a vendored library or a
copied example whose tests cannot import would otherwise fail a run in
which every real test passed. A test file found anywhere else is named
in a note (the first few, and a count), and runs when you pass its
path: `ws-pytest examples/test_demo.py`.

Inside a file, every top-level `def test_*()` taking no arguments runs.
An argument left unbound by parametrization asks for a fixture, and there are
none — that is reported as an error rather than skipped, because a test
that silently never runs is worse than one that says why. An `async
def` test is an error too: running one needs a plugin, and there are
no plugins.

So does every `test_*` method of a top-level `class Test*`, as pytest
runs it: a fresh instance per test, `setup_method` before it and
`teardown_method` after, each taking the test method if its signature
asks for one. A method is named as pytest names it,
`tests/test_scores.py::TestScores::test_limit`, and
`tests/test_scores.py::TestScores` selects the whole class; `-k`
matches the class name too. Tests and hooks a class inherits from a
base in the same file resolve in Python's method resolution order, the
inherited tests run first, and a nested `class Test*` is a class of its
own. A setup that raises is an error and the test does not
run; a teardown that raises is an error beside the test's own result. A
class whose name does not start with `Test` is a helper, and its
methods are not collected.

What pytest would run and this cannot is reported, once for the class,
as an error naming why: a test class with an `__init__` (pytest cannot
build it either, and warns), one deriving from a base the file does not
define, since its tests and setup are out of sight, a
`unittest.TestCase` under any name, `setup_class` /
`teardown_class`, and an `async` `setup_method` or `teardown_method`,
which nothing here would await. A test class with no tests in it hides nothing and
goes unremarked; `__test__ = False` in a class opts it out, as it does
in pytest.

A file's own xunit hooks run where pytest runs them. `setup_module`
runs once before the file's first selected test and `teardown_module`
once after its last; `setup_function` and `teardown_function` run
around each top-level test function, not around methods, and are passed
the function when their signature asks for it. A `setup_module` that
raises makes every test in the file an error, none of them run, and a
`teardown_module` that raises is an error at teardown of the last test
that ran. The function hooks report as the class hooks do. The one
thing pytest does that cannot be done here is pass `setup_module` its
module: the tests run as one program, and there is no module object to
hand it. A module hook that requires that parameter is reported as an
error once for the file, and the file's tests do not run without the
setup they were written against — define it with no parameters, and set
what the tests share with `global`. An `async` hook is refused the same
way.

## Checking exceptions and cases

Use a separate top-level `import pytest` in a test file. The runner
supplies two features inside the sandbox.

```python
import pytest


@pytest.mark.parametrize("bad", [{}, None, [2], [""], "fixture-a"])
def test_invalid_number(bad):
    with pytest.raises(ValueError):
        int(str(bad))


@pytest.mark.parametrize("text, expected", [("1", 1), ("-2", -2)])
def test_number(text, expected):
    assert int(text) == expected
```

Subclasses match. A different exception propagates and
a missing exception fails at the `with` line. Use one exception class
derived from `Exception`. The callable form and `match=` are unsupported.

Use one decorator per function or method, with comma-separated names
matching its parameters and a nonempty literal list or tuple of cases.
A single name receives the entire value. Multiple names need one list
or tuple of matching length per case. Calls, computed values, custom
IDs, fixtures and other markers are unsupported. Each case has its own
setup, teardown and result. Run the whole function by name or quote a
zero-based ID like `ws-pytest 'tests/test_items.py::test_number[1]'`.

Expansion is limited to 256 tests in the file at each decorator and 4096 syntax nodes per decorator.

## The flags

| ws-pytest | what it does here |
|---|---|
| `<path>` | run one file, or every test file under a directory |
| `<path>::<name>` | run one test; `<path>::TestX::test_y` for a method, `<path>::TestX` for a class |
| `-k EXPR` | run tests whose name matches: a substring, joined with `and` / `or` / `not` and parentheses |
| `-x` | stop after the first failure |
| `--maxfail=N` | stop after the Nth failure |
| `-q` | counts only |
| `-v` | one line per test |
| `--tb=short\|long\|no` | how much of a failure to show; `short` by default |

Exit codes are pytest's: `0` all passed, `1` failures, `2` a file that
would not collect, `4` an argument that makes no sense — a flag, a
path, or a test name nothing defines — `5` nothing collected. So
`ws-pytest && ws-curl $APP_ORIGIN/api/scores` does what it looks like.
A `-k` that matches nothing is `5`, not `4`: a filter is not a name.

Refused, each with the idiom that replaces it: `-s` (there is no
capture to disable — a test's stdout is already in the report), `--lf`
(nothing here outlives the call to remember a last run; name the test),
`-p` (there are no plugins), `--co` (use `-q` with a path), `-m` and
selection markers (select with `-k`), `--fixtures`, `--pdb`, `--cov`. A
`tests/conftest.py` is reported in the run as unread rather than
silently ignored.

## Writing a test

With the local executor, a test can import a command-line script that
uses `sys`. The synthetic `sys.argv` holds `["ws-pytest", relative_test_path]`
and `__file__` names the test's absolute workspace path. Keep the
script's main entry point behind `if __name__ == "__main__":` and call
its functions directly. An explicit script exit interrupts the suite
and is reported as an error, even for status zero.

A test is plain Python. `assert` is the whole assertion API, and
`unittest.mock` is importable for fakes:

```python
# tests/test_lib.py
from unittest.mock import MagicMock

from app.api._lib import load


def test_load_uppercases():
    db = MagicMock()
    db.query.return_value = ["ann"]
    assert load(db) == ["ANN"]
```

That test needs nothing from nontainer, and it is the shape most tests
should have. It works because of the convention the app design already
asks for: **only a handler file may name `db` and `cache` free; a
shared module takes its dependencies as arguments.** A module a handler
imports gets none of the handler's namespace, so a `_lib.py` function
reading `db` as a bare name raises `NameError` when a request reaches
it. Give it what it needs — `def load(db, limit)` — and a test can call
it with a fake. A module that genuinely wants the ambient object
imports it instead: `from host import db` works at the top level, in a
handler and in a module alike.

Mocking is the test's job, in the standard idiom. `patch.object` works
the way it does anywhere — on a workspace module, on a class, on an
instance — and a patched module attribute is what the module itself
reads:

```python
from unittest.mock import patch

import app.api._feed as feed


def test_summary_uses_fetch():
    with patch.object(feed, "fetch", return_value="fake"):
        assert feed.summary() == "fake:3"     # inside the module too
    with patch.object(feed, "LIMIT", 99):
        assert feed.summary() == "real:99"
```

Two things cannot be patched:

- **The `host` module is read-only.** `patch.object(host, "db", fake)`
  is refused (`Cannot set attribute 'db' on module 'host'`), because
  the module is rebuilt per execution and an attribute set on it would
  be a channel from one execution to the next. Patch the name your own
  module reads instead: `import host` at the top and `host.db` at the
  call site, since `from host import db` binds once at import time.
- **A handler's dependencies are not module attributes.** `db` and
  `cache` are bound into the handler's namespace by dispatch, and
  `from host import db` binds them into a module `call` rewrites
  rather than executes — so there is nothing to patch them on, which
  is why `call` takes them as keywords: `call("scores", db=fake)`.

Use `patch.object`, not a string target. `patch("app.api._feed.fetch")`
resolves the dotted name through the real `importlib`, which has never
heard of the workspace tree where imports are virtual — so it raises
`ModuleNotFoundError: No module named 'app'` rather than patching
anything. It is the one spelling whose behaviour is the rung's business
rather than the verb's.

## Calling a handler

With apps enabled, import `call` directly in a test, a `run_python`
snippet or the entry script passed to Nontainer's built-in `python`.
Try a handler in the terminal with this command.

```sh
python -c 'from host import call; print(call("scores", params={"limit": "2"}).json)'
```

**Scripts use the current resources, which can be live.** Importing
`call` does not switch environments. If the host provides a test
environment named `test`, use `ws-curl --env test` to check HTTP routing
and file access rules against that environment. Its data may persist
across requests. Resetting it with `ws-env reset test` leaves Python on
live data.

Import the helper in the entry program and use literal handler names.
It is unavailable to
imported modules and handlers. A host object named `call` takes
precedence in ordinary scripts.

For a repeatable test, put the same import in the test file.

```python
# tests/test_scores.py
from host import call


def test_limit_is_honoured():
    resp = call("scores", params={"limit": "2"})
    assert resp.status == 200
    assert resp.json["scores"] == ["ANN", "BOB"]


def test_missing_name_is_a_400():
    resp = call("scores", "POST", json={})
    assert resp.status == 400
```

That call runs the handler against what the session binds — the real
`db`, the real `cache` — which is what running it is for. Substituting
is the option for a test that must not write into the session's
database or depend on its state, and a fake arrives as a keyword:

```python
from host import call
from unittest.mock import MagicMock


def test_limit_is_honoured_against_a_fake():
    db = MagicMock()
    db.query.return_value = ["ann", "bob", "cy"]
    resp = call("scores", params={"limit": "2"}, db=db)
    assert resp.json["scores"] == ["ANN", "BOB"]
    db.query.assert_called_once()
```

```
from host import call

call(module, method="GET", path=None, *, params=None, body=None,
     json=None, headers=None, **objects) -> TestResponse
```

- Nontainer rewrites the import to a helper that closes over the
  handlers in this program. Looking up `host.call` dynamically won't
  find it. Only `ws-pytest` supports the older bare `call` spelling
  without an import.
- `module` is the handler's name under `app/api/`, as a plain string.
  It has to be a literal: the handler is composed into the test program
  before the test runs, so a computed name is refused by name.
- `path` defaults to `/api/<module>`; `params` becomes the query
  string, `json=` a JSON body with its content type, `body=` bytes,
  text, or a value to encode.
- `**objects` substitutes one of the handler's dependencies, under
  either spelling it reads them by: `from host import db` — what a
  handler should write — or the bare `db` dispatch also binds.
  (`import host` then `host.db` works too.) Anything not named binds
  as dispatch would, so a test that fakes nothing talks to the real
  objects. A name the session injects nothing under has no real one to
  fall back to, so `call` asks for it. A keyword with no matching
  dependency is an error before the handler runs.
- The return is the **response**, not the handler's raw return:
  `resp.status`, `resp.json`, `resp.text`, `resp.headers`, `resp.ok`.
  Liberal returns are normalized, and `raise HttpError(404, ...)` comes
  back as `resp.status == 404` rather than as an exception. Testing the
  envelope is the point of the helper; testing a function is what a
  plain call is for.

### When a helper imports the database

With the default local executor and policy, the same `db=fake` keyword
also reaches public method calls in imported workspace helpers. For
example, if the handler imports `report` and `report.py` imports `db`
from `host`, use a fake created in the test:

```python
from host import call
from unittest.mock import MagicMock

def test_report():
    fake = MagicMock()
    fake.rows.return_value = ["Ann"]
    assert call("report", db=fake).json == ["Ann"]
    fake.rows.assert_called_once()
```

The override starts before the handler imports its helpers. It ends on
return or error, including for a saved method such as `read = db.rows`.
Nested calls inherit the override and may temporarily replace it.
Module state and patches survive. A result computed once at import time
(`snapshot = db.rows()`) stays cached. Read mutable data inside functions.

Validation follows ordinary workspace imports within a bounded scan.
A conditional import can qualify even if the handler takes another
branch, so assert the expected mock calls. Dynamic imports and unusually
large import graphs can escape detection. Pass the dependency explicitly
in those cases. Helper overrides cover live resource methods only.
Use a test-local fake for those methods. Another registered resource
cannot serve as a method override. Copied data, cache operations, Dud,
and custom policies retain direct handler substitution only. Use a test
environment for isolation across service calls.

One asymmetry: **`call` does not reproduce the read-only
filesystem a real GET runs under** (and every handler, under
`AppsConfig.readonly_handlers`). The handler runs in the test's own
sandbox, so a read-only handler that writes passes here and 500s under
`ws-curl`. That is the price of the mock being visible to the handler
at all, and the wire tier is where structural REST is enforced.

A handler that `global`s a module-level name cannot be composed into a
test program, and `ws-pytest` says so instead of running something that
means something else.

## Importing a handler directly

A handler module a test imports (`import app.api.summary`, `from
app.api.summary import get`, either with a rename) is composed into the
test program the way a handler `call` reaches is, and the import
statement is what runs it. So `Request`, `Response`, `HttpError` and
the session's own names are in scope from its first line — a constant
built at module scope (`MISSING = HttpError(400, ...)`) works, and a
sad path raises `HttpError`, catchable with `except HttpError` or
`isinstance`, rather than `NameError`. Its own `from host import db`
reads the session's real database, as it does in a request; the
envelope is still `call`'s.

The import behaves as an import: it runs where it is written, in the
order the file reads, inside the function or the branch that holds it,
and a second import of the same module shares the first execution. Two
things differ from a module read off the filesystem, both refused
rather than quietly wrong:

- **Setting an attribute on it.** The module's names are the composed
  function's, so a set would reach the object the test holds and none
  of the module's own functions. Substitute through `call`, or patch a
  module the test imports the ordinary way.
- **`from app.api.summary import *`.** The names a module defines are
  not knowable before it runs. Import the module, or name what you
  need.

A library under `app/api/` (`_lib.py`) is imported the ordinary way,
because dispatch never runs one either — only the modules a URL can
reach are handlers.

## Reading a failure

```
=================================== FAILURES ===================================
_____________________________ test_limit_is_honoured ___________________________
tests/test_scores.py:9: in test_limit_is_honoured
    assert resp.json["scores"] == ["ANN", "BOB"]
E   AssertionError

========================= 1 failed, 2 passed in 0.04s ==========================
```

Every frame names a file you wrote — your test, your `_lib.py`, your
handler — at the line you wrote it on. The sandbox's own frames are
dropped, and the frames of a handler `call` ran name `app/api/<name>.py`
and the handler's own line. `--tb=long` adds the enclosing function's
source with the failing line marked, as pytest's does.

## Both rungs

The report reads identically on a local rung and a VM rung — a
conformance corpus asserts it byte for byte.

---

# `ws-vitest`

`ws-vitest` runs the workspace's JavaScript unit tests. Each test file
is loaded as page JavaScript in a headless Chromium, on a harness page
nontainer serves.

It is vitest's shape, which is jest's surface — and vitest is not
installed, nor is anything else: the harness is nontainer's own
JavaScript, shipped with the package and served from the workspace's
synthetic origin rather than fetched from a CDN. There is no
`node_modules`, no build step and no config file.

## Where tests live

```
/workspace/tests/util.test.js       ← collected; tests live here
/workspace/tests/dom/card.test.js   ← collected (any depth under tests/)
/workspace/app/util.js              ← the module under test
/workspace/app/util.test.js         ← collected, and reported: it ships
/workspace/app/api/scores.py        ← a handler; never a JavaScript test
```

Tests belong in `tests/`, never under `app/`: `app/` is what a
publication carries, so a test there **ships with the app** and is
fetchable from it. `tests/**/*.test.js` leads the run, and
`app/**/*.test.js` follows it because an agent writes one there without
being asked and a test that silently never ran is worse than one that
runs with a note naming it. The run prints that note; move the file to
`tests/`. A `.test.js` anywhere else is not run, and the run names it
in a note too.

`app/api/` is neither home. A `.test.js` there is reported as **not
runnable**, by name and with the reason: the harness refuses that
subtree the way the served app's static dispatch does, so the page could
not load the file even if it were collected — and handlers are Python,
which `ws-pytest` tests from `tests/`.

## The layout that makes imports work

`app/` and `tests/` are served as **siblings** under one synthetic root:

```
https://nontainer.test/apps/t-unit/app/util.js
https://nontainer.test/apps/t-unit/tests/util.test.js
```

so the import you would write anyway resolves:

```js
// tests/util.test.js
import { add } from '../app/util.js';

describe('add', () => {
  it('adds two numbers', () => {
    expect(add(1, 2)).toBe(3);
  });
});
```

With [browser libraries](apps.md#browser-libraries) enabled, tests use the
same bare imports as the app. Import the package by name. The harness adds
it to its own map alongside `vitest`. No page script tag is needed.

Tests can also import JavaScript from `shared/`, for example
`import { slots } from '../shared/calendar/slots.js'`. Only `.js` and
`.mjs` files there are available, and only on the test origin. The app
does not serve the workspace's `shared/` tree. The harness excludes
`app/api/` and other workspace trees.

## The flags

| ws-vitest | what it does here |
|---|---|
| `run` | accepted and ignored (nothing here watches for edits) |
| `<path>` | run only files whose path contains this word |
| `-t NAME` | run only tests whose name contains NAME |
| `--reporter=default\|verbose` | counts per file / one line per test |
| `--bail[=N]` | stop after the first (or Nth) failing file |

Exit codes are `0` for a green run and `1` for anything else. vitest has
no separate exit code for a usage error, so a refused flag, a filter
that matched nothing and a failing test all exit `1`, and the message is
what tells them apart.

Refused, each with what to do instead: `--coverage` (no instrumentation
here), `--ui` (the report is the answer; `--reporter=verbose` is one
line per test), `--config` (the layout *is* the configuration),
`--watch`, `--browser`, `--environment`.

A positional word is matched as a substring of a file's path, the way
vitest matches one. A word that names an absolute path is resolved
against the shell's cwd first, so `ws-vitest /workspace/tests/util.test.js`
means the file it names on either rung.

## The harness surface

`describe`, `it`/`test`, `beforeEach`/`afterEach`,
`beforeAll`/`afterAll`, `expect`, `vi` and `jest` are globals on the
page, and the same names resolve through an import map:

```js
import { describe, it, expect, vi } from 'vitest';   // or '@jest/globals'
```

`expect` covers `toBe`, `toEqual`, `toStrictEqual`, `toMatchObject`, `toContain`,
`toHaveLength`, `toBeTruthy`/`toBeFalsy`,
`toBeNull`/`toBeUndefined`/`toBeDefined`, `toThrow`, `toMatch`,
`toBeGreaterThan`/`toBeGreaterThanOrEqual`/`toBeLessThan`/`toBeLessThanOrEqual`,
`toBeCloseTo`, `toHaveBeenCalled`/`toHaveBeenCalledTimes`/`toHaveBeenCalledWith`,
`.not`, and `resolves`/`rejects`.

Use `toMatchObject` for nested partial objects. Arrays must have the same
length and order, and each element can be a partial object.

`vi` supplies `fn`, `spyOn`, `stubGlobal`, `stubFetch`,
`unstubAllGlobals` and the `clearAllMocks` family; `jest` is the same
object under its other name. An `async` test is awaited, and
`beforeEach` declared below an `it()` in the same block still applies to
it — the block is collected before anything runs.

`beforeAll` and `afterAll` run once around the block that declares them,
or the file at the top level. A `beforeAll` that throws fails every test
in its block, and the tests outside it still run.

`it` and `describe` take vitest's modifiers:

- **`.each(rows)`** registers one test (or block) per row. An array row
  is spread into the arguments, and the title takes `%s`, `%d`/`%i`,
  `%f`, `%j`/`%o`, `%#` (the row index) and, for object rows, `$name`.
  The tagged-template table form is refused; pass the rows as an array.
- **`.skip`**, **`.todo`** and **`.skipIf(cond)`** report a test as
  skipped (`↓`), counted beside the passes as vitest counts it.
- **`.only`** runs just the focused tests in that file, and the rest are
  reported as skipped. **`.runIf(cond)`** is the inverse of `.skipIf`.
- **`.concurrent`** is accepted and runs in order: a page is one thread.

**Async work you forget to await still fails the test.** A rejected
promise nobody handled, and an error thrown from a `setTimeout`, are
charged to the test that started them — the one outcome a runner must
never invent is a pass. An error that fires with no test running (at
module scope, say) is the file's, and is reported under **Unhandled
Errors** without disturbing the tests that did run. Every teardown hook
runs even when an earlier one throws; the first error is the test's
failure and the rest are named beneath it.

Refused with a message naming the replacement:

- **`vi.mock`** — module mocking needs a loader hook a browser does not
  have. Pass the dependency in as an argument, spy on an object your own
  code owns, or stub the boundary.
- **snapshot matchers** (`toMatchSnapshot` and friends) — there is no
  snapshot plane; assert the value with `toEqual`.
- **`expect.extend`** — the matcher set is fixed; write a helper
  function your test calls.

**A module's exports are read-only in a browser**, so `vi.spyOn(mod,
'fn')` on something you imported cannot replace anything. The harness
says that rather than failing silently. Spy on an object your own code
owns, or take the dependency as an argument — which is the same rule
`_lib.py` follows on the Python side, for the same reason.

## Mock at the fetch boundary

A run is **hermetic**: no api routes come up, no other host is
reachable, and the policy on the wire is stricter than the app's own
(`connect-src 'self'`, where a served app gets `'self' https:`). A unit
test that silently reaches the network passes for the wrong reason and
fails in production, so a forgotten stub fails here — which is the
outcome that teaches.

The boundary a frontend module has is `fetch`, so that is what you stub:

```js
it('renders the scores it fetched', async () => {
  vi.stubFetch({'api/scores': {scores: ['ann', 'bob']}});
  const el = await renderScores();
  expect(el.querySelectorAll('li')).toHaveLength(2);
});
```

`vi.stubFetch` is keyed by **exact path**, not by a pattern: a pattern
invites a mock that matches more than the test meant. A leading `/` and
the page's own prefix are both tolerated, so `'api/scores'` and
`'/api/scores'` are the same key. A fetch to a route the table does not
name throws, naming the route and the keys that *were* stubbed.

The value is the JSON body. For anything else — a status, a header, a
text body — hand it a `Response`:

```js
vi.stubFetch({'api/scores': new Response('', {status: 503})});
```

`vi.stubGlobal('fetch', myFake)` is there too, and is what `stubFetch`
is built on; `vi.unstubAllGlobals()` puts the real one back.

With no stub at all, a `fetch('api/scores')` gets a 404 whose JSON body
says there are no api routes and names `vi.stubFetch`. A fetch to any
other host is refused by the policy before a request is made, and the
run's notes name the directive that refused it.

## Reading a failure

```
 ✓ tests/util.test.js (2 tests) 1ms
 ❯ tests/scores.test.js (2 tests | 1 failed) 3ms
   × renders the scores it fetched

⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯ Failed Tests 1 ⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯

 FAIL  tests/scores.test.js > renders the scores it fetched
AssertionError: expected 1 to be 2 // Object.is equality
 ❯ tests/scores.test.js:7:44
   7|   expect(el.querySelectorAll('li').length).toBe(2);

⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯

 Test Files  1 failed | 1 passed (2)
      Tests  1 failed | 3 passed (4)
   Duration  0.31s
```

Every frame names a file you wrote — `tests/...` or `app/...` — at the
line and column you wrote it on, with that line quoted. The harness's
own frames and the page's entry are dropped. A file that throws before
any test runs (a bad import, a `vi.mock` at module scope) is a **failed
suite** rather than a failed test: it contributes no tests to the
counts, and when the cause was a module that 404'd, the message names
the path nothing was served at. An **unhandled error** is the other
half: the file failed, its tests still count, and both sections say
which file.

A run is bounded: a page that will not load and a test that returns a
promise which never settles both end as a failure with a message, not as
a hang.

## Both rungs

`ws-vitest` runs **host-side on every rung**. Chromium lives on the
host; on a VM rung the guest never sees the test file, and the workspace
filesystem is read by the driver. That is the asymmetry `test_app`
already has, and it sits right next to `ws-pytest`'s guest execution;
`ws-vitest --help` says which is which, and the reports leave it out.
The report reads identically on both rungs — a conformance corpus
asserts it, including a test file written by real bash in a guest.
