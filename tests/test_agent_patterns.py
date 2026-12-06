"""Regression tests for things agents actually do — the documented
conventions and the common footguns, exercised end to end.
"""

import pytest

from nontainer import PythonConfig, Workspace
from nontainer.providers import KvgitProvider


@pytest.fixture
def ws():
    w = Workspace(KvgitProvider.open(None, session="s1"))
    yield w
    w.close()


# -- the flagship convention: reusable code in helpers/, imported later --


def test_helpers_import_across_calls(ws):
    # write a helper module in one call, import it in a later call
    ws.files.write("helpers/mathx.py", "def double(x):\n    return x * 2\n")
    r = ws.run_python("from helpers.mathx import double\nprint(double(21))")
    assert r, r.error
    assert r.stdout.strip() == "42"


def test_helpers_authored_by_agent_then_used(ws):
    # the agent writes the helper via run_python itself (open + write)
    ws.run_python(
        "import os\n"
        "os.makedirs('helpers', exist_ok=True)\n"
        "with open('helpers/greet.py', 'w') as f:\n"
        "    f.write('def hi(n):\\n    return f\"hi {n}\"\\n')"
    )
    r = ws.run_python("from helpers.greet import hi\nprint(hi('ada'))")
    assert r, r.error
    assert r.stdout.strip() == "hi ada"


# -- runaway code is bounded, not a hang --------------------------------


def test_runaway_loop_is_bounded():
    w = Workspace(
        KvgitProvider.open(None, session="loop"),
        python=PythonConfig(tick_limit=50_000),
    )
    r = w.run_python("while True:\n    pass")
    assert not r  # an error result, NOT a hang
    assert r.error is not None
    w.close()


def test_unbounded_recursion_is_a_result_not_a_crash(ws):
    r = ws.run_python("def f(n):\n    return f(n + 1)\nf(0)")
    assert not r
    assert r.error is not None  # RecursionError surfaced as a result


# -- shared cwd across the two tools ------------------------------------


def test_python_given_a_cwd_opens_relative_paths_there(ws):
    ws.terminal("mkdir -p proj && cd proj && echo hi > note.txt")
    r = ws.run_python("print(open('note.txt').read().strip())", cwd="proj")
    assert r, r.error
    assert r.stdout.strip() == "hi"


def test_python_relative_write_visible_to_terminal_in_the_same_cwd(ws):
    ws.terminal("mkdir -p out")
    ws.run_python("open('made.txt', 'w').write('by python')", cwd="out")
    r = ws.terminal("cat made.txt", cwd="out")
    assert r, r.stderr
    assert r.stdout.strip() == "by python"
    assert ws.files.exists("/workspace/out/made.txt")


# -- unicode round-trips through files, print, and json -----------------


def test_unicode_file_round_trip(ws):
    ws.run_python("open('u.txt', 'w', encoding='utf-8').write('café ☕ 日本')")
    r = ws.run_python("print(open('u.txt', encoding='utf-8').read())")
    assert r, r.error
    assert r.stdout.strip() == "café ☕ 日本"


def test_unicode_through_terminal_and_json(ws):
    r = ws.run_python(
        "import json\nprint(json.dumps({'city': 'São Paulo'}, ensure_ascii=False))"
    )
    assert r, r.error
    assert "São Paulo" in r.stdout
    # and the same content survives a shell round-trip
    ws.terminal("echo 'Zürich' > city.txt")
    r = ws.terminal("cat city.txt")
    assert r.stdout.strip() == "Zürich"


# -- malformed code is a legible result, never a host exception ---------


def test_syntax_error_is_a_result(ws):
    r = ws.run_python("def broken(:\n    pass")
    assert not r
    assert r.error is not None  # SyntaxError reported, not raised to the host


def test_top_level_await_is_a_result(ws):
    """sandtrap rejects it at compile time; that came back raised out of
    run_python rather than as the script's error."""
    r = ws.run_python("x = 1\nawait f()")
    assert "SyntaxError" in r.error and "top-level await" in r.error


def test_a_package_the_agent_wrote_imports_and_runs(ws):
    """A package's own modules import from it, as `tern/cli.py` reads
    `__version__` off `tern`: refused as "Import of 'tern' is not
    allowed" until sandtrap 0.4.1."""
    ws.files.write("tern/__init__.py", '__version__ = "0.1.0"\n')
    ws.files.write(
        "tern/cli.py",
        "from tern import __version__\n\ndef main():\n    print(__version__)\n",
    )
    r = ws.run_python("import tern\nfrom tern.cli import main\nmain()")
    assert r.error is None, r.error
    assert r.stdout == "0.1.0\n"
    t = ws.terminal('python -c "from tern.cli import main; main()"')
    assert t.exit_code == 0, t.stdout + t.stderr
    assert t.stdout == "0.1.0\n"


def test_traceback_points_at_the_offending_line(ws):
    r = ws.run_python("a = 1\nb = 2\nc = a / 0\n")
    assert not r
    assert "ZeroDivisionError" in r.error
    assert "line 3" in r.error  # the actual failing line, for the repair loop
