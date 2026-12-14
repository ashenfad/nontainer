"""Execution environments spike against stock Nontainer. All data is synthetic.

Run from the checkout with the apps extra and Playwright Chromium installed.
No environment API, Commons branch or external service is required.
"""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from nontainer import PythonConfig, Store
from nontainer.apps import enable_apps, render_test_app, request
from nontainer.apps.dispatch import AppRuntime

CALENDAR = """
from app.api._format import label
from host import db

def post(req):
    db.add(label(req.require("title")))
    return get(req)

def get(req):
    return {"events": db.list()}
"""

DASHBOARD = """
from host import db, services

def post(req):
    title = req.require("title")
    db.add(title)
    return services.post("calendar", "/api/events", {"title": title})

def get(req):
    return services.get("calendar", "/api/events")
"""

PAGE = """
<button id="book">Book</button><output id="events"></output>
<script>
document.querySelector("#book").onclick = async () => {
    const r = await fetch("api/book", {
        method: "POST", body: JSON.stringify({title: "browser"})
    })
    document.querySelector("#events").textContent = (await r.json()).events.join(",")
}
</script>
"""

UNIT = """
from host import call

def test_visible():
    assert call("book").json["events"] == ["existing", "slot:seed", "slot:browser"]
"""


class Events:
    def __init__(self, initial=()):
        self._events = list(initial)

    def add(self, title: str) -> None:
        self._events.append(title)

    def list(self) -> list[str]:
        return self._events.copy()


def config(**objects):
    return PythonConfig(isolation="process", host_objects=objects)


class Calendar:
    """Host wiring for exactly one provider. Stand-in for service resolution."""

    def __init__(self, store, ref, scope):
        self._store, self._ref, self._scope = store, ref, scope

    def get(self, name: str, path: str) -> dict:
        return self._call("GET", name, path, b"")

    def post(self, name: str, path: str, data: dict[str, str]) -> dict:
        return self._call("POST", name, path, json.dumps(data).encode())

    def _call(self, verb, name, path, body):
        if (name, path) != ("calendar", "/api/events"):
            raise PermissionError
        python = config(db=self._scope["calendar"])
        with self._store.resolve(self._ref, python=python, cache=False) as provider:
            runtime = AppRuntime(provider, frozen=True)
            result = runtime.dispatch(request(verb, path, body=body))
            assert result.status == 200, result.content
            return json.loads(result.content)


def main():
    with Store(memory=True) as store:
        with store.open("calendar") as calendar:
            calendar.files.write("app/api/events.py", CALENDAR)
            calendar.files.write(
                "app/api/_format.py", 'def label(t): return "slot:" + t'
            )
            ref = calendar.ref
        with store.open("dashboard") as dashboard:
            dashboard.files.write("app/api/book.py", DASHBOARD)
            dashboard.files.write("app/index.html", PAGE)
            dashboard.files.write("tests/test_booking.py", UNIT)
            page = dashboard.ref

        def fresh():
            return {"dashboard": Events(), "calendar": Events(["existing"])}

        # Negative control. The simulated live calendar is disposable too.
        live, draft = fresh(), fresh()
        python = config(
            db=live["dashboard"],
            testdb=draft["dashboard"],
            services=Calendar(store, ref, live),
            testservices=Calendar(store, ref, draft),
        )
        with store.open("dashboard", python=python, autocommit=False) as ws:
            runtime = enable_apps(ws)
            response = runtime.dispatch(
                request("POST", "/api/book", body=b'{"title":"control"}'),
                bind={"db": "testdb"},
            )
            assert response.status == 200, response.content
            assert (
                draft["dashboard"].list() == ["control"]
                and not live["dashboard"].list()
            )
            assert live["calendar"].list() == ["existing", "slot:control"]
            print("Local db substitution alone wrote to the simulated live calendar.")

            # A complete pair of swaps sees a pending edit. Reopening HEAD misses it.
            pending = DASHBOARD.replace(
                "title = req.require", 'title = "draft-" + req.require'
            )
            ws.files.write("app/api/book.py", pending)
            response = runtime.dispatch(
                request("POST", "/api/book", body=b'{"title":"edit"}'),
                bind={"db": "testdb", "services": "testservices"},
            )
            assert response.status == 200, response.content
            assert draft["calendar"].list() == ["existing", "slot:draft-edit"]
            assert draft["dashboard"].list() == ["control", "draft-edit"]
            assert ws.ref == page
            with store.resolve(page) as head:
                assert head.files.read("app/api/book.py") == DASHBOARD.encode()
            ws.discard()
            print("Both swaps saw the draft. Reopening the commit saw the original.")

        def open_dashboard(scope):
            python = config(db=scope["dashboard"], services=Calendar(store, ref, scope))
            return store.resolve(page, python=python, cache=False)

        a, b = fresh(), fresh()
        with open_dashboard(a) as ws:
            runtime = enable_apps(ws)
            seed = ws.terminal(
                """ws-curl -X POST --json '{"title":"seed"}' "$APP_ORIGIN/api/book" """
            )
            assert seed, seed
            result = runtime.test_app(
                [
                    {"click": "#book"},
                    {
                        "assert": "document.querySelector('#events').textContent === 'existing,slot:seed,slot:browser'"
                    },
                ]
            )
            assert result.ok, render_test_app(result)
            unit = ws.terminal("ws-pytest tests/test_booking.py")
            assert unit, unit
        assert a["dashboard"].list() == ["seed", "browser"]
        print("ws-curl, Chromium test_app and ws-pytest shared one test scope.")

        ready = Barrier(2, timeout=15)

        def book(scope, title):
            with open_dashboard(scope) as ws:
                ready.wait()
                response = AppRuntime(ws, frozen=True).dispatch(
                    request(
                        "POST", "/api/book", body=json.dumps({"title": title}).encode()
                    )
                )
                assert response.status == 200, response.content
                return json.loads(response.content)["events"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(book, a, "A"), pool.submit(book, b, "B")
            assert first.result() == ["existing", "slot:seed", "slot:browser", "slot:A"]
            assert second.result() == ["existing", "slot:B"]
        assert live["calendar"].list() == ["existing", "slot:control"]
        assert a["dashboard"].list() == ["seed", "browser", "A"]
        assert b["dashboard"].list() == ["B"]
        print("Two concurrent scopes stayed separate across both process boundaries.")

        # Missing provider resources must not land on live even on a valid route.
        partial = {"dashboard": Events()}
        with open_dashboard(partial) as ws:
            response = AppRuntime(ws, frozen=True).dispatch(
                request("POST", "/api/book", body=b'{"title":"missing"}'),
                log=lambda _: None,
            )
            assert response.status >= 400
        assert live["calendar"].list() == ["existing", "slot:control"]
        assert partial["dashboard"].list() == ["missing"]
        print("Missing test calendar: no live fallback, earlier local write retained.")


if __name__ == "__main__":
    main()
