"""Regression tests for EV pause confirmation, fresh W checks, AUTO_SOLAR, and comfort."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from custom_components.hass_solar_orchestrator.const import OperatingMode, TelemetrySource
from custom_components.hass_solar_orchestrator.engine import (
    TRYDAN_MODE_MODULATED,
    TRYDAN_MODE_SOLAR_ONLY,
    evaluate,
)
from custom_components.hass_solar_orchestrator.models import (
    EnergySnapshot,
    OrchestratorConfig,
    OrchestratorState,
)

T0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)


def _snap(offset_s: int = 0, **kwargs: object) -> EnergySnapshot:
    now = T0 + timedelta(seconds=offset_s)
    defaults: dict[str, object] = {
        "now": now,
        "calendar_timezone": UTC,
        "solar_power_w": 3000.0,
        "load_power_w": 500.0,
        "grid_power_w": -2500.0,
        "battery_power_w": 0.0,
        "battery_soc": 50.0,
        "local_sample_time": now,
        "solar_sample_time": now,
        "battery_sample_time": now,
        "battery_soc_sample_time": now,
        "battery_configured": True,
        "telemetry_source": TelemetrySource.MODBUS,
        "ev_connected": True,
        "ev_mode": "FV Exclusivo",
        "ev_sample_time": now,
        "ev_pause_switch_configured": True,
        "ev_pause_switch_available": True,
    }
    defaults.update(kwargs)
    return EnergySnapshot(**defaults)  # type: ignore[arg-type]


def _cfg(**kwargs: object) -> OrchestratorConfig:
    defaults: dict[str, object] = {
        "mode": OperatingMode.AUTO_SOLAR,
        "load_modes": {"pool": "active", "heater": "active", "ev": "active"},
        "heater_enabled": False,
        "pool_enabled": False,
        "boot_grace_seconds": 0,
        "settling_lock_seconds": 0,
        "step_up_hold_seconds": 0,
        "settle_seconds": 10,
        "ev_min_stop_seconds": 180,
        "ev_pause_confirm_seconds": 30,
        "ev_battery_soc_floor": 10.0,
    }
    defaults.update(kwargs)
    return OrchestratorConfig(**defaults)  # type: ignore[arg-type]


def test_real_case_fresh_zero_watts_with_lagging_ev_charging_true_confirms_pause() -> None:
    """Fresh 0 W confirms pause even when ev_charging stays True for minutes after pausing."""
    cfg = _cfg(mode=OperatingMode.AUTO_SOLAR)

    # Tick 0: EV is drawing 1332 W at low reserve while battery discharges -> request pause.
    snap0 = _snap(
        0,
        grid_power_w=0.0,
        battery_power_w=300.0,
        battery_soc=8.0,
        ev_charging=True,
        ev_power_w=1332.0,
        ev_current_a=6.0,
        ev_paused=False,
    )
    plan0, state = evaluate(snap0, cfg, OrchestratorState())
    assert any(a.target == "ev_pause" and a.action == "turn_on" for a in plan0.actions)
    assert state.ev_pause_owned is True
    assert state.ev_pause_confirmed is False

    # Ticks +10s .. +240s: switch is ON and power is fresh 0 W, but ev_charging stays True.
    for offset_s in (10, 60, 120, 240):
        snap_idle = _snap(
            offset_s,
            grid_power_w=0.0,
            battery_power_w=200.0,
            battery_soc=8.0,
            ev_charging=True,
            ev_power_w=0.0,
            ev_current_a=0.0,
            ev_paused=True,
        )
        plan, state = evaluate(snap_idle, cfg, state)
        assert state.ev_pause_confirmed is True
        assert state.ev_pause_requested_at is None
        assert "ev_pause_failed_to_stop" not in plan.reasons
        assert not any(a.alert_id == "ev_pause_not_stopped" for a in plan.alerts)

    # If not paused yet and power is fresh 0 W while ev_charging is still True,
    # ev_actively_charging is False -> does not emit a spurious low-reserve pause.
    snap_not_charging = _snap(
        0,
        grid_power_w=0.0,
        battery_power_w=300.0,
        battery_soc=8.0,
        ev_charging=True,
        ev_power_w=0.0,
        ev_paused=False,
    )
    plan_nc, _ = evaluate(snap_not_charging, cfg, OrchestratorState())
    assert not any(a.target == "ev_pause" for a in plan_nc.actions)


def test_pause_confirmation_requires_switch_on_and_fresh_stopped_power() -> None:
    """Confirmation requires pause switch ON, fresh EV telemetry, and power <= 50 W."""
    cfg = _cfg(mode=OperatingMode.AUTO_SOLAR, ev_pause_confirm_seconds=30)
    base_state = OrchestratorState(
        ev_pause_owned=True,
        ev_pause_confirmed=False,
        ev_pause_requested_at=T0,
    )

    # 1) Power is 0 W fresh, but pause switch is still OFF -> cannot confirm.
    snap_switch_off = _snap(10, ev_paused=False, ev_charging=False, ev_power_w=0.0)
    plan_off, state_off = evaluate(snap_switch_off, cfg, base_state)
    assert state_off.ev_pause_confirmed is False
    assert "ev_pause_confirming" in plan_off.reasons

    # 2) Switch is ON, but EV still draws 1332 W -> cannot confirm; alerts after 30 s.
    snap_drawing = _snap(35, ev_paused=True, ev_charging=True, ev_power_w=1332.0)
    plan_draw, state_draw = evaluate(snap_drawing, cfg, base_state)
    assert state_draw.ev_pause_confirmed is False
    assert "ev_pause_failed_to_stop" in plan_draw.reasons

    # 3) Switch is ON and power reports 0 W, but EV telemetry is stale/invalid -> cannot confirm.
    snap_stale_ev = _snap(
        40,
        ev_paused=True,
        ev_charging=False,
        ev_power_w=0.0,
        ev_sample_time=T0,
    )
    plan_stale, state_stale = evaluate(snap_stale_ev, cfg, base_state)
    assert state_stale.ev_pause_confirmed is False
    assert "ev_pause_confirming" in plan_stale.reasons

    snap_invalid_ev = _snap(
        10,
        ev_paused=True,
        ev_charging=False,
        ev_power_w=0.0,
        ev_sensor_invalid=True,
    )
    plan_inv, state_inv = evaluate(snap_invalid_ev, cfg, base_state)
    assert state_inv.ev_pause_confirmed is False
    assert "ev_pause_confirming" in plan_inv.reasons


def test_never_resume_without_confirmed_pause_across_modes() -> None:
    """An unconfirmed pause must never emit a resume command regardless of surplus or mode."""
    for mode in (OperatingMode.AUTO_SOLAR, OperatingMode.AUTO_EV_MODULATED, OperatingMode.FORCE_EV):
        cfg = _cfg(mode=mode, ev_min_stop_seconds=180, step_up_hold_seconds=0)
        state = OrchestratorState(
            ev_pause_owned=True,
            ev_pause_confirmed=False,
            ev_pause_requested_at=T0 - timedelta(seconds=10),
            ev_stopped_at=T0 - timedelta(minutes=10),
        )
        snap = _snap(
            0,
            grid_power_w=-3000.0,
            battery_power_w=0.0,
            battery_soc=90.0,
            ev_paused=True,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_soc=40.0,
        )
        plan, next_state = evaluate(snap, cfg, state)
        assert not any(a.target == "ev_pause" and a.action == "turn_off" for a in plan.actions)
        assert next_state.ev_pause_confirmed is False
        assert next_state.ev_pause_resume_requested_at is None


def test_never_resume_when_reliable_telemetry_is_missing() -> None:
    """Confirmed pause never resumes if EV, battery, or local Modbus telemetry is unreliable."""
    cfg = _cfg(mode=OperatingMode.AUTO_SOLAR, ev_min_stop_seconds=180, step_up_hold_seconds=0)
    confirmed_state = OrchestratorState(
        ev_pause_owned=True,
        ev_pause_confirmed=True,
        ev_stopped_at=T0 - timedelta(minutes=10),
        ev_pause_resume_since=T0 - timedelta(seconds=60),
    )

    # Missing/stale EV reading
    plan_stale_ev, _ = evaluate(
        _snap(0, ev_paused=True, ev_sensor_invalid=True, grid_power_w=-3000.0),
        cfg,
        confirmed_state,
    )
    assert not any(a.target == "ev_pause" and a.action == "turn_off" for a in plan_stale_ev.actions)
    assert "ev_telemetry_stale" in plan_stale_ev.reasons

    # Missing/unreliable battery telemetry
    plan_bad_bat, _ = evaluate(
        _snap(
            0,
            ev_paused=True,
            grid_power_w=-3000.0,
            battery_soc=None,
            battery_soc_sample_time=None,
        ),
        cfg,
        confirmed_state,
    )
    assert not any(a.target == "ev_pause" and a.action == "turn_off" for a in plan_bad_bat.actions)
    assert "ev_blocked_battery_telemetry_unreliable" in plan_bad_bat.reasons

    # Missing/stale local Modbus (degraded)
    plan_degraded, _ = evaluate(
        _snap(
            60,
            ev_paused=True,
            grid_power_w=-3000.0,
            local_sample_time=T0,
            ev_sample_time=T0 + timedelta(seconds=60),
        ),
        cfg,
        confirmed_state,
    )
    assert plan_degraded.degraded is True
    assert not any(a.target == "ev_pause" and a.action == "turn_off" for a in plan_degraded.actions)

    # All telemetry fresh and reliable -> resumes cleanly
    plan_ok, next_ok = evaluate(
        _snap(0, ev_paused=True, grid_power_w=-3000.0, battery_power_w=0.0, battery_soc=80.0),
        cfg,
        confirmed_state,
    )
    assert [(a.target, a.action) for a in plan_ok.actions] == [("ev_pause", "turn_off")]
    assert next_ok.ev_pause_resume_requested_at == T0


def test_auto_solar_never_forces_mode_2() -> None:
    """AUTO_SOLAR keeps allow_start=False and must never command Trydan Mode 2."""
    cfg = _cfg(mode=OperatingMode.AUTO_SOLAR, step_up_hold_seconds=0)
    state = OrchestratorState()

    for offset_s in (0, 10, 40, 80):
        snap = _snap(
            offset_s,
            grid_power_w=-4000.0,
            battery_power_w=0.0,
            battery_soc=95.0,
            ev_mode="FV Exclusivo",
            ev_paused=False,
        )
        plan, state = evaluate(snap, cfg, state)
        assert not any(
            a.target == "ev_mode" and a.value == TRYDAN_MODE_MODULATED
            for a in (*plan.actions, *plan.simulated_actions)
        )

    # If Trydan is in Mode 2, AUTO_SOLAR returns it to Mode 3 and records ev_stopped_at.
    snap_mod = _snap(
        100,
        grid_power_w=-4000.0,
        ev_mode="FV + Minima Potencia",
        ev_paused=False,
    )
    plan_mod, state_mod = evaluate(snap_mod, cfg, state)
    assert any(
        a.target == "ev_mode" and a.value == TRYDAN_MODE_SOLAR_ONLY for a in plan_mod.actions
    )
    assert state_mod.ev_stopped_at == T0 + timedelta(seconds=100)


def test_comfort_priority_does_not_bypass_fv_exclusivo_low_reserve_protection() -> None:
    """Heater comfort priority must not disable low-reserve EV pause protection in Mode 3."""
    for mode in (OperatingMode.AUTO_SOLAR, OperatingMode.AUTO_EV_MODULATED, OperatingMode.FORCE_EV):
        cfg = _cfg(
            mode=mode,
            heater_enabled=True,
            heater_comfort_enabled=True,
            ev_battery_soc_floor=10.0,
            battery_discharge_shed_w=100.0,
        )
        # Important battery discharge (> 100 W) at low reserve triggers pause immediately.
        snap_imp = _snap(
            0,
            grid_power_w=0.0,
            battery_power_w=350.0,
            battery_soc=8.0,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_mode="FV Exclusivo",
            ev_paused=False,
            heater_temp_c=30.0,
            heater_comfort_heat_now=True,
            heater_comfort_target_c=42.0,
        )
        plan_imp, _ = evaluate(snap_imp, cfg, OrchestratorState())
        assert "heater_comfort_priority" in plan_imp.reasons
        assert "ev_low_reserve_battery_discharge" in plan_imp.reasons
        assert any(a.target == "ev_pause" and a.action == "turn_on" for a in plan_imp.actions)

    # Sustained low discharge (<= 100 W) across 2 ticks is not reset by comfort_priority.
    cfg_sust = _cfg(
        mode=OperatingMode.AUTO_SOLAR,
        heater_enabled=True,
        heater_comfort_enabled=True,
        ev_battery_soc_floor=10.0,
        battery_discharge_shed_w=100.0,
        ev_low_reserve_confirm_count=2,
    )
    common = {
        "grid_power_w": 0.0,
        "battery_power_w": 60.0,
        "battery_soc": 10.0,
        "ev_charging": True,
        "ev_power_w": 1332.0,
        "ev_mode": "FV Exclusivo",
        "ev_paused": False,
        "heater_temp_c": 30.0,
        "heater_comfort_heat_now": True,
        "heater_comfort_target_c": 42.0,
    }
    plan1, st1 = evaluate(_snap(0, **common), cfg_sust, OrchestratorState())
    assert st1.ev_step_down_confirm_count == 1
    assert not any(a.target == "ev_pause" for a in plan1.actions)

    plan2, st2 = evaluate(_snap(10, **common), cfg_sust, st1)
    assert any(a.target == "ev_pause" and a.action == "turn_on" for a in plan2.actions)
    assert st2.ev_pause_owned is True
