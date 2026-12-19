"""Workspace Python drives real Termish commands, including app preview requests."""

import pytest

from nontainer import PythonConfig, Store
from nontainer.apps import AppsConfig, enable_apps

COMMANDS = ("ws-curl", "ws-env", "echo", "cat", "tee", "false", "pwd")


class Rows:
    def __init__(self):
        self.values = []

    def rows(self):
        return self.values

    def put(self, row):
        self.values.append(row)
        return row


@pytest.fixture(params=["process", "none"])
def author(request):
    live = Rows()
    cfg = PythonConfig(
        isolation=request.param,
        subprocess_commands=COMMANDS,
        environments={
            "live": lambda _: {"db": live},
            "test": lambda ctx: {"db": ctx.scope.resource(ctx.target, Rows)},
        },
    )
    with Store(memory=True) as store, store.open("author", python=cfg) as ws:
        enable_apps(ws, AppsConfig(test_environment="test"))
        ws.files.write(
            "app/api/lessons.py",
            """from host import db
def get(req): return db.rows()
def post(req): return db.put(req.json)
""",
        )
        ws.commit()
        yield ws, live


def test_argv(author, monkeypatch):
    ws, live = author
    monkeypatch.setenv("ONLY_HOST", "redacted")
    ws.runtime.env["COLOR"] = "green"
    r = ws.run_python("""
import os, subprocess
from subprocess import run, check_output, CalledProcessError
assert os.getenv('ONLY_HOST') is None
assert os.environ['COLOR']=='green'
os.environ['COLOR']='changed'
args=['echo','$HOME','*',';','a b']
p=run(args,text=True,capture_output=True,check=True)
assert p.stdout=='$HOME * ; a b\\n' and p.stderr=='' and p.args==args and p.returncode==0
assert check_output(['cat'],input=b'\\xff')==b'\\xff'
assert run(['false']).returncode==1
try:
    run(['cat','missing'],capture_output=True,check=True)
except CalledProcessError as e:
    print(e.returncode,e.stderr)
""")
    assert not r.error, r
    assert "missing" in r.stdout
    assert (
        ws.run_python("import os; print(os.getenv('COLOR'))").stdout.strip() == "green"
    )


def test_preview(author):
    ws, live = author
    code = """
import subprocess, json, os
subprocess.run(['ws-env','reset','test'],check=True)
url=os.environ['APP_ORIGIN']+'/api/lessons'
def request(*args):
    result=subprocess.run(['ws-curl','--env','test','-f',*args,url],check=True,capture_output=True,text=True)
    assert 'environment test' in result.stderr, result.stderr
    return json.loads(result.stdout)
assert request()==[]
row={'student':'Jo','slot':'10:00'}
assert request('--json',json.dumps(row))==row
assert json.loads(subprocess.check_output(['ws-curl','--env','test',url],text=True))==[row]
print('ok')
"""
    r = ws.terminal("python - <<'PY'\n" + code + "\nPY")
    assert r and "ok" in r.stdout, r
    assert not live.rows()
    assert "Jo" in ws.terminal("ws-curl --env test $APP_ORIGIN/api/lessons").stdout


def test_curl_status_in_python(author):
    ws, _ = author
    result = ws.run_python(r"""
import json, os, subprocess
response = subprocess.run(
    ["ws-curl", "--env", "test", "-w", "\n%{http_code}", os.environ["APP_ORIGIN"] + "/api/lessons"],
    capture_output=True, text=True, check=True,
)
body, status = response.stdout.rsplit("\n", 1)
assert status == "200"
assert json.loads(body) == []
""")
    assert not result.error, result


def test_outer_commit_and_cwd(author):
    ws, _ = author
    ws.files.write("inner/a", "start")
    ws.commit()
    before = len(list(ws.log()))
    r = ws.run_python(
        """
import os,subprocess
from subprocess import run,check_output
assert os.getenv("PWD")==os.getcwd()
assert check_output(["pwd"],text=True).strip()==os.getcwd()
with open("a","w") as f:
    f.write("edited")
assert check_output(["cat","a"])==b"edited"
run(["tee","b"],input="other",text=True,check=True,capture_output=True)
assert open("b").read()=="other"
print("start")
run(["echo","message"])
print("end")
""",
        cwd="inner",
    )
    assert not r.error, r
    assert r.stdout == "start\nmessage\nend\n"
    assert r.commit and len(list(ws.log())) == before + 1
    assert (
        ws.files.read("inner/a") == b"edited" and ws.files.read("inner/b") == b"other"
    )


def test_live_and_handler_boundaries(author):
    ws, live = author
    ws.files.write(
        "app/api/boundary.py",
        """def get(req):
    import os
    try:
        import subprocess
    except ImportError:
        try:
            return os.environ["HOME"]
        except AttributeError:
            return "restricted"
    return "unexpected"
""",
    )
    ws.commit()
    r = ws.run_python("""
import os, subprocess
url = os.environ["APP_ORIGIN"] + "/api/"
p = subprocess.run(["ws-curl","--json",'{"student":"real"}',url+"lessons"],text=True,capture_output=True,check=True)
assert "environment live" in p.stderr, p
print(subprocess.check_output(["ws-curl",url+"boundary"],text=True))
""")
    assert not r.error and "restricted" in r.stdout, r
    assert live.rows() == [{"student": "real"}]
    ws.tags.add("published")
    with ws.tags.at("published") as frozen:
        assert frozen.run_python("import subprocess").error
        assert frozen.run_python("import os; print(os.environ)").error


def test_refusals_and_call_limit(author):
    ws, _ = author
    r = ws.run_python("""
import subprocess
for command in (["python","-c","pass"],["/bin/echo","hi"],["ws-env","run","ls"],["ws-git","status"],["ls"]):
    try:
        subprocess.run(command)
    except (PermissionError,FileNotFoundError):
        continue
    assert False, command
try:
    subprocess.run(["echo","hi"],shell=True)
except ValueError:
    pass
else:
    assert False
for i in range(33):
    subprocess.run(["false"])
""")
    assert r.error and "budget exhausted" in r.error, r
    assert not ws.run_python('import subprocess; subprocess.run(["false"])').error


def test_default_stays_closed():
    with Store(memory=True) as store, store.open("plain") as ws:
        assert ws.run_python("import subprocess").error
        assert ws.run_python("import os; print(os.environ)").error
    with pytest.raises(ValueError):
        PythonConfig(subprocess_commands=("python",))
    with pytest.raises(ValueError, match="standard Python policy"):
        PythonConfig(stdlib=False, subprocess_commands=("cat",))


def test_refuse_conflicting_module():
    from types import ModuleType

    cfg = PythonConfig(
        modules=(ModuleType("subprocess"),), subprocess_commands=("cat",)
    )
    with (
        Store(memory=True) as store,
        pytest.raises(ValueError, match="subprocess grant"),
    ):
        store.open("conflict", python=cfg)


def test_dud_refuses_virtual_commands():
    pytest.importorskip("dud")
    from nontainer.errors import NotSupportedError
    from nontainer.executor_dud import DudExecutor

    with (
        Store(memory=True) as store,
        pytest.raises(NotSupportedError, match="LocalExecutor"),
    ):
        store.open(
            "guest",
            python=PythonConfig(subprocess_commands=("cat",)),
            executor_factory=lambda: DudExecutor(backend="subprocess"),
        )


def test_terminal_local_variables_stay_local(author):
    ws, _ = author
    ws.runtime.env["COLOR"] = "green"
    result = ws.terminal(
        "COLOR=blue; python -c 'import os; print(os.getenv(\"COLOR\"))'"
    )
    assert result and result.stdout.strip() == "blue", result
    assert (
        ws.run_python("import os; print(os.getenv('COLOR'))").stdout.strip() == "green"
    )


def test_command_size_limits(author):
    ws, _ = author
    ws.files.write("big", "a" * (1024 * 1024 + 1))
    result = ws.run_python("""
import subprocess
for args, data in [(["cat"], b"x" * 1048576), (["cat", "big"], None)]:
    try:
        subprocess.check_output(args, input=data)
    except ValueError as exc:
        print(str(exc))
    else:
        assert False
""")
    assert not result.error, result
    assert "input too large" in result.stdout and "output exceeds" in result.stdout


def test_commons_discovery_from_python():
    from contextlib import closing

    from nontainer.commons import Commons
    from nontainer.wsgit import register_wsgit

    cfg = PythonConfig(
        isolation="process", subprocess_commands=("ws-git", "ws-service", "ws-lib")
    )
    with Store(memory=True) as store, store.open("calendar") as provider:
        provider.files.write("events.py", "pass")
        provider.commit()
        with (
            closing(
                Commons(store, sessions=["planner", "calendar"], viewer="planner")
            ) as view,
            store.open("planner", mounts=view.mounts, python=cfg) as ws,
        ):
            view.register(ws)
            register_wsgit(ws)
            r = ws.run_python("""
from subprocess import check_output
import json
assert "events.py" in check_output(["ws-git","ls","calendar"],text=True)
assert json.loads(check_output(["ws-service","ls","--json"]))==[]
assert json.loads(check_output(["ws-lib","outdated","--json"]))==[]
for verb in (["ws-git","commit"],["ws-lib","install"],["ws-service","use"]):
    try:
        check_output(verb)
    except PermissionError:
        continue
    assert False
""")
            assert not r.error, r


def test_capabilities_and_environment_are_per_call(author):
    from nontainer.adapters.tools import Toolset

    ws, _ = author
    tools = Toolset(ws, schedules=False)
    note = tools.description("run_python")
    assert "subprocess.run" in note and "ws-env reset" in note
    assert "ws-git" not in note
    ws.files.write(
        "vars.py",
        "from os import environ, getenv\ndef origin(): return getenv('APP_ORIGIN'),environ.get('APP_ORIGIN')",
    )
    ws.commit()
    ws.runtime.env["APP_ORIGIN"] = "http://first.local"
    r = ws.terminal("python -c 'from vars import origin; print(origin())'")
    assert r and r.stdout.count("http://first.local") == 2, r
    ws.runtime.env["APP_ORIGIN"] = "http://second.local"
    r = ws.run_python("from vars import origin; print(origin())")
    assert not r.error and r.stdout.count("http://second.local") == 2, r
