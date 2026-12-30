import os
import subprocess
import sys
from pathlib import Path

import pytest
from plain_provider import PlainProvider
from store_process import store_table

from nontainer import Workspace

# agno reports every run to its makers from a background thread unless told
# not to. A test run is nobody's usage, and the thread is the likely cause of a
# teardown that failed with "dictionary changed size during iteration".
os.environ["AGNO_TELEMETRY"] = "false"


@pytest.fixture(scope="module")
def chromium_available():
    """Skip cleanly where the [apps] browser isn't installed. Shared:
    both test_app suites (behavior and page-error frames) need it."""
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    try:
        with sync_playwright() as p:
            b = p.chromium.launch()
            b.close()
    except Exception as e:  # pragma: no cover
        pytest.skip(f"chromium unavailable: {e}")


@pytest.fixture
def plain_ws(tmp_path):
    """A workspace on an unversioned plain directory (tests/plain_provider),
    with the default (stdlib-only) python config."""
    provider = PlainProvider(tmp_path / "ws", session="test-session")
    ws = Workspace(provider)
    yield ws
    ws.close()


# NONTAINER_TEST_KV=postgres reruns the suite with every Store keeping its
# kvgit data in PostgreSQL instead of on disk: one table per store path,
# so two Store objects on one path share a store exactly as they share a
# directory. NONTAINER_TEST_PG_DSN names the database (default
# dbname=nontainer_test); it is dropped and recreated. Under pytest-xdist
# each worker takes a database of its own (nontainer_test_gw0, ...): one
# worker dropping a database the others are using would sever them.
_postgres_dsn = None
if os.environ.get("NONTAINER_TEST_KV") == "postgres":
    import psycopg
    from kvgit.kv.postgres import Postgres
    from psycopg_pool import ConnectionPool

    import nontainer.store.core  # noqa: F401 - loads the module patched below

    _base = os.environ.get("NONTAINER_TEST_PG_DSN", "dbname=nontainer_test")
    _basename = psycopg.conninfo.conninfo_to_dict(_base)["dbname"]
    _worker = os.environ.get("PYTEST_XDIST_WORKER")
    _dbname = f"{_basename}_{_worker}" if _worker else _basename
    _postgres_dsn = psycopg.conninfo.make_conninfo(_base, dbname=_dbname)
    _admin = psycopg.conninfo.make_conninfo(_base, dbname="postgres")
    with psycopg.connect(_admin, autocommit=True) as _c:
        _c.execute(f'DROP DATABASE IF EXISTS "{_dbname}" WITH (FORCE)')
        _c.execute(f'CREATE DATABASE "{_dbname}"')
        if _worker:
            # NONTAINER_TEST_PG_URL still names the base database, and a
            # test that opens it gives its table a name of its own, so
            # the database only has to exist. Workers race to make it.
            try:
                _c.execute(f'CREATE DATABASE "{_basename}"')
            except psycopg.errors.DuplicateDatabase:
                pass
            except psycopg.errors.UniqueViolation:
                pass
    # Several workers share the server's connection limit (100 by
    # default), so each keeps its pool well under a share of it.
    _pool = ConnectionPool(
        _postgres_dsn,
        min_size=2,
        max_size=16 if _worker else 32,
        kwargs={"autocommit": True},
        open=True,
    )

    def _postgres_backend(path, create):
        return Postgres(pool=_pool, table=store_table(path))

    # Patched where Store looks it up. ``nontainer.store`` names the
    # store() sugar, which shadows the package, so the module is reached
    # through sys.modules.
    sys.modules["nontainer.store.core"]._disk_backend = _postgres_backend

    def pytest_unconfigure(config):
        _pool.close()

    def pytest_collection_modifyitems(config, items):
        skip = pytest.mark.skip(reason="exercises the on-disk kvgit layout")
        for item in items:
            if "disk_only" in item.keywords:
                item.add_marker(skip)


@pytest.fixture
def store_postgres_dsn():
    """Connection settings for subprocesses that do not load this conftest."""
    return _postgres_dsn


@pytest.fixture
def store_child(tmp_path, store_postgres_dsn):
    """Run a fresh interpreter on this worker's store, without reinitializing pytest."""
    env = os.environ.copy()
    tests = str(Path(__file__).parent)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [tests, env.get("PYTHONPATH")]))
    if store_postgres_dsn:
        env["NONTAINER_CHILD_DSN"] = store_postgres_dsn
    else:
        env.pop("NONTAINER_CHILD_DSN", None)

    def run(code, *args, check=True):
        return subprocess.run(
            [sys.executable, "-c", code, str(tmp_path), *args],
            env=env,
            check=check,
            text=True,
            stdout=subprocess.PIPE,
            timeout=30,
        )

    return run


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "disk_only: exercises the on-disk kvgit layout itself; skipped "
        "when the suite runs with NONTAINER_TEST_KV=postgres",
    )
