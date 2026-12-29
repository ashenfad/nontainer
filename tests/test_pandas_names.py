"""A name in a string given to pandas reaches what the code around it may."""

import ast
import importlib
import re
from pathlib import Path

import pytest

from nontainer import PythonConfig, Store, _pandas_names, presets

pytest.importorskip("pandas")

SETUP = """
import datetime
import pandas as pd
df = pd.DataFrame({'a': [1, 2, 3], 'b': ['x', 'y', 'x']})
days = pd.DataFrame({'t': pd.to_datetime(['2020-01-01', '2021-01-01'])})
one = 1
some = {'k': 1}
class Limit:
    low = 1
limit = Limit()
def above(values):
    return values > one
def inner():
    least = 1
    return df.query('a > @least')
"""


class _Threshold:
    _low = 1


def host_query(df):
    """Host code, whose own query may use its own private names."""
    threshold = _Threshold()  # noqa: F841 - the query names it
    return len(df.query("a > @threshold._low"))


def host_agg(df):
    return df.agg("eval", expr="a + 1").tolist()


@pytest.fixture(scope="module", params=["none", "process"])
def ws(request):
    store = Store(memory=True)
    config = PythonConfig(
        isolation=request.param,
        modules=presets.dataframes(),
        host_objects={"host_query": host_query, "host_agg": host_agg},
    )
    ws = store.open("s", python=config)
    try:
        yield ws
    finally:
        ws.close()
        store.close()


@pytest.mark.parametrize(
    ("query", "rows"),
    [
        ("df.query('a > 1')", 2),
        ("df.query('index > 0 and a < 3')", 1),
        ("df.query('a > @one')", 2),
        ("df.query('a in [1, @one]')", 1),
        ("df.query('a > @some[\"k\"]')", 2),
        ("df.query('a > @limit.low')", 2),
        ("df.query('a > @df.a.mean()')", 1),
        ("df.query('a > @datetime.date(1, 2, 3).month')", 1),
        ("df.query('@above(a)')", 2),
        ("df.query('b.str.contains(\"x\")')", 2),
        ("df.query('a > @low', local_dict={'low': 1})", 2),
        ("days.query('t.dt.year > 2020')", 1),
        ("days.query('t > @pd.Timestamp(\"2020-06-01\")')", 1),
        ("days.query('t > @datetime.datetime(2020, 6, 1)')", 1),
        ("inner()", 2),
        ("df.groupby('b').apply(lambda g: g.query('a > @one'))", 2),
    ],
)
def test_a_query_still_works(ws, query, rows):
    result = ws.run_python(f"{SETUP}\nprint(len({query}))")
    assert result.error is None, result.error
    assert result.stdout.strip() == str(rows)


def test_host_code_is_left_alone(ws):
    result = ws.run_python(f"{SETUP}\nprint(host_query(df), host_agg(df))")
    assert result.error is None, result.error
    assert result.stdout.strip() == "2 [2, 3, 4]"


@pytest.mark.parametrize(
    "expression",
    [
        # a module that a library imports
        "@pd.io.common.os.getpid() > 0",
        "@pd.core.computation.scope.sys.version_info.major > 0",
        # what the preset excludes
        "@pd.testing.assert_frame_equal(df, df) != 0",
        '@pd.read_pickle("x") > 0',
        # what is private
        "@df._mgr.nblocks > 0",
        "@above.__globals__ != 0",
    ],
)
@pytest.mark.parametrize(
    "call",
    ["df.query({})", "df.agg('eval', expr={})", "df.query({}, local_dict=NAMES)"],
)
def test_a_query_reads_no_attribute_the_sandbox_refuses(ws, call, expression):
    names = "NAMES = {'pd': pd, 'df': df, 'above': above}"
    if "agg" in call:
        # pandas is what calls eval here, so no names come from the sandbox
        call = call[:-1] + ", local_dict=NAMES)"
    line = call.format(repr(expression))
    result = ws.run_python(f"{SETUP}{names}\n{line}")
    error = result.error or ""
    assert "is not accessible" in error, error
    # and says where, in the agent's code
    number = f"{SETUP}{names}\n{line}".count("\n") + 1
    assert f"(line {number})" in error, error


@pytest.mark.parametrize("level", range(4))
@pytest.mark.parametrize("name", ["sys", "self", "policy", "kwargs"])
def test_a_query_takes_no_name_from_the_host(ws, level, name):
    code = f"{SETUP}\ndf.query('@{name} != 0', level={level})"
    assert "is not defined" in (ws.run_python(code).error or "")


@pytest.mark.parametrize(
    "name", ["__builtins__", "__import__", "__st_getattr__", "__st_import__"]
)
def test_a_query_names_nothing_of_the_sandbox(ws, name):
    code = f"{SETUP}\ndf.query('@{name} != 0')"
    assert "is not defined" in (ws.run_python(code).error or "")


#: Signs that the method ran: it complained of its arguments, or is in the trace.
REACHED = re.compile(r"missing \d+ required|, in (to_hdf|to_pickle|eval)\b|pytables")

NUMBERS = (
    "nums = df[['a']]\nkeys = df['b']\nperiods = days.assign(n=1).set_index('t')\n"
)


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        ("nums.agg('sum').tolist()", "[6]"),
        ("nums.agg(['min', 'max'])['a'].tolist()", "[1, 3]"),
        ("nums.agg({'a': 'mean'}).tolist()", "[2.0]"),
        ("nums.agg('sum', axis=1).tolist()", "[1, 2, 3]"),
        ("nums.agg('size').tolist()", "[3]"),
        ("nums.apply('sqrt').shape", "(3, 1)"),  # numpy's
        ("nums.apply(['sum', len]).shape", "(2, 1)"),
        ("nums.transform('cumsum')['a'].tolist()", "[1, 3, 6]"),
        ("nums.a.agg('max')", "3"),
        ("nums.a.agg(['sum', 'count']).tolist()", "[6, 3]"),
        ("nums.groupby(keys).agg('sum')['a'].tolist()", "[4, 2]"),
        ("nums.groupby(keys).agg(t=('a', 'sum'))['t'].tolist()", "[4, 2]"),
        ("nums.groupby(keys).a.agg('nunique').tolist()", "[2, 1]"),
        ("nums.groupby(keys).a.agg(['first', 'last']).shape", "(2, 2)"),
        ("nums.groupby(keys).apply('size').tolist()", "[2, 1]"),
        ("nums.groupby(keys).transform('mean')['a'].tolist()", "[2.0, 2.0, 2.0]"),
        ("nums.groupby(keys).transform('shift').shape", "(3, 1)"),
        ("nums.groupby(keys).a.transform('rank').tolist()", "[1.0, 1.0, 2.0]"),
        ("nums.groupby(keys).a.pct_change().shape", "(3,)"),
        ("nums.rolling(2).agg('sum')['a'].tolist()[1:]", "[3.0, 5.0]"),
        ("nums.expanding().agg(['min', 'max']).shape", "(3, 2)"),
        ("periods.resample('YS').agg('sum')['n'].tolist()", "[1, 1]"),
        (
            "df.pivot_table(index='b', values='a', aggfunc='sum')['a'].tolist()",
            "[4, 2]",
        ),
        ("pd.crosstab(df.b, df.a, values=df.a, aggfunc='sum').shape", "(2, 3)"),
    ],
)
def test_a_method_by_name_still_works(ws, call, expected):
    result = ws.run_python(f"{SETUP}{NUMBERS}\nprint({call})")
    assert result.error is None, result.error
    assert result.stdout.strip() == expected


@pytest.mark.parametrize("name", ["to_hdf", "to_pickle", "eval", "_mgr"])
@pytest.mark.parametrize(
    "call",
    [
        "nums.agg({})",
        "nums.agg([{}])",
        "nums.agg({{'a': {}}})",
        "nums.apply({})",
        "nums.transform({})",
        "nums.a.agg({})",
        "nums.a.apply({})",
        "nums.groupby(keys).apply({})",
        "nums.groupby(keys).agg({})",
        "nums.groupby(keys).a.agg({})",
        "nums.groupby(keys).a.filter({})",
        "nums.groupby(keys).filter({})",
        "nums.pivot_table(index='a', aggfunc={})",
    ],
)
def test_a_name_calls_no_method_the_sandbox_refuses(ws, call, name):
    """``to_clipboard`` goes the same way, but a failure would overwrite the
    clipboard of whoever runs this."""
    result = ws.run_python(f"{SETUP}{NUMBERS}\n{call.format(repr(name))}")
    assert result.error is not None
    assert REACHED.search(result.error) is None, result.error


@pytest.mark.parametrize(
    "call",
    ["nums.agg('to_hdf')", "nums.a.agg('to_pickle')", "nums.apply('eval')"],
)
def test_a_refusal_says_what_and_where(ws, call):
    code = f"{SETUP}{NUMBERS}{call}"
    error = ws.run_python(code).error or ""
    assert "is not accessible" in error, error
    assert f"(line {code.count(chr(10)) + 1})" in error, error


def test_the_modules_that_take_names_have_no_private_ones_of_their_own():
    """Their ``getattr`` is the sandbox's, which would refuse them."""
    for name in _pandas_names._BY_NAME:
        module = importlib.import_module(name)
        assert module.getattr is _pandas_names._getattr
        tree = ast.parse(Path(module.__file__).read_text())
        private = [
            node.args[1].value
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "id", None) == "getattr"
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value.startswith("_")
        ]
        assert private == []
