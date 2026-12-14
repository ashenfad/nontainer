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

An unversioned package needs no manifest. To version a Python package, add
a `pyproject.toml` with a static `[project]` table. Match the original
directory name and use a three-component version. For example, save the
following file as `shared/streaks/pyproject.toml`.

```toml
[project]
name = "streaks"
version = "1.2.0"
```

[The roadmap](roadmap/commons.md) shows source-qualified requirements.
Discovery reports these for inspection. It never installs dependencies,
runs build code or consults a package index.

## Managed Python libraries

Commons includes package discovery, managed installation and local imports.
Mounting the view adds `shared/` and `vendor/` to the Python search path and
reserves `vendor/` and `ws-libs.toml` for managed writes. Register the view
to enable both terminal commands. Use `sessions=[]` to keep local library
support without exposing any peers. Workspaces without Commons keep their
original import and write behavior. Use the
local executor with Sandtrap's `Policy.extra_module_roots`. An embedder
that replaces the default policy must supply its own import roots.

```sh
ws-lib install streaks
python -c 'from streaks import bonus; print(bonus(3))'
ws-lib ls
ws-lib outdated
ws-lib update streaks
ws-lib remove streaks
```

The author edits `shared/streaks/__init__.py`. The consumer installs a
pinned copy under `vendor/streaks/`. Both can use the same import, even
after the provider session is deleted. Python checks granted modules, the
workspace, `shared/`, then `vendor/`. Use relative imports inside the package.

If the requested name already resolves to a granted module or local code,
`ws-lib install` leaves the workspace unchanged and suggests an available
alias. For example, if Python already provides `calendar`, retry with
`ws-lib install calendar --as my_calendar` and use `import my_calendar`.
The same check applies to explicit aliases. If local code later hides a
pinned package, `ws-lib update` still updates the pin and warns about the
import conflict.

Only `ws-lib` writes to `vendor/` and `ws-libs.toml` in the workspace
filesystem. Keep custom behavior in a wrapper calling the installed
function. This protects ordinary edits. Checkouts, merges and trusted
host code still operate on repository history. Removal works offline
and refuses to discard local changes. Removing the last pin also removes
the generated lockfile. Packages with requirements are refused until
dependency resolution is supported.

`ws-lib update streaks` follows the pin's session and path in the current capture. It replaces changed files and removes obsolete files. Missing sources, modified local files, unmanaged destinations, overlapping mounts and file/directory conflicts are refused. Pins cover relative file names and bytes including the description. The digest is SHA-256 of a sorted JSON object mapping relative paths to hex SHA-256 hashes, using Python's default JSON encoding. Empty directories, timestamps and the generated provenance file are excluded.

The files and pins live in the consumer's history. They survive source deletion, follow forks and rewind together. A pin records what was copied. It does not keep an old producer commit alive or establish authorship. Embedders should use stable session IDs and avoid recycling them.

Use `ws-lib outdated` to compare pins with the latest visible sources.
A higher version with the same major is marked compatible. A downgrade
or new major is marked breaking. Authors remain responsible for verifying API compatibility. A new digest with no comparable version change is reported
separately. Only an explicit update replaces the installed copy.

Plain output and `--jsonl` stay silent when nothing needs attention.
`--json` returns an array, including `[]`. To check for changes on a
schedule, filter results by source and remember the last reported
revision before piping a message to `ws-wake -`. A pending update can
appear again on every poll.

A client executes with the caller's grants. Installing a client grants
no access to another session's database or service. Publication includes
only `app/` by default. Pass explicit paths to `Store.publish` to bundle
required packages and provide the corresponding import settings to
`Publication.open`.
