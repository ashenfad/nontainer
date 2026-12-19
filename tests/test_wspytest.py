"""The ws-pytest runner: what it collects, what it reports, and how a
failure reads.

The runner is the record (``TestReport``); ``render_report`` is the
only thing that turns it into pytest's text. Both are exercised here
at the module level, on a workspace scripted per test — the terminal
verb and the cross-rung conformance live beside this.
"""

import shlex

import pytest

from nontainer import Workspace
from nontainer.providers import KvgitProvider
from nontainer.wspytest import _sep, render_report, run_pytest


@pytest.fixture
def ws():
    w = Workspace(KvgitProvider.open(None, session="wspytest"))
    try:
        yield w
    finally:
        w.close()


def write(ws, rel, text):
    ws.files.fs.write(f"/workspace/{rel}", text.encode())


def test_a_passing_and_a_failing_test_are_both_reported(ws):
    write(
        ws,
        "tests/test_math.py",
        "def test_ok():\n"
        "    assert 1 + 1 == 2\n"
        "\n"
        "\n"
        "def test_bad():\n"
        "    assert 1 + 1 == 3, 'arithmetic moved'\n",
    )
    report = run_pytest(ws)

    assert report.collected == 2
    assert report.passed == 1
    assert report.failed == 1
    assert report.exit_code == 1
    assert not report.ok
    assert not report
    names = [o.name for o in report.outcomes]
    assert names == ["tests/test_math.py::test_ok", "tests/test_math.py::test_bad"]
    bad = report.outcomes[1]
    assert bad.status == "failed"
    assert bad.message == "AssertionError: arithmetic moved"
    assert bad.line == 6
    assert bad.traceback == (
        "tests/test_math.py:6: in test_bad\n"
        "    assert 1 + 1 == 3, 'arithmetic moved'\n"
        "E   AssertionError: arithmetic moved"
    )


def test_an_all_green_run_exits_zero(ws):
    write(ws, "tests/test_ok.py", "def test_one():\n    assert True\n")
    report = run_pytest(ws)
    assert report.ok
    assert report
    assert report.exit_code == 0
    assert report.passed == 1


def test_no_tests_collected_is_exit_five(ws):
    write(ws, "notes.md", "nothing to run here\n")
    report = run_pytest(ws)
    assert report.collected == 0
    assert report.exit_code == 5
    assert "no tests ran" in render_report(report)


def test_a_module_level_failure_is_a_collection_error(ws):
    write(
        ws,
        "tests/test_broken.py",
        "raise RuntimeError('module level explosion')\n"
        "\n"
        "\n"
        "def test_never():\n"
        "    assert True\n",
    )
    report = run_pytest(ws)
    assert report.exit_code == 2
    assert report.errors == 1
    assert report.collected == 0
    assert report.collection_error is not None
    assert "RuntimeError: module level explosion" in report.collection_error
    assert report.outcomes[0].frames[-1].path == "tests/test_broken.py"
    assert report.outcomes[0].frames[-1].line == 1
    text = render_report(report)
    assert "ERROR collecting tests/test_broken.py" in text
    assert "1 error during collection" in text


def test_a_syntax_error_is_a_collection_error(ws):
    write(ws, "tests/test_syntax.py", "def test_a(:\n    pass\n")
    report = run_pytest(ws)
    assert report.exit_code == 2
    assert report.errors == 1
    assert "SyntaxError" in (report.collection_error or "")


def test_a_failure_inside_a_helper_module_names_the_helper(ws):
    """The frame that matters is the one that raised, in the file that
    holds it — not the test that called into it."""
    write(
        ws,
        "app/api/_lib.py",
        "def load(db):\n    raise ValueError('no db: ' + str(db))\n",
    )
    write(
        ws,
        "tests/test_lib.py",
        "from app.api._lib import load\n\n\ndef test_load():\n    load(None)\n",
    )
    report = run_pytest(ws)
    assert report.failed == 1
    out = report.outcomes[0]
    assert out.message == "ValueError: no db: None"
    assert out.traceback == (
        "tests/test_lib.py:5: in test_load\n"
        "    load(None)\n"
        "app/api/_lib.py:2: in load\n"
        "    raise ValueError('no db: ' + str(db))\n"
        "E   ValueError: no db: None"
    )


def test_the_sandbox_frames_are_dropped(ws):
    """A report shows the agent's own files. The sandbox's gate
    wrappers sit between every pair of frames and teach nothing."""
    write(ws, "tests/test_deep.py", "def test_deep():\n    raise KeyError('k')\n")
    report = run_pytest(ws)
    assert "gates.py" not in (report.outcomes[0].traceback or "")
    assert "<sandtrap" not in (report.outcomes[0].traceback or "")


def test_tests_under_app_are_not_collected_and_say_so(ws):
    write(ws, "app/api/test_handler.py", "def test_x():\n    assert True\n")
    write(ws, "tests/test_real.py", "def test_y():\n    assert True\n")
    report = run_pytest(ws)
    assert report.collected == 1
    assert any("publishes" in note for note in report.notes)


def test_a_test_file_outside_tests_is_named_not_run(ws):
    """A vendored or copied test that cannot import must not fail the
    workspace's own suite, and must not vanish without a word either."""
    write(ws, "tests/test_ok.py", "def test_ok():\n    assert True\n")
    write(ws, "examples/test_other.py", "from app.api.missing import X\n")
    report = run_pytest(ws)
    assert report.exit_code == 0
    assert report.collected == 1
    note = next(n for n in report.notes if "outside tests/" in n)
    assert "examples/test_other.py" in note
    assert "ws-pytest /workspace/examples/test_other.py" in note


def test_the_suggested_command_runs_from_any_cwd(ws):
    write(ws, "tests/test_ok.py", "def test_ok():\n    assert True\n")
    write(ws, "examples/my demo/test_it.py", "def test_it():\n    assert True\n")
    report = run_pytest(ws, cwd="/workspace/tests")
    note = next(n for n in report.notes if "outside tests/" in n)
    argv = shlex.split(note.split("name it to run it: ", 1)[1])
    assert argv[0] == "ws-pytest"
    rerun = run_pytest(ws, argv[1:], cwd="/workspace/tests")
    assert rerun.exit_code == 0
    assert rerun.passed == 1


def test_a_test_file_outside_tests_runs_when_named(ws):
    write(ws, "test_root.py", "def test_root():\n    assert True\n")
    report = run_pytest(ws, ["test_root.py"])
    assert report.exit_code == 0
    assert report.passed == 1
    assert not any("outside tests/" in n for n in report.notes)


def test_only_stray_test_files_is_exit_five_with_the_note(ws):
    write(ws, "test_root.py", "def test_root():\n    assert True\n")
    report = run_pytest(ws)
    assert report.exit_code == 5
    assert any("test_root.py" in n for n in report.notes)


def test_a_long_list_of_stray_test_files_is_capped(ws):
    for i in range(5):
        write(ws, f"vendor/lib/test_{i}.py", "def test_x():\n    assert True\n")
    write(ws, "tests/test_ok.py", "def test_ok():\n    assert True\n")
    report = run_pytest(ws)
    note = next(n for n in report.notes if "outside tests/" in n)
    assert note.startswith("5 test file(s)")
    assert "and 2 more" in note
    assert "vendor/lib/test_3.py" not in note


def test_a_conftest_is_reported_not_ignored(ws):
    write(ws, "tests/conftest.py", "import pytest\n")
    write(ws, "tests/test_a.py", "def test_a():\n    assert True\n")
    report = run_pytest(ws)
    assert any("conftest.py is not read" in note for note in report.notes)


def test_a_test_asking_for_a_fixture_is_an_error(ws):
    write(ws, "tests/test_fix.py", "def test_needs(db):\n    assert db\n")
    report = run_pytest(ws)
    assert report.errors == 1
    assert report.exit_code == 1
    assert "fixture(s) not found: db" in (report.outcomes[0].message or "")


def test_a_test_imports_what_the_session_grants(ws):
    """The test runs in the executor the app's code runs in, so the
    grant list is the same one: a stand-in built with SimpleNamespace
    or a dataclass, and MagicMock for a collaborator."""
    write(
        ws,
        "tests/test_imports.py",
        "from dataclasses import dataclass\n"
        "from types import SimpleNamespace\n"
        "from unittest.mock import MagicMock\n"
        "\n"
        "\n"
        "@dataclass\n"
        "class Row:\n"
        "    name: str\n"
        "    score: int = 0\n"
        "\n"
        "\n"
        "def test_a_stand_in():\n"
        "    loose = SimpleNamespace(name='ann', score=3)\n"
        "    db = MagicMock()\n"
        "    db.first.return_value = Row(loose.name, loose.score)\n"
        "    assert db.first() == Row('ann', 3)\n",
    )
    report = run_pytest(ws)
    assert report.ok, report.outcomes


def test_a_test_can_name_the_exception_it_caught(ws):
    """`type(e).__name__` is how a test says which error came back, and
    it reads in the sandbox a test runs in (sandtrap >= 0.3.7)."""
    write(
        ws,
        "tests/test_names.py",
        "def test_the_name_of_what_was_raised():\n"
        "    try:\n"
        "        raise ValueError('bad key')\n"
        "    except Exception as e:\n"
        "        assert type(e).__name__ == 'ValueError'\n"
        "\n"
        "\n"
        "class Row:\n"
        "    pass\n"
        "\n"
        "\n"
        "def test_a_class_knows_its_own_name():\n"
        "    assert Row.__qualname__ == 'Row'\n",
    )
    report = run_pytest(ws)
    assert report.ok, report.outcomes


def test_a_selector_picks_one_test(ws):
    write(
        ws,
        "tests/test_pick.py",
        "def test_a():\n    assert True\n\n\ndef test_b():\n    assert False\n",
    )
    report = run_pytest(ws, ["tests/test_pick.py::test_a"])
    assert report.collected == 1
    assert report.ok


@pytest.mark.parametrize("selector", [".", "/workspace", "/workspace/"])
def test_naming_the_root_collects_the_whole_tree(ws, selector):
    """The root is a directory like any other: naming it, as ``.`` from
    it or spelled out, collects every test file under it. It read as a
    directory named ``workspace`` under the root, which wasn't there."""
    write(ws, "tests/test_a.py", "def test_a():\n    assert True\n")
    write(ws, "test_root.py", "def test_r():\n    assert True\n")
    report = run_pytest(ws, [selector], cwd="/workspace")
    assert report.exit_code == 0, report.collection_error
    assert report.collected == 2


def test_a_missing_selector_is_a_usage_error(ws):
    report = run_pytest(ws, ["tests/nope.py"])
    assert report.exit_code == 4
    assert "not found" in (report.collection_error or "")


def test_stdout_from_a_test_rides_the_report(ws):
    write(
        ws,
        "tests/test_out.py",
        "def test_talks():\n    print('hello from a test')\n",
    )
    report = run_pytest(ws)
    assert "hello from a test" in report.stdout
    assert "hello from a test" in render_report(report)


def test_the_default_rendering_is_pytest_shaped(ws):
    write(
        ws,
        "tests/test_shape.py",
        "def test_a():\n"
        "    assert True\n"
        "\n"
        "\n"
        "def test_b():\n"
        "    assert True\n"
        "\n"
        "\n"
        "def test_c():\n"
        "    assert 0\n",
    )
    text = render_report(run_pytest(ws))
    lines = text.splitlines()
    assert lines[0] == "=" * 29 + " test session starts " + "=" * 30
    assert lines[1] == "collected 3 items"
    assert lines[3] == "tests/test_shape.py ..F" + " " * 51 + "[100%]"
    assert all(len(line) == 80 for line in lines if line.startswith("="))
    assert _sep("FAILURES") in lines
    assert _sep("test_c", "_") in lines
    assert lines[-1].startswith("=") and " 1 failed, 2 passed in " in lines[-1]


def test_verbose_names_every_test(ws):
    write(
        ws,
        "tests/test_v.py",
        "def test_a():\n    assert True\n\n\ndef test_b():\n    assert 0\n",
    )
    text = render_report(run_pytest(ws), verbosity=1)
    assert any(
        line.startswith("tests/test_v.py::test_a PASSED") for line in text.splitlines()
    )
    assert any(
        line.startswith("tests/test_v.py::test_b FAILED") for line in text.splitlines()
    )


def test_quiet_drops_the_header_and_the_filenames(ws):
    write(ws, "tests/test_q.py", "def test_a():\n    assert True\n")
    text = render_report(run_pytest(ws), verbosity=-1)
    assert "test session starts" not in text
    assert "tests/test_q.py" not in text.split("in ")[0]
    assert text.splitlines()[0].startswith(".")


def test_tb_no_drops_the_failures_section(ws):
    write(ws, "tests/test_n.py", "def test_a():\n    assert 0\n")
    text = render_report(run_pytest(ws), tb="no")
    assert "FAILURES" not in text
    assert "1 failed" in text


def test_tb_long_shows_the_function_and_the_marker(ws):
    write(
        ws,
        "tests/test_l.py",
        "def test_a():\n    total = 1 + 1\n    assert total == 3\n",
    )
    text = render_report(run_pytest(ws), tb="long")
    assert "    def test_a():" in text
    assert "        total = 1 + 1" in text
    assert ">       assert total == 3" in text
    assert "E       AssertionError" in text
    assert "tests/test_l.py:3: AssertionError" in text


def test_maxfail_stops_the_run(ws):
    write(
        ws,
        "tests/test_m.py",
        "def test_a():\n"
        "    assert 0\n"
        "\n"
        "\n"
        "def test_b():\n"
        "    assert 0\n"
        "\n"
        "\n"
        "def test_c():\n"
        "    assert 0\n",
    )
    from nontainer.wspytest import Options, run_options

    report = run_options(ws, Options(maxfail=2))
    assert report.failed == 2
    assert len(report.outcomes) == 2


def test_keyword_filters_by_name(ws):
    write(
        ws,
        "tests/test_k.py",
        "def test_alpha():\n"
        "    assert True\n"
        "\n"
        "\n"
        "def test_beta():\n"
        "    assert True\n"
        "\n"
        "\n"
        "def test_alpha_beta():\n"
        "    assert True\n",
    )
    from nontainer.wspytest import Options, run_options

    assert run_options(ws, Options(keyword="alpha")).collected == 2
    assert run_options(ws, Options(keyword="alpha and beta")).collected == 1
    assert run_options(ws, Options(keyword="alpha and not beta")).collected == 1
    assert run_options(ws, Options(keyword="alpha or beta")).collected == 3


def test_a_future_import_in_a_plain_test_file_runs(ws):
    """No handler to compose, but the rule is the same: what the file
    puts first stays first, and the sandbox allows the import."""
    write(
        ws,
        "tests/test_future.py",
        '"""A module docstring."""\n'
        "\n"
        "from __future__ import annotations\n"
        "\n"
        "\n"
        "def test_annotated() -> None:\n"
        "    total: int = 1\n"
        "    assert total == 1\n"
        "\n"
        "\n"
        "def test_plain() -> None:\n"
        "    assert 1 == 2\n",
    )
    report = run_pytest(ws)
    assert report.collection_error is None, report.collection_error
    assert report.failed == 1
    assert report.errors == 0
    assert report.passed == 1
    assert report.outcomes[-1].line == 12


def test_an_absolute_selector_names_the_file_it_says(ws):
    write(ws, "tests/test_abs.py", "def test_a():\n    assert True\n")
    report = run_pytest(ws, ["/workspace/tests/test_abs.py"])
    assert report.collected == 1, report.collection_error
    assert report.outcomes[0].name == "tests/test_abs.py::test_a"
    report = run_pytest(ws, ["/workspace/tests/test_abs.py::test_a"])
    assert report.collected == 1, report.collection_error


def test_a_relative_selector_resolves_against_the_cwd(ws):
    write(ws, "tests/test_rel.py", "def test_a():\n    assert True\n")
    report = run_pytest(ws, ["test_rel.py"], cwd="/workspace/tests")
    assert report.collected == 1, report.collection_error
    assert report.outcomes[0].name == "tests/test_rel.py::test_a"


def test_a_test_name_nothing_defines_is_a_usage_error(ws):
    write(
        ws,
        "tests/test_named.py",
        "def test_a():\n    assert True\n\n\ndef test_b():\n    assert True\n",
    )
    report = run_pytest(ws, ["tests/test_named.py::test_c"])
    assert report.exit_code == 4
    assert report.collection_error == (
        "not found: tests/test_named.py::test_c\n"
        "(tests/test_named.py defines test_a, test_b)"
    )
    # A filter that matches nothing is not the same mistake.
    from nontainer.wspytest import Options, run_options

    assert run_options(ws, Options(keyword="nosuch")).exit_code == 5


def test_a_report_prints_its_own_summary_line(ws):
    """``str(report)`` is the count line, on its own.

    A caller that has to say how a run went in one line wants the
    counts and nothing else, so the report renders them itself rather
    than making every such caller reach for ``render_report`` and
    slice the last line off it.
    """
    write(
        ws,
        "tests/test_mixed.py",
        "def test_ok():\n    assert True\n\n\ndef test_bad():\n    assert False\n",
    )
    report = run_pytest(ws)

    assert str(report).startswith("1 failed, 1 passed in ")
    assert "=" not in str(report)  # the bare line, not the separator
    # and the terminal's rendering still centres that same line
    assert str(report) in render_report(report)


# --------------------------------------------------------------------
# test classes
# --------------------------------------------------------------------

CLASSES = (
    "class TestScores:\n"  # 1
    "    def test_ok(self):\n"
    "        assert 1 + 1 == 2\n"
    "\n"
    "    def test_bad(self):\n"  # 5
    "        assert 1 + 1 == 3, 'arithmetic moved'\n"
    "\n"
    "\n"
    "class Helper:\n"
    "    def test_not_a_test(self):\n"  # 10
    "        assert False\n"
    "\n"
    "\n"
    "def test_plain():\n"
    "    assert Helper()\n"
)


def test_a_test_class_runs_its_methods_and_reports_each(ws):
    write(ws, "tests/test_cls.py", CLASSES)
    report = run_pytest(ws)

    assert report.collected == 3
    assert report.passed == 2
    assert report.failed == 1
    assert report.exit_code == 1
    assert [o.name for o in report.outcomes] == [
        "tests/test_cls.py::TestScores::test_ok",
        "tests/test_cls.py::TestScores::test_bad",
        "tests/test_cls.py::test_plain",
    ]
    bad = report.outcomes[1]
    assert bad.status == "failed"
    assert bad.line == 6
    assert bad.traceback == (
        "tests/test_cls.py:6: in test_bad\n"
        "    assert 1 + 1 == 3, 'arithmetic moved'\n"
        "E   AssertionError: arithmetic moved"
    )


def test_a_method_reads_as_pytest_names_it(ws):
    write(ws, "tests/test_cls.py", CLASSES)
    report = run_pytest(ws)
    text = render_report(report, verbosity=1)
    lines = text.splitlines()
    assert any(
        line.startswith("tests/test_cls.py::TestScores::test_ok PASSED")
        for line in lines
    )
    assert any(
        line.startswith("tests/test_cls.py::TestScores::test_bad FAILED")
        for line in lines
    )
    assert _sep("TestScores.test_bad", "_") in lines
    assert "tests/test_cls.py .F." in render_report(report)
    long = render_report(report, tb="long")
    # dedented to the def, as pytest shows a method
    assert "\n    def test_bad(self):\n" in long
    assert ">       assert 1 + 1 == 3, 'arithmetic moved'" in long


def test_a_class_not_named_test_is_a_helper(ws):
    """pytest collects ``Test*`` classes only; anything else is a
    helper, and its ``test_*`` methods are its own business."""
    write(ws, "tests/test_cls.py", CLASSES)
    report = run_pytest(ws)
    assert not any("Helper" in o.name for o in report.outcomes)


def test_a_selector_picks_a_class_or_one_method(ws):
    write(ws, "tests/test_cls.py", CLASSES)
    report = run_pytest(ws, ["tests/test_cls.py::TestScores"])
    assert report.collected == 2
    report = run_pytest(ws, ["tests/test_cls.py::TestScores::test_ok"])
    assert report.collected == 1
    assert report.ok
    from nontainer.wspytest import Options, run_options

    assert run_options(ws, Options(keyword="TestScores")).collected == 2
    assert run_options(ws, Options(keyword="ok")).collected == 1
    report = run_pytest(ws, ["tests/test_cls.py::TestScores::test_nope"])
    assert report.exit_code == 4
    assert "TestScores::test_ok" in (report.collection_error or "")


def test_each_method_gets_a_fresh_instance_and_the_setup_hooks(ws):
    write(
        ws,
        "tests/test_hooks.py",
        "LOG = []\n"
        "\n"
        "\n"
        "class TestHooks:\n"
        "    def setup_method(self, method):\n"
        "        self.rows = [method.__name__]\n"
        "\n"
        "    def teardown_method(self):\n"
        "        LOG.append(self.rows[0])\n"
        "\n"
        "    def test_one(self):\n"
        "        self.rows.append(1)\n"
        "        assert self.rows == ['test_one', 1]\n"
        "\n"
        "    def test_two(self):\n"
        "        assert self.rows == ['test_two']\n"
        "\n"
        "\n"
        "def test_teardown_ran_for_each():\n"
        "    assert LOG == ['test_one', 'test_two']\n",
    )
    report = run_pytest(ws)
    assert report.ok, [o.traceback for o in report.outcomes]
    assert report.passed == 3


def test_a_setup_or_teardown_that_raises_is_an_error(ws):
    write(
        ws,
        "tests/test_hooks.py",
        "class TestSetup:\n"
        "    def setup_method(self):\n"
        "        raise ValueError('no setup')\n"
        "\n"
        "    def test_never(self):\n"
        "        assert False\n"
        "\n"
        "\n"
        "class TestTeardown:\n"
        "    def teardown_method(self, method):\n"
        "        raise RuntimeError('no teardown')\n"
        "\n"
        "    def test_fine(self):\n"
        "        assert True\n",
    )
    report = run_pytest(ws)
    assert report.exit_code == 1
    assert [(o.name.split("::", 1)[1], o.status, o.when) for o in report.outcomes] == [
        ("TestSetup::test_never", "error", "setup"),
        ("TestTeardown::test_fine", "passed", ""),
        ("TestTeardown::test_fine", "error", "teardown"),
    ]
    assert report.outcomes[0].traceback == (
        "tests/test_hooks.py:3: in setup_method\n"
        "    raise ValueError('no setup')\n"
        "E   ValueError: no setup"
    )
    text = render_report(report)
    assert _sep("ERROR at setup of TestSetup.test_never", "_") in text
    assert _sep("ERROR at teardown of TestTeardown.test_fine", "_") in text
    assert "1 passed, 2 errors in " in text


def test_a_test_class_with_an_init_is_reported_not_run(ws):
    """pytest cannot build a class whose constructor takes arguments,
    and warns that it skipped it; here that is an error, because its
    tests would otherwise never run without a word."""
    write(
        ws,
        "tests/test_init.py",
        "class TestRows:\n"
        "    def __init__(self, rows):\n"
        "        self.rows = rows\n"
        "\n"
        "    def test_rows(self):\n"
        "        assert False\n"
        "\n"
        "\n"
        "class TestClient:\n"
        "    def __init__(self, base):\n"
        "        self.base = base\n"
        "\n"
        "\n"
        "def test_ok():\n"
        "    assert TestClient('x').base == 'x'\n",
    )
    report = run_pytest(ws)
    assert report.exit_code == 1
    assert report.passed == 1
    assert report.errors == 1
    err = report.outcomes[0]
    assert err.name == "tests/test_init.py::TestRows"
    assert err.line == 1
    assert "cannot collect test class 'TestRows'" in (err.message or "")
    assert "__init__" in (err.message or "")
    # A Test* class with no tests hides nothing, and goes unremarked.
    assert not any("TestClient" in o.name for o in report.outcomes)


@pytest.mark.parametrize(
    "source, phrase",
    [
        (
            "import unittest\n\n\nclass TestRows(unittest.TestCase):\n"
            "    def test_rows(self):\n        self.assertTrue(True)\n",
            "unittest classes are not run here",
        ),
        (
            "import unittest\n\n\nclass RowTests(unittest.TestCase):\n"
            "    def test_rows(self):\n        self.assertTrue(True)\n",
            "unittest classes are not run here",
        ),
        (
            "from tests.shared import Contract\n\n\nclass TestRows(Contract):\n"
            "    pass\n",
            "derives from Contract, which this file does not define",
        ),
        (
            "from dataclasses import dataclass\n\n\n@dataclass\nclass TestRows:\n"
            "    def test_rows(self):\n        assert True\n",
            "__init__ constructor",
        ),
        (
            "class TestRows:\n    @classmethod\n    def setup_class(cls):\n"
            "        pass\n\n    def test_rows(self):\n        assert True\n",
            "setup_class is not run here",
        ),
    ],
)
def test_a_test_class_that_cannot_be_built_says_why(ws, source, phrase):
    write(ws, "tests/test_rows.py", source)
    report = run_pytest(ws)
    refused = [o for o in report.outcomes if "::" in o.name]
    assert len(refused) == 1, report.outcomes
    assert refused[0].status == "error"
    assert phrase in (refused[0].message or "")


def test_a_method_asking_for_a_fixture_or_async_is_an_error(ws):
    write(
        ws,
        "tests/test_m.py",
        "class TestM:\n"
        "    def test_needs(self, db):\n"
        "        assert db\n"
        "\n"
        "    async def test_later(self):\n"
        "        assert True\n"
        "\n"
        "    @staticmethod\n"
        "    def test_static():\n"
        "        assert True\n",
    )
    report = run_pytest(ws)
    by_name = {o.name.split("::", 1)[1]: o for o in report.outcomes}
    assert "fixture(s) not found: db." in (by_name["TestM::test_needs"].message or "")
    assert "async" in (by_name["TestM::test_later"].message or "")
    assert by_name["TestM::test_static"].status == "passed"


def test_inherited_and_nested_tests_run_as_pytest_runs_them(ws):
    write(
        ws,
        "tests/test_tree.py",
        "class Base:\n"
        "    def setup_method(self):\n"
        "        self.kind = 'base'\n"
        "\n"
        "    def test_kind(self):\n"
        "        assert self.kind\n"
        "\n"
        "\n"
        "class TestChild(Base):\n"
        "    def test_own(self):\n"
        "        assert self.kind == 'base'\n"
        "\n"
        "    class TestInner:\n"
        "        def test_deep(self):\n"
        "            assert True\n"
        "\n"
        "\n"
        "class TestOff:\n"
        "    __test__ = False\n"
        "\n"
        "    def test_off(self):\n"
        "        assert False\n",
    )
    report = run_pytest(ws)
    assert report.ok, [o.traceback for o in report.outcomes]
    assert [o.name.split("::", 1)[1] for o in report.outcomes] == [
        "TestChild::test_kind",
        "TestChild::test_own",
        "TestChild::TestInner::test_deep",
    ]


# --------------------------------------------------------------------
# module and function hooks
# --------------------------------------------------------------------


def test_module_and_function_hooks_run_where_pytest_runs_them(ws):
    write(
        ws,
        "tests/test_hooks.py",
        "LOG = []\n"
        "\n"
        "\n"
        "def setup_module():\n"
        "    LOG.append('module')\n"
        "\n"
        "\n"
        "def setup_function(function):\n"
        "    LOG.append(function.__name__)\n"
        "\n"
        "\n"
        "def teardown_function():\n"
        "    LOG.append('down')\n"
        "\n"
        "\n"
        "def test_one():\n"
        "    assert LOG == ['module', 'test_one']\n"
        "\n"
        "\n"
        "def test_two():\n"
        "    assert LOG == ['module', 'test_one', 'down', 'test_two']\n"
        "\n"
        "\n"
        "class TestNotWrapped:\n"
        "    def test_method(self):\n"
        "        # function hooks wrap functions, not methods\n"
        "        assert LOG[-1] == 'down'\n",
    )
    report = run_pytest(ws)
    assert report.ok, [o.traceback for o in report.outcomes]
    assert report.passed == 3


def test_a_raising_setup_module_errors_every_test_in_the_file(ws):
    write(
        ws,
        "tests/test_mod.py",
        "def setup_module():\n"
        "    raise ValueError('no module')\n"
        "\n"
        "\n"
        "def test_a():\n"
        "    assert True\n"
        "\n"
        "\n"
        "class TestB:\n"
        "    def test_b(self):\n"
        "        assert True\n",
    )
    report = run_pytest(ws)
    assert report.exit_code == 1
    assert [(o.name.split("::", 1)[1], o.status, o.when) for o in report.outcomes] == [
        ("test_a", "error", "setup"),
        ("TestB::test_b", "error", "setup"),
    ]
    assert report.outcomes[0].traceback == (
        "tests/test_mod.py:2: in setup_module\n"
        "    raise ValueError('no module')\n"
        "E   ValueError: no module"
    )


def test_a_raising_teardown_module_is_an_error_at_the_last_test(ws):
    write(
        ws,
        "tests/test_mod.py",
        "def teardown_module():\n"
        "    raise RuntimeError('no teardown')\n"
        "\n"
        "\n"
        "def test_a():\n"
        "    assert True\n"
        "\n"
        "\n"
        "def test_b():\n"
        "    assert True\n",
    )
    report = run_pytest(ws)
    assert [(o.name.split("::", 1)[1], o.status, o.when) for o in report.outcomes] == [
        ("test_a", "passed", ""),
        ("test_b", "passed", ""),
        ("test_b", "error", "teardown"),
    ]
    assert "ERROR at teardown of test_b" in render_report(report)
    # Nothing selected in the file: the module hooks do not run.
    assert run_pytest(ws, ["-k", "nosuch"]).errors == 0


def test_function_hooks_that_raise_are_errors(ws):
    write(
        ws,
        "tests/test_fn.py",
        "def setup_function():\n"
        "    raise ValueError('no setup')\n"
        "\n"
        "\n"
        "def test_a():\n"
        "    assert True\n",
    )
    write(
        ws,
        "tests/test_fn2.py",
        "def teardown_function(function):\n"
        "    raise ValueError('after ' + function.__name__)\n"
        "\n"
        "\n"
        "def test_b():\n"
        "    assert True\n",
    )
    report = run_pytest(ws)
    got = [(o.name, o.status, o.when, o.message) for o in report.outcomes]
    assert got == [
        ("tests/test_fn.py::test_a", "error", "setup", "ValueError: no setup"),
        ("tests/test_fn2.py::test_b", "passed", "", None),
        ("tests/test_fn2.py::test_b", "error", "teardown", "ValueError: after test_b"),
    ]


@pytest.mark.parametrize(
    "hook, phrase",
    [
        ("def setup_module(module):\n    pass\n", "cannot be passed the module"),
        ("def teardown_module(mod):\n    pass\n", "cannot be passed the module"),
        ("async def setup_function():\n    pass\n", "needs a plugin to await it"),
    ],
)
def test_a_hook_that_cannot_be_called_refuses_the_file_once(ws, hook, phrase):
    write(
        ws,
        "tests/test_h.py",
        hook
        + "\n\ndef test_a():\n    assert False\n\n\ndef test_b():\n    assert False\n",
    )
    report = run_pytest(ws)
    assert report.exit_code == 1
    assert report.failed == 0
    assert report.errors == 1
    assert phrase in (report.outcomes[0].message or "")
    # The refusal answers to a selector naming one of the file's tests.
    assert run_pytest(ws, ["tests/test_h.py::test_b"]).errors == 1


def test_a_module_hook_with_a_default_parameter_is_called_without_it(ws):
    write(
        ws,
        "tests/test_h.py",
        "SEEN = []\n"
        "\n"
        "\n"
        "def setup_module(module=None):\n"
        "    SEEN.append(module)\n"
        "\n"
        "\n"
        "def test_a():\n"
        "    assert SEEN == [None]\n",
    )
    assert run_pytest(ws).ok


@pytest.mark.parametrize("hook", ["setup_method", "teardown_method"])
def test_an_async_method_hook_is_reported_not_skipped(ws, hook):
    """An async hook would return a coroutine nobody awaits: the test
    would pass without its setup or its cleanup ever running."""
    write(
        ws,
        "tests/test_async_hook.py",
        "class TestA:\n"
        f"    async def {hook}(self):\n"
        "        raise RuntimeError('never awaited')\n"
        "\n"
        "    def test_a(self):\n"
        "        assert True\n",
    )
    report = run_pytest(ws)
    assert report.passed == 0
    assert report.errors == 1
    assert report.outcomes[0].name == "tests/test_async_hook.py::TestA"
    assert f"async {hook}" in (report.outcomes[0].message or "")


def test_inherited_hooks_and_tests_follow_pythons_mro(ws):
    """A diamond resolves by C3, as Python does: Right's setup_method
    (no parameter) overrides Base's (which takes the method), so it is
    called without one; DFS order would pick Base's signature and call
    Right's with an argument it does not take."""
    write(
        ws,
        "tests/test_diamond.py",
        "class Base:\n"
        "    def setup_method(self, method):\n"
        "        self.who = 'base'\n"
        "\n"
        "    def test_from_base(self):\n"
        "        assert self.who == 'right'\n"
        "\n"
        "\n"
        "class Left(Base):\n"
        "    pass\n"
        "\n"
        "\n"
        "class Right(Base):\n"
        "    def setup_method(self):\n"
        "        self.who = 'right'\n"
        "\n"
        "    def test_from_right(self):\n"
        "        assert self.who == 'right'\n"
        "\n"
        "\n"
        "class TestChild(Left, Right):\n"
        "    def test_own(self):\n"
        "        assert self.who == 'right'\n",
    )
    report = run_pytest(ws)
    assert report.ok, [o.traceback for o in report.outcomes]
    # pytest's order: bases in reverse MRO (Base, Right, Left), then the class
    assert [o.name.split("::", 1)[1] for o in report.outcomes] == [
        "TestChild::test_from_base",
        "TestChild::test_from_right",
        "TestChild::test_own",
    ]


def test_maxfail_counts_a_failed_test_and_its_failed_teardown_as_two(ws):
    write(
        ws,
        "tests/test_mf.py",
        "class TestM:\n"
        "    def teardown_method(self):\n"
        "        raise RuntimeError('cleanup')\n"
        "\n"
        "    def test_a(self):\n"
        "        assert False\n"
        "\n"
        "    def test_b(self):\n"
        "        assert False\n",
    )
    report = run_pytest(ws, ["--maxfail=2"])
    assert [(o.name.split("::", 1)[1], o.status) for o in report.outcomes] == [
        ("TestM::test_a", "failed"),
        ("TestM::test_a", "error"),
    ]


@pytest.mark.parametrize(
    "selector",
    [
        "tests/test_cls.py::test_plain::nonexistent",
        "tests/test_cls.py::TestScores::test_ok::nonexistent",
    ],
)
def test_a_selector_below_a_test_is_a_usage_error(ws, selector):
    """Only a class has tests below it: a path under a test names
    nothing, and must not quietly run the test above it."""
    write(ws, "tests/test_cls.py", CLASSES)
    report = run_pytest(ws, [selector])
    assert report.exit_code == 4, [o.name for o in report.outcomes]
    assert "not found" in (report.collection_error or "")


def test_a_selector_inside_a_refused_class_still_reports_it(ws):
    write(
        ws,
        "tests/test_init.py",
        "class TestRows:\n"
        "    def __init__(self, rows):\n"
        "        self.rows = rows\n"
        "\n"
        "    def test_rows(self):\n"
        "        assert False\n",
    )
    report = run_pytest(ws, ["tests/test_init.py::TestRows::test_rows"])
    assert report.errors == 1
    assert report.outcomes[0].name == "tests/test_init.py::TestRows"


def test_import_script_and_read_test_filename(ws):
    write(ws, "cli.py", "import sys\ndef args():\n    return sys.argv\n")
    write(
        ws,
        "tests/test_cli.py",
        """from cli import args

def test_environment():
    assert args() == ["ws-pytest", "tests/test_cli.py"]
    assert __file__ == "/workspace/tests/test_cli.py"
""",
    )
    report = run_pytest(ws)
    assert report.ok and report.passed == 1, report


def test_explicit_exit_does_not_pass_suite(ws):
    write(
        ws,
        "tests/test_exit.py",
        "import sys\nsys.exit(0)\ndef test_never():\n    assert False\n",
    )
    report = run_pytest(ws)
    assert not report.ok and "SystemExit" in report.collection_error, report


def test_pytest_subset_raises(ws):
    write(
        ws,
        "tests/test_errors.py",
        """import pytest

def test_subclass():
    with pytest.raises(LookupError) as exc:
        raise KeyError("missing")
    assert isinstance(exc.value, KeyError)

def test_wrong():
    with pytest.raises(ValueError):
        raise TypeError("wrong")

def test_missing():
    with pytest.raises(ValueError):
        pass
""",
    )
    report = run_pytest(ws)
    assert (report.passed, report.failed) == (1, 2), render_report(report)
    _, wrong, missing = report.outcomes
    assert wrong.message == "TypeError: wrong"
    assert wrong.line == 10
    assert "DID NOT RAISE" in missing.message and "ValueError" in missing.message
    assert missing.line == 13


def test_pytest_subset_cases(ws):
    write(
        ws,
        "tests/test_cases.py",
        """import pytest

events = []
def setup_function(fn):
    events.append("up")
def teardown_function(fn):
    events.append("down")

@pytest.mark.parametrize(
    'bad', [{}, None, [2], [''], 'fixture-a']
)
def test_bad(bad):
    assert events[-1] == "up"
    events.append(bad)
    assert bad != [2], "two"

def test_events():
    assert events == [x for v in [{}, None, [2], [''], 'fixture-a'] for x in ['up',v,'down']] + ['up']
""",
    )
    path = "tests/test_cases.py::test_bad"
    report = run_pytest(ws)
    assert (report.passed, report.failed) == (5, 1), render_report(report)
    assert [o.name for o in report.outcomes[:5]] == [f"{path}[{i}]" for i in range(5)]
    assert report.outcomes[2].line == 15
    assert run_pytest(ws, [path]).collected == 5
    assert run_pytest(ws, [path + "[3]"]).passed == 1
    assert run_pytest(ws, [path + "[5]"]).exit_code == 4
    assert run_pytest(ws, ["-k", "bad[2]"]).failed == 1
    assert len(run_pytest(ws, ["-x"]).outcomes) == 3


def test_pytest_subset_methods(ws):
    write(
        ws,
        "tests/test_cases.py",
        """import pytest
events = []
class TestCases:
    def setup_method(self):
        assert not hasattr(self, 'used')
        self.used = True
    @pytest.mark.parametrize('x, y', [(-1, 1), [0, 0]])
    def test_point(self, y, x):
        assert self.used and x == -y and x <= 0
    def teardown_method(self):
        events.append('down')

def test_events():
    assert events == ['down', 'down']
""",
    )
    report = run_pytest(ws)
    assert report.passed == 3, render_report(report)
    assert run_pytest(ws, ["tests/test_cases.py::TestCases::test_point[1]"]).passed == 1


@pytest.mark.parametrize(
    "spec",
    [
        "'x', [danger()]",
        "'x', []",
        "'x', [1], ids=['foo']",
        "'other', [1]",
        "'x', [" + "0," * 257 + "]",
    ],
)
def test_pytest_subset_rejects_unsupported_cases(ws, spec):
    write(
        ws,
        "tests/test_cases.py",
        f"""import pytest
def danger():
    print("unexpected")
@pytest.mark.parametrize({spec})
def test_case(x):
    print("unexpected")
""",
    )
    report = run_pytest(ws)
    assert report.errors == 1 and not report.stdout
    assert "pytest.mark.parametrize" in report.outcomes[0].message


@pytest.mark.parametrize(
    "source",
    [
        "from pytest import raises",
        "import pytest as pt",
        "import pytest\ndef test_bad(): pytest.raises(ValueError)",
    ],
)
def test_pytest_subset_refuses_unsupported_imports_and_bare_raises(ws, source):
    write(ws, "tests/test_cases.py", source)
    report = run_pytest(ws)
    assert report.exit_code == 2
    assert "pytest" in report.collection_error
