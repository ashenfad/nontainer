"""The driver seam: the half of test_app that needs no browser.

Every test here runs a FAKE driver — one that answers a canned report
and keeps the spec it was handed — so what is under test is the neutral
half: what a spec promises a driver, how a report becomes a result, and
which driver a run picks. If any of this needed Chromium, the seam
would not be real.
"""

import logging

import pytest

from nontainer import Workspace
from nontainer.apps import AppsConfig, Capture, enable_apps, render_test_app
from nontainer.apps.driver import (
    ActionOutcome,
    DriveReport,
    DriveSpec,
    PageError,
    Refusal,
    capture_name,
    pick_driver,
)
from nontainer.providers import KvgitProvider

INDEX = b"""<!doctype html>
<html><body><div id="out">hi</div>
<script src="app.js"></script>
</body></html>
"""

APP_JS = b"""function boom() {
  throw new Error('from the agent');
}
"""

HANDLER = b"""
def get(req):
    return {"scores": ["alice"]}
"""

BOOM = b"""
def get(req):
    print('looking up scores')
    raise RuntimeError('no scores table')
"""


class FakeDriver:
    """Answers a canned report and remembers what it was asked to do."""

    def __init__(self, build=None):
        self._build = build or (lambda spec: DriveReport(loaded=True))
        self.specs = []

    def run(self, spec: DriveSpec) -> DriveReport:
        self.specs.append(spec)
        return self._build(spec)


def make_ws(session, build=None, **cfg):
    driver = FakeDriver(build)
    ws = Workspace(KvgitProvider.open(None, session=session))
    rt = enable_apps(ws, AppsConfig(driver=driver, **cfg))
    ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
    ws.files.fs.write("/workspace/app/index.html", INDEX)
    ws.files.fs.write("/workspace/app/app.js", APP_JS)
    ws.files.fs.write("/workspace/app/api/scores.py", HANDLER)
    ws.files.fs.write("/workspace/app/api/boom.py", BOOM)
    ws.commit()
    return ws, rt, driver


# -- what the spec carries --------------------------------------------------


def test_the_spec_serves_the_app_without_a_browser():
    """The invariant the seam exists for: a driver is handed the
    dispatch the publication will use, so anything that can call a
    Python function can verify the app. It serves for the run: once the
    run is over, a request is declined and reaches no handler."""
    served = {}

    def build(spec):
        served["api"] = spec.serve("GET", "/api/scores", b"", {})
        served["page"] = spec.serve("GET", "/", b"", {})
        return DriveReport(loaded=True)

    ws, rt, driver = make_ws("spec-serve", build)
    try:
        rt.test_app([])
        wire = served["api"]
        assert wire.status == 200
        assert b"alice" in wire.content
        page = served["page"]
        assert page.content == INDEX
        # The served policy rides on the HTML, because a policy governs
        # behaviour (eval, blob workers) that no interception can see.
        assert "script-src" in page.headers["content-security-policy"]
        (spec,) = driver.specs
        assert spec.serve("GET", "/api/scores", b"", {}).status == 503
    finally:
        ws.close()


def test_the_spec_resolves_what_the_driver_should_not_decide():
    ws, rt, driver = make_ws("spec-fields")
    try:
        rt.test_app([{"read": "#out"}], viewport="mobile", max_screenshots=2)
        (spec,) = driver.specs
        assert spec.base_url == "https://nontainer.test/apps/t-test/"
        assert (spec.width, spec.height) == (390, 844)
        assert spec.actions == ({"read": "#out"},)
        assert spec.max_screenshots == 2
        assert "esm.sh" in spec.script_hosts
        assert "absolute path" in spec.off_base_body
    finally:
        ws.close()


def test_a_custom_policy_joins_the_script_hosts_the_driver_gets():
    """Interception has to agree with the policy on the wire: a host the
    served policy allows must not be aborted as a false red."""
    ws, rt, driver = make_ws(
        "spec-csp", csp="default-src 'self'; script-src 'self' https://esm.corp"
    )
    try:
        rt.test_app([])
        (spec,) = driver.specs
        assert "esm.corp" in spec.script_hosts
        assert spec.csp.startswith("default-src 'self'")
    finally:
        ws.close()


# -- what the report becomes ------------------------------------------------


def test_captures_come_back_in_the_result_and_nothing_is_written():
    """Bytes come back from the drive and ride in the result, where the
    agent sees them as images beside the text. A run keeps nothing of
    its own in the workspace, not the capture and not a failed handler's
    traceback, so a committed workspace that ran a read-only page is
    still committed: the next POST keeps its rollback, and a forked call
    can land over it."""
    png = b"\x89PNG\r\n\x1a\nfake"

    def build(spec):
        spec.serve("GET", "/api/scores", b"", {})
        spec.serve("GET", "/api/boom", b"", {})
        shot = capture_name("shot", 1)
        return DriveReport(
            loaded=True,
            actions=(ActionOutcome(0, ok=True, value=shot),),
            screenshots={shot: png},
        )

    ws, rt, driver = make_ws("shots", build)
    try:
        result = rt.test_app([{"screenshot": True}])
        assert result.ok, render_test_app(result)
        assert result.captures == (Capture("shot-1.png", png),)
        assert result.results[0].value == "capture 1"
        assert "captures: capture 1 (one image)" in render_test_app(result)
        assert not ws.uncommitted
        assert not ws.files.fs.exists("/workspace/app/screenshots")
        assert not ws.files.fs.exists("/workspace/app/logs")
    finally:
        ws.close()


def test_a_page_error_is_annotated_against_the_workspace():
    """The driver reports a stack unparsed; picking the agent's own
    frame and quoting the line means reading the workspace, which is the
    host's to do."""
    stack = (
        "Error: from the agent\n"
        "    at nodeModules (https://esm.sh/x.js:9:1)\n"
        "    at boom (https://nontainer.test/apps/t-test/app.js:2:9)\n"
    )
    build = lambda spec: DriveReport(  # noqa: E731
        loaded=True,
        page_errors=(PageError("Error", "from the agent", stack),),
    )
    ws, rt, driver = make_ws("annotate", build)
    try:
        result = rt.test_app([])
        assert not result.ok  # a page error fails the run
        (page_error,) = result.page_errors
        assert "at boom (app.js:2:9)" in page_error
        assert "+1 frame above it in library code" in page_error
        assert "throw new Error('from the agent');" in page_error
    finally:
        ws.close()


@pytest.mark.parametrize(
    "refusal, ok, expected",
    [
        # An absolute url is always an app bug, and the 404 carries a
        # body — so an app that skips the .ok check renders as if fine.
        (Refusal("off-base", "/api/x"), False, "absolute path"),
        # Interception refused it; the page never ran it and never said
        # so, but the policy is what fails a run.
        (
            Refusal("script", "https://evil.test/x.js", resource_type="script"),
            True,
            "scripts may only load",
        ),
        (
            Refusal("resource", "https://evil.test/x.png", resource_type="image"),
            True,
            "img-src",
        ),
        # Code that did not run: a run reporting PASS here would leave
        # the false green intact one layer up.
        (
            Refusal("policy", "blob:nontainer.test/1", directive="script-src-elem"),
            False,
            "a refused script does not throw",
        ),
    ],
)
def test_each_refusal_is_phrased_as_the_fix(refusal, ok, expected):
    """A driver reports what was refused; the words the agent repairs
    from are written here, and so is the verdict."""
    build = lambda spec: DriveReport(loaded=True, refusals=(refusal,))  # noqa: E731
    ws, rt, driver = make_ws(f"refuse-{refusal.kind}", build)
    try:
        result = rt.test_app([])
        assert result.ok is ok, render_test_app(result)
        (note,) = result.rejected
        assert expected in note
    finally:
        ws.close()


def test_a_refused_image_is_a_warning_not_a_failure():
    """A blemish on a page that otherwise works: only code that did not
    RUN turns a run red."""
    build = lambda spec: DriveReport(  # noqa: E731
        loaded=True,
        refusals=(Refusal("policy", "https://x/y.png", directive="img-src"),),
    )
    ws, rt, driver = make_ws("refuse-image", build)
    try:
        result = rt.test_app([])
        assert result.ok, render_test_app(result)
        assert "img-src" in result.rejected[0]
    finally:
        ws.close()


def test_console_repeats_collapse_into_a_count():
    build = lambda spec: DriveReport(  # noqa: E731
        loaded=True, console=(("[warning] cdn", 32), ("[log] booted", 1))
    )
    ws, rt, driver = make_ws("console", build)
    try:
        result = rt.test_app([])
        assert result.console == ("[warning] cdn (x32)", "[log] booted")
    finally:
        ws.close()


def test_an_action_value_is_described_by_the_action_that_asked():
    """``eval`` answers with a VALUE, so it is repr'd: ``'2'`` and ``2``
    are different answers, and a bare 2 hides which one came back."""

    def build(spec):
        return DriveReport(
            loaded=True,
            actions=(
                ActionOutcome(0, ok=True, value="hi"),
                ActionOutcome(1, ok=True, value=2),
                ActionOutcome(2, ok=False, value=False, error="assertion is falsy"),
            ),
        )

    ws, rt, driver = make_ws("values", build)
    try:
        result = rt.test_app([{"read": "#out"}, {"eval": "2"}, {"assert": "1 === 2"}])
        assert not result.ok
        assert [r.value for r in result.results] == ["hi", "2", "False"]
        assert result.results[2].error == "assertion is falsy"
    finally:
        ws.close()


def test_a_load_error_comes_through_as_a_result():
    """test_app answers with a result for browser problems too: a run
    that never started is FAIL, not a raise."""
    build = lambda spec: DriveReport(load_error="net::ERR_ABORTED")  # noqa: E731
    ws, rt, driver = make_ws("load", build)
    try:
        result = rt.test_app([{"read": "#out"}])
        assert not result.ok
        assert result.load_error == "net::ERR_ABORTED"
        assert result.results == ()
        assert "[load error] net::ERR_ABORTED" in render_test_app(result)
    finally:
        ws.close()


def test_a_report_that_did_not_load_is_a_load_failure():
    """A driver that says the page did not load, and phrases nothing,
    still fails the run: an empty action list on an unloaded page is
    not a pass."""
    build = lambda spec: DriveReport(loaded=False)  # noqa: E731
    ws, rt, driver = make_ws("unloaded", build)
    try:
        result = rt.test_app([])
        assert not result.ok
        assert result.load_error == "the page did not load"
    finally:
        ws.close()


# -- captures -----------------------------------------------------------------


def test_captures_come_back_in_capture_order_told_by_number():
    """The agent knows a capture by its place: the images travel beside
    the text in the order the driver took them, and every quote of one
    (a screenshot's value, a grid's frames, the page at a failure) reads
    as its number, never as a name the agent has nothing to open by."""
    shot = capture_name("shot", 1)
    grid = capture_name("grid-states", 2)
    failure = capture_name("failure", 3)

    def build(spec):
        return DriveReport(
            loaded=True,
            actions=(
                ActionOutcome(0, ok=True, value=shot),
                ActionOutcome(1, ok=True, value=grid),
                ActionOutcome(2, ok=True, value=grid),
                ActionOutcome(
                    3, ok=False, error=f"timed out\n  page at failure: {failure}"
                ),
            ),
            screenshots={
                shot: b"\x89PNG one",
                grid: b"\x89PNG grid",
                failure: b"\x89PNG failure",
            },
        )

    ws, rt, driver = make_ws("capture-order", build)
    try:
        result = rt.test_app(
            [
                {"screenshot": "first"},
                {"screenshot": True, "grid": "states", "label": "empty"},
                {"screenshot": True, "grid": "states", "label": "full"},
                {"click": "#missing"},
            ]
        )
        assert not result.ok
        assert [(c.name, c.png) for c in result.captures] == [
            ("shot-1.png", b"\x89PNG one"),
            ("grid-states-2.png", b"\x89PNG grid"),
            ("failure-3.png", b"\x89PNG failure"),
        ]
        values = [r.value for r in result.results[:3]]
        assert values == ["capture 1", "capture 2", "capture 2"]
        assert result.results[3].error == "timed out\n  page at failure: capture 3"
        text = render_test_app(result)
        assert "captures: capture 1 to capture 3 (3 images, in this order)" in text
        assert ".png" not in text
    finally:
        ws.close()


# -- what the requests said ---------------------------------------------------


def test_a_failed_request_carries_its_handlers_diagnostics(caplog):
    """The browser's console says only that a request failed, and the
    agent fixes a handler from its traceback, so a failed request comes
    back with what its handler printed and raised indented beneath it,
    once with a count when repeated. The run tells the agent all of it,
    so none of it goes to the host's logger as well."""
    caplog.set_level(logging.DEBUG, logger="nontainer.apps")

    def build(spec):
        spec.serve("GET", "/api/scores", b"", {})
        spec.serve("GET", "/api/boom", b"", {})
        spec.serve("GET", "/api/boom", b"", {})
        return DriveReport(loaded=True)

    ws, rt, driver = make_ws("failed-request", build)
    try:
        result = rt.test_app([])
        assert result.ok, render_test_app(result)  # a failed fetch alone
        (failure,) = result.failed_requests
        head, *rows = failure.splitlines()
        assert head == "GET api/boom -> 500 (x2)"
        assert all(row.startswith("  ") for row in rows)
        assert "  [boom:get] stdout:" in rows
        assert "  looking up scores" in rows
        assert "  [boom:get] ERROR:" in rows
        assert rows[-1] == "  RuntimeError: no scores table"
        assert failure in render_test_app(result)
        assert result.log is None  # the run did not ask for its log
        assert not [r for r in caplog.records if r.name == "nontainer.apps"]
    finally:
        ws.close()


def test_a_long_diagnostic_is_cut_to_its_end_and_the_log_keeps_it_whole():
    """The end of a diagnostic is where the error and the agent's own
    frames are, so a failed request keeps that and says how much it
    left out. ``log=True`` is the whole story of the run's API: each
    request's line after everything its handler said, in the order they
    were answered, pages and assets left out because they would bury
    the handler lines."""
    chatty = b"""
def get(req):
    for n in range(1, 41):
        print(f'row {n}')
    raise RuntimeError('too chatty')
"""

    def build(spec):
        spec.serve("GET", "/", b"", {})
        spec.serve("GET", "/api/scores?top=1", b"", {})
        spec.serve("GET", "/api/chatty", b"", {})
        return DriveReport(loaded=True)

    ws, rt, driver = make_ws("long-diagnostic", build)
    ws.files.fs.write("/workspace/app/api/chatty.py", chatty)
    ws.commit()
    try:
        result = rt.test_app([], log=True)
        (failure,) = result.failed_requests
        rows = failure.splitlines()
        assert rows[:2] == ["GET api/chatty -> 500", "  [chatty:get] stdout:"]
        assert rows[2].startswith("  … ") and rows[2].endswith(" lines …")
        assert "  row 40" in rows
        assert "  row 1" not in rows
        assert rows[-1] == "  RuntimeError: too chatty"

        log = result.log
        assert log[0] == "GET api/scores?top=1 -> 200"
        stdout, error, line = log[1:]
        assert stdout.splitlines() == ["[chatty:get] stdout:"] + [
            f"row {n}" for n in range(1, 41)
        ]
        assert error.startswith("[chatty:get] ERROR:")
        assert error.endswith("RuntimeError: too chatty")
        assert line == "GET api/chatty -> 500"
        assert "GET api/scores?top=1 -> 200" in render_test_app(result)
    finally:
        ws.close()


def test_the_request_is_test_apps_own_arguments():
    """Plain data in, all of it reaching the run: what a worker is
    sent and passes back in as ``runtime.test_app(**request)``."""
    import json

    ws, rt, driver = make_ws("request")
    try:
        request = {
            "actions": [{"read": "#out"}],
            "viewport": {"width": 640, "height": 480},
            "max_screenshots": 2,
            "log": True,
            "load_timeout_ms": 4_000,
            "action_timeout_ms": 3_000,
            "assert_timeout_ms": 1_000,
            "settle_cap": 1.5,
        }
        result = rt.test_app(**json.loads(json.dumps(request)))
        (spec,) = driver.specs
        assert spec.actions == ({"read": "#out"},)
        assert (spec.width, spec.height) == (640, 480)
        assert spec.max_screenshots == 2
        assert (spec.load_timeout_ms, spec.action_timeout_ms) == (4_000, 3_000)
        assert (spec.assert_timeout_ms, spec.settle_cap_ms) == (1_000, 1_500)
        assert result.log == ()  # asked for, and no request reached the api
    finally:
        ws.close()


def test_a_result_round_trips_through_json():
    """What a worker answers with is one JSON payload: the captures'
    bytes travel in it, and the owner decodes a result equal to the
    worker's, which renders the same."""
    import json

    from nontainer.apps import ActionResult, TestAppResult

    result = TestAppResult(
        ok=False,
        results=(
            ActionResult(0, {"click": "#go"}, ok=True),
            ActionResult(1, {"screenshot": True}, ok=True, value="capture 1"),
            ActionResult(2, {"assert": "x"}, ok=False, value="False", error="no"),
        ),
        console=("[error] boom (x2)",),
        page_errors=("Error: boom",),
        captures=(
            Capture("shot-1.png", b"\x89PNG\r\n\x1a\none"),
            Capture("failure-2.png", b"\x89PNG\x00\xff"),
        ),
        rejected=("/api/x -> 404: absolute path",),
        load_error=None,
        bound=(("db", "testdb"),),
        failed_requests=("GET api/x -> 500\n  [x:get] ERROR:\n  KeyError: 'x'",),
        log=("[x:get] ERROR:\nKeyError: 'x'", "GET api/x -> 500"),
    )
    back = TestAppResult.from_dict(json.loads(json.dumps(result.to_dict())))
    assert back == result
    assert back.captures[1].png == b"\x89PNG\x00\xff"
    assert render_test_app(back) == render_test_app(result)
    # A key a newer release adds is ignored; a missing one defaults.
    assert TestAppResult.from_dict({"ok": True, "later": 1}) == TestAppResult(ok=True)


def test_a_driver_that_raises_is_a_load_error_not_a_raise():
    def build(spec):
        raise RuntimeError("no browser here")

    ws, rt, driver = make_ws("raises", build)
    try:
        result = rt.test_app([])
        assert not result.ok
        assert "FakeDriver failed: no browser here" == result.load_error
    finally:
        ws.close()


def test_the_requests_are_reported_whatever_the_driver_did():
    """A driver that dies mid-run still made its requests, and what they
    said is how the agent finds out what the app did: the failed one
    and the run's log come back beside the load error."""

    def build(spec):
        spec.serve("GET", "/api/scores", b"", {})
        spec.serve("GET", "/api/boom", b"", {})
        raise RuntimeError("and then it died")

    ws, rt, driver = make_ws("driver-died", build)
    try:
        result = rt.test_app([], log=True)
        assert result.load_error == "FakeDriver failed: and then it died"
        (failure,) = result.failed_requests
        assert failure.startswith("GET api/boom -> 500\n  [boom:get] stdout:")
        assert result.log[0] == "GET api/scores -> 200"
        assert result.log[-1] == "GET api/boom -> 500"
    finally:
        ws.close()


# -- who picks --------------------------------------------------------------


class _Runtime:
    def __init__(self, app_driver):
        self.app_driver = app_driver


class _Workspace:
    def __init__(self, app_driver):
        self.runtime = _Runtime(app_driver)


def test_the_config_driver_wins():
    config, executors = AppsConfig(driver="from-config"), _Workspace("from-executor")
    assert pick_driver(config, executors) == "from-config"


def test_the_executor_offers_one_when_the_config_does_not():
    assert pick_driver(AppsConfig(), _Workspace("from-executor")) == "from-executor"


def test_playwright_is_the_fallback():
    from nontainer.apps.driver_playwright import PlaywrightDriver

    assert isinstance(pick_driver(AppsConfig(), _Workspace(None)), PlaywrightDriver)
    assert isinstance(pick_driver(), PlaywrightDriver)


def test_an_executor_offers_no_driver_by_default():
    """Local and guest rungs verify on the host's browser: a rung that
    could run the app the way a visitor will says so by defining the
    name, and none does yet."""
    ws = Workspace(KvgitProvider.open(None, session="no-driver"))
    try:
        assert ws.runtime.app_driver is None
    finally:
        ws.close()
