"""One managed copy, two runtimes. No Studio assets required."""

import json
import tomllib
from contextlib import closing, contextmanager

import pytest

from nontainer import Store
from nontainer.apps import (
    AppRuntime,
    AppsConfig,
    BrowserLibraries,
    browser_paths,
    enable_apps,
    request,
    skill_files,
)
from nontainer.commons import Commons
from nontainer.workspace.config import Mount

LIBS = BrowserLibraries()
APP = AppsConfig(browser_libraries=LIBS, script_hosts=())
HTML = """<!doctype html><p id="out"></p>
<script src="_libs/imports.js"></script>
<script type="module">
import { label } from 'charts';
document.querySelector('#out').textContent = label;
</script>"""
ROOT = "/custom"


@contextmanager
def session(store, name="user", config=APP):
    view = Commons(store, viewer=name, sessions=["owner", "user"], root=ROOT)
    with closing(view), store.open(name, root=ROOT, mounts=view.mounts) as ws:
        view.register(ws)
        yield ws, enable_apps(ws, config)


def offer(ws, version="1.0.0", value="first", mixed=False):
    ws.files.write("shared/charts/ABOUT.md", "Chart labels")
    ws.files.write(
        "shared/charts/dist/index.js", 'export { label } from "./lib/label.mjs"'
    )
    ws.files.write(
        "shared/charts/dist/lib/label.mjs", f"export const label = '{value}';"
    )
    ws.files.write(
        "shared/charts/package.json", json.dumps({"name": "charts", "version": version})
    )
    if mixed:
        ws.files.write("shared/charts/__init__.py", "value = 42")
        ws.files.write(
            "shared/charts/pyproject.toml",
            f'[project]\nname="charts"\nversion="{version}"',
        )
    ws.commit()


def get(rt, rel):
    return rt.dispatch(request("GET", "/_libs/" + rel))


@pytest.mark.parametrize("mixed", [True, False])
def test_single_pin_and_upgrade(mixed):
    with Store(memory=True) as store:
        with session(store, "owner") as (owner, rt):
            offer(owner, mixed=mixed)
            assert "browser" in owner.terminal("ws-lib check charts").stdout
            assert "first" in get(rt, "charts/lib/label.mjs").text
        with session(store) as (ws, rt):
            assert "browser" in ws.terminal("ws-commons info charts").stdout
            out = ws.terminal("ws-lib install charts")
            assert out and "JavaScript" in out.stdout
            assert ("Python" in out.stdout) == mixed
            pins = tomllib.loads(ws.files.read("ws-libs.toml").decode())["libraries"]
            assert list(pins) == ["charts"] and pins["charts"]["version"] == "1.0.0"
            assert not ws.terminal("echo oops > vendor/charts/dist/index.js")
            if mixed:
                assert (
                    "42"
                    in ws.terminal(
                        "python -c 'import charts; print(charts.value)'"
                    ).stdout
                )
        with session(store, "owner") as (owner, _):
            assert "user charts" in owner.terminal("ws-lib consumers charts").stdout
            offer(owner, "1.1.0", "second", mixed)
        with session(store) as (ws, rt):
            assert "first" in get(rt, "charts/lib/label.mjs").text
            assert "compatible" in ws.terminal("ws-lib outdated").stdout
            assert ws.terminal("ws-lib update charts")
            assert "second" in get(rt, "charts/lib/label.mjs").text
            assert ws.terminal("ws-lib remove charts")
            assert get(rt, "charts/index.js").status == 404


def test_same_import_in_preview_unit_test_and_frozen_snapshot(chromium_available):
    with Store(memory=True) as store:
        with session(store, "owner") as (ws, rt):
            offer(ws, mixed=True)
            ws.files.write("app/index.html", HTML)
            assert rt.test_app(
                [{"assert": "document.querySelector('#out').textContent==='first'"}]
            )
        with session(store) as (ws, rt):
            assert ws.terminal("ws-lib install charts")
            ws.files.write("app/index.html", HTML)
            ws.files.write(
                "tests/chart.test.js",
                """import {test,expect} from 'vitest';
              import {label} from 'charts';test('label',()=>expect(label).toBe('first'))""",
            )
            out = ws.terminal("ws-vitest")
            assert out, out
            ws.files.write("shared/unused/dist/index.js", "export const unused = true")
            for bad in ("secret.py", ".hidden.js", "debug.js.map", "src/index.ts"):
                ws.files.write(f"shared/unused/dist/{bad}", "private")
                assert get(rt, "unused/" + bad).status == 404
            ws.commit()
            paths = browser_paths(ws, LIBS)
            assert set(paths) == {
                "app/",
                "vendor/charts/dist/index.js",
                "vendor/charts/dist/lib/label.mjs",
                "shared/unused/dist/index.js",
            }
            pub = store.publish(ws, "demo", paths=paths)
        store.delete(["owner", "user"])
        with pub.open() as frozen:
            rt = AppRuntime(frozen, APP, frozen=True)
            assert not frozen.files.exists("ws-libs.toml")
            assert not frozen.files.exists("vendor/charts/__init__.py")
            assert get(rt, "charts/package.json").status == 404
            assert get(rt, "unused/index.js").status == 200
            assert rt.test_app(
                [{"assert": "document.querySelector('#out').textContent==='first'"}]
            )


def test_opt_in_aliases_and_invalid_metadata():
    assert b"_libs/" not in skill_files()["SKILL.md"]
    assert b"_libs/imports.js" in skill_files(APP)["SKILL.md"]
    assert b"ws-lib build" not in skill_files(APP)["SKILL.md"]
    with pytest.raises(ValueError):
        AppsConfig(browser_libraries=LIBS, static_assets={"_libs": {"file.js": b""}})
    with Store(memory=True) as store:
        with session(store, "owner") as (owner, _):
            offer(owner, mixed=True)
            owner.files.write("shared/charts/package.json", '{"version":"1.0.1"}')
        with session(store) as (ws, _):
            assert "one version" in ws.terminal("ws-lib install charts").stderr
            assert not ws.files.exists("vendor/charts")
        with session(store, "owner") as (owner, _):
            offer(owner)
        cfg = AppsConfig(
            browser_libraries=BrowserLibraries({"charts": "./vendor/host.js"})
        )
        with session(store, config=cfg) as (ws, rt):
            assert "my_charts" in ws.terminal("ws-lib install charts").stderr
            assert ws.terminal("ws-lib install charts --as my_charts")
            assert get(rt, "charts/index.js").status == 404
            assert "my_charts" in get(rt, "imports.js").text
            ws.files.write("shared/my_charts/dist/index.js", "local")
            assert get(rt, "my_charts/index.js").text == "local"
            assert get(rt, "my_charts/lib/label.mjs").status == 404
            assert get(AppRuntime(ws), "my_charts/index.js").status == 404
            assert "No compiler" in ws.terminal("ws-lib build my_charts").stderr


def test_no_mounted_files(tmp_path):
    (tmp_path / "index.js").write_text("private")
    with (
        Store(memory=True) as store,
        store.open(
            "mounted", mounts={"/workspace/shared/chart/dist": Mount(tmp_path)}
        ) as ws,
    ):
        rt = enable_apps(ws, APP)
        assert get(rt, "chart/index.js").status == 404
        assert browser_paths(ws, LIBS) == ("app/",)
        ws.files.write("shared/local/dist/index.js", "export const name = 'ok'")
        assert "_libs/local/index.js" in get(rt, "imports.js").text
        assert get(rt, "local/index.js").status == 200
        assert browser_paths(ws, LIBS) == ("app/", "shared/local/dist/index.js")


@pytest.mark.parametrize("name", ["shift-grid", "shift.grid"])
def test_browser_names_round_trip_through_pins(name):
    with Store(memory=True) as store:
        with session(store, "owner") as (author, _):
            author.files.write(f"shared/{name}/dist/index.js", "export const n=1")
            author.files.write(f"shared/{name}/ABOUT.md", "grid")
            assert "No install" in author.terminal(f"ws-lib install {name}").stderr
            author.commit()
        with session(store) as (ws, rt):
            assert ws.terminal(f"ws-lib install {name}")
            assert list(
                tomllib.loads(ws.files.read("ws-libs.toml").decode())["libraries"]
            ) == [name]
            assert get(rt, f"{name}/index.js").status == 200
            assert ws.terminal(f"ws-lib update {name}")
            assert ws.terminal(f"ws-lib remove {name}")


def test_browser_upgrade_cannot_introduce_an_unimportable_python_package():
    with Store(memory=True) as store:
        with session(store, "owner") as (author, _):
            author.files.write("shared/shift-grid/dist/index.js", "export const n=1")
            author.files.write("shared/shift-grid/ABOUT.md", "grid")
        with session(store) as (ws, _):
            assert ws.terminal("ws-lib install shift-grid")
            before = ws.files.read("ws-libs.toml")
        with session(store, "owner") as (author, _):
            author.files.write("shared/shift-grid/__init__.py", "")
        with session(store) as (ws, _):
            assert "Python package" in ws.terminal("ws-lib update shift-grid").stderr
            assert ws.files.read("ws-libs.toml") == before
            assert not ws.files.exists("vendor/shift-grid/__init__.py")


def test_unit_import_resolves_host_module_dependencies(chromium_available):
    config = AppsConfig(
        browser_libraries=BrowserLibraries({"ui": "./vendor/ui.js"}),
        static_assets={
            "vendor": {
                "ui.js": b"export {count} from './parts/count.js'",
                "parts/count.js": b"export const count = 3",
            }
        },
    )
    with Store(memory=True) as store, session(store, config=config) as (ws, _):
        ws.files.write(
            "tests/ui.test.js",
            """import {test, expect} from 'vitest';
            import {count} from 'ui';
            test('relative host import', () => expect(count).toBe(3));""",
        )
        result = ws.terminal("ws-vitest")
        assert result, result


def test_sparse_fork_keeps_host_imports_without_hidden_libraries(chromium_available):
    config = AppsConfig(
        browser_libraries=BrowserLibraries({"ui": "./vendor/ui.js"}),
        static_assets={"vendor": {"ui.js": b"export const count = 3"}},
    )
    with Store(memory=True) as store, store.open("parent") as ws:
        enable_apps(ws, config)
        ws.files.write("shared/private/dist/index.js", "export const value = 4")
        ws.files.write("app/index.html", "ok")
        ws.files.write(
            "tests/ui.test.js",
            """import {test, expect} from 'vitest';
            import {count} from 'ui';
            test('host import', () => expect(count).toBe(3));""",
        )
        ws.commit()
        with ws.fork("child", paths=["app/", "tests/"]) as child:
            rt = enable_apps(child, config)
            assert browser_paths(child, config.browser_libraries) == ("app/",)
            script = get(rt, "imports.js")
            assert script.status == 200 and "vendor/ui.js" in script.text
            assert "private" not in script.text
            assert get(rt, "private/index.js").status == 404
            result = child.terminal("ws-vitest")
            assert result, result
