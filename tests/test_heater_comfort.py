"""Engine behaviour of the hot-water comfort guarantee (grid heating on planner request)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from custom_components.hass_solar_orchestrator.const import OperatingMode, TelemetrySource
from custom_components.hass_solar_orchestrator.engine import evaluate
from custom_components.hass_solar_orchestrator.models import (
    EnergySnapshot,
    OrchestratorConfig,
    OrchestratorState,
)

T0 = datetime(2026, 11, 30, 4, 0, tzinfo=UTC)  # night: no sun, importing from grid


def _snap(offset_s: int = 0, **kw: object) -> EnergySnapshot:
    now = T0 + timedelta(seconds=offset_s)
    base = {
        "now": now,
        "solar_power_w": 0.0,
        "load_power_w": 400.0,
        "grid_power_w": 400.0,
        "battery_power_w": 0.0,
        "battery_soc": 15.0,
        "local_sample_time": now,
        "telemetry_source": TelemetrySource.MODBUS,
        "heater_temp_c": 28.0,
        "heater_comfort_heat_now": True,
        "heater_comfort_target_c": 41.0,
    }
    base.update(kw)
    return EnergySnapshot(**base)  # type: ignore[arg-type]


def _cfg(**kw: object) -> OrchestratorConfig:
    cfg = OrchestratorConfig(mode=OperatingMode.AUTO_SOLAR, heater_comfort_enabled=True)
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _heater_actions(plan):
    return [a for a in plan.actions if a.target == "heater"]


def test_comfort_request_turns_heater_on_from_grid() -> None:
    plan, state = evaluate(_snap(), _cfg(), OrchestratorState())
    acts = _heater_actions(plan)
    assert [a.action for a in acts] == ["turn_on"]
    assert acts[0].reason == "heater_comfort_grid"
    assert state.heater_comfort_owned and state.heater_solar_owned
    assert "heater_comfort_grid" in plan.reasons


def test_no_request_or_disabled_or_hot_does_nothing() -> None:
    for snap, cfg in (
        (_snap(heater_comfort_heat_now=False), _cfg()),
        (_snap(), _cfg(heater_comfort_enabled=False)),
        (_snap(heater_temp_c=42.0), _cfg()),
        (_snap(), _cfg(heater_enabled=False)),
    ):
        plan, _ = evaluate(snap, cfg, OrchestratorState())
        assert not _heater_actions(plan)


def test_observing_mode_only_simulates() -> None:
    plan, state = evaluate(_snap(), _cfg(mode=OperatingMode.OBSERVING), OrchestratorState())
    assert not _heater_actions(plan)
    assert any(a.target == "heater" for a in plan.simulated_actions)
    assert not state.heater_comfort_owned


def test_comfort_heating_is_not_shed_for_grid_import() -> None:
    state = OrchestratorState(
        heater_solar_owned=True,
        heater_comfort_owned=True,
        heater_last_changed_at=T0 - timedelta(hours=1),
    )
    cfg = _cfg(aux_shed_hold_seconds=0)
    plan, state = evaluate(_snap(heater_on=True, grid_power_w=1500.0), cfg, state)
    assert not _heater_actions(plan)
    assert state.heater_comfort_owned


def test_comfort_heating_stops_when_request_ends() -> None:
    state = OrchestratorState(
        heater_solar_owned=True,
        heater_comfort_owned=True,
        heater_last_changed_at=T0 - timedelta(hours=1),
    )
    snap = _snap(heater_on=True, grid_power_w=1500.0, heater_comfort_heat_now=False)
    plan, state = evaluate(snap, _cfg(), state)
    acts = _heater_actions(plan)
    assert [a.action for a in acts] == ["turn_off"]
    assert acts[0].reason == "heater_comfort_done"
    assert not state.heater_comfort_owned and not state.heater_solar_owned


def test_comfort_heating_stops_at_target_temperature() -> None:
    state = OrchestratorState(
        heater_solar_owned=True,
        heater_comfort_owned=True,
        heater_last_changed_at=T0 - timedelta(hours=1),
    )
    plan, _ = evaluate(_snap(heater_on=True, heater_temp_c=41.2), _cfg(), state)
    assert [a.action for a in _heater_actions(plan)] == ["turn_off"]


def test_icp_headroom_blocks_comfort_start() -> None:
    cfg = _cfg(contracted_power_w=3450.0, icp_margin_w=300.0)
    plan, _ = evaluate(_snap(grid_power_w=2800.0, load_power_w=2800.0), cfg, OrchestratorState())
    assert not _heater_actions(plan)


def test_scheduled_hot_water_takes_priority_over_force_ev() -> None:
    cfg = _cfg(mode=OperatingMode.FORCE_EV, contracted_power_w=3450, icp_margin_w=300)
    plan, state = evaluate(
        _snap(
            grid_power_w=2800,
            ev_connected=True,
            ev_charging=True,
            ev_power_w=2200,
            ev_min_amps_a=10,
            ev_mode="FV + Mínima Potencia",
        ),
        cfg,
        OrchestratorState(),
    )
    assert any(a.target == "ev_mode" and a.value == 3 for a in plan.actions)
    assert not _heater_actions(plan)
    assert "heater_comfort_waiting" in plan.reasons

    plan, _ = evaluate(
        _snap(30, ev_mode="FV Exclusivo", ev_connected=True),
        cfg,
        state,
    )
    assert [a.action for a in _heater_actions(plan)] == ["turn_on"]
    assert not any(a.target == "ev_mode" and a.value == 2 for a in plan.actions)


def test_comfort_can_heat_while_home_battery_charges_below_reserve() -> None:
    plan, _ = evaluate(
        _snap(grid_power_w=0, solar_power_w=1500, battery_power_w=-1100, battery_soc=15),
        _cfg(house_soc_floor=20),
        OrchestratorState(),
    )
    assert [a.action for a in _heater_actions(plan)] == ["turn_on"]
    assert all(not a.target.startswith("battery") for a in plan.actions)


def test_min_off_time_is_respected() -> None:
    state = OrchestratorState(heater_last_changed_at=T0 - timedelta(seconds=30))
    plan, _ = evaluate(_snap(), _cfg(heater_min_off_seconds=300), state)
    assert not _heater_actions(plan)


def test_blocked_or_quarantined_heater_is_never_started() -> None:
    plan, _ = evaluate(_snap(), _cfg(blocked_loads=("heater",)), OrchestratorState())
    assert not _heater_actions(plan)
    plan, _ = evaluate(_snap(), _cfg(), OrchestratorState(heater_quarantined=True))
    assert not _heater_actions(plan)


def test_icp_overload_still_sheds_comfort_heater() -> None:
    state = OrchestratorState(
        heater_solar_owned=True,
        heater_comfort_owned=True,
        heater_last_changed_at=T0 - timedelta(hours=1),
    )
    cfg = _cfg(contracted_power_w=3450.0, icp_margin_w=300.0)
    plan, state = evaluate(_snap(heater_on=True, grid_power_w=4200.0), cfg, state)
    assert any(a.action == "turn_off" for a in _heater_actions(plan))
    assert not state.heater_comfort_owned


def test_thermostat_cut_ends_comfort_run() -> None:
    state = OrchestratorState(
        heater_solar_owned=True,
        heater_comfort_owned=True,
        heater_last_changed_at=T0 - timedelta(minutes=30),
        heater_thermostat_idle=True,
        heater_seen_active_draw=True,
        heater_low_power_since=T0 - timedelta(minutes=10),
    )
    snap = _snap(heater_on=True, heater_power_w=0.0, heater_temp_c=36.0)
    plan, state = evaluate(snap, _cfg(), state)
    acts = _heater_actions(plan)
    assert [a.reason for a in acts] == ["heater_comfort_thermostat"]
    assert state.heater_comfort_lockout_until is None


def test_comfort_run_times_out_and_locks_out() -> None:
    state = OrchestratorState(
        heater_solar_owned=True,
        heater_comfort_owned=True,
        heater_last_changed_at=T0 - timedelta(minutes=241),
    )
    snap = _snap(heater_on=True, heater_power_w=1070.0, heater_temp_c=30.0)  # probe frozen
    plan, state = evaluate(snap, _cfg(), state)
    assert [a.reason for a in _heater_actions(plan)] == ["heater_comfort_timeout"]
    assert any(al.alert_id == "heater_comfort_timeout" for al in plan.alerts)
    assert state.heater_comfort_lockout_until == T0 + timedelta(minutes=120)
    # Locked out: the next request does not restart it.
    later = _snap(600, heater_on=False)
    state.heater_last_changed_at = T0 - timedelta(hours=1)
    plan, _ = evaluate(later, _cfg(), state)
    assert not _heater_actions(plan)
