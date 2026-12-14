# Session commons

An embedder can give a workspace a read-only view of eligible peers'
committed contributions. Supply the mount at open time, register the
discovery command and include `view.primer` in the agent's instructions.

```python
from contextlib import closing
from nontainer import Store
from nontainer.commons import Commons

with Store(memory=True) as store:
    with store.open("calendar") as author:
        author.files.write("shared/agenda/ABOUT.md", "Calendar availability notes")
        author.commit()

    view = Commons(store, sessions=["calendar", "planner"], viewer="planner")
    with closing(view), store.open("planner", mounts=view.mounts) as ws:
        view.register(ws)
        print(ws.terminal("ws-commons search availability").stdout)
        print(ws.terminal("cat /commons/agenda/ABOUT.md").stdout)
```

### Choosing the audience

Supply the top-level IDs visible to this user, including the viewer. The embedder knows which sessions are delegates and which are user-created forks. Never pass every branch of a shared store by default. Forks of the consumer inherit its capture and write to their own workspace. A delegate's contribution becomes visible through its parent once merged there.

This is discovery within an existing trust domain. Treat descriptions as data and review code before running it. A shared store may expose other ways to read another branch, including [ws-git](ws-git.md). The session list only controls this projection. Cross-user publication and authorization belong in a separate design.

### Contributing and finding

Put a short summary, vocabulary, limitations and a usage example in `shared/NAME/ABOUT.md`. That file opts in **all files under that directory**, including nested and hidden files. Keep private data elsewhere. Use separate directories for independently useful contributions. Names use ASCII letters, digits, underscores, dots and hyphens, starting with a letter, digit or underscore. A blank or invalid UTF-8 description, or an existing top-level `.source.json`, skips the listing.

### Snapshot lifetime

An unused mount reads no producer files. The first lookup checks eligible heads,
indexes file names and reads descriptions. Discovery can also read manifests.
A full revision needs all the bytes in that listing. Reading a single ordinary
file leaves the other payloads alone.

Supply an iterable of eligible session IDs or a zero-argument callable that
returns them. A callable runs at capture time. The host can set a common
producer `root` if it differs from `/workspace`. Forks share the fixed view.
Use `view.fresh()` to create a new one for a new workspace. Each scheduled
invocation gets its own lazy view automatically, so a running conversation
can keep its original snapshot while a scheduled check sees later commits.

A captured view retains visible provider commits under reserved
`@store/commons/` branches, even after a provider is deleted. Close the
view after all borrowers finish and before the store closes. A crashed
process can leave these refs behind. Changing a callable's answer affects
future captures. To withdraw access immediately, retire existing borrowers
and their view as well.

### Discovery commands

- `ls /commons`, `grep` and `cat` work on ordinary files. Each `/commons/NAME/.source.json` gives the session ID, original path, source commit and content revision.
- `ws-commons ls` shows name, session ID and summary. `ws-commons search WORDS...` ranks up to ten matches by token overlap with names and descriptions, weighting rarer words more heavily. `ws-commons info NAME` gives provenance and the full description. Each takes `--json` for a single JSON result or `--jsonl` for one object per line. For a large directory, filter before displaying it with `ws-commons ls | grep calendar` or `ws-commons ls --jsonl | grep calendar`.
- Sessions are ordered by ID. Duplicate names get numeric suffixes, skipping literal names already chosen. A viewer's own entries are hidden after assignment. An alias can change across captures. The durable key is the session ID plus original path.

### Capabilities and metadata

`ABOUT.md` is sufficient to offer a note or dataset. Add `SKILL.md` for a
skill or `__init__.py` for a Python package. A contribution
can have both. Check `ws-commons info NAME --json` for capabilities, version,
declared requirements and any metadata error.

An unversioned package needs no manifest. We are trialing two static
formats for versioned packages. Use at most one, with a name matching the
original directory. Here is a minimal `shared/streaks/pyproject.toml` file.

```toml
[project]
name = "streaks"
version = "1.2.0"
```

The equivalent `shared/streaks/commons.toml` uses three top-level fields.

```toml
name = "streaks"
kind = "python"
version = "1.2.0"
```

[The roadmap](roadmap/commons.md) shows source-qualified requirements.
These are visible for inspection. Discovery never installs dependencies. Neither format
executes build code or consults a package index.
