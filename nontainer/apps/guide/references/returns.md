# Responses

| Return value | Result |
| --- | --- |
| `dict` or `list` | JSON |
| `str` | Text |
| `bytes` | Binary data |
| `None` | 204 with no body |
| `Response(status=201, body={"id": 1})` | Explicit status with JSON |
| `raise HttpError(404, "No such item")` | An error response with a JSON message |

For a download, name the media type and choose a fixed filename.

```python
def get(req):
    return Response(
        body=b"name,count\nAda,3\n",
        headers={
            "content-type": "text/csv",
            "content-disposition": 'attachment; filename="counts.csv"',
        },
    )
```

Keep responses bounded. Aggregate chart data in the handler or page
through large sets. The environment may cap text and binary responses
separately. A `BAD RETURN` diagnostic gives the location of a value the
encoder cannot represent. Return sorted lists for sets, and use JSON
objects with string keys. Check status before decoding an error as data.
