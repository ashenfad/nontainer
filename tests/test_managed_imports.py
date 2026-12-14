from contextlib import closing, nullcontext

import pytest

from nontainer import Store
from nontainer.apps import AppsConfig, enable_apps, request
from nontainer.commons import Commons
from nontainer.schedule_fires import run_fire
from nontainer.schedule_registry import ScheduleRegistry


def publish(store, value):
    with store.open("author") as ws:
        ws.files.write("shared/points/__init__.py", "from .detail import score")
        ws.files.write(
            "shared/points/detail.py",
            "def score():\n    with open(__file__.rsplit('/',1)[0]+'/value') as f:\n        return int(f.read())",
        )
        ws.files.write("shared/points/value", str(value))
        ws.files.write("shared/points/ABOUT.md", "Game score")
        ws.files.write("shared/calendar/ABOUT.md", "calendar")
        ws.files.write("shared/calendar/__init__.py", "special=7")


def view(store, **opts):
    return Commons(store, sessions=["author"], viewer="game", **opts)


def test_order_resources_alias_and_surfaces():
    with Store(memory=True) as store:
        publish(store, 4)
        with (
            closing(view(store)) as v,
            store.open("game", mounts=v.mounts) as ws,
        ):
            v.register(ws)
            assert not ws.files.exists("libs")
            assert (
                "Python: import points" in ws.terminal("ws-lib install points").stdout
            )
            assert ws.terminal("ws-lib install calendar --as dates")
            ws.files.write(
                "shared/bonus/__init__.py",
                "from dates import special\nfrom points import score\nn=special+score()",
            )
            code = (
                "from bonus import n; import calendar; print(n,calendar.isleap(2024))"
            )
            assert ws.run_python(code).stdout == "11 True\n"
            assert ws.terminal(f"python -c '{code}'").stdout == "11 True\n"
            ws.files.write(
                "app/api/test.py", "from bonus import n\ndef get(req): return str(n)"
            )
            resp = enable_apps(ws, AppsConfig()).dispatch(request("GET", "/api/test"))
            assert resp.status == 200 and str(resp.content) in ("11", "b'11'")
            ws.files.write(
                "cron/test.cron",
                f"# home=game since=2020-01-01T00:00:00Z\n@hourly python -c '{code}'\n",
            )
            result = run_fire(
                store,
                "game",
                "test",
                registry=ScheduleRegistry(store),
                open=lambda *_: nullcontext(ws),
                manual=True,
            )
            assert result.state == "ok" and "11 True" in result.output_tail
            ws.files.write("shared/points/__init__.py", "def score(): return 5")
            assert ws.run_python(code).stdout == "12 True\n"
            ws.files.write("points.py", "def score(): return 6")
            assert ws.run_python(code).stdout == "13 True\n"


def test_protection_updates_and_rewind():
    with Store(memory=True) as store:
        publish(store, 4)
        with (
            closing(view(store)) as v,
            store.open("game", mounts=v.mounts) as ws,
        ):
            v.register(ws)
            assert ws.terminal("ws-lib install points")
            old = ws.commit()
            for cmd in (
                "echo bad > vendor/points/value",
                "cd vendor && echo bad > points/value",
                "echo bad > ./ws-libs.toml",
                "rm ws-libs.toml",
                "rm -rf vendor",
                "mv vendor /tmp/x",
                "mkdir vendor/new",
                'python -c \'open("vendor/points/value","w").write("2")\'',
            ):
                assert not ws.terminal(cmd), cmd
            assert not ws.run_python("open('ws-libs.toml','w').write('bad')")
            with pytest.raises(PermissionError):
                ws.files.fs.write_many({"/workspace/vendor/points/value": b"9"})
            assert ws.files.get("vendor/points/value") == b"4"
        publish(store, 8)
        with (
            closing(view(store)) as v,
            store.open("game", mounts=v.mounts) as ws,
        ):
            v.register(ws)
            assert ws.terminal("ws-lib update points")
            assert ws.files.get("vendor/points/value") == b"8"
            ws.checkout(old)
            assert ws.files.get("vendor/points/value") == b"4"
            with ws.fork("side") as child:
                assert not child.terminal("rm ws-libs.toml")


def test_remove_one_alias_without_a_source_and_rewind():
    with Store(memory=True) as store:
        publish(store, 4)
        with closing(view(store)) as v, store.open("game", mounts=v.mounts) as ws:
            v.register(ws)
            assert "granted module" in ws.terminal("ws-lib install calendar").stdout
            ws.files.write("points.py", "score=1")
            result = ws.terminal("ws-lib install points")
            assert result and "points.py" in result.stdout and "--as" in result.stdout
            assert ws.terminal("ws-lib install points --as local_score")
            assert ws.terminal("ws-lib remove points")
            assert not ws.files.exists("vendor/points")
            assert ws.files.exists("points.py")
            assert ws.terminal("ws-lib remove calendar")
            assert not ws.terminal("ws-lib remove points")
            assert ws.terminal("ws-lib install points")
            assert ws.terminal("ws-lib remove points")
            old = ws.commit()
        store.delete("author", min_age=0)
        with closing(view(store)) as v, store.open("game", mounts=v.mounts) as ws:
            v.register(ws)
            assert ws.terminal("ws-lib remove local_score")
            assert not ws.files.exists("ws-libs.toml")
            assert not ws.files.exists("vendor/local_score")
            assert ws.terminal("ws-lib ls").stdout == ""
            assert v._captured_listings is None
            ws.checkout(old)
            assert (
                ws.run_python("from local_score import score; print(score())").stdout
                == "4\n"
            )
            ws.provider.fs.write("/workspace/vendor/local_score/value", b"7")
            lock = ws.files.get("ws-libs.toml")
            assert not ws.terminal("ws-lib remove local_score")
            assert ws.files.get("ws-libs.toml") == lock
            assert ws.files.get("vendor/local_score/value") == b"7"


def test_commons_includes_libraries_even_without_peers():
    with Store(memory=True) as store:
        with store.open("game") as ws:
            assert ws.terminal("mkdir vendor && echo original > vendor/file")
            assert not ws.terminal("ws-lib ls")
            ws.files.write("shared/toy/__init__.py", "value=1")
            assert ws.run_python("import toy").error
        with closing(Commons(store, viewer="game", sessions=[])) as view:
            assert "ws-lib install" in view.primer
            with (
                closing(view.fresh()) as fresh,
                store.open("game", mounts=fresh.mounts) as ws,
            ):
                fresh.register(ws)
                assert ws.terminal("ws-commons ls")
                assert ws.terminal("ws-lib ls")
                assert not ws.terminal("echo changed > vendor/file")
                assert ws.files.get("vendor/file") == b"original\n"
                assert (
                    ws.run_python("from toy import value; print(value)").stdout == "1\n"
                )
        with store.open("game") as ws:
            assert ws.terminal("echo changed > vendor/file")
            assert ws.run_python("import toy").error
