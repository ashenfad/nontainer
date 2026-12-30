# API Reference

Every class, method and flag an embedder calls, across `nontainer`,
`nontainer.providers`, `nontainer.adapters.*` and `nontainer.apps`.
Delegation has a page of its own ([sessions.md](sessions.md)), the
seams an implementer writes against are in
[extending.md](extending.md), and why any of this is shaped the way it
is belongs to the [design notes](design.md).

## Where things live

Most of what an embedder wants is importable straight from
`nontainer`. These are the ones that are not, each named by the path
to import it from:

| import path | what it is |
|---|---|
| `nontainer.recipes` | [Optional recipes](recipes.md) for Commons, standalone shared skills, primer composition and Forge |
| `nontainer.EnvironmentRunner` | [Disposable project commands](disposable-commands.md) for an author's edits or a selected revision |
| `nontainer.wsgit.register_wsgit(ws) -> bool` | installs the `ws-git` terminal verb on a workspace; the bool says whether the agent can type it |
| `nontainer.wspytest.register_wspytest(ws)` | installs `ws-pytest` (also wired in by `enable_apps`) |
| `nontainer.wsvitest.register_wsvitest(ws)` | installs `ws-vitest`, the browser-side twin |
| `nontainer.executor.LocalExecutor` | the default executor, in-process ([Executors](api/runtime.md#executors)) |
| `nontainer.executor_dud.DudExecutor` | the executor over a dud backend — a host process or a real microVM ([Executors](api/runtime.md#executors)) |
| `nontainer.ui.materialize_ui(ws, ui)` | turns an agent's `ui = {...}` values into workspace artifacts. A host with files and no workspace calls `materialize_ui(fs, ui, root="/workspace")` |
| `nontainer.executor.flatten_grants(cfg)` | what a `PythonConfig`'s modules flatten to |
| `nontainer.values` | typed values: a strict check, and an encoding decoded only into the declared type ([Conversation and turns](api/conversation.md#nontainervalues--typed-values-across-a-boundary)) |
| `nontainer.remote` | typed calls through a `HostObject` stub: the host half, the sandbox half, and the contract read off a host object's annotations ([`PythonConfig`](api/runtime.md#pythonconfig)) |
| `nontainer.apps.contract.filter_headers(raw)` | the allowlisted request headers a handler may see |
| `nontainer.adapters.render.apps_notes(config)` | the apps section of a terminal tool description |
| `nontainer.turns` | `Turn`, `RunStatus`, the `TurnEvent` classes ([Conversation and turns](api/conversation.md#nontainerturns--the-turn-and-what-it-streams)) |
| `nontainer.conversation` | the stored conversation's index ([Conversation and turns](api/conversation.md#nontainerconversation--the-stored-conversation)) |
| `nontainer.traces` | a stored conversation rendered as files: the neutral run shape, `TraceSource`, `Trace` ([Conversation and turns](api/conversation.md#nontainertraces--a-conversation-rendered-as-files)) |
| `nontainer.sessions` | `Sessions`, `until_settled`, `auntil_settled`, `Settled` ([Delegation](api/delegation.md#delegation-nontainersessions)) |
| `nontainer.inbox` | `Inbox`, `Note`, `render`, `split`, `default_frame`, `MARK`; `InboxStore`, `InboxRow` and the two stores, `MemoryInboxStore` and `KvInboxStore`; `SETTLED_TTL`, `MAX_HOLD` ([Inbox and wake](api/inbox.md)) |
| `nontainer.wake` | `Wake`, the wake policy for what a session does once a turn ends, and its decisions `Idle`, `Message`, `Woken`, `NotYet`, `Spent` ([the wake policy](api/inbox.md#the-wake-policy)) |
| `nontainer.calltable` | `CallTable`, `Call`, `Child`, `CallRows`: the calls a session's tools run and its delegates' runs, `ws-ps`'s table ([the call table](api/adapters.md#the-shared-toolset-nontaineradapterstools), [delegates in it](sessions.md#the-call-table)) |
| `nontainer.answers` | `render_answer`, `lost_answer`, `killed_answer`, `leave_unanswered`, `unanswered_text`: a delegate's answer as its parent reads it, which the call table tells and `Sessions` builds on |
| `nontainer.compaction` | the `Fold` record, `record`, `folds`, `in_force`, and the helpers a loop may fold with |
| `nontainer.conformance` | the harness corpus: `run`, `check`, `applies`, `Harness`; scenarios in `.corpus` and `.harness` ([extending.md](extending.md#a-harness--the-loop-that-drives-a-session)) |
| `nontainer.adapters.agno_db` | `KvgitSessionDb`, `KvgitStoreDb`, `fork_session` — agno session storage over a store |
| `nontainer.adapters.agno_traces` | `AgnoTraces`, the trace source for runs agno stored; needs no agno install |
| `nontainer.store_upgrade` | `upgrade(path, *, remove_old=False) -> DiskUpgrade`, the one-time move of a disk store written by 0.16 or earlier ([Store](api/store.md#nontainerstore--where-sessions-live)) |

## The reference, by part

| page | what it covers |
|---|---|
| [Store](api/store.md) | `nontainer.Store`: opening, forking and deleting sessions, refs, tags, publications, metadata |
| [Workspace](api/workspace.md) | the `workspace(...)` factory, `Workspace` (lifetimes, the two tools, results, files, introspection, extension surface), `Profile` |
| [Versioning](api/versioning.md) | `ws.index`, checkout, fork, take, merge, log, tags, diff |
| [Runtime and executors](api/runtime.md) | `ws.runtime`, executors, `PythonConfig`, skills, presets, providers |
| [Conversation and turns](api/conversation.md) | `nontainer.conversation`, `nontainer.traces`, `nontainer.values`, `nontainer.turns` |
| [Delegation](api/delegation.md) | `nontainer.sessions`: `Sessions`, `until_settled` |
| [Inbox and wake](api/inbox.md) | `nontainer.inbox` (attempts, ids, the shared inbox, leases) and `nontainer.wake` |
| [Adapters](api/adapters.md) | the shared toolset, agno (toolkit, sessions, traces, compaction), MCP |
| [Apps and unit tests](api/apps.md) | `nontainer.apps`, `ws-pytest` and `ws-vitest` |

## Errors (`nontainer`)

Every error class nontainer defines is a `WorkspaceError`, so one
`except` clause holds the package, with one exception: `nontainer.values`'
own are the standard library's kinds (see [Conversation and turns](api/conversation.md#nontainervalues--typed-values-across-a-boundary)),
and arguments that don't fit a constructor (`HostObject`,
`PythonConfig`, `Profile`) raise `TypeError` / `ValueError`.

`WorkspaceError` (base) · `NotSupportedError` (capability missing) ·
`WorkerSetupError` (`PythonConfig.worker_setup` failed on a new worker) ·
`SessionIdError` · `CommitNotFoundError` · `CommitExpiredError` (its
files were removed by `store.expire`) · `BookkeepingLost` ·
`SessionsError` (no such job, or an ask refused) · `JobRunning` (not yet) ·
`TurnInProgress` (a turn is already open on this workspace) ·
`ScopeClosed` (a call started in a turn attempt that was stopped) ·
`CallLost` (`land_call` for a call found lost before it claimed its landing) ·
`BranchExpired` (the job's branch was swept) · `LegacyLayoutError` (a
head written before monkeyfs 0.1.10, which `store.migrate_layout`
converts) · `LegacyDiskStoreError` (a disk store written by 0.16 or
earlier, which `python -m nontainer.store_upgrade` moves) · `HeadMoved` (`ws.land(expect_head=)` found the session
elsewhere) · `LandConflict` (a land's change and the session changed
the same file or cache key differently) · `ChangesTooLarge`
(`store.changes` measured a change past `max_entries` or `max_bytes`) ·
`CacheError` (a cache
write that cannot complete — also a `ValueError`) · `HarvestLost` (a
remote executor lost its guest between a successful exec and the write
harvest, so the call is torn rather than absent — also a
`RuntimeError`).
