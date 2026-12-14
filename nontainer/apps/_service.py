"""Private process dispatch probe. Nothing installs this host object by default."""

from __future__ import annotations

import json
import logging
import math
import re
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from threading import BoundedSemaphore
from typing import Any, Protocol
from urllib.parse import urlencode

from ..workspace import Profile, Workspace
from .contract import Request
from .dispatch import AppRuntime, AppsConfig

_log = logging.getLogger(__name__)
_QUERY_BYTES = 8192
_BODY_BYTES = 1 << 20


class Binding(Protocol):
    @property
    def source(self) -> str: ...

    @property
    def routes(self) -> tuple[str, ...]: ...


class ServiceStub:
    """Raise here, in the caller's worker. The transport carries plain data."""

    def __init__(self, remote: Any):
        self._remote = remote

    def get(self, local: str, path: str, params: dict[str, str] | None = None) -> Any:
        status, value = self._remote.get(local, path, {} if params is None else params)
        if status == "ok":
            return value
        if status == "missing":
            raise LookupError("unknown service or route")
        if status == "denied":
            raise PermissionError("service unavailable")
        if status == "timeout":
            raise TimeoutError("service deadline exceeded")
        raise RuntimeError("service request failed")


class ServiceCalls:
    """Capture bindings before entering the caller. Never consult its workspace.

    resolve returns the one authorized commit for this route or None.
    open_reader owns the isolated tree, restricted db and their lifetime.
    Share slots across callers. A view pool limits residency only.
    """

    def __init__(
        self,
        caller: str,
        bindings: Mapping[str, Binding],
        resolve: Callable[[str, str, str], str | None],
        open_reader: Callable[[str, str, str], AbstractContextManager[Workspace]],
        slots: BoundedSemaphore,
        timeout: float = 5.0,
    ):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        self._caller = caller
        self._sources = {
            (local, route): binding.source
            for local, binding in bindings.items()
            for route in binding.routes
        }
        self._resolve = resolve
        self._open_reader = open_reader
        self._slots = slots
        self._timeout = timeout

    def get(self, local: str, path: str, params: dict[str, str]) -> tuple[str, Any]:
        start = time.monotonic()
        deadline = start + self._timeout
        route = f"GET {path}"
        source = self._sources.get((local, route))
        if source is None:
            return "missing", None
        # Even a mistaken host mapping must not turn this into static serving.
        if not re.fullmatch(r"GET /api/[A-Za-z0-9][A-Za-z0-9_-]*", route):
            return "missing", None
        admitted = self._slots.acquire(blocking=False)
        commit = None
        status = "failed"
        value: Any = None
        try:
            if not admitted:
                status = "busy"
            elif len(urlencode(params)) > _QUERY_BYTES:
                status = "oversize"
            else:
                commit = self._resolve(self._caller, source, route)
                if not commit:
                    raise PermissionError
                if time.monotonic() >= deadline:
                    raise TimeoutError
                with self._open_reader(self._caller, source, commit) as ws:
                    request = Request("GET", path, params=params)
                    value = _read(ws, request, deadline)
                    status = "ok"
        except PermissionError:
            status = "denied"
        except TimeoutError:
            status = "timeout"
        except Exception:
            # Never transport reader exceptions, handler output or tracebacks.
            status = "failed"
        finally:
            if admitted:
                self._slots.release()
            elapsed = time.monotonic() - start
            if elapsed >= self._timeout:
                status = "timeout"
            _log.info(
                "caller=%r source=%r route=%r commit=%r status=%s elapsed=%.3f",
                self._caller,
                source,
                route,
                commit,
                status,
                elapsed,
            )
        return status, value if status == "ok" else None


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError
    return value


def _read(ws: Workspace, request: Request, deadline: float) -> Any:
    cfg = ws.runtime.python_config
    if (
        not ws.frozen
        or not ws.runtime.executes
        or ws.runtime.cache_enabled
        or cfg.isolation != "process"
        or Profile.of(ws).mounts
        or cfg.modules
        or cfg.classes
        or cfg.worker_setup is not None
        or cfg.network
        or cfg.policy is not None
        or set(cfg.host_objects) != {"db"}
    ):
        raise PermissionError
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    config = AppsConfig(
        request_deadline=remaining,
        # Let the external deadline stop blocked and busy handlers alike.
        request_timeout=remaining + 1,
        max_response_bytes=_BODY_BYTES,
        max_binary_response_bytes=_BODY_BYTES,
    )
    # App diagnostics include query values, prints and tracebacks.
    response = AppRuntime(ws, config, frozen=True).dispatch(request, log=lambda _: None)
    media = response.content_type.partition(";")[0].strip().lower()
    if not 200 <= response.status < 300 or media != "application/json":
        raise RuntimeError
    return json.loads(
        response.content.decode("utf-8"), parse_constant=_finite, parse_float=_finite
    )
