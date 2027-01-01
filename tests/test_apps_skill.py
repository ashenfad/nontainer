"""Exercise the same read-only files, commands and browser that agents use."""

import re
from importlib.resources import files

import pytest

from nontainer import apps, skills, workspace
from nontainer.apps import AppsConfig, AppSkill
from nontainer.wsvitest import discover


@pytest.mark.parametrize("environment", [None, "qa"])
def test_guide_uses_the_configured_environment_for_endpoint_checks(environment):
    files = apps.skill_files(AppsConfig(test_environment=environment))
    command = "ws-curl --env qa" if environment else "ws-curl"
    for path in ("SKILL.md", "references/testing.md", "references/debugging.md"):
        text = files[path].decode()
        assert command in text and "{curl_env}" not in text
        if environment:
            assert 'ws-curl "$APP_ORIGIN' not in text


def copy_example(ws):
    guide = ws.files.read("skills/building-apps/SKILL.md").decode()
    (command,) = re.findall(r"^cp -r .+$", guide, re.M)
    result = ws.terminal(command)
    assert result.exit_code == 0, result
    assert not ws.files.exists("ABOUT.md")


@pytest.mark.parametrize("root", ["/workspace", "/jobs", "/"])
def test_agent_can_copy_and_run_the_starter(root):
    mounts = apps.skill_mounts(root=root)
    assert mounts == apps.skill_mounts(root=root)
    with workspace("demo", memory=True, root=root, mounts=mounts) as ws:
        apps.enable_apps(ws)
        assert skills.mounted_app_guide(ws)
        assert skills.catalog(ws).count("- building-apps:") == 1
        assert ws.terminal("echo no > skills/building-apps/SKILL.md").exit_code
        copy_example(ws)
        result = ws.terminal("ws-pytest -v")
        assert result.exit_code == 0 and "1 passed" in result.stdout, result
        assert "not collected" not in result.stdout
        response = ws.terminal('ws-curl "$APP_ORIGIN/api/greeting?name=Ada"')
        assert response.exit_code == 0 and "Hello, Ada!" in response.stdout
        assert not any("skills/" in path for path in ws.provider.working_files())


def test_browser_round_trip(chromium_available):
    config = AppsConfig(script_hosts=(), readonly_handlers=True)
    with workspace("page", memory=True, mounts=apps.skill_mounts(config)) as ws:
        rt = apps.enable_apps(ws, config)
        copy_example(ws)
        report = rt.test_app(
            [
                {"type": ["#name", "Ada"]},
                {"click": "#greet"},
                {
                    "assert": "document.querySelector('#result').textContent === 'Hello, Ada!'"
                },
            ]
        )
        assert report.ok, apps.render_test_app(report)


def write(root, rel, body):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)


def test_host_composes_one_guide_and_selects_default(tmp_path):
    base = tmp_path / "base"
    extra = tmp_path / "extra"
    write(
        base,
        "essentials.md",
        "Use the isolated store. See host/references/database.md.",
    )
    write(extra, "essentials.md", "Tasks use {model}.")
    write(base, "frontend.md", "Use house/theme.")
    write(base, "references/database.md", "Bind the test store.")
    write(base, "references/.env", "private")
    write(base, "references/__pycache__/x.pyc", "ignored")
    for name in ("accounts", "dashboard"):
        prefix = f"starters/{name}"
        write(
            base, prefix + "/ABOUT.md", f"---\ndescription: Example for {name}\n---\n"
        )
        write(base, prefix + "/app/index.html", name)
        write(base, prefix + "/tests/count.test.js", "// a test")
    config = AppsConfig(skill=AppSkill(extensions=(base, extra), starter="dashboard"))
    tree = apps.skill_files(config)
    guide = tree["SKILL.md"].decode()
    assert (
        guide.index("isolated store") < guide.index("{model}") < guide.index("## Start")
    )
    assert "Use house/theme." in guide and "Start with local HTML" not in guide
    assert tree["host/references/database.md"] == b"Bind the test store."
    assert not any("vanilla" in p or ".env" in p or ".pyc" in p for p in tree)
    assert "Example for accounts" in guide and "Example for dashboard" in guide
    mounts = apps.skill_mounts(config)
    write(base, "frontend.md", "Updated frontend.")
    assert apps.skill_mounts(config) != mounts
    with workspace("custom", memory=True, mounts=mounts) as ws:
        assert (
            "Use house/theme."
            in ws.files.read("skills/building-apps/SKILL.md").decode()
        )
        copy_example(ws)
        assert ws.files.read("app/index.html") == b"dashboard"
        assert discover(ws) == (["tests/count.test.js"], [])


@pytest.mark.parametrize("enabled", [True, False])
def test_schedule_guidance_follows_host_opt_in(enabled):
    config = AppsConfig(skill=AppSkill(schedules=enabled))
    mounts = apps.skill_mounts(config)
    mounts.update(skills.mounts(files("nontainer") / "skills" / "scheduling"))
    with workspace("schedules", memory=True, mounts=mounts) as ws:
        assert ("For published apps use building-apps" in skills.catalog(ws)) == enabled
        guide = ws.files.read("skills/building-apps/SKILL.md").decode()
        assert ("references/schedules.md" in guide) == enabled
        assert (
            ws.files.exists("skills/building-apps/references/schedules.md") == enabled
        )
        assert "ws-app-cron" not in ws.runtime.commands


@pytest.mark.parametrize(
    "path, error",
    [
        ("SKILL.md", "unknown"),
        ("starters/invalid name/app/index.html", "invalid"),
        ("starters/broken/app/index.html", "ABOUT.md"),
        ("starters/broken/ABOUT.md", "app/ tree"),
    ],
)
def test_bad_extensions_fail_during_composition(tmp_path, path, error):
    write(tmp_path, path, "---\ndescription: demo\n---\n")
    with pytest.raises(ValueError, match=error):
        apps.skill_mounts(AppsConfig(skill=AppSkill(extensions=tmp_path)))


def test_ambiguous_extensions_and_missing_starters_are_refused(tmp_path):
    with pytest.raises(ValueError, match="unknown app starter"):
        apps.skill_files(AppsConfig(skill=AppSkill(starter="absent")))
    spec = AppSkill(extensions=(tmp_path, tmp_path))
    write(tmp_path, "references/a.md", "a")
    with pytest.raises(ValueError, match="duplicate"):
        apps.skill_files(AppsConfig(skill=spec))
    write(tmp_path, "frontend.md", "b")
    with pytest.raises(ValueError, match="duplicate app skill frontend"):
        apps.skill_files(AppsConfig(skill=spec))


def test_never_follow_extension_links(tmp_path):
    source = tmp_path / "host"
    source.mkdir()
    (source / "references").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        apps.skill_mounts(AppsConfig(skill=AppSkill(extensions=source)))
