"""Project routing and read-only import of the previous shared ledger."""

from __future__ import annotations

import re
from copy import deepcopy

from .. import Ref, Store, WorkspaceError
from ..protocol import SESSION_ID_RE, validate_session_id

INTENT = ":intent:"
OUTBOX = ":notices:"
REVIEWS = ":reviews"
_MARKER = ":forge"
_RESERVED = re.compile(r"^\.forge(?:-[0-9a-f]+)?\.")


def project_key(repo: str) -> str:
    # Cache reserves "__" and ":" can never occur in a session ID.
    return f":project:{repo}" if repo.startswith("__") else repo


def _intent_owner(intent):
    row = intent.get("release", intent)
    return row.get("repo") or Ref.parse(row["base"]).session


class Ledgers:
    def __init__(self, store: Store, namespace: str):
        self.store = store
        self.namespace = validate_session_id(namespace)
        if _RESERVED.match(namespace):
            raise ValueError("This namespace is reserved for project ledgers")
        # Owner IDs can contain dots and start with one. Encode only a
        # custom namespace, keeping the entire owner suffix reversible.
        self.prefix = (
            ".forge."
            if namespace == ".forge"
            else f".forge-{namespace.encode().hex()}."
        )

    def reserved(self, session: str) -> bool:
        return session in (self.namespace, ".forge") or bool(_RESERVED.match(session))

    def name(self, repo: str) -> str:
        validate_session_id(repo)
        if self.reserved(repo):
            raise ValueError("A Forge ledger cannot be a project")
        return self.prefix + repo

    def _marker(self, repo):
        return (1, self.namespace, repo)

    def claimed(self, journal, repo):
        marker = journal.cache.get(_MARKER)
        if marker == self._marker(repo):
            return True
        # Opening with root="/" makes no baseline commit. Only the
        # pristine seed is available for claiming, even after a crash.
        if (
            marker is not None
            or any(journal.provider.kv)
            or len(journal.log(kind="all", limit=2)) > 1
        ):
            raise WorkspaceError(
                f"Session {journal.session!r} is not this project's Forge ledger"
            )
        return False

    def _read(self, name):
        return self.store.open(name, create=False, root="/", autocommit=False)

    def records(self, repo):
        name = self.name(repo)
        if self.store.exists(name):
            with self._read(name) as journal:
                if self.claimed(journal, repo):
                    return deepcopy(journal.cache.get(project_key(repo), []))
        if self.store.exists(self.namespace):
            with self._read(self.namespace) as old:
                return deepcopy(old.cache.get(project_key(repo), []))
        return []

    def seed(self, journal, repo):
        """Stage the marker and this owner's legacy state for one guarded commit."""
        journal.cache[_MARKER] = self._marker(repo)
        if not self.store.exists(self.namespace):
            return
        with self._read(self.namespace) as old:
            source = old.cache
            key = project_key(repo)
            records = source.get(key, [])
            if records:
                journal.cache[key] = records
            tags = {row["tag"] for row in records if "tag" in row}
            receipts = {
                name: receipt
                for name, receipt in source.get(REVIEWS, {}).items()
                if name in tags
            }
            if receipts:
                journal.cache[REVIEWS] = receipts
            intent = source.get(INTENT + repo)
            earlier = source.get(":intent")
            if earlier and _intent_owner(earlier) == repo:
                if intent:
                    raise WorkspaceError("Conflicting legacy Forge decision")
                intent = earlier
            if intent:
                journal.cache[INTENT + repo] = intent
            notices = {
                event: entry
                for event, entry in source.get(":notices", {}).items()
                if entry[1] == repo
            }
            notices.update(source.get(OUTBOX + repo, {}))
            if notices:
                journal.cache[OUTBOX + repo] = notices

    def require_legacy_pins(self, repo, names):
        known = set()
        if self.store.exists(self.namespace):
            with self._read(self.namespace) as old:
                known.update(
                    row.get("tag") for row in old.cache.get(project_key(repo), ())
                )
                for key in (":intent", INTENT + repo):
                    intent = old.cache.get(key)
                    if intent and _intent_owner(intent) == repo:
                        known.add(intent.get("release", intent).get("tag"))
        if not known.issuperset(names):
            raise WorkspaceError(
                "Missing project ledger. Restore it before recovering pins."
            )

    def discover(self):
        """Find pending work by marker, independent of current visibility."""
        names = self.store.sessions()
        projects, errors = set(), {}
        for name in names:
            if not name.startswith(self.prefix):
                continue
            repo = name[len(self.prefix) :]
            if not SESSION_ID_RE.fullmatch(repo) or self.reserved(repo):
                continue
            try:
                with self._read(name) as journal:
                    # Names alone do not establish ownership. Leave unrelated
                    # sessions and interrupted empty initializations alone.
                    if _MARKER not in journal.cache:
                        continue
                    self.claimed(journal, repo)
                    if INTENT + repo in journal.cache or OUTBOX + repo in journal.cache:
                        projects.add(repo)
            except Exception as exc:
                errors[repo] = exc
        if self.namespace in names:
            try:
                with self._read(self.namespace) as old:
                    projects.update(self._legacy_pending(old.cache))
            except Exception as exc:
                errors[self.namespace] = exc
        return projects, errors

    @staticmethod
    def _legacy_pending(cache):
        for key in cache:
            for prefix in (INTENT, OUTBOX):
                if key.startswith(prefix):
                    yield key[len(prefix) :]
        if intent := cache.get(":intent"):
            yield _intent_owner(intent)
        for entry in cache.get(":notices", {}).values():
            yield entry[1]
