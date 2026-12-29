"""Which old commits an expiry has to leave whole.

``Store.expire`` removes what old commits held. kvgit spares what its own
branches and tags stand on: every head, every tag, and the commit any two
of them would merge from. Nontainer also points at commits from places
kvgit does not read: a session's ws-git state, the records of its
delegates, and its schedules. This module collects those. kvgit takes
each for one more head, so it also spares the commit any two of them
would merge from: two sessions' ws-git heads can meet at an older commit
than their branches do, once one checks out an earlier merge.

A port of the store follows the same list. The cases are in the ws-git
script corpus (:class:`~nontainer.conformance.wsgit.Expire`).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator
from typing import Any

from ..agentgit import BLOB_KEY, change_base, fork_commit, parse_blob
from ..calltable import _decode_rows, _shared_call_state_key

__all__ = ["pointed_at"]


def pointed_at(
    repo: Any, sessions: Iterable[str], *, cutoff: float, kept: Iterable[str] = ()
) -> set[str]:
    """Every commit nontainer's own records name on ``repo``. Some may
    be gone from the store or expired already; kvgit passes those over.

    ``cutoff`` is when the oldest state to stay was replaced, and
    ``kept`` the states the host asked to keep."""
    heads = set(repo.branches.values())
    commits = _histories(repo, heads)
    held: set[str] = set()
    for head in heads:
        held.update(_measured_from(repo, commits, head))
    # A checkout of a recent, tagged or kept state brings its ws-git
    # state back too, and that can name a much older commit. What only
    # survives as a commit named here isn't followed in turn: each ws-git
    # commit names the one before it, so nothing would ever expire.
    states = _states_since(commits, heads, cutoff)
    for commit in states | set(repo.tags.values()) | set(kept):
        held.update(_named(_state(repo, commit)))
    for session in sessions:
        held.update(_delegates(repo, session))
        held.update(_schedules(repo, session))
    return held


def _histories(repo: Any, starts: Iterable[str]) -> dict[str, Any]:
    """Every commit in the histories of ``starts``, each read once
    however many of them share it. One collected since is passed over."""
    from kvgit import UnknownCommitError

    seen = set(starts)
    pending = list(seen)
    out: dict[str, Any] = {}
    while pending:
        wanted = pending.pop()
        try:
            commit = out[wanted] = repo.get_commit(wanted)
        except UnknownCommitError:
            continue
        new = [parent for parent in commit.parents if parent not in seen]
        seen.update(new)
        pending.extend(new)
    return out


def _states_since(commits: dict[str, Any], heads: set[str], cutoff: float) -> set[str]:
    """The states these branches were in at ``cutoff`` or since: every
    commit replaced no earlier, and the heads."""
    replaced: dict[str, float] = {}
    for commit in commits.values():
        at = math.inf if commit.time is None else commit.time
        for parent in commit.parents:
            replaced[parent] = max(replaced.get(parent, 0.0), at)
    return {
        name
        for name, commit in commits.items()
        if not commit.expired
        and (name in heads or replaced.get(name, cutoff) >= cutoff)
    }


def _state(repo: Any, commit: str) -> dict[str, Any]:
    """The ws-git state one commit holds."""
    from kvgit import MissingContentError, UnknownCommitError

    try:
        raw = repo.snapshot(commit=commit).get(BLOB_KEY)
    except (UnknownCommitError, MissingContentError):
        raw = None  # deleted since it was listed, or already damaged
    return parse_blob(raw)


def _named(state: dict[str, Any]) -> Iterator[str]:
    """What a ws-git state points at.

    - its head, which ``status``, ``diff`` and ``commit`` compare with;
    - its base, where a fork's own work begins (a stash is a fork too);
    - the commit ``merge --abort`` goes back to;
    - its tags.
    """
    yield from state["tags"].values()
    for key in ("head", "base", "pre_merge"):
        if state[key] is not None:
            yield state[key]


def _measured_from(repo: Any, commits: dict[str, Any], head: str) -> Iterator[str]:
    """What a session's ws-git commits are measured from: the state its
    last one was composed on, so what a session did last can be shown,
    reverted or cherry-picked at any age, and in a fork the one its first
    is (:func:`~nontainer.agentgit.fork_commit`)."""
    from ..providers.kvgit import _commit_info

    def record(commit: str) -> Any:
        found = commits.get(commit)
        return None if found is None else _commit_info(found)

    state = _state(repo, head)
    if state["head"] is not None:
        yield from filter(None, [change_base(record, record(state["head"]))])
    if state["base"] is not None:
        yield from filter(None, [fork_commit(record, record(head))])


def _delegates(repo: Any, session: str) -> Iterator[str]:
    """Where a session's delegates were forked, and the state each one's
    latest answer came from, for those whose branch is still kept."""
    raw = repo.store.get(_shared_call_state_key(session))
    if raw is None:
        return
    rows = _decode_rows(raw)
    for child in rows.children.values():
        if child.expired:
            continue
        if child.base is not None:
            yield child.base
        if child.origin is not None:
            yield child.origin[1]
        latest = rows.latest(child.name)
        if latest is not None and latest.ref is not None:
            yield latest.ref.rpartition("@")[2]


def _schedules(repo: Any, session: str) -> Iterator[str]:
    """The commit a session's schedules were last read at, which the next
    read compares with to find the ones that were removed."""
    from ..schedule_registry import _shared_commit

    commit = _shared_commit(repo.store, session)
    if commit is not None:
        yield commit
