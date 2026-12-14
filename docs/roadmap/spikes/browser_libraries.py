"""Offline experiment for ../browser-libraries.md. Only run the built-in fixtures."""

import argparse
import json
import re
import subprocess
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
from starlette.testclient import TestClient

from nontainer import Store
from nontainer.apps import AppRuntime, AppsConfig, build_router
from nontainer.commons import Commons, _revision
from nontainer.managed_fs import _installing

ROOT = "vendor/.browser"
LOCK = f"{ROOT}/pins.json"

# Simulate a very small subset of Studio's curated import map.
REACT = dict.fromkeys(
    ("react", "react/jsx-runtime", "react-dom/client"), "./vendor/react.min.js"
)
IMPORT = 'import { Coverage } from "charts"'
HELPER = 'export const label = n => n + " shifts";'
MODULE = 'import { label } from "./util/label.mjs";'
PLAIN = MODULE + "export const Coverage = n => label(n);"
TYPED = (
    MODULE
    + """
export function Coverage({n}: {n: number}) { return <strong>{label(n)}</strong>; }
"""
)


def transpile(assets):
    # Only this trusted local compiler runs in Node. The fixture is stdin data.
    program = """
        import { readFileSync } from "node:fs";
        const { transform } = await import(process.argv[1]);
        const { code } = transform(readFileSync(0, "utf8"), {
            transforms: ["typescript", "jsx"], jsxRuntime: "automatic",
            production: true, filePath: "index.tsx"
        });
        process.stdout.write(code);
    """
    return subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            program,
            (assets / "sucrase.min.js").as_uri(),
        ],
        input=TYPED.encode(),
        stdout=subprocess.PIPE,
        check=True,
        timeout=10,
    ).stdout


def offer(ws, assets):
    files = {
        "ABOUT.md": "Render shift coverage",
        "debug.js": "throw Error('unlisted')",
        "package.json": json.dumps(
            {
                "name": "charts",
                "type": "module",
                "exports": "./index.js",
                "files": ["index.js", "util/label.mjs"],
            }
        ),
        "index.js": transpile(assets) if assets else PLAIN,
        "util/label.mjs": HELPER,
    }
    if assets:
        files["index.tsx"] = TYPED
        files["__init__.py"] = "# Mixed listing. Never serve this."
        files["service.toml"] = '[service]\nroutes = ["GET /api/records"]'

    for name, data in files.items():
        ws.files.write(f"shared/charts/{name}", data)


def select(ws, root):
    # Fixed export for this experiment. Validate before reading any listed path.
    manifest = json.loads(ws.files.read(f"{root}/package.json"))
    assert manifest["name"] == "charts" and manifest["type"] == "module"
    assert manifest["exports"] == "./index.js"
    files = manifest["files"]
    assert "index.js" in files and len(files) == len(set(files))
    assert all(re.fullmatch(r"(?:[\w-]+/)*[\w-]+\.m?js", f, re.ASCII) for f in files)
    return {f: ws.files.read(f"{root}/{f}") for f in files}


def install(ws):
    # Simulate one fresh install on a known empty fixture, using ws-lib's write guard.
    origin = json.loads(ws.files.read("/commons/charts/.source.json"))
    modules = select(ws, "/commons/charts")
    pin = {
        "runtime": "browser",
        "local": "charts",
        "source": origin["session"] + ":" + origin["path"],
        "commit": origin["commit"],
        "revision": _revision(modules),
        "files": sorted(modules),
    }
    writes = {f"{ROOT}/charts/{p}": data for p, data in modules.items()}
    writes[LOCK] = json.dumps({"charts": pin}).encode()
    writes[f"{ROOT}/unused.js"] = b"throw Error('unused')"
    token = _installing.set(ws._managed_fs)
    try:
        ws.files.fs.write_many({f"{ws.root}/{p}": b for p, b in writes.items()})
    finally:
        _installing.reset(token)


def installed(ws, pin):
    modules = {p: ws.files.read(f"{ROOT}/charts/{p}") for p in pin["files"]}
    assert _revision(modules) == pin["revision"]
    return modules


def page(ws, assets):
    html = '<!doctype html><div id="out"></div><script src="_libs/imports.js"></script>'
    if assets:
        html += '<script type="module" src="vendor/jsx-loader.js" data-app="app.jsx"></script>'
        ws.files.write(
            "app/app.jsx",
            f"""{IMPORT};
            import {{ createRoot }} from "react-dom/client";
            createRoot(document.querySelector('#out')).render(<Coverage n={{3}} />);
        """,
        )
    else:
        html += f"""<script type="module">{IMPORT};
            document.querySelector('#out').textContent = Coverage(3);
        </script>"""
    ws.files.write("app/index.html", html)


def config(modules, assets):
    # The app opts in before its first module. No HTML rewriting.
    imports = {"charts": "./_libs/charts/index.js"}
    if assets:
        imports.update(REACT)
    bootstrap = f"""
        (() => {{
            const map = document.createElement('script');
            map.type = 'importmap';
            map.textContent = JSON.stringify({json.dumps({"imports": imports})});
            document.head.appendChild(map);
        }})();
    """
    files = {f"charts/{p}": b for p, b in modules.items()}
    files["imports.js"] = bootstrap.encode()
    return AppsConfig(
        static_assets={"_libs": files, **({"vendor": assets} if assets else {})}
    )


def preview(ws, modules, assets, expected):
    runtime = AppRuntime(ws, config(modules, assets))
    result = runtime.test_app(
        [
            {
                "assert": f"document.querySelector('#out').textContent === {json.dumps(expected)}"
            }
        ]
    )
    assert result.ok and not result.page_errors and not result.failed_requests, (
        result.results,
        result.load_error,
        result.page_errors,
        result.failed_requests,
        result.console,
    )


def replay(publication, assets):
    # Rebuild from only the frozen version, never the author's or installer's view.
    pin = publication.current_version.info["library"]
    with publication.open() as ws:
        modules = installed(ws, pin)
        assert not ws.files.exists(f"{ROOT}/unused.js")
        assert not ws.files.exists(LOCK)
        router = build_router(
            lambda token: ws if token == "demo" else None,
            config=config(modules, assets),
        )
        with TestClient(router) as client, sync_playwright() as pw:
            for path in (
                "ABOUT.md",
                "__init__.py",
                "package.json",
                "service.toml",
                "index.tsx",
                "debug.js",
            ):
                assert client.get(f"/demo/_libs/charts/{path}").status_code == 404
            browser = pw.chromium.launch()
            tab = browser.new_page()
            errors = []
            tab.on("pageerror", lambda error: errors.append(str(error)))

            def serve(route):
                url = urlsplit(route.request.url)
                assert url.netloc == "fixture.invalid" and url.path.startswith("/demo/")
                response = client.get(url.path)
                route.fulfill(
                    status=response.status_code,
                    headers=dict(response.headers),
                    body=response.content,
                )

            tab.route("**/*", serve)
            response = tab.goto("https://fixture.invalid/demo/")
            assert "content-security-policy" in response.headers
            tab.get_by_text("3 shifts", exact=True).wait_for(timeout=5000)
            assert not errors, errors
            browser.close()


def run(assets=None):
    with Store(memory=True) as store:
        with store.open("scheduler") as author:
            offer(author, assets)
            page(author, assets)
            preview(author, select(author, "shared/charts"), assets, "3 shifts")
            author.commit()

        view = Commons(store, viewer="dashboard", sessions=["scheduler", "dashboard"])
        with closing(view), store.open("dashboard", mounts=view.mounts) as consumer:
            view.register(consumer)
            install(consumer)
            edit = consumer.terminal(f"echo edited > {ROOT}/charts/index.js")
            assert edit.exit_code and "managed by ws-lib" in edit.stderr, edit
            page(consumer, assets)
            consumer.commit()

        with store.open("scheduler") as author:
            author.files.write(
                "shared/charts/util/label.mjs", HELPER.replace("shifts", "teams")
            )
            preview(author, select(author, "shared/charts"), assets, "3 teams")
            author.commit()
        store.delete("scheduler")
        with store.open("dashboard") as consumer:
            pin = json.loads(consumer.files.read(LOCK))["charts"]
            paths = [f"{ROOT}/charts/{p}" for p in pin["files"]]
            preview(consumer, installed(consumer, pin), assets, "3 shifts")
            pub = store.publish(
                consumer, "demo", paths=["app/", *paths], info={"library": pin}
            )
        store.delete("dashboard")
        replay(pub, assets)
        print(
            "Studio TSX" if assets else "ESM",
            "passed author, edit, offline consumer, frozen replay",
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--studio-assets", type=Path)
    args = parser.parse_args()
    run()
    if args.studio_assets:
        run(args.studio_assets.resolve())
