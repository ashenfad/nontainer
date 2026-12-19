"""Workspace Python drives real Termish commands, including app preview requests."""

import pytest

from nontainer import PythonConfig, Store
from nontainer.apps import AppsConfig, enable_apps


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
        subprocess=True,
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


def test_failed_post_rolls_back_in_nested_curl(author):
    ws, _ = author
    ws.files.write(
        "app/api/partial.py",
        """def post(req):
    cache["partial"] = True
    with open("/workspace/partial.txt", "w") as f:
        f.write("unfinished")
    raise ValueError("failed after writing")
""",
    )
    ws.commit()
    before = ws.head
    result = ws.run_python("""
import subprocess
p = subprocess.run(["ws-curl", "-f", "-X", "POST", "/api/partial"],
                   text=True, capture_output=True)
assert p.returncode == 22 and "HTTP 500" in p.stderr, p
assert "failed after writing" in p.stderr, p.stderr
""")
    assert not result.error, result
    assert not ws.files.exists("partial.txt")
    assert "partial" not in ws.cache
    assert not ws.uncommitted and result.commit is None and ws.head == before


def test_failed_post_preserves_pending_python_edits(author):
    ws, _ = author
    ws.files.write("app/api/fail.py", "def post(req): raise ValueError('failed')")
    ws.commit()
    result = ws.run_python("""
import subprocess
with open("draft.txt", "w") as f:
    f.write("keep")
cache["draft"] = "keep"
p = subprocess.run(["ws-curl", "-f", "-X", "POST", "/api/fail"],
                   text=True, capture_output=True)
assert p.returncode == 22 and "HTTP 500" in p.stderr, p
""")
    assert not result.error, result
    assert ws.files.read("draft.txt") == b"keep"
    assert ws.cache["draft"] == "keep"


def test_custom_command_cannot_discard_pending_edits(author):
    ws, _ = author

    def discard(ctx):
        ws.discard()

    ws.runtime.register_command("discard", discard)
    result = ws.run_python("""
import subprocess
cache["draft"] = "keep"
p = subprocess.run(["discard"], text=True, capture_output=True)
assert p.returncode and "active Python call" in p.stderr, p
""")
    assert not result.error, result
    assert ws.cache["draft"] == "keep"


def test_rollback_is_single_use_and_expires_with_its_scope():
    from nontainer.errors import WorkspaceError

    with Store(memory=True) as store, store.open("scoped") as ws:
        with ws.rollback_if_clean() as rollback:
            assert rollback is not None
            ws.cache["partial"] = True
            rollback()
            assert "partial" not in ws.cache
            with pytest.raises(WorkspaceError, match="no longer active"):
                rollback()
        with ws.rollback_if_clean() as expired:
            assert expired is not None
        ws.cache["pending"] = True
        with ws.rollback_if_clean() as unavailable:
            assert unavailable is None
        with pytest.raises(WorkspaceError, match="no longer active"):
            expired()
        assert ws.cache["pending"] is True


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
for command in (["python","-c","pass"],["/bin/echo","hi"],["python3","-c","pass"]):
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
    with pytest.raises(TypeError, match="bool"):
        PythonConfig(subprocess=("ls",))
    with pytest.raises(ValueError, match="standard Python policy"):
        PythonConfig(stdlib=False, subprocess=True)


def test_refuse_conflicting_module():
    from types import ModuleType

    cfg = PythonConfig(modules=(ModuleType("subprocess"),), subprocess=True)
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
            python=PythonConfig(subprocess=True),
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

    cfg = PythonConfig(isolation="process", subprocess=True)
    with Store(memory=True) as store, store.open("calendar") as provider:
        provider.files.write("events.py", "pass")
        provider.files.write("shared/slots/ABOUT.md", "Calendar slots")
        provider.files.write("shared/slots/__init__.py", "SLOT = 30")
        provider.files.write(
            "shared/slots/pyproject.toml", '[project]\nname="slots"\nversion="1.0.0"\n'
        )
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
assert check_output(["ws-git", "status"], text=True) == ""
check_output(["ws-lib", "install", "slots"])
assert "slots" in check_output(["ws-lib", "ls"], text=True)
""")
            assert not r.error, r


def test_capabilities_and_environment_are_per_call(author):
    from nontainer.adapters.tools import Toolset

    ws, _ = author
    tools = Toolset(ws, schedules=False)
    note = tools.description("run_python")
    assert "subprocess.run" in note and "help" in note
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


def test_live_registry_and_termish_dispatch(author):
    ws, _ = author
    assert ws.run_python("from subprocess import run; run(['greet'])").error

    def greet(ctx):
        ctx.stdout.write("hello " + " ".join(ctx.args))

    ws.runtime.register_command("greet", greet)
    result = ws.run_python(r"""
from subprocess import check_output, run
import os
def output(*args, data=None):
    return check_output(list(args), input=data, text=True)

assert "greet" in output("help")
assert output("which", "greet").strip() == "greet"
assert output("greet", "a b", "*") == "hello a b *"
assert output("command","greet","there") == "hello there"
assert output("xargs","greet",data="world") == "hello world"
assert output("find","app","-name","lessons.py","-exec","greet","{}",";").startswith("hello ")
assert output("sed", "s/blue/red/", data="blue\n") == "red\n"
start = os.getcwd()
run(["mkdir", "child"], check=True)
run(["cd", "child"], check=True)
assert output("pwd").strip() == start == os.getcwd()
assert "child" in output("ls")
""")
    assert not result.error, result


def test_nested_history_and_python_calls(author):
    from nontainer.wsgit import register_wsgit

    ws, _ = author
    register_wsgit(ws)
    assert ws.terminal("ws-git commit -m base")
    before = len(list(ws.log()))
    result = ws.run_python(r"""
from subprocess import run
with open("draft", "w") as f:
    f.write("pending")
run(["ws-git", "add", "draft"], check=True)
for args in (["commit","-m","inner"], ["checkout","HEAD"], ["stash"], ["stash","pop"],
             ["merge","other"], ["revert","HEAD"], ["branch","other"]):
    p = run(["ws-git", *args], capture_output=True, text=True)
    assert p.returncode and "active Python call" in p.stderr, p
for args in (["command","ws-git","commit","-m","inner"],
             ["xargs","ws-git","commit","-m"],
             ["which","python"], ["command","python3","-c","pass"],
             ["xargs","python","-c"]):
    assert run(args, input="pass", capture_output=True, text=True).returncode, args
# find treats -exec failure as a false predicate. The diagnostic is on stderr.
p = run(["find","draft","-exec","ws-git","commit","-m","{}",";"], capture_output=True, text=True)
assert "active Python call" in p.stderr, p
assert "draft" in run(["ws-git","status"], capture_output=True, text=True).stdout
""")
    assert not result.error, result
    assert result.commit and len(list(ws.log())) == before + 1
    assert ws.terminal("ws-git commit -m outer")


def test_custom_command_cannot_reenter_author(author):
    ws, _ = author

    def nested(ctx):
        ws.run_python("print(1)")

    ws.runtime.register_command("nested", nested)
    result = ws.run_python("""
from subprocess import run
p = run(["nested"], text=True, capture_output=True)
assert p.returncode and "active Python call" in p.stderr, p
""")
    assert not result.error, result


def test_custom_command_writes_belong_to_python(author):
    ws, _ = author

    def write(ctx):
        ws.files.write("from-command", "one")

    def commit(ctx):
        ws.commit()

    def checkpoint(ctx):
        ws.index.commit("inner")

    ws.runtime.register_command("write-it", write)
    ws.runtime.register_command("commit-it", commit)
    ws.runtime.register_command("checkpoint", checkpoint)
    before = len(list(ws.log()))
    result = ws.run_python("""
from subprocess import run
run(["write-it"], check=True)
assert open("from-command").read() == "one"
for name in ("commit-it", "checkpoint"):
    p = run([name], text=True, capture_output=True)
    assert p.returncode and "active Python call" in p.stderr, p
""")
    assert not result.error, result
    assert result.commit and len(list(ws.log())) == before + 1


def test_nested_pytest_uses_separate_view(author):
    ws, _ = author
    ws.files.write("tests/test_inner.py", "def test_one(): assert 1 + 1 == 2")
    result = ws.run_python("""
from subprocess import run
p = run(["ws-pytest", "tests/test_inner.py"], capture_output=True, text=True)
assert p.returncode == 0 and "1 passed" in p.stdout, p
""")
    assert not result.error, result


def test_nested_command_cannot_refresh_or_publish_author(author):
    ws, _ = author

    def publish(ctx):
        ws.commit(expect_head=ws.head)

    def refresh(ctx):
        ws.refresh()

    ws.runtime.register_command("publish", publish)
    ws.runtime.register_command("refresh", refresh)
    result = ws.run_python("""
from subprocess import run
for command in ("publish", "refresh"):
    p = run([command], text=True, capture_output=True)
    assert p.returncode and "active Python call" in p.stderr, p
""")
    assert not result.error, result
