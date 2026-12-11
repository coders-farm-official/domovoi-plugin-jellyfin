"""The suite never falls back to a default database (the old default,
localhost:6432, is where the live house's Postgres listens)."""

from __future__ import annotations

import pytest

from tests.conftest import DatabaseUrlRefused, resolve_test_database_url

LANE = "postgresql+asyncpg://domovoi:domovoi@127.0.0.1:6433/domovoi_plug_jellyfin"


def test_an_unset_database_url_stops_the_run():
    with pytest.raises(DatabaseUrlRefused) as e:
        resolve_test_database_url({})
    assert "DATABASE_URL is not set" in str(e.value)
    with pytest.raises(DatabaseUrlRefused):
        resolve_test_database_url({"DATABASE_URL": "", "TEST_DATABASE_URL": ""})


@pytest.mark.parametrize("env", [
    {"DATABASE_URL": "postgresql+asyncpg://domovoi:domovoi@localhost:6432/domovoi"},
    {"DATABASE_URL": "postgresql+asyncpg://domovoi:domovoi@127.0.0.1:6432/domovoi_test"},
    {"TEST_DATABASE_URL": "postgresql+asyncpg://domovoi:domovoi@localhost:6432/x_test"},
])
def test_the_live_port_is_refused(env):
    with pytest.raises(DatabaseUrlRefused) as e:
        resolve_test_database_url(env)
    assert "6432" in str(e.value)


def test_a_lane_url_gets_its_test_sibling():
    assert resolve_test_database_url({"DATABASE_URL": LANE}) == LANE + "_test"
    assert resolve_test_database_url({"DATABASE_URL": LANE + "_test"}) == LANE + "_test"
