"""Coordinator integration of the observational ACS relay arbitration."""

from __future__ import annotations

import importlib.util
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

NOW = datetime(2026, 6, 13, 10, tzinfo=UTC)


@pytest.fixture
def integration(monkeypatch):
    if importlib.util.find_spec("homeassistant") is None:
        pytest.skip("homeassistant package not installed")
    from custom_components.hass_solar_orchestrator import coordinator as mod

    monkeypatch.setattr(mod.dt_util, "utcnow", lambda: NOW)
    monkeypatch.setattr(mod, "Store", MagicMock())
    monkeypatch.setattr(
        mod.DataUpdateCoordinator,
        "__init__",
        lambda self, hass, *args, **kwargs: setattr(self, "hass", hass),
    )
    return mod


@pytest.fixture
def make_coordinator(integration):
    from custom_components.hass_solar_orchestrator.const import (
        CONF_GRID_POWER_ENTITY,
        CONF_HEATER_FLOW_ENTITY,
        CONF_HEATER_SWITCH_ENTITY,
        CONF_HEATER_TEMP_ENTITY,
        CONF_SOLAR_POWER_ENTITY,
        OperatingMode,
    )

    def make(flow="6.5"):
        hass = MagicMock()
        states = {}
        hass.states.get.side_effect = states.get
        hass.states.async_all.return_value = []
        hass.services.async_call = AsyncMock()
        entry = SimpleNamespace(
            entry_id="test",
            data={
                CONF_GRID_POWER_ENTITY: "sensor.grid",
                CONF_SOLAR_POWER_ENTITY: "sensor.solar",
                CONF_HEATER_SWITCH_ENTITY: "switch.water",
                CONF_HEATER_FLOW_ENTITY: "sensor.flow",
                CONF_HEATER_TEMP_ENTITY: "sensor.water_temp",
            },
            options={},
        )
        coord = integration.SolarOrchestratorCoordinator(hass, entry)
        coord._store = AsyncMock()
        coord.async_request_refresh = AsyncMock()
        coord.config.boot_grace_seconds = 0
        coord.config.mode = OperatingMode.OBSERVING

        def report(entity, value, unit="W", age=0):
            states[entity] = SimpleNamespace(
                state=value,
                attributes={"unit_of_measurement": unit},
                last_reported=NOW - timedelta(seconds=age),
            )

        report("sensor.grid", "-2000")
        report("sensor.solar", "2.5", "kW")
        report("switch.water", "off")
        report("sensor.flow", flow, "L/min")
        report("sensor.water_temp", "45", "°C")
        return coord, report

    return make


def _arbitration(coord):
    return coord.get_heater_plan_payload()["acs"]["arbitration"]


def _reliable_observer(coord, monkeypatch, confidence="high"):
    reserve = {
        "status": "ok",
        "risk": "high",
        "confidence": confidence,
        "generated_at": NOW.isoformat(),
    }
    payload = {"mode": "shadow", "predictions": 2, "error": None, "reserve": reserve}
    monkeypatch.setattr(coord._acs, "payload", MagicMock(return_value=payload))


def _calibrated(coord, integration, monkeypatch):
    monkeypatch.setattr(
        type(coord._heater),
        "calibration_status",
        property(lambda _self: integration.CALIBRATION_OK),
    )


async def test_payload_exposes_observational_arbitration(make_coordinator):
    coord, _ = make_coordinator()
    plan = await coord._async_update_data()
    arb = _arbitration(coord)
    assert arb["observational"] is True
    assert arb["owner"] == "none" and arb["activity"] == "off"
    assert arb["forecast_reliable"] is False
    assert arb["takeover_allowed"] is False and arb["recommendation"] != "take"
    assert "stale_reserve" in arb["blockers"]
    json.dumps(arb, allow_nan=False)
    stored = coord._store.async_save.await_args.args[0]
    assert "acs_arbitration" not in stored
    assert "arbitration" not in stored["acs_observer"]
    assert not plan.actions
    coord.hass.services.async_call.assert_not_awaited()


async def test_arbitration_uses_real_temperature_report_time(make_coordinator, integration):
    coord, report = make_coordinator()
    age = int(integration.acs_arbitration.TEMP_MAX_AGE_S) + 60
    report("sensor.water_temp", "45", "°C", age=age)
    await coord._async_update_data()
    assert "stale_temperature" in _arbitration(coord)["blockers"]

    report("sensor.water_temp", "45", "°C", age=0)
    await coord._async_update_data()
    assert "stale_temperature" not in _arbitration(coord)["blockers"]


async def test_stale_flow_report_never_counts_as_draw(make_coordinator, integration):
    coord, report = make_coordinator()
    plan = await coord._async_update_data()
    plan = replace(plan, shower_veto_active=False)
    report("sensor.flow", "6.5", "L/min", age=0)
    coord._update_acs_arbitration(coord._build_snapshot(), plan)
    assert _arbitration(coord)["draw_active"] is True

    age = int(integration.acs_arbitration.FLOW_MAX_AGE_S) + 60
    report("sensor.flow", "6.5", "L/min", age=age)
    coord._update_acs_arbitration(coord._build_snapshot(), plan)
    assert _arbitration(coord)["draw_active"] is False


async def test_takeover_only_with_reliable_forecast(
    make_coordinator, integration, monkeypatch
):
    coord, _ = make_coordinator(flow="0")
    plan = await coord._async_update_data()
    plan = replace(plan, icp_headroom_w=5000.0, shower_veto_active=False)
    actions = plan.actions
    snapshot = coord._build_snapshot()

    _reliable_observer(coord, monkeypatch)
    coord._update_acs_arbitration(snapshot, plan)
    arb = _arbitration(coord)
    assert arb["forecast_reliable"] is False  # uncalibrated heater caps confidence
    assert arb["takeover_allowed"] is False and "stale_reserve" in arb["blockers"]

    _calibrated(coord, integration, monkeypatch)
    coord._update_acs_arbitration(snapshot, plan)
    arb = _arbitration(coord)
    assert arb["forecast_reliable"] is True
    assert arb["takeover_allowed"] is False and "stale_soc" in arb["blockers"]

    snapshot = replace(snapshot, battery_soc=70.0, battery_soc_sample_time=NOW)
    plan = replace(plan, battery_low_reserve=False)
    coord._update_acs_arbitration(snapshot, plan)
    arb = _arbitration(coord)
    assert arb["forecast_reliable"] is True and "stale_soc" not in arb["blockers"]
    assert arb["recommendation"] == "take" and arb["takeover_allowed"] is True

    _reliable_observer(coord, monkeypatch, confidence="low")
    coord._update_acs_arbitration(snapshot, plan)
    assert _arbitration(coord)["takeover_allowed"] is False

    assert plan.actions == actions
    assert not coord.runtime_state.heater_solar_owned
    assert not coord.runtime_state.heater_comfort_owned
    coord.hass.services.async_call.assert_not_awaited()


async def test_takeover_blocked_when_data_missing(make_coordinator, integration, monkeypatch):
    coord, report = make_coordinator(flow="0")
    plan = await coord._async_update_data()
    plan = replace(plan, icp_headroom_w=5000.0, shower_veto_active=False)
    _reliable_observer(coord, monkeypatch)
    _calibrated(coord, integration, monkeypatch)
    report("sensor.water_temp", "unavailable", "°C")
    coord._update_acs_arbitration(coord._build_snapshot(), plan)
    arb = _arbitration(coord)
    assert arb["takeover_allowed"] is False and "stale_temperature" in arb["blockers"]


async def test_arbitration_failure_is_isolated(make_coordinator, integration, monkeypatch):
    baseline, _ = make_coordinator()
    expected = await baseline._async_update_data()

    coord, _ = make_coordinator()
    boom = MagicMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr(integration.acs_arbitration, "from_runtime", boom)
    plan = await coord._async_update_data()
    assert plan.actions == expected.actions
    assert plan.simulated_actions == expected.simulated_actions
    arb = _arbitration(coord)
    assert arb["error"] == "RuntimeError" and arb["takeover_allowed"] is False
    assert coord.get_heater_plan_payload()["acs"]["mode"] == "shadow"
    assert coord._store.async_save.await_count == baseline._store.async_save.await_count
    coord.hass.services.async_call.assert_not_awaited()
