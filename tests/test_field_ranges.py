"""Number settings declare their range (core SDK 1.24 refuses a save
outside it), so no interval or timeout can be set to 0 and make a worker
spin. min/max are passed only to a core whose FieldSpec takes them."""

from __future__ import annotations

import dataclasses

import pytest

from domovoi_plugin_jellyfin import settings as settings_mod

RANGES = {'watchdog_interval_sec': (5, 3600), 'probe_timeout_sec': (0.5, 60), 'start_wait_sec': (5, 1800)}


@dataclasses.dataclass
class _OldFieldSpec:
    name: str


def test_an_older_core_gets_no_range(monkeypatch) -> None:
    monkeypatch.setattr(settings_mod, "FieldSpec", _OldFieldSpec)
    assert settings_mod._range(1, 60) == {}


def test_the_declared_ranges_on_this_core() -> None:
    specs = {s.name: s for s in settings_mod.JELLYFIN_FIELDSPECS}
    if "min" not in {f.name for f in dataclasses.fields(type(next(iter(specs.values()))))}:
        pytest.skip("this core's FieldSpec has no ranges (SDK < 1.24)")
    for name, (lo, hi) in RANGES.items():
        assert (specs[name].min, specs[name].max) == (lo, hi), name


def test_no_interval_or_timeout_may_be_zero() -> None:
    for name, (lo, _hi) in RANGES.items():
        if name.endswith(("interval_sec", "timeout_sec")):
            assert lo > 0, name
