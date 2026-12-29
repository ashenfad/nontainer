"""The agent's git, as a fiction over the store's own history.

An agent asks for git: an index it fills across several edits, commits
it names, a log it can read back. The store underneath has its own
history — one commit per tool call, or per turn — made by the framework
for durability, at moments the agent never chose. Those two histories
are not the same history, and the first version of this tried to make
them one: an agent commit WAS a framework commit, and staging suspended
autocommit so unstaged work stayed out of the store until the agent
landed it. That collided with the framework's own durability points (a
turn hook, a session db, a skill installer) and with the plain rule
that nothing an agent writes should sit outside the store.

So the agent's git is metadata instead:

- **The index and the agent's commit graph live in a blob** at a
  reserved key (:data:`BLOB_KEY`): the agent's current head (a store
  commit hash), the staged paths, the context of an outstanding merge,
  and the names the agent has bookmarked with ``tag``. The blob is an
  ordinary key. Autocommit commits it like any other. Nothing is ever
  withheld from the store and nothing suspends autocommit.
- **status diffs the working tree against the agent's head**, not the
  store's. Framework commits between turns move the store's head and
  leave the agent's where it was, so a composition survives them by
  construction.
- **An agent commit's tree is exactly what the agent committed.** At
  commit time every modified path OUTSIDE the commit set is written
  back to its content at the agent's head, the keyed commit is made,
  and the live content is written back afterwards — so the commit
  holds the agent's intent and the working tree keeps the agent's work
  in progress. (The reference implementation, ``@agex-ts/git``, parents
  its keyed commit on the store head and skips that step, so a partial
  commit silently absorbs the unstaged edits into its own baseline: the
  tree reads clean afterwards and a later checkout brings the absorbed
  edits back as if they had been committed. That is the one deviation
  here.)
- **log / show / diff walk the agent's graph**, threaded through
  ``virtual_parents`` in commit info. The framework's per-call commits
  are plumbing the agent never sees.
- **Branches are real branches** (sessions), not virtual ones: making
  one forks a session, and merging is a three-way merge of two of
  them. Both are ``Workspace`` verbs the terminal spells for the agent
  (``ws-git branch`` / ``ws-git merge``); this module records what
  they do in the agent's graph.

The substrate surface this needs is small and provider-shaped:
``caps``, ``kv`` (the blob, by ordinary key access), ``fs`` (working
tree writes), ``files_at`` / ``working_files`` (a commit's files and
the live ones), ``commit_keys`` (the one keyed-commit primitive),
``diff`` / ``working_diff`` (what changed, commit to commit and commit
to tree), ``history``, ``head``, ``dirty``. ``caps.index`` gates the
whole fiction; providers without it refuse verb by verb.
"""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from .errors import (
    BookkeepingLost,
    CommitNotFoundError,
    NotSupportedError,
    WorkspaceError,
    commit_expired,
)
from .protocol import (
    CommitInfo,
    WorkspaceStatus,
    clear_way,
    expand_commit,
    read_files,
)
from .virtual_process import require_outer

#: Reserved store key holding the agent's index and commit graph. Not a
#: file key (the VFS prefixes its own), so no path can collide with it.
BLOB_KEY = "__ws_git__"

#: Layout version of the blob. 1 was the staged set plus the suspension
#: flag of the old model; 2 is head + staged + merge context; 3 adds
#: the agent's own tags.
BLOB_VERSION = 3

#: The layouts a read understands. A layout 2 blob is a layout 3 one
#: with no tags, so it is read rather than discarded — an old branch
#: keeps its head and its composition, and the next write states the
#: layout it is written in.
READABLE_VERSIONS = frozenset({2, 3})

#: ``info["tool"]`` on an agent commit — what tells one from a
#: framework commit, which carries a tool name of its own.
TOOL = "ws-git"

#: ``info["tool"]`` on the commits a host verb makes that change the
#: agent's tree and join its graph: a merge of another session, a
#: revert of one commit's change, a cherry-pick of one from elsewhere.
#: The host invokes them; the agent sees them, so each is one of the
#: agent's commits. ``ws.index.apply`` lands the change between any
#: two states the same way.
MERGE_TOOL = "ws-git.merge"
REVERT_TOOL = "ws-git.revert"
PICK_TOOL = "ws-git.cherry-pick"
APPLY_TOOL = "ws-git.apply"

#: The fiction's OWN bookkeeping commits: the working-tree restore
#: after a partial commit, the tree a checkout writes, the blob a merge
#: records, and the fresh state a fork starts from. Each is made by the
#: operation that needs it — never left to the workspace's autocommit
#: policy, which a per-turn host turns off — and none of them is an
#: agent commit.
RESTORE_TOOL = "ws-git.restore"
STASH_TOOL = "ws-git.stash"
CHECKOUT_TOOL = "ws-git.checkout"
MERGE_RECORD_TOOL = "ws-git.merge-record"
FORK_TOOL = "ws-git.fork"

_MARKER = b"<<<<<<< "

#: What an agent typing a ref means by a commit: a hex prefix long
#: enough to be one. Shared with the ``ws-git`` verbs, which have to
#: tell a commit an agent typed from a session name.
HASH_RE = re.compile(r"[0-9a-f]{7,}")

#: What may be a tag name: git's own shape, less the corners nothing
#: here needs. Letters, digits and ``_`` to start; ``.``, ``-`` and
#: ``/`` allowed after. ``..`` and a trailing ``/`` or ``.`` are
#: refused separately, as git's check-ref-format refuses them.
TAG_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*")

#: Refusing a store commit that is not one of the agent's. Taking one
#: as the agent's head would strand its whole log behind a commit with
#: no place in the graph, so the verb that moves a session to ANY
#: commit is named instead — and it is the host's, not the agent's.
_NOT_YOURS = (
    "{commit} is a commit of this session but not one of yours "
    "(ws-git log lists yours) — moving the whole session to any commit "
    "in its history is the host's to invoke: ws.checkout(<id>)."
)


#: The tool values of the agent's own commits, as one set: the ones it
#: composed and the ones a host verb made that changed its tree.
AGENT_TOOLS = frozenset({TOOL, MERGE_TOOL, REVERT_TOOL, PICK_TOOL, APPLY_TOOL})


def is_agent_commit(info: Mapping[str, Any]) -> bool:
    """Whether a store commit belongs to the agent's graph.

    THE RULE, in one place. A commit is the agent's when
    ``info["tool"]`` names one of two things: the commit verb the agent
    itself composed (``"ws-git"``), or a host verb that changed the
    agent's tree and took its place in the agent's graph — a merge, a
    revert, a cherry-pick. Everything else is plumbing and never
    appears in ``log``: the framework's commits (``terminal``,
    ``turn``, ``skill``, ...) and the fiction's own bookkeeping
    (``ws-git.restore``, ``ws-git.checkout``, ``ws-git.merge-record``,
    ``ws-git.fork``).

    The reference implementation keys on the presence of a message
    instead, because its framework commits carry no info at all; here
    a message is optional, and a commit without one is still a point
    in the agent's graph.
    """
    return info.get("tool") in AGENT_TOOLS


#: The tool values of the fiction's bookkeeping commits, as one set:
#: what a reader of the session's history filters out to be left with
#: the commits somebody meant to make.
BOOKKEEPING_TOOLS = frozenset(
    {RESTORE_TOOL, CHECKOUT_TOOL, MERGE_RECORD_TOOL, FORK_TOOL}
)


def is_bookkeeping_commit(info: Mapping[str, Any]) -> bool:
    """Whether a store commit is the fiction's own housekeeping.

    True for the working-tree restore after a partial commit, the tree
    a checkout writes, the blob a merge records, and the fresh state a
    fork starts from. Each exists so the store's record matches what
    the agent sees; none of them is work anybody performed, so a reader
    of the session's history is better off without them.
    """
    return info.get("tool") in BOOKKEEPING_TOOLS


def virtual_parents(info: Mapping[str, Any]) -> list[str]:
    """The agent-graph parents recorded on a commit (may be empty)."""
    parents = info.get("virtual_parents")
    if not isinstance(parents, list):
        return []
    return [p for p in parents if isinstance(p, str)]


def change_base(
    record: Callable[[str], CommitInfo | None], entry: CommitInfo | None
) -> str | None:
    """The commit one commit's change is measured against.

    A commit says what it HOLDS; what it CHANGED is the difference
    from the state it was composed on. For an agent commit that is
    its parent in the AGENT's graph, never the store's: the
    framework commits the agent's edits for durability as they are
    made, so the store parent of a ws-git commit already holds
    them, and the difference against it is bookkeeping and nothing
    else.

    An agent commit with no agent commit before it was composed on
    the state its session started from. That is the fork its
    session began at — every fork leaves one to find, which is what
    makes a delegate's first commit its own work rather than the
    tree it inherited — and for a session that was never forked,
    the empty tree, since what such a commit changed is everything
    it holds, as reverting a root commit in git removes the files
    it added.

    Anything else is a framework commit, and the store's own first
    parent is the state it changed.

    ``record`` reads a commit's record by id, ``None`` for one the store
    does not hold. No contents are read, so this answers for a commit
    whose files have expired.
    """
    if entry is None:
        return None
    if not is_agent_commit(entry.info):
        return entry.parents[0] if entry.parents else None
    parents = virtual_parents(entry.info)
    return parents[0] if parents else fork_commit(record, entry)


def fork_commit(
    record: Callable[[str], CommitInfo | None], entry: CommitInfo | None
) -> str | None:
    """The commit :func:`reset_for_fork` made on the line ``entry`` is
    on, or ``None`` when that session was never forked."""
    while entry is not None and entry.parents:
        entry = record(entry.parents[0])
        if entry is not None and entry.info.get("tool") == FORK_TOOL:
            return entry.id
    return None


def parse_blob(raw: Any) -> dict[str, Any]:
    """Blob value → normalized state, tolerant of absence and layout.

    Accepts whatever a key read returns (bytes, str, an already-decoded
    dict) and whatever an older layout wrote. A blob from layout 1 held
    a key-level index and a suspension flag, neither of which means
    anything now: it migrates to a fresh state (no head, nothing
    staged) rather than being reinterpreted. A blob from layout 2 is
    read as it stands and has no tags, since nothing wrote any. The
    migrated state is recorded by the next write — a read never writes,
    so ``status`` on an old branch stays a pure read.
    """
    if isinstance(raw, dict):
        parsed: Any = raw
    elif raw is None:
        parsed = {}
    else:
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            parsed = {}
    if not isinstance(parsed, dict) or parsed.get("version") not in READABLE_VERSIONS:
        parsed = {}
    head = parsed.get("head")
    source = parsed.get("merge_source")
    pre = parsed.get("pre_merge")
    base = parsed.get("base")
    return {
        "head": head if isinstance(head, str) else None,
        "base": base if isinstance(base, str) else None,
        "staged": sorted(_strings(parsed.get("staged"))),
        "merge_source": source if isinstance(source, str) else None,
        "unresolved": sorted(_strings(parsed.get("unresolved"))),
        "pre_merge": pre if isinstance(pre, str) else None,
        "stash": _stash_record(parsed.get("stash")),
        "tags": _tag_map(parsed.get("tags")),
    }


def _stash_record(value: Any) -> dict[str, str] | None:
    """A branch's stash record: whose work it holds and under what
    name. ``None`` for every branch that is not a stash."""
    if not isinstance(value, dict):
        return None
    of, message = value.get("of"), value.get("message")
    if not isinstance(of, str) or not isinstance(message, str):
        return None
    return {"of": of, "message": message}


def _tag_map(value: Any) -> dict[str, str]:
    """A blob's tag table → name to commit, dropping anything else."""
    if not isinstance(value, dict):
        return {}
    return {
        name: commit
        for name, commit in sorted(value.items())
        if isinstance(name, str) and isinstance(commit, str)
    }


def check_tag_name(name: str) -> str:
    """Return ``name`` unchanged, or say why it cannot be a tag.

    Two rules. It has to look like a name git would accept, so a tag
    can be typed wherever a ref is typed. And it may not look like a
    commit id: seven or more hex characters is how a commit id is
    spelled, and a word that could be read as either would resolve to
    whichever the reader tried first.
    """
    if HASH_RE.fullmatch(name):
        raise ValueError(
            f"{name!r} cannot be a tag name: seven or more hex characters "
            "is how a commit id is spelled here, and a word that could be "
            "read as either would be neither."
        )
    if (
        not TAG_NAME_RE.fullmatch(name)
        or ".." in name
        or name.endswith((".", "/", ".lock"))
    ):
        raise ValueError(
            f"{name!r} is not a tag name: letters, digits or _ to start, "
            "then any of . - / as well; no .., and nothing trailing a . "
            "or a /."
        )
    return name


def tags_at(provider: Any, session: str) -> dict[str, str]:
    """Another session's ws-git tags, read at its branch head.

    A tag is that session's own bookmark, kept in its blob, so reading
    one means reading the blob where that session last committed it.
    Empty for a session that has none, or one whose provider keeps no
    index.
    """
    if not provider.caps.index:
        return {}
    head = provider.branch_head(session)
    return parse_blob(provider.key_at(head, BLOB_KEY))["tags"]


def _strings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str)]


def _encode_blob(state: Mapping[str, Any]) -> bytes:
    return json.dumps(
        {
            "version": BLOB_VERSION,
            "head": state.get("head"),
            "base": state.get("base"),
            "staged": sorted(_strings(list(state.get("staged") or []))),
            "merge_source": state.get("merge_source"),
            "unresolved": sorted(_strings(list(state.get("unresolved") or []))),
            "pre_merge": state.get("pre_merge"),
            "stash": _stash_record(state.get("stash")),
            "tags": _tag_map(state.get("tags")),
        },
        sort_keys=True,
    ).encode()


def reset_for_fork(provider: Any, parent: str) -> str | None:
    """Give a freshly forked branch a fresh ws-git state.

    A fork carries the workspace — files, cache, and (with
    ``inherit="full"``) the conversation. It does not carry the agent's
    INDEX: an index is a composition in progress, and a delegate does
    not start halfway through somebody else's. Nor does it carry the
    parent's head, an outstanding merge of the parent's, or the
    parent's tags: a tag is one agent's bookmark for its own commits,
    and a name the child never chose would point into a log the child
    does not have.

    Without this the child's virtual head would be the PARENT's last
    agent commit, so every write the child made would read as
    uncommitted agent work and ``merge`` would refuse a delegate that
    never touched ws-git at all — the opposite of the fiction's own
    rule, which is that a session with no agent commit merges at its
    store head, that being the honest answer for it.

    EVERY fork lands this commit, including one whose parent never
    used ws-git and has no state to clear. It is the child's fork
    POINT as well as its reset: the change a delegate's first commit
    made is the difference from the tree it started with, and with no
    commit marking where that was, every file the delegate inherited
    would read as one it added — a revert or a cherry-pick of that
    commit would then carry files the delegate never touched. One
    hidden commit per fork is what makes the mark an invariant. The
    blob it writes records where it was as the child's ``base``, which
    ``status``, ``diff`` and ``commit`` measure from until the child's
    first commit, so its first commit takes only what it changed.

    Returns the commit it landed in, or ``None`` on a provider with no
    index (nothing there keeps this state). Keyed and self-committed,
    like the fiction's other bookkeeping, so the mark is at the child's
    store head for any reader rather than only in the handle the fork
    came back on.
    """
    if not provider.caps.index:
        return None
    # The tree the fork starts from, recorded as the base the child's
    # work is measured against until its own first commit. The commit
    # landing below changes nothing but this blob, so its files ARE
    # this commit's.
    fresh = parse_blob(None)
    fresh["base"] = provider.head
    provider.kv[BLOB_KEY] = _encode_blob(fresh)
    return provider.commit_keys({"tool": FORK_TOOL, "parent": parent}, keys=[BLOB_KEY])


def write_stash(
    provider: Any, *, of: str, message: str, files: Mapping[str, Any]
) -> str | None:
    """Put one session's work in progress onto a fresh stash branch.

    ``files`` maps each path the session had modified to its live
    content, or to ``None`` for one it had deleted. The branch was
    forked at the session's head, so writing them here is what makes
    the stash hold the change and nothing else: a pop is then an
    ordinary three-way against that same head, and the work comes back
    even though the session has meanwhile been restored to it.

    The record of what the stash IS — whose it is and what to call it —
    rides in the branch's own ws-git blob, so a stash describes itself
    wherever it is read from and dies with the branch.
    """
    fs = provider.fs
    # Removals first: across a directory/file swap, what is in the way
    # of a write is gone before it lands (see _put).
    for path, value in sorted(files.items()):
        if value is None:
            fs.remove(path)
    for path, value in sorted(files.items()):
        if value is not None:
            _put(fs, path, value)
    blob = parse_blob(provider.kv.get(BLOB_KEY))
    blob["stash"] = {"of": of, "message": message}
    provider.kv[BLOB_KEY] = _encode_blob(blob)
    return provider.commit_keys(
        {"tool": STASH_TOOL, "of": of, "message": message},
        keys=[*files, BLOB_KEY],
    )


def stash_at(provider: Any, session: str) -> dict[str, str] | None:
    """A branch's stash record, or ``None`` when it is not a stash.

    Read from the blob at the branch head, so a session that merely
    happens to be NAMED like a stash is not mistaken for one.
    """
    if not provider.caps.index:
        return None
    head = provider.branch_head(session)
    return parse_blob(provider.key_at(head, BLOB_KEY))["stash"]


def _has_markers(value: Any) -> bool:
    return isinstance(value, bytes) and _MARKER in value


class AgentGit:
    """The agent's git over one workspace.

    Both spellings of the fiction — ``ws.index`` on the host and the
    ``ws-git`` terminal verbs — are this class, so the agent and its
    host see one index and one graph rather than two.
    """

    __slots__ = ("_ws", "_provider")

    def __init__(self, ws: Any) -> None:
        self._ws = ws
        self._provider = ws._provider

    # -- gates ---------------------------------------------------------

    def _require(self, verb: str) -> None:
        """Refuse where the substrate cannot hold the fiction.

        ``caps.index`` means keyed commits, which is the one thing the
        fiction cannot emulate: without them an agent commit could not
        hold a subset of the tree.
        """
        caps = self._provider.caps
        if not (caps.versioned and caps.index):
            raise NotSupportedError(
                f"{type(self._provider).__name__} has no index: {verb} is not "
                "supported. Use the kvgit backend for ws-git."
            )

    def _writable(self, verb: str) -> None:
        self._require(verb)
        self._ws._check_writable(verb)

    # -- blob ----------------------------------------------------------

    def _read(self) -> dict[str, Any]:
        return parse_blob(self._provider.kv.get(BLOB_KEY))

    def _write(self, state: Mapping[str, Any], *, force: bool = False) -> None:
        """Stage the blob (never commits it — autocommit does that).

        Skips a write that would change nothing, so a verb that turns
        out to be a no-op leaves the tree as clean as it found it.
        ``force`` writes anyway: a commit needs the blob pending so its
        keyed commit has something of its own to carry.
        """
        value = _encode_blob(state)
        if not force and self._read() == parse_blob(value):
            return
        self._provider.kv[BLOB_KEY] = value

    @property
    def branch(self) -> str:
        """The session this git is over — what ``status`` names as the
        branch, without the tree comparison ``status`` pays for."""
        return self._provider.session

    @property
    def base(self) -> str | None:
        """The commit a fork started from, which its work is measured
        against until its first ``ws-git commit``; ``None`` for a
        session that is no fork (see :func:`reset_for_fork`)."""
        self._require("ws-git base")
        return self._read()["base"]

    @property
    def head(self) -> str | None:
        """The agent's own head: the commit its last ``ws-git commit``
        made, or ``None`` before the first one. Not the store's head,
        which every framework commit moves."""
        self._require("ws-git head")
        return self._read()["head"]

    # -- the working tree against the agent's head ----------------------

    def _modified(self, head: str | None, base: str | None = None) -> set[str]:
        """Paths whose content differs from the agent's head.

        With no head yet, a fork measures from ``base``, the tree it
        started from (see :func:`reset_for_fork`): what a delegate
        inherited is not work it did, so its first commit takes only
        what it changed. With neither, every visible file counts as
        modified — there is no baseline to compare against, exactly as
        in a repo before its first commit, and a deletion is not a
        difference because nothing recorded the file in the first
        place. The
        comparison is a content one, so a framework commit that landed
        an edit does not hide it: the edit is still not in the agent's
        head.

        VISIBLE is the operative word for a narrowed session: its
        branch holds the whole tree and its view is a subset, so a path
        it cannot see is none of its business here. It cannot have
        changed one (the write rule sees to that), and naming one in a
        status or sweeping one into a commit would report a file the
        session can neither read nor stage.
        """
        return self._changes(head, base)[0]

    def _changes(
        self, head: str | None, base: str | None = None
    ) -> tuple[set[str], set[str], set[str]]:
        """``(modified, added, removed)``: :meth:`_modified`'s paths,
        and which of them are new since the baseline and which are gone
        from the tree. With no baseline every file is new."""
        if head is None and base is None:
            paths = self._visible(set(self._provider.working_files()))
            return paths, set(paths), set()
        head = head or base
        if head == self._provider.head and not self._provider.dirty:
            # The agent's head IS the store's, with nothing pending:
            # the common clean case pays no tree walk.
            return set(), set(), set()
        diff = self._provider.working_diff(head)
        paths = self._visible(set(diff.paths))
        return paths, paths & set(diff.added), paths & set(diff.removed)

    def _visible(self, paths: set[str]) -> set[str]:
        """``paths`` less anything this session's view hides, and less
        authoring output (see :mod:`nontainer.ignore`): the logs and
        captures older app runtimes wrote are never work, so no status
        lists them and no commit takes them."""
        paths = self._ws._drop_ignored(paths)
        view = getattr(self._ws, "_view_fs", None)
        if view is None:
            return paths
        return {path for path in paths if view.sees(path)}

    def _merge_context(self, blob: Mapping[str, Any]) -> tuple[str | None, list[str]]:
        """The outstanding merge, if its markers are still in the tree.

        The merge records which paths it left marked; each read checks
        which of them still carry markers, so resolving them one at a
        time shows progress and the context ends when the last one
        goes — whichever commit, agent's or framework's, carried the
        resolution.
        """
        stored = blob["unresolved"]
        if not stored:
            return None, []
        live = read_files(self._provider.working_files(), stored)
        unresolved = [p for p in stored if _has_markers(live.get(p))]
        if not unresolved:
            return None, []
        return blob["merge_source"], unresolved

    def status(self) -> WorkspaceStatus:
        """Staged vs unstaged paths plus live merge context.

        Pure read: never writes, commits, or moves the index.
        """
        self._require("ws-git status")
        blob = self._read()
        modified, added, removed = self._changes(blob["head"], blob["base"])
        staged = set(blob["staged"])
        source, unresolved = self._merge_context(blob)
        return WorkspaceStatus(
            branch=self._provider.session,
            staged=tuple(sorted(modified & staged)),
            unstaged=tuple(sorted(modified - staged)),
            merge_source=source,
            merge_unresolved=tuple(unresolved),
            added=tuple(sorted(added)),
            removed=tuple(sorted(removed)),
        )

    # -- index ---------------------------------------------------------

    def stage(self, paths: Iterable[str]) -> tuple[str, ...]:
        """Add workspace file paths to the index; returns what was new.

        Staging is bookkeeping and nothing else: no commit, no change
        to what autocommit does. A path must name a file in the working
        tree or at the agent's head — a pathspec that matches nothing
        is an error, as in git.
        """
        self._writable("ws-git stage")
        paths = _unique(paths)
        if not paths:
            return ()
        blob = self._read()
        self._check_paths(paths, blob)
        staged = set(blob["staged"])
        added = [p for p in paths if p not in staged]
        if not added:
            return ()
        blob["staged"] = sorted(staged | set(paths))
        self._write(blob)
        return tuple(added)

    def unstage(self, paths: Iterable[str]) -> tuple[str, ...]:
        """Remove paths from the index; returns what was removed.

        A known path that was not staged is silently ignored, the way
        git ignores ``restore --staged`` on an unstaged file.
        """
        self._writable("ws-git unstage")
        paths = _unique(paths)
        if not paths:
            return ()
        blob = self._read()
        self._check_paths(paths, blob)
        staged = set(blob["staged"])
        removed = [p for p in paths if p in staged]
        if not removed:
            return ()
        blob["staged"] = sorted(staged - set(removed))
        self._write(blob)
        return tuple(removed)

    def discard(self) -> None:
        """Abandon the composition: clear the index, keep the tree."""
        self._writable("ws-git reset")
        blob = self._read()
        if not blob["staged"]:
            return
        blob["staged"] = []
        self._write(blob)

    def _check_paths(self, paths: list[str], blob: Mapping[str, Any]) -> None:
        """Refuse a pathspec that names nothing indexable.

        Known means: a file in the working tree, or one at the agent's
        head (so a deletion can be staged after the file is gone).
        Anything else is a directory (git stages files) or a typo.

        A narrowed session's tree is the whole branch and its VIEW is a
        subset of it, so the view has the last word: a path this
        session cannot see is not indexable by it, and staging one
        would put a file it can neither read nor change into a
        composition where nothing would ever report it.
        """
        known = set(self._provider.working_files())
        # the agent's head, or a fork's base before its first commit
        head = blob["head"] or blob["base"]
        if head is not None:
            known |= set(self._provider.files_at(head))
        view = getattr(self._ws, "_view_fs", None)
        if view is not None:
            known = {path for path in known if view.sees(path)}
        from .ignore import why_ignored

        fs = self._ws._fs
        for path in paths:
            why = why_ignored(path, self._ws.root, self._ws._ignore)
            if why is not None:
                raise ValueError(
                    f"cannot stage {path!r}: {why}, so it is never committed or merged"
                )
            if path in known:
                continue
            if fs.isdir(path):
                raise ValueError(f"cannot stage {path!r}: stage files, not directories")
            raise ValueError(
                f"unknown path {path!r}: no such file at HEAD or in the working tree"
            )

    # -- commit --------------------------------------------------------

    def commit(
        self, message: str | None = None, info: dict[str, Any] | None = None
    ) -> tuple[str, tuple[str, ...]]:
        """Record an agent commit; returns ``(commit id, files)``.

        The commit set is the staged paths that actually differ from
        the agent's head, or every modified path when nothing is staged
        (``stage`` is optional, as ``git add`` is optional with
        ``commit -a``). The commit's tree is exactly that: modified
        paths outside the set are written back to their content at the
        agent's head first, so the commit says what the agent said and
        nothing more.

        Two store commits come of it, both made here. The first is the
        agent's, keyed to the commit set plus the reverted paths plus
        the blob. The second is the fiction's own bookkeeping: the
        reverted paths are written back to the work in progress they
        held, and that restore plus the new head is committed keyed to
        exactly those paths and the blob. Keyed, and not the
        workspace's autocommit, for two reasons — a per-turn host has
        autocommit off, and the bookkeeping must not drag unrelated
        dirty work into a commit of its own.

        If the agent's commit fails (a CAS conflict with a concurrent
        writer), the working tree is put back exactly as it was and
        the composition is left open, so the agent can try again.
        """
        self._writable("ws-git commit")
        require_outer(self._ws, "ws-git commit")
        blob = self._read()
        head = blob["head"]
        modified = self._modified(head, blob["base"])
        if not modified:
            raise WorkspaceError("nothing to commit")
        if blob["staged"]:
            files = sorted(modified & set(blob["staged"]))
            if not files:
                raise WorkspaceError(
                    "nothing to commit (the staged paths match the last commit)"
                )
        else:
            files = sorted(modified)

        provider = self._provider
        fs = provider.fs
        # Every value the commit reads, fetched up front: the tree for
        # the paths it takes and the ones it leaves out, the head for
        # the ones it puts back and the marked ones it leaves alone. A
        # fork's first commit puts them back to its base: an inherited
        # file it edited and did not stage is the base's, not absent.
        live_files = provider.working_files()
        restore_from = head or blob["base"]
        base_files = provider.files_at(restore_from) if restore_from is not None else {}

        # A tree holds `x` or `x/...`, never both. The commit holds a
        # path taken as the tree has it and one left out as the head
        # has it, so the two clash only when a path taken is IN the
        # tree and one in its way is left out but at the head: a file
        # where the taken file's directory goes, or a file under a
        # taken path that is now a file. That one goes in with it, as
        # `git add` takes it. A path in the way of a live one can't be
        # live itself, so what goes in is a deletion, which clashes
        # with nothing: one pass is the whole closure. A staged
        # deletion takes nothing along (`git rm --cached x/a` leaves
        # the rest of `x/` committed and a new file `x` untracked).
        present = [path for path in files if path in live_files]
        tangled = {
            path
            for path in modified - set(files)
            if path in base_files and any(_in_way(path, p) for p in present)
        }
        files = sorted({*files, *tangled})
        reverted = sorted(modified - set(files))

        live = read_files(live_files, {*files, *reverted, *blob["unresolved"]})
        base = read_files(base_files, {*reverted, *blob["unresolved"]})
        # What the working tree holds for the paths this commit leaves
        # out, so it can hold it again once the commit is made.
        pending = {path: live.get(path) for path in reverted}

        landed = dict(blob)
        landed["staged"] = []
        landed["unresolved"] = self._still_marked(blob["unresolved"], files, live, base)
        if not landed["unresolved"]:
            landed["merge_source"] = None
            landed["pre_merge"] = None
        # The commit cannot carry its own hash, so the blob rides along
        # with the composition closed and the head it had; the new head
        # is written straight after and lands with the restore.
        self._write(landed, force=True)

        # Caller metadata first: the graph's own fields are the
        # fiction's to state, and an agent commit that could be
        # labelled something else would not be findable as one.
        commit_info = {
            **(info or {}),
            "tool": TOOL,
            "message": message,
            "files": list(files),
            "virtual_parents": [head] if head is not None else [],
        }
        # Directories cleared from a put-back file's way; they come back
        # with the work in progress, since the tree had them.
        cleared: list[str] = []

        def put_back() -> None:
            self._restore(pending)
            for directory in reversed(cleared):
                fs.makedirs(directory, exist_ok=True)

        try:
            # Removals before writes, so a file put back where the tree
            # now has a directory finds only directories in its way.
            for path in reverted:
                if path not in base and path in live_files:
                    fs.remove(path)
            for path in reverted:
                if path in base:
                    _put(fs, path, base[path], cleared)
            for path in files:
                if path in live:
                    # Re-set so the keyed commit picks the value up even
                    # when a framework commit already flushed it.
                    _put(fs, path, live[path])
            commit = provider.commit_keys(
                commit_info, keys=[*files, *reverted, BLOB_KEY]
            )
            if commit is None:  # pragma: no cover - the blob is always pending
                raise WorkspaceError("nothing to commit")
        except BaseException:
            # Nothing landed, so nothing may be left changed: put the
            # work in progress back where it was and reopen the
            # composition. The blob write that survives here holds the
            # value the branch already has — dirt the next commit
            # absorbs, and the price of not reaching into the store's
            # staging buffer to retract a write.
            put_back()
            self._write(blob)
            raise

        put_back()
        landed["head"] = commit
        # The restore is the agent's operation finishing, not the
        # workspace's policy: it commits itself, keyed to the paths it
        # touched, whatever ``autocommit`` says.
        self._record(
            {"tool": RESTORE_TOOL, "restore_of": commit},
            keys=[*reverted, BLOB_KEY],
            state=landed,
            pending=pending,
            landed_commit=commit,
        )
        return commit, tuple(files)

    @staticmethod
    def _still_marked(
        unresolved: Iterable[str],
        files: Iterable[str],
        live: Mapping[str, Any],
        base: Mapping[str, Any],
    ) -> list[str]:
        """Of a merge's marked paths, the ones this commit leaves marked.

        A commit that INCLUDES a path resolves it only if the content
        it commits has no markers left; a path it leaves out keeps
        whatever the agent's head holds, markers and all. Membership in
        the commit is not resolution — clearing the context on that
        alone reports a clean tree over an unfinished merge.
        """
        taken = set(files)
        return [
            path
            for path in unresolved
            if _has_markers(live.get(path) if path in taken else base.get(path))
        ]

    def _record(
        self,
        info: dict[str, Any],
        *,
        keys: Iterable[str],
        state: Mapping[str, Any],
        pending: Mapping[str, Any],
        landed_commit: str | None = None,
        noun: str = "commit",
        recovery: str = "Run the verb again.",
    ) -> None:
        """Commit the fiction's own bookkeeping, reconciling once.

        The blob and the working tree the operation left behind, keyed
        so nothing unrelated rides along. A concurrent writer on the
        same session usually costs nothing — the store three-way merges
        a commit whose keys are disjoint, and the blob is registered to
        take ours — so the retry is for the case where it does raise:
        re-read the head that won, re-apply this operation's tree and
        blob against it, and commit again. Re-applying is necessary
        because re-reading the head discards the staging buffer (which
        costs any unrelated uncommitted work: a wanted trade, since the
        alternative is an agent commit nothing points at).
        """
        keys = list(keys)
        self._write(state, force=True)
        try:
            self._provider.commit_keys(info, keys=keys)
            return
        except Exception:
            pass
        try:
            self._provider.refresh()
            self._restore(pending)
            self._write(state, force=True)
            self._provider.commit_keys(info, keys=keys)
        except Exception as e:
            if landed_commit is None:
                raise
            # Say what is true afterwards: the blob in hand goes back to
            # the one the store holds, so this session's ws-git head is
            # the commit before the one that landed, in memory and on
            # reopen alike, and running the verb again does the whole
            # operation rather than half of it.
            try:
                head = self._provider.head
                self._write(
                    parse_blob(self._provider.key_at(head, BLOB_KEY)), force=True
                )
            except Exception:  # noqa: BLE001 - the first failure is the news
                pass
            raise BookkeepingLost(
                f"{noun} {landed_commit} landed but its record did not "
                f"({e}) — this session's ws-git head is still the commit "
                f"before it, and the working tree is what the store last "
                f"took. {recovery}"
            ) from e

    def _restore(self, pending: Mapping[str, Any]) -> None:
        """Put captured working-tree content back, path by path.

        ``None`` means the path was not in the tree when it was
        captured, so putting it back means removing it again. Reads the
        tree afresh: the buffer moved under any view taken before.
        """
        if not pending:
            return
        fs = self._provider.fs
        after = self._provider.working_files()
        # Removals first: across a directory/file swap, the file in the
        # way of a directory's files is one of them, and the files in
        # the way of a file leave only directories, which its write
        # then clears.
        for path, value in pending.items():
            if value is None and path in after:
                fs.remove(path)
        for path, value in pending.items():
            if value is not None:
                _put(fs, path, value)

    # -- history -------------------------------------------------------

    def log(self, limit: int | None = None) -> list[CommitInfo]:
        """The agent's own commits, newest first.

        Walks ``virtual_parents`` from the agent's head, so the
        framework's per-call commits — the ones between the agent's —
        are never in it. The walk is first-parent, as ``git log`` is.

        ``limit`` counts what comes back. A limit that asks for nothing
        gets nothing: zero is an empty log, and so is a negative one.
        """
        self._require("ws-git log")
        if limit is not None and limit <= 0:
            return []  # a limit that asks for nothing gets nothing
        head = self._read()["head"]
        if head is None:
            return []
        out: list[CommitInfo] = []
        wanted: str | None = head
        for entry in self._provider.history():
            if wanted is None:
                break
            if entry.id != wanted:
                continue
            if is_agent_commit(entry.info):
                out.append(entry)
                if limit is not None and len(out) >= limit:
                    break
            parents = virtual_parents(entry.info)
            wanted = parents[0] if parents else None
        return out

    def history(self) -> Iterable[CommitInfo]:
        """The session's commits, newest first — the framework's
        included. ``log`` is the agent's own subset."""
        self._require("ws-git log")
        return self._provider.history()

    def entry(self, commit: str) -> CommitInfo | None:
        """One commit's record, or ``None`` when this session has no
        such commit."""
        self._require("ws-git show")
        for record in self._provider.history():
            if record.id == commit:
                return record
        return None

    # -- tags ----------------------------------------------------------

    def tags(self) -> dict[str, str]:
        """The agent's own bookmarks: tag name → commit id.

        A record of what the tags are at this moment, not a live view —
        changing the mapping changes no tag.
        """
        self._require("ws-git tag")
        return dict(self._read()["tags"])

    def tag(self, name: str, ref: str | None = None, *, force: bool = False) -> str:
        """Bookmark one of the agent's commits by name; returns the id.

        ``ref`` is any ref the agent can type — a commit of its own, a
        short id, another tag — and defaults to its head. A name that
        is already taken is refused, as git refuses one, unless
        ``force`` moves it.

        The bookmark is the agent's and lives in its blob. It is not a
        store tag: everything the agent committed is reachable from its
        head, so no sweep collects it, and an expiry (``Store.expire``)
        reads the tags and leaves what they name whole. It belongs to this
        session, dies with it, is not inherited by a fork, and is not
        brought over by a merge.
        """
        self._writable("ws-git tag")
        check_tag_name(name)
        blob = self._read()
        if name in blob["tags"] and not force:
            raise ValueError(
                f"tag {name!r} already exists — ws-git tag -f {name} moves it."
            )
        commit = self.resolve(ref) if ref is not None else self.resolve("HEAD")
        entry = self.entry(commit)
        if entry is not None and entry.expired:
            raise commit_expired(commit)
        blob["tags"] = {**blob["tags"], name: commit}
        self._write(blob)
        return commit

    def delete_tag(self, name: str) -> str:
        """Drop one bookmark; returns the commit it named.

        The commit stays exactly where it is: a tag here names a commit
        the session's own history already holds, so removing the name
        takes nothing with it.
        """
        self._writable("ws-git tag")
        blob = self._read()
        if name not in blob["tags"]:
            raise ValueError(f"tag {name!r} not found")
        tags = dict(blob["tags"])
        commit = tags.pop(name)
        blob["tags"] = tags
        self._write(blob)
        return commit

    def resolve(self, ref: str) -> str:
        """A ref an agent typed → one of the agent's own commits.

        ``HEAD`` is the agent's head; a tag is the commit that tag
        bookmarks; a hash (7 chars or more) names a commit it made —
        its own graph first, then the rest of the
        session's history, so a commit it stepped off with ``checkout``
        can still be named. Seven characters is what every ws-git line
        prints, and a prefix under which two commits sit is refused by
        name rather than resolved to whichever came first. A framework
        commit is refused by name too: it is not a point in the agent's
        graph, and taking one as a head would leave the agent's whole
        log behind it. Anything else is refused as well — a name is a
        session, and sessions are branches that do not switch.

        Tags are read before hashes, and no tag can be spelled like a
        hash (``tag`` refuses such a name), so the two orders would
        give the same answer.
        """
        self._require("ws-git checkout")
        blob = self._read()
        if ref == "HEAD":
            head = blob["head"]
            if head is None:
                raise ValueError("HEAD is unborn: this session has no ws-git commits")
            return head
        if ref in blob["tags"]:
            return blob["tags"][ref]
        if not HASH_RE.fullmatch(ref):
            raise ValueError(
                f"{ref!r} is not a commit — sessions are branches, and a "
                "branch does not switch here. Name a commit from ws-git "
                "log, or a tag from ws-git tag."
                f"{self._ws._tagged_elsewhere(ref)}"
            )
        mine = [entry.id for entry in self.log()]
        found = expand_commit(ref, mine, where="in this session's ws-git log")
        if found in mine:
            return found
        # Not in the agent's graph: the session's own history is where a
        # commit it stepped off with checkout still answers to its id.
        history = {entry.id: entry for entry in self._provider.history()}
        found = expand_commit(ref, history, where=f"on session {self._ws.session!r}")
        entry = history.get(found)
        if entry is None:
            raise CommitNotFoundError(
                f"no commit {ref!r} on session {self._ws.session!r}"
            )
        if is_agent_commit(entry.info):
            return entry.id
        raise ValueError(_NOT_YOURS.format(commit=entry.id[:7]))

    # -- checkout ------------------------------------------------------

    def checkout(self, commit: str, *, removed: list[str] | None = None) -> str:
        """Restore the working tree to a commit and move the agent's
        head there; returns the commit id.

        The fiction rewinds, the store does not: the restore is written
        into the working tree and lands as a new commit, so nothing
        that was committed leaves the session's history. The index is
        cleared, as ``git reset --hard`` clears it.

        Ignored paths (outside the root, authoring output, the
        embedder's patterns) are never the agent's work, so the restore
        leaves them as they are, as git's checkout leaves ignored
        files. The one exception is git's too: an ignored file standing
        where the commit puts a tracked file, or a directory for one,
        is removed to make way. Each one removed is appended to
        ``removed``, so the verb can say so.
        """
        self._writable("ws-git checkout")
        require_outer(self._ws, "ws-git checkout")
        provider = self._provider
        entry = self.entry(commit)
        if entry is None:
            raise CommitNotFoundError(
                f"no commit {commit!r} on session {self._ws.session!r}"
            )
        if not is_agent_commit(entry.info):
            raise ValueError(_NOT_YOURS.format(commit=commit[:7]))
        change = provider.working_diff(commit)
        fs = provider.fs
        ws = self._ws
        gone = sorted(ws._drop_ignored(change.added))
        changed = sorted(ws._drop_ignored(change.removed | change.modified))
        in_way = self._ignored_in_way(changed)
        # Captured before the rewrite: if the commit below fails, this
        # is what the tree has to hold again.
        live = read_files(provider.working_files(), [*gone, *in_way, *changed])
        pending = {path: live.get(path) for path in (*gone, *in_way, *changed)}
        target = read_files(provider.files_at(commit), changed)
        blob = self._read()
        before = dict(blob)
        blob.update(
            head=commit,
            staged=[],
            merge_source=None,
            unresolved=[],
            pre_merge=None,
        )
        # The restored tree and the head that names it are one
        # operation, so they are one commit — keyed to the paths the
        # restore touched, and made here rather than left to the
        # workspace's autocommit policy. Nothing of the agent's is at
        # stake if it fails for good: the tree and the index go back.
        target_state = {path: target.get(path) for path in pending}
        # The rewrite is inside too: one that fails partway (a file's
        # way blocked by a directory that still holds a file) leaves the
        # tree as it was rather than half restored.
        cleared: list[str] = []
        try:
            for path in (*gone, *in_way):
                fs.remove(path)
            for path in changed:
                _put(fs, path, target[path], cleared)
            self._record(
                {"tool": CHECKOUT_TOOL, "restore_of": commit},
                keys=[*pending, BLOB_KEY],
                state=blob,
                pending=target_state,
            )
        except BaseException:
            self._restore(pending)
            for directory in reversed(cleared):
                fs.makedirs(directory, exist_ok=True)
            self._write(before)
            raise
        if removed is not None:
            removed.extend(in_way)
        # The tree moved under an executor that keeps its own copy of
        # it (a guest rung does): flag its view so the next call
        # re-materializes rather than harvesting the old files back.
        self._ws._mark_executor_stale()
        return commit

    def _ignored_in_way(self, changed: Iterable[str]) -> list[str]:
        """The ignored files a restore of ``changed`` must remove: those
        inside a directory standing where it writes a file.

        Every other file in the way is one of the agent's, and a
        checkout removes those already (the commit doesn't hold them),
        so these are the only files that can still block a write. None
        can stand where a write needs a directory: whatever an ignored
        name covers, it covers everything beneath it, so no path the
        restore writes is under one.
        """
        fs = self._provider.fs
        ws = self._ws
        found: list[str] = []
        for path in changed:
            if fs.isdir(path):
                below = (
                    posixpath.join(path, rel) for rel in fs.list(path, recursive=True)
                )
                found.extend(p for p in below if ws._ignores(p) and not fs.isdir(p))
        return sorted(found)

    # -- merge ---------------------------------------------------------

    def source_head(self, source: str) -> str:
        """``source``'s store head, read once.

        A verb that both checks a source and then merges it reads the
        head here and hands it to :meth:`source_commit`,
        :meth:`source_uncommitted` and :meth:`source_unresolved`, so all
        three see one state. Read separately, a source that commits in
        between — a delegate still running — is checked at one state
        and merged at another.
        """
        self._require("ws-git merge")
        return self._provider.branch_head(source)

    def source_commit(self, source: str, *, head: str | None = None) -> str:
        """The commit to merge for another session.

        Its last AGENT commit, whose tree is exactly what that agent
        committed — not its store head, which also holds whatever the
        framework committed for it since (work its agent has not
        committed, and may still be composing). A session that never
        used ws-git has no such commit, and its store head is the
        honest answer.
        """
        self._require("ws-git merge")
        if head is None:
            head = self._provider.branch_head(source)
        blob = parse_blob(self._provider.key_at(head, BLOB_KEY))
        return blob["head"] or head

    def source_began(self, source: str, *, head: str | None = None) -> str | None:
        """The commit another session started from when it was forked,
        or ``None`` for a session that is not a fork.

        Every fork records it (see :func:`reset_for_fork`), and it
        stays recorded past the session's own commits: it is where that
        session's work begins, whoever it was forked from.
        """
        if head is None:
            head = self._provider.branch_head(source)
        return parse_blob(self._provider.key_at(head, BLOB_KEY))["base"]

    def undone(
        self, source: str, *, ours: str | None = None, tip: str | None = None
    ) -> list[str]:
        """Files of ``source``'s work that a merge of it leaves out,
        because this session merged them before and then went back past
        that merge (a checkout, ``merge --abort``).

        Going back is a new commit on the branch, so the store still
        holds the merge stepped off and a merge measures from there. The
        agent's own graph does not hold it, and that difference is the
        answer: the work up to where the store says the two last met,
        where no merge the agent's head reaches brought it, and where
        the file here is not ``source``'s.

        ``ours`` and ``tip`` are the agent's head and the store's, as of
        now unless given.
        """
        provider = self._provider
        find = getattr(provider, "merge_base", None)
        if find is None:
            return []
        if tip is None:
            ours, tip = self.head, provider.head
        theirs = self.source_commit(source)
        met = find(tip, theirs)
        if met is None:
            return []
        # The two have only a beginning in common: nothing was merged.
        began = self.source_began(source)
        for start in (began, self.base):
            if start is not None and find(met, start) == met:
                return []
        at = ours
        while at is not None:
            entry = provider.commit_at(at)
            if entry is None:
                break
            if any(find(p, met) == met for p in entry.parents[1:]):
                return []
            at = next(iter(virtual_parents(entry.info)), None)
        merged = (
            provider.diff(began, met).paths
            if began is not None
            else set(provider.files_at(met))
        )
        missing = provider.diff(ours or tip, theirs).paths
        coming = provider.diff(met, theirs).paths
        return sorted(self._ws._drop_ignored((merged & missing) - coming))

    def source_uncommitted(
        self, source: str, *, head: str | None = None
    ) -> tuple[str, ...]:
        """Paths on ``source`` its agent has written and not committed.

        The other side of :meth:`_modified`, read across the store
        rather than out of a buffer: another session's work in progress
        is not in this handle's staging area, it is in the commits the
        framework made for that session after its agent's last ws-git
        commit. So the comparison is between the source's store head
        and the tree :meth:`source_commit` would merge.

        Empty for a session that never used ws-git — it has no agent
        commit to differ from, and its store head IS what it committed.
        Authoring output is never work (see :mod:`nontainer.ignore`), so
        a capture taken after the last commit leaves nothing pending.
        """
        self._require("ws-git merge")
        if head is None:
            head = self._provider.branch_head(source)
        virtual = parse_blob(self._provider.key_at(head, BLOB_KEY))["head"]
        if virtual is None:
            return ()
        changed = self._provider.diff(virtual, head).paths
        return tuple(sorted(self._ws._drop_ignored(changed)))

    def source_unresolved(
        self, source: str, *, head: str | None = None
    ) -> tuple[str | None, tuple[str, ...]]:
        """An unresolved merge on ``source``: where it came from, and the
        paths that still carry its markers in the tree a merge of
        ``source`` would take.

        ``(None, ())`` when there is none. The record is the one
        ``source``'s own status reads (its blob at its head); the markers
        are checked in :meth:`source_commit`'s tree, since that is what
        arrives. A source merged in that state hands its conflict markers
        over as ordinary file content, which nothing on this side would
        report: they were already on its side of the merge.
        """
        self._require("ws-git merge")
        if head is None:
            head = self._provider.branch_head(source)
        blob = parse_blob(self._provider.key_at(head, BLOB_KEY))
        stored = blob["unresolved"]
        if not stored:
            return None, ()
        taken = read_files(self._provider.files_at(blob["head"] or head), stored)
        marked = tuple(p for p in stored if _has_markers(taken.get(p)))
        return (blob["merge_source"], marked) if marked else (None, ())

    def record_merge(
        self, source: str, commit: str, conflicts: Iterable[str] = ()
    ) -> tuple[str, ...]:
        """Take a merge into the fiction: the merge commit becomes the
        agent's head, and the paths it left marked become the merge
        context ``status`` reports. Returns those paths.

        The markers are IN the merge commit, so the tree reads clean
        against the new head — the ``UU`` entries and ``diff --check``
        are what say the merge is unfinished, and they end when the
        markers do.

        The record commits itself, keyed to the blob. A merge that left
        its own bookkeeping uncommitted would return a dirty workspace
        (refusing the next merge, which requires a clean tree), lose
        the head and the context on reopen, and leave the merge out of
        the agent's log.
        """
        self._require("ws-git merge")
        # What the merge itself marked, as the merge reported it — not
        # a scan of the tree, which cannot tell a conflict from a file
        # that is ABOUT conflict markers and would put a clean merge
        # into `## merging` over a doc.
        marked = sorted(conflicts)
        blob = self._read()
        blob.update(
            head=commit,
            merge_source=source if marked else None,
            unresolved=marked,
            # Where the merge started, so an abort has somewhere to go
            # back to. Only while the merge is outstanding: once the
            # markers are gone there is nothing to abort, and a stale
            # pointer would offer to undo work done since.
            pre_merge=blob["head"] if marked else None,
        )
        self._record(
            {"tool": MERGE_RECORD_TOOL, "source": source, "merge": commit},
            keys=[BLOB_KEY],
            state=blob,
            pending={},
            landed_commit=commit,
            noun="merge",
            recovery=(
                "The merge itself is in the store, markers and all: "
                f"ws.index.checkout({commit!r}) makes it this session's "
                "ws-git head again (a merge commit is one of yours). It "
                "does not bring the merge context back, so check the "
                "files it touched for conflict markers."
            ),
        )
        return tuple(marked)

    def abort_merge(self) -> tuple[str, str]:
        """Undo an outstanding merge; returns ``(source, commit)``.

        The merge itself stays in the session's history — history is
        append-only, and the conflicted state is a commit somebody may
        yet want. What moves is the agent: its tree and its head go
        back to the commit the merge landed on, as a new appended
        commit, and the merge context goes with them. So ``status``
        reads clean and the markers are out of the tree.

        Refused when no merge is outstanding, and when the merge landed
        on a session that had no ws-git commit of its own — there is no
        commit of the agent's to go back to, and inventing one would
        put the fiction's head somewhere the agent never was.
        """
        self._writable("ws-git merge --abort")
        blob = self._read()
        source, _ = self._merge_context(blob)
        if source is None:
            raise WorkspaceError(
                "no merge to abort: nothing is outstanding here. A merge "
                "that conflicts stays outstanding until its markers are "
                "gone — start one with ws-git merge <session>."
            )
        before = blob["pre_merge"]
        if before is None:
            raise WorkspaceError(
                f"cannot abort the merge of {source}: it landed on a "
                "session with no ws-git commit of its own, so there is no "
                "commit of yours to go back to. Edit the marked files and "
                "commit (ws-git status shows them as UU)."
            )
        return source, self.checkout(before)

    # -- content, for the verbs that render ----------------------------

    def files_at(self, commit: str) -> Mapping[str, Any]:
        """The files of one commit, by workspace path."""
        self._require("ws-git show")
        return self._provider.files_at(commit)

    def working_files(self) -> Mapping[str, Any]:
        """The live working tree's files, by workspace path."""
        self._require("ws-git diff")
        return self._provider.working_files()

    def head_files(self) -> Mapping[str, Any]:
        """The files at the agent's head. Before its first commit, a
        fork's are those it started from, and anything else's are none,
        which is what makes everything read as added."""
        blob = self._read()
        ref = blob["head"] or blob["base"]
        return self._provider.files_at(ref) if ref is not None else {}


def _unique(paths: Iterable[str]) -> list[str]:
    if isinstance(paths, str):
        paths = [paths]
    return list(dict.fromkeys(paths))


def _put(fs: Any, path: str, value: Any, cleared: list[str] | None = None) -> None:
    """Write a stored file value back into the working tree.

    Through the filesystem, not the key: the file table the VFS keeps
    has to describe what the commit will hold, and only a real write
    keeps it in step.

    A directory standing where the file goes is cleared first when it
    holds nothing but directories, and refused when it holds a file
    (:func:`~nontainer.protocol.clear_way`); each directory cleared is
    appended to ``cleared``, so a caller undoing a failed restore can
    make them again.
    """
    if not isinstance(value, bytes):
        value = value.encode() if isinstance(value, str) else bytes(value)
    clear_way(fs, path, cleared)
    parent = posixpath.dirname(path)
    if parent:
        fs.makedirs(parent, exist_ok=True)
    fs.write(path, value)


def _in_way(a: str, b: str) -> bool:
    """Whether one path is under the other: a tree can't hold both, as
    one is a file only where the other names a directory."""
    return a.startswith(b + "/") or b.startswith(a + "/")
