"""Workspace tools, defined once (shared by every harness adapter).

Every harness that hands a model a nontainer workspace offers the same
tools: ``terminal``, ``file_write``, ``file_edit``, ``view_image``, and,
depending on the session, ``run_python``, ``test_app`` and ``sessions``.
A :class:`Toolset` is the one definition of them: what each is called,
what its description says, what it takes, and what a call does and
returns, in terms no harness owns.

An adapter does two things with it. It wraps each tool in the callable
its framework introspects: agno and FastMCP both derive a tool's schema
from a Python signature, so each keeps a thin typed wrapper whose body
is one call into the toolset. And it maps a :class:`ToolOutput` onto its
own result shape (a string, an agno ``ToolResult`` with images, a list
of MCP content blocks). A loop that takes schemas directly reads
:attr:`Tool.parameters` and calls :attr:`Tool.call`.

The toolset holds one ``threading.Lock`` that fences each call's work
around the workspace, so an adapter running tools on several threads
gets the same serialization from every wrapper. The workspace enforces
its own single-writer rule beneath it; the fence also covers the reads
around a call (a screenshot read back after ``test_app``). ``sessions``
calls take no fence: the helper serializes its own job table, and a
``wait=true`` ask would otherwise stall every other tool for as long as
the delegate runs.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import posixpath
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from ..workspace import Workspace
from .render import (
    FILE_EDIT_DESCRIPTION,
    FILE_WRITE_DESCRIPTION,
    VIEW_IMAGE_DESCRIPTION,
    ToolsMode,
    python_description,
    render_python,
    render_terminal,
    resolve_tools_mode,
    terminal_description,
)

if TYPE_CHECKING:
    from ..calls import Landing
    from ..calltable import CallState, CallTable, LiveCall

__all__ = ["Tool", "ToolImage", "ToolOutput", "Toolset"]

_logger = logging.getLogger(__name__)

T = TypeVar("T")

Calls = Literal["in_place", "fork"]


@dataclass(frozen=True)
class ToolImage:
    """An image a tool call returns for the model to see."""

    data: bytes
    format: str
    """``png``, ``jpeg``, ``gif`` or ``webp``."""
    source: str | None = None
    """The workspace path the image was read from, when it was."""


@dataclass(frozen=True)
class ToolOutput:
    """What a tool call returns, in no harness's terms.

    ``text`` is what the model reads. ``is_error`` says the call did not
    come out as asked: a failed edit, an image that could not be read, a
    command that exited non-zero, python that raised, a ``test_app`` run
    that was refused, could not load the app, or had a check fail. The
    text says so either way; the flag is for a harness that marks failed
    calls (an event stream, a transcript), not for the model.
    """

    text: str
    images: tuple[ToolImage, ...] = ()
    written: str | None = None
    """The workspace path this call wrote, when writing a file was the
    call's point (``file_write``), so a harness can hand the client a
    link to it."""
    is_error: bool = False


@dataclass(frozen=True)
class Tool:
    """One tool: its name, the description a model reads, a JSON Schema
    for its arguments, and the call."""

    name: str
    description: str
    parameters: Mapping[str, Any] = field(hash=False)
    call: Callable[..., ToolOutput] = field(hash=False)

    async def acall(self, **arguments: Any) -> ToolOutput:
        """The call on a worker thread, so an event loop stays free for
        as long as the tool runs."""
        return await asyncio.to_thread(self.call, **arguments)


def _stopped_by_interrupt(
    workspace: Workspace, cancelled: Callable[[], bool] | None
) -> Callable[[], bool] | None:
    """``cancelled``, also answering true once the workspace's runtime
    has been interrupted since now. Counted from here, before the call
    waits for the toolset's lock, so a stop that comes while the call
    waits behind another still stops it."""
    runtime = workspace.runtime
    start = getattr(runtime, "interrupts", None)
    if start is None:
        return cancelled

    def stopped() -> bool:
        if runtime.interrupts != start:
            return True
        return cancelled is not None and bool(cancelled())

    return stopped


def _takes_cancel(apps: Any, cancelled: Any) -> bool:
    """Whether to hand ``apps.test_app`` a ``cancelled`` check: there is
    one, and the method takes it. An embedder's own ``apps`` (one that
    forwards runs to a worker) is only required to take ``actions``,
    ``viewport`` and ``bind``, so an object that takes nothing more is
    called as before."""
    if cancelled is None:
        return False
    try:
        params = inspect.signature(apps.test_app).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "cancelled" or p.kind is p.VAR_KEYWORD for p in params)


def _landing_note(landing: "Landing | None", live: "LiveCall") -> str:
    """What the agent reads about a call that was stopped, or a forked
    call whose change did not land; nothing for one that landed or ran
    in place to its end."""
    if live.killed:
        dropped = (
            " Nothing it changed was applied to the workspace."
            if landing is not None
            else ""
        )
        return f"\n[call {live.id} was stopped (ws-ps kill).{dropped}]"
    if landing is None or landing.landed:
        return ""
    why = (
        f"{', '.join(landing.conflicts)} changed in the workspace since the call began"
        if landing.conflicts
        else landing.reason
    )
    return (
        f"\n[this call's changes were NOT applied to the workspace: {why}. "
        f"They are kept on session {landing.kept}.]"
    )


def _finish(live: "LiveCall", landing: "Landing | None", out: ToolOutput) -> ToolOutput:
    """Record in the call table how a call ended, with the result the
    agent reads, and return that result."""
    state: CallState
    if live.killed:
        state = "killed"
    elif landing is not None and landing.kept is not None:
        state = "kept"
    else:
        state = "done"
    try:
        live.finish(
            state,
            output=out.text,
            error=out.is_error,
            commit=landing.commit if landing is not None else None,
            kept=landing.kept if landing is not None else None,
        )
    except Exception:  # noqa: BLE001 - the record is bookkeeping; the call ran
        _logger.warning("tools: recording call %s's end failed", live.id, exc_info=True)
    return out


def _cwd_note(ended: str | None, cwd: str | None, root: str) -> str:
    """A line for a call that ended in another directory than it
    started in: the next call won't start there."""
    if ended is None:
        return ""
    started = posixpath.normpath(posixpath.join(root, cwd or root))
    if ended == started:
        return ""
    return f"\n[cwd isn't kept between calls: the next one starts at {root}]"


def _object(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required}


_STRING = {"type": "string"}
_OBJECT = {"type": "object", "additionalProperties": True}

_PARAMETERS: dict[str, dict[str, Any]] = {
    "terminal": _object({"command": _STRING, "cwd": _STRING}, ["command"]),
    "file_write": _object({"path": _STRING, "content": _STRING}, ["path", "content"]),
    "file_edit": _object(
        {
            "path": _STRING,
            "old_string": _STRING,
            "new_string": _STRING,
            "replace_all": {"type": "boolean"},
        },
        ["path", "old_string", "new_string"],
    ),
    "view_image": _object({"path": _STRING}, ["path"]),
    "run_python": _object({"code": _STRING, "cwd": _STRING}, ["code"]),
    # Lists and objects are also accepted as JSON strings: models send
    # them that way often enough that refusing one on the schema would
    # cost a turn the coercion below never needed to.
    "test_app": _object(
        {
            "actions": {"anyOf": [{"type": "array", "items": _OBJECT}, _STRING]},
            "viewport": {"anyOf": [_STRING, _OBJECT]},
            "bind": {"anyOf": [_OBJECT, _STRING, {"type": "null"}]},
        },
        ["actions"],
    ),
    "sessions": _object(
        {
            "action": _STRING,
            "task": _STRING,
            "name": _STRING,
            "paths": {
                "anyOf": [
                    {"type": "array", "items": _STRING},
                    _STRING,
                    {"type": "null"},
                ]
            },
            "inherit": _STRING,
            "fork_from": _STRING,
            "resume": _STRING,
            "wait": {"type": "boolean"},
        },
        ["action"],
    ),
}


class Toolset:
    """The tools one workspace offers, and their calls.

    ``tools`` picks the exposure (``"auto"``: a ``run_python`` tool only
    when the python environment has cache or host objects; see
    ``resolve_tools_mode``). ``apps`` (an ``AppRuntime``) adds
    ``test_app``. ``sessions`` (a ``SessionRunner`` or a built
    ``nontainer.sessions.Sessions``) adds ``sessions``; a runner builds
    a helper the toolset holds as :attr:`sessions`. ``vision`` says
    whether the model takes images: without it there is no
    ``view_image``, and ``test_app`` returns its screenshots as paths
    only. The primers extend the terminal and python descriptions.
    ``inbox`` is the one a helper built from a runner puts its answers
    into as they land (``Sessions(inbox=)``).

    ``calls="fork"`` runs each ``terminal`` and ``run_python`` call on a
    fork of the workspace and lands its change when the call ends (see
    :mod:`nontainer.calls`), so the workspace's lock is held only to
    start and to land a call, not for as long as it runs. A call whose
    change no longer applies when it ends is not applied; its result
    says so and where the change is kept, and is marked an error. A
    workspace that can't fork its calls, and a terminal command that
    names ``ws-git``, run in place as with the default ``"in_place"``.

    Every ``terminal`` and ``run_python`` call is recorded in
    ``call_table`` (:mod:`nontainer.calltable`; in memory unless given,
    ``store.calls(session)`` for one every process sees), as the
    :attr:`call_table` the workspace's ``ws-ps`` verb reads and a host's
    stop button calls. A killed call's result says it was stopped; one
    that ran on a fork lands nothing.
    """

    def __init__(
        self,
        workspace: Workspace,
        *,
        tools: ToolsMode = "auto",
        apps: Any = None,
        sessions: Any = None,
        terminal_primer: str | None = None,
        python_primer: str | None = None,
        vision: bool = True,
        inbox: Any = None,
        calls: Calls = "in_place",
        call_table: "CallTable | None" = None,
    ) -> None:
        from ..calltable import CallTable

        if calls not in ("in_place", "fork"):
            raise ValueError(f"calls must be 'in_place' or 'fork': {calls!r}")
        self.workspace = workspace
        self.calls = calls
        self.call_table: CallTable = (
            call_table if call_table is not None else CallTable(store=workspace.store)
        )
        self.call_table.attach(workspace)
        self.lock = threading.Lock()
        self.apps = apps
        self.vision = vision
        self.split = resolve_tools_mode(workspace, tools) == "split"

        self.sessions: Any = None
        if sessions is not None:
            from ..sessions import Sessions

            self.sessions = (
                sessions
                if isinstance(sessions, Sessions)
                else Sessions(workspace, sessions, inbox=inbox)
            )

        apps_config = apps.config if apps is not None else None
        descriptions = {
            "terminal": terminal_description(
                workspace,
                split=self.split,
                apps=apps_config,
                primer=terminal_primer,
                python_primer=None if self.split else python_primer,
            ),
            "file_write": FILE_WRITE_DESCRIPTION,
            "file_edit": FILE_EDIT_DESCRIPTION,
            "view_image": VIEW_IMAGE_DESCRIPTION,
        }
        if self.split:
            descriptions["run_python"] = python_description(
                workspace, apps=apps_config, primer=python_primer
            )
        if apps is not None:
            from .render import test_app_description

            descriptions["test_app"] = test_app_description(workspace)
        if self.sessions is not None:
            from .render import SESSIONS_DESCRIPTION

            descriptions["sessions"] = SESSIONS_DESCRIPTION
        self._descriptions = descriptions

    # ------------------------------------------------------------------
    # the set
    # ------------------------------------------------------------------

    def tools(self) -> list[Tool]:
        """The tools this workspace offers, in a stable order."""
        calls: dict[str, Callable[..., ToolOutput]] = {
            "terminal": self.terminal,
            "file_write": self.file_write,
            "file_edit": self.file_edit,
        }
        if self.vision:
            calls["view_image"] = self.view_image
        if self.split:
            calls["run_python"] = self.run_python
        if self.apps is not None:
            calls["test_app"] = self.test_app
        if self.sessions is not None:
            calls["sessions"] = self.sessions_action
        return [
            Tool(name, self._descriptions[name], _PARAMETERS[name], call)
            for name, call in calls.items()
        ]

    def description(self, name: str) -> str:
        """The description of the tool called ``name``."""
        return self._descriptions[name]

    # ------------------------------------------------------------------
    # the calls
    # ------------------------------------------------------------------

    def _on(
        self,
        tool: str,
        command: str,
        work: Callable[[Workspace], T],
        *,
        in_place: bool = False,
    ) -> "tuple[T, Landing | None, LiveCall]":
        """``work`` against the workspace; with ``calls="fork"``, against
        a fork of it whose change lands when the work ends, unless the
        workspace can't fork or ``in_place`` says this call can't. The
        call is recorded in the call table as ``tool`` running
        ``command``; the caller finishes the row it returns
        (:func:`_finish`). A call that raises is finished here, as
        failed."""
        from ..calls import run_forked, run_in_place, scratch_name, unforkable

        ws = self.workspace
        fork = self.calls == "fork" and not in_place and unforkable(ws) is None
        live = self.call_table.start(
            tool, command, fork=scratch_name(ws) if fork else None
        )
        try:
            if fork:
                value, landing = run_forked(ws, tool, work, live=live)
                return value, landing, live
            return run_in_place(ws, work, live=live), None, live
        except BaseException as e:
            try:
                live.finish("failed", output=f"{type(e).__name__}: {e}", error=True)
            except Exception:  # noqa: BLE001 - the call's own error is the one to raise
                _logger.warning(
                    "tools: recording call %s's failure failed", live.id, exc_info=True
                )
            raise

    def terminal(self, command: str, cwd: str | None = None) -> ToolOutput:
        """Run a shell script in the persistent workspace, starting at
        ``cwd`` (default: the workspace root). A ``cd`` lasts for the
        call only."""
        from ..calls import names_ws_git

        root = self.workspace.root
        with self.lock:
            result, landing, live = self._on(
                "terminal",
                command,
                lambda ws: ws.terminal(command, cwd=cwd or root),
                in_place=names_ws_git(command),
            )
        note = _landing_note(landing, live)
        return _finish(
            live,
            landing,
            ToolOutput(
                render_terminal(result) + _cwd_note(result.cwd, cwd, root) + note,
                is_error=result.exit_code != 0 or bool(note),
            ),
        )

    def file_write(self, path: str, content: str) -> ToolOutput:
        """Write a file in the workspace."""
        with self.lock:
            written = self.workspace.files.write(path, content)
        return ToolOutput(
            f"wrote {written.path} ({written.size} bytes)", written=written.path
        )

    def file_edit(
        self,
        path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> ToolOutput:
        """Exact-string replacement in a workspace file."""
        from ..errors import WorkspaceError

        with self.lock:
            try:
                out = self.workspace.files.edit(
                    path, old_string, new_string, replace_all=replace_all
                )
            except WorkspaceError as e:
                return ToolOutput(f"edit failed: {e}", is_error=True)
        if out.mode == "already_applied":
            return ToolOutput(f"no-op: replacement already present in {path}")
        note = "" if out.mode == "exact" else f" (matched via {out.mode})"
        return ToolOutput(f"replaced {out.count} occurrence(s) in {path}{note}")

    def view_image(self, path: str) -> ToolOutput:
        """View an image file from the workspace."""
        from .render import read_workspace_image

        with self.lock:
            try:
                data, fmt = read_workspace_image(self.workspace, path)
            except ValueError as e:
                return ToolOutput(f"view_image failed: {e}", is_error=True)
        return ToolOutput(
            f"{path} ({fmt}, {len(data)} bytes)",
            images=(ToolImage(data, fmt, source=path),),
        )

    def run_python(self, code: str, cwd: str | None = None) -> ToolOutput:
        """Run Python in the sandboxed workspace environment, starting at
        ``cwd`` (default: the workspace root). An ``os.chdir`` lasts for
        the call only.

        The result reports the ``ui = {...}`` artifacts the call saved,
        and files it wrote into the ui directory itself, which agents
        predictably do (``fig.write_json(...)``, ``savefig``) instead of
        assigning to ``ui``: without a note those display nowhere.
        """
        from ..ui import materialize_ui, ui_root
        from .render import artifacts_note

        def work(ws: Workspace) -> tuple[Any, list[Any], list[str]]:
            ui_dir = ui_root(ws)
            try:
                ui_before = set(ws.files.fs.list(ui_dir))
            except Exception:
                ui_before = set()
            # the agent sees the call's text and its ui; the rest of the
            # namespace is for host callers, and stays in the worker
            result = ws.run_python(code, keep=("ui",), cwd=cwd or root)
            # run_python has already materialized ``ui``, so the value
            # here is an ArtifactPath and this pass adds only the names
            artifacts, problems = materialize_ui(ws, result.namespace.get("ui"))
            try:
                ui_after = set(ws.files.fs.list(ui_dir))
            except Exception:
                ui_after = set()
            claimed = {p for _, p in artifacts}
            for fname in sorted(ui_after - ui_before):
                path = f"{ui_dir}/{fname}"
                if path not in claimed and ws.files.fs.isfile(path):
                    artifacts.append((fname, path))
            return result, artifacts, problems

        root = self.workspace.root
        with self.lock:
            (result, artifacts, problems), landing, live = self._on(
                "run_python", code, work
            )
        text = render_python(result)
        text += artifacts_note(artifacts)
        text += _cwd_note(result.cwd, cwd, root)
        # Problems from both passes, each once: run_python's own (the
        # 8MB cap and its remediation) would otherwise vanish from the
        # result the agent reads.
        seen = set()
        for problem in (*result.ui_problems, *problems):
            if problem not in seen:
                seen.add(problem)
                text += f"\n[ui note: {problem}]"
        note = _landing_note(landing, live)
        return _finish(
            live,
            landing,
            ToolOutput(text + note, is_error=bool(result.error) or bool(note)),
        )

    def test_app(
        self,
        actions: Any,
        viewport: Any = "desktop",
        bind: Any = None,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> ToolOutput:
        """Verify the app headlessly.

        ``actions``, ``viewport`` and ``bind`` may each arrive as JSON
        strings; they are coerced before anything runs. ``cancelled`` is
        the harness's, never the model's: asked while the run goes, a
        true answer stops it, and the call returns once the run's page
        is closed and its requests are answered. It must answer promptly
        (see ``DriveSpec.cancelled``).

        The run also stops when the workspace's runtime is interrupted
        after the call began (``ws.runtime.interrupt()``), which is how a
        host stops the turn a tool call is running in. An interrupt stops
        sandboxed code, and a browser run is none, so the run watches
        ``Runtime.interrupts`` for it."""
        from ..apps import render_test_app
        from ..apps.testapp import coerce_actions, coerce_bind, coerce_viewport

        if self.apps is None:
            raise RuntimeError("test_app needs an AppRuntime (Toolset(apps=...))")
        if cancelled is not None and not callable(cancelled):
            raise TypeError("cancelled must be a callable answering whether to stop")
        stopped = _stopped_by_interrupt(self.workspace, cancelled)
        try:
            actions = coerce_actions(actions)
            viewport = coerce_viewport(viewport)
            binding = coerce_bind(bind)
        except ValueError as e:
            return ToolOutput(f"test_app failed: {e}", is_error=True)
        with self.lock:
            try:
                stop = (
                    {"cancelled": stopped} if _takes_cancel(self.apps, stopped) else {}
                )
                result = self.apps.test_app(
                    actions, viewport=viewport, bind=binding, **stop
                )
            except ValueError as e:
                return ToolOutput(f"test_app failed: {e}", is_error=True)
            shots = (
                tuple(
                    ToolImage(self.workspace.files.fs.read(p), "png", source=p)
                    for p in result.screenshots
                )
                if self.vision
                else ()
            )
        return ToolOutput(render_test_app(result), images=shots, is_error=not result.ok)

    def sessions_action(
        self,
        action: str,
        task: str = "",
        name: str = "",
        paths: Any = None,
        inherit: str = "",
        fork_from: str = "",
        resume: str = "",
        wait: bool = False,
    ) -> ToolOutput:
        """Delegate to a fork of this session, and read it back."""
        from ..sessions import run_action

        if self.sessions is None:
            raise RuntimeError("sessions needs a runner (Toolset(sessions=...))")
        return ToolOutput(
            run_action(
                self.sessions,
                action,
                task=task,
                name=name,
                paths=paths,
                inherit=inherit,
                fork_from=fork_from,
                resume=resume,
                wait=wait,
            )
        )
