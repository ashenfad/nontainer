"""Terminal script CLI semantics with the local Sandtrap executor."""

import pytest
import sandtrap

from nontainer import PythonConfig, Workspace
from nontainer.providers import KvgitProvider

pytestmark = pytest.mark.skipif(
    not hasattr(sandtrap, "current_sys"), reason="needs Sandtrap script exits"
)


@pytest.fixture(params=["none", "process"])
def ws(request):
    w = Workspace(
        KvgitProvider.open(None, session="cli"),
        python=PythonConfig(isolation=request.param),
        cache=False,
    )
    try:
        yield w
    finally:
        w.close()


def test_cli(ws):
    ws.files.write(
        "tools/sum.py",
        """import argparse
p = argparse.ArgumentParser(description="Sum the inputs")
p.add_argument("values", type=int, nargs="+")
p.add_argument("-m", "--multiply", type=float, default=1.0, help="scale the result")
p.add_argument("--verbose", action="store_true")
a = p.parse_args()
print("total" if a.verbose else "=", sum(a.values) * a.multiply)
""",
    )
    assert ws.terminal("python tools/sum.py 1 2").stdout == "= 3.0\n"
    assert (
        ws.terminal("python3 tools/sum.py --verbose -m 2 1 2").stdout == "total 6.0\n"
    )
    help_result = ws.terminal("python tools/sum.py --help")
    assert help_result and not help_result.stderr
    assert "usage: sum.py" in help_result.stdout
    assert "Sum the inputs" in help_result.stdout
    assert (
        "--multiply" in help_result.stdout and "scale the result" in help_result.stdout
    )
    for args in ("", "bogus", "1 --typo"):
        bad = ws.terminal(f"python tools/sum.py {args}")
        assert bad.exit_code == 2 and not bad.stdout
        assert "usage: sum.py" in bad.stderr and "sum.py: error:" in bad.stderr
        assert "Traceback" not in bad.stderr


def test_imported_parser_uses_live_arguments(ws):
    ws.files.write(
        "cli.py",
        """from argparse import ArgumentParser
p = ArgumentParser()
p.add_argument("--mode", required=True, choices=["a", "b"])
""",
    )
    result = ws.terminal("""python - x <<'PY'
import sys
from cli import p
sys.argv[1:] = ["--mode", "a"]
print(p.parse_args().mode, p.parse_args(["--mode=b"]).mode)
PY""")
    assert result and result.stdout == "a b\n", result.stderr


def test_script_exit(ws):
    result = ws.terminal(
        """python -c 'import sys; print("before"); sys.exit(7); print("after")'"""
    )
    assert result.exit_code == 7
    assert result.stdout == "before\n" and not result.stderr
    message = ws.terminal("""python -c 'import sys; sys.exit("bad input")'""")
    assert message.exit_code == 1 and "bad input" in message.stderr
    assert "Traceback" not in message.stderr
    ok = ws.terminal("""python -c 'import sys; sys.exit()' && echo alive""")
    assert ok and ok.stdout == "alive\n"
    direct = ws.runtime.exec_python("import sys; sys.exit(5)", argv=["job.py"])
    assert direct.exit_code == 5 and direct.error is None and not direct


def test_restricted_parser_surface(ws):
    for expression in (
        "argparse.FileType",
        'argparse.ArgumentParser(fromfile_prefix_chars="@")',
        'argparse.ArgumentParser().add_argument("x", action=lambda: None)',
        "argparse.ArgumentParser()._parser",
    ):
        result = ws.terminal(f"python -c 'import argparse; {expression}'")
        assert not result, expression
    cell = ws.run_python("import argparse; argparse.ArgumentParser()")
    assert not cell and "terminal python" in cell.error
