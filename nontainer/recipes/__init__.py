"""Optional workspace recipes. Importing this package installs no commands."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..commons import Commons as Commons
    from ..shared_skills import SharedSkills as SharedSkills
    from .forge import Forge as Forge

__all__ = ["Commons", "Forge", "SharedSkills", "compose"]


def compose(*parts: str | None) -> str:
    """Join trusted primer sections in order, skipping None and blank sections.

    Pass only the guidance selected for this session. This does not discover
    tools, read files, or grant permissions. Keep peer content out of primers.
    """
    return "\n".join(part for part in parts if part is not None and part.strip())


def __getattr__(name: str):
    # Keep the standalone skill catalog independent of Commons.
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
