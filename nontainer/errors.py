"""nontainer exceptions."""


class WorkspaceError(Exception):
    """Base class for nontainer errors."""


class WorkerSetupError(WorkspaceError):
    """``PythonConfig.worker_setup`` failed on a new worker.

    Raised by the call that needed the worker (or by ``Runtime.warm``).
    The worker was killed, so nothing it half-prepared serves a call;
    the next call starts a fresh one and runs the setup again.
    """


class NotSupportedError(WorkspaceError):
    """The active provider lacks the capability for this operation.

    Raised by e.g. ``Workspace.fork()`` on an unversioned provider. Check
    ``workspace.caps`` before calling capability-gated methods.
    """


class SessionIdError(WorkspaceError):
    """Session id failed validation (see ``SESSION_ID_RE``).

    Session ids often flow from untrusted input and become storage
    paths / branch names; invalid ids are rejected before any lookup.
    """


class CommitNotFoundError(WorkspaceError):
    """A commit was named and the provider doesn't have it.

    ``checkout()`` given an id that is not a commit on the session, or
    a tag verb given a name the store doesn't hold.
    """


class CommitExpiredError(CommitNotFoundError):
    """A commit was named and its files have expired.

    ``Store.expire`` removed what the commit held and kept its record:
    it is still in the log, with its message and time, and nothing can
    read, restore, diff or fork it. A kind of
    :class:`CommitNotFoundError`, so code that already handles a commit
    it cannot open handles this.
    """


def commit_expired(commit: str, before: str | None = None) -> CommitExpiredError:
    """The refusal for an expired commit; with ``before``, for what
    ``commit`` changed when that one, which it followed, has expired."""
    if before is None:
        return CommitExpiredError(
            f"commit {commit[:7]} has expired: only its log entry is left"
        )
    return CommitExpiredError(
        f"what {commit[:7]} changed can't be read any more: the commit "
        f"before it, {before[:7]}, has expired"
    )


def base_expired(verb: str, source: str, base: str) -> CommitExpiredError:
    """The refusal for a merge or a diff of ``source`` whose starting
    point, the commit it last met this session at, has expired."""
    return CommitExpiredError(
        f"can't {verb} {source}: where the two last met ({base[:7]}) has "
        f"expired.\nws-git checkout {source} -- <paths> takes its files."
    )


class BookkeepingLost(WorkspaceError):
    """Something landed in the store and the record naming it did not.

    An agent commit, or a merge, is one store commit; the head that
    names it as the session's is another. Only a concurrent writer on
    the same session can come between the two, and only after the retry
    that reconciles with it has also failed. What landed is in the
    store either way — the message names it — but the session's ws-git
    head still points at the commit before it, and the message says
    what gets it back: running the verb again where the operation can
    be repeated (a commit), or ``ws.index.checkout(<id>)`` where it
    cannot (a merge, which is already in the store).
    """


class SessionsError(WorkspaceError):
    """A delegation verb was given something it cannot act on.

    A job name no session ever had, a result asked of a job whose
    answer was discarded — the everyday refusals of the ``sessions``
    surface, where the fix is to name a job that exists (``list`` shows
    them) rather than to retry.
    """


class JobRunning(SessionsError):
    """The delegate has not answered yet.

    Delivery is pull: a job is asked on one turn and collected on a
    later one. Raised rather than blocked on, so a caller that wanted
    to wait can say so (``ask(..., wait=True)``) and one that did not
    gets its turn back.
    """


class BranchExpired(SessionsError):
    """The job's branch was swept, so there is nothing left to read.

    A delegate's branch is retained on an idle TTL: the sweep the
    embedder schedules (``CallTable.sweep``) deletes the branch of a
    finished job that has gone idle for long enough and nobody pinned.
    The child's record stays — the sweep is not a deletion of the
    record — so the verbs that need the branch say what happened and
    name the way forward, which is to ask again and pin the next one.
    """


class TurnInProgress(WorkspaceError):
    """A turn is already open on this workspace.

    A workspace has one writer, and a turn is that writer from its
    beginning to its end: a second turn opened beside it would land its
    run in the first one's commit. End the open turn first, or run the
    second on a fork (a delegate is a workspace of its own)."""


class ScopeClosed(WorkspaceError):
    """A call was started in a turn attempt that was stopped.

    ``CallTable.cancel(scopes=)`` closes a turn's scope, as
    ``CallTable.unsay(runs)`` closes a cut turn's, and a turn that
    ends cancelled or interrupted closes its own: a call starting in it
    afterwards (a tool call already on its way when the stop came) is
    refused, and runs nothing."""


class CallLost(WorkspaceError):
    """A call's row was found lost before the call claimed its landing:
    its table's lease on it lapsed (``orphan_after``), and the session's
    agent was told it was lost. :func:`nontainer.calls.land_call` lands
    nothing for it."""


class LegacyLayoutError(WorkspaceError):
    """A branch head still carries the layout written before monkeyfs 0.1.10.

    That layout kept every file's metadata in one ``__vfs_metadata__``
    table and nontainer's working directory under ``__cwd__``. Nothing
    reads either as live state any more, so a writable workspace
    refuses a head that carries one rather than half-read it, and so
    does a merge of one. The fix is a one-time migration, which the
    message spells out: :meth:`Store.migrate_layout`, or ``python -m
    nontainer.migrate`` from a shell. Frozen reads of such a tree (a
    tag, a publication, ``store.resolve``) are not refused.

    ``session`` names the branch and ``keys`` the legacy keys its head
    carries.
    """

    def __init__(
        self,
        session: str,
        keys: "tuple[str, ...]",
        *,
        store: "str | None" = None,
        backend: str = "kvgit",
    ) -> None:
        self.session = session
        self.keys = tuple(keys)
        self.store = store
        self.backend = backend
        if store is None:
            how = (
                "nontainer.migrate.migrate_provider(provider) on this "
                "session's provider, or Store(<path>).migrate_layout"
                f"([{session!r}]) for a store"
            )
        else:
            import shlex

            # "--opt=value" rather than "--opt value": a session id may
            # start with "-", which argparse would read as another option.
            flag = "" if backend == "kvgit" else f" --backend={backend}"
            arg = "" if backend == "kvgit" else f", backend={backend!r}"
            how = (
                f"python -m nontainer.migrate --store={shlex.quote(store)}{flag} "
                f"--session={shlex.quote(session)}, or Store({store!r}{arg})"
                f".migrate_layout([{session!r}])"
            )
        super().__init__(
            f"session {session!r} carries the layout written before monkeyfs "
            f"0.1.10 ({', '.join(self.keys)}), which this version no longer "
            f"reads as live state. Migrate it once, then retry: {how}. A "
            "dry run (--dry-run, or dry_run=True) reports what would change."
        )

    def for_store(self, store: "object") -> "LegacyLayoutError":
        """The same refusal, naming the store the session lives on, so
        the command in the message runs as written."""
        path = getattr(store, "path", None)
        if getattr(store, "_provider_factory", None) is not None:
            # The layout is the factory's: no path names it.
            path = None
        return LegacyLayoutError(
            self.session,
            self.keys,
            store=None if path is None else str(path),
            backend=getattr(store, "backend", "kvgit"),
        )


class LegacyDiskStoreError(WorkspaceError):
    """A disk store written by nontainer 0.16 or earlier, in the layout
    kvgit 0.4 kept, which kvgit 0.5 does not read.

    The fix is a one-time copy into the current format, which the
    message spells out: ``python -m nontainer.store_upgrade <directory>``
    from a shell, or :func:`nontainer.store_upgrade.upgrade`, run with
    nothing else using the store. ``directory`` is the store's kvgit
    directory.
    """

    def __init__(self, directory: str) -> None:
        self.directory = directory
        super().__init__(
            f"{directory!r} holds a store written by nontainer 0.16 or earlier, "
            "in a disk format this kvgit does not read. Move it once, with "
            "nothing else using the store: python -m nontainer.store_upgrade "
            f"{directory!r}"
        )


class HeadMoved(WorkspaceError):
    """A guarded write found this session's head somewhere other than
    the commit the caller expected.

    Both ``ws.commit`` and ``ws.land`` accept ``expect_head`` to guard a write.
    The check is the commit's own compare-and-swap, so a head another
    process moved is refused as well, and nothing is written either
    way. ``expected`` is the commit the caller named and ``head`` the
    one found.
    """

    def __init__(self, message: str, *, expected: str, head: "str | None") -> None:
        super().__init__(message)
        self.expected = expected
        self.head = head


class LandConflict(WorkspaceError):
    """A change can't land because this session changed the same
    things differently since its base.

    ``ws.land`` never writes conflict markers or leaves merge state: a
    file or cache key that both sides changed to different values
    refuses the whole change, with nothing written. ``conflicts`` names
    them, files by path and cache keys as ``cache:<key>``.
    """

    def __init__(self, message: str, *, conflicts: "tuple[str, ...]") -> None:
        super().__init__(message)
        self.conflicts = tuple(conflicts)


class ChangesTooLarge(WorkspaceError):
    """A change between two states is larger than the caller would
    inspect.

    ``store.changes(..., max_entries=, max_bytes=)`` measures the change
    from the store's own records before it reads anything of it, and
    raises this when either bound is passed. ``entries`` counts the
    files, directories and cache keys that changed; ``stored_bytes`` is
    what the change stores: the stored size of every file and cache
    value it adds or replaces.
    """

    def __init__(self, message: str, *, entries: int, stored_bytes: int) -> None:
        super().__init__(message)
        self.entries = entries
        self.stored_bytes = stored_bytes
