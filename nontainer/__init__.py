"""nontainer: a fake little computer for your agent.

Public surface:

    workspace(...)      -- factory; the one-liner entry point
    store(...)          -- the store those sessions live in
    Store               -- open/list/delete sessions, store-scoped tags,
                           publications
    Ref                 -- "session@commit": one exact state, named
    Publication, Version -- a named lineage of published states
    Workspace           -- one session: files + shell + python + cache,
                           versioned; ws.files / ws.index / ws.tags
    Runtime             -- ws.runtime: how code runs against that state
    EnvironmentRunner   -- one disposable project command or check
    PythonConfig        -- what sandboxed code may touch
    Profile             -- a session's world as one value: grants, mounts, ...
    TerminalResult, PythonResult, WriteOutcome, RemoveOutcome, EditOutcome
    FileDescription     -- size and SHA-256 for a frozen file
    WorkspaceProvider   -- the substrate protocol (bring your own)
    Executor            -- the execution protocol (bring your own)
    ExecutionContext, StagedDiff, ViewSpec -- what its methods speak
    SessionRunner       -- the loop seam (AsyncSessionRunner: async def run)
    Job, Answer         -- what a delegation is, and what it says back
    Ask, AskState       -- a follow-up asked of a job, and what became of it
    JobStatus, AnswerStatus -- the words their ``status`` can hold
    Capabilities, CommitInfo, TagInfo, WorkspaceDiff,
    MergeOutcome, WorkspaceStatus
    LayoutMigration     -- store.migrate_layout's report for one session
    errors: WorkspaceError, NotSupportedError, SessionIdError,
            CommitNotFoundError, CommitExpiredError, BookkeepingLost, SessionsError,
            JobRunning, BranchExpired, CacheError, HarvestLost,
            LegacyLayoutError, LegacyDiskStoreError, WorkerSetupError,
            HeadMoved, LandConflict, ChangesTooLarge, TurnInProgress,
            ScopeClosed, CallLost

Extension surfaces (built by the embedder, never assumed present):

    nontainer.sessions.Sessions  -- delegation over one workspace
    nontainer.inbox.Inbox        -- notes delivered with a tool result
    nontainer.calltable.CallTable -- the calls a toolset runs (ws-ps)
    nontainer.wake.Wake          -- what a session does once a turn ends
    nontainer.apps.enable_apps   -- the apps loop

Adapters (optional extras):

    nontainer.adapters.agno  -- WorkspaceTools (agno Toolkit)
    python -m nontainer.adapters.mcp  -- MCP server (stdio)

Maintenance:

    python -m nontainer.migrate  -- move pre-monkeyfs-0.1.10 sessions
                                    onto the current layout
"""

from .artifacts import ArtifactPath, artifact_kind
from .cache import Cache, CacheError
from .editing import EditOutcome
from .environments import EnvironmentContext, EnvironmentScope
from .errors import (
    BookkeepingLost,
    BranchExpired,
    CallLost,
    ChangesTooLarge,
    CommitExpiredError,
    CommitNotFoundError,
    HeadMoved,
    JobRunning,
    LandConflict,
    LegacyDiskStoreError,
    LegacyLayoutError,
    NotSupportedError,
    ScopeClosed,
    SessionIdError,
    SessionsError,
    TurnInProgress,
    WorkerSetupError,
    WorkspaceError,
)
from .migrate import LayoutMigration
from .protocol import (
    SESSION_ID_RE,
    Answer,
    AnswerStatus,
    Ask,
    AskState,
    AsyncSessionRunner,
    Capabilities,
    CommitInfo,
    DrainResult,
    ExecutionContext,
    Executor,
    HarvestLost,
    Job,
    JobStatus,
    MergeOutcome,
    SessionRunner,
    StagedDiff,
    StoreProvider,
    TagInfo,
    ViewSpec,
    WorkspaceDiff,
    WorkspaceProvider,
    WorkspaceStatus,
    validate_session_id,
)
from .runtime import Runtime
from .store import (
    CacheChange,
    FileChange,
    Publication,
    Ref,
    RegistryImport,
    StateChanges,
    Store,
    Version,
    store,
)
from .workspace import (
    AttachmentInfo,
    FileDescription,
    HostObject,
    ModuleGrant,
    Mount,
    Profile,
    PythonConfig,
    PythonResult,
    RemoveOutcome,
    SetupEvent,
    TerminalResult,
    WorkerSetup,
    Workspace,
    WriteOutcome,
    workspace,
)
from .wsenv import EnvironmentRunner

__all__ = [
    "ArtifactPath",
    "artifact_kind",
    "workspace",
    "store",
    "Store",
    "StoreProvider",
    "Ref",
    "Publication",
    "Version",
    "RegistryImport",
    "StateChanges",
    "FileChange",
    "CacheChange",
    "Workspace",
    "Runtime",
    "PythonConfig",
    "EnvironmentContext",
    "EnvironmentScope",
    "EnvironmentRunner",
    "WorkerSetup",
    "SetupEvent",
    "Profile",
    "Mount",
    "HostObject",
    "ModuleGrant",
    "TerminalResult",
    "PythonResult",
    "AttachmentInfo",
    "FileDescription",
    "WriteOutcome",
    "RemoveOutcome",
    "EditOutcome",
    "WorkspaceProvider",
    "Executor",
    "ExecutionContext",
    "DrainResult",
    "StagedDiff",
    "ViewSpec",
    "AsyncSessionRunner",
    "SessionRunner",
    "Ask",
    "AskState",
    "Job",
    "Answer",
    "JobStatus",
    "AnswerStatus",
    "Capabilities",
    "CommitInfo",
    "MergeOutcome",
    "TagInfo",
    "WorkspaceDiff",
    "WorkspaceStatus",
    "SESSION_ID_RE",
    "validate_session_id",
    "Cache",
    "CacheError",
    "WorkspaceError",
    "NotSupportedError",
    "WorkerSetupError",
    "SessionIdError",
    "CommitExpiredError",
    "CommitNotFoundError",
    "BookkeepingLost",
    "SessionsError",
    "JobRunning",
    "BranchExpired",
    "HarvestLost",
    "LegacyLayoutError",
    "LegacyDiskStoreError",
    "TurnInProgress",
    "ScopeClosed",
    "CallLost",
    "HeadMoved",
    "LandConflict",
    "ChangesTooLarge",
    "LayoutMigration",
]
