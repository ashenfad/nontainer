"""Store: what outlives a session.

A :class:`Workspace` is one session's world. A :class:`Store` is the
place those sessions live in — the kvgit store, the directory of
per-session trees, the folder of AgentFS db files — and it owns the
verbs that are about the *set* of sessions rather than about any one
of them: opening and listing them, forking one into another,
resolving a ref to a frozen state, deleting one, sweeping storage
nothing reaches any more, the store-scoped tags that deliberately
survive the session that made them, and the publications
(``publish``/``unpublish``) an app is served from.

Those verbs used to be module functions (``nontainer.workspace``,
``nontainer.delete_workspace``) or methods grafted onto a session
handle (``ws.tag(..., scope="store")``). Naming the object makes the
split visible: session-level state is on ``Workspace``, store-level
state is here, and a caller can tell which is which by where the verb
lives.

``nontainer.workspace(session, ...)`` remains, as sugar for
``Store(...).open(session, ...)``.
"""

from __future__ import annotations

import os
import re
import threading
import time
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from ..errors import NotSupportedError, WorkspaceError
from ..protocol import (
    SESSION_ID_RE,
    SHORT_ID_RE,
    StoreProvider,
    TagInfo,
    WorkspaceProvider,
    expand_commit,
    not_on_session,
    validate_session_id,
)
from .changes import _Changes
from .layout import (
    _ANCHOR_BRANCH,
    _PUB_BRANCH_PREFIX,
    _RESERVED_BRANCH_PREFIXES,
    _RESERVED_BRANCHES,
    KV_ENV,
    Backend,
    _backend_for,
    _check_frozen_mounts,
    _check_frozen_settings,
    _disk_backend,
    _recorded_ignore,
    _workspace_repo,
)
from .publications import _Publishing
from .refs import Ref, StoreTags

if TYPE_CHECKING:
    from ..calltable import CallTable
    from ..inbox import Inbox
    from ..migrate import LayoutMigration
    from ..protocol import Executor
    from ..schedule_specs import ScheduleError, ScheduleSpec
    from ..traces import TraceSource
    from ..workspace import Mount, Profile, PythonConfig, Workspace


class Store(_Publishing, _Changes):
    """Where sessions live, and everything that outlives one of them.

    Args:
        path: The store directory. ``None`` means ``~/.nontainer``,
            the same default :func:`nontainer.workspace` has always
            had. Each backend lays out its own tree underneath: kvgit
            keeps one shared store at ``<path>/kvgit`` with a branch
            per session, and ``agentfs`` keeps ``<path>/<session>.db``.
        backend: Which substrate the sessions live on.
        kv: Where a ``"kvgit"`` store keeps its data: a kvgit
            ``KVStore`` (``kvgit.kv.postgres.Postgres(...)``, say), or a
            PostgreSQL URL (``postgresql://...``; needs the ``postgres``
            extra). ``None`` reads the ``NONTAINER_KV`` environment
            variable, and with that unset keeps the data on disk under
            ``<path>/kvgit``. A PostgreSQL URL's table is
            ``NONTAINER_KV_TABLE`` (default ``kvgit``). The store opens
            the backend once, on first use, and every session and verb
            shares it. :meth:`close` closes a backend the store built
            (from a URL, or on disk); a ``KVStore`` passed here stays
            yours to close. The publication registry is kept in that
            backend too, so every process and host sharing it shares
            the registry.
        chunk_files_at: Opt into chunked writes for kvgit workspace files
            at least this many bytes long (minimum 1024). The default,
            ``None``, keeps writing plain pickles. Upgrade every reader
            before enabling. Existing history stays in its original format.
        provider: A caller-owned StoreProvider for opening sessions,
            discovering heads and resolving frozen session snapshots.
            Operations requiring a built-in layout remain unavailable.
        provider_factory: Bring your own substrate — a callable taking
            a session id and returning a
            :class:`~nontainer.protocol.WorkspaceProvider`. When given
            it replaces ``backend``/``path`` for :meth:`open`, and the
            store-level verbs (:meth:`sessions`, :meth:`delete`,
            :meth:`clean`, :attr:`tags`) refuse: the layout is the
            factory's business, and guessing it would be worse than
            saying so.
        memory: Keep everything in this process's memory and nothing on
            disk: the sessions, their history, and the publication
            registry. The data lives as long as this ``Store`` object
            does; :meth:`close` releases the repository handle but not
            the data. For scratch worlds and tests. ``path``, ``kv`` and
            ``provider_factory`` each say where state lives, so each is
            refused alongside it, and only the ``"kvgit"`` backend has a
            memory form. ``NONTAINER_KV`` is not consulted.
        schedule_min_interval: Minimum whole seconds between workspace
            ``@every`` occurrences (default 60). Use the same value on
            each host reading or executing the store's schedule files.
            App schedules have their own policy.
        traces: How this store reads a stored conversation, by the name
            of the harness that wrote it: ``{"agno": AgnoTraces()}``.
            Each is a :class:`~nontainer.traces.TraceSource`. A session's
            conversation index names its harness, so one store can trace
            sessions from several. A conversation whose harness has no
            source here has no trace: ``ws.files.attach(...,
            trace=True)`` refuses it. Nothing by default.
    """

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        backend: Backend = "kvgit",
        kv: Any = None,
        chunk_files_at: int | None = None,
        provider: StoreProvider | None = None,
        provider_factory: "Callable[[str], WorkspaceProvider] | None" = None,
        memory: bool = False,
        traces: "Mapping[str, TraceSource] | None" = None,
        schedule_min_interval: int = 60,
    ) -> None:
        if type(schedule_min_interval) is not int or schedule_min_interval < 1:
            raise ValueError(
                "schedule_min_interval must be a positive whole number of seconds"
            )
        if chunk_files_at is not None:
            if type(chunk_files_at) is not int or chunk_files_at < 1024:
                raise ValueError(
                    "chunk_files_at must be an integer of at least 1024 bytes"
                )
            if (
                backend != "kvgit"
                or provider is not None
                or provider_factory is not None
            ):
                raise ValueError("chunk_files_at requires the built-in kvgit store")
        self._chunk_files_at = chunk_files_at
        self._schedule_min_interval = schedule_min_interval
        for harness, source in (traces or {}).items():
            if not callable(getattr(source, "read", None)):
                raise TypeError(
                    f"traces[{harness!r}] is not a trace source: it needs a "
                    "read(body) method returning a TraceRun"
                )
        self._traces: Mapping[str, TraceSource] = MappingProxyType(dict(traces or {}))
        if provider is not None and (
            path is not None
            or kv is not None
            or provider_factory is not None
            or memory
            or backend != "kvgit"
        ):
            raise ValueError(
                "provider supplies its own storage. Omit path, kv, provider_factory, "
                "memory=True and non-default backend."
            )
        if memory:
            given = [
                name
                for name, value in (
                    ("path", path),
                    ("kv", kv),
                    ("provider_factory", provider_factory),
                )
                if value is not None
            ]
            if given:
                raise ValueError(
                    f"memory=True keeps state in this process, so {', '.join(given)} "
                    "has nowhere to apply: pass one or the other"
                )
            if backend != "kvgit":
                raise ValueError(
                    f"memory=True needs the 'kvgit' backend, not {backend!r}: "
                    "agentfs keeps each session in a file"
                )
        self._memory = memory
        # The in-memory backend, built on first use and kept for the
        # Store's lifetime, so closing the repository (which a Memory
        # backend survives) and reopening it finds the same data.
        self._memory_backend: Any = None
        self._path: Path | None = (
            None
            if memory or provider is not None
            else Path(path).expanduser()
            if path
            else Path.home() / ".nontainer"
        )
        if backend == "dir":
            raise ValueError(
                "the 'dir' backend was removed in nontainer 0.8.3: use the "
                "default 'kvgit' backend (on disk, or PostgreSQL with kv=), "
                "or 'agentfs'"
            )
        self._backend = "custom" if provider is not None else backend
        self._store_provider = provider
        self._provider_factory = provider_factory
        self._kv = kv
        # The one kvgit repository every session and verb of this store
        # shares, opened on first use: one pool of connections to a
        # networked backend rather than one per call.
        self._kvgit: Any = None
        self._kvgit_lock = threading.Lock()
        # GC can run inside the backend's own lock. Reap abandoned snapshot
        # holds on the next capture or store close, never in a finalizer.
        self._snapshot_holds: dict[weakref.ReferenceType[Any], ExitStack] = {}
        # Whether the store built the backend under that repository (from
        # a URL, or on disk) and so closes it. A KVStore handed in as
        # ``kv=`` stays the caller's.
        self._owns_backend = False
        # The publication registry's stored bytes for a provider_factory
        # store, which has no backend of its own to keep it in: it lives
        # for as long as this Store object does. Every other kvgit store
        # keeps it in its backend, beside the branches and tags it
        # indexes (see _REGISTRY_KEY).
        self._memory_registry: bytes | None = None
        # ...and since nothing else can reach those bytes, the
        # compare-and-swap on them is a lock of this object's own.
        self._memory_registry_lock = threading.Lock()
        # Whether a registry file an earlier release kept in ``path``
        # has been looked for and imported (see
        # _import_legacy_registry).
        self._registry_imported = False

    # ------------------------------------------------------------------
    # identity
    # ------------------------------------------------------------------

    @property
    def provider(self) -> StoreProvider:
        """Low-level session access for adapters. Close each returned handle.
        A legacy provider_factory only supports Store.open()."""
        if self._store_provider is not None:
            return self._store_provider
        self._require_own_layout("provider")
        return _BuiltinStoreProvider(self)

    @property
    def path(self) -> Path | None:
        """The store directory. Layout underneath is the backend's.
        ``None`` for a memory store or a supplied StoreProvider."""
        return self._path

    @property
    def memory(self) -> bool:
        """Whether this store keeps everything in memory (see the
        ``memory`` argument)."""
        return self._memory

    @property
    def backend(self) -> str:
        return self._backend

    @property
    def schedule_min_interval(self) -> int:
        """Minimum workspace ``@every`` interval in seconds for this host."""
        return self._schedule_min_interval

    @property
    def supports_schedules(self) -> bool:
        """Whether this store has versioned definitions and shared fire records."""
        return self._backend == "kvgit" and self._provider_factory is None

    @property
    def traces(self) -> "Mapping[str, TraceSource]":
        """The trace sources this store was given, by harness name (see
        the ``traces`` argument). Read-only."""
        return self._traces

    @property
    def repo(self) -> Any:
        """The kvgit ``Repo`` this store's sessions live in (host-side
        power tool): opened on first use, shared by every session and
        verb of this store, and closed by :meth:`close`. kvgit stores
        only."""
        self._require_own_layout("repo")
        self._require_kvgit("repo")
        return self._kvgit_repo(create=True)

    def __repr__(self) -> str:
        if self._store_provider is not None:
            return f"Store(provider={self._store_provider!r})"
        if self._provider_factory is not None:
            return f"Store(provider_factory={self._provider_factory!r})"
        if self._memory:
            return "Store(memory=True)"
        return f"Store({str(self._path)!r}, backend={self._backend!r})"

    # ------------------------------------------------------------------
    # sessions
    # ------------------------------------------------------------------

    def open(
        self,
        session: str,
        *,
        create: bool = True,
        python: "PythonConfig | None" = None,
        mounts: "Mapping[str, Mount] | None" = None,
        commands: Mapping[str, Callable[..., Any]] | None = None,
        cache: bool = True,
        autocommit: bool = True,
        max_observation: int = 32_000,
        executor_factory: "Callable[[], Executor] | None" = None,
        root: str | None = None,
        ignore: "Iterable[str] | None" = None,
        scratch: "Iterable[str] | None" = None,
        profile: "Profile | None" = None,
    ) -> "Workspace":
        """Open (or create) a session's :class:`Workspace`.

        On kvgit and with a StoreProvider, create=False only opens an
        existing session, including when deletion races this open. By
        default a new id starts an empty session and an existing id resumes
        it. ``session`` is validated against ``SESSION_ID_RE`` unless
        this store was built with a ``provider_factory``, which brings
        its own naming rules.

        ``profile`` is the session's profile as one value
        (:class:`~nontainer.workspace.Profile`): it stands in for
        ``python``, ``mounts``, ``commands``, ``executor_factory``,
        ``root`` and ``ignore``, and passing it with any of them is
        refused. Its ``variables`` are applied to ``ws.runtime.env``.

        ``executor_factory`` selects the execution backend for this
        session and every fork of it (default: the in-process
        ``LocalExecutor``). Pass ``lambda: DudExecutor()`` to run on a
        real machine — see ``nontainer.executor_dud`` and its ``[dud]``
        extra.

        ``root`` is the workspace root — the absolute VFS path agent
        code sees its files under (default ``/workspace``). One value
        per session, inherited by forks.

        ``ignore`` is the embedder's ``.gitignore``: patterns for what
        is never work, besides everything outside the root (see
        :mod:`nontainer.ignore`). Inherited by forks.

        ``scratch`` names the folders whose files are never saved
        (``["tmp/"]``): they are held in memory, and gone when the
        workspace closes (see :mod:`nontainer.scratch`). Inherited by
        forks, which start with none of the files. It is no part of a
        ``profile``.

        A session whose head was written before monkeyfs 0.1.10 is
        refused with :class:`~nontainer.errors.LegacyLayoutError`, which
        names the :meth:`migrate_layout` call that fixes it.
        """
        from ..errors import LegacyLayoutError
        from ..workspace import Workspace, _profile_fields

        fields = _profile_fields(
            profile,
            python=python,
            mounts=mounts,
            commands=commands,
            executor_factory=executor_factory,
            root=root,
            ignore=ignore,
        )
        provider = self._session_provider(session, create=create)
        try:
            ws = Workspace(
                provider,
                cache=cache,
                autocommit=autocommit,
                max_observation=max_observation,
                scratch=scratch,
                **fields,
            )
        except LegacyLayoutError as e:
            provider.close()
            raise e.for_store(self) from None
        except BaseException:
            if self._store_provider is not None:
                provider.close()
            raise
        ws._store = self
        if profile is not None:
            ws.runtime.env.update(profile.variables)
        return ws

    def fork(
        self,
        src: str,
        dst: str,
        *,
        at: str | None = None,
        inherit: str = "full",
        paths: "Iterable[str] | str | None" = None,
        **open_kwargs: Any,
    ) -> "Workspace":
        """Branch ``src`` into a new session ``dst`` and open it.

        :meth:`Workspace.fork` for host code that has no workspace open
        — a scheduler seeding a delegate, a script branching a session
        it never has to run. Same semantics, keyword for keyword (a
        fork point is a commit; ``inherit`` decides the conversation;
        ``paths`` narrows the view), and the same refusal on a
        substrate that cannot fork cheaply.

        The source is opened only to fork it and is closed again, so
        nothing is left holding it. ``open_kwargs`` are
        :meth:`open`'s, applied to the workspace this returns.

        A lineage shares one workspace root, so ``root`` (when given,
        directly or as ``profile.root``) opens the SOURCE too: ``paths`` is
        normalized against the root the child will use, and a view
        recorded against some other root would name paths the child
        cannot see.
        """
        from ..workspace import _profile_fields

        # A profile passed with one of its own fields is refused here,
        # before the destination branch exists: the final open refuses
        # it too, but by then the fork would already be on the store.
        fields = _profile_fields(
            open_kwargs.get("profile"),
            **{
                name: open_kwargs.get(name)
                for name in (
                    "python",
                    "mounts",
                    "commands",
                    "executor_factory",
                    "root",
                    "ignore",
                )
            },
        )
        source = self.open(src, root=fields["root"])
        try:
            child = source.fork(dst, at=at, inherit=inherit, paths=paths)
            # Its provider shares the source's store handle, which goes
            # away with the source; the branch is what matters, and it
            # is reopened below on a handle of its own.
            child.close()
        finally:
            source.close()
        return self.open(dst, **open_kwargs)

    def sessions(self) -> list[str]:
        """Every session id present on the store, sorted.

        Reserved names are not sessions and never appear: kvgit's
        ``refs/tags/`` tag refs, anything under the ``@`` store
        namespace (a publication's branch, the store's own read
        anchor), and the ``__void__`` branch older versions minted
        during teardown. Anything else that is shaped like a
        session id is one — including branches a caller made itself
        (a published snapshot, say), because from the store's side
        that is exactly what they are.
        """
        if self._store_provider is not None:
            return sorted(self._store_provider.heads())
        self._require_own_layout("sessions")
        base = self._path
        if self._backend == "kvgit":
            names: Iterable[str] = self._branches()
        elif self._backend == "agentfs":
            # A session is one db FILE; anything else in the directory
            # (an embedder's own files, a stray note) is not a session.
            names = (
                (p.stem for p in base.glob("*.db") if p.is_file())
                if base.is_dir()
                else ()
            )
        else:
            raise ValueError(f"Unknown backend: {self._backend!r}")
        return sorted(n for n in names if self._is_session_name(n))

    def exists(self, session: str) -> bool:
        """Whether this session has state on the store. A session that
        was never opened, or one that was deleted, is absent — opening
        it would create it."""
        if self._store_provider is not None:
            return session in self._store_provider.heads()
        return session in set(self.sessions())

    def delete(
        self,
        sessions: str | Iterable[str],
        *,
        min_age: float = 3600,
        expect_generation: str | None = None,
        expect_head: str | None = None,
    ) -> bool | None:
        """Delete one or more sessions' entire stored state.

        Custom providers may support a single conditional deletion.
        Both supplied guards must match atomically. Returns True on
        removal and False on mismatch or absence. Ordinary deletion
        returns None. Unsupported guards raise NotSupportedError.

        The teardown counterpart to :meth:`open`, resolving the same
        per-backend layout:

        - ``"kvgit"``: deletes the named branches from the store's kvgit
          backend, and with each branch the session-scoped tags it owns
          (everything under ``<session>/``), its shared inbox and its
          call table. Store-scoped
          tags are left alone: that scope exists so a publication can
          outlive the session that made it, and its commits stay
          reachable through the tag even once every branch that reached
          them is gone.
        - ``"agentfs"``: unlinks the ``<path>/<session>.db`` files.

        Plural because a caller often owns more than one session per
        logical one (the scratch and delegate sessions forked from it, a
        batch cleanup). ``sessions`` may be a single id or any iterable
        of ids. Deleting a name that doesn't exist is a no-op; so is
        deleting from a store that was never created — teardown is
        idempotent.

        **Sessions only.** Every name must be a session id, checked
        before any of them reaches the backend, so one rule covers
        every branch the store keeps for itself: no session id may
        begin with ``@``, so nothing under ``@store/`` — a
        publication's branch, the read anchor — can be named here. A
        publication is removed with :meth:`unpublish`, which drops its
        tag and its branch together and keeps the registry in step.

        ``min_age`` is the orphan sweep's grace period in seconds
        (kvgit only): commits younger than this are left alone, so a
        concurrent writer mid-commit is never swept out from under.
        The other backends delete whole files and have nothing to
        sweep.

        This is a store-level operation, not a live-session one: close
        any open :class:`Workspace` on these sessions first. Nothing
        stops a delete under an open one, and that workspace's next
        commit then fails — its branch is gone. It does not touch
        anything a caller keeps *beside* the workspace store (an app's
        own db files, transcripts) — that bookkeeping is the caller's.
        """
        guarded = expect_generation is not None or expect_head is not None
        if guarded and not isinstance(sessions, str):
            raise ValueError("Conditional deletion requires one session name")
        if guarded and self._store_provider is None:
            raise NotSupportedError("This backend cannot condition session teardown")
        names = {sessions} if isinstance(sessions, str) else set(sessions)
        self._require_session_names(names)
        if self._store_provider is not None:
            remove = self._extension("delete")
            for name in names:
                removed = remove(
                    name,
                    expect_generation=expect_generation,
                    expect_head=expect_head,
                    min_age=min_age,
                )
                if guarded:
                    return removed
            return None
        self._require_own_layout("delete")
        if self._backend == "kvgit":
            from ..providers.kvgit import KvgitProvider

            repo = self._kvgit_repo()
            if repo is not None:
                KvgitProvider.delete_in(repo, names, min_age=min_age)
                from ..calltable import drop_shared as drop_calls
                from ..inbox import drop_shared as drop_inboxes

                drop_inboxes(repo.store, names)
                drop_calls(repo.store, names)
                from ..schedule_registry import drop_shared as drop_schedules

                drop_schedules(repo.store, names)
        elif self._backend == "agentfs":
            from ..providers.agentfs import AgentFSProvider

            AgentFSProvider.delete(self._path, names)
        else:
            raise ValueError(f"Unknown backend: {self._backend!r}")

    def inbox(
        self, session: str, *, root: str | None = None, **settings: Any
    ) -> "Inbox":
        """The session's shared inbox: notes for its agent that every
        process and host on this store sees, and that outlive them.

        Kept in the store's kvgit backend beside its branches and
        outside every one of them, so restoring the session to an
        earlier commit unsends nothing; deleting the session deletes
        its inbox. A fork starts with an empty one. ``settings`` are
        :class:`~nontainer.inbox.Inbox`'s (``frame``, ``on_delivered``,
        ``settled_ttl``), which belong to the object returned rather
        than to the notes. Each call returns a new object on the same
        notes, with an attempt of its own (``ws.inbox()`` keeps one per
        workspace).

        A custom StoreProvider can supply a generation-bound inbox_store.
        Otherwise this needs the store's own kvgit layout. An
        ``agentfs`` store, or one built with a ``provider_factory``,
        raises :class:`~nontainer.NotSupportedError`; use an in-memory
        ``Inbox()``, or one over an :class:`~nontainer.inbox.InboxStore`
        of your own.
        """
        from ..inbox import Inbox, KvInboxStore

        if self._store_provider is not None:
            return self._provider_inbox(session, **settings)
        kv = self._shared_kv("inbox", session, "shared inbox", "an in-memory Inbox()")

        def schedule_origins():
            if not self.exists(session):
                return set()
            _, specs, errors = self.schedules(session, root=root)
            return specs.keys() | errors.keys()

        settings.setdefault("schedule_origins", schedule_origins)
        return Inbox(store=KvInboxStore(kv, session), **settings)

    def _live_generation(self, session: str) -> str:
        validate_session_id(session)
        with closing(self.provider.open(session, create=False)) as handle:
            token = getattr(handle, "generation", None)
            if (
                handle.frozen
                or handle.session != session
                or not isinstance(token, str)
                or not token
            ):
                raise NotSupportedError(
                    "Shared records require a live session generation"
                )
            return token

    def _provider_inbox(
        self, session: str, generation: str | None = None, /, **settings: Any
    ) -> "Inbox":
        from ..inbox import Inbox

        factory = self._extension("inbox_store")
        records = factory(
            session, generation=generation or self._live_generation(session)
        )
        if not records.shared:
            raise NotSupportedError("inbox_store must supply shared records")
        return Inbox(store=records, **settings)

    def calls(self, session: str, **settings: Any) -> "CallTable":
        """The session's shared call table: the terminal and python
        calls its tools run, as every process and host on this store
        sees them, outliving them all.

        Attach it to the workspace whose calls the toolset runs,
        ``store.calls(ws.session).attach(ws)``, before building the
        ``Toolset`` (or ``WorkspaceTools``, ``build_server``): another
        process lists
        the calls, waits for one, reads its output, and asks a running
        one to stop, and a call whose process died is marked lost, with
        a note in the session's shared inbox (see
        :mod:`nontainer.calltable`). Kept beside the store's branches
        and outside every one, like :meth:`inbox`; deleting the session
        deletes its calls. ``settings`` are
        :class:`~nontainer.calltable.CallTable`'s (``keep``,
        ``beat_every``, ``orphan_after``, ``poll_every``). Each call
        returns a new table on the same calls, with an owner of its own.

        Custom StoreProviders can supply call_store and inbox_store
        bound to the same session generation. Otherwise this needs
        the store's kvgit layout. Unsupported stores raise
        :class:`~nontainer.NotSupportedError`, and the toolset's default
        in-memory table is the one to use.
        """
        from ..calltable import CallTable, KvCallStore

        if self._store_provider is not None:
            factory = self._extension("call_store")
            self._extension("inbox_store")
            generation = self._live_generation(session)
            records = factory(session, generation=generation)
            if not records.shared:
                raise NotSupportedError("call_store must supply shared records")
            inbox = self._provider_inbox(session, generation)
            return CallTable(records, store=self, inbox=inbox, **settings)

        kv = self._shared_kv(
            "calls", session, "shared call table", "an in-memory CallTable()"
        )
        return CallTable(
            KvCallStore(kv, session), store=self, inbox=self.inbox(session), **settings
        )

    def _shared_kv(self, verb: str, session: str, what: str, instead: str) -> Any:
        """The kvgit key-value store a session's shared state lives in,
        after the checks every such verb makes."""
        self._require_own_layout(verb)
        if self._backend != "kvgit":
            raise NotSupportedError(
                f"The {self._backend!r} backend has no {what}: it needs "
                f"the kvgit backend. Use {instead} instead."
            )
        if not isinstance(session, str) or not SESSION_ID_RE.match(session):
            raise ValueError(
                f"{session!r} is not a session id (must match {SESSION_ID_RE.pattern})"
            )
        return self._kvgit_repo(create=True).store

    def clean(self, *, min_age: float = 3600) -> int:
        """Sweep storage nothing reaches any more; returns how many
        commits were removed.

        A commit stays alive while a branch head or a tag reaches it,
        and a session's own history is append-only — a checkout appends
        a restore rather than moving the head back, so it strands
        nothing. What does: deleting a session or
        a tag. Both sweep as they go, but their grace period spares
        commits younger than it and a long-lived store accumulates
        what they left. This is the standalone sweep.

        ``min_age`` (seconds) is a grace period: commits younger than
        it are left alone, so a concurrent writer mid-commit is never
        swept out from under. Backends that store a session as a whole
        file have nothing to sweep and return 0.
        """
        if self._store_provider is not None:
            return self._extension("clean")(min_age=min_age)
        self._require_own_layout("clean")
        if self._backend != "kvgit":
            return 0
        with self._repo() as repo:
            if repo is None:
                return 0
            return repo.gc(min_age=min_age)

    def expire(
        self,
        *,
        older_than: float,
        keep: "Iterable[str | Ref]" = (),
        min_age: float = 3600,
    ) -> int:
        """Remove the files of old commits and keep the commits; returns
        how many expired. Sweeps what :meth:`clean` does as well.

        A session keeps every state it was ever in, so one that lives
        long keeps every version of everything it wrote. This lets the
        old ones go. A commit's files stay until ``older_than`` seconds
        after the session moved on from it, so anything a session was in
        that time can still be opened, restored or forked. After that
        the log still lists the commit, marked
        :attr:`~nontainer.protocol.CommitInfo.expired`, and opening it
        raises :class:`~nontainer.errors.CommitExpiredError`.

        **Nothing calls this for you, and it can't be undone.** Run it
        on a schedule of your own, one process at a time.

        These stay whole at any age:

        - every session as it is now, every publication and store tag,
          and the commit any two of them would merge from;
        - what ws-git points at in each session: its tags, its last
          commit and the one before it, where a fork began (stashes
          included), and where ``merge --abort`` goes back to. The same
          for every state that ``older_than``, a tag or ``keep`` holds,
          so restoring one leaves ws-git working;
        - where a delegate was forked and what it last answered from,
          until its branch is swept;
        - the schedules a session last ran by;
        - the states in ``keep``.

        ``keep`` is for commits you have written down somewhere this
        store can't see: refs (``session@commit``) or whole commit ids.
        It holds for this call only, so pass it every time. A state that
        is gone already is passed over, and a word that names no commit
        raises ``ValueError``.

        The list is read as the call starts. An agent that points at an
        old commit while it runs (``ws-git tag v1 <old>``, before that
        turn is committed) can find it expired afterwards, so a quiet
        moment is a good one.

        The first commit to expire marks the store, and kvgit before 0.6
        then refuses to open it. Upgrade everything that uses the store
        first. ``min_age`` is :meth:`clean`'s. A backend with no history
        has nothing to expire and returns 0.

        On disk the freed space is reused, not returned: the file stops
        growing, and shrinks only when SQLite's ``VACUUM`` is run on it.
        """
        if (
            isinstance(older_than, bool)
            or not isinstance(older_than, (int, float))
            or not older_than >= 0
        ):
            raise ValueError("older_than must be a number of seconds, 0 or more")
        if isinstance(keep, (str, Ref)):
            raise TypeError("keep takes a list of refs or commit ids, not one")
        self._require_own_layout("expire")
        if self._backend != "kvgit":
            return 0
        from ..providers.kvgit import restores
        from .expiry import pointed_at

        asked = [self._kept_ref(state) for state in keep]
        with self._repo() as repo:
            if repo is None:
                return 0
            held = {commit for ref in asked if (commit := self._kept_commit(ref))}
            cutoff = time.time() - older_than
            held |= pointed_at(repo, self.sessions(), cutoff=cutoff, kept=set(held))
            return repo.expire(
                older_than=older_than,
                keep=held,
                restores=restores(),
                min_age=min_age,
            )

    @staticmethod
    def _kept_ref(state: "str | Ref") -> Ref:
        """One entry of ``keep`` as a ref: a bare id has no session."""
        if isinstance(state, str) and re.fullmatch(r"[0-9a-f]{40}", state):
            return Ref("", state)
        ref = Ref.parse(state)
        if not re.fullmatch(r"[0-9a-f]{7,40}", ref.commit):
            raise ValueError(f"keep names commits, and {str(state)!r} is not one")
        return ref

    def _kept_commit(self, ref: Ref) -> str | None:
        """The whole commit a kept ref names, or ``None`` for one gone."""
        if not SHORT_ID_RE.fullmatch(ref.commit):
            return ref.commit
        if ref.tag is not None or ref.session not in set(self._branches()):
            return None
        whole = self._expand_commit(ref.session, ref.commit)
        return None if whole == ref.commit else whole

    def migrate_layout(
        self,
        sessions: "str | Iterable[str] | None" = None,
        *,
        dry_run: bool = False,
    ) -> "dict[str, LayoutMigration]":
        """Rewrite session heads written before monkeyfs 0.1.10 into the
        current layout; returns a report per session examined.

        Such a head keeps every file's metadata in one
        ``__vfs_metadata__`` table and its working directory under
        ``__cwd__``, and a writable open refuses it. Migrating one is a
        single commit on its branch: each table entry becomes the
        file's own metadata row (a row already there wins), and both
        keys are deleted. A head in the current layout is left alone
        and costs no commit, so running this twice is running it once.
        See :mod:`nontainer.migrate` for the rules.

        ``sessions`` names the sessions to migrate — one id or several;
        each must be a session this store holds. ``None`` is every
        session :meth:`sessions` lists. ``dry_run`` computes the same
        reports and writes nothing.

        What is never rewritten: publication branches, tags, and old
        commits in any session's history. A tag and a publication name
        one frozen state that something may be serving, and history is
        append-only. They keep reading right, because monkeyfs still
        reads the table for any path without a row, and whatever brings
        an old commit's state into a live head converts it on the way
        (a restore, a fork from it, a revert or cherry-pick of it).

        Close any workspace open on these sessions first, as for
        :meth:`delete`. The ``agentfs`` backend keeps no table, so
        there only the old cwd key goes, with no commit to name.

        Returns ``{session: LayoutMigration}`` for every session
        examined, clean ones included (``report.clean``).
        """
        from ..migrate import migrate_provider

        self._require_own_layout("migrate_layout")
        held = set(self.sessions())
        if sessions is None:
            names = sorted(held)
        else:
            names = sorted({sessions} if isinstance(sessions, str) else set(sessions))
            self._require_session_names(names)
            missing = [name for name in names if name not in held]
            if missing:
                raise ValueError(
                    f"no session {', '.join(repr(n) for n in missing)} on this "
                    "store: migrate_layout rewrites sessions that exist, and "
                    "opening one that does not would create it"
                )
        reports: dict[str, LayoutMigration] = {}
        for name in names:
            provider = self._session_provider(name)
            try:
                reports[name] = migrate_provider(provider, dry_run=dry_run)
            finally:
                provider.close()
        return reports

    def schedules(
        self,
        session: str,
        *,
        root: str | None = None,
        commit: str | None = None,
    ) -> tuple[str | None, dict[str, ScheduleSpec], dict[str, ScheduleError]]:
        """Read a session's schedule files without opening a workspace.

        Returns the exact commit read and two mappings keyed by schedule
        name, for valid specs and invalid files. The branch head is read
        once unless an exact commit on the session is supplied. A missing
        session has no head or files. Like :meth:`resolve`, this needs the
        root the session was opened with when it differs from the default.
        """
        from monkeyfs import VirtualFS

        from ..migrate import current_layout
        from ..providers.kvgit import open_commit
        from ..schedule_specs import read_schedules
        from ..workspace.config import normalize_root

        self._require_own_layout("schedules")
        self._require_kvgit("schedules")
        validate_session_id(session)
        root = normalize_root(root if root is not None else "/workspace")
        if commit is not None:
            commit = self._exact_ref(
                Ref(session, commit), "reading schedules at"
            ).commit
        with self._repo() as repo:
            if repo is None:
                return None, {}, {}
            if commit is None:
                commit = repo.branches.get(session)
                if commit is None:
                    return None, {}, {}
            state = current_layout(open_commit(repo, commit))
            specs, errors = read_schedules(
                VirtualFS(state), root, session, min_interval=self.schedule_min_interval
            )
        return commit, specs, errors

    def resolve(
        self, ref: "str | Ref", *, root: str | None = None, **settings: Any
    ) -> "Workspace":
        """A frozen workspace at the exact commit a ref names.

        ``ref`` is ``session@commit`` (see :class:`Ref`), the commit
        whole or short. Reads see that commit's files and cache;
        nothing can be written or committed, and nothing the live
        session does afterwards — commits, staged writes, closing —
        reaches it. Close it when done — it holds an executor and a
        store handle of its own. No tag is needed to read a commit:
        a tag is a name for one, and this reads one by id.

        The commit must be on the named session's own line of history,
        the commits its head moved through — the line a short id
        expands against. A whole id another session made raises
        :class:`~nontainer.errors.CommitNotFoundError` rather than
        reading as this session's state; a commit a merge brought in is
        read under the session that made it. One older spelling still
        reads: a store tag's snapshot used to quote
        ``<the branch it borrowed>@<commit>`` as its ref (and a version
        published from one recorded that as ``published_from``), and a
        whole id a store tag names resolves under any branch for as
        long as the tag names it. The tag's own ref is the spelling to
        keep.

        Custom stores can support durable tag refs as well as session refs.

        HOW LONG A KVGIT REF READS. Heads only move forward (a checkout
        appends a restoring commit), so a commit on a session's line
        resolves for as long as that session exists, unless the host
        runs :meth:`expire`, which lets old ones go
        (:class:`~nontainer.errors.CommitExpiredError`). Deleting the
        session ends it too: ``resolve`` raises ``WorkspaceError`` (no
        such session), and once no branch or tag reaches the commit, the
        sweep :meth:`delete` and :meth:`clean` run collects it after
        ``min_age``. A frozen workspace still open on a swept commit
        raises ``kvgit.MissingContentError`` at its next read, so close
        frozen workspaces before deleting their session. A store tag
        keeps a commit past its session (:attr:`tags`).

        A commit made with live mounts holds the committed tree; the
        mounted contents were never in it. A frozen open given the same
        mounts (``mounts=``) reads them. Like any workspace, it starts at
        the workspace root.

        ``root`` is the workspace root to read the commit under, for a
        session that was not opened at the default one. A commit holds
        files at whatever root the session that made them used, so
        resolving at the wrong root reads an empty tree; the caller
        that knows the lineage passes its own.

        The session must exist: resolving a ref into a session the
        store has never held raises rather than creating the branch.
        A ref naming a STORE TAG (``ref.tag``) needs no session at
        all — the tag names the commit and holds it against collection,
        so it opens the way :meth:`StoreTags.at` does, for as long as
        the tag exists — and it must still name the commit the ref
        carries. Tags never move, so the two halves disagree only where
        the name was deleted and added again, which is a different
        state under the same word; that is refused rather than read.

        ``settings`` are :meth:`open`'s remaining construction keywords
        — ``python``, ``mounts``, ``commands``, ``cache``,
        ``max_observation``, ``executor_factory``, ``ignore`` — applied
        to the workspace this returns. A commit holds files, never the live
        objects a handler calls, so an embedder that runs code against
        a resolved state supplies them here.
        """
        if self._store_provider is None:
            self._require_own_layout("resolve")
        _check_frozen_settings("Store.resolve()", settings)
        parsed = Ref.parse(ref)
        if self._store_provider is not None:
            handle, ignore = self._custom_snapshot(parsed)
            try:
                return self._frozen_workspace(
                    handle,
                    root=root,
                    store_tag=parsed.tag,
                    recorded_ignore=ignore,
                    **settings,
                )
            except BaseException:
                handle.close()
                raise
        if self._backend != "kvgit":
            raise NotSupportedError(
                f"The {self._backend!r} backend is not versioned, so it has no "
                "commits to resolve a ref against. Use the kvgit backend."
            )
        if parsed.tag is not None:
            self._require_tag_at(parsed.tag, parsed)
            return self._frozen_workspace(
                self._provider_at_store_tag(parsed.tag),
                root=root,
                store_tag=parsed.tag,
                recorded_ignore=self._store_tag_ignore(parsed.tag),
                **settings,
            )
        if not self._is_publication_branch(parsed.session):
            if parsed.session not in set(self._branches()):
                raise WorkspaceError(
                    f"No such session on this store: {parsed.session!r} "
                    f"(resolving {str(parsed)!r})"
                )
        # A publication's ref names its own reserved branch, which is
        # deliberately not a session and never appears in sessions().
        # The registry is what says whether that version is still
        # published; the branch outliving it would not make it servable
        # again. The open is by commit and creates no branch, so an
        # unpublish landing between the check and the open leaves
        # nothing behind, and one that takes the branch first is
        # reported as the unpublish it is. The workspace is built
        # after: it holds a handle checked out at the commit, which is
        # pinned by the version's tag for the sweep's grace period and
        # names no branch, so nothing it does later can mint one.
        with self._ref_source_held(parsed, "resolve") as source:
            # A published version's commit records its ignore patterns,
            # and publish refuses a caller's info that would set them. A
            # session's commit records none: its info is whatever the
            # committer passed.
            recorded = (
                self._commit_ignore(source.commit)
                if self._is_publication_branch(source.session)
                else None
            )
            provider = self._provider_at_commit(source.session, source.commit)
        return self._frozen_workspace(
            provider, root=root, recorded_ignore=recorded, **settings
        )

    def scratch(self, ref: "str | Ref", name: str, **settings: Any) -> "Workspace":
        """Create session ``name`` at the exact commit ``ref`` names, and
        open it writable.

        The writable counterpart of :meth:`resolve`, for running one
        piece of work from an exact state: the new session's head IS
        ``ref``'s commit, so opening and closing it writes nothing, and
        the first commit made in it has that commit as its only parent.
        The source is not touched. Its owner takes the work back with
        :meth:`Workspace.land` (``base`` the ref, ``theirs`` the scratch
        session's ref) when it chooses to, and the scratch session is
        closed and deleted like any other (:meth:`delete`).

        **It is the commit's state, as it is.** Files, cache, and
        everything else the commit holds: the stored conversation, still
        the source session's, the agent's ws-git state, a narrowed view.
        :meth:`Workspace.land` leaves all of that bookkeeping where it
        is, so none of it reaches the source, but work run here sees it.
        That is what a host running an operation against the source's
        state wants. A delegate agent of its own, with its own
        conversation and a fresh ws-git, is :meth:`fork`, which commits
        that bookkeeping on the new session before handing it back.

        ``ref`` is validated as :meth:`resolve` validates it: the session
        must exist (or the ref name a store tag, or a version still
        published), and the commit must be on its line, spelled whole or
        short. ``name`` must be a session id the store does not hold:
        the session is created with one compare-and-swap, so of two
        callers asking for the same name one creates it and the other is
        refused with :class:`~nontainer.errors.WorkspaceError`, leaving
        the first's session as it is. A refused source creates nothing.

        ``settings`` are :meth:`open`'s keywords, applied to the
        workspace this returns, ``root`` among them: a commit holds
        files at the root of the session that made them, so a session
        opened at another one passes its own, as for :meth:`resolve`.
        Opened at a root the commit holds no tree under, a writable open
        would commit a baseline of its own and the head would no longer
        be the commit, so that is refused with ``ValueError``. A head
        whose layout predates monkeyfs 0.1.10 is refused, as
        :meth:`open` refuses one, rather than migrated: migrating would
        commit.

        If opening fails or is refused, the session is removed again,
        but only while its head is still what this call left there: a
        session another caller opened and committed to meanwhile is
        theirs, and is left alone.
        """
        from kvgit import BranchExistsError, ExpiredCommitError, UnknownCommitError

        from ..errors import CommitNotFoundError, commit_expired
        from ..workspace import _profile_fields

        if self._store_provider is not None:
            create_scratch = self._extension("scratch")
            remove = self._extension("delete")
        else:
            self._require_own_layout("scratch")
        if self._store_provider is None and self._backend != "kvgit":
            raise NotSupportedError(
                f"The {self._backend!r} backend is not versioned, so it has no "
                "commits to create a session at. Use the kvgit backend."
            )
        validate_session_id(name)
        if not self._is_session_name(name):
            raise ValueError(f"{name!r} is reserved by the store, not a session id")
        # A profile passed with one of its own fields is refused before
        # the session exists, as Store.fork refuses it.
        fields = _profile_fields(
            settings.get("profile"),
            **{
                field: settings.get(field)
                for field in (
                    "python",
                    "mounts",
                    "commands",
                    "executor_factory",
                    "root",
                    "ignore",
                )
            },
        )
        parsed = self._exact_ref(ref, f"creating {name!r} at")
        commit = parsed.commit
        if self._store_provider is not None:
            from inspect import signature

            from ..workspace import Workspace

            signature(self.open).bind(name, **settings)
            handle = create_scratch(parsed, name)
            generation = None
            try:
                if handle.session == name:
                    generation = getattr(handle, "generation", None)
                if (
                    not generation
                    or handle.session != name
                    or handle.frozen
                    or handle.head != commit
                ):
                    raise WorkspaceError(
                        "Scratch requires a fresh live generation at the exact ref"
                    )
                if not handle.fs.isdir(fields["root"]):
                    raise ValueError(
                        f"Scratch has no tree under root {fields['root']!r}"
                    )
                options = {
                    k: v
                    for k, v in settings.items()
                    if k not in fields and k not in ("profile", "create")
                }
                ws = Workspace(handle, **fields, **options)
            except BaseException:
                try:
                    handle.close()
                finally:
                    if generation:
                        remove(
                            name,
                            expect_generation=generation,
                            expect_head=commit,
                            min_age=3600,
                        )
                raise
            ws._store = self
            if settings.get("profile") is not None:
                ws.runtime.env.update(settings["profile"].variables)
            return ws
        repo = self._kvgit_repo(create=True)
        try:
            repo.branches.create(name, at=commit)
        except BranchExistsError:
            raise WorkspaceError(
                f"Session already exists: {name!r}. A scratch session is "
                "created, never reused: name another, or open this one with "
                "store.open."
            ) from None
        except UnknownCommitError:
            raise CommitNotFoundError(
                f"{str(parsed)!r} names commit {commit}, which the store no "
                "longer holds: its session was deleted and the commit swept."
            ) from None
        except ExpiredCommitError:
            raise commit_expired(commit) from None
        try:
            ws = self.open(name, **settings)
        except BaseException:
            self._drop_untouched(repo, name, commit)
            raise
        if ws.head != commit:
            # The open committed: a root the commit holds no tree under
            # is made, with a baseline commit, by a writable open.
            made, root = ws.head, ws.root
            try:
                ws.close()
            finally:
                self._drop_untouched(repo, name, made)
            raise ValueError(
                f"{str(parsed)!r} holds no tree under root {root!r}, so opening "
                f"{name!r} there would commit a baseline of its own and its head "
                "would not be that commit. Pass root= as the session that made "
                "the commit used it."
            )
        return ws

    @staticmethod
    def _drop_untouched(repo: Any, name: str, head: str) -> bool:
        """Remove branch ``name`` only while its head is still ``head``;
        True when it was removed.

        kvgit's delete expecting ``head``, so a branch another caller has
        committed to is left alone. A branch deleted and made again at
        that very commit cannot be told from the one this call made, and
        goes, which is the rule kvgit's delete keeps: what is removed is
        exactly the state the caller decided to remove.
        """
        try:
            repo.branches.delete(name, expected=head)
        except Exception:  # noqa: BLE001 - the caller's own error is the one to raise
            return False
        return True

    # ------------------------------------------------------------------
    # store-scoped tags
    # ------------------------------------------------------------------

    @property
    def tags(self) -> StoreTags:
        """Store-scoped tags — see :class:`StoreTags`."""
        if self._store_provider is not None:
            self._extension("tags")
            return StoreTags(self)
        self._require_own_layout("tags")
        if self._backend != "kvgit":
            raise NotSupportedError(
                f"The {self._backend!r} backend has no tags. Use the kvgit "
                "backend for named commits."
            )
        return StoreTags(self)

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------

    def _track_snapshot(self, owner: Any, holds: ExitStack | None) -> None:
        with self._kvgit_lock:
            if holds is None:
                self._snapshot_holds.pop(weakref.ref(owner), None)
                return
            stale = [ref for ref in self._snapshot_holds if ref() is None]
            expired = [self._snapshot_holds.pop(ref) for ref in stale]
            self._snapshot_holds[weakref.ref(owner)] = holds
        for stack in expired:
            stack.close()

    def close(self) -> None:
        """Release store-level resources: the kvgit repository every
        session of this store shares, and with it — when the store built
        it, from a URL or on disk — the backend's connections. A
        ``KVStore`` handed in as ``kv=`` is left open: it is the
        caller's to close.

        Close the workspaces this store opened first — they read and
        commit through that repository. That includes frozen ones being
        served (``pub.open()``, ``resolve``, ``tags.at``): each reads
        through this repository without holding it open, so on a
        pool-backed store, closing it under a request in flight fails
        that request. Stop serving, then close. The store can be used
        again afterwards; the repository reopens on its next use.
        """
        with self._kvgit_lock:
            repo, self._kvgit = self._kvgit, None
            owned = self._owns_backend
            retained, self._snapshot_holds = self._snapshot_holds, {}
        with ExitStack() as cleanup:
            if repo is not None and owned:
                cleanup.callback(repo.close)
            for stack in retained.values():
                cleanup.callback(stack.close)

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    def _require_kvgit(self, op: str) -> None:
        """Refuse a verb that needs commits, branches and tags on a
        backend that has none of them."""
        if self._backend != "kvgit":
            raise NotSupportedError(
                f"{op}() needs a versioned store with branches and tags, and "
                f"the {self._backend!r} backend has none. Use the kvgit "
                "backend."
            )

    def _require_own_workspace(self, ws: "Workspace", op: str) -> None:
        """Refuse a workspace this store did not open.

        A store-level verb that writes does it through the workspace's
        OWN provider, so a workspace from somewhere else would write to
        that store and leave this one unchanged — which reads as a
        silent no-op. Such a call is refused instead.
        """
        owner = getattr(ws, "_store", None)
        if owner is self:
            return
        whose = (
            "was built straight from a provider, so no store owns it"
            if owner is None
            else f"belongs to {owner!r}"
        )
        raise WorkspaceError(
            f"Cannot {op} through workspace {ws.session!r}: it {whose}, not to "
            f"{self!r}. The write goes through the workspace's own provider, "
            "so this would write to that store and leave this one unchanged. "
            "Use that store, or name the commit by ref."
        )

    @staticmethod
    def _require_session_names(names: Iterable[str]) -> None:
        """Refuse a teardown of anything but sessions.

        Names are checked as a set before any of them reaches a
        backend, so a batch either deletes or does nothing — and the
        one rule covers every branch the store keeps for itself,
        because no session id may begin with ``@`` and the store's own
        branches all live under ``@store/``.
        """
        bad = sorted(
            n for n in names if not isinstance(n, str) or not SESSION_ID_RE.match(n)
        )
        if not bad:
            return
        named = ", ".join(repr(n) for n in bad)
        raise ValueError(
            f"Store.delete deletes sessions, and {named} is not a session id "
            f"(must match {SESSION_ID_RE.pattern}). The store's own branches "
            "live under '@store/', which no session id can reach: remove a "
            "publication with store.unpublish(name, version), and leave the "
            "read anchor where it is — it holds an empty commit and costs "
            "the store nothing."
        )

    def _extension(self, name: str) -> Callable[..., Any]:
        """An optional store operation. Never guess a backing layout."""
        method = getattr(self._store_provider, name, None)
        if not callable(method):
            raise NotSupportedError(f"This StoreProvider does not support {name}()")
        return method

    def _require_own_layout(self, op: str) -> None:
        """Refuse a store-level verb when a ``provider_factory`` owns
        session resolution. The factory decides where state lives, so
        this store cannot list, delete or sweep it."""
        if self._store_provider is not None:
            raise NotSupportedError(
                f"{op}() is unavailable with a custom StoreProvider"
            )
        if self._provider_factory is not None:
            raise NotSupportedError(
                f"{op}() needs the store's own layout, but this Store was "
                "built with a provider_factory, which owns where sessions "
                "live. Do it through that substrate."
            )

    @staticmethod
    def _is_session_name(name: str) -> bool:
        if name in _RESERVED_BRANCHES:
            return False
        if name.startswith(_RESERVED_BRANCH_PREFIXES):
            return False
        return bool(SESSION_ID_RE.match(name))

    @staticmethod
    def _is_publication_branch(name: str) -> bool:
        """A publication's own reserved branch, which is not a session:
        it fails session-id validation, ``sessions()`` never lists it,
        and the publication registry is what says it may be read."""
        return name.startswith(_PUB_BRANCH_PREFIX)

    @contextmanager
    def _ref_source_held(self, ref: Ref, op: str) -> "Iterator[Ref]":
        """Check the source a ref names and hand the body that ref with
        its commit spelled whole.

        A publication's reserved branch is checked against the shared
        registry: one read, on whichever host the ref is resolved, and
        no lock. Nothing the body does with a publication's branch can
        create it again once an unpublish has deleted it, since every
        open of one is by commit or refuses a branch that is not there,
        so an unpublish landing between the check and the body leaves
        nothing behind; the version reads for as long as one opened
        just before that unpublish would.

        The expansion comes first: a ref carries what a caller was
        shown, which may be seven characters of a commit id, while the
        registry holds whole ones — an exact comparison made before the
        expansion reads a published version as unpublished.

        A ref naming a session is not checked against the registry: a
        session's branch is not the registry's to remove.
        """
        if not self._is_publication_branch(ref.session):
            yield self._expanded_ref(ref)
            return
        self._require_own_layout(op)
        self._require_kvgit(op)
        from kvgit import KvgitError

        try:
            whole = self._expanded_ref(ref)
        except (WorkspaceError, KvgitError):
            # Expanding a short id walks the version's branch, which an
            # unpublish may take mid-walk. The commit is not whole yet,
            # so only the version is asked after: one that is still
            # published keeps the expansion's own error.
            self._require_registered(ref, any_commit=True)
            raise
        self._require_registered(whole)
        try:
            yield whole
        except (WorkspaceError, KvgitError):
            # An unpublish that landed after the check takes the
            # version's branch, and soon its commit: that says why the
            # body failed better than a missing branch does.
            self._require_registered(whole)
            raise

    def _custom_snapshot(
        self, ref: Ref
    ) -> tuple[WorkspaceProvider, tuple[str, ...] | None]:
        """Validate a session, publication or durable tag before opening it."""
        ignore = None
        if ref.tag is not None:
            tag = self.tags.info(ref.tag)
            if tag is None or tag.id != ref.commit:
                raise WorkspaceError(f"Store tag no longer names {ref}")
            ignore = _recorded_ignore(tag.info)
        elif self._is_publication_branch(ref.session):
            row = self._require_registered(ref, any_commit=True)
            current = Ref.parse(row["ref"])
            if current.commit != ref.commit and not (
                SHORT_ID_RE.fullmatch(ref.commit)
                and current.commit.startswith(ref.commit)
            ):
                raise WorkspaceError(f"No longer published: {ref}")
            ref = current
            ignore = _recorded_ignore(row)
        else:
            validate_session_id(ref.session)
        return self._checked_snapshot(ref), ignore

    def _checked_snapshot(self, ref: Ref) -> WorkspaceProvider:
        """Open a validated ref and check the returned handle before use."""
        if not ref.commit:
            raise ValueError("A snapshot needs a commit")
        handle = self.provider.snapshot(ref)
        try:
            if not handle.frozen or (ref.tag is None and handle.session != ref.session):
                raise WorkspaceError(f"Expected a frozen snapshot of {ref}")
            if handle.head != ref.commit and not (
                ref.tag is None
                and not self._is_publication_branch(ref.session)
                and SHORT_ID_RE.fullmatch(ref.commit)
                and handle.head.startswith(ref.commit)
            ):
                raise WorkspaceError(
                    f"Expected a snapshot of {ref}, got {handle.head!r}"
                )
            return handle
        except BaseException:
            handle.close()
            raise

    def _exact_ref(self, ref: "str | Ref", doing: str) -> Ref:
        """The exact state a ref names, validated as :meth:`resolve`
        validates one, with its commit spelled whole: a store tag's ref
        the tag still answers for, or a session's (or a version still
        published) whose commit is on that line. ``doing`` says what the
        ref was for, in a refusal."""
        from kvgit import KvgitError

        parsed = Ref.parse(ref)
        if self._store_provider is not None:
            handle, _ = self._custom_snapshot(parsed)
            try:
                return Ref(parsed.session, handle.head)
            finally:
                handle.close()
        if parsed.tag is not None:
            self._require_tag_at(parsed.tag, parsed)
            return parsed
        if not self._is_publication_branch(parsed.session) and (
            parsed.session not in set(self._branches())
        ):
            raise WorkspaceError(
                f"No such session on this store: {parsed.session!r} "
                f"({doing} {str(parsed)!r})"
            )
        with self._ref_source_held(parsed, doing) as source:
            op = f"{doing} {source}"
            self._require_branch(source.session, op)
            try:
                commit = self._commit_on(source.session, source.commit)
            except KvgitError:
                # The session went while its line was walked.
                self._require_branch(source.session, op)
                raise
        return Ref(source.session, commit)

    def _expanded_ref(self, ref: Ref) -> Ref:
        """A ref whose commit is spelled in full.

        Every spelling nontainer prints is one it accepts back, and what
        ws-git prints is seven characters of a commit id — so a ref is
        made whole before anything compares it with what the store
        holds. A commit already whole, or a substrate that keeps no
        commits, costs no open.

        A branch that is not there expands nothing and the ref comes
        back as it went in: opening one by a name kvgit does not know
        would mint it, and the check that follows is what says why the
        branch is missing.
        """
        if self._backend != "kvgit" or self._provider_factory is not None:
            return ref
        if not SHORT_ID_RE.fullmatch(ref.commit):
            return ref
        if ref.session not in set(self._branches()):
            return ref
        return Ref(ref.session, self._expand_commit(ref.session, ref.commit), ref.path)

    @contextmanager
    def _ref_provider(
        self, ref: Ref, op: str
    ) -> "Iterator[tuple[WorkspaceProvider, Ref]]":
        """A provider open on the branch a ref names, and that ref with
        its commit spelled whole, for the body.

        Two kinds of branch answer to a ref. A session opens through
        the store's own session resolution, and its commit must be one
        that session's own line holds (see :meth:`_commit_on`). A
        publication's own
        reserved branch opens the way :meth:`resolve` reads one: the
        registry says whether that version is still published, and the
        branch is opened only when it is already there. The handle
        that comes back reads — a publication's branch takes no
        commits of its own — which is all a caller naming a commit by
        id needs.

        A publication's branch is opened without creating it, so a
        version unpublished after the check refuses here rather than
        coming back as an empty branch no record names, which would
        block publishing that version again.
        """
        with self._ref_source_held(ref, op) as source:
            if not self._is_publication_branch(source.session):
                provider = self._session_provider(source.session)
                try:
                    self._require_on_line(provider, source)
                except BaseException:
                    provider.close()
                    raise
                yield provider, source
                return
            self._require_branch(source.session, op)
            from kvgit import UnknownBranchError

            from ..providers.kvgit import KvgitProvider

            repo = self._kvgit_repo(create=True)
            try:
                worktree = repo.worktree(source.session)
            except UnknownBranchError:
                self._require_branch(source.session, op)  # raises, naming it
                raise
            yield (
                KvgitProvider(repo, worktree, session=source.session, owns_repo=False),
                source,
            )

    def _session_provider(
        self, session: str, *, create: bool = True
    ) -> WorkspaceProvider:
        """The provider for one session — the resolution
        :func:`nontainer.workspace` used to do inline."""
        if self._store_provider is not None:
            validate_session_id(session)
            return self._store_provider.open(session, create=create)
        if not create:
            self._require_own_layout("open(create=False)")
            self._require_kvgit("open(create=False)")
        if self._provider_factory is not None:
            return self._provider_factory(session)
        validate_session_id(session)
        if self._backend == "kvgit":
            from kvgit import UnknownBranchError

            from ..providers.kvgit import KvgitProvider

            repo = self._kvgit_repo(create=create)
            if repo is None:
                raise WorkspaceError(f"no such session: {session!r}")
            try:
                return KvgitProvider.on(repo, session, create=create)
            except UnknownBranchError:
                raise WorkspaceError(f"no such session: {session!r}") from None
        if self._backend == "agentfs":
            from ..providers.agentfs import AgentFSProvider

            return AgentFSProvider(self._path / f"{session}.db", session=session)
        raise ValueError(f"Unknown backend: {self._backend!r}")

    def _frozen_workspace(
        self,
        provider: WorkspaceProvider,
        *,
        root: str | None = None,
        store_tag: str | None = None,
        recorded_ignore: "Iterable[str] | None" = None,
        **settings: Any,
    ) -> "Workspace":
        """A frozen workspace over ``provider``, built with the
        embedder's execution settings.

        ``store_tag`` names the store tag the provider was opened at,
        which the workspace then quotes as its ref (see
        :attr:`Workspace.ref`).

        ``recorded_ignore`` is the ignore patterns the opened state
        records — a published version's, or a store tag's made from a
        workspace — and the workspace takes them unless the caller
        passed ``ignore=`` itself. ``ignore=None`` counts as not
        passing it; ``ignore=()`` opens with no patterns.

        ``settings`` are the construction keywords the public frozen
        opens forward (see ``_FROZEN_SETTINGS``), already checked by
        the entry point the caller used — plus, from the publication
        open alone, an ``executor`` the store built itself: a caller
        may not name one (an executor instance is bound to one
        workspace), and a tree with nothing to run is given one that
        refuses. ``root`` is spelled as a named
        parameter so a caller can pass it either way and Python binds
        it here once — there is no second value to conflict with.

        A frozen workspace accepts no writes from anyone, so a mount
        with ``readonly=False`` is refused here rather than coerced:
        every frozen open funnels through this method, which is what
        makes the rule one rule instead of three. The mounted bytes
        still read, and reach the executor read-only like the rest of
        the tree.
        """
        from ..workspace import Workspace

        if root is not None:
            settings["root"] = root
        if settings.get("ignore") is None and recorded_ignore is not None:
            settings["ignore"] = tuple(recorded_ignore)
        _check_frozen_mounts(settings.get("mounts"))
        ws = Workspace(provider, **settings)
        ws._store = self
        ws._store_tag = store_tag
        return ws

    # -- kvgit specifics -------------------------------------------------
    #
    # The store layer already knows each backend's layout (it is what
    # ``open`` and ``delete`` dispatch on), so the handle-free admin
    # reads live here rather than on the session-scoped provider.

    def _kvgit_path(self) -> Path:
        return self._path / "kvgit"

    def _kvgit_repo(self, *, create: bool = False) -> Any:
        """The kvgit repository this store's sessions share, opened on
        first use; ``None`` when the store keeps its data on disk and
        nothing was ever written there (unless ``create``).

        The backend is the store's own memory for a memory store, else
        ``kv=`` when given, else ``NONTAINER_KV``, else the store's
        ``kvgit`` directory. A ``Repo`` never writes by being opened and
        makes no branch by being read, so every admin read goes through
        here as well as every session.
        """
        if self._store_provider is not None:
            raise NotSupportedError("A custom StoreProvider has no kvgit repository")
        if self._kvgit is not None:
            return self._kvgit
        with self._kvgit_lock:
            if self._kvgit is None and self._memory:
                from kvgit.kv.memory import Memory

                if self._memory_backend is None:
                    self._memory_backend = Memory()
                self._owns_backend = True
                self._kvgit = _workspace_repo(
                    self._memory_backend, chunk_files_at=self._chunk_files_at
                )
            if self._kvgit is None:
                kv = self._kv if self._kv is not None else os.environ.get(KV_ENV)
                self._owns_backend = not kv or isinstance(kv, str)
                if kv:
                    backend = _backend_for(kv)
                else:
                    backend = _disk_backend(self._kvgit_path(), create)
                    if backend is None:
                        return None
                self._kvgit = _workspace_repo(
                    backend, chunk_files_at=self._chunk_files_at
                )
            return self._kvgit

    @contextmanager
    def _repo(self, *, create: bool = False) -> "Iterator[Any | None]":
        """:meth:`_kvgit_repo` for a block. The repository is the
        store's and stays open after the block."""
        yield self._kvgit_repo(create=create)

    def _branches(self) -> list[str]:
        if self._store_provider is not None:
            return list(self._store_provider.heads())
        with self._repo() as repo:
            return [] if repo is None else list(repo.branches)

    @staticmethod
    def _store_tag_prefix() -> str:
        from ..providers.kvgit import _STORE_PREFIX

        return _STORE_PREFIX

    def _raw_tags(self, repo: Any = None) -> dict[str, str]:
        """Every tag in the kvgit store, stored (prefixed) names and
        all. Reads on ``repo`` when given one, else on an open of its
        own."""
        if repo is not None:
            return dict(repo.tags.items())
        with self._repo() as opened:
            return {} if opened is None else dict(opened.tags.items())

    def _raw_tag_info(self, name: str, repo: Any = None) -> TagInfo | None:
        """Describe one store-scoped tag. Reads on ``repo`` when given
        one, else on an open of its own."""
        if repo is None:
            with self._repo() as opened:
                if opened is None:
                    return None
                return self._raw_tag_info(name, opened)
        from kvgit import UnknownCommitError, UnknownTagError

        stored = self._scoped_store_tag(name)
        try:
            info = repo.tags.info(stored)
        except UnknownTagError:
            return None
        try:
            tree = None if info.dangling else repo.get_commit(info.commit).root
        except UnknownCommitError:
            tree = None
        return TagInfo(
            name=name,
            scope="store",
            id=info.commit,
            tree=tree,
            time=info.time,
            info=info.info,
            dangling=info.dangling,
        )

    def _store_tag_ignore(self, name: str) -> tuple[str, ...] | None:
        """The ignore patterns a store tag records, or ``None``."""
        found = self._raw_tag_info(name)
        return None if found is None else _recorded_ignore(found.info)

    def _commit_ignore(self, commit: str) -> tuple[str, ...] | None:
        """The ignore patterns a commit's info records, or ``None``."""
        with self._repo() as repo:
            if repo is None:
                return None
            return _recorded_ignore(repo.get_commit(commit).info)

    def _raw_tag_infos(self) -> dict[str, TagInfo]:
        """Every store-scoped tag described, on one backend open."""
        prefix = self._store_tag_prefix()
        with self._repo() as repo:
            if repo is None:
                return {}
            described = {}
            for stored in self._raw_tags(repo):
                if not stored.startswith(prefix):
                    continue
                name = stored[len(prefix) :]
                info = self._raw_tag_info(name, repo)
                if info is not None:
                    described[name] = info
            return described

    def _delete_store_tag(self, name: str) -> None:
        from ..errors import CommitNotFoundError

        stored = self._scoped_store_tag(name)
        with self._repo() as repo:
            if repo is None or self._raw_tag_info(name, repo) is None:
                raise CommitNotFoundError(f"No such tag: {name!r} in scope 'store'")
            repo.tags.delete(stored)
            # Removing the tag is what makes its commits collectable;
            # the sweep takes them past its default grace period.
            repo.gc()

    def _scoped_store_tag(self, name: str) -> str:
        """The stored name for a caller's store-scoped tag, with the
        same rules the provider applies: non-empty, no ``%``, and not
        already carrying the scope prefix."""
        prefix = self._store_tag_prefix()
        if not isinstance(name, str) or not name:
            raise ValueError("Tag name must be a non-empty string")
        if "%" in name:
            raise ValueError(f"Tag name must not contain '%': {name!r}")
        if name.startswith(prefix):
            raise ValueError(
                f"Tag name {name!r} starts with the store scope prefix; pass "
                "the bare name"
            )
        return f"{prefix}{name}"

    def _anchor_session(self, op: str) -> str:
        """A live branch to open the store's kvgit handle on.

        kvgit has no handle without a branch, and opening one by a name
        that does not exist creates it — so a read at a commit or a
        store tag borrows an existing branch. Which one does not
        matter: a checkout is by commit or tag, both of which are
        store-wide.

        Sessions first, then a publication's own branch, then the
        store's own anchor. Borrowing before minting is why an ordinary
        store never grows a branch it has no use for: the anchor
        appears the first time a store-scoped read finds nothing else
        to read through, which is the case a store with no sessions and
        no publications left is in.
        """
        names = self.sessions()
        if names:
            return names[0]
        reserved = sorted(
            b for b in self._branches() if b.startswith(_PUB_BRANCH_PREFIX)
        )
        if reserved:
            return reserved[0]
        return self._ensure_anchor()

    def _ensure_anchor(self) -> str:
        """The store's own branch to read through, created if absent.

        A store-scoped tag is meant to outlive every session that could
        have made it, so the store must be able to read one with no
        session left — which means owning a branch rather than
        borrowing one. The anchor is that branch: reserved under
        ``@store/`` where no session id can spell it, absent from
        :meth:`sessions`, and holding a single commit with nothing in
        it — the same empty root a publication's branch starts from.

        It is permanent. ``delete`` refuses a name that is not a session
        id, and no session id begins with ``@``, so nothing can name it
        for teardown; nothing sweeps it, because a branch head is a GC
        root; and sparing it costs the store nothing, because the
        commit it holds owns no blobs.

        A store built with a ``provider_factory`` never gets here: the
        factory owns where state lives, so the store-level verbs refuse
        before there is an anchor to mint.
        """
        with self._repo(create=True) as repo:
            if _ANCHOR_BRANCH not in repo.branches:
                repo.branches.create(_ANCHOR_BRANCH)  # at the empty root
        return _ANCHOR_BRANCH

    def _require_registered(
        self, ref: Ref, *, any_commit: bool = False
    ) -> dict[str, Any]:
        """A publication ref names a version the registry still holds,
        at the commit the ref carries (``any_commit``: at whatever
        commit, for a ref whose commit is not spelled whole yet).

        Parsed back out of the branch name, since that is what a ref
        carries: ``@store/pub/<name>/<version>``.
        """
        name, _, version = ref.session[len(_PUB_BRANCH_PREFIX) :].partition("/")
        row = ((self._registry_read().get(name) or {}).get("versions") or {}).get(
            version
        )
        if row is None or (
            not any_commit and Ref.parse(row["ref"]).commit != ref.commit
        ):
            raise WorkspaceError(
                f"No longer published: {str(ref)!r} names version "
                f"{version!r} of {name!r}, which this store's publication "
                "registry does not hold."
            )
        return row

    def _require_branch(self, name: str, op: str) -> None:
        """Refuse to open a branch that is not there.

        kvgit CREATES a branch opened by a name it does not know, so
        every read that opens one by name has to check first — otherwise
        a stale ref resurrects the branch an unpublish deleted, and the
        leftover then blocks republishing that version.
        """
        if name in set(self._branches()):
            return
        raise WorkspaceError(
            f"{op}: no branch {name!r} on this store. Opening it would create "
            "it, so the read is refused instead."
        )

    def _provider_at_commit(self, session: str, commit: str) -> WorkspaceProvider:
        self._require_branch(session, f"read at {session}@{commit}")
        repo = self._kvgit_repo(create=True)
        commit = self._commit_on(session, commit)
        return self._frozen_commit(repo, session, commit)

    @staticmethod
    def _frozen_commit(repo: Any, session: str, commit: str) -> WorkspaceProvider:
        from ..errors import CommitExpiredError, CommitNotFoundError
        from ..providers.kvgit import KvgitProvider, open_commit

        try:
            snapshot = open_commit(repo, commit)
        except CommitExpiredError:
            raise
        except CommitNotFoundError:
            raise CommitNotFoundError(Store._no_commit_on(session, commit)) from None
        return KvgitProvider(
            repo,
            snapshot,
            session=session,
            frozen_at=commit,
            frozen_kind="commit",
            owns_repo=False,
        )

    def _commit_on(self, session: str, commit: str, *, legacy_tags: bool = True) -> str:
        """``commit`` spelled whole, and on ``session``'s own line of
        history — or :class:`~nontainer.errors.CommitNotFoundError`.

        A ref names a session AND a commit, so a commit another branch
        made is not the one a ref under this name means, however whole
        the id: reading it would hand back another session's state
        under this one's name. "On the session" is its own line, the
        first parent of each commit, which is the history a short id
        expands against and a cherry-pick reads (see
        :meth:`KvgitProvider.commit_at`), so a whole id and the seven
        characters ws-git prints of it are refused or read alike. A
        commit merged in from another session is that session's, and
        its ref names that session.

        With legacy_tags, one spelling is read off the line: a commit ID a
        store tag names. A store tag's snapshot used to quote
        ``<the branch it borrowed>@<commit>`` as its ref, and publish
        recorded that as a version's ``published_from``, so refs of
        that shape are saved in stores and by embedders. The tag holds
        the commit store-wide, and the ref reads for as long as the tag
        names it. Short ids and the workspace verbs keep the line.

        The walk stops at the commit, so a ref to recent work costs a
        few reads; only a ref the line does not hold walks all of it.
        """
        # What ws-git prints is seven characters of a commit id, and
        # every spelling nontainer prints is one it accepts back.
        whole = self._expand_commit(session, commit)
        if whole != commit:
            return whole  # expanded against that same line
        repo = self._kvgit_repo(create=True)
        if any(c.hash == whole for c in repo.log(branch=session, first_parent=True)):
            return whole
        from kvgit import UnknownCommitError

        from ..errors import CommitNotFoundError

        try:
            repo.get_commit(whole)
        except UnknownCommitError:
            raise CommitNotFoundError(self._no_commit_on(session, commit)) from None
        if legacy_tags and whole in set(self.tags.list().values()):
            return whole  # the spelling a store tag's snapshot quoted
        raise CommitNotFoundError(not_on_session(session, commit))

    def _require_on_line(self, provider: WorkspaceProvider, ref: Ref) -> None:
        """:meth:`_commit_on`'s rule, asked through a provider open on
        the ref's session — for a store whose sessions may come from a
        ``provider_factory``. A provider with no commit records to read
        has no line to check against, and the read
        that follows judges the commit."""
        if not (provider.caps.merge or provider.caps.inspect):
            return
        if provider.commit_at(ref.commit, session=ref.session) is not None:
            return
        from ..errors import CommitNotFoundError

        if provider.commit_at(ref.commit) is None:
            raise CommitNotFoundError(self._no_commit_on(ref.session, ref.commit))
        raise CommitNotFoundError(not_on_session(ref.session, ref.commit))

    @staticmethod
    def _no_commit_on(session: str, commit: str) -> str:
        return (
            f"no commit {commit!r} on session {session!r} "
            f"(ws-git log {session} lists what it holds)"
        )

    def _expand_commit(self, session: str, commit: str) -> str:
        """A commit id typed short, expanded against ``session``'s own
        line of history; anything else comes back unchanged (see
        :meth:`KvgitProvider.expand_commit`)."""
        if not isinstance(commit, str) or not SHORT_ID_RE.fullmatch(commit):
            return commit
        repo = self._kvgit_repo(create=True)
        return expand_commit(
            commit,
            (c.hash for c in repo.log(branch=session, first_parent=True)),
            where=f"on session {session!r}",
        )

    def _require_tag_at(self, tag: str, ref: Ref) -> None:
        """Refuse a tag ref the tag no longer answers for.

        A ref names one exact state, and a tag is a name that can be
        taken away: deleting one and adding it again is how a name is
        repointed, and what it names the second time is a different
        state under the same word. A ref minted against the first must
        not quietly open the second — it was kept precisely because it
        meant one commit.
        """
        held = self.tags.list().get(tag)
        if held is None:
            raise WorkspaceError(
                f"No such store tag: {tag!r} (resolving {str(ref)!r}). A "
                "tag that was deleted takes its name with it, so there is "
                "nothing here to read."
            )
        if held != ref.commit:
            raise WorkspaceError(
                f"Store tag {tag!r} names commit {held} now, and this ref "
                f"carries {ref.commit} (resolving {str(ref)!r}). Tags never "
                "move, so the name was deleted and added again: that is a "
                "different state under the same word, and a ref made against "
                "the first one is not a way to read it."
            )

    def _provider_at_store_tag(self, name: str) -> WorkspaceProvider:
        from kvgit import UnknownCommitError, UnknownTagError

        from ..errors import CommitNotFoundError
        from ..providers.kvgit import KvgitProvider

        # The snapshot itself needs no branch, but the workspace it ends
        # up in quotes a ref, ``<session>@<commit>``, and that ref has to
        # resolve: so the provider is labelled with a branch the store
        # holds — a session's, a publication's, or the store's own
        # anchor (see _anchor_session).
        session = self._anchor_session(f"store.tags.at({name!r})")
        stored = self._scoped_store_tag(name)
        repo = self._kvgit_repo()
        try:
            if repo is None:
                raise UnknownTagError(stored)
            snapshot = repo.snapshot(tag=stored)
        except (UnknownTagError, UnknownCommitError):
            raise CommitNotFoundError(
                f"No such tag: {name!r} in scope 'store'"
            ) from None
        return KvgitProvider(
            repo, snapshot, session=session, frozen_at=name, owns_repo=False
        )


class _BuiltinStoreProvider:
    """Expose the same three session operations over the built-in layouts."""

    def __init__(self, store: Store) -> None:
        self._store = store

    def open(self, session: str, *, create: bool = True) -> WorkspaceProvider:
        return self._store._session_provider(session, create=create)

    def heads(self) -> Mapping[str, str | None]:
        store = self._store
        if store.backend != "kvgit":
            return dict.fromkeys(store.sessions())
        repo = store._kvgit_repo()
        if repo is None:
            return {}
        return {
            name: head
            for name in repo.branches
            if store._is_session_name(name)
            and (head := repo.branches.get(name)) is not None
        }

    def snapshot(self, ref: Ref) -> WorkspaceProvider:
        from kvgit import UnknownBranchError

        from ..errors import CommitNotFoundError

        store = self._store
        store._require_kvgit("snapshot")
        validate_session_id(ref.session)
        repo = store._kvgit_repo()
        head = None if repo is None else repo.branches.get(ref.session)
        if head is None:
            raise CommitNotFoundError(f"No such session: {ref.session!r}")
        # The usual listing read is still at the tip. Only a moved head
        # or a historical ref needs to walk the session's history.
        try:
            commit = (
                head
                if head == ref.commit
                else store._commit_on(ref.session, ref.commit, legacy_tags=False)
            )
        except UnknownBranchError:
            raise CommitNotFoundError(str(ref)) from None
        return store._frozen_commit(repo, ref.session, commit)


def store(
    path: str | Path | None = None,
    *,
    backend: Backend = "kvgit",
    kv: Any = None,
    chunk_files_at: int | None = None,
    provider: StoreProvider | None = None,
    provider_factory: "Callable[[str], WorkspaceProvider] | None" = None,
    memory: bool = False,
    traces: "Mapping[str, TraceSource] | None" = None,
    schedule_min_interval: int = 60,
) -> Store:
    """Build a :class:`Store` (sugar, matching ``nontainer.workspace``)."""
    return Store(
        path,
        backend=backend,
        kv=kv,
        chunk_files_at=chunk_files_at,
        provider=provider,
        provider_factory=provider_factory,
        memory=memory,
        traces=traces,
        schedule_min_interval=schedule_min_interval,
    )
