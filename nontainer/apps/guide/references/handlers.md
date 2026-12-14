# Writing handlers

A frontend fetch of `api/items?limit=5` calls `get` in `app/api/items.py`.
The query values in `req.params` are strings. For example:

```python
def get(req):
    limit = req.require("limit", int)
    if not 1 <= limit <= 100:
        raise HttpError(400, "limit must be between 1 and 100")
    return {"items": ["one", "two", "three"][:limit]}
```

A missing or invalid required field produces a 400. Read a JSON body
with `req.json`. Validate the body before writing anything. A successful
query with no matches can return `{"items": []}`. Surface a failed query
as an error so callers can distinguish the two.

Keep request work small. Precompute large inputs once and place only
publishable files under `app/`. Anyone with access to the app may be able
to fetch its static files. Put private Python helpers in underscore
modules under `app/api/`. An HTTP request cannot invoke those modules.

GET handlers have read-only files and cache. Published handlers have
read-only files and cache for every verb. Host objects follow the
permissions of the environment. Do not assume a file saved during
development, an installed library outside the app tree or a cached
value will be available after publication.
