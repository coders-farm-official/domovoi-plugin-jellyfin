"""Test harness for the jellyfin plugin.

* ``USE_STUBS=true`` is forced BEFORE any domovoi import.
* ``DATABASE_URL`` is pinned to the ``_test`` sibling of the configured
  DB and the run REFUSES a DB whose name doesn't end in ``_test`` —
  same guard as core.
* The plugin's own migrations are applied to the test DB at session
  start through the CORE migration runner.
* ``stub_sdk`` — no-DB unit tier (handler + regex + provisioner tests).
* ``live_sdk`` — DB-backed tier against ``domovoi_test`` (server.py
  row/reconcile/probe tests), with a recording realtime double so
  NOTIFY behavior is assertable.
"""

from __future__ import annotations

# First, before anything imports the rest of domovoi: HOME/USERPROFILE become a
# temp folder, so loading the plugin through core's loader never writes the
# real ~/.domovoi (logs/plugin_<slug>.log). The guard fails the run, naming
# the paths, if the real home changed anyway. Same module core's own root
# conftest uses (domovoi/tests/home_isolation.py).
from domovoi.tests import home_isolation  # noqa: E402  (stdlib only)

home_isolation.isolate()
home_isolation.start_guard()

import asyncio
import os
import socket
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT))

os.environ.setdefault("USE_STUBS", "true")

# No default database. An unset DATABASE_URL used to fall back to
# localhost:6432 — the port the LIVE house's Postgres is published on (the
# core's own default, domovoi/config.py ``database_url``). The run now stops
# instead, and refuses port 6432 outright.
_LIVE_PORT = "6432"


class DatabaseUrlRefused(RuntimeError):
    pass


def resolve_test_database_url(environ) -> str:
    """The ``_test`` database this run uses, from ``TEST_DATABASE_URL`` or
    ``DATABASE_URL`` (``_test`` appended when missing). Raises
    :class:`DatabaseUrlRefused` when neither is set, or when the URL points
    at port 6432."""
    url = environ.get("TEST_DATABASE_URL") or ""
    if not url:
        prod = environ.get("DATABASE_URL") or ""
        if not prod:
            raise DatabaseUrlRefused(
                "DATABASE_URL is not set. Set it on the pytest command line to a "
                "test Postgres, e.g. DATABASE_URL=postgresql+asyncpg://domovoi:"
                "domovoi@127.0.0.1:6433/<lane> (the run adds '_test'). There is "
                "no default: the old one was the live install on port 6432."
            )
        head, sep, dbname = prod.rpartition("/")
        dbname_only, _, query = dbname.partition("?")
        url = prod if dbname_only.endswith("_test") else (
            f"{head}{sep}{dbname_only}_test" + (f"?{query}" if query else "")
        )
    host_port = url.split("@", 1)[-1].split("/", 1)[0]
    if host_port.rpartition(":")[2] == _LIVE_PORT:
        raise DatabaseUrlRefused(
            f"Refusing port {_LIVE_PORT}: that is the live install's Postgres. "
            f"Point DATABASE_URL at a test Postgres (e.g. 127.0.0.1:6433)."
        )
    return url


def _resolve_test_database_url() -> str:
    return resolve_test_database_url(os.environ)


os.environ["DATABASE_URL"] = _resolve_test_database_url()
_dbname = os.environ["DATABASE_URL"].rsplit("/", 1)[-1].partition("?")[0]
if not _dbname.endswith("_test"):
    raise RuntimeError(
        f"Refusing to run tests against database {_dbname!r} — set "
        f"TEST_DATABASE_URL to a database whose name ends with '_test'."
    )

import pytest
import pytest_asyncio
from sqlalchemy import text

from domovoi.config import settings
from domovoi.db.session import SessionLocal, engine
from domovoi.plugins_runtime.manifest import parse_manifest
from domovoi.plugins_runtime.migrations import PluginMigrationRunner
from domovoi.sdk.testing import make_stub_sdk

# The plugin version as the manifest declares it — the one place the
# suite takes it from, so no test pins a literal that rots on the next
# bump (another plugin's suite did exactly that).
PLUGIN_VERSION = parse_manifest(
    (PLUGIN_ROOT / "domovoi-plugin.toml").read_text(encoding="utf-8")
).version

from domovoi_plugin_jellyfin.settings import JellyfinSettings


def _db_reachable() -> bool:
    url = settings.database_url
    try:
        tail = url.split("@", 1)[1]
        host_port = tail.split("/", 1)[0]
        host, _, port_s = host_port.rpartition(":")
        port = int(port_s)
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except (OSError, ValueError, IndexError):
        return False


_DB_OK = _db_reachable()

requires_db = pytest.mark.skipif(
    not _DB_OK,
    reason=(
        "Postgres not reachable at DATABASE_URL — start the dev "
        "container and apply the core baseline."
    ),
)


def apply_plugin_migrations() -> None:
    """Apply this plugin's migrations to the test DB via the core runner
    (the same code path install/enable uses)."""
    runner = PluginMigrationRunner("jellyfin", PLUGIN_ROOT / "migrations")
    asyncio.run(runner.apply_all())


if _DB_OK:
    apply_plugin_migrations()


# ─── doubles ─────────────────────────────────────────────────────────────

class FakeRealtime:
    """Recording sdk.realtime double — it does no DB work at all, so
    server.py's notify-on-change behavior is assertable."""

    def __init__(self) -> None:
        self.notified: list[tuple[str, str]] = []

    async def notify(self, session, suffix, reason=""):
        self.notified.append((suffix, reason))
        return f"plugin_jellyfin_{suffix}"


def make_settings(**overrides) -> JellyfinSettings:
    """Settings isolated from the host env (JELLYFIN_* vars would
    otherwise shadow test intent)."""
    base = JellyfinSettings.model_construct().model_dump()
    base.update(overrides)
    return JellyfinSettings.model_construct(**base)


# ─── no test reaches the real docker CLI ─────────────────────────────────

@pytest.fixture(autouse=True)
def _no_real_docker(monkeypatch):
    """Every docker call goes through provision._run_docker. A test that
    doesn't fake the docker step it reaches fails here (reconcile swallows
    errors, so the call is recorded and checked after the test) instead of
    reading or changing this machine's Docker."""
    from domovoi_plugin_jellyfin import provision

    reached: list[str] = []

    async def refuse(*args, timeout=60.0):
        reached.append(" ".join(args[:3]))
        raise AssertionError(f"test reached the real docker CLI: docker {' '.join(args[:3])}")

    monkeypatch.setattr(provision, "_run_docker", refuse)
    monkeypatch.setattr(provision, "_ENGINE", None)
    yield
    assert not reached, f"test reached the real docker CLI: {reached}"


# ─── stub tier ───────────────────────────────────────────────────────────

@pytest.fixture
def stub_sdk(tmp_path):
    sdk = make_stub_sdk("jellyfin", data_dir=tmp_path / "data")
    sdk.config = make_settings()
    sdk.realtime = FakeRealtime()
    return sdk


# ─── live tier (process singletons + real DB) ────────────────────────────

@pytest_asyncio.fixture
async def db_session():
    """Fresh session per test with the plugin's row table reset."""
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE plugin_jellyfin.jellyfin_server"))
    async with SessionLocal() as s:
        yield s
        await s.rollback()


@pytest_asyncio.fixture
async def live_sdk(tmp_path):
    """A real PluginSDK facade wired to the process singletons and the
    test DB, with a recording realtime double."""
    from domovoi.sdk.facade import build_sdk

    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE plugin_jellyfin.jellyfin_server"))

    sdk = build_sdk("jellyfin", version=PLUGIN_VERSION, data_dir=tmp_path / "data")
    sdk.config = make_settings()
    sdk.realtime = FakeRealtime()
    yield sdk
    sdk.teardown()


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session):
    home_isolation.check_guard(session)


def pytest_terminal_summary(terminalreporter):
    home_isolation.write_report(terminalreporter)


def pytest_unconfigure(config):
    home_isolation.cleanup()


@pytest.fixture(autouse=True)
def _names_unbound():
    """names.py keeps the context register() was given; a test that loads the
    plugin through the core must not leave it for the next test."""
    from domovoi_plugin_jellyfin import names

    yield
    names.bind(None)
