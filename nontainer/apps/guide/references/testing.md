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

`call` is available inside ws-pytest. Its `.json` is a property.
Check an HTTP endpoint from the terminal with `ws-curl`. To send JSON
from a file, use `ws-curl --json @fixture.json` with the target URL.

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
