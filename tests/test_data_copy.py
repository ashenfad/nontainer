"""The default copy grant handles data without dispatching host copy hooks."""

from contextlib import closing

import pytest

from nontainer import PythonConfig, Store
from nontainer import _data_copy as data


def test_copy_plain_data():
    child = [bytearray(b"abc")]
    original = {"a": child, "b": child, "c": {(1, 2)}, "d": frozenset("x")}
    duplicate = data.deepcopy(original)
    assert duplicate == original
    assert duplicate["a"] is duplicate["b"]
    assert duplicate["a"] is not child
    duplicate["a"][0][0] = 0
    assert child[0] == b"abc"
    assert data.copy(original)["a"] is child


def test_deepcopy_preserves_recursive_data():
    items = []
    wrapper = (items,)
    items.append({"wrapper": wrapper, "items": items})
    result = data.deepcopy(wrapper)
    assert result is not wrapper
    assert result[0][0]["wrapper"] is result
    assert result[0][0]["items"] is result[0]


def test_copy_does_not_dispatch_hooks():
    class Custom(list):
        def __copy__(self):
            pytest.fail("unexpected custom copy")

        def __deepcopy__(self, memo):
            pytest.fail("unexpected custom deepcopy")

        def __reduce__(self):
            pytest.fail("unexpected serialization")

    with pytest.raises(TypeError):
        data.copy(Custom())
    with pytest.raises(TypeError):
        data.deepcopy({"x": Custom()})


@pytest.mark.parametrize("isolation", ["none", "process"])
def test_copy_available_in_terminal_and_inline(isolation):
    with (
        closing(Store(memory=True)) as store,
        store.open("copy", python=PythonConfig(isolation=isolation)) as ws,
    ):
        ws.files.write(
            "check.py",
            """import copy
from copy import deepcopy
case = {"starts": [1, 2, 3]}
before = deepcopy(case)
shallow = copy.copy(case)
case["starts"].append(4)
assert before == {"starts": [1, 2, 3]}
assert shallow == case
print("ok")
""",
        )
        result = ws.terminal("python check.py")
        assert result and result.stdout.strip() == "ok", result.stderr
        result = ws.run_python("from copy import deepcopy\nprint(deepcopy([1, 2]))")
        assert result and "[1, 2]" in result.stdout, result.error
        assert not ws.run_python("import copy\ncopy.dispatch_table")


def test_copy_respects_stdlib_opt_out():
    with (
        closing(Store(memory=True)) as store,
        store.open("bare", python=PythonConfig(stdlib=False)) as ws,
    ):
        assert not ws.run_python("import copy")
