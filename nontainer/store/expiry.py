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

from collections.abc import Iterable, Iterator
from functools import partial
from typing import Any

from ..agentgit import BLOB_KEY, change_base, fork_commit, parse_blob
from ..calltable import _decode_rows, _shared_call_state_key

__all__ = ["pointed_at"]


def pointed_at(repo: Any, sessions: Iterable[str]) -> set[str]:
    """Every commit nontainer's own records name on ``repo``. Some may
    be gone from the store or expired already; kvgit passes those over."""
    held: set[str] = set()
    for head in set(repo.branches.values()):
        held.update(_ws_git(repo, head))
    for tagged in set(repo.tags.values()):
        # Showing a tag starts at the ws-git commit it was made on.
        made_on = _state(repo, tagged)["head"]
        if made_on is not None:
            held.add(made_on)
    for session in sessions:
        held.update(_delegates(repo, session))
        held.update(_schedules(repo, session))
    return held


def _state(repo: Any, commit: str) -> dict[str, Any]:
    """The ws-git state one commit holds."""
    from kvgit import MissingContentError, UnknownCommitError

    try:
        raw = repo.snapshot(commit=commit).get(BLOB_KEY)
    except (UnknownCommitError, MissingContentError):
        raw = None  # deleted since it was listed, or already damaged
    return parse_blob(raw)


def _ws_git(repo: Any, head: str) -> Iterator[str]:
    """What a session's ws-git state points at.

    - its head, which ``status``, ``diff`` and ``commit`` compare with,
      and the state that commit was composed on, so what a session did
      last can be shown, reverted or cherry-picked at any age;
    - its base, where a fork's own work begins (a stash is a fork too),
      and until the fork's first commit, the one that will be measured
      from (:func:`~nontainer.agentgit.fork_commit`);
    - the commit ``merge --abort`` goes back to;
    - its tags.
    """
    state = _state(repo, head)
    yield from state["tags"].values()
    for key in ("head", "base", "pre_merge"):
        if state[key] is not None:
            yield state[key]
    record = partial(_record, repo)
    if state["head"] is not None:
        before = change_base(record, record(state["head"]))
    elif state["base"] is not None:
        before = fork_commit(record, record(head))
    else:
        before = None
    if before is not None:
        yield before


def _record(repo: Any, commit: str) -> Any:
    from kvgit import UnknownCommitError

    from ..providers.kvgit import _commit_info

    try:
        return _commit_info(repo.get_commit(commit))
    except UnknownCommitError:
        return None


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
