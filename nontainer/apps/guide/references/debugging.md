# Debug a failed check

1. Read the first failing request and the browser console in `test_app`.
2. For an unexpected 404, check for a leading slash in a frontend URL,
   a trailing `.py` or an underscore-prefixed route.
3. For a 500, reproduce the request with `ws-curl` using the same test
   environment and bindings. Read the handler traceback and any `BAD RETURN` path.
4. If the response is right, inspect the DOM after the data arrives.
   Check the selector and the field names used by the page.
5. Rerun the failing assertion after fixing the app. Keep the assertion
   specific enough to catch the original failure.
