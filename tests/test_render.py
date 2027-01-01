"""Result rendering, tool-exposure heuristic, and tool descriptions."""

import pytest

from nontainer import PythonConfig, Workspace
from nontainer.adapters.render import (
    render_python,
    render_terminal,
    resolve_tools_mode,
    terminal_description,
)
from nontainer.providers import KvgitProvider
from nontainer.runtime import Runtime
from nontainer.workspace import PythonResult, TerminalResult


def make_ws(**kwargs) -> Workspace:
    return Workspace(KvgitProvider.open(None, session="s1"), **kwargs)


# -- rendering ---------------------------------------------------------------


def test_render_terminal_success():
    assert render_terminal(TerminalResult(stdout="hi\n", exit_code=0)) == "hi"


def test_render_terminal_failure_and_truncation():
    out = render_terminal(
        TerminalResult(stdout="part", exit_code=1, stderr="boom", truncated=True)
    )
    assert "[exit code 1]" in out
    assert "[stderr]\nboom" in out
    assert "[output truncated]" in out


# -- a failed script's stderr, as the terminal tool shows it ----------------
#
# A failed script reports on [stderr] exactly what reached stderr
# unredirected: the failing final command's own diagnostic, named once,
# or nothing when it failed silently or its stderr was redirected.


@pytest.fixture
def tool_ws():
    from nontainer.wsgit import register_wsgit

    w = make_ws()
    register_wsgit(w)
    w.files.fs.write("/workspace/somefile", b"one\ntwo\nthree\nfour\n")
    yield w
    w.close()


def _terminal(w, command):
    from nontainer.adapters.tools import Toolset

    out = Toolset(w).terminal(command)
    assert out.is_error
    return out.text


_LS_MISSING = "ls: cannot access '/workspace/app': No such file or directory"
_REPRO = "cat somefile | head -3; echo ----; ls /workspace /workspace/app"


def test_terminal_merged_stderr_appears_once_in_stdout(tool_ws):
    assert _terminal(tool_ws, _REPRO + " 2>&1") == (
        f"one\ntwo\nthree\n----\n/workspace:\nsomefile\n{_LS_MISSING}\n[exit code 2]"
    )


def test_terminal_stderr_appears_once_named_once(tool_ws):
    assert _terminal(tool_ws, _REPRO) == (
        "one\ntwo\nthree\n----\n/workspace:\nsomefile\n"
        f"[exit code 2]\n[stderr]\n{_LS_MISSING}"
    )


def test_terminal_discarded_stderr_is_not_shown(tool_ws):
    assert _terminal(tool_ws, "ls /workspace/app 2>/dev/null") == "[exit code 2]"


def test_terminal_stderr_written_to_a_file_is_not_shown(tool_ws):
    assert _terminal(tool_ws, "ls /workspace /workspace/app 2>err.txt") == (
        "/workspace:\nsomefile\n[exit code 2]"
    )
    assert tool_ws.files.fs.read("/workspace/err.txt").decode() == _LS_MISSING + "\n"


def test_terminal_silent_failures_show_only_the_exit_code(tool_ws):
    assert _terminal(tool_ws, "grep -r zebra .") == "[exit code 1]"
    assert _terminal(tool_ws, "test -f /nope") == "[exit code 1]"


def test_terminal_earlier_failure_stays_in_the_output(tool_ws):
    assert _terminal(tool_ws, "cat nope; grep -r zebra .") == (
        "cat: nope: No such file or directory\n[exit code 1]"
    )


def test_terminal_ws_git_usage_keeps_its_name(tool_ws):
    from nontainer.wsgit import _USAGE

    assert _terminal(tool_ws, "ws-git") == (
        f"[exit code 2]\n[stderr]\nws-git: {_USAGE.rstrip()}"
    )


def test_terminal_parse_error_is_unchanged(tool_ws):
    out = _terminal(tool_ws, "echo 'unterminated")
    assert out.startswith("[exit code 2]\n[stderr]\nparse error: ")


def test_render_python_never_renders_namespace():
    """Not the values, and not the names either — the agent wrote them."""
    r = PythonResult(stdout="", namespace={"ui": {"secret": list(range(1000))}})
    out = render_python(r)
    assert "secret" not in out
    assert "ui" not in out
    assert "namespace" not in out


def test_render_python_confirms_a_silent_run():
    """Bindings alone are not output, so the success signal must show —
    it used to be masked by the namespace note."""
    r = PythonResult(stdout="", namespace={"df": [1, 2], "n": 2})
    assert render_python(r) == "(no output; success)"


def test_render_python_namespace_does_not_mask_real_output():
    r = PythonResult(stdout="42\n", namespace={"n": 42})
    assert render_python(r) == "42"


def test_render_python_error():
    out = render_python(PythonResult(stdout="x", error="Traceback...ZeroDivision"))
    assert "[error]" in out and "ZeroDivision" in out


# -- exposure heuristic --------------------------------------------------------


def test_auto_mode_split_when_cache_enabled():
    ws = make_ws()  # cache on by default
    assert resolve_tools_mode(ws, "auto") == "split"
    ws.close()


def test_auto_mode_terminal_when_plain():
    ws = make_ws(cache=False)
    assert resolve_tools_mode(ws, "auto") == "terminal"
    ws.close()


def test_auto_mode_split_when_host_objects():
    ws = make_ws(cache=False, python=PythonConfig(host_objects={"db": {"x": 1}}))
    assert resolve_tools_mode(ws, "auto") == "split"
    ws.close()


def test_explicit_mode_wins():
    ws = make_ws()
    assert resolve_tools_mode(ws, "terminal") == "terminal"
    ws.close()


# -- tool descriptions ---------------------------------------------------------


def test_terminal_description_mentions_cache_only_when_terminal_only():
    ws = make_ws()
    assert "cache" not in terminal_description(ws, split=True)
    assert "cache" in terminal_description(ws, split=False)
    ws.close()


def test_terminal_description_includes_apps_contract():
    ws = make_ws()
    plain = terminal_description(ws, split=True, apps=False)
    with_apps = terminal_description(ws, split=True, apps=True)
    assert "def get(req)" not in plain
    for marker in (
        "def get(req)",
        "HttpError",
        "ws-curl $APP_ORIGIN/api/scores",
        "RELATIVE urls",
        "traceback and\nprints come back on stderr",
        "READ-ONLY",
    ):
        assert marker in with_apps, marker
    assert "api.log" not in with_apps
    ws.close()


def test_mounted_app_guide_replaces_only_default_examples(tmp_path):
    from nontainer import skills
    from nontainer.apps import AppsConfig

    guide = tmp_path / "building-apps"
    guide.mkdir()
    source = guide / "SKILL.md"
    source.write_text("App reference")
    ws = make_ws(root="/jobs", mounts=skills.mounts(guide, root="/jobs"))
    try:
        guided = terminal_description(ws, split=True, apps=True)
        assert "/jobs/skills/building-apps/SKILL.md" in guided
        assert "def get(req)" not in guided and "preact@10" not in guided
        cfg = AppsConfig(
            handler_example="Handler at __WS__/app/api/x.py",
            frontend_notes="Use our components",
            apps_primer="Host instructions",
            script_hosts=("scripts.example",),
            readonly_handlers=True,
        )
        custom = terminal_description(ws, split=False, apps=cfg)
        assert "Handler at /jobs/app/api/x.py" in custom
        assert "Use our components" in custom and "Host instructions" in custom
        assert "scripts.example" in custom and "Every handler has a READ-ONLY" in custom

        source.write_text("")
        fallback = terminal_description(ws, split=True, apps=True)
        assert "building-apps" not in fallback
        assert "def get(req)" in fallback and "preact@10" in fallback
        assert len(guided) < len(fallback)
        for desc in (guided, custom, fallback):
            assert "verify its data and interactions with test_app" in desc
            assert "Skip test_app for headless jobs" in desc
            assert desc.count("ws-pytest --help") == 1
            assert desc.count("ws-vitest --help") == 1
    finally:
        ws.close()


def test_shared_backend_code_lives_under_app():
    """A publication carries app/ and nothing else, so the advice the
    agent gets about where shared handler code goes has to point
    there. helpers/ stays the answer where there is no app to
    publish."""
    from nontainer.adapters.render import apps_notes, python_description

    notes = apps_notes(root="/workspace")
    assert "/workspace/app/api/_data.py" in notes
    assert "from app.api._data import load" in notes
    # the claim the _-prefixed line already contradicted
    assert "imports between" not in notes

    ws = make_ws()
    with_apps = python_description(ws, apps=True)
    assert "from app.api._mymod import fn" in with_apps
    plain = python_description(ws)
    assert "app/api/" not in plain
    assert "from helpers import mymod" in plain
    ws.close()


def test_apps_notes_derive_from_config():
    """The script-host sentence states what the walls actually enforce,
    and apps_primer (embedder guidance) lands at the end — the agent is
    never taught an allowlist the config has replaced."""
    from nontainer.adapters.render import apps_notes
    from nontainer.apps import AppsConfig

    assert "esm.sh, unpkg.com" in apps_notes()  # defaults

    cfg = AppsConfig(
        script_hosts=("esm.corp.internal",),
        apps_primer="Design system: import from 'https://esm.corp.internal/@acme/ds@3'",
    )
    notes = apps_notes(cfg)
    assert "esm.corp.internal" in notes
    assert "unpkg.com" not in notes
    assert notes.rstrip().endswith("'https://esm.corp.internal/@acme/ds@3'")


def test_terminal_description_carries_apps_config():
    """The adapter path: an AppRuntime's config (not a bare bool) flows
    into the terminal description."""
    from nontainer.apps import AppsConfig

    ws = make_ws()
    cfg = AppsConfig(script_hosts=("esm.corp.internal",), apps_primer="HOUSE RULES")
    desc = terminal_description(ws, split=True, apps=cfg)
    assert "esm.corp.internal" in desc
    assert "HOUSE RULES" in desc
    ws.close()


def test_apps_notes_teach_curl_only_where_it_exists():
    """curl is an injected terminal command, so it exists only where
    the executor honors those. Teaching it to an agent running real
    bash costs turns: the primer promises a tool, the shell answers
    'command not found', and the agent debugs the app instead."""
    from nontainer.adapters.render import apps_notes

    with_curl = apps_notes(commands=True)
    assert "ws-curl $APP_ORIGIN/api/scores?limit=3" in with_curl
    assert "no curl here" not in with_curl

    without = apps_notes(commands=False)
    assert "ws-curl" not in without
    assert "ws-pytest" not in without and "ws-vitest" not in without
    assert "There is no curl here" in without
    # steered to the path that exists, and warned off the one that
    # looks equivalent but isn't (direct calls skip the read-only GET)
    assert "test_app" in without
    assert "read-only filesystem" in without

    for notes in (with_curl, without):
        assert "__CURL_NOTE__" not in notes


def test_terminal_description_gates_curl_on_the_executor():
    """End to end: the capability rides from the executor through the
    workspace into the tool description the agent actually reads."""
    pytest.importorskip("dud")
    from nontainer.executor_dud import DudExecutor

    local = Workspace(KvgitProvider.open(None, session="primer-local"))
    try:
        assert local.runtime.supports_commands is True
        assert "ws-curl $APP_ORIGIN/api/scores?limit=3" in terminal_description(
            local, apps=True, split=False
        )
    finally:
        local.close()

    guest = Workspace(
        KvgitProvider.open(None, session="primer-guest"),
        executor=DudExecutor(backend="subprocess"),
    )
    try:
        assert guest.runtime.supports_commands is False
        # The dud rung ferries ws-* verbs: the primer teaches the
        # portable spelling instead of the no-curl note.
        assert guest.runtime.supports_ws_verbs is True
        desc = terminal_description(guest, apps=True, split=False)
        assert "ws-curl $APP_ORIGIN/api/scores?limit=3" in desc
        assert "There is no curl here" not in desc
    finally:
        guest.close()


def test_unknown_executors_keep_the_historical_default():
    """A third-party executor predating the flag keeps curl in its
    primer — losing it silently would be the worse failure."""

    class OldExecutor:
        pass

    ws = Workspace.__new__(Workspace)
    ws._runtime = Runtime.__new__(Runtime)
    ws._runtime._executor = OldExecutor()
    assert ws.runtime.supports_commands is True


def test_injected_names_carry_the_import_spelling():
    """A bare name is right where the code is a REPL and wrong in a
    module, so the line that names the injected objects also names the
    spelling that works everywhere."""
    from nontainer.adapters.render import python_description

    class Db:
        def query(self):
            return []

    ws = make_ws(python=PythonConfig(host_objects={"db": Db()}))
    desc = python_description(ws)
    assert "injected objects available by name: db" in desc
    assert "from host import db" in desc
    ws.close()


def test_apps_notes_offer_the_import_to_a_shared_module():
    """The recommendation stays arguments — that is what a test can call
    with a fake — but a module that wants the ambient object is told how
    to reach it instead of being left with the NameError."""
    from nontainer.adapters.render import apps_notes

    notes = apps_notes()
    assert "def load(db, limit)" in notes  # still the recommendation
    assert "from host import db" in notes


def test_frontend_tests_are_never_offered_a_home_under_app():
    """app/ is what publishes, so a .test.js there ships with the app.
    The tool descriptions name one home for a frontend test: tests/."""
    from nontainer.adapters.tools import Toolset
    from nontainer.apps import enable_apps

    with make_ws() as ws:
        app = enable_apps(ws)
        for mode in ("split", "terminal"):
            tools = Toolset(ws, apps=app, tools=mode)
            text = tools.description("terminal")
            if tools.split:
                text += tools.description("run_python")
            assert "beside the module" not in text
            assert "tests/<name>.test.js" in text
            assert text.count("ws-pytest --help") == 1
            assert text.count("ws-vitest --help") == 1


def test_each_test_tier_is_one_pointer_at_its_help():
    """The contract for writing a test is in `ws-pytest --help` /
    `ws-vitest --help`, which the agent reads when it needs it. The
    descriptions ride on every request, so they name the verb, the
    directory and the help, and stop there."""
    from nontainer.adapters.render import apps_notes

    notes = apps_notes()
    assert "ws-pytest --help" in notes and "ws-vitest --help" in notes
    # the details that used to be re-stated here live in the help now
    for detail in ("MagicMock", "stubFetch", "describe/it/expect"):
        assert detail not in notes, detail


@pytest.mark.parametrize("split", [False, True])
def test_search_guidance_allows_follow_up_reads(split):
    from nontainer.adapters.render import python_description, toolkit_instructions

    ws = make_ws()
    term = terminal_description(ws, split=split, apps=True)
    surfaces = [term, toolkit_instructions(ws, split=split, turn_commits=False)]
    if split:
        surfaces.append(python_description(ws, apps=True))
    ws.close()
    assert "Batch independent commands" in term
    assert "focused search" in term
    assert "truncated search" in term
    for text in surfaces:
        assert "call per model reply" not in text.lower()
        assert "Wait for results" in text


def test_suggested_search_keeps_both_file_types_and_supports_a_focused_read(tool_ws):
    from nontainer.adapters.tools import Toolset

    tools = Toolset(tool_ws)
    command = "grep -rn 'name' src --include='*.py' --include='*.js'"
    assert command in tools.description("terminal")
    for ext in ("py", "js", "md"):
        tools.file_write(f"src/a.{ext}", "before\nname\nafter\n")
    result = tools.terminal(command)
    assert sorted(result.text.splitlines()) == ["src/a.js:2:name", "src/a.py:2:name"]
    assert tools.terminal("sed -n '2,2p' src/a.py").text == "name"


@pytest.mark.parametrize("mode", ["terminal", "split"])
def test_standalone_test_commands_are_discoverable_in_either_mode(mode):
    from nontainer.adapters.tools import Toolset
    from nontainer.wspytest import register_wspytest

    with make_ws() as ws:
        register_wspytest(ws)
        tools = Toolset(ws, tools=mode)
        text = tools.description("run_python" if tools.split else "terminal")
        assert "ws-pytest --help" in text
        assert "ws-vitest --help" not in text


@pytest.mark.parametrize("guided", [True, False])
def test_endpoint_examples_use_the_same_environment_as_test_app(guided):
    from nontainer.adapters.render import apps_notes
    from nontainer.apps import AppsConfig

    config = AppsConfig(test_environment="qa", static_assets={"vendor": "."})
    text = apps_notes(config, guided=guided)
    assert "ws-curl --env qa $APP_ORIGIN/api/scores" in text
    assert "ws-curl $APP_ORIGIN/api/" not in text
    assert "Plain ws-curl uses live data" in text
    assert "ws-curl" not in apps_notes(config, guided=guided, commands=False)


def test_test_app_description_names_every_action_the_driver_runs():
    """The description is what the model has to go on. An action the
    driver runs but the description leaves out is one an agent meets
    only in a skill, and then doubts: `goto` was missing, and an agent
    checking a video seeked the player page instead of the composition
    because nothing it had been told said it could leave index.html.
    Read from the driver's own dispatch, so a new action cannot land
    undescribed."""
    import re
    from pathlib import Path

    from nontainer.adapters.render import test_app_description

    driver = (
        Path(__file__).resolve().parents[1]
        / "nontainer"
        / "apps"
        / "driver_playwright.py"
    )
    actions = set(re.findall(r'(?:if|elif) "([a-z]+)" in action', driver.read_text()))
    assert {"click", "goto", "screenshot", "wait"} <= actions  # the scan works
    desc = test_app_description(root="/workspace")
    missing = sorted(a for a in actions if f'{{"{a}"' not in desc)
    assert not missing, f"test_app description leaves out: {missing}"
    assert "starts on index.html" in desc


def test_test_app_description_spells_paths_from_the_workspace_root():
    """The app's path is one the agent types into the terminal, so
    test_app spells it the way the terminal's own notes do — `/app` is
    not a path that exists."""
    from nontainer.adapters.render import test_app_description

    desc = test_app_description(root="/workspace")
    assert "under /workspace/app in a headless browser" in desc
    assert "under /app " not in desc

    ws = make_ws(root="/work")
    assert "under /work/app in a headless browser" in test_app_description(ws)
    ws.close()


def test_test_app_description_says_what_comes_back():
    """Nothing is saved, so the description says where the captures and
    errors are instead: in the result, with the whole log behind
    `log: true`."""
    from nontainer.adapters.render import test_app_description

    desc = test_app_description(root="/workspace")
    assert "nothing is saved to the workspace" in desc
    assert "listed with its handler's error" in desc
    assert '"log": true' in desc
    assert "api.log" not in desc and "screenshots/" not in desc


def test_handler_example_is_the_embedders_where_the_store_differs():
    """The example is what an agent copies, so an embedder whose
    handlers must use a different store replaces it rather than
    correcting it from a primer underneath."""
    from nontainer.adapters.render import apps_notes
    from nontainer.apps import AppsConfig

    default = apps_notes(AppsConfig())
    # the default block, verbatim: it reads a file publishing carries
    assert 'open("/workspace/app/data/scores.json")' in default

    house = apps_notes(
        AppsConfig(
            handler_example=(
                "Handlers export verb functions; example "
                "__WS__/app/api/notes.py:\n\n"
                "    from host import db\n\n"
                "    def get(req):\n"
                "        return {'notes': db.list()}\n"
            )
        )
    )
    assert "/workspace/app/api/notes.py" in house  # __WS__ substituted
    assert "db.list()" in house
    assert "app/data/scores.json" not in house
    # nontainer's own contract is untouched either way
    for notes in (default, house):
        assert "ONLY verb functions" in notes
        assert "HttpError(404, 'msg')" in notes
        assert "READ-ONLY" in notes
        assert "A published app is a snapshot of /workspace/app" in notes
        assert "__HANDLER_EXAMPLE__" not in notes
        assert "__READONLY_RULE__" not in notes

    empty = apps_notes(AppsConfig(handler_example=""))
    assert "def get(req)" not in empty
    assert "ONLY verb functions" in empty


def test_the_notes_say_which_handlers_are_read_only():
    from nontainer.adapters.render import apps_notes
    from nontainer.apps import AppsConfig

    default = apps_notes(AppsConfig())
    assert "GET handlers have a READ-ONLY filesystem and cache" in default
    assert "whatever the verb" not in default

    policy = apps_notes(AppsConfig(readonly_handlers=True))
    assert "Every handler has a READ-ONLY filesystem and cache" in policy
    assert "GET handlers have" not in policy
    # the example is the same either way: it writes nothing
    assert 'open("/workspace/app/data/scores.json")' in policy


def test_the_default_handler_example_keeps_no_state_a_publication_drops():
    """A publication carries the files under app/ and no cache, and its
    handlers are read-only for every verb, so an example that kept state
    in cache verified green while authoring and answered [] and 500 once
    published. The default reads a file under app/ and writes nothing."""
    from nontainer.adapters.render import DEFAULT_HANDLER_EXAMPLE

    assert "cache" not in DEFAULT_HANDLER_EXAMPLE
    assert "def post" not in DEFAULT_HANDLER_EXAMPLE
    assert '"w"' not in DEFAULT_HANDLER_EXAMPLE
    assert "__WS__/app/data/" in DEFAULT_HANDLER_EXAMPLE


def test_the_termish_terminal_says_there_is_no_node():
    """Agents probe for `node` with `which` and `node --version`; the
    termish shell has none, and says where JavaScript runs instead --
    only the routes this session has."""
    from nontainer.apps import AppsConfig, enable_apps

    ws = Workspace(KvgitProvider.open(None, session="no-node"))
    try:
        plain = terminal_description(ws, split=True)
        assert "There is no `node`, `npm` or `npx`." in plain
        assert "ws-vitest" not in plain.split("no `node`")[1].split("\n")[0]
        enable_apps(ws, AppsConfig())  # registers ws-vitest
        with_apps = terminal_description(ws, split=True, apps=True)
        line = next(x for x in with_apps.splitlines() if "no `node`" in x)
        assert "`ws-vitest` runs JavaScript modules" in line
        assert "test_app runs a page" in line
    finally:
        ws.close()


def test_an_injected_node_is_not_denied():
    """An embedder can inject `node` as a command of its own; the note
    names only what is missing."""
    ws = Workspace(
        KvgitProvider.open(None, session="has-node"),
        commands={"node": lambda ctx: None},
    )
    try:
        desc = terminal_description(ws, split=True)
        assert "There is no `npm` or `npx`." in desc
        assert "no `node`" not in desc
    finally:
        ws.close()
    every = Workspace(
        KvgitProvider.open(None, session="has-all"),
        commands={n: (lambda ctx: None) for n in ("node", "npm", "npx")},
    )
    try:
        assert "There is no `" not in terminal_description(every, split=True)
    finally:
        every.close()


def test_a_real_shell_is_not_told_there_is_no_node():
    """The dud rung's terminal is bash in a guest with an image of its
    own: whether it has node is the image's business."""
    pytest.importorskip("dud")
    from nontainer.executor_dud import DudExecutor

    guest = Workspace(
        KvgitProvider.open(None, session="no-node-guest"),
        executor=DudExecutor(backend="subprocess"),
    )
    try:
        assert "no `node`" not in terminal_description(guest, split=True)
    finally:
        guest.close()


def test_the_sessions_description_says_paths_is_a_view_not_a_share():
    """Delegates handed `paths` read it as the files they owned, and were
    asked to run checks that needed files outside it."""
    from nontainer.adapters.render import SESSIONS_DESCRIPTION

    assert "It is a view, not a share of the work" in SESSIONS_DESCRIPTION
    assert "end-to-end check" in SESSIONS_DESCRIPTION
    assert "normally commits" in SESSIONS_DESCRIPTION
    assert 'Use action="result"' in SESSIONS_DESCRIPTION
