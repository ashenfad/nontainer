"""Use the opt-in skill through the same catalog and shell as the agent."""

import re

import pytest

from nontainer import EnvironmentRunner, Profile, Store
from nontainer.adapters.render import toolkit_instructions
from nontainer.adapters.tools import Toolset
from nontainer.apps import enable_apps
from nontainer.recipes import Forge, compose
from nontainer.sessions import Sessions


def test_forge_roles_are_opt_in_even_for_a_merge_enabled_workspace():
    with Store(memory=True) as store:
        forge = Forge(store, sessions=["owner"])
        with store.open("owner", mounts=forge.skill_mounts()) as ws:
            forge.register(ws, merge=True)
            catalog = toolkit_instructions(ws, split=True, turn_commits=True)
            assert forge.maintainer_primer not in catalog
            assert forge.reviewer_primer not in catalog
            assert forge.primer not in catalog
            assert "ws-gh" in forge.primer
            for role in (forge.maintainer_primer, forge.reviewer_primer):
                text = compose("Host", role, catalog)
                assert text.count(role) == text.count("- forge:") == 1
                assert ("You may merge" in text) == (role == forge.maintainer_primer)
                assert text.count("try to find one counterexample") == (
                    role == forge.maintainer_primer
                )


@pytest.mark.parametrize("mode", ["in_place", "fork"])
def test_guide_walkthrough(mode):
    class Repair:
        def run(self, session, task, *, budget=None):
            with store.open(session, create=False) as child:
                child.files.write(
                    "app/api/export.py", "def get(req): return 'name,amount'\n"
                )
                child.index.commit("Preserve headers")
            return "Updated export.py."

    with (
        Store(memory=True) as store,
        store.open("reviewer", mounts=Forge.skill_mounts()) as reviewer,
        store.open("reports", mounts=Forge.skill_mounts()) as owner,
        Sessions(reviewer, Repair(), inbox=reviewer.inbox()) as jobs,
    ):
        owner.files.write("app/api/export.py", "def get(req): return ''\n")
        owner.commit()
        runner = EnvironmentRunner(lambda ctx: Profile(), configure=enable_apps)
        forge = Forge(
            store, sessions=["reviewer", "reports"], check=runner.check("true")
        )
        forge.register(reviewer, calls=jobs.calls)
        forge.register(owner, pr_run=True)
        report = Toolset(
            reviewer, sessions=jobs, sessions_interface="terminal", calls=mode
        )
        review = Toolset(owner, calls=mode)
        doc = reviewer.files.read("skills/forge/SKILL.md").decode()
        issue, _, fix, inspect, probe = re.findall(r"```sh\n(.+?)```", doc, re.S)
        for tools, block in [(report, issue), (report, fix), (review, inspect)]:
            for command in block.splitlines():
                out = tools.terminal(command)
                assert not out.is_error, (command, out.text)
        assert "name,amount" in out.text
        result = review.terminal(probe)
        assert not result.is_error, result.text
        assert owner.files.read("app/api/export.py") == b"def get(req): return ''\n"
