"""The optional assembly surface works across independent host policies."""

import subprocess
import sys

import pytest

from nontainer import Mount, Profile, Store
from nontainer.recipes import Commons, SharedSkills, compose, preview


def test_compose_preserves_host_sections_and_skips_absent_guidance():
    assert compose() == compose("", None, " \n ") == ""
    assert compose("One\n  two", None, "", "Three") == "One\n  two\nThree"
    assert SharedSkills.primer == SharedSkills.browse_hint


def test_original_imports_stay_identical():
    from nontainer.commons import Commons as DirectCommons
    from nontainer.shared_skills import SharedSkills as DirectSkills

    assert DirectCommons is Commons
    assert DirectSkills is SharedSkills


@pytest.mark.parametrize(
    "statement",
    [
        "from nontainer.recipes import compose",
        "from nontainer.recipes import Forge",
        "from nontainer.recipes import SharedSkills",
        "from nontainer.wswatch import register_wswatch",
    ],
)
def test_independent_imports(statement):
    subprocess.run(
        [
            sys.executable,
            "-c",
            f"""import sys
{statement}
assert "nontainer.commons" not in sys.modules
assert "nontainer.apps" not in sys.modules
assert "nontainer.sessions" not in sys.modules
""",
        ],
        check=True,
    )


@pytest.mark.parametrize("point", ["/data", "/data/docs", "/data/docs/topic"])
def test_profile_detects_ambiguous_mounts(tmp_path, point):
    group = {"/data/docs": Mount(tmp_path)}
    extra = {point: Mount(tmp_path)}
    with pytest.raises(ValueError, match="Overlapping"):
        Profile(mounts=group).with_mounts(extra)
    with pytest.raises(ValueError, match="Overlapping"):
        Profile().with_mounts(extra, group)


def test_scope_composes_two_views_and_releases_after_failure(tmp_path):
    base = Profile(
        root="/project", mounts={"/starter": Mount(tmp_path)}, variables={"X": "1"}
    )
    with Store(memory=True) as store:
        with store.open("author", profile=base) as author:
            author.files.write("shared/guide/ABOUT.md", "guide")
            author.files.write(
                "shared-skills/guide/SKILL.md",
                "---\nname: guide\ndescription: Check inventory\n---\n",
            )

        def retained():
            return {
                s
                for s in store.repo.branches
                if s.startswith(("@store/commons/", "@store/shared-skills/"))
            }

        def visible():
            reads.append(1)
            return ["author"]

        reads = []
        settings = dict(sessions=visible, viewer="reader", root=base.root)
        with (
            pytest.raises(RuntimeError, match="host stopped"),
            Commons(store, **settings) as commons,
            SharedSkills(store, **settings) as skills,
            store.open(
                "reader", profile=base.with_mounts(commons.mounts, skills.mounts)
            ) as ws,
        ):
            commons.register(ws)
            instructions = compose("Host", commons.primer, skills.primer)
            assert instructions.count(Commons.primer) == 1
            assert instructions.count(SharedSkills.primer) == 1
            assert "Check inventory" not in instructions
            assert not reads
            assert ws.root == base.root and ws.runtime.env["X"] == "1"
            assert ws.files.read("/commons/guide/ABOUT.md") == b"guide"
            assert "Check inventory" in skills.skill_catalog()
            assert ws.terminal("ws-watch add /commons/guide/ABOUT.md")
            assert len(retained()) == 2
            raise RuntimeError("host stopped")

        assert set(base.mounts) == {"/starter"}
        assert not retained()
        for view in (commons, skills):
            with pytest.raises(ValueError, match="Closed"), view:
                pytest.fail("closed view reused")
        with store.open("reader", profile=base) as ws:
            assert not ws.files.exists("/commons/guide/ABOUT.md")
            assert "ws-commons" not in ws.runtime.commands


def test_preview_borrows_exact_revisions_not_worker_head():
    with Store(memory=True) as store, store.open("planner") as owner:
        owner.files.write("x", "old")
        target = owner.ref
        with store.scratch(target, "worker") as worker:
            worker.files.write("x", "offered")
            change = store.changes(target, worker.ref)
            worker.files.write("x", "later")
        with preview(store, target, change) as trial:
            assert trial.files.read("x") == b"offered"
            trial.files.write("report", "temporary")
        assert owner.ref == target
        assert store.sessions() == ["planner", "worker"]
