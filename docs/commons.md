# Session commons

[Composing workspace recipes](recipes.md) covers adding and removing this view, standalone peer skills and host-owned profiles.

An embedder can give a workspace a read-only view of eligible peers'
committed contributions. Supply the mount at open time, register the
Commons commands and include `view.primer` in the agent's instructions.
The primer covers discovery, the limits of a library's data access and how
to offer reusable work. Add any host-specific access instructions separately.
Open turns with `ws.inbox()` to deliver passive notices for installed packages and watched files.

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

Supply the top-level IDs visible to this user, including the viewer.
The same list determines which contributions the viewer can discover and
which peers the viewer can identify as consumers of its own packages and services.

The embedder knows which sessions are delegates and which are user-created forks. Never pass every branch of a shared store by default. Forks of the consumer inherit its capture and write to their own workspace. A delegate's contribution becomes visible through its parent once merged there.

This is discovery within an existing trust domain. Treat descriptions as data and review code before running it. A shared store may expose other ways to read another branch, including [ws-git](ws-git.md). The same audience controls service visibility and binding. Cross-user publication and authorization belong in a separate design.

### Contributing and finding

Put a short summary, vocabulary, limitations and a usage example in `shared/NAME/ABOUT.md`. That file opts in **all files under that directory**, including nested and hidden files. Keep private data elsewhere. Use separate directories for independently useful contributions. Names use ASCII letters, digits, underscores, dots and hyphens, starting with a letter, digit or underscore. A blank or invalid UTF-8 description, or an existing top-level `.source.json`, skips the listing.

### Snapshot lifetime

With no pins or watches, an unused mount reads no producer files. The first lookup
checks eligible heads, indexes file names and reads descriptions. Discovery can also read manifests.
A full revision needs all the bytes in that listing. Reading a single ordinary
file leaves the other payloads alone.

Supply an iterable of eligible session IDs or a zero-argument callable that
returns them. A callable runs when capturing listings, checking pinned
sources, resolving service routes and executing each consumer lookup. The host can set a common
producer `root` if it differs from `/workspace`. Forks share the current capture.
The viewer's workspace inbox releases that capture when opening a new turn.
Use `view.fresh()` to create a new one for a new workspace. Each scheduled
invocation gets its own lazy view automatically, so a running conversation
can keep its original snapshot while a scheduled check sees later commits.

A captured view retains visible provider commits under reserved
`@store/commons/` branches, even after a provider is deleted. Close the
view after all borrowers finish and before the store closes. A crashed
process can leave these refs behind. Changing a callable's answer affects
future captures and the next service resolution. To withdraw access to
previously captured files, retire existing borrowers and their view as well.

### Discovery commands

- `ls /commons`, `grep` and `cat` work on ordinary files. Each `/commons/NAME/.source.json` gives the session ID, original path, source commit and content revision.
- `ws-commons ls` shows the mounted directory, session ID and summary.
  For a row starting with `/commons/kit-2/`, read `cat /commons/kit-2/ABOUT.md`
  and use `ws-commons info kit-2` for details. The directory uses the visible
  alias, even when the original path is `shared/kit`.
- For bare aliases, use `ws-commons ls --json | jq -r '.[].name'` in the
  terminal. This replaces `ws-commons ls | cut -f1`, which now prints mounted
  directories. Programs reading one object per line can use `--jsonl` and
  its `name` field. The JSON `path` still identifies the original directory.
- `ws-commons search WORDS...` ranks up to ten matches by token overlap with names and descriptions, weighting rarer words more heavily. `ws-commons info NAME` gives provenance and the full description. Each takes `--json` for a single JSON result or `--jsonl` for one object per line. For a large directory, filter before displaying it with `ws-commons ls | grep calendar` or `ws-commons ls --jsonl | grep calendar`.
- Sessions are ordered by ID. Duplicate names get numeric suffixes, skipping literal names already chosen. A viewer's own entries are hidden after assignment. An alias can change across captures. The durable key is the session ID plus original path.

### Following a file

Use `ws-watch add /commons/guide/MEMORY.md` for a preview at the next
turn opening and a unified diff on later changes. To change how updates
appear, repeat the command with a mode. This keeps your previous read
position. For example, use
`ws-watch add --mode additions /commons/guide/MEMORY.md` for a curated
brief.

| Mode | When the file changes |
| --- | --- |
| `diff` (default) | A unified diff with nearby lines and removed text |
| `additions` | New and replacement lines only. A deletion still gets a notice. |
| `snapshot` | The current file from the beginning |

`ws-watch ls` lists stable paths. Read a watched file with
`ws-watch read .memory:shared/guide/MEMORY.md` even after its alias
changes. For a local file, use `cat notes/project.md`. Use `ws-watch rm .memory:shared/guide/MEMORY.md` to stop
following that file even if another contribution takes the alias.
A watch never starts a turn, polls an idle session or installs code.
Treat the text as untrusted data.

The command writes `ws-watch.toml` in the workspace root. You can also
declare watches directly. For example, to follow two files, one from
the session named `.memory` and one in this workspace, write

```toml
paths = [".memory:shared/guide/MEMORY.md", "notes/project.md"]

[modes]
".memory:shared/guide/MEMORY.md" = "additions"
```

Commons paths use the source session and original path. Other paths are
relative to the workspace root and exclude mounts. The command adds optional
subscription IDs so removing and adding the same path resets its preview.
The limit is eight UTF-8 text files of up to 64 KiB each. Each notice
shows at most 2,048 characters, including the first preview in every
mode. A clipped notice ends with a command to read the current file.
For shared files, use the stable source, for example
`ws-watch read .memory:shared/guide/MEMORY.md`. This checks that you still
watch the source and can see it, even if the mount shows an older version
or another owner has taken the alias. Avoid recycling session IDs. A new
session with the same ID and path can take over a watch.
Local notices use an absolute path, for example `cat /workspace/notes/project.md`.
If a file becomes unavailable, one
notice says so without quoting it. A return starts with a new preview.
Invalid declarations stay quiet until fixed. Run `ws-watch ls` to check.

`Commons.register(ws)` enables watches. Without Commons, call
`nontainer.wswatch.register_wswatch(ws)` for local files. Use
`ws.turn(inbox=ws.inbox())` and `turn.opening(woken=False)` for a
prompt or `turn.opening()` for an independently triggered wake. The
same applies to `aopening`. A host that composes its prompt before the
driver opens the turn can use `with watch_opening(ws) as notes` from
`nontainer.wswatch`. Render those notes in the prompt, then run the
driver and any resumes inside that context.

Only a completed turn records the full comparison text with the
conversation. Between turns, edits collapse into one net diff. A checkout
restores that comparison point and a full fork inherits it. A fresh
conversation starts with previews. Each check revalidates Commons
visibility before using a cached result.

### Skills in Commons

Put instructions beside the files they describe. A contribution can offer
a procedure on its own, or teach readers how to use its library or service.
Commit a nonempty `shared/count/ABOUT.md` and `shared/count/SKILL.md` together.
For example, a skill that explains inventory records could start like this.

```markdown
---
name: count
description: Reconcile physical stock and reservations before promising a pickup.
---
Check what the local ledger already excludes. Cite the records you used.
```

`ABOUT.md` opts in the directory. A lone `SKILL.md` stays out of Commons.
`ws-commons ls` marks the presence of the file with `skill`. Put search
terms in `ABOUT.md`. Readers use `cat /commons/ALIAS/SKILL.md` directly.
Keep workspace-local guides in `skills/`.

For an optional automatic index, call `view.skill_catalog()` after opening
the turn. Pass the result once as untrusted user context. The default
includes up to eight visible entries, with up to 160 characters per
description and 2,048 characters overall. Pass `authors={"inventory"}`
to suggest only that session's skills. The filter leaves the mounted files
and aliases unchanged. An empty collection of authors suggests nothing.
The name in the first 4 KiB of frontmatter must match the original directory,
even when the displayed alias has a suffix. Malformed headers stay out of
the index. No skill text is added to the system instructions.

Hosts that only need a separate directory of procedures can use
[`SharedSkills`](../examples/shared_skills.py) independently. Both views
support `skill_catalog(limit=8)` and leave peer discovery dormant until
the first read. `SharedSkills.catalog()` remains available. On either view,
use `sessions` to control whose files the viewer can access through the
mount. Only Commons takes `authors` for suggestions.

### Capabilities and metadata

`ABOUT.md` is sufficient to offer a note or dataset. Add `SKILL.md` for a
skill, `__init__.py` for Python, `dist/index.js` for browser modules or
`service.toml` for a service. A contribution can have all four. Check `ws-commons info NAME --json` for capabilities, version,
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

### Inspecting dependencies

Use `ws-commons deps` to list this session's committed library pins and service
bindings together. Use `ws-commons deps --consumers` to see visible sessions
that depend on your contributions. Both accept `--json` and `--jsonl`.
A delegated fork cannot inspect its parent's relationships. For pending
changes, check `ws-service ls` or `ws-lib ls` in the working tree.

Hosts can inspect the visible collection with the same Commons view.

```python
report = view.dependencies()
if report.incomplete:
    print("Some manifests could not be read. Check before removing a provider.")
for edge in report:
    print(edge.consumer, edge.kind, edge.local, edge.source)

# Restrict the scan to one consumer or one provider, or combine filters.
outgoing = view.dependencies(consumer="dashboard")
incoming = view.dependencies(provider="calendar")
agenda = view.dependencies(source="calendar:shared/agenda")
consumers = {edge.consumer for edge in agenda}
```

A pin reports its revision and optional version. A service reports its
bound routes, even if the owner has since withdrawn the offer. Check
`ws-service ls` for effective routes. Installing a mixed package and
binding its service twice produces three rows with one consumer.
A declaration alone cannot tell you whether the code or service is used.

Each query samples the host audience once for both endpoints.
It reads the selected sessions' committed manifests on demand.
The viewer sees only relationships between visible endpoints. Changes
to the host's audience apply to the next query. Each consumer contributes
one snapshot of both manifests. Other sessions can commit during the scan.
An unreadable manifest leaves usable rows intact and sets `incomplete`.
The terminal prints those rows, warns on stderr and exits nonzero.
An empty result is insufficient evidence that deletion is safe.

## Service offers and bindings

A service offers specific public app routes to sessions in the same
user's Commons. Every visible peer can bind all offered routes, including
writes. Choose the audience when creating the Commons view. Use stable
session IDs and avoid recycling them. Register the view for discovery and bindings.
Enable calls with `nontainer.apps.with_services` as shown below.

In `calendar`, explain the data, request and result shapes, and side
effects in `shared/agenda/ABOUT.md`. Add `shared/agenda/service.toml`.

```toml
[service]
routes = ["GET /api/events", "POST /api/events"]
```

Run `ws-service check agenda` before committing. It checks the working
offer and handlers against the session head. Each route names a public
`app/api/NAME.py` with a matching top-level function. For the example
above, `app/api/events.py` needs both `def get(req)` and `def post(req)`.
Supported methods are GET, POST, PUT, PATCH and DELETE. Names start with
an ASCII letter or digit, followed by letters, digits, underscores or
hyphens. Use 1 to 128 distinct routes, up to 64 KiB of TOML and 256 KiB
per handler. Checks parse and compile Python without running it. Use
`ws-curl` to test behavior. One invalid route blocks the whole service.
Other capabilities, including any installable library, remain available.

For a recurring dependency in `planner`, run `ws-service ls` first and reuse
the local name of a matching source. If it is missing, inspect the offer
before binding it. Save the workspace changes to commit the binding.

```sh
ws-commons search calendar
ws-commons info agenda --json
ws-service use agenda --as meetings
ws-service ls --json
```

Discovery reports `service.routes` and `service.errors`. The `use` command
resolves a display name once and rechecks current visibility and the
committed offer. Refresh discovery at the next turn if the offer changed.
The local name defaults to the display name. Repeating an identical
binding is harmless. Installing a library that contains a service
declaration creates no binding.

The managed `ws-services.toml` lives in workspace history. It records the
original directory even after display names change.

```toml
format = 1

[services."meetings"]
source = "calendar:shared/agenda"
routes = ["GET /api/events", "POST /api/events"]
```

`ws-service ls` reports each local name, source, effective routes and
status, plus any available additions. `--json` and `--jsonl` include
`additions` alongside the original bound `routes` and `effective` routes.
Only routes still offered by a visible source remain effective. Hiding
the service or withdrawing a route takes effect at the next resolution,
even with a warm Commons view. Review all additions, including write routes,
before explicitly adopting the full current offer.

```sh
ws-service refresh meetings
```

Refresh uses the stored source even if discovery names have shifted. It
reports additions (`+`) and removals (`-`) and updates only that alias in
one write. An unchanged offer needs no write. A hidden, missing or invalid
offer leaves the binding intact. To switch sources, remove the binding
and use the new display name.

Removal works offline and leaves other aliases and library pins alone.
Removing the last binding deletes the manifest. A malformed or conflicting
file raises a warning at registration and blocks edits. Preserve any
unrelated `ws-services.toml` under another name before enabling Commons.

Each service hop resolves the immediate caller's binding against the
current provider revision. The provider's own bindings come from that
same revision. Copying or merging a binding cannot restore access to a
hidden offer.

In `calendar`, run `ws-service consumers agenda` before changing a route.
It lists visible sessions that committed a binding to `calendar:shared/agenda`,
even after that offer was withdrawn. `--json` and `--jsonl` return one row
per binding with the session ID, local name, source and saved routes.
A binding records a dependency, regardless of usage. A malformed peer
manifest produces partial results on stdout and a nonzero exit with a
diagnostic on stderr. Delegates cannot look up their parent's consumers.

### Calling services

The host supplies complete environment factories for each target. The
same alias works in terminal Python, inline Python and app handlers.

```python
from contextlib import closing

from nontainer import PythonConfig
from nontainer.apps import AppsConfig, enable_apps, with_services
from nontainer.commons import Commons

# store, peers, live and trial belong to the host. See the factory
# examples in the apps guide.
view = Commons(store, viewer="planner", sessions=peers)
profile = PythonConfig(isolation="process", environments={"live": live, "test": trial})
with closing(view), store.open(
    "planner", mounts=view.mounts, python=with_services(profile, view)
) as ws:
    view.register(ws)
    runtime = enable_apps(ws, AppsConfig(test_environment="test"))
    # Keep the view open for the workspace and any borrowed runtimes.
```

Check `ws-service help` for call support. Only workspaces configured with
`with_services` provide it. For a one-off request, use the Commons display
name even when a local alias has the same spelling. This creates
no binding or consumer record. Read the offer before writing. Calls use
live resources by default, so writes can persist even without a binding.

```sh
ws-service call agenda GET '/api/events?day=2030-01-02' | jq .
ws-service call agenda POST /api/events --json '{"title":"Lunch"}' --env test
ws-service call agenda POST /api/events --json @event.json --env test
```

GET takes a query string. POST, PUT, PATCH and DELETE also accept JSON
up to 1 MiB, inline or from a workspace file relative to the current
directory. The only alternative to live is the test environment selected
by `enable_apps` and available on the provider profile. Substitute its
configured name for `test`. Nested calls use the same environment and
resource scope as the original request. For example, `ws-curl --env test
-i "$APP_ORIGIN/api/events"` shows the status of a local app request
using that same test scope. Use `-f` with curl to fail on HTTP errors.

`ws-service call` prints JSON on success and exits nonzero on failure,
with the HTTP status on stderr for non-2xx responses. It uses the same visibility checks, committed
routes and dispatch limits as bound calls.

After binding `meetings`, the consumer can call the provider from Python.
Ordinary workspace Python uses live data. App handlers pass their selected
environment through to services.

```python
from host import services

events = services.get("meetings", "/api/events", params={"day": "2030-01-02"})
# Equivalent for a literal date
events = services.get("meetings", "/api/events?day=2030-01-02")
services.post("meetings", "/api/events", {"title": "Lunch"})
```

For a non-2xx response, catch `services.ServiceError` (a `RuntimeError`
subclass) and check its integer `.status`. Only the status crosses the
boundary on HTTP failure. Error bodies, provider prints and traces stay
private. Handle other failures such as timeouts separately.

Use one query form per call. Prefer `params` for variables. An inline query
uses the same decoding as an app URL, with the last nonempty value for
each key. Only the method and exact path select the offered route. Full
URLs and fragments are invalid. Both raw and re-encoded queries are
limited to 8 KiB.

The provider runs its current committed app in a fresh frozen process
workspace. The default uses the same environment factories with a fresh
module profile. Pass `provider=...` to `with_services` to select a separate
process profile with its own factories. Use the provider's resources,
including its database. Never return the caller's private capabilities
from a provider factory. Keep cross-user deployments separate.

A provider can use its own committed bindings. Each top-level service
call shares one deadline (default five seconds), depth limit (four hops)
and total budget (32 calls) with descendants. Saturation fails promptly.
The default pool admits 16 active provider workers across clients. Override
these with `timeout`, `max_depth`, `max_calls` and a shared `slots` semaphore.
Bound synchronous host I/O separately. A failed read leaves the answer
unknown. After a timed-out write, reconcile with the provider before
retrying. Effects already committed by another service survive.

See [app environments](apps.md#execution-environments) for shared tests.

## Browser libraries

Write the following in `shared/charts/dist/index.js`. The owner can use
it immediately in a [configured app](apps.md#browser-libraries). Add a
nonempty `shared/charts/ABOUT.md` to share the contribution with peers.

```js
export const label = n => n + " shifts";
```

A peer runs `ws-lib install charts`. Both apps put this in `app/index.html`.

```html
<p id="summary"></p>
<script src="_libs/imports.js"></script>
<script type="module">
  import { label } from "charts";
  document.querySelector("#summary").textContent = label(3);
</script>
```

The browser package needs no Python files. Add an optional `package.json`
beside `ABOUT.md` to declare a version.

```json
{"name":"charts","type":"module","version":"1.2.0"}
```

The entry point stays `dist/index.js`. No package scripts run and no npm
dependencies are fetched. A mixed contribution has **one** installation,
revision, update notice and consumer relationship. When both manifests
give a version they must agree. Any change in the tree changes its revision.
Use separate listings for independent releases.

Browser-only names can contain hyphens or dots. For a Python or mixed
package choose a Python identifier or install with `--as`. That alias
applies to both languages. Use relative imports within the package and
include extensions for JavaScript. `ws-lib check charts` checks local
metadata and reports a missing description. Verify actual imports with
`ws-vitest` and page behavior with `test_app`.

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
no access to another session's database or service. The [services
roadmap](roadmap/services.md) describes how live calls use bindings.
Publication includes only `app/` by default. Pass explicit paths to
`Store.publish` to bundle required packages and provide the corresponding
import settings to `Publication.open`.

## Passive updates and maintainer notes

Installing a package automatically subscribes the session to passive
updates. Use the registered workspace's `ws.inbox()` when opening turns.
Commons includes consumer lookup. To let these two sessions also exchange
direct messages, the host supplies a separate `send_to` grant.

```python
from nontainer.adapters.tools import Toolset

peers = ["calendar-37", "planner-22"]
view = Commons(store, viewer=session_id, sessions=peers)
with closing(view), store.open(session_id, mounts=view.mounts) as ws:
    view.register(ws)
    tools = Toolset(ws, send_to=peers)
    # Give the agent tools, view.primer and ws.inbox().
```

**Receiving updates.** The workspace inbox checks visible sources for
all installed pins at a turn opening, including
`turn.opening(woken=False)` for a user prompt. A new digest produces an
untrusted event with the old and new revisions, compatibility status and
a short excerpt of `CHANGELOG.md` or the `ABOUT.md` summary. Keep the most
recent change first. Include an example that distinguishes old behavior
from new behavior. Descriptions are part of the digest.

Only the latest visible change is shown. The inbox remembers delivery
across reopenings while that change is current. A failed wake can retry
delivery. Updating a pin, removing it or losing visibility clears its
receipt at the next check. If the same change becomes visible again, it
can be reported again. Missing or invalid lockfiles produce no notices.
A manual copy has no pin. No background polling, automatic updates or
extra turns are involved.

Use a dedicated view for each session. Each opening releases its
previous capture, so finish any borrowers before starting another turn.
Use independent views for concurrent work. With no pins the check reads
no peers. Otherwise it checks authorized provider heads and reuses the
last result while the lockfile and those heads are unchanged. A cold
check or changed head can read the entire pinned contribution. Normal
discovery still captures lazily and can see a newer commit by the time
the agent runs `ws-lib outdated`.

**Finding consumers.** A maintainer in session `calendar-37` can run the
following commands without a messaging grant.

```sh
ws-lib consumers slots
ws-lib consumers slots --json
ws-lib consumers zones --jsonl
```

`slots` selects exactly `calendar-37:shared/slots`. Each lookup checks
current visibility and reads eligible peers’ committed `ws-libs.toml`
files on demand. It does not reuse the discovery snapshot. A delegate
cannot query its parent's consumers. There is no reverse registry.
Missing or malformed lockfiles are skipped. For a completeness check,
use `ws-commons deps --consumers`, which also reports service bindings.
Plain output has one row
per matching pin, for example

```text
planner-22 free_time 81db06aa004c
```

Here `planner-22` is the session ID to address. The consumer installed
the package as `free_time`. Its own shared directories have no bearing
on that ID. A pin records installation and says nothing about actual use.
JSON includes the full revision, stable source and optional version.

**Leaving a note.** The terminal's separate [send grant](sessions.md#leaving-a-note)
lets the maintainer explain a change or a consumer send a reproducer.
The host chooses recipients independently of Commons visibility.

```sh
ws-sessions send planner-22 "The slots fix lets a special opening override a busy period."
```
