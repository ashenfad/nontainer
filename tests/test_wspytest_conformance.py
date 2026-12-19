"""ws-pytest cross-rung conformance: local vs dud-subprocess.

The same tests through ``ws.terminal("ws-pytest")`` must read
identically on both rungs — the verb's contract, not the rung's
dialect. The test code runs in the guest on the dud rung and in
sandtrap's sandbox locally, so the report is the only thing that can
say so.

Requires the ``dud`` extra; skipped when it isn't installed. Pins
``backend="subprocess"`` explicitly (the only rung without a
hypervisor); the VM rungs share the guest supervisor paths.
"""

import re

import pytest

from nontainer import Workspace
from nontainer.providers import KvgitProvider
from nontainer.wspytest import register_wspytest

pytest.importorskip("dud")

from nontainer.executor_dud import DudExecutor  # noqa: E402

LIB = "def load(db):\n    return [s.upper() for s in db.query()]\n"

MIXED = (
    "from unittest.mock import MagicMock\n"
    "\n"
    "from app.api._lib import load\n"
    "\n"
    "\n"
    "def test_upper():\n"
    "    db = MagicMock()\n"
    "    db.query.return_value = ['ann']\n"
    "    assert load(db) == ['ANN']\n"
    "\n"
    "\n"
    "def test_wrong_expectation():\n"
    "    db = MagicMock()\n"
    "    db.query.return_value = ['ann']\n"
    "    assert load(db) == ['ann'], 'case is not preserved'\n"
    "\n"
    "\n"
    "def test_reaches_a_helper():\n"
    "    load(None)\n"
)

BROKEN = "raise RuntimeError('this file does not import')\n"

#: The one thing two rungs cannot agree on: how long the run took.
#: Everything the verb writes must match byte for byte.
_ELAPSED = re.compile(r"in \d+\.\d\ds")


def _normalize(text):
    return _ELAPSED.sub("in 0.00s", text)


def _ws(rung, name):
    executor = DudExecutor(backend="subprocess") if rung == "dud" else None
    kw = {"executor": executor} if executor is not None else {}
    w = Workspace(KvgitProvider.open(None, session=f"wspytest-{rung}-{name}"), **kw)
    register_wspytest(w)
    w.files.fs.write("/workspace/app/api/_lib.py", LIB.encode())
    w.files.fs.write("/workspace/tests/test_mixed.py", MIXED.encode())
    return w


def _run(rung, name, script):
    w = _ws(rung, name)
    try:
        r = w.terminal(script)
        return r.exit_code, _normalize(r.stdout + r.stderr)
    finally:
        w.close()


@pytest.mark.parametrize(
    "script",
    [
        "ws-pytest",
        "ws-pytest -q",
        "ws-pytest -v",
        "ws-pytest --tb=long",
        "ws-pytest tests/test_mixed.py::test_upper",
        "ws-pytest -k upper",
        "ws-pytest -x",
        "ws-pytest -s",
    ],
)
def test_both_rungs_report_identically(script, request):
    name = re.sub(r"[^A-Za-z0-9_.-]", "-", request.node.name)
    local = _run("local", name, script)
    dud = _run("dud", name, script)
    assert local == dud


def test_a_collection_error_reads_the_same_on_both_rungs(request):
    name = re.sub(r"[^A-Za-z0-9_.-]", "-", request.node.name)
    out = []
    for rung in ("local", "dud"):
        w = _ws(rung, name)
        try:
            w.files.fs.write("/workspace/tests/test_broken.py", BROKEN.encode())
            r = w.terminal("ws-pytest")
            out.append((r.exit_code, _normalize(r.stdout + r.stderr)))
        finally:
            w.close()
    assert out[0] == out[1]
    assert out[0][0] == 2
    assert "ERROR collecting tests/test_broken.py" in out[0][1]


def test_a_test_reaching_a_workspace_module_names_that_file_on_both_rungs(request):
    """The frame that raised is in app/api/_lib.py on either rung —
    sandtrap's VFS module locally, a real file in the guest."""
    name = re.sub(r"[^A-Za-z0-9_.-]", "-", request.node.name)
    for rung in ("local", "dud"):
        code, text = _run(rung, name, "ws-pytest -k helper")
        assert code == 1, text
        assert "app/api/_lib.py:2: in load" in text, (rung, text)


def _root(w):
    """The absolute path an agent on this rung would type: the guest
    names its own tree, and the ferry is what brings it home."""
    return getattr(w.runtime.executor, "_work", "") or "/workspace"


@pytest.mark.parametrize(
    "template",
    [
        "ws-pytest {root}/tests/test_mixed.py",
        "ws-pytest {root}/tests/test_mixed.py::test_upper",
        "ws-pytest {root}/tests",
        "cd tests; ws-pytest test_mixed.py::test_upper",
    ],
)
def test_a_path_selector_resolves_like_every_other_verbs(template, request):
    """A selector is a path argument: absolute kept, relative resolved
    against the cwd — the rule every ws-* verb reads its paths by."""
    name = re.sub(r"[^A-Za-z0-9_.-]", "-", request.node.name)
    out = []
    for rung in ("local", "dud"):
        w = _ws(rung, name)
        try:
            r = w.terminal(template.format(root=_root(w)))
            out.append((r.exit_code, _normalize(r.stdout + r.stderr)))
        finally:
            w.close()
    assert out[0] == out[1], template
    assert "collected" in out[0][1], out[0][1]
    assert "not found" not in out[0][1], out[0][1]


PATCHABLE = (
    "LIMIT = 3\n"
    "\n"
    "\n"
    "def fetch():\n"
    "    return 'real'\n"
    "\n"
    "\n"
    "def summary():\n"
    "    return fetch() + ':' + str(LIMIT)\n"
)

PATCHING = (
    "from unittest.mock import patch\n"
    "\n"
    "import app.api._patchable as lib\n"
    "\n"
    "\n"
    "def test_a_patched_function_is_what_the_module_calls():\n"
    "    with patch.object(lib, 'fetch', return_value='fake'):\n"
    "        assert lib.summary() == 'fake:3'\n"
    "    assert lib.summary() == 'real:3'\n"
    "\n"
    "\n"
    "def test_a_patched_value_is_what_the_module_reads():\n"
    "    with patch.object(lib, 'LIMIT', 99):\n"
    "        assert lib.summary() == 'real:99'\n"
)

STRING_TARGET = (
    "from unittest.mock import patch\n"
    "\n"
    "\n"
    "def test_string_target():\n"
    "    with patch('app.api._patchable.fetch', return_value='fake'):\n"
    "        import app.api._patchable as lib\n"
    "\n"
    "        assert lib.summary() == 'fake:3'\n"
)


def _patchable(w, tests):
    w.files.fs.write("/workspace/app/api/_patchable.py", PATCHABLE.encode())
    w.files.fs.write("/workspace/tests/test_patching.py", tests.encode())
    r = w.terminal("ws-pytest tests/test_patching.py")
    return r.exit_code, _normalize(r.stdout + r.stderr)


def test_patch_object_reaches_a_workspace_module_on_both_rungs(request):
    """A workspace module's namespace IS its dict: patching one of its
    functions changes what the module itself calls, and patching one of
    its values changes what the module reads. The standard idiom, works
    unchanged, reads the same on either rung."""
    name = re.sub(r"[^A-Za-z0-9_.-]", "-", request.node.name)
    out = []
    for rung in ("local", "dud"):
        w = _ws(rung, name)
        try:
            out.append(_patchable(w, PATCHING))
        finally:
            w.close()
    assert out[0] == out[1]
    assert out[0][0] == 0, out[0][1]
    assert "2 passed in " in out[0][1]


def test_a_string_patch_target_is_not_portable(request):
    """The one spelling that is a rung's business rather than the
    verb's: mock resolves a string target through the real importlib,
    which has never heard of the workspace tree where imports are
    virtual, and finds the guest's own files where they are real. The
    portable spelling is patch.object, and the local rung says so
    loudly rather than silently patching nothing."""
    name = re.sub(r"[^A-Za-z0-9_.-]", "-", request.node.name)
    w = _ws("local", name)
    try:
        code, text = _patchable(w, STRING_TARGET)
    finally:
        w.close()
    assert code == 1
    assert "ModuleNotFoundError: No module named 'app'" in text

    w = _ws("dud", name)
    try:
        code, text = _patchable(w, STRING_TARGET)
    finally:
        w.close()
    assert code == 0, text


CLASSES = (
    "from app.api._lib import load\n"
    "\n"
    "\n"
    "class Base:\n"
    "    def setup_method(self, method):\n"
    "        self.name = method.__name__\n"
    "\n"
    "\n"
    "class TestLoad(Base):\n"
    "    def teardown_method(self):\n"
    "        if self.name == 'test_teardown_raises':\n"
    "            raise RuntimeError('teardown')\n"
    "\n"
    "    def test_ok(self):\n"
    "        assert self.name == 'test_ok'\n"
    "\n"
    "    def test_reaches_a_helper(self):\n"
    "        load(None)\n"
    "\n"
    "    def test_teardown_raises(self):\n"
    "        assert True\n"
    "\n"
    "\n"
    "class TestBuilt:\n"
    "    def __init__(self, rows):\n"
    "        self.rows = rows\n"
    "\n"
    "    def test_rows(self):\n"
    "        assert self.rows\n"
)


@pytest.mark.parametrize(
    "script",
    [
        "ws-pytest -v tests/test_classes.py",
        "ws-pytest --tb=long tests/test_classes.py",
        "ws-pytest tests/test_classes.py::TestLoad::test_ok",
    ],
)
def test_a_test_class_reads_the_same_on_both_rungs(script, request):
    """A method runs on a fresh instance with its setup and teardown
    hooks, and its failures map back to the file, whichever rung runs
    the program."""
    name = re.sub(r"[^A-Za-z0-9_.-]", "-", request.node.name)
    out = []
    for rung in ("local", "dud"):
        w = _ws(rung, name)
        try:
            w.files.fs.write("/workspace/tests/test_classes.py", CLASSES.encode())
            r = w.terminal(script)
            out.append((r.exit_code, _normalize(r.stdout + r.stderr)))
        finally:
            w.close()
    assert out[0] == out[1]
    if script.startswith("ws-pytest -v"):
        text = out[0][1]
        assert "tests/test_classes.py::TestLoad::test_ok PASSED" in text
        assert "tests/test_classes.py::TestLoad::test_reaches_a_helper FAILED" in text
        assert "ERROR at teardown of TestLoad.test_teardown_raises" in text
        assert "cannot collect test class 'TestBuilt'" in text
        assert "app/api/_lib.py:2: in load" in text


HOOKS = (
    "LOG = []\n"
    "\n"
    "\n"
    "def setup_module():\n"
    "    LOG.append('module')\n"
    "\n"
    "\n"
    "def teardown_module():\n"
    "    raise RuntimeError('module teardown')\n"
    "\n"
    "\n"
    "def setup_function(function):\n"
    "    LOG.append(function.__name__)\n"
    "\n"
    "\n"
    "def test_one():\n"
    "    assert LOG == ['module', 'test_one']\n"
    "\n"
    "\n"
    "def test_two():\n"
    "    assert LOG == ['module'], 'setup_function ran first'\n"
)


def test_module_and_function_hooks_read_the_same_on_both_rungs(request):
    name = re.sub(r"[^A-Za-z0-9_.-]", "-", request.node.name)
    out = []
    for rung in ("local", "dud"):
        w = _ws(rung, name)
        try:
            w.files.fs.write("/workspace/tests/test_hooks.py", HOOKS.encode())
            r = w.terminal("ws-pytest -v tests/test_hooks.py")
            out.append((r.exit_code, _normalize(r.stdout + r.stderr)))
        finally:
            w.close()
    assert out[0] == out[1]
    text = out[0][1]
    assert "tests/test_hooks.py::test_one PASSED" in text
    assert "tests/test_hooks.py::test_two FAILED" in text
    assert "ERROR at teardown of test_two" in text


def test_pytest_subset_reads_the_same_on_both_rungs():
    reports = []
    for rung in ("local", "dud"):
        w = _ws(rung, "pytest-subset")
        try:
            w.files.fs.write(
                "/workspace/tests/test_cases.py",
                b"""import pytest
@pytest.mark.parametrize("value", ["x", "1"])
def test_case(value):
    with pytest.raises(ValueError):
        int(value)
""",
            )
            result = w.terminal("ws-pytest -v tests/test_cases.py")
            assert result.exit_code == 1
            assert "test_case[0] PASSED" in result.stdout
            assert "test_case[1] FAILED" in result.stdout
            reports.append(_normalize(result.stdout))
        finally:
            w.close()
    assert reports[0] == reports[1]
