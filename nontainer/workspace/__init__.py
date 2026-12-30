"""Workspace: the top-level API. One instance == one session's world.

:mod:`.core` holds :class:`Workspace` and the :func:`workspace` factory,
:mod:`.config` what one is opened with, :mod:`.results` what its calls
return, :mod:`.facades` ``ws.files``, ``ws.index`` and ``ws.tags``,
:mod:`.fs` the filesystem wrappers, and :mod:`.tracebacks` how an
error reads to the agent. Everything is importable from here.
"""

from .. import environments, host_objects
from ..host_objects import HostObject
from . import config, facades
from .config import (
    Isolation,
    ModuleGrant,
    Mount,
    Profile,
    PythonConfig,
    SetupEvent,
    WorkerSetup,
    _profile_fields,
    _Settings,
    normalize_root,
)
from .core import Workspace, _state_identity, workspace
from .facades import WorkspaceFiles, WorkspaceIndex, WorkspaceIndexTags, WorkspaceTags
from .fs import _frozen_fs
from .results import (
    AttachmentInfo,
    FileDescription,
    PythonResult,
    RemoveOutcome,
    TerminalResult,
    WriteOutcome,
)
from .tracebacks import _name_script, _render_error, _trim_rendered_traceback

# Annotations in these modules name Workspace and PythonConfig, which
# they import only for type checking: core imports them, so a runtime
# import would cycle. Bound here, once everything is loaded, so that
# typing.get_type_hints resolves them.
config.Workspace = facades.Workspace = host_objects.Workspace = Workspace
environments.Workspace = Workspace
environments.PythonConfig = host_objects.PythonConfig = PythonConfig

__all__ = [
    "AttachmentInfo",
    "FileDescription",
    "HostObject",
    "Isolation",
    "ModuleGrant",
    "Mount",
    "Profile",
    "PythonConfig",
    "PythonResult",
    "RemoveOutcome",
    "SetupEvent",
    "TerminalResult",
    "WorkerSetup",
    "Workspace",
    "WorkspaceFiles",
    "WorkspaceIndex",
    "WorkspaceIndexTags",
    "WorkspaceTags",
    "WriteOutcome",
    "normalize_root",
    "workspace",
    # internal, for the modules that share them
    "_Settings",
    "_frozen_fs",
    "_profile_fields",
    "_name_script",
    "_render_error",
    "_state_identity",
    "_trim_rendered_traceback",
]
