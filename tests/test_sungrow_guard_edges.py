"""Regression tests for Sungrow emergency/ICP guard edges and EV pause retry limits."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.hass_solar_orchestrator.const import OperatingMode, TelemetrySource
from custom_components.hass_solar_orchestrator.engine import evaluate
from custom_components.hass_solar_orchestrator.models import (
    EnergySnapshot,
    OrchestratorConfig,
    OrchestratorState,
)

T0 = datetime(2026, 12, 16, 14, 0, 0, tzinfo=UTC)


def _snap(offset_s: int = 0, **kwargs: object) -> EnergySnapshot:
    now = T0 + timedelta(seconds=offset_s)
    defaults: dict[str, object] = {
        "now": now,
        "calendar_timezone": UTC,
        "solar_power_w": 0.0,
        "load_power_w": 2769.0,
        "grid_power_w": 3729.0,
        "battery_power_w": -960.0,
        "battery_soc": 0.0,
        "local_sample_time": now,
        "solar_sample_time": now,
        "battery_sample_time": now,
        "battery_soc_sample_time": now,
        "battery_configured": True,
        "telemetry_source": TelemetrySource.MODBUS,
        "ev_connected": True,
        "ev_charging": False,
        "ev_power_w": 0.0,
        "ev_current_a": 0.0,
        "ev_min_amps_a": 6,
        "ev_mode": "FV Exclusivo",
        "ev_sample_time": now,
        "ev_paused": False,
        "ev_pause_switch_configured": True,
        "ev_pause_switch_available": True,
        "heater_on": False,
        "pool_on": False,
    }
    defaults.update(kwargs)
    return EnergySnapshot(**defaults)  # type: ignore[arg-type]


def _cfg(**kwargs: object) -> OrchestratorConfig:
    cfg = OrchestratorConfig(
        mode=OperatingMode.AUTO_EV_MODULATED,
        load_modes={"pool": "active", "heater": "active", "ev": "active"},
        contracted_power_w=4000.0,
        icp_margin_w=500.0,
        boot_grace_seconds=0,
        settling_lock_seconds=0,
        heater_enabled=True,
        pool_enabled=True,
        aux_safe_rearm_seconds=180,
        ev_min_stop_seconds=180,
        ev_pause_confirm_seconds=30,
        step_up_hold_seconds=30,
        settle_seconds=10,
    )
    for k, v in kwargs.items():
        setattr(cfg, k, v)
    return cfg


@pytest.mark.parametrize(
    "state_kwargs,cfg_kwargs",
    [
        ({"heater_quarantined": True}, {}),
        ({"heater_external_override_until": T0 + timedelta(minutes=20)}, {}),
        ({}, {"heater_override": "on", "heater_override_until": T0 + timedelta(minutes=20)}),
    ],
)
def test_emergency_icp_overload_does_not_bypass_heater_quarantine_or_manual(
    state_kwargs: dict[str, object],
    cfg_kwargs: dict[str, object],
) -> None:
    """_shed_solar_aux(icp_overload) must respect heater quarantine/manual while protecting pool."""
    cfg = _cfg(**cfg_kwargs)
    state = OrchestratorState(
        heater_solar_owned=True,
        pool_solar_owned=True,
        **state_kwargs,  # type: ignore[arg-type]
    )
    snap = _snap(
        grid_power_w=3729.0,
        battery_power_w=-960.0,
        sungrow_emergency=True,
        heater_on=True,
        heater_power_w=1054.0,
        pool_on=True,
        pool_power_w=250.0,
    )
    plan, next_state = evaluate(snap, cfg, state)

    assert not any(a.target == "heater" for a in (*plan.actions, *plan.simulated_actions))
    assert "icp_overload_shed_aux" not in plan.reasons

    pool_offs = [a for a in plan.actions if a.target == "pool" and a.action == "turn_off"]
    assert len(pool_offs) == 1
    assert pool_offs[0].reason == "battery_emergency_or_grid_charge"
    assert next_state.pool_solar_owned is False


@pytest.mark.parametrize(
    "state_kwargs,cfg_kwargs",
    [
        ({"pool_quarantined": True}, {}),
        ({"pool_external_override_until": T0 + timedelta(minutes=20)}, {}),
        ({}, {"pool_override": "on", "pool_override_until": T0 + timedelta(minutes=20)}),
    ],
)
def test_emergency_icp_overload_does_not_bypass_pool_quarantine_or_manual(
    state_kwargs: dict[str, object],
    cfg_kwargs: dict[str, object],
) -> None:
    """_shed_solar_aux(icp_overload) must respect pool quarantine/manual while protecting heater."""
    cfg = _cfg(**cfg_kwargs)
    state = OrchestratorState(
        heater_solar_owned=True,
        pool_solar_owned=True,
        **state_kwargs,  # type: ignore[arg-type]
    )
    snap = _snap(
        grid_power_w=3729.0,
        battery_power_w=-960.0,
        sungrow_emergency=True,
        heater_on=True,
        heater_power_w=1054.0,
        pool_on=True,
        pool_power_w=250.0,
    )
    plan, next_state = evaluate(snap, cfg, state)

    assert not any(a.target == "pool" for a in (*plan.actions, *plan.simulated_actions))
    assert "icp_overload_shed_aux" not in plan.reasons

    heater_offs = [a for a in plan.actions if a.target == "heater" and a.action == "turn_off"]
    assert len(heater_offs) == 1
    assert heater_offs[0].reason == "battery_emergency_or_grid_charge"
    assert next_state.heater_solar_owned is False


def test_emergency_icp_overload_no_duplicate_sheds_for_eligible_heater_and_pool() -> None:
    """Eligible heater and pool are shed once in emergency + ICP overload (active and observing)."""
    snap = _snap(
        grid_power_w=3729.0,
        battery_power_w=-960.0,
        sungrow_emergency=True,
        heater_on=True,
        heater_power_w=1054.0,
        pool_on=True,
        pool_power_w=250.0,
    )

    # Active aux loads: one turn_off each, no duplicate icp_overload turn_off.
    cfg_active = _cfg()
    state_active = OrchestratorState(heater_solar_owned=True, pool_solar_owned=True)
    plan_active, next_active = evaluate(snap, cfg_active, state_active)
    assert [(a.target, a.action, a.reason) for a in plan_active.actions] == [
        ("pool", "turn_off", "battery_emergency_or_grid_charge"),
        ("heater", "turn_off", "battery_emergency_or_grid_charge"),
    ]
    assert len(plan_active.simulated_actions) == 2
    assert "icp_overload_shed_aux" not in plan_active.reasons
    assert next_active.pool_solar_owned is False
    assert next_active.heater_solar_owned is False

    # Per-load observing aux loads: simulated_actions must not duplicate turn_off via icp_overload.
    cfg_obs = _cfg(load_modes={"pool": "observing", "heater": "observing", "ev": "active"})
    state_obs = OrchestratorState(heater_solar_owned=True, pool_solar_owned=True)
    plan_obs, _ = evaluate(snap, cfg_obs, state_obs)
    assert plan_obs.actions == ()
    assert [(a.target, a.action, a.reason) for a in plan_obs.simulated_actions] == [
        ("pool", "turn_off", "battery_emergency_or_grid_charge"),
        ("heater", "turn_off", "battery_emergency_or_grid_charge"),
    ]
    assert "icp_overload_shed_aux" not in plan_obs.reasons


def test_non_emergency_icp_overload_respects_quarantine_and_sheds_eligible() -> None:
    """Outside emergency, real ICP overload skips quarantined/manual aux and sheds eligible."""
    cfg = _cfg()
    state = OrchestratorState(
        heater_solar_owned=True,
        heater_quarantined=True,
        pool_solar_owned=True,
        pool_last_changed_at=T0 - timedelta(seconds=20),
    )
    snap = _snap(
        grid_power_w=3729.0,
        battery_power_w=0.0,
        sungrow_emergency=False,
        heater_on=True,
        heater_power_w=1054.0,
        pool_on=True,
        pool_power_w=250.0,
    )
    plan, next_state = evaluate(snap, cfg, state)
    assert not any(a.target == "heater" for a in plan.actions)
    assert [(a.target, a.action, a.reason) for a in plan.actions] == [
        ("pool", "turn_off", "icp_overload")
    ]
    assert "icp_overload_shed_aux" in plan.reasons
    assert next_state.pool_solar_owned is False


@pytest.mark.parametrize(
    ("mode", "ev_mode"),
    [
        (OperatingMode.AUTO_EV_MODULATED, "FV + Minima Potencia"),
        (OperatingMode.AUTO_SOLAR, "FV Exclusivo"),
        (OperatingMode.FORCE_EV, "FV + Minima Potencia"),
    ],
)
def test_ev_pause_retry_throttled_keeps_alerts_and_overload_alert_not_suppressed(
    mode: OperatingMode,
    ev_mode: str,
) -> None:
    """When EV pause switch stays OFF in emergency, retries wait confirm interval & keep alerts."""
    cfg = _cfg(
        mode=mode,
        ev_pause_confirm_seconds=30,
        ev_mode_latency_seconds=60,
        contracted_power_w=4000.0,
        icp_margin_w=500.0,
    )
    state = OrchestratorState()

    def _ev_snap(offset_s: int, *, paused: bool = False, ev_w: float = 1332.0) -> EnergySnapshot:
        return _snap(
            offset_s,
            grid_power_w=3729.0 if ev_w > 0 else 2397.0,
            battery_power_w=-960.0,
            battery_soc=0.0,
            sungrow_emergency=True,
            ev_connected=True,
            ev_charging=ev_w > 0,
            ev_power_w=ev_w,
            ev_current_a=6.0 if ev_w > 0 else 0.0,
            ev_min_amps_a=6,
            ev_mode=ev_mode,
            ev_paused=paused,
        )

    pause_ticks: list[int] = []
    for offset_s in range(0, 90, 10):
        plan, state = evaluate(_ev_snap(offset_s), cfg, state)
        if any(a.target == "ev_pause" and a.action == "turn_on" for a in plan.actions):
            pause_ticks.append(offset_s)

        # Unconfirmed EV pause power (1332 W) must NEVER suppress ICP insufficient-shedding alert.
        assert "battery_grid_charge_shed_insufficient" in plan.reasons
        assert any(
            a.alert_id == "battery_grid_charge_shed_insufficient" for a in plan.alerts
        )

        if 0 < offset_s < 30:
            assert "ev_pause_confirming" in plan.reasons
            assert not any(a.alert_id == "ev_pause_not_stopped" for a in plan.alerts)
        elif offset_s == 0:
            assert "ev_paused_battery_emergency" in plan.reasons
            assert not any(a.alert_id == "ev_pause_not_stopped" for a in plan.alerts)
        else:
            # Alerts stay active continuously after confirm timeout, including between retries.
            assert "ev_pause_failed_to_stop" in plan.reasons
            assert plan.ev_wait_reason == "ev_pause_failed_to_stop"
            assert any(
                a.alert_id == "ev_pause_not_stopped" and a.severity == "critical"
                for a in plan.alerts
            )

    assert pause_ticks == [0, 30, 60]

    # Once switch turns ON and EV stops charging, pause confirms and alerts clear.
    plan_ok, state = evaluate(_ev_snap(90, paused=True, ev_w=0.0), cfg, state)
    assert state.ev_pause_confirmed is True
    assert state.ev_pause_requested_at is None
    assert "ev_pause_failed_to_stop" not in plan_ok.reasons
    assert not any(a.alert_id == "ev_pause_not_stopped" for a in plan_ok.alerts)
    assert not any(a.alert_id == "battery_grid_charge_shed_insufficient" for a in plan_ok.alerts)


def test_ev_pause_retry_not_delayed_by_short_ev_mode_latency() -> None:
    """Mode-3 safety resends during unconfirmed pause must not push back the 30s pause retry."""
    cfg = _cfg(
        mode=OperatingMode.AUTO_EV_MODULATED,
        ev_pause_confirm_seconds=30,
        ev_mode_latency_seconds=10,
    )
    state = OrchestratorState()
    pause_ticks: list[int] = []
    for offset_s in (0, 10, 20, 30, 40, 50, 60):
        snap = _snap(
            offset_s,
            grid_power_w=3729.0,
            battery_power_w=-960.0,
            battery_soc=0.0,
            sungrow_emergency=True,
            ev_connected=True,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_current_a=6.0,
            ev_min_amps_a=6,
            ev_mode="FV + Minima Potencia",
            ev_paused=False,
        )
        plan, state = evaluate(snap, cfg, state)
        if any(a.target == "ev_pause" and a.action == "turn_on" for a in plan.actions):
            pause_ticks.append(offset_s)

    assert pause_ticks == [0, 30, 60]
