# Composing workspace recipes

Choose a read-only view for each viewer. [Commons](commons.md) exposes
contributions from eligible sessions and gives the agent commands for
discovery and reuse. [SharedSkills](../examples/shared_skills.py) mounts
peer procedures on their own. The host decides which authors are visible
and which instructions to include in the agent's primer.

## Add and remove a view

```python
from nontainer import Profile, Store
from nontainer.recipes import Commons, compose

base = Profile(root="/project")
with Store(memory=True) as store:
    with store.open("calendar", profile=base) as author:
        author.files.write("shared/agenda/ABOUT.md", "Calendar availability")

    with (
        Commons(store, sessions=["calendar"], viewer="planner", root=base.root) as view,
        store.open("planner", profile=base.with_mounts(view.mounts)) as ws,
    ):
        view.register(ws)
        primer = compose("Help plan my day.", view.primer)
        print(ws.terminal("ws-commons search calendar").stdout)

    with store.open("planner", profile=base) as ws:
        assert "ws-commons" not in ws.runtime.commands
```

Create the view before opening the workspace. A profile borrows its mounts,
so close the workspace and any forks that use the view before closing the
view. The context managers enforce that order here and release retained
commits on errors. Explicit `close()` still works.

Pass each group separately to `base.with_mounts(view.mounts, guide_mounts)`.
It returns a new profile and rejects duplicate, nested and noncanonical
mount paths. Combining dictionaries beforehand could hide a collision.
Opening the same session with the original profile leaves the agent's
files in place and removes the borrowed view.

`view.register(ws)` adds commands and watches on this workspace.
To offer services, configure [the service transport](commons.md#calling-services)
with the same view. Set up the agent after registration so its tools
describe the enabled commands.

## Share procedures alone

Use a `SharedSkills` view with the same `store`, `sessions`, `viewer` and
`root` arguments. Pass its mounts to the profile. No registration is
needed. Authors write `shared-skills/NAME/SKILL.md`. Readers browse
`/shared-skills/NAME/SKILL.md` using the alias assigned by the view.
See the [runnable example](../examples/shared_skills.py) for catalog and
refresh behavior. Both original imports from `nontainer.commons` and
`nontainer.shared_skills` remain available.

## Choose guidance separately

`compose(*parts)` joins trusted sections with a newline in the given
order, preserving their contents and skipping blank sections and
`None`. Pass the resulting text to the harness as its system instructions.
Both views expose a `primer`. The older `SharedSkills.browse_hint` also
works. Selecting guidance grants no commands and reads no peer files.

Catalog entries, skills and other peer contributions can contain untrusted
text. Keep them in ordinary context, separate from host instructions.
