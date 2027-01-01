"""AppsConfig.static_assets: fixed host files served WITH an app.

The plane distinction is the whole point (docs/apps.md): these are to
the browser what host_objects are to handlers. They serve, and they are
NOT workspace state — the agent's filesystem never sees them, so they
cost nothing in commits, forks, or a remote executor's guest tree.
"""

import pytest

from nontainer import Workspace
from nontainer.apps import AppRuntime, AppsConfig, enable_apps, request
from nontainer.providers import KvgitProvider


@pytest.fixture
def assets(tmp_path):
    """A host directory standing in for a vendored bundle."""
    d = tmp_path / "appassets"
    d.mkdir()
    (d / "lib.js").write_text("export const x = 1;\n")
    (d / "core.wasm").write_bytes(b"\x00asm\x01\x00\x00\x00")
    (d / "font.woff2").write_bytes(b"wOF2")
    (d / "nested").mkdir()
    (d / "nested" / "deep.css").write_text("body{}\n")
    return d


def make_ws(assets_dir, **cfg):
    ws = Workspace(KvgitProvider.open(None, session="s1"))
    config = AppsConfig(static_assets={"vendor": assets_dir}, **cfg)
    return ws, enable_apps(ws, config)


def get(runtime, path):
    return runtime.dispatch(request("GET", path))


# -- serving ---------------------------------------------------------------


def test_assets_serve_and_are_typed(assets):
    ws, rt = make_ws(assets)
    try:
        r = get(rt, "/vendor/lib.js")
        assert r.status == 200
        assert r.text == "export const x = 1;\n"
        assert r.content_type.startswith("text/javascript")
        # wasm is the one where the octet-stream fallback is fatal:
        # instantiateStreaming refuses anything else.
        assert get(rt, "/vendor/core.wasm").content_type == "application/wasm"
        assert get(rt, "/vendor/font.woff2").content_type == "font/woff2"
        assert get(rt, "/vendor/nested/deep.css").status == 200
    finally:
        ws.close()


def test_assets_are_not_in_the_workspace(assets):
    """The plane distinction, asserted: serving them puts nothing in the
    agent's filesystem, so they never reach a commit, a fork, or a
    guest tree."""
    ws, rt = make_ws(assets)
    try:
        assert get(rt, "/vendor/lib.js").status == 200
        assert not ws.files.fs.exists("/workspace/app/vendor")
        assert not ws.files.fs.exists("/workspace/app/vendor/lib.js")
        r = ws.terminal("ls /workspace/app")
        assert "vendor" not in r.stdout
    finally:
        ws.close()


def test_missing_asset_is_404_not_a_workspace_lookup(assets):
    ws, rt = make_ws(assets)
    try:
        ws.files.fs.makedirs("/workspace/app", exist_ok=True)
        # A workspace file BELOW the prefix must not answer for a
        # missing asset -- the prefix is claimed wholesale.
        ws.files.fs.write("/workspace/app/vendor/sneak.js", b"nope")
        assert ws.files.fs.exists("/workspace/app/vendor/sneak.js")  # not vacuous
        assert get(rt, "/vendor/sneak.js").status == 404
    finally:
        ws.close()


def test_asset_traversal_stays_confined(assets):
    """Paths are canonicalized before anything reads them, so the
    confinement that matters is unchanged: nothing escapes the app root,
    and nothing reaches handler source. Note `/vendor/../x.txt`
    canonically MEANS `/x.txt` and serves that app file — the prefix is
    not a jail, the app root is."""
    ws, rt = make_ws(assets)
    try:
        ws.files.fs.makedirs("/workspace/app", exist_ok=True)
        ws.files.fs.write("/workspace/app/page.txt", b"an ordinary app file")
        ws.files.fs.write("/workspace/outside.txt", b"OUTSIDE")
        ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
        ws.files.fs.write("/workspace/app/api/h.py", b"def get(req): return 'x'")

        assert get(rt, "/vendor/../../outside.txt").status == 404
        assert get(rt, "/../outside.txt").status == 404
        assert get(rt, "/vendor/../api/h.py").status == 404
        assert get(rt, "/vendor/").status == 404
        assert get(rt, "/vendor/../page.txt").status == 200  # == /page.txt
    finally:
        ws.close()


def test_curl_reaches_assets(assets):
    """The agent cannot ls or read an asset, but it can request one --
    enough to confirm a bundle is really there."""
    ws, rt = make_ws(assets)
    try:
        r = ws.terminal("ws-curl $APP_ORIGIN/vendor/lib.js")
        assert r, r.stderr
        assert "export const x = 1;" in r.stdout
    finally:
        ws.close()


# -- the two deliberate exemptions -----------------------------------------


def test_assets_are_exempt_from_the_response_cap(tmp_path):
    """An asset over the text cap is served whole. The cap exists to
    catch runaway HANDLER output; an asset's size is a decision the
    embedder already made."""
    d = tmp_path / "big"
    d.mkdir()
    (d / "plotly.js").write_bytes(b"x" * 10_500_000)
    ws, rt = make_ws(d)
    try:
        r = get(rt, "/vendor/plotly.js")
        assert r.status == 200
        assert len(r.content) == 10_500_000
    finally:
        ws.close()

    # ... while a handler returning the same volume still trips it.
    ws2 = Workspace(KvgitProvider.open(None, session="s2"))
    rt2 = enable_apps(ws2)
    try:
        ws2.files.fs.makedirs("/workspace/app/api", exist_ok=True)
        ws2.files.fs.write(
            "/workspace/app/api/big.py", b"def get(req):\n    return 'x'*10_500_000\n"
        )
        assert get(rt2, "/api/big").status == 500
    finally:
        ws2.close()


def test_asset_shadows_a_workspace_file_and_says_so(assets):
    """Assets win -- predictable, and it stops an agent shadowing the
    design system by accident. But silent shadowing is its own failure
    mode: the agent would edit a file and debug an app that ignores it."""
    ws, rt = make_ws(assets)
    try:
        ws.files.fs.makedirs("/workspace/app/vendor", exist_ok=True)
        ws.files.fs.write("/workspace/app/vendor/lib.js", b"MINE")
        said = []
        r = rt.dispatch(request("GET", "/vendor/lib.js"), log=said.append)
        assert r.text == "export const x = 1;\n"  # the asset, not MINE

        log = "\n".join(said)
        assert "shadowed" in log and "vendor/lib.js" in log
    finally:
        ws.close()


def test_shadow_note_reaches_the_runtimes_log_once_and_the_agent_each_time(
    assets, caplog
):
    """A page reloads its scripts on every visit, so the host's log hears
    the note once. A request that carries its own log reports to the
    agent, which must hear it whoever hit the asset first."""
    import logging

    caplog.set_level(logging.DEBUG, logger="nontainer.apps")
    ws, rt = make_ws(assets)
    try:
        ws.files.fs.makedirs("/workspace/app/vendor", exist_ok=True)
        ws.files.fs.write("/workspace/app/vendor/lib.js", b"MINE")
        for _ in range(3):
            get(rt, "/vendor/lib.js")
        assert caplog.text.count("shadowed") == 1
        for _ in range(2):
            said = []
            rt.dispatch(request("GET", "/vendor/lib.js"), log=said.append)
            assert "\n".join(said).count("shadowed") == 1
    finally:
        ws.close()


# -- declaration -----------------------------------------------------------


def test_bad_prefixes_rejected(assets, tmp_path):
    ws = Workspace(KvgitProvider.open(None, session="s1"))
    try:
        for bad in ("", "/", "..", "../x", "api", "api/v1"):
            with pytest.raises(ValueError):
                AppRuntime(ws, AppsConfig(static_assets={bad: assets}))
        with pytest.raises(ValueError):
            AppRuntime(ws, AppsConfig(static_assets={"v": tmp_path / "missing"}))
    finally:
        ws.close()


def test_prefix_slashes_are_tolerated(assets):
    ws = Workspace(KvgitProvider.open(None, session="s1"))
    try:
        rt = AppRuntime(ws, AppsConfig(static_assets={"/vendor/": assets}))
        assert get(rt, "/vendor/lib.js").status == 200
    finally:
        ws.close()


@pytest.fixture
def charts(tmp_path):
    """A second bundle, mounted under the first's prefix."""
    d = tmp_path / "charts"
    d.mkdir()
    (d / "plot.js").write_text("export const plot = 1;\n")
    return d


@pytest.mark.parametrize("nested_first", [True, False])
def test_a_nested_prefix_serves_whatever_the_declared_order(
    assets, charts, nested_first
):
    """The most specific prefix claims a path, as the deepest mount
    point does, so an embedder composing bundles need not order them."""
    entries = [("vendor", assets), ("vendor/charts", charts)]
    if nested_first:
        entries.reverse()
    ws = Workspace(KvgitProvider.open(None, session="s1"))
    try:
        rt = AppRuntime(ws, AppsConfig(static_assets=dict(entries)))
        assert get(rt, "/vendor/charts/plot.js").text == "export const plot = 1;\n"
        assert get(rt, "/vendor/lib.js").status == 200
        # the claim is whole: a file the nested bundle lacks is not
        # looked for in the outer one
        (assets / "charts").mkdir()
        (assets / "charts" / "old.js").write_text("stale\n")
        assert get(rt, "/vendor/charts/old.js").status == 404
    finally:
        ws.close()


def test_two_spellings_of_one_prefix_are_refused(assets, charts):
    """`vendor` and `vendor/` normalize to one prefix, and the later
    source would replace the earlier without a word."""
    ws = Workspace(KvgitProvider.open(None, session="s1"))
    try:
        with pytest.raises(ValueError, match="same prefix"):
            AppRuntime(
                ws, AppsConfig(static_assets={"vendor": assets, "vendor/": charts})
            )
    finally:
        ws.close()


# -- files in memory ---------------------------------------------------------

MANIFEST = b'{"theme": "dark"}'


def test_files_in_memory_serve_on_both_runtimes():
    """A file the embedder built at startup serves with no file on disk,
    while authoring and from a published snapshot alike."""
    ws = Workspace(KvgitProvider.open(None, session="s1"))
    try:
        config = AppsConfig(
            static_assets={"vendor/_generated": {"manifest.json": MANIFEST}}
        )
        live = AppRuntime(ws, config)
        frozen = AppRuntime(ws, config, frozen=True, log_sink=lambda m: None)
        for rt in (live, frozen):
            r = get(rt, "/vendor/_generated/manifest.json")
            assert r.status == 200 and r.content == MANIFEST
            assert r.content_type.startswith("application/json")
            assert get(rt, "/vendor/_generated/other.json").status == 404
    finally:
        ws.close()


@pytest.mark.parametrize("generated_first", [True, False])
def test_files_in_memory_nest_under_a_directory(assets, generated_first):
    entries = [("vendor", assets), ("vendor/_generated", {"manifest.json": MANIFEST})]
    if generated_first:
        entries.reverse()
    ws = Workspace(KvgitProvider.open(None, session="s1"))
    try:
        rt = AppRuntime(ws, AppsConfig(static_assets=dict(entries)))
        assert get(rt, "/vendor/_generated/manifest.json").content == MANIFEST
        assert get(rt, "/vendor/lib.js").status == 200
        assert get(rt, "/vendor/nested/deep.css").status == 200
    finally:
        ws.close()


def test_files_in_memory_are_a_copy():
    """Bytes the caller changes after building the config are not what
    a later runtime serves: different bytes are a new config."""
    files = {"manifest.json": MANIFEST}
    config = AppsConfig(static_assets={"gen": files})
    files["manifest.json"] = b"changed"
    files["extra.json"] = b"{}"
    ws = Workspace(KvgitProvider.open(None, session="s1"))
    try:
        rt = AppRuntime(ws, config)
        assert get(rt, "/gen/manifest.json").content == MANIFEST
        assert get(rt, "/gen/extra.json").status == 404
    finally:
        ws.close()
    with pytest.raises(TypeError):
        config.static_assets["gen"]["manifest.json"] = b"x"  # type: ignore[index]


@pytest.mark.parametrize(
    "files, says",
    [
        ({}, "has no files"),
        ({"/abs.json": b"{}"}, "relative path"),
        ({"a/../b.json": b"{}"}, "relative path"),
        ({"./a.json": b"{}"}, "relative path"),
        ({"a//b.json": b"{}"}, "relative path"),
        ({"dir/": b"{}"}, "relative path"),
        ({"a.json": "{}"}, "must be bytes"),
        ({"a": b"x", "a/b.json": b"{}"}, "also the directory"),
    ],
)
def test_bad_files_in_memory_are_refused_when_the_config_is_built(files, says):
    with pytest.raises(ValueError, match=says):
        AppsConfig(static_assets={"gen": files})


def test_files_in_memory_follow_the_prefix_rules(assets):
    """The prefix is checked as a directory source's is."""
    ws = Workspace(KvgitProvider.open(None, session="s1"))
    try:
        for prefix in ("api", "../x"):
            with pytest.raises(ValueError):
                AppRuntime(ws, AppsConfig(static_assets={prefix: {"a.js": b""}}))
    finally:
        ws.close()


def test_frozen_serving_sees_assets(assets):
    """Same config, both runtimes: an asset missing from the serving side
    is an app that verifies green and 404s published."""
    ws = Workspace(KvgitProvider.open(None, session="s1"))
    try:
        config = AppsConfig(static_assets={"vendor": assets})
        frozen = AppRuntime(ws, config, frozen=True, log_sink=lambda m: None)
        assert get(frozen, "/vendor/lib.js").status == 200
    finally:
        ws.close()


# -- what the agent is told ------------------------------------------------


def test_notes_mention_assets_only_when_declared(assets):
    from nontainer.adapters.render import apps_notes

    plain = apps_notes(AppsConfig())
    assert "vendor/" not in plain

    notes = apps_notes(AppsConfig(static_assets={"vendor": assets}))
    assert "vendor/" in notes
    # The negative half is the load-bearing half: an agent that looks
    # with `ls`, finds nothing, and writes its own copy has burned a
    # turn and produced a file that will be shadowed.
    assert "NOT" in notes and "ls" in notes
    assert "curl $APP_ORIGIN/vendor/" in notes


# -- review regressions ----------------------------------------------------


def test_dot_segments_cannot_bypass_asset_precedence(assets):
    """`/x/../vendor/lib.js` must resolve to the asset, not fall through
    to a workspace file at the same canonical path — otherwise the
    'your file is NOT served' promise is false for any caller that
    preserves dot segments, and the shadow note never fires either."""
    ws, rt = make_ws(assets)
    try:
        ws.files.fs.makedirs("/workspace/app/vendor", exist_ok=True)
        ws.files.fs.write("/workspace/app/vendor/lib.js", b"WORKSPACE")
        assert get(rt, "/x/../vendor/lib.js").text == "export const x = 1;\n"
        assert get(rt, "/./vendor/lib.js").text == "export const x = 1;\n"
    finally:
        ws.close()


def test_shadow_note_does_not_dirty_a_clean_workspace(assets):
    """The note fires on a static GET, and a page load is the read-only
    request that most often precedes a POST. Writing it into the
    workspace would dirty it, and _dispatch_api gates per-request
    atomicity on `not ws.uncommitted` — so the note would cost the next
    mutating handler its rollback."""
    ws, rt = make_ws(assets)
    try:
        ws.files.fs.makedirs("/workspace/app/vendor", exist_ok=True)
        ws.files.fs.write("/workspace/app/vendor/lib.js", b"MINE")
        ws.commit()
        assert not ws.uncommitted

        said = []
        r = rt.dispatch(request("GET", "/vendor/lib.js"), log=said.append)
        assert r.text == "export const x = 1;\n"
        assert not ws.uncommitted  # the note is told, not written

        # ... and it still reaches the request's log, where the agent
        # reads it.
        assert "shadowed" in "\n".join(said)
    finally:
        ws.close()


def test_a_get_leaves_a_later_handler_its_rollback(assets):
    """What a clean workspace protects, end to end: a shadowing page
    GET, then a POST that raises, whose staged writes must still roll
    back."""
    ws, rt = make_ws(assets)
    try:
        ws.files.fs.makedirs("/workspace/app/vendor", exist_ok=True)
        ws.files.fs.write("/workspace/app/vendor/lib.js", b"MINE")
        ws.files.fs.makedirs("/workspace/app/api", exist_ok=True)
        ws.files.fs.write(
            "/workspace/app/api/save.py",
            b"def post(req):\n"
            b"    open('/workspace/partial.txt', 'w').write('half')\n"
            b"    raise ValueError('boom')\n",
        )
        ws.commit()
        assert not ws.uncommitted

        get(rt, "/vendor/lib.js")  # the shadowing page load
        assert rt.dispatch(request("POST", "/api/save")).status == 500
        assert not ws.files.fs.exists("/workspace/partial.txt")
    finally:
        ws.close()


def test_served_csp_allows_wasm_compilation():
    """Browsers gate WebAssembly compilation on script-src. test_app
    enforces the allowlist by intercepting requests rather than sending
    this header, so without 'wasm-unsafe-eval' a wasm-backed bundle
    verifies green and dies only once published."""
    from nontainer.apps.serve import build_csp

    csp = build_csp(("esm.sh",))
    assert "'wasm-unsafe-eval'" in csp
    assert "'unsafe-eval'" not in csp.replace("'wasm-unsafe-eval'", "")


# -- who owns the frontend-library guidance --------------------------------
#
# Once an embedder can supply the libraries (static_assets), the prompt
# can no longer hardcode where they come from: the default block names
# esm.sh and jsdelivr, emphatically ("copy this known-good pattern
# exactly"), which is wrong the moment those hosts don't resolve.


def test_default_notes_are_unchanged_when_nothing_is_declared():
    """The common case is a plain install with CDNs reachable. It must
    see exactly what it saw before this seam existed."""
    from nontainer.adapters.render import DEFAULT_FRONTEND_NOTES, apps_notes

    notes = apps_notes(AppsConfig())
    for line in DEFAULT_FRONTEND_NOTES.strip().splitlines():
        assert line in notes
    assert "https://esm.sh/preact@10" in notes
    assert "plotly.js-dist-min@2" in notes


def test_frontend_notes_replace_rather_than_append():
    """apps_primer appends, which is right for extra guidance and wrong
    here: a vendoring embedder would be correcting a block that says
    'copy this exactly' and names a CDN — leaving the wrong instruction
    first AND more emphatic."""
    from nontainer.adapters.render import apps_notes

    notes = apps_notes(
        AppsConfig(frontend_notes="Charts: <script src='vendor/plotly.min.js'>")
    )
    assert "vendor/plotly.min.js" in notes
    assert "esm.sh" not in notes.split("Browser SCRIPTS")[0]
    assert "plotly.js-dist-min@2" not in notes


def test_frontend_notes_can_be_omitted_entirely():
    """What goes is SUPPLY: the hosts, the versions, the import block.
    `preactHooks` stays — it is the evidenced example in the
    anti-guessing rule, which lives in the template."""
    from nontainer.adapters.render import apps_notes

    notes = apps_notes(AppsConfig(frontend_notes=""))
    assert "esm.sh/preact" not in notes
    assert "plotly.js-dist-min" not in notes
    assert "scattergeo" not in notes
    # The DEFAULT CHOICE goes with them: an embedder that omits the
    # block is not left being told plain DOM is the better option.
    assert "MOST RELIABLE" not in notes
    assert "RELATIVE urls" in notes  # shape guidance stays


SHAPE_GUIDANCE = (
    # NOT "plain DOM is MOST RELIABLE" -- that is a default-CHOICE
    # opinion, and it moved into the replaceable block. It contradicts
    # an embedder that vendors a component library and wants every app
    # to look like it came from the same place.
    "fetch('api/scores')",  # relative urls
    "fetch('/api/x')",  # ... and the absolute form to avoid
    "<script src>",  # don't swap a named import for a script tag
    "never guess a global",  # ... or for an invented global
    "preactHooks",  # the evidenced example
)
"""Every claim the docs make about what survives a frontend_notes
override. Listed once, so the assertion cannot quietly drift to a
convenient subset — which is how the guessed-global rule shipped inside
the REPLACEABLE block while three docs said it was in the template."""


@pytest.mark.parametrize("fn", [None, "", "Use vendor/mui.js.", "x"])
def test_shape_guidance_survives_every_frontend_notes_setting(fn):
    """Shape guidance is true wherever the bytes come from, and agents
    get it wrong often enough that no embedder should be able to lose it
    by accident. The anti-guessing rule matters MOST on the replaced
    path: `vendor/mui.js` gives an agent no URL to anchor on, so
    `window.MUI` from memory is the likely next move."""
    from nontainer.adapters.render import apps_notes

    notes = apps_notes(AppsConfig(frontend_notes=fn))
    missing = [g for g in SHAPE_GUIDANCE if g not in notes]
    assert not missing, f"lost with frontend_notes={fn!r}: {missing}"


def test_an_empty_script_allowlist_reads_as_a_rule_not_a_bug():
    """The air-gapped shape. Listing nothing after 'may only load from
    these hosts:' leaves a dangling colon, which reads as a broken
    prompt rather than a policy."""
    from nontainer.adapters.render import apps_notes

    notes = apps_notes(AppsConfig(script_hosts=()))
    assert "ONLY from this app itself" in notes
    assert "https://esm.sh" not in notes and "cdn.jsdelivr.net" not in notes
    assert "these hosts (enforced by test_app AND published serving):\n\n" not in notes


def test_the_default_block_is_importable_for_extending():
    """An embedder adding a house library shouldn't have to retype the
    Preact block to keep it."""
    from nontainer.adapters.render import DEFAULT_FRONTEND_NOTES, apps_notes

    notes = apps_notes(
        AppsConfig(frontend_notes=DEFAULT_FRONTEND_NOTES + "\nAlso: vendor/house.mjs.")
    )
    assert "https://esm.sh/preact@10" in notes
    assert "vendor/house.mjs" in notes


def test_positional_construction_matches_0_3_3():
    """frontend_notes is declared LAST. Inserting it mid-dataclass would
    silently rebind the sixth positional: static_assets would land in
    frontend_notes, the assets would stop serving, and rendering the
    notes would then AttributeError on a mapping."""
    cfg = AppsConfig(5.0, 10_000_000, 2_000_000, ("esm.sh",), "primer", {"vendor": "."})
    assert cfg.static_assets == {"vendor": "."}
    assert cfg.frontend_notes is None


def test_the_default_frontend_choice_is_the_embedders():
    """ "Plain DOM is the MOST RELIABLE choice" was written when the
    alternative was Preact over a CDN. For an embedder that vendors a
    component library and wants a consistent look across apps, it is
    exactly wrong -- and it was the more emphatic sentence, so it won.
    """
    from nontainer.adapters.render import apps_notes

    default = apps_notes(AppsConfig())
    assert "MOST RELIABLE" in default  # unchanged for a plain install

    house = apps_notes(AppsConfig(frontend_notes="Components: MUI, always."))
    assert "MOST RELIABLE" not in house  # no longer argued with
    assert "Components: MUI, always." in house
    # ... and the shape rules are untouched either way
    for notes in (default, house):
        assert "fetch('api/scores')" in notes
        assert "never guess a global" in notes


REPLACEABLE_CONTENT = (
    "MOST RELIABLE",  # the default CHOICE of approach
    "esm.sh/preact",  # ... and the libraries that choice implies
    "plotly.js-dist-min",
    "scattergeo",
)
"""The mirror of SHAPE_GUIDANCE: everything an override REPLACES.

Together the two tuples are this module's statement of the split, in one
place instead of scattered across a docstring, two docs and a changelog
— which is how "plain DOM is most reliable" came to be documented as
surviving an override while the code had already moved it."""


def test_the_split_is_exactly_these_two_lists():
    """Whatever is replaceable must vanish on override, and whatever is
    shape must not. A claim that drifts between the two shows up here
    before it reaches a docstring."""
    from nontainer.adapters.render import apps_notes

    default = apps_notes(AppsConfig())
    overridden = apps_notes(AppsConfig(frontend_notes="HOUSE: use our kit."))

    for item in REPLACEABLE_CONTENT:
        assert item in default, f"{item!r} missing from the default block"
        assert item not in overridden, f"{item!r} survived an override"
    for item in SHAPE_GUIDANCE:
        assert item in default and item in overridden, f"{item!r} is not universal"


def test_the_template_does_not_carry_the_default_choice():
    """Structural: the sentence lives in DEFAULT_FRONTEND_NOTES, not in
    the always-on template. Asserted against the source so a future edit
    cannot quietly move it back and re-contradict an embedder."""
    from nontainer.adapters.render import (
        _APPS_NOTES_TEMPLATE,
        DEFAULT_FRONTEND_NOTES,
    )

    assert "MOST RELIABLE" in DEFAULT_FRONTEND_NOTES
    assert "MOST RELIABLE" not in _APPS_NOTES_TEMPLATE
