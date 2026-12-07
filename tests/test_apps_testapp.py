"""test_app: headless app verification via Playwright, plus its action DSL."""

import signal

import pytest

from nontainer import Workspace
from nontainer.apps import enable_apps, render_test_app
from nontainer.providers import KvgitProvider

# The budget for an action or assert a test EXPECTS to fail — an element
# that never appears, a predicate that never holds. The defaults (5s per
# action, 2s per assert) are for pages that are slow to get there; a
# miss is the same miss after half a second.
MISS_MS = 500

APP_HTML = """<!doctype html>
<html><body>
<h1 id="title">Scores</h1>
<ul id="list"></ul>
<input id="name" />
<button id="add">add</button>
<div id="status">idle</div>
<script>
const $ = (s) => document.querySelector(s);
async function refresh() {
  const r = await fetch('api/scores');           // RELATIVE url
  const data = await r.json();
  $('#list').innerHTML = data.scores.map(s => `<li>${s}</li>`).join('');
  $('#status').textContent = 'loaded:' + data.scores.length;
}
$('#add').addEventListener('click', async () => {
  await fetch('api/scores', {method: 'POST',
    body: JSON.stringify({name: $('#name').value || 'anon'})});
  await refresh();
});
console.log('app booted');
refresh();
</script>
</body></html>
"""

HANDLER = """
def get(req):
    return {"scores": cache.get("scores", [])}

def post(req):
    name = req.require("name")
    scores = list(cache.get("scores", []))
    scores.append(name)
    cache["scores"] = scores
    return {"ok": True}
"""


@pytest.fixture
def app_ws(chromium_available):
    ws = Workspace(KvgitProvider.open(None, session="s1"))
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.write("/workspace/app/index.html", APP_HTML.encode())
    ws.files.fs.write("/workspace/app/api/scores.py", HANDLER.encode())
    ws.cache["scores"] = ["alice", "bob"]
    ws.commit()
    yield ws, rt
    ws.close()


def test_load_read_and_api_roundtrip(app_ws):
    ws, rt = app_ws
    result = rt.test_app(
        [
            {"read": "#title"},
            {"read": "#status"},
            {"assert": "document.querySelectorAll('#list li').length === 2"},
        ]
    )
    assert result.ok, render_test_app(result)
    assert result.results[0].value == "Scores"
    assert result.results[1].value == "loaded:2"
    assert any("app booted" in line for line in result.console)


def test_click_flow_mutates_backend(app_ws):
    ws, rt = app_ws
    result = rt.test_app(
        [
            {"type": ["#name", "carol"]},
            {"click": "#add"},
            {"read": "#status"},
        ]
    )
    assert result.ok, render_test_app(result)
    assert result.results[2].value == "loaded:3"
    assert ws.cache["scores"] == ["alice", "bob", "carol"]  # real backend mutation


def test_readonly_handlers_refuse_the_pages_writes_and_keep_the_runs_own(
    chromium_available,
):
    """Under AppsConfig.readonly_handlers the page's POST is refused
    like any request's: the run names the failed request with the
    handler's log saying why, and the cache is untouched. The run's own
    capture is data, not a write, so it comes back as ever."""
    from nontainer.apps import AppsConfig

    ws = Workspace(KvgitProvider.open(None, session="s1"))
    rt = enable_apps(ws, AppsConfig(readonly_handlers=True))
    try:
        ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
        ws.files.fs.write("/workspace/app/index.html", APP_HTML.encode())
        ws.files.fs.write("/workspace/app/api/scores.py", HANDLER.encode())
        ws.cache["scores"] = ["alice", "bob"]
        ws.commit()
        result = rt.test_app(
            [{"type": ["#name", "carol"]}, {"click": "#add"}, {"screenshot": True}]
        )
        (failed,) = result.failed_requests
        assert failed.startswith("POST api/scores -> 500\n")
        assert "whatever the verb" in failed
        assert ws.cache["scores"] == ["alice", "bob"]
        assert len(result.captures) == 1
    finally:
        ws.close()


def test_a_run_writes_nothing_to_the_workspace(app_ws):
    """Captures and the log come back in the result, so a committed
    session stays clean after a run that calls the api and takes a
    screenshot: nothing for a forked call to land over, nothing in
    history."""
    ws, rt = app_ws
    result = rt.test_app([{"read": "#status"}, {"screenshot": True}], log=True)
    assert result.ok, render_test_app(result)
    assert not ws.uncommitted
    assert not ws.files.fs.exists("/workspace/app/screenshots")
    assert not ws.files.fs.exists("/workspace/app/logs")


def test_a_failed_request_carries_its_handlers_log(app_ws):
    """The traceback is what the agent would go looking for, so it rides
    under the failed request, prints and all."""
    ws, rt = app_ws
    ws.files.fs.write(
        "/workspace/app/api/bad.py",
        b"def get(req):\n    print('checking')\n    return [][0]\n",
    )
    result = rt.test_app([{"eval": "fetch('api/bad').then(r => r.status)"}])
    (failed,) = result.failed_requests
    lines = failed.splitlines()
    assert lines[0] == "GET api/bad -> 500"
    assert all(line.startswith("  ") for line in lines[1:])
    assert "  checking" in lines and "  IndexError: list index out of range" in lines
    assert result.log is None
    assert "[run log]" not in render_test_app(result)


def test_a_repeated_failure_is_listed_once_with_its_count(app_ws):
    """A page that keeps calling a broken endpoint gets one entry, not
    a traceback per call: each traceback names its own execution, so
    the request line is what makes a repeat."""
    ws, rt = app_ws
    ws.files.fs.write("/workspace/app/api/bad.py", b"def get(req):\n    return [][0]\n")
    poll = "Promise.all([1, 2, 3].map(() => fetch('api/bad'))).then(() => 1)"
    result = rt.test_app([{"eval": poll}])
    (failed,) = result.failed_requests
    assert failed.startswith("GET api/bad -> 500 (x3)\n")
    assert failed.count("IndexError") == 1


def test_a_long_diagnostic_keeps_its_end(app_ws):
    """A deep traceback is cut to its first line and its last rows,
    where the error and the app's own frames are."""
    from nontainer.apps.testapp import _failure

    said = ("\n".join(f"row {i}" for i in range(40)),)
    lines = _failure("GET api/x -> 500", said).splitlines()
    assert lines[:3] == ["GET api/x -> 500", "  row 0", "  … 26 lines …"]
    assert lines[-1] == "  row 39" and len(lines) == 16


def test_log_true_returns_the_runs_whole_log(app_ws):
    """Every api request the page made, in order, after what its handler
    said: what tells the agent whether a fetch reached the backend."""
    ws, rt = app_ws
    result = rt.test_app(
        [{"type": ["#name", "carol"]}, {"click": "#add"}, {"read": "#status"}],
        log=True,
    )
    assert result.ok, render_test_app(result)
    assert result.log == (
        "GET api/scores -> 200",
        "POST api/scores -> 200",
        "GET api/scores -> 200",
    )
    assert "[run log]\nGET api/scores -> 200" in render_test_app(result)


def test_assert_failure_fails_run(app_ws):
    ws, rt = app_ws
    result = rt.test_app([{"assert": "1 === 2"}], assert_timeout_ms=MISS_MS)
    assert not result.ok
    assert result.results[0].error == "assertion is falsy"


def test_a_screenshot_comes_back_in_the_result(app_ws):
    ws, rt = app_ws
    result = rt.test_app([{"screenshot": True}])
    assert result.ok, render_test_app(result)
    (capture,) = result.captures
    assert capture.png[:8] == b"\x89PNG\r\n\x1a\n"
    assert result.results[0].value == "capture 1"
    rendered = render_test_app(result)
    assert "captures: capture 1 (one image)" in rendered
    assert capture.name not in rendered  # numbers in observations, never bytes


def test_only_the_harness_capture_references_are_numbered(app_ws):
    """A screenshot's value and the page at a failure are the harness's
    names for its captures, told by number. What the page says is the
    page's: an eval or an error quoting a capture's name is kept as it
    is."""
    ws, rt = app_ws
    result = rt.test_app(
        [{"eval": "'shot-1.png'"}, {"screenshot": True}, {"read": "#title"}]
    )
    assert result.ok, render_test_app(result)
    assert result.results[0].value == "'shot-1.png'"
    assert result.results[1].value == "capture 1"

    failed = rt.test_app([{"eval": "(() => { throw new Error('failure-1.png') })()"}])
    assert not failed.ok
    error = failed.results[0].error
    assert "failure-1.png" in error.rpartition("page at failure:")[0]
    assert error.endswith("\n  page at failure: capture 1")


def test_screenshot_cap_soft_skips(app_ws):
    """Hitting max_screenshots must not abort the test: the capped
    action is a noted no-op and later actions still run and count."""
    ws, rt = app_ws
    result = rt.test_app(
        [{"screenshot": True}, {"screenshot": True}, {"read": "#title"}],
        max_screenshots=1,
    )
    assert result.ok, render_test_app(result)
    assert len(result.captures) == 1
    skipped = result.results[1]
    assert skipped.ok and "cap" in (skipped.error or "")
    assert result.results[2].value == "Scores"  # ran despite the cap
    assert "skipped" in render_test_app(result)


def _png_size(png: bytes) -> tuple[int, int]:
    import struct

    return struct.unpack(">II", png[16:24])


def test_screenshots_in_a_grid_come_back_as_one_image(app_ws):
    """Frames sharing a grid are tiled into one captioned image, as wide
    as the viewport, which each of its frames' actions names; a plain
    screenshot beside them is its own image."""
    ws, rt = app_ws
    result = rt.test_app(
        [
            {"screenshot": True, "grid": "States", "label": "first"},
            {"read": "#title"},
            {"screenshot": True, "grid": "States", "label": "second"},
            {"screenshot": True},
        ]
    )
    assert result.ok, render_test_app(result)
    grid, plain = result.captures
    assert (grid.name, plain.name) == ("grid-states-1.png", "shot-2.png")
    assert result.results[0].value == result.results[2].value == "capture 1"
    assert result.results[3].value == "capture 2"
    # two frames: two columns of (1280 - 4) // 2 = 638px, 399px tall at
    # the viewport's 1280x800 proportions, plus a 30px caption
    assert _png_size(grid.png) == (1280, 399 + 30)
    assert _png_size(plain.png) == (1280, 800)


def test_a_grid_takes_one_slot_of_the_cap(app_ws):
    ws, rt = app_ws
    result = rt.test_app(
        [{"screenshot": True, "grid": "g"} for _ in range(3)] + [{"screenshot": True}],
        max_screenshots=1,
    )
    assert result.ok, render_test_app(result)
    assert len(result.captures) == 1  # the grid, holding three frames
    assert all(r.error is None for r in result.results[:3])
    assert "cap (1) reached" in (result.results[3].error or "")


def test_a_grid_holds_twelve_frames_and_skips_the_rest(app_ws):
    ws, rt = app_ws
    result = rt.test_app([{"screenshot": True, "grid": "g"} for _ in range(13)])
    assert result.ok, render_test_app(result)
    assert all(r.error is None for r in result.results[:12])
    assert result.results[12].ok
    assert "already holds 12 frames" in result.results[12].error
    # twelve frames tile four columns wide and three rows deep
    width, height = _png_size(result.captures[0].png)
    tile_h = round((1280 - 3 * 4) // 4 * 800 / 1280)
    assert (width, height) == (1280, 3 * (tile_h + 30) + 2 * 4)


def test_a_run_that_fails_still_returns_its_grid(app_ws):
    """The frames before a failure are what the agent wants to see."""
    ws, rt = app_ws
    result = rt.test_app(
        [
            {"screenshot": True, "grid": "before", "label": "loaded"},
            {"assert": "false"},
        ],
        assert_timeout_ms=200,
    )
    assert not result.ok
    assert result.results[0].value == "capture 1"
    (grid,) = result.captures
    assert _png_size(grid.png) == (1280, 800 + 30)


def test_a_grid_is_tiled_after_its_runs_context_closes(app_ws, monkeypatch):
    """The concurrency limit bounds open browser contexts. Tiling opens
    one of its own, so it must wait for the run's to close, or a grid
    run holds two contexts in one slot."""
    from nontainer.apps import driver_playwright

    open_at_tiling: list[int] = []
    tile = driver_playwright._tile_grid

    async def spy(browser, tiles, width, height):
        open_at_tiling.append(len(browser.contexts))
        return await tile(browser, tiles, width, height)

    monkeypatch.setattr(driver_playwright, "_tile_grid", spy)
    ws, rt = app_ws
    result = rt.test_app([{"screenshot": True, "grid": "g"}])
    assert result.ok, render_test_app(result)
    assert open_at_tiling == [0]


def test_viewport_takes_hd_and_a_size(app_ws):
    ws, rt = app_ws
    for viewport, width in (
        ("hd", "1920"),
        ("1024x768", "1024"),
        ({"width": 900, "height": 700}, "900"),
    ):
        result = rt.test_app([{"eval": "window.innerWidth"}], viewport=viewport)
        assert result.ok, render_test_app(result)
        assert result.results[0].value == width, viewport


WIDGET_HTML = """<!doctype html>
<html><body>
<select id="make">
  <option value="t">Tesla</option>
  <option value="f">Ford</option>
</select>
<input id="name" />
<div id="picked">none</div>
<script>
document.querySelector('#make').addEventListener('change', (e) => {
  document.querySelector('#picked').textContent = e.target.value;
});
for (let i = 0; i < 5; i++) {
  console.warn('cdn.tailwindcss.com should not be used in production');
}
console.log('widget booted');
</script>
</body></html>
"""


@pytest.fixture
def widget_ws(chromium_available):
    ws = Workspace(KvgitProvider.open(None, session="s2"))
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    ws.files.fs.write("/workspace/app/index.html", WIDGET_HTML.encode())
    ws.commit()
    yield ws, rt
    ws.close()


def test_select_by_value(widget_ws):
    """`type` maps to page.fill(), which errors on <select> — 4 of one
    audited session's 11 test_app failures were exactly this."""
    ws, rt = widget_ws
    result = rt.test_app(
        [
            {"select": ["#make", "f"]},
            {"read": "#picked"},
        ]
    )
    assert result.ok, render_test_app(result)
    assert result.results[1].value == "f"


def test_select_falls_back_to_visible_label(widget_ws):
    """Agents pass whichever of value/label the DOM showed them;
    matching either keeps that from being another guess-and-retry."""
    ws, rt = widget_ws
    result = rt.test_app(
        [
            {"select": ["#make", "Tesla"]},
            {"read": "#picked"},
        ]
    )
    assert result.ok, render_test_app(result)
    assert result.results[1].value == "t"  # matched by label, set by value


def test_select_reports_an_unmatched_option(widget_ws):
    ws, rt = widget_ws
    result = rt.test_app([{"select": ["#make", "Rivian"]}], action_timeout_ms=MISS_MS)
    assert not result.ok
    assert "no option matching 'Rivian'" in result.results[0].error


def test_type_on_a_select_names_the_right_action(widget_ws):
    """Playwright's own message names the problem but not the fix."""
    ws, rt = widget_ws
    result = rt.test_app([{"type": ["#make", "Ford"]}])
    assert not result.ok
    assert "{\"select\": ['#make', value]}" in result.results[0].error


def test_type_still_works_on_a_real_input(widget_ws):
    ws, rt = widget_ws
    result = rt.test_app(
        [
            {"type": ["#name", "carol"]},
            {"eval": "document.querySelector('#name').value"},
        ]
    )
    assert result.ok, render_test_app(result)
    assert "carol" in result.results[1].value


def test_repeated_console_lines_collapse_with_a_count(widget_ws):
    """39% of one session's test_app result bytes were 32 copies of the
    same CDN warning, against a model working in ~30k of context."""
    ws, rt = widget_ws
    result = rt.test_app([])
    assert result.ok, render_test_app(result)
    warnings = [ln for ln in result.console if "cdn.tailwindcss.com" in ln]
    assert len(warnings) == 1
    assert warnings[0].endswith("(x5)")
    # distinct lines are untouched, and still carry no count
    assert any(ln.endswith("widget booted") for ln in result.console)


DEBOUNCED_HTML = """<!doctype html>
<html><body>
<div id="out">stale</div>
<button id="go">go</button>
<script>
document.querySelector('#go').addEventListener('click', () => {
  setTimeout(async () => {                    // fetch STARTS after the
    const r = await fetch('api/scores');      // click-settle gap (300ms)
    const d = await r.json();
    document.querySelector('#out').textContent = 'fresh:' + d.scores.length;
  }, 400);
});
</script>
</body></html>"""


def test_read_settles_past_delayed_fetch(chromium_available):
    """A debounced/setTimeout'd fetch starts after click's settle
    returns; read's own settle must catch it instead of reading stale
    DOM (the false-green an agent can't catch)."""
    ws = Workspace(KvgitProvider.open(None, session="s-debounce"))
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.write("/workspace/app/index.html", DEBOUNCED_HTML.encode())
    ws.files.fs.write("/workspace/app/api/scores.py", HANDLER.encode())
    ws.cache["scores"] = ["alice", "bob"]
    ws.commit()
    try:
        result = rt.test_app([{"click": "#go"}, {"read": "#out"}])
        assert result.ok, render_test_app(result)
        assert result.results[1].value == "fresh:2"  # not "stale"
    finally:
        ws.close()


CHURN_HTML = """<!doctype html>
<html><body>
<div id="x">hi</div>
<script>setInterval(() => fetch('api/scores'), 120);</script>
</body></html>"""


def test_unsettled_cap_attaches_stale_note(chromium_available):
    """Network activity that never goes quiet: settle exits via the cap
    and the action carries a stale-risk note instead of silently
    passing (the run itself still passes — it's a note, not a verdict)."""
    ws = Workspace(KvgitProvider.open(None, session="s-churn"))
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.write("/workspace/app/index.html", CHURN_HTML.encode())
    ws.files.fs.write("/workspace/app/api/scores.py", HANDLER.encode())
    ws.commit()
    try:
        result = rt.test_app([{"read": "#x"}], settle_cap=1.0)
        assert result.ok, render_test_app(result)
        read = result.results[0]
        assert read.value == "hi"
        assert "did not settle" in (read.error or "")
        assert "assert" in read.error  # the note points at the robust form
        assert "did not settle" in render_test_app(result)
    finally:
        ws.close()


def test_page_error_captured(app_ws, chromium_available):
    ws = Workspace(KvgitProvider.open(None, session="s2"))
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    ws.files.fs.write(
        "/workspace/app/index.html",
        b"<html><body><script>throw new Error('kaboom')</script></body></html>",
    )
    result = rt.test_app([])
    assert not result.ok
    assert any("kaboom" in e for e in result.page_errors)
    ws.close()


def test_absolute_urls_fail_verification(chromium_available):
    """The relocatability rule, enforced structurally: fetch('/api/...')
    breaks under the synthetic prefix and the agent sees it here."""
    ws = Workspace(KvgitProvider.open(None, session="s3"))
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.write(
        "/workspace/app/api/data.py", b"def get(req):\n    return {'n': 1}\n"
    )
    ws.files.fs.write(
        "/workspace/app/index.html",
        b"""<html><body><div id="out">pending</div><script>
        fetch('/api/data')
          .then(r => r.ok ? r.json().then(d => out.textContent = 'ok')
                          : out.textContent = 'failed:' + r.status);
        </script></body></html>""",
    )
    result = rt.test_app([{"read": "#out"}])
    assert result.results[0].value == "failed:404"
    # the harness names the rejection + fix (the console-side hint
    # arrives truncated inside a JSON parse error — see the glm-5.2
    # session post-mortem)
    assert any("/api/data" in r and "relative URLs" in r for r in result.rejected)
    assert "[rejected requests]" in render_test_app(result)
    ws.close()


def test_page_errors_carry_locations(chromium_available):
    """Runtime errors keep their `at url:line:col` (the agent can open
    that line of its own file); parse errors — where the browser
    reports nothing — say so instead of a bare token message. The
    gemma blank-page loop: four full rewrites debugging errors that
    had no location."""
    ws = Workspace(KvgitProvider.open(None, session="s3c"))
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    ws.files.fs.write(
        "/workspace/app/index.html",
        b"<html><body><div id='x'>hi</div>\n"
        b"<script>\nusePreactHooks();\n</script>\n"
        b"<script>\nlet a = );\n</script>\n"
        b"</body></html>",
    )
    result = rt.test_app([{"read": "#x"}])
    runtime_err = next(e for e in result.page_errors if "usePreactHooks" in e)
    # The location names the agent's own FILE (an inline script reports
    # the document url, whose lines are index.html's) and quotes the
    # line, so the repair does not cost a call to go look it up.
    assert "index.html:3:" in runtime_err
    assert "3 | usePreactHooks();" in runtime_err
    parse_err = next(e for e in result.page_errors if "SyntaxError" in e)
    assert "bisect" in parse_err
    ws.close()


def test_blocked_script_named_in_rejections(chromium_available):
    """A non-allowlisted CDN script fails as an anonymous ERR_FAILED in
    the console — the rejection report names the URL and the allowlist."""
    ws = Workspace(KvgitProvider.open(None, session="s3b"))
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    ws.files.fs.write(
        "/workspace/app/index.html",
        b"""<html><body><div id="out">ok</div>
        <script src="https://evil.example.com/lib.js"></script>
        </body></html>""",
    )
    result = rt.test_app([{"read": "#out"}])
    assert result.results[0].value == "ok"
    note = next(r for r in result.rejected if "evil.example.com" in r)
    assert "allowlist" in note and "esm.sh" in note
    ws.close()


def test_external_hosts_denied(chromium_available):
    ws = Workspace(KvgitProvider.open(None, session="s4"))
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    ws.files.fs.write(
        "/workspace/app/index.html",
        b"""<html><body><div id="out">pending</div><script>
        fetch('https://example.com/x')
          .then(() => out.textContent = 'reached')
          .catch(() => out.textContent = 'denied');
        </script></body></html>""",
    )
    result = rt.test_app([{"read": "#out"}])
    assert result.results[0].value == "denied"
    ws.close()


def test_viewport_preset(app_ws):
    ws, rt = app_ws
    result = rt.test_app([{"eval": "window.innerWidth"}], viewport="mobile")
    assert result.ok
    assert result.results[0].value == "390"


# -- action DSL (pure; no browser needed) --------------------------------------


def test_coerce_viewport_accepts_presets_sizes_and_objects():
    from nontainer.apps.testapp import coerce_viewport

    assert coerce_viewport("desktop") == {"width": 1280, "height": 800}
    assert coerce_viewport("HD") == {"width": 1920, "height": 1080}
    assert coerce_viewport(None) == {"width": 1280, "height": 800}
    assert coerce_viewport("1920x1080") == {"width": 1920, "height": 1080}
    assert coerce_viewport("1024 × 768") == {"width": 1024, "height": 768}
    assert coerce_viewport({"width": 900, "height": 700}) == {
        "width": 900,
        "height": 700,
    }
    # models send an object as a JSON string
    assert coerce_viewport('{"width": 1920, "height": 1080}') == {
        "width": 1920,
        "height": 1080,
    }


@pytest.mark.parametrize(
    "bad, says",
    [
        ("widescreen", "viewport must be one of"),
        ("100x100", "out of range"),
        ("9000x1080", "out of range"),
        ({"width": "wide", "height": 800}, "viewport must be one of"),
        ({"widht": 1920, "height": 1080}, "missing width"),
        ({"width": 1920}, "missing height"),
        ([1920, 1080], "got list"),
        ("{not json", "viewport must be one of"),
    ],
)
def test_coerce_viewport_refuses_what_it_cannot_honour(bad, says):
    """An unknown preset used to run silently at the desktop size, which
    tests a page at a size nobody asked for and reports it as passing."""
    from nontainer.apps.testapp import coerce_viewport

    with pytest.raises(ValueError, match=says):
        coerce_viewport(bad)


def test_coerce_actions_handles_model_sloppiness():
    from nontainer.apps.testapp import coerce_actions

    assert coerce_actions('[{"click": "#a"}]') == [{"click": "#a"}]
    assert coerce_actions({"screenshot": True}) == [{"screenshot": True}]
    assert coerce_actions(None) == []
    with pytest.raises(ValueError, match="list of objects"):
        coerce_actions([1, 2])
    with pytest.raises(ValueError, match="JSON"):
        coerce_actions("{not json")


# -- adapter exposure: test_app as a tool with image content -------------------


def test_agno_test_app_tool_returns_images(app_ws):
    pytest.importorskip("agno")
    from nontainer.adapters.agno import WorkspaceTools

    ws, rt = app_ws
    tk = WorkspaceTools(ws, apps=rt)
    assert "test_app" in tk.functions

    out = tk.functions["test_app"].entrypoint(
        actions=[{"read": "#title"}, {"screenshot": True}]
    )
    assert "PASS" in out.content
    assert out.images and out.images[0].content[:8] == b"\x89PNG\r\n\x1a\n"
    assert not ws.files.fs.exists("/workspace/app/screenshots")


def test_the_toolset_returns_the_captures_as_images_in_order(app_ws):
    """The text numbers the captures and the images come in the same
    order, whatever the model's vision: a host shows them either way."""
    from nontainer.adapters.tools import Toolset

    ws, rt = app_ws
    for vision in (True, False):
        out = Toolset(ws, apps=rt, vision=vision).test_app(
            [{"screenshot": True}, {"read": "#title"}, {"screenshot": True}],
            log="true",
        )
        assert not out.is_error, out.text
        assert [i.format for i in out.images] == ["png", "png"]
        assert all(i.data.startswith(b"\x89PNG") for i in out.images)
        assert "captures: capture 1 to capture 2" in out.text
        assert "[run log]" in out.text


def test_agno_vision_false_keeps_the_captures_from_the_model(app_ws):
    """A text-only model must not receive image media (providers 400
    the NEXT call: 'no endpoints support image input' — the glm-5.2
    lesson). vision=False drops the attachment and the view_image tool;
    the text still says what was captured."""
    pytest.importorskip("agno")
    from nontainer.adapters.agno import WorkspaceTools

    ws, rt = app_ws
    tk = WorkspaceTools(ws, apps=rt, vision=False)
    assert "view_image" not in tk.functions

    out = tk.functions["test_app"].entrypoint(actions=[{"screenshot": True}])
    assert "PASS" in out.content
    assert not out.images
    assert "captures: capture 1 (one image)" in out.content
    assert "the image in the next message" not in out.content


def test_agno_test_app_tool_sizes_the_viewport_and_refuses_a_bad_one(app_ws):
    pytest.importorskip("agno")
    from nontainer.adapters.agno import WorkspaceTools

    ws, rt = app_ws
    run = WorkspaceTools(ws, apps=rt).functions["test_app"].entrypoint
    out = run(
        actions=[{"eval": "window.innerWidth"}],
        viewport='{"width": 1920, "height": 1080}',
    )
    assert "PASS" in out.content and "1920" in out.content
    out = run(actions=[{"eval": "window.innerWidth"}], viewport="widescreen")
    assert out.content.startswith("test_app failed: viewport must be one of")


def test_agno_test_app_tool_returns_a_grid_as_one_image(app_ws):
    pytest.importorskip("agno")
    from nontainer.adapters.agno import WorkspaceTools

    ws, rt = app_ws
    out = (
        WorkspaceTools(ws, apps=rt)
        .functions["test_app"]
        .entrypoint(
            actions=[
                {"screenshot": True, "grid": "g", "label": str(n)} for n in range(4)
            ]
        )
    )
    assert "PASS" in out.content
    assert len(out.images) == 1


@pytest.mark.asyncio
async def test_mcp_test_app_tool_returns_image_content(app_ws):
    pytest.importorskip("mcp")
    from nontainer.adapters.mcp import build_server

    ws, rt = app_ws
    server = build_server(ws, apps=rt)
    tools = {t.name for t in await server.list_tools()}
    assert "test_app" in tools

    result = await server.call_tool("test_app", {"actions": [{"screenshot": True}]})
    contents = result.content
    types = {type(c).__name__ for c in contents}
    assert "ImageContent" in types
    assert any("PASS" in getattr(c, "text", "") for c in contents)


# -- the served CSP, enforced during verification -----------------------------
#
# Interception reproduces a CSP's ORIGIN rules. A CSP also governs
# BEHAVIOUR -- eval, new Function, blob workers, blob module scripts --
# and none of that involves a request to intercept. Those used to pass
# here and fail only once published, silently: a refused script does not
# throw, so a page-level try/catch sees nothing either.


def _csp_ws(session, body: bytes, **cfg):
    from nontainer.apps import AppsConfig

    ws = Workspace(KvgitProvider.open(None, session=session))
    rt = enable_apps(ws, AppsConfig(**cfg))
    ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    ws.files.fs.write("/workspace/app/index.html", body)
    ws.commit()
    return ws, rt


BLOB_SCRIPT = b"""<html><body><div id="out">init</div>
<script>
  const blob = new Blob(["document.getElementById('out').textContent='ran'"],
                        {type: 'text/javascript'});
  const s = document.createElement('script');
  s.src = URL.createObjectURL(blob);
  document.head.appendChild(s);
</script></body></html>"""


def test_a_blob_script_is_refused_and_named(chromium_available):
    """The failure this change exists to surface. `Babel.transformScriptTags`
    -- the obvious JSX entry point -- compiles to a blob, which serves
    fine and is refused once published."""
    ws, rt = _csp_ws("csp1", BLOB_SCRIPT)
    try:
        result = rt.test_app([{"read": "#out"}])
        assert result.results[0].value == "init"  # it did NOT run
        note = next((r for r in result.rejected if "blob:" in r), None)
        assert note, result.rejected
        assert "Content-Security-Policy" in note
        assert "only after publishing" in note  # says WHY it matters
    finally:
        ws.close()


def test_disabling_the_csp_lets_it_through(chromium_available):
    """csp="" is the opt-out, and it must really opt out -- otherwise an
    embedder serving without a policy verifies under one."""
    ws, rt = _csp_ws("csp2", BLOB_SCRIPT, csp="")
    try:
        result = rt.test_app([{"read": "#out"}])
        assert result.results[0].value == "ran"
        assert not any("Content-Security-Policy" in r for r in result.rejected)
    finally:
        ws.close()


def test_an_inline_module_script_still_runs(chromium_available):
    """The recipe the JSX loader depends on: inject the compiled source
    INLINE rather than as a blob. 'unsafe-inline' covers it, so this is
    the shape that survives publishing."""
    body = b"""<html><body><div id="out">init</div>
<script>
  const s = document.createElement('script');
  s.type = 'module';
  s.textContent = "document.getElementById('out').textContent='ran'";
  document.head.appendChild(s);
</script></body></html>"""
    ws, rt = _csp_ws("csp3", body)
    try:
        result = rt.test_app([{"read": "#out"}])
        assert result.results[0].value == "ran"
        assert not any("Content-Security-Policy" in r for r in result.rejected)
    finally:
        ws.close()


def test_a_disallowed_host_keeps_the_allowlist_message(chromium_available):
    """The CSP refuses an external script before interception can, so
    the harness's better-worded message has to come from the violation
    path too -- otherwise enforcing the policy DOWNGRADES a diagnostic."""
    body = b"""<html><body><div id="out">init</div>
<script src="https://evil.example.com/lib.js"></script></body></html>"""
    ws, rt = _csp_ws("csp4", body)
    try:
        result = rt.test_app([{"read": "#out"}])
        note = next(r for r in result.rejected if "evil.example.com" in r)
        assert "allowlist" in note and "esm.sh" in note
    finally:
        ws.close()


HEADER_PROBE_PAGE = b"""<html><body><div id="out">init</div>
<script>
  fetch('api/page').then(r => {
    document.getElementById('out').textContent = JSON.stringify({
      csp: r.headers.get('content-security-policy'),
      acao: r.headers.get('access-control-allow-origin'),
      custom: r.headers.get('x-custom'),
      cookie: document.cookie,
    });
  });
</script></body></html>"""

HEADER_PROBE_HANDLER = """
def get(req):
    return Response(
        body="<html><body>frame</body></html>",
        headers={
            "Content-Type": "text/html",
            "Content-Security-Policy": "default-src *",
            "Set-Cookie": "sid=abc; Path=/",
            "Access-Control-Allow-Origin": "*",
            "X-Custom": "1",
        },
    )
"""


def test_verification_serves_the_configured_headers(chromium_available):
    """test_app fulfills what the router would serve, so a handler's
    own headers get the same treatment: the configured policy replaces
    an app-set Content-Security-Policy, Set-Cookie and
    Access-Control-Allow-Origin never reach the browser, and an x-*
    custom header does. Filtering only at serve time would let an app
    verify green against a header it will never be served."""
    import json as _json

    policy = "default-src 'self'; script-src 'self' 'unsafe-inline'"
    ws, rt = _csp_ws("csp-headers", HEADER_PROBE_PAGE, csp=policy)
    try:
        ws.files.fs.write("/workspace/app/api/page.py", HEADER_PROBE_HANDLER.encode())
        ws.commit()
        result = rt.test_app(
            [
                {"assert": "document.getElementById('out').textContent !== 'init'"},
                {"read": "#out"},
            ]
        )
        seen = _json.loads(result.results[1].value)
        assert seen["csp"] == policy  # not the app's "default-src *"
        assert seen["acao"] is None
        assert seen["custom"] == "1"
        assert seen["cookie"] == ""  # Set-Cookie was dropped, not planted
    finally:
        ws.close()


def test_a_blocked_script_fails_the_run(chromium_available):
    """Making the violation VISIBLE is not enough: `ok` has to move too,
    or render_test_app still prints PASS over an app whose code never
    ran -- the false green this change exists to remove, one layer up."""
    ws, rt = _csp_ws("csp5", BLOB_SCRIPT)
    try:
        result = rt.test_app([{"read": "#out"}])
        assert result.results[0].ok  # the action itself succeeded ...
        assert not result.ok  # ... but the run did not
        assert "FAIL" in render_test_app(result)
    finally:
        ws.close()


def test_a_blocked_image_is_a_warning_not_a_failure(chromium_available):
    """A refused image is a blemish on a page that otherwise works.
    Failing the run for it would train agents to ignore red."""
    body = b"""<html><body><div id="out">ok</div>
<img src="http://insecure.example.com/x.png" />
</body></html>"""
    ws, rt = _csp_ws("csp6", body, csp="default-src 'self'; img-src 'self'")
    try:
        result = rt.test_app([{"read": "#out"}])
        assert result.ok
        note = next((r for r in result.rejected if "insecure.example" in r), None)
        if note:  # the img may be refused by interception first
            assert "eval" not in note  # script advice on an image is wrong advice
    finally:
        ws.close()


def test_a_custom_policy_extends_the_intercepted_origins(chromium_available):
    """A host the SERVED policy allows must not be aborted here: that is
    the same divergence pointed the other way (a false red), and this
    PR is what made a custom policy possible."""
    from nontainer.apps.csp import csp_script_origins

    csp = "default-src 'self'; script-src 'self' 'unsafe-inline' https://esm.corp.internal"
    assert csp_script_origins(csp) == ("esm.corp.internal",)
    # keywords, scheme-only sources and wildcards are deliberately skipped
    assert csp_script_origins("script-src 'self' https: *.evil.com") == ()
    # the derived policy yields exactly the declared hosts, so the
    # default path is unchanged
    from nontainer.apps import DEFAULT_SCRIPT_HOSTS
    from nontainer.apps.serve import build_csp

    assert csp_script_origins(build_csp(DEFAULT_SCRIPT_HOSTS)) == DEFAULT_SCRIPT_HOSTS


def test_a_host_added_by_csp_extend_is_intercepted_too():
    """script_hosts stays the declaration for script HOSTS -- it also
    drives interception, curl's message and the agent notes -- but a
    host appended to script-src through csp_extend still reaches the
    interception allowlist, because test_app reads the RESOLVED policy
    rather than the tuple. Otherwise the served policy would allow a
    host verification aborts: a false red."""
    from nontainer.apps import AppsConfig
    from nontainer.apps.csp import csp_script_origins
    from nontainer.apps.serve import resolve_csp

    cfg = AppsConfig(csp_extend={"script-src": ("https://esm.corp.internal",)})
    origins = csp_script_origins(resolve_csp(cfg))
    assert "esm.corp.internal" in origins
    assert set(cfg.script_hosts) <= set(origins)  # the declared hosts remain


def test_script_origins_keep_an_explicit_port():
    """`scripts.internal:8443` is the origin the browser connects to,
    and it is what a request's netloc is compared against — dropping
    the port would abort a script the served policy allows. Sources
    that name no host at all are still skipped."""
    from nontainer.apps.csp import csp_script_origins

    csp = "script-src 'self' https://scripts.internal:8443 https: data: *.cdn.example"
    assert csp_script_origins(csp) == ("scripts.internal:8443",)
    assert csp_script_origins("script-src 'self' blob: data: https:") == ()


def _permits(resource_type, url, **cfg):
    """Would the policy this config resolves to allow that request?"""
    from nontainer.apps import AppsConfig
    from nontainer.apps.csp import csp_permits
    from nontainer.apps.serve import resolve_csp

    return csp_permits(resolve_csp(AppsConfig(**cfg)), resource_type, url)


def test_interception_honours_a_widened_directive():
    """The documented csp_extend case: an intranet API the browser is
    the only path to. Served under the extended policy and aborted by
    interception would be a false red — and only for the directive that
    was actually widened."""
    extend = {"csp_extend": {"connect-src": ("http://api.internal",)}}
    assert _permits("fetch", "http://api.internal/x", **extend)
    assert _permits("xhr", "http://api.internal/x", **extend)
    assert not _permits("image", "http://api.internal/x", **extend)  # img-src didn't
    assert not _permits("fetch", "http://other.internal/x", **extend)
    assert not _permits("fetch", "http://api.internal/x")  # nor without the extension


def test_interception_honours_wildcards_and_ports():
    """Source matching is the browser's, not a substring test: `*.` is
    subdomains only, and a port named in the source is part of the
    origin."""
    star = {"csp_extend": {"connect-src": ("http://*.tiles.internal",)}}
    assert _permits("fetch", "http://a.tiles.internal/z", **star)
    assert not _permits("fetch", "http://tiles.internal/z", **star)

    # http, because the derived connect-src already allows every https
    # host by scheme — a port test on https would prove nothing.
    port = {"csp_extend": {"connect-src": ("http://scripts.internal:8443",)}}
    assert _permits("fetch", "http://scripts.internal:8443/z", **port)
    assert not _permits("fetch", "http://scripts.internal:9000/z", **port)


def test_interception_honours_frame_src():
    """A sub-frame's request has resource type "document" and used to be
    aborted outright, so frame-src was unverifiable."""
    frame = {"csp_extend": {"frame-src": ("https://maps.internal",)}}
    assert _permits("document", "https://maps.internal/embed", **frame)
    assert not _permits("document", "https://maps.internal/embed")


def test_a_disabled_policy_permits_nothing_by_itself():
    """csp="" is no header at all, so there is no policy to read an
    allowance out of — the caller's own https rule decides, exactly as
    it did before."""
    from nontainer.apps.csp import csp_permits

    assert not csp_permits("", "fetch", "http://x.internal/y")
    # keywords and non-network sources never match a network request
    assert not csp_permits("connect-src 'self' data: blob:", "fetch", "http://x/y")
    assert csp_permits("connect-src https:", "fetch", "https://x/y")
    assert csp_permits("default-src *", "media", "http://x/y")  # via default-src


INTRANET_FETCH = b"""<html><body><div id="out">init</div>
<script>
  fetch('http://api.internal/x')
    .catch(() => {})
    .finally(() => { document.getElementById('out').textContent = 'done'; });
</script></body></html>"""


def test_a_widened_connect_src_is_not_aborted(chromium_available):
    """End to end for the intranet case: the request must reach the
    network, where it fails on DNS like any unreachable host. What
    matters is that interception did not abort it -- an abort would be
    a rejection note about a request the published app makes fine."""
    ws, rt = _csp_ws(
        "csp-intranet-on",
        INTRANET_FETCH,
        csp_extend={"connect-src": ("http://api.internal",)},
    )
    try:
        result = rt.test_app(
            [
                {"assert": "document.getElementById('out').textContent === 'done'"},
                {"read": "#out"},
            ]
        )
        assert result.results[1].value == "done"
        assert not any("api.internal" in r for r in result.rejected), result.rejected
    finally:
        ws.close()


def test_an_unwidened_connect_src_is_still_aborted(chromium_available):
    """Without the extension the request is refused, and the note names
    the directive that would have to allow it rather than the app. The
    browser gets there first here -- it enforces the real header, so the
    fetch never becomes a request to intercept -- which is exactly the
    behaviour widening the directive has to restore."""
    ws, rt = _csp_ws("csp-intranet-off", INTRANET_FETCH)
    try:
        result = rt.test_app([{"wait": 400}, {"read": "#out"}])
        note = next((r for r in result.rejected if "api.internal" in r), None)
        assert note and "connect-src" in note, result.rejected
    finally:
        ws.close()


BLOB_IMAGE = b"""<html><body><div id="out">init</div>
<script>
  const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"></svg>';
  const url = URL.createObjectURL(new Blob([svg], {type: 'image/svg+xml'}));
  const img = new Image();
  img.onload = () => { document.getElementById('out').textContent = 'loaded'; };
  img.onerror = () => { document.getElementById('out').textContent = 'failed'; };
  img.src = url;
  document.body.appendChild(img);
</script></body></html>"""


def test_a_blob_image_loads_under_the_default_policy(chromium_available):
    """plotly rasterizes a chart by drawing a Blob-backed <img> onto a
    canvas -- how the modebar's "download as png" and Plotly.toImage()
    work. With no blob: on img-src they failed only once published, and
    only as a warning here, so apps shipped broken."""
    ws, rt = _csp_ws("csp-blob-img", BLOB_IMAGE)
    try:
        result = rt.test_app(
            [
                {"assert": "document.getElementById('out').textContent !== 'init'"},
                {"read": "#out"},
            ]
        )
        assert result.results[1].value == "loaded"
        assert not any("blob:" in r for r in result.rejected)
    finally:
        ws.close()


def test_a_blob_image_is_refused_when_the_policy_omits_it(chromium_available):
    """The other half: the allowance is the DEFAULT policy's, not the
    browser's. An embedder who declares a stricter csp still gets a
    refusal -- and it stays a warning, since a refused image is a
    blemish on a page that otherwise works."""
    # 'unsafe-inline' is kept so the page's own script still builds the
    # blob: without it the refusal under test never gets a chance to
    # happen, and the run would only prove the script was blocked.
    strict = "default-src 'self'; script-src 'self' 'unsafe-inline'; img-src 'self'"
    ws, rt = _csp_ws("csp-blob-img-off", BLOB_IMAGE, csp=strict)
    try:
        result = rt.test_app([{"wait": 400}, {"read": "#out"}])
        assert result.results[1].value != "loaded"  # the img never decoded
        # Chromium reports the blocked URI of a blob as bare "blob".
        note = next((r for r in result.rejected if "img-src" in r), None)
        assert note and note.startswith("blob"), result.rejected
        assert result.ok  # a refused image does not fail the run
    finally:
        ws.close()


def test_an_assert_still_retries_under_the_enforced_csp(chromium_available):
    """The regression 0.3.5 shipped. page.wait_for_function installs its
    poller INTO the page, which needs 'unsafe-eval' -- blocked by the
    policy this harness now sends. Every retry died, so an app that
    merely settles asynchronously (i.e. anything that fetches) failed
    verification, and the failing assert also emitted a CSP rejection
    blaming the app for the harness's own instrumentation."""
    body = b"""<html><body><div id="x">no</div>
<script>setTimeout(() => { document.getElementById('x').textContent = 'yes'; }, 400);</script>
</body></html>"""
    ws, rt = _csp_ws("csp7", body)
    try:
        result = rt.test_app(
            [{"assert": "document.getElementById('x').textContent === 'yes'"}]
        )
        assert result.ok, result  # the app is correct
        assert not result.rejected  # and was not blamed for the harness
    finally:
        ws.close()


def test_a_failing_assert_does_not_blame_the_app_for_csp(chromium_available):
    ws, rt = _csp_ws("csp8", b"<html><body><div id='x'>hi</div></body></html>")
    try:
        result = rt.test_app([{"assert": "1 === 2"}], assert_timeout_ms=MISS_MS)
        assert not result.ok
        assert result.results[0].error == "assertion is falsy"
        assert not result.rejected
    finally:
        ws.close()


def test_an_assert_retries_an_expression_that_throws(chromium_available):
    """A predicate reaching into a node the app has not rendered yet
    throws on the first pass and succeeds on the third -- the ordinary
    shape of asserting against an app that fetches."""
    body = b"""<html><body><div id="host"></div>
<script>setTimeout(() => {
  document.getElementById('host').innerHTML = '<span id="late">ready</span>';
}, 300);</script></body></html>"""
    ws, rt = _csp_ws("csp9", body)
    try:
        result = rt.test_app(
            [{"assert": "document.querySelector('#late').textContent === 'ready'"}]
        )
        assert result.ok, result
    finally:
        ws.close()


def test_an_assert_returning_a_dead_promise_times_out(chromium_available):
    """page.evaluate AWAITS a promise the expression returns, so a poll
    loop that only checks the clock between evaluations would hang here
    with no output. The deadline has to bound each evaluation."""
    import time

    ws, rt = _csp_ws("csp10", b"<html><body><div id='x'>hi</div></body></html>")
    try:
        started = time.monotonic()
        result = rt.test_app(
            [{"assert": "new Promise(() => {})"}], assert_timeout_ms=600
        )
        elapsed = time.monotonic() - started
        assert not result.ok
        assert elapsed < 20, f"took {elapsed:.1f}s -- did it hang?"
        assert "never resolved" in result.results[0].error
    finally:
        ws.close()


def test_a_slow_promise_that_resolves_in_time_still_passes(chromium_available):
    """The bound must not turn every promise-returning assert red."""
    ws, rt = _csp_ws("csp11", b"<html><body><div id='x'>hi</div></body></html>")
    try:
        result = rt.test_app(
            [{"assert": "new Promise(r => setTimeout(() => r(true), 200))"}],
            assert_timeout_ms=3_000,
        )
        assert result.ok, result
    finally:
        ws.close()


# -- reliability + ergonomics audit -------------------------------------------


def test_an_absolute_url_fails_the_run(chromium_available):
    """apps.md promises relocatability violations "fail during
    verification, not at delivery". They warned. And the 404 carries a
    JSON body, so an app calling .json() without checking .ok renders as
    if fine -- PASS on an app that 404s in production."""
    body = b"""<html><body><div id="s">idle</div>
<script>fetch('/api/data').then(r => r.json())
  .then(() => document.getElementById('s').textContent = 'got');</script>
</body></html>"""
    ws, rt = _csp_ws("audit1", body)
    try:
        result = rt.test_app([{"read": "#s"}])
        assert result.results[0].value == "got"  # the app looked fine ...
        assert not result.ok  # ... and the run does not
        assert any("absolute path" in r for r in result.rejected)
    finally:
        ws.close()


DELAYED = b"""<html><body><div id="n">0</div>
<script>setTimeout(() => { document.getElementById('n').textContent = '42'; }, 350);</script>
</body></html>"""


def test_eval_settles_like_read(chromium_available):
    """`eval` is where agents ask what `read` cannot express, so stale
    answers there are worse, not better. It used to return '0' on this
    page while `read` returned 42."""
    ws, rt = _csp_ws("audit2", DELAYED)
    try:
        result = rt.test_app([{"eval": "document.getElementById('n').textContent"}])
        assert result.results[0].value == "'42'"
    finally:
        ws.close()


def test_a_failed_action_captures_the_page(chromium_available):
    """The run stops at a failure, so a trailing screenshot action never
    happens -- the agent re-runs the whole test just to look."""
    ws, rt = _csp_ws("audit3", b"<html><body><div id='x'>hi</div></body></html>")
    try:
        result = rt.test_app(
            [{"click": "#nope"}, {"screenshot": True}], action_timeout_ms=MISS_MS
        )
        assert not result.ok
        assert result.captures, "no screenshot at the moment of failure"
        assert "page at failure: capture 1" in result.results[0].error
    finally:
        ws.close()


def test_a_selector_miss_names_what_is_present(chromium_available):
    """Playwright says only what it waited for, so an agent re-guesses
    blind. Everywhere else this module names the door."""
    body = b"""<html><body><div id="title">Runs</div>
<button id="refresh">go</button>
<table><tr data-key="42"><td>x</td></tr></table></body></html>"""
    ws, rt = _csp_ws("audit4", body)
    try:
        result = rt.test_app([{"click": "#reefresh"}], action_timeout_ms=MISS_MS)
        error = result.results[0].error
        assert "#refresh" in error and "#title" in error
        assert '[data-key="42"]' in error
    finally:
        ws.close()


def test_goto_navigates_within_the_app(chromium_available):
    """A multi-page app could only ever be verified at its entry."""
    ws, rt = _csp_ws("audit5", b"<html><body><h1 id='home'>Home</h1></body></html>")
    try:
        ws.files.fs.write(
            "/workspace/app/about.html",
            b"<html><body><h1 id='ab'>About</h1></body></html>",
        )
        ws.commit()
        result = rt.test_app(
            [
                {"goto": "about.html"},
                {"read": "#ab"},
                {"goto": "index.html"},
                {"read": "#home"},
            ]
        )
        assert result.ok, render_test_app(result)
        assert result.results[1].value == "About"
        assert result.results[3].value == "Home"
    finally:
        ws.close()


def test_an_early_error_is_not_buried_by_a_chatty_tail():
    """Pure function: console noise is exactly what a page with a
    problem produces, so a plain tail drops the line that explains it."""
    from nontainer.apps.testapp import _console_excerpt

    console = ("[error] boom", *(f"[log] noise {i}" for i in range(14)))
    excerpt = _console_excerpt(console)
    assert "[error] boom" in excerpt
    assert excerpt[-1] == "[log] noise 13"  # the tail is still the tail
    assert any("more lines" in line for line in excerpt)  # and says what it cut

    short = ("[log] a", "[log] b")
    assert _console_excerpt(short) == list(short)  # nothing to elide


def test_goto_a_missing_page_fails(chromium_available):
    """page.goto RESOLVES on 4xx/5xx -- it only raises for transport
    failures -- so a navigation to a missing page was a passing action
    on a 404 document. The exact failure this PR is about, in the action
    it added."""
    ws, rt = _csp_ws("audit7", b"<html><body><h1 id='home'>Home</h1></body></html>")
    try:
        result = rt.test_app([{"goto": "nope.html"}])
        assert not result.ok
        assert "HTTP 404" in result.results[0].error
    finally:
        ws.close()


def test_a_failed_screenshot_is_not_reported_as_a_cap_skip(chromium_available):
    """`None` from _capture means the CAP, a benign skip. A genuine
    failure raises -- collapsing the two let a requested screenshot fail
    and be reported ok=True with "cap reached"."""
    ws, rt = _csp_ws("audit8", b"<html><body><div id='x'>hi</div></body></html>")
    try:
        # the cap path stays a soft skip, and later actions still run
        result = rt.test_app(
            [{"screenshot": True}, {"screenshot": True}, {"read": "#x"}],
            max_screenshots=1,
        )
        assert result.ok, render_test_app(result)
        assert "cap" in (result.results[1].error or "")
        assert result.results[2].value == "hi"
    finally:
        ws.close()


def test_the_elision_count_describes_what_was_cut():
    """A diagnostic that overstates its own elision is one an agent
    cannot reason from: promoted lines are ON SCREEN, so they are not
    omitted."""
    from nontainer.apps.testapp import _console_excerpt

    console = tuple(f"[error] e{i}" for i in range(5)) + tuple(
        f"[log] n{i}" for i in range(15)
    )
    excerpt = _console_excerpt(console)
    shown = [line for line in excerpt if "more lines" not in line]
    claimed = next(line for line in excerpt if "more lines" in line)
    assert f"{len(console) - len(shown)} more lines" in claimed


def test_a_run_that_starts_with_goto_opens_that_page(chromium_available):
    """A run starting with a goto opens that page instead of loading the
    index to leave it. A delegate testing its piece in a tree with no
    index yet got an unexplained 404 in every report."""
    ws = Workspace(KvgitProvider.open(None, session="start"))
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    ws.files.fs.write(
        "/workspace/app/check.html",
        b"<!doctype html><p id=n>0</p><script>"
        b"document.getElementById('n').textContent = String(Number(sessionStorage.n||0)+1);"
        b"sessionStorage.n = document.getElementById('n').textContent;</script>",
    )
    ws.commit()
    try:
        result = rt.test_app(
            [
                {"goto": "check.html"},
                {"assert": "document.getElementById('n').textContent === '1'"},
            ]
        )
        assert result.ok, render_test_app(result)  # loaded once, not twice
        assert result.failed_requests == ()  # no index.html 404
        assert result.results[0].value == "check.html"
    finally:
        ws.close()


def test_a_failed_request_is_named_in_the_report(chromium_available):
    """The browser's console says "Failed to load resource: 404" and no
    more; the report says which."""
    ws = Workspace(KvgitProvider.open(None, session="fail"))
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    ws.files.fs.write(
        "/workspace/app/index.html",
        b'<!doctype html><p id=x>hi</p><script src="missing.js"></script>'
        b'<img src="nope.png"><img src="nope.png">',
    )
    ws.commit()
    try:
        result = rt.test_app(
            [{"assert": "document.getElementById('x').textContent === 'hi'"}]
        )
        assert "GET missing.js -> 404" in result.failed_requests
        assert any(r.startswith("GET nope.png -> 404") for r in result.failed_requests)
        # the browser fetches the two in either order
        rendered = render_test_app(result)
        section = rendered.split("[failed requests]\n", 1)[1]
        assert "GET missing.js -> 404" in section.splitlines()[:2]
    finally:
        ws.close()


KEYS_PAGE = b"""<!doctype html><html><body>
<p id="log"></p><input id="field">
<script>
const log = [];
let held = 0, down = 0;
window.addEventListener('keydown', e => {
  if (!e.repeat) { log.push(e.key); down = performance.now(); }
  document.getElementById('log').textContent = log.join(',');
});
window.addEventListener('keyup', e => { held = performance.now() - down; window.held = held; });
document.getElementById('field').addEventListener('keydown', e => { window.fieldKey = e.key; });
</script></body></html>"""


def test_press_sends_real_keys_a_window_listener_hears(chromium_available):
    """A game listening on window never heard a KeyboardEvent an agent
    dispatched on document from eval, and delegate after delegate
    rediscovered that. press goes through the browser's keyboard."""
    ws = Workspace(KvgitProvider.open(None, session="keys"))
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    ws.files.fs.write("/workspace/app/index.html", KEYS_PAGE)
    ws.commit()
    try:
        result = rt.test_app(
            [
                {"press": "ArrowLeft"},
                {"press": [" ", "Enter"]},
                {
                    "assert": "document.getElementById('log').textContent === 'ArrowLeft, ,Enter'"
                },
                {"press": "ArrowRight", "hold": 300},
                {"assert": "window.held >= 250"},
                {"press": "a", "on": "#field"},
                {"assert": "window.fieldKey === 'a'"},
            ]
        )
        assert result.ok, render_test_app(result)
        assert result.results[1].value == "  Enter"  # what was pressed
    finally:
        ws.close()


def test_press_refuses_what_is_not_a_key(chromium_available):
    ws = Workspace(KvgitProvider.open(None, session="keys2"))
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    ws.files.fs.write("/workspace/app/index.html", KEYS_PAGE)
    ws.commit()
    try:
        result = rt.test_app([{"press": []}])
        assert not result.ok
        assert "press takes a key" in result.results[0].error
        result = rt.test_app([{"press": "a", "hold": -5}])
        assert not result.ok and "hold is milliseconds" in result.results[0].error
    finally:
        ws.close()


def test_a_run_opened_at_a_busy_goto_page_keeps_its_stale_note(chromium_available):
    """Opening at a leading goto's page settles it once; a page that never
    goes quiet gets the stale-risk note on that goto, as an ordinary goto
    would have."""
    ws = Workspace(KvgitProvider.open(None, session="s-churn-goto"))
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.write("/workspace/app/churn.html", CHURN_HTML.encode())
    ws.files.fs.write("/workspace/app/api/scores.py", HANDLER.encode())
    ws.commit()
    try:
        result = rt.test_app([{"goto": "churn.html"}], settle_cap=1.0)
        assert result.ok, render_test_app(result)
        assert "did not settle" in (result.results[0].error or "")
    finally:
        ws.close()


def _playwright_driver_pids():
    """This process's Playwright driver (the Node ``run-driver`` child)."""
    import os
    import subprocess

    out = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid=,command="],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    pids = []
    for line in out.splitlines():
        pid, ppid, command = (line.split(None, 2) + ["", "", ""])[:3]
        if ppid == str(os.getpid()) and "run-driver" in command:
            pids.append(int(pid))
    return pids


@pytest.mark.skipif(
    not hasattr(signal, "SIGSTOP"),
    reason="stalls the Playwright driver with SIGSTOP",
)
def test_a_stalled_driver_does_not_pass_a_busy_page_as_settled(
    chromium_available,
):
    """The network events settle counts reach it through the Playwright
    driver. A driver starved of CPU answers settle's expired poll before it
    forwards the events queued behind that poll, so out-of-date counters
    read as quiet. On a page that never goes quiet, every action keeps its
    stale-risk note while the driver keeps stalling."""
    import os
    import threading
    import time

    from nontainer.apps.contract import WireResponse
    from nontainer.apps.driver import DriveSpec
    from nontainer.apps.driver_playwright import PlaywrightDriver

    answered = threading.Event()

    def serve(method, url, body, headers):
        if url.startswith("/api/"):
            answered.set()
            return WireResponse(200, b"{}", "application/json")
        return WireResponse(200, CHURN_HTML.encode(), "text/html")

    base = "https://t.test/apps/t-test/"
    driver = PlaywrightDriver()
    # The shared browser starts with the first run: its driver must exist
    # before it can be stalled.
    driver.run(DriveSpec(serve, base, ({"read": "#x"},), settle_cap_ms=0))
    pids = _playwright_driver_pids()
    if not pids:
        pytest.skip("no Playwright driver process to stall")

    done = threading.Event()

    def stall():
        # Each stall starts 70 ms after a request was answered, once it has
        # finished and before the page's next one (every 120 ms), so
        # nothing is in flight as the driver stops. It lasts 450 ms, longer
        # than settle's 300 ms quiet gap, so the counters, seen without
        # the events queued during the stall, look quiet when it ends.
        try:
            while not done.wait(0.15):
                answered.clear()
                if not answered.wait(1.0):
                    continue
                time.sleep(0.07)
                for pid in pids:
                    os.kill(pid, signal.SIGSTOP)
                time.sleep(0.45)
                for pid in pids:
                    os.kill(pid, signal.SIGCONT)
        finally:
            for pid in pids:
                os.kill(pid, signal.SIGCONT)

    staller = threading.Thread(target=stall, daemon=True)
    staller.start()
    try:
        report = driver.run(
            DriveSpec(serve, base, ({"click": "#x"},) * 3, settle_cap_ms=1000)
        )
    finally:
        done.set()
        staller.join()
    notes = [action.error or "" for action in report.actions]
    assert len(notes) == 3 and all("did not settle" in n for n in notes), notes


BUSY_AFTER_LOAD = b"""<!doctype html><html><body><p id="x">hi</p>
<script>addEventListener('load', () => setTimeout(() => {
  const t = Date.now(); while (Date.now() - t < 2000) {}
}, 0));</script></body></html>"""


def test_a_page_too_busy_to_answer_settle_keeps_a_stale_note(chromium_available):
    """Settle confirms quiet with a round trip to the page. A page whose
    script holds its main thread past the cap cannot answer, so nothing
    it does meanwhile is vouched for: the action keeps a stale-risk note
    that says why, and its read still waits for the page."""
    from nontainer.apps.contract import WireResponse
    from nontainer.apps.driver import DriveSpec
    from nontainer.apps.driver_playwright import PlaywrightDriver

    def serve(method, url, body, headers):
        return WireResponse(200, BUSY_AFTER_LOAD, "text/html")

    report = PlaywrightDriver().run(
        DriveSpec(
            serve, "https://t.test/apps/t-test/", ({"read": "#x"},), settle_cap_ms=500
        )
    )
    read = report.actions[0]
    assert read.ok and read.value == "hi"
    assert "did not answer in time" in (read.error or ""), read.error


def test_drive_spec_keeps_its_positional_fields():
    """`DriveSpec` is the documented driver API; `start` is declared last
    so a spec built by position keeps its viewport where it was."""
    from nontainer.apps.driver import DriveSpec

    spec = DriveSpec(lambda *a: None, "https://x/", (), 390, 844)
    assert (spec.width, spec.height, spec.start) == (390, 844, "")


QUIET_PAGE = b"<!doctype html><html><body><p id='x'>hi</p></body></html>"


@pytest.fixture
def quiet_rt(chromium_available):
    ws = Workspace(KvgitProvider.open(None, session="s-bounds"))
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    ws.files.fs.write("/workspace/app/index.html", QUIET_PAGE)
    ws.commit()
    try:
        yield rt
    finally:
        ws.close()


def test_a_runs_waits_are_bounded_by_default():
    """test_app's spec bounds an eval and the run as a whole, though a
    bare `DriveSpec` leaves both to its caller."""
    from nontainer.apps.testapp import build_spec

    ws = Workspace(KvgitProvider.open(None, session="s-bounds-spec"))
    try:
        spec = build_spec(enable_apps(ws), [{"eval": "1"}])
        assert spec.eval_timeout_ms == 10_000
        assert spec.run_timeout_ms == 60_000
    finally:
        ws.close()


def test_an_eval_that_never_settles_fails_at_its_ceiling(quiet_rt):
    import time

    started = time.monotonic()
    result = quiet_rt.test_app(
        [{"eval": "new Promise(() => {})"}], eval_timeout_ms=MISS_MS
    )
    assert time.monotonic() - started < 10
    assert not result.ok
    assert f"did not settle within {MISS_MS}ms" in result.results[0].error


def test_a_wait_longer_than_an_action_may_wait_is_refused(quiet_rt):
    import time

    started = time.monotonic()
    result = quiet_rt.test_app([{"wait": 600_000}])
    assert time.monotonic() - started < 10
    assert not result.ok
    assert "wait is milliseconds, 0 to 5000" in result.results[0].error


def test_a_run_stops_at_its_budget_and_keeps_what_came_before(quiet_rt):
    """The action in progress fails with the budget named; the ones
    before it keep their results, and the ones after it never run."""
    import time

    started = time.monotonic()
    result = quiet_rt.test_app(
        [
            {"read": "#x"},
            {"eval": "new Promise(r => setTimeout(r, 30000))"},
            {"read": "#x"},
        ],
        eval_timeout_ms=30_000,
        run_timeout_ms=1_500,
    )
    assert time.monotonic() - started < 10
    assert not result.ok
    assert [r.ok for r in result.results] == [True, False]
    error = result.results[1].error
    assert "did not finish within its 1500ms budget" in error
    assert "still running" in error


def test_a_budget_spent_loading_fails_the_load(quiet_rt):
    result = quiet_rt.test_app([{"read": "#x"}], run_timeout_ms=1)
    assert not result.ok
    assert "did not finish within its 1ms budget" in (result.load_error or "")
    assert result.results == ()


def test_a_page_stuck_in_its_own_script_still_ends_the_run(quiet_rt):
    """A page that never yields answers neither a screenshot nor an
    evaluate; the run's diagnostics give up on it, the run ends, and
    the shared browser serves the next run."""
    import time

    started = time.monotonic()
    result = quiet_rt.test_app(
        [{"eval": "while (true) {}"}],
        eval_timeout_ms=MISS_MS,
        run_timeout_ms=30_000,
    )
    assert time.monotonic() - started < 10
    assert not result.ok
    assert f"did not settle within {MISS_MS}ms" in result.results[0].error
    assert quiet_rt.test_app([{"read": "#x"}]).ok


def test_a_cancelled_run_stops_and_fails_the_action_in_progress(quiet_rt, monkeypatch):
    """The cancel answers true once the eval is running, which its first
    step tells the test by asking for the page: it lands during the
    eval however long the load and the read before it took."""
    import time

    began: list[float] = []
    dispatch = quiet_rt.dispatch

    def watching(request, **kwargs):
        if request.params.get("began") == "eval" and not began:
            began.append(time.monotonic())
        return dispatch(request, **kwargs)

    monkeypatch.setattr(quiet_rt, "dispatch", watching)
    result = quiet_rt.test_app(
        [
            {"read": "#x"},
            {"eval": "(fetch('?began=eval'), new Promise(r => setTimeout(r, 30000)))"},
        ],
        eval_timeout_ms=30_000,
        cancelled=lambda: bool(began),
    )
    assert began, "the eval never asked for the page"
    assert time.monotonic() - began[0] < 10
    assert [r.ok for r in result.results] == [True, False]
    assert "the run was cancelled" in result.results[1].error


SLOW_PAGE = b"""<!doctype html><html><body><p id="x">hi</p>
<script>fetch('api/slow', {method: 'POST'});</script>
</body></html>"""


def _slow_spec(actions, *, began=None, **fields):
    """A spec straight to the driver, with no workspace and so no lock:
    its page leaves a request that takes 1.5s with ``serve``, and
    ``served`` is set once that request has been answered. A request
    for ``api/began`` is answered at once and sets ``began``, if given:
    an eval that asks for it first says it is running."""
    import threading
    import time

    from nontainer.apps.contract import WireResponse
    from nontainer.apps.driver import DriveSpec

    served = threading.Event()

    def serve(method, url, body, headers):
        if url.startswith("/api/slow"):
            time.sleep(1.5)
            served.set()
            return WireResponse(200, b"{}", "application/json")
        if url.startswith("/api/began"):
            if began is not None:
                began.set()
            return WireResponse(200, b"{}", "application/json")
        return WireResponse(200, SLOW_PAGE, "text/html")

    spec = DriveSpec(
        serve,
        "https://t.test/apps/t-test/",
        tuple(actions),
        settle_cap_ms=100,
        **fields,
    )
    return spec, served


def test_a_run_returns_after_the_requests_its_page_left(chromium_available):
    """The run is over before the request its page sent is; the report
    waits for it, so nothing that request does lands after the report."""
    from nontainer.apps.driver_playwright import PlaywrightDriver

    spec, served = _slow_spec([{"read": "#x"}])
    report = PlaywrightDriver().run(spec)
    assert [a.ok for a in report.actions] == [True]
    assert served.is_set()


def test_cancelling_an_async_run_waits_for_its_cleanup(chromium_available):
    """A cancelled await stops the run, and the cancellation arrives only
    once the run's page is closed and its request has been answered.
    The await is cancelled once the eval is running, so the page has
    loaded and left its request however slow the machine."""
    import asyncio
    import threading
    import time

    from nontainer.apps.browser import submit_job
    from nontainer.apps.driver_playwright import PlaywrightDriver

    began = threading.Event()
    spec, served = _slow_spec(
        [{"eval": "(fetch('api/began'), new Promise(r => setTimeout(r, 30000)))"}],
        began=began,
    )
    seen: dict[str, object] = {}

    async def go() -> None:
        run = asyncio.ensure_future(PlaywrightDriver().arun(spec))
        assert await asyncio.to_thread(began.wait, 10), "the eval never began"
        started = time.monotonic()
        run.cancel()
        try:
            await run
        except asyncio.CancelledError:
            seen["served"] = served.is_set()
            seen["took"] = time.monotonic() - started

    asyncio.run(go())
    assert seen["served"] is True
    assert seen["took"] < 10

    async def open_contexts(browser, _sema):
        return len(browser.contexts)

    assert submit_job(open_contexts).result(timeout=10) == 0


THREE_SLOW_PAGE = b"""<!doctype html><html><body><p id="x">hi</p>
<script>for (let i = 0; i < 3; i++) fetch('api/slow', {method: 'POST'});</script>
</body></html>"""


def test_a_run_waits_for_handlers_that_run_one_at_a_time(chromium_available):
    """A workspace answers its page's requests one at a time. Each
    handler keeps to its own limit, so the run waits for all of them,
    though together they take longer than the drain bound."""
    import threading
    import time

    from nontainer.apps.contract import WireResponse
    from nontainer.apps.driver import DriveSpec
    from nontainer.apps.driver_playwright import PlaywrightDriver

    one_at_a_time = threading.Lock()
    served: list[str] = []

    def serve(method, url, body, headers):
        if url.startswith("/api/slow"):
            with one_at_a_time:
                time.sleep(1.0)
                served.append(url)
            return WireResponse(200, b"{}", "application/json")
        return WireResponse(200, THREE_SLOW_PAGE, "text/html")

    spec = DriveSpec(
        serve,
        "https://t.test/apps/t-test/",
        ({"read": "#x"},),
        settle_cap_ms=100,
        drain_timeout_ms=1_500,
    )
    report = PlaywrightDriver().run(spec)
    assert [a.ok for a in report.actions] == [True]
    assert len(served) == 3


def test_a_run_cancelled_while_queued_for_a_slot_opens_no_page(chromium_available):
    """Every slot of the browser is taken; a run waiting for one that is
    cancelled stops there instead of waiting its turn."""
    import asyncio
    import threading
    import time

    from nontainer.apps.browser import submit_job
    from nontainer.apps.driver_playwright import _drive

    flag = threading.Event()
    spec, _ = _slow_spec([{"read": "#x"}], cancelled=flag.is_set)

    def queued(browser, _sema):
        return _drive(browser, asyncio.Semaphore(0), spec)

    pending = submit_job(queued)
    time.sleep(0.5)
    assert not pending.done()
    flag.set()
    report = pending.result(timeout=10)
    assert not report.loaded
    assert "cancelled before it started" in (report.load_error or "")


WRITE_HANDLER = """
def post(req):
    cache["done"] = True
    return {"ok": True}
"""


def _writer_rt():
    ws = Workspace(KvgitProvider.open(None, session="s-declined"))
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.write("/workspace/app/api/write.py", WRITE_HANDLER.encode())
    ws.commit()
    return ws, rt


def test_a_request_the_run_is_over_for_never_reaches_a_handler():
    import threading

    from nontainer.apps.testapp import _serve

    ws, rt = _writer_rt()
    try:
        run_over = threading.Event()
        serve = _serve(rt, "", run_over=run_over)
        run_over.set()
        assert serve("POST", "/api/write", b"{}", {}).status == 503
        assert ws.cache.get("done") is None
        run_over.clear()
        assert serve("POST", "/api/write", b"{}", {}).status == 200
        assert ws.cache.get("done") is True
    finally:
        ws.close()


def test_a_request_queued_on_the_lock_when_the_run_ends_never_runs():
    """Another workspace call holds the lock past the run's end. The
    request waiting behind it is decided once it has the lock, and by
    then the run is over."""
    import threading
    import time

    from nontainer.apps.testapp import _serve

    ws, rt = _writer_rt()
    try:
        run_over = threading.Event()
        serve = _serve(rt, "", run_over=run_over)
        answered = []
        with ws.lock:
            waiting = threading.Thread(
                target=lambda: answered.append(
                    serve("POST", "/api/write", b"{}", {}).status
                )
            )
            waiting.start()
            time.sleep(0.2)  # the request is queued on the lock
            run_over.set()
        waiting.join(timeout=10)
        assert answered == [503]
        assert ws.cache.get("done") is None
    finally:
        ws.close()


def test_a_run_declines_the_requests_still_queued_when_it_ends(chromium_available):
    """The driver marks the run over before it waits: the request being
    answered finishes, and the ones queued behind it are declined rather
    than answered one by one after the run."""
    import threading
    import time

    from nontainer.apps.contract import WireResponse
    from nontainer.apps.driver import DriveSpec
    from nontainer.apps.driver_playwright import PlaywrightDriver

    one_at_a_time = threading.Lock()
    run_over = threading.Event()
    served: list[str] = []

    def serve(method, url, body, headers):
        if url.startswith("/api/slow"):
            with one_at_a_time:
                if run_over.is_set():
                    return WireResponse(503, b"", "text/plain")
                time.sleep(1.0)
                served.append(url)
            return WireResponse(200, b"{}", "application/json")
        return WireResponse(200, THREE_SLOW_PAGE, "text/html")

    spec = DriveSpec(
        serve,
        "https://t.test/apps/t-test/",
        ({"read": "#x"},),
        settle_cap_ms=100,
        run_over=run_over,
    )
    started = time.monotonic()
    report = PlaywrightDriver().run(spec)
    assert [a.ok for a in report.actions] == [True]
    assert run_over.is_set()
    assert len(served) == 1
    assert time.monotonic() - started < 2.5


def test_cancel_checks_are_asked_on_threads_of_their_own(chromium_available):
    """Not on the loop's default executor, which a page's requests to
    serve can fill."""
    import threading

    from nontainer.apps.driver_playwright import PlaywrightDriver

    asked_on: list[str] = []

    def cancelled() -> bool:
        asked_on.append(threading.current_thread().name)
        return False

    spec, _ = _slow_spec([{"wait": 300}], cancelled=cancelled)
    PlaywrightDriver().run(spec)
    assert asked_on
    assert all(name.startswith("nontainer-cancel-check") for name in asked_on)


def test_an_interrupt_stops_the_agents_test_app_run(chromium_available):
    """A host stops the turn with ``ws.runtime.interrupt()``. The agent's
    test_app holds no workspace lock and runs no sandboxed code, and its
    browser run stops all the same."""
    import threading
    import time

    from nontainer.adapters.tools import Toolset

    ws = Workspace(KvgitProvider.open(None, session="s-interrupt"))
    rt = enable_apps(ws)
    ws.files.fs.makedirs("/workspace/app", exist_ok=True)
    ws.files.fs.write("/workspace/app/index.html", QUIET_PAGE)
    ws.commit()
    toolset = Toolset(ws, apps=rt, vision=False)
    try:
        threading.Timer(1.0, ws.runtime.interrupt).start()
        started = time.monotonic()
        out = toolset.test_app([{"eval": "new Promise(r => setTimeout(r, 8000))"}])
        assert time.monotonic() - started < 5
        assert out.is_error
        assert "the run was cancelled" in out.text
    finally:
        ws.close()
