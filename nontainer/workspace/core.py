"""Workspace: the top-level API. One instance == one session's world.

Design notes (see ``docs/design.md``):

- **Script model.** ``run_python`` is a fresh sandboxed execution per
  call; persistence lives in ``cache`` (data), ``helpers/`` (code, via
  VFS imports), and files (artifacts). No resident interpreter state.
- **Sync core.** termish and kvgit are synchronous (sandtrap is NOT
  the constraint — it has ``aexec()``); async harnesses wrap calls in
  ``asyncio.to_thread`` (both adapters do this: agno's async tools and
  MCP's, which run every tool body on a worker thread). A workspace is
  single-writer and enforces it: mutating calls hold an internal
  ``RLock``, so a harness that threads parallel tool calls onto one
  session serializes safely (each call atomic + committed) instead
  of corrupting staged state. Read-only accessors don't take the
  lock. Open question for v1.x: an ``arun_python`` passing through to
  sandtrap ``aexec`` would let *agent code* use top-level ``await``
  (parallel host-object calls) — but it would still not be
  host-loop-safe end-to-end, since sandboxed file I/O hits sync kvgit
  under monkeyfs; async harnesses off-loop the call regardless.
- **Observations are bounded.** Tool results are truncated to
  ``max_observation`` characters with an explicit ``truncated`` flag —
  agents handle "output was cut" far better than silent loss or a
  blown context window.
- **cwd is not state.** Every call starts at the workspace root, or in
  the directory its ``cwd`` names, and a ``cd`` inside it lasts for
  that call only. Nothing stores a cwd: a commit, a fork, a land and a
  checkout carry files and cache, and a call never starts where
  another left off.
- **Execution is a seam.** How code runs — the python sandbox, the
  shell, worker lifecycle — lives behind :class:`Executor` (see
  protocol.py); the default :class:`LocalExecutor` is the in-process
  sandtrap + termish wiring, and :class:`~nontainer.runtime.Runtime`
  (``ws.runtime``) is the workspace-side half that owns it: the
  executor's lifecycle, the terminal command registry, the shell
  environment, the raw execution calls. The workspace keeps what
  execution must not own: the lock, the commit flow, cwd, the
  cache key rules.
"""

from __future__ import annotations

import posixpath
import threading
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    MutableMapping,
)
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from .. import conversation
from ..cache import Cache
from ..environments import EnvironmentContext, _prepare_python
from ..errors import (
    CommitExpiredError,
    CommitNotFoundError,
    HeadMoved,
    LegacyLayoutError,
    NotSupportedError,
    WorkspaceError,
    commit_expired,
)
from ..host_objects import _made_for
from ..managed_fs import ManagedFS
from ..migrate import legacy_keys
from ..protocol import (
    Capabilities,
    CommitInfo,
    DrainResult,
    MergeOutcome,
    TagInfo,
    WorkspaceDiff,
    WorkspaceProvider,
    frozen_where,
    keep_names,
    not_on_session,
    read_files,
)
from ..store.refs import Ref
from ..views import (
    VIEW_KEY,
    AttachFS,
    ViewFS,
    encode_view,
    normalize_view,
    parse_seed,
    parse_view,
)
from ..virtual_process import nested_command, require_outer
from .config import Mount, Profile, PythonConfig, _Settings, normalize_root
from .facades import WorkspaceFiles, WorkspaceIndex, WorkspaceTags
from .fs import (
    _frozen_fs,
    _frozen_message,
    _FrozenKV,
    _point_over,
    _quiet_isdir,
    _SyncingFS,
)
from .results import PythonResult, TerminalResult

if TYPE_CHECKING:
    from ..agentgit import AgentGit
    from ..inbox import Inbox
    from ..protocol import Executor
    from ..runtime import Runtime
    from ..scratch import ScratchState
    from ..store import Store
    from ..traces import TraceCommit
    from ..turns import Turn, Turns
    from ..wswatch import Watches


def _refuse_agent_tool(info: Mapping[str, Any] | None) -> None:
    """Refuse a framework commit that would pass for one of the agent's.

    ``info["tool"]`` is the one thing that says whose commit this is
    (``agentgit.is_agent_commit``), and the host's durability verb is
    not the agent's. A host commit labelled ``ws-git`` would appear in
    ``ws-git log`` as something the agent wrote, and one labelled
    ``ws-git.<anything>`` would be read as the fiction's own
    bookkeeping and skipped. Both are forgeries, so the name is
    reserved rather than merely discouraged.
    """
    from ..agentgit import TOOL

    tool = (info or {}).get("tool")
    if not isinstance(tool, str):
        return
    if tool == TOOL or tool.startswith(TOOL + "."):
        raise ValueError(
            f"info['tool'] = {tool!r} is reserved: {TOOL!r} and {TOOL + '.*'!r} "
            "name the agent's own commits and its bookkeeping, and a commit "
            "made here is the host's. The agent's commit verb is "
            "ws.index.commit(message)."
        )


def _state_identity(provider: Any, ws: Any = None) -> "Callable[[], str | None] | None":
    """``ExecutionContext.head``: names the commit the fs currently
    equals — the provider head, guarded to None while staging is dirty
    (a dirty view names no committed state, and a reusable-substrate
    executor must never tag a tree with a state it doesn't hold).

    A workspace may name another commit with the same files as
    its head (``Workspace._state_alias``, a pair of that commit and the
    head it stands for), which is then the answer for as long as the
    head is still that one. A forked call sets it once its change has
    landed: the landed commit on the session holds exactly what the
    call's guest holds, so the machine parks under the commit the next
    call starts from.

    Fully lazy and shape-agnostic: ``head``/``dirty`` may be properties
    that RAISE on unversioned providers (AgentFSProvider), and ``head`` is a
    property on KvgitProvider but may be a method elsewhere — every
    access happens inside the closure, any failure means "no identity".
    """
    if not hasattr(type(provider), "head"):
        return None

    def _current() -> str | None:
        try:
            if provider.dirty:
                return None
            head = provider.head
            head = head() if callable(head) else head
            # Nor does one that holds scratch files, which no commit does.
            scratch = getattr(ws, "_scratch", None)
            if scratch is not None and any(
                name.startswith(ws._root.rstrip("/") + "/")
                for name in scratch.files.names()
            ):
                return None
            alias = getattr(ws, "_state_alias", None)
            if alias is not None and alias[1] == head:
                return alias[0]
            return head
        except Exception:
            return None

    return _current


class _Attachment(NamedTuple):
    """One foreign state mounted in a session's tree.

    The ref is kept beside the frozen workspace rather than read back
    off it: a store tag is read through a branch borrowed for the
    purpose, so the snapshot's own ref would name that branch and say
    nothing about what was mounted.
    """

    ref: str
    snapshot: "Workspace"
    trace: int | None = None
    """The runs in the conversation mounted at ``.trace``, or ``None``
    when no trace was asked for."""

    new: int | None = None
    """How many of those runs are new since the ``since`` ref, or
    ``None`` when none was given."""


class _Absorbed(NamedTuple):
    """What a remote executor's harvest did to the session.

    ``refusal`` is the message for the result when part or all of the
    harvest was refused, so the call does not read as a plain success.
    ``landed`` says whether any of the harvest reached provider
    staging, which is what decides whether a refused call still
    commits: a refusal that dropped the whole harvest leaves nothing to
    commit, while one that covers a single directory keeps the writes
    outside it — and those are this call's work, committed under this
    call's tool like any other write it made.
    """

    refusal: str | None = None
    landed: bool = False


def _shown_ref(ref: "Ref") -> str:
    """A ref as a message names it: the store tag, or the session and
    seven characters of the commit, as ws-git prints one."""
    return ref.tag or f"{ref.session}@{ref.commit[:7]}"


def _oldest_first(provider: Any) -> "list[CommitInfo]":
    """A branch's commits, oldest first: empty where the provider keeps
    no history."""
    try:
        return list(provider.history())[::-1]
    except NotSupportedError:
        return []


def _changes(
    provider: Any, commits: "list[CommitInfo]", span: range, root: str
) -> "list[TraceCommit]":
    """The commits at ``span`` in ``commits`` that changed a file, each
    against the commit before it, with paths relative to ``root``. One
    that can't be compared because either has expired is marked so."""
    from ..traces import TraceCommit

    base = root.rstrip("/")

    def rel(path: str) -> str:
        if path.startswith(base + "/"):
            return path[len(base) + 1 :]
        return path

    out = []
    for i in span:
        commit = commits[i]
        before = commits[i - 1].id if i else (commit.parents or (None,))[0]
        expired = False
        try:
            if before is None:  # a root commit: everything in it is added
                added, modified, removed = list(provider.files_at(commit.id)), [], []
            else:
                diff = provider.diff(before, commit.id)
                added, modified, removed = diff.added, diff.modified, diff.removed
        except CommitExpiredError:
            added, modified, removed, expired = [], [], [], True
        if not (added or modified or removed or expired):
            continue
        tool = commit.info.get("tool")
        out.append(
            TraceCommit(
                id=commit.id[:7],
                tool=tool if isinstance(tool, str) else None,
                added=tuple(rel(p) for p in added),
                modified=tuple(rel(p) for p in modified),
                removed=tuple(rel(p) for p in removed),
                expired=expired,
            )
        )
    return out


def _show_root(git: Any, path: str) -> str:
    """A workspace path as the agent types it: relative to the root."""
    root = git._ws.root.rstrip("/")
    return path[len(root) + 1 :] if root and path.startswith(root + "/") else path


class Workspace:
    """A fake little computer: files + shell + python + cache, versioned.

    Construct via :func:`workspace` (typical) or directly from any
    :class:`WorkspaceProvider` (embedding, tests, custom substrates).
    Context manager: ``with workspace(...) as ws: ...`` closes on exit.
    """

    def __init__(
        self,
        provider: WorkspaceProvider,
        *,
        python: PythonConfig | None = None,
        mounts: Mapping[str, Mount] | None = None,
        commands: Mapping[str, Callable[..., Any]] | None = None,
        cache: bool = True,
        autocommit: bool = True,
        max_observation: int = 32_000,
        executor: "Executor | None" = None,
        executor_factory: "Callable[[], Executor] | None" = None,
        root: str = "/workspace",
        ignore: "Iterable[str] | None" = None,
        scratch: "Iterable[str] | None" = None,
    ) -> None:
        self._provider = provider
        # Which Store opened this workspace, when one did. Stamped by
        # Store.open and carried across fork/at_tag, so a store-level
        # verb handed a workspace can tell whether it is one of its
        # own — tagging through a workspace from a different store
        # would write to that store and leave this one empty. None for
        # a workspace built straight from a provider: no store claims
        # it, and none may act on its behalf.
        self._store: "Store | None" = None
        # Whether closing this workspace closes that store too: true only
        # for the workspace() helper's, whose store was built for it
        # alone. Forks carry _store but never this.
        self._owns_store = False
        # This session's shared inbox, opened on first use by inbox().
        self._inbox: "Inbox | None" = None
        self._watches: "Watches | None" = None
        # The store tag a frozen snapshot was opened at, stamped by the
        # store. Such a snapshot is read through a borrowed branch, so
        # its session names no origin: the tag is its identity, and
        # what ``ref`` quotes.
        self._store_tag: str | None = None
        python_config = python or PythonConfig()
        self._cache_enabled = cache
        self._max_observation = max_observation
        self._closed = False
        # The workspace root: where agent-visible files live in the VFS
        # — one absolute path contract shared by every executor (the
        # local sandbox resolves imports from it; a VM guest mounts its
        # workspace AT it, making agent absolute paths identical on
        # both). "/" selects the flat pre-0.2 layout (no VM-rung path
        # parity — a guest can't mount at the fs root).
        self._root = normalize_root(root)
        # What is never work besides the built-ins (outside the root,
        # authoring output): the embedder's .gitignore. Compiled once,
        # so a bad pattern fails construction rather than a later status.
        from ..ignore import Patterns

        self._ignore = Patterns(ignore or ())

        # What is written and never saved, and /tmp, which is always
        # there. Not in the flat layout, where it would sit among the
        # agent's own files. Asked of the provider before anything reads
        # its filesystem.
        self._scratch_patterns = Patterns(scratch or ())
        self._scratch: "ScratchState | None" = None
        keep_scratch = getattr(provider, "keep_scratch", None)
        if callable(keep_scratch):
            self._scratch = keep_scratch(
                patterns=self._scratch_patterns, tmp=self._root != "/"
            )
        elif self._scratch_patterns:
            raise NotSupportedError(
                f"scratch= needs a provider that can keep files out of the store; "
                f"{type(provider).__name__} can't"
            )

        # Single-writer enforcement: mutating public methods hold this
        # lock, so concurrent calls from a threading harness serialize
        # (each atomic + committed) instead of interleaving writes
        # into the provider's staged buffer. Invariants: the lock is
        # taken ONLY in mutating public method bodies — never in
        # exec_python / build_sandbox / _maybe_commit (the
        # extension paths the apps extra drives; extensions take
        # ws.lock themselves when their work mutates) — and read-only
        # accessors don't take it. RLock, not Lock: agent code can
        # call injected
        # host_objects, and a host object that calls back into this
        # workspace's public API must serialize, not deadlock.
        self._lock = threading.RLock()
        # How deep terminal / run_python calls are nested, all on the
        # thread that holds the lock: more than one while a host object
        # or a terminal command calls back into this workspace. Only the
        # outermost call puts the filesystem back at the root; a nested
        # one puts it back where the enclosing call stood. Apart from
        # _calls_running, which counts the holds close() waits out.
        self._call_depth = 0
        from ..turns import Turns

        self._turns = Turns(self)

        # A frozen provider is a snapshot at a tag (provider.at_tag):
        # reads work, nothing commits. A workspace over one refuses its
        # mutating surface up front and hands the executor a read-only
        # filesystem. Read through getattr: `frozen` is a kvgit-side
        # property, and a third-party provider without it is not frozen.
        self._frozen = bool(getattr(provider, "frozen", False))
        self._frozen_at = getattr(provider, "frozen_at", None)
        # What frozen_at names, where the provider says ("tag" when it
        # does not: every frozen read was a tag's before commits).
        self._frozen_kind = getattr(provider, "frozen_kind", "tag")
        # A head written before monkeyfs 0.1.10 keeps its metadata in a
        # table and a cwd under a key nothing reads any more. Writing
        # over it would build new commits on a tree this version only
        # half reads, so a writable open refuses it before anything is
        # written, and names the one-time migration. A
        # frozen open reads it as it always did: monkeyfs still consults
        # the table for a path without a row.
        if not self._frozen:
            found = legacy_keys(provider.kv)
            if found:
                raise LegacyLayoutError(provider.session, found)
        # What the executor's cache and the host-side ``cache`` build
        # on: the provider's kv, or a refusing view of it when frozen.
        self._kv_view: MutableMapping[str, Any] = (
            _FrozenKV(provider.kv, self._frozen_at, self._frozen_kind)
            if self._frozen
            else provider.kv
        )

        # autocommit is meaningless (and forced off) when the
        # provider can't commit.
        # Set while an operation writes on a call's behalf, so nested
        # files.write commits fold into that call's single commit.
        self._defer_commits = False
        self._autocommit = autocommit and provider.caps.versioned and not self._frozen
        # Construction owns the workspace root, but it must never
        # absorb caller-owned staged work into an automatic init
        # baseline. Embedders may deliberately seed provider.fs /
        # provider.kv before wrapping it, so remember rather than reject
        # that state: initialization joins their staged view and remains
        # explicitly theirs to commit or discard.
        was_dirty = provider.caps.staging and provider.dirty

        # -- filesystem: provider fs, optionally wrapped with mounts.
        # Normalized once, here: the resolved mapping is what a fork
        # replays, so parent and fork can't resolve to different
        # directories (see _Settings).
        normalized_mounts = self._normalize_mounts(mounts)
        # The view this session was seeded with, if it was narrowed: a
        # sparse checkout recorded on the branch (see
        # ``nontainer/views.py``), so a delegate reopened later is
        # narrowed exactly as it was. It wraps the PROVIDER's
        # filesystem — which always holds the whole tree, which is what
        # keeps the merge back an ordinary three-way — and sits under
        # the mounts, which are unversioned live views and were never
        # the delegate's to be given.
        self._view = parse_view(provider.kv.get(VIEW_KEY))
        viewed = provider.fs
        self._view_fs: ViewFS | None = None
        if self._view is not None:
            self._view_fs = ViewFS(
                provider.fs,
                self._view,
                extend=self._record_view,
                root=self._root,
                scratch=self._scratch,
            )
            viewed = self._view_fs
        # The attachment layer is always in the chain: the executor is
        # handed ONE filesystem object when it opens, so a tree
        # attached later has to reach it through that same object.
        self._attached: dict[str, _Attachment] = {}
        # Another commit naming this head's files, with the head
        # it stands for (see _state_identity), and the background work
        # close() waits for: forked calls' scratch sessions settling
        # (nontainer.calls).
        self._state_alias: tuple[str, str] | None = None
        self._settling: list[threading.Thread] = []
        # Forked calls running for this workspace, which land on it when
        # they end: close() waits until there are none.
        self._calls_running = 0
        self._calls_idle = threading.Condition()
        # The call table this session's toolset records into, which its
        # ws-ps verb reads (nontainer.calltable), and the id of the call
        # running on this workspace now, which ws-ps won't wait on or
        # kill from inside itself.
        self._call_table: Any = None
        self._call_id: str | None = None
        # A view may supply several mount points. Apply its policy just
        # once and scope installer authority to its own guard in this workspace.
        policies = dict.fromkeys(
            mount._policy
            for mount in normalized_mounts.values()
            if mount._policy is not None
        )
        self._library_roots = tuple(
            posixpath.join(self._root, name)
            for policy in policies
            for name in policy.import_roots
        )
        self._mount_refresh = tuple(
            policy.refresh for policy in policies if policy.refresh is not None
        )
        self._managed_fs: dict[str, ManagedFS] = {}
        for policy in policies:
            if policy.protected:
                viewed = ManagedFS(viewed, self._root, policy.protected)
                for point, mount in normalized_mounts.items():
                    if mount._policy is policy:
                        self._managed_fs[point] = viewed
        composed = self._build_fs(viewed, normalized_mounts)
        fresh = not _quiet_isdir(viewed, self._root)
        self._fs = AttachFS(composed, self._root)
        # A ws-git verb's mid-call harvest can fail after the guest
        # baseline advanced (provider refused part of the harvest):
        # the handler stashes the message here and terminal() unwinds
        # the partial staging like a torn call instead of
        # committing it. Transient per-call state, never replayed.
        self._pending_sync_error: str | None = None
        # Host-side writes move provider state behind a remote
        # executor's back; the public ``fs`` hands out a wrapper that
        # flags the runtime, and the next execution syncs (see
        # _SyncingFS). A frozen workspace hands out the same read-only
        # filesystem the executor gets instead: ``files.fs`` is the
        # escape hatch around the workspace's POLICY gates — the view
        # rule, the commit flow — and frozenness is not one of them.
        # A write through it could never be committed, so it is refused
        # where it happens rather than landing in a staged buffer that
        # dies with the handle.
        self._public_fs = (
            _frozen_fs(self._fs, self._frozen_at, self._frozen_kind)
            if self._frozen
            else _SyncingFS(self._fs, self._mark_executor_stale)
        )

        # -- execution: bound behind the Executor seam (protocol.py),
        # and owned by the Runtime this workspace builds below.
        #
        # Two injection shapes, because an executor is stateful and
        # bound to ONE session (it may own a subprocess / guest VM), so
        # a single instance can't be shared across forks:
        # - ``executor`` — a ready instance for THIS workspace only;
        #   forks fall back to the factory (or the default).
        # - ``executor_factory`` — a zero-arg builder used for this
        #   workspace when no instance is given, AND carried into
        #   ``fork()`` so a whole session lineage runs on the same
        #   executor kind (what studio's "fork = new universe" needs on
        #   a dud backend). A fresh executor per session, no sharing.
        # Resolved here rather than in the Runtime because the factory
        # is what a fork replays, and _Settings is the workspace's.
        self._executor_factory = executor_factory
        if executor is None and executor_factory is not None:
            executor = executor_factory()
        # Before the init baseline, so a refused open commits nothing.
        self._refuse_object_mounts(normalized_mounts, executor)

        # -- what a fork replays. Captured from the NORMALIZED values,
        # not the raw arguments, so a fork starts from the state this
        # workspace resolved to: ``root`` collapsed by segment, mount
        # points validated and their sources resolved. Mutable-after-
        # construction settings are deliberately NOT here (see
        # :class:`_Settings`); fork() reads those live.
        self._settings = _Settings(
            python=python_config,
            mounts=normalized_mounts,
            cache=self._cache_enabled,
            max_observation=self._max_observation,
            executor_factory=self._executor_factory,
            root=self._root,
            ignore=self._ignore.source,
            scratch=self._scratch_patterns.source,
        )

        # -- versioned initialization baseline: the root belongs to
        # workspace state, not to the first tool call. They must exist
        # before the executor opens (a remote executor materializes its
        # guest tree from them), and a fresh versioned workspace commits
        # them under {"tool": "init"} regardless of autocommit mode.
        # Reopening is read-only: the guards leave the provider clean,
        # so no second init commit is made.
        # Judged under the mounts: one below the root shows the root as
        # a directory on its way, which the session's own tree may not
        # hold, and a reader without that mount would then make it.
        initialized = False
        if self._root != "/" and fresh:
            self._fs.makedirs(self._root, exist_ok=True)
            initialized = True
        # A provider without keep_scratch() has /tmp made as the root is. One
        # that commits nothing may have it made in an older session too.
        if (
            self._scratch is None
            and self._root != "/"
            and (initialized or not provider.caps.versioned)
            and not self._frozen
            and not _quiet_isdir(self._fs, "/tmp")
        ):
            self._fs.makedirs("/tmp", exist_ok=True)

        # -- between calls the filesystem stands at the root, where every
        # call starts unless it names its own directory (terminal(cwd=)).
        # The cwd lives in memory: nothing about it is stored.
        try:
            self._fs.chdir(self._root)
        except Exception:
            pass  # a frozen tree without the root starts at "/"
        # A frozen workspace commits nothing, init baseline included: the
        # tagged commit already holds a root, and a snapshot that wrote
        # a commit of its own would not be one.
        if provider.caps.versioned and initialized and not was_dirty:
            if not self._frozen:
                self._commit_root(provider)

        # The namespaces: plain views onto this workspace (they hold
        # it and no state), built before the runtime so every path
        # below can reach ws.files.
        self._files = WorkspaceFiles(self)
        self._index = WorkspaceIndex(self)
        self._tags_ns = WorkspaceTags(self)

        # The runtime LAST: building it opens the executor, which may
        # fork a persistent isolation worker (see LocalExecutor.open),
        # and doing it after everything else means no later __init__
        # failure can orphan one (PR #10 review). If the open itself
        # fails, the valid init baseline stays committed: the root is
        # provider state, independent of executor health.
        from ..runtime import Runtime

        # Host objects a factory makes are made here, for this world:
        # last but the runtime, which opens the executor that takes
        # them. _settings keeps the factories, which a fork calls again.
        self._environment_context = None
        self._environment_scopes = self._owned_scopes = None
        try:
            python_config = _prepare_python(self, python_config)
            self._runtime = Runtime(
                self,
                executor=executor,
                python=_made_for(python_config, self),
                commands=commands,
                max_observation=max_observation,
            )
        except BaseException:
            if self._owned_scopes is not None:
                self._owned_scopes.close()
            raise

    # ------------------------------------------------------------------
    # construction helpers
    # ------------------------------------------------------------------

    def _commit_root(self, provider: WorkspaceProvider) -> None:
        """Publish only the synthetic baseline, or adopt a peer's root."""
        guard = getattr(provider, "commit_if_head", None)
        refresh = getattr(provider, "refresh", None)
        if not (provider.caps.staging and callable(guard) and callable(refresh)):
            provider.commit(info={"tool": "init"})
            return
        try:
            guard(provider.head, {"tool": "init"})
        except HeadMoved as exc:
            if exc.head is None:
                raise
            # Only the root was staged on this previously clean handle.
            # Never merge it over work already started by another opener.
            provider.discard()
            refresh()
            if (
                parse_view(provider.kv.get(VIEW_KEY)) != self._view
                or legacy_keys(provider.kv)
                or not _quiet_isdir(provider.fs, self._root)
            ):
                raise

    @staticmethod
    def _normalize_mounts(mounts: Mapping[str, Mount] | None) -> dict[str, Mount]:
        """Validate the mount points and resolve each source to an
        absolute path, ONCE. The resolved mapping is what ``fork()``
        replays: re-resolving there would let a relative source (or a
        symlink retargeted in between) hand the fork a different
        directory than the parent holds, which is exactly what the
        live-view contract in :class:`Mount` promises cannot happen."""
        out: dict[str, Mount] = {}
        for point, mount in (mounts or {}).items():
            if point == "/" or not point.startswith("/"):
                raise ValueError(
                    f"Mount points must be absolute and not '/': {point!r}"
                )
            if mount.fs is not None:
                out[point] = mount
                continue
            real = Path(mount.path).expanduser().resolve()
            if not real.is_dir():
                raise ValueError(f"Mount source is not a directory: {real}")
            out[point] = Mount(real, readonly=mount.readonly)
        return out

    @staticmethod
    def _refuse_object_mounts(mounts: Mapping[str, Mount], executor: Any) -> None:
        """Refuse a filesystem-object mount on an executor that copies
        the workspace tree into a machine of its own (``copies_tree``):
        the copy would read all of what the object holds, which is what
        mounting it lazily was for, and nothing in the machine could
        reach the object afterwards."""
        if not getattr(executor, "copies_tree", False):
            return
        points = sorted(p for p, m in mounts.items() if m.fs is not None)
        if points:
            raise ValueError(
                f"{type(executor).__name__} copies the workspace tree into a "
                f"machine of its own, so it can't mount a filesystem object "
                f"(at {points}). Mount a directory there, or run on an "
                "executor that reads the workspace filesystem."
            )

    @staticmethod
    def _build_fs(
        base: Any,
        mounts: Mapping[str, Mount],
    ) -> Any:
        """Compose the mounted views over ``base``. Takes mounts already
        through :meth:`_normalize_mounts` — paths here are absolute and
        checked."""
        if not mounts:
            return base
        from monkeyfs import IsolatedFS, MountFS, ReadOnlyFS

        mounted: dict[str, Any] = {}
        for point, mount in mounts.items():
            sub: Any = mount.fs if mount.fs is not None else IsolatedFS(str(mount.path))
            if mount.readonly:
                sub = ReadOnlyFS(sub)
            mounted[point] = sub
        return MountFS(base, mounted)

    # ------------------------------------------------------------------
    # identity
    # ------------------------------------------------------------------

    @property
    def session(self) -> str:
        return self._provider.session

    @property
    def generation(self) -> str:
        """Opaque session lifetime token for guarded cleanup, stable across commits."""
        token = getattr(self._provider, "generation", None)
        if self.frozen or not isinstance(token, str) or not token:
            raise NotSupportedError("This workspace has no live session generation")
        return token

    @property
    def environment_context(self) -> EnvironmentContext | None:
        """The host resource selection this worker opened with, if any."""
        return self._environment_context

    @property
    def root(self) -> str:
        """The workspace root: the absolute VFS path agent-visible
        files live under (default ``/workspace``) — one path contract
        across executors. Extensions derive their trees from it
        (``<root>/app``, ``<root>/skills``); ``"/"`` is the flat
        legacy layout."""
        return self._root

    @property
    def caps(self) -> Capabilities:
        """What the provider under this session can do — versioning,
        staging, cheap forks, merge, tags, the index. Execution
        capabilities are the runtime's (``ws.runtime.supports_commands``,
        ``ws.runtime.supports_ws_verbs``, ``ws.runtime.cache_enabled``):
        they belong to the executor, not the substrate."""
        return self._provider.caps

    @property
    def store(self) -> "Store | None":
        """The :class:`~nontainer.store.Store` this session was opened
        from, or None.

        What a caller does with it is store-level work on this
        session's neighbours: open a sibling session, resolve a ref to
        a frozen workspace, list or delete branches, read store-scoped
        tags. None means the workspace was built straight from a
        provider — no store claims it, so none of those verbs are
        available and a caller that needs one has to say which store
        it means.
        """
        return self._store

    @property
    def call_id(self) -> str | None:
        """ID of the call executing here, including on scratch, if any."""
        return self._call_id

    @property
    def call_table(self) -> Any:
        """The call table attached to this workspace
        (:meth:`CallTable.attach <nontainer.calltable.CallTable.attach>`),
        which its ``ws-ps`` verb reads and a toolset records its calls in;
        ``None`` until one is."""
        return self._call_table

    def inbox(self) -> "Inbox":
        """This session's shared inbox (``store.inbox(session)``): one
        object per workspace, opened on first use, so every caller in
        this process delivers under the same attempt.

        Its ``frame`` and ``on_delivered`` are attributes to set on it.
        A workspace no store opened has none to share, and raises
        :class:`~nontainer.NotSupportedError`; so does a store whose
        backend keeps no shared inbox, and so does a frozen snapshot,
        which is no live session: one at a store tag reads through a
        borrowed branch whose name is not its own, so its ``session``
        would name some other session's inbox.
        """
        if self._inbox is None:
            if self._frozen:
                raise NotSupportedError(
                    f"This workspace is a frozen snapshot at {self._frozen_kind} "
                    f"{self._frozen_at!r}, not a live session, so it has no "
                    "inbox. Open the session itself, or name it: "
                    "store.inbox(session)."
                )
            if self._store is None:
                raise NotSupportedError(
                    "This workspace was built straight from a provider, so no "
                    "store holds a shared inbox for it. Open it from a Store, "
                    "or use an in-memory Inbox()."
                )
            if self._store._store_provider is not None:
                inbox = self._store._provider_inbox(self.session, self.generation)
            else:
                inbox = self._store.inbox(self.session, root=self.root)
            if self._mount_refresh:

                def refresh() -> None:
                    for callback in self._mount_refresh:
                        callback(self)

                inbox._refresh_mounts = refresh
            self._inbox = inbox
        return self._inbox

    @property
    def provider(self) -> WorkspaceProvider:
        """The substrate under this session.

        For callers that know which provider they have and want
        something only it offers — kvgit's ``kv`` mapping, a refresh
        after another handle committed. The workspace's own verbs are
        the portable surface: anything expressible through them works
        on every substrate, and this does not.
        """
        return self._provider

    @property
    def files(self) -> WorkspaceFiles:
        """The file surface — see :class:`WorkspaceFiles`."""
        return self._files

    @property
    def index(self) -> WorkspaceIndex:
        """The agent's own git — see :class:`WorkspaceIndex`."""
        return self._index

    @property
    def tags(self) -> WorkspaceTags:
        """This session's tags — see :class:`WorkspaceTags`.
        Store-scoped names live on ``store.tags``."""
        return self._tags_ns

    @property
    def autocommit(self) -> bool:
        """Whether each successful mutating tool call commits. Settable:
        flip to False for turn-granularity commit policies (the agex
        model — one commit per agent turn), where the embedder or an
        adapter hook calls :meth:`commit` at turn boundaries.
        Tradeoff: kvgit's staged buffer is in-memory, so deferring
        commits means a crash can lose the current turn's work."""
        return self._autocommit

    @autocommit.setter
    def autocommit(self, value: bool) -> None:
        self._autocommit = (
            bool(value) and self._provider.caps.versioned and not self._frozen
        )

    @property
    def head(self) -> str | None:
        """Id of the current (latest) commit — pins the state a
        read-only call observed, since reads never move it. ``None``
        for unversioned providers. Caveat: staged-but-uncommitted
        changes (turn mode, manual ``ws.files.fs`` writes) are NOT in the
        head — check :attr:`uncommitted`; the pin is exact iff clean."""
        if not self._provider.caps.versioned:
            return None
        return self._provider.head

    @property
    def ref(self) -> "Ref":
        """This session at its current commit, as a :class:`~nontainer.Ref`.

        A commit id alone says what the state is but not where it came
        from; a session id alone names a moving head. The ref is the
        pair, and it is what a snapshot, a publication or a
        cross-session read quotes. Exact iff clean — staged changes are
        in no commit, so check :attr:`uncommitted` first.

        A snapshot of a STORE TAG quotes the tag (``ref.tag``): the
        commit belongs to no session, and the branch the store read it
        through is a borrowed one, not where it came from. The ref
        resolves for as long as the tag exists, which is as long as the
        tag holds the commit."""
        from ..store import Ref

        head = self.head
        if head is None:
            raise NotSupportedError(
                f"Session {self.session!r} has no ref: its provider is not "
                "versioned, so there is no commit to name."
            )
        if self._store_tag is not None:
            return Ref.at_tag(self._store_tag, head)
        return Ref(session=self.session, commit=head)

    @property
    def uncommitted(self) -> bool:
        """The store's buffer holds writes no commit has taken yet
        (always False without ``caps.staging``).

        The FRAMEWORK's question, and only it: whether ``ws.commit()``
        would land anything. It says nothing about what the agent has
        in flight — autocommit keeps this False while an agent
        composes, because every tool call commits. "Does the agent
        have uncommitted work" is ``ws.index.status()``, which
        measures against the agent's own last commit.

        Always False on a frozen workspace, which commits nothing.
        """
        if self._frozen:
            return False
        return self._provider.dirty

    @property
    def frozen(self) -> bool:
        """This workspace is a snapshot at a tag (see ``ws.tags.at``).

        Reads work; nothing can be written or committed.
        ``autocommit`` is forced off, the write tools refuse, and
        the executor sees a read-only filesystem — so a shell redirect
        or ``open(..., "w")`` from agent code fails where it happens
        instead of staging a change that could never land."""
        return self._frozen

    @property
    def runtime(self) -> "Runtime":
        """How code runs against this workspace: the bound executor,
        the terminal command registry, the shell environment, the raw
        execution calls. See :class:`~nontainer.runtime.Runtime`."""
        return self._runtime

    @property
    def lock(self) -> threading.RLock:
        """EXTENSION SURFACE: the workspace's single-writer lock.
        Mutating public methods hold it; hold it yourself for
        host-side or extension work that mutates the workspace
        (``ws.files.fs`` writes, ``ws.cache`` mutation, multi-step
        read-modify-write) and must serialize with tool calls. It is
        an ``RLock``, so taking it around a block that calls locked
        public methods is safe."""
        return self._lock

    @property
    def turns(self) -> Turns:
        """The workspace's turns: :meth:`~nontainer.turns.Turns.begin`
        for a harness whose turn starts and ends in different callbacks,
        and ``current``, the turn open now. See :mod:`nontainer.turns`."""
        return self._turns

    def turn(
        self,
        run_id: str | None = None,
        *,
        resume: bool = False,
        inbox: Inbox | None = None,
        harness: str | None = None,
    ) -> Turn:
        """Open a turn, for ``with`` or ``async with``: the span in which
        one run of a harness's loop drives this session. Ending it stores
        the run, settles ``inbox`` and lands one commit stamped with how
        the run ended. ``turn.deliver`` hands the model the notes queued
        in ``inbox`` on each tool result. One at a time: another refuses with
        :class:`~nontainer.TurnInProgress`. See :class:`~nontainer.turns.
        Turn`."""
        return self._turns.begin(run_id, resume=resume, inbox=inbox, harness=harness)

    # ------------------------------------------------------------------
    # the two tools
    # ------------------------------------------------------------------

    def terminal(self, command: str, *, cwd: str | None = None) -> TerminalResult:
        """Execute a shell script (pipes, redirects, ``;``) against the
        workspace filesystem. Never raises for command failure — check
        ``exit_code`` / truthiness.

        ``cwd`` is where the call starts, absolute or relative to the
        workspace root (``None``: the root). A ``cd`` in the script lasts
        for the call only, and ``result.cwd`` says where the call ended.
        A ``cwd`` that is not a directory fails the call without running
        it."""
        with self._lock:
            # Inside the lock: close() also holds it, so a call that
            # wins the lock either sees the workspace open for its
            # whole execution or raises cleanly — no TOCTOU (PR #7).
            self._check_open()
            was_dirty = self._provider.dirty
            try:
                back = self._enter_cwd(cwd)
            except NotADirectoryError as e:
                return TerminalResult(stdout="", exit_code=1, stderr=str(e))
            except PermissionError as e:
                return TerminalResult(
                    stdout="", exit_code=1, stderr=self._refused_frozen(e)
                )
            previous_command = getattr(self, "_terminal_command", None)
            self._terminal_command = command
            try:
                result = self._runtime.exec_shell(command)
            except PermissionError as e:
                return TerminalResult(
                    stdout="", exit_code=1, stderr=self._refused_frozen(e)
                )
            finally:
                self._terminal_command = previous_command
                ended = self._leave_cwd(back)
            # An executor whose shell keeps its own cwd (a guest's real
            # cd) says where the call ended; the filesystem says it for
            # one that moves this one.
            result = replace(result, cwd=result.cwd or ended)
            absorbed = self._absorb_or_unwind(was_dirty)
            torn = absorbed.refusal
            pending = self._pending_sync_error
            self._pending_sync_error = None
            if pending is not None:
                # A ws-git verb's pre-verb harvest failed after the
                # guest baseline advanced, so staging may hold partial
                # writes the post-call harvest can no longer see. Same
                # contract as a torn call: entry-clean staging holds
                # only this call's effects, so discard restores exact
                # pre-call state; entry-dirty staging holds earlier
                # work that is not ours to drop — leave it, and say so.
                if not was_dirty:
                    try:
                        self._provider.discard()
                        pending += "; this call's staged changes were rolled back"
                    except Exception:
                        pass
                else:
                    pending += (
                        "; WARNING: this call's staged changes may remain "
                        "and would ride the next commit"
                    )
                torn = pending if torn is None else f"{pending}\n{torn}"
            if torn is not None:
                # A refusal is an errored RESULT, not an early exit.
                # Whatever the harvest did land is this call's work and
                # commits under this call's tool, exactly as it would
                # on a call that errored on its own: returning first
                # left an autocommit workspace dirty, so the result
                # reported no commit while the writes sat waiting to
                # ride a later call's — under that call's name.
                cp = self._maybe_commit("terminal") if absorbed.landed else None
                stderr = f"{result.stderr}\n{torn}" if result.stderr else torn
                return replace(
                    result,
                    exit_code=result.exit_code or 1,
                    stderr=stderr,
                    commit=cp,
                )
            cp = self._maybe_commit("terminal")
        return replace(result, commit=cp) if cp else result

    def run_python(
        self,
        code: str,
        *,
        inputs: Mapping[str, Any] | None = None,
        keep: Collection[str] | None = None,
        cwd: str | None = None,
    ) -> PythonResult:
        """Execute Python in the sandbox against the workspace.

        Namespace in, namespace out: ``inputs`` are bound as top-level
        names for this call and must be picklable data (the per-call
        counterpart to construction-time ``host_objects``, which are
        live resources — see ``PythonConfig``); ``result.namespace``
        carries the bindings left behind. Also in scope: whitelisted
        ``modules``, ``cache`` (the *versioned* persistent dict —
        unlike the namespace, cache contents are captured by
        commits), stdlib ``open()`` etc. routed to the workspace
        fs, and imports from ``helpers/`` on the fs. Never raises for
        sandboxed-code failure — check ``error`` / truthiness.

        ``keep`` names the bindings ``result.namespace`` carries
        (``None``: every one). Under process isolation the rest stay in
        the worker, unpickled, so a caller that reads only ``ui`` pays
        nothing for the code's scratch values. ``ui`` is materialized
        either way: its artifacts are part of what the call did, not of
        what the caller reads. The code starts with an empty one, so
        ``ui["name"] = value`` works as assigning the whole dict does;
        left empty, it isn't in the result.

        ``cwd`` is where the call starts, as for :meth:`terminal`: an
        ``os.chdir`` in the code lasts for the call only.
        """
        names = keep_names(keep)
        config = self._runtime.python_config
        given = {*(inputs or ()), *config.host_objects}
        given |= {klass.__name__ for klass in config.classes}
        if "ui" not in given:
            inputs = {**(inputs or {}), "ui": {}}

        def narrowed(result: PythonResult) -> PythonResult:
            # ui is asked for whatever keep says, to be materialized;
            # what the caller gets back is what it named, on every path
            # by type, since the code may have made ui anything, a
            # DataFrame included, which has no plain ==
            ui = result.namespace.get("ui")
            if "ui" not in given and type(ui) is dict and not ui:
                result = replace(
                    result,
                    namespace={k: v for k, v in result.namespace.items() if k != "ui"},
                )
            if names is None or "ui" in names:
                return result
            return replace(
                result,
                namespace={k: v for k, v in result.namespace.items() if k in names},
            )

        with self._lock:
            self._check_open()
            was_dirty = self._provider.dirty
            try:
                back = self._enter_cwd(cwd)
            except NotADirectoryError as e:
                return PythonResult(stdout="", error=str(e))
            except PermissionError as e:
                return PythonResult(stdout="", error=self._refused_frozen(e))
            try:
                result = self._runtime.exec_python(
                    code,
                    inputs=inputs,
                    keep=None if names is None else names | {"ui"},
                )
            except PermissionError as e:
                return PythonResult(stdout="", error=self._refused_frozen(e))
            finally:
                ended = self._leave_cwd(back)
            # An executor whose shell keeps its own cwd (a guest's real
            # cd) says where the call ended; the filesystem says it for
            # one that moves this one.
            result = replace(result, cwd=result.cwd or ended)
            absorbed = self._absorb_or_unwind(was_dirty)
            torn = absorbed.refusal
            if torn is not None:
                # The writes the harvest accepted belong to this call
                # and commit under its tool — see :meth:`terminal`.
                cp = self._maybe_commit("run_python") if absorbed.landed else None
                error = f"{result.error}\n\n{torn}" if result.error else torn
                return narrowed(replace(result, error=error, commit=cp))
            result = self._materialize_ui(result)
            cp = self._maybe_commit("run_python")
        result = narrowed(result)
        return replace(result, commit=cp) if cp else result

    def _materialize_ui(self, result: PythonResult) -> PythonResult:
        """Turn live ``ui`` values into files, and the bindings into
        :class:`~nontainer.artifacts.ArtifactPath`.

        Here rather than in an adapter because it is not a presentation
        choice: on a VM rung the object cannot leave the guest, so it
        is *already* serialized during execution. Leaving the
        in-process case to whoever happened to be rendering meant a
        chart became a file on one executor and stayed a live object on
        the other — and on the second, only if you used one particular
        adapter. Same code, different outcome, for no reason a caller
        could see.

        Runs before the commit so the artifacts belong to the call
        that produced them, and after the unwind check so a torn call
        writes nothing.

        Idempotent by construction: an ``ArtifactPath`` is a path
        string, and the renderer's reference tier resolves an existing
        workspace path to itself. So a value the guest already
        materialized passes through unchanged rather than being
        written twice — which is also what makes a *re*-run of the same
        code re-claim its artifact instead of going unnoticed.
        """
        ui = result.namespace.get("ui")
        if not isinstance(ui, dict) or not ui:
            return result
        # A guest that materialized during execution left CLAIMS, since
        # it cannot know this namespace: the paths coincide on a VM rung
        # only because the workspace is mounted at the host root, and
        # diverge on a subprocess rung. Resolved here rather than in the
        # executor because only here is the harvest already absorbed,
        # so a claim can be checked against a filesystem that has the
        # file — `ui` is agent-authored, and an ordinary dict wearing
        # the tag must not become an ArtifactPath on one rung only.
        # Why a value failed travels on a binding of its own and is
        # already on the result; nothing here reads a diagnosis out of
        # an agent's value.
        claimed = {}
        for key, value in ui.items():
            path = self._claimed(value)
            if path is not None:
                claimed[key] = path
        if claimed:
            ui = {**ui, **claimed}
            result = replace(result, namespace={**result.namespace, "ui": ui})
        # ONLY the values that cannot cross as data. Materializing the
        # rest would replace an agent's plain string or dict with a
        # path, which is a far larger change to `ui` than swapping a
        # live object nobody could have used anyway. Adapters still
        # render everything for display; that is a different question
        # from what the binding holds.
        from ..artifacts import is_rich

        rich = {k: v for k, v in ui.items() if is_rich(v)}
        if not rich:
            return result
        from ..ui import materialize_ui

        claims: dict[Any, Any] = {}
        problems: list[str] = []
        try:
            # Artifact writes go through the public files.write, which
            # commits for itself. Suppressed: they are part of THIS
            # call and ride its commit.
            with self._one_commit():
                _, problems = materialize_ui(self, rich, claims=claims)
        except Exception:  # noqa: BLE001 - rendering agent data is never fatal
            return result
        if not claims and not problems:
            return result
        return replace(
            result,
            namespace={**result.namespace, "ui": {**ui, **claims}},
            ui_problems=(*result.ui_problems, *problems),
        )

    # -- async host facades ---------------------------------------------
    #
    # These exist for event-loop embedders (FastAPI, etc.): they run the
    # SYNC execution in a thread so the caller's loop stays responsive.
    # They change nothing about the sandbox — agent code is still sync;
    # this is purely how the HOST invokes it. (sandtrap has an async
    # aexec, but it only yields at the agent code's await points, so it
    # would still block the loop on the common CPU-bound handler —
    # threading is the robust choice and keeps the agent surface uniform.)
    #
    # A workspace is single-writer, same as the sync API — but the
    # workspace enforces it: threading makes accidental concurrency
    # easy to reach, and these facades go through the locked public
    # methods, so concurrent awaits serialize safely (at the cost of a
    # blocked executor thread each while they wait).

    async def aterminal(
        self, command: str, *, cwd: str | None = None
    ) -> TerminalResult:
        """Async facade over :meth:`terminal` — runs it in a thread so an
        event-loop host doesn't block. Same result, same semantics."""
        import asyncio
        from functools import partial

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, partial(self.terminal, command, cwd=cwd)
        )

    async def arun_python(
        self,
        code: str,
        *,
        inputs: Mapping[str, Any] | None = None,
        keep: Collection[str] | None = None,
        cwd: str | None = None,
    ) -> PythonResult:
        """Async facade over :meth:`run_python` — see :meth:`aterminal`."""
        import asyncio
        from functools import partial

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, partial(self.run_python, code, inputs=inputs, keep=keep, cwd=cwd)
        )

    # ------------------------------------------------------------------
    # direct (host-side) access
    # ------------------------------------------------------------------

    def _mark_executor_stale(self) -> None:
        """Provider state moved without the executor seeing it; the
        next execution must refresh the guest first. Every workspace
        path that writes behind the executor's back goes through here
        (see :meth:`Runtime.mark_stale`)."""
        self._runtime.mark_stale()

    @property
    def cache(self) -> MutableMapping[str, Any]:
        """The agent's persistent dict, host-side view. Key rules: str
        keys, no ``__`` prefix, no ``/``. Writes bypass the workspace's
        single-writer lock (they hit the same staged buffer) — a host
        thread mutating it while agent calls run holds :attr:`lock`."""
        if not self._cache_enabled:
            raise NotSupportedError(
                "cache is disabled for this workspace (cache=False)"
            )
        # Frozen: the same refusing view the executor got, so a host
        # write raises ``PermissionError`` here exactly as an agent's
        # ``cache['x'] = 1`` does inside the sandbox.
        return Cache(self._kv_view)

    # ------------------------------------------------------------------
    # versioning (gated by caps; see protocol.py)
    # ------------------------------------------------------------------

    def commit(
        self,
        info: dict[str, Any] | None = None,
        *,
        expect_head: str | Ref | None = None,
    ) -> str:
        """Commit everything uncommitted — files and cache — as one
        atomic commit; returns its id.

        Everything, always — this is the framework's durability verb,
        and the code around a workspace (a turn hook, a session db, a
        skill installer) can only rely on it if its scope never depends
        on what the agent happens to have staged. It is also invisible
        to the agent's own git: ``ws.index`` measures against the
        agent's last commit, so a commit made here leaves the staged
        set staged, the work in progress modified, and ``ws-git status``
        reading exactly as it did before.

        ``ws.index.commit()`` is the agent's verb: the staged set, and
        a commit in the agent's own graph.

        ``info`` is caller metadata recorded on the commit and must be
        JSON-serializable. It may not claim one of the agent's own
        ``tool`` names (see :func:`_refuse_agent_tool`).
        """
        _refuse_agent_tool(info)
        with self._lock:
            self._check_open()
            self._check_writable("commit")
            require_outer(self, "Committing")
            if expect_head is None:
                return self._provider.commit(info)
            guard = getattr(self._provider, "commit_if_head", None)
            if not (self.caps.versioned and self.caps.staging and callable(guard)):
                raise NotSupportedError(
                    f"{type(self._provider).__name__} does not support guarded commits"
                )
            if isinstance(expect_head, Ref):
                if expect_head.session != self.session or expect_head.path is not None:
                    raise ValueError(
                        "expect_head must name this session's whole revision"
                    )
                expect_head = expect_head.commit
            if not isinstance(expect_head, str) or not expect_head:
                raise ValueError("expect_head must be a commit ID or a session Ref")
            return guard(self._expand_commit(expect_head), info)

    def refresh(self) -> str:
        """Follow this session's current head, returning its commit ID.

        Refuse pending writes even when the branch hasn't moved. To abandon
        them deliberately, call discard() first. No commit is made.
        """
        with self._lock:
            self._check_open()
            self._check_writable("refresh")
            require_outer(self, "Refreshing the workspace")
            refresh = getattr(self._provider, "refresh", None)
            if not self.caps.versioned or not callable(refresh):
                raise NotSupportedError(
                    f"{type(self._provider).__name__} does not support refresh"
                )
            if self.uncommitted:
                raise WorkspaceError(
                    "Cannot refresh with uncommitted changes. Commit or discard them first."
                )
            before = self._provider.head
            refresh()
            head = self._provider.head
            if head != before:
                self._mark_executor_stale()
            # A second handle may have added paths to a sparse fork. Keep
            # the existing wrapper bound to the runtime and mounts.
            if self._view_fs is not None:
                paths = parse_view(self._provider.kv.get(VIEW_KEY))
                if paths is not None:
                    self._view_fs.reset(paths)
                    self._view = paths
            return head

    def checkout(self, commit: str) -> str:
        """Make this session what it was at one of its own commits;
        returns the id of the commit that lands.

        The whole session, not the files alone: files, cache, the
        ws-git blob and anything else stored here become what they
        were at that commit, and uncommitted writes are replaced by
        them (``ws.discard()`` is the explicit spelling for a caller
        who wants only that). Within this session only — a session IS
        a branch, so switching to another one is ``ws.fork(name)`` or
        ``store.open(name)``, never a checkout, and a name that is not
        a commit here is refused rather than guessed at. The restored
        conversation stays this session's: a fork's history begins with
        its parent's commits, and restoring one rebinds the
        conversation to this session in the same commit, as the fork
        did.

        It APPENDS. The restored state is written and committed, so
        the returned id is a NEW commit and everything committed since
        the target is still in ``ws.log()`` — an undo is redo-able, by
        checking out the commit the checkout stepped off, which is
        still one entry back in the log — and nothing a tag or a fork
        was made to protect is at risk. Nothing but store-level admin
        (``Store.delete``) ever moves a head backward.

        The agent's git rewinds with the tree, because its head and
        graph live in a key the checkout restores like any other:
        after a checkout to a commit made when ``ws.index.head`` was
        X, it is X again, and ``ws.index.log()`` reads as it did then.

        Bringing some paths from another state, and leaving the rest of
        the session alone, is :meth:`take`.
        """
        with self._lock:
            self._check_writable("checkout")
            require_outer(self, "Checking out a commit")
            commit = self._expand_commit(str(commit))
            try:
                if self._elsewhere(commit, self.session):
                    raise CommitNotFoundError(
                        "the store holds it on another line of history"
                    )
                if self._store is not None and self._store.supports_schedules:
                    from ..schedule_fires import kill_fires

                    kill_fires(
                        self._store,
                        self.session,
                        registry=getattr(self, "_schedule_registry", None),
                    )
                landed = self._provider.checkout(commit, **self._reclaiming(commit))
            except CommitExpiredError:
                raise
            except CommitNotFoundError as e:
                raise CommitNotFoundError(
                    f"{commit!r} is not a commit on session "
                    f"{self.session!r} ({e}). checkout moves within one "
                    "session's history; sessions are branches, so reaching "
                    'another one is ws.fork("name") or store.open("name"). '
                    "To bring only some of its files here, name them: "
                    "ws.take(ref, paths=[...])."
                ) from e
            # provider state moved under the executor: flag its view,
            # and the next execution refreshes it (no-op for
            # LocalExecutor, which holds no copy)
            self._mark_executor_stale()
            return landed

    def _reclaiming(self, commit: str) -> dict[str, Any]:
        """What a whole-session checkout of ``commit`` passes the
        provider so the conversation it restores is this session's.

        A fork's history holds its parent's commits, whose conversation
        names the parent; restored as it stood, the branch would claim
        to hold another session. When it would, the restore rebinds the
        index in its own commit, so no head names the wrong session.
        The lineage is the one this session's head records, so a fork
        of a fork that rewinds past both forks still names its parent.
        """
        provider = self._provider
        if not provider.caps.index:
            return {}
        there = conversation.index_at(provider, commit)
        if there is None or there.session in (None, self.session):
            return {}
        here = conversation.index_at(provider, provider.head)
        lineage = (
            here.forked_from
            if here is not None and here.session == self.session
            else None
        )
        session = self.session
        return {"adjust": lambda kv: conversation.reclaim(kv, session, lineage=lineage)}

    def take(self, ref: "str | Ref", paths: "Iterable[str] | str") -> str:
        """Make these paths match the ref and leave everything else
        alone — git's ``restore --source=<ref> -- <paths>``; returns
        the commit that lands (or the current head when nothing was
        written or autocommit is off).

        A path that names a DIRECTORY in the ref mirrors that whole
        subtree: files the ref does not hold are removed from it, so
        taking a delegate's ``pkg/`` cannot leave behind the
        ``pkg/old.py`` the delegate deleted. A path that names a FILE
        moves that one file and removes nothing.

        Ordinary writes and removals, so the file tools, the view rule
        and the agent's own status all see them as work in the tree —
        and only file keys move, so the merge-policy question never
        arises. The provenance is a soft reference in the commit's info
        (``taken_from``), not a parent: taking three files from a
        delegate does not make its history yours. ``paths`` records
        what landed and ``removed`` what the mirror dropped, so the log
        accounts for every file the take touched.

        ``ref`` may be a ``session@commit``, a session name (that
        session's last agent commit, as a merge would read it), a store
        tag naming a commit, or a commit of this session.

        Restoring the whole session to one of its own commits is
        :meth:`checkout`.
        """
        with self._lock:
            self._check_writable("take")
            if self._autocommit:
                require_outer(self, "Committing a path checkout")
            return self._take(ref, paths)

    def _take(self, ref: "str | Ref", paths: "Iterable[str] | str") -> str:
        """:meth:`take`, under the lock. See it for the contract."""
        wanted = normalize_view(paths, self._root)
        source, files = self._take_source(ref)
        taken: set[str] = set()
        mirrored: list[str] = []
        for path in wanted:
            # Authoring output is not work, so mirroring a directory
            # neither brings the ref's nor drops this session's; naming
            # such a path outright still takes it, as git takes an
            # ignored file it is told to.
            named_ignored = self._ignores(path)
            under = {
                p
                for p in files
                if (p == path or p.startswith(path + "/"))
                and (named_ignored or not self._ignores(p))
            }
            if not under:
                raise CommitNotFoundError(
                    f"nothing at {path!r} in {source} — a take makes a path "
                    "match the ref, and that ref holds no such file or "
                    "directory."
                )
            taken |= under
            if path not in files:
                # the ref holds it as a directory, so its subtree is
                # what the take is about, not just the files in it
                mirrored.append(path)
        here = self._provider.working_files() if mirrored else {}
        removed = sorted(
            path
            for path in here
            if path not in taken
            and any(
                path.startswith(under + "/")
                # this session's own captures stay, unless the directory
                # being mirrored is itself authoring output
                and (not self._ignores(path) or self._ignores(under))
                for under in mirrored
            )
        )
        # One refusal for the whole take, writes and removals together:
        # a file the view hides may not be dropped any more than it may
        # be overwritten.
        self._refuse_hidden(sorted(taken) + removed)
        values = read_files(files, taken)
        for path, value in sorted(values.items()):
            data = value if isinstance(value, bytes) else bytes(value)
            parent = posixpath.dirname(path)
            if parent not in ("", "/"):
                self._fs.makedirs(parent, exist_ok=True)
            self._fs.write(path, data)
        for path in removed:
            self._fs.remove(path)
        self._mark_executor_stale()
        if not (self._autocommit and self._provider.caps.versioned):
            return self.head or ""
        if self._provider.caps.staging and not self._provider.dirty:
            return self.head or ""
        info: dict[str, Any] = {
            "tool": "checkout",
            "taken_from": source,
            "paths": sorted(taken),
        }
        if removed:
            info["removed"] = removed
        return self._provider.commit(info)

    def _refuse_hidden(self, paths: "Iterable[str]") -> None:
        """The view's write rule over a whole set, before any of it is
        written.

        A take is one operation: refusing halfway through would leave
        the tree holding part of a take the caller is being told did
        not happen. Same pre-pass, for the same reason, as the one an
        executor's write harvest gets (:meth:`_view_refusal`).
        """
        if self._view_fs is None:
            return
        for path in paths:
            reason = self._view_fs.refuse_reason(path)
            if reason is not None:
                raise PermissionError(reason)

    def _expand_commit(self, commit: str, *, session: str | None = None) -> str:
        """A commit id typed short → the whole one it names, where the
        substrate can say.

        Seven characters is what every ws-git line prints, and a
        spelling nontainer prints is one it accepts back. A substrate
        with no commit prefixes to expand hands the text back as it
        came, so the read that follows judges it.
        """
        return self._provider.expand_commit(commit, session=session)

    def expand_ref(self, ref: "str | Ref") -> "Ref":
        """``session@x`` with its commit half spelled whole — or the
        commit a store tag names.

        ``x`` may be a commit id typed short, a whole one, or that
        session's own ws-git tag — the three spellings every verb
        reading one exact state accepts. What comes back names one
        exact state and is ready for :meth:`Store.resolve`, a diff, a
        merge; any ``:/path`` on the way in is carried through.

        A word with no ``@`` in it is a STORE TAG, which names one
        commit and no session: the ref that comes back carries the tag
        where a session would go (``ref.tag``) and reads frozen at that
        commit, so it answers after the session that reached it is
        deleted. A store tag name may hold no ``@`` and no ``:``, which
        is what keeps the two spellings apart. A bare SESSION name is
        not a ref in either spelling — it names a moving head rather
        than one state — and is refused as one.

        A workspace verb rather than a store one because answering
        needs this session's substrate: a ws-git tag is a name in the
        named session's own blob, read through this provider, and a
        short id is expanded against that session's history — neither
        is a question a store can answer on its own.

        The session half is checked first, so a ref into a session
        this store never held says so rather than reporting on a
        commit nothing could hold: ``ValueError`` for that, and
        :class:`~nontainer.errors.CommitNotFoundError` for a word that
        is neither a tag nor a commit of that session. A store-tag ref
        is checked against its tag, as :meth:`Store.resolve` checks
        one: :class:`~nontainer.errors.WorkspaceError` once the tag is
        deleted or names another commit.
        """
        with self._lock:
            self._check_open()
            return self._read_ref(ref)

    def _read_ref(self, ref: "str | Ref") -> "Ref":
        """:meth:`expand_ref`, under the lock. See it for the contract."""
        from ..store import Ref

        if not isinstance(ref, Ref) and "@" not in str(ref):
            tagged = self._store_tag_ref(str(ref).strip())
            if tagged is not None:
                return tagged
            raise ValueError(
                f"Not a ref: {str(ref)!r} — expected 'session@commit' "
                "(optionally 'session@commit:/path'), or a store tag, which "
                "names a commit with no session half"
            )
        parsed = Ref.parse(ref)
        if parsed.tag is not None:
            return self._held_tag_ref(parsed)
        commit = self._ref_commit(parsed.session, parsed.commit)
        return Ref(parsed.session, commit, parsed.path)

    def _held_tag_ref(self, ref: "Ref") -> "Ref":
        """A store-tag ref, checked against its tag and spelled whole.

        A tag ref means the commit its tag names, so it is honored only
        while the tag still names that commit: the store's own check,
        the one :meth:`Store.resolve` makes, refuses a ref whose tag
        was deleted, or deleted and added again at another commit, in
        the same words for every verb. A commit half typed short is
        expanded against the tag, as ws-git reads one.
        """
        if self._store is None:
            raise WorkspaceError(
                f"{str(ref)!r} names a store tag, and this workspace was "
                "built straight from a provider, so no store holds one; "
                "open it through Store.open(...) to read a store tag."
            )
        held = self._store_tag_ref(ref.tag or "")
        if held is not None and held.commit.startswith(ref.commit):
            ref = Ref(ref.session, held.commit, ref.path)
        self._store._require_tag_at(ref.tag or "", ref)
        return ref

    def _store_tag_ref(self, name: str) -> "Ref | None":
        """The ref for a store tag of this name, or ``None`` where no
        store tag has it.

        A store tag names a commit and belongs to no session, and it
        holds that commit against collection — so the ref it makes
        reads frozen and goes on reading after the session that reached
        the commit is deleted, which is the whole reason to tag one. A
        workspace built straight from a provider has no store to ask,
        and a substrate that keeps no tags has none to find.
        """
        from ..store import Ref

        if self._store is None:
            return None
        try:
            commit = self._store.tags.list().get(name)
        except NotSupportedError:
            return None
        return None if commit is None else Ref.at_tag(name, commit)

    def _ref_commit(self, session: str, commit: str) -> str:
        """The commit half of a ``session@x`` ref → a commit id.

        One funnel for every verb that reads one exact state on one
        session. ``x`` may be that session's own ws-git tag, which is a
        name in ITS blob and means whatever it bookmarked; otherwise it
        is a commit id, short ids expanded against that session's
        history. A tag is read first, and no tag can be spelled like a
        commit id, so the two orders agree.

        A word that is none of the three is refused here, by the one
        funnel, so every verb that takes this shape of ref says what it
        looked up and on which session rather than echoing the word.
        The SESSION is checked first: a ref names both halves, and a
        report about the commit half of a session that is not there
        sends a reader to list what nothing holds.
        """
        from ..agentgit import HASH_RE, AgentGit, tags_at

        self._require_session(session)
        if self._provider.caps.index:
            try:
                if session == self.session:
                    tags = AgentGit(self).tags()
                else:
                    tags = tags_at(self._provider, session)
            except (ValueError, NotSupportedError, AttributeError):
                tags = {}
            if commit in tags:
                return tags[commit]
        whole = self._expand_commit(commit, session=session)
        # Only where the substrate spells commits at all: an unversioned
        # provider names no commit, so a word it hands back unchanged is
        # not evidence that the word was never a commit id.
        if self._provider.caps.versioned and not HASH_RE.fullmatch(whole):
            raise CommitNotFoundError(self._not_a_ref(session, commit))
        caps = self._provider.caps
        if caps.land and not (caps.inspect or caps.merge):
            # Older land-only providers can prove a tip directly. Historical
            # refs need either the store snapshot or a walk of this session.
            if self._provider.branch_head(session) != whole:
                if self._store is not None and self._store._store_provider is not None:
                    return self._store._exact_ref(Ref(session, whole), "reading").commit
                if session != self.session or not any(
                    row.id == whole for row in self._provider.history()
                ):
                    raise CommitNotFoundError(not_on_session(session, commit))
        if self._elsewhere(whole, session):
            raise CommitNotFoundError(not_on_session(session, commit))
        return whole

    def _elsewhere(self, commit: str, session: str) -> bool:
        """Whether a commit id names a commit the store holds, but not
        on ``session``'s own line of history.

        A ref names a session AND a commit, so a commit another branch
        made is not the one a ref under this name means, however whole
        the id: reading it would hand back another session's state
        under this one's name. The line is the one a short id expands
        against and a cherry-pick reads (``commit_at`` with a
        session), so a whole id and the seven characters ws-git prints
        of it are refused or read alike.

        A commit the store does not hold at all is not elsewhere: the
        read that follows refuses it in its own words. Neither is a
        word that is not a commit id, nor anything on a provider that
        keeps no commit records to check against.
        """
        from ..agentgit import HASH_RE

        caps = self._provider.caps
        if not (
            caps.versioned and (caps.merge or caps.inspect)
        ) or not HASH_RE.fullmatch(commit):
            return False
        if self._provider.commit_at(commit, session=session) is not None:
            return False
        return self._provider.commit_at(commit) is not None

    def _require_session(self, name: str, *, to_open: bool = False) -> None:
        """Refuse a name this store holds nothing under.

        The other half of a ref, checked before the commit half is
        classified. ``to_open`` narrows the question to names a session
        can be opened at: a publication's reserved branch is a ref this
        store hands out and reads back, so a read of one must pass,
        while nothing can log it or merge it. A workspace opened
        straight from a provider has no store to ask, and a name that
        is this session's own is here by definition; both skip the
        check.
        """
        if name == self.session:
            return
        store = getattr(self, "_store", None)
        if store is None:
            return
        if not to_open and store._provider_factory is not None:
            self._provider.branch_head(name)
            return
        held = set(store.sessions()) if to_open else set(store._branches())
        if name in held:
            return
        raise ValueError(f"unknown session {name!r} (ws-git branch lists them)")

    def _not_a_ref(self, session: str, word: str) -> str:
        """Why a word is not the commit half of a ref, and where to look
        for one that is.

        The hint names a listing that shows the thing. ``ws-git tag``
        lists the bookmarks of the session it is typed in, so it is
        only an answer about this one; another session's log is the
        listing for both of its spellings, since a log line carries the
        commit and decorates the tags on it.
        """
        if session == self.session:
            where = "ws-git log, ws-git tag"
        else:
            where = f"ws-git log {session}, where its commits and its tags both show"
        if word == "HEAD":
            return (
                f"HEAD is not a ref in this position: it takes one exact "
                f"commit on session {session!r}, spelled as a commit id, a "
                f"short id or a tag of that session ({where})"
            )
        return (
            f"{word} is not a commit, a short id or a tag on session "
            f"{session!r} ({where})"
        )

    def _take_source(self, ref: "str | Ref") -> "tuple[str, Mapping[str, Any]]":
        """``(ref as recorded, that state's files)`` for a take.

        A ``session@commit`` names its own state. A bare name is a
        session, and what a session means is its last AGENT commit —
        the same reading ``ws.index.merge`` takes, so "take one file from
        the delegate" and "merge the delegate" cannot disagree about
        what the delegate said. A name no session has is a store tag,
        which names one commit and reads frozen at it. Anything else is
        a commit of this session.

        The files come off THIS session's provider, which reads any
        commit the store holds: a store tag holds its commit against
        collection, so taking from one works with the session that
        reached it deleted.
        """
        source, commit = self._state_ref(ref, "take from")
        return source, self._provider.files_at(commit)

    def _state_ref(self, ref: "str | Ref", verb: str) -> tuple[str, str]:
        """``(ref as recorded, its commit)``: the state a take or an
        apply reads, by :meth:`_take_source`'s rules."""
        from ..agentgit import BLOB_KEY, parse_blob
        from ..store import Ref

        text = str(ref)
        if isinstance(ref, Ref) or "@" in text:
            parsed = Ref.parse(text)
            if parsed.tag is not None:
                tagged = self._held_tag_ref(parsed)
                return str(tagged), tagged.commit
            commit = self._ref_commit(parsed.session, parsed.commit)
            return str(Ref(parsed.session, commit)), commit
        try:
            head = self._provider.branch_head(text)
        except (ValueError, NotSupportedError, AttributeError):
            tagged = self._store_tag_ref(text)
            if tagged is not None:
                return str(tagged), tagged.commit
            commit = self._expand_commit(text)
            try:
                if self._elsewhere(commit, self.session):
                    raise CommitNotFoundError(commit)
                self._provider.files_at(commit)
            except CommitExpiredError:
                raise
            except CommitNotFoundError:
                raise CommitNotFoundError(
                    f"nothing to {verb} {text!r}: this store holds no "
                    "session, no store tag and no commit of this session "
                    f"under that name.{self._tagged_elsewhere(text)}"
                ) from None
            return f"{self.session}@{commit}", commit
        virtual = parse_blob(self._provider.key_at(head, BLOB_KEY))["head"] or head
        return f"{text}@{virtual}", virtual

    def log(self, *, limit: int | None = None, kind: str = "work") -> list[CommitInfo]:
        """The session's commits, newest first.

        ``kind`` says whose commits, and the default hides the ones
        nobody performed:

        - ``"work"`` (default): every commit except the ws-git
          fiction's bookkeeping — the working-tree restore after a
          partial commit, the tree a checkout writes, the blob a merge
          records. What is left is the framework's commits and the
          agent's: the things somebody did.
        - ``"agent"``: the agent's own commits alone, the same set
          ``ws.index.log()`` walks, but read off the store's history
          rather than the agent's graph.
        - ``"all"``: the store's history exactly as the provider keeps
          it, bookkeeping included — what to reach for when the
          question is about the store rather than about the work.

        ``limit`` counts what comes back, not what was read: five
        entries of the kind asked for, however many commits stand
        between them. A limit that asks for nothing gets nothing,
        whatever the kind — ``limit=0`` is an empty log, and so is a
        negative one, which is what the provider's own history answers.
        A provider with no index makes no bookkeeping commits, so
        ``"work"`` and ``"all"`` are the same history there.

        A list, the shape ``ws.index.log()`` has: countable, indexable
        and readable twice. With no ``limit`` that is the whole branch,
        read and held — a session with a long history is one to pass a
        limit for.
        """
        if kind not in ("work", "agent", "all"):
            raise ValueError(
                f"Unknown log kind {kind!r}: use 'work' (the default: "
                "everything but ws-git bookkeeping), 'agent' (the agent's "
                "own commits) or 'all' (the store's history as kept)."
            )
        if kind == "all":
            return list(self._provider.history(limit=limit))
        return list(self._filtered_log(kind, limit))

    def _filtered_log(self, kind: str, limit: int | None) -> Iterator["CommitInfo"]:
        """``log`` with the filter applied before the limit.

        Reads the provider's history unbounded and stops as soon as
        ``limit`` entries of the wanted kind have been yielded, so a
        run of bookkeeping commits costs reads but never eats into
        what the caller asked for. The count is checked before each
        entry goes out, so a limit of nothing yields nothing — the
        answer the provider gives for the same limit.
        """
        from ..agentgit import is_agent_commit, is_bookkeeping_commit

        if limit is not None and limit <= 0:
            return
        keep = (
            is_agent_commit
            if kind == "agent"
            else lambda info: not is_bookkeeping_commit(info)
        )
        seen = 0
        for entry in self._provider.history(limit=None):
            if not keep(entry.info):
                continue
            if limit is not None and seen >= limit:
                return
            yield entry
            seen += 1

    def fork(
        self,
        name: str,
        *,
        at: "str | Ref | None" = None,
        inherit: Literal["full", "fresh"] = "full",
        paths: "Iterable[str] | str | None" = None,
    ) -> "Workspace":
        """Independent session seeded from current state — or, with
        ``at``, from an earlier commit of this session or any state a
        ref names, leaving this session where it is. Inherits this workspace's construction
        settings (see :class:`_Settings`) — python config, mounts, root,
        executor factory — plus its terminal commands. Cost varies by
        backend (see ``caps.cheap_fork`` and the README tradeoffs).

        **A fork point is always a commit.** Uncommitted writes here
        are landed first, under ``{"tool": "fork", "child": name}``,
        and THAT commit is the child's base and the merge base for the
        way back. Forking a copy of the staging buffer would give the
        child a state that never existed in history and a merge base
        that predates this session's own uncommitted edits.

        ``at`` is what "branch from where I published" wants: the
        child starts at that commit with everything the commit holds,
        and nothing here is rewound to get it there. Nothing is
        committed for it either — the buffer belongs to this session's
        present, not to the past the fork branches from. A bare word is
        this session's: a commit id whole or shortened to the seven
        characters a log line prints, or one of its own ws-git tags. A
        ref — ``session@commit``, a :class:`~nontainer.Ref`, a store
        tag's ref — forks from elsewhere, from the state it names: the
        child is this workspace's in everything but its files. Either
        way the commit must be on the history of the session that names
        it (see :meth:`expand_ref`).

        ``inherit`` decides whether the stored conversation comes
        along, and nothing else: ``"full"`` (default) keeps it — the
        continue-where-I-am fork, carried as the CHILD's own
        conversation, since a branch holds one session's and the child
        is a new session — and ``"fresh"`` drops it, for a delegate
        that starts a chat of its own over these files. It never
        touches a file. A brief, a summary, a distilled context
        is content the caller supplies when it seeds the child's first
        turn; nothing here can write one, since the conversation is
        stored and not interpreted.

        ``paths`` narrows the child's VIEW, not its tree: its branch
        holds everything this one had, and its filesystem lists and
        reads only what is named (directories or files, absolute or
        relative to the root). So the merge back stays an ordinary
        three-way with no rule to special-case, and this session sees
        the child's whole branch regardless — ``diff``, :meth:`take`,
        ``files.attach``. The child may
        CREATE new paths anywhere; changing or deleting one it cannot
        see is refused (see ``nontainer/views.py``). ``None`` is the
        whole tree, and an empty ``paths`` an empty view: a child given
        no files, which sees what it makes. A child that sees none of
        this session's files doesn't need its uncommitted writes, so an
        empty view forks from the last commit, landing nothing, as
        ``at`` does.
        """
        if inherit not in ("full", "fresh"):
            raise ValueError(
                f"inherit must be 'full' or 'fresh': {inherit!r}. A summary "
                "or a brief is content the caller supplies with the child's "
                "task, not a third inheritance mode."
            )
        seed = None if paths is None else normalize_view(paths, self._root)
        # Mutating despite appearances: a fork point is a commit, and
        # the child is seeded before its workspace is built.
        with self._lock:
            self._check_open()
            if at is None and seed == () and self._provider.caps.versioned:
                at = self.head  # nothing here to land: the child sees none of it
            if at is None and self._provider.caps.versioned and self._provider.dirty:
                self._check_writable("fork")
                require_outer(self, "Committing before a fork")
                self._provider.commit(
                    {"tool": "fork", "child": name, "inherit": inherit}
                    | ({"paths": list(seed)} if seed else {})
                )
            # Providers written to the older fork(name) shape — a custom
            # one, say — must keep working for the call that has no
            # ``at``; only a fork from the past asks them for more. The
            # ref goes through the same funnel every other ref does, so
            # a fork point may be spelled the way the log printed it (a
            # short id), the way this session bookmarked it (a tag), or
            # as a ref into another session; the provider is handed a
            # commit id every way.
            forked = (
                self._provider.fork(name)
                if at is None
                else self._provider.fork(name, at=self._fork_point(at))
            )
            self._seed_fork(forked, inherit=inherit, seed=seed)
        # Commands and autocommit are replayed from the LIVE
        # attributes rather than from _settings, because both can change
        # after construction (see _Settings). register_command mutates
        # the command set; the reserved bridge names are stripped here
        # because __init__ re-adds them. autocommit has a public
        # setter, and a fork of a turn-granularity session must stay in
        # turn granularity.
        new_ws = Workspace(
            forked,
            commands=self._runtime.forkable_commands(),
            autocommit=self._autocommit,
            **self._settings.as_kwargs(),
        )
        new_ws._store = self._store
        new_ws.runtime.env.update(self._runtime.env)
        self._adopt_commands(new_ws)
        return new_ws

    def _fork_point(self, at: "str | Ref") -> str:
        """The commit ``fork(at=)`` names: a bare word read as this
        session's, a ref as the session (or store tag) it names."""
        return self._exact_state(at)[1]

    def _seed_fork(
        self,
        forked: WorkspaceProvider,
        *,
        inherit: str,
        seed: "tuple[str, ...] | None",
    ) -> None:
        """Write the child's own state onto its fresh branch, before a
        workspace is built over it.

        Three keys and nothing else: the view record (written when the
        child is narrowed, REMOVED when it is not — a fork of a
        narrowed session that is given the whole tree must not inherit
        its parent's blinkers), the conversation, dropped whole for
        ``inherit="fresh"`` (with compaction's folds over it) and
        rebound to the child for ``inherit="full"``, and the ws-git state, reset for BOTH
        inheritances (see ``agentgit.reset_for_fork``: a branch carries
        the workspace, never the agent's composition in progress). The
        first two land as one commit of the child's own, so its head is
        consistent from the start and a reopen finds it; the reset
        lands as the fiction's own bookkeeping commit after them.
        """
        from ..agentgit import reset_for_fork

        kv = forked.kv
        changed = False
        if seed is not None:
            kv[VIEW_KEY] = encode_view(seed)
            changed = True
        elif parse_view(kv.get(VIEW_KEY)) is not None:
            del kv[VIEW_KEY]
            changed = True
        if inherit == "fresh":
            if conversation.wipe(kv):
                changed = True
        elif conversation.rebind(kv, forked.session, parent=self.session):
            changed = True
        if changed and forked.caps.versioned:
            forked.commit(
                {"tool": "fork", "parent": self.session, "inherit": inherit}
                | ({"paths": list(seed)} if seed else {})
            )
        reset_for_fork(forked, self.session)

    def _record_view(self, paths: tuple[str, ...]) -> None:
        """Keep the branch's view record in step with what this session
        can see.

        A path this session CREATED joins its view: a delegate that
        could not read back its own note would be a worse deal than
        git's sparse checkout rather than a better one. The record is
        an ordinary key, so it rides the next commit and is there on
        reopen.
        """
        self._view = paths
        self._provider.kv[VIEW_KEY] = encode_view(
            paths, parse_seed(self._provider.kv.get(VIEW_KEY))
        )

    def _attachment_point(self, at: str) -> str:
        return posixpath.normpath(at if at.startswith("/") else f"{self._root}/{at}")

    def _attach(
        self,
        ref: "str | Ref",
        at: str,
        *,
        readonly: bool = True,
        root: str | None = None,
        trace: bool = False,
        since: "str | Ref | None" = None,
    ) -> str:
        """``ws.files.attach``, under the lock. See it for the contract."""
        from monkeyfs import MountFS, ReadOnlyFS

        from ..views import SubtreeFS, TraceFS

        if since is not None and not trace:
            raise ValueError(
                "since= marks a trace's runs that are new: pass trace=True with it"
            )
        if not readonly:
            raise NotSupportedError(
                "an attachment is a frozen state and accepts no writes: "
                "attach(..., readonly=True), and take what you want to "
                "change with ws.take(ref, paths=[...])."
            )
        point = self._attachment_point(at)
        if point == "/" or point in self._attached:
            raise ValueError(
                f"cannot attach at {at!r}: "
                + ("the root is the session's own" if point == "/" else "already taken")
            )
        wanted = self._snapshot_ref(ref)
        before = self._since_ref(since, wanted) if since is not None else None
        # Read under the caller's root unless told otherwise: a commit
        # holds its files at whatever root the session that made them
        # used, so resolving at the wrong one reads an empty tree, and
        # a lineage shares one.
        snapshot = self._store.resolve(wanted, root=root or self._root)
        runs: int | None = None
        new: int | None = None
        try:
            # The PROVIDER's filesystem, not the snapshot workspace's:
            # a session forked with a narrow view composes one over its
            # provider, and attaching that would show the caller only
            # what the delegate could see — while the whole reason to
            # attach a delegate is to look at everything it did. The
            # provider always holds the whole branch.
            tree: Any = SubtreeFS(snapshot._provider.fs, snapshot.root)
            if trace:
                load, runs, new = self._trace_of(wanted, snapshot, since=before)
                # One attachment: the tree and its conversation, pinned
                # together and taken down together. The trace shadows
                # any .trace the tree holds of its own.
                tree = MountFS(tree, {"/.trace": TraceFS(load)})
            self._fs.attach(point, ReadOnlyFS(tree))
        except BaseException:
            snapshot.close()
            raise
        self._attached[point] = _Attachment(str(wanted), snapshot, runs, new)
        self._mark_executor_stale()
        return str(wanted)

    def _trace_of(
        self,
        ref: "Ref",
        snapshot: Workspace,
        *,
        since: "Ref | None" = None,
        names_only: bool = False,
    ) -> tuple[Any, int, int | None]:
        """What ``attach(..., trace=True)`` mounts at ``.trace``: a
        loader for the conversation stored at ``ref``, rendered; how
        many runs it holds; and with ``since``, how many of them are new
        since that state. Refuses a state with no conversation, or one
        written by a harness this store has no trace source for.

        Nothing is read but the index until the trace is, unless
        ``since`` asks which runs are new: that walks both histories
        when the trace is attached, to name them in ``worktree list``.
        The loader reads every run at that commit, which the source
        parses. A names-only listing needs those runs to identify events
        and skip unreadable runs, but can omit the branch history and
        file diffs used to render changes.
        """
        from ..traces import Trace, run_ranges

        provider = snapshot._provider
        kv = provider.kv
        index = conversation.read_index(kv)
        if index is None:
            raise ValueError(
                f"{_shown_ref(ref)} holds no conversation to trace: no "
                "agent's runs are stored at that commit"
            )
        source = self._store.traces.get(index.harness) if self._store else None
        if source is None:
            raise NotSupportedError(
                f"{_shown_ref(ref)} holds a conversation written by "
                f"{index.harness!r}, which this store cannot read, so it "
                "has no trace"
            )
        session = (index.session or ref.tag) if ref.tag else ref.session

        walked: list[CommitInfo] | None = None
        new: frozenset[str] = frozenset()
        if since is not None:
            walked = _oldest_first(provider)
            new = self._new_since(index, walked, since, snapshot.root)

        def load() -> tuple[Trace, float | None]:
            commits = [] if names_only else walked
            if commits is None:
                commits = _oldest_first(provider)
            bodies = conversation.read_runs(kv, index.runs, index)
            runs = []
            for rid in index.runs:
                if rid not in bodies:
                    continue  # named by the index, never stored
                try:
                    runs.append(source.read(bodies[rid]))
                except ValueError:
                    continue  # a body its source can't read
            ranges = run_ranges(index.runs, [c.info for c in commits])
            changes = {
                rid: _changes(provider, commits, span, snapshot.root)
                for rid, span in ranges.items()
            }
            rendered = Trace(
                runs,
                session=session or "",
                commit=ref.commit[:7],
                harness=index.harness,
                changes=changes,
                since=None if since is None else _shown_ref(since),
                new=new,
            )
            return rendered, commits[-1].time if commits else None

        return load, len(index.runs), None if since is None else len(new)

    def _since_ref(self, since: "str | Ref", wanted: "Ref") -> "Ref":
        """The state ``since`` names, for a trace of ``wanted``: any ref
        :meth:`_snapshot_ref` reads, or a bare commit of the session
        being traced."""
        from ..agentgit import HASH_RE
        from ..store import Ref

        text = str(since).strip()
        if (
            not isinstance(since, Ref)
            and wanted.tag is None
            and HASH_RE.fullmatch(text)
        ):
            return self._read_ref(f"{wanted.session}@{text}")
        return self._snapshot_ref(since)

    def _new_since(
        self, index: Any, walked: "list[CommitInfo]", since: "Ref", root: str
    ) -> frozenset[str]:
        """The runs of ``index`` that are new since ``since``: those
        whose last landing is not in its history (a run that landed
        before it and again after is new), or, for a run with no landing
        in ``walked``, that its conversation doesn't name."""
        from ..traces import run_ranges

        assert self._store is not None
        earlier = self._store.resolve(since, root=root)
        try:
            seen = {c.id for c in _oldest_first(earlier._provider)}
            known = conversation.read_index(earlier._provider.kv)
        finally:
            earlier.close()
        named = set(known.runs) if known is not None else set()
        ranges = run_ranges(index.runs, [c.info for c in walked])
        out = set()
        for rid in index.runs:
            span = ranges.get(rid)
            if span is not None:
                if walked[span.stop - 1].id not in seen:
                    out.add(rid)
            elif rid not in named:
                out.add(rid)
        return frozenset(out)

    def _detach(self, at: str) -> None:
        point = self._attachment_point(at)
        held = self._attached.pop(point, None)
        if held is None:
            raise ValueError(f"nothing attached at {at!r}")
        self._fs.detach(point)
        held.snapshot.close()
        self._mark_executor_stale()

    def _snapshot_ref(self, ref: "str | Ref") -> "Ref":
        """The one state ``ref`` names for a frozen read.

        A ``session@commit`` names its own. A bare name is a SESSION,
        meaning its branch head — what a reader of another session's
        tree wants to see — and where no session has that name, a STORE
        TAG, which names a commit and no session at all. A session
        first, so a session and a store tag that share a name cannot
        take a reader somewhere other than the session it can list.
        """
        from ..store import Ref

        if self._store is None:
            raise WorkspaceError(
                "this workspace was built straight from a provider, so no "
                "store can resolve a ref for it; open it through "
                "Store.open(...) to attach another session's tree."
            )
        text = str(ref)
        if isinstance(ref, Ref) or "@" in text:
            return self._read_ref(ref)
        try:
            head = self._provider.branch_head(text)
        except (ValueError, NotSupportedError, AttributeError):
            tagged = self._store_tag_ref(text)
            if tagged is None:
                raise ValueError(self._no_such_ref(text)) from None
            return tagged
        return Ref(session=text, commit=head)

    def _tagged_elsewhere(self, name: str) -> str:
        """Where a bare name that named nothing here is a ws-git tag, as
        a sentence to end a refusal with; ``""`` where it is none.

        A ws-git tag is one session's own, so a name read off another
        session's log or out of its note answers only as
        ``session@name``. The refusal gives that spelling rather than
        reading the tag: two sessions may use one name, and which of
        them was meant is the reader's to say.
        """
        from ..agentgit import tags_at

        store = getattr(self, "_store", None)
        if store is None or not name or "@" in name or ":" in name:
            return ""
        found = []
        for session in sorted(store.sessions()):
            if session == self.session:
                continue
            try:
                if name in tags_at(self._provider, session):
                    found.append(f"{session}@{name}")
            except (ValueError, NotSupportedError, AttributeError, WorkspaceError):
                continue
        if not found:
            return ""
        more = f" and {len(found) - 3} more" if len(found) > 3 else ""
        return f" It is another session's tag: {', '.join(found[:3])}{more}."

    def _no_such_ref(self, name: str) -> str:
        """Why a bare name names no state to read.

        Such a name is looked for as a session and then as a store tag,
        so a refusal naming only one of the two would send a reader to
        the wrong listing.
        """
        hint = self._tagged_elsewhere(name)
        return (
            f"unknown session or store tag {name!r}: this store holds no "
            "session and no store tag of that name (ws-git branch lists the "
            "sessions, ws-git tag --store the store tags)"
            f"{'.' + hint if hint else ''}"
        )

    def _adopt_commands(self, new_ws: Workspace) -> None:
        """Re-bind framework-owned commands onto a fork/snapshot.

        A command closure captures the workspace it was built for, so
        inheriting the mapping would dispatch the fork into its parent
        (the fork-bleed). Each recorded factory rebuilds its command
        bound to ``new_ws`` instead. A factory that raises closes the
        half-built workspace and propagates — never a fork whose verbs
        silently belong to someone else.
        """
        adopted = self._runtime.framework_commands
        new_ws.runtime.framework_commands.clear()
        new_ws.runtime.framework_commands.update(adopted)
        try:
            # Deduplicated: one initializer may own several commands
            # (registering itself as each one's rebind), and a second
            # invocation would collide with the first one's
            # registrations and fail the fork.
            for factory in dict.fromkeys(adopted.values()):
                factory(new_ws)
        except BaseException:
            new_ws.close()
            raise

    def _merge(self, source: str) -> MergeOutcome:
        """``ws.index.merge``. See it for the contract."""
        if not self._provider.caps.merge:
            raise NotSupportedError(
                f"{type(self._provider).__name__} cannot merge: merge() is "
                "not supported. Use the kvgit backend for merges."
            )
        with self._lock:
            self._check_open()
            self._check_writable("merge")
            require_outer(self, "Merging")
            if self._provider.dirty:
                raise WorkspaceError(
                    "uncommitted changes on this session; a merge needs a "
                    "clean tree to land against — ws.commit() them, or "
                    "ws.discard() them, then merge"
                )
            at = None
            before: str | None = None
            parents: list[str] = []
            if self._provider.caps.index:
                from ..agentgit import AgentGit

                before = self._provider.head
                git = AgentGit(self)
                self._require_agent_clean(git)
                self._require_unmerged(git, "merge")
                head = git.head
                # The merge commit joins the agent's graph, so its own
                # log walks through it instead of stopping at it.
                parents = [head] if head is not None else []
                # One read of the source's head for the checks and the
                # merge alike: a source still running could otherwise be
                # checked at one state and merged at the next.
                source_head = git.source_head(source)
                self._require_source_clean(git, source, source_head)
                at = git.source_commit(source, head=source_head)
            try:
                outcome = self._provider.merge(
                    source,
                    at=at,
                    info={"virtual_parents": parents},
                    ignore=self._ignores,
                )
            except LegacyLayoutError as e:
                if self._store is None:
                    raise
                raise e.for_store(self._store) from None
            # A source already merged lands nothing, so there is no commit
            # to record: the head it answers with is the framework's.
            landed = outcome.merged and outcome.commit != before
            if landed and before is not None:
                from ..agentgit import AgentGit

                AgentGit(self).record_merge(source, outcome.commit, outcome.conflicts)
            if outcome.conflicts and self._view_fs is not None:
                # A conflict is the session's to resolve, so a file the
                # view hides joins it when the merge leaves it marked, as
                # git's sparse checkout writes a conflicted path outside
                # the cone into the tree. A clean merge stays out of
                # sight, where the view put it.
                shown = self._view_fs.show(outcome.conflicts)
                if shown:
                    self._provider.commit_keys(
                        {"tool": "view", "shown": list(shown)}, keys=[VIEW_KEY]
                    )
            # provider state moved under the executor: flag its view.
            self._mark_executor_stale()
            return outcome

    @staticmethod
    def _require_agent_clean(git: "AgentGit", verb: str = "merge") -> None:
        """Refuse a verb that commits over work the agent has not committed.

        The store's buffer is clean by then — autocommit saw to that —
        so the only honest reading of "uncommitted" here is the agent's
        own: anything modified against its last ws-git commit.
        Committing over it would put work the agent never committed
        into the commit this verb makes and move its head past it, with
        that verb's name on it.

        A session that has never made a ws-git commit has no such
        commit to differ from — every file it holds reads as modified —
        so only an open index refuses there. Same fallback as
        :meth:`AgentGit.source_commit` makes from the other side.
        """
        status = git.status()
        head = git.head
        if not status.staged and (head is None or not status.unstaged):
            return
        drop = f"ws-git checkout {head[:7]}" if head else "ws-git reset"
        raise WorkspaceError(
            "uncommitted ws-git work on this session: "
            f"{len(status.staged) + len(status.unstaged)} path(s) differ from "
            f"your last ws-git commit, and a {verb} takes only what has been "
            f"committed. Land it (ws-git commit -m ...) or drop it ({drop}), "
            f"then {verb}."
            + (
                " A checkout also discards uncommitted files collected by schedules."
                if head
                else ""
            )
        )

    @staticmethod
    def _require_source_clean(
        git: "AgentGit", source: str, head: str | None = None
    ) -> None:
        """Refuse a merge of work the SOURCE agent has not committed, or
        of a source still in the middle of an unresolved merge of its own.

        Symmetric with :meth:`_require_agent_clean`. The source is
        merged at its last agent commit, so a delegate that wrote
        after it would have that work silently left behind — the merge
        would land, report success, and bring back a state the
        delegate has moved past. Say so instead, and name the two
        fixes in the source's own terms.
        """
        pending = git.source_uncommitted(source, head=head)
        if pending:
            raise WorkspaceError(
                f"uncommitted ws-git work on {source!r}: {len(pending)} path(s) "
                "differ from that session's last ws-git commit, and a merge "
                "takes only what has been committed. Land it there "
                "(ws-git commit -m ... in that session) or drop it "
                "(ws-git checkout <its last commit>), then merge."
            )
        origin, marked = git.source_unresolved(source, head=head)
        if marked:
            # Its last commit IS the conflicted merge, so nothing is
            # pending past it — but merged now, its markers would arrive
            # as file content and the outcome would report no conflict.
            shown = ", ".join(_show_root(git, p) for p in sorted(marked)[:3])
            more = ", ..." if len(marked) > 3 else ""
            raise WorkspaceError(
                f"{source!r} has an unresolved merge from {origin}: "
                f"{len(marked)} path(s) still carry conflict markers "
                f"({shown}{more}). A merge of it would bring the markers "
                "here as file content. Resolve them there (edit, then "
                "ws-git commit in that session) or abort it (ws-git merge "
                "--abort in that session), then merge."
            )

    def _revert(self, commit: str) -> MergeOutcome:
        """``ws-git revert``: undo one commit's change, as a NEW commit;
        returns the outcome.

        The engine ``ws.index.apply`` runs, with the two sides chosen
        for the caller: the commit is the base, and the state it was
        composed on is theirs.

        The commit stays exactly where it is and the undoing lands on
        top of it, git's own spelling: history here is append-only, and
        a revert is itself a commit that can be reverted. What is
        undone is the CHANGE the commit made, not the state it held —
        so work done since in other files, and elsewhere in the same
        file, stands.

        A merge commit reverts to ours, the side the merge was made
        from, the way git's ``-m 1`` does. A first commit — one with no
        commit before it in the graph it belongs to — reverts the keys
        it introduced, since what it changed is everything it holds.

        Overlapping work lands as conflict markers IN the commit and is
        reported in the outcome rather than blocking it: resolve with
        ordinary edits and commit, the way a merge's conflicts end.
        Refuses work the agent has not committed and a merge still
        outstanding. Requires ``caps.merge``.
        """
        from ..agentgit import REVERT_TOOL

        self._require_apply("revert")
        target = self._change_commit(self._expand_commit(str(commit)))
        subject = target.info.get("message")
        return self._apply_change(
            base=target.id,
            theirs=self._change_from(target),
            source=f"{self.session}@{target.id[:7]}",
            verb="revert",
            info={
                "tool": REVERT_TOOL,
                "message": f'Revert "{subject}"'
                if subject
                else f"Revert {target.id[:7]}",
                "reverted": target.id,
            },
        )

    def _apply(
        self,
        base: "str | Ref | None",
        theirs: "str | Ref | None",
        *,
        paths: "Iterable[str] | str | None" = None,
        message: str | None = None,
    ) -> MergeOutcome:
        """``ws.index.apply``. See it for the contract."""
        from ..agentgit import APPLY_TOOL

        self._require_apply("apply")
        if base is None and theirs is None:
            raise ValueError("apply needs a state on at least one side")
        b = None if base is None else self._state_ref(base, "apply")
        t = None if theirs is None else self._state_ref(theirs, "apply")
        wanted = None if paths is None else normalize_view(paths, self._root)
        if wanted is not None:
            self._refuse_hidden(wanted)

        def shown(state: "tuple[str, str] | None") -> str:
            from ..store import Ref

            return "nothing" if state is None else _shown_ref(Ref.parse(state[0]))

        info: dict[str, Any] = {
            "tool": APPLY_TOOL,
            "message": message or f"Apply {shown(b)}..{shown(t)}",
            "applied": [None if b is None else b[0], None if t is None else t[0]],
        }
        if wanted is not None:
            info["paths"] = wanted
        return self._apply_change(
            base=None if b is None else b[1],
            theirs=None if t is None else t[1],
            source=shown(t),
            verb="apply",
            info=info,
            paths=wanted,
        )

    def land(
        self,
        base: "str | Ref",
        theirs: "str | Ref",
        *,
        info: "Mapping[str, Any] | None" = None,
        expect_head: "str | Ref | None" = None,
        _admit: Callable[[list[str]], None] | None = None,
    ) -> str | None:
        """Apply the change from ``base`` to ``theirs`` onto this
        session as one framework commit; returns its id, or ``None``
        when the change holds nothing this session lacks.

        The host-side verb for work run in a fork: fork this session at
        the commit the work starts from, let the work commit its result
        there (another process may do it, against the same store), then
        land that change here. What moves is the session's STATE: files
        (writes, deletes, empty directories, per-file metadata), cache
        sets and deletes. The session's own bookkeeping
        stays as it is, whatever ``theirs`` holds: the agent's ws-git
        blob, the view seed, the stored conversation, compaction's
        records. The commit is a framework commit, so the agent's
        ``ws-git status`` shows the landed files as working-tree changes,
        exactly as if the work had run here.

        ``base`` and ``theirs`` are exact states: a ``session@commit``
        on any session in the store, a :class:`Ref`, a store tag's ref,
        or a bare commit (or ws-git tag) of this session. ``info`` is
        recorded as given, readable through :meth:`log`. ``tool``
        is ``"land"`` unless it names its own, and ``landed`` is the
        two states, spelled whole, which the caller may not set.

        ``expect_head`` refuses the land unless this session's head is
        that commit: :class:`~nontainer.errors.HeadMoved`, with nothing
        written, decided by the commit's own compare-and-swap so a head
        another process moves is refused too. Without it the change
        lands on the head as it is now, and a file or cache key this
        session changed differently since ``base`` refuses the whole
        change (:class:`~nontainer.errors.LandConflict`, nothing
        written). Either way: no conflict markers, no merge state.
        Staged work is refused, so it cannot ride into the commit.

        Authoring output lands like any other file: the work counts as
        this session's. A narrowed view's rule still holds: a path it
        hides is refused, and one the change creates joins it. Requires
        ``caps.land``.
        """
        with self._lock:
            self._check_open()
            self._check_writable("land")
            require_outer(self, "Landing changes")
            caps = self._provider.caps
            if not (caps.versioned and caps.land):
                raise NotSupportedError(
                    f"{type(self._provider).__name__} can't land a change: "
                    "land() needs caps.land. Use the kvgit backend."
                )
            given = dict(info or {})
            if "landed" in given:
                raise ValueError(
                    "info key 'landed' is land's own: it records the two "
                    "states the change was read between. Name yours "
                    "something else."
                )
            base_ref, base_commit = self._exact_state(base)
            theirs_ref, theirs_commit = self._exact_state(theirs)
            expected = None
            if expect_head is not None:
                expected = self._expand_commit(
                    str(getattr(expect_head, "commit", expect_head))
                )
            view = self._view_fs
            before = None if view is None else (view.view, self._view)
            started = self._provider.head

            def admit(paths: list[str]) -> None:
                if _admit is not None:
                    _admit(paths)
                if view is not None:
                    view.admit(paths)

            try:
                landed = self._provider.land(
                    base_commit,
                    theirs_commit,
                    info={"tool": "land", **given, "landed": [base_ref, theirs_ref]},
                    expect_head=expected,
                    **(
                        {"admit": admit}
                        if view is not None or _admit is not None
                        else {}
                    ),
                )
            except BaseException:
                if view is not None and before is not None:
                    view.reset(before[0])
                    self._view = before[1]
                raise
            if self._provider.head != started:
                # provider state moved under the executor (a landed
                # commit, or a handle moved to the branch's tip): flag
                # its view.
                self._mark_executor_stale()
            return landed

    def _exact_state(self, at: "str | Ref") -> tuple[str, str]:
        """``(ref, commit)`` for one exact state, as ``fork(at=)`` and
        :meth:`land` read one: a ref (``session@commit``, a
        :class:`Ref`, a store tag's ref) names the state it names, and a
        bare word is this session's commit or ws-git tag. The ref comes
        back spelled whole, for a record."""
        if isinstance(at, Ref) or "@" in str(at):
            ref = self._read_ref(at)
            return str(Ref(ref.session, ref.commit)), ref.commit
        commit = self._ref_commit(self.session, str(at))
        return str(Ref(self.session, commit)), commit

    def _cherry_pick(self, ref: "str | Ref") -> MergeOutcome:
        """``ws-git cherry-pick``: apply one commit's change from
        another session; returns the outcome.

        The engine ``ws.index.apply`` runs, with the two sides chosen
        for the caller: the state the commit was composed on is the
        base, and the commit is theirs.

        ``ref`` names one commit: ``session@commit``, short ids
        accepted. A session name alone is refused — a session is a
        moving head, and what is picked is one change — and bringing a
        whole session's work is ``merge``.

        The change is the difference between that commit and the one
        before it in its own graph, so a delegate's second commit
        brings its second piece of work and nothing it inherited. The
        commit that lands here records where it came from as a soft
        reference, not as a parent: taking one change from a session
        does not make its history yours.

        Overlapping work lands as conflict markers IN the commit and is
        reported in the outcome rather than blocking it: resolve with
        ordinary edits and commit, the way a merge's conflicts end.
        Refuses work the agent has not committed and a merge still
        outstanding. Requires ``caps.merge``.
        """
        from ..agentgit import PICK_TOOL
        from ..store import Ref

        self._require_apply("cherry-pick")
        text = str(ref)
        if not isinstance(ref, Ref) and "@" not in text:
            raise ValueError(
                f"{text!r} names no commit: a cherry-pick takes one, spelled "
                "'session@commit' (ws-git log <session> lists them). To bring "
                f"everything {text!r} has committed, merge it."
            )
        parsed = Ref.parse(text)
        target = self._change_commit(
            self._ref_commit(parsed.session, parsed.commit),
            session=parsed.session,
        )
        source = str(Ref(parsed.session, target.id[:7]))
        return self._apply_change(
            base=self._change_from(target),
            theirs=target.id,
            source=source,
            verb="cherry-pick",
            info={
                "tool": PICK_TOOL,
                "message": target.info.get("message") or f"Pick {target.id[:7]}",
                "picked_from": str(Ref(parsed.session, target.id)),
            },
        )

    def _require_apply(self, verb: str) -> None:
        """Refuse a verb that applies one commit's change where the
        substrate has no engine to apply it with."""
        provider = self._provider
        if provider.caps.merge and hasattr(provider, "apply"):
            return
        raise NotSupportedError(
            f"{type(provider).__name__} cannot {verb}: applying one commit's "
            "change is the three-way merge engine with the base named "
            "(caps.merge), and this provider has none. Use the kvgit backend."
        )

    def _change_commit(self, commit: str, *, session: str | None = None) -> CommitInfo:
        """One commit's record, or ``CommitNotFoundError`` naming it.

        ``session`` is the session a ref named, and the commit has to
        be one that session's history reaches — whole id or short, and
        whether or not the id needed expanding. A commit the store
        holds on some other branch is not the one the ref names, and
        applying it would record a provenance nothing supports.
        """
        record = self._provider.commit_at(commit, session=session)
        if record is not None:
            return record
        if session is not None:
            raise CommitNotFoundError(
                f"no commit {commit!r} on session {session!r} — a "
                "cherry-pick names a commit that session committed "
                f"(ws-git log {session} lists them)."
            )
        raise CommitNotFoundError(
            f"no commit {commit!r} on this store — a revert or a "
            "cherry-pick names a commit some session committed "
            "(ws-git log lists them)."
        )

    def _change_base(self, entry: CommitInfo) -> str | None:
        """The commit one commit's change is measured against (see
        :func:`~nontainer.agentgit.change_base`)."""
        from ..agentgit import change_base

        return change_base(self._provider.commit_at, entry)

    def _change_from(self, entry: CommitInfo) -> str | None:
        """:meth:`_change_base`, for applying the change: refused where
        either end of it has expired."""
        if entry.expired:
            raise commit_expired(entry.id)
        base = self._change_base(entry)
        before = self._provider.commit_at(base) if base is not None else None
        if before is not None and before.expired:
            raise commit_expired(entry.id, before.id)
        return base

    def _apply_change(
        self,
        *,
        base: str | None,
        theirs: str | None,
        source: str,
        verb: str,
        info: dict[str, Any],
        paths: "list[str] | None" = None,
    ) -> MergeOutcome:
        """The body of :meth:`_revert`, :meth:`_cherry_pick` and
        :meth:`_apply`.

        One engine, two signs: the two verbs differ in which commit is
        the base and which is theirs, and in what they record. Both
        take only what has been committed, both append, and both leave
        a conflicted result the way a merge does — markers in the
        commit and an outstanding merge context naming what was
        applied, which ``ws-git commit`` clears when the markers go.
        """
        with self._lock:
            self._check_open()
            self._check_writable(verb)
            require_outer(self, verb)
            if self._provider.dirty:
                raise WorkspaceError(
                    f"uncommitted changes on this session; a {verb} needs a "
                    "clean tree to land against — ws.commit() them, or "
                    f"ws.discard() them, then {verb}"
                )
            indexed = self._provider.caps.index
            if indexed:
                from ..agentgit import AgentGit

                git = AgentGit(self)
                self._require_agent_clean(git, verb)
                self._require_unmerged(git, verb)
                head = git.head
                # The commit joins the agent's graph, so its own log
                # walks through it instead of stopping at it.
                info = {**info, "virtual_parents": [head] if head else []}
            # The provider writes beneath the view, so the view's write
            # rule is put to the files the change resolved to, before any
            # of it lands: a hidden file is no more the change's to
            # overwrite or drop than the agent's, and what the change
            # creates joins the view, as a file the agent creates does.
            view = self._view_fs
            before = None if view is None else (view.view, self._view)
            try:
                outcome = self._provider.apply(
                    base,
                    theirs,
                    info=info,
                    ignore=self._ignores,
                    **({} if paths is None else {"paths": paths}),
                    **({} if view is None else {"admit": view.admit}),
                )
            except BaseException:
                if view is not None and before is not None:
                    view.reset(before[0])
                    self._view = before[1]
                raise
            if outcome.merged:
                if indexed:
                    from ..agentgit import AgentGit

                    AgentGit(self).record_merge(
                        source, outcome.commit, outcome.conflicts
                    )
                # provider state moved under the executor: flag its view.
                self._mark_executor_stale()
            return outcome

    @staticmethod
    def _require_unmerged(git: "AgentGit", verb: str) -> None:
        """Refuse a verb that moves the tree while a merge is still
        outstanding.

        A conflicted merge is a composition in progress: its markers
        are in the tree and the paths carrying them are recorded, and
        the recorded paths are the only thing that says the markers are
        there. So NOTHING else moves this tree until they are gone.
        A verb that lands a change of its own would mark files the
        merge already marked, with no way to tell whose conflict is
        whose; one that moves the tree elsewhere would carry the
        markers along and drop the record of them, leaving a clean
        status over a tree full of them.

        Two ways out, and the message names both: resolve the markers
        and commit, or drop the merge with ``merge --abort``.
        """
        status = git.status()
        if status.merge_source is None:
            return
        raise WorkspaceError(
            f"an unresolved merge from {status.merge_source} is outstanding: "
            f"{len(status.merge_unresolved)} path(s) still carry conflict "
            "markers, and nothing else moves this tree until they are gone. "
            "Fix them and commit (ws-git commit -m ...), or drop the merge "
            f"(ws-git merge --abort), then {verb}."
        )

    def discard(self) -> None:
        """Drop writes since the last commit (staging providers)."""
        with self._lock:
            require_outer(self, "Discarding pending changes")
            self._discard_staged()

    @contextmanager
    def rollback_if_clean(self) -> Iterator[Callable[[], None] | None]:
        """Offer a single rollback for the duration of a locked operation.

        Only an initially empty staging area belongs entirely to this
        operation. Never grant a nested command a general discard.
        """
        with self._lock:
            if not self.caps.staging or self.uncommitted:
                yield None
                return

            active = True

            def rollback() -> None:
                nonlocal active
                with self._lock:
                    if not active:
                        raise WorkspaceError("Rollback is no longer active")
                    active = False
                    self._discard_staged()

            try:
                yield rollback
            finally:
                active = False

    def _discard_staged(self) -> None:
        self._provider.discard()
        self._mark_executor_stale()  # see checkout()

    # ------------------------------------------------------------------
    # tags (gated by caps.tags)
    # ------------------------------------------------------------------

    def _require_tags(self, op: str) -> None:
        if not self._provider.caps.tags:
            raise NotSupportedError(
                f"{type(self._provider).__name__} has no tags: {op}() is not "
                "supported. Use the kvgit backend for named commits."
            )

    def _require_versioned(self, op: str) -> None:
        if not self._provider.caps.versioned:
            raise NotSupportedError(
                f"{type(self._provider).__name__} is unversioned: {op}() is "
                "not supported, since there are no commits to compare. Use "
                "the kvgit backend for history."
            )

    def _tag(
        self,
        name: str,
        *,
        at: str | None = None,
        info: dict[str, Any] | None = None,
        scope: str = "session",
    ) -> str:
        """Name a commit, immutably; returns the commit id.

        Two scopes, and nontainer decides what each means rather than
        handing embedders a flat namespace to partition themselves:

        - ``scope="session"`` (default) — the name belongs to this
          session. ``ws.tags.list()`` lists only its own, another session's
          ``v1`` is a different tag, and deleting the session
          (``Store.delete``) deletes it. This is the commit
          you want to be able to name later: "before the refactor".
        - ``scope="store"`` — the name belongs to no session. Every
          workspace on the store can list and read it, and it survives
          the deletion of the session that made it. This is a
          publication: the state an app serves, the snapshot a report
          links to, anything that must outlive the conversation.

        Tags never move: an existing name raises rather than being
        repointed (delete it and tag again, so the move is visible in
        the calling code). A tag also anchors garbage collection — the
        named commit and its ancestry stay reachable for as long as
        the tag exists.

        ``at`` names an earlier commit instead of the current state;
        without it, staged changes are committed first (``info={"tool":
        "tag"}``), the way :meth:`fork` does, so the name means what the
        caller saw rather than the last commit before it. Everything that can be
        checked is checked BEFORE that commit — the name and scope
        rules, and whether the name is taken — because a refusal after
        it would leave the history permanently advanced by a call that
        failed, which in turn-granularity mode is the whole turn the
        caller believed had not happened. The provider's own
        compare-and-set still decides a race between two taggers.
        """
        with self._lock:
            self._check_open()
            self._require_tags("tag")
            self._check_writable("tag")
            self._provider.check_tag(name, scope=scope)
            if self._provider.tag_info(name, scope=scope) is not None:
                raise WorkspaceError(
                    f"Tag already exists: {name!r} in scope {scope!r} — tags "
                    "never move; delete it first if you mean to repoint it"
                )
            if at is None and self._provider.dirty:
                # Through the public verb: naming the current state
                # means naming all of it, index included, by the same
                # rule ``commit`` applies.
                self.commit(info={"tool": "tag", "name": name})
            return self._provider.tag(name, at=at, info=info, scope=scope)

    def _tags(self, *, scope: str = "session") -> dict[str, str]:
        """Tag name → commit id, for one scope (see :meth:`_tag`)."""
        with self._lock:
            self._require_tags("tags")
            return self._provider.tags(scope=scope)

    def _tag_info(self, name: str, *, scope: str = "session") -> TagInfo | None:
        """Describe one tag, or ``None`` if there is no such tag."""
        with self._lock:
            self._require_tags("tag_info")
            return self._provider.tag_info(name, scope=scope)

    def _delete_tag(self, name: str, *, scope: str = "session") -> None:
        """Drop a tag. What it named survives only while something else
        still reaches it — a branch, or another tag."""
        with self._lock:
            self._check_open()
            self._require_tags("delete_tag")
            self._check_writable("delete_tag")
            self._provider.delete_tag(name, scope=scope)

    def _at_tag(self, name: str, *, scope: str = "session") -> "Workspace":
        """A frozen workspace over the tagged state.

        Reads see the tagged files and cache; nothing can be
        written or committed (see :attr:`frozen`). It inherits this
        workspace's construction settings the way :meth:`fork` does —
        python config and its live host objects, mounts, root, executor
        factory, terminal commands — so an app served from a snapshot
        still reaches the session's live db, which is the point: the
        *files* are frozen, the host's world is not.

        Close it when done; it holds an executor of its own.
        """
        with self._lock:
            self._require_tags("at_tag")
            frozen = self._provider.at_tag(name, scope=scope)
        # Same replay as fork(): commands and autocommit come from
        # the live attributes because both can change after construction
        # (see _Settings) — including the framework re-binding, so a
        # snapshot's verbs read the snapshot, not the live parent.
        # autocommit is forced off for a frozen provider regardless;
        # passing it keeps the two paths identical.
        new_ws = Workspace(
            frozen,
            commands=self._runtime.forkable_commands(),
            autocommit=self._autocommit,
            **self._settings.as_kwargs(),
        )
        new_ws._store = self._store
        new_ws.runtime.env.update(self._runtime.env)
        self._adopt_commands(new_ws)
        return new_ws

    def diff(self, a: str, b: str) -> WorkspaceDiff:
        """File-level changes between two commit ids: which
        workspace paths were added, removed and modified. Framework
        state — the cache, the stored conversation — is not a file and
        never appears, and ``modified`` holds the paths whose BYTES
        differ: a file re-saved with the content it already had is not
        a change, though the store's own key diff counts the write.

        Comparing two commits is a versioning question, so this needs
        ``caps.versioned`` and not ``caps.tags``: a name is one way to
        reach a commit, never what makes two of them comparable."""
        with self._lock:
            self._require_versioned("diff")
            return self._without_ignored(self._provider.diff(a, b))

    @property
    def ignore(self) -> tuple[str, ...]:
        """The embedder's ignore patterns, as passed (see
        :mod:`nontainer.ignore`). Paths outside the root and the app
        runtime's authoring output are ignored besides these."""
        return self._ignore.source

    @property
    def scratch(self) -> tuple[str, ...]:
        """The patterns of the paths that are written and never saved, as
        passed (see :mod:`nontainer.scratch`)."""
        return self._scratch_patterns.source

    def _lend_scratch(self, other: "Workspace", *, copy: bool = False) -> None:
        """Give ``other``, a session a piece of this one's work runs on,
        this one's scratch files: the same ones, or ones of its own that
        start the same."""
        mine, its = self._scratch, other._scratch
        if mine is None or its is None or not (mine.patterns and its.patterns):
            return
        its.files = mine.files.copy() if copy else mine.files
        temp = other._runtime._temp
        if temp is not None and mine.takes("/tmp/x"):
            # Its /tmp is its own, over the one these are in.
            for path in sorted(mine.files.names()):
                if not path.startswith("/tmp/"):
                    continue
                if self._provider.fs.isdir(path):
                    temp.makedirs(path[4:], exist_ok=True)
                else:
                    temp.write(path[4:], self._provider.fs.read(path))
        other._scratch_moved()

    def _scratch_moved(self) -> None:
        """The scratch files changed other than through this workspace:
        drop what its filesystem remembers, and have a guest's copy of
        the tree made again."""
        with self._lock:
            self._provider.fs.invalidate()
            self._mark_executor_stale()

    def _ignores(self, path: str) -> bool:
        """Whether ``path`` is never work: outside the root, authoring
        output, or matched by the embedder's patterns (see
        :mod:`nontainer.ignore`)."""
        from ..ignore import is_ignored

        return is_ignored(path, self._root, self._ignore, self._scratch_patterns)

    def _drop_ignored(self, paths: Iterable[str]) -> set[str]:
        """``paths`` less those :meth:`_ignores` names, as a set."""
        from ..ignore import drop_ignored

        return drop_ignored(paths, self._root, self._ignore, self._scratch_patterns)

    def _without_ignored(self, diff: WorkspaceDiff) -> WorkspaceDiff:
        """``diff`` less what is never work (see :meth:`_ignores`)."""
        return replace(
            diff,
            added=frozenset(self._drop_ignored(diff.added)),
            removed=frozenset(self._drop_ignored(diff.removed)),
            modified=frozenset(self._drop_ignored(diff.modified)),
        )

    def changed_since(self, ref: "str | Any") -> WorkspaceDiff:
        """What the files look like now versus at ``ref``.

        ``ref`` is a tag name — this session's own is tried first, then
        the store's, so ``ws.changed_since("v1")`` is the everyday
        spelling and a published store tag needs no extra argument — or
        a commit id, or a :class:`~nontainer.store.Ref`, whose commit is
        used. The comparison ends at the current head, so
        staged-but-uncommitted work is not in it (check :attr:`uncommitted`).

        A provider that versions without naming commits answers this
        too: the name lookup is what ``caps.tags`` gates, and without
        it the ref can only be a commit.
        """
        with self._lock:
            self._require_versioned("changed_since")
            name = getattr(ref, "commit", ref)
            info = None
            if self._provider.caps.tags:
                info = self._provider.tag_info(name, scope="session") or (
                    self._provider.tag_info(name, scope="store")
                )
            return self._without_ignored(
                self._provider.diff(info.id if info else name, self._provider.head)
            )

    # ------------------------------------------------------------------
    # power modes / lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        # A forked call still running lands on this workspace when it
        # ends, as a call running in place commits before close() gets
        # the lock, so it is waited out the same way (drain() ends it
        # first). Then its scratch session, closing and being deleted
        # through this workspace's store, which may be closed below.
        idle = getattr(self, "_calls_idle", None)
        if idle is not None:
            with idle:
                idle.wait_for(lambda: self._calls_running == 0)
        for settling in list(getattr(self, "_settling", ())):
            settling.join(timeout=60)
        with self._lock:  # don't close the provider mid-call
            if not self._closed:
                self._closed = True
                # The runtime first: it settles a pending sync and
                # releases the executor, and it is contracted not to
                # raise however badly a third-party executor behaves —
                # so the provider (a held kvgit store) always closes.
                self._runtime.close()
                if self._owned_scopes is not None:
                    try:
                        self._owned_scopes.close()
                    except Exception:
                        import warnings

                        warnings.warn(
                            "environment resource cleanup failed", RuntimeWarning
                        )
                # The attached states are workspaces of their own, held
                # only by this one: nothing else will close them.
                for held in self._attached.values():
                    try:
                        held.snapshot.close()
                    except Exception:  # noqa: BLE001 - closing the session wins
                        pass
                self._attached.clear()
                self._provider.close()
                # Last, after everything that reads through it.
                if self._owns_store and self._store is not None:
                    self._store.close()

    def drain(self, timeout: float = 10.0) -> DrainResult:
        """End this workspace as a job: drain its runtime, then close as
        :meth:`close` does, and return the drain's result.

        For a host that admits its next job only once the last has left
        nothing running; :meth:`Runtime.drain` says what is confirmed and
        on which executors. The order is the point. A call still running
        holds the lock :meth:`close` takes, so closing first would wait
        that call out, however long it is stuck. Draining first ends it
        with its worker, and the close then finds the lock free once the
        call has returned its error. A call running on a fork for this
        workspace (``Toolset(calls="fork")``) is drained the same way,
        and the close waits for it to land. Safe to call again, and
        after :meth:`close`.
        """
        try:
            return self._runtime.drain(timeout)
        finally:
            self.close()

    def __enter__(self) -> "Workspace":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    @property
    def _sandbox(self) -> Any:
        """Debug/test peephole into the LocalExecutor's default sandbox
        (the process-isolation tests kill its worker to exercise crash
        recovery). ``None`` for executors without one."""
        return getattr(self._runtime.executor, "_sandbox", None)

    def _check_open(self) -> None:
        if self._closed:
            raise WorkspaceError("Workspace is closed")

    def _refused_frozen(self, exc: PermissionError) -> str:
        """Turn a write refused by the executor itself into this call's
        result text — the shape ``terminal`` and ``run_python`` report
        every other failure in, since a refused tool call is a result
        and not a host error. An executor may write back on its own
        after the code ran (a guest's cache service is the case in
        hand), so the refusal can arrive as an exception rather than as
        something the sandbox caught. The executor's substrate is left
        marked stale, so the next call starts from the frozen tree
        again. Only frozen workspaces refuse this way; anything else is
        a real error and re-raises.
        """
        if not self._frozen:
            raise exc
        self._mark_executor_stale()
        return str(exc)

    def _check_writable(self, op: str) -> None:
        """Refuse a host-side write on a frozen workspace, up front.

        The tools that write by name — ``file_write``, ``file_edit``,
        ``put`` — say so before touching anything, because there is
        nothing partial to attempt. Writes that only *might* happen
        inside a shell command or python call are refused by the
        read-only filesystem instead, at the moment they occur."""
        if self._frozen:
            where = frozen_where(self._frozen_at, self._frozen_kind)
            raise NotSupportedError(
                f"frozen: this workspace is a snapshot{where}; it accepts no "
                f"writes, so {op} is not supported"
            )

    def _enter_cwd(self, cwd: str | None) -> str | None:
        """Move to where a call starts: ``cwd``, absolute or relative to
        the workspace root, or the root itself. Callers hold the lock,
        and pair a call that returns with :meth:`_leave_cwd`, passing it
        what this returned.

        Returns where :meth:`_leave_cwd` puts the filesystem back for a
        call nested inside another (a host object or a terminal command
        calling back into the workspace): the directory the enclosing
        call stood in. ``None`` for an outermost call, which goes back
        to the root.

        Raises :class:`NotADirectoryError` for a ``cwd`` that is not a
        directory, having moved nothing."""
        here = self._fs.getcwd()
        back = here if self._call_depth else None
        target = posixpath.normpath(posixpath.join(self._root, cwd or self._root))
        if here != target:
            if not self._fs.isdir(target):
                raise NotADirectoryError(f"cwd: no such directory: {cwd}")
            self._fs.chdir(target)
        self._call_depth += 1
        return back

    def _leave_cwd(self, back: str | None) -> str:
        """After a call: where it ended, with the filesystem moved back
        to ``back`` (what :meth:`_enter_cwd` returned): the enclosing
        call's directory for a nested call, so that call goes on where
        it stood; the root for an outermost one, where the next call
        starts. A nested call that removed the enclosing call's
        directory leaves that call at the root, wherever it ended."""
        self._call_depth -= 1
        ended = self._fs.getcwd()
        if back is not None and self._fs.isdir(back):
            if ended != back:
                self._fs.chdir(back)
            return ended
        if ended != self._root:
            try:
                self._fs.chdir(self._root)
            except (FileNotFoundError, NotADirectoryError):
                pass  # the call removed the root; the next call fails on it
        return ended

    def _claimed(self, value: Any) -> Any:
        """An artifact claim from the guest, resolved and verified.

        The envelope must be *only* the tag, its value a workspace
        relative path, and the file must be there. Anything else is the
        agent's own data: ``ui = {"cfg": {"__nt_artifact__": "nope"}}``
        stays a dict, on every rung.
        """
        from ..artifacts import ArtifactPath
        from ..dud_outputs import _CLAIM

        if not (isinstance(value, dict) and set(value) == {_CLAIM}):
            return None
        rel = value[_CLAIM]
        if not isinstance(rel, str) or rel.startswith("/") or ".." in rel:
            return None
        base = "" if self.root == "/" else self.root.rstrip("/")
        path = f"{base}/{rel}"
        try:
            if not self._fs.exists(path):
                return None
        except Exception:  # noqa: BLE001 - a VFS miss just means "not a claim"
            return None
        return ArtifactPath(path)

    @contextmanager
    def _one_commit(self):
        """Suppress nested commits for the duration of an operation.

        ``files.write`` commits, by design — it is a tool in its own
        right. But when the *workspace* writes on a call's behalf (``ui``
        artifacts), those writes belong to that call, not to a
        ``file_write`` of their own. Without this, materializing two
        rich values committed twice under the wrong tool and left
        ``result.commit`` None, which reads as "nothing was
        committed" while the head had in fact moved.
        """
        outer = self._defer_commits
        self._defer_commits = True
        try:
            yield
        finally:
            self._defer_commits = outer

    def _maybe_commit(self, tool: str) -> str | None:
        """Commit this call's staged changes. Returns the created
        commit's id, or None when nothing was committed (no changes,
        autocommit off, unversioned provider, or a nested write
        inside an operation that will commit for itself)."""
        if self._defer_commits or nested_command(self):
            return None
        if self._autocommit and self._provider.dirty:
            return self._provider.commit(info={"tool": tool})
        return None

    def _absorb_executor_diff(self) -> _Absorbed:
        """Land a remote executor's staged writes in the provider,
        BEFORE the commit flow — so the normal atomic commit and
        ``result.commit`` semantics apply unchanged whichever
        executor produced the writes. ``None`` (LocalExecutor always;
        a remote executor after a read-only call) costs nothing and
        dirties nothing. Callers hold the lock.

        This is also where a frozen workspace's refusal has to hold for
        executors that run against their own substrate: a guest writes
        to its own tree and reports the harvest afterwards, so nothing
        earlier in the call could have stopped it. A non-empty harvest
        is DROPPED, the executor is marked stale so the next execution
        re-pushes the frozen tree over what the guest did, and the
        message comes back for the caller to put on the result — the
        same shape a torn call uses, and the same refusal the local
        read-only filesystem raises in-process. The message rides back
        on an :class:`_Absorbed`, whose ``landed`` tells the caller
        whether anything still has to be committed.

        An attachment and a read-only mount are refused here too, for
        the same reason and with one difference: each covers part of
        the tree rather than all of it, so the harvest is split at
        their points instead of dropped whole (see
        :meth:`_readonly_refusal`).
        """
        d = self._runtime.diff()
        if d is None:
            return _Absorbed()
        if self._frozen:
            if not (d.writes or d.deletes):
                return _Absorbed()  # a read-only call on a snapshot
            self._mark_executor_stale()
            return _Absorbed(
                f"{_frozen_message(self._frozen_at, self._frozen_kind)}; this "
                "call's writes were "
                "made in the executor's own tree and have been discarded"
            )
        refused = self._view_refusal(d)
        if refused is not None:
            # Decided before anything is applied: a guest harvests a
            # whole call at once, and half-applying it would leave work
            # behind from a call that is about to read as refused.
            self._mark_executor_stale()
            return _Absorbed(refused)
        writes, deletes, refusal = self._readonly_refusal(d.writes, d.deletes)
        from ..executor import _apply_diff

        _apply_diff(self._fs, writes, deletes)
        return _Absorbed(refusal, bool(writes or deletes))

    @property
    def mount_points(self) -> tuple[str, ...]:
        """Absolute paths of mounts and attachments outside versioned storage."""
        return tuple(self._mount_points())

    def _mount_points(self) -> dict[str, str | None]:
        """Every point mounted into the composed filesystem, mapped to
        the name a refusal calls it by — or None where the mount takes
        writes.

        Three kinds mount: an attachment (another session's frozen
        state, read-only by definition), a ``Mount`` declared
        ``readonly`` (a host directory this session may only read), and
        a writable ``Mount``. A rung that executes against the composed
        filesystem refuses a write to a read-only one where the write
        happens; a rung that runs against a tree of its own asks here
        instead, so one answer covers every kind.

        The writable points are in the answer too, rather than left
        out as the ones with nothing to refuse: a mount table may nest
        a writable directory inside a read-only one, and the
        composition routes a write by the most specific point that
        covers it. A lookup holding only the read-only points would
        match the parent and refuse a write the filesystem itself
        accepts. Attachments are applied last because they compose
        over the mounts: a path under one reaches the attachment.
        """
        points: dict[str, str | None] = {
            point: ("read-only mount" if mount.readonly else None)
            for point, mount in self._settings.mounts.items()
        }
        points.update({point: "attachment" for point in self._attached})
        return points

    def _readonly_refusal(
        self, writes: Mapping[str, bytes], deletes: Iterable[str]
    ) -> tuple[Mapping[str, bytes], tuple[str, ...], str | None]:
        """An executor's harvest, split at the read-only points:
        ``(writes, deletes, message)``.

        An attachment is a frozen state and a read-only mount is a
        host directory the session may only read, so a rung that
        executes against the workspace filesystem refuses a write to
        either where the write happens. A rung with a tree of its own
        holds an ordinary copy there and the write succeeds in the
        guest, so the rule is applied to the harvest instead: paths
        inside a read-only point are dropped and named in a message
        for the caller to put on the result, while the rest of the
        call's writes land — a point covers one directory, and
        refusing the writes beside it would punish work the rule has
        nothing to say about. Which point a path belongs to is the
        most specific one over it, the one the composition would have
        routed the write to, so a writable mount nested inside a
        read-only one keeps taking writes. The executor is marked stale so its next
        execution rebuilds that directory from the attachment (or the
        host directory) rather than keeping what the guest wrote
        there.
        """
        points = self._mount_points()
        if not any(points.values()):
            return writes, tuple(deletes), None
        kept: dict[str, bytes] = {}
        kept_deletes: list[str] = []
        refused: list[tuple[str, str, str, str]] = []
        for rel, data in writes.items():
            path = "/" + rel.lstrip("/")
            kind, point = self._refusing_point(path, points)
            if kind is None:
                kept[rel] = data
            else:
                refused.append((path, "write", point, kind))
        for rel in deletes:
            path = "/" + rel.lstrip("/")
            kind, point = self._refusing_point(path, points)
            if kind is None:
                kept_deletes.append(rel)
            else:
                refused.append((path, "remove", point, kind))
        if not refused:
            return writes, tuple(deletes), None
        self._mark_executor_stale()
        clauses = "; ".join(
            f"{op}() modifies the filesystem, and {path} is inside the "
            f"{kind} at {point}"
            for path, op, point, kind in sorted(refused)
        )
        kinds = {kind for _, _, _, kind in refused}
        outside = f"the {kinds.pop()}" if len(kinds) == 1 else "them"
        return (
            kept,
            tuple(kept_deletes),
            f"Read-only filesystem: {clauses}. Those changes were made in "
            f"the executor's own tree and have been discarded; writes "
            f"outside {outside} landed.",
        )

    @staticmethod
    def _refusing_point(
        path: str, points: Mapping[str, str | None]
    ) -> tuple[str | None, str]:
        """What refuses a write to ``path``: ``(kind, point)``, with
        ``kind`` None when nothing does.

        The verdict belongs to the most specific point over the path —
        the one the composition routes the write to — so a writable
        mount under a read-only one answers for what it covers, and a
        read-only point under a writable mount answers for its own.
        """
        point = _point_over(path, points)
        if point is None:
            return None, ""
        return points[point], point

    def _view_refusal(self, d: Any) -> str | None:
        """The view's write rule against an executor's harvest.

        The local rung enforces it where the write happens, in the
        filesystem the sandbox holds. A guest rung writes into a tree
        of its own and reports afterwards, so the same rule is applied
        here to the same effect — including the case a guest can even
        reach it in, which is recreating by name a path its narrowed
        tree was never given.
        """
        if self._view_fs is None:
            return None
        for rel in (*d.writes, *d.deletes):
            reason = self._view_fs.refuse_reason("/" + rel.lstrip("/"))
            if reason is not None:
                return (
                    f"{reason} This call's writes were made in the "
                    "executor's own tree and have been discarded"
                )
        return None

    def _absorb_or_unwind(self, was_dirty: bool) -> _Absorbed:
        """:meth:`_absorb_executor_diff`, honoring the torn-call
        contract — and passing through its refusals, which reach the
        caller by the same route (a message on an errored result)
        because they are the same kind of news: some or all of the call
        did not land.

        The torn-call contract: ``HarvestLost`` means the guest died between a
        successful exec and its write harvest — the call's fs writes
        are unrecoverable while its cache write-backs may already sit
        in provider staging. Returns an error message for the result
        (the call must not read as a success), after unwinding what can
        be unwound: staging that was clean at call entry holds only
        this call's effects, so ``discard`` restores exact pre-call
        state (the call observably happened zero times). Dirty-at-entry
        staging (autocommit off, prior host writes) holds earlier
        work that is not ours to drop — leave it, and say so."""
        from ..executor import HarvestLost

        try:
            return self._absorb_executor_diff()
        except HarvestLost as e:
            # Nothing landed either way, so nothing of this call's is
            # waiting for a commit: the writes died in the guest, and
            # what entry-dirty staging holds is earlier work that is
            # not ours to commit under this call's name.
            if not was_dirty:
                try:
                    self._provider.discard()
                    # No executor.sync(): entry-clean staging held only
                    # cache write-backs (fs writes never arrived), and
                    # cache rides the live kv plane, not the pushed
                    # tree — the recovered guest is already consistent.
                    return _Absorbed(
                        f"{e}; this call's staged changes were rolled back"
                    )
                except Exception:
                    pass
            return _Absorbed(
                f"{e}; WARNING: this call's cache write-backs may remain "
                "staged and would ride the next commit"
            )

    def _absorb_before_verb(self, verb: str) -> dict | None:
        """Harvest + absorb guest writes before a hostcall-dispatched
        verb (ws-git, ws-curl, ws-pytest): the guest tree may hold writes this
        script made before invoking the verb, and the provider doesn't
        see them until harvest (which runs after exec returns).

        Returns an error triple to dispatch instead, or ``None`` to
        proceed. A failure absorbs AFTER the guest baseline advanced
        (rebase rides the harvest), so the triple alone would let the
        outer call commit partials as a routine success: the guest
        is flagged for rematerialization and the message is stashed
        for :meth:`terminal`, which unwinds like a torn call instead.
        """
        try:
            torn = self._absorb_or_unwind(self._provider.dirty).refusal
        except Exception as e:  # noqa: BLE001 — honest triple, below
            self._mark_executor_stale()
            self._pending_sync_error = f"mid-call sync failed: {e}"
            return {
                "stdout": "",
                "stderr": f"{verb}: mid-call sync failed: {e}",
                "exit_code": 1,
            }
        if torn is not None:
            return {"stdout": "", "stderr": f"{verb}: {torn}", "exit_code": 1}
        return None


def workspace(
    session: str,
    *,
    store: str | Path | None = None,
    create: bool = True,
    backend: Literal["kvgit", "agentfs"] = "kvgit",
    provider: WorkspaceProvider | None = None,
    python: PythonConfig | None = None,
    mounts: Mapping[str, Mount] | None = None,
    commands: Mapping[str, Callable[..., Any]] | None = None,
    cache: bool = True,
    autocommit: bool = True,
    max_observation: int = 32_000,
    executor_factory: "Callable[[], Executor] | None" = None,
    root: str | None = None,
    ignore: "Iterable[str] | None" = None,
    scratch: "Iterable[str] | None" = None,
    profile: Profile | None = None,
    memory: bool = False,
    schedule_min_interval: int = 60,
    chunk_files_at: int | None = None,
) -> Workspace:
    """Build a session's :class:`Workspace` (the one-liner entry point).

    The ``schedule_min_interval`` argument sets the workspace ``@every``
    minimum in seconds on the underlying store. ``chunk_files_at``
    opts into chunking workspace files of at least that many bytes on
    the built-in kvgit store. See :class:`Store` for compatibility.

    Sugar for ``Store(store, backend=backend).open(session, ...)``, and
    the shortest way in when a caller has one session in mind. Reach
    for :class:`~nontainer.store.Store` directly when the store itself
    is the subject — listing sessions, deleting one, store-scoped tags.

    Session resolution by backend:

    - ``"kvgit"``: one shared store at ``store`` (default
      ``~/.nontainer``); ``session`` is a branch. Forks share storage.
    - ``"agentfs"``: ``store/<session>.db``, one AgentFS file per
      session (unversioned spike).

    ``provider`` overrides ``backend``/``store`` entirely (bring your
    own substrate) — the same substitution
    ``Store(provider_factory=...)`` makes, for one session.
    ``session`` is validated against ``SESSION_ID_RE`` in all paths.

    ``executor_factory`` selects the execution backend for this session
    and every fork of it (default: the in-process ``LocalExecutor``).
    Pass ``lambda: DudExecutor()`` to run on a real machine — see
    ``nontainer.executor_dud`` and its ``[dud]`` extra.

    ``root`` is the workspace root — the absolute VFS path agent code
    sees its files under (default ``/workspace``; see
    :attr:`Workspace.root`). One value per session, inherited by
    forks.

    ``ignore`` is the embedder's ``.gitignore``: patterns for what is
    never work, besides everything outside the root (see
    :mod:`nontainer.ignore`). Inherited by forks.

    ``scratch`` names the folders whose files are never saved
    (``["tmp/"]``): they are held in memory, and gone when the workspace
    closes (see :mod:`nontainer.scratch`). Inherited by forks, which
    start with none of the files.

    ``profile`` bundles ``python``, ``mounts``, ``commands``,
    ``executor_factory``, ``root`` and ``ignore``, plus environment
    variables, as one value (:class:`Profile`); passing it with any of
    those six is refused.

    ``memory=True`` builds the store in memory
    (``Store(memory=True)``): nothing touches disk, and closing the
    workspace discards it. For scratch worlds and tests. It refuses
    ``store`` and ``provider``, which say where state lives.

    Every keyword :meth:`Store.open` takes is taken here and forwarded
    on both paths, so a setting is never reachable only by switching
    construction APIs; a test holds the two signatures together.
    """
    from ..protocol import validate_session_id
    from ..store import Store

    if memory and provider is not None:
        raise ValueError(
            "memory=True keeps state in this process, so provider= has "
            "nowhere to apply: pass one or the other"
        )
    if provider is None:
        ws = Store(
            store,
            backend=backend,
            memory=memory,
            schedule_min_interval=schedule_min_interval,
            chunk_files_at=chunk_files_at,
        ).open(
            session,
            create=create,
            python=python,
            mounts=mounts,
            commands=commands,
            cache=cache,
            autocommit=autocommit,
            max_observation=max_observation,
            executor_factory=executor_factory,
            root=root,
            ignore=ignore,
            scratch=scratch,
            profile=profile,
        )
        # The store was built for this one workspace and nothing else
        # holds it, so the workspace owns it: closing the workspace
        # closes the store, and with it the backend.
        ws._owns_store = True
        return ws
    # A ready provider is one session's substrate, already built. It
    # goes in as the factory's answer for every id, and the id is
    # validated here rather than in Store.open, which leaves naming to
    # whatever the factory brings.
    validate_session_id(session)
    return Store(
        store,
        backend=backend,
        provider_factory=lambda _: provider,
        chunk_files_at=chunk_files_at,
        schedule_min_interval=schedule_min_interval,
    ).open(
        session,
        create=create,
        python=python,
        mounts=mounts,
        commands=commands,
        cache=cache,
        autocommit=autocommit,
        max_observation=max_observation,
        executor_factory=executor_factory,
        root=root,
        ignore=ignore,
        scratch=scratch,
        profile=profile,
    )
