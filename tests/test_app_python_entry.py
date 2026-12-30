"""Import the test helper from an app's ordinary Python entry program."""

import pytest

from nontainer import PythonConfig, Store
from nontainer.adapters.render import python_description, terminal_description
from nontainer.adapters.tools import Toolset
from nontainer.apps import AppsConfig, enable_apps


class Rows:
    def __init__(self, rows=()):
        self.values = list(rows)

    def add(self, name):
        self.values.append(name)
        return self.read()

    def read(self):
        return list(self.values)


ITEMS = """from host import db
def get(req):
    return {"rows": db.read(), "limit": req.params.get("limit")}
def post(req):
    return db.add(req.require("name"))
"""


@pytest.mark.parametrize("isolation", ["none", "process"])
def test_entry_program_reuses_call_and_current_environment(isolation):
    live = Rows(["original"])

    def trial(ctx):
        return {
            "db": ctx.scope.resource(
                ctx.target, lambda: Rows(live.read() if ctx.scope.copy_live else ())
            )
        }

    cfg = PythonConfig(
        isolation=isolation,
        environments={"live": lambda ctx: {"db": live}, "test": trial},
    )
    with Store(memory=True) as store, store.open("items", python=cfg) as ws:
        enable_apps(ws, AppsConfig(test_environment="test"))
        ws.files.write("app/api/items.py", ITEMS)
        ws.files.write(
            "probe.py",
            """from __future__ import annotations
from host import db, call as request
import sys
assert __name__ == "__main__"
assert __file__.endswith("probe.py")
assert request("items", "POST", json={}).status == 400
assert request("items", "DELETE").status == 405
print(request("items","POST",json={"name": sys.argv[1]}).json)
print(db.read())
""",
        )
        ws.commit()
        out = ws.run_python(
            """from host import call
r=call("items", params={"limit":"3"})
value=r.json
print(r.status)
""",
            keep=["value"],
        )
        assert not out.error and out.stdout == "200\n", out
        assert out.namespace == {"value": {"rows": ["original"], "limit": "3"}}
        out = ws.terminal("python probe.py via-script")
        assert out and out.stdout == "['original', 'via-script']\n" * 2, out
        assert live.read() == ["original", "via-script"]
        for note in (
            python_description(ws),
            terminal_description(ws, split=True),
            ws.terminal("ws-env --help").stdout,
            ws.terminal("ws-env reset test").stdout,
        ):
            assert "live" in note and "ws-curl --env test" in note
        assert (
            ws.run_python(
                "from host import call; print(call('items').json['rows'])"
            ).stdout
            == "['original', 'via-script']\n"
        )
        assert "[]" in ws.terminal("ws-curl --env test $APP_ORIGIN/api/items").stdout
        assert store.sessions() == ["items"]


def test_explicit_import_only_and_no_recursive_composition():
    with Store(memory=True) as store, store.open("a") as ws:
        code = "from host import call\nprint(call('items').json)"
        assert ws.run_python(code).error
        enable_apps(ws)
        ws.files.write("app/api/items.py", "def get(req): return [1,2]")
        ws.files.write("app/api/other.py", code)
        ws.files.write("app/api/broken.py", "def get(:")
        assert ws.run_python("call('items')").error
        assert (
            ws.run_python(
                "unit = '€'; from host import call; print(unit, call('items').json)"
            ).stdout
            == "€ [1, 2]\n"
        )
        assert (
            ws.run_python("call=lambda x:x; print(call('broken'))").stdout == "broken\n"
        )
        result = ws.run_python("""from host import call as get
call = lambda x: x
print(call("broken"), get("items").json)""")
        assert result.stdout == "broken [1, 2]\n", result
        assert not any(k.startswith("nt__") for k in result.namespace)
        kept = ws.run_python(
            "from host import call as query; nt__count = len(query('items').json)",
            keep=["query", "nt__count"],
        )
        assert kept.namespace == {"nt__count": 2}, kept
        assert (
            "does not parse"
            in ws.run_python("from host import call; call('broken')").error
        )
        for invalid in ("../items", "_private", "/api/items"):
            assert (
                "handler name"
                in ws.run_python(f"from host import call; call({invalid!r})").error
            )
        assert (
            "plain string"
            in ws.run_python("from host import call; name='items'; call(name)").error
        )
        assert not ws.terminal("ws-curl -f $APP_ORIGIN/api/other")
        ws.files.write("app/api/items.py", "def get(req):\n    return 1 / 0")
        ws.files.write("check.py", code)
        out = ws.terminal("python check.py")
        assert 'File "app/api/items.py", line 2' in out.stderr, out
        assert 'File "/workspace/check.py", line 2' in out.stderr, out


def test_explicit_host_grant_wins():
    with (
        Store(memory=True) as store,
        store.open("a", python=PythonConfig(host_objects={"call": "custom"})) as ws,
    ):
        enable_apps(ws)
        assert ws.run_python("from host import call; print(call)").stdout == "custom\n"


def test_forked_tool():
    with Store(memory=True) as store, store.open("a") as ws:
        enable_apps(ws)
        ws.files.write("app/api/items.py", "def get(req): return [1,2]")
        ws.commit()
        tools = Toolset(ws, calls="fork", schedules=False)
        reply = tools.terminal(
            """python -c 'from host import call; print(call("items").json)'"""
        )
        assert not reply.is_error and "[1, 2]" in reply.text, reply


@pytest.mark.parametrize("isolation", ["process", "none"])
def test_call_keeps_authoring_subprocess_out_of_test_and_handler_views(isolation):
    cfg = PythonConfig(isolation=isolation, subprocess=True)
    with Store(memory=True) as store, store.open("a", python=cfg) as ws:
        enable_apps(ws)
        ws.runtime.env["PROBE_COLOR"] = "green"
        ws.files.write("app/api/items.py", "def get(req): return [1, 2]")
        ws.files.write(
            "app/api/restricted.py",
            "def get(req):\n    import subprocess\n    return 1",
        )
        ws.files.write(
            "tests/test_restricted.py",
            "def test_probe():\n    import subprocess",
        )
        code = """from host import call
import os, subprocess
print(call("items").json)
print(subprocess.check_output(["echo", os.environ["PROBE_COLOR"]], text=True).strip())
"""
        result = ws.run_python(code)
        assert not result.error and result.stdout == "[1, 2]\ngreen\n", result
        assert not ws.terminal("ws-curl -f $APP_ORIGIN/api/restricted")
        tests = ws.terminal("ws-pytest -q")
        assert not tests and "subprocess" in tests.stdout, tests
        ws.runtime.env["PROBE_COLOR"] = "blue"
        again = ws.terminal("python - <<'PY'\n" + code + "PY")
        assert again and again.stdout == "[1, 2]\nblue\n", again


@pytest.mark.parametrize("isolation", ["none", "process"])
def test_a_pipe_or_a_file_gets_everything_it_prints(isolation):
    cfg = PythonConfig(isolation=isolation, host_objects={"db": Rows(["a"])})
    with Store(memory=True) as store, store.open("items", python=cfg) as ws:
        enable_apps(ws, AppsConfig())
        ws.files.write("app/api/items.py", ITEMS)
        ws.files.write(
            "many.py",
            "from host import call\n"
            "assert call('items').status == 200\n"
            "for i in range(50_000): print(i)\n",
        )
        for command in (
            "python many.py | wc -l",
            "python many.py > out.txt && cat out.txt | wc -l",
        ):
            result = ws.terminal(command)
            assert (result.exit_code, result.stderr) == (0, "")
            assert result.stdout.strip() == "50000"
