# Check one layer at a time

Put Python tests in `tests/test_items.py`. Run `ws-pytest -v`.
In a test, `call` runs the named handler and returns a response.
For the example in `handlers.md`:

```python
from host import call


def test_limit():
    response = call("items", params={"limit": "1"})
    assert response.status == 200
    assert response.json["items"] == ["one"]
    assert call("items", params={"limit": "0"}).status == 400
```

`from host import call` also works directly in a Python script or
`run_python`. Use a literal handler name. Its `.json` is a property.
Scripts use the current database, which may be live.
Check an HTTP endpoint with `ws-curl{curl_env}`. To send JSON from a file,
use `ws-curl{curl_env} --json @fixture.json` with the target URL.
To print only the status code, add `-o /dev/null -w '%{http_code}'`.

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

## Working with live data

{selection}A request can touch live host objects. If the workspace provides
a `store` binding and an isolated `fake`, substitute the latter throughout a check:

- Use `call("items", store=fake)` with a mock built in the test.
  In the default local sandbox this also covers `store` method calls in
  imported helpers. Check the mock's calls. Values cached at import
  time persist across requests.
- Use `ws-curl{curl_env} --bind store=fake "$APP_ORIGIN/api/items"` for a request.
- Use `bind={"store":"fake"}` in `test_app` for page interactions.

Without an isolated environment or a test binding, skip unsafe writes.
A local binding only substitutes one object. Use a test environment to
include calls to other services. Cleanup cannot reliably undo live writes.

For JavaScript, put module tests in `tests/items.test.js`, import
`{test, expect}` from `"vitest"` and run `ws-vitest`. Stub network
responses in unit tests. Exercise real endpoints in `test_app`.
Use `read` and `assert` to verify the data before and after a click.
