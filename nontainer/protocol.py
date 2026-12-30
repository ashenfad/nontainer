"""The seams: where workspace state lives, and how code runs on it.

``WorkspaceProvider`` (below) is the substrate seam; ``Executor``
(further down) is the execution seam. ``SessionRunner`` is the loop
seam: it is what ``nontainer.sessions`` hands each delegation to, so an
embedder's agent loop is the implementation.

A provider supplies three things:

1. ``fs``  — a filesystem satisfying termish's ``FileSystem`` protocol
   (16 methods). termish executes shell commands against it; monkeyfs
   routes sandboxed ``open()`` / ``os.*`` through it.
2. ``kv``  — a ``MutableMapping[str, Any]`` for small values. nontainer
   builds the agent-facing ``cache`` on top (prefix-scoped, key rules,
   picklability checks).
3. Versioning verbs — gated by ``Capabilities`` rather than pretended
   equivalence. A provider that can't fork says so; the toolkit layer
   degrades honestly instead of emulating badly.

A WorkspaceProvider serves one session. A StoreProvider can open
those handles, enumerate session heads and supply frozen snapshots.

The two that ship, under ``nontainer.providers``:

- ``KvgitProvider``   (default) — a kvgit ``Worktree`` per session branch.
  staging=True, cheap_fork=True, merge=True, tags=True, index=True.
- ``AgentFSProvider`` (spike, the ``[agentfs]`` extra) — Turso AgentFS
  via its Python SDK. sql_audit=True, fuse_mount=True (opt-in);
  versioning is not wired, so the commit verbs raise there too.

Concurrency note: workspace providers are NOT thread-safe, and don't need to
be — ``Workspace`` owns the single-writer invariant: its mutating
public methods hold an internal ``RLock``, so a harness that threads
parallel tool calls onto one session (not hypothetical: agno's
``arun()`` executes sync tools concurrently, including parallel calls
from one model turn) serializes safely instead of corrupting staged
state. Embedders driving a *provider* directly (bypassing Workspace)
take on serialization themselves.
"""

from __future__ import annotations

import errno
import posixpath
import re
from collections.abc import Callable, Collection, Iterable, Mapping, MutableMapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from .errors import WorkspaceError

if TYPE_CHECKING:
    from .store import Ref
    from .workspace import PythonConfig, PythonResult, TerminalResult

# Session ids become branch names / storage paths / db filenames.
# A single dot can prefix an ordinary ID. Never allow path components
# "." or "..", separators, or a final newline (even with re.match).
SESSION_ID_RE = re.compile(r"^\.?[A-Za-z0-9_-][A-Za-z0-9_.-]*\Z")


#: A commit id typed SHORT: hex, at least seven characters, and less
#: than a whole one. Seven is git's abbreviation and the length every
#: ws-git line prints, so what a caller reads off a log line is what
#: this matches. A whole id, a session name, ``HEAD`` and anything else
#: fall outside it and are never expanded.
SHORT_ID_RE = re.compile(r"[0-9a-f]{7,39}")


def read_files(files: Mapping[str, Any], paths: Iterable[str]) -> dict[str, Any]:
    """The values of those ``paths`` that ``files`` holds.

    One batched read where the view offers ``get_many`` (the provider's
    tree views do), one read per path where it does not — a plain dict
    standing in for the empty tree, say.
    """
    batch = getattr(files, "get_many", None)
    if batch is not None:
        return batch(paths)
    return {path: files[path] for path in paths if path in files}


def clear_way(fs: Any, path: str, cleared: list[str] | None = None) -> None:
    """Make way for a file at ``path``: remove the directory there when
    it holds nothing but directories, deepest first, appending each one
    removed to ``cleared``.

    For a write that lands a file where the tree has a directory (a
    restore, a harvest, across a directory/file swap). Directories are
    not tracked, so what is left of one once its files are gone is only
    in the way, and git clears it the same way. One that still holds a
    file is refused with ``IsADirectoryError``: writing over it would
    leave the path both a file and a directory, and removing it would
    lose what no commit holds. ``cleared`` is filled as it goes, so a
    caller undoing a failure can make them again.
    """
    if not fs.isdir(path):
        return
    below = [posixpath.join(path, rel) for rel in fs.list(path, recursive=True)]
    held = sorted(p for p in below if not fs.isdir(p))
    if held:
        raise IsADirectoryError(
            errno.EISDIR,
            f"{path} is a directory holding {len(held)} file(s) "
            f"({', '.join(held[:3])}{', ...' if len(held) > 3 else ''}), "
            "so a file can't be written there",
            path,
        )
    for directory in sorted(below, key=lambda p: p.count("/"), reverse=True) + [path]:
        fs.rmdir(directory)
        if cleared is not None:
            cleared.append(directory)


def expand_commit(commit: str, ids: "Iterable[str]", *, where: str) -> str:
    """A commit id typed short → the whole one it names among ``ids``.

    One rule wherever a commit id is typed: a unique prefix of seven hex
    characters or more expands, an ambiguous one raises ``ValueError``
    naming the commits it could mean, and anything else — a whole id, a
    prefix nothing matches, a name — comes back unchanged so that the
    read which follows judges it and refuses it in its own words.

    ``where`` names the history searched, for the ambiguous message
    ("on session 'x'").
    """
    if not isinstance(commit, str) or not SHORT_ID_RE.fullmatch(commit):
        return commit
    matches = sorted({cid for cid in ids if cid.startswith(commit)})
    if len(matches) == 1:
        return matches[0]
    if not matches:
        return commit
    named = ", ".join(cid[:12] for cid in matches)
    raise ValueError(
        f"ambiguous commit {commit!r} {where}: it names {len(matches)} "
        f"commits ({named}) — type more of the id."
    )


def frozen_where(at: "str | None", kind: "str | None" = "tag") -> str:
    """Where a frozen snapshot was opened, as its refusals say it: at a
    tag by name, at a commit by its first seven characters, or nowhere
    named. ``kind`` says which of the two ``at`` is, as the provider
    recorded it (``frozen_kind``): the spelling cannot, since a session
    tag may be named like a commit id. A provider that records no kind
    names a tag, as every frozen read did before commits had one."""
    if not at:
        return ""
    if kind == "commit":
        return f" at commit {at[:7]}"
    return f" at tag {at!r}"


def not_on_session(session: str, commit: str) -> str:
    """Why a commit the store holds is not the one ``session@commit``
    names: it is on another line of history. One wording wherever a ref
    is read, store or workspace."""
    return (
        f"no commit {commit!r} on session {session!r}: the store holds it "
        "on another line of history, and a ref names the session whose own "
        f"history it is on (ws-git log {session} lists what this one holds)"
    )


def validate_session_id(session: str) -> str:
    """Return ``session`` unchanged or raise ``SessionIdError``."""
    from .errors import SessionIdError

    if not isinstance(session, str) or not SESSION_ID_RE.match(session):
        raise SessionIdError(
            f"Invalid session id {session!r}: must match "
            f"{SESSION_ID_RE.pattern} (one optional leading dot, no path separators)"
        )
    return session


@dataclass(frozen=True)
class Capabilities:
    """What a provider can actually do. Flags, not promises.

    ``versioned`` is the master switch: when False, ``commit`` /
    ``checkout`` / ``history`` / ``fork`` all raise ``NotSupportedError``
    and the remaining flags are meaningless.
    """

    versioned: bool = True
    staging: bool = False
    """Writes accumulate invisibly-to-other-sessions until
    ``commit()``; ``discard()`` drops them. When False, writes are
    durable immediately and ``discard()`` raises."""

    cheap_fork: bool = False
    """Fork is O(1) with shared storage (kvgit branch). When False but
    ``versioned``, fork may still work — just expensively (file copy)."""

    merge: bool = False
    """This branch can merge another branch's HEAD (CAS + key-level
    three-way merge with conflict markers). The same engine is what
    applies one commit's change to this tree (``apply``), so the flag
    implies both verbs and the ``commit_at`` lookup that names the
    commits an apply resolves between."""

    sql_audit: bool = False
    """Operation-level audit log queryable with SQL (AgentFS)."""

    fuse_mount: bool = False
    """``mount()`` can expose the workspace at a real path for
    subprocesses / C extensions."""

    tags: bool = False
    """Commits can be given names that outlive the call that made
    them: immutable references that also anchor garbage collection, so
    a named commit (and everything it descends from) is kept for as
    long as the name exists. When False, ``tag`` / ``tags`` /
    ``tag_info`` / ``delete_tag`` / ``at_tag`` raise
    ``NotSupportedError``. It does not gate ``diff``: comparing two
    commits is a versioning question, and a name is one way to reach a
    commit rather than what makes two of them comparable. Reaching one
    needs no name either: ``Store.resolve`` opens a frozen workspace at
    a ``session@commit`` ref (``caps.versioned``)."""

    index: bool = False
    """Keyed commits are available, so the agent-facing git fiction is:
    ``commit_keys`` can commit a subset of the tree, which is what lets
    an agent's own commit hold exactly what the agent staged while the
    framework goes on committing everything for durability (see
    ``nontainer/agentgit.py``). Appended last so earlier positional
    ``Capabilities(...)`` constructions keep their meaning."""

    land: bool = False
    """``land`` applies the change between two commits of any session
    here as one framework commit: files and cache, with the
    session's own bookkeeping left as it is (see ``Workspace.land``).
    When False, ``land`` raises ``NotSupportedError``."""

    inspect: bool = False
    """Exact commit_at lookup, including session membership, independent
    of three-way merge. Existing merge providers already supply it."""


@dataclass(frozen=True)
class CommitInfo:
    """One entry in ``history()``."""

    id: str
    """Provider-scoped opaque id (kvgit: commit hash)."""

    time: float
    """Unix epoch seconds."""

    # A mapping field is left out of the hash: a frozen record hashes
    # whatever its metadata holds, and a dict has no hash of its own.
    info: dict[str, Any] = field(default_factory=dict, hash=False)
    """Caller-supplied metadata (``{"tool": "run_python", ...}``)."""

    tree: str | None = None
    """Hash of the commit's content (kvgit: the keyset root) —
    the identity of *what the files and cache are*, as opposed to
    ``id``, the identity of *this point in history*. Equal trees mean
    identical content, whatever the metadata, ancestry or time around
    it; that implication runs one way only, because a store may stamp
    each write with when it happened (kvgit does), so rewriting a value
    with the same bytes still yields a different tree. ``None`` on
    providers with no such hash."""

    parents: tuple[str, ...] = ()
    """The ids this commit descends from, as the provider records them.
    One for an ordinary commit, two for a merge (the first is the side
    the merge was made from, so the diff against it is the merge's own
    work), empty for a root commit and for a provider whose history is
    a list rather than a graph."""

    expired: bool = False
    """Whether what the commit held has expired (``Store.expire``): the
    record is all there is, and reading, restoring, diffing or forking
    it raises :class:`~nontainer.errors.CommitExpiredError`."""


@dataclass(frozen=True)
class TagInfo:
    """What a provider records about one tag."""

    name: str
    """The name as the caller gave it — no scope prefix."""

    scope: str
    """``"session"`` or ``"store"`` (see ``WorkspaceProvider.tag``), or
    ``"index"`` for one of the agent's own ws-git bookmarks, which no
    provider records — a workspace fills that one in from the blob."""

    id: str
    """The commit the tag names."""

    tree: str | None
    """The tagged commit's content hash (see
    ``CommitInfo.tree``)."""

    time: float | None
    """When the tag was made, unix epoch seconds. ``None`` when the
    provider has no record of it."""

    info: dict[str, Any] | None = field(hash=False)
    """Caller metadata passed to ``tag()``, or ``None``."""

    dangling: bool
    """The named commit is not in the store — damage rather than an
    ordinary state, and such a tag keeps nothing alive."""


@dataclass(frozen=True)
class WorkspaceDiff:
    """What changed between two commits, as workspace file paths.

    Absolute VFS paths, the way agent code and ``ws.files.fs`` name files
    (``/workspace/data/in.csv``). Framework keys — the cache, the
    stored conversation, the filesystem's own bookkeeping — are not
    files and never appear here.

    ``modified`` holds the paths whose BYTES differ between the two
    commits. A file re-saved with the content it already had is not
    a change here, even where the store's own key-level diff counts the
    write — the provider compares the content.
    """

    added: frozenset[str]
    removed: frozenset[str]
    modified: frozenset[str]

    seed: tuple[str, ...] = ()
    """The paths the session this diff ENDS at was SEEDED with, when it
    was narrowed (see ``Workspace.fork(paths=)``); empty when it sees
    the whole tree. What :attr:`in_seed` and :attr:`elsewhere` group
    by, so a caller reading a delegate's diff can tell the work it sent
    the delegate to do from everything else it touched — the merge
    takes both, and the grouping is what stops the second from going
    unnoticed. The seed, not the delegate's current view: a file the
    delegate created is in its view because it made it, and that is
    precisely a change the caller has not seen before."""

    @property
    def paths(self) -> frozenset[str]:
        """Every path this diff names, however it changed."""
        return self.added | self.removed | self.modified

    @property
    def in_seed(self) -> frozenset[str]:
        """Changed paths under the seed. Everything, with no seed."""
        if not self.seed:
            return self.paths
        return frozenset(p for p in self.paths if self._seeded(p))

    @property
    def elsewhere(self) -> frozenset[str]:
        """Changed paths outside it — collateral, and usually the point
        of looking. Empty with no seed."""
        if not self.seed:
            return frozenset()
        return frozenset(p for p in self.paths if not self._seeded(p))

    def _seeded(self, path: str) -> bool:
        return any(path == e or path.startswith(e + "/") for e in self.seed)


@dataclass(frozen=True)
class MergeOutcome:
    """What merging another branch produced, as workspace file paths.

    ``merged`` tells whether a commit was created. File conflicts
    materialize as conflict markers IN that commit (flagged here, never
    blocking): resolve with ordinary edits and commit. ``merged``
    False with ``commit`` None means nothing changed, and ``conflicts``
    says why: non-file contested state, which no merge function can
    resolve, aborts untouched and is named there, while an empty
    ``conflicts`` means there was nothing to do — the change is
    already in this tree, or the two commits differ in nothing.
    ``conflicts`` names the paths needing resolution (raw store keys
    for non-files); ``auto_merged`` names what landed without judgment.

    The same shape answers ``apply`` (revert, cherry-pick), which is
    the merge engine with the base named rather than found.
    """

    merged: bool
    commit: str | None
    conflicts: tuple[str, ...]
    auto_merged: tuple[str, ...]


@dataclass(frozen=True)
class WorkspaceStatus:
    """Staged vs unstaged file paths plus live merge context.

    Everything here is relative to the AGENT's last commit, not the
    store's head: the framework's own commits (a turn, a session db)
    move the store and leave this untouched.
    """

    branch: str
    staged: tuple[str, ...]
    """Indexed paths that differ from the agent's last commit — what
    ``ws.index.commit()`` would take."""
    unstaged: tuple[str, ...]
    """Modified paths outside the index."""
    merge_source: str | None
    """Session the outstanding merge came from, or ``None``. Recorded
    by the merge and dropped once its markers are gone."""
    merge_unresolved: tuple[str, ...]
    """Paths the merge left marked that still carry markers (empty
    unless a merge is outstanding), so resolving them one at a time
    shows progress."""
    added: tuple[str, ...] = ()
    """Of the staged and unstaged paths, those new since the agent's
    last commit (every one, before the first commit)."""
    removed: tuple[str, ...] = ()
    """Of the staged and unstaged paths, those deleted since it."""


@runtime_checkable
class StoreProvider(Protocol):
    """Session discovery and access for Store(provider=...).

    The caller owns this object. Each successful open or snapshot returns
    an independent WorkspaceProvider that the consumer closes.
    """

    def open(self, session: str, *, create: bool = True) -> WorkspaceProvider:
        """Resume a session, creating it only if requested. With create=False
        a missing session raises WorkspaceError without writing anything,
        even if deletion races the open."""
        ...

    def heads(self) -> Mapping[str, str | None]:
        """A sample of real session IDs and their full committed IDs.
        Use None for an unversioned session. Omit internal names and tags."""
        ...

    def snapshot(self, ref: Ref) -> WorkspaceProvider:
        """Freeze an exact session commit without creating a session.

        Resolve short IDs on that session's own line. Refuse a missing
        session or a commit outside its history with CommitNotFoundError.
        The handle must report frozen=True and the full head. Later commits
        cannot change its reads. Retention after deletion is backend-specific.
        Unversioned stores raise NotSupportedError.
        """
        ...


class WorkspaceProvider(Protocol):
    """Substrate contract. See module docstring for the three surfaces.

    Every member below is one the framework calls without a guard, so a
    provider that omits one is not a provider a workspace can drive;
    the capability a member needs is named in its own docstring, and a
    provider without that capability raises ``NotSupportedError`` there
    rather than leaving the attribute off.

    Three optional methods are probed separately so existing providers keep
    their ordinary commit signature and remain runtime-compatible.

    * ``commit_if_head(expected, info=None) -> str`` requires versioning
      and staging. Check the handle base and atomically guard publication
      against the live head. Raise HeadMoved without writing or discarding
      pending edits on mismatch. Check even an empty commit.
    * ``refresh()`` re-reads the live head in place, preserving the fs and
      kv objects and invalidating caches. This low-level operation may
      discard staging. Workspace.refresh refuses a dirty handle first.
    * ``keep_scratch(patterns=, tmp=) -> ScratchState`` keeps what ``fs`` writes at
      the patterns in memory, out of every commit, and shows ``/tmp`` without
      its being made (:mod:`nontainer.scratch`). Without it a workspace
      refuses ``scratch=``, and makes ``/tmp`` as it makes its root.
    """

    # -- identity ------------------------------------------------------

    @property
    def session(self) -> str: ...

    @property
    def caps(self) -> Capabilities: ...

    @property
    def frozen(self) -> bool:
        """This handle is a snapshot: reads work, nothing commits.

        True only for what :meth:`at_tag` (or a store-level frozen
        open) returns. Every other handle answers False, including one
        on a substrate that has no tags to freeze at — a provider with
        nothing to snapshot is not frozen, it is ordinary.
        """
        ...

    @property
    def frozen_at(self) -> str | None:
        """The tag this snapshot was opened at, or ``None``.

        ``None`` whenever :attr:`frozen` is False, and also for a
        snapshot opened at a bare commit rather than at a name — the
        attribute says which NAME was asked for, not which state is
        held.
        """
        ...

    # -- surfaces ------------------------------------------------------

    @property
    def fs(self) -> Any:
        """Filesystem satisfying termish's ``FileSystem`` protocol.

        Typed ``Any`` to avoid a hard import here; implementations
        return a termish-compatible object (monkeyfs ``VirtualFS`` /
        ``IsolatedFS``, or an AgentFS adapter).
        """
        ...

    @property
    def kv(self) -> MutableMapping[str, Any]:
        """Small-value store backing the agent cache.

        Values must round-trip pickle (kvgit) or the provider's own
        encoding (AgentFS: JSON — the Cache layer surfaces encoding
        failures at write time either way).
        """
        ...

    @property
    def dirty(self) -> bool:
        """Staged-but-uncommitted changes exist. Always False for
        providers without ``caps.staging``. Used by the apps extra to
        decide whether a failed handler can be rolled back atomically
        (``discard()``) without destroying unrelated pending work."""
        ...

    # -- versioning (gated by caps.versioned) --------------------------

    @property
    def head(self) -> str:
        """Id of the current (latest) commit. Staged-but-uncommitted
        changes are NOT captured by it — check ``dirty``. Raises
        ``NotSupportedError`` for unversioned providers."""
        ...

    def commit(self, info: dict[str, Any] | None = None) -> str:
        """Atomically capture fs + kv as one commit; return its id.

        Everything uncommitted, always: this is the framework's
        durability verb, and code around a workspace can only rely on
        it if its scope never depends on what the agent has staged.
        ``commit_keys`` is the subset one.

        With ``caps.staging``, this is the moment staged writes become
        visible/durable. Without staging, it's a marker over already-
        durable state (AgentFS: snapshot).
        """
        ...

    def checkout(
        self,
        commit_id: str,
        *,
        info: dict[str, Any] | None = None,
        adjust: Callable[[MutableMapping[str, Any]], Any] | None = None,
    ) -> str:
        """Make fs + kv what they were at a commit; return the new id.

        APPENDS: the state is restored by writing it, so the result is
        a new commit whose keyset equals the target's — everything the
        session holds, not only its files — and every commit made
        since the target is still in ``history()``. Nothing here moves
        a branch head backward; only store-level admin does.

        It CONVERGES on the target: a write another handle lands on
        the session while this is in flight is superseded rather than
        carried into the result, and the caller finds it in
        ``history()`` like any other commit.

        Uncommitted writes are replaced by the restored state, since
        that is what "make the workspace what it was" means; a caller
        that wants them gone on their own terms calls ``discard()``
        first. When the working state already equals the target,
        nothing is committed and the current head comes back.

        ``info`` is merged into the commit's own metadata.

        ``adjust``, when given, is called once with a mutable view of
        the target's state, and what it writes or deletes there lands
        as part of the restore — in the same commit, and converged on
        like the rest of the target. The commit itself is not changed.
        The workspace uses it to keep a restored conversation naming
        this session.
        """
        ...

    def history(self, *, limit: int | None = None) -> Iterable[CommitInfo]:
        """Commits, newest first."""
        ...

    def fork(self, name: str, *, at: str | None = None) -> "WorkspaceProvider":
        """New independent session seeded from current state.

        kvgit: O(1) branch. AgentFS: file copy. ``name`` is validated
        like a session id and must not already exist.
        """
        ...

    def discard(self) -> None:
        """Drop uncommitted staged writes (requires ``caps.staging``)."""
        ...

    # -- tags (gated by caps.tags) -------------------------------------

    def tag(
        self,
        name: str,
        *,
        at: str | None = None,
        info: dict[str, Any] | None = None,
        scope: str = "session",
    ) -> str:
        """Name a commit immutably; return the commit id.

        Two scopes, and nontainer picks which one applies rather than
        leaving the namespace to embedders:

        - ``"session"`` (default) — the name belongs to this session.
          ``tags()`` lists only its own, two sessions can both hold a
          ``v1``, and deleting the session deletes them.
        - ``"store"`` — the name belongs to no session. It is visible
          from every session on the store and survives the deletion of
          the session that made it: the scope for a publication that
          must outlive its author.

        Tags never move: an existing name raises rather than being
        repointed. ``at`` defaults to the current head; ``info`` must be
        JSON-serializable.
        """
        ...

    def check_tag(self, name: str, *, scope: str = "session") -> None:
        """Validate a name and scope without writing anything.

        The rules ``tag`` would apply, available before the commit a
        caller may have to make first: a workspace with staged work
        commits before naming it, and a name rejected afterwards
        would leave that commit behind for nothing. Raises the same
        ``ValueError`` ``tag`` raises.
        """
        ...

    def tags(self, *, scope: str = "session") -> dict[str, str]:
        """Tag name (no scope prefix) → commit id, in one scope."""
        ...

    def tag_info(self, name: str, *, scope: str = "session") -> TagInfo | None:
        """Describe one tag, or ``None`` if there is no such tag."""
        ...

    def delete_tag(self, name: str, *, scope: str = "session") -> None:
        """Drop a tag. The commit it named survives only if
        something else still reaches it."""
        ...

    def at_tag(self, name: str, *, scope: str = "session") -> "WorkspaceProvider":
        """A FROZEN provider over the tagged commit.

        Reads see the tagged state. Nothing can commit: ``commit``,
        ``checkout``, ``fork``, ``tag`` and ``delete_tag`` raise
        ``NotSupportedError``; writes may stage (so ``dirty`` can become
        True) but have nowhere to land, and ``discard`` drops them.

        Such a provider reports :attr:`frozen` True and
        :attr:`frozen_at` the name it was opened at.
        """
        ...

    def diff(self, a: str, b: str) -> WorkspaceDiff:
        """File-level changes between two commit ids (requires
        ``caps.versioned``, not ``caps.tags``)."""
        ...

    def merge(
        self,
        source: str,
        *,
        at: str | None = None,
        info: dict[str, Any] | None = None,
        ignore: Callable[[str], bool] | None = None,
    ) -> MergeOutcome:
        """Merge another branch into this one (requires ``caps.merge``).

        ``source`` names the branch. ``at`` names the commit ON that
        branch whose state to merge; ``None`` means the branch's
        current head, and either way anything uncommitted on the source
        is not included. Both keywords are always passed, so a provider
        must accept them: ``at`` is how a caller merges a state the
        source has moved on from — the agent-facing git merges a
        session's last AGENT commit rather than whatever the framework
        committed for it since.

        Refuses with ``WorkspaceError`` on uncommitted changes here
        (commit or discard first) and with ``ValueError`` for unknown
        or self branches; an ``at`` the provider does not have raises
        ``CommitNotFoundError``. Providers without the capability raise
        ``NotSupportedError``. ``info`` is caller metadata recorded on
        the merge commit (and on any follow-up the merge needs), which
        is how the agent-facing git threads a merge into its own graph.
        ``ignore`` names paths that are never work (see
        :mod:`nontainer.ignore`): this side keeps its own copy of each,
        whatever the source did to it. Always passed, like the others.
        """
        ...

    def apply(
        self,
        base: str | None,
        theirs: str | None,
        *,
        info: dict[str, Any] | None = None,
        ignore: Callable[[str], bool] | None = None,
        paths: Collection[str] | None = None,
        admit: Callable[[list[str]], None] | None = None,
    ) -> MergeOutcome:
        """Apply the change between two commits here (requires
        ``caps.merge``).

        The three-way of a merge with the base NAMED rather than found:
        for every key that differs between ``base`` and ``theirs``, the
        working tree is resolved against those two sides by the rules
        that provider's merge resolves by, and the result lands as ONE
        appended commit whose only parent is the current head. Which is
        why one primitive spells two verbs: a revert names the commit
        as ``base`` and its parent as ``theirs``, a cherry-pick names
        them the other way about.

        ``None`` on either side names the tree before anything, so the
        change a first commit made can be applied and undone like any
        other. Either id may name a commit on another session: a change
        is content, and reading it takes no place in anyone's graph.

        ``theirs`` and ``base`` are recorded on the commit as soft
        references, never as parents — applying one commit's change
        does not make its history this session's — alongside whatever
        ``info`` the caller adds.

        Conflicts are spelled exactly as a merge's: markers land IN the
        commit and are reported in the outcome. Where the two commits
        differ in nothing, or in nothing this tree does not already
        hold, nothing is committed and the outcome says so. Refuses
        with ``WorkspaceError`` on uncommitted changes here; a commit
        the provider does not hold raises ``CommitNotFoundError``.
        Providers without the capability raise ``NotSupportedError``.
        ``ignore`` is a merge's: paths it names keep this side's copy.
        ``paths`` (absolute workspace paths) narrows the change to the
        files at or under them, and the directories that hold them;
        ``None`` applies all of it. ``admit``, when given, is called
        once with the workspace paths the resolved change writes or
        removes, before any of it is written; raising refuses the apply
        with nothing written, and what it writes to the tree rides the
        apply's commit (a narrowed view's write rule, put by the
        workspace).
        """
        ...

    def land(
        self,
        base: str,
        theirs: str,
        *,
        info: dict[str, Any] | None = None,
        expect_head: str | None = None,
        admit: Callable[[list[str]], None] | None = None,
    ) -> str | None:
        """Apply the change from ``base`` to ``theirs`` here as ONE
        appended commit carrying ``info``; returns its id, or ``None``
        when the change holds nothing this tree lacks (requires
        ``caps.land``).

        Unlike :meth:`apply`, what moves is the session's STATE: files
        (blobs and metadata rows) and cache keys. Everything else under
        the change, the ws-git blob, the view seed, the stored
        conversation and compaction's records among it, stays as this
        tree holds it.

        No conflict markers and no merge state: a file or cache key
        both this tree and the change touched, to different values,
        raises :class:`~nontainer.errors.LandConflict` with nothing
        written. Directory and file metadata merge field by field.

        ``expect_head`` names the commit this head must be: anything
        else raises :class:`~nontainer.errors.HeadMoved` with nothing
        written, decided by the commit's own compare-and-swap so a
        writer in another process cannot slip between the check and
        the commit. Without it, a head another writer moves is landed
        on afresh. Refuses with ``WorkspaceError`` on uncommitted
        changes here; a commit the provider does not hold raises
        ``CommitNotFoundError``. ``admit`` is :meth:`apply`'s.
        """
        ...

    def commit_at(
        self, commit: str, *, session: str | None = None
    ) -> CommitInfo | None:
        """One commit's record by id (requires caps.inspect or caps.merge);
        ``None`` when there is no such commit to read.

        ``history()`` walks one session's branch. This answers for any
        commit the substrate holds, which is what naming the change
        another session's commit made takes — its parents included,
        since a change is measured against where it came from.

        ``session`` narrows it to one branch: the commit must be one
        that session's history reaches, and a commit held elsewhere
        reads as absent, because a ref names a session AND a commit. A
        session the substrate does not have raises ``ValueError``.
        """
        ...

    # -- keyed commits and read views (gated by caps.index) ------------

    def commit_keys(
        self, info: dict[str, Any] | None = None, *, keys: Iterable[str]
    ) -> str | None:
        """Commit exactly these keys (requires ``caps.index``). Returns
        the new commit hash, or ``None`` when none of them had anything
        pending.

        ``keys`` are provider keys as stored (``__conversation__/index``) or
        absolute workspace paths, which the provider resolves to its
        own keys. Whatever bookkeeping a commit of those keys needs to
        be readable rides along.

        This is the one index-shaped primitive a substrate has to
        offer. The agent-facing git (``nontainer/agentgit.py``) is
        metadata over it: an agent commit is a keyed commit of exactly
        the tree the agent composed, made while the framework keeps
        committing everything for durability.
        """
        ...

    def files_at(self, commit: str) -> Mapping[str, Any]:
        """This session's files at one commit, by workspace path
        (requires ``caps.index``).

        A read view, not a copy: values are read on demand, so
        comparing two trees costs the blobs it actually reads. Unknown
        commits raise ``CommitNotFoundError``.
        """
        ...

    def working_files(self) -> Mapping[str, Any]:
        """The live working tree's files, by workspace path (requires
        ``caps.index``) — uncommitted writes included, uncommitted
        deletions excluded."""
        ...

    def working_diff(self, commit: str) -> WorkspaceDiff:
        """File-level changes from one commit to the live working tree
        (requires ``caps.index``).

        :meth:`diff` with the working tree — uncommitted writes and
        deletions included — as the second side: ``added`` is in the
        tree and not at ``commit``, ``removed`` the other way round, and
        ``modified`` differs in content. A provider should make this
        cost the change rather than the tree, which is why it is a
        method and not a comparison of :meth:`files_at` against
        :meth:`working_files`. ``seed`` is empty. Unknown commits raise
        ``CommitNotFoundError``.
        """
        ...

    def key_at(self, commit: str, key: str) -> Any:
        """One store key's value at a commit, or ``None`` if absent
        (requires ``caps.index``).

        The non-file half of :meth:`files_at`: what reads the
        framework's own planes — the ws-git blob, the view a session
        was seeded with — out of a commit without materializing a
        tree. ``key`` is a provider key as stored, not a workspace
        path. Unknown commits raise ``CommitNotFoundError``.
        """
        ...

    # -- reading across sessions ---------------------------------------

    def branch_head(self, session: str) -> str:
        """Another session's current commit on this substrate.

        A session is a branch, and several verbs are about a branch
        that is not this one: merging it, cherry-picking from it,
        attaching its tree, resolving a bare session name as a ref. A
        name the substrate does not hold raises ``ValueError``. An
        unversioned provider has no branches and raises
        ``NotSupportedError``.
        """
        ...

    def expand_commit(self, commit: str, *, session: str | None = None) -> str:
        """A commit id typed SHORT → the whole one it names.

        Every ref spelling nontainer prints is one it accepts back, and
        what it prints is seven characters of a commit id. A unique
        prefix of seven hex characters or more expands here, against
        the full history of the session that holds it — the framework's
        commits included, since a ref names a state and takes no place
        in anyone's graph.

        An ambiguous prefix raises ``ValueError`` naming the commits it
        could mean. Anything this provider cannot expand — a prefix
        nothing matches, a whole id, a name, anything on a substrate
        with no commit ids at all — comes back UNCHANGED, so the read
        that follows refuses it with the same not-found error a whole
        id nothing matches earns. Never raises for "no such commit".

        ``session`` names whose history to search; the default is this
        provider's own.
        """
        ...

    # -- power modes / lifecycle ---------------------------------------

    def mount(self) -> Any:
        """Context manager yielding a real ``Path`` (requires
        ``caps.fuse_mount``). See README for platform caveats."""
        ...

    def close(self) -> None:
        """Release resources (db handles, mounts). Idempotent."""
        ...


# ======================================================================
# The execution seam
# ======================================================================
#
# ``WorkspaceProvider`` says where state LIVES; ``Executor`` says how
# code RUNS against it. Both seams live here so an implementer of
# either reads one file, and so nothing has to import
# ``nontainer.executor`` (which pulls sandtrap and termish) just to
# type-check against the contract. ``executor.py`` re-exports these
# names, so existing imports keep working.
#
# The result and config types the contract speaks (``PythonResult``,
# ``TerminalResult``, ``PythonConfig``) stay in the workspace package:
# they are the public vocabulary, and importing them here at runtime
# would cycle (the workspace imports this module for the provider
# protocol). Under
# ``from __future__ import annotations`` every annotation below is a
# string, so the TYPE_CHECKING import is enough.


class HarvestLost(WorkspaceError, RuntimeError):
    """A remote executor lost its guest between a successful exec and
    the write harvest. The call is TORN, not cleanly absent: dud
    applies cache write-backs inside the successful exec, but fs
    writes cross only via the follow-up ``diff()`` — so the cache half
    may already be staged provider-side while the fs half died,
    unrecoverable, with the guest. Raised by :meth:`Executor.diff`
    (after recovering a fresh session) so the workspace can surface an
    errored result and unwind the staged half — an empty diff here
    would report success for a call whose fs effects silently
    vanished.

    A ``WorkspaceError``, so an embedder's one clause catches it;
    ``RuntimeError`` stays a base for code written against that."""


@dataclass(frozen=True)
class StagedDiff:
    """A remote executor's write harvest.

    A remote executor accumulates writes in its own staging area (an
    overlay upperdir, a scan-diff) rather than writing through to the
    provider; :meth:`Executor.diff` returns them as a ``StagedDiff``
    and the workspace stages them into the provider before its normal
    commit flow — so atomic commit + ``result.commit``
    semantics are identical across executors. ``LocalExecutor`` never
    constructs one: its writes land in the provider as they happen.
    """

    writes: Mapping[str, bytes] = field(hash=False)
    """Fs-root-relative path (no leading slash) -> full new content.
    Executors whose substrate roots the workspace elsewhere (dud's
    guest mount) translate to fs-root-relative before returning, so
    the workspace can stage without knowing the substrate layout.
    Whole-file payloads, not patches — the wire-format decision (dud
    PLAN #1): one encoding both scan-diff and overlay harvest emit."""

    deletes: tuple[str, ...] = ()
    """Fs-root-relative paths removed since the last harvest."""


@dataclass(frozen=True)
class ExecutionContext:
    """What :meth:`Executor.open` binds to: one session's workspace
    state, as executions see it.

    For ``LocalExecutor`` these are live references — execution works
    directly against the provider-backed objects, so writes land in
    the provider the moment they happen. A remote executor instead
    treats the context as the two ends of its transport: ``fs`` is
    what it materializes the guest tree from (and whose diff the
    workspace stages back), ``kv`` backs the cache service, and the
    rest is policy.
    """

    fs: Any
    """The workspace filesystem (termish protocol, mounts composed)."""

    kv: MutableMapping[str, Any] = field(hash=False)
    """The provider's kv store; the agent-facing cache builds on it."""

    commands: MutableMapping[str, Callable[..., Any]] = field(hash=False)
    """Injected terminal commands (termish ``CommandFunc``). A LIVE
    reference: the workspace mutates it after construction
    (``register_command`` — apps' curl) — bind the mapping, don't
    copy it."""

    python_config: PythonConfig

    cache_enabled: bool

    max_observation: int
    """Observation budget (chars) for rendered stdout/stderr. Applied
    executor-side because budget-aware rendering must happen where
    the printed objects live (see ``_render_prints``)."""

    head: "Callable[[], str | None] | None" = None
    """State-identity accessor: the commit id the workspace fs
    currently EQUALS — i.e. the provider head, but None whenever
    staging is dirty (the fs view then names no committed state) or the
    provider has no commit identity. Executors with reusable substrates
    (dud's VM pool) use it as a content-addressed state tag: a parked
    machine tagged with the same id can resume WITHOUT a tree push, so
    a tag must never name a state the tree doesn't exactly hold.
    Callable so it's read at tag time, not frozen at open."""

    frozen: bool = False
    """This workspace is a read-only snapshot at a tag.

    An executor that can refuse writes should: ``LocalExecutor`` needs
    no code for it, since the ``fs`` and ``kv`` bound here are already
    read-only views that raise where the write happens. An executor
    that runs against its own substrate (a guest tree) may write freely
    and report the harvest; the workspace refuses to absorb it and
    tells the caller the call was refused, so honouring the flag is an
    optimization, never the guarantee."""

    root: str = "/workspace"
    """The workspace root: the absolute VFS path agent-visible files
    live under — the ONE path contract shared across executors.
    ``LocalExecutor`` points sandtrap's module imports here; a VM
    executor mounts its guest workspace at this exact path, so an
    absolute path in agent code means the same file everywhere.
    ``"/"`` selects the pre-0.2 layout (files at the fs root — a VM
    guest can't mount there, so absolute paths diverge on VM rungs)."""

    shell_env: "MutableMapping[str, str] | None" = field(default=None, hash=False)
    """Shell variables for script executions: ``$VAR`` expansion on a
    termish rung, exported into the guest on a VM rung.

    The same mapping ``Runtime.env`` hands out, held here by
    reference for the reason ``commands`` is: the runtime publishes
    into it after construction (``nontainer.apps`` publishes
    ``$APP_ORIGIN``), so an executor that copied it at open would run
    every later call without those variables. Executors snapshot it
    PER CALL instead — a command mutating the mapping termish is
    handed must not leak into the next call.

    It belongs to the runtime that bound this context, not to the
    workspace: one workspace can carry several runtimes (an app served
    from a snapshot runs on its own), and each has its own variables.
    ``None`` for a hand-built context: no variables.
    """

    workspace: Any = None
    """The live workspace, for framework callbacks that must act AS it.

    Executors that call back into workspace state (dud's ws-git verb
    handler invoking the registered terminal command) bind this, not a
    snapshot: provider, lock, and command mapping are read per call.
    Same behavior as the local rung by construction — including its
    known holes (the fork-bleed tracked in #63), which a snapshot
    would merely diverge from. ``None`` when constructed by hand
    (tests, embedders): framework callbacks are then unoffered."""


@dataclass(frozen=True)
class ViewSpec:
    """A per-call restricted, budgeted execution — the apps extra's
    handler dispatch is the only consumer.

    This is the executor-neutral replacement for the old
    ``build_sandbox`` + ``exec_python(sandbox=...)`` pair. The caller
    declares the *intent* — a read-only filesystem/cache view, a
    tighter timeout/tick budget, contract classes that must be in the
    handler's scope — and each executor realizes it its own way:
    ``LocalExecutor`` builds a sandtrap sandbox (policy memoized), a
    remote executor sets a read-only mount / rejects the write-diff and
    injects the contract classes by import. No sandbox object crosses
    the seam, so nothing sandtrap-shaped rides on the ``Executor``
    protocol.
    """

    readonly_fs: bool = False
    """A read-only handler's view — a GET, any handler of a published
    app, and any handler under ``AppsConfig.readonly_handlers``: writes
    to the workspace fs are refused.

    An executor MUST honor it, and refuse with a ``PermissionError``
    whose message says "read-only": nothing checks after the call that
    a handler wrote nothing, so an executor that ignores the flag lets
    a handler's writes land. LocalExecutor wraps the fs in
    ``ReadOnlyFS`` (write-time ``PermissionError``); a remote executor
    rejects a non-empty write-diff after the call (rung-1 dud) or mounts
    read-only (VM rungs)."""

    readonly_cache: bool = False
    """The cache is read-only for this call, set wherever ``readonly_fs``
    is. Honored the same way, and a MUST in the same way: a write or
    delete raises ``PermissionError`` saying "read-only"."""

    timeout: float | None = None
    """Per-call wall-clock budget (else the config's)."""

    tick_limit: int | None = None
    """Per-call tick budget (LocalExecutor only; remote executors have
    no tick machinery and ignore it — wall-clock is the guard)."""

    extra_classes: tuple[type, ...] = ()
    """Classes the executed code must be able to name: apps' ``Request``
    / ``Response`` / ``HttpError``, and the encoder dispatch's trailer
    calls on the handler's return. LocalExecutor registers them in the
    sandbox policy; a remote executor imports them by qualified name, or
    builds them from their module's source where it cannot."""

    result_bytes: int | None = None
    """The largest ``bytes`` value the caller needs this execution to
    carry back (apps: the response body, under its size caps). An
    executor whose transport bounds what one execution returns sizes
    that bound to carry this much, up to its own
    ``view_result_limit``; one with no such bound ignores it. ``None``
    leaves the executor's defaults."""

    bind: tuple[tuple[str, str], ...] = ()
    """``(name, other)`` pairs: for this execution, the host object
    ``name`` IS the host object ``other`` — under the bare name and
    through ``from host import name`` alike, since both read the one
    binding. test_app's run against a test store is the consumer
    (``db`` bound to ``testdb``): the handler's code is the code that
    publishes, and only what it is handed changes. Both names must be
    host objects; the caller checks that before asking."""

    deadline: float | None = None
    """A hard limit on this call, in seconds from when the executor takes
    it (``None``: none). ``timeout`` is a budget the code is checked
    against as it runs, so code blocked in a call (``time.sleep``, a
    socket read, a slow host object) runs on past it. The deadline is
    kept outside the code and stops for nothing: when it passes, the
    executor ends the call however it must and sets
    ``PythonResult.deadline_exceeded``, and nothing the code would have
    returned comes back.

    An executor that can't keep it MUST refuse the call with
    ``NotSupportedError`` rather than run it unbounded; one that can declares
    ``view_deadline = True`` (``Runtime.view_deadline``). LocalExecutor
    keeps it under process or kernel isolation, by killing the worker."""

    allow_method_overrides: bool = False
    """Let a trusted helper temporarily redirect live resource methods
    within this execution. Only executors exposing method_override_names
    support this. No override is installed by merely enabling the view."""


@dataclass(frozen=True)
class _EntryView(ViewSpec):
    """An ordinary authoring program with added contract classes.

    Keep the host's authoring grants when an entry helper needs a separate
    worker. Handler and test views always use the base ViewSpec.
    """


def keep_names(keep: Collection[str] | None) -> frozenset[str] | None:
    """``keep`` as a frozenset of names, or ``None`` for every binding.

    A bare string is refused: it is a collection of its characters, so
    ``keep="ui"`` would quietly keep ``u`` and ``i``.
    """
    if keep is None:
        return None
    if isinstance(keep, (str, bytes)) or not isinstance(keep, Collection):
        raise TypeError(
            f"keep must be a collection of names, not {type(keep).__name__}: "
            'write keep=("ui",) for a single name.'
        )
    names = frozenset(keep)
    for name in names:
        if not isinstance(name, str):
            raise TypeError(f"keep names must be strings, got {name!r}")
    return names


@dataclass(frozen=True)
class DrainResult:
    """What :meth:`Runtime.drain <nontainer.Runtime.drain>` could confirm
    about the processes a workspace's execution started.

    ``status`` is one of:

    - ``"confirmed"``: every worker has exited, and everything each one
      started is gone.
    - ``"timed_out"``: some worker's processes are still being ended.
      Drain again to wait longer.
    - ``"lost_contact"``: some worker's processes can no longer be
      accounted for, and nothing later will change that. Retire the
      executor that ran them.
    - ``"unsupported"``: this executor cannot confirm it. That is an
      executor that does not declare ``drain`` (``DudExecutor``), and a
      ``LocalExecutor`` running in-process or without
      ``PythonConfig.supervise_tree``.

    ``workers``, ``helpers`` and ``killed`` count the workers confirmed
    gone, the processes they left running when they exited, and how many
    of those had to be killed after the grace period.
    """

    status: Literal["confirmed", "timed_out", "lost_contact", "unsupported"]
    workers: int = 0
    helpers: int = 0
    killed: int = 0

    @property
    def confirmed(self) -> bool:
        return self.status == "confirmed"


@runtime_checkable
class Executor(Protocol):
    """Execution contract. See module docstring for the seam's shape.

    ``diff``/``sync`` exist for executors whose writes don't land in
    the provider directly. The workspace calls ``diff`` after every
    mutating exec (absorbing any harvest into the provider before the
    commit flow) and ``sync`` whenever it changes provider state
    behind the executor's back (checkout/discard, host-side
    writes). Both are free no-ops for ``LocalExecutor``.

    An executor of that kind, one that copies the workspace tree into a
    machine of its own, declares the optional ``copies_tree = True``.
    The workspace then refuses a filesystem-object mount
    (``Mount(fs=...)``): the copy would read all of it, and nothing in
    the machine could reach the object afterwards. An executor that
    does not declare it reads the workspace filesystem in place.

    An executor that can hold a view call to ``ViewSpec.deadline``
    declares the optional ``view_deadline`` as true. One that doesn't
    refuses a view with a deadline.
    """

    # -- capabilities ----------------------------------------------------

    supports_commands: bool
    """Whether ``ExecutionContext.commands`` reach the shell.

    A capability flag in the ``WorkspaceProvider`` spirit: declare the
    difference instead of pretending equivalence. ``LocalExecutor``
    runs termish and hands it the mapping, so injected builtins (apps'
    ``curl``) are real commands. An executor running actual bash in a
    guest has no such hook — the mapping isn't reachable from there.

    Tool descriptions are built against this. Teaching an agent a
    command that answers ``command not found`` costs it turns, so the
    apps primer advertises ``ws-curl`` only where it exists.
    """

    supports_ws_verbs: bool
    """Whether ``ws-*`` verbs reach a guest shell some other way.

    An executor that runs real bash has no command registry, so
    ``supports_commands`` is False there — and yet ws-git, ws-curl and
    the test verbs are the agent's own tools and must still work. An
    executor that carries them across (``nontainer.wsverb``'s relay
    over its own host channel) declares this True, and the framework
    registers and advertises the verbs where either flag holds.

    Read the way ``supports_commands`` is, so an executor that declares
    neither is an in-process one: False is the default.
    """

    # -- lifecycle -------------------------------------------------------

    def open(self, context: ExecutionContext) -> None:
        """Bind to a workspace's state and prepare what execution will
        need. LocalExecutor builds the default sandbox and its policy
        here, so a bad configuration fails at open; its isolation worker
        starts with the first execution. DudExecutor's guest likewise
        boots, or resumes, and receives the tree on first use. The
        optional ``warm()`` member starts either early (``Runtime.warm``
        calls it where it exists). An executor may instead
        start eagerly here when it has nothing to gain by waiting.
        Another optional member, ``interrupt()``, stops the executions
        running now and returns whether there were any
        (``Runtime.interrupt``); it is called from another thread, and
        must not wait on the call it stops. One that can kill what doesn't
        stop takes ``grace=``, the seconds to give it first.

        Called once, by ``Runtime.__init__``, as its LAST step — so no
        construction failure after this point can orphan whatever it
        does start. A
        workspace builds one runtime for itself, and a fork or a frozen
        open builds another for the workspace it returns. Not
        re-entrant."""
        ...

    def close(self) -> None:
        """Release execution resources (workers, VMs). Best-effort and
        idempotent — must not raise: the workspace closes its provider
        next regardless of what happens here."""
        ...

    # -- python ----------------------------------------------------------

    def exec_python(
        self,
        code: str,
        *,
        inputs: Mapping[str, Any] | None = None,
        stdin: str | None = None,
        argv: list[str] | None = None,
        echo: Literal["none", "last", "all"] | None = None,
        view: ViewSpec | None = None,
        keep: Collection[str] | None = None,
        whole_output: bool = False,
    ) -> PythonResult:
        """One scripted python execution against workspace state.

        ``inputs`` are picklable per-call data bound as top-level
        names, and are not in the result, but for ``ui``, which the code
        adds to; ``PythonConfig.host_objects`` and ``cache`` are injected
        per the frozen config; ``stdin``/``argv`` feed the synthetic
        ``sys``; ``echo`` overrides expression echo for this call.
        Agent-code failure is a result (``PythonResult.error``), never
        an exception.

        ``view`` (apps handler dispatch) requests a restricted,
        budgeted execution — a read-only fs/cache view, a tighter
        budget, contract classes in scope. It is executor-neutral: no
        sandbox object crosses the seam (see :class:`ViewSpec`). The
        default (``None``) is the executor's standard environment.

        ``keep`` names the bindings ``PythonResult.namespace`` carries
        (``None``: every one). An executor that has to carry the
        namespace across a boundary should leave the rest behind
        unserialized; bindings it reads for itself (a wire binding it
        lifts off the namespace) are its own to keep. Callers that
        select pass ``keep`` and others don't, so an executor without the
        parameter still serves the latter.

        ``whole_output`` returns stdout and stderr uncut, for a caller
        that passes them on (the terminal's ``python``, whose output goes
        to a pipe or a file) rather than showing them to an agent. An
        executor may bound what it holds; past that the result is an
        ``error``, never a quiet cut. It is passed only when set, and only
        to an executor with the parameter.

        A view call MUST be reentrant. Every other execution runs under
        the workspace's single-writer lock and so arrives one at a
        time, but an app served from a frozen snapshot takes no lock —
        there is nothing to write, and one request must not queue
        behind another — so view calls arrive in parallel.

        The result's ``commit`` is ``None``: executors never
        commit; the workspace stamps commits."""
        ...

    # -- shell -----------------------------------------------------------

    def exec_shell(self, script: str) -> TerminalResult:
        """One shell script (pipes, redirects, ``;``) against the
        workspace fs, with the context's injected commands available.
        Never raises for command failure — exit codes are results.
        ``commit`` is ``None`` here too (see ``exec_python``)."""
        ...

    # -- staging (remote executors) ---------------------------------------

    def diff(self) -> StagedDiff | None:
        """Harvest writes staged executor-side since the last harvest
        (or ``sync``). Called by the workspace after every mutating
        exec, before its commit flow.

        ``LocalExecutor`` returns ``None`` — its writes land in the
        provider the moment they happen (monkeyfs/termish write
        through), so there is nothing to harvest; ``None`` also means
        "nothing staged" from a remote executor after a read-only
        call, so the workspace's dirty check stays accurate."""
        ...

    def guest_to_host(self, guest_path: str) -> str | None:
        """A guest-absolute path as the HOST spells it, or ``None``.

        Where code runs inside a guest, the paths an answer carries — a
        traceback frame, the shell's idea of cwd, a verb's argv — are
        the guest's, and naming a workspace file means mapping one
        back. ``None`` wherever there is nothing to map: an in-process
        executor has one spelling for every path, and a guest path
        outside the workspace has no host twin, which a caller passes
        through unchanged rather than guessing at.
        """
        ...

    def sync(self) -> None:
        """Refresh the executor's view of workspace state from the
        provider. Every path where provider state moves without the
        executor seeing it marks the workspace stale — checkout /
        discard, the host-side write helpers
        (``files.write`` / ``files.edit`` / ``files.put``), and direct
        ``ws.files.fs`` writes — and the workspace calls this once, lazily,
        before the next execution. Lazy because a remote
        implementation may re-push the whole tree: N host writes cost
        one sync, not N. No-op for ``LocalExecutor``: there is no
        second copy."""
        ...


# ======================================================================
# The loop seam
# ======================================================================
#
# Running a nested agent turn is neither provider-shaped nor
# executor-shaped: it needs a model, a tool loop and a budget, none of
# which nontainer owns. The protocols below name that seam so the
# delegation helper (``nontainer/sessions.py``) can be typed against a
# contract the embedder implements, rather than against whatever
# object happened to be injected.


#: What a delegated job can be. ``running`` until the runner returns;
#: ``answered`` / ``declined`` / ``capped`` are the runner's own
#: verdicts (a delegate that would not do the work, and one that ran
#: out of budget, both RESOLVE — neither raises); ``killed`` means its
#: run was stopped (a cancel, ``ws-ps kill``, a stop of the turn that
#: asked); ``failed`` means the runner itself raised; ``lost`` means
#: the process running it stopped renewing its lease on a shared call
#: table (see :mod:`nontainer.calltable`), and ``expired`` that the
#: retention sweep took its branch.
JobStatus = Literal[
    "running",
    "answered",
    "nothing",
    "declined",
    "capped",
    "killed",
    "failed",
    "lost",
    "expired",
]

#: What a delegate's ANSWER can be: the resolutions a runner reaches
#: itself, which is fewer than a job's. A job can be running, can be
#: cancelled by its caller and can have its branch swept; an answer is
#: none of those, because an answer exists only once the run is over
#: and says what the run came to.
AnswerStatus = Literal["nothing", "answered", "declined", "capped", "failed"]


#: What became of a follow-up asked of a job (:class:`Ask`). ``sent``
#: is waiting for the run it was sent to; ``read`` was delivered to that
#: run, whose answer covers it; ``carried`` started the next run, whose
#: answer covers it; ``unanswered`` was left so because the run that
#: was to answer it was killed, lost or never started.
AskState = Literal["sent", "read", "carried", "unanswered"]


@dataclass(frozen=True)
class Ask:
    """A follow-up asked of a job after its first task, and what
    became of it."""

    id: str
    """Unique within the job; also the id of the note that carried it
    to a running delegate, when one did."""

    task: str
    """What was asked, verbatim."""

    state: AskState = "sent"
    """One of :data:`AskState`."""

    asked: float = 0.0
    """When it was asked, unix epoch seconds."""

    run: str = ""
    """The run that is to answer it: the one it was sent to, or, once
    ``carried``, the run that carries it. A run that ends without
    answering (killed, lost, never started) leaves the asks it
    was to answer ``unanswered``, so ``carried`` always means the
    job's answer covers it."""


@dataclass(frozen=True)
class Job:
    """One delegation, as the caller sees it before the answer lands.

    Pure data — strings, numbers, tuples in a dict — because a job
    crosses turns, tool results and process boundaries, where a handle
    does not. :attr:`name` is the serialization format: it names the
    child's branch and is what every later verb takes.
    """

    name: str
    """The child session, and the delegation's handle."""

    task: str
    """The task its latest run was given, verbatim. Everything asked of
    that run since, until its answer is heard, is in :attr:`asks`."""

    status: JobStatus = "running"
    """One of :data:`JobStatus`."""

    ref: str | None = None
    """``session@commit`` the answer came from — the child at its last
    agent commit. ``None`` while the job runs."""

    started: float = 0.0
    """When the job started, unix epoch seconds: the moment the fork
    was taken, or the moment the task was given for a job continuing a
    child forked earlier. A job whose runs the call table no longer
    holds reads :attr:`touched` instead."""

    finished: float | None = None
    """When the answer landed, or ``None`` while the job runs. A job
    whose branch was later swept keeps the time its run ended: that is
    still when it finished."""

    touched: float = 0.0
    """When the job was last dealt with, unix epoch seconds: the later
    of the caller's last ask, pin or un-pin (:attr:`Child.touched
    <nontainer.calltable.Child.touched>`) and the end of its latest
    run. Retention for a delegate's branch is an idle TTL, and this is
    what the sweep measures it from: a delegate dealt with every turn
    is in use, however long ago its first run finished."""

    changed: dict[str, tuple[str, ...]] = field(default_factory=dict, hash=False)
    """``{"seed": [...], "elsewhere": [...]}`` once the job is done:
    the paths the child changed, grouped by whether they are under
    what it was seeded with (see :class:`WorkspaceDiff`). Empty while
    it runs.

    A child that saw the whole tree was seeded with all of it, so
    there is nothing outside the seed: ``"seed"`` holds every path it
    touched and ``"elsewhere"`` is empty. The grouping answers a
    narrowing's question, and an empty ``"elsewhere"`` never means the
    delegate stayed inside anything."""

    pinned: bool = False
    """The caller pinned this job: its branch outlives the ordinary
    retention of a delegate's."""

    uncommitted: bool = False
    """The delegate left work its own ws-git head does not hold, so a
    merge of it is refused (see :attr:`Answer.uncommitted`)."""

    origin: tuple[str, str] | None = None
    """Where the child was forked from when that was not the asking
    session: the fork point as the caller spelled it and the commit it
    resolved to — a store tag name and its commit, or a
    ``session@commit`` ref and the whole commit id behind a short one.
    ``None`` for a fork of the asking session, which is where an ask
    starts unless it is told otherwise."""

    asks: tuple[Ask, ...] = ()
    """The follow-ups sent to the latest run while it ran, and those the
    run before it never read that it was started to answer, in the order
    they were recorded, each with what became of it."""

    call: str | None = None
    """The latest run's row in the session's call table (``t4``): what
    ``ws-ps`` lists, and what ``ws-ps kill`` stops."""


@dataclass(frozen=True)
class Answer:
    """What a delegate says back, and where to find what it did.

    ``str(answer)`` is the reply text, so printing an answer or
    interpolating it into a prompt yields prose and never a repr. The
    repr is one line and never carries the body: an answer is often
    thousands of words, and a REPL echo or a log line that dumps them
    buries everything around it.

    Pure data, like :class:`Job`, and evidence rather than
    instruction: provenance lets a human audit where a claim came
    from; it does not stop a delegate that read a poisoned file from
    writing prose that instructs its caller.
    """

    text: str
    """The reply, as markdown. Whatever trailer an embedder appends to
    mark provenance for a reader is that embedder's format and is part
    of this string; nothing here adds or strips one."""

    status: AnswerStatus = "answered"
    """One of :data:`AnswerStatus` — ``answered``, ``nothing``, ``declined``,
    ``capped`` or ``failed``. A delegate that declines or runs out of
    budget still answers, the text saying so, rather than raising."""

    ref: str | None = None
    """``session@commit``: the child at the commit this answer
    describes."""

    branch: str | None = None
    """The child session's name — the handle for ``ws-git merge`` /
    ``ws-git diff`` and for a later ``result``."""

    changed: dict[str, tuple[str, ...]] = field(default_factory=dict, hash=False)
    """The child's changed paths, grouped as in :attr:`Job.changed`."""

    artifacts: tuple[tuple[str, str], ...] = ()
    """``(name, workspace path)`` pairs for what the delegate rendered
    — the same shape the ``ui = {...}`` convention produces — so the
    caller can forward or display them without re-deriving anything."""

    provenance: dict[str, Any] = field(default_factory=dict, hash=False)
    """Where the answer came from: the child session and commit, when
    the work started and finished, and ``chain`` — the FULL path of
    refs behind it, not the last hop, so an answer cannot launder its
    sources through an intermediate delegate. JSON values (lists, not
    tuples), so an answer read back from JSON is the answer written."""

    uncommitted: bool = False
    """The delegate left work its last ws-git commit does not hold, so
    what it committed is not everything it did. Rare: when a delegate
    answers, whatever it wrote past its last commit is committed for it,
    and this holds only when that is not done: while a merge of its own
    is unresolved, whose markers would otherwise reach the caller
    unannounced, or when the commit fails. A merge refuses such a source rather than bringing
    back a state the delegate has moved on from, and this says so before
    the caller tries: the fix is to take paths, or to ask the delegate
    again. False for a delegate that never used ws-git — its branch head
    IS its answer."""

    def __str__(self) -> str:
        return self.text

    def __repr__(self) -> str:
        where = self.ref or self.branch or "?"
        if self.ref and "@" in self.ref:
            session, _, commit = self.ref.rpartition("@")
            where = f"{session}@{commit[:7]}"
        paths = sum(len(v) for v in self.changed.values())
        return (
            f"<Answer {self.status} from {where}: {paths} path(s), "
            f"{len(self.text)} chars>"
        )


@runtime_checkable
class SessionRunner(Protocol):
    """Runs one agent turn against a session and returns its answer.

    The embedder implements this — it owns the model, the toolkit and
    the accounting. ``session`` names the workspace the turn runs
    against; ``task`` is the instruction; ``budget`` caps the work
    (interpretation is the runner's: turns, tokens, seconds);
    ``forked_at`` is where the child came from.

    ``forked_at`` is optional in the signature as well as in value: a
    caller passes it only to a runner whose signature accepts it (by
    name or through ``**kwargs``), so a runner written without it keeps
    working unchanged. The same rule applies to ``allow_nothing``, a
    boolean permitting a quiet answer, and ``origin``, a dictionary with
    ``session`` and ``run`` plus ``schedule``, ``fire`` and ``deadline``
    (Unix seconds) for a scheduled run.

    A reply is the answer only when the child has nothing outstanding.
    A delegate may delegate, and one that ends its turn to wait for its
    own delegates replies with that waiting; a note from its caller that
    came after its last tool call waits the same way. Returning such a
    reply strands what it waited for, so a runner runs the child's turns
    through :func:`nontainer.sessions.until_settled` (or
    ``auntil_settled``), which wakes the child until nothing is
    outstanding and returns the reply given then.

    **The child's inbox is its own.** A parent asking a delegate that is
    still working puts the ask into ``store.inbox(session)``, by name,
    perhaps from another process. So a runner opens the child's
    workspace from the store and drives its turns with the child's own
    ``ws.inbox()``, passed to ``until_settled`` and to the agent; an
    ``Inbox()`` of the runner's own, for a session a store holds, never
    sees those asks. They are not lost (an ask the run never reads
    starts the next one), but the delegate answers the first task
    before it hears them.
    """

    def run(
        self,
        session: str,
        task: str,
        *,
        budget: Any = None,
        forked_at: str | None = None,
    ) -> "Answer | str":
        """Run ``task`` against ``session`` and return the answer.

        ``forked_at`` is the parent's commit the child was forked from,
        and ``None`` when the parent's provider keeps no commits. It is
        here rather than only in the answer's provenance because a
        runner needs it BEFORE the first turn: the child arrives as a
        peer, and the provenance header that says so ("asked by session
        X at commit Y") is written at the top of the turn, not after it.

        An :class:`Answer` says everything: its ``status`` distinguishes
        a delegate that did the work from one that declined or hit its
        budget, and its ``artifacts`` and ``provenance`` are carried
        through. A plain ``str`` is the short form for the common case
        and means an ``answered`` answer with that text.

        Either way the caller fills in what only the host knows — the
        child's ref, its branch, and the paths it changed — so a runner
        that returns them is not required to get them right.

        Synchronous or async. A synchronous ``run`` is called on a
        worker thread of the helper's own. An ``async def run`` is
        scheduled on the helper's event loop (the embedder's), up to
        ``max_workers`` at once, and a cancel stops it; such a runner
        is an :class:`AsyncSessionRunner`.
        """
        ...


@runtime_checkable
class AsyncSessionRunner(Protocol):
    """A :class:`SessionRunner` whose ``run`` is ``async def``: scheduled
    on the helper's event loop rather than a worker thread. The same
    contract, typed as what it is, so an embedder's async runner needs
    no cast."""

    async def run(
        self,
        session: str,
        task: str,
        *,
        budget: Any = None,
        forked_at: str | None = None,
    ) -> "Answer | str": ...
