"""Private reader for one level of marker-selected, committed directories."""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from functools import cached_property
from threading import Lock
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from kvgit import MissingContentError, UnknownCommitError
from monkeyfs import VirtualFS

from .migrate import current_layout
from .protocol import validate_session_id
from .views import VIEW_KEY, ViewFS, parse_view
from .workspace.config import normalize_root

if TYPE_CHECKING:
    from .store import Store

DIRECTORY_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


def revision(files: Mapping[str, bytes]) -> str:
    """Hash relative file names and bytes, independent of alias and session head."""
    hashes = {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


class _Files(Mapping[str, bytes]):
    """An allowlist of paths. Membership and iteration never read a blob."""

    def __init__(self, fs: VirtualFS | ViewFS, folder: str, paths: set[str]):
        self.fs = fs
        self.folder = folder
        self.paths = paths

    def __iter__(self) -> Iterator[str]:
        return iter(sorted(self.paths))

    def __len__(self) -> int:
        return len(self.paths)

    def __contains__(self, key: object) -> bool:
        return key in self.paths

    def __getitem__(self, key: str) -> bytes:
        if key not in self:
            raise KeyError(key)
        return self.fs.read(f"{self.folder}/{key}")

    def prefix(self, key: str, size: int) -> bytes:
        if key not in self:
            raise KeyError(key)
        return self.fs.read(f"{self.folder}/{key}", size=size)


@dataclass(frozen=True)
class Entry:
    session: str
    path: str
    commit: str
    files: _Files
    description: str

    @property
    def about(self) -> str:
        return self.description

    @cached_property
    def revision(self) -> str:
        return revision(self.files)

    @property
    def source(self) -> str:
        return f"{self.session}:{self.path}"

    def metadata(self, *, for_stat: bool = False) -> dict[str, str]:
        return dict(
            session=self.session,
            path=self.path,
            commit=self.commit,
            # A directory listing may stat the generated file.
            revision="0" * 64 if for_stat else self.revision,
        )


def visible_fs(fs: VirtualFS, state: Any, root: str) -> VirtualFS | ViewFS:
    # A sparse fork inherits the full parent tree underneath the view.
    paths = parse_view(state[VIEW_KEY]) if VIEW_KEY in state else None
    return fs if paths is None else ViewFS(fs, paths, root=root)


def read_entries(
    state: Any,
    session: str,
    head: str,
    *,
    workspace_root: str,
    root: str,
    marker: str,
    describe: Callable[[str, bytes], str | None],
    marker_size: int | None = None,
    sources: set[str] | None = None,
) -> Iterator[Entry]:
    """The marked directories one committed state holds under root, by name.

    Entries read their files from state, which must outlive them.
    """
    prefix = posixpath.join(workspace_root, root).lstrip("/") + "/"
    fs = VirtualFS(state)
    visible = visible_fs(fs, state, workspace_root)
    folders: dict[str, set[str]] = {}
    # Enumerate keys only. Never fetch private file metadata.
    for key in state:
        if not fs._is_vfs_key(key):
            continue
        path = fs._decode_path(key).lstrip("/")
        if not path.startswith(prefix):
            continue
        name, _, leaf = path[len(prefix) :].partition("/")
        if not leaf or not DIRECTORY_NAME.fullmatch(name):
            continue
        if sources is not None and f"{session}:{root}/{name}" not in sources:
            continue
        if visible is not fs and not visible.isfile("/" + path):
            continue
        folders.setdefault(name, set()).add(leaf)
    for name, paths in sorted(folders.items()):
        folder = prefix + name
        # Reject explicit and inferred metadata collisions.
        if (
            marker not in paths
            or fs.metadata_key(folder + "/.source.json") in state
            or any(p.partition("/")[0] == ".source.json" for p in paths)
        ):
            continue
        files = _Files(visible, folder, paths)
        data = (
            files[marker] if marker_size is None else files.prefix(marker, marker_size)
        )
        description = describe(name, data)
        if description is not None:
            yield Entry(session, f"{root}/{name}", head, files, description)


class _Rows(Mapping[str, Entry]):
    """Passing this mapping to a command does not force discovery."""

    def __init__(self, view: Collection):
        self.view = view

    def __iter__(self) -> Iterator[str]:
        return iter(self.view._capture())

    def __len__(self) -> int:
        return len(self.view._capture())

    def __getitem__(self, key: str) -> Entry:
        return self.view._capture()[key]


class _Index(Mapping[str, bytes]):
    """VirtualFS state whose blobs are resolved against the retained heads."""

    def __init__(self, view: Collection):
        self.view = view

    @cached_property
    def paths(self) -> dict[str, tuple[Entry, str]]:
        vfs = VirtualFS()
        return {
            vfs._encode_path(f"/{alias}/{name}"): (row, name)
            for alias, row in self.view._capture().items()
            for name in (*row.files, ".source.json")
        }

    def __iter__(self) -> Iterator[str]:
        return iter(self.paths)

    def __len__(self) -> int:
        return len(self.paths)

    def __contains__(self, key: object) -> bool:
        return key in self.paths

    def __getitem__(self, key: str) -> bytes:
        row, name = self.paths[key]
        if name == ".source.json":
            return json.dumps(row.metadata()).encode()
        return row.files[name]


class _CollectionFS(VirtualFS):
    def __init__(self, view: Collection):
        self.view = view
        self.index = _Index(view)
        super().__init__(self.index)

    def stat(self, path: str):
        entry = self.index.paths.get(self._encode_path(path))
        if entry is None:
            return super().stat(path)
        row, name = entry
        if name == ".source.json":
            return replace(
                super().stat("/"),
                is_dir=False,
                size=len(json.dumps(row.metadata(for_stat=True))),
            )
        return row.files.fs.stat(f"{row.files.folder}/{name}")

    def getsize(self, path: str) -> int:
        return self.stat(path).size


class Collection:
    """One lazy capture. Mount fs read-only and close after all borrowers.

    Ordinary forks share the capture. Finish them and all uses of captured
    entries before refresh or close. Scoped lookups have independent holds.
    A marker parser returns a description or None to reject the directory.
    """

    def __init__(
        self,
        store: Store,
        *,
        sessions: Iterable[str] | Callable[[], Iterable[str]],
        viewer: str,
        root: str,
        marker: str,
        marker_size: int | None = None,
        describe: Callable[[str, bytes], str | None],
        workspace_root: str = "/workspace",
        label: str = "collection",
    ):
        store._require_own_layout(label)
        store._require_kvgit(label)
        self.store = store
        self.viewer = validate_session_id(viewer)
        if isinstance(sessions, str):
            raise TypeError("Pass an iterable of session IDs")
        self.sessions = (
            sessions
            if callable(sessions)
            else tuple(validate_session_id(s) for s in sessions)
        )
        if not all(DIRECTORY_NAME.fullmatch(p) for p in (root, marker, label)):
            raise ValueError("Expected single path components")
        self.root = root
        self.marker = marker
        self.marker_size = marker_size
        self.describe = describe
        self.workspace_root = normalize_root(workspace_root)
        self.label = label
        self._lock = Lock()
        self._captured: dict[str, Entry] | None = None
        self._holds = ExitStack()
        self.closed = False
        self.rows: Mapping[str, Entry] = _Rows(self)
        self.fs = _CollectionFS(self)

    def _check_open(self) -> None:
        if self.closed:
            raise ValueError(f"Closed {self.label} view")

    def close(self) -> None:
        with self._lock:
            if not self.closed:
                self.closed = True
                self._release()

    def refresh(self) -> None:
        """Discard the current listing without contacting any providers."""
        with self._lock:
            self._check_open()
            self._release()

    def _release(self) -> None:
        self.store._track_snapshot(self, None)
        self._holds.close()
        self._captured = None
        self.fs.index.__dict__.pop("paths", None)
        self.fs.invalidate()

    def eligible(self) -> set[str]:
        """Sample the host audience once, including self for alias reservations."""
        self._check_open()
        sessions = self.sessions() if callable(self.sessions) else self.sessions
        if isinstance(sessions, str):
            raise TypeError("Pass an iterable of session IDs")
        return {validate_session_id(s) for s in sessions}

    def _owners(self, sources: set[str], exclude: Iterable[str]) -> set[str]:
        owners = {s.partition(":")[0] for s in sources} - {self.viewer}
        owners.difference_update(exclude)
        return owners

    def heads(
        self,
        sources: set[str],
        *,
        exclude: Iterable[str] = (),
        eligible: set[str] | None = None,
    ) -> dict[str, str | None]:
        """Resolve only requested owners, using one host sample per operation."""
        self._check_open()
        owners = self._owners(sources, exclude)
        if not owners:
            return {}
        owners &= self.eligible() if eligible is None else eligible
        return self._heads(owners)

    def _heads(self, owners: set[str]) -> dict[str, str | None]:
        if not owners:
            return {}
        with self.store._repo() as repo:
            if repo is None:
                return {}
            return {owner: repo.branches.get(owner) for owner in owners}

    @contextmanager
    def lookup(
        self,
        sources: set[str],
        *,
        heads: Mapping[str, str | None] | None = None,
        exclude: Iterable[str] = (),
    ) -> Iterator[dict[str, Entry]]:
        """Borrow entries by stable source without opening or moving the listing.

        Supply only heads sampled by heads() for this operation, e.g. after
        checking a cache. A new operation must sample visibility again.
        """
        self._check_open()
        if heads is None:
            heads = self.heads(sources, exclude=exclude)
        else:
            owners = self._owners(sources, exclude)
            heads = {sid: heads[sid] for sid in owners & heads.keys()}
        with ExitStack() as holds:
            yield {r.source: r for r in self._read(heads, holds, sources)}

    def _capture(self) -> dict[str, Entry]:
        with self._lock:
            self._check_open()
            if self._captured is None:
                self.store._track_snapshot(self, self._holds)
                with ExitStack() as holds:
                    rows = list(self._read(self._heads(self.eligible()), holds))
                    self._captured = self._aliases(rows)
                    self._holds.enter_context(holds.pop_all())
            return self._captured

    def _aliases(self, rows: list[Entry]) -> dict[str, Entry]:
        reserved = {posixpath.basename(row.path) for row in rows}
        taken: set[str] = set()
        contributions = {}
        for row in rows:
            name = alias = posixpath.basename(row.path)
            suffix = 0
            while alias in taken or (suffix and alias in reserved):
                suffix += 1
                alias = f"{name}-{suffix}"
            taken.add(alias)
            if row.session != self.viewer:
                contributions[alias] = row
        return contributions

    def _read(
        self,
        heads: Mapping[str, str | None],
        holds: ExitStack,
        sources: set[str] | None = None,
    ) -> Iterator[Entry]:
        if not heads:
            return
        with self.store._repo() as repo:
            if repo is None:
                return
            for session, head in sorted(heads.items()):
                if head is None:
                    continue
                # Snapshot fixes the commit, but only a branch protects blobs
                # from deep GC. If deletion and GC won the race, skip this head.
                with ExitStack() as hold:
                    ref = f"@store/{self.label}/{uuid4().hex}"
                    try:
                        repo.branches.create(ref, at=head)
                    except (UnknownCommitError, MissingContentError):
                        continue
                    hold.callback(repo.branches.delete, ref, expected=head)
                    state = current_layout(repo.snapshot(commit=head))
                    rows = list(
                        read_entries(
                            state,
                            session,
                            head,
                            workspace_root=self.workspace_root,
                            root=self.root,
                            marker=self.marker,
                            marker_size=self.marker_size,
                            describe=self.describe,
                            sources=sources,
                        )
                    )
                    if rows and session != self.viewer:
                        holds.enter_context(hold.pop_all())
                    yield from rows
