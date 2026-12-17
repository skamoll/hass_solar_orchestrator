"""Regression tests for coordinator decisions at the HA boundary."""

from __future__ import annotations

import importlib.util
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

if importlib.util.find_spec("homeassistant") is None:
    pytest.skip("homeassistant package not installed", allow_module_level=True)

from homeassistant.exceptions import ServiceValidationError

from custom_components.hass_solar_orchestrator import coordinator as integration
from custom_components.hass_solar_orchestrator.const import (
    CONF_CLOUD_GRID_POWER_ENTITY,
    CONF_CLOUD_PV_POWER_ENTITY,
    CONF_EV_MIN_CURRENT_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_HEATER_SWITCH_ENTITY,
    CONF_SOLAR_POWER_ENTITY,
    CONF_WEATHER_ENTITY,
    OperatingMode,
    ProfileName,
    TelemetrySource,
)
from custom_components.hass_solar_orchestrator.models import LoadAction, OrchestratorState

NOW = datetime(2026, 6, 13, 10, tzinfo=UTC)


@pytest.fixture
def make_coordinator(monkeypatch):
    monkeypatch.setattr(integration.dt_util, "utcnow", lambda: NOW)
    # No HA startup, filesystem storage or live services.
    monkeypatch.setattr(integration, "Store", MagicMock())
    monkeypatch.setattr(
        integration.DataUpdateCoordinator,
        "__init__",
        lambda self, hass, *args, **kwargs: setattr(self, "hass", hass),
    )

    def make():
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
            },
            options={},
        )
        coord = integration.SolarOrchestratorCoordinator(hass, entry)
        coord._store = AsyncMock()
        coord.async_request_refresh = AsyncMock()
        coord.config.boot_grace_seconds = 0
        coord.config.load_modes["heater"] = "active"
        coord.config.mode = OperatingMode.AUTO_SOLAR

        def report(entity, value, unit="W", age=0):
            states[entity] = SimpleNamespace(
                state=value,
                attributes={"unit_of_measurement": unit},
                last_reported=NOW - timedelta(seconds=age),
            )

        report("sensor.grid", "-2000")
        report("sensor.solar", "2.5", "kW")
        report("switch.water", "off")
        return coord, report

    return make


@pytest.mark.parametrize(
    "patch",
    [
        {"contracted_power_w": 500},
        {"icp_margin_w": -10},
        {"icp_margin_w": 10000},
        {"ev_max_amps": 99},
        {"ev_max_amps": 6.5},
        {"tariff_p1_eur": "nan"},
        {"quiet_hours_start": "25:00"},
        {"pool_enabled": "false"},
        {"tariff_mode": "typo"},
    ],
)
async def test_rejected_patch_is_atomic(make_coordinator, patch):
    coord, _ = make_coordinator()
    with pytest.raises(ServiceValidationError):
        await coord.async_save_settings({"heater_enabled": False, **patch})
    assert coord.config.heater_enabled is True
    coord._store.async_save.assert_not_awaited()
    coord.async_request_refresh.assert_not_awaited()


async def test_invalid_service_inputs_leave_state_untouched(make_coordinator):
    coord, _ = make_coordinator()
    with pytest.raises(ServiceValidationError):
        await coord.async_set_priorities(["house", "ev", "ev", "pool"])
    with pytest.raises(ServiceValidationError):
        await coord.async_set_ev_commitment(50, "25:33", True, "07:00")
    with pytest.raises(ServiceValidationError):
        await coord.async_override_load("heater", "charge_now")
    with pytest.raises(ServiceValidationError):
        await coord.async_apply_profile(ProfileName.VACATION, vacation_until="tomorrow")
    assert coord.config.profile == ProfileName.COMFORT
    assert coord.config.ev_target_soc == 90
    coord._store.async_save.assert_not_awaited()


@pytest.mark.parametrize(
    ("value", "unit", "age"),
    [
        ("2", "kW", 60),
        ("2", "kW", -60),
        ("NaN", "W", 0),
        ("Inf", "W", 0),
        ("5", "kWh", 0),
    ],
)
async def test_invalid_or_old_solar_cannot_enable_starts(make_coordinator, value, unit, age):
    coord, report = make_coordinator()
    assert coord._build_snapshot().solar_power_w == 2500
    report("sensor.solar", value, unit, age)
    report("sensor.grid", "-2000")
    report("number.ev_amps", "nan")
    coord.entry.data[CONF_EV_MIN_CURRENT_ENTITY] = "number.ev_amps"
    plan = await coord._async_update_data()
    assert plan.degraded
    assert coord._last_snapshot.ev_min_amps_a == coord.config.ev_min_amps
    coord.hass.services.async_call.assert_not_awaited()


async def test_failed_start_never_claims_manual_switch(make_coordinator):
    coord, _ = make_coordinator()
    coord.config.heater_hold_seconds = 0
    coord.runtime_state.heater_export_since = NOW - timedelta(minutes=10)
    coord.hass.services.async_call.side_effect = RuntimeError("device offline")
    plan = await coord._async_update_data()
    assert any(a.target == "heater" and a.action == "turn_on" for a in plan.actions)
    assert coord.blackbox[0]["type"] == "action_error"
    assert not coord.runtime_state.heater_solar_owned
    assert coord.runtime_state.heater_last_changed_at is None
    assert not coord._store.async_save.await_args.args[0]["heater_solar_owned"]


@pytest.mark.parametrize("failure", ["unmapped", "service", "denylisted"])
async def test_failed_shed_keeps_ownership_and_retries(make_coordinator, failure):
    coord, report = make_coordinator()
    if failure == "denylisted":
        coord.entry.data[CONF_HEATER_SWITCH_ENTITY] = "switch.general"
        report("switch.general", "on")
    else:
        report("switch.water", "on")
    coord.config.mode = OperatingMode.HOUSE_PRIORITY
    coord.runtime_state.heater_solar_owned = True
    if failure == "service":
        coord.hass.services.async_call.side_effect = RuntimeError("offline")
    elif failure == "unmapped":
        # Mapping disappears after acquisition but before physical dispatch.
        build = coord._build_snapshot

        def snapshot():
            result = build()
            del coord.entry.data[CONF_HEATER_SWITCH_ENTITY]
            return result

        coord._build_snapshot = snapshot
    plan = await coord._async_update_data()
    assert any(a.target == "heater" and a.action == "turn_off" for a in plan.actions)
    assert coord.runtime_state.heater_solar_owned
    assert coord.runtime_state.handoff_waiting_for_off is None
    assert all(not event["executed"] for event in coord.blackbox)


async def test_electrical_shed_works_during_shower_veto(make_coordinator):
    coord, report = make_coordinator()
    coord.runtime_state.shower_veto_until = NOW + timedelta(minutes=10)
    coord.runtime_state.heater_solar_owned = True
    report("switch.water", "on")
    report("sensor.solar", "unavailable")
    report("sensor.grid", "7000")
    await coord._async_execute_actions(
        (LoadAction("heater", "turn_off", reason="heater_target_temp"),)
    )
    coord.hass.services.async_call.assert_not_awaited()
    await coord._async_update_data()
    coord.hass.services.async_call.assert_awaited_once_with(
        "switch",
        "turn_off",
        {"entity_id": "switch.water"},
        blocking=True,
    )
    assert not coord.runtime_state.heater_solar_owned
    assert coord.runtime_state.handoff_waiting_for_off == "heater"


async def test_restore_timers_and_expire_boost(make_coordinator):
    coord, _ = make_coordinator()
    await coord.async_override_load("heater", "off", 60)
    coord.runtime_state.pool_external_override_until = NOW + timedelta(minutes=20)
    await coord.async_override_load("ev", "charge_now", 30)
    assert coord.config.mode == OperatingMode.FORCE_EV
    stored = dict(coord._store.async_save.await_args.args[0])
    stored["ev_boost_until"] = (NOW - timedelta(minutes=1)).isoformat()
    restarted, _ = make_coordinator()
    restarted._store.async_load.return_value = stored
    await restarted.async_load_state()
    assert restarted.config.heater_override == "off"
    assert restarted.config.heater_override_until == NOW + timedelta(hours=1)
    assert restarted.runtime_state.pool_external_override_until == NOW + timedelta(minutes=20)
    plan = await restarted._async_update_data()
    assert plan.effective_mode == OperatingMode.AUTO_SOLAR
    assert restarted.config.ev_boost_until is None


async def test_invalid_legacy_settings_boot_in_observing(make_coordinator):
    coord, _ = make_coordinator()
    coord._store.async_load.return_value = {
        "mode": "force_ev",
        "contracted_power_w": "n/a",
        "shower_veto_until": 123,
        "pool_minutes_today": 34,
    }
    await coord.async_load_state()
    assert coord.config.mode == OperatingMode.OBSERVING
    assert coord.runtime_state.pool_minutes_today == 34
    assert coord.runtime_state.shower_veto_until is None


@pytest.mark.parametrize("stop_method", ["async_shutdown", "async_handle_shutdown"])
async def test_routine_checkpoints_and_final_flush(make_coordinator, monkeypatch, stop_method):
    coord, _ = make_coordinator()
    coord.config.mode = OperatingMode.OBSERVING
    monkeypatch.setattr(integration.DataUpdateCoordinator, "async_shutdown", AsyncMock())
    for _ in range(3):
        await coord._async_update_data()
    assert coord._store.async_save.await_count == 1
    coord._next_checkpoint = 0
    await coord._async_update_data()
    assert coord._store.async_save.await_count == 2
    await coord.async_save_settings({"heater_enabled": False})
    assert coord._store.async_save.await_count == 3
    coord.runtime_state.pool_minutes_today = 10
    await coord._async_update_data()
    assert coord._store.async_save.await_count == 3
    await getattr(coord, stop_method)()
    assert coord._store.async_save.await_count == 4
    assert coord._store.async_save.await_args.args[0]["pool_minutes_today"] == 10


async def test_successful_action_checkpoints_ownership_immediately(make_coordinator):
    coord, _ = make_coordinator()
    await coord._async_update_data()
    coord.runtime_state.heater_export_since = NOW - timedelta(minutes=10)
    await coord._async_update_data()
    assert coord._store.async_save.await_count == 2
    assert coord._store.async_save.await_args.args[0]["heater_solar_owned"]


async def test_failed_grid_shed_keeps_hold_timer_for_immediate_retry(make_coordinator):
    coord, report = make_coordinator()
    report("switch.water", "on")
    report("sensor.grid", "1500")
    report("sensor.solar", "0.3", "kW")
    coord.runtime_state.heater_solar_owned = True
    coord.runtime_state.heater_last_changed_at = NOW - timedelta(hours=1)
    held_since = NOW - timedelta(minutes=10)
    coord.runtime_state.heater_shed_since = held_since
    coord.hass.services.async_call.side_effect = RuntimeError("offline")
    plan = await coord._async_update_data()
    assert any(a.target == "heater" and a.action == "turn_off" for a in plan.actions), plan
    assert coord.runtime_state.heater_solar_owned
    assert coord.runtime_state.heater_shed_since == held_since
    coord.hass.services.async_call.side_effect = None
    coord.hass.services.async_call.reset_mock()
    plan = await coord._async_update_data()
    coord.hass.services.async_call.assert_awaited_once_with(
        "switch", "turn_off", {"entity_id": "switch.water"}, blocking=True
    )
    assert not coord.runtime_state.heater_solar_owned
    assert coord.runtime_state.heater_shed_since is None


async def test_store_failure_does_not_fail_refresh(make_coordinator):
    coord, _ = make_coordinator()
    coord._store.async_save.side_effect = OSError("disk full")
    plan = await coord._async_update_data()
    assert plan is not None
    assert coord._urgent_save or coord._checkpoint_pending
    coord._store.async_save.side_effect = None
    await coord._async_update_data()
    assert coord._store.async_save.await_count == 2


async def test_restore_drops_unknown_protected_and_blocked_loads(make_coordinator):
    coord, _ = make_coordinator()
    coord._store.async_load.return_value = {
        "protected_loads": ["ev", "garage", "ev", {"x": 1}],
        "blocked_loads": ["pool", None],
    }
    await coord.async_load_state()
    assert coord.config.protected_loads == ("ev",)
    assert coord.config.blocked_loads == ("pool",)


def test_persisted_timestamp_fields_cover_orchestrator_state():
    past = set(integration._PAST_TIMESTAMP_STATE_FIELDS)
    until = set(integration._UNTIL_TIMESTAMP_STATE_FIELDS)
    transient = set(integration._TRANSIENT_TIMESTAMP_STATE_FIELDS)

    assert not (past & until)
    assert not (past & transient)
    assert not (until & transient)

    state_dt_fields = {f.name for f in fields(OrchestratorState) if f.type == "datetime | None"}
    categorized = past | until | transient
    assert state_dt_fields == categorized


async def test_persist_and_restore_hold_shed_and_cooldown_timers(make_coordinator):
    coord, _ = make_coordinator()
    coord.runtime_state.heater_shed_since = NOW - timedelta(seconds=90)
    coord.runtime_state.aux_shed_since = NOW - timedelta(seconds=45)
    coord.runtime_state.heater_export_since = NOW - timedelta(minutes=3)
    coord.runtime_state.pool_export_since = NOW - timedelta(minutes=2)
    coord.runtime_state.ev_step_up_since = NOW - timedelta(seconds=30)
    coord.runtime_state.pool_cooldown_until = NOW + timedelta(minutes=15)
    coord.runtime_state.settling_until = NOW + timedelta(seconds=20)
    await coord.async_save_state()

    stored = dict(coord._store.async_save.await_args.args[0])
    restarted, _ = make_coordinator()
    restarted.config.boot_grace_seconds = 60
    restarted._store.async_load.return_value = stored
    await restarted.async_load_state()

    assert restarted.runtime_state.heater_shed_since == NOW - timedelta(seconds=90)
    assert restarted.runtime_state.aux_shed_since == NOW - timedelta(seconds=45)
    assert restarted.runtime_state.heater_export_since == NOW - timedelta(minutes=3)
    assert restarted.runtime_state.pool_export_since == NOW - timedelta(minutes=2)
    assert restarted.runtime_state.ev_step_up_since == NOW - timedelta(seconds=30)
    assert restarted.runtime_state.pool_cooldown_until == NOW + timedelta(minutes=15)
    assert restarted.runtime_state.settling_until == NOW + timedelta(seconds=20)
    assert restarted.runtime_state.started_at == NOW

    plan = await restarted._async_update_data()
    assert "boot_grace_active" in plan.reasons


async def test_restore_drops_invalid_and_future_past_timestamps_and_keeps_legacy_compat(
    make_coordinator,
):
    coord, _ = make_coordinator()
    coord._store.async_load.return_value = {
        "mode": "auto_solar",
        # Legacy state without new timer fields; plus invalid/future values
        "heater_shed_since": (NOW + timedelta(minutes=5)).isoformat(),
        "aux_shed_since": "not-a-timestamp",
        "heater_export_since": 12345,
        "pool_cooldown_until": (NOW + timedelta(minutes=10)).isoformat(),
        "settling_until": "bad",
    }
    await coord.async_load_state()
    assert coord.runtime_state.heater_shed_since is None
    assert coord.runtime_state.aux_shed_since is None
    assert coord.runtime_state.heater_export_since is None
    assert coord.runtime_state.pool_export_since is None
    assert coord.runtime_state.pool_cooldown_until == NOW + timedelta(minutes=10)
    assert coord.runtime_state.settling_until is None


async def test_weather_fetch_exponential_backoff_and_recovery(make_coordinator, monkeypatch):
    current_now = NOW
    monkeypatch.setattr(integration.dt_util, "utcnow", lambda: current_now)
    coord, report = make_coordinator()
    coord.entry.data[CONF_WEATHER_ENTITY] = "weather.home"
    report("weather.home", "sunny")

    coord.hass.services.async_call.side_effect = RuntimeError("weather api down")
    await coord._async_refresh_weather_cache()
    assert coord._weather_failures == 1
    assert coord._weather_next_retry_at == current_now + timedelta(minutes=1)
    assert coord.hass.services.async_call.await_count == 1

    # Inside backoff window: must not retry
    current_now += timedelta(seconds=30)
    await coord._async_refresh_weather_cache()
    assert coord.hass.services.async_call.await_count == 1

    # Past 1-min backoff: retries and doubles to 2 min
    current_now += timedelta(seconds=31)
    await coord._async_refresh_weather_cache()
    assert coord.hass.services.async_call.await_count == 2
    assert coord._weather_failures == 2
    assert coord._weather_next_retry_at == current_now + timedelta(minutes=2)

    # Verify cap at 30 min (after 6+ failures)
    for _ in range(5):
        current_now = coord._weather_next_retry_at
        await coord._async_refresh_weather_cache()
    assert coord._weather_next_retry_at == current_now + timedelta(minutes=30)

    snap_diag = coord.get_panel_snapshot()["snapshot"]
    assert snap_diag["weather_fetch_failed"] is True
    assert snap_diag["weather_failures"] == 7
    assert "weather api down" in snap_diag["weather_last_error"]
    assert snap_diag["weather_next_retry_at"] is not None

    # Recovery resets backoff and failure state
    current_now = coord._weather_next_retry_at
    coord.hass.services.async_call.side_effect = None
    coord.hass.services.async_call.return_value = {
        "weather.home": {"forecast": [{"condition": "sunny"}]}
    }
    await coord._async_refresh_weather_cache()
    assert coord._weather_failures == 0
    assert coord._weather_next_retry_at is None
    assert coord._weather_last_error is None
    assert coord._weather_cache == [{"condition": "sunny"}]
    snap_diag = coord.get_panel_snapshot()["snapshot"]
    assert snap_diag["weather_fetch_failed"] is False


async def test_weather_fetch_keeps_last_good_forecast_within_validity_and_drops_after(
    make_coordinator, monkeypatch
):
    current_now = NOW
    monkeypatch.setattr(integration.dt_util, "utcnow", lambda: current_now)
    coord, report = make_coordinator()
    coord.entry.data[CONF_WEATHER_ENTITY] = "weather.home"
    report("weather.home", "sunny")
    coord.hass.services.async_call.return_value = {
        "weather.home": {"forecast": [{"condition": "rainy"}]}
    }
    await coord._async_refresh_weather_cache()
    assert coord._build_snapshot().weather_daily_forecast == ({"condition": "rainy"},)

    # Past 30-min refresh TTL, fetch fails -> last good forecast kept within 6h validity
    current_now += timedelta(minutes=35)
    coord.hass.services.async_call.side_effect = RuntimeError("timeout")
    await coord._async_refresh_weather_cache()
    assert coord._weather_failures == 1
    assert coord._build_snapshot().weather_daily_forecast == ({"condition": "rainy"},)

    # Past 6h validity -> stale forecast dropped
    current_now += timedelta(hours=6)
    await coord._async_refresh_weather_cache()
    assert coord._build_snapshot().weather_daily_forecast == ()


async def test_cloud_fallback_fresh_surfaces_distinct_status_and_blocks_starts(make_coordinator):
    coord, report = make_coordinator()
    coord.config.heater_hold_seconds = 0
    coord.runtime_state.heater_export_since = NOW - timedelta(minutes=10)
    coord.entry.data[CONF_CLOUD_PV_POWER_ENTITY] = "sensor.cloud_solar"
    coord.entry.data[CONF_CLOUD_GRID_POWER_ENTITY] = "sensor.cloud_grid"
    report("sensor.solar", "unavailable")
    report("sensor.grid", "unavailable")
    report("sensor.cloud_solar", "3000", "W", age=5)
    report("sensor.cloud_grid", "-2500", "W", age=5)

    plan = await coord._async_update_data()
    coord.data = plan
    assert coord._last_snapshot.telemetry_source == TelemetrySource.CLOUD_FALLBACK
    assert plan.degraded is True
    coord.hass.services.async_call.assert_not_awaited()

    panel = coord.get_panel_snapshot()
    assert panel["snapshot"]["telemetry_source"] == "cloud_fallback"
    assert panel["snapshot"]["telemetry_status"] == "cloud_fallback"
    assert panel["snapshot"]["cloud_fallback"] is True
    assert panel["plan"]["telemetry_status"] == "cloud_fallback"


async def test_cloud_fallback_stale_cannot_enable_starts_and_marks_unavailable(make_coordinator):
    coord, report = make_coordinator()
    coord.config.heater_hold_seconds = 0
    coord.runtime_state.heater_export_since = NOW - timedelta(minutes=10)
    coord.entry.data[CONF_CLOUD_PV_POWER_ENTITY] = "sensor.cloud_solar"
    coord.entry.data[CONF_CLOUD_GRID_POWER_ENTITY] = "sensor.cloud_grid"
    report("sensor.solar", "unavailable")
    report("sensor.grid", "unavailable")
    report("sensor.cloud_solar", "3000", "W", age=120)
    report("sensor.cloud_grid", "-2500", "W", age=120)

    plan = await coord._async_update_data()
    coord.data = plan
    assert coord._last_snapshot.telemetry_source == TelemetrySource.UNAVAILABLE
    assert plan.degraded is True
    coord.hass.services.async_call.assert_not_awaited()

    panel = coord.get_panel_snapshot()
    assert panel["snapshot"]["telemetry_source"] == "unavailable"
    assert panel["snapshot"]["telemetry_status"] == "degraded"
    assert panel["snapshot"]["cloud_fallback"] is False


async def test_hourly_plan_is_shadow_only_and_persisted(make_coordinator):
    from custom_components.hass_solar_orchestrator.const import (
        CONF_EV_CONNECTED_ENTITY,
        CONF_EV_SOC_ENTITY,
        CONF_SOLAR_HOURLY_FORECAST_ENTITIES,
    )

    coord, report = make_coordinator()
    coord.entry.data[CONF_EV_CONNECTED_ENTITY] = "binary_sensor.ev_plugged"
    coord.entry.data[CONF_EV_SOC_ENTITY] = "sensor.ev_soc"
    coord.entry.data[CONF_SOLAR_HOURLY_FORECAST_ENTITIES] = ["sensor.pv_today"]
    report("binary_sensor.ev_plugged", "on")
    report("sensor.ev_soc", "50", "%")
    tz = integration.dt_util.get_default_time_zone()
    base = NOW.astimezone(tz).replace(minute=0)
    report("sensor.pv_today", "20", "kWh")
    coord.hass.states.get("sensor.pv_today").attributes["detailedHourly"] = [
        {"period_start": (base + timedelta(hours=i)).isoformat(), "pv_estimate": 5.0}
        for i in range(10)
    ]
    coord.config.mode = OperatingMode.OBSERVING

    await coord._async_update_data()

    payload = coord.get_hourly_plan_payload()
    assert payload["mode"] == "shadow"
    assert payload["plan"]["status"] in ("solar_only", "solar_plus_grid", "at_risk")
    assert payload["plan"]["solar_kwh"] > 0
    # The planner must never actuate: in observing mode no service calls happen.
    coord.hass.services.async_call.assert_not_awaited()
    await coord.async_save_state()
    saved = coord._store.async_save.await_args.args[0]
    assert "planner_base_load_w" in saved
    assert "planner_shadow_history" in saved


async def test_energy_platform_pv_forecast_feeds_planner(make_coordinator, monkeypatch):
    from homeassistant.config_entries import ConfigEntryState

    from custom_components.hass_solar_orchestrator.const import (
        CONF_EV_CONNECTED_ENTITY,
        CONF_EV_SOC_ENTITY,
    )

    coord, report = make_coordinator()
    coord.entry.data[CONF_EV_CONNECTED_ENTITY] = "binary_sensor.ev_plugged"
    coord.entry.data[CONF_EV_SOC_ENTITY] = "sensor.ev_soc"
    report("binary_sensor.ev_plugged", "on")
    report("sensor.ev_soc", "50", "%")
    tz = integration.dt_util.get_default_time_zone()
    base = NOW.astimezone(tz).replace(minute=0)
    wh = {(base + timedelta(hours=i)).isoformat(): 5000 for i in range(8)}

    plane_a = SimpleNamespace(domain="forecast_solar", entry_id="a", state=ConfigEntryState.LOADED)
    plane_b = SimpleNamespace(domain="forecast_solar", entry_id="b", state=ConfigEntryState.LOADED)
    off = SimpleNamespace(domain="forecast_solar", entry_id="c", state=ConfigEntryState.NOT_LOADED)
    coord.hass.config_entries.async_entries.return_value = [plane_a, plane_b, off]

    async def fake_forecast(_hass, entry_id):
        assert entry_id != "c"
        return {"wh_hours": wh}

    platform = SimpleNamespace(async_get_solar_forecast=fake_forecast)
    fake_integration = SimpleNamespace(async_get_platform=AsyncMock(return_value=platform))
    monkeypatch.setattr(
        integration, "async_get_integration", AsyncMock(return_value=fake_integration)
    )

    await coord._async_update_data()

    payload = coord.get_hourly_plan_payload()
    assert payload["pv_forecast_source"] == "forecast_solar"
    first = next(iter(coord._energy_pv.values()))
    assert first == 10.0  # two planes summed: 2 x 5 kWh
    assert payload["plan"]["solar_kwh"] > 0
    assert payload["plan"]["pv_coverage"] > 0


async def test_manual_20td_schedule_provides_hourly_prices(make_coordinator):
    from custom_components.hass_solar_orchestrator.const import (
        CONF_EV_CONNECTED_ENTITY,
        CONF_EV_SOC_ENTITY,
    )

    coord, report = make_coordinator()
    coord.config.tariff_mode = "manual_20td"
    coord.config.tariff_p1_eur = 0.3
    coord.config.tariff_p2_eur = 0.2
    coord.config.tariff_p3_eur = 0.1
    coord.config.ev_allow_grid_topup = True
    coord.entry.data[CONF_EV_CONNECTED_ENTITY] = "binary_sensor.ev_plugged"
    coord.entry.data[CONF_EV_SOC_ENTITY] = "sensor.ev_soc"
    report("binary_sensor.ev_plugged", "on")
    report("sensor.ev_soc", "80", "%")  # ~6.7 kWh: fits in the P3 hours

    await coord._async_update_data()

    plan = coord.get_hourly_plan_payload()["plan"]
    assert plan["price_coverage"] == 1.0
    assert {s["price_eur_kwh"] for s in plan["slots"]} <= {0.3, 0.2, 0.1}
    assert plan["grid_kwh"] > 0
    # Grid energy only in the cheapest (P3) hours when they suffice.
    assert all(s["price_eur_kwh"] == 0.1 for s in plan["slots"] if s["ev_grid_kwh"] > 0)


async def test_heater_comfort_directive_reaches_engine_and_persists(make_coordinator):
    from custom_components.hass_solar_orchestrator.const import CONF_HEATER_TEMP_ENTITY

    coord, report = make_coordinator()
    coord.entry.data[CONF_HEATER_TEMP_ENTITY] = "sensor.water"
    report("sensor.water", "25", "°C")
    report("sensor.grid", "300")
    report("sensor.solar", "0", "kW")
    await coord.async_save_settings(
        {"heater_comfort_enabled": True, "heater_comfort_times": "21:00, 7:00"}
    )
    assert coord.config.heater_comfort_times == "07:00, 21:00"
    tz = integration.dt_util.get_default_time_zone()
    # A grid step "now" (no prices known -> default price; window soon -> heat now).
    coord.config.heater_comfort_times = f"{(NOW.astimezone(tz) + timedelta(minutes=50)):%H:%M}"

    await coord._async_update_data()  # builds the heater plan
    payload = coord.get_heater_plan_payload()
    assert payload["enabled"] is True
    assert payload["plan"]["status"] in ("grid_planned", "at_risk")
    snap = coord._with_heater_directive(coord._build_snapshot())
    assert snap.heater_comfort_heat_now is True
    assert snap.heater_comfort_target_c == 41.0

    await coord.async_save_state()
    saved = coord._store.async_save.await_args.args[0]
    assert saved["heater_comfort_enabled"] is True
    assert "model" in saved["heater_learner"]


@pytest.mark.parametrize(
    ("temp", "temp_age", "power_age", "quarantined", "idle"),
    [
        (45.8, 0, 0, False, True),
        (21.5, 0, 0, True, False),
        (45.8, 3600, 0, True, False),
        (21.5, 0, 90, False, False),
    ],
)
def test_heater_w_return_distinguishes_hot_thermostat_from_failure(
    make_coordinator, temp, temp_age, power_age, quarantined, idle
):
    from dataclasses import replace

    from custom_components.hass_solar_orchestrator.const import CONF_HEATER_TEMP_ENTITY

    coord, report = make_coordinator()
    coord.entry.data[CONF_HEATER_TEMP_ENTITY] = "sensor.water"
    report("sensor.water", str(temp), "°C", age=temp_age)
    report("switch.water", "on")
    coord._expected_heater_on = True
    coord.runtime_state.heater_comfort_owned = True
    coord.runtime_state.heater_last_changed_at = NOW - timedelta(seconds=60)
    coord.heater_plan = SimpleNamespace(
        next_window=lambda: SimpleNamespace(at=NOW + timedelta(minutes=15), target_c=45.0),
    )
    for second in range(3):
        snapshot = replace(
            coord._build_snapshot(),
            now=NOW + timedelta(seconds=second),
            heater_power_w=1.0,
            heater_power_sample_time=NOW + timedelta(seconds=second - power_age),
        )
        coord._check_w_return_and_external(snapshot)

    assert coord.runtime_state.heater_quarantined is quarantined
    assert coord.runtime_state.heater_thermostat_idle is idle


async def test_invalid_comfort_times_rejected(make_coordinator):
    coord, _ = make_coordinator()
    with pytest.raises(ServiceValidationError):
        await coord.async_save_settings({"heater_comfort_times": "mañana"})


async def test_stale_water_temperature_blocks_comfort_directive(make_coordinator):
    from custom_components.hass_solar_orchestrator.const import CONF_HEATER_TEMP_ENTITY

    coord, report = make_coordinator()
    coord.entry.data[CONF_HEATER_TEMP_ENTITY] = "sensor.water"
    report("sensor.water", "25", "°C", age=3600)  # frozen for an hour
    report("sensor.grid", "300")
    report("sensor.solar", "0", "kW")
    tz = integration.dt_util.get_default_time_zone()
    await coord.async_save_settings(
        {
            "heater_comfort_enabled": True,
            "heater_comfort_times": f"{(NOW.astimezone(tz) + timedelta(minutes=50)):%H:%M}",
        }
    )
    await coord._async_update_data()
    assert coord.get_heater_plan_payload()["plan"]["status"] == "no_data"
    snap = coord._with_heater_directive(coord._build_snapshot())
    assert snap.heater_comfort_heat_now is False


def test_conflicts_only_for_automations_acting_on_the_load(make_coordinator):
    from homeassistant.components.automation import DATA_COMPONENT

    coord, _ = make_coordinator()

    def auto(eid, actions=None, refs=(), raw=True):
        ent = SimpleNamespace(entity_id=eid, referenced_entities=set(refs))
        if raw:
            ent.raw_config = {"actions": actions or []}
        return ent

    autos = [
        auto(
            "automation.heat_at_night",
            [{"action": "switch.turn_on", "target": {"entity_id": "switch.water"}}],
        ),
        auto(
            "automation.termo_notify",
            [{"action": "notify.mobile", "data": {"message": "hi"}}],
            refs=("switch.water",),
        ),  # only reads it (condition)
        auto(
            "automation.termo_audit_off",
            [{"action": "switch.turn_on", "target": {"entity_id": "switch.water"}}],
        ),
        auto("automation.legacy_no_raw", refs=("switch.water",), raw=False),
        auto(  # pool automation that only CHECKS the heater inside a choose
            "automation.pool_checks_heater",
            [
                {
                    "choose": [
                        {
                            "conditions": [
                                {"condition": "state", "entity_id": "switch.water", "state": "off"}
                            ],
                            "sequence": [
                                {"action": "switch.turn_on", "target": {"entity_id": "switch.pool"}}
                            ],
                        }
                    ]
                }
            ],
        ),
        auto(  # nested service call on the heater inside if/then
            "automation.nested_heater",
            [
                {
                    "if": [{"condition": "time", "after": "03:00"}],
                    "then": [{"action": "homeassistant.turn_off", "entity_id": "switch.water"}],
                }
            ],
        ),
    ]
    coord.hass.data = {DATA_COMPONENT: SimpleNamespace(entities=autos)}
    on = {
        "automation.heat_at_night": "on",
        "automation.termo_notify": "on",
        "automation.termo_audit_off": "off",
        "automation.legacy_no_raw": "on",
        "automation.pool_checks_heater": "on",
        "automation.nested_heater": "on",
    }
    real_get = coord.hass.states.get.side_effect

    def get(eid):
        if eid in on:
            return SimpleNamespace(state=on[eid], attributes={"friendly_name": eid})
        return real_get(eid)

    coord.hass.states.get.side_effect = get
    found = {c["entity_id"] for c in coord.detect_conflicts("heater")}
    assert found == {
        "automation.heat_at_night",
        "automation.legacy_no_raw",
        "automation.nested_heater",
    }


async def test_comfort_schedule_helper_drives_the_plan(make_coordinator):
    from custom_components.hass_solar_orchestrator.const import CONF_HEATER_TEMP_ENTITY

    coord, report = make_coordinator()
    coord.entry.data[CONF_HEATER_TEMP_ENTITY] = "sensor.water"
    report("sensor.water", "30", "°C")
    report("schedule.agua_caliente", "off")
    tz = integration.dt_util.get_default_time_zone()
    soon = NOW.astimezone(tz) + timedelta(hours=2)
    day = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")[
        soon.weekday()
    ]
    blocks = {
        "schedule.agua_caliente": {
            day: [{"from": f"{soon:%H:%M}:00", "to": "23:59:00", "data": {"temperatura": 44}}]
        }
    }
    coord.hass.services.async_call = AsyncMock(return_value=blocks)
    await coord.async_save_settings(
        {"heater_comfort_enabled": True, "heater_comfort_schedule": "schedule.agua_caliente"}
    )
    await coord._async_update_data()
    payload = coord.get_heater_plan_payload()
    assert payload["comfort_source"] == "schedule.agua_caliente"
    assert payload["plan"]["windows"][0]["target_c"] == 44.0
    coord.hass.services.async_call.assert_any_await(
        "schedule",
        "get_schedule",
        {"entity_id": "schedule.agua_caliente"},
        blocking=True,
        return_response=True,
    )
    with pytest.raises(ServiceValidationError):
        await coord.async_save_settings({"heater_comfort_schedule": "switch.not_a_schedule"})


@pytest.mark.parametrize(("temp", "quarantined"), [(47.8, False), (40.0, True)])
def test_hot_heater_at_thermostat_cutoff_is_idle_outside_comfort_windows(
    make_coordinator, temp, quarantined
):
    """Regression 2026-12-02: water at the learned cut-off, ON at ~0 W, no comfort window."""
    from dataclasses import replace

    from custom_components.hass_solar_orchestrator.const import CONF_HEATER_TEMP_ENTITY

    coord, report = make_coordinator()
    coord.entry.data[CONF_HEATER_TEMP_ENTITY] = "sensor.water"
    coord._heater.model.max_c = 47.91
    report("sensor.water", str(temp), "°C")
    report("switch.water", "on")
    coord._expected_heater_on = True
    coord.runtime_state.heater_comfort_owned = False
    coord.runtime_state.heater_last_changed_at = NOW - timedelta(hours=1)
    coord.heater_plan = None
    for second in range(3):
        snapshot = replace(
            coord._build_snapshot(),
            now=NOW + timedelta(seconds=second),
            heater_power_w=1.0,
            heater_power_sample_time=NOW + timedelta(seconds=second),
        )
        coord._check_w_return_and_external(snapshot)

    assert coord.runtime_state.heater_quarantined is quarantined
    assert coord.runtime_state.heater_thermostat_idle is not quarantined


def test_unavailable_heater_switch_keeps_the_heating_cycle_memory(make_coordinator):
    """A plug reconnecting (unavailable) must not look like an off/on of the heater."""
    from dataclasses import replace

    from custom_components.hass_solar_orchestrator.engine import (
        _update_heater_thermostat_idle,
    )

    coord, report = make_coordinator()
    coord.runtime_state.heater_seen_active_draw = True
    report("switch.water", "unavailable")
    snapshot = replace(coord._build_snapshot(), heater_power_w=None)
    assert snapshot.heater_switch_available is False

    _update_heater_thermostat_idle(snapshot, coord.runtime_state)

    assert coord.runtime_state.heater_seen_active_draw is True
    report("switch.water", "off")
    assert coord._build_snapshot().heater_switch_available is True


async def test_placeholder_contracted_power_raises_repair_until_set(make_coordinator, monkeypatch):
    ir = MagicMock()
    monkeypatch.setattr(integration, "ir", ir)
    coord, _ = make_coordinator()

    coord._store.async_load.return_value = None
    await coord.async_load_state()
    ir.async_create_issue.assert_called_once()
    assert ir.async_create_issue.call_args.kwargs["translation_key"] == (
        "contracted_power_unconfirmed"
    )

    await coord.async_save_settings({"contracted_power_w": 4000})
    ir.async_delete_issue.assert_called_once()
    saved = coord._store.async_save.await_args.args[0]
    assert saved["contracted_power_confirmed"] is True

    ir.reset_mock()
    coord2, _ = make_coordinator()
    coord2._store.async_load.return_value = {"contracted_power_w": 4000}
    await coord2.async_load_state()
    ir.async_create_issue.assert_not_called()
    ir.async_delete_issue.assert_called_once()


async def test_heater_5min_sensor_10s_ticks_dedup_and_preserve_count(make_coordinator, monkeypatch):
    """5-min power sensor evaluated every 10s must require 3 distinct fresh post-order samples."""
    from custom_components.hass_solar_orchestrator.const import (
        CONF_HEATER_POWER_ENTITY,
        CONF_HEATER_TEMP_ENTITY,
    )

    clock = [NOW]
    monkeypatch.setattr(integration.dt_util, "utcnow", lambda: clock[0])

    coord, _ = make_coordinator()
    coord.entry.data[CONF_HEATER_POWER_ENTITY] = "sensor.water_power"
    coord.entry.data[CONF_HEATER_TEMP_ENTITY] = "sensor.water"
    coord.runtime_state.started_at = NOW - timedelta(minutes=10)
    coord.runtime_state.heater_solar_owned = True
    coord.runtime_state.heater_last_changed_at = NOW
    coord._expected_heater_on = True

    states: dict[str, SimpleNamespace] = {}
    coord.hass.states.get.side_effect = states.get

    def set_state(entity: str, value: str, ts: datetime, unit: str = "W") -> None:
        states[entity] = SimpleNamespace(
            state=value,
            attributes={"unit_of_measurement": unit},
            last_reported=ts,
        )

    set_state("switch.water", "on", NOW, "")
    set_state("sensor.water", "21.5", NOW, "°C")
    # Pre-order sample (60s before turn-on): must never count.
    set_state("sensor.water_power", "1.0", NOW - timedelta(seconds=60))

    async def tick(at: datetime) -> None:
        clock[0] = at
        set_state("sensor.grid", "-2000", at)
        set_state("sensor.solar", "2.5", at, "kW")
        set_state("sensor.water", "21.5", at, "°C")
        await coord._async_update_data()

    # Ticks up to 290s with pre-order sample only: count stays 0.
    for sec in range(0, 300, 10):
        await tick(NOW + timedelta(seconds=sec))
    assert coord.runtime_state.heater_discrepancy_count == 0
    assert coord.runtime_state.heater_quarantined is False

    # Sample 1 arrives at t=300s (1 W). Ticks 300..590s must count it once and keep count=1
    # even after sample age exceeds 120s (at t=430s..590s).
    set_state("sensor.water_power", "1.0", NOW + timedelta(seconds=300))
    for sec in range(300, 600, 10):
        if sec == 350:
            # Out-of-order older timestamp must be ignored without losing count.
            set_state("sensor.water_power", "1.0", NOW + timedelta(seconds=250))
        elif sec == 460:
            # Brief unavailability between 5-min reports must not lose accumulated count.
            set_state("sensor.water_power", "unavailable", NOW + timedelta(seconds=460))
        await tick(NOW + timedelta(seconds=sec))
        assert coord.runtime_state.heater_discrepancy_count == 1
        assert coord.runtime_state.heater_quarantined is False

    # Sample 2 arrives at t=600s (1 W). Ticks 600..890s keep count=2.
    set_state("sensor.water_power", "1.0", NOW + timedelta(seconds=600))
    for sec in range(600, 900, 10):
        await tick(NOW + timedelta(seconds=sec))
        assert coord.runtime_state.heater_discrepancy_count == 2
        assert coord.runtime_state.heater_quarantined is False

    # Sample 3 arrives at t=900s (1 W) -> cold heater with 3 distinct samples quarantines & alerts.
    set_state("sensor.water_power", "1.0", NOW + timedelta(seconds=900))
    await tick(NOW + timedelta(seconds=900))
    assert coord.runtime_state.heater_discrepancy_count == 3
    assert coord.runtime_state.heater_quarantined is True
    assert any(
        e["type"] == "quarantine" and e["target"] == "heater" for e in coord.blackbox
    )


async def test_heater_1020w_active_heating_then_1w_thermostat_cutoff_no_quarantine(
    make_coordinator, monkeypatch
):
    """1 W before heating, then 1020 W heating, then 1 W mechanical cut-off must not quarantine."""
    from custom_components.hass_solar_orchestrator.const import (
        CONF_HEATER_POWER_ENTITY,
        CONF_HEATER_TEMP_ENTITY,
    )

    clock = [NOW]
    monkeypatch.setattr(integration.dt_util, "utcnow", lambda: clock[0])

    coord, _ = make_coordinator()
    coord.entry.data[CONF_HEATER_POWER_ENTITY] = "sensor.water_power"
    coord.entry.data[CONF_HEATER_TEMP_ENTITY] = "sensor.water"
    coord.runtime_state.started_at = NOW - timedelta(minutes=10)
    coord.runtime_state.heater_solar_owned = True
    coord.runtime_state.heater_last_changed_at = NOW
    coord._expected_heater_on = True

    states: dict[str, SimpleNamespace] = {}
    coord.hass.states.get.side_effect = states.get

    def set_state(entity: str, value: str, ts: datetime, unit: str = "W") -> None:
        states[entity] = SimpleNamespace(
            state=value,
            attributes={"unit_of_measurement": unit},
            last_reported=ts,
        )

    set_state("switch.water", "on", NOW, "")

    async def step(sec: int, power_w: str | None = None) -> None:
        at = NOW + timedelta(seconds=sec)
        clock[0] = at
        set_state("sensor.grid", "-2000", at)
        set_state("sensor.solar", "2.5", at, "kW")
        set_state("sensor.water", "30.0", at, "°C")
        if power_w is not None:
            set_state("sensor.water_power", power_w, at)
        await coord._async_update_data()

    # Report 1: 1 W -> count=1
    await step(300, "1.0")
    assert coord.runtime_state.heater_discrepancy_count == 1

    # Report 2: 1020 W -> resets count=0 and marks heater_seen_active_draw
    await step(600, "1020.0")
    assert coord.runtime_state.heater_discrepancy_count == 0
    assert coord.runtime_state.heater_seen_active_draw is True

    # Mechanical thermostat cuts back to 1 W for multiple 5-min reports: never quarantines
    for sec in (900, 1200, 1500):
        await step(sec, "1.0")
        assert coord.runtime_state.heater_discrepancy_count == 0
        assert coord.runtime_state.heater_quarantined is False


@pytest.mark.parametrize("mode", ["cutoff", "comfort_target"])
async def test_heater_5min_respects_thermostat_idle_when_hot_or_target_met(
    make_coordinator, monkeypatch, mode
):
    """Hot water near cut-off or met comfort target stays thermostat_idle across 5-min reports."""
    from custom_components.hass_solar_orchestrator.const import (
        CONF_HEATER_POWER_ENTITY,
        CONF_HEATER_TEMP_ENTITY,
    )

    clock = [NOW]
    monkeypatch.setattr(integration.dt_util, "utcnow", lambda: clock[0])

    coord, _ = make_coordinator()
    coord.entry.data[CONF_HEATER_POWER_ENTITY] = "sensor.water_power"
    coord.entry.data[CONF_HEATER_TEMP_ENTITY] = "sensor.water"
    coord._heater.model.max_c = 48.4
    coord.runtime_state.started_at = NOW - timedelta(minutes=10)
    coord.runtime_state.heater_last_changed_at = NOW
    coord._expected_heater_on = True
    if mode == "comfort_target":
        coord.runtime_state.heater_comfort_owned = True
        coord.heater_plan = SimpleNamespace(
            next_window=lambda: SimpleNamespace(at=NOW + timedelta(hours=1), target_c=45.0),
        )
        temp_str = "45.5"
    else:
        coord.runtime_state.heater_solar_owned = True
        coord.heater_plan = None
        temp_str = "47.3"

    states: dict[str, SimpleNamespace] = {}
    coord.hass.states.get.side_effect = states.get

    def set_state(entity: str, value: str, ts: datetime, unit: str = "W") -> None:
        states[entity] = SimpleNamespace(
            state=value,
            attributes={"unit_of_measurement": unit},
            last_reported=ts,
        )

    set_state("switch.water", "on", NOW, "")

    for idx in range(1, 5):
        report_t = NOW + timedelta(minutes=5 * idx)
        set_state("sensor.water_power", "1.0", report_t)
        for offset_s in (0, 60, 150, 240):
            at = report_t + timedelta(seconds=offset_s)
            clock[0] = at
            set_state("sensor.grid", "-2000", at)
            set_state("sensor.solar", "2.5", at, "kW")
            set_state("sensor.water", temp_str, at, "°C")
            coord._check_w_return_and_external(coord._build_snapshot())

    assert coord.runtime_state.heater_quarantined is False
    assert coord.runtime_state.heater_discrepancy_count == 0
    assert coord.runtime_state.heater_thermostat_idle is True


async def test_heater_discrepancy_resets_on_cycle_change_and_clear_quarantine(
    make_coordinator, monkeypatch
):
    """Discrepancy counter and sample tracking reset on cycle change and clear_quarantine."""
    from dataclasses import replace

    from custom_components.hass_solar_orchestrator.const import CONF_HEATER_TEMP_ENTITY

    clock = [NOW]
    monkeypatch.setattr(integration.dt_util, "utcnow", lambda: clock[0])

    coord, report = make_coordinator()
    coord.entry.data[CONF_HEATER_TEMP_ENTITY] = "sensor.water"
    report("sensor.water", "22.0", "°C")
    report("switch.water", "on")
    coord._expected_heater_on = True
    coord.runtime_state.heater_last_changed_at = NOW - timedelta(seconds=60)

    # 2 bad samples in cycle 1
    for step_s in (0, 300):
        snap = replace(
            coord._build_snapshot(),
            now=NOW + timedelta(seconds=step_s),
            heater_power_w=1.0,
            heater_power_sample_time=NOW + timedelta(seconds=step_s),
        )
        coord._check_w_return_and_external(snap)
    assert coord.runtime_state.heater_discrepancy_count == 2

    # Cycle ends (OFF), then starts anew (ON with new heater_last_changed_at)
    report("switch.water", "off")
    coord._expected_heater_on = False
    coord.runtime_state.heater_last_changed_at = NOW + timedelta(seconds=400)
    coord._check_w_return_and_external(
        replace(coord._build_snapshot(), now=NOW + timedelta(seconds=410))
    )
    assert coord.runtime_state.heater_discrepancy_count == 0

    report("switch.water", "on")
    coord._expected_heater_on = True
    coord.runtime_state.heater_last_changed_at = NOW + timedelta(seconds=500)
    # 1st sample of cycle 2 -> count=1 (no carryover from cycle 1)
    coord._check_w_return_and_external(
        replace(
            coord._build_snapshot(),
            now=NOW + timedelta(seconds=600),
            heater_power_w=1.0,
            heater_power_sample_time=NOW + timedelta(seconds=600),
        )
    )
    assert coord.runtime_state.heater_discrepancy_count == 1
    assert coord.runtime_state.heater_quarantined is False

    # Also reset when heater_last_changed_at jumps directly without an intervening OFF tick
    coord.runtime_state.heater_last_changed_at = NOW + timedelta(seconds=700)
    coord._check_w_return_and_external(
        replace(
            coord._build_snapshot(),
            now=NOW + timedelta(seconds=750),
            heater_power_w=1.0,
            heater_power_sample_time=NOW + timedelta(seconds=750),
        )
    )
    assert coord.runtime_state.heater_discrepancy_count == 1

    # Reach quarantine with 2 more distinct samples
    for step_s in (1050, 1350):
        coord._check_w_return_and_external(
            replace(
                coord._build_snapshot(),
                now=NOW + timedelta(seconds=step_s),
                heater_power_w=1.0,
                heater_power_sample_time=NOW + timedelta(seconds=step_s),
            )
        )
    assert coord.runtime_state.heater_quarantined is True

    # Clear quarantine: resets flag and counter, and does not recount the triggering sample
    clock[0] = NOW + timedelta(seconds=1360)
    await coord.async_clear_quarantine("heater")
    assert coord.runtime_state.heater_quarantined is False
    assert coord.runtime_state.heater_discrepancy_count == 0

    coord._check_w_return_and_external(
        replace(
            coord._build_snapshot(),
            now=NOW + timedelta(seconds=1360),
            heater_power_w=1.0,
            heater_power_sample_time=NOW + timedelta(seconds=1350),
        )
    )
    assert coord.runtime_state.heater_discrepancy_count == 0

    # Needs 3 new strictly newer samples after clearing to quarantine again
    for expected_count, step_s in enumerate((1650, 1950, 2250), start=1):
        coord._check_w_return_and_external(
            replace(
                coord._build_snapshot(),
                now=NOW + timedelta(seconds=step_s),
                heater_power_w=1.0,
                heater_power_sample_time=NOW + timedelta(seconds=step_s),
            )
        )
        assert coord.runtime_state.heater_discrepancy_count == expected_count
    assert coord.runtime_state.heater_quarantined is True


async def test_pool_optional_power_sensor_w_return_dedup_and_quarantine(
    make_coordinator, monkeypatch
):
    """Pool pump with optional power sensor applies the same sample dedup & resets."""
    from dataclasses import replace

    from custom_components.hass_solar_orchestrator.const import (
        CONF_POOL_POWER_ENTITY,
        CONF_POOL_SWITCH_ENTITY,
    )

    clock = [NOW]
    monkeypatch.setattr(integration.dt_util, "utcnow", lambda: clock[0])

    coord, _ = make_coordinator()
    coord.entry.data[CONF_POOL_SWITCH_ENTITY] = "switch.pool"
    coord.config.load_modes["pool"] = "active"

    states: dict[str, SimpleNamespace] = {}
    coord.hass.states.get.side_effect = states.get

    def set_state(entity: str, value: str, ts: datetime, unit: str = "W") -> None:
        states[entity] = SimpleNamespace(
            state=value,
            attributes={"unit_of_measurement": unit},
            last_reported=ts,
        )

    set_state("switch.pool", "on", NOW, "")
    coord._expected_pool_on = True
    coord.runtime_state.pool_last_changed_at = NOW

    # 1. Without optional pool_power_entity configured, never quarantines.
    for sec in (60, 300, 600, 900):
        coord._check_w_return_and_external(
            replace(coord._build_snapshot(), now=NOW + timedelta(seconds=sec))
        )
    assert coord.runtime_state.pool_quarantined is False
    assert coord.runtime_state.pool_discrepancy_count == 0

    # 2. With optional pool_power_entity reporting every 5 min and 10s ticks:
    coord.entry.data[CONF_POOL_POWER_ENTITY] = "sensor.pool_power"
    # Pre-order sample is ignored
    set_state("sensor.pool_power", "1.0", NOW - timedelta(seconds=60))
    coord._check_w_return_and_external(
        replace(coord._build_snapshot(), now=NOW + timedelta(seconds=60))
    )
    assert coord.runtime_state.pool_discrepancy_count == 0

    # Sample 1 at t=300s counted once and preserved through stale gap until t=590s
    set_state("sensor.pool_power", "1.0", NOW + timedelta(seconds=300))
    for sec in (300, 310, 320, 450, 590):
        coord._check_w_return_and_external(
            replace(coord._build_snapshot(), now=NOW + timedelta(seconds=sec))
        )
        assert coord.runtime_state.pool_discrepancy_count == 1
        assert coord.runtime_state.pool_quarantined is False

    # Out-of-order sample ignored without resetting count
    set_state("sensor.pool_power", "1.0", NOW + timedelta(seconds=250))
    coord._check_w_return_and_external(
        replace(coord._build_snapshot(), now=NOW + timedelta(seconds=595))
    )
    assert coord.runtime_state.pool_discrepancy_count == 1

    # Fresh active draw (250 W) resets discrepancy counter
    set_state("sensor.pool_power", "250.0", NOW + timedelta(seconds=600))
    coord._check_w_return_and_external(
        replace(coord._build_snapshot(), now=NOW + timedelta(seconds=600))
    )
    assert coord.runtime_state.pool_discrepancy_count == 0

    # 3 distinct fresh increasing <20 W samples -> pool quarantine
    for expected_count, sec in enumerate((900, 1200, 1500), start=1):
        set_state("sensor.pool_power", "1.0", NOW + timedelta(seconds=sec))
        coord._check_w_return_and_external(
            replace(coord._build_snapshot(), now=NOW + timedelta(seconds=sec))
        )
        assert coord.runtime_state.pool_discrepancy_count == expected_count
    assert coord.runtime_state.pool_quarantined is True

    # Clear quarantine resets flag & count and ignores the triggering sample
    await coord.async_clear_quarantine("pool")
    assert coord.runtime_state.pool_quarantined is False
    assert coord.runtime_state.pool_discrepancy_count == 0
    coord._check_w_return_and_external(
        replace(coord._build_snapshot(), now=NOW + timedelta(seconds=1510))
    )
    assert coord.runtime_state.pool_discrepancy_count == 0
