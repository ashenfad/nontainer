"""Host-managed offers of exact changes within one trusted store."""

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import uuid4

from nontainer import FileChange, Ref, StateChanges, Store, Workspace
from nontainer.inbox import Inbox

PREFIX = "proposals/"
MAX_ENTRIES = 32
MAX_BYTES = 256_000


@dataclass(frozen=True)
class Proposal:
    base: Ref  # The owner's original revision
    result: Ref  # Provenance only. The worker may have been swept.
    summary: str
    name: str
    root: str | None = None
    snapshot: str | None = None

    @property
    def tip(self) -> Ref:
        return Ref.at_tag(self.name, self.snapshot or self.result.commit)


@dataclass(frozen=True)
class Review:
    proposal: Proposal
    target: Ref  # The owner's revision at review time
    changes: StateChanges
    decision: str | None = None


def describe(store: Store, base: Ref, tip: Ref) -> StateChanges:
    # Example policy. Refuse the entire change rather than silently
    # dropping cache edits or reviewing a truncated list of files.
    delta = store.changes(base, tip, max_entries=MAX_ENTRIES, max_bytes=MAX_BYTES)
    if delta.cache or not delta.files:
        raise ValueError("Expected a nonempty file change without cache edits")
    return delta


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def project_files(delta: StateChanges, root: str) -> tuple[FileChange, ...]:
    """Select project files before charging the review budget for their contents."""
    if delta.cache:
        raise ValueError("Proposals cannot include cache edits")
    files = tuple(f for f in delta.files if _within(f.path, root))
    if not files:
        raise ValueError(f"No file changes under project root {root}")
    # Reuse the exact stored size for a project-only answer. For a mixed
    # answer bound copying now, then check the projected snapshot in describe().
    size = (
        delta.stored_bytes
        if files == delta.files
        else sum(f.size or 0 for f in files if f.change != "metadata")
    )
    if len(files) > MAX_ENTRIES or size > MAX_BYTES:
        raise ValueError("Project changes exceed the proposal limits")
    return files


@contextmanager
def _snapshot(store: Store, base: Ref, result: Ref, root: str | None):
    if root is None:
        delta = describe(store, base, result)
        yield delta, delta.theirs
        return

    # changes reads metadata, not the delegate's potentially large scratch files.
    delta = store.changes(base, result)
    files = project_files(delta, root)
    if files == delta.files:
        yield delta, delta.theirs
        return

    # Start at the original fork point, without the owner's conversation.
    # Apply on the provider to bypass ws-git authoring ignores and exclude
    # even changes to directory metadata above the root.
    name = "proposal-" + uuid4().hex
    staged = store.fork(
        delta.base.session, name, at=delta.base.commit, inherit="fresh", root=root
    )
    try:
        with staged:
            outcome = staged.provider.apply(
                delta.base.commit,
                delta.theirs.commit,
                paths=[root],
                ignore=lambda path: not _within(path, root),
            )
            if outcome.conflicts or not outcome.commit:
                raise ValueError("Could not freeze project changes")
            scoped = describe(store, delta.base, Ref(name, outcome.commit))
            if scoped.files != files:
                raise ValueError("Frozen project changes differ from the delegate")
            yield scoped, delta.theirs
    finally:
        store.delete(name)


def offer(
    store: Store,
    base: Ref,
    result: Ref,
    summary: str,
    *,
    root: str | None = None,
    _ledger: str | None = None,
    _before_pin: Callable[[Proposal], None] | None = None,
) -> Proposal:
    """Pin the whole answer by default, or just its changes under a project root."""
    if base.tag or base.path or result.path:
        raise ValueError("Expected an owner session and whole revisions")
    with _snapshot(store, base, result, root) as (delta, source):
        namespace = f"forge/{_ledger}/" if _ledger is not None else ""
        name = PREFIX + namespace + uuid4().hex
        info = dict(base=str(delta.base), result=str(source), summary=summary)
        snapshot = None
        if root is not None:
            snapshot = delta.theirs.commit
            info.update(root=root, snapshot=snapshot)
        item = Proposal(delta.base, source, summary, name, root, snapshot)
        if _before_pin:
            _before_pin(item)
        store.tags.add(delta.theirs, name, info=info)
        return item


def proposal(tag):
    row = tag.info
    # A tag and its optional metadata can be read on opposite sides of
    # concurrent deletion. Missing metadata never authenticates a pin.
    if not isinstance(row, dict):
        raise ValueError("Proposal is closed or changed")
    item = Proposal(
        Ref.parse(row["base"]),
        Ref.parse(row["result"]),
        row["summary"],
        tag.name,
        row.get("root"),
        row.get("snapshot"),
    )
    if tag.id != item.tip.commit:
        raise ValueError("Proposal tag changed")
    return item


def pending(store: Store, session: str) -> list[Proposal]:
    """Discover offers even if the inbox is disabled or already read."""
    return [
        item
        for name, tag in store.tags.list_info().items()
        if name.startswith(PREFIX) and (item := proposal(tag)).base.session == session
    ]


def require_open(store, item):
    tag = store.tags.info(item.name)
    if not item.name.startswith(PREFIX) or tag is None or proposal(tag) != item:
        raise ValueError("Proposal is closed or changed")


def notify(store: Store, item: Proposal):
    """Optional passive transport. Never use a message as approval."""
    require_open(store, item)
    # Do not deliver a stale offer to a different session reusing this ID.
    describe(store, item.base, item.tip)
    store.inbox(item.base.session).put(
        f"{item.name} against {item.base}\n{item.summary}",
        id=item.name,
        kind="event",
        label="proposed change",
        passive=True,
        hold=True,
    )


def review(owner: Workspace, item: Proposal) -> Review:
    if owner.session != item.base.session or owner.frozen or owner.uncommitted:
        raise ValueError("Open the intended owner at a clean revision")
    require_open(owner.store, item)
    target = owner.ref
    return Review(item, target, describe(owner.store, item.base, item.tip))


def accept(owner: Workspace, reviewed: Review) -> str | None:
    """Explicit host decision. Refuse a race, leave conflicts for revision."""
    item = reviewed.proposal
    if owner.session != item.base.session or reviewed.target.session != owner.session:
        raise ValueError("Wrong owner")
    require_open(owner.store, item)
    info = {"proposal": item.name, "source": str(item.result)}
    if reviewed.decision:
        info["decision"] = reviewed.decision
    return owner.land(
        item.base,
        item.tip,
        expect_head=reviewed.target,
        info=info,
    )


def close(store: Store, item: Proposal, *, inbox: Inbox | None = None):
    """Release retention on decline, supersession or after recording acceptance."""
    require_open(store, item)
    if inbox is not None:
        inbox.withdraw(item.name)
    store.tags.delete(item.name)
