"""Wire live Commons bindings to process-isolated app dispatch."""

from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
from threading import BoundedSemaphore
from typing import Any

from ..commons import Commons
from ..environments import EnvironmentContext, environment_scope, select_python
from ..host_objects import HostObject
from ..services import (
    ServiceBinding,
    ServiceClients,
    capture_bindings,
    open_service_workspace,
    resolve_binding,
)
from ..workspace import PythonConfig, Workspace
from ._service import ServiceCall, ServiceStub, services_object
from .dispatch import app_runtime

# All clients in a host compete for capacity. A saturated chain must
# never wait on its own pool. Hosts running multiple stores can separate them.
_DEFAULT_SLOTS = BoundedSemaphore(16)


def with_services(
    python: PythonConfig,
    view: Commons,
    *,
    provider: PythonConfig | None = None,
    slots: BoundedSemaphore = _DEFAULT_SLOTS,
    timeout: float = 5.0,
    max_depth: int = 4,
    max_calls: int = 32,
) -> PythonConfig:
    """Provide `from host import services` to a Commons workspace.

    Use the result as the Python profile in Store.open, mount the same
    view, then call view.register(ws). Factories must select resources by
    ctx.target. The default provider has the same environment factories
    with fresh process grants. Pass a separate process profile if providers
    need different modules or narrower host objects. Keep the view open
    for as long as the workspace and its transient forks can use it.
    """
    if not python.environments:
        raise ValueError("services require environment factories for each target")
    if provider is None:
        provider = PythonConfig(
            isolation="kernel" if python.isolation == "kernel" else "process",
            environments=python.environments,
        )
    if provider.isolation not in ("process", "kernel") or not provider.environments:
        raise ValueError("service providers require process isolation and environments")

    if python.isolation == "kernel" and provider.isolation != "kernel":
        raise ValueError("a kernel-isolated caller requires a kernel-isolated provider")

    @contextmanager
    def resolve(caller: str, binding: ServiceBinding, route: str):
        with closing(view.for_viewer(caller)) as audience:
            with resolve_binding(audience, binding, route) as target:
                yield target

    def client(
        ctx: EnvironmentContext, ws: Workspace, once: ServiceBinding | None = None
    ) -> HostObject:
        @contextmanager
        def open_provider(call: ServiceCall, child: HostObject):
            target = replace(
                ctx,
                target=call.target,
                caller=call.caller,
                revision=call.commit,
                route=call.route,
            )
            config = select_python(provider, target, services=child)
            with closing(
                open_service_workspace(view, call.target, call.commit, config)
            ) as frozen:
                yield frozen

        return services_object(
            ctx.target,
            {"once": once} if once is not None else lambda: capture_bindings(ws),
            resolve,
            open_provider,
            slots,
            timeout,
            max_depth=max_depth,
            max_calls=max_calls,
            interrupted=lambda: ws.runtime.interrupts,
        )

    def test_environment(ws: Workspace) -> str | None:
        # Apps can be enabled after Commons registration. Use the same
        # grant as ws-curl and never expose other host factory names.
        runtime = app_runtime(ws)
        name = runtime.config.test_environment if runtime else None
        return name if name in provider.environments else None

    def call_once(
        ws: Workspace,
        binding: ServiceBinding,
        method: str,
        path: str,
        body: Any,
        environment: str,
    ) -> Any:
        ctx = ws.environment_context
        if ctx is None or ctx.environment != "live" or ctx.route is not None:
            raise ValueError("Service calls require a live workspace")
        if environment != "live" and environment != test_environment(ws):
            raise ValueError(f"unknown test environment {environment!r}")
        lease = (
            nullcontext(ctx.scope)
            if environment == "live"
            else environment_scope(ws, environment)
        )
        with lease as scope:
            selected = replace(ctx, environment=environment, scope=scope)
            calls = client(selected, ws, binding)
            return ServiceStub(calls.obj)._call(method, "once", path, body, None)

    return replace(
        python, _services_factory=ServiceClients(client, test_environment, call_once)
    )
