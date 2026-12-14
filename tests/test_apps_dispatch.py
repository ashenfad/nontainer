"""App handlers: request contract, dispatch, transactionality, curl."""

import json
import logging

import pytest

from nontainer import PythonConfig, Workspace
from nontainer.apps import (
    AppRuntime,
    HttpError,
    Response,
    enable_apps,
    normalize,
    request,
)
from nontainer.providers import KvgitProvider


def make_ws(**kwargs):
    ws = Workspace(KvgitProvider.open(None, session="s1"), **kwargs)
    return ws, enable_apps(ws)


@pytest.fixture
def applog(caplog):
    """What the runtime logged to the ``nontainer.apps`` logger, where a
    request that carries no log of its own and meets no ``log_sink``
    sends its diagnostics: the lines so far, one per record."""
    caplog.set_level(logging.DEBUG, logger="nontainer.apps")

    def lines() -> str:
        return "".join(
            f"{r.getMessage()}\n" for r in caplog.records if r.name == "nontainer.apps"
        )

    return lines


def write_handler(ws, name: str, source: str) -> None:
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.write(f"/workspace/app/api/{name}.py", source.encode())


# -- contract ------------------------------------------------------------


def test_normalize_liberal_returns():
    assert normalize({"a": 1}).content_type == "application/json"
    assert normalize([1, 2]).status == 200
    assert normalize("hi").content_type.startswith("text/plain")
    assert normalize(b"\x00").content_type == "application/octet-stream"
    assert normalize(None).status == 204
    r = normalize(Response(status=201, body={"ok": True}))
    assert r.status == 201 and json.loads(r.text) == {"ok": True}
    with pytest.raises(TypeError):
        normalize(object())


def test_request_require():
    req = request("POST", "/api/x", body=b'{"name": "amy", "n": 3}')
    assert req.require("name") == "amy"
    assert req.require("n", int) == 3
    with pytest.raises(HttpError) as e:
        req.require("missing")
    assert e.value.status == 400

    req2 = request("GET", "/api/x?limit=5")
    assert req2.require("limit", int) == 5  # coerced from query string


def test_require_json_numeric_coercion():
    """JSON has one number type: int passes for float, integral float
    for int; bools are never numbers; strings coerce like params."""
    req = request(
        "POST",
        "/api/x",
        body=b'{"n": 5, "r": 2.0, "half": 2.5, "on": true, "s": "7"}',
    )
    assert req.require("n", float) == 5.0
    assert req.require("r", int) == 2
    assert req.require("s", int) == 7  # JSON string ≙ query-param string
    with pytest.raises(HttpError):
        req.require("half", int)  # non-integral float
    with pytest.raises(HttpError):
        req.require("on", int)  # bool is not a number
    with pytest.raises(HttpError):
        req.require("on", float)
    assert req.require("on", bool) is True
    with pytest.raises(HttpError):
        req.require("n", bool)  # nor is a number a bool


def test_require_param_coercion():
    req = request("GET", "/api/x?n=5&half=2.5&on=true&off=0&word=maybe")
    assert req.require("n", int) == 5
    assert req.require("half", float) == 2.5
    assert req.require("on", bool) is True
    assert req.require("off", bool) is False  # bool("0") would be True
    with pytest.raises(HttpError):
        req.require("word", bool)
    with pytest.raises(HttpError):
        req.require("half", int)


def test_a_refusal_says_what_arrived():
    """The default type is str, so a JSON number asked for without its
    type is refused; the message names what was sent, which is what
    points at the missing ``int``."""
    req = request(
        "POST",
        "/api/x",
        body=b'{"score": 10, "won": false, "tags": ["a"], "n": "x"}',
    )
    with pytest.raises(HttpError) as e:
        req.require("score")
    assert e.value.message == "field 'score' must be str (got the number 10)"
    with pytest.raises(HttpError) as e:
        req.require("won", int)
    assert e.value.message == "field 'won' must be int (got the boolean false)"
    with pytest.raises(HttpError) as e:
        req.require("tags")
    assert e.value.message.endswith("(got an array)")
    with pytest.raises(HttpError) as e:
        req.require("n", int)
    assert e.value.message.endswith("(got the string 'x')")


def test_require_json_null_is_missing():
    req = request("POST", "/api/x", body=b'{"n": null}')
    with pytest.raises(HttpError) as e:
        req.require("n")
    assert "missing" in e.value.message


def test_normalize_tolerates_none_headers():
    """Agents write Response(headers=None); it must mean 'no headers',
    not an AttributeError → 500 (PR #7 review)."""
    r = normalize(Response(body={"a": 1}, headers=None))
    assert r.status == 200 and r.headers == {}


def test_normalize_header_casing():
    """Agents type the idiomatic Content-Type — any casing must win
    over the inferred type, and wire keys come out lowercased."""
    r = normalize(Response(body="a,b\n1,2", headers={"Content-Type": "text/csv"}))
    assert r.content_type == "text/csv"
    assert r.headers == {"content-type": "text/csv"}
    r = normalize(Response(body={"a": 1}, headers={"X-Custom": "1"}))
    assert r.content_type == "application/json"  # inferred; keys lowered
    assert r.headers == {"x-custom": "1"}


def test_filter_response_headers():
    """The response allowlist, mirroring the request one: content and
    caching metadata plus x-* customs survive; anything that grants a
    privilege on the serving origin is dropped, whatever its casing.

    Vary is kept because dropping it from a response that keeps
    Cache-Control is what lets a shared cache serve one caller's variant
    to the next. The x-* names are dropped because that namespace also
    carries security directives and commands a reverse proxy executes,
    neither of which is app metadata."""
    from nontainer.apps.contract import filter_response_headers

    kept = {
        "Content-Type": "text/csv",
        "Cache-Control": "no-store",
        "Vary": "Authorization, X-Tenant",
        "ETag": "abc",
        "Last-Modified": "Thu, 01 Jan 1970 00:00:00 GMT",
        "Content-Disposition": "attachment; filename=x.csv",
        "Location": "/elsewhere",
        "X-Total-Count": "3",
    }
    dropped = {
        "Set-Cookie": "sid=1",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Credentials": "true",
        "Content-Security-Policy": "default-src 'none'",
        "X-Frame-Options": "ALLOWALL",
        "X-Accel-Redirect": "/internal/secrets",
        "X-Accel-Buffering": "no",
        "X-Sendfile": "/etc/passwd",
        "X-Lighttpd-Send-File": "/etc/passwd",
        "Strict-Transport-Security": "max-age=0",
        "Server": "nope",
    }
    out = filter_response_headers({**kept, **dropped})
    assert out == {k.lower(): v for k, v in kept.items()}
    assert filter_response_headers(None) == {}


# -- dispatch: routing -----------------------------------------------------


def test_404_no_handler():
    ws, rt = make_ws()
    assert rt.dispatch(request("GET", "/api/nope")).status == 404
    ws.close()


def test_404_directory_named_like_a_handler():
    """A handler is a file: a directory under ``app/api/`` whose name
    ends in ``.py`` is no endpoint, and asking for it is the plain 404
    rather than a failed read of the directory as source."""
    ws, rt = make_ws()
    ws.files.write("app/api/folder.py/README", "a directory, not a module")
    r = rt.dispatch(request("GET", "/api/folder"))
    assert r.status == 404
    assert json.loads(r.content)["error"] == "no such endpoint: /api/folder"
    ws.close()


def test_404_py_suffix_gets_did_you_mean():
    """Agents mirror the FILENAME into the url (fetch('api/explorer.py'))
    and then debug the backend for ages — the 404 must label the door."""
    ws, rt = make_ws()
    write_handler(ws, "explorer", "def get(req): return {'ok': True}")
    r = rt.dispatch(request("GET", "/api/explorer.py"))
    assert r.status == 404
    err = json.loads(r.content)["error"]
    assert "WITHOUT .py" in err and "try /api/explorer" in err
    # no handler either way: convention hint, no bogus suggestion
    r = rt.dispatch(request("GET", "/api/ghost.py"))
    err = json.loads(r.content)["error"]
    assert "WITHOUT the .py extension" in err and "try" not in err
    ws.close()


def test_handler_bare_expressions_do_not_echo(applog):
    """Handlers are scripts: run_python's notebook echo must not leak
    module-level bare-expression reprs into the log."""
    ws, rt = make_ws()
    write_handler(
        ws,
        "quiet",
        "1 + 1\ndef get(req):\n    return {'ok': True}\n",
    )
    r = rt.dispatch(request("GET", "/api/quiet"))
    assert r.status == 200
    log = applog()
    # The request line is expected; an echoed `2` from `1 + 1` is not.
    assert "] stdout:" not in log
    assert log.endswith("GET /api/quiet -> 200\n")
    ws.close()


def test_handler_error_logs_traceback_and_request(applog):
    """The two things the observed repair loops starved for: WHERE the
    handler broke (frames + line numbers, not a bare message) and WHICH
    request broke it (the query string in the tag — identical bare
    error lines read as a stale log)."""
    ws, rt = make_ws()
    write_handler(
        ws,
        "boom",
        "def get(req):\n    rows = []\n    return rows[0]\n",
    )
    r = rt.dispatch(request("GET", "/api/boom?source=filtered&makes=Tesla"))
    assert r.status == 500
    log = applog()
    assert "[boom:get ?source=filtered&makes=Tesla] ERROR:" in log
    assert "Traceback (most recent call last)" in log
    assert "line 3" in log and "IndexError" in log
    ws.close()


def test_blocked_import_in_handler_logs_hint(applog):
    """subprocess/requests inside a handler: the log entry redirects to
    the terminal's curl."""
    ws, rt = make_ws()
    write_handler(ws, "probe", "import requests\ndef get(req): return {}")
    r = rt.dispatch(request("GET", "/api/probe"))
    assert r.status == 500
    log = applog()
    assert "[hint: " in log and "curl" in log
    ws.close()


def test_underscore_files_not_routable():
    ws, rt = make_ws()
    write_handler(ws, "_lib", "def get(req): return {'leak': True}")
    assert rt.dispatch(request("GET", "/api/_lib")).status == 404
    ws.close()


def test_405_missing_verb():
    ws, rt = make_ws()
    write_handler(ws, "ro", "def get(req): return {}")
    assert rt.dispatch(request("POST", "/api/ro")).status == 405
    ws.close()


# -- dispatch: handler execution ---------------------------------------------


def test_get_returns_json():
    ws, rt = make_ws()
    write_handler(
        ws,
        "scores",
        "def get(req):\n"
        "    limit = int(req.params.get('limit', 2))\n"
        "    return {'scores': [98, 87, 75][:limit]}\n",
    )
    resp = rt.dispatch(request("GET", "/api/scores?limit=2"))
    assert resp.ok, resp.text
    assert json.loads(resp.text) == {"scores": [98, 87]}
    ws.close()


def test_http_error_is_structured():
    ws, rt = make_ws()
    write_handler(
        ws,
        "guarded",
        "def get(req):\n    raise HttpError(403, 'not yours')\n",
    )
    resp = rt.dispatch(request("GET", "/api/guarded"))
    assert resp.status == 403
    assert "not yours" in resp.text
    ws.close()


def test_crash_is_500_and_logged(applog):
    ws, rt = make_ws()
    write_handler(ws, "boom", "def get(req):\n    return 1 / 0\n")
    resp = rt.dispatch(request("GET", "/api/boom"))
    assert resp.status == 500
    log = applog()
    assert "ZeroDivisionError" in log
    ws.close()


def test_handler_print_lands_in_log(applog):
    ws, rt = make_ws()
    write_handler(
        ws, "chatty", "def get(req):\n    print('debugging')\n    return {}\n"
    )
    rt.dispatch(request("GET", "/api/chatty"))
    assert "debugging" in applog()
    ws.close()


def test_handler_sees_cache_and_files():
    ws, rt = make_ws()
    ws.cache["greeting"] = "hello"
    ws.files.fs.write("/data.txt", b"file-data")
    write_handler(
        ws,
        "combo",
        "def get(req):\n"
        "    return {'c': cache['greeting'], 'f': open('/data.txt').read()}\n",
    )
    resp = rt.dispatch(request("GET", "/api/combo"))
    assert json.loads(resp.text) == {"c": "hello", "f": "file-data"}
    ws.close()


def test_shared_code_takes_its_dependencies_as_arguments(applog):
    """A guard on behavior that already holds, not a fix: injected host
    objects are bound into the handler's exec namespace, never into the
    globals of a module it imports. So a helper taking db as a parameter
    serves 200, and one naming db free 500s with a NameError in the log
    — which is the rule docs/apps.md and the apps primer state."""

    class FakeDb:
        def query(self, limit):
            return ["ann", "bo", "cy"][:limit]

    ws, rt = make_ws(python=PythonConfig(host_objects={"db": FakeDb()}))
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.write(
        "/workspace/app/api/_data.py",
        b"def load(db, limit):\n    return db.query(limit)\n"
        b"\n\ndef load_ambient(limit):\n    return db.query(limit)\n",
    )
    write_handler(
        ws,
        "passed",
        "from app.api._data import load\n\n\n"
        "def get(req):\n    return {'names': load(db, 2)}\n",
    )
    write_handler(
        ws,
        "ambient",
        "from app.api._data import load_ambient\n\n\n"
        "def get(req):\n    return {'names': load_ambient(2)}\n",
    )

    passed = rt.dispatch(request("GET", "/api/passed"))
    assert passed.status == 200
    assert json.loads(passed.text) == {"names": ["ann", "bo"]}

    ambient = rt.dispatch(request("GET", "/api/ambient"))
    assert ambient.status == 500
    log = applog()
    assert "NameError: name 'db' is not defined" in log
    ws.close()


# -- structural REST -----------------------------------------------------------


def test_get_cannot_write_files():
    ws, rt = make_ws()
    write_handler(
        ws,
        "sneaky",
        "def get(req):\n    open('/x.txt', 'w').write('no')\n    return {}\n",
    )
    resp = rt.dispatch(request("GET", "/api/sneaky"))
    assert resp.status == 500
    assert not ws.files.fs.exists("/x.txt")
    ws.close()


def test_get_cannot_write_cache():
    ws, rt = make_ws()
    write_handler(ws, "sneaky2", "def get(req):\n    cache['x'] = 1\n    return {}\n")
    resp = rt.dispatch(request("GET", "/api/sneaky2"))
    assert resp.status == 500
    assert "x" not in ws.cache
    ws.close()


def test_post_can_write():
    ws, rt = make_ws()
    write_handler(
        ws,
        "save",
        # NOTE: `with` is required on VirtualFS — an unclosed write handle
        # loses data (monkeyfs VirtualFile lacks __del__; upstream TODO).
        "def post(req):\n"
        "    name = req.require('name')\n"
        "    with open('/saved.txt', 'w') as f:\n"
        "        f.write(name)\n"
        "    cache['last'] = name\n"
        "    return Response(status=201, body={'saved': name})\n",
    )
    resp = rt.dispatch(request("POST", "/api/save", body=b'{"name": "amy"}'))
    assert resp.status == 201, resp.text
    assert ws.files.fs.read("/saved.txt") == b"amy"
    assert ws.cache["last"] == "amy"
    ws.close()


def test_a_refused_write_says_why_in_the_log(applog):
    """The executor's refusal names no reason, since one read-only view
    serves a GET, a published app and the readonly_handlers policy, so
    dispatch adds it to the handler's log entry."""
    ws, rt = make_ws()
    write_handler(ws, "sneaky", "def get(req):\n    cache['x'] = 1\n    return {}\n")
    assert rt.dispatch(request("GET", "/api/sneaky")).status == 500
    log = applog()
    assert "cache is read-only in this handler" in log
    assert "[hint: a GET handler can't write files or the cache;" in log
    assert "in GET handlers" not in log
    ws.close()


# -- readonly_handlers -------------------------------------------------------

_WRITER = """\
def {verb}(req):
    {write}
    return {{"ok": True}}
"""

_WRITES = {
    "file": "with open('/workspace/out.txt', 'w') as f:\n        f.write('x')",
    "file delete": "import os\n    os.remove('/workspace/seed.txt')",
    "cache set": "cache['written'] = True",
    "cache delete": "del cache['seed']",
}


def _readonly_ws(isolation: str, **python):
    from nontainer.apps import AppsConfig

    ws = Workspace(
        KvgitProvider.open(None, session="s1"),
        python=PythonConfig(isolation=isolation, **python),
    )
    rt = enable_apps(ws, AppsConfig(readonly_handlers=True))
    ws.files.write("seed.txt", "seed")
    ws.cache["seed"] = 1
    return ws, rt


@pytest.mark.parametrize("isolation", ["none", "process"])
def test_readonly_handlers_refuse_every_verbs_writes(isolation, applog):
    """Under the policy a handler of any verb runs against the read-only
    filesystem and cache: each kind of write raises where it happens,
    the request answers 500, nothing lands, and the log says why."""
    ws, rt = _readonly_ws(isolation)
    try:
        for verb in ("get", "post", "put", "patch", "delete"):
            for kind, write in _WRITES.items():
                name = f"{verb}_{kind.replace(' ', '_')}"
                write_handler(ws, name, _WRITER.format(verb=verb, write=write))
                ws.commit()
                resp = rt.dispatch(request(verb.upper(), f"/api/{name}"))
                assert resp.status == 500, (verb, kind)
                assert not ws.files.fs.exists("/workspace/out.txt"), (verb, kind)
                assert ws.files.read("seed.txt") == b"seed", (verb, kind)
                assert "written" not in ws.cache, (verb, kind)
                assert ws.cache["seed"] == 1, (verb, kind)
        log = applog()
        assert "[post_cache_set:post] ERROR" in log
        assert "this app's handlers can't write files or the cache, whatever" in log
        assert "a GET handler can't" not in log
    finally:
        ws.close()


@pytest.mark.parametrize("isolation", ["none", "process"])
def test_readonly_handlers_leave_a_granted_host_object_writable(isolation):
    """The policy is about the workspace: a database the host grants
    still writes, which is where an app's state belongs under it."""

    class Db:
        def __init__(self):
            self.names = []

        def add(self, name: str) -> None:
            self.names.append(name)

    db = Db()
    ws, rt = _readonly_ws(isolation, host_objects={"db": db})
    try:
        write_handler(
            ws,
            "names",
            "def post(req):\n    db.add(req.require('name'))\n    return {'ok': True}\n",
        )
        resp = rt.dispatch(request("POST", "/api/names", body=b'{"name": "ada"}'))
        assert resp.status == 200, resp.content
        assert db.names == ["ada"]
    finally:
        ws.close()


def test_readonly_handlers_leave_the_agents_own_tools_writable():
    """Only handlers are read-only: run_python, the terminal and the file
    tools author the workspace as before."""
    ws, _ = _readonly_ws("none")
    try:
        assert ws.run_python("cache['n'] = 2\nopen('a.txt', 'w').write('a')")
        assert ws.terminal("echo b > b.txt && rm seed.txt")
        ws.files.write("c.txt", "c")
        assert ws.cache["n"] == 2
        assert ws.files.read("a.txt") == b"a"
        assert ws.files.read("b.txt") == b"b\n"
        assert not ws.files.exists("seed.txt")
        assert ws.files.read("c.txt") == b"c"
    finally:
        ws.close()


def test_readonly_handlers_hold_through_ws_curl():
    """ws-curl dispatches through the same runtime, so a POST it sends
    is refused the same way."""
    ws, _ = _readonly_ws("none")
    try:
        write_handler(ws, "save", _WRITER.format(verb="post", write=_WRITES["file"]))
        r = ws.terminal("ws-curl -f -X POST $APP_ORIGIN/api/save")
        assert r.exit_code == 22, r
        assert not ws.files.exists("out.txt")
    finally:
        ws.close()


def test_readonly_handlers_are_off_by_default():
    from nontainer.apps import AppsConfig

    assert AppsConfig().readonly_handlers is False
    ws, rt = make_ws()
    write_handler(ws, "save", _WRITER.format(verb="post", write=_WRITES["file"]))
    assert rt.dispatch(request("POST", "/api/save")).status == 200
    assert ws.files.read("out.txt") == b"x"
    ws.close()


def test_failed_post_discards_staged_writes():
    """Atomic rollback happens only when the provider is clean at
    dispatch — otherwise discard would nuke unrelated pending work
    (the design's 'atomic when clean' rule)."""
    ws, rt = make_ws()
    ws.terminal("echo keep > keep.txt")  # autocommited → provider clean
    write_handler(
        ws,
        "partial",
        "def post(req):\n"
        "    with open('/half.txt', 'w') as f:\n"
        "        f.write('written-then-crash')\n"
        "    assert open('/half.txt').read()  # really staged before the crash\n"
        "    raise ValueError('midway')\n",
    )
    ws.commit()  # atomicity requires a clean provider at dispatch
    resp = rt.dispatch(request("POST", "/api/partial", body=b"{}"))
    assert resp.status == 500
    assert not ws.files.fs.exists("/half.txt")  # atomic: nothing left behind
    assert ws.files.fs.exists(
        "/workspace/app/api/partial.py"
    )  # committed work untouched
    assert ws.terminal("cat keep.txt").stdout.strip() == "keep"
    ws.close()


# -- static ---------------------------------------------------------------------


def test_static_serving():
    ws, rt = make_ws()
    ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    ws.files.fs.write("/workspace/app/index.html", b"<h1>app</h1>")
    ws.files.fs.write("/workspace/app/app.js", b"export const x = 1")
    ws.files.fs.write("/workspace/app/sub/page.html", b"<p>sub</p>")
    assert rt.dispatch(request("GET", "/")).content_type.startswith("text/html")
    assert rt.dispatch(request("GET", "/app.js")).ok
    # `.` segments and redundant slashes normalize, stay inside /app
    assert rt.dispatch(request("GET", "/./app.js")).ok
    assert rt.dispatch(request("GET", "//app.js")).ok
    assert rt.dispatch(request("GET", "/sub/../app.js")).ok
    assert rt.dispatch(request("GET", "/sub/page.html")).ok
    ws.files.fs.write("/workspace/shared/lib.js", b"export const privateValue = 1")
    assert rt.dispatch(request("GET", "/shared/lib.js")).status == 404
    assert rt.dispatch(request("GET", "/nope.css")).status == 404
    assert rt.dispatch(request("POST", "/index.html")).status == 405
    ws.close()


def test_static_path_traversal_is_contained():
    """The static server must not escape /app/ nor serve backend source
    — normalized `.`/`..` segments were the hole."""
    ws, rt = make_ws()
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.write("/workspace/app/index.html", b"<h1>app</h1>")
    ws.files.fs.write("/workspace/app/api/scores.py", b"API_KEY = 'sk-secret'")
    ws.files.fs.write("/workspace/app/api/_shared.py", b"DB_PASSWORD = 'hunter2'")
    ws.files.fs.write("/private.md", b"workspace-root file")
    ws.files.fs.write("/apple", b"sibling-prefix file")  # must not slip a prefix check

    escapes = [
        "/../private.md",  # workspace-root escape
        "/../../private.md",  # multi-level escape
        "/../apple",  # sibling of /app sharing its prefix
        "/./api/scores.py",  # backend source via `.`
        "/x/../api/_shared.py",  # non-routable shared code via `..`
        "/api/scores.py",  # backend source as a literal static path
        "/workspace/app/index.html",  # the /app prefix is not part of the URL space
    ]
    for path in escapes:
        resp = rt.dispatch(request("GET", path))
        assert resp.status == 404, f"{path} leaked: {resp.status} {resp.content!r}"
        assert b"secret" not in resp.content and b"hunter2" not in resp.content
        assert b"workspace-root" not in resp.content
    ws.close()


def test_error_responses_are_json():
    """Model-written frontends call res.json() unconditionally; a
    plain-text error body cascades into a second, misleading
    SyntaxError. Every dispatch error path answers as JSON."""
    ws, rt = make_ws()
    write_handler(ws, "boom", "def get(req):\n    return 1/0\n")
    write_handler(
        ws, "teapot", "def get(req):\n    raise HttpError(418, 'short and stout')\n"
    )

    r = rt.dispatch(request("GET", "/api/boom"))  # handler crash
    assert r.status == 500 and r.content_type == "application/json"
    assert json.loads(r.content) == {"error": "internal error"}

    r = rt.dispatch(request("GET", "/api/teapot"))  # intentional HttpError
    assert r.status == 418
    assert json.loads(r.content) == {"error": "short and stout"}

    r = rt.dispatch(request("GET", "/api/absent"))  # dispatch-level 404
    assert r.status == 404
    assert "no such endpoint" in json.loads(r.content)["error"]
    ws.close()


def test_nonverb_functions_noted_in_log_once(applog):
    """`def query(req)` is never routed — the gemma lesson: the filter
    logic sat in a dead function while get() ignored the params. The
    log (the documented repair loop) names it, once per module version."""
    ws, rt = make_ws()
    write_handler(
        ws,
        "stats",
        "def get(req):\n    return {'n': 1}\n\n"
        "def query(req):\n    return {'filtered': True}\n\n"
        "def _helper():\n    pass\n",
    )
    rt.dispatch(request("GET", "/api/stats"))
    rt.dispatch(request("GET", "/api/stats"))  # same version: no repeat
    log = applog()
    assert log.count("query() defined but not an HTTP verb") == 1
    assert "_helper" not in log  # underscore-private: fine, unnoted

    # a new module version re-evaluates
    write_handler(
        ws,
        "stats",
        "def get(req):\n    return {'n': 1}\n\ndef search(req):\n    pass\n",
    )
    rt.dispatch(request("GET", "/api/stats"))
    log = applog()
    assert "search() defined but not an HTTP verb" in log
    ws.close()


def test_a_nonverb_note_reaches_the_agent_whoever_saw_it_first(applog):
    """The runtime's own log hears the note once per module version; a
    request that carries its own log (ws-curl, test_app's page) hears it
    every time, so a preview that hit the endpoint first can't use it up."""
    ws, rt = make_ws()
    write_handler(
        ws, "stats", "def get(req):\n    return {}\n\ndef query(req):\n    pass\n"
    )
    rt.dispatch(request("GET", "/api/stats"))
    rt.dispatch(request("GET", "/api/stats"))
    assert applog().count("query() defined but not an HTTP verb") == 1
    for _ in range(2):
        said = []
        rt.dispatch(request("GET", "/api/stats"), log=said.append)
        assert "query() defined but not an HTTP verb" in "\n".join(said)
    ws.close()


# -- the log as evidence -----------------------------------------------------------


def test_enable_apps_does_not_materialize_the_app_dir():
    """Embedders answer "has the agent built an app yet?" with
    isdir(<root>/app) — studio's preview probe does. Wiring the runtime
    up must not answer yes on the agent's behalf."""
    ws, _ = make_ws()
    assert not ws.files.fs.exists("/workspace/app")
    ws.close()


def test_the_log_goes_to_the_logger_request_lines_at_debug(applog, caplog):
    """With no log of the request's own and no sink, a request line is
    debug and a handler's error a warning, so a host's default logging
    shows the errors without every request."""
    ws, rt = make_ws()
    write_handler(ws, "ok", "def get(req):\n    return {'ok': True}\n")
    write_handler(ws, "boom", "def get(req):\n    return [][0]\n")
    rt.dispatch(request("GET", "/api/ok"))
    rt.dispatch(request("GET", "/api/boom"))
    levels = {
        r.getMessage().splitlines()[0]: r.levelno
        for r in caplog.records
        if r.name == "nontainer.apps"
    }
    assert levels["GET /api/ok -> 200"] == logging.DEBUG
    assert levels["GET /api/boom -> 500"] == logging.DEBUG
    errors = [line for line in levels if line.startswith("[boom:get] ERROR:")]
    assert [levels[line] for line in errors] == [logging.WARNING]
    ws.close()


def test_a_request_with_its_own_log_is_told_its_diagnostics_alone(applog):
    """``dispatch(log=)`` is how ws-curl and test_app tell the agent:
    the request's diagnostics go to the caller and nowhere else, and
    its own request line is left out, since the caller made it."""
    ws, rt = make_ws()
    write_handler(ws, "boom", "def get(req):\n    print('before')\n    return [][0]\n")
    said = []
    assert rt.dispatch(request("GET", "/api/boom"), log=said.append).status == 500
    told = "\n".join(said)
    assert "[boom:get] ERROR:" in told and "IndexError" in told
    assert "before" in told
    assert "GET /api/boom -> 500" not in told
    assert applog() == ""
    ws.close()


def test_log_sink_takes_what_a_request_without_a_log_says(applog):
    ws = Workspace(KvgitProvider.open(None, session="s1"))
    lines = []
    rt = AppRuntime(ws, log_sink=lines.append)
    write_handler(ws, "boom", "def get(req):\n    return [][0]\n")
    rt.dispatch(request("GET", "/api/boom"))
    assert any("[boom:get] ERROR:" in line for line in lines)
    assert lines[-1] == "GET /api/boom -> 500"
    assert applog() == ""
    ws.close()


def test_a_raising_log_sink_warns_once_and_dispatch_goes_on():
    ws = Workspace(KvgitProvider.open(None, session="s1"))

    def broken(line):
        raise OSError("disk full")

    rt = AppRuntime(ws, log_sink=broken)
    write_handler(ws, "boom", "def get(req):\n    return [][0]\n")
    with pytest.warns(RuntimeWarning, match="handler log write failed"):
        assert rt.dispatch(request("GET", "/api/boom")).status == 500
    assert rt.dispatch(request("GET", "/api/boom")).status == 500
    ws.close()


def test_a_handler_error_writes_nothing_to_the_workspace():
    """The log is never a file: a failed request leaves the workspace as
    it found it, so a forked call can land over it and the next POST
    keeps its rollback."""
    ws, rt = make_ws()
    write_handler(ws, "boom", "def get(req):\n    print('hi')\n    return [][0]\n")
    ws.commit()
    assert rt.dispatch(request("GET", "/api/boom")).status == 500
    assert not ws.uncommitted
    assert not ws.files.fs.exists("/workspace/app/logs")
    ws.close()


def test_successful_requests_are_logged(applog):
    """The ambiguity this closes: a handler that never errors logged
    NOTHING, so an empty log sent the repair loop hunting a phantom
    logging bug instead of reading the (working) app."""
    ws, rt = make_ws()
    write_handler(ws, "ok", "def get(req):\n    return {'ok': True}\n")
    rt.dispatch(request("GET", "/api/ok?limit=5"))
    log = applog()
    assert "GET /api/ok?limit=5 -> 200" in log
    ws.close()


def test_read_only_requests_leave_a_clean_workspace_clean():
    """Per-request atomicity is gated on `not ws.uncommitted`, so a
    request that wrote its log line to the workspace during a GET would
    silently disable handler rollback for the next mutating request."""
    ws, rt = make_ws()
    write_handler(ws, "ok", "def get(req):\n    return {'ok': True}\n")
    ws.commit()
    assert not ws.uncommitted
    assert rt.dispatch(request("GET", "/api/ok")).status == 200
    assert not ws.uncommitted
    ws.close()


def test_a_prior_get_does_not_cost_the_next_post_its_rollback():
    """The page-GET-then-POST flow — the common one, not a corner case.
    A handler that writes and then raises must have those writes
    discarded whether or not the page fetched something first."""
    partial = (
        "def post(req):\n"
        "    cache['written'] = True\n"
        "    with open('/workspace/side_effect.txt', 'w') as f:\n"
        "        f.write('partial')\n"
        "    raise ValueError('boom')\n"
    )
    for prior_get in (False, True):
        ws, rt = make_ws()
        write_handler(ws, "ok", "def get(req):\n    return {'ok': True}\n")
        write_handler(ws, "half", partial)
        ws.commit()
        if prior_get:
            assert rt.dispatch(request("GET", "/api/ok")).status == 200
        assert rt.dispatch(request("POST", "/api/half")).status == 500
        assert not ws.files.fs.exists("/workspace/side_effect.txt"), f"{prior_get=}"
        assert "written" not in ws.cache, f"{prior_get=}"
        ws.close()


def test_the_log_keeps_request_order(applog):
    """A traceback sits beneath the requests that preceded it and above
    its own request line — an out-of-order log reads as a stale one."""
    ws, rt = make_ws()
    write_handler(ws, "ok", "def get(req):\n    return {'ok': True}\n")
    write_handler(ws, "boom", "def get(req):\n    return [][0]\n")
    ws.commit()
    rt.dispatch(request("GET", "/api/ok?a=1"))
    rt.dispatch(request("GET", "/api/ok?a=2"))
    rt.dispatch(request("GET", "/api/boom"))
    log = applog()
    order = [
        log.index("GET /api/ok?a=1 -> 200"),
        log.index("GET /api/ok?a=2 -> 200"),
        log.index("[boom:get] ERROR:"),
        log.index("GET /api/boom -> 500"),
    ]
    assert order == sorted(order), log
    ws.close()


def test_fork_curl_binds_fork():
    """Fork-bleed for ws-curl: the fork rebuilds its own runtime bound
    to itself, so its fetch serves the fork's handlers, not the
    parent's."""
    ws, rt = make_ws()
    write_handler(ws, "forkbleed", "def get(req):\n    return {'side': 'parent'}\n")
    fork = ws.fork("apps-forkbleed-kid")
    try:
        assert fork.runtime.commands["ws-curl"] is not ws.runtime.commands["ws-curl"]
        write_handler(fork, "forkbleed", "def get(req):\n    return {'side': 'fork'}\n")
        r = fork.terminal("ws-curl $APP_ORIGIN/api/forkbleed")
        assert r, r.stderr
        assert json.loads(r.stdout) == {"side": "fork"}
        # The ws-curl spelling rides the same rebound runtime.
        r = fork.terminal("ws-curl $APP_ORIGIN/api/forkbleed")
        assert r, r.stderr
        assert json.loads(r.stdout) == {"side": "fork"}
        r = ws.terminal("ws-curl $APP_ORIGIN/api/forkbleed")
        assert r, r.stderr
        assert json.loads(r.stdout) == {"side": "parent"}
    finally:
        fork.close()
    ws.close()


def test_ws_curl_get_in_pipeline():
    """The portable spelling composes in pipelines like the old one did."""
    ws, rt = make_ws()
    write_handler(ws, "nums", "def get(req):\n    return {'nums': [3, 1, 2]}\n")
    try:
        r = ws.terminal("ws-curl $APP_ORIGIN/api/nums | jq -r '.nums[]' | sort")
        assert r, r.stderr
        assert r.stdout.split() == ["1", "2", "3"]
    finally:
        ws.close()


def test_bare_curl_is_gone():
    """The rename completed: bare `curl` is not a framework command.
    (On termish it 127s; on a dud guest the name means the real curl.)"""
    ws, rt = make_ws()
    try:
        assert "curl" not in ws.runtime.commands
        assert "ws-curl" in ws.runtime.commands
        r = ws.terminal("curl /api/nums")
        assert r.exit_code == 127
    finally:
        ws.close()


def test_curl_prints_the_handlers_log_on_stderr(applog):
    """The agent sees why an endpoint failed in the same call: the
    handler's traceback and prints ride stderr (which the transcript
    shows), the body stays clean for a pipeline, and -f puts the status
    line first."""
    ws, rt = make_ws()
    write_handler(ws, "boom", "def get(req):\n    print('looking')\n    return [][0]\n")
    write_handler(ws, "ok", "def get(req):\n    return {'ok': True}\n")
    ws.commit()
    r = ws.terminal("ws-curl $APP_ORIGIN/api/boom | jq -r .error")
    assert r.exit_code == 0
    shown = r.stdout + r.stderr
    assert "[boom:get] ERROR:" in shown and "IndexError" in shown
    assert "looking" in shown
    assert shown.endswith("internal error\n")  # jq read the body alone
    r = ws.terminal("ws-curl -f $APP_ORIGIN/api/boom")
    assert r.exit_code == 22
    assert r.stderr.startswith("ws-curl: HTTP 500\n")
    assert "IndexError" in r.stderr
    clean = ws.terminal("ws-curl $APP_ORIGIN/api/ok")
    assert clean.exit_code == 0
    assert json.loads(clean.stdout) == {"ok": True} and clean.stderr == ""
    assert applog() == ""  # told the agent, not the host
    ws.close()


def test_missing_endpoint_is_logged_with_its_status(applog):
    """The frontend-typo case: the agent sees the request ARRIVED and
    404'd, rather than an empty log that implicates the backend."""
    ws, rt = make_ws()
    rt.dispatch(request("GET", "/api/ghost"))
    log = applog()
    assert "GET /api/ghost -> 404" in log
    ws.close()


def test_error_traceback_precedes_its_request_line(applog):
    """Both records for one request, in order — the tagged traceback
    then the summary, so a 500 in the log is never orphaned."""
    ws, rt = make_ws()
    write_handler(ws, "boom", "def get(req):\n    return [][0]\n")
    rt.dispatch(request("GET", "/api/boom"))
    log = applog()
    assert log.index("[boom:get] ERROR:") < log.index("GET /api/boom -> 500")
    ws.close()


def test_static_requests_are_not_logged(applog):
    """Static assets are high-volume and low-signal; logging them
    would bury the tracebacks the log exists for."""
    ws, rt = make_ws()
    ws.files.fs.write("/workspace/app/index.html", b"<h1>hi</h1>")
    write_handler(ws, "ok", "def get(req):\n    return {'ok': True}\n")
    assert rt.dispatch(request("GET", "/index.html")).status == 200
    rt.dispatch(request("GET", "/api/ok"))
    assert rt.dispatch(request("GET", "/index.html")).status == 200
    log = applog()
    assert "GET /api/ok -> 200" in log
    assert "index.html" not in log
    ws.close()


# -- curl --------------------------------------------------------------------------


def test_curl_get_in_pipeline():
    ws, rt = make_ws()
    write_handler(ws, "nums", "def get(req):\n    return {'nums': [3, 1, 2]}\n")
    r = ws.terminal("ws-curl $APP_ORIGIN/api/nums | jq -r '.nums[]' | sort")
    assert r, r.stderr
    assert r.stdout.split() == ["1", "2", "3"]
    ws.close()


def test_curl_post_with_data():
    ws, rt = make_ws()
    write_handler(
        ws,
        "echo2",
        "def post(req):\n    return {'got': req.require('msg')}\n",
    )
    r = ws.terminal('ws-curl -X POST -d \'{"msg": "hi"}\' $APP_ORIGIN/api/echo2')
    assert r, r.stderr
    assert json.loads(r.stdout) == {"got": "hi"}
    ws.close()


def test_curl_absorbs_real_curl_reflexes():
    """The glm-5.2 lesson: agents type -s/-k/-w from habit, and
    a rejected flag mid-`;`-sequence fails invisibly. Silent no-ops
    pass through; -w/-i/-o do what they say; what would change the
    response (-v, --max-time) fails loudly instead."""
    ws, rt = make_ws()
    write_handler(ws, "nums", "def get(req):\n    return {'nums': [1]}\n")

    # silent no-op flags don't break the call
    r = ws.terminal("ws-curl -s -S -k -g --compressed -4 $APP_ORIGIN/api/nums")
    assert r, r.stderr
    assert json.loads(r.stdout) == {"nums": [1]}

    # refused flags fail LOUDLY (exit 2), never swallowed
    r = ws.terminal("ws-curl -s -v $APP_ORIGIN/api/nums")
    assert r.exit_code == 2
    assert "not supported here" in r.stderr
    r = ws.terminal("ws-curl --max-time 10 $APP_ORIGIN/api/nums")
    assert r.exit_code == 2
    assert "not supported here" in r.stderr

    # -w substitutes %{http_code} (with \n escapes, curl-style)
    r = ws.terminal("ws-curl -s -w 'code=%{http_code}\\n' $APP_ORIGIN/api/nums")
    assert r, r.stderr
    assert "code=200" in r.stdout

    # -i prepends status + headers
    r = ws.terminal("ws-curl -i $APP_ORIGIN/api/nums")
    assert r.stdout.startswith("HTTP/1.1 200")
    assert "content-type:" in r.stdout.lower()

    # -o writes the body to the workspace fs (cwd-relative)
    r = ws.terminal(
        "cd /workspace/app && ws-curl -o out.json $APP_ORIGIN/api/nums && cat out.json"
    )
    assert r, r.stderr
    assert json.loads(ws.files.fs.read("/workspace/app/out.json")) == {"nums": [1]}

    # repeated -d concatenates with '&', like real curl
    write_handler(
        ws, "echoraw", "def post(req):\n    return {'raw': req.body.decode()}\n"
    )
    r = ws.terminal("ws-curl -d a=1 -d b=2 $APP_ORIGIN/api/echoraw")
    assert r, r.stderr
    assert json.loads(r.stdout)["raw"] == "a=1&b=2"

    # --json sets the content type
    write_handler(
        ws,
        "echo3",
        "def post(req):\n    return {'ct': req.headers.get('content-type')}\n",
    )
    r = ws.terminal("ws-curl --json '{\"a\": 1}' $APP_ORIGIN/api/echo3")
    assert r, r.stderr
    assert json.loads(r.stdout)["ct"] == "application/json"

    # unknown flags still fail LOUDLY, now with the supported list
    r = ws.terminal("ws-curl --resolve foo:80:1.2.3.4 $APP_ORIGIN/api/nums")
    assert not r
    assert "unknown flag --resolve" in r.stderr and "supported:" in r.stderr
    ws.close()


def test_follow_location_with_stub_runtime():
    """-L follows in-app redirects (relative and absolute forms, capped
    at 5 hops); without it the 3xx reads as-is. Stub runtime: handler
    sandboxes cannot import Response, so redirect sources are pinned
    here rather than through a live handler."""
    from types import SimpleNamespace

    from termish.context import PipeStream

    from nontainer.apps import AppsConfig
    from nontainer.apps.contract import WireResponse
    from nontainer.apps.wscurl import make_curl_command

    seen = []

    class StubRt:
        config = AppsConfig()

        def dispatch(self, req, *, bind=None, log=None):
            seen.append(req.path)
            if req.path == "/api/old":
                return WireResponse(302, b"moved", "text/plain", {"location": "nums"})
            if req.path == "/api/abs-old":
                return WireResponse(
                    302,
                    b"moved",
                    "text/plain",
                    {"location": "http://localhost:99/api/nums"},
                )
            if req.path == "/api/loop":
                return WireResponse(
                    302, b"moved", "text/plain", {"location": "/api/loop"}
                )
            return WireResponse(200, b'{"ok": true}', "application/json", {})

    def run(*args):
        # termish's own stream, not a StringIO: ws-curl writes the
        # response body through stdout.buffer, and a stub without one
        # tests a context no handler is ever handed.
        ctx = SimpleNamespace(args=list(args), stdout=PipeStream(), fs=None)
        res = make_curl_command(StubRt())(ctx)
        assert (res.exit_code if res is not None else 0) == 0
        return ctx.stdout.getvalue().decode()

    out = run("-L", "/api/old")
    assert seen == ["/api/old", "/api/nums"]
    assert json.loads(out) == {"ok": True}

    seen.clear()
    out = run("-L", "/api/abs-old")
    assert seen == ["/api/abs-old", "/api/nums"]

    seen.clear()
    out = run("/api/old")
    assert out == "moved\n"

    seen.clear()
    out = run("-L", "/api/loop")
    assert seen == ["/api/loop"] * 6  # initial + 5 follows, then renders last
    assert out == "moved\n"


def test_inferred_post_becomes_get_on_redirect():
    """curl's -L convention: an inferred POST (from -d) turns into a
    GET on 301/302/303; explicit -X POST — and always 307/308 —
    resend the body."""
    from types import SimpleNamespace

    from termish.context import PipeStream

    from nontainer.apps import AppsConfig
    from nontainer.apps.contract import WireResponse
    from nontainer.apps.wscurl import make_curl_command

    seen = []

    class StubRt:
        config = AppsConfig()

        def dispatch(self, req, *, bind=None, log=None):
            seen.append((req.method, req.path, req.body))
            if req.path == "/api/new":
                return WireResponse(200, b'{"ok": true}', "application/json", {})
            if req.path == "/api/old-307":
                return WireResponse(
                    307, b"moved", "text/plain", {"location": "/api/new"}
                )
            return WireResponse(302, b"moved", "text/plain", {"location": "/api/new"})

    def run(*args):
        # termish's own stream, not a StringIO: ws-curl writes the
        # response body through stdout.buffer, and a stub without one
        # tests a context no handler is ever handed.
        ctx = SimpleNamespace(args=list(args), stdout=PipeStream(), fs=None)
        res = make_curl_command(StubRt())(ctx)
        assert (res.exit_code if res is not None else 0) == 0
        return ctx.stdout.getvalue().decode()

    run("-L", "-d", "a=1", "/api/old")
    assert seen == [("POST", "/api/old", b"a=1"), ("GET", "/api/new", b"")]

    seen.clear()
    run("-L", "-X", "POST", "-d", "a=1", "/api/old")
    assert seen == [("POST", "/api/old", b"a=1"), ("POST", "/api/new", b"a=1")]

    seen.clear()
    run("-L", "-d", "a=1", "/api/old-307")
    assert seen == [("POST", "/api/old-307", b"a=1"), ("POST", "/api/new", b"a=1")]


def test_resolve_redirect_url_reference_semantics():
    """Location resolves as a URL reference: query-only refs keep the
    path, network-path refs refuse as external, absolute same-origin
    URLs strip, and the configured origin's host counts as same-origin."""
    from nontainer.apps.wscurl import _resolve_redirect, _strip_origin

    assert _resolve_redirect("/api/items", "?page=2") == "/api/items?page=2"
    assert _resolve_redirect("/api/items", "nums") == "/api/nums"
    assert _resolve_redirect("/api/items", "/abs") == "/abs"
    assert _resolve_redirect("/api/items", "http://localhost:99/api/x") == "/api/x"
    assert _resolve_redirect("/api/items", "https://cdn.example/x") is None
    assert _resolve_redirect("/api/items", "//other.example/x") is None
    assert (
        _resolve_redirect("/api/items", "https://app.internal/a", "app.internal")
        == "/a"
    )
    assert _strip_origin("https://app.internal/api/x", "app.internal") == ("/api/x")
    assert _strip_origin("https://other.example/api/x", "app.internal") is None


def test_configured_origin_host_strips_like_localhost():
    """The taught $APP_ORIGIN form works for embedders that set one;
    anything else still refuses as external."""
    from nontainer.apps import AppsConfig, enable_apps

    ws = Workspace(KvgitProvider.open(None, session="s-origin"))
    try:
        enable_apps(ws, AppsConfig(origin="https://app.internal"))
        write_handler(ws, "nums", "def get(req):\n    return {'nums': [3]}\n")
        r = ws.terminal("ws-curl $APP_ORIGIN/api/nums")
        assert r.exit_code == 0, r.stderr
        assert json.loads(r.stdout) == {"nums": [3]}
        r = ws.terminal("ws-curl https://other.example/api/nums")
        assert r.exit_code == 6
        assert "no internet" in (r.stdout + r.stderr)
    finally:
        ws.close()


def test_curl_failure_exit_code():
    """Real-curl convention: 4xx/5xx reads as a response unless -f."""
    ws, rt = make_ws()
    r = ws.terminal("ws-curl $APP_ORIGIN/api/absent")
    assert r.exit_code == 0, r.stderr
    assert json.loads(r.stdout)["error"] == "no such endpoint: /api/absent"
    r = ws.terminal("ws-curl -f $APP_ORIGIN/api/absent")
    assert not r
    assert r.exit_code == 22  # --fail convention, preserved by termish>=0.1.7
    assert "HTTP 404" in r.stderr
    ws.close()


def test_curl_agent_loop_write_then_test():
    """The full M1 story: agent writes a handler in the terminal,
    then verifies it with curl — one tool, no server."""
    ws, rt = make_ws()
    script = """mkdir -p app/api
echo 'def get(req):
    return {"status": "alive"}' > app/api/health.py
ws-curl $APP_ORIGIN/api/health"""
    r = ws.terminal(script)
    assert r, r.stderr
    assert json.loads(r.stdout) == {"status": "alive"}
    ws.close()


def test_verb_in_comment_is_405():
    """PR#1 review: 'def get(' in a comment must not pass the verb check."""
    ws, rt = make_ws()
    write_handler(
        ws, "cmt", "# def get(req): old idea\ndef post(req):\n    return {}\n"
    )
    assert rt.dispatch(request("GET", "/api/cmt")).status == 405
    ws.close()


def test_get_cache_pop_is_permission_error_not_attribute_error(applog):
    """PR#1 review: derived mutators must raise PermissionError."""
    ws, rt = make_ws()
    ws.cache["k"] = 1
    ws.commit()
    write_handler(ws, "popper", "def get(req):\n    cache.pop('k')\n    return {}\n")
    resp = rt.dispatch(request("GET", "/api/popper"))
    assert resp.status == 500
    log = applog()
    assert "PermissionError" in log and "AttributeError" not in log
    assert ws.cache["k"] == 1
    ws.close()


def test_log_failure_warns_once():
    """A broken log path must not break dispatch, but must not go
    silently blind either: one RuntimeWarning per runtime, then quiet."""
    import warnings

    from nontainer.apps import AppRuntime

    ws, _ = make_ws()

    def broken_sink(message: str) -> None:
        raise OSError("disk full")

    rt = AppRuntime(ws, log_sink=broken_sink)
    with pytest.warns(RuntimeWarning, match="log write failed"):
        rt._log("first")
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # a second warning would raise
        rt._log("second")
    ws.close()


def test_log_failure_does_not_break_dispatch():
    import warnings

    from nontainer.apps import AppRuntime

    ws, _ = make_ws()

    def broken_sink(message: str) -> None:
        raise OSError("disk full")

    rt = AppRuntime(ws, log_sink=broken_sink)
    write_handler(ws, "boom", "def get(req):\n    raise ValueError('x')\n")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        resp = rt.dispatch(request("GET", "/api/boom"))
    assert resp.status == 500  # handler error surfaced despite dead logs
    ws.close()


def test_curl_external_url_says_offline():
    """The most expensive trial-and-error discovery, said outright:
    absolute URLs get an explicit no-internet error, not a confusing
    404 from dispatching the URL as a path."""
    ws, rt = make_ws()
    r = ws.terminal("ws-curl https://cdn.plot.ly/plotly.min.js")
    assert r.exit_code == 6
    assert "no internet" in r.stderr and "cdn.jsdelivr.net" in r.stderr
    ws.close()


def test_curl_external_url_error_names_configured_hosts():
    """The offline message quotes AppsConfig.script_hosts, not a
    hardcoded list — a private-registry embedder's agents are pointed
    at the hosts that actually work."""
    from nontainer.apps import AppsConfig

    ws = Workspace(KvgitProvider.open(None, session="apps"))
    enable_apps(ws, AppsConfig(script_hosts=("esm.corp.internal",)))
    r = ws.terminal("ws-curl https://esm.sh/preact@10")
    assert r.exit_code == 6
    assert "esm.corp.internal" in r.stderr
    assert "unpkg.com" not in r.stderr
    ws.close()


# -- wiring twice --------------------------------------------------------


def test_enable_apps_on_a_fork_returns_the_runtime_the_fork_already_has():
    """A fork rebuilds the app loop bound to itself, so wiring the child
    by hand must find that runtime rather than colliding with its
    ``ws-curl``."""
    ws, parent_runtime = make_ws()
    try:
        child = ws.fork("c")
        try:
            assert "ws-curl" in child.runtime.commands
            child_runtime = enable_apps(child)
            assert isinstance(child_runtime, AppRuntime)
            assert child_runtime is not parent_runtime
            assert child_runtime.workspace is child
            assert enable_apps(child) is child_runtime
        finally:
            child.close()
    finally:
        ws.close()


def test_enable_apps_twice_is_the_same_runtime():
    ws = Workspace(KvgitProvider.open(None, session="twice"))
    try:
        first = enable_apps(ws)
        assert enable_apps(ws) is first
    finally:
        ws.close()


def test_register_wsgit_twice_is_a_no_op():
    from nontainer.wsgit import register_wsgit

    ws = Workspace(KvgitProvider.open(None, session="gitwice"))
    try:
        register_wsgit(ws)
        first = ws.runtime.commands["ws-git"]
        register_wsgit(ws)
        assert ws.runtime.commands["ws-git"] is first
        child = ws.fork("c")
        try:
            register_wsgit(child)
            assert ws.terminal("ws-git status").exit_code == 0
        finally:
            child.close()
    finally:
        ws.close()


def test_a_dropped_workspace_takes_its_app_runtime_with_it(tmp_path):
    """Wiring apps must not pin the workspace: the association lives on
    the ws-curl command the workspace holds, so once the embedder drops
    the workspace and the runtime it was handed, both are collected. A
    registry keyed on workspaces kept them alive through the runtime's
    own reference back, one entry per session for the life of the
    process."""
    import gc
    import weakref

    from nontainer import store
    from nontainer.apps import AppsConfig, enable_apps

    st = store(tmp_path)
    ws = st.open("leaky")
    runtime = enable_apps(ws, AppsConfig())
    gone = weakref.ref(ws)
    ws.close()
    del ws, runtime
    gc.collect()
    assert gone() is None


# -- ws-curl: the media type decides the newline, never the bytes -------------


def test_curl_leaves_a_blob_that_is_valid_utf8_alone():
    """A binary body can be valid UTF-8 -- NUL is -- and it is still a
    blob: the server said octet-stream, so no newline is synthesized
    and a redirect lands it byte for byte."""
    ws, rt = make_ws()
    write_handler(ws, "blob", "def get(req):\n    return b'\\x00\\x01\\x02abc'\n")
    try:
        r = ws.terminal("ws-curl $APP_ORIGIN/api/blob > blob.bin")
        assert r, r.stderr
        assert ws.files.fs.read("/workspace/blob.bin") == b"\x00\x01\x02abc"
    finally:
        ws.close()


def test_curl_lands_every_byte_value_through_a_redirect():
    ws, rt = make_ws()
    write_handler(ws, "allbytes", "def get(req):\n    return bytes(range(256))\n")
    try:
        r = ws.terminal("ws-curl $APP_ORIGIN/api/allbytes > all.bin")
        assert r, r.stderr
        assert ws.files.fs.read("/workspace/all.bin") == bytes(range(256))
    finally:
        ws.close()


def test_curl_terminates_a_text_body_for_the_transcript():
    """JSON and text bodies get the newline a transcript wants, so the
    next line of output does not run into them."""
    ws, rt = make_ws()
    write_handler(ws, "jsonish", "def get(req):\n    return {'ok': True}\n")
    write_handler(ws, "plain", "def get(req):\n    return 'no newline'\n")
    try:
        r = ws.terminal("ws-curl $APP_ORIGIN/api/jsonish")
        assert r, r.stderr
        assert r.stdout.endswith("}\n"), r.stdout
        r = ws.terminal("ws-curl $APP_ORIGIN/api/plain")
        assert r, r.stderr
        assert r.stdout == "no newline\n"
    finally:
        ws.close()


def test_ws_curl_hands_the_handler_the_headers_serving_would():
    """The served router lets through only the allowlisted headers; so
    does ws-curl now, so what verified is what serves (issue #152)."""
    ws, rt = make_ws()
    write_handler(
        ws, "whoami", "def get(req):\n    return {'headers': sorted(req.headers)}\n"
    )
    try:
        r = ws.terminal(
            "ws-curl -H 'Cookie: a=1' -H 'X-Tenant: t' -H 'Host: evil' "
            "$APP_ORIGIN/api/whoami"
        )
        assert r, r.stderr
        assert json.loads(r.stdout) == {"headers": ["x-tenant"]}
    finally:
        ws.close()


def test_make_request_holds_headers_to_the_allowlist():
    req = request(
        "GET",
        "/api/x",
        headers={"Cookie": "a=1", "X-Trace": "z", "Content-Type": "a/b"},
    )
    assert req.headers == {"x-trace": "z", "content-type": "a/b"}
