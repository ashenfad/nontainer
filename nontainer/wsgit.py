"""The ``ws-git`` terminal builtin: the agent's git, as verbs.

The model lives in ``nontainer/agentgit.py`` — an index and a commit
graph kept as metadata over the store's own history, so the framework
can go on committing for durability without ever disturbing what the
agent is composing. This module is the parser and the formatter.

Movie-set rule (see ``scratch/ws-git-impl.md`` PR 3): follow git
wherever cheap; each deviation carries a recorded reason:

- ``status`` takes git-short ``XY`` columns; merge context rides one
  ``## merging`` line git has no equivalent for (our ``status()``
  already returns the source — dropping it would be purer but less
  useful).
- ``reset`` is mixed-only; ``--soft``/``--hard`` get the usage error.
  Going back to a commit is ``checkout``, which says so.
- ``commit`` takes ``-m/--message`` (stored in commit info) but no
  pathspec and no ``-a``: with something staged it commits the staged
  set, and with nothing staged it commits everything modified. git
  would refuse the second case ("no changes added to commit"), but git
  has ``-a`` and an agent here has no index open to have forgotten
  about. ``-m`` is optional where git insists, since a message-less
  agent commit is still a point in the graph.
- ``checkout <ref>`` restores the tree and rewinds the agent's head;
  the store APPENDS the restore, so nothing already committed leaves
  the session. ``checkout <name>`` is refused: sessions are branches
  and branches do not switch here. ``checkout <ref> -- <paths>`` is
  git-exact (make those paths match that ref, mirroring a directory
  it names), and ``<ref>`` may name another session, which means its
  last commit.
- ``branch <name>`` forks a SESSION rather than making a pointer, and
  ``merge`` lands even when it conflicts (the markers commit, and
  ``status`` carries the merge context) — both because a session is a
  branch and there is no working tree to leave things in.
  ``merge --abort`` is therefore a checkout of the commit the merge
  landed on, appended like any other, rather than a working tree
  thrown away.
- ``revert`` and ``cherry-pick`` land the same way, so neither has a
  ``--continue`` or an ``--abort``: the commit is already made, its
  markers are in it, and the next commit that removes them ends it,
  and neither records a merge as outstanding for an abort to find.
  ``revert`` takes no ``-m``: a merge commit reverts to ours, which is
  the only side a session has.
- ``tag`` names a commit in the agent's own blob, never in the store:
  the session's history reaches every commit the agent made, so no
  sweep takes one, and an expiry spares what a tag names. It dies with
  the session, a fork starts with none, and a merge brings none over.
  ``tag --store`` lists the store's tags instead. git's own ``-a`` makes
  an annotated tag, so the flag that widens the listing isn't that.
- A **store tag** is a ref the read verbs take (``diff``, ``log``,
  ``show``, ``checkout <ref> -- <paths>``, ``worktree add``). It names
  a commit and no branch, so it reads frozen and goes on reading after
  the session that reached that commit is deleted — which is why one
  is made. The verbs that write take none: there is nothing for
  ``merge`` to come from, for ``cherry-pick`` to name a session with,
  or for a stash to land on. A bare name is a session first and a
  store tag second, since a session is what ``ws-git branch`` lists.
- ``stash`` is a fork and a checkout: the work goes to a branch of its
  own (``<session>.stash-N``, forked at the head so the branch holds
  the CHANGE) and the tree is restored to the head. A pop is the merge
  verb spelled differently, so a conflicted one reads exactly as a
  conflicted merge does.
- ``worktree add`` checks out another session under a directory of
  its own, as git's does, but read-only and frozen at a commit: work
  moves between sessions by merge and take, and a second tree an agent
  could edit in place would be a third way with no way back.
  ``--trace`` mounts the conversation stored at that commit beside the
  files, at ``.trace``: git keeps no conversation, and here the runs
  that wrote a tree share its commit, so each run's ``changed.md``
  lists what it changed. ``--since <ref>`` marks the runs that are new
  since a state already read. ``show <ref>:.trace/<path>`` reads one
  file of another session's trace with nothing mounted.
- ``diff <name>`` and ``log <name>`` read another session, and where
  that session has a narrowed view ``diff`` groups its changes under
  ``# ... in <name>'s seed`` / ``# ... elsewhere``. git has no such
  headers; the collateral a delegate touched outside what it was sent
  to do is the thing a caller must not miss.
- The index names paths, not snapshots, so ``--cached`` shows staged
  paths against the last commit *including* any later edits (git would
  show only the staged snapshot).
- ``log`` shows only the agent's own commits; the framework's per-call
  commits are plumbing, and showing them would bury the agent's
  history in its own tool calls.

Everything else is git-exact: silent clean status, silent ``stage``,
unified ``diff`` with ``a/``/``b/`` headers, ``diff --check`` marker
lines, ``UU`` unmerged entries, ``--porcelain`` accepted as the
stable-contract alias it is in git.
"""

from __future__ import annotations

import difflib
import json
import posixpath
import re
from collections.abc import Iterable, Mapping
from typing import Any

from .agentgit import HASH_RE, MERGE_TOOL, PICK_TOOL, AgentGit
from .errors import (
    CommitExpiredError,
    CommitNotFoundError,
    NotSupportedError,
    WorkspaceError,
    commit_expired,
)
from .protocol import read_files
from .virtual_process import require_outer
from .wsverb import FerrySpec, abspath, tag

_VERBS = (
    "stage",
    "add",
    "unstage",
    "commit",
    "reset",
    "status",
    "diff",
    "log",
    "show",
    "ls",
    "ls-tree",
    "checkout",
    "tag",
    "stash",
    "branch",
    "merge",
    "revert",
    "cherry-pick",
    "worktree",
    "sparse-checkout",
    "help",
)
_USAGE = (
    "usage: ws-git (stage|add|unstage|commit|reset|status|diff|log|show|ls|ls-tree|"
    "checkout|tag|stash|branch|merge|revert|cherry-pick|worktree|"
    "sparse-checkout) [...]"
)
#: Each verb's synopsis, for the one line a verb given arguments it
#: does not take prints; the whole surface is ``ws-git help``.
_FORMS = {
    "stage": "stage (<paths> | -A)",
    "add": "add (<paths> | -A)",
    "unstage": "unstage <paths>",
    "commit": "commit [-m MSG]",
    "reset": "reset",
    "status": "status [--porcelain | -s | --short]",
    "diff": "diff [<session>[@<commit>]] [--cached] [--check] [--stat] [[--] <paths>]",
    "log": "log [<session>] [-n N] [--all] [-S <string>]",
    "show": "show <ref>[:<path>]",
    "ls": "ls [-r] [--name-only] <ref> [<dir>]",
    "ls-tree": "ls-tree [-r] [--name-only] <ref> [<dir>]",
    "checkout": "checkout <ref> [-- <paths>]",
    "tag": "tag [[-f] <name> [<commit>] | -d <name> | --store]",
    "stash": (
        "stash [push [-m MSG] | list | pop [stash@{N}] | drop [stash@{N}] "
        "| show [stash@{N}]]"
    ),
    "branch": "branch [<name> [--at <ref>] [--fresh] [--paths <paths>]]",
    "merge": "merge (<session> | --abort)",
    "revert": "revert <commit>",
    "cherry-pick": "cherry-pick <session>@<commit>",
    "worktree": (
        "worktree (add [--trace [--since <ref>]] <dir> <ref> | list | remove <dir>)"
    ),
    "sparse-checkout": "sparse-checkout [list]",
}
# Movie-set edge: name the missing corner in git's own terms plus the
# terminal verb an agent can reach for instead — never host Python it
# cannot run. Exit 1: refusals, not usage errors.
_EDGE = {
    "rebase": (
        "no rebase here — history is append-only. Branch from the commit "
        "you want (ws-git branch <name> --at <ref>) and merge forward; "
        "ws-git checkout <ref> goes back."
    ),
}

#: The three forms, printed by a bare ``ws-git worktree``.
_WORKTREE_FORMS = """usage: ws-git worktree add [--trace [--since <ref>]] <dir> (<session>[@<commit>] | <tag>)
       ws-git worktree list
       ws-git worktree remove <dir>"""

_HELP = """ws-git: the agent's git over this session.

usage: ws-git (stage|add|unstage|commit|reset|status|diff|log|show|ls|ls-tree|
               checkout|tag|stash|branch|merge|revert|cherry-pick|
               worktree|sparse-checkout) [...]
  stage <paths> | -A
                    add paths to the index; a directory (or .) stages
                    what is modified under it, -A everything modified
  add               stage under git's name, the same verb
  unstage <paths>   drop paths from the index
  commit [-m MSG]   commit the staged set, or everything modified when
                    nothing is staged. No -a and no pathspec: what you
                    left out stays in the tree, uncommitted
  reset             abandon the composition and keep the tree
  status [--porcelain | -s | --short]
                    a view: line, a ## merging line while one is
                    outstanding, the staged and modified rows in git's
                    XY columns (M changed, A new, D deleted), then a
                    worktrees: block
  diff [<session>[@<commit>]] [--cached] [--check] [--stat]
       [[--] paths...]
                    unified diff against your last commit; --cached the
                    staged set; --check finds leftover conflict markers;
                    --stat a summary per file. A session name shows what
                    that session changed since the two last met, which
                    is what `merge <session>` brings (git's A...B), or
                    since it began when it was forked from a state you
                    don't hold. <session>@<commit>, <session>@<tag> or a
                    store tag names one state, and shows what taking it
                    would change in your last commit
  log [<session>] [-n N] [--all] [-S <string>]
                    your own commits, newest first; a session name
                    shows that session's and a store tag the tagged
                    state's; --all every commit the selected session
                    holds; -S the commits where <string> appeared (+)
                    or vanished (-)
  show <ref>        one commit: its message and its diff. A store tag
                    shows the state it names: the commit it stands on,
                    then anything written after it. <session>@<commit>
                    shows one of that session's commits
  show <ref>:<path> one file at that state, the path from the root; a
                    directory lists what is in it. For another session
                    or a store tag, .trace/<path> reads its conversation
                    as worktree add --trace shows it
  ls [-r] <ref> [<dir>]
                    list names at a ref, directories end in /. Also
                    ls-tree. Use -r for all files under the directory.
                    Accepts --name-only and <ref>:<dir>.
                    Try ws-git ls <session> or ws-git ls <session> .trace/runs
  checkout <ref>    restore the tree to a commit of yours (the restore
                    is a new commit)
  checkout <ref> -- <paths>
                    make just those paths match that ref, which may
                    name another session or a store tag. A directory is
                    mirrored
  tag               your bookmarks, one "name -> commit" per line
  tag [-f] <name> [<commit>]
                    bookmark a commit of yours, your head by default.
                    -f moves a name that is taken. Other sessions read
                    it as <your session>@<name>
  tag -d <name>     drop a bookmark. The commit stays where it is
  tag --store       the store tags, newest first, published apps among
                    them, each with its title when the host gave one
  stash [push [-m MSG]]
                    put everything you have modified on a branch of its
                    own (<session>.stash-N) and restore your tree to
                    your last commit
  stash list        your stashes, newest first, as stash@{N}: message
  stash pop [stash@{N}]
                    merge one back and delete its branch; a pop that
                    conflicts keeps the stash
  stash drop [stash@{N}]
                    delete one without bringing it back
  stash show [stash@{N}]
                    what one holds, as a diff against your last commit
  branch            the sessions on this store, yours marked *
  branch <name> [--at <ref>] [--fresh] [--paths <paths>]
                    fork a session; it does not switch. --fresh starts
                    it with no conversation, --paths narrows what it
                    can SEE
  merge <session>   merge that session's last commit into yours.
                    Conflicts land as markers in the merge commit and
                    show as UU in status: fix them and commit
  merge --abort     restore the tree to the commit the merge landed on
                    and clear the merge
  revert <commit>   a new commit undoing that commit's change
  cherry-pick <session>@<commit>
                    a new commit applying one commit's change from
                    another session
  worktree add [--trace [--since <ref>]] <dir> (<session>[@<commit>] | <tag>)
                    check another session's tree, or a tagged state,
                    out under <dir>, read-only, and read it with cat,
                    ls and grep. It is pinned at a commit: to see newer
                    work, remove it and add it again. --trace adds the
                    conversation stored at that commit, as markdown
                    under <dir>/.trace (start at its README.md); each
                    run's changed.md lists the files it changed.
                    --since marks the runs new since a state you have
                    read (a ref, or a commit of that session) with +
  worktree list     the worktrees here, one line each
  worktree remove <dir>
                    take one down
  sparse-checkout list
                    the paths this session was given to see, or (full)
  help              this text

A ref is HEAD, a commit id of seven hex characters or more, a session
name, <session>@<commit>, a tag of yours, another session's tag as
<session>@<tag>, or a store tag — a name the host gave a commit so that
it outlives its session. A store tag reads frozen at that commit, and
the verbs that read take one: diff, log, show, checkout <ref> --
<paths>, worktree add.

While a merge is outstanding nothing else moves the tree: resolve the
markers and commit, or ws-git merge --abort.

No rebase: history is append-only. There is no .git — branches are
sessions, history is commits. The workspace commits on its own as you
work; ws-git log shows only the commits you made."""


#: The ferry spec: a ws-git argument that starts with ``/`` is a path
#: in the tree, and the only free-text value in the surface is the
#: ``-m``/``--message`` one. stderr carries the ``"ws-git: "`` prefix
#: termish's shell layer adds on the local rung, so both rungs read
#: identically.
FERRY = FerrySpec(
    verb="ws-git",
    map_bare_paths=True,
    opaque_flags=("-m", "--message"),
    stderr_prefix=True,
)


def register_wsgit(ws: Any) -> bool:
    """Register the ``ws-git`` terminal builtin on a workspace; returns
    whether the agent can type ``ws-git`` here.

    True when this call installed the verb and True when it was already
    there, because both answer the embedder's real question. False
    where the executor neither runs injected commands nor ferries
    ``ws-*`` verbs into a guest: nothing was installed and nothing can
    be, so a caller that builds a tool description or a primer around
    the verb has its answer without probing the runtime itself.

    Follows the ``enable_apps``/``register_command`` pattern. Two doors
    lead here — an embedder wiring a workspace, and the rebind a
    fork/snapshot runs to rebuild the verb bound to itself — so a
    second call is a no-op rather than a duplicate-name error.

    The executor gate doubles as the primer gate: agents on such
    executors are never told about terminal builtins. A dud-backed
    executor reports ``supports_commands`` False (real bash has no
    registry) yet ferries the verbs to the guest another way — detected
    by the capability flags, not by importing the executor (which would
    cycle).
    """
    rt = ws.runtime
    if not rt.supports_commands and not rt.supports_ws_verbs:
        return False
    if "ws-git" in rt.commands:
        return True
    # Tags OUR registration and carries the ferry spec: the dud relay
    # must not front a user's own ``ws-git`` command (the ws-* prefix
    # reservation holds for register_command, and RESERVED_COMMANDS
    # holds only python/python3).
    fn = tag(make_wsgit_command(ws), FERRY)
    # Framework-owned: a fork/snapshot rebuilds this bound to itself
    # instead of inheriting the parent-bound closure (the fork-bleed).
    ws.runtime.register_command("ws-git", fn, rebind=register_wsgit, in_place=True)
    return True


def make_wsgit_command(ws: Any) -> Any:
    """Build the ``ws-git`` command closure over a workspace."""
    provider = ws._provider

    def wsgit(ctx: Any) -> Any:
        from termish import CommandResult

        args = list(ctx.args)
        if not args or args[0] in ("-h", "--help", "help"):
            if not args:
                return CommandResult(exit_code=2, stderr=_USAGE)
            ctx.stdout.write(_HELP + "\n")
            return None
        verb, rest = args[0], args[1:]
        if verb in _EDGE:
            return CommandResult(exit_code=1, stderr=_EDGE[verb])
        if verb not in _VERBS:
            return CommandResult(
                exit_code=2,
                stderr=f"{verb!r} is not a ws-git command. {_USAGE}; see 'ws-git help'",
            )
        if not getattr(provider.caps, "index", False):
            return CommandResult(
                exit_code=1,
                stderr="this provider has no index (needs caps.index) — "
                "use the kvgit backend for ws-git.",
            )
        git = AgentGit(ws)
        try:
            if verb == "status":
                return _status(git, ws, ctx, rest)
            if verb in ("stage", "add"):
                return _stage(git, ws, ctx, verb, rest)
            if verb == "unstage":
                return _unstage(git, ctx, rest)
            if verb == "commit":
                return _commit(git, ctx, rest)
            if verb == "reset":
                return _reset(git, ctx, rest)
            if verb == "diff":
                return _diff(git, ws, ctx, rest)
            if verb == "log":
                return _log(git, ws, ctx, rest)
            if verb == "show":
                return _show_verb(git, ws, ctx, rest)
            if verb in ("ls", "ls-tree"):
                return _ls(git, ws, ctx, verb, rest)
            if verb == "checkout":
                return _checkout(git, ws, ctx, rest)
            if verb == "tag":
                return _tag(ws, git, ctx, rest)
            if verb == "stash":
                return _stash(git, ws, ctx, rest)
            if verb == "branch":
                return _branch(ws, ctx, rest)
            if verb == "merge":
                return _merge(git, ws, ctx, rest)
            if verb == "revert":
                return _revert(git, ws, ctx, rest)
            if verb == "cherry-pick":
                return _cherry_pick(git, ws, ctx, rest)
            if verb == "worktree":
                return _worktree(ws, ctx, rest)
            if verb == "sparse-checkout":
                return _sparse_checkout(ws, ctx, rest)
        except (
            ValueError,
            WorkspaceError,
            NotSupportedError,
            CommitNotFoundError,
            PermissionError,
        ) as e:
            # Domain errors render as messages, never "Unexpected error".
            return CommandResult(exit_code=1, stderr=f"{e}")
        raise AssertionError(f"unreachable verb {verb!r}")

    wsgit.__doc__ = (
        "The agent's git over this session and its neighbours: ws-git "
        "(stage|add|unstage|commit|reset|status|diff|log|show|ls|ls-tree|checkout|tag|"
        "stash|branch|merge|revert|cherry-pick|worktree|sparse-checkout) "
        "[...]"
    )
    return wsgit


def _merge_hash(git: AgentGit, source: str) -> str | None:
    """Short hash of the newest merge commit from ``source``, if any."""
    for entry in git.history():
        if entry.info.get("tool") == MERGE_TOOL and entry.info.get("source") == source:
            return entry.id[:7]
    return None


def _abspath(ctx: Any, arg: str) -> str:
    """Shell spelling → workspace-absolute path (resolves against cwd)."""
    return abspath(ctx.fs.getcwd(), arg)


def _show(ws: Any, path: str) -> str:
    """Display path → what the agent can type back: relative to this
    session's root when it is under it, git-short style, and absolute
    when it is not.

    What a verb prints, the verb accepts — and a path outside the root
    has no relative spelling, so printing one would name a different
    file than the one that is there.
    """
    root = ws.root.rstrip("/")
    if root and path.startswith(root + "/"):
        return path[len(root) + 1 :]
    return path


def _usage_error(verb: str, detail: str) -> Any:
    """A verb given arguments it does not take: what was wrong and the
    verb's synopsis, on one line. ``ws-git help`` has the rest."""
    from termish import CommandResult

    return CommandResult(
        exit_code=2,
        stderr=f"{detail} usage: ws-git {_FORMS[verb]}; see 'ws-git help'",
    )


def _status(git: AgentGit, ws: Any, ctx: Any, rest: list[str]) -> Any:
    for flag in rest:
        # -s/--short are git's names for the format this already prints
        if flag not in ("--porcelain", "-s", "--short"):
            return _usage_error(
                "status", f"status takes no {flag!r} (porcelain is the default)."
            )
    st = git.status()
    lines: list[str] = []
    # A narrowed session discovers what it cannot see by being refused,
    # unless it is told: what it was given leads, so a reader knows
    # what the rows below are measured over.
    seed = _seed_paths(ws)
    if seed:
        lines.append("view: " + ", ".join(seed))
    if st.merge_source is not None:
        short = _merge_hash(git, st.merge_source)
        at = f"@{short}" if short else ""
        lines.append(
            f"## merging {st.merge_source}{at} ({len(st.merge_unresolved)} unresolved)"
        )
    staged, unstaged = set(st.staged), set(st.unstaged)
    unresolved = set(st.merge_unresolved)
    added, removed = set(st.added), set(st.removed)
    for path in sorted(staged | unstaged | unresolved):
        if path in unresolved:
            lines.append(f"UU {_show(ws, path)}")
        else:
            # git's letters: A new, D deleted, M changed. A new file
            # nothing staged shows as ` A` (git's intent-to-add), not
            # `??`: a commit with nothing staged takes it.
            kind = "A" if path in added else "D" if path in removed else "M"
            x = kind if path in staged else " "
            y = kind if path in unstaged else " "
            lines.append(f"{x}{y} {_show(ws, path)}")
    # A worktree sits outside the versioned tree, so no row above can
    # ever name a file in one; without this block a directory full of
    # files that never show as modified is a puzzle.
    worktrees = _worktree_lines(ws)
    if worktrees:
        lines.append("worktrees:")
        lines.extend(worktrees)
    if lines:
        ctx.stdout.write("\n".join(lines) + "\n")
    return None


def _stage(git: AgentGit, ws: Any, ctx: Any, verb: str, rest: list[str]) -> Any:
    """``stage``, and ``add`` — git's name for it, the one agents type:
    one verb under two names.

    Spelled the way git takes it: a directory — ``.`` included — stages
    what is modified under it, deletions too, so a directory removed
    with ``rm -rf`` stages its removal; ``-A`` (``--all``) with no path
    stages everything modified, and with paths it is those paths, as in
    git. The index takes file paths only, so both expand to the
    modified paths they cover, and a directory with nothing modified
    under it stages nothing, silently, as git does.

    Whether a path is a directory is asked of this session's own tree,
    never of ``ctx.fs``: off-rung (a ferried verb) that is a capture
    that can only write.
    """
    every = False
    named: list[str] = []
    for arg in rest:
        if arg in ("-A", "--all"):
            every = True
        elif arg.startswith("-"):
            return _usage_error(verb, f"{verb} takes no {arg!r}.")
        else:
            named.append(_abspath(ctx, arg))
    if not every and not named:
        return _usage_error(verb, f"{verb} needs at least one path, or -A.")
    status = git.status()
    modified = sorted(set(status.unstaged) | set(status.staged))
    if not named:
        wanted = modified
    else:
        root = ws.root.rstrip("/")
        wanted = []
        for path in named:
            if root and path != root and not path.startswith(root + "/"):
                # Outside the root, ``/`` included: never expanded, so
                # the index refuses it in its own words.
                wanted.append(path)
                continue
            prefix = "/" if path == "/" else path.rstrip("/") + "/"
            under = [m for m in modified if m.startswith(prefix)]
            if under or ws.files.fs.isdir(path):
                wanted.extend(under)
                if path in modified:
                    # A file now where the head has a directory, or the
                    # other way round: the path itself changed too, and
                    # git stages it with what was under it.
                    wanted.append(path)
            else:
                wanted.append(path)
    # Even with nothing to stage: a frozen view still refuses.
    git.stage(wanted)
    return None  # silent, like git add


def _unstage(git: AgentGit, ctx: Any, rest: list[str]) -> Any:
    if not rest or any(a.startswith("-") for a in rest):
        return _usage_error("unstage", "unstage needs at least one path.")
    git.unstage([_abspath(ctx, a) for a in rest])
    return None


def _commit(git: AgentGit, ctx: Any, rest: list[str]) -> Any:
    message: str | None = None
    args = list(rest)
    while args:
        flag = args.pop(0)
        if flag in ("-m", "--message") and args:
            message = args.pop(0)
        elif flag == "-a":
            return _usage_error(
                "commit",
                "commit stages nothing itself (no -a) — stage first, then commit.",
            )
        else:
            return _usage_error(
                "commit", "commit takes the staged set only (no pathspec; try: -m MSG)."
            )
    branch = git.branch
    commit, files = git.commit(message)
    subject = message if message is not None else "ws-git"
    n = len(files)
    ctx.stdout.write(
        f"[{branch} {commit[:7]}] {subject} ({n} file{'s' if n != 1 else ''})\n"
    )
    return None


def _reset(git: AgentGit, ctx: Any, rest: list[str]) -> Any:
    if rest:
        return _usage_error(
            "reset",
            "reset is mixed-only (no --soft/--hard) — "
            "going back to a commit is: ws-git checkout <ref>.",
        )
    git.discard()
    return None


def _sessions(ws: Any) -> list[str]:
    """Sessions on this store, or just this one when no store opened it.

    The permission question — which of them an agent may SEE — belongs
    to the embedder's registry and is not answered here; today every
    session on the store is listed.
    """
    store = getattr(ws, "_store", None)
    if store is None:
        return [ws.session]
    return list(store.sessions())


def _is_session(ws: Any, name: str) -> bool:
    """Whether a word an agent typed names another session.

    Asked of the store where one opened this workspace, and of the
    substrate otherwise: a workspace built straight from a provider
    still has neighbours on the same store, and a verb that could not
    see them there would behave differently for no reason the agent
    can observe.
    """
    if name == ws.session:
        return False
    store = getattr(ws, "_store", None)
    if store is not None:
        return name in set(store.sessions())
    try:
        ws._provider.branch_head(name)
    except Exception:  # noqa: BLE001 - not a branch is the answer
        return False
    return True


def _store_tag_ref(ws: Any, word: str) -> Any:
    """The ref a word names as a STORE TAG, or ``None``.

    The second reading of a bare name, after a session: the two
    namespaces may share one, and the session wins, since it is what
    ``ws-git branch`` lists. A word with an ``@`` in it is a
    ``<session>@<commit>`` and is never read as a tag — no store tag
    can be named with one, so nothing is out of reach.

    Only the verbs that READ a ref take one. A store tag names a commit
    and no branch, so there is nothing for a merge to come from, a
    branch verb to delete, or a stash to land on.
    """
    if "@" in word or _is_session(ws, word):
        return None
    return ws._store_tag_ref(word)


def _other_session(ws: Any, name: str) -> Any:
    """A read handle on another session, or on the frozen state a store
    tag names, opened for one verb.

    Opened through the store rather than reached through this
    session's provider: a session is a workspace, and the verbs that
    read one (``log``) want the whole fiction over it, not a branch
    handle. A store tag has no branch at all, and opens as the frozen
    snapshot it names. The caller closes it either way.

    At THIS session's root, because a lineage shares one: opening a
    session at a root it does not use creates that directory and can
    commit the making of it, so a read-only verb would write to the
    session it was only asked to read.
    """
    store = getattr(ws, "_store", None)
    if store is None:
        raise ValueError(
            f"cannot reach {name!r}: this session was not opened from a store"
        )
    if _store_tag_ref(ws, name) is not None:
        return store.tags.at(name, root=ws.root)
    # A bare word was looked for in both namespaces, so the refusal
    # names both; anything else is judged as the session it must be.
    if "@" not in name and not _is_session(ws, name):
        raise ValueError(ws._no_such_ref(name))
    ws._require_session(name, to_open=True)
    return store.open(name, root=ws.root)


def _checkout(git: AgentGit, ws: Any, ctx: Any, rest: list[str]) -> Any:
    if "--" in rest:
        cut = rest.index("--")
        head, paths = rest[:cut], rest[cut + 1 :]
        if len(head) > 1 or any(a.startswith("-") for a in head):
            return _usage_error("checkout", "checkout takes one ref before --.")
        if not paths:
            return _usage_error("checkout", "checkout -- needs at least one path.")
        want = head[0] if head else "HEAD"
        if want == "HEAD" and git.head is None and git.base is not None:
            # Before a fork's first commit there is no HEAD to restore
            # from, but there is the tree it started from: putting a
            # path back means putting back what it inherited.
            ref = git.base
        else:
            ref = _take_ref(git, want)
        # Ordinary writes into the tree, which a conflicted merge is
        # still composing: the guard the tree-moving verbs take.
        ws._require_unmerged(git, "checkout -- <paths>")
        # The agent typed checkout, so a frozen session refuses it by
        # that name.
        ws._check_writable("checkout")
        ws.take(ref, [_abspath(ctx, a) for a in paths])
        n = len(paths)
        plural = "" if n == 1 else "s"
        ctx.stdout.write(f"Updated {n} path{plural} from {ref}\n")
        return None
    if len(rest) != 1 or rest[0].startswith("-"):
        return _usage_error(
            "checkout", "checkout takes one ref (a commit from ws-git log)."
        )
    commit = git.resolve(rest[0])
    ws._require_unmerged(git, "checkout")
    removed: list[str] = []
    git.checkout(commit, removed=removed)
    st = git.status()
    ctx.stdout.write(f"[{st.branch}] restored to {commit[:7]}\n")
    for path in removed:
        ctx.stdout.write(
            f"Removed ignored {_show(ws, path)}: a tracked file needed its place\n"
        )
    return None


def _take_ref(git: AgentGit, ref: str) -> str:
    """A ref an agent typed, for the take form.

    ``HEAD``, a bare hash and a tag of this session's are this
    session's and go through the agent's own resolution, so a framework
    commit is refused by name the way the whole-tree form refuses it. A
    tag wins over a session of the same name: it is the spelling this
    session chose for a state of its own. Everything else — a session
    name, a ``session@commit`` — is passed on for the workspace to
    resolve, because a take may reach anywhere.
    """
    if ref == "HEAD" or HASH_RE.fullmatch(ref) or ref in git.tags():
        return git.resolve(ref)
    return ref


def _store_tag_lines(ws: Any) -> list[str]:
    """One ``name -> commit`` line per store tag, newest first, with the
    title the host recorded, if any.

    A title is the host's or another agent's words, so it is quoted as
    JSON: one line, and plainly not part of the name. A tag nobody
    dated sorts last, and tags made at the same moment sort by name,
    the later name first.
    """
    store = getattr(ws, "_store", None)
    if store is None:
        return []
    titles = store._store_tag_titles()
    tags = sorted(store.tags.list_info().values(), key=lambda t: t.name, reverse=True)
    tags.sort(key=lambda t: -1.0 if t.time is None else t.time, reverse=True)
    lines = []
    for found in tags:
        own = (found.info or {}).get("title")
        title = own if isinstance(own, str) and own else titles.get(found.name)
        quoted = f" {json.dumps(title, ensure_ascii=False)}" if title else ""
        lines.append(f"{found.name} -> {found.id[:7]}{quoted}")
    return lines


def _tag(ws: Any, git: AgentGit, ctx: Any, rest: list[str]) -> Any:
    if not rest:
        tags = git.tags()
        lines = [f"{name} -> {commit[:7]}" for name, commit in sorted(tags.items())]
        ctx.stdout.write("\n".join(lines or ["(none)"]) + "\n")
        return None
    if rest == ["--store"]:
        ctx.stdout.write("\n".join(_store_tag_lines(ws) or ["(none)"]) + "\n")
        return None
    if rest[0] == "-d":
        if len(rest) != 2 or rest[1].startswith("-"):
            return _usage_error("tag", "tag -d takes one name.")
        commit = git.delete_tag(rest[1])
        ctx.stdout.write(f"Deleted tag {rest[1]!r} (was {commit[:7]})\n")
        return None
    force = rest[0] == "-f"
    args = rest[1:] if force else rest
    if not 1 <= len(args) <= 2 or any(a.startswith("-") for a in args):
        return _usage_error(
            "tag",
            "tag takes a name and optionally a commit (try: -f to move a "
            "name that is taken, -d to drop one).",
        )
    name = args[0]
    if name == ws.session or _is_session(ws, name):
        # A tag of yours is read before a session, so one named after a
        # session would answer for it in every verb that takes a ref. It
        # is also what an agent types to LIST that session's tags.
        raise ValueError(
            f"{name!r} is a session, so a tag can't take its name: ws-git log "
            f"{name} lists that session's commits and tags."
        )
    commit = git.tag(name, args[1] if len(args) > 1 else None, force=force)
    # git says nothing here. A tag is one session's own, so the spelling
    # that works from another session is worth a line: it is the one to
    # put in a note.
    ctx.stdout.write(
        f"{name} -> {commit[:7]} (from another session: {ws.session}@{name})\n"
    )
    return None


#: How a stash is spelled back at the verb, git's own numbering: 0 is
#: the newest. The branch it names is ``<session>.stash-<n>`` with a
#: number of its own, which only ever goes up, so the two are not the
#: same number and the branch is never renamed under a stash.
_STASH_REF_RE = re.compile(r"stash@\{(\d+)\}")

#: Branch name → the stash it may be: this session's, numbered.
_STASH_BRANCH_RE = re.compile(r"\.stash-(\d+)$")


def _stash_store(ws: Any) -> Any:
    """The store a stash needs, or the refusal that says why not.

    A stash is a branch and dropping one deletes a branch, both of
    which are the store's to do. A workspace built straight from a
    provider has no store to ask.
    """
    store = getattr(ws, "_store", None)
    if store is None:
        raise ValueError(
            "stash needs a store: this session was not opened from one, so "
            "there is nowhere to put a branch aside. Commit what you have "
            "instead (ws-git commit -m ...)."
        )
    return store


def _stash_names(ws: Any) -> list[tuple[int, str]]:
    """``(number, branch)`` for every branch NAMED like a stash of this
    session, newest number first — whether or not it is really one.

    Numbering reads names, because a number already used must not be
    handed out again even to a branch whose record went missing.
    """
    prefix = f"{ws.session}."
    out: list[tuple[int, str]] = []
    for name in _sessions(ws):
        if not name.startswith(prefix):
            continue
        found = _STASH_BRANCH_RE.search(name[len(prefix) - 1 :])
        if found is not None and name[: -len(found.group(0))] == ws.session:
            out.append((int(found.group(1)), name))
    return sorted(out, reverse=True)


def _stashes(ws: Any) -> list[tuple[str, str]]:
    """``(branch, message)`` for this session's stashes, newest first.

    A branch counts only where its own blob says it is a stash of this
    session: a name is a spelling, and a session somebody named like a
    stash is still a session.
    """
    from .agentgit import stash_at

    out: list[tuple[str, str]] = []
    for _, name in _stash_names(ws):
        try:
            record = stash_at(ws._provider, name)
        except Exception:  # noqa: BLE001 - unreadable is not a stash
            continue
        if record is not None and record["of"] == ws.session:
            out.append((name, record["message"]))
    return out


def _stash_pick(ws: Any, word: str | None) -> tuple[int, str, str]:
    """``stash@{n}`` (or nothing, meaning the newest) → what it names."""
    index = 0
    if word is not None:
        found = _STASH_REF_RE.fullmatch(word)
        if found is None:
            raise ValueError(
                f"{word!r} is not a stash: one is spelled stash@{{N}} "
                "(ws-git stash list lists them)."
            )
        index = int(found.group(1))
    stashes = _stashes(ws)
    if index < len(stashes):
        branch, message = stashes[index]
        return index, branch, message
    if not stashes:
        raise ValueError(f"no stash@{{{index}}}: this session has no stashes")
    raise ValueError(
        f"no stash@{{{index}}}: this session has {len(stashes)} "
        "(ws-git stash list lists them)"
    )


def _stash(git: AgentGit, ws: Any, ctx: Any, rest: list[str]) -> Any:
    if not rest or rest[0].startswith("-"):
        sub, args = "push", list(rest)
    else:
        sub, args = rest[0], rest[1:]
    if sub not in ("push", "list", "pop", "drop", "show"):
        return _usage_error(
            "stash", f"stash takes no {sub!r} (push, list, pop, drop, show)."
        )
    _stash_store(ws)
    # Refuse before creating a stash branch or touching an existing one.
    if sub in ("push", "pop"):
        require_outer(ws, f"ws-git stash {sub}")
    if sub == "push":
        return _stash_push(git, ws, ctx, args)
    if len(args) > 1 or any(a.startswith("-") for a in args):
        return _usage_error("stash", f"stash {sub} takes one stash at most.")
    if sub == "list":
        if args:
            return _usage_error("stash", "stash list takes no arguments.")
        lines = [
            f"stash@{{{i}}}: {message}" for i, (_, message) in enumerate(_stashes(ws))
        ]
        ctx.stdout.write("\n".join(lines or ["(none)"]) + "\n")
        return None
    word = args[0] if args else None
    if sub == "pop":
        return _stash_pop(git, ws, ctx, word)
    if sub == "drop":
        return _stash_drop(ws, ctx, word)
    return _stash_show(git, ws, ctx, word)


def _stash_push(git: AgentGit, ws: Any, ctx: Any, args: list[str]) -> Any:
    """Put the work in progress on a branch of its own and restore the
    tree to the agent's head.

    A fork and a checkout, in that order, and nothing new underneath.
    The branch is forked AT the head rather than at the current state,
    and the modified files are written onto it, so what the stash holds
    is the CHANGE: popping it is then an ordinary three-way against the
    same head, which is what makes the work come back to a session that
    has since been restored to that head.
    """
    from termish import CommandResult

    from .agentgit import write_stash

    args = list(args)
    message: str | None = None
    while args:
        flag = args.pop(0)
        if flag in ("-m", "--message") and args:
            message = args.pop(0)
        else:
            return _usage_error("stash", "stash push takes a message only (-m MSG).")

    # A stash MOVES the tree rather than landing a change in it, which
    # is exactly what an outstanding merge cannot survive: the branch
    # would carry the markers away while the checkout restored the
    # merge commit and cleared the record of which paths were marked,
    # leaving a clean status over a tree full of them.
    ws._require_unmerged(git, "stash")
    head = git.head
    if head is None:
        # git's own answer: there is no state to go back to, so there
        # is nothing a stash could put aside.
        return CommandResult(
            exit_code=1, stderr="You do not have the initial commit yet"
        )
    st = git.status()
    modified = sorted(set(st.staged) | set(st.unstaged))
    if not modified:
        return CommandResult(exit_code=1, stderr="No local changes to save")
    if message is None:
        entry = git.entry(head)
        message = (entry.info.get("message") if entry else None) or head[:7]

    taken = (max(n for n, _ in _stash_names(ws)) + 1) if _stash_names(ws) else 0
    branch = f"{ws.session}.stash-{taken}"
    live = read_files(git.working_files(), modified)
    files = {path: live.get(path) for path in modified}
    child = ws.fork(branch, at=head, inherit="fresh")
    try:
        write_stash(child._provider, of=ws.session, message=message, files=files)
    finally:
        # The branch is what the verb makes; the handle it came back on
        # is this call's and holds an executor of its own.
        child.close()
    git.checkout(head)
    ctx.stdout.write(
        f"Saved working directory and index state stash@{{0}}: {message}\n"
    )
    return None


def _stash_pop(git: AgentGit, ws: Any, ctx: Any, word: str | None) -> Any:
    """Merge one stash back, and delete its branch when it lands clean.

    A conflict keeps the branch: the markers are in the commit and the
    stash is still there to read, so nothing is lost by an agent that
    resolves them wrongly. So does a pop that brings nothing, because
    the stash was popped before.

    Refused while a merge is outstanding, because a pop IS a merge: a
    clean one would clear the merge context that is already there and a
    conflicting one would replace it, and either way the markers the
    first merge left would stop being anything status or merge --abort
    can see.
    """
    ws._require_unmerged(git, "stash pop")
    from termish import CommandResult

    index, branch, _ = _stash_pick(ws, word)
    kept = (
        f"The stash is kept as stash@{{{index}}}: drop it "
        "(ws-git stash drop) once you are done with it."
    )
    result, landed = _land_merge(git, ws, ctx, branch, note=f" {kept}")
    if result is not None:
        return result
    if not landed:
        # Popped before, so this pop brought nothing: dropping the stash
        # now could drop the only copy of what an abort took back out.
        return CommandResult(exit_code=1, stderr=kept)
    _stash_store(ws).delete(branch)
    ctx.stdout.write(f"Dropped stash@{{{index}}} ({branch})\n")
    return None


def _stash_drop(ws: Any, ctx: Any, word: str | None) -> Any:
    index, branch, _ = _stash_pick(ws, word)
    _stash_store(ws).delete(branch)
    ctx.stdout.write(f"Dropped stash@{{{index}}} ({branch})\n")
    return None


def _stash_show(git: AgentGit, ws: Any, ctx: Any, word: str | None) -> Any:
    """What one stash holds, as a diff against the agent's head."""
    _, branch, _ = _stash_pick(ws, word)
    provider = ws._provider
    stashed = provider.branch_head(branch)
    new = provider.files_at(stashed)
    old = git.head_files()
    head = git.head
    changed = sorted(provider.diff(head, stashed).paths if head else new)
    body = _render_diff(ws, changed, old, new)
    if body:
        ctx.stdout.write("\n".join(body) + "\n")
    return None


def _branch(ws: Any, ctx: Any, rest: list[str]) -> Any:
    if not rest:
        mine = ws.session
        lines = [
            f"{'*' if name == mine else ' '} {name}" for name in sorted(_sessions(ws))
        ]
        if lines:
            ctx.stdout.write("\n".join(lines) + "\n")
        return None
    name, at, fresh, paths = rest[0], None, False, None
    if name.startswith("-"):
        return _usage_error("branch", "branch takes a name first.")
    args = rest[1:]
    while args:
        flag = args.pop(0)
        if flag == "--at" and args:
            at = args.pop(0)
        elif flag == "--fresh":
            fresh = True
        elif flag == "--paths":
            # The leading run of non-flag words, so a flag after them
            # is still a flag: "--paths a b --fresh" is two paths and
            # a fresh conversation, not three paths.
            paths = []
            while args and not args[0].startswith("-"):
                paths.append(args.pop(0))
            if not paths:
                return _usage_error("branch", "--paths needs at least one path.")
        else:
            return _usage_error(
                "branch",
                f"branch takes no {flag!r} (try: --at <ref>, --fresh, --paths <paths>).",
            )
    child = ws.fork(
        name,
        at=at,
        inherit="fresh" if fresh else "full",
        paths=[_abspath(ctx, a) for a in paths] if paths else None,
    )
    # The branch is what the verb makes; the handle it came back on is
    # this call's and holds an executor of its own.
    child.close()
    return None  # silent, like git branch


def _settle(ws: Any) -> None:
    """Commit what this terminal call has written so far, before a verb
    that lands a commit of its own.

    A merge, a revert and a cherry-pick refuse a store buffer holding
    writes no commit took, and tell the host to commit them. An agent
    cannot, and the writes are usually nothing it would
    call work: ``cd /workspace && ws-git merge x`` was refused for the
    ``cd``, because the call's own writes are committed only when the
    call ends. Committing them here is the framework's durability
    commit, the one autocommit makes at the end of the call, made
    earlier — invisible to the agent, whose own rule (nothing modified
    since its last commit) the verbs still apply.
    """
    if ws.uncommitted and not ws.frozen:
        ws.commit(info={"tool": "terminal"})


def _merge(git: AgentGit, ws: Any, ctx: Any, rest: list[str]) -> Any:
    if rest == ["--abort"]:
        source, commit = git.abort_merge()
        ctx.stdout.write(
            f"[{git.branch}] aborted merge of {source}, restored to {commit[:7]}\n"
        )
        return None
    if len(rest) != 1 or rest[0].startswith("-"):
        return _usage_error(
            "merge",
            "merge takes one session name (ws-git branch lists them), or --abort.",
        )
    return _land_merge(git, ws, ctx, rest[0])[0]


def _land_merge(
    git: AgentGit, ws: Any, ctx: Any, source: str, note: str = ""
) -> tuple[Any, bool]:
    """Merge ``source`` and render what that did: the result (``None``
    when nothing conflicted), and whether a merge landed at all.

    One shape for every merge, whoever asked for it: the verb the agent
    typed and the pop that merges a stash back are the same operation,
    and a stash that conflicted would be unreadable spelled any other
    way. ``note`` is what the caller has to add about the state it
    keeps on its own side.
    """
    _settle(ws)
    # Read before the merge moves them: what it left out is judged from
    # where it started.
    ours, tip = git.head, ws._provider.head
    out = ws.index.merge(source)
    landed = out.merged and out.commit != tip
    result = _merged(git, ws, ctx, out, source, note, landed)
    if out.merged:
        undone = git.undone(source, ours=ours, tip=tip)
        if undone:
            ctx.stdout.write(_undone_note(ws, source, undone) + "\n")
    return result, landed


def _undone_note(ws: Any, source: str, paths: Iterable[str]) -> str:
    """The files a merge of ``source`` leaves out, and how to get them."""
    shown = ", ".join(_show(ws, p) for p in paths)
    return (
        f"# merged before, then undone here: {shown} "
        f"(`ws-git checkout {source} -- <paths>` takes its copies)"
    )


def _merged(
    git: AgentGit, ws: Any, ctx: Any, out: Any, source: str, note: str, landed: bool
) -> Any:
    """Render one merge's outcome. ``None`` means no conflict."""
    from termish import CommandResult

    if out.merged and not landed:
        ctx.stdout.write("Already up to date.\n")
        return None
    if not out.merged:
        lines = [f"CONFLICT: {_show(ws, path)}" for path in out.conflicts]
        lines.append(
            f"Merge of {source} refused: contested state no rule resolves. "
            "Nothing changed."
        )
        return CommandResult(exit_code=1, stderr="\n".join(lines))
    for path in out.auto_merged:
        ctx.stdout.write(f"Auto-merging {_show(ws, path)}\n")
    for path in out.conflicts:
        ctx.stdout.write(f"CONFLICT (content): Merge conflict in {_show(ws, path)}\n")
    n = len(out.auto_merged) + len(out.conflicts)
    ctx.stdout.write(
        f"[{git.branch} {out.commit[:7]}] merge {source} "
        f"({n} file{'' if n == 1 else 's'})\n"
    )
    if out.conflicts:
        # git leaves conflicts uncommitted; here the merge always
        # lands, markers and all, so the news is what to do next.
        return CommandResult(
            exit_code=1,
            stderr=(
                "Merge landed with conflict markers in "
                f"{len(out.conflicts)} file(s): fix them and commit "
                f"(ws-git status shows them as UU).{note}"
            ),
        )
    return None


def _revert(git: AgentGit, ws: Any, ctx: Any, rest: list[str]) -> Any:
    if len(rest) != 1 or rest[0].startswith("-"):
        return _usage_error(
            "revert", "revert takes one commit (a commit from ws-git log)."
        )
    commit = git.resolve(rest[0])
    _settle(ws)
    return _applied(
        git, ws, ctx, ws._revert(commit), verb="revert", what=commit[:7], noun="Revert"
    )


def _cherry_pick(git: AgentGit, ws: Any, ctx: Any, rest: list[str]) -> Any:
    if len(rest) != 1 or rest[0].startswith("-") or "@" not in rest[0]:
        named = rest[0] if rest and not rest[0].startswith("-") else "<session>"
        return _usage_error(
            "cherry-pick",
            "cherry-pick takes one commit of another session, spelled "
            f"<session>@<commit> (ws-git log {named} lists them).",
        )
    ref = _short_ref(_whole_ref(ws, rest[0]))
    _settle(ws)
    return _applied(
        git,
        ws,
        ctx,
        ws._cherry_pick(rest[0]),
        verb="cherry-pick",
        what=ref,
        noun="Cherry-pick",
    )


def _applied(
    git: AgentGit, ws: Any, ctx: Any, out: Any, *, verb: str, what: str, noun: str
) -> Any:
    """Render what applying one commit's change did, in merge's shapes.

    A revert and a cherry-pick are the same operation with the two
    commits swapped, and both are a three-way against this tree, so
    what they print is what a merge prints: the files taken without
    judgment, the ones left marked, and one line naming the commit
    that landed. A change that is already here changes nothing and
    says so.
    """
    from termish import CommandResult

    if not out.merged and not out.conflicts:
        return CommandResult(
            exit_code=1,
            stderr=(
                f"nothing to {verb}: {what} changes nothing this tree does "
                "not already hold. Nothing changed."
            ),
        )
    if not out.merged:
        lines = [f"CONFLICT: {_show(ws, path)}" for path in out.conflicts]
        lines.append(
            f"{noun} of {what} refused: contested state no rule resolves. "
            "Nothing changed."
        )
        return CommandResult(exit_code=1, stderr="\n".join(lines))
    for path in out.auto_merged:
        ctx.stdout.write(f"Auto-merging {_show(ws, path)}\n")
    for path in out.conflicts:
        ctx.stdout.write(f"CONFLICT (content): Merge conflict in {_show(ws, path)}\n")
    n = len(out.auto_merged) + len(out.conflicts)
    ctx.stdout.write(
        f"[{git.branch} {out.commit[:7]}] {verb} {what} "
        f"({n} file{'' if n == 1 else 's'})\n"
    )
    if out.conflicts:
        # The change lands, markers and all, so the news is what to do
        # next — there is no state to continue or abort from.
        return CommandResult(
            exit_code=1,
            stderr=(
                f"{noun} landed with conflict markers in "
                f"{len(out.conflicts)} file(s): fix them and commit "
                "(ws-git status shows them as UU)."
            ),
        )
    return None


def _worktree(ws: Any, ctx: Any, rest: list[str]) -> Any:
    if not rest:
        ctx.stdout.write(_WORKTREE_FORMS + "\n")
        return None
    sub, args = rest[0], rest[1:]
    if sub == "add":
        return _worktree_add(ws, ctx, args)
    if sub == "list":
        if args:
            return _usage_error("worktree", "worktree list takes no arguments.")
        ctx.stdout.write("\n".join(_worktree_lines(ws) or ["(none)"]) + "\n")
        return None
    if sub == "remove":
        return _worktree_remove(ws, ctx, args)
    return _usage_error("worktree", f"worktree takes no {sub!r} (add, list, remove).")


def _worktree_lines(ws: Any) -> list[str]:
    """One line per worktree: where it is, what it holds, and that it
    cannot be written to."""
    return [
        f"worktree {_show(ws, at)}: {_short_ref(held.ref)} "
        f"({_worktree_holds(held.trace, held.new)})"
        for at, held in sorted(ws._attached.items())
    ]


def _worktree_holds(runs: int | None, new: int | None = None) -> str:
    """What a worktree line says it holds besides the files: the trace,
    when one was added, and how many of its runs are new."""
    if runs is None:
        return "read-only"
    held = f"read-only; trace: {runs} run{'' if runs == 1 else 's'}"
    return held if new is None else f"{held}, {new} new"


def _worktree_add(ws: Any, ctx: Any, rest: list[str]) -> Any:
    from termish import CommandResult

    trace = False
    since: str | None = None
    words: list[str] = []
    args = iter(rest)
    for arg in args:
        if arg == "--trace":
            trace = True
        elif arg == "--since":
            since = next(args, None)
            if since is None or since.startswith("-"):
                return _usage_error(
                    "worktree",
                    "--since takes a ref: the state whose runs you have read.",
                )
        else:
            words.append(arg)
    if since is not None and not trace:
        return _usage_error(
            "worktree", "--since marks the new runs of a trace: add --trace with it."
        )
    rest = words
    if len(rest) != 2 or any(a.startswith("-") for a in rest):
        return _usage_error(
            "worktree",
            "worktree add takes a directory and a session (ws-git branch "
            "lists them) or a store tag, and --trace for the conversation.",
        )
    where, ref = rest
    point = _abspath(ctx, where)
    session = ref.rpartition("@")[0] or ref
    if session == ws.session:
        return CommandResult(
            exit_code=1,
            stderr=(
                f"cannot add a worktree of {session!r}: a worktree reads "
                "another session, and this one is already your own tree."
            ),
        )
    # What is being read before anything about the directory: a name
    # nothing holds is the answer, not what it does not hold. A worktree
    # reads, so a branch is enough — and a store tag needs none, which
    # is what lets a tagged state be mounted after its session is gone.
    wanted = ws._snapshot_ref(ref)
    held_here = ws.files.attachments()
    if point in held_here:
        # Adding over a live worktree cannot refresh it: what is pinned
        # stays pinned, and the directory a worktree fills reads as a
        # directory with something in it. Naming the two steps beats
        # the not-empty reason, which sends a reader looking for files
        # to delete out of a tree it does not own.
        return CommandResult(
            exit_code=1,
            stderr=(
                f"there is already a worktree at {where!r}: it is pinned "
                "at a commit, so seeing newer work means taking it down "
                f"and putting it up again (ws-git worktree remove {where})."
            ),
        )
    for held in sorted(held_here):
        if point.startswith(held + "/"):
            return CommandResult(
                exit_code=1,
                stderr=(
                    f"cannot add a worktree at {where!r}: that is inside "
                    f"the worktree {_show(ws, held)}."
                ),
            )
    fs = ws.files.fs
    if fs.exists(point):
        # A worktree is a mount: what it lands on is hidden rather than
        # merged, so anything already there would silently disappear.
        reason = None
        if not fs.isdir(point):
            reason = "a file is already there"
        elif fs.list(point):
            reason = "that directory is not empty (a worktree needs a new or empty one)"
        if reason is not None:
            return CommandResult(
                exit_code=1,
                stderr=f"cannot add a worktree at {where!r}: {reason}.",
            )
    landed = ws.files.attach(wanted, point, trace=trace, since=since)
    held = ws._attached[point]
    ctx.stdout.write(
        f"worktree {_show(ws, point)}: {_short_ref(landed)} "
        f"({_worktree_holds(held.trace, held.new)})\n"
    )
    if trace and _tree_has_trace(ws._attached[point].snapshot):
        ctx.stdout.write(
            "note: the tree's own .trace is hidden; the conversation is there instead\n"
        )
    return None


def _tree_has_trace(snapshot: Any) -> bool:
    """Whether a tree holds a ``.trace`` of its own, which the trace
    mounted over it hides."""
    return snapshot._provider.fs.exists(posixpath.join(snapshot.root, ".trace"))


def _whole_ref(ws: Any, ref: str) -> str:
    """A ``session@x`` an agent typed, with ``x`` spelled as a commit.

    What the verb PRINTS has to be a state, not the spelling that
    reached it: a tag is one session's private name for a commit, so a
    line naming ``peer@good`` says nothing about which commit landed
    and nothing another session can look up. Anything the funnel
    cannot resolve comes back as it came, for the verb itself to
    refuse in its own words.
    """
    from .store import Ref

    parsed = Ref.parse(ref)
    return str(Ref(parsed.session, ws._ref_commit(parsed.session, parsed.commit)))


def _short_ref(ref: str) -> str:
    """Ref → display shape: the session and seven characters of the
    commit, as every other ws-git verb prints one."""
    from .store import Ref

    parsed = Ref.parse(ref)
    return f"{parsed.session}@{parsed.commit[:7]}"


def _worktree_remove(ws: Any, ctx: Any, rest: list[str]) -> Any:
    if len(rest) != 1 or rest[0].startswith("-"):
        return _usage_error("worktree", "worktree remove takes one directory.")
    where = rest[0]
    point = _abspath(ctx, where)
    held = sorted(ws.files.attachments())
    if point not in held:
        known = ", ".join(_show(ws, p) for p in held)
        return _usage_error(
            "worktree",
            f"no worktree at {where!r} "
            f"({'worktrees here: ' + known if held else 'no worktrees here'}).",
        )
    ws.files.detach(point)
    return None  # silent, like git worktree remove


def _seed_paths(ws: Any) -> list[str]:
    """The paths this session was GIVEN to see, rendered the way every
    other path this verb prints is: relative to the root, a directory
    with its slash. Empty for a session that sees the whole tree.

    The seed, not the view as it stands: a file the session created
    joined its view because it made it, while what it was narrowed to
    is what it was given at the fork.
    """
    from .views import VIEW_KEY, parse_seed

    return [
        _show(ws, path) + ("/" if _is_dir(ws, path) else "")
        for path in parse_seed(ws._provider.kv.get(VIEW_KEY))
    ]


def _sparse_checkout(ws: Any, ctx: Any, rest: list[str]) -> Any:
    if rest and rest[0] != "list":
        return _usage_error(
            "sparse-checkout",
            f"sparse-checkout takes no {rest[0]!r} (list is all there is): "
            "a view is given when the session is forked (ws-git branch "
            "<name> --paths <paths>) and cannot be changed here.",
        )
    if len(rest) > 1:
        return _usage_error(
            "sparse-checkout", "sparse-checkout list takes no arguments."
        )
    ctx.stdout.write("\n".join(_seed_paths(ws) or ["(full)"]) + "\n")
    return None


def _show_verb(git: AgentGit, ws: Any, ctx: Any, rest: list[str]) -> Any:
    if len(rest) != 1 or rest[0].startswith("-"):
        return _usage_error(
            "show",
            "show takes one ref (a commit from ws-git log), or <ref>:<path> "
            "for one file at that state.",
        )
    word = rest[0]
    # The colon is the path's: no ref spelling holds one (a store tag
    # may not, and neither may a session id), so the first one splits.
    if ":" in word:
        ref, _, path = word.partition(":")
        return _show_path(git, ws, ctx, ref, path)
    if "@" in word:
        return _show_elsewhere(git, ws, ctx, word)
    # This session's own spellings first, as the take form reads them:
    # HEAD, a hash and a bookmark of this session's are states of its
    # own, and a store tag that shared one of those names would take a
    # verb about your history somewhere else entirely.
    if word != "HEAD" and not HASH_RE.fullmatch(word) and word not in git.tags():
        if word == ws.session:
            # This session's own name, which ws-git branch lists: a
            # session before a store tag, as for any other name.
            raise ValueError(
                f"{word!r} is this session, not a commit: ws-git show HEAD "
                "shows your last commit, and ws-git log lists the others."
            )
        if _is_session(ws, word):
            # A session is a branch, and show names one commit: say
            # where its commits are listed and how to name one.
            raise ValueError(
                f"{word!r} is a session, not a commit: ws-git log {word} lists "
                f"its commits, and ws-git show {word}@<commit> shows one."
            )
        tagged = _store_tag_ref(ws, word)
        if tagged is not None:
            return _show_tagged(ws, ctx, word, tagged.commit)
    return _show_commit(git, ws, ctx, git.resolve(word), word)


def _show_elsewhere(git: AgentGit, ws: Any, ctx: Any, word: str) -> Any:
    """``show <session>@<commit>``: one commit of another session, read
    the way ``log <session>`` reads that session's commits.

    The commit half is that session's to resolve — a short id against
    its history, a bookmark in its own blob — and what shows is the
    change measured against its parent in THAT session's graph, as
    ``show`` measures one of yours. The spelling ``worktree add``
    prints for a store tag (``@store/tag/<name>@<commit>``) shows the
    tagged state, as the bare tag does.
    """
    from .store import Ref

    parsed = Ref.parse(word)
    if parsed.tag is not None:
        return _show_tagged(ws, ctx, parsed.tag, _tag_commit(ws, parsed))
    if parsed.session == ws.session:
        return _show_commit(git, ws, ctx, git.resolve(parsed.commit), word)
    # The one funnel first, so a word that names nothing there is
    # refused naming the session it was looked for on.
    whole = ws._ref_commit(parsed.session, parsed.commit)
    other = _other_session(ws, parsed.session)
    try:
        theirs = AgentGit(other)
        try:
            commit = theirs.resolve(whole)
        except ValueError:
            # Expanded already, so the one refusal left is a commit the
            # framework made for that session: no change of its agent's
            # to show, though a tree to read.
            raise ValueError(
                f"{parsed.commit} is a commit on {parsed.session!r} that its "
                f"agent did not make (ws-git log {parsed.session} lists the "
                f"ones it did); ws-git show {word}:<path> reads a file at it."
            ) from None
        return _show_commit(
            theirs,
            other,
            ctx,
            commit,
            word,
            decoration=f" (session: {parsed.session})",
        )
    finally:
        other.close()


def _tag_commit(ws: Any, parsed: Any) -> str:
    """The commit a store-tag ref names, checked against the tag.

    The ref spells the commit as well as the tag, and a tag never
    moves — so a commit half that is not the tag's (or a prefix of it)
    names a state the tag does not, and is refused rather than read.
    """
    tagged = ws._store_tag_ref(parsed.tag)
    if tagged is None or not tagged.commit.startswith(parsed.commit):
        raise ValueError(
            f"no store tag {parsed.tag!r} at {parsed.commit}: "
            f"ws-git log {parsed.tag} shows the commit it names"
        )
    return tagged.commit


def _ls(git: AgentGit, ws: Any, ctx: Any, verb: str, rest: list[str]) -> Any:
    """List one directory using the same refs and trace view as show."""
    args = [arg for arg in rest if arg not in ("--name-only", "-r")]
    if len(args) not in (1, 2) or any(arg.startswith("-") for arg in args):
        return _usage_error(verb, f"{verb} takes a ref and an optional directory.")
    ref, colon, path = args[0].partition(":")
    if not ref or (colon and len(args) == 2):
        return _usage_error(verb, "Use <ref> [<dir>] or <ref>:<dir>.")
    return _show_path(
        git,
        ws,
        ctx,
        ref,
        args[1] if len(args) == 2 else path,
        listing=True,
        recursive="-r" in rest,
    )


def _tree(ctx: Any, spelled: str, entries: Iterable[str], listing: bool) -> None:
    if not listing:
        ctx.stdout.write(f"tree {spelled}\n\n")
    for name in sorted(entries):
        ctx.stdout.write(name + "\n")


def _show_path(
    git: AgentGit,
    ws: Any,
    ctx: Any,
    ref: str,
    path: str,
    *,
    listing: bool = False,
    recursive: bool = False,
) -> Any:
    """``show <ref>:<path>``: one file at one state, git's ``rev:path``.

    The ref is read as every read verb reads one: ``HEAD``, a commit or
    a bookmark of yours, a session (its last ws-git commit, as ``diff``
    and ``checkout -- <paths>`` read it), ``<session>@<commit>``, or a
    store tag. Any commit a ref names is a state with files in it, so
    this form takes the framework's commits too, which ``show <commit>``
    refuses — there is a tree to read at every one of them, if no
    change of the agent's to show.

    A file prints as it is. A directory lists what is in it, git's
    ``tree`` shape. A binary file says so and how big it is, since its
    bytes would come back as noise; ``checkout <ref> -- <path>`` takes
    it into the tree.
    """
    if not ref:
        return _usage_error(
            "show",
            "show :<path> needs a ref before the colon "
            "(HEAD:<path> for your last commit).",
        )
    read = _ref_for_read(git, ws, ref)
    commit = read.commit
    target = _ref_path(ws, ctx, path)
    inside = _in_trace(ws, target)
    if inside is not None and read.session != ws.session:
        shown = _show_trace(
            ws, ctx, read, inside, f"{ref}:{path}", listing=listing, recursive=recursive
        )
        if shown:
            return None
    view = ws._provider.files_at(commit)
    found = {} if listing else read_files(view, [target])
    spelled = f"{ref}:{path}"
    if target in found:
        data = _decode(found[target])
        text = None
        if data is not None and b"\x00" not in data:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                text = None
        if text is None:
            size = f"{len(data)} bytes" if data is not None else "not bytes"
            ctx.stdout.write(f"binary file {spelled} ({size})\n")
            return None
        ctx.stdout.write(text)
        return None
    prefix = target.rstrip("/") + "/"
    entries: set[str] = set()
    for held in view:
        if listing and held == target:
            raise ValueError(f"{spelled} is a file. Read it with ws-git show.")
        if held.startswith(prefix):
            name = held[len(prefix) :]
            if recursive:
                entries.add(name)
            else:
                head, slash, _ = name.partition("/")
                entries.add(head + slash)
    if not entries and listing and target == ws.root:
        return None
    if not entries:
        hint = ""
        if "@" not in ref and (ref == ws.session or _is_session(ws, ref)):
            # A bare session reads at what its agent last committed,
            # so its newer work in progress is not there to find.
            hint = (
                f" (a session reads at its last ws-git commit; "
                f"ws-git log {ref} --all lists every commit it holds)"
            )
        if inside is not None and read.session == ws.session:
            hint = (
                " (.trace/ reads another session's conversation, or a store "
                "tag's; this session's own is not shown as a trace)"
            )
        raise ValueError(f"path {path!r} does not exist in {ref!r}{hint}")
    _tree(ctx, spelled, entries, listing)
    return None


def _commit_for_read(git: AgentGit, ws: Any, ref: str) -> str:
    """The commit one ref names, for a verb that only reads a tree."""
    return _ref_for_read(git, ws, ref).commit


def _ref_for_read(git: AgentGit, ws: Any, ref: str) -> Any:
    """The state one ref names, for a verb that only reads: its commit,
    and the session (or store tag) it is read on."""
    from .store import Ref

    if ref == "HEAD":
        return Ref(ws.session, git.resolve("HEAD"))
    if "@" in ref:
        parsed = Ref.parse(ref)
        if parsed.tag is not None:
            return Ref.at_tag(parsed.tag, _tag_commit(ws, parsed))
        return Ref(parsed.session, ws._ref_commit(parsed.session, parsed.commit))
    # Your own spellings before anyone else's, as the other read verbs
    # take them: a hash or a bookmark of this session's.
    if HASH_RE.fullmatch(ref) or ref in git.tags():
        return Ref(ws.session, ws._ref_commit(ws.session, ref))
    # This session's own name too, which _is_session leaves out: a
    # session is read before a store tag of the same name, and this one
    # is read the way another session would read it.
    if ref == ws.session or _is_session(ws, ref):
        return Ref(ref, git.source_commit(ref))
    tagged = _store_tag_ref(ws, ref)
    if tagged is not None:
        return tagged
    raise ValueError(ws._no_such_ref(ref))


def _in_trace(ws: Any, target: str) -> str | None:
    """A workspace path's place under the root's ``.trace``: ``""`` for
    ``.trace`` itself, the rest of the path below it, or ``None`` for a
    path outside it."""
    trace = posixpath.join(ws.root, ".trace")
    if target == trace:
        return ""
    if target.startswith(trace + "/"):
        return target[len(trace) + 1 :]
    return None


def _show_trace(
    ws: Any,
    ctx: Any,
    read: Any,
    inside: str,
    spelled: str,
    *,
    listing: bool = False,
    recursive: bool = False,
) -> bool:
    """``show <ref>:.trace/<path>``: one file of another session's trace,
    rendered as ``worktree add --trace`` mounts it, with nothing
    mounted. False where the state holds no conversation, so the path
    reads as the tree's own; a harness the store cannot read is refused
    as ``worktree add --trace`` refuses it."""
    from . import conversation
    from .views import TraceFS

    snapshot = ws._store.resolve(read, root=ws.root)
    try:
        if conversation.read_index(snapshot._provider.kv) is None:
            return False
        load, _, _ = ws._trace_of(read, snapshot, names_only=listing)
        trace = TraceFS(load)
        if trace.isfile(inside):
            if listing:
                raise ValueError(f"{spelled} is a file. Read it with ws-git show.")
            ctx.stdout.write(trace.read(inside).decode("utf-8"))
            return True
        if not trace.isdir(inside):
            raise ValueError(
                f"path {spelled.partition(':')[2]!r} does not exist in the "
                f"trace of {spelled.partition(':')[0]!r} "
                f"({spelled.partition(':')[0]}:.trace/index.md lists its runs)"
            )

        def names() -> Iterable[str]:
            for name in trace.list(inside or "/", recursive=recursive):
                if trace.isfile(posixpath.join(inside, name)):
                    yield name
                elif not recursive:
                    yield name + "/"

        _tree(ctx, spelled, names(), listing)
        return True
    finally:
        snapshot.close()


def _ref_path(ws: Any, ctx: Any, path: str) -> str:
    """The path half of ``<ref>:<path>`` → a workspace-absolute path.

    Relative to the workspace root, as git reads ``rev:path`` against
    the top of the tree — the ref may be another session's, so the
    caller's working directory says nothing about it. ``./`` and
    ``../`` opt into the working directory, as in git. A leading ``/``
    is the root's too (``Ref``'s own ``:/path`` spelling), unless the
    path already names the root, which is how every verb prints a
    path outside it.
    """
    if path in (".", "..") or path.startswith(("./", "../")):
        return _abspath(ctx, path)
    root = ws.root.rstrip("/")
    if root and (path == root or path.startswith(root + "/")):
        return posixpath.normpath(path)
    rel = path.strip("/")
    if not rel:
        return root or "/"
    return posixpath.normpath(f"{root}/{rel}")


def _show_commit(
    git: AgentGit,
    ws: Any,
    ctx: Any,
    commit: str,
    spelled: str,
    *,
    decoration: str = "",
) -> Any:
    """One commit of the agent's graph: its message and its change."""
    from termish import CommandResult

    entry = git.entry(commit)
    if entry is None:
        return CommandResult(exit_code=1, stderr=f"no commit {spelled!r} here")
    # Measured from the state it was composed on, as revert and
    # cherry-pick measure it: a fork's first commit has no parent in the
    # agent's graph, and its change is from the fork's base.
    parent = ws._change_base(entry)
    files = entry.info.get("files")
    lines = [f"commit {entry.id}{decoration}"]
    message = entry.info.get("message")
    if message:
        lines.append("")
        lines.append(f"    {message}")
    lines.append("")
    ctx.stdout.write("\n".join(lines) + "\n")
    try:
        new = git.files_at(commit)
        old = git.files_at(parent) if parent else {}
    except CommitExpiredError:
        return _show_expired(ctx, entry, parent)
    want = set(files) if isinstance(files, list) else (set(new) | set(old))
    body = _render_diff(ws, sorted(want), old, new)
    if body:
        ctx.stdout.write("\n".join(body) + "\n")
    return None


def _show_expired(ctx: Any, entry: Any, before: str | None) -> None:
    """The rest of ``show`` where the change can't be read any more: why,
    and the paths the commit's record says it took."""
    why = commit_expired(entry.id, None if entry.expired else before)
    ctx.stdout.write(f"# {why}\n")
    files = entry.info.get("files")
    if isinstance(files, list) and files:
        ctx.stdout.write("".join(f"# changed: {path}\n" for path in sorted(files)))


def _show_tagged(ws: Any, ctx: Any, name: str, commit: str) -> Any:
    """The state a store tag names: the ws-git commit it stands on, and
    anything written after that commit.

    A tag names a commit in the store's history, which is rarely a
    ws-git commit: the framework commits as work is written, for
    durability, so the tagged state is the agent's last commit plus
    whatever landed since. Showing the store commit alone would print
    an empty diff for a state with plenty in it, and showing the ws-git
    commit alone would leave out files the tag holds — so both show,
    the second under a heading that says what it is.

    What the ws-git commit changed is read the way ``cherry-pick``
    reads one, against the state it was composed on: the commit is on
    nobody's graph here, and this session's history does not hold it.
    """
    from .agentgit import BLOB_KEY, parse_blob

    head = parse_blob(ws._provider.key_at(commit, BLOB_KEY))["head"] or commit
    entry = ws._change_commit(head)
    base = ws._change_base(entry)
    lines = [f"commit {entry.id} (tag: {name})"]
    message = entry.info.get("message")
    if message:
        lines.append("")
        lines.append(f"    {message}")
    lines.append("")
    ctx.stdout.write("\n".join(lines) + "\n")
    try:
        new = ws._provider.files_at(entry.id)
        old = ws._provider.files_at(base) if base else {}
        changed = ws._provider.diff(base, entry.id).paths if base else new
    except CommitExpiredError:
        _show_expired(ctx, entry, base)
    else:
        body = _render_diff(ws, sorted(changed), old, new)
        if body:
            ctx.stdout.write("\n".join(body) + "\n")
    _show_tag_tail(ws, ctx, entry.id, commit)
    return None


def _show_tag_tail(ws: Any, ctx: Any, committed: str, commit: str) -> None:
    """What the tagged tree holds that its last ws-git commit does not.

    Nothing at all where the two trees agree, which is every tag taken
    on a ws-git commit; a labelled diff otherwise, so a reader of a
    tagged state is never shown a commit and left to assume it is the
    whole of it.
    """
    provider = ws._provider
    changed = sorted(provider.diff(committed, commit).paths)
    if not changed:
        return
    body = _render_diff(
        ws, changed, provider.files_at(committed), provider.files_at(commit)
    )
    if not body:
        return
    ctx.stdout.write("changes at the tag after its last ws-git commit:\n")
    ctx.stdout.write("\n".join(body) + "\n")


def _decode(value: Any) -> bytes | None:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode()
    return None


def _render_diff(
    ws: Any, paths: list[str], old: Mapping[str, Any], new: Mapping[str, Any]
):
    """Unified diff lines for these paths between two trees. Authoring
    output is never work (see :mod:`nontainer.ignore`), so it is not
    shown, whichever view asked."""
    paths = [p for p in paths if not ws._ignores(p)]
    out: list[str] = []
    old = read_files(old, paths)
    new = read_files(new, paths)
    for path in paths:
        show = _show(ws, path)
        before = _decode(old.get(path)) if path in old else b""
        after = _decode(new.get(path)) if path in new else b""
        if (
            before is None
            or after is None
            or b"\x00" in (before or b"") + (after or b"")
        ):
            out.append(f"Binary files a/{show} and b/{show} differ")
            continue
        if before == after:
            continue
        out.append(f"diff --git a/{show} b/{show}")
        out.extend(
            _unified_with_newline_markers(
                before.decode("utf-8", errors="replace"),
                after.decode("utf-8", errors="replace"),
                show,
            )
        )
    return out


def _under_any(path: str, pathspec: list[str]) -> bool:
    """Whether a path is named by a pathspec — itself, or a directory
    above it, as git's pathspecs work."""
    return any(path == p or path.startswith(p + "/") for p in pathspec)


def _names_a_path(git: AgentGit, ws: Any, path: str) -> bool:
    """Whether a resolved path names something in this session's tree —
    a file it holds or held at the agent's head, or a directory."""
    if path in set(git.working_files()) | set(git.head_files()):
        return True
    return _is_dir(ws, path)


def _is_dir(ws: Any, path: str) -> bool:
    """Whether a workspace path is a directory here. A path the
    filesystem cannot judge is not one."""
    try:
        return bool(ws._fs.isdir(path))
    except Exception:  # noqa: BLE001 - unjudgeable is the answer
        return False


def _unknown_pathspec(
    git: AgentGit, ws: Any, words: list[str], paths: list[str]
) -> Any:
    """Refuse a word that names neither a session, nor a store tag, nor
    anything in the tree, instead of reading it as a pathspec that
    matches nothing.

    Silence means "no differences" here, and a mistyped session name
    would earn it — an agent asking about a delegate would read "no
    differences" as an answer. git refuses the same case by name.
    """
    from termish import CommandResult

    for word, path in zip(words, paths):
        if _names_a_path(git, ws, path):
            continue
        return CommandResult(
            exit_code=1,
            stderr=(
                f"ambiguous argument {word!r}: unknown session, store tag "
                "or path. ws-git branch lists the sessions; a pathspec has "
                f"to name something in your tree.{ws._tagged_elsewhere(word)}"
            ),
        )
    return None


def _reads_as_ref(ws: Any, word: str) -> bool:
    """Whether a word that names nothing in the tree is a ref to try.

    One with an ``@`` is only when its session half is there to read: a
    file name may hold an ``@`` (``icon@2x.png``), and a mistyped one is
    a path that is not here, not a session that is not.
    """
    if "@" not in word:
        return True
    session, _, rest = word.rpartition("@")
    return bool(rest) and (
        session == ws.session
        or session.startswith("@store/tag/")
        or _is_session(ws, session)
    )


def _fixed_point(ws: Any, word: str) -> Any:
    """The one state a word names for ``diff``, or ``None`` for a word
    that is a session or nothing: a store tag, or a ``session@x`` with
    ``x`` that session's commit or its own tag."""
    from .store import Ref

    if "@" not in word:
        return _store_tag_ref(ws, word)
    parsed = Ref.parse(word)
    if parsed.path is not None:
        raise ValueError(f"diff takes its paths after the ref: {word!r} holds one.")
    if parsed.tag is not None:
        return Ref.at_tag(parsed.tag, _tag_commit(ws, parsed))
    return Ref(parsed.session, ws._ref_commit(parsed.session, parsed.commit))


def _diff(git: AgentGit, ws: Any, ctx: Any, rest: list[str]) -> Any:
    cached = False
    check = False
    stat = False
    words: list[str] = []
    # git's separator: everything after a bare `--` is a path, so
    # `diff <session> -- <paths>` and `diff -- <paths>` read as git's do
    after: list[str] | None = None
    for flag in rest:
        if after is not None:
            after.append(flag)
        elif flag == "--":
            after = []
        elif flag == "--cached":
            cached = True
        elif flag == "--check":
            check = True
        elif flag == "--stat":
            stat = True
        elif flag.startswith("-"):
            return _usage_error("diff", f"diff takes no {flag!r}.")
        else:
            words.append(flag)
    if after is not None:
        if len(words) > 1:
            return _usage_error("diff", "diff takes one ref before --.")
        ref, words = (words[0] if words else None), after
        if ref is not None:
            tagged = _fixed_point(ws, ref)
            if tagged is None and not _is_session(ws, ref):
                return _usage_error(
                    "diff",
                    f"diff {ref} -- <paths>: {ref!r} is not a session or a "
                    f"store tag.{ws._tagged_elsewhere(ref)}",
                )
            if cached or check:
                return _usage_error(
                    "diff",
                    "diff <session> takes no --cached or --check: those "
                    "read your own composition.",
                )
            paths = [_abspath(ctx, word) for word in words]
            return _diff_branch(git, ws, ctx, ref, tagged, paths=paths, stat=stat)
    paths = [_abspath(ctx, word) for word in words]
    # A word that is both a path here and a session elsewhere is the
    # PATH: the pathspec reading is the one that still works when the
    # two collide (name the file, not the branch), and the diff of
    # another session is always reachable as `ws-git diff <name>` from
    # a session that has no such file.
    if words and not _names_a_path(git, ws, paths[0]):
        tagged = _fixed_point(ws, words[0]) if _reads_as_ref(ws, words[0]) else None
        if tagged is not None or _is_session(ws, words[0]):
            if cached or check:
                return _usage_error(
                    "diff",
                    "diff <session> takes no --cached or --check: those "
                    "read your own composition.",
                )
            return _diff_branch(
                git, ws, ctx, words[0], tagged, paths=paths[1:], stat=stat
            )
    if paths:
        unknown = _unknown_pathspec(git, ws, words, paths)
        if unknown is not None:
            return unknown
    st = git.status()
    if check:
        return _diff_check(git, ws, ctx, st, paths, cached)
    want = set(st.staged) if cached else set(st.unstaged)
    if paths:
        want = {p for p in want if _under_any(p, paths)}
    if not want:
        return None
    render = _render_stat if stat else _render_diff
    out = render(ws, sorted(want), git.head_files(), git.working_files())
    if out:
        ctx.stdout.write("\n".join(out) + "\n")
    return None


def _unified_with_newline_markers(old: str, new: str, show: str) -> list[str]:
    """Unified diff lines with git's end-of-file newline markers.

    ``splitlines(keepends=True)`` preserves a trailing-newline-only
    change (plain ``splitlines()`` erases it, emitting a bare header
    with no hunk); difflib itself never marks the missing newline, so
    a content line yielded without one earns git's
    ``\\ No newline at end of file`` line. Output lines carry no
    endings — the caller joins them.
    """
    lines: list[str] = []
    chunks = difflib.unified_diff(
        old.splitlines(keepends=True),
        new.splitlines(keepends=True),
        fromfile=f"a/{show}",
        tofile=f"b/{show}",
        lineterm="",
    )
    for chunk in chunks:
        body = chunk[:-1] if chunk.endswith("\n") else chunk
        lines.append(body)
        if (
            not chunk.endswith("\n")
            and body[:1] in ("-", "+", " ")
            and body[:3] not in ("---", "+++")
        ):
            lines.append("\\ No newline at end of file")
    return lines


_MARKERS = (b"<<<<<<< ", b"=======", b">>>>>>> ")


def _diff_check(
    git: AgentGit, ws: Any, ctx: Any, st: Any, paths: list[str], cached: bool
) -> Any:
    from termish import CommandResult

    live = git.working_files()
    # Like git: bare --check scans the unstaged worktree, --cached scans
    # the staged set. Unresolved merge paths always count: their markers
    # committed WITH the merge (PR 1), so a clean tree can still be
    # mid-resolution — that is exactly what --check is for.
    base = set(st.staged) if cached else set(st.unstaged)
    want = (base | set(st.merge_unresolved)) & set(live)
    if paths:
        want = {p for p in want if _under_any(p, paths)}
    hits: list[str] = []
    values = read_files(live, want)
    for path in sorted(want):
        value = _decode(values.get(path))
        if value is None:
            continue
        for lineno, line in enumerate(value.split(b"\n"), start=1):
            if line.startswith(_MARKERS):
                hits.append(f"{_show(ws, path)}:{lineno}: leftover conflict marker")
    if hits:
        # Findings go to stdout like git; only the exit code signals.
        ctx.stdout.write("\n".join(hits) + "\n")
        return CommandResult(exit_code=2)
    return None


def _diff_branch(
    git: AgentGit,
    ws: Any,
    ctx: Any,
    name: str,
    tagged: Any = None,
    *,
    paths: list[str] | None = None,
    stat: bool = False,
) -> Any:
    """What another session changed, or how this one differs from the
    commit one exact ref names (``tagged``).

    Against a SESSION it is git's ``A...B``: that session's last commit
    measured from the commit the two last met at, the base a merge
    resolves against. That is exactly what ``ws-git merge <name>``
    brings. The two last met where the STORE says, as the merge reads
    it: a checkout moves this session's head back and stays a commit on
    its branch, so work merged and then stepped off is not brought
    again. It is named instead (:meth:`AgentGit.undone`).

    Measured from this session's own commit instead, everything
    this session did since the fork would read as the other one undoing
    it, and an agent reading such a diff took a merge that would have
    kept its work for one that reverted it. Paths this session ALSO
    changed since the base are named, since there the merge combines the
    two or marks a conflict. Against a store TAG or a ``session@commit``
    it stays a comparison with this session's last commit: a published
    state is a fixed point, not a line of work that branched from this
    one, and the question is what taking it would change here.

    Grouped by the other session's view when it has one: what a
    delegate was sent to do, then what else it touched. The merge takes
    both — the grouping is what keeps the second from going unnoticed.
    """
    provider = ws._provider
    theirs = tagged.commit if tagged is not None else git.source_commit(name)
    ours = git.head or provider.head
    base = None
    unrelated = False
    began = None
    if tagged is None:
        find = getattr(provider, "merge_base", None)
        if find is not None:
            base = find(provider.head, theirs)
            # Named by a commit of the agent's own where that holds the
            # same files: the store's may be one its log never shows.
            own = find(ours, theirs)
            if base and own and not ws._drop_ignored(provider.diff(own, base).paths):
                base = own
            # No common history: a merge resolves against the empty
            # tree, so everything that session holds is what it brings.
            unrelated = base is None
            began = _began_elsewhere(ws, git, provider, name, base, find)
    lines: list[str] = []
    if began is not None:
        # Forked from a state this session's history does not hold: its
        # own work is what it changed since it began. A merge brings
        # that state's files as well, which a diff from where the two
        # last met (often only the store's first commit) showed as the
        # other session's changes.
        start = began
        change = provider.diff(start, theirs)
        changed = sorted(ws._drop_ignored(change.paths))
        start_files = provider.files_at(start)
        seed = change.seed
        # What this session changed since the two last met, as the other
        # branches measure it: a path both changed is where a merge
        # combines the two and a checkout replaces this session's side.
        here = set(
            ws._drop_ignored(
                provider.diff(base, ours).paths
                if base
                else provider.files_at(ours).keys()
            )
        )
        # The state's own paths a merge brings besides the ones shown: a
        # path the delegate changed is in its diff already.
        brought = len(
            set(
                ws._drop_ignored(
                    provider.diff(base, began).paths
                    if base
                    else provider.files_at(began).keys()
                )
            )
            - set(changed)
        )
        besides = (
            f"would also bring {brought} other path(s) from that state"
            if brought
            else "brings these and nothing else"
        )
        header = (
            f"# what {name} changed since it began at {began[:7]}, a state "
            f"this session's history does not hold: `ws-git merge {name}` "
            f"{besides}, and `ws-git checkout {name} -- <paths>` takes "
            "only these"
        )
        both_label = "# also changed here" if base else "# also here"
        both_note = (
            "(a checkout of it replaces yours; a merge combines both sides, "
            "or marks a conflict)"
        )
    elif unrelated:
        held = provider.files_at(theirs)
        changed = sorted(ws._drop_ignored(held.keys()))
        start_files: Mapping[str, Any] = {}
        seed = provider.diff(ours, theirs).seed  # read off their commit
        here = set(ws._drop_ignored(provider.files_at(ours).keys()))
        header = (
            f"# {name} shares no history with this session: all it holds "
            f"is what `ws-git merge {name}` brings"
        )
        both_label = "# also here"
        both_note = "(the merge combines both sides, or marks a conflict)"
    else:
        start = base or ours
        change = provider.diff(start, theirs)
        changed = sorted(ws._drop_ignored(change.paths))
        start_files = provider.files_at(start)
        seed = change.seed
        here = set(ws._drop_ignored(provider.diff(base, ours).paths)) if base else set()
        header = (
            f"# what {name} changed since {base[:7]}, where the two last met: "
            f"what `ws-git merge {name}` brings"
            if base
            else ""
        )
        both_label = "# also changed here since then"
        both_note = "(the merge combines both sides, or marks a conflict)"
    undone = git.undone(name) if tagged is None else []
    if paths:
        changed = [p for p in changed if _under_any(p, paths)]
        undone = [p for p in undone if _under_any(p, paths)]
    if undone:
        lines.append(_undone_note(ws, name, undone))
    if not changed:
        if lines:
            ctx.stdout.write("\n".join(lines) + "\n")
        return None
    if header:
        lines.append(header)
        both = [p for p in changed if p in here]
        if both:
            shown = ", ".join(_show(ws, p) for p in both)
            lines.append(f"{both_label}: {shown} {both_note}")
    # Read once for both groups below.
    old = read_files(start_files, changed)
    new = read_files(provider.files_at(theirs), changed)
    render = _render_stat if stat else _render_diff
    if not seed:
        lines.extend(render(ws, changed, old, new))
    else:

        def seeded(path: str) -> bool:
            return any(path == e or path.startswith(e + "/") for e in seed)

        for label, group in (
            (f"in {name}'s seed", [p for p in changed if seeded(p)]),
            ("elsewhere", [p for p in changed if not seeded(p)]),
        ):
            if not group:
                continue
            lines.append(f"# {len(group)} path(s) {label}")
            lines.extend(render(ws, group, old, new))
    if lines:
        ctx.stdout.write("\n".join(lines) + "\n")
    return None


def _render_stat(
    ws: Any, paths: list[str], old: Mapping[str, Any], new: Mapping[str, Any]
) -> list[str]:
    """git's ``--stat``: one line per file with its count of changed
    lines and a bar of ``+`` and ``-``, then a total. Authoring output is
    left out as in the full diff; a file that is not text is ``Bin``."""
    paths = [p for p in paths if not ws._ignores(p)]
    a = read_files(old, paths)
    b = read_files(new, paths)
    rows: list[tuple[str, int, int, bool]] = []
    for path in paths:
        before, after = a.get(path), b.get(path)
        try:
            ta = (before or b"").decode("utf-8")
            tb = (after or b"").decode("utf-8")
        except (UnicodeDecodeError, AttributeError):
            rows.append((_show(ws, path), 0, 0, True))
            continue
        plus = minus = 0
        # line endings kept, so a change to the final newline counts,
        # as it does in the full diff and in git
        for line in difflib.unified_diff(
            ta.splitlines(keepends=True), tb.splitlines(keepends=True), lineterm=""
        ):
            if line.startswith("+") and not line.startswith("+++"):
                plus += 1
            elif line.startswith("-") and not line.startswith("---"):
                minus += 1
        rows.append((_show(ws, path), plus, minus, False))
    if not rows:
        return []
    width = max(len(r[0]) for r in rows)
    most = max((r[1] + r[2] for r in rows), default=0)
    scale = min(1.0, 40 / most) if most else 1.0
    out = []
    for show, plus, minus, binary in rows:
        if binary:
            out.append(f" {show.ljust(width)} | Bin")
            continue
        bar = "+" * round(plus * scale) + "-" * round(minus * scale)
        out.append(f" {show.ljust(width)} | {plus + minus} {bar}".rstrip())
    ins = sum(r[1] for r in rows)
    dels = sum(r[2] for r in rows)
    n = len(rows)
    out.append(
        f" {n} file{'s' if n != 1 else ''} changed, "
        f"{ins} insertion{'s' if ins != 1 else ''}(+), "
        f"{dels} deletion{'s' if dels != 1 else ''}(-)"
    )
    return out


def _log(git: AgentGit, ws: Any, ctx: Any, rest: list[str]) -> Any:
    limit: int | None = None
    session: str | None = None
    needle: str | None = None
    every = False
    args = list(rest)
    while args:
        flag = args.pop(0)
        if flag in ("-n", "--max-count") and args and args[0].isdigit():
            limit = int(args.pop(0))
        elif flag[:1] == "-" and flag[1:].isdigit():
            limit = int(flag[1:])  # git's -5 for -n 5
        elif flag == "--oneline":
            pass  # git's name for the format this already prints
        elif flag == "-S" and args:
            needle = args.pop(0)
        elif flag == "--all":
            every = True
        elif not flag.startswith("-") and session is None:
            session = flag
        else:
            return _usage_error(
                "log",
                f"log takes no {flag!r} (try: -n N, -N, --oneline, --all, -S <string>).",
            )
    if session is not None and session != ws.session:
        other = _other_session(ws, session)
        try:
            return _log_out(
                AgentGit(other), other, ctx, limit, every, needle, named=session
            )
        finally:
            other.close()
    return _log_out(git, ws, ctx, limit, every, needle)


def _log_out(
    git: AgentGit,
    ws: Any,
    ctx: Any,
    limit: int | None,
    every: bool,
    needle: str | None,
    *,
    named: str | None = None,
) -> Any:
    """One session's log: the agent's commits, or every commit the
    session holds with ``--all``, filtered to where a string appeared
    or vanished when one was named.

    The tags are that session's own, so a log of a neighbour carries
    the neighbour's bookmarks and not this session's.

    An empty log of the agent's commits says why when the session holds
    others: an agent that never ran ``ws-git commit`` has only its turn
    commits and those it was forked from, which only ``--all`` lists, and a bare empty answer read as
    "this session has no history" to an agent looking for a commit id.
    ``named`` is the session as the caller typed it, for the hint."""
    walk = _walk(git, every)
    tags = _by_commit(git.tags())
    if needle is None:
        entries = [entry for entry, _ in _capped(walk, limit)]
        if not entries and not every and (limit is None or limit > 0):
            if _capped(_walk(git, True), 1):
                where = f"in {named}" if named else "in this session"
                spelled = f"ws-git log {named} --all" if named else "ws-git log --all"
                ctx.stdout.write(
                    f"# no ws-git commits {where}: `{spelled}` lists every "
                    f"commit it holds, turn commits included\n"
                )
                return None
        return _log_lines(entries, ctx, tags)
    unread: list[str] = []
    found = _capped(_pickaxe(ws._provider, walk, needle, unread), limit)
    _log_lines([entry for entry, _ in found], ctx, tags, {e.id: s for e, s in found})
    if unread:
        n = len(unread)
        ctx.stdout.write(
            f"# not searched, expired: {n} older commit{'' if n == 1 else 's'}\n"
        )
    return None


def _began_elsewhere(
    ws: Any, git: AgentGit, provider: Any, name: str, met: str | None, find: Any
) -> str | None:
    """Where session ``name`` began, when that is a state this session
    does not hold; else ``None``.

    A fork records the commit it began at. It began ELSEWHERE when the
    two sessions last met before it began (``met`` is an ancestor of
    that commit) and the tree it began with is not the tree at ``met``:
    a delegate forked from another session's work, which shares only
    the store's history with this one, or none at all (``met`` is
    ``None``). A delegate forked from this session began with the tree
    the two met at, and one merged since met it later than it began;
    both read as before.
    """
    try:
        began = git.source_began(name)
    except Exception:  # noqa: BLE001 - no record reads as no fork
        return None
    if not began:
        return None
    if met is None:
        return began
    if began == met or find(met, began) != met:
        return None
    if not ws._drop_ignored(provider.diff(met, began).paths):
        return None
    return began


def _by_commit(tags: Mapping[str, str]) -> dict[str, list[str]]:
    """Tag name → commit, turned around: commit → its names, sorted, so
    a log line can say what points at it."""
    out: dict[str, list[str]] = {}
    for name, commit in sorted(tags.items()):
        out.setdefault(commit, []).append(name)
    return out


def _capped(pairs: Any, limit: int | None) -> list:
    """The first ``limit`` of what a walk yields, or all of it.

    A limit that asks for nothing gets nothing: ``-n 0`` is an empty
    log, and so is a negative one.
    """
    if limit is not None and limit <= 0:
        return []
    out = []
    for pair in pairs:
        out.append(pair)
        if limit is not None and len(out) >= limit:
            break
    return out


def _walk(git: AgentGit, every: bool):
    """``(commit, its parent)`` newest first.

    The agent's own commits walk the agent's graph, so the parent is
    the previous commit the agent made and the framework's commits
    between the two are part of that step. ``--all`` walks the
    session's history instead, where the parent is the commit before
    this one in the store.
    """
    if every:
        for entry in git.history():
            yield entry, (entry.parents[0] if entry.parents else None)
        return
    for entry in git.log():
        # A fork's first commit is measured from its base, as show
        # measures it, not from nothing.
        yield entry, git._ws._change_base(entry)


def _pickaxe(provider: Any, walk: Any, needle: str, unread: list[str]):
    """``(commit, "+" or "-")`` for the commits where the number of
    times ``needle`` occurs in the tree changed — git's pickaxe rule.

    Only the files that changed between a commit and its parent are
    read: a file both sides hold unchanged contributes the same count
    to each, so it cannot move the total. Bytes that are not text hold
    no occurrences, so a binary file is never a match. A commit whose
    change can't be read any more is passed over, and added to ``unread``.
    """
    for entry, parent in walk:
        try:
            new = provider.files_at(entry.id)
            old = provider.files_at(parent) if parent else {}
        except CommitExpiredError:
            unread.append(entry.id)
            continue
        if parent is None:
            changed: Any = set(new)
        else:
            changed = provider.diff(parent, entry.id).paths
        after = read_files(new, changed)
        before = read_files(old, changed)
        delta = sum(_occurrences(after.get(p), needle) for p in changed) - sum(
            _occurrences(before.get(p), needle) for p in changed
        )
        if delta:
            yield entry, ("+" if delta > 0 else "-")


def _occurrences(value: Any, needle: str) -> int:
    """How many times ``needle`` occurs in one stored file value.
    Absent (``None``) and undecodable both count none."""
    raw = _decode(value)
    if raw is None:
        return 0
    try:
        return raw.decode().count(needle)
    except UnicodeDecodeError:
        return 0


def _log_lines(
    entries: Any,
    ctx: Any,
    tags: "Mapping[str, list[str]] | None" = None,
    signs: "Mapping[str, str] | None" = None,
) -> Any:
    lines: list[str] = []
    for entry in entries:
        tool = entry.info.get("tool", "?")
        subject = entry.info.get("message") or tool
        mark = f"{signs[entry.id]} " if signs else ""
        # git decorates the id with what points at it; here the only
        # thing that can is one of this session's own tags.
        named = (tags or {}).get(entry.id)
        deco = f" (tag: {', '.join(named)})" if named else ""
        if entry.expired:
            deco += " (expired)"
        line = f"{entry.id[:7]}{deco} {mark}{subject}"
        if tool == MERGE_TOOL and entry.info.get("source"):
            line += f" from {entry.info['source']}"
            if entry.info.get("sizes"):
                line += " (sizes)"
        elif tool == PICK_TOOL and entry.info.get("picked_from"):
            # A cherry-pick keeps the subject the other session wrote,
            # so the line has to say whose change it is.
            line += f" from {_short_ref(entry.info['picked_from'])}"
        lines.append(line)
    if lines:
        ctx.stdout.write("\n".join(lines) + "\n")
    return None
