"""Compose the read-only building-apps guide before opening a workspace."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from .. import skills

if TYPE_CHECKING:
    from ..workspace import Mount
    from .dispatch import AppsConfig


@dataclass(frozen=True)
class AppSkill:
    """Optional host additions to the SDK's building-apps skill.

    Supply a directory or a tuple of directories selected for this session.
    Essentials accumulate in order. One frontend may replace the default.
    Host starters replace the built-in collection. Choose a default by
    directory name. Schedules are opt-in and grant no runtime capabilities.
    """

    extensions: Path | tuple[Path, ...] = ()
    starter: str | None = None
    schedules: bool = False


_GUIDE = Path(__file__).with_name("guide")


def _tree(root: Path):
    """Only ship regular, visible files. Never follow links out of a guide."""
    for child in sorted(root.iterdir()):
        if (
            child.name.startswith(".")
            or child.name == "__pycache__"
            or child.suffix == ".pyc"
        ):
            continue
        if child.is_symlink():
            raise ValueError(f"symlink in app guidance: {child}")
        if child.is_dir():
            yield from _tree(child)
        elif child.is_file():
            yield child


def _add(files: dict[str, bytes], path: str, data: bytes) -> None:
    if path in files:
        raise ValueError(f"duplicate app skill file: {path}")
    files[path] = data


def skill_files(config: AppsConfig | None = None) -> dict[str, bytes]:
    """Return the composed files relative to skills/building-apps/."""
    spec = config.skill if config and config.skill else AppSkill()
    roots = (
        spec.extensions if isinstance(spec.extensions, tuple) else (spec.extensions,)
    )
    files: dict[str, bytes] = {}
    essentials: list[str] = []
    frontend = None
    for root in roots:
        root = Path(root)
        for path in _tree(root):
            rel = path.relative_to(root).as_posix()
            if rel == "essentials.md":
                essentials.append(path.read_text(encoding="utf-8").strip())
            elif rel == "frontend.md":
                if frontend is not None:
                    raise ValueError("duplicate app skill frontend.md")
                frontend = path.read_text(encoding="utf-8").strip()
            elif rel.startswith("references/"):
                _add(files, f"host/{rel}", path.read_bytes())
            elif rel.startswith("starters/"):
                _add(files, rel, path.read_bytes())
            else:
                raise ValueError(f"unknown app skill extension: {path}")

    test_env = config.test_environment if config else None
    for path in _tree(_GUIDE / "references"):
        if path.name != "schedules.md" or spec.schedules:
            data = path.read_bytes()
            if path.name == "testing.md":
                selection = ""
                if test_env:
                    selection = (
                        f"`test_app` and `ws-pytest` share the `{test_env}` environment. "
                        f"Use `ws-curl --env {test_env}` to seed and inspect the same data. "
                        "An ordinary `ws-curl` request uses live resources. "
                        f"Start empty with `ws-env reset {test_env}`. "
                        f"To rehearse against current records, run `ws-env reset {test_env} --copy-live` "
                        "before testing. This discards prior test changes and asks the host to copy "
                        "each database on first use, including those behind services. "
                        f"Verify the data with `ws-curl --env {test_env}`.\n\n"
                        "Reset leaves ordinary Python on live data, including `host.call`. "
                        "If `ws-env --help` lists `run`, use `ws-env run python script.py` "
                        "for a disposable check. Each run starts fresh and discards its "
                        "files and data on exit. Use `ws-env run --copy-live python script.py` "
                        "to request a fresh copy for that run.\n\n"
                    )
                data = data.replace(b"{selection}", selection.encode())
            data = data.replace(
                b"{curl_env}", f" --env {test_env}".encode() if test_env else b""
            )
            files[f"references/{path.name}"] = data

    if not any(key.startswith("starters/") for key in files):
        for path in _tree(_GUIDE / "starters"):
            rel = path.relative_to(_GUIDE).as_posix().removesuffix(".in")
            files[rel] = path.read_bytes()

    names = sorted({key.split("/")[1] for key in files if key.startswith("starters/")})
    default = spec.starter if spec.starter is not None else names[0]
    if default not in names:
        raise ValueError(f"unknown app starter: {default!r}")
    choices = []
    for name in names:
        prefix = f"starters/{name}/"
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]*", name):
            raise ValueError(f"invalid app starter name: {name!r}")
        about = files.get(prefix + "ABOUT.md", b"")
        description = skills.frontmatter(about).get("description")
        if not description or not any(key.startswith(prefix + "app/") for key in files):
            raise ValueError(f"{prefix} needs an ABOUT.md description and an app/ tree")
        choices.append(f"- `{name}` — {description}")

    if frontend is None:
        frontend = (_GUIDE / "frontend.md").read_text(encoding="utf-8").strip()
    if config and config.browser_libraries:
        frontend += """

### Reuse browser libraries

For a matching UI, search with `ws-commons search WORDS`. Read the example
and code, then `ws-lib install NAME` for a peer's component. Your **own**
`shared/NAME/dist/index.js` already works. Never install your own library
or copy it into app/. Both apps use the same bare import by name.
In `app/index.html` put this **before** any module or JSX loader, once:

```html
<script src="_libs/imports.js"></script>
```

Then use `import { Timeline } from "charts"` in a module. The map includes
host libraries. No npm or manual map. Test with `ws-vitest` or `test_app`.

To create a library, write plain ES modules in `shared/charts/dist/index.js`.
Use relative imports with extensions inside the library. Files in `dist/`
are public app assets. Keep private data outside. Add `shared/charts/ABOUT.md`
with an example to offer the whole directory to peers. Browser-only libraries
need no Python files. A version is optional in `package.json`. Check with `ws-lib check charts`. Wrap installed libraries
instead of editing them. Run `ws-lib update charts` to adopt changes."""
        if config.browser_libraries.sucrase:
            frontend += """

For JSX or TypeScript write one `shared/charts/src/index.tsx` (or .jsx or
.ts) and run `ws-lib build charts` after edits. It generates `dist/index.js`
without bundling or type checking. Keep any helper modules in dist/."""
    prefix = f"starters/{default}/"
    sources = sorted(
        {key.split("/")[2] for key in files if key.startswith(prefix)} - {"ABOUT.md"}
    )
    sections = {
        "curl_env": f" --env {test_env}" if test_env else "",
        "test_selection": (
            f"`test_app`, `ws-pytest` and `ws-curl --env {test_env}` share test data. "
            f"`ws-env reset {test_env} --copy-live` discards prior test changes and "
            "requests a copy of live data. Plain `ws-curl` and ordinary Python "
            "still use live data, including `host.call`."
            if test_env
            else "Use an isolated test binding for writes."
        ),
        "essentials": "\n".join(essentials),
        "frontend": frontend,
        "starters": "\n".join(choices),
        "sources": shlex.join(
            f"skills/building-apps/{prefix}{name}" for name in sources
        ),
        "schedules": "yes" if spec.schedules else "no",
        "jobs": " and scheduled routes" if spec.schedules else "",
        "schedule": (
            "- Use every for elapsed time, cron for calendar time and at for one-shots. Read "
            "`references/schedules.md`. Verify the due time and effects. "
            "Headless jobs skip page checks."
            if spec.schedules
            else ""
        ),
    }
    template = (_GUIDE / "SKILL.md.in").read_text(encoding="utf-8")
    files["SKILL.md"] = template.format_map(sections).encode()
    return files


@cache
def _directory(items: tuple[tuple[str, bytes], ...]) -> TemporaryDirectory:
    # A real directory also works with executors that copy a guest tree.
    # Retain one per distinct guide until process exit, including across
    # forks of a workspace. Never rewrite a guide another session is using.
    directory = TemporaryDirectory(prefix="nontainer-building-apps-")
    for rel, data in items:
        path = Path(directory.name) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return directory


def skill_mounts(
    config: AppsConfig | None = None, *, root: str = "/workspace"
) -> dict[str, Mount]:
    """Mount the guide read-only. Reuse the result for like sessions."""
    directory = _directory(tuple(sorted(skill_files(config).items())))
    return skills.mounts(directory.name, root=root)
