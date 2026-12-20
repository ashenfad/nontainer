"""Project routing and read-only import of the previous shared ledger."""

from __future__ import annotations

import hashlib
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


class Records:
    """One numbered entry per issue or PR, staged on the journal's guarded head."""

    def __init__(self, journal):
        self.cache = journal.cache

    def __len__(self):
        return self.cache.get(":count", 0)

    def read(self, number):
        return self.cache[f":record:{number}"]

    def __iter__(self):
        for number in range(1, len(self) + 1):
            yield self.read(number)

    @staticmethod
    def _index(field, value):
        # Tag names may contain slashes, which cannot occur in cache keys.
        return f":open:{field}:" + hashlib.sha256(value.encode()).hexdigest()

    def is_open(self, field, value):
        return self._index(field, value) in self.cache

    def save(self, row, action):
        number = row["number"]
        if action == "create":
            if number != len(self) + 1:
                raise WorkspaceError("Nonconsecutive Forge record numbers")
            self.cache[":count"] = number
        self.cache[f":record:{number}"] = row
        if row["kind"] != "pr" or action == "comment":
            return
        for field in ("head", "tag"):
            key = self._index(field, row[field])
            if action == "create":
                # Imported PRs may already be closed.
                if row["state"] == "open":
                    if key in self.cache:
                        raise WorkspaceError("Duplicate open Forge proposal")
                    self.cache[key] = number
            else:
                del self.cache[key]

    def import_rows(self, repo, rows):
        for row in rows:
            if row["repo"] != repo:
                raise WorkspaceError("Forge record belongs to a different project")
            self.save(row, "create")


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

    def _marker(self, repo, version=2):
        return (version, self.namespace, repo)

    def claimed(self, journal, repo):
        marker = journal.cache.get(_MARKER)
        if marker in (self._marker(repo), self._marker(repo, 1)):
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
                    if journal.cache[_MARKER] == self._marker(repo, 1):
                        return deepcopy(journal.cache.get(project_key(repo), []))
                    return deepcopy(list(Records(journal)))
        if self.store.exists(self.namespace):
            with self._read(self.namespace) as old:
                return deepcopy(old.cache.get(project_key(repo), []))
        return []

    def initialize(self, journal, repo):
        """Stage a new project or upgrade its old list in one guarded commit."""
        if not self.claimed(journal, repo):
            self._seed(journal, repo)
        elif journal.cache[_MARKER] == self._marker(repo, 1):
            key = project_key(repo)
            Records(journal).import_rows(repo, journal.cache.pop(key, []))
        else:
            return False
        journal.cache[_MARKER] = self._marker(repo)
        return True

    def _seed(self, journal, repo):
        if not self.store.exists(self.namespace):
            return
        with self._read(self.namespace) as old:
            source = old.cache
            key = project_key(repo)
            records = source.get(key, [])
            Records(journal).import_rows(repo, records)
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
