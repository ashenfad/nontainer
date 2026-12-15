"""The apps extra: agent-authored backends + frontends, testable
without a server. Design: docs/apps.md. Dispatch + curl are pure
Python; test_app needs Playwright; the live router needs Starlette.

Usage::

    from nontainer import workspace
    from nontainer.apps import enable_apps

    ws = workspace("user-42")
    runtime = enable_apps(ws)   # registers the `ws-curl` terminal builtin

    # agent writes /app/api/scores.py handlers via its tools, then:
    ws.terminal("ws-curl $APP_ORIGIN/api/scores?limit=3 | jq .")

    # embedders can dispatch directly:
    from nontainer.apps import request
    resp = runtime.dispatch(request("GET", "/api/scores?limit=3"))
"""

from .browser import configure_browser, shutdown_browser
from .clock import (
    AppDiscoveryStats,
    AppScheduleBudget,
    AppScheduleClock,
    AppScheduleDeferral,
    AppScheduleRejected,
    AppScheduleResult,
)
from .contract import (
    Cron,
    HttpError,
    Request,
    Response,
    WireResponse,
    make_request,
    normalize,
)
from .dispatch import (
    DEFAULT_SCRIPT_HOSTS,
    AppRuntime,
    AppsConfig,
    ScheduleDiscoveryError,
    app_runtime,
    enable_apps,
    request,
)
from .driver import AppDriver, DriveReport, DriveSpec
from .libraries import BrowserLibraries, browser_paths
from .schedules import AppScheduleRegistry, AppScheduleRun, AppScheduleStats
from .skill import AppSkill, skill_files, skill_mounts
from .testapp import (
    ActionResult,
    Capture,
    TestAppResult,
    arun_test_app,
    render_test_app,
)


def __getattr__(name):
    # Guest workers can import dispatch without the host store or kvgit.
    if name == "with_services":
        from .services import with_services

        return with_services
    if name == "register_schedule_test":
        from .simulation import register_schedule_test

        return register_schedule_test
    # Lazy: serving needs the optional starlette dependency.
    if name in ("build_router", "mint_token"):
        from . import serve

        return getattr(serve, name)
    raise AttributeError(name)


__all__ = [
    "AppRuntime",
    "AppDiscoveryStats",
    "AppScheduleBudget",
    "AppScheduleClock",
    "AppScheduleDeferral",
    "AppScheduleRegistry",
    "AppScheduleRejected",
    "AppScheduleResult",
    "AppScheduleRun",
    "AppScheduleStats",
    "app_runtime",
    "AppsConfig",
    "BrowserLibraries",
    "browser_paths",
    "AppSkill",
    "skill_files",
    "skill_mounts",
    "DEFAULT_SCRIPT_HOSTS",
    "enable_apps",
    "with_services",
    "register_schedule_test",
    "request",
    "Cron",
    "ScheduleDiscoveryError",
    "Request",
    "Response",
    "HttpError",
    "WireResponse",
    "make_request",
    "normalize",
    "TestAppResult",
    "ActionResult",
    "Capture",
    "AppDriver",
    "DriveSpec",
    "DriveReport",
    "render_test_app",
    "arun_test_app",
    "configure_browser",
    "shutdown_browser",
    "build_router",
    "mint_token",
]
