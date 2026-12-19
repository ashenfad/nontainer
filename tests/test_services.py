"""Service declarations and managed bindings over real Commons views."""

from __future__ import annotations

import json
import tomllib
from contextlib import closing, contextmanager

import pytest
from kvgit import Snapshot
from monkeyfs import VirtualFS

from nontainer import Mount, Store
from nontainer.commons import Commons
from nontainer.services import capture_bindings, read_bindings, resolve_binding
from nontainer.wsgit import register_wsgit

LOCK = "ws-services.toml"
SERVICE = "shared/kit/service.toml"
ROUTES = ["GET /api/coverage", "GET /api/records"]
HANDLER = "raise AssertionError('must not run')\ndef get(req): return []"


@pytest.fixture
def store():
    with Store(memory=True) as store:
        yield store


def declaration(routes=ROUTES):
    return f"[service]\nroutes = {json.dumps(routes)}"


def publish(store, session="owner", *, root="/workspace"):
    with store.open(session, root=root) as ws:
        ws.files.write("shared/kit/ABOUT.md", "Staffing shifts")
        ws.files.write(SERVICE, declaration(ROUTES[::-1]))
        ws.files.write("app/api/coverage.py", HANDLER)
        ws.files.write("app/api/records.py", HANDLER)
        return ws.commit()


@contextmanager
def project(
    store,
    session="home",
    *,
    peers=("owner",),
    root="/workspace",
    **kwargs,
):
    view = Commons(store, viewer=session, sessions=peers, root=root)
    with (
        closing(view),
        store.open(session, mounts=view.mounts, root=root, **kwargs) as ws,
    ):
        view.register(ws)
        yield ws


def rows(ws):
    return json.loads(ws.terminal("ws-service ls --json").stdout)


def test_disabled_and_unused_views_do_not_inspect_offers(store, monkeypatch):
    head = publish(store)
    reads = []
    original = Snapshot._raw_many

    def observe(snapshot, keys):
        if snapshot.commit == head:
            reads.extend(
                VirtualFS._decode_path(k) for k in keys if VirtualFS._is_vfs_key(k)
            )
        return original(snapshot, keys)

    monkeypatch.setattr(Snapshot, "_raw_many", observe)
    with project(store) as ws:
        assert ws.terminal("echo ready")
        assert rows(ws) == []
        assert not ws.terminal("ws-service remove unknown")
        assert reads == []
    with store.open("home") as plain:
        assert plain.terminal("echo mine > ws-services.toml")
        assert not plain.terminal("ws-service ls")
        assert reads == []
    with pytest.warns(UserWarning, match="Conflicting"), project(store) as ws:
        for cmd in ["ls", "use kit", "remove kit"]:
            result = ws.terminal("ws-service " + cmd)
            assert not result and "preserved" in result.stderr
        assert ws.files.get(LOCK) == b"mine\n"


def test_one_off_requires_application_dispatch(store):
    publish(store)
    with project(store) as ws:
        assert "ws-service call" not in ws.terminal("ws-service help").stdout
        result = ws.terminal("ws-service call kit GET /api/records")
        assert not result and "with_services" in result.stderr
        assert not ws.files.exists(LOCK)
        assert ws.terminal("ws-service use kit")


def test_owner_check_uses_working_files(store):
    with project(store, "owner", autocommit=False) as ws:
        ws.files.write(SERVICE, declaration())
        ws.files.write("app/api/coverage.py", HANDLER)
        ws.files.write("app/api/records.py", HANDLER)
        check = "ws-service check kit"
        assert "ABOUT.md" in ws.terminal(check).stderr
        ws.files.write("shared/kit/ABOUT.md", "Staffing")
        before = ws.terminal(check)
        assert before and "uncommitted" in before.stdout
        assert all(r in before.stdout for r in ROUTES)
        ws.commit()
        ws.files.write("unrelated", "scratch")
        assert "kit: committed" in ws.terminal(check).stdout
        assert ws.terminal("ws-commons ls").stdout == ""
        ws.files.write("app/api/records.py", HANDLER + "\n# changed")
        assert "uncommitted" in ws.terminal(check).stdout


def test_broken_service_still_installs_and_reports_all_errors(store):
    publish(store)
    with store.open("owner") as owner:
        owner.files.write("shared/kit/__init__.py", "value = 42")
        owner.files.write("shared/kit/SKILL.md", "Tips")
        owner.files.write(
            SERVICE, declaration(ROUTES + ["GET /api/third", "GET /api/fourth"])
        )
        owner.files.write("app/api/records.py", "def nested():\n    def get(req): pass")
        owner.files.write("app/api/coverage.py", "sensitive invalid source!!!")
        owner.files.write("app/api/fourth.py", "return 0\ndef get(req): pass")
    with project(store) as ws:
        for verb in ["ls", "search shifts", "info kit"]:
            info = json.loads(ws.terminal(f"ws-commons {verb} --jsonl").stdout)
            assert info["capabilities"] == ["python", "skill", "service"]
            errors = info["service"]["errors"]
            assert len(errors) == 4
            assert "sensitive" not in str(errors)
            assert all(
                any(route in e for e in errors) for route in info["service"]["routes"]
            )
        assert not ws.terminal("ws-service use kit")
        assert ws.terminal("ws-lib install kit")
        assert ws.files.exists("vendor/kit/service.toml")
        assert not ws.files.exists(LOCK)


@pytest.mark.parametrize(
    "raw",
    [
        b"\xff",
        "bad",
        "[service]",
        "[service]\nroutes=[]",
        declaration(["GET /api/records"] * 2),
        declaration() + "\nversion=1",
        declaration() + "\n[other]",
        declaration([1]),
        "[service]\nroutes='GET /api/records'",
        declaration() + "\n#" + ("." * 65536),
        *[
            declaration([route])
            for route in (
                "POST /api/records",  # missing def post
                "HEAD /api/records",
                "OPTIONS /api/records",
                "POST /api/_internal",
                "patch /api/records",
                "GET /api/*",
                "GET /api/_cron",
                "GET /api/a/b",
                "GET /api/a?b",
                "GET /api/../app",
                "GET /api/%2e",
                "GET /api/records/",
            )
        ],
    ],
    ids=lambda value: str(value)[:60],
)
def test_bad_declaration_is_never_bindable(store, raw):
    publish(store)
    with store.open("owner") as ws:
        ws.files.write(SERVICE, raw)
    with project(store) as ws:
        assert json.loads(ws.terminal("ws-commons info kit --json").stdout)["service"][
            "errors"
        ]
        assert not ws.terminal("ws-service use kit")
        assert not ws.files.exists(LOCK)


def test_bind_all_app_methods_and_explicit_replacement(store):
    from nontainer.apps.dispatch import _VERBS

    publish(store)
    verbs = sorted(_VERBS)
    assert verbs == ["delete", "get", "patch", "post", "put"]
    methods = [f"{verb.upper()} /api/records" for verb in verbs]
    with project(store, "owner") as ws:
        ws.files.write(
            "app/api/records.py",
            "\n".join(f"def {verb}(req): return True" for verb in verbs),
        )
        ws.files.write(SERVICE, declaration(methods))
        assert ws.terminal("ws-service check kit")
    with project(store) as ws:
        info = json.loads(ws.terminal("ws-commons ls --json").stdout)[0]
        assert info["service"] == {"routes": methods, "errors": []}
        assert not ws.terminal("ws-service use kit --as ../bad")
        cmd = "ws-service use kit --as 1.work-2"
        bound = ws.terminal(cmd)
        assert bound and all(method in bound.stdout for method in methods)
        assert ws.terminal(cmd).commit is None
        data = ws.files.get(LOCK)
        assert tomllib.loads(data.decode()) == {
            "format": 1,
            "services": {"1.work-2": {"source": "owner:shared/kit", "routes": methods}},
        }
        assert json.loads(ws.terminal("ws-service ls --jsonl").stdout) == rows(ws)[0]
        binding = capture_bindings(ws)["1.work-2"]
        with closing(Commons(store, viewer="home", sessions=["owner"])) as view:
            for route in methods:
                with resolve_binding(view, binding, route) as target:
                    assert target.session == "owner"
        with store.open("owner") as owner:
            changed = methods[1:] + ["GET /api/coverage"]
            owner.files.write(SERVICE, declaration(changed))
        assert rows(ws)[0]["status"] == "restricted"
        assert rows(ws)[0]["effective"] == methods[1:]
        assert ws.files.get(LOCK) == data
    with project(store) as ws:
        result = ws.terminal(cmd)
        assert not result and "ws-service refresh 1.work-2" in result.stderr
        assert ws.terminal(f"ws-service remove 1.work-2 && {cmd}")
        assert rows(ws)[0]["effective"] == sorted(changed)


def test_resolve_every_hop_against_one_current_provider_revision(store):
    publish(store, "calendar")
    publish(store, "staffing")
    peers = ["calendar", "staffing", "dashboard"]
    with project(store, "staffing", peers=peers) as staffing:
        assert staffing.terminal("ws-service use kit --as events")
        original = staffing.head
    with (
        closing(Commons(store, viewer="dashboard", sessions=lambda: peers)) as view,
        store.open("dashboard", mounts=view.mounts) as ws,
    ):
        view.register(ws)
        assert ws.terminal("ws-service use kit-1 --as shifts")
        binding = capture_bindings(ws)["shifts"]
        assert binding.source == "staffing:shared/kit"
        with resolve_binding(view, binding, ROUTES[0]) as first:
            assert (first.session, first.commit) == ("staffing", original)
            events = first.bindings["events"]
            assert events.source == "calendar:shared/kit"
            with project(store, "staffing", peers=peers) as staffing:
                assert staffing.terminal("ws-service remove events")
                staffing.files.write(SERVICE, declaration(ROUTES[1:]))
            with store.resolve(f"{first.session}@{first.commit}") as frozen:
                assert capture_bindings(frozen) == first.bindings
            with closing(view.for_viewer(first.session)) as second:
                with resolve_binding(second, events, ROUTES[0]) as target:
                    assert target.session == "calendar"
                peers.remove("calendar")
                with (
                    pytest.raises(PermissionError),
                    resolve_binding(second, events, ROUTES[0]),
                ):
                    pytest.fail("called a hidden provider")
        with pytest.raises(PermissionError), resolve_binding(view, binding, ROUTES[0]):
            pytest.fail("called a revoked route")
        with resolve_binding(view, binding, ROUTES[1]) as updated:
            assert updated.commit != original and updated.bindings == {}
        with store.open("staffing") as staffing:
            staffing.files.write(
                "app/api/coverage.py", HANDLER + "\ndef post(req): pass"
            )
            staffing.files.write(SERVICE, declaration(ROUTES + ["POST /api/coverage"]))
        with (
            pytest.raises(PermissionError),
            resolve_binding(view, binding, "POST /api/coverage"),
        ):
            pytest.fail("expanded the consumer's saved routes")
        assert ws.terminal("ws-service remove shifts")
        assert capture_bindings(ws) == {}
    assert not any(n.startswith("@store/commons/") for n in store.repo.branches)


def test_sparse_provider_does_not_inherit_hidden_bindings(store):
    publish(store, "calendar")
    publish(store, "original")
    with project(store, "original", peers=["calendar"]) as author:
        assert author.terminal("ws-service use kit")
        with author.fork("staffing", paths=["app", "shared"]) as sparse:
            assert capture_bindings(sparse) == {}
    with (
        closing(Commons(store, viewer="dashboard", sessions=["staffing"])) as view,
        store.open("dashboard", mounts=view.mounts) as ws,
    ):
        view.register(ws)
        assert ws.terminal("ws-service use kit")
        with resolve_binding(view, capture_bindings(ws)["kit"], ROUTES[0]) as target:
            assert target.bindings == {}
    with project(store, "calendar", peers=["staffing"]) as ws:
        assert ws.terminal("ws-service consumers kit --json").stdout == "[]\n"


def test_stale_aliases_custom_roots_and_offline_removal(store):
    root = "/projects/team"
    publish(store, "b", root=root)
    peers = ["a", "b"]
    with project(store, peers=peers, root=root) as ws:
        assert ws.terminal("ls /commons").stdout.strip() == "kit"
        publish(store, "a", root=root)
        assert ws.terminal("cd /commons && ws-service use kit")
        assert rows(ws)[0]["source"] == "b:shared/kit"
        assert ws.files.exists("/projects/team/ws-services.toml")
    with project(store, peers=peers, root=root) as ws:
        assert not ws.terminal("ws-service use kit")
        assert ws.terminal("ws-service use kit-1")
        assert [r["source"] for r in rows(ws)] == ["b:shared/kit"] * 2
        store.delete("b", min_age=0)
        assert all(r["status"] == "unavailable" for r in rows(ws))
        assert not ws.terminal("ws-service use kit-1 --as another")
        assert ws.terminal("ws-service remove kit")
        assert [r["local"] for r in rows(ws)] == ["kit-1"]
        assert ws.terminal("ws-service remove kit-1")
        assert not ws.files.exists(LOCK)


def test_recheck_visibility_and_offer_on_a_warm_capture(store, monkeypatch):
    peers = ["owner"]
    publish(store)
    with project(store, peers=lambda: peers) as ws:
        assert ws.terminal("ws-commons info kit")
        assert ws.terminal("ws-service use kit")
        peers.clear()
        with monkeypatch.context() as m:

            def refuse(*args):
                pytest.fail("read a revoked offer")

            m.setattr("nontainer.wsservice.check_offer", refuse)
            assert not ws.terminal("ws-service use kit --as late")
            assert "unavailable" in ws.terminal("ws-commons ls").stdout
            assert not rows(ws)[0]["effective"]
        peers.append("owner")
        with store.open("owner") as owner:
            owner.files.write(SERVICE, declaration(ROUTES[:1]))
        assert rows(ws)[0]["effective"] == ROUTES[:1]
        assert "Refresh" in ws.terminal("ws-service use kit --as late").stderr
        with store.open("owner") as owner:
            owner.files.remove("app/api/coverage.py")
        assert not rows(ws)[0]["effective"]
        assert (
            len([n for n in store.repo.branches if n.startswith("@store/commons/")])
            == 1
        )
    assert not any(n.startswith("@store/commons/") for n in store.repo.branches)


def test_rewind_sparse_fork_and_frozen_workspace(store):
    publish(store)
    with project(store) as ws:
        with ws.fork("empty", paths=[]) as empty:
            assert empty.terminal("ws-service use kit")
            assert empty.files.exists(LOCK)
            assert not ws.files.exists(LOCK)
        first = ws.terminal("ws-service use kit")
        assert first and first.commit
        data = ws.files.get(LOCK)
        with ws.fork("child") as child:
            assert child.terminal("ws-service remove kit")
            assert not child.files.exists(LOCK)
        with ws.fork("guest") as guest:
            assert rows(guest)[0]["effective"] == ROUTES
            assert guest.terminal("ws-service use kit --as extra")
        with ws.fork("hidden", paths=[]) as hidden:
            assert rows(hidden) == []
            assert not hidden.terminal("ws-service use kit --as different")
        assert ws.files.get(LOCK) == data
        assert ws.terminal("ws-service remove kit")
        ws.checkout(first.commit)
        assert ws.files.get(LOCK) == data
        view = Commons(store, viewer="home", sessions=["owner"])
        with closing(view), store.resolve(ws.ref, mounts=view.mounts) as frozen:
            view.register(frozen)
            assert rows(frozen)[0]["effective"] == ROUTES
            assert not frozen.terminal("ws-service remove kit")
            assert not frozen.terminal("ws-service use kit --as extra")
            assert frozen.files.get(LOCK) == data


def test_merge_brings_the_binding_but_live_visibility_still_applies(store):
    publish(store)
    peers = ["owner"]
    with project(store, peers=lambda: peers) as ws:
        register_wsgit(ws)
        assert ws.terminal(
            "echo seed > data && ws-git stage data && ws-git commit -m seed"
        )
        with ws.fork("worker") as child:
            assert child.terminal("ws-service use kit")
            assert child.terminal(
                "ws-git stage ws-services.toml && ws-git commit -m bind"
            )
            assert rows(child)[0]["status"] == "ok"
            peers.clear()
            assert ws.terminal("ws-git merge worker")
            assert ws.files.get(LOCK) == child.files.get(LOCK)
            assert rows(ws)[0]["status"] == "unavailable"
            assert not ws.terminal("echo edit > ws-services.toml")


def test_consumer_lookup_is_lazy_and_only_sees_visible_committed_bindings(store):
    publish(store)
    publish(store, "other")
    peers = ["home", "owner", "wrong"]
    for sid in ("home", "hidden", "wrong"):
        with project(store, sid, peers=["other" if sid == "wrong" else "owner"]) as ws:
            assert ws.terminal("ws-service use kit --as shifts")
    with store.open("malformed") as bad:
        bad.files.write(LOCK, "invalid")
    calls = []
    with project(
        store, "owner", peers=lambda: calls.append("lookup") or peers
    ) as owner:
        assert "consumers" in owner.terminal("ws-service --help").stdout
        cmd = "ws-service consumers kit"
        with owner.fork("delegate") as child:
            assert not child.terminal(cmd)
        assert not calls
        assert owner.terminal(cmd).stdout == "home shifts " + ", ".join(ROUTES) + "\n"
        assert calls == ["lookup"]
        owner.files.remove(SERVICE)
        expected = dict(
            kind="session",
            id="home",
            local="shifts",
            source="owner:shared/kit",
            routes=ROUTES,
        )
        assert json.loads(owner.terminal(cmd + " --json").stdout) == [expected]
        assert json.loads(owner.terminal(cmd + " --jsonl").stdout) == expected
        assert not owner.terminal("ws-service consumers other:shared/kit")
        peers.remove("home")
        assert owner.terminal(cmd + " --json").stdout == "[]\n"
        peers.extend(["home", "malformed"])
        result = owner.terminal(cmd + " --json")
        assert not result and "Incomplete" in result.stderr
        assert json.loads(result.stdout) == [expected]


def test_managed_paths_and_failed_writes(store, monkeypatch):
    publish(store)
    with project(store) as ws:
        assert ws.terminal("ws-service use kit")
        data, head = ws.files.get(LOCK), ws.head

        def fail(*args):
            raise OSError("storage full")

        with monkeypatch.context() as m:
            m.setattr(ws.provider.fs, "write_many", fail)
            m.setattr(ws.provider.fs, "remove_many", fail)
            assert not ws.terminal("ws-service use kit --as extra")
            assert not ws.terminal("ws-service remove kit")
        assert ws.head == head and ws.files.get(LOCK) == data
        for cmd in (
            "echo foo > ws-services.toml",
            "rm ws-services.toml",
            "mv ws-services.toml elsewhere",
        ):
            assert not ws.terminal(cmd)
        assert not ws.run_python("open('ws-services.toml', 'w').write('bad')")
        with pytest.raises(PermissionError):
            ws.files.fs.write_many({"/workspace/ws-services.toml": b"oops"})
        assert ws.files.get(LOCK) == data


def test_revalidate_history_before_writing_and_refuse_mounts(store, tmp_path):
    publish(store)
    with store.open("home") as ws:
        ws.files.write(LOCK, b"not toml")
        bad = ws.head
        ws.files.remove(LOCK)
    with project(store) as ws:
        assert ws.terminal("ws-service use kit")
        ws.checkout(bad)
        assert not ws.terminal("ws-service use kit")
        assert not ws.terminal("ws-service remove kit")
        assert ws.files.get(LOCK) == b"not toml"
    view = Commons(store, viewer="other", sessions=["owner"])
    mounts = {
        **view.mounts,
        "/workspace/ws-services.toml": Mount(str(tmp_path), readonly=False),
    }
    with closing(view), store.open("other", mounts=mounts) as ws:
        with pytest.warns(UserWarning, match="overlap"):
            view.register(ws)
        assert "overlap" in ws.terminal("ws-service use kit").stderr
        assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "mutation",
    [
        ("format=1", "format=true"),
        ("format=1", "format=2"),
        ("format=1", "format=1\nunknown=true"),
        ("services.x", 'services."x/y"'),
        ("a:shared/kit", "a:shared/../kit"),
        ("a:shared/kit", "a/b:shared/kit"),
        ("a:shared/kit", "a:vendor/kit"),
        ('"GET /api/ok"', '"GET /api/ok", "GET /api/ok"'),
        ('"GET /api/ok"', '"GET /api/_private"'),
        ('"GET /api/ok"', "1"),
        ('"GET /api/ok"', ""),
        ("]\nsource", "]\nextra=1\nsource"),
    ],
)
def test_strict_binding_document(mutation):
    sample = 'format=1\n[services.x]\nsource="a:shared/kit"\nroutes=["GET /api/ok"]'
    assert read_bindings(sample.encode())["x"].source == "a:shared/kit"
    with pytest.raises(ValueError):
        read_bindings(sample.replace(*mutation).encode())


def test_refresh_tracks_source_across_alias_changes_and_saves_once(store, monkeypatch):
    publish(store, "b")
    peers = ["a", "b"]
    with project(store, peers=peers) as ws:
        assert ws.terminal("ws-service use kit")
        assert ws.terminal("ws-service use kit --as spare")
        with store.open("b") as owner:
            owner.files.write("app/api/new.py", HANDLER)
            owner.files.write(SERVICE, declaration([ROUTES[1], "GET /api/new"]))
        assert "ws-service refresh kit" in ws.terminal("ws-service use kit").stderr
    publish(store, "a")
    with project(store, peers=peers) as ws:
        assert "Local name in use" in ws.terminal("ws-service use kit").stderr
        result = ws.terminal("ws-service use kit-1 --as kit")
        assert not result and "ws-service refresh kit" in result.stderr
        before = rows(ws)
        assert before[0]["effective"] == ROUTES[1:]
        assert before[0]["additions"] == ["GET /api/new"]
        assert (
            json.loads(ws.terminal("ws-service ls --jsonl").stdout.splitlines()[0])
            == before[0]
        )
        assert (
            "available: GET /api/new (ws-service refresh kit)"
            in ws.terminal("ws-service ls").stdout
        )
        saves = []
        write = ws.provider.fs.write_many

        def record(files):
            saves.append(files)
            return write(files)

        monkeypatch.setattr(ws.provider.fs, "write_many", record)
        result = ws.terminal("ws-service refresh kit")
        assert result and result.commit
        assert result.stdout.splitlines() == [
            "Refreshed kit from b:shared/kit",
            "+ GET /api/new",
            "- GET /api/coverage",
        ]
        after = rows(ws)
        assert after[0]["source"] == "b:shared/kit"
        assert (
            after[0]["routes"] == after[0]["effective"] == ["GET /api/new", ROUTES[1]]
        )
        assert after[0]["additions"] == []
        assert after[1] == before[1]
        repeat = ws.terminal("ws-service refresh kit")
        assert repeat and repeat.commit is None
        assert len(saves) == 1


def test_refresh_failures_preserve_binding(store, monkeypatch):
    publish(store)
    peers = ["owner"]
    with project(store, peers=lambda: peers) as ws:
        assert ws.terminal("ws-service use kit")
        data, head = ws.files.get(LOCK), ws.head
        assert not ws.terminal("ws-service refresh missing")
        peers.clear()
        assert not ws.terminal("ws-service refresh kit")
        peers.append("owner")
        with store.open("owner") as owner:
            owner.files.write(SERVICE, declaration(ROUTES + ["GET /api/missing"]))
        assert "missing handler" in ws.terminal("ws-service refresh kit").stderr
        assert rows(ws)[0]["additions"] == []
        with store.open("owner") as owner:
            owner.files.write(SERVICE, declaration(ROUTES[:1]))

        def fail(*args):
            raise OSError("save failed")

        monkeypatch.setattr(ws.provider.fs, "write_many", fail)
        assert "save failed" in ws.terminal("ws-service refresh kit").stderr
        assert ws.head == head and ws.files.get(LOCK) == data
