"""Regression tests for configurable EV session pause switch and low-reserve stop/resume."""

from __future__ import annotations

import importlib.util
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.hass_solar_orchestrator.const import (
    CONF_BATTERY_POWER_ENTITY,
    CONF_BATTERY_SOC_ENTITY,
    CONF_EV_CHARGING_ENTITY,
    CONF_EV_CONNECTED_ENTITY,
    CONF_EV_MIN_CURRENT_ENTITY,
    CONF_EV_MODE_ENTITY,
    CONF_EV_MODE_SERVICE,
    CONF_EV_PAUSE_SWITCH_ENTITY,
    CONF_EV_POWER_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_LOAD_POWER_ENTITY,
    CONF_SOLAR_POWER_ENTITY,
    OperatingMode,
    TelemetrySource,
)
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

T0 = datetime(2026, 12, 16, 11, 0, 0, tzinfo=UTC)


def _snap(offset_s: int = 0, **kwargs: object) -> EnergySnapshot:
    now = T0 + timedelta(seconds=offset_s)
    defaults: dict[str, object] = {
        "now": now,
        "calendar_timezone": UTC,
        "solar_power_w": 1200.0,
        "load_power_w": 1712.0,
        "grid_power_w": 0.0,
        "battery_power_w": 0.0,
        "battery_soc": 0.0,
        "local_sample_time": now,
        "solar_sample_time": now,
        "battery_sample_time": now,
        "battery_soc_sample_time": now,
        "battery_soc_source": "modbus",
        "battery_soc_entity": "sensor.sungrow_modbus_battery_soc",
        "battery_configured": True,
        "telemetry_source": TelemetrySource.MODBUS,
        "ev_connected": True,
        "ev_charging": True,
        "ev_power_w": 1247.0,
        "ev_current_a": 6.0,
        "ev_min_amps_a": 6,
        "ev_mode": "FV Exclusivo",
        "ev_soc": 50.0,
        "ev_sample_time": now,
        "ev_paused": False,
        "ev_pause_switch_configured": True,
        "ev_pause_switch_available": True,
    }
    defaults.update(kwargs)
    return EnergySnapshot(**defaults)  # type: ignore[arg-type]


def _cfg(**kwargs: object) -> OrchestratorConfig:
    cfg = OrchestratorConfig(
        mode=OperatingMode.AUTO_SOLAR,
        load_modes={"pool": "active", "heater": "active", "ev": "active"},
        heater_enabled=False,
        pool_enabled=False,
        boot_grace_seconds=0,
        settling_lock_seconds=0,
        ev_battery_soc_floor=10.0,
        house_soc_floor=20.0,
        battery_soc_scale="usable",
        ev_min_stop_seconds=180,
        step_up_hold_seconds=30,
        settle_seconds=10,
        ev_pause_confirm_seconds=30,
    )
    for k, v in kwargs.items():
        setattr(cfg, k, v)
    return cfg


def test_incident_fv_exclusivo_zero_soc_discharging_pauses_and_confirms_by_reading() -> None:
    """Today's incident: FV Exclusivo at 0% usable SoC with 1247 W EV & 512 W bat discharge."""
    cfg = _cfg(mode=OperatingMode.AUTO_SOLAR)
    snap0 = _snap(0, battery_soc=0.0, battery_power_w=512.0, ev_power_w=1247.0)
    plan0, state = evaluate(snap0, cfg, OrchestratorState())

    assert [(a.target, a.action) for a in plan0.actions] == [("ev_pause", "turn_on")]
    assert state.ev_pause_owned is True
    assert state.ev_pause_confirmed is False
    assert state.ev_pause_requested_at == T0
    assert plan0.ev_wait_reason == "low_reserve_battery_discharging"
    assert not any(a.alert_id == "ev_pause_not_stopped" for a in plan0.alerts)

    # Next tick confirms switch=on and EV stopped charging -> confirmed by reading.
    snap1 = _snap(
        10,
        battery_soc=0.0,
        battery_power_w=0.0,
        ev_paused=True,
        ev_charging=False,
        ev_power_w=0.0,
    )
    plan1, state = evaluate(snap1, cfg, state)
    assert plan1.actions == ()
    assert state.ev_pause_owned is True
    assert state.ev_pause_confirmed is True
    assert state.ev_pause_requested_at is None
    assert state.ev_stopped_at == T0 + timedelta(seconds=10)
    assert plan1.ev_wait_reason == "min_stop"
    assert plan1.alerts == ()

    # After min_stop elapses without net solar surplus, stays paused on low reserve.
    snap2 = _snap(
        200,
        battery_soc=0.0,
        battery_power_w=0.0,
        grid_power_w=0.0,
        ev_paused=True,
        ev_charging=False,
        ev_power_w=0.0,
    )
    plan2, state = evaluate(snap2, cfg, state)
    assert plan2.actions == ()
    assert state.ev_pause_owned is True
    assert plan2.ev_wait_reason == "low_reserve_no_net_solar"
    assert plan2.alerts == ()


def test_fv_exclusivo_sustained_small_discharge_vs_transient_and_stable_solar() -> None:
    """Small discharge <=100 W needs 2 ticks; transient resets; stable solar never pauses."""
    cfg = _cfg(mode=OperatingMode.AUTO_SOLAR, battery_discharge_shed_w=100.0)

    # 1) Sufficient stable solar at 0% SoC -> never pauses.
    stable_snap = _snap(
        0,
        solar_power_w=2500.0,
        grid_power_w=-650.0,
        battery_power_w=0.0,
        battery_soc=0.0,
        ev_power_w=1350.0,
    )
    plan_stable, st = evaluate(stable_snap, cfg, OrchestratorState())
    assert plan_stable.actions == ()
    assert st.ev_pause_owned is False

    # 2) Single 60 W discharge tick holds; recovery resets without pausing.
    plan_t1, st = evaluate(_snap(10, battery_soc=5.0, battery_power_w=60.0), cfg, st)
    assert plan_t1.actions == ()
    assert "ev_low_reserve_discharge_confirming" in plan_t1.reasons
    assert st.ev_step_down_confirm_count == 1

    plan_rec, st = evaluate(
        _snap(20, battery_soc=5.0, battery_power_w=0.0, grid_power_w=-100.0), cfg, st
    )
    assert plan_rec.actions == ()
    assert st.ev_step_down_confirm_count == 0

    # 3) Two consecutive 60 W discharge ticks -> pauses truly even in FV Exclusivo.
    _, st = evaluate(_snap(30, battery_soc=5.0, battery_power_w=60.0), cfg, st)
    plan_t2, st = evaluate(_snap(40, battery_soc=5.0, battery_power_w=60.0), cfg, st)
    assert [(a.target, a.action) for a in plan_t2.actions] == [("ev_pause", "turn_on")]
    assert st.ev_pause_owned is True


def test_modulated_mode_low_reserve_pauses_on_deficit_at_min_but_keeps_stable_solar() -> None:
    """In AUTO_EV_MODULATED at 6 A and SoC <= reserve, deficit pauses truly; stable solar runs."""
    cfg = _cfg(mode=OperatingMode.AUTO_EV_MODULATED, import_shed_threshold_w=300.0)
    base_st = OrchestratorState(ev_started_at=T0 - timedelta(seconds=15))

    # Stable solar at 6 A with minor 30 W zero-export ripple -> stays running.
    snap_ok = _snap(
        0,
        ev_mode="FV + Minima Potencia",
        ev_min_amps_a=6,
        ev_power_w=1332.0,
        grid_power_w=30.0,
        battery_power_w=0.0,
        battery_soc=5.0,
    )
    plan_ok, _ = evaluate(snap_ok, cfg, base_st)
    assert plan_ok.actions == ()

    # Sustained moderate grid deficit (180 W > 100 W, <= 300 W) at 6 A -> pauses on 2nd tick.
    snap_def1 = _snap(
        10,
        ev_mode="FV + Minima Potencia",
        ev_min_amps_a=6,
        ev_power_w=1332.0,
        grid_power_w=180.0,
        battery_power_w=0.0,
        battery_soc=5.0,
    )
    plan_d1, st = evaluate(snap_def1, cfg, base_st)
    assert plan_d1.actions == ()

    snap_def2 = _snap(
        20,
        ev_mode="FV + Minima Potencia",
        ev_min_amps_a=6,
        ev_power_w=1332.0,
        grid_power_w=180.0,
        battery_power_w=0.0,
        battery_soc=5.0,
    )
    plan_d2, st = evaluate(snap_def2, cfg, st)
    assert {(a.target, a.action, a.value) for a in plan_d2.actions} == {
        ("ev_pause", "turn_on", None),
        ("ev_mode", "set", TRYDAN_MODE_SOLAR_ONLY),
    }
    assert st.ev_pause_owned is True

    # Immediate deficit (> 300 W) at 6 A pauses immediately without waiting ev_min_run_seconds.
    snap_imm = _snap(
        30,
        ev_mode="FV + Minima Potencia",
        ev_min_amps_a=6,
        ev_power_w=1332.0,
        grid_power_w=450.0,
        battery_power_w=0.0,
        battery_soc=5.0,
    )
    plan_imm, _ = evaluate(snap_imm, cfg, base_st)
    assert any(a.target == "ev_pause" and a.action == "turn_on" for a in plan_imm.actions)
    assert any(
        a.target == "ev_mode" and a.value == TRYDAN_MODE_SOLAR_ONLY for a in plan_imm.actions
    )

    # Also pauses in AUTO_EV_MODULATED if Trydan is in FV Exclusivo and drains battery.
    snap_m3 = _snap(
        40,
        ev_mode="FV Exclusivo",
        ev_power_w=1247.0,
        battery_power_w=512.0,
        battery_soc=0.0,
    )
    plan_m3, _ = evaluate(snap_m3, cfg, OrchestratorState())
    assert [(a.target, a.action) for a in plan_m3.actions] == [("ev_pause", "turn_on")]


def test_resume_own_pause_requires_min_stop_fresh_readings_and_stable_margin() -> None:
    """Resume only own pauses after min_stop, fresh readings, zero bat discharge, & 30 s margin."""
    cfg = _cfg(
        mode=OperatingMode.AUTO_SOLAR,
        ev_min_stop_seconds=180,
        step_up_hold_seconds=30,
        stale_timeout_seconds=30,
    )
    state = OrchestratorState(
        ev_pause_owned=True,
        ev_pause_confirmed=True,
        ev_stopped_at=T0,
    )

    def paused_snap(offset_s: int, **kw: object) -> EnergySnapshot:
        return _snap(
            offset_s,
            ev_paused=True,
            ev_charging=False,
            ev_power_w=0.0,
            ev_current_a=0.0,
            **kw,
        )

    # t=100 (< 180s min_stop): strong export must NOT resume.
    plan_min, state = evaluate(
        paused_snap(100, grid_power_w=-2500.0, battery_power_w=0.0, battery_soc=0.0), cfg, state
    )
    assert plan_min.actions == ()
    assert plan_min.ev_wait_reason == "min_stop"

    # t=200 (>= 180s), battery still discharging 150 W: must NOT resume.
    plan_bat, state = evaluate(
        paused_snap(200, grid_power_w=-2500.0, battery_power_w=150.0, battery_soc=0.0), cfg, state
    )
    assert plan_bat.actions == ()
    assert state.ev_pause_resume_since is None

    # t=210, battery charging 1800 W at 5% SoC (grid=0): must NOT divert battery charge.
    plan_chg, state = evaluate(
        paused_snap(210, grid_power_w=0.0, battery_power_w=-1800.0, battery_soc=5.0), cfg, state
    )
    assert plan_chg.actions == ()

    # t=220, stale EV telemetry: must NOT resume.
    plan_stale, state = evaluate(
        paused_snap(
            220,
            grid_power_w=-2500.0,
            battery_power_w=0.0,
            ev_sample_time=T0,
        ),
        cfg,
        state,
    )
    assert plan_stale.actions == ()

    # t=230..240: brief spike followed by dip resets stability timer (no cycling).
    plan_h1, state = evaluate(
        paused_snap(230, grid_power_w=-2000.0, battery_power_w=0.0, battery_soc=0.0), cfg, state
    )
    assert plan_h1.actions == ()
    assert state.ev_pause_resume_since == T0 + timedelta(seconds=230)
    plan_dip, state = evaluate(
        paused_snap(240, grid_power_w=-500.0, battery_power_w=0.0, battery_soc=0.0), cfg, state
    )
    assert plan_dip.actions == ()
    assert state.ev_pause_resume_since is None

    # t=250..280: continuous 2000 W net export with 0 W battery -> resumes at t=280.
    _, state = evaluate(
        paused_snap(250, grid_power_w=-2000.0, battery_power_w=0.0, battery_soc=0.0), cfg, state
    )
    assert state.ev_pause_resume_since == T0 + timedelta(seconds=250)
    plan_res, state = evaluate(
        paused_snap(280, grid_power_w=-2000.0, battery_power_w=0.0, battery_soc=0.0), cfg, state
    )
    assert [(a.target, a.action) for a in plan_res.actions] == [("ev_pause", "turn_off")]
    assert state.ev_pause_resume_requested_at == T0 + timedelta(seconds=280)

    # t=290: switch reads OFF -> confirmed by reading, ownership cleared.
    plan_conf, state = evaluate(
        _snap(
            290,
            grid_power_w=-2000.0,
            battery_power_w=0.0,
            battery_soc=0.0,
            ev_paused=False,
            ev_charging=False,
            ev_power_w=0.0,
        ),
        cfg,
        state,
    )
    assert plan_conf.actions == ()
    assert state.ev_pause_owned is False
    assert state.ev_pause_confirmed is False
    assert state.ev_pause_resume_requested_at is None


def test_manual_pause_is_never_lifted_and_frees_surplus_for_aux() -> None:
    """A manual pause (ev_pause_owned=False) must never be resumed across modes."""
    for mode in (OperatingMode.AUTO_SOLAR, OperatingMode.AUTO_EV_MODULATED, OperatingMode.FORCE_EV):
        cfg = _cfg(
            mode=mode,
            heater_enabled=True,
            heater_hold_seconds=0,
            ev_min_stop_seconds=0,
            step_up_hold_seconds=0,
        )
        snap = _snap(
            0,
            grid_power_w=-3500.0,
            battery_power_w=0.0,
            battery_soc=80.0,
            ev_paused=True,
            ev_charging=False,
            ev_power_w=0.0,
            heater_on=False,
            heater_temp_c=35.0,
        )
        _, st0 = evaluate(snap, cfg, OrchestratorState())
        t1 = T0 + timedelta(seconds=10)
        snap_t1 = replace(
            snap,
            now=t1,
            local_sample_time=t1,
            solar_sample_time=t1,
            battery_sample_time=t1,
            battery_soc_sample_time=t1,
            ev_sample_time=t1,
        )
        plan, _ = evaluate(snap_t1, cfg, st0)
        assert not any(a.target == "ev_pause" and a.action == "turn_off" for a in plan.actions)
        assert not any(
            a.target == "ev_mode" and a.value == TRYDAN_MODE_MODULATED for a in plan.actions
        )
        assert plan.ev_wait_reason == "ev_manual_paused"
        if mode != OperatingMode.FORCE_EV:
            assert any(a.target == "heater" and a.action == "turn_on" for a in plan.actions)


def test_ownership_cleared_on_disconnect_and_manual_switch_preserved_across_modes() -> None:
    """Disconnect (any mode) and manual switch-off clear ownership; mode shifts keep it."""
    cfg = _cfg(mode=OperatingMode.AUTO_SOLAR, step_up_hold_seconds=30, ev_min_stop_seconds=180)
    state = OrchestratorState(
        ev_pause_owned=True,
        ev_pause_confirmed=True,
        ev_stopped_at=T0 - timedelta(minutes=10),
        ev_pause_resume_since=T0 - timedelta(seconds=35),
    )

    # 1) Connected mode switches: OBSERVING -> MANUAL_TOTAL -> PAUSED -> HOUSE_PRIORITY keep it.
    for m in (
        OperatingMode.OBSERVING,
        OperatingMode.MANUAL_TOTAL,
        OperatingMode.PAUSED,
        OperatingMode.HOUSE_PRIORITY,
    ):
        m_cfg = _cfg(mode=m)
        snap_m = _snap(
            0,
            ev_connected=True,
            ev_paused=True,
            ev_charging=False,
            ev_power_w=0.0,
            grid_power_w=-2500.0,
        )
        plan_m, state = evaluate(snap_m, m_cfg, state)
        assert not any(a.target == "ev_pause" and a.action == "turn_off" for a in plan_m.actions)
        assert state.ev_pause_owned is True
        assert state.ev_pause_confirmed is True

    # Back to AUTO_SOLAR while still connected: requires sustained 30 s surplus, then resumes.
    snap_hold = _snap(
        10,
        ev_connected=True,
        ev_paused=True,
        ev_charging=False,
        ev_power_w=0.0,
        grid_power_w=-2500.0,
        battery_power_w=0.0,
        battery_soc=0.0,
    )
    plan_hold, state = evaluate(snap_hold, cfg, state)
    assert plan_hold.actions == ()
    snap_back = _snap(
        40,
        ev_connected=True,
        ev_paused=True,
        ev_charging=False,
        ev_power_w=0.0,
        grid_power_w=-2500.0,
        battery_power_w=0.0,
        battery_soc=0.0,
    )
    plan_back, state = evaluate(snap_back, cfg, state)
    assert [(a.target, a.action) for a in plan_back.actions] == [("ev_pause", "turn_off")]

    # 2) Disconnecting in ANY mode forgets pause ownership, confirmation, and session timers.
    for disc_mode in (
        OperatingMode.AUTO_SOLAR,
        OperatingMode.OBSERVING,
        OperatingMode.MANUAL_TOTAL,
        OperatingMode.PAUSED,
        OperatingMode.HOUSE_PRIORITY,
    ):
        dirty_state = OrchestratorState(
            ev_pause_owned=True,
            ev_pause_confirmed=True,
            ev_pause_requested_at=T0 - timedelta(seconds=20),
            ev_pause_resume_requested_at=T0 - timedelta(seconds=5),
            ev_pause_resume_since=T0 - timedelta(seconds=40),
            ev_stopped_at=T0 - timedelta(minutes=10),
            ev_started_at=T0 - timedelta(minutes=20),
            ev_step_up_since=T0 - timedelta(seconds=30),
            last_ev_command_at=T0 - timedelta(seconds=15),
            ev_step_down_confirm_count=2,
        )
        snap_disc = _snap(
            0,
            ev_connected=False,
            ev_paused=True,
            ev_charging=False,
            ev_power_w=0.0,
            grid_power_w=-2500.0,
        )
        plan_disc, st_disc = evaluate(snap_disc, _cfg(mode=disc_mode), dirty_state)
        assert plan_disc.actions == ()
        assert st_disc.ev_pause_owned is False
        assert st_disc.ev_pause_confirmed is False
        assert st_disc.ev_pause_requested_at is None
        assert st_disc.ev_pause_resume_requested_at is None
        assert st_disc.ev_pause_resume_since is None
        assert st_disc.ev_stopped_at is None
        assert st_disc.ev_started_at is None
        assert st_disc.ev_step_up_since is None
        assert st_disc.last_ev_command_at is None
        assert st_disc.ev_step_down_confirm_count == 0

        # Reconnecting with switch still ON must NEVER auto-resume the prior session's pause.
        for rec_mode in (
            OperatingMode.AUTO_SOLAR,
            OperatingMode.AUTO_EV_MODULATED,
            OperatingMode.FORCE_EV,
        ):
            rec_cfg = _cfg(mode=rec_mode)
            st_rec = st_disc
            for offset_s in (10, 60):
                snap_rec = _snap(
                    offset_s,
                    ev_connected=True,
                    ev_paused=True,
                    ev_charging=False,
                    ev_power_w=0.0,
                    grid_power_w=-2500.0,
                    battery_power_w=0.0,
                    battery_soc=80.0,
                )
                plan_rec, st_rec = evaluate(snap_rec, rec_cfg, st_rec)
                assert not any(
                    a.target == "ev_pause" and a.action == "turn_off" for a in plan_rec.actions
                )
                assert st_rec.ev_pause_owned is False
                assert plan_rec.ev_wait_reason == "ev_manual_paused"

    # 3) Manual switch-off in ANY mode (even OBSERVING) clears ownership; later ON is manual.
    for manual_mode in (OperatingMode.OBSERVING, OperatingMode.AUTO_SOLAR):
        st_owned = OrchestratorState(
            ev_pause_owned=True,
            ev_pause_confirmed=True,
            ev_stopped_at=T0 - timedelta(minutes=10),
            ev_pause_resume_since=T0 - timedelta(seconds=35),
        )
        plan_off, st_off = evaluate(
            _snap(0, ev_connected=True, ev_paused=False, ev_charging=False, ev_power_w=0.0),
            _cfg(mode=manual_mode),
            st_owned,
        )
        assert plan_off.actions == ()
        assert st_off.ev_pause_owned is False
        assert st_off.ev_pause_confirmed is False
        assert st_off.ev_pause_resume_since is None

        st_on = st_off
        for offset_s in (10, 50, 1900):
            plan_on, st_on = evaluate(
                _snap(
                    offset_s,
                    ev_connected=True,
                    ev_paused=True,
                    ev_charging=False,
                    ev_power_w=0.0,
                    grid_power_w=-2500.0,
                    battery_power_w=0.0,
                    battery_soc=80.0,
                ),
                cfg,
                st_on,
            )
            assert not any(
                a.target == "ev_pause" and a.action == "turn_off" for a in plan_on.actions
            )
            assert st_on.ev_pause_owned is False
        assert plan_on.ev_wait_reason == "ev_manual_paused"


def test_alerts_when_ev_does_not_stop_or_actuator_missing() -> None:
    """Alert if EV continues charging after pause timeout, or if pause switch is missing."""
    cfg = _cfg(mode=OperatingMode.AUTO_SOLAR, ev_pause_confirm_seconds=30)

    # 1) Missing pause switch while FV Exclusivo drains battery at 0% SoC.
    snap_missing = _snap(
        0,
        battery_soc=0.0,
        battery_power_w=512.0,
        ev_power_w=1247.0,
        ev_pause_switch_configured=False,
    )
    plan_miss, _ = evaluate(snap_missing, cfg, OrchestratorState())
    assert plan_miss.actions == ()
    assert "ev_pause_actuator_missing" in plan_miss.reasons
    assert any(a.alert_id == "ev_pause_actuator_missing" for a in plan_miss.alerts)

    # 2) Configured pause switch turns ON, but EV keeps drawing 1247 W past 30 s -> critical alert.
    _, st = evaluate(
        _snap(0, battery_soc=0.0, battery_power_w=512.0, ev_power_w=1247.0),
        cfg,
        OrchestratorState(),
    )
    plan_wait, st = evaluate(
        _snap(10, battery_soc=0.0, battery_power_w=512.0, ev_power_w=1247.0, ev_paused=True),
        cfg,
        st,
    )
    assert "ev_pause_confirming" in plan_wait.reasons
    assert not any(a.alert_id == "ev_pause_not_stopped" for a in plan_wait.alerts)

    plan_fail, _ = evaluate(
        _snap(35, battery_soc=0.0, battery_power_w=512.0, ev_power_w=1247.0, ev_paused=True),
        cfg,
        st,
    )
    assert "ev_pause_failed_to_stop" in plan_fail.reasons
    assert plan_fail.ev_wait_reason == "ev_pause_failed_to_stop"
    assert any(
        a.alert_id == "ev_pause_not_stopped" and a.severity == "critical" for a in plan_fail.alerts
    )

    # 3) Unavailable pause switch preserves ownership and alerts when trying to pause.
    st_owned = OrchestratorState(ev_pause_owned=True, ev_pause_confirmed=True)
    plan_unavail, st_unavail = evaluate(
        _snap(
            40,
            ev_paused=False,
            ev_pause_switch_available=False,
            ev_charging=False,
            ev_power_w=0.0,
        ),
        cfg,
        st_owned,
    )
    assert plan_unavail.actions == ()
    assert st_unavail.ev_pause_owned is True

    plan_unavail_pause, _ = evaluate(
        _snap(
            40,
            battery_soc=0.0,
            battery_power_w=512.0,
            ev_power_w=1247.0,
            ev_paused=False,
            ev_pause_switch_available=False,
        ),
        cfg,
        OrchestratorState(),
    )
    assert plan_unavail_pause.actions == ()
    assert "ev_pause_switch_unavailable" in plan_unavail_pause.reasons
    assert any(a.alert_id == "ev_pause_actuator_missing" for a in plan_unavail_pause.alerts)


def test_shadow_observing_isolation_and_icp_limits() -> None:
    """Observing/shadow never mutates pause state or blocks aux; ICP limit blocks resume."""
    # 1) Global OBSERVING simulates pause without mutating state.
    cfg_obs = _cfg(mode=OperatingMode.OBSERVING)
    snap_inc = _snap(0, battery_soc=0.0, battery_power_w=512.0, ev_power_w=1247.0)
    plan_obs, st_obs = evaluate(snap_inc, cfg_obs, OrchestratorState())
    assert plan_obs.actions == ()
    assert any(a.target == "ev_pause" and a.action == "turn_on" for a in plan_obs.simulated_actions)
    assert st_obs.ev_pause_owned is False
    assert st_obs.ev_pause_requested_at is None
    assert st_obs.ev_stopped_at is None

    # 2) Per-load ev=observing with active heater: EV shadow resume doesn't block active heater.
    cfg_part = _cfg(
        mode=OperatingMode.AUTO_SOLAR,
        load_modes={"pool": "active", "heater": "active", "ev": "observing"},
        heater_enabled=True,
        heater_hold_seconds=0,
        step_up_hold_seconds=30,
        ev_min_stop_seconds=180,
    )
    st_hold = OrchestratorState(
        ev_pause_owned=True,
        ev_pause_confirmed=True,
        ev_stopped_at=T0 - timedelta(minutes=10),
        heater_export_since=T0 - timedelta(minutes=1),
    )
    snap_part = _snap(
        0,
        grid_power_w=-2000.0,
        battery_power_w=0.0,
        ev_paused=True,
        ev_charging=False,
        ev_power_w=0.0,
        heater_temp_c=35.0,
    )
    # Before stability time elapses, shadow EV holds while active heater starts normally.
    plan_hold, st_hold_next = evaluate(snap_part, cfg_part, st_hold)
    assert [(a.target, a.action) for a in plan_hold.actions] == [("heater", "turn_on")]
    assert "ev_resume_holding" in plan_hold.reasons
    assert not any(
        a.target == "ev_pause" and a.action == "turn_off" for a in plan_hold.simulated_actions
    )
    assert st_hold_next.heater_solar_owned is True

    # With sustained net solar margin (>= 30 s), shadow EV proposes turn_off without blocking.
    st_part = replace(st_hold, ev_pause_resume_since=T0 - timedelta(seconds=35))
    plan_part, st_part_next = evaluate(snap_part, cfg_part, st_part)
    assert [(a.target, a.action) for a in plan_part.actions] == [("heater", "turn_on")]
    assert any(
        a.target == "ev_pause" and a.action == "turn_off" for a in plan_part.simulated_actions
    )
    assert st_part_next.ev_pause_owned is True
    assert st_part_next.ev_pause_resume_requested_at is None
    assert st_part_next.heater_solar_owned is True

    # 3) ICP headroom blocks resume when contracted power doesn't fit start power.
    cfg_icp = _cfg(
        mode=OperatingMode.AUTO_SOLAR,
        contracted_power_w=2000.0,
        icp_margin_w=500.0,
        step_up_hold_seconds=30,
        ev_min_stop_seconds=180,
    )
    snap_icp = _snap(
        0,
        grid_power_w=-2000.0,
        battery_power_w=0.0,
        ev_paused=True,
        ev_charging=False,
        ev_power_w=0.0,
    )
    plan_icp, _ = evaluate(snap_icp, cfg_icp, st_part)
    assert plan_icp.actions == ()
    assert "ev_increase_deferred:icp_headroom" in plan_icp.reasons


@pytest.mark.skipif(
    importlib.util.find_spec("homeassistant") is None,
    reason="homeassistant package not installed",
)
async def test_coordinator_pause_switch_dispatch_persistence_conflicts_and_config_flow(
    monkeypatch,
) -> None:
    """Verify ConfigFlow, coordinator execution, persistence, external override, and conflicts."""
    from homeassistant.components.automation import DATA_COMPONENT
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.hass_solar_orchestrator import coordinator as integration
    from custom_components.hass_solar_orchestrator.config_flow import SolarOrchestratorConfigFlow

    monkeypatch.setattr(integration.dt_util, "utcnow", lambda: T0)
    monkeypatch.setattr(integration, "Store", MagicMock())
    monkeypatch.setattr(
        integration.DataUpdateCoordinator,
        "__init__",
        lambda self, hass, *args, **kwargs: setattr(self, "hass", hass),
    )

    # 1) ConfigFlow & Reconfigure support optional ev_pause_switch_entity without hardcoding.
    flow = SolarOrchestratorConfigFlow()
    form = await flow.async_step_user()
    assert CONF_EV_PAUSE_SWITCH_ENTITY in form["data_schema"].schema
    res_no_pause = await flow.async_step_user(
        {
            CONF_SOLAR_POWER_ENTITY: "sensor.solar",
            CONF_LOAD_POWER_ENTITY: "sensor.load",
            CONF_GRID_POWER_ENTITY: "sensor.grid",
        }
    )
    assert res_no_pause["type"] == "create_entry"
    assert CONF_EV_PAUSE_SWITCH_ENTITY not in res_no_pause["data"]

    reconf_entry = SimpleNamespace(
        entry_id="cf1",
        data={
            CONF_SOLAR_POWER_ENTITY: "sensor.solar",
            CONF_LOAD_POWER_ENTITY: "sensor.load",
            CONF_GRID_POWER_ENTITY: "sensor.grid",
        },
    )
    with patch.object(
        SolarOrchestratorConfigFlow, "_get_reconfigure_entry", return_value=reconf_entry
    ):
        form_re = await flow.async_step_reconfigure()
        assert CONF_EV_PAUSE_SWITCH_ENTITY in form_re["data_schema"].schema

    # 2) Coordinator reads configured switch, dispatches turn_on, persists, detects manual off.
    hass = MagicMock()
    states: dict[str, object] = {}
    hass.states.get.side_effect = states.get
    hass.states.async_all.return_value = []
    hass.services.async_call = AsyncMock()
    entry = SimpleNamespace(
        entry_id="pause_test",
        data={
            CONF_SOLAR_POWER_ENTITY: "sensor.solar",
            CONF_LOAD_POWER_ENTITY: "sensor.load",
            CONF_GRID_POWER_ENTITY: "sensor.grid",
            CONF_BATTERY_POWER_ENTITY: "sensor.bat_pwr",
            CONF_BATTERY_SOC_ENTITY: "sensor.bat_soc",
            CONF_EV_CONNECTED_ENTITY: "binary_sensor.ev_conn",
            CONF_EV_CHARGING_ENTITY: "binary_sensor.ev_chg",
            CONF_EV_POWER_ENTITY: "sensor.ev_pwr",
            CONF_EV_MIN_CURRENT_ENTITY: "number.ev_min_a",
            CONF_EV_MODE_ENTITY: "sensor.ev_mode",
            CONF_EV_PAUSE_SWITCH_ENTITY: "switch.custom_ev_pause",
            CONF_EV_MODE_SERVICE: "rest_command.trydan_modo_fv",
        },
        options={},
    )
    stored: dict[str, object] = {}

    async def fake_save(payload: dict[str, object]) -> None:
        stored.clear()
        stored.update(payload)

    coord = integration.SolarOrchestratorCoordinator(hass, entry)
    coord._store = MagicMock()
    coord._store.async_save = AsyncMock(side_effect=fake_save)
    coord._store.async_load = AsyncMock(side_effect=lambda: dict(stored))
    coord.async_request_refresh = AsyncMock()
    coord.config.boot_grace_seconds = 0
    coord.config.mode = OperatingMode.AUTO_SOLAR
    coord.config.load_modes["ev"] = "active"

    def report(eid: str, val: str, unit: str = "W") -> None:
        states[eid] = SimpleNamespace(
            state=val, attributes={"unit_of_measurement": unit}, last_reported=T0
        )

    report("sensor.solar", "1200")
    report("sensor.load", "1712")
    report("sensor.grid", "0")
    report("sensor.bat_pwr", "512")
    report("sensor.bat_soc", "0", "%")
    report("binary_sensor.ev_conn", "on", "")
    report("binary_sensor.ev_chg", "on", "")
    report("sensor.ev_pwr", "1247")
    report("number.ev_min_a", "6", "A")
    report("sensor.ev_mode", "FV Exclusivo", "")
    report("switch.custom_ev_pause", "off", "")

    # Failed service call must NOT claim ownership.
    hass.services.async_call.side_effect = RuntimeError("offline")
    await coord._async_update_data()
    assert coord.runtime_state.ev_pause_owned is False
    assert coord._expected_ev_paused is None

    # Successful call turns on configured switch and claims ownership.
    hass.services.async_call.side_effect = None
    hass.services.async_call.reset_mock()
    plan = await coord._async_update_data()
    coord.data = plan
    hass.services.async_call.assert_awaited_once_with(
        "switch", "turn_on", {"entity_id": "switch.custom_ev_pause"}, blocking=True
    )
    assert coord.runtime_state.ev_pause_owned is True
    assert coord._expected_ev_paused is True

    # Confirm by reading: switch=on, ev_charging=off, ev_power=0.
    report("switch.custom_ev_pause", "on", "")
    report("binary_sensor.ev_chg", "off", "")
    report("sensor.ev_pwr", "0")
    report("sensor.bat_pwr", "0")
    await coord._async_update_data()
    assert coord.runtime_state.ev_pause_confirmed is True

    # Persistence round-trip keeps ownership across restart.
    await coord.async_save_state()
    coord2 = integration.SolarOrchestratorCoordinator(hass, entry)
    coord2._store = coord._store
    await coord2.async_load_state()
    assert coord2.runtime_state.ev_pause_owned is True
    assert coord2.runtime_state.ev_pause_confirmed is True
    assert coord2._expected_ev_paused is True

    # External manual switch OFF triggers 30 min external override and clears ownership.
    report("switch.custom_ev_pause", "off", "")
    await coord2._async_update_data()
    assert coord2.runtime_state.ev_pause_owned is False
    assert coord2.runtime_state.ev_external_override_until == T0 + timedelta(minutes=30)

    # Conflict detection catches an automation targeting ev_pause_switch_entity.
    rival = SimpleNamespace(
        entity_id="automation.rival_ev_pause",
        referenced_entities=set(),
        raw_config={
            "actions": [
                {"action": "switch.turn_on", "target": {"entity_id": "switch.custom_ev_pause"}}
            ]
        },
    )
    hass.data = {DATA_COMPONENT: SimpleNamespace(entities=[rival])}
    states["automation.rival_ev_pause"] = SimpleNamespace(
        state="on", attributes={"friendly_name": "Rival EV Pause"}
    )
    assert [c["entity_id"] for c in coord2.detect_conflicts("ev")] == ["automation.rival_ev_pause"]
    with pytest.raises(ServiceValidationError):
        await coord2.async_set_load_mode("ev", "active")
