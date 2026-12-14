"""The same library import in the authoring tree and an offline consumer."""

import json
from contextlib import closing, contextmanager, nullcontext

from nontainer import Store
from nontainer.apps import AppsConfig, enable_apps, request
from nontainer.commons import Commons
from nontainer.schedule_fires import run_fire
from nontainer.schedule_registry import ScheduleRegistry

CODE = "from streaks import bonus; print(bonus(3))"


@contextmanager
def workspace(store, session, *peers, root="/workspace"):
    view = Commons(store, sessions=peers, viewer=session, libraries=True)
    with closing(view), store.open(session, mounts=view.mounts, root=root) as ws:
        view.register(ws)
        yield ws


def author(ws):
    ws.files.write("shared/streaks/__init__.py", "from .core.points import bonus")
    ws.files.write("shared/streaks/core/__init__.py", "")
    ws.files.write(
        "shared/streaks/core/points.py",
        "def bonus(n):\n"
        "    with open(__file__.rsplit('/', 1)[0] + '/rate') as rate:\n"
        "        return n * int(rate.read())",
    )
    ws.files.write("shared/streaks/core/rate", "2")


def check_surfaces(store, session, ws, expected):
    assert ws.run_python(CODE).stdout == f"{expected}\n"
    assert ws.terminal(f"python -c '{CODE}'").stdout == f"{expected}\n"
    ws.files.write(
        "app/api/check.py",
        "from streaks import bonus\ndef get(req):\n    return {'points': bonus(3)}",
    )
    response = enable_apps(ws, AppsConfig()).dispatch(request("GET", "/api/check"))
    assert response.status == 200
    assert json.loads(response.content) == {"points": expected}
    ws.files.write(
        "cron/check.cron",
        f"# home={session} since=2020-01-01T00:00:00Z\n@hourly python -c '{CODE}'\n",
    )
    fire = run_fire(
        store,
        session,
        "check",
        registry=ScheduleRegistry(store),
        open=lambda *_: nullcontext(ws),
        manual=True,
    )
    assert fire.state == "ok", fire
    assert fire.output_tail.strip() == str(expected)


def test_same_import_before_publication_and_after_source_deletion(tmp_path):
    with Store(tmp_path / "store") as store:
        with workspace(store, "owner") as owner:
            author(owner)
            check_surfaces(store, "owner", owner, 6)
            owner.files.write("shared/streaks/core/rate", "4")
            assert owner.run_python(CODE).stdout == "12\n"
            owner.files.write("shared/streaks/ABOUT.md", "A streak bonus")
        with workspace(store, "game", "owner") as game:
            assert not game.run_python(CODE)
            assert game.terminal("ws-lib install streaks")
            assert game.run_python(CODE).stdout == "12\n"
            assert not game.terminal("echo 8 > vendor/streaks/core/rate")
            assert game.terminal("cat vendor/streaks/core/rate").stdout.strip() == "4"
        store.delete("owner", min_age=0)
        with workspace(store, "game") as game:
            check_surfaces(store, "game", game, 12)
            assert (
                game.run_python(
                    CODE.replace("from streaks", "from vendor.streaks")
                ).stdout
                == "12\n"
            )
        with store.open("game") as plain:
            assert not plain.files.exists("libs")
            assert not plain.run_python(CODE)


def test_fork_updates_and_rewinds_its_own_dependency():
    with Store(memory=True) as store:
        with store.open("owner") as owner:
            author(owner)
            owner.files.write("shared/streaks/ABOUT.md", "A streak bonus")
        with workspace(store, "game", "owner") as game:
            assert game.terminal("ws-lib install streaks")
            game.files.write("shared/score/__init__.py", "from streaks import bonus")
        with store.open("owner") as owner:
            owner.files.write("shared/streaks/core/rate", "7")
        with workspace(store, "game", "owner") as game, game.fork("trial") as trial:
            script = CODE.replace("streaks", "score")
            trial.files.write("check.py", script)
            saved = trial.commit()
            assert trial.terminal("python check.py").stdout == "6\n"
            assert trial.terminal("ws-lib update streaks")
            assert trial.terminal("python check.py").stdout == "21\n"
            assert game.run_python(script).stdout == "6\n"
            trial.checkout(saved)
            assert trial.terminal("python check.py").stdout == "6\n"
