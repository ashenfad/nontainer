"""The archive modules granted to every session keep to the workspace.

``tarfile`` holds the ``open`` it was imported with, and the host imports it
before anything routes file calls, so until monkeyfs 0.4.4 it opened, and
overwrote, the host's files.
"""

import gzip
import tarfile
import zipfile

import pytest

from nontainer import PythonConfig, Store

#: name -> (the archive's file, how to read it, how to write it)
CASES = {
    "tarfile": (
        "a.tar",
        "print(tarfile.open(P, 'r:').extractfile('m.txt').read())",
        "t = tarfile.open(P, 'w'); t.add('m.txt'); t.close()",
    ),
    "tarfile gz": (
        "a.tar.gz",
        "print(tarfile.open(P).extractfile('m.txt').read())",
        "t = tarfile.open(P, 'w:gz'); t.add('m.txt'); t.close()",
    ),
    "tarfile stream": (
        "a.tar",
        "print([m.name for m in tarfile.open(P, 'r|')])",
        "t = tarfile.open(P, 'w|'); t.add('m.txt'); t.close()",
    ),
    "gzip": (
        "a.gz",
        "print(gzip.open(P).read())",
        "f = gzip.open(P, 'wb'); f.write(b'x'); f.close()",
    ),
    "zipfile": (
        "a.zip",
        "print(zipfile.ZipFile(P).read('m.txt'))",
        "z = zipfile.ZipFile(P, 'w'); z.write('m.txt'); z.close()",
    ),
}


@pytest.fixture(scope="module", params=["none", "process"])
def ws(request):
    store = Store(memory=True)
    ws = store.open("s", python=PythonConfig(isolation=request.param))
    ws.files.write("m.txt", "member")
    try:
        yield ws
    finally:
        ws.close()
        store.close()


@pytest.fixture
def host(tmp_path):
    (tmp_path / "m.txt").write_text("member")
    for name, mode in (("a.tar", "w"), ("a.tar.gz", "w:gz")):
        with tarfile.open(tmp_path / name, mode) as tar:
            tar.add(tmp_path / "m.txt", "m.txt")
    with gzip.open(tmp_path / "a.gz", "wb") as f:
        f.write(b"member")
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as z:
        z.write(tmp_path / "m.txt", "m.txt")
    return tmp_path


def _run(ws, path, statement):
    code = f"import gzip, tarfile, zipfile\nP = {str(path)!r}\n{statement}"
    return ws.run_python(code)


@pytest.mark.parametrize("case", sorted(CASES))
def test_an_archive_is_the_workspaces(ws, case):
    name, read, write = CASES[case]
    written = _run(ws, name, write)
    assert written.error is None, written.error
    result = _run(ws, name, read)
    assert result.error is None, result.error
    assert result.stdout.strip()


@pytest.mark.parametrize("case", sorted(CASES))
def test_an_archive_on_the_host_is_out_of_reach(ws, host, case):
    name, read, write = CASES[case]
    before = {p.name: p.read_bytes() for p in host.iterdir()}
    result = _run(ws, host / name, read)
    assert result.error is not None and not result.stdout
    # allowed to fail, or to write a workspace file at that path
    _run(ws, host / name, write)
    _run(ws, host / f"new-{name}", write)
    assert {p.name: p.read_bytes() for p in host.iterdir()} == before
