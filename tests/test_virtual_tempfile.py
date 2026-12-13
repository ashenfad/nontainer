"""Exercise temporary files from a real workspace, including a remote VFS."""

from contextlib import closing

import pytest

from nontainer import PythonConfig, Store

pytest.importorskip("sandtrap.fs.tempfile")


@pytest.mark.parametrize("isolation", ["none", "process"])
def test_workspace_tempfile(isolation):
    with (
        closing(Store(memory=True)) as store,
        store.open("tmp", python=PythonConfig(isolation=isolation)) as ws,
    ):
        ws.files.write(
            "temp.py",
            """import tempfile
from pathlib import Path
with tempfile.TemporaryDirectory(prefix='demo-') as d:
    parent = Path(d)
    with tempfile.NamedTemporaryFile(mode='w', dir=parent) as f:
        f.write('example')
        f.flush()
        print(Path(f.name).read_text())
    assert not Path(f.name).exists()
    (parent/'left.txt').write_text('remove me')
assert not parent.exists()
""",
        )
        r = ws.terminal("python temp.py")
        assert r and r.stdout.strip() == "example", r.stderr
        result = ws.run_python(
            "from tempfile import TemporaryDirectory\nwith TemporaryDirectory(dir='.') as path:\n    print(path)"
        )
        assert result, result.error
        assert not ws.files.exists(result.stdout.strip())
