"""A script's traceback names the script, as it was named on the command
line, and not the name the sandbox compiled it under."""

import pytest

from nontainer import PythonConfig, Workspace
from nontainer.providers import KvgitProvider
from nontainer.workspace.tracebacks import _name_script


@pytest.fixture(scope="module", params=["none", "process"])
def ws(request):
    w = Workspace(
        KvgitProvider.open(None, session="tracebacks"),
        python=PythonConfig(isolation=request.param),
    )
    w.files.write("sub/stats.py", "def f(x):\n    return 1 / x\n\nf(0)\n")
    w.files.write("open.py", "x = 1\ny = (2,\n")
    w.files.write("uses_open.py", "import open\n")
    yield w
    w.close()


@pytest.mark.parametrize(
    "command, frames",
    [
        ("python sub/stats.py", ['"sub/stats.py", line 4', '"sub/stats.py", line 2']),
        ("cd sub && python stats.py", ['"stats.py", line 4', '"stats.py", line 2']),
        (
            "python /workspace/sub/stats.py a b",
            ['"/workspace/sub/stats.py", line 4', '"/workspace/sub/stats.py", line 2'],
        ),
        ("python -c '1/0'", ['"<string>", line 1']),
        ("echo '1/0' | python", ['"<stdin>", line 1']),
        ("echo '1/0' | python - a", ['"<stdin>", line 1']),
        ("python open.py", ['"open.py", line 2']),
    ],
)
def test_a_script_is_named_as_it_was_run(ws, command, frames):
    result = ws.terminal(command)
    assert result.exit_code == 1
    for frame in frames:
        assert f"  File {frame}" in result.stderr
    assert "<sandtrap:" not in result.stderr
    assert "<unknown>" not in result.stderr


def test_a_module_that_does_not_parse_is_not_called_the_script(ws):
    stderr = ws.terminal("python uses_open.py").stderr
    assert 'File "uses_open.py", line 1' in stderr
    assert 'File "uses_open.py", line 2' not in stderr
    assert "SyntaxError" in stderr


def test_only_frames_are_renamed():
    """An error's own words can quote a frame, and a script's name can hold
    what a pattern would read as its own."""
    text = (
        "Traceback (most recent call last):\n"
        '  File "<sandtrap:4>", line 1, in <module>\n'
        'ValueError: File "<sandtrap:4>", line 1\n'
        '  | File "<sandtrap:4>", line 2, in f'
    )
    assert _name_script(text, r"a\1.py") == (
        "Traceback (most recent call last):\n"
        '  File "a\\1.py", line 1, in <module>\n'
        'ValueError: File "<sandtrap:4>", line 1\n'
        '  | File "a\\1.py", line 2, in f'
    )
