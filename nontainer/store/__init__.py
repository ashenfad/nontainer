"""Store: what outlives a session.

:mod:`.core` holds :class:`Store` and the :func:`store` factory,
:mod:`.publications` the versions an app is served from, :mod:`.refs`
naming a frozen state, and :mod:`.layout` where a store keeps things.
Everything is importable from here.
"""

from .. import protocol
from . import changes, publications, refs
from .changes import CacheChange, FileChange, StateChanges
from .core import Store, store
from .layout import _FROZEN_SETTINGS, KV_ENV, KV_TABLE_ENV, Backend
from .publications import (
    _DEFAULT_PUBLISH_EXCLUDE,
    Publication,
    RegistryImport,
    Version,
    _is_publish_attempt,
    _published_rows,
    _under,
)
from .refs import Ref, StoreTags

# Annotations in publications and refs name Store, which those modules
# import only for type checking: core imports them, so a runtime import
# would cycle. Bound here, once everything is loaded, so that
# typing.get_type_hints resolves them.
changes.Store = publications.Store = refs.Store = Store
protocol.Ref = Ref  # StoreProvider.snapshot names Ref across the same cycle

__all__ = [
    "KV_ENV",
    "KV_TABLE_ENV",
    "Backend",
    "CacheChange",
    "FileChange",
    "Publication",
    "Ref",
    "RegistryImport",
    "StateChanges",
    "Store",
    "StoreTags",
    "Version",
    "store",
    # internal, for the tests that check them
    "_DEFAULT_PUBLISH_EXCLUDE",
    "_FROZEN_SETTINGS",
    "_is_publish_attempt",
    "_published_rows",
    "_under",
]
