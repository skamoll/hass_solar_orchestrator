"""Tests for unified energy control phases 1 to 4 (docs/control-unificado.md)."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from custom_components.hass_solar_orchestrator.const import (
    BATTERY_SOC_SCALE_BATTERY,
    BATTERY_SOC_SCALE_CONFIGURED,
    BATTERY_SOC_SCALE_USABLE,
    CONF_BATTERY_POWER_ENTITY,
    CONF_BATTERY_SOC_ENTITY,
    CONF_EV_CHARGING_ENTITY,
    CONF_EV_CONNECTED_ENTITY,
    CONF_EV_MIN_CURRENT_ENTITY,
    CONF_EV_MODE_ENTITY,
    CONF_EV_MODE_SERVICE,
    CONF_EV_POWER_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_SOLAR_POWER_ENTITY,
    OperatingMode,
    TelemetrySource,
)
from custom_components.hass_solar_orchestrator.engine import (
    TRYDAN_MODE_MODULATED,
    TRYDAN_MODE_SOLAR_ONLY,
    compute_usable_surplus_w,
    evaluate,
    is_forbidden_entity,
)
from custom_components.hass_solar_orchestrator.heater_planner import (
    HeaterModel,
    build_heater_plan,
    parse_comfort_times,
)
from custom_components.hass_solar_orchestrator.models import (
    EnergySnapshot,
    OrchestratorConfig,
    OrchestratorState,
)

T0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)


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
        "battery_soc_source": "modbus",
        "battery_soc_entity": "sensor.sungrow_modbus_battery_soc",
        "battery_configured": True,
        "telemetry_source": TelemetrySource.MODBUS,
    }
    defaults.update(kwargs)
    return EnergySnapshot(**defaults)  # type: ignore[arg-type]


def _mod_cfg(**kwargs: object) -> OrchestratorConfig:
    cfg = OrchestratorConfig(
        mode=OperatingMode.AUTO_EV_MODULATED,
        load_modes={"pool": "active", "heater": "active", "ev": "active"},
        heater_enabled=False,
        pool_enabled=False,
        boot_grace_seconds=0,
        settling_lock_seconds=0,
    )
    for k, v in kwargs.items():
        setattr(cfg, k, v)
    return cfg


def test_phase1_incident_replay_no_cycling_on_battery_recovery_without_sustained_surplus() -> None:
    """Phase 1: SOC 8%->0% during charge (max 679 W import) drops to 6 A -> Mode 3.

    When SOC recovers 0%->5% without sustained net surplus, the EV does not restart.
    """
    cfg = _mod_cfg(
        settle_seconds=10,
        step_up_hold_seconds=30,
        ev_min_run_seconds=180,
        ev_min_stop_seconds=180,
        ev_battery_soc_floor=10.0,
        house_soc_floor=20.0,
    )
    state = OrchestratorState(ev_started_at=T0 - timedelta(minutes=10))
    amps = 8
    in_mod = True
    max_import_w = 0.0
    restarted_after_stop = False

    # Part A: SOC drops 8% -> 0% during charge (max import 679 W), drops to 6 A then Mode 3.
    incident_series = [
        # (offset_s, soc, grid_w, bat_w)
        (0, 8.0, 200.0, 150.0),
        (10, 7.0, 480.0, 200.0),
        (20, 6.0, 679.0, 300.0),
        (30, 5.0, 620.0, 450.0),
        (40, 4.0, 590.0, 400.0),
        (50, 3.0, 679.0, 350.0),
        (60, 2.0, 550.0, 300.0),
        (70, 1.0, 500.0, 250.0),
        (80, 0.0, 450.0, 200.0),
    ]
    saw_6a = False
    for offset_s, soc, grid_w, bat_w in incident_series:
        max_import_w = max(max_import_w, grid_w)
        ev_w = amps * 222.0 if in_mod else 0.0
        snap = _snap(
            offset_s,
            solar_power_w=max(0.0, 400.0 + ev_w - grid_w - bat_w),
            load_power_w=400.0 + ev_w,
            grid_power_w=grid_w,
            battery_power_w=bat_w,
            battery_soc=soc,
            ev_connected=True,
            ev_charging=in_mod,
            ev_power_w=ev_w,
            ev_current_a=float(amps) if in_mod else 0.0,
            ev_min_amps_a=amps,
            ev_mode="FV + Minima Potencia" if in_mod else "FV Exclusivo",
            ev_sample_time=T0 + timedelta(seconds=offset_s),
        )
        plan, state = evaluate(snap, cfg, state)
        for act in plan.actions:
            if act.target == "ev_min_amps" and act.value is not None:
                amps = int(act.value)
                if amps == 6:
                    saw_6a = True
            elif act.target == "ev_mode" and act.value == TRYDAN_MODE_SOLAR_ONLY:
                in_mod = False

    assert max_import_w == 679.0
    assert saw_6a is True
    assert amps == 6
    assert in_mod is False

    # Part B: 0% -> 5% battery recovery over 10 minutes (including a brief 10 s export spike)
    # without sustained net surplus -> must NEVER restart the EV cycle.
    recovery_points = [
        (120 + i * 10, min(5.0, i * 0.1), -1750.0 if i == 25 else 0.0, -1100.0) for i in range(60)
    ]
    for offset_s, soc, grid_w, bat_w in recovery_points:
        snap = _snap(
            offset_s,
            solar_power_w=1500.0 if grid_w == 0.0 else 3250.0,
            load_power_w=400.0,
            grid_power_w=grid_w,
            battery_power_w=bat_w,
            battery_soc=soc,
            ev_connected=True,
            ev_charging=False,
            ev_power_w=0.0,
            ev_current_a=0.0,
            ev_min_amps_a=6,
            ev_mode="FV Exclusivo",
            ev_sample_time=T0 + timedelta(seconds=offset_s),
        )
        plan, state = evaluate(snap, cfg, state)
        if any(a.target == "ev_mode" and a.value == TRYDAN_MODE_MODULATED for a in plan.actions):
            restarted_after_stop = True

    assert restarted_after_stop is False
    assert plan.ev_wait_reason in ("low_reserve_no_net_solar", "insufficient_surplus")


def test_phase2_separated_battery_floors_and_no_implicit_soc_conversion() -> None:
    """Phase 2: 10% EV reserve is separate from battery charge reclaim floor and scale-direct."""
    for scale in (
        BATTERY_SOC_SCALE_CONFIGURED,
        BATTERY_SOC_SCALE_USABLE,
        BATTERY_SOC_SCALE_BATTERY,
    ):
        # Even if house_soc_floor is lowered to 5%, EV must not divert battery charging < 10%.
        cfg = _mod_cfg(
            house_soc_floor=5.0,
            ev_battery_soc_floor=10.0,
            battery_soc_scale=scale,
            ev_grid_assist_enabled=True,
        )
        snap_below = _snap(
            grid_power_w=-100.0,
            battery_power_w=-1800.0,
            battery_soc=8.0,
            ev_connected=True,
            ev_mode="FV Exclusivo",
            ev_sample_time=T0,
        )
        plan_below, _ = evaluate(snap_below, cfg, OrchestratorState())
        assert plan_below.battery_soc_scale == scale
        assert plan_below.battery_low_reserve is True
        assert plan_below.ev_battery_soc_floor == 10.0
        assert plan_below.house_soc_floor == 5.0
        # EV budget must NOT include the 1800 W charging the battery while SOC (8%) < 10%.
        assert plan_below.ev_budget_w == 100.0

        # At 15% (>= 10% EV reserve, < 20% house reclaim floor): no battery diversion, assist ok.
        cfg_std = _mod_cfg(
            house_soc_floor=20.0,
            ev_battery_soc_floor=10.0,
            battery_soc_scale=scale,
            ev_grid_assist_enabled=True,
        )
        # 15:00 UTC on 2026-12-10 (Thursday) is P2 in manual_20td (P1 guard stays enabled).
        p2_offset_s = 3 * 3600
        t_p2 = T0 + timedelta(seconds=p2_offset_s)
        snap_mid = _snap(
            p2_offset_s,
            grid_power_w=200.0,
            battery_power_w=-1500.0,
            battery_soc=15.0,
            ev_connected=True,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_current_a=6.0,
            ev_min_amps_a=6,
            ev_mode="FV + Minima Potencia",
            ev_sample_time=t_p2,
        )
        plan_mid, _ = evaluate(
            snap_mid,
            cfg_std,
            OrchestratorState(ev_started_at=t_p2 - timedelta(minutes=5)),
        )
        assert plan_mid.battery_low_reserve is False
        assert plan_mid.ev_grid_assist_status == "active"

        # At 25% (>= 20% house reclaim floor): battery charge power IS reclaimed into common budget.
        snap_high = _snap(
            grid_power_w=0.0,
            battery_power_w=-1800.0,
            battery_soc=25.0,
            ev_connected=True,
            ev_mode="FV Exclusivo",
            ev_sample_time=T0,
        )
        plan_high, _ = evaluate(snap_high, cfg_std, OrchestratorState())
        assert plan_high.usable_surplus_w == 1800.0
        assert plan_high.ev_budget_w == 1800.0


def test_phase2_unreliable_battery_readings_block_dependent_increases() -> None:
    """Phase 2: Missing/stale battery readings never coerce to 0 or allow dependent starts."""
    cfg = _mod_cfg(house_soc_floor=0.0, step_up_hold_seconds=0)

    # Missing battery_soc with house_soc_floor=0 must NEVER reclaim battery charging power.
    snap_none_soc = _snap(
        grid_power_w=0.0,
        battery_power_w=-2500.0,
        battery_soc=None,
        battery_soc_sample_time=None,
        ev_connected=True,
        ev_mode="FV Exclusivo",
        ev_sample_time=T0,
    )
    assert compute_usable_surplus_w(snap_none_soc, cfg) == 0.0
    plan_none, _ = evaluate(snap_none_soc, cfg, OrchestratorState())
    assert plan_none.actions == ()
    assert plan_none.ev_wait_reason == "battery_telemetry_unreliable"

    # Stale battery sample even with strong grid export blocks configured-battery EV start.
    snap_stale_bat = _snap(
        offset_s=60,
        local_sample_time=T0 + timedelta(seconds=60),
        solar_sample_time=T0 + timedelta(seconds=60),
        grid_power_w=-2500.0,
        battery_power_w=0.0,
        battery_soc=60.0,
        battery_sample_time=T0,
        battery_soc_sample_time=T0,
        ev_connected=True,
        ev_mode="FV Exclusivo",
        ev_sample_time=T0 + timedelta(seconds=60),
    )
    _, st0 = evaluate(snap_stale_bat, cfg, OrchestratorState())
    plan_stale, _ = evaluate(snap_stale_bat, cfg, st0)
    assert plan_stale.actions == ()
    assert plan_stale.ev_wait_reason == "battery_telemetry_unreliable"


def test_phase2_low_reserve_allows_sustained_net_solar_without_battery_discharge() -> None:
    """Phase 2: Below 10% reserve, sustained net solar export starts EV if battery doesn't drain."""
    cfg = _mod_cfg(ev_battery_soc_floor=10.0, house_soc_floor=20.0, step_up_hold_seconds=30)
    state = OrchestratorState()

    # Low reserve (5%), net export -2000 W sustained for 30 s, battery idle (0 W).
    for t in (0, 10, 20, 30):
        snap = _snap(
            t,
            grid_power_w=-2000.0,
            battery_power_w=0.0,
            battery_soc=5.0,
            ev_connected=True,
            ev_mode="FV Exclusivo",
            ev_sample_time=T0 + timedelta(seconds=t),
        )
        plan, state = evaluate(snap, cfg, state)

    assert any(a.target == "ev_mode" and a.value == TRYDAN_MODE_MODULATED for a in plan.actions)

    # If battery starts discharging (+400 W) while reserve is low (5%), EV must step down.
    snap_drain = _snap(
        50,
        grid_power_w=0.0,
        battery_power_w=400.0,
        battery_soc=5.0,
        ev_connected=True,
        ev_charging=True,
        ev_power_w=1776.0,
        ev_current_a=8.0,
        ev_min_amps_a=8,
        ev_mode="FV + Minima Potencia",
        ev_sample_time=T0 + timedelta(seconds=50),
    )
    plan_drain, _ = evaluate(snap_drain, cfg, state)
    assert any(a.target == "ev_min_amps" and a.value == 6 for a in plan_drain.actions)


def test_phase2_exact_floor_equality_immediate_drop_sustained_low_and_no_reclaim() -> None:
    """Exact floor (10% == 10%) protects, drops at once or on sustained low drain, no reclaim."""
    # 1) Exact 10% SoC with 900 W battery discharge at 6 A and min_run just started:
    #    must drop immediately to FV Exclusivo (Mode 3) without waiting 180 s.
    for assist_enabled, expected_assist_status in (
        (True, "blocked:low_reserve"),
        (False, "disabled"),
    ):
        cfg = _mod_cfg(
            ev_battery_soc_floor=10.0,
            house_soc_floor=20.0,
            ev_min_run_seconds=180,
            settle_seconds=10,
            ev_grid_assist_enabled=assist_enabled,
        )
        state = OrchestratorState(
            ev_started_at=T0 - timedelta(seconds=10),
            last_ev_command_at=T0 - timedelta(seconds=2),
        )
        snap = _snap(
            grid_power_w=0.0,
            battery_power_w=900.0,
            battery_soc=10.0,
            ev_connected=True,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_current_a=6.0,
            ev_min_amps_a=6,
            ev_mode="FV + Minima Potencia",
            ev_sample_time=T0,
        )
        plan, next_state = evaluate(snap, cfg, state)
        assert plan.battery_low_reserve is True
        assert any(
            a.target == "ev_mode" and a.value == TRYDAN_MODE_SOLAR_ONLY for a in plan.actions
        )
        assert "ev_hold_min_run_6a" not in plan.reasons
        assert plan.ev_wait_reason == "low_reserve_battery_discharging"
        assert plan.wait_reasons["ev"] == "low_reserve_battery_discharging"
        assert "10% <= 10%" in plan.why_by_device["ev"]
        assert plan.ev_grid_assist_status == expected_assist_status
        assert next_state.ev_stopped_at == T0

    # 2) Sustained low discharge (<= battery_discharge_shed_w) at exact 10% also drops
    #    without waiting 180 s, whereas a single transient tick resets when discharge stops.
    cfg_low = _mod_cfg(
        ev_battery_soc_floor=10.0,
        house_soc_floor=20.0,
        ev_min_run_seconds=180,
        settle_seconds=10,
        battery_discharge_shed_w=100.0,
        ev_grid_assist_enabled=True,
    )
    st_low = OrchestratorState(
        ev_started_at=T0 - timedelta(seconds=10),
        last_ev_command_at=T0 - timedelta(seconds=10),
    )
    snap_low_1 = _snap(
        0,
        grid_power_w=0.0,
        battery_power_w=60.0,
        battery_soc=10.0,
        ev_connected=True,
        ev_charging=True,
        ev_power_w=1332.0,
        ev_current_a=6.0,
        ev_min_amps_a=6,
        ev_mode="FV + Minima Potencia",
        ev_sample_time=T0,
    )
    plan_low_1, st_low = evaluate(snap_low_1, cfg_low, st_low)
    assert not any(
        a.target == "ev_mode" and a.value == TRYDAN_MODE_SOLAR_ONLY for a in plan_low_1.actions
    )
    assert st_low.ev_step_down_confirm_count == 1

    # Transient tick resets when discharge stops
    snap_recover = _snap(
        10,
        grid_power_w=-100.0,
        battery_power_w=0.0,
        battery_soc=10.0,
        ev_connected=True,
        ev_charging=True,
        ev_power_w=1332.0,
        ev_current_a=6.0,
        ev_min_amps_a=6,
        ev_mode="FV + Minima Potencia",
        ev_sample_time=T0 + timedelta(seconds=10),
    )
    _, st_recovered = evaluate(snap_recover, cfg_low, st_low)
    assert st_recovered.ev_step_down_confirm_count == 0

    # Sustained low discharge across 2 ticks drops to Mode 3 without waiting 180 s
    snap_low_2 = _snap(
        10,
        grid_power_w=0.0,
        battery_power_w=60.0,
        battery_soc=10.0,
        ev_connected=True,
        ev_charging=True,
        ev_power_w=1332.0,
        ev_current_a=6.0,
        ev_min_amps_a=6,
        ev_mode="FV + Minima Potencia",
        ev_sample_time=T0 + timedelta(seconds=10),
    )
    plan_low_2, st_low_2 = evaluate(snap_low_2, cfg_low, st_low)
    assert plan_low_2.battery_low_reserve is True
    assert any(
        a.target == "ev_mode" and a.value == TRYDAN_MODE_SOLAR_ONLY for a in plan_low_2.actions
    )
    assert "ev_hold_min_run_6a" not in plan_low_2.reasons
    assert plan_low_2.ev_wait_reason == "low_reserve_battery_discharging"
    assert st_low_2.ev_step_down_confirm_count == 0

    # 3) At exact 10% limit, EV must NOT reclaim battery charge even if house_soc_floor <= 10.
    cfg_limit = _mod_cfg(
        house_soc_floor=5.0,
        ev_battery_soc_floor=10.0,
        ev_grid_assist_enabled=True,
    )
    snap_limit = _snap(
        grid_power_w=-100.0,
        battery_power_w=-1800.0,
        battery_soc=10.0,
        ev_connected=True,
        ev_mode="FV Exclusivo",
        ev_sample_time=T0,
    )
    plan_limit, _ = evaluate(snap_limit, cfg_limit, OrchestratorState())
    assert plan_limit.battery_low_reserve is True
    assert plan_limit.ev_budget_w == 100.0
    assert plan_limit.ev_wait_reason == "low_reserve_no_net_solar"
    assert "10% <= 10%" in plan_limit.why_by_device["ev"]


def test_phase2_zero_inverter_or_bms_writes_across_modes() -> None:
    """Phase 2: Verify orchestrator never emits write actions to inverter, BMS, or battery."""
    allowed_targets = {"ev_mode", "ev_min_amps", "heater", "pool"}
    for mode in OperatingMode:
        cfg = OrchestratorConfig(
            mode=mode,
            load_modes={"pool": "active", "heater": "active", "ev": "active"},
            heater_comfort_enabled=True,
            heater_hold_seconds=0,
            pool_hold_seconds=0,
            step_up_hold_seconds=0,
            boot_grace_seconds=0,
        )
        snap = _snap(
            grid_power_w=-3500.0,
            battery_power_w=-1000.0,
            battery_soc=50.0,
            ev_connected=True,
            ev_mode="FV Exclusivo",
            ev_soc=40.0,
            ev_sample_time=T0,
            heater_temp_c=30.0,
            heater_comfort_heat_now=True,
            heater_comfort_target_c=42.0,
        )
        plan, _ = evaluate(snap, cfg, OrchestratorState())
        for act in (*plan.actions, *plan.simulated_actions):
            assert act.target in allowed_targets
            assert is_forbidden_entity(act.target) is False


def test_phase3_4kw_grid_limit_and_single_accounting() -> None:
    """Phase 3: Enforce 4 kW total grid limit and count house/heater/pool/EV once."""
    # 4000 W contracted, 500 W ICP margin => 3500 W effective limit.
    cfg_force = _mod_cfg(
        mode=OperatingMode.FORCE_EV,
        contracted_power_w=4000.0,
        icp_margin_w=500.0,
    )
    # House draws 1500 W -> 2000 W left minus 150 W margin = 1850 W -> 8 A cap.
    snap_force = _snap(
        grid_power_w=1500.0,
        ev_connected=True,
        ev_mode="FV Exclusivo",
        ev_min_amps_a=6,
        ev_soc=40.0,
        ev_sample_time=T0,
    )
    plan_force, _ = evaluate(snap_force, cfg_force, OrchestratorState())
    assert [a.value for a in plan_force.actions if a.target == "ev_min_amps"] == [8]

    # Single accounting: Trydan already drawing 2000 W (9 A) while floor is 6 A;
    # stepping floor to 8 A (1776 W) adds 0 W of new ICP draw, so it fits under 4 kW limit.
    cfg_mod = _mod_cfg(
        contracted_power_w=4000.0,
        icp_margin_w=500.0,
        step_up_hold_seconds=0,
        settling_lock_seconds=15,
    )
    snap_single = _snap(
        grid_power_w=-100.0,  # EV draws 2000 W (house=1000, PV=3100)
        load_power_w=3000.0,
        ev_connected=True,
        ev_charging=True,
        ev_power_w=2000.0,
        ev_current_a=9.0,
        ev_min_amps_a=6,
        ev_mode="FV + Minima Potencia",
        ev_sample_time=T0,
    )
    state = OrchestratorState(ev_step_up_since=T0 - timedelta(seconds=10))
    plan_single, next_state = evaluate(snap_single, cfg_mod, state)
    assert [a.value for a in plan_single.actions if a.target == "ev_min_amps"] == [8]
    assert next_state.virtual_reserved_w == 0.0


def test_phase3_safety_reduction_prevails_over_min_times_and_comfort_heater() -> None:
    """Phase 3: Safety ICP overload cuts immediately despite settle/min_run & cuts comfort."""
    cfg = _mod_cfg(
        contracted_power_w=4000.0,
        icp_margin_w=500.0,
        settle_seconds=10,
        ev_min_run_seconds=180,
    )
    state = OrchestratorState(
        ev_started_at=T0 - timedelta(seconds=15),  # < 180s min run
        last_ev_command_at=T0 - timedelta(seconds=2),  # < 10s settle
    )
    snap = _snap(
        grid_power_w=3650.0,  # > 3500 W effective 4 kW limit
        ev_connected=True,
        ev_charging=True,
        ev_power_w=1332.0,
        ev_current_a=6.0,
        ev_min_amps_a=6,
        ev_mode="FV + Minima Potencia",
        ev_sample_time=T0,
    )
    plan, _ = evaluate(snap, cfg, state)
    assert any(a.target == "ev_mode" and a.value == TRYDAN_MODE_SOLAR_ONLY for a in plan.actions)

    # Comfort heater (even when heater_solar_owned=False) is cut immediately on ICP overload.
    cfg_h = _mod_cfg(
        mode=OperatingMode.AUTO_SOLAR,
        heater_enabled=True,
        heater_comfort_enabled=True,
        contracted_power_w=4000.0,
        icp_margin_w=500.0,
    )
    state_h = OrchestratorState(
        heater_solar_owned=False,
        heater_comfort_owned=True,
        heater_last_changed_at=T0 - timedelta(seconds=20),
    )
    snap_h = _snap(
        grid_power_w=3700.0,
        heater_on=True,
        heater_temp_c=35.0,
        heater_comfort_heat_now=True,
        heater_comfort_target_c=42.0,
    )
    plan_h, next_h = evaluate(snap_h, cfg_h, state_h)
    assert any(
        a.target == "heater" and a.action == "turn_off" and a.reason == "icp_overload"
        for a in plan_h.actions
    )
    assert next_h.heater_comfort_owned is False


def test_phase3_byd_target_disconnect_and_telemetry_loss() -> None:
    """Phase 3: BYD target SoC, disconnect, and EV telemetry loss fall back safely."""
    cfg = _mod_cfg(ev_target_soc=85.0, ev_stale_hold_seconds=60)
    mod_common = {
        "grid_power_w": -2000.0,
        "ev_charging": True,
        "ev_power_w": 1776.0,
        "ev_current_a": 8.0,
        "ev_min_amps_a": 8,
        "ev_mode": "FV + Minima Potencia",
        "ev_sample_time": T0,
    }

    # BYD target reached -> Mode 3 + min amps
    plan_full, _ = evaluate(
        _snap(ev_connected=True, ev_soc=85.0, **mod_common), cfg, OrchestratorState()
    )
    assert any(
        a.target == "ev_mode" and a.value == TRYDAN_MODE_SOLAR_ONLY for a in plan_full.actions
    )
    assert plan_full.ev_wait_reason == "target_soc_reached"

    # Disconnected -> Mode 3 + min amps, resets EWMA & session Wh
    st_active = OrchestratorState(ev_surplus_ewma_w=1500.0, ev_grid_assist_session_wh=40.0)
    plan_disc, next_disc = evaluate(
        _snap(ev_connected=False, ev_soc=50.0, **mod_common), cfg, st_active
    )
    assert any(
        a.target == "ev_mode" and a.value == TRYDAN_MODE_SOLAR_ONLY for a in plan_disc.actions
    )
    assert next_disc.ev_surplus_ewma_w is None
    assert next_disc.ev_grid_assist_session_wh == 0.0
    assert plan_disc.ev_wait_reason == "not_connected"

    # Invalid EV telemetry -> blocks step-up and drops to min amps after hold window
    st_stale = OrchestratorState(ev_stale_since=T0 - timedelta(seconds=70))
    plan_stale, _ = evaluate(
        _snap(
            ev_connected=True,
            ev_soc=50.0,
            ev_sensor_invalid=True,
            **mod_common,
        ),
        cfg,
        st_stale,
    )
    assert [(a.target, a.value) for a in plan_stale.actions] == [("ev_min_amps", 6)]
    assert plan_stale.ev_wait_reason == "ev_telemetry_stale"


def test_phase4_shadow_comparison_and_heater_planner_4kw_limit() -> None:
    """Phase 4: Shadow compares without orders; planners respect 4 kW limit together."""
    cfg = _mod_cfg(
        mode=OperatingMode.AUTO_EV_MODULATED,
        load_modes={"pool": "observing", "heater": "observing", "ev": "observing"},
        step_up_hold_seconds=0,
    )
    snap = _snap(
        grid_power_w=-2000.0,
        ev_connected=True,
        ev_mode="FV Exclusivo",
        ev_min_amps_a=6,
        ev_sample_time=T0,
    )
    _, st0 = evaluate(snap, cfg, OrchestratorState())
    plan, _ = evaluate(snap, cfg, st0)
    assert plan.actions == ()
    assert plan.shadow_comparison["shadow_active"] is True
    assert plan.shadow_comparison["diverges"] is True
    assert plan.shadow_comparison["proposed"]["ev_mode"] == TRYDAN_MODE_MODULATED

    # Heater planner must not schedule grid heating on top of EV grid charging over 3500 W.
    tz = ZoneInfo("Europe/Madrid")
    now_local = datetime(2026, 12, 10, 22, 0, tzinfo=tz)
    h_p3 = datetime(2026, 12, 11, 3, 0, tzinfo=tz)
    prices = {now_local.replace(minute=0) + timedelta(hours=i): 0.25 for i in range(12)}
    prices[h_p3] = 0.05  # cheapest hour, but EV grid plan already takes 2500 W
    ev_grid = {h_p3: 2500.0}
    h_plan = build_heater_plan(
        now_local,
        enabled=True,
        temp_c=25.0,
        model=HeaterModel(),  # 1070 W
        comfort_times=parse_comfort_times("07:00"),
        comfort_temp_c=40.0,
        solar_target_c=48.0,
        surplus_w_by_hour={},
        price_by_hour=prices,
        demand_l_by_hour={},
        base_load_w_by_hour={h: 400.0 for h in range(24)},
        import_limit_w=3500.0,  # 4 kW contracted - 500 W margin
        ev_grid_w_by_hour=ev_grid,
    )
    # 400 + 2500 + 1070 = 3970 > 3500 => hour 03:00 must NOT be picked for heater grid backup.
    assert not any(s.grid and s.start.hour == 3 for s in h_plan.steps)


@pytest.mark.skipif(
    importlib.util.find_spec("homeassistant") is None,
    reason="homeassistant package not installed",
)
async def test_phase4_coordinator_exposure_rival_service_rejection_and_compat(monkeypatch) -> None:
    """Phase 4: Coordinator exposes reserve/source/wait, rejects rival service, keeps compat."""
    from homeassistant.components.automation import DATA_COMPONENT
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.hass_solar_orchestrator import coordinator as integration

    monkeypatch.setattr(integration.dt_util, "utcnow", lambda: T0)
    monkeypatch.setattr(integration, "Store", MagicMock())
    monkeypatch.setattr(
        integration.DataUpdateCoordinator,
        "__init__",
        lambda self, hass, *args, **kwargs: setattr(self, "hass", hass),
    )

    hass = MagicMock()
    states: dict[str, object] = {}
    hass.states.get.side_effect = states.get
    hass.states.async_all.return_value = []
    hass.services.async_call = AsyncMock()
    entry = SimpleNamespace(
        entry_id="unified_test",
        data={
            CONF_SOLAR_POWER_ENTITY: "sensor.solar",
            CONF_GRID_POWER_ENTITY: "sensor.grid",
            CONF_BATTERY_POWER_ENTITY: "sensor.bat_pwr",
            CONF_BATTERY_SOC_ENTITY: "sensor.sungrow_modbus_battery_soc",
            CONF_EV_CONNECTED_ENTITY: "binary_sensor.ev_conn",
            CONF_EV_CHARGING_ENTITY: "binary_sensor.ev_chg",
            CONF_EV_POWER_ENTITY: "sensor.ev_pwr",
            CONF_EV_MIN_CURRENT_ENTITY: "number.ev_min_a",
            CONF_EV_MODE_ENTITY: "sensor.ev_mode",
            CONF_EV_MODE_SERVICE: "rest_command.trydan_modo_fv",
        },
        options={},
    )
    coord = integration.SolarOrchestratorCoordinator(hass, entry)
    coord._store = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    coord.config.boot_grace_seconds = 0
    coord.config.mode = OperatingMode.AUTO_EV_MODULATED

    # Legacy state without new fields loads cleanly with 10% and "configured" defaults.
    coord._store.async_load.return_value = {"mode": "auto_ev_modulated", "house_soc_floor": 20}
    await coord.async_load_state()
    assert coord.config.ev_battery_soc_floor == 10.0
    assert coord.config.battery_soc_scale == BATTERY_SOC_SCALE_CONFIGURED

    def report(eid: str, val: str, unit: str = "W", age: int = 0) -> None:
        states[eid] = SimpleNamespace(
            state=val,
            attributes={"unit_of_measurement": unit},
            last_reported=T0 - timedelta(seconds=age),
        )

    report("sensor.solar", "2000")
    report("sensor.grid", "-200")
    report("sensor.bat_pwr", "-1000")
    report("sensor.sungrow_modbus_battery_soc", "5", "%")
    report("binary_sensor.ev_conn", "on", "")
    report("binary_sensor.ev_chg", "off", "")
    report("sensor.ev_pwr", "0")
    report("number.ev_min_a", "6", "A")
    report("sensor.ev_mode", "FV Exclusivo", "")

    plan = await coord._async_update_data()
    coord.data = plan
    assert plan.battery_soc_source == "modbus"
    assert plan.battery_soc_entity == "sensor.sungrow_modbus_battery_soc"
    assert plan.battery_soc_used == 5.0
    assert plan.ev_battery_soc_floor == 10.0
    assert plan.battery_low_reserve is True
    assert plan.ev_wait_reason == "low_reserve_no_net_solar"
    panel = coord.get_panel_snapshot()
    assert panel["plan"]["ev_wait_reason"] == "low_reserve_no_net_solar"
    assert panel["plan"]["battery_soc_source"] == "modbus"
    assert panel["config"]["ev_battery_soc_floor"] == 10.0

    # Unreliable battery SOC marks battery_sensor_invalid and blocks increases.
    report("sensor.sungrow_modbus_battery_soc", "unavailable", "%")
    report("sensor.grid", "-2500")
    plan_bad = await coord._async_update_data()
    assert plan_bad.ev_wait_reason == "battery_telemetry_unreliable"
    assert plan_bad.simulated_actions == ()

    # Rival automation calling rest_command.trydan_modo_fv must be rejected.
    rival = SimpleNamespace(
        entity_id="automation.rival_trydan",
        referenced_entities=set(),
        raw_config={"actions": [{"action": "rest_command.trydan_modo_fv", "data": {"modo": 3}}]},
    )
    hass.data = {DATA_COMPONENT: SimpleNamespace(entities=[rival])}
    states["automation.rival_trydan"] = SimpleNamespace(
        state="on", attributes={"friendly_name": "Rival Trydan"}
    )
    conflicts = coord.detect_conflicts("ev")
    assert [c["entity_id"] for c in conflicts] == ["automation.rival_trydan"]
    with pytest.raises(ServiceValidationError):
        await coord.async_set_load_mode("ev", "active")
