"""Host-selected resource sets and isolated authoring runtimes.

The profile retains factories. A worker sees only the complete set selected
for its invocation. A scratch ID never selects a database.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Hashable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, TypeVar

from .errors import WorkspaceError

if TYPE_CHECKING:
    from .workspace import PythonConfig, Workspace

T = TypeVar("T")


class EnvironmentScope:
    """A generation of host resources shared until reset or workspace close.

    Use a backing resource's identity as the key. Two aliases to the same
    calendar should see one test calendar. Only the host decides whether
    and how to honor a request to copy from live.
    """

    def __init__(self, *, copy_live: bool = False):
        self._copy_live = copy_live
        self._resources: dict[Hashable, Any] = {}
        self._lock = threading.RLock()
        self._cleanup = ExitStack()
        self._closed = False
        self._leases = 0  # protected by the owning _Scopes lock

    @property
    def copy_live(self) -> bool:
        """True if the caller requested a live snapshot on first use."""
        return self._copy_live

    def resource(
        self,
        key: Hashable,
        factory: Callable[[], T],
        close: Callable[[T], Any] | None = None,
    ) -> T:
        """Create on first use, even under contention. Close once after
        the last invocation releases a retired generation."""
        with self._lock:
            if self._closed:
                raise RuntimeError("environment scope is closed")
            if key not in self._resources:
                value = factory()
                if close is not None:
                    self._cleanup.callback(close, value)
                self._resources[key] = value
            return self._resources[key]

    def _close(self) -> None:
        with self._lock:
            self._closed = True
            self._resources.clear()
        self._cleanup.close()


@dataclass(frozen=True)
class EnvironmentContext:
    """Host-only selection passed to a PythonConfig environment factory."""

    environment: str
    scope: EnvironmentScope
    target: str
    caller: str
    revision: str | None = None
    route: str | None = None


class _Scopes:
    """Owned by a top-level workspace. Tool forks borrow it."""

    def __init__(self, target: str):
        self.live = EnvironmentContext("live", EnvironmentScope(), target, target)
        self._current: dict[str, EnvironmentScope] = {}
        self._lock = threading.Lock()
        self._closed = False

    @contextmanager
    def lease(self, name: str) -> Iterator[EnvironmentScope]:
        with self._lock:
            if self._closed:
                raise RuntimeError("workspace environments are closed")
            if name not in self._current:
                self._current[name] = EnvironmentScope()
            scope = self._current[name]
            scope._leases += 1
        try:
            yield scope
        finally:
            with self._lock:
                scope._leases -= 1
                release = not scope._leases and self._current.get(name) is not scope
            if release:
                scope._close()

    def reset(self, name: str, *, copy_live: bool) -> None:
        if name == "live":
            raise ValueError("cannot reset live resources")
        with self._lock:
            if self._closed:
                raise RuntimeError("workspace environments are closed")
            old = self._current.get(name)
            self._current[name] = EnvironmentScope(copy_live=copy_live)
            release = old is not None and not old._leases
        if release:
            old._close()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            retired = [s for s in self._current.values() if not s._leases]
            self._current.clear()
        with ExitStack() as stack:
            stack.callback(self.live.scope._close)
            for scope in retired:
                stack.callback(scope._close)


@dataclass(frozen=True)
class _Selection:
    config: PythonConfig
    context: EnvironmentContext
    scopes: _Scopes | None
    injected_client: bool = False


_DEFAULT = object()


def select_python(
    config: PythonConfig,
    ctx: EnvironmentContext,
    *,
    services: Any = _DEFAULT,
    _scopes: _Scopes | None = None,
) -> PythonConfig:
    """Select resources before opening the worker. Providers supply their
    own scoped client in services. None explicitly suppresses the client."""
    factory = config.environments.get(ctx.environment)
    if factory is None:
        raise ValueError(f"unknown environment {ctx.environment!r}")
    entries = factory(ctx)
    if not isinstance(entries, Mapping):
        raise TypeError("environment factory must return a host object mapping")
    objects = dict(entries)
    hook = config._services_factory if services is _DEFAULT else None
    if services is not _DEFAULT and services is not None:
        if "services" in objects:
            raise ValueError("environment already supplies 'services'")
        objects["services"] = services
    return replace(
        config,
        host_objects=objects,
        environments={},
        _services_factory=hook,
        _selection=_Selection(
            config, ctx, _scopes, services is not _DEFAULT and services is not None
        ),
    )


def _prepare_python(ws: Workspace, config: PythonConfig) -> PythonConfig:
    """Called once per workspace, before HostObject factories and executor.open."""
    selection = config._selection
    if selection is not None:
        ws._settings = replace(ws._settings, python=selection.config)
        ws._environment_context = selection.context
        ws._environment_scopes = selection.scopes
    elif config.environments or config._services_factory:
        scopes = _Scopes(ws.session)
        ws._owned_scopes = ws._environment_scopes = scopes
        ws._environment_context = scopes.live
        if config.environments:
            config = select_python(config, scopes.live)
    else:
        ws._selected_python = config
        return config
    # A scratch helper may narrow the selected resources. Keep each host
    # object's factory, but leave the invocation-bound service client behind.
    objects = dict(config.host_objects)
    selected = objects.copy()
    if selection is not None and selection.injected_client:
        del selected["services"]
    ws._selected_python = replace(
        config, host_objects=selected, _services_factory=None, _selection=None
    )
    if config._services_factory is not None:
        if "services" in objects:
            raise ValueError("environment already supplies 'services'")
        objects["services"] = config._services_factory(ws._environment_context, ws)
    # Do not expose factories or any other environment to the executor.
    return replace(
        config, host_objects=objects, _services_factory=None, _selection=None
    )


def _borrow_live(ws: Workspace, settings: dict[str, Any]) -> None:
    """A transient tool fork keeps the original session and its test scopes."""
    scopes = ws._environment_scopes
    if scopes is not None:
        config = settings["python"]
        if config.environments:
            settings["python"] = select_python(config, scopes.live, _scopes=scopes)
        else:
            settings["python"] = replace(
                config, _selection=_Selection(config, scopes.live, scopes)
            )


def _test_scopes(ws: Workspace, name: str) -> _Scopes:
    scopes = ws._environment_scopes
    if scopes is None or name not in ws._settings.python.environments or name == "live":
        raise ValueError(f"unknown test environment {name!r}")
    return scopes


@contextmanager
def environment_scope(ws: Workspace, name: str) -> Iterator[EnvironmentScope]:
    """Borrow the selected test resources outside an app invocation.

    A reset during this block affects later calls. This block keeps the
    previous resources until it exits.
    """
    with _test_scopes(ws, name).lease(name) as scope:
        yield scope


def reset_environment(ws: Workspace, name: str, *, copy_live: bool = False) -> None:
    """Start a new test generation. Each backing resource is initialized
    on first use according to its host factory's policy."""
    _test_scopes(ws, name).reset(name, copy_live=copy_live)


@contextmanager
def draft_workspace(
    ws: Workspace, name: str, *, readonly: bool = False, cwd: str | None = None
) -> Iterator[Workspace]:
    """Run a consistent snapshot of the author's tree. Reuse only test
    resources across invocations. Never change the author's head or index."""
    from .calls import (
        _draft_base,
        _temp_directory,
        hold_close,
        let_close,
        scratch_name,
        unforkable,
    )

    config = ws._settings.python
    scopes = _test_scopes(ws, name)
    with ExitStack() as cleanup:
        hold_close(ws)
        cleanup.callback(let_close, ws)
        scope = cleanup.enter_context(scopes.lease(name))
        with ws.lock:
            ws._check_open()
            if why := unforkable(ws, require_autocommit=False):
                raise WorkspaceError(f"cannot capture the draft: {why}")
            store = ws.store
            assert store is not None
            session, base = ws.session, ws.head
            if base is None:
                raise WorkspaceError("a draft needs a versioned workspace head")
            if ws.uncommitted:
                session, base = _draft_base(ws, base, cleanup, tool="app test")
            settings = ws._settings.as_kwargs()
        # A writable scratch tree still must not write into an external mount.
        settings["mounts"] = {
            path: replace(mount, readonly=True)
            for path, mount in settings["mounts"].items()
        }
        ctx = replace(scopes.live, scope=scope, environment=name, revision=base)
        settings["python"] = select_python(config, ctx)
        with _temp_directory():
            if readonly:
                draft = store._frozen_workspace(
                    store._provider_at_commit(session, base), **settings
                )
            else:
                draft = store.scratch(
                    f"{session}@{base}", scratch_name(ws), autocommit=False, **settings
                )
                cleanup.callback(store.delete, draft.session)
        with linked_runtime(ws, draft):
            if cwd is not None:
                # A scratch runtime has a private /tmp and its own working
                # directory. Set both views before collection and execution.
                try:
                    draft.files.fs.chdir(cwd)
                    draft.runtime._fs.chdir(cwd)
                except OSError as exc:
                    raise ValueError(f"cannot enter {cwd}: {exc}") from exc
            yield draft


@contextmanager
def linked_runtime(parent: Workspace, child: Workspace) -> Iterator[Workspace]:
    """Route interruption and drain to an inline worker until it settles.

    Owns and closes the child. The parent retains workers with outstanding
    supervised processes until a later drain can confirm their exit.
    """
    with child:
        parent.runtime._link(child.runtime, interrupt=True)
        try:
            yield child
        finally:
            if child.drain(timeout=0).status in ("confirmed", "unsupported"):
                parent.runtime._unlink(child.runtime)


def _python_note(test: str, tool: str) -> str:
    return (
        f"{tool} uses live resources, including calls through `from host import call`. "
        f"Resetting {test} does not switch Python. Use `ws-curl --env {test}` "
        "to make requests with persistent test data."
    )


def python_environment_note(ws: Workspace, tool: str) -> str:
    command = ws.runtime.commands.get("ws-env")
    if test := getattr(command, "_test_environment", None):
        return "\n\n" + _python_note(test, tool)
    return ""


def register_wsenv(ws: Workspace, test: str, rebind: Callable[..., Any]) -> None:
    """Reset only the workspace's designated test environment."""
    from termish import CommandResult

    from .wsverb import FerrySpec, tag

    usage = f"ws-env reset {test} [--copy-live]"

    note = _python_note(test, "Plain Python")

    def command(ctx: Any) -> Any:
        args = list(ctx.args)
        if args in (["--help"], ["-h"]):
            ctx.stdout.write(
                f"Usage: {usage}\nReset test data across the app and its services. "
                "Start empty, or request a copy of each live database on first use.\n"
                f"{note}\n"
            )
            return
        if args not in (["reset", test], ["reset", test, "--copy-live"]):
            return CommandResult(exit_code=2, stderr=f"usage: {usage}\n")
        copy = len(args) == 3
        reset_environment(ws, test, copy_live=copy)
        choice = "copy live data on first use" if copy else "start empty"
        ctx.stdout.write(f"Reset {test} ({choice}). {note}\n")

    command.__doc__ = usage
    setattr(command, "_test_environment", test)
    ws.runtime.register_command(
        "ws-env", tag(command, FerrySpec(verb="ws-env")), rebind=rebind
    )
