# Disposable project commands

An embedder can give a workspace `ws-env run` to try a change, inspect
a committed project or test a handler with fresh data. Each invocation
starts at the target's workspace root and discards the temporary session
when the command finishes. The host chooses which projects and resources
are available.

## Enable a local rehearsal

```python
from nontainer import EnvironmentRunner, Profile, Store
from nontainer.apps import enable_apps

def for_author(ctx):
    if ctx.caller == ctx.target and not ctx.scope.copy_live:
        return Profile()
    return None

runner = EnvironmentRunner(for_author, configure=enable_apps)
with Store(memory=True) as store, store.open("planner") as ws:
    runner.register(ws)
    ws.files.write("tests/test_plan.py", "def test_slots(): assert 1 + 1 == 2")
    result = ws.terminal("ws-env run ws-pytest -q")
    assert result.exit_code == 0, result
    assert runner.run(ws, ["cat", "tests/test_plan.py"]).stdout.startswith("def")
```

Use a live kvgit workspace. Registering the runner adds the terminal
command to this caller alone. Hosts can also call
`runner.run(ws, argv, *, source=None, copy_live=False, stdin="")`
directly without registering the command. It accepts literal string
arguments and returns a `TerminalResult`.

Omitting the source includes the caller's pending edits. Naming a session
explicitly selects its committed head, including when the caller names
itself. For another project, allow its session ID in the profile callback
and provide its root, Python settings and any required mounts. Check the
resolved commit in `ctx.revision` when granting access to a specific
revision. Refuse a request by returning `None`.

```sh
ws-env run ws-pytest -q
ws-env run --from calendar ws-pytest -q
ws-env run --from calendar@abc1234 -- python probe.py
cat probe.py | ws-env run --from calendar python -
ws-env run --copy-live ws-curl -f http://localhost/api/events
ws-env run --copy-live sh -c 'COMMAND && COMMAND'
```

The outer shell owns pipes and redirections. In the fourth example the
caller supplies a script and Calendar supplies its files and imports.
Redirecting the output to a file keeps that file in the caller's workspace.

For several commands sharing the same files and test data, quote them for
`sh -c`. `sh FILE` runs a file from the project, and `sh` alone reads the
commands from stdin. `bash` means the same. The run's own terminal runs
them, unless the host registered a command with that name or the profile's
executor has a real shell.

## Choose the lifetime of test data

| Command in an app with a configured test environment | Data used |
| --- | --- |
| Plain Python, including `from host import call`, or an ordinary `ws-curl` | Live workspace resources |
| `ws-pytest`, `test_app` and `ws-curl --env test` | Persistent test data, until reset |
| `ws-env run python probe.py` | Resources chosen for this disposable invocation |

`ws-env reset test` changes only persistent test data. A host may select
another name with `AppsConfig(test_environment=...)`. The runner selects
its own non-live environment, defaulting to `test`. A named environment
requires a matching entry in the returned profile's
`PythonConfig.environments`. A profile without named environments uses
the supplied grants directly.

Use `ctx.scope.resource` to create a database for each target once per
invocation. For example, a host with a database factory can use the
following pattern.

```python
def test_resources(ctx):
    def create():
        source = databases[ctx.target] if ctx.scope.copy_live else None
        return new_test_database(copy_from=source)

    db = ctx.scope.resource(("db", ctx.target), create, close=lambda db: db.close())
    return {"db": db}
```

Use this factory in the test entry of the target's Python configuration.
For [bound services](commons.md#calling-services), configure
`with_services` with the target's view. Calls share the invocation's
scope and use each provider's own target ID. `--copy-live` requests
initialization from live records. The host decides whether to honor that
request, start empty or refuse the run.

## Boundaries

A scratch workspace contains the source revision's stored state, including
cache and conversation history. Only grant access within an appropriate
trust boundary. The caller's commands and mounts do not transfer implicitly.
The profile's mounts are exposed read-only. A host can add commands in
`configure(trial)`, which runs after the workspace opens. Enable apps there
with their default settings so calls use the already selected resources.

The runner cannot undo writes to external objects. Supply independent
factories and scratch-safe commands. Keep the borrowed resources alive
through the run. Avoid returning a profile that directly exposes live
objects under a test name. In a toolset that forks terminal calls, scripts
naming `ws-env` run [in place](api/adapters.md) when the runner is enabled.
