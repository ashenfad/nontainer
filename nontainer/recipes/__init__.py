"""Optional combinations of workspace primitives for embedders.

Use Commons or SharedSkills per viewer. The preview context is independent
of sharing, delegation and any particular approval or testing policy.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from .. import Ref, StateChanges, Store, Workspace

if TYPE_CHECKING:
    from ..commons import Commons as Commons
    from ..shared_skills import SharedSkills as SharedSkills
    from .forge import Forge as Forge

__all__ = ["Commons", "Forge", "SharedSkills", "compose", "preview"]


def compose(*parts: str | None) -> str:
    """Join trusted primer sections in order, skipping None and blank sections.

    Pass only the guidance selected for this session. This does not discover
    tools, read files, or grant permissions. Keep peer content out of primers.
    """
    return "\n".join(part for part in parts if part is not None and part.strip())


def __getattr__(name: str):
    # Neither local previews nor a standalone skill catalog need Commons.
    if name == "Commons":
        from ..commons import Commons

        return Commons
    if name == "SharedSkills":
        from ..shared_skills import SharedSkills

        return SharedSkills
    if name == "Forge":
        from .forge import Forge

        return Forge
    raise AttributeError(name)


@contextmanager
def preview(
    store: Store, target: Ref, changes: StateChanges, **settings: Any
) -> Iterator[Workspace]:
    """Try the exact change on a disposable copy of the target revision.

    Pass store.scratch settings, including the target's root if nondefault.
    Hosts choose test resources. The copy includes stored conversation and
    cache. External side effects are not rolled back. Keep the scratch session
    private to the context and finish its users before leaving it.

    No result is applied to the owner. To accept the original change after
    review, use owner.land(changes.base, changes.theirs, expect_head=target).
    """
    name = "preview-" + uuid4().hex
    scratch = store.scratch(target, name, **settings)
    try:
        with scratch:
            scratch.land(changes.base, changes.theirs)
            yield scratch
    finally:
        store.delete(name)
