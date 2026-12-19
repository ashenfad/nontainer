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

## Report issues between sessions

Use one `Forge` per ledger in a trusted store. The host owns a separate
session called `.forge` by default. Reserve it for the recipe. Use stable
participant IDs and keep them distinct from the ledger. Every participant
can see the other participants' issues. This example needs no Commons
mount, app server, delegate or schedule.

```python
from nontainer import Profile, Store
from nontainer.recipes import Forge

with Store(memory=True) as store:
    forge = Forge(store, sessions=["audit", "reports"])
    base = Profile()
    guide = forge.skill_mounts(root=base.root)
    with (
        store.open("audit", profile=base.with_mounts(guide)) as audit,
        store.open("reports") as owner,
    ):
        forge.register(audit)
        forge.register(owner)
        result = audit.terminal(
            "ws-gh issue create -R reports -t 'Empty CSV' "
            "-b 'An empty export loses its header row.'"
        )
        assert result.exit_code == 0
        assert "Empty CSV" in owner.terminal("ws-gh issue list").stdout
        assert len(owner.inbox().pending()) == 1
```

Pass a callable returning session IDs to reconsider membership on every
command. Only registered workspaces can use `ws-gh`. Reopen without
registration to remove the command. Forks don't inherit the grant.
The optional skill mount explains the workflow. Use `forge.primer` for
discovery in a harness without a skill catalog. Keep untrusted report
bodies out of the system message.

The project defaults to the current session. Use `-R SESSION` to address
another owner. Use `--json` for structured output and `--body -` to read
up to 4096 UTF-8 bytes from stdin. Any participant can comment on an open
issue. The author and owner can close it. Records persist independently
of workspace edits, undo and deletion. Retire IDs when removing sessions.

By default, Forge records a passive notice for the owner and author,
excluding the actor, in the same commit as the change. These notices wait
for an independently started turn. Set `notify=False` to disable them.
To retry interrupted deliveries, call `forge.recover()` when starting
the host. Successful commands also retry delivery. Event IDs deduplicate
retries within the inbox's retention window. A delivery failure is logged
and leaves the accepted report in place. Check the list before submitting
again if you lose a command response.

This recipe serializes operations inside one coordinator. Keep the ledger
private to that process. It is intended for small groups with modest
issue histories. It rewrites one project's list on each change.
