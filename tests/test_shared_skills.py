"""Standalone shared skills with no models, commands or installation."""

from contextlib import closing

import pytest

from examples.shared_skills import DATA, GUIDE, publish
from nontainer import Store, skills
from nontainer.calls import schedule_scratch
from nontainer.commons import Commons
from nontainer.shared_skills import SharedSkills

POINT = "/shared-skills/physical-inventory"


@pytest.fixture
def store():
    with Store(memory=True) as store:
        yield store


def marker(name, description="Count items"):
    return f"---\nname: {name}\ndescription: {description}\n---\nProcedure"


def test_standalone(store):
    publish(store)
    with store.open("author") as author:
        author.files.write("skills/private/SKILL.md", marker("private"))
        author.files.write("shared-skills/physical-inventory/.data", "visible")
        author.files.write(
            "shared-skills/physical-inventory/peer_script.py",
            "open('executed', 'w').write('yes')",
        )
    with store.open("reader") as ws:
        commands = set(ws.runtime.commands)
        ws.files.write(
            "skills/physical-inventory/SKILL.md", marker("physical-inventory")
        )
        head = ws.head

    samples = []

    def authors():
        samples.append(True)
        return ["author"]

    with (
        closing(SharedSkills(store, sessions=authors, viewer="reader")) as view,
        store.open("reader", mounts=view.mounts) as ws,
    ):
        assert set(ws.runtime.commands) == commands
        assert not ws._library_roots
        assert "ls /shared-skills" in view.browse_hint
        assert "Count items" in skills.catalog(ws)
        assert not samples
        assert "author:shared-skills/physical-inventory" in view.catalog()
        assert ws.terminal("ls /shared-skills").stdout.strip() == "physical-inventory"
        for leaf, expected in [
            ("SKILL.md", GUIDE),
            ("examples.csv", DATA),
            (".data", "visible"),
        ]:
            path = f"{POINT}/{leaf}"
            assert ws.terminal(f"cat {path}").stdout == expected
            assert (
                ws.run_python(f"print(open('{path}').read(), end='')").stdout
                == expected
            )
        assert not ws.terminal(f"echo changed > {POINT}/SKILL.md")
        assert not ws.run_python(f"open('{POINT}/examples.csv', 'w')")
        assert not ws.run_python("import peer_script")
        assert not ws.files.fs.exists("executed")
        assert ws.head == head
        assert samples == [True]
        assert ws.terminal("echo mine > skills/physical-inventory/SKILL.md")
        assert ws.terminal("mkdir vendor && touch ws-libs.toml ws-services.toml")
    assert not any(b.startswith("@store/shared-skills/") for b in store.repo.branches)
    with store.open("reader") as ws:
        assert not ws.files.fs.exists(POINT)
        assert ws.files.read("skills/physical-inventory/SKILL.md") == b"mine\n"


def test_invalid_neighbors_and_bounds(store):
    with store.open("author") as ws:
        for name, body in {
            "empty": marker("empty", "   "),
            "wrong": marker("other"),
            "duplicate": marker("duplicate", "item\nname: duplicate"),
            "bad": b"---\nname: bad\ndescription: \xff\n---",
            "unchecked": marker("unchecked", "evil\x1b[31m"),
            "broken": marker("broken").replace("---", "----"),
            "oversize": marker("oversize", "x" * 5000),
            "no-header": "missing",
            "bad name": marker("bad name"),
            "spoof": marker("spoof"),
            "count": marker("count", "Count\t  items " + "x" * 200) + "y" * 5000,
        }.items():
            ws.files.write(f"shared-skills/{name}/SKILL.md", body)
        ws.files.write("shared-skills/spoof/.source.json", "{}")
    with closing(SharedSkills(store, sessions=["author"], viewer="reader")) as view:
        assert view.mounts["/shared-skills"].fs.list("/") == ["count"]
        catalog = view.catalog()
        assert "untrusted" in catalog
        description = catalog.split(") ")[-1]
        assert description.startswith("Count items ")
        assert len(description) == 160
        assert description.endswith("…")
        assert "ls /shared-skills" in view.catalog(limit=0)
        with pytest.raises(ValueError):
            view.catalog(limit=-1)


def test_catalog_entry_and_character_limits(store):
    with store.open("author") as ws:
        for i in range(20):
            ws.files.write(f"shared-skills/a{i}/SKILL.md", marker(f"a{i}", "x" * 160))
    with closing(SharedSkills(store, sessions=["author"], viewer="reader")) as view:
        assert view.catalog().count("/SKILL.md") == 8
        assert view.skill_catalog(limit=2) == view.catalog(limit=2)
        assert view.catalog(limit=2).count("/SKILL.md") == 2
        catalog = view.catalog(limit=20)
        assert len(catalog) <= 2048
        assert "ls /shared-skills" in catalog


def test_custom_root_duplicate_aliases_and_withdrawal(store):
    for session in (".author", "other", "private"):
        with store.open(session, root="/project") as ws:
            ws.files.write("offers/count/SKILL.md", marker("count", session))
    authors = ["other", ".author"]
    with (
        closing(
            SharedSkills(
                store,
                sessions=lambda: authors,
                viewer="reader",
                root="/project",
                authoring_root="offers",
            )
        ) as view,
        store.open("reader", mounts=view.mounts) as ws,
    ):
        catalog = view.catalog()
        assert "/shared-skills/count/SKILL.md (.author:offers/count)" in catalog
        assert "/shared-skills/count-1/SKILL.md (other:offers/count)" in catalog
        assert "private" not in catalog
        path = "/shared-skills/count/SKILL.md"
        assert ws.terminal(f"mkdir -p skills/copy && cp {path} skills/copy/SKILL.md")
        authors.remove(".author")
        view.refresh()
        assert ws.files.read(path).decode() == marker("count", "other")
        assert ws.files.read("skills/copy/SKILL.md").decode() == marker(
            "count", ".author"
        )
        store.delete("other", min_age=0)
        view.refresh()
        assert view.catalog() == ""
        assert not ws.files.fs.exists(path)


def test_capture_lifetime_across_fork_schedule_and_inbox(store):
    publish(store)
    with (
        closing(SharedSkills(store, sessions=["author"], viewer="reader")) as view,
        store.open("reader", mounts=view.mounts) as ws,
    ):
        path = f"{POINT}/examples.csv"
        assert ws.files.read(path).decode() == DATA
        with store.open("author") as author:
            author.files.write(path.lstrip("/"), "updated")
        with ws.fork("child") as child:
            with child.turn(inbox=child.inbox()) as turn:
                turn.opening(woken=False)
            assert child.files.read(path).decode() == DATA
        with schedule_scratch(ws, ws.head, readonly=True) as (scratch, _):
            assert scratch.files.read(path) == b"updated"
        assert ws.files.read(path).decode() == DATA
        with ws.turn(inbox=ws.inbox()) as turn:
            turn.opening(woken=False)
        assert ws.files.read(path) == b"updated"


def test_commons_and_shared_skills_refresh_independently(store):
    def publish_both(text):
        with store.open("author") as owner:
            owner.files.write("shared/count/ABOUT.md", "Library")
            owner.files.write("shared/count/__init__.py", "answer = 42")
            owner.files.write("shared/count/MEMORY.md", text)
            owner.files.write("shared-skills/count/SKILL.md", marker("count", text))

    def check(target, text):
        assert target.files.read("/commons/count/MEMORY.md") == text.encode()
        assert (
            target.files.read("/shared-skills/count/SKILL.md")
            == marker("count", text).encode()
        )

    publish_both("first")
    with (
        closing(Commons(store, sessions=["author"], viewer="reader")) as commons,
        closing(SharedSkills(store, sessions=["author"], viewer="reader")) as shared,
        store.open("reader", mounts={**commons.mounts, **shared.mounts}) as ws,
    ):
        commons.register(ws)
        assert ws.terminal("ws-lib install count")
        assert ws.terminal("ws-watch add /commons/count/MEMORY.md")
        assert not ws.terminal("ws-watch add /shared-skills/count/SKILL.md")
        with ws.turn(inbox=ws.inbox()) as turn:
            assert "first" in turn.opening(woken=False)
            check(ws, "first")
            turn.end("completed")

        publish_both("second")
        with schedule_scratch(ws, ws.head, readonly=True) as (scratch, _):
            check(scratch, "second")
        check(ws, "first")
        with ws.turn(inbox=ws.inbox()) as turn:
            text = turn.opening(woken=False)
            assert "event from ws-lib" in text and "event from ws-watch" in text
            assert "second" in text
            check(ws, "second")
            turn.end("completed")
        with ws.turn(inbox=ws.inbox()) as turn:
            assert not turn.opening(woken=False)


def test_commons_skill_uses_the_view_alias_and_preserves_other_capabilities(store):
    for author in ("a", "b"):
        with store.open(author) as owner:
            owner.files.write("shared/count/ABOUT.md", "Inventory")
            owner.files.write(
                "shared/count/SKILL.md", marker("count", f"Advice by {author}")
            )
            owner.files.write("shared/count/__init__.py", "answer=42")
    with (
        closing(Commons(store, sessions=["a", "b"], viewer="reader")) as view,
        store.open("reader", mounts=view.mounts) as ws,
    ):
        view.register(ws)
        assert Commons.skill_hint in Commons.primer
        assert "Advice by" not in Commons.primer + skills.catalog(ws)
        assert "python, skill" in ws.terminal("ws-commons ls").stdout
        assert "Advice by a" in view.skill_catalog()
        index = view.skill_catalog(authors={"b"})
        assert "Advice by a" not in index
        assert "/commons/count-1/SKILL.md (b:shared/count) Advice by b" in index
        assert "Advice by b" in ws.terminal("cat /commons/count-1/SKILL.md").stdout
        assert "Advice by a" in ws.terminal("cat /commons/count/SKILL.md").stdout
        assert not ws.terminal("echo x > /commons/count/SKILL.md")
        assert not ws.files.exists("/shared-skills")
        with store.open("b") as owner:
            owner.files.write("shared/count/SKILL.md", marker("count", "Revised"))
        with store.open("a") as owner:
            owner.files.write("shared/count/ABOUT.md", "")
        assert view.skill_catalog(authors={"b"}) == index
        with ws.turn(inbox=ws.inbox()) as turn:
            turn.opening(woken=False)
            updated = view.skill_catalog(authors={"b"})
            assert "/commons/count/SKILL.md (b:shared/count) Revised" in updated
            assert "Revised" in ws.terminal("cat /commons/count/SKILL.md").stdout
            turn.end("completed")


def test_commons_catalog_requires_about_and_valid_header(store):
    with store.open("peer") as owner:
        owner.files.write("shared/lone/SKILL.md", marker("lone"))
        for name, text in [
            ("empty", ""),
            ("wrong", marker("other")),
            ("long", marker("long", "x" * 5000)),
            ("bad", b"\xff"),
            ("valid", marker("valid", "line" + "x" * 400)),
            ("later", marker("later")),
        ]:
            owner.files.write(f"shared/{name}/ABOUT.md", "Offer")
            owner.files.write(f"shared/{name}/SKILL.md", text)
    with closing(Commons(store, sessions=["peer"], viewer="reader")) as view:
        index = view.skill_catalog()
        assert index.count("/SKILL.md") == 2
        assert "line" + "x" * 155 + "…" in index
        assert "ls /commons" in view.skill_catalog(limit=1)
        assert view.skill_catalog(authors={"other"}) == ""
        with pytest.raises(ValueError):
            view.skill_catalog(limit=-1)
        with pytest.raises(TypeError):
            view.skill_catalog(authors="peer")


def test_commons_catalog_author_filter_precedes_header_reads(store, monkeypatch):
    from monkeyfs import VirtualFS

    def peers():
        calls.append(1)
        return ["a", "b"]

    calls = []
    for sid in peers():
        with store.open(sid) as ws:
            ws.files.write(f"shared/{sid}/ABOUT.md", "Offer")
            ws.files.write(f"shared/{sid}/SKILL.md", marker(sid) + "x" * 50000)
            ws.files.write(f"shared/{sid}/body", "payload")
    calls.clear()
    reads = []
    original = VirtualFS.read

    def observe(fs, path, *args, **kwargs):
        if "/shared/" in path:
            reads.append((path, kwargs.get("size")))
        return original(fs, path, *args, **kwargs)

    monkeypatch.setattr(VirtualFS, "read", observe)
    with closing(Commons(store, sessions=peers, viewer="reader")) as view:
        from nontainer.adapters.render import terminal_description

        with store.open("reader", mounts=view.mounts) as ws:
            view.register(ws)
            assert Commons.skill_hint in terminal_description(
                ws, split=True, primer=Commons.primer
            )
        assert not calls and not reads
        assert view.skill_catalog(authors=[]) == ""
        assert not calls
        assert "/commons/b/SKILL.md" in view.skill_catalog(authors={"b"})
        assert calls == [1]
        assert [
            (path, size) for path, size in reads if not path.endswith("/ABOUT.md")
        ] == [("workspace/shared/b/SKILL.md", 4098)]


def test_standalone_catalog_reads_only_header_and_accepts_boundary_crlf(
    store, monkeypatch
):
    from monkeyfs import VirtualFS

    header = marker("count").split("\nProcedure")[0].replace("\n", "\r\n")
    header = header.replace("Count items", "Count items" + " " * (4096 - len(header)))
    body = header + "\r\n" + "x" * 50000
    with store.open("author") as ws:
        ws.files.write("shared-skills/count/SKILL.md", body)
    reads = []
    original = VirtualFS.read

    def observe(fs, path, *args, **kwargs):
        if path.endswith("/SKILL.md"):
            reads.append(kwargs.get("size"))
        return original(fs, path, *args, **kwargs)

    monkeypatch.setattr(VirtualFS, "read", observe)
    with closing(SharedSkills(store, sessions=["author"], viewer="reader")) as view:
        assert "Count items" in view.skill_catalog()
        assert reads == [4098]
        assert view.mounts["/shared-skills"].fs.read("/count/SKILL.md") == body.encode()
