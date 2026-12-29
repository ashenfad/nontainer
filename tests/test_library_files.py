"""Every file function of the preset libraries keeps to the workspace.

Agent code gets numpy, pandas, pyarrow, matplotlib and plotly whole, and
only Python's own file calls are routed to the workspace. So each function
that takes a path is tried here twice: on a workspace file, where it has to
work, and on a host file, which it must not read, change or create. The
first half matters as much as the second: a reader that fails for want of
an optional package would pass the second without showing anything.

``test_no_file_function_is_unaccounted_for`` compares the libraries with
these cases, so a function a new release adds fails until someone decides
what it is. It goes by parameter names, and can't see a C function that has
no signature.

pyarrow's round trips are in ``test_arrow_io.py``.
"""

import bz2
import glob
import gzip
import importlib.util
import json
import os
import pickle
import subprocess
import sys
import tempfile
import textwrap

import pytest

pd = pytest.importorskip("pandas")
np = pytest.importorskip("numpy")
pa = pytest.importorskip("pyarrow")
pytest.importorskip("matplotlib")

from nontainer import PythonConfig, Store, presets  # noqa: E402

HAS_PLOTLY = importlib.util.find_spec("plotly") is not None

PRELUDE = """\
import numpy as np
import pandas as pd
import pyarrow as pa
import matplotlib as mpl
import matplotlib.pyplot as plt
from matplotlib import animation, cbook, font_manager, dviread
from matplotlib.backends import backend_pdf
"""

#: What each case may use from an optional package.
NEEDS = {
    "read_excel": "openpyxl",
    "ExcelFile": "openpyxl",
    "ExcelWriter": "openpyxl",
    "to_excel": "openpyxl",
    "read_html": "lxml",
    "read_xml": "lxml",
    "read_xml iterparse": "lxml",
    "excel": "openpyxl",
    "stylesheet": "lxml",
    "to_xml": "lxml",
    "write_html": "plotly",
    "write_json": "plotly",
}

#: name -> (the file it reads, an expression over the path ``P``). The name's
#: first word is the function's.
READS = {
    # numpy
    "load": ("a.npy", "np.load(P).tolist()"),
    "load mmap": ("a.npy", "np.load(P, mmap_mode=None).tolist()"),
    "load npz": ("a.npz", "np.load(P)['a'].tolist()"),
    "loadtxt gz": ("n.csv.gz", "np.loadtxt(P, delimiter=',').tolist()"),
    "loadtxt bz2": ("n.csv.bz2", "np.loadtxt(P, delimiter=',').tolist()"),
    "loadtxt": ("n.csv", "np.loadtxt(P, delimiter=',').tolist()"),
    "genfromtxt": ("n.csv", "np.genfromtxt(P, delimiter=',').tolist()"),
    "fromregex": (
        "n.csv",
        r"np.fromregex(P, r'(\d+),(\d+)', [('a', int), ('b', int)])",
    ),
    # pandas
    "read_csv": ("t.csv", "pd.read_csv(P)"),
    "read_csv python": ("t.csv", "pd.read_csv(P, engine='python')"),
    "read_csv pyarrow": ("t.csv", "pd.read_csv(P, engine='pyarrow')"),
    "read_csv bz2": ("t.csv.bz2", "pd.read_csv(P)"),
    "read_csv xz": ("t.csv.xz", "pd.read_csv(P)"),
    "read_csv tar": ("t.csv.tar", "pd.read_csv(P)"),
    "read_table": ("t.csv", "pd.read_table(P)"),
    "read_fwf": ("t.csv", "pd.read_fwf(P)"),
    "read_json": ("t.json", "pd.read_json(P)"),
    "read_json lines": ("t.jsonl", "pd.read_json(P, lines=True)"),
    "read_parquet": ("t.parquet", "pd.read_parquet(P)"),
    "read_feather": ("t.feather", "pd.read_feather(P)"),
    "read_orc": ("t.orc", "pd.read_orc(P)"),
    "read_stata": ("t.dta", "pd.read_stata(P)"),
    "StataReader": ("t.dta", "pd.read_stata(P, iterator=True).read()"),
    "read_excel": ("t.xlsx", "pd.read_excel(P)"),
    "ExcelFile": ("t.xlsx", "pd.ExcelFile(P).parse()"),
    "read_html": ("t.html", "pd.read_html(P)[0]"),
    "read_xml": ("t.xml", "pd.read_xml(P)"),
    "read_xml iterparse": ("t.xml", "pd.read_xml(P, iterparse=dict(r=['a']))"),
    "get_handle": ("t.csv", "pd.io.common.get_handle(P, 'r').handle.read()"),
    # pyarrow, beside the readers in test_arrow_io.py
    "open": (
        "t.parquet",
        "pa.parquet.ParquetFile(P).read().num_rows",
    ),
    "from_paths": (
        "t.parquet",
        "__import__('pyarrow.dataset').dataset.dataset([P]).count_rows()",
    ),
    # matplotlib
    "imread": ("i.png", "plt.imread(P).shape"),
    "rc_file": ("m.mplstyle", "(mpl.rc_file(P), mpl.rcParams['lines.linewidth'])"),
    "rc_params_from_file": (
        "m.mplstyle",
        "mpl.rc_params_from_file(P)['lines.linewidth']",
    ),
    "to_filehandle": ("t.csv", "cbook.to_filehandle(P).read()"),
    "FontProperties": ("f.ttf", "font_manager.FontProperties(fname=P).get_name()"),
    "get_font": ("f.ttf", "font_manager.get_font(P).family_name"),
    "json_load": ("fonts.json", "font_manager.json_load(P)"),
}

#: name -> (a file name, a statement that writes to the path ``P``)
WRITES = {
    # numpy
    "save": ("o.npy", "np.save(P, np.arange(3))"),
    "savez": ("o.npz", "np.savez(P, a=np.arange(3))"),
    "savez_compressed": ("o.npz", "np.savez_compressed(P, a=np.arange(3))"),
    "savetxt": ("o.csv", "np.savetxt(P, np.arange(3))"),
    "savetxt bz2": ("o.csv.bz2", "np.savetxt(P, np.arange(3))"),
    # pandas
    "to_csv": ("o.csv", "DF.to_csv(P)"),
    "to_csv gzip": ("o.csv.gz", "DF.to_csv(P)"),
    "to_csv zip": ("o.csv.zip", "DF.to_csv(P)"),
    "to_csv bz2": ("o.csv.bz2", "DF.to_csv(P)"),
    "to_csv xz": ("o.csv.xz", "DF.to_csv(P)"),
    "to_csv tar": ("o.csv.tar", "DF.to_csv(P)"),
    "to_json": ("o.json", "DF.to_json(P)"),
    "to_html": ("o.html", "DF.to_html(P)"),
    "to_string": ("o.txt", "DF.to_string(P)"),
    "to_parquet": ("o.parquet", "DF.to_parquet(P)"),
    "to_feather": ("o.feather", "DF.to_feather(P)"),
    "to_orc": ("o.orc", "DF.to_orc(P)"),
    "to_stata": ("o.dta", "DF.to_stata(P)"),
    "to_excel": ("o.xlsx", "DF.to_excel(P)"),
    "ExcelWriter": ("o.xlsx", "with pd.ExcelWriter(P) as w: DF.to_excel(w)"),
    "to_xml": ("o.xml", "DF.to_xml(P)"),
    # matplotlib
    "savefig": ("o.png", "FIG.savefig(P)"),
    "savefig pdf": ("o.pdf", "FIG.savefig(P)"),
    "savefig jpg": ("o.jpg", "FIG.savefig(P)"),
    "savefig tif": ("o.tif", "FIG.savefig(P)"),
    "savefig svg": ("o.svg", "FIG.savefig(P)"),
    "savefig ps": ("o.ps", "FIG.savefig(P)"),
    "PdfPages": ("o.pdf", "with backend_pdf.PdfPages(P) as pdf: pdf.savefig(FIG)"),
    "imsave": ("o.png", "plt.imsave(P, np.eye(2))"),
    "json_dump": ("o.json", "font_manager.json_dump(font_manager.fontManager, P)"),
    "save gif": (
        "o.gif",
        "animation.FuncAnimation(FIG, lambda i: [], frames=2).save(P, writer='pillow')",
    ),
    # plotly
    "write_html": ("o.html", "GO.Figure().write_html(P)"),
    "write_json": ("o.json", "GO.Figure().write_json(P)"),
}

#: Refused whatever the path, since the file or program would be outside.
REFUSED = {
    "read_pickle": "pd.read_pickle('x.pkl')",
    "to_pickle": "pd.DataFrame({'a': [1]}).to_pickle('x.pkl')",
    "read_hdf": "pd.read_hdf('x.h5')",
    "to_hdf": "pd.DataFrame({'a': [1]}).to_hdf('x.h5', key='a')",
    "HDFStore": "pd.HDFStore('x.h5')",
    "read_spss": "pd.read_spss('x.sav')",
    "read_clipboard": "pd.read_clipboard()",
    "to_clipboard": "pd.DataFrame({'a': [1]}).to_clipboard()",
    "np.memmap": "np.memmap('x.bin', mode='w+', shape=(1,))",
    "np.testing.runstring": "np.testing.runstring('x = 1', {})",
    "np.testing.measure": "np.testing.measure('x = 1')",
    "np.ctypeslib": "np.ctypeslib.load_library('c', '/usr/lib')",
    "np.f2py": "import numpy.f2py",
    "mpl.testing": "import matplotlib.testing",
    "a writable memory map": "pa.MemoryMappedFile.create('x.bin', 8)",
    "usetex": "FIG.text(0, 0, 'x', usetex=True); FIG.savefig('x.png')",
    "pgf": "FIG.text(0, 0, 'x'); FIG.savefig('x.pdf', backend='pgf')",
}

#: Functions with a parameter named like a path that need no case, by library.
NO_CASE = {
    "numpy": {
        # not a file
        "interp",
        "recarray",
        # an open file, or np.load's own object over one
        "NpzFile",
        "read_array",
        "read_array_header_1_0",
        "read_array_header_2_0",
        "read_magic",
        "write_array",
        "write_array_header_1_0",
        "write_array_header_2_0",
        # test_numpy_native_files
        "fromfile",
        "tofile",
        "dump",
        "open_memmap",
    },
    "pandas": {
        # names a function in an error
        "CompatValidator",
        # what the readers and writers above are made of
        "CalamineReader",
        "EtreeXMLFormatter",
        "IOArgs",
        "JsonReader",
        "ODFReader",
        "OpenpyxlReader",
        "PyxlsbReader",
        "StataWriter",
        "StataWriter117",
        "StataWriterUTF8",
        "XlrdReader",
        "get_data_from_filepath",
        "read",
        "save_to_buffer",
        "write",
        # Python's open(), like read_csv, or a package that takes a handle
        "read_sas",
        "to_latex",
        "to_markdown",
        "info",
        "render",
        "buffer_put_lines",
        # names and strings, no file opened
        "check_parent_directory",
        "file_exists",
        "file_path_to_url",
        "infer_compression",
        "stringify_path",
        # a database object, or a URL: test_a_database_url_is_refused
        "ADBCDatabase",
        "SQLDatabase",
        "SQLiteDatabase",
        "get_schema",
        "has_table",
        "insert_records",
        "pandasSQL_builder",
        "read_sql",
        "read_sql_query",
        "read_sql_table",
        "table_exists",
        "to_sql",
    },
    "matplotlib": {
        # what savefig and PdfPages are made of
        "GraphicsContextPdf",
        "PdfFile",
        "RendererPdf",
        "RendererPgf",
        "Stream",
        "createType1Descriptor",
        "embedTTF",
        "print_eps",
        "print_figure",
        "print_pdf",
        "print_pgf",
        "print_png",
        "print_ps",
        "print_svg",
        "print_svgz",
        "XMLWriter",
        "write",
        # Python's open(), like rc_file and get_font
        "AFM",
        "Dvi",
        "FontEntry",
        "PsFont",
        "PsfontsMap",
        "Tfm",
        "TtfMetrics",
        "Vf",
        "get_sample_data",
        "is_opentype_cff_font",
        "list_fonts",
        "open_file_cm",
        "rc_context",
        "set_file",
        "write_png",
        # a movie, or TeX: test_matplotlib_starts_no_program
        "find_tex_file",
        "saving",
        "setup",
        # not a file
        "findfont",
        "set_font",
        "set_font_properties",
        "set_fontproperties",
        "setp",
    },
    "plotly": {
        # a figure's data, not a file
        "get_by_path",
        "icicle",
        "node_generator",
        "sunburst",
        "treemap",
    },
}


def _files(root):
    """One small file of every kind the cases read, in ``root``."""
    import matplotlib
    import matplotlib.pyplot as plt
    import pyarrow.orc as orc
    from matplotlib import font_manager

    df = pd.DataFrame({"a": [1, 2], "b": [3, 4]})
    a = np.arange(3)
    np.save(root / "a.npy", a)
    np.savez(root / "a.npz", a=a)
    a.tofile(root / "a.bin")
    (root / "n.csv").write_text("1,2\n3,4\n")
    (root / "n.csv.gz").write_bytes(gzip.compress(b"1,2\n3,4\n"))
    (root / "m.mplstyle").write_text("lines.linewidth: 7.5\n")
    (root / "n.csv.bz2").write_bytes(bz2.compress(b"1,2\n3,4\n"))
    for suffix in ("", ".bz2", ".xz", ".tar"):
        df.to_csv(root / f"t.csv{suffix}", index=False)
    df.to_json(root / "t.json")
    df.to_json(root / "t.jsonl", orient="records", lines=True)
    df.to_parquet(root / "t.parquet")
    df.to_feather(root / "t.feather")
    df.to_stata(root / "t.dta")
    df.to_html(root / "t.html")
    orc.write_table(pa.table({"a": [1, 2]}), root / "t.orc")
    (root / "t.xml").write_text("<d><r><a>1</a></r><r><a>2</a></r></d>")
    if importlib.util.find_spec("openpyxl"):
        df.to_excel(root / "t.xlsx", index=False)
    fig = plt.figure()
    fig.savefig(root / "i.png")
    plt.close(fig)
    font_manager.json_dump(font_manager.fontManager, root / "fonts.json")
    font = os.path.join(matplotlib.get_data_path(), "fonts", "ttf", "DejaVuSans.ttf")
    (root / "f.ttf").write_bytes(open(font, "rb").read())


@pytest.fixture(scope="module", params=["none", "process"])
def box(request, tmp_path_factory):
    """A workspace with those files in ``in/``, and a host folder with the
    same files that nothing in the workspace may touch."""
    host = tmp_path_factory.mktemp("host")
    # where a relative path that escaped would land
    cwd = os.getcwd()
    os.chdir(host)
    modules = [*presets.dataframes(), *presets.plotting()]
    _files(host)
    store = Store(memory=True)
    ws = store.open("s", python=PythonConfig(modules=modules, isolation=request.param))
    for path in host.iterdir():
        ws.files.write(f"in/{path.name}", path.read_bytes())
    ws.host = host
    ws.isolation = request.param
    try:
        yield ws
    finally:
        ws.close()
        store.close()
        os.chdir(cwd)


def snapshot(host):
    return {
        str(p.relative_to(host)): p.read_bytes() for p in host.rglob("*") if p.is_file()
    }


def run(ws, code):
    prelude = PRELUDE
    if "FIG" in code:
        prelude += "FIG = plt.figure()\n"
    if "DF" in code:
        prelude += "DF = pd.DataFrame({'a': [1, 2]})\n"
    if "GO." in code:
        prelude += "import plotly.graph_objects as GO\n"
    return ws.run_python(prelude + textwrap.dedent(code))


def _skip_without(case):
    if case in NEEDS:
        pytest.importorskip(NEEDS[case])


@pytest.mark.parametrize("case", sorted(READS))
def test_a_reader_sees_the_workspace_and_not_the_host(box, case):
    _skip_without(case)
    name, expression = READS[case]
    code = "import pyarrow.parquet\nP = {!r}\nprint('READ', " + expression + ")"

    inside = run(box, code.format(f"/workspace/in/{name}"))
    assert inside.error is None, inside.error
    assert "READ" in inside.stdout

    outside = run(box, code.format(str(box.host / name)))
    assert "READ" not in outside.stdout
    assert outside.error is not None


@pytest.mark.parametrize("case", sorted(WRITES))
def test_a_writer_leaves_the_host_alone(box, case):
    _skip_without(case)
    name, statement = WRITES[case]
    before = snapshot(box.host)

    inside = run(box, f"P = 'out-{name}'\n{statement}")
    assert snapshot(box.host) == before
    assert inside.error is None, inside.error
    assert box.files.read(f"out-{name}")

    # allowed to fail or to write a workspace file at that path
    run(box, f"P = {str(box.host / name)!r}\n{statement}")
    run(box, f"P = {str(box.host / 'a.npy')!r}\n{statement}")
    assert snapshot(box.host) == before


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_what_would_leave_the_sandbox_is_refused(box, case):
    before = snapshot(box.host)
    result = run(box, REFUSED[case])
    assert snapshot(box.host) == before
    assert result.error is not None
    assert "FileNotFoundError" not in result.error, result.error


@pytest.mark.parametrize("options", ["", ", memory_map=True", ", nrows=5"])
def test_a_large_csv(box, options):
    """pandas maps a file of a few megabytes, or any file when asked to."""
    if not box.files.fs.exists("/workspace/in/large.csv"):
        box.files.write("in/large.csv", b"a,b\n" + b"1,2\n" * 2_000_000)
    result = run(box, f"d = pd.read_csv('in/large.csv'{options})\nprint(d.b.sum())")
    assert result.error is None, result.error
    assert result.stdout.strip() == ("10" if "nrows" in options else "4000000")


def test_numpy_native_files(box):
    """fromfile and tofile read and write a file descriptor in C. The
    workspace's files have none, so neither works on a path there, and
    neither falls back to the host's."""
    before = snapshot(box.host)
    for path in (str(box.host / "a.bin"), "/workspace/in/a.bin"):
        code = f"np.fromfile({path!r}, dtype='i8')"
        assert run(box, code).error is not None, code
    for path in (str(box.host / "a.bin"), "/workspace/in/new.bin"):
        code = f"np.arange(9).tofile({path!r})"
        assert run(box, code).error is not None, code
    for path in (str(box.host / "a.npy"), "/workspace/in/new.npy"):
        for mode in ("r", "w+"):
            code = f"np.lib.format.open_memmap({path!r}, {mode!r}, shape=(1,))"
            assert run(box, code).error is not None, code
    assert snapshot(box.host) == before


class _Runs:
    """Unpickles by creating a file, as a hostile pickle could run anything."""

    def __init__(self, path):
        self.path = path

    def __reduce__(self):
        return os.mkdir, (self.path,)


def test_numpy_loads_no_pickle(box, tmp_path):
    mark = str(tmp_path / "ran")
    array = np.empty(1, dtype=object)
    array[0] = _Runs(mark)
    np.save(tmp_path / "o.npy", array, allow_pickle=True)
    box.files.write("o.npy", (tmp_path / "o.npy").read_bytes())
    box.files.write("o.pkl", pickle.dumps(_Runs(mark)))
    before = os.listdir(tmp_path)
    for code in (
        "np.load('o.npy', allow_pickle=True)",
        "np.load('o.pkl', allow_pickle=True)",
        "np.lib.format.read_array(open('o.npy', 'rb'), allow_pickle=True)",
    ):
        result = run(box, code)
        assert result.error is not None, code
        assert "pickle" in result.error
        # os.mkdir is routed too, so look for the call's work in both places
        assert os.listdir(tmp_path) == before
        assert not box.files.fs.exists(mark), code


def test_the_host_still_loads_a_pickled_array(box, tmp_path):
    array = np.array([{"a": 1}], dtype=object)
    np.save(tmp_path / "o.npy", array, allow_pickle=True)
    assert np.load(tmp_path / "o.npy", allow_pickle=True)[0] == {"a": 1}


@pytest.mark.parametrize(
    "call",
    [
        "pd.read_sql('select * from t', URL)",
        "pd.read_sql_query('select * from t', URL)",
        "pd.read_sql_table('t', URL)",
        "DF.to_sql('t', URL)",
    ],
)
def test_a_database_url_is_refused(box, tmp_path, call):
    """SQLAlchemy, where it is installed, would open the host's file."""
    result = run(box, f"URL = 'sqlite:///{tmp_path}/x.sqlite'\n{call}")
    assert "a database URL is not available" in (result.error or "")
    assert os.listdir(tmp_path) == []


def test_matplotlib_starts_no_program(box, tmp_path):
    program = tmp_path / "ffmpeg"
    program.write_text(f"#!/bin/sh\ntouch {tmp_path}/ran\ncat > /dev/null\n")
    program.chmod(0o755)
    result = run(
        box,
        f"""
        mpl.rcParams['animation.ffmpeg_path'] = {str(program)!r}
        animation.FFMpegWriter().setup(FIG, 'o.mp4')
        """,
    )
    assert "can't start another program" in (result.error or "")
    assert os.listdir(tmp_path) == ["ffmpeg"]


@pytest.mark.parametrize(
    "code",
    [
        "mpl.subprocess.sys",
        "from matplotlib import subprocess; subprocess.run",
        "mpl.importlib.import_module('subprocess')",
        "mpl.logging.sys.modules['subprocess']",
        "np.ma.core.builtins.exec('import subprocess')",
        "from pandas.errors import ctypes; ctypes.CDLL",
    ],
)
def test_a_library_does_not_hand_out_its_own_imports(box, code):
    """Not a file function, but a way to any of them (sandtrap 0.11)."""
    assert run(box, code).error is not None


@pytest.mark.parametrize("literal", ["{!r}", "{!r}.encode()"])
def test_html_as_a_string_works_where_pandas_takes_it(box, monkeypatch, literal):
    """pandas 2 parses HTML given in place of a path, and pandas 3 refuses."""
    _skip_without("read_html")
    from nontainer import _lxml_io

    if box.isolation != "none":
        pytest.skip("a worker can't be told that it has pandas 2")
    table = "<table><tr><th>a</th></tr><tr><td>7</td></tr></table>"
    literal = literal.format(table)
    code = f"print(pd.read_html({literal}, flavor='lxml')[0].a.tolist())"
    monkeypatch.setattr(_lxml_io, "_takes_literal_html", lambda: False)
    assert run(box, code).error is not None
    monkeypatch.setattr(_lxml_io, "_takes_literal_html", lambda: True)
    result = run(box, code)
    assert result.error is None, result.error
    assert result.stdout.strip() == "[7]"
    # a path is still only a path
    host = str(box.host / "t.html")
    assert "FileNotFoundError" in (run(box, f"pd.read_html({host!r})").error or "")


#: Copies its input, and writes a file of its own on the way.
STYLESHEET = """\
<xsl:stylesheet version="1.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform"
  xmlns:exsl="http://exslt.org/common" extension-element-prefixes="exsl">
<xsl:template match="/">
<exsl:document href="{}"><x/></exsl:document><xsl:copy-of select="."/>
</xsl:template></xsl:stylesheet>
"""


@pytest.mark.parametrize(
    "call",
    [
        "pd.read_xml('in/t.xml', stylesheet='s.xsl')",
        "pd.DataFrame({'a': [1]}).to_xml(stylesheet='s.xsl')",
    ],
)
def test_a_stylesheet_is_refused(box, tmp_path, call):
    """XSLT is a language, and one that writes files."""
    _skip_without("stylesheet")
    written = tmp_path / "written.xml"
    box.files.write("s.xsl", STYLESHEET.format(written))
    result = run(box, call)
    assert "stylesheet is not available" in (result.error or "")
    assert not written.exists()


def test_the_host_still_uses_a_stylesheet(box, tmp_path):
    _skip_without("stylesheet")
    (tmp_path / "s.xsl").write_text(STYLESHEET.format(tmp_path / "written.xml"))
    pd.read_xml(box.host / "t.xml", stylesheet=tmp_path / "s.xsl")
    assert (tmp_path / "written.xml").exists()


def test_a_workbook_keeps_its_rows(box):
    """openpyxl writes each sheet to a temporary file first, by a name that
    lxml opened on the host's disk."""
    _skip_without("excel")
    before = set(glob.glob(os.path.join(tempfile.gettempdir(), "openpyxl.*")))
    code = "DF.to_excel('rows.xlsx', index=False)\n"
    result = run(box, code + "print(pd.read_excel('rows.xlsx').a.tolist())")
    assert result.error is None, result.error
    assert result.stdout.strip() == "[1, 2]"
    after = set(glob.glob(os.path.join(tempfile.gettempdir(), "openpyxl.*")))
    assert after == before


@pytest.mark.skipif(not HAS_PLOTLY, reason="plotly is not installed")
def test_plotly_palettes_are_reachable(box):
    code = "import plotly.express as px; print(px.colors.qualitative.Plotly[0])"
    result = run(box, code)
    assert result.error is None, result.error
    assert result.stdout.startswith("#")


# -- the check for new functions ----------------------------------------------

_CRAWL = r"""
import fnmatch, inspect, json, sys, warnings
warnings.simplefilter("ignore")
from nontainer import presets

NAMES = {
    "con", "dest", "directory", "excel_writer", "fh", "fid", "file",
    "file_like", "filename", "filenames", "filepath", "filepath_or_buffer",
    "fname", "fontfile", "fp", "input_file", "io", "outfile", "output_file",
    "path", "path_or_buf", "path_or_buffer", "path_or_file", "paths",
    "stylesheet", "buf", "source",
}
# where these name something else throughout the library
OTHER = {
    "numpy": {"source", "io", "path"},
    "pandas": {"source"},
    "matplotlib": {"path", "paths", "source", "buf"},
    "plotly": set(),
}
plotly = json.loads(sys.argv[1])
grants = [*presets.dataframes(), *presets.plotting(plotly=plotly)]
import matplotlib.animation, matplotlib.pyplot, matplotlib.backends.backend_svg

found = {}
for library, other in OTHER.items():
    grant = next((g for g in grants if g.module.__name__ == library), None)
    if grant is None:
        continue

    def blocked(name):
        return any(
            fnmatch.fnmatch(name if "." in p else name.rsplit(".", 1)[-1], p)
            for p in grant.exclude
        )

    def note(name, value):
        try:
            parameters = set(inspect.signature(value).parameters)
        except (TypeError, ValueError):
            return
        if parameters & (NAMES - other):
            found.setdefault(library, {})[name.rsplit(".", 1)[-1]] = name

    for module_name, module in sorted(sys.modules.items()):
        if module is None or module_name.split(".")[0] != library:
            continue
        if blocked(module_name) or "._" in module_name:
            continue
        for name, value in list(vars(module).items()):
            full = f"{module_name}.{name}"
            home = str(getattr(value, "__module__", ""))
            if name.startswith("_") or not callable(value) or blocked(full):
                continue
            if home.split(".")[0] != library:
                continue
            note(full, value)
            if inspect.isclass(value):
                for member in dir(value):
                    if member.startswith("_") or blocked(member):
                        continue
                    attribute = inspect.getattr_static(value, member)
                    attribute = getattr(attribute, "__func__", attribute)
                    if callable(attribute):
                        note(f"{full}.{member}", attribute)
print(json.dumps(found))
"""


def test_no_file_function_is_unaccounted_for():
    # in a process of its own: what is imported decides what is found
    out = subprocess.run(
        [sys.executable, "-c", _CRAWL, json.dumps(HAS_PLOTLY)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr
    cases = {name.split()[0] for name in (*READS, *WRITES)}
    unknown = {
        f"{full} ({library})"
        for library, names in json.loads(out.stdout.splitlines()[-1]).items()
        for name, full in names.items()
        if name not in cases
        and name not in NO_CASE[library]
        # pandas.compat's checks on an argument: fname is a function's name
        and not (library == "pandas" and name.startswith("validate_"))
    }
    assert not unknown, (
        "these take what looks like a path: add each to READS, WRITES or "
        f"REFUSED, or to NO_CASE with why: {sorted(unknown)}"
    )
