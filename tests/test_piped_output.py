"""What a script prints reaches a pipe or a file whole. Only what a
terminal call returns is cut, for whoever reads it. The same cases as
agex-ts has for ``run-ts``."""

import pytest

from nontainer import PythonConfig, Workspace
from nontainer.executor import MAX_SCRIPT_OUTPUT
from nontainer.providers import KvgitProvider

LINES = 50_000
PRINT = f"python -c 'for i in range(1, {LINES} + 1): print(i)'"
WRITE = (
    "python -c 'import sys\n"
    f"for i in range(1, {LINES} + 1): sys.stdout.write(str(i) + chr(10))'"
)
WARN = (
    "python -c 'import sys\n"
    f"for i in range(1, {LINES} + 1): sys.stderr.write(str(i) + chr(10))'"
)


@pytest.fixture(scope="module", params=["none", "process"])
def ws(request):
    w = Workspace(
        KvgitProvider.open(None, session="piped"),
        python=PythonConfig(isolation=request.param, timeout=60),
    )
    yield w
    w.close()


@pytest.mark.parametrize(
    "command",
    [
        f"{PRINT} | wc -l",
        f"{WRITE} | wc -l",
        f"{PRINT} > out.txt; cat out.txt | wc -l",
        f"rm -f more.txt; {PRINT} >> more.txt; cat more.txt | wc -l",
        f"{PRINT} | python -c 'import sys; print(len(sys.stdin.readlines()))'",
        f'echo "$({PRINT})" | wc -l',
        f"{WARN} 2> err.txt; cat err.txt | wc -l",
        f"{WARN} 2>&1 | wc -l",
    ],
    ids=[
        "pipe",
        "written, not printed",
        "file",
        "appended file",
        "another script",
        "substitution",
        "stderr to a file",
        "stderr to a pipe",
    ],
)
def test_a_pipe_or_a_file_gets_the_whole_output(ws, command):
    result = ws.terminal(command)
    assert (result.exit_code, result.stderr) == (0, "")
    assert result.stdout.strip() == str(LINES)
    assert not result.truncated


def test_one_long_value_is_whole(ws):
    value = "import json; print(json.dumps(list(range(100_000))))"
    result = ws.terminal(
        f"python -c '{value}' | "
        "python -c 'import json, sys; print(len(json.load(sys.stdin)))'"
    )
    assert (result.exit_code, result.stdout) == (0, "100000\n")


def test_what_is_read_here_is_cut_and_says_so(ws):
    result = ws.terminal(PRINT)
    assert result.truncated
    assert len(result.stdout) <= 32_000
    assert result.stdout.startswith("1\n2\n")
    assert "characters, cut to" in result.stdout
    assert result.stdout.endswith(f"\n{LINES}\n")


def test_more_than_a_pipe_may_hold_fails(ws):
    big = "python -c 'for i in range({}): print(\"a\" * 999_999)'"
    fits = ws.terminal(f"{big.format(31)} | wc -c")
    assert (fits.exit_code, fits.stdout.strip()) == (0, "31000000")
    for command in (
        f"{big.format(33)} | wc -c",
        f"{big.format(33)} > big.txt && echo fine",
    ):
        result = ws.terminal(command)
        assert result.exit_code == 1
        assert f"printed more than {MAX_SCRIPT_OUTPUT:,} characters" in result.stderr
        assert "fine" not in result.stdout


def test_a_host_asks_for_it(ws):
    code = f"for i in range({LINES}): print(i)"
    assert ws.runtime.exec_python(code).truncated
    whole = ws.runtime.exec_python(code, whole_output=True)
    assert whole.stdout.count("\n") == LINES
    assert not whole.truncated


def test_an_executor_that_cuts_fails_the_script(ws, monkeypatch):
    """One written before ``whole_output``: what it cut isn't passed on as
    if it were everything."""
    executor = ws.runtime._executor
    run = executor.exec_python

    def older(code, *, inputs=None, stdin=None, argv=None, echo=None, view=None):
        return run(code, inputs=inputs, stdin=stdin, argv=argv, echo=echo, view=view)

    monkeypatch.setattr(executor, "exec_python", older)
    assert ws.terminal("python -c 'print(1)' | wc -l").exit_code == 0
    result = ws.terminal(f"{PRINT} > out.txt")
    assert result.exit_code == 1
    assert "its output was cut" in result.stderr


def test_a_host_policy_keeps_its_own_limit():
    from sandtrap import Policy

    w = Workspace(
        KvgitProvider.open(None, session="own"),
        python=PythonConfig(isolation="none", policy=Policy(max_stdout=1_000)),
    )
    try:
        assert w.terminal("python -c 'print(\"a\" * 900)' | wc -c").exit_code == 0
        result = w.terminal("python -c 'print(\"a\" * 1_100)' | wc -c")
        assert result.exit_code == 1
        assert "printed more than 1,000 characters" in result.stderr
    finally:
        w.close()
