"""Committed, visible dependency declarations over the real Commons commands."""

import json
from contextlib import closing, contextmanager
from dataclasses import asdict

import pytest
from monkeyfs import VirtualFS

from nontainer import Store
from nontainer.commons import Commons

SOURCE = "owner:shared/kit"


@contextmanager
def project(store, name, peers):
    with (
        closing(Commons(store, viewer=name, sessions=peers)) as view,
        store.open(name, mounts=view.mounts) as ws,
    ):
        view.register(ws)
        yield view, ws


@pytest.fixture
def network():
    with Store(memory=True) as store:
        with store.open("owner") as ws:
            ws.files.write("shared/kit/ABOUT.md", "Schedule")
            ws.files.write("shared/kit/__init__.py", "raise Exception()")
            ws.files.write("shared/kit/dist/index.js", "export const a = 1")
            ws.files.write(
                "shared/kit/pyproject.toml", '[project]\nname="kit"\nversion="1.0.0"'
            )
            ws.files.write(
                "shared/kit/service.toml", '[service]\nroutes=["GET /api/rows"]'
            )
            ws.files.write("app/api/rows.py", "def get(req): raise Exception()")
        with project(store, "dash", ["owner"]) as (_, ws):
            assert ws.terminal("ws-lib install kit")
            assert ws.terminal("ws-service use kit")
            assert ws.terminal("ws-service use kit --as shifts")
        yield store


def test_mixed_contribution_and_aliases_survive_withdrawal(network):
    with network.open("owner") as ws:
        ws.files.remove("shared/kit/service.toml")
        ws.files.write("shared/kit/__init__.py", "updated")
    with project(network, "owner", ["dash"]) as (view, ws):
        report = view.dependencies(source=SOURCE)
        assert not report.incomplete
        lib, service, alias = report
        assert [(d.kind, d.local) for d in report] == [
            ("library", "kit"),
            ("service", "kit"),
            ("service", "shifts"),
        ]
        assert {d.consumer for d in report} == {"dash"}
        assert lib.version == "1.0.0" and len(lib.revision) == 64
        assert service.routes == alias.routes == ("GET /api/rows",)
        assert (
            view.dependencies()
            == view.dependencies(consumer="dash", provider="owner")
            == report
        )
        assert not view.dependencies(source="owner:shared/nope").edges
        assert not view.dependencies(source=SOURCE, provider="dash").edges
        assert ws.terminal("ws-commons deps --json").stdout == "[]\n"
        rows = ws.terminal("ws-commons deps --consumers --jsonl")
        assert rows and [
            json.loads(line) for line in rows.stdout.splitlines()
        ] == json.loads(json.dumps([asdict(d) for d in report]))
        assert (
            "dash library kit -> owner:shared/kit"
            in ws.terminal("ws-commons deps --consumers").stdout
        )
    with project(network, "dash", ["owner"]) as (view, ws):
        assert len(json.loads(ws.terminal("ws-commons deps --json").stdout)) == 3
        assert ws.terminal("ws-lib remove kit")
        assert view.dependencies().edges == (service, alias)
        with ws.fork("child") as child:
            assert not child.terminal("ws-commons deps")
            assert not child.terminal("ws-commons deps --consumers")


def test_visibility_refresh_filters_both_ends_and_reads_only_manifests(
    network, monkeypatch
):
    peers = ["dash", "owner"]
    seen = []
    original = VirtualFS.read

    def watch(fs, path, *args, **kw):
        seen.append(path)
        return original(fs, path, *args, **kw)

    monkeypatch.setattr(VirtualFS, "read", watch)
    with closing(Commons(network, viewer="observer", sessions=lambda: peers)) as view:
        assert len(view.dependencies(consumer="dash").edges) == 3
        assert seen == ["/workspace/ws-libs.toml", "/workspace/ws-services.toml"]
        assert view._collection._captured is None
        peers.remove("owner")
        seen.clear()
        assert not view.dependencies(source=SOURCE).edges and not seen
        assert not view.dependencies().edges
        peers[:] = ["owner"]
        assert not view.dependencies(consumer="dash").edges
        peers.append("dash")
        assert len(view.dependencies(provider="owner").edges) == 3
    with pytest.raises(ValueError, match="Closed"):
        view.dependencies()


def test_sparse_and_malformed(network):
    with network.open("dash") as ws, ws.fork("partial", paths=["app"]):
        pass
    with network.open("bad") as bad:
        bad.files.write("ws-libs.toml", "not toml")
        bad.files.write("ws-services.toml", "not toml")
    with project(network, "owner", ["partial", "dash", "bad"]) as (view, ws):
        assert not view.dependencies(consumer="partial").edges
        report = view.dependencies(provider="owner")
        assert report.incomplete and len(report.edges) == 3
        result = ws.terminal("ws-commons deps --consumers --json")
        assert not result and "Incomplete" in result.stderr
        assert len(json.loads(result.stdout)) == 3
        assert not view.dependencies(consumer="dash").incomplete


def test_query_uses_one_audience_for_both_endpoints(network):
    # The directory switches between disjoint audiences. No single snapshot
    # ever permits this observer to see an edge between dash and owner.
    changes = iter([["owner"], ["dash"], ["owner", "dash"]])
    with closing(
        Commons(network, viewer="observer", sessions=lambda: next(changes))
    ) as view:
        assert not view.dependencies().edges
        assert not view.dependencies(consumer="dash", provider="owner").edges
        assert len(view.dependencies().edges) == 3


def test_combined_query_warns_even_when_legacy_pin_lookup_skips_bad_rows(network):
    with network.open("broken") as ws:
        ws.files.write("ws-libs.toml", "not toml")
    with project(network, "owner", ["broken", "dash"]) as (view, ws):
        result = ws.terminal("ws-lib consumers kit --json")
        assert result.exit_code == 0
        assert [row["session"] for row in json.loads(result.stdout)] == ["dash"]
        combined = ws.terminal("ws-commons deps --consumers --json")
        assert combined.exit_code == 1 and "Incomplete" in combined.stderr
        assert len(json.loads(combined.stdout)) == 3
        # A library error should leave the service-specific lookup unaffected.
        assert ws.terminal("ws-service consumers kit --json")
        assert view.dependencies(consumer="broken").incomplete


def test_dependency_filters_preserve_separate_audiences(network, monkeypatch):
    with closing(Commons(network, viewer="observer", sessions=[])) as view:
        policy = {"contributions": {"owner"}, "consumers": {"dash"}}
        monkeypatch.setattr(view, "_audiences", lambda: policy)
        assert len(view.dependencies().edges) == 3
        policy["consumers"].clear()
        assert not view.dependencies(provider="owner").edges
        policy["consumers"].add("dash")
        policy["contributions"].clear()
        assert not view.dependencies(consumer="dash").edges
