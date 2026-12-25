"""``ws-git tag --store``: finding what the host published or tagged."""

import pytest

from nontainer import Store
from nontainer.wsgit import register_wsgit


@pytest.fixture
def ws():
    with Store(memory=True) as store, store.open("home") as ws:
        register_wsgit(ws)
        yield ws


def listed(ws):
    result = ws.terminal("ws-git tag --store")
    assert result, result.stderr
    return result.stdout.splitlines()


def test_newest_first_by_time_not_name(ws, monkeypatch):
    clock = iter([100.0, 300.0, 200.0])
    times = {}
    for name in ("a", "b", "c"):
        ws.store.tags.add(ws, name)
        times[name] = next(clock)
    infos = ws.store.tags.list_info()
    from dataclasses import replace

    described = {n: replace(i, time=times[n]) for n, i in infos.items()}
    described["undated"] = replace(infos["a"], name="undated", time=None)
    monkeypatch.setattr(ws.store, "_raw_tag_infos", lambda: described)
    assert [line.split()[0] for line in listed(ws)] == ["b", "c", "a", "undated"]


def test_published_versions_carry_the_publications_title(ws):
    store = ws.store
    ws.files.write("app/index.html", "one")
    ws.commit()
    store.publish(ws, "scoreboard")
    ws.files.write("app/index.html", "two")
    ws.commit()
    store.publish(ws, "scoreboard", info={"title": "Its own"})
    assert [line.split(" ", 3)[3:] for line in listed(ws)] == [['"Its own"'], []]
    store.set_meta("scoreboard", {"title": 'Score\n"board"'})
    (second, first) = listed(ws)
    assert second.startswith("scoreboard/v2 -> ") and second.endswith(' "Its own"')
    assert first.startswith("scoreboard/v1 -> ")
    assert first.endswith(' "Score\\n\\"board\\""')
    for title in (7, "", None):
        store.set_meta("scoreboard", {"title": title})
        assert listed(ws)[1].count(" ") == 2


def test_a_tag_outlives_the_session_that_made_it(ws):
    store = ws.store
    with store.open("maker") as maker:
        maker.files.write("a.txt", "kept")
        store.tags.add(maker, "release")
    store.delete("maker", min_age=0)
    assert listed(ws)[0].startswith("release -> ")
    assert ws.terminal("ws-git show release:a.txt").stdout == "kept"
