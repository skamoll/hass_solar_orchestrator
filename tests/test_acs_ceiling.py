"""Reserve targets above the thermostat are capped, flagged and not hidden."""

from __future__ import annotations

from datetime import UTC, date, datetime

from custom_components.hass_solar_orchestrator.acs_replay import TZ, _candidate_specs, _Ctx
from custom_components.hass_solar_orchestrator.heater_planner import HeaterModel

DAY = date(2026, 12, 8)


def _ctx(drop: float) -> _Ctx:
    def predict(model, temp, liters, kwh, minutes=5):
        return temp - liters * drop

    return _Ctx(
        rows=[], stamps=[], price_t=[], price_v=[], predict=predict,
        comfort=40.0, thermostat=48.4, heater=HeaterModel(),
    )


def _run(drop: float):
    t = datetime(2026, 12, 8, 7, 0, tzinfo=TZ).astimezone(UTC)
    specs, info = _candidate_specs(_ctx(drop), None, DAY, [{"t": t, "reserve_liters": 100}])
    return specs, {r["window"]: r for r in info}


def test_required_above_thermostat_is_capped_and_flagged():
    specs, info = _run(0.236)  # needs 63.6 °C
    r = info["07:00"]
    assert r["required_c"] == 63.6
    assert r["target_c"] == 48.4
    assert r["ceiling_limited"] is True
    assert r["required_at_search_limit"] is False
    sent = next(s for s in specs if (s.hour, s.minute) == (6, 30))
    assert sent.temp_c == 48.4
    assert all(s.temp_c is None or s.temp_c <= 48.4 for s in specs)


def test_search_limit_is_reported():
    _, info = _run(10.0)
    r = info["07:00"]
    assert r["required_c"] == 80.0
    assert r["required_at_search_limit"] is True
    assert r["ceiling_limited"] is True
    assert r["target_c"] == 48.4


def test_reachable_target_unchanged():
    _, info = _run(0.05)  # needs 45 °C
    r = info["07:00"]
    assert r["target_c"] == r["required_c"] == 45.0
    assert r["ceiling_limited"] is False
    r = info["20:00"]
    assert r["target_c"] == r["required_c"] == 40.0
    assert r["ceiling_limited"] is False
