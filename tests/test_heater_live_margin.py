"""Tests for opportunistic live-margin hot-water comfort backup."""

from __future__ import annotations

import importlib.util
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

if importlib.util.find_spec("homeassistant") is None:
    pytest.skip("homeassistant package not installed", allow_module_level=True)

from custom_components.hass_solar_orchestrator import coordinator as integration
from custom_components.hass_solar_orchestrator.const import (
    CONF_BATTERY_POWER_ENTITY,
    CONF_BATTERY_SOC_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_HEATER_POWER_ENTITY,
    CONF_HEATER_SWITCH_ENTITY,
    CONF_HEATER_TEMP_ENTITY,
    CONF_SOLAR_POWER_ENTITY,
    OperatingMode,
    TelemetrySource,
)
from custom_components.hass_solar_orchestrator.engine import evaluate
from custom_components.hass_solar_orchestrator.heater_planner import (
    ComfortSpec,
    ComfortWindow,
    HeaterModel,
    HeaterPlan,
    build_heater_plan,
)
from custom_components.hass_solar_orchestrator.models import EnergySnapshot

NOW = datetime(2026, 12, 17, 18, 15, tzinfo=UTC)  # 19:15 CET in Europe/Madrid or UTC+1


@pytest.fixture
def make_coord(monkeypatch):
    current_now = [NOW]
    monkeypatch.setattr(integration.dt_util, "utcnow", lambda: current_now[0])
    monkeypatch.setattr(integration, "Store", MagicMock())
    monkeypatch.setattr(
        integration.DataUpdateCoordinator,
        "__init__",
        lambda self, hass, *args, **kwargs: setattr(self, "hass", hass),
    )

    def make(*, with_battery: bool = True):
        hass = MagicMock()
        states: dict[str, object] = {}
        hass.states.get.side_effect = states.get
        hass.states.async_all.return_value = []
        hass.services.async_call = AsyncMock()
        data = {
            CONF_GRID_POWER_ENTITY: "sensor.grid",
            CONF_SOLAR_POWER_ENTITY: "sensor.solar",
            CONF_HEATER_SWITCH_ENTITY: "switch.water",
            CONF_HEATER_TEMP_ENTITY: "sensor.water_temp",
            CONF_HEATER_POWER_ENTITY: "sensor.water_power",
        }
        if with_battery:
            data[CONF_BATTERY_POWER_ENTITY] = "sensor.bat_power"
            data[CONF_BATTERY_SOC_ENTITY] = "sensor.bat_soc"
        entry = SimpleNamespace(entry_id="test", data=data, options={})
        coord = integration.SolarOrchestratorCoordinator(hass, entry)
        coord._store = AsyncMock()
        coord.async_request_refresh = AsyncMock()
        coord.config.mode = OperatingMode.AUTO_SOLAR
        coord.config.load_modes["heater"] = "active"
        coord.config.boot_grace_seconds = 0
        coord.config.contracted_power_w = 4000.0
        coord.config.icp_margin_w = 500.0
        coord.config.heater_nominal_w = 1040.0
        coord.config.heater_comfort_enabled = True
        coord.config.heater_comfort_temp_c = 40.0
        coord._heater.model.power_w = 1040.0

        def set_now(ts: datetime) -> None:
            current_now[0] = ts

        def report(entity: str, value: str, unit: str = "W", age_s: int = 0) -> None:
            states[entity] = SimpleNamespace(
                state=value,
                attributes={"unit_of_measurement": unit},
                last_reported=current_now[0] - timedelta(seconds=age_s),
            )

        report("sensor.grid", "1200")
        report("sensor.solar", "0")
        report("switch.water", "off")
        report("sensor.water_temp", "32.5", "°C")
        report("sensor.water_power", "0")
        if with_battery:
            report("sensor.bat_power", "0")
            report("sensor.bat_soc", "50", "%")
        return coord, report, set_now

    return make


def _unmet_plan(
    now: datetime,
    *,
    window_offset: timedelta = timedelta(minutes=45),
    target_c: float = 40.0,
    predicted_c: float = 32.5,
    met: bool = False,
    extra_windows: tuple[ComfortWindow, ...] = (),
) -> HeaterPlan:
    tz = integration.dt_util.get_default_time_zone()
    local_now = now.astimezone(tz)
    windows = (
        ComfortWindow(
            at=local_now + window_offset,
            target_c=target_c,
            predicted_c=predicted_c,
            met=met,
        ),
        *extra_windows,
    )
    return HeaterPlan(
        generated_at=now,
        status="at_risk" if any(not w.met for w in windows) else "ok",
        summary="test",
        temp_now_c=predicted_c,
        windows=windows,
    )


def _fresh_snap(coord, ts: datetime) -> EnergySnapshot:
    snap = coord._build_snapshot()
    kwargs: dict[str, object] = {
        "now": ts,
        "local_sample_time": ts,
        "solar_sample_time": ts,
    }
    if snap.battery_configured:
        kwargs["battery_sample_time"] = ts
        kwargs["battery_soc_sample_time"] = ts
    return replace(snap, **kwargs)  # type: ignore[arg-type]


def _sustain_and_eval(coord, *, start: datetime = NOW, step_s: int = 60, snap_fn=None):
    fn = snap_fn or (lambda ts: _fresh_snap(coord, ts))
    first = coord._with_heater_directive(fn(start))
    second_ts = start + timedelta(seconds=step_s)
    return first, coord._with_heater_directive(fn(second_ts))


def test_real_problem_planner_unmet_triggers_opportunistic_and_engine_starts(make_coord) -> None:
    coord, report, set_now = make_coord()
    tz = integration.dt_util.get_default_time_zone()
    local_now = NOW.astimezone(tz)
    target_at = local_now + timedelta(minutes=45)
    hour_key = local_now.replace(minute=0, second=0, microsecond=0)
    plan = build_heater_plan(
        local_now,
        enabled=True,
        temp_c=32.5,
        model=HeaterModel(power_w=1040.0),
        comfort_times=(ComfortSpec(target_at.hour, target_at.minute),),
        comfort_temp_c=40.0,
        solar_target_c=45.0,
        surplus_w_by_hour={},
        price_by_hour={hour_key: 0.20, hour_key + timedelta(hours=1): 0.20},
        demand_l_by_hour={},
        base_load_w_by_hour={hour_key.hour: 2520.0, (hour_key + timedelta(hours=1)).hour: 2520.0},
        import_limit_w=3500.0,
    )
    assert plan.windows and plan.windows[0].met is False
    assert plan.windows[0].predicted_c < 33.0
    assert plan.grid_heat_now(local_now) is False
    coord.heater_plan = plan

    report("sensor.grid", "1500")
    first = coord._with_heater_directive(coord._build_snapshot())
    assert first.heater_comfort_heat_now is False  # not sustained on first tick

    set_now(NOW + timedelta(seconds=65))
    report("sensor.grid", "1500")
    report("sensor.solar", "0")
    report("sensor.water_temp", "32.5", "°C")
    report("sensor.bat_power", "0")
    report("sensor.bat_soc", "50", "%")
    snap = coord._with_heater_directive(coord._build_snapshot())
    assert snap.heater_comfort_heat_now is True
    assert snap.heater_comfort_target_c == 40.0

    dispatch, next_state = evaluate(snap, coord.config, coord.runtime_state)
    assert any(a.target == "heater" and a.action == "turn_on" for a in dispatch.actions)
    assert next_state.heater_comfort_owned is True


def test_no_double_counting_while_heating_and_during_settling(make_coord) -> None:
    coord, report, set_now = make_coord()
    coord.heater_plan = _unmet_plan(NOW)
    report("sensor.grid", "1500")
    first, second = _sustain_and_eval(
        coord,
        snap_fn=lambda ts: replace(
            coord._build_snapshot(),
            now=ts,
            local_sample_time=ts,
            solar_sample_time=ts,
            battery_sample_time=ts,
            battery_soc_sample_time=ts,
        ),
    )
    assert first.heater_comfort_heat_now is False
    assert second.heater_comfort_heat_now is True

    # Heater turns on: 2400 W base + 1040 W heater = 3440 W <= 3500 W limit, plus settling.
    t2 = NOW + timedelta(seconds=70)
    set_now(t2)
    report("switch.water", "on")
    report("sensor.grid", "3440")
    report("sensor.solar", "0")
    report("sensor.water_temp", "34.0", "°C")
    report("sensor.water_power", "1040")
    report("sensor.bat_power", "0")
    report("sensor.bat_soc", "50", "%")
    coord.runtime_state.heater_comfort_owned = True
    coord.runtime_state.heater_solar_owned = True
    coord.runtime_state.heater_last_changed_at = t2 - timedelta(seconds=5)
    coord.runtime_state.settling_until = t2 + timedelta(seconds=10)
    coord.runtime_state.virtual_reserved_w = 1040.0

    running = coord._with_heater_directive(coord._build_snapshot())
    assert running.heater_comfort_heat_now is True

    # Without heater power sensor, an already-on heater is also not double-counted.
    coord.entry.data.pop(CONF_HEATER_POWER_ENTITY)
    no_pwr_sensor = coord._with_heater_directive(coord._build_snapshot())
    assert no_pwr_sensor.heater_comfort_heat_now is True


def test_never_exceeds_contracted_minus_margin_and_uses_max_of_nominal_or_learned(
    make_coord,
) -> None:
    coord, report, set_now = make_coord()
    coord.heater_plan = _unmet_plan(NOW)
    coord.config.heater_nominal_w = 1040.0
    coord._heater.model.power_w = 1300.0  # learned higher than nominal
    report("sensor.grid", "2300")  # 2300 + 1300 = 3600 > 3500 (even though 2300 + 1040 = 3340)

    t1 = NOW + timedelta(seconds=65)
    coord._with_heater_directive(coord._build_snapshot())
    set_now(t1)
    report("sensor.grid", "2300")
    report("sensor.solar", "0")
    report("sensor.water_temp", "32.5", "°C")
    report("sensor.bat_power", "0")
    report("sensor.bat_soc", "50", "%")
    assert coord._with_heater_directive(coord._build_snapshot()).heater_comfort_heat_now is False

    # Nominal higher than learned also respected.
    coord.config.heater_nominal_w = 1500.0
    coord._heater.model.power_w = 1040.0
    report("sensor.grid", "2100")  # 2100 + 1500 = 3600 > 3500
    assert coord._with_heater_directive(coord._build_snapshot()).heater_comfort_heat_now is False

    # Running heater that exceeds contracted - margin stops immediately.
    coord.config.heater_nominal_w = 1040.0
    coord._heater.model.power_w = 1040.0
    coord.runtime_state.heater_comfort_owned = True
    report("switch.water", "on")
    report("sensor.water_power", "1040")
    report("sensor.grid", "3501")
    stopped = coord._with_heater_directive(coord._build_snapshot())
    assert stopped.heater_comfort_heat_now is False


def test_window_time_bounds_met_status_and_no_other_window_target(make_coord) -> None:
    coord, report, set_now = make_coord()
    tz = integration.dt_util.get_default_time_zone()
    local_now = NOW.astimezone(tz)

    # > 1 hour before window -> blocked
    coord.heater_plan = _unmet_plan(NOW, window_offset=timedelta(hours=1, seconds=1))
    _, res = _sustain_and_eval(
        coord,
        snap_fn=lambda ts: replace(
            coord._build_snapshot(),
            now=ts,
            local_sample_time=ts,
            solar_sample_time=ts,
            battery_sample_time=ts,
            battery_soc_sample_time=ts,
        ),
    )
    assert res.heater_comfort_heat_now is False

    # Window already met -> blocked
    coord.heater_plan = _unmet_plan(NOW, window_offset=timedelta(minutes=30), met=True)
    _, res = _sustain_and_eval(
        coord,
        snap_fn=lambda ts: replace(
            coord._build_snapshot(),
            now=ts,
            local_sample_time=ts,
            solar_sample_time=ts,
            battery_sample_time=ts,
            battery_soc_sample_time=ts,
        ),
    )
    assert res.heater_comfort_heat_now is False

    # Past / exact window -> blocked
    coord.heater_plan = _unmet_plan(NOW, window_offset=timedelta(seconds=0))
    assert coord._with_heater_directive(coord._build_snapshot()).heater_comfort_heat_now is False

    # Multiple windows: must NOT pick 46°C from met window or later window
    other_met = ComfortWindow(
        at=local_now + timedelta(minutes=20), target_c=46.0, predicted_c=46.5, met=True
    )
    other_later = ComfortWindow(
        at=local_now + timedelta(hours=11), target_c=48.0, predicted_c=35.0, met=False
    )
    coord.heater_plan = _unmet_plan(
        NOW,
        window_offset=timedelta(minutes=59),
        target_c=40.0,
        extra_windows=(other_met, other_later),
    )
    coord._with_heater_directive(coord._build_snapshot())
    set_now(NOW + timedelta(seconds=60))
    report("sensor.grid", "1200")
    report("sensor.solar", "0")
    report("sensor.water_temp", "39.5", "°C")
    report("sensor.bat_power", "0")
    report("sensor.bat_soc", "50", "%")
    res = coord._with_heater_directive(coord._build_snapshot())
    assert res.heater_comfort_heat_now is True
    assert res.heater_comfort_target_c == 40.0

    # At or above window target -> blocked
    report("sensor.water_temp", "40.0", "°C")
    assert coord._with_heater_directive(coord._build_snapshot()).heater_comfort_heat_now is False


def test_plan_and_temperature_freshness_guards(make_coord) -> None:
    coord, report, _ = make_coord()
    # Stale plan (> 20 min)
    coord.heater_plan = _unmet_plan(NOW - timedelta(minutes=21))
    _, res = _sustain_and_eval(
        coord,
        snap_fn=lambda ts: replace(
            coord._build_snapshot(),
            now=ts,
            local_sample_time=ts,
            solar_sample_time=ts,
            battery_sample_time=ts,
            battery_soc_sample_time=ts,
        ),
    )
    assert res.heater_comfort_heat_now is False

    # Stale water temp (> 30 min)
    coord.heater_plan = _unmet_plan(NOW)
    report("sensor.water_temp", "32.5", "°C", age_s=1801)
    _, res = _sustain_and_eval(
        coord,
        snap_fn=lambda ts: replace(
            coord._build_snapshot(),
            now=ts,
            local_sample_time=ts,
            solar_sample_time=ts,
            battery_sample_time=ts,
            battery_soc_sample_time=ts,
        ),
    )
    assert res.heater_comfort_heat_now is False


@pytest.mark.parametrize(
    "bad_fields",
    [
        {"telemetry_source": TelemetrySource.CLOUD_FALLBACK},
        {"telemetry_source": TelemetrySource.UNAVAILABLE},
        {"critical_sensor_invalid": True},
        {"local_sample_time": NOW - timedelta(seconds=31)},
        {"solar_sample_time": NOW - timedelta(seconds=31)},
        {"grid_power_w": None},
        {"solar_power_w": float("nan")},
        {"battery_sensor_invalid": True},
        {"battery_power_w": None, "battery_configured": True},
        {"battery_soc": None, "battery_configured": True},
        {"battery_sample_time": NOW - timedelta(seconds=31), "battery_configured": True},
        {"battery_soc_sample_time": NOW - timedelta(seconds=31), "battery_configured": True},
        {"sungrow_emergency": True},
        {"battery_power_w": 50.0},  # battery discharging
        {"battery_power_w": -600.0, "grid_power_w": 600.0},  # >= 500 W grid charge
    ],
)
def test_telemetry_and_battery_safety_blocks_opportunistic(make_coord, bad_fields) -> None:
    coord, _, _ = make_coord()
    coord.heater_plan = _unmet_plan(NOW)

    def make_snap(ts: datetime) -> EnergySnapshot:
        base = replace(
            coord._build_snapshot(),
            now=ts,
            local_sample_time=ts,
            solar_sample_time=ts,
            battery_sample_time=ts,
            battery_soc_sample_time=ts,
        )
        patched = dict(bad_fields)
        for ts_key in (
            "local_sample_time",
            "solar_sample_time",
            "battery_sample_time",
            "battery_soc_sample_time",
        ):
            if ts_key in patched and isinstance(patched[ts_key], datetime):
                offset = NOW - patched[ts_key]
                patched[ts_key] = ts - offset
        return replace(base, **patched)

    _, res = _sustain_and_eval(coord, snap_fn=make_snap)
    assert res.heater_comfort_heat_now is False


def test_minor_grid_charge_and_no_battery_house_allowed(make_coord) -> None:
    coord, report, _ = make_coord()
    coord.heater_plan = _unmet_plan(NOW)
    report("sensor.bat_power", "-300")  # < 500 W grid charge threshold
    report("sensor.grid", "1200")
    _, res = _sustain_and_eval(
        coord,
        snap_fn=lambda ts: replace(
            coord._build_snapshot(),
            now=ts,
            local_sample_time=ts,
            solar_sample_time=ts,
            battery_sample_time=ts,
            battery_soc_sample_time=ts,
        ),
    )
    assert res.heater_comfort_heat_now is True

    # House without battery configured
    coord_nobat, report_nb, _ = make_coord(with_battery=False)
    coord_nobat.heater_plan = _unmet_plan(NOW)
    report_nb("sensor.grid", "1200")
    _, res_nb = _sustain_and_eval(coord_nobat)
    assert res_nb.heater_comfort_heat_now is True


def test_heater_on_with_zero_power_still_reserves_and_target_capped(make_coord) -> None:
    coord, report, set_now = make_coord()
    coord._heater.model.max_c = 45.0  # cap = 44.7 °C
    coord.heater_plan = _unmet_plan(NOW, target_c=50.0, predicted_c=32.5)
    report("sensor.grid", "1500")
    _, active = _sustain_and_eval(coord)
    assert active.heater_comfort_heat_now is True
    assert active.heater_comfort_target_c == pytest.approx(44.7)

    # Heater ON but reporting 0 W (element not drawing yet): must still reserve 1040 W
    t2 = NOW + timedelta(seconds=70)
    set_now(t2)
    report("switch.water", "on")
    report("sensor.water_power", "0")
    report("sensor.grid", "2600")  # 2600 + 1040 > 3500
    report("sensor.solar", "0")
    report("sensor.water_temp", "35.0", "°C")
    report("sensor.bat_power", "0")
    report("sensor.bat_soc", "50", "%")
    assert coord._with_heater_directive(coord._build_snapshot()).heater_comfort_heat_now is False

    # Future plan timestamp or NaN temperature must never trigger
    coord.heater_plan = _unmet_plan(t2 + timedelta(minutes=5))
    report("sensor.grid", "1000")
    _, future_plan = _sustain_and_eval(coord, start=t2)
    assert future_plan.heater_comfort_heat_now is False

    coord.heater_plan = _unmet_plan(t2)
    report("sensor.water_temp", "35.0", "°C")
    snap_nan = replace(_fresh_snap(coord, t2), heater_temp_c=float("nan"))
    assert coord._with_heater_directive(snap_nan).heater_comfort_heat_now is False


def test_anti_oscillation_sustained_hold_hysteresis_and_min_off(make_coord) -> None:
    coord, report, set_now = make_coord()
    coord.heater_plan = _unmet_plan(NOW)

    def snap_at(ts: datetime) -> EnergySnapshot:
        return replace(
            coord._build_snapshot(),
            now=ts,
            local_sample_time=ts,
            solar_sample_time=ts,
            battery_sample_time=ts,
            battery_soc_sample_time=ts,
        )

    # Margin too tight for start buffer (3500 - 2420 = 1080; 1080 - 1040 = 40 < 100 W)
    report("sensor.grid", "2420")
    _, tight = _sustain_and_eval(coord, snap_fn=snap_at)
    assert tight.heater_comfort_heat_now is False

    # Sufficient margin, interrupted at 30 s -> resets hold timer
    report("sensor.grid", "1500")
    assert coord._with_heater_directive(snap_at(NOW)).heater_comfort_heat_now is False
    report("sensor.grid", "3000")
    assert (
        coord._with_heater_directive(snap_at(NOW + timedelta(seconds=30))).heater_comfort_heat_now
        is False
    )
    report("sensor.grid", "1500")
    assert (
        coord._with_heater_directive(snap_at(NOW + timedelta(seconds=40))).heater_comfort_heat_now
        is False
    )
    assert (
        coord._with_heater_directive(snap_at(NOW + timedelta(seconds=90))).heater_comfort_heat_now
        is False
    )
    assert (
        coord._with_heater_directive(snap_at(NOW + timedelta(seconds=100))).heater_comfort_heat_now
        is True
    )

    # Once active, small dip to 2420 W (<= 3500 total) stays active without oscillating
    report("sensor.grid", "2420")
    assert (
        coord._with_heater_directive(snap_at(NOW + timedelta(seconds=110))).heater_comfort_heat_now
        is True
    )

    # Respects min_off_seconds after turning off
    set_now(NOW + timedelta(seconds=120))
    coord._heater_live_margin_active = False
    coord._heater_live_margin_since = None
    coord.runtime_state.heater_last_changed_at = NOW + timedelta(seconds=115)
    report("sensor.grid", "1200")
    _, blocked_min_off = _sustain_and_eval(
        coord, start=NOW + timedelta(seconds=120), snap_fn=snap_at
    )
    assert blocked_min_off.heater_comfort_heat_now is False


@pytest.mark.parametrize(
    "setup_block",
    [
        lambda c: setattr(c.runtime_state, "heater_quarantined", True),
        lambda c: setattr(c.config, "blocked_loads", ("heater",)),
        lambda c: setattr(c.config, "heater_enabled", False),
        lambda c: setattr(c.config, "heater_comfort_enabled", False),
        lambda c: setattr(c.config, "mode", OperatingMode.PAUSED),
        lambda c: setattr(c.config, "mode", OperatingMode.MANUAL_TOTAL),
        lambda c: setattr(c.config, "mode", OperatingMode.HOUSE_PRIORITY),
        lambda c: (
            setattr(c.config, "heater_override", "off"),
            setattr(c.config, "heater_override_until", NOW + timedelta(minutes=30)),
        ),
        lambda c: (
            setattr(c.config, "heater_override", "on"),
            setattr(c.config, "heater_override_until", NOW + timedelta(minutes=30)),
        ),
        lambda c: setattr(c.config, "vacation_until", NOW + timedelta(hours=1)),
        lambda c: setattr(
            c.runtime_state, "heater_external_override_until", NOW + timedelta(minutes=10)
        ),
        lambda c: setattr(
            c.runtime_state, "heater_comfort_lockout_until", NOW + timedelta(minutes=10)
        ),
        lambda c: setattr(c.runtime_state, "aux_safe_rearm_until", NOW + timedelta(minutes=10)),
        lambda c: setattr(c.runtime_state, "heater_thermostat_idle", True),
        lambda c: setattr(c.runtime_state, "handoff_waiting_for_off", "heater"),
    ],
)
def test_quarantine_manual_pause_and_protections_respected(make_coord, setup_block) -> None:
    coord, _, _ = make_coord()
    coord.heater_plan = _unmet_plan(NOW)
    setup_block(coord)
    _, res = _sustain_and_eval(
        coord,
        snap_fn=lambda ts: replace(
            coord._build_snapshot(),
            now=ts,
            local_sample_time=ts,
            solar_sample_time=ts,
            battery_sample_time=ts,
            battery_soc_sample_time=ts,
        ),
    )
    assert res.heater_comfort_heat_now is False


def test_switch_unavailable_blocks_opportunistic(make_coord) -> None:
    coord, report, _ = make_coord()
    coord.heater_plan = _unmet_plan(NOW)
    report("switch.water", "unavailable")
    _, res = _sustain_and_eval(
        coord,
        snap_fn=lambda ts: replace(
            coord._build_snapshot(),
            now=ts,
            local_sample_time=ts,
            solar_sample_time=ts,
            battery_sample_time=ts,
            battery_soc_sample_time=ts,
        ),
    )
    assert res.heater_comfort_heat_now is False
