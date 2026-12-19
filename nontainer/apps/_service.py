"""Private bounded service dispatch across isolated app workers."""

from __future__ import annotations

import json
import logging
import math
import re
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from threading import BoundedSemaphore, Event, Lock, Thread
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlencode

from ..host_objects import HostObject
from ..runtime import Runtime
from ..workspace import Workspace
from .contract import Request
from .dispatch import AppRuntime, AppsConfig

_log = logging.getLogger(__name__)
_QUERY_BYTES = 8192
_BODY_BYTES = 1 << 20
_ROUTE = re.compile(r"(GET|POST|PUT|PATCH|DELETE) /api/[A-Za-z0-9][A-Za-z0-9_-]*")


class Binding(Protocol):
    @property
    def source(self) -> str: ...

    @property
    def routes(self) -> tuple[str, ...]: ...


class Target(Protocol):
    @property
    def session(self) -> str: ...

    @property
    def commit(self) -> str: ...

    @property
    def bindings(self) -> Mapping[str, Binding]: ...


@dataclass(frozen=True)
class ServiceCall:
    """Host-only information for opening the checked provider revision."""

    origin: str
    caller: str
    source: str
    target: str
    commit: str
    bindings: Mapping[str, Binding]
    route: str
    deadline: float


class ServiceError(RuntimeError):
    """A provider returned a non-success HTTP status."""

    def __init__(self, status: int):
        self.status = status
        super().__init__(f"service request failed (HTTP {status})")


class ServiceStub:
    """Raise in the caller's worker. The transport carries plain data."""

    ServiceError = ServiceError

    def __init__(self, remote: Any):
        self._remote = remote

    def get(self, local: str, path: str, params: dict[str, str] | None = None) -> Any:
        return self._call("GET", local, path, None, params)

    def post(self, local: str, path: str, body: Any = None, params=None) -> Any:
        return self._call("POST", local, path, body, params)

    def put(self, local: str, path: str, body: Any = None, params=None) -> Any:
        return self._call("PUT", local, path, body, params)

    def patch(self, local: str, path: str, body: Any = None, params=None) -> Any:
        return self._call("PATCH", local, path, body, params)

    def delete(self, local: str, path: str, body: Any = None, params=None) -> Any:
        return self._call("DELETE", local, path, body, params)

    def _call(self, method, local, path, body, params):
        status, value = self._remote.request(
            method, local, path, body, {} if params is None else params
        )
        if status == "ok":
            return value
        if status == "http":
            raise ServiceError(value)
        if status == "mixed_query":
            raise ValueError("Choose either a query string or params")
        if status == "missing":
            raise LookupError("unknown service or route")
        if status == "denied":
            raise PermissionError("service unavailable")
        if status == "timeout":
            raise TimeoutError("service deadline exceeded, outcome unknown")
        if status == "cycle":
            raise RuntimeError("service cycle")
        if status == "limit":
            raise RuntimeError("service call limit exceeded")
        if status == "busy":
            raise RuntimeError("service busy")
        if status == "cancelled":
            raise RuntimeError("service cancelled, outcome unknown")
        raise RuntimeError("service request failed")


class _Refused(Exception):
    """Internal status. Never include provider text."""


class _Chain:
    """One top-level call and its descendants, never shared by sibling roots."""

    def __init__(
        self, deadline: float, count: int, interrupted: Callable[[], int] | None
    ):
        self.deadline = deadline
        self.remaining = count
        self._interrupted = interrupted
        self._start = interrupted() if interrupted else None
        self._chain_lock = Lock()
        self._active: set[Runtime] = set()

    def exhausted(self) -> bool:
        with self._chain_lock:
            if self.remaining == 0:
                return True
            self.remaining -= 1
            return False

    def stopped(self) -> str | None:
        if self._interrupted and self._interrupted() != self._start:
            return "cancelled"
        if time.monotonic() >= self.deadline:
            return "timeout"
        return None

    @contextmanager
    def track(self, runtime: Runtime) -> Iterator[None]:
        with self._chain_lock:
            self._active.add(runtime)
        try:
            yield
        finally:
            with self._chain_lock:
                self._active.remove(runtime)

    @contextmanager
    def watch(self) -> Iterator[None]:
        """Runtime.interrupt only reaches its own active workers. Repeat
        until unwind to cover a worker still starting at cancellation."""
        if self._interrupted is None:
            yield
            return
        done = Event()

        def monitor():
            while not done.wait(0.02):
                if self.stopped() == "cancelled":
                    with self._chain_lock:
                        active = tuple(self._active)
                    for runtime in active:
                        runtime.interrupt()

        thread = Thread(target=monitor, name="service-interrupt", daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()


_Capture = Mapping[str, Binding] | Callable[[], Mapping[str, Binding]]
_Resolve = Callable[[str, Binding, str], AbstractContextManager[Target]]
_Open = Callable[[ServiceCall, HostObject], AbstractContextManager[Workspace]]


def services_object(
    caller: str,
    bindings: _Capture,
    resolve: _Resolve,
    open_provider: _Open,
    slots: BoundedSemaphore,
    timeout: float = 5.0,
    *,
    max_depth: int = 4,
    max_calls: int = 32,
    interrupted: Callable[[], int] | None = None,
) -> HostObject:
    """Build the services entry for a consumer's PythonConfig.

    Supply a captured binding map or a reader that never takes the calling
    workspace's lock. Resolve holds a checked revision through dispatch.
    The opener supplies a distinct frozen process workspace with the target's
    own resources, the original environment and scope, and the supplied child
    host object as services. Share slots across all callers.
    """
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be positive and finite")
    if any(type(n) is not int or n < 1 for n in (max_depth, max_calls)):
        raise ValueError("max_depth and max_calls must be positive integers")
    return HostObject(
        _Calls(
            (caller,),
            bindings,
            resolve,
            open_provider,
            slots,
            timeout,
            max_depth,
            max_calls,
            interrupted,
        ),
        stub=ServiceStub,
    )


@dataclass(frozen=True)
class _Calls:
    _path: tuple[str, ...]
    _bindings: _Capture
    _resolve: _Resolve
    _open: _Open
    _slots: BoundedSemaphore
    _timeout: float
    _depth: int
    _count: int
    _interrupted: Callable[[], int] | None
    _chain: _Chain | None = None

    def request(
        self, method: str, local: str, path: str, body: Any, params: dict[str, str]
    ) -> tuple[str, Any]:
        start = time.monotonic()
        # Split only the query. Never normalize a URL into a permitted path,
        # or include the query in the route, provider lookup or service log.
        if not isinstance(path, str):
            return "missing", None
        path, _, query = path.partition("?")
        route = f"{method} {path}"
        if not _ROUTE.fullmatch(route) or "#" in query:
            return "missing", None
        if query and params:
            return "mixed_query", None
        chain = self._chain or _Chain(
            start + self._timeout, self._count, self._interrupted
        )
        if len(self._path) > self._depth or chain.exhausted():
            return "limit", None
        if stopped := chain.stopped():
            return stopped, None
        admitted = self._slots.acquire(blocking=False)
        source = commit = None
        status = "failed"
        value: Any = None
        try:
            if not admitted:
                status = "busy"
            else:
                bindings = (
                    self._bindings() if callable(self._bindings) else self._bindings
                )
                binding = bindings.get(local)
                if binding is None or route not in binding.routes:
                    raise _Refused("missing")
                source = binding.source
                if query:
                    # Bound the raw input before parsing, including repeated keys.
                    # Match the app request parser's last nonblank value per key.
                    if len(query) > _QUERY_BYTES or len(query.encode()) > _QUERY_BYTES:
                        raise _Refused("failed")
                    params = dict(parse_qsl(query))
                request = _request(method, path, params, body)
                with self._resolve(self._path[-1], binding, route) as target:
                    commit = target.commit
                    if target.session in self._path:
                        raise _Refused("cycle")
                    call = ServiceCall(
                        self._path[0],
                        self._path[-1],
                        source,
                        target.session,
                        commit,
                        target.bindings,
                        route,
                        chain.deadline,
                    )
                    value = self._dispatch(call, request, chain)
                status = "ok"
        except _Refused as exc:
            status = exc.args[0]
            if status == "http":
                value = exc.args[1]
        except PermissionError:
            status = "denied"
        except TimeoutError:
            status = "timeout"
        except Exception:
            # Never transport exceptions, handler output or tracebacks.
            status = "failed"
        finally:
            if admitted:
                self._slots.release()
            status = chain.stopped() or status
            _log.info(
                "origin=%r caller=%r source=%r route=%r commit=%r status=%s elapsed=%.3f",
                self._path[0],
                self._path[-1],
                source,
                route,
                commit,
                status,
                time.monotonic() - start,
            )
        return status, value if status in ("ok", "http") else None

    def _dispatch(self, call: ServiceCall, request: Request, chain: _Chain) -> Any:
        if chain.stopped():
            raise TimeoutError
        child = replace(
            self,
            _path=(*self._path, call.target),
            _bindings=call.bindings,
            _chain=chain,
        )
        client = HostObject(child, stub=ServiceStub)
        with self._open(call, client) as ws:
            if (
                not ws.frozen
                or ws.session != call.target
                or ws.head != call.commit
                or not ws.runtime.executes
                or ws.runtime.python_config.isolation not in ("process", "kernel")
                # Opening with a root client here would reset the call
                # budget and the path used for cycle detection.
                or ws.runtime.python_config.host_objects.get("services") is not client
            ):
                raise PermissionError
            with chain.track(ws.runtime):
                if self._chain is None:
                    with chain.watch():
                        return _dispatch(ws, request, chain)
                return _dispatch(ws, request, chain)


def _request(method: str, path: str, params: dict[str, str], body: Any) -> Request:
    if len(urlencode(params)) > _QUERY_BYTES:
        raise ValueError
    if body is None:
        return Request(method, path, params=params)
    raw = json.dumps(
        body, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()
    if len(raw) > _BODY_BYTES:
        raise ValueError
    return Request(
        method, path, params, {"content-type": "application/json"}, raw, json.loads(raw)
    )


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError
    return value


def _dispatch(ws: Workspace, request: Request, chain: _Chain) -> Any:
    if chain.stopped():
        raise TimeoutError
    remaining = chain.deadline - time.monotonic()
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
    if not 200 <= response.status < 300:
        raise _Refused("http", response.status)
    if media != "application/json":
        raise RuntimeError
    return json.loads(
        response.content.decode("utf-8"), parse_constant=_finite, parse_float=_finite
    )
