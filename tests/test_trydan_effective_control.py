"""Regression tests for Trydan effective control (dev3): latency, W-gating, and deficit pause."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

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

T0 = datetime(2026, 12, 16, 12, 20, 0, tzinfo=UTC)


def _snap(offset_s: int = 0, **kwargs: object) -> EnergySnapshot:
    now = T0 + timedelta(seconds=offset_s)
    defaults: dict[str, object] = {
        "now": now,
        "calendar_timezone": UTC,
        "solar_power_w": 2500.0,
        "load_power_w": 500.0,
        "grid_power_w": -2000.0,
        "battery_power_w": 0.0,
        "battery_soc": 20.0,
        "local_sample_time": now,
        "solar_sample_time": now,
        "battery_sample_time": now,
        "battery_soc_sample_time": now,
        "battery_soc_source": "modbus",
        "battery_soc_entity": "sensor.sungrow_modbus_battery_soc",
        "battery_configured": True,
        "telemetry_source": TelemetrySource.MODBUS,
        "ev_connected": True,
        "ev_charging": False,
        "ev_power_w": 0.0,
        "ev_current_a": 0.0,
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
        mode=OperatingMode.AUTO_EV_MODULATED,
        load_modes={"pool": "active", "heater": "active", "ev": "active"},
        heater_enabled=False,
        pool_enabled=False,
        boot_grace_seconds=0,
        settling_lock_seconds=0,
        ev_grid_assist_enabled=False,
        battery_slack_w=0.0,
        house_soc_floor=20.0,
        ev_battery_soc_floor=10.0,
        step_up_hold_seconds=30,
        settle_seconds=10,
        ev_min_run_seconds=180,
        ev_min_stop_seconds=180,
        ev_pause_confirm_seconds=30,
        ev_mode_latency_seconds=60,
        ev_deficit_pause_hold_seconds=60,
    )
    for key, val in kwargs.items():
        setattr(cfg, key, val)
    return cfg


def test_real_case_fv_exclusivo_deficit_pauses_above_10_soc_and_filters_brief_clouds() -> None:
    """Real case 12:21->12:46: Mode 3 still drawing with deficit pauses >10% after cloud filter."""
    cfg = _cfg()
    # EV reduced to FV Exclusivo at 20% SoC, still drawing 1.5 kW (battery discharging 600 W).
    state = OrchestratorState(ev_stopped_at=T0)

    # Brief cloud (0..40 s < 60 s): holds, then clears when solar recovers -> NO physical pause.
    for offset_s in (10, 20, 40):
        plan, state = evaluate(
            _snap(
                offset_s,
                battery_soc=19.0,
                battery_power_w=600.0,
                grid_power_w=0.0,
                ev_charging=True,
                ev_power_w=1500.0,
                ev_current_a=6.0,
                ev_mode="FV Exclusivo",
            ),
            cfg,
            state,
        )
        assert plan.actions == ()
        assert "ev_fv_exclusivo_deficit_holding" in plan.reasons
        assert plan.ev_wait_reason == "ev_deficit_confirming"

    plan_clear, state = evaluate(
        _snap(
            50,
            battery_soc=19.0,
            battery_power_w=0.0,
            grid_power_w=-100.0,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_current_a=6.0,
            ev_mode="FV Exclusivo",
        ),
        cfg,
        state,
    )
    assert plan_clear.actions == ()
    assert state.ev_deficit_since is None

    # Persistent deficit (60 s continuously) at 19% SoC (> 10%): triggers physical pause.
    for offset_s in (60, 80, 110):
        plan_hold, state = evaluate(
            _snap(
                offset_s,
                battery_soc=19.0,
                battery_power_w=550.0,
                grid_power_w=0.0,
                ev_charging=True,
                ev_power_w=1500.0,
                ev_current_a=6.0,
                ev_mode="FV Exclusivo",
            ),
            cfg,
            state,
        )
        assert plan_hold.actions == ()

    plan_pause, state = evaluate(
        _snap(
            120,
            battery_soc=18.0,
            battery_power_w=550.0,
            grid_power_w=0.0,
            ev_charging=True,
            ev_power_w=1500.0,
            ev_current_a=6.0,
            ev_mode="FV Exclusivo",
        ),
        cfg,
        state,
    )
    assert [(a.target, a.action) for a in plan_pause.actions] == [("ev_pause", "turn_on")]
    assert state.ev_pause_owned is True
    assert state.ev_pause_confirmed is False

    # Confirm by fresh W <= 50 W + switch ON.
    plan_conf, state = evaluate(
        _snap(
            130,
            battery_soc=18.0,
            battery_power_w=0.0,
            grid_power_w=0.0,
            ev_paused=True,
            ev_charging=False,
            ev_power_w=0.0,
            ev_mode="FV Exclusivo",
        ),
        cfg,
        state,
    )
    assert plan_conf.actions == ()
    assert state.ev_pause_confirmed is True
    assert state.ev_stopped_at == T0 + timedelta(seconds=130)
    assert plan_conf.ev_wait_reason == "min_stop"

    # Before ev_min_stop_seconds (180 s), strong solar does NOT resume.
    plan_wait, state = evaluate(
        _snap(
            250,
            battery_soc=18.0,
            battery_power_w=0.0,
            grid_power_w=-2500.0,
            ev_paused=True,
            ev_charging=False,
            ev_power_w=0.0,
        ),
        cfg,
        state,
    )
    assert plan_wait.actions == ()
    assert plan_wait.ev_wait_reason == "min_stop"

    # After min_stop, requires sustained 30 s net solar margin without battery discharge.
    _, state = evaluate(
        _snap(
            320,
            battery_soc=18.0,
            battery_power_w=0.0,
            grid_power_w=-2000.0,
            ev_paused=True,
            ev_charging=False,
            ev_power_w=0.0,
        ),
        cfg,
        state,
    )
    assert state.ev_pause_resume_since == T0 + timedelta(seconds=320)

    plan_res, state = evaluate(
        _snap(
            350,
            battery_soc=18.0,
            battery_power_w=0.0,
            grid_power_w=-2000.0,
            ev_paused=True,
            ev_charging=False,
            ev_power_w=0.0,
        ),
        cfg,
        state,
    )
    assert [(a.target, a.action) for a in plan_res.actions] == [("ev_pause", "turn_off")]


def test_real_case_no_step_up_without_fresh_real_ev_power() -> None:
    """Real case 12:52->13:22: 0 W or stale EV power never scales amps up to 11 A."""
    cfg = _cfg(step_up_hold_seconds=30, ev_max_start_amps=8, ev_max_step_up_amps=2)
    state = OrchestratorState()

    # Hold 30 s and emit start (Mode 2 at 8 A).
    _, state = evaluate(_snap(0, grid_power_w=-3000.0), cfg, state)
    plan_start, state = evaluate(_snap(30, grid_power_w=-3000.0), cfg, state)
    assert {(a.target, a.value) for a in plan_start.actions} == {
        ("ev_min_amps", 8),
        ("ev_mode", TRYDAN_MODE_MODULATED),
    }

    # Trydan reports Mode 2, 8 A setpoint, but EV stays at 0 W for 20 minutes with high export.
    for offset_s in range(90, 1200, 30):
        plan_zero, state = evaluate(
            _snap(
                offset_s,
                grid_power_w=-3200.0,
                ev_mode="FV + Minima Potencia",
                ev_min_amps_a=8,
                ev_charging=False,
                ev_power_w=0.0,
            ),
            cfg,
            state,
        )
        assert plan_zero.actions == ()
        assert plan_zero.recommended_ev_amps == 8
        assert plan_zero.ev_wait_reason == "waiting_ev_power"
        assert state.ev_step_up_since is None

    # EV drawing only 1332 W (6 A) when setpoint is 8 A also does not step up to 10 A.
    plan_lag, state = evaluate(
        _snap(
            1230,
            grid_power_w=-2000.0,
            ev_mode="FV + Minima Potencia",
            ev_min_amps_a=8,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_current_a=6.0,
        ),
        cfg,
        state,
    )
    assert plan_lag.actions == ()
    assert plan_lag.ev_wait_reason == "waiting_ev_power"

    # Once EV draws real fresh power matching 8 A (~1776 W) and surplus holds 30 s, scales to 10 A.
    _, state = evaluate(
        _snap(
            1260,
            grid_power_w=-1200.0,
            ev_mode="FV + Minima Potencia",
            ev_min_amps_a=8,
            ev_charging=True,
            ev_power_w=1776.0,
            ev_current_a=8.0,
        ),
        cfg,
        state,
    )
    plan_up, state = evaluate(
        _snap(
            1290,
            grid_power_w=-1200.0,
            ev_mode="FV + Minima Potencia",
            ev_min_amps_a=8,
            ev_charging=True,
            ev_power_w=1776.0,
            ev_current_a=8.0,
        ),
        cfg,
        state,
    )
    assert [(a.target, a.value) for a in plan_up.actions] == [("ev_min_amps", 10)]


def test_mode_60s_latency_prevents_repeated_orders_and_timer_resets() -> None:
    """Trydan 60 s mode latency must not cause repeated ev_mode orders or oscillations."""
    cfg = _cfg(step_up_hold_seconds=30, ev_mode_latency_seconds=60)
    state = OrchestratorState()

    # 1) Start: emits Mode 2 once, then Trydan still reports FV Exclusivo for 50 s.
    _, state = evaluate(_snap(0, grid_power_w=-2200.0), cfg, state)
    plan_start, state = evaluate(_snap(30, grid_power_w=-2200.0), cfg, state)
    assert any(
        a.target == "ev_mode" and a.value == TRYDAN_MODE_MODULATED
        for a in plan_start.actions
    )
    started_at = state.ev_started_at
    assert started_at == T0 + timedelta(seconds=30)

    for offset_s in (40, 50, 60, 70, 80):
        plan_lat, state = evaluate(
            _snap(offset_s, grid_power_w=-2200.0, ev_mode="FV Exclusivo", ev_min_amps_a=8),
            cfg,
            state,
        )
        assert plan_lat.actions == ()
        assert state.ev_started_at == started_at
        assert plan_lat.ev_wait_reason == "ev_mode_pending"

    # Mode confirms -> clears pending.
    plan_ok, state = evaluate(
        _snap(
            85,
            grid_power_w=-2200.0,
            ev_mode="FV + Minima Potencia",
            ev_min_amps_a=8,
            ev_charging=True,
            ev_power_w=1776.0,
            ev_current_a=8.0,
        ),
        cfg,
        state,
    )
    assert state.ev_mode_requested is None
    assert plan_ok.actions == ()

    # 2) Stop to Mode 3: emits Mode 3 once, then Trydan still reports Mode 2 for 50 s.
    state.ev_started_at = T0 - timedelta(minutes=10)
    plan_stop, state = evaluate(
        _snap(
            220,
            grid_power_w=500.0,
            ev_mode="FV + Minima Potencia",
            ev_min_amps_a=6,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_current_a=6.0,
        ),
        cfg,
        state,
    )
    assert [(a.target, a.value) for a in plan_stop.actions] == [
        ("ev_mode", TRYDAN_MODE_SOLAR_ONLY)
    ]
    stopped_at = state.ev_stopped_at
    assert stopped_at == T0 + timedelta(seconds=220)

    # Even if solar blips high during Mode 3 latency, must NOT re-emit Mode 3 or restart Mode 2.
    for offset_s in (230, 250, 270):
        plan_s_lat, state = evaluate(
            _snap(
                offset_s,
                grid_power_w=400.0 if offset_s == 230 else -2500.0,
                ev_mode="FV + Minima Potencia",
                ev_min_amps_a=6,
                ev_charging=False,
                ev_power_w=0.0,
            ),
            cfg,
            state,
        )
        assert plan_s_lat.actions == ()
        assert state.ev_stopped_at == stopped_at

    # 3) If Mode 3 command never took effect after 60 s latency, retries once cleanly.
    plan_retry, state = evaluate(
        _snap(
            285,
            grid_power_w=500.0,
            ev_mode="FV + Minima Potencia",
            ev_min_amps_a=6,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_current_a=6.0,
        ),
        cfg,
        state,
    )
    assert [(a.target, a.value) for a in plan_retry.actions] == [
        ("ev_mode", TRYDAN_MODE_SOLAR_ONLY)
    ]


def test_respects_manual_10_pct_degraded_observing_and_grid_assist() -> None:
    """Preserve manual pause, 10% reserve safety, degraded, observing, and grid assist."""
    # 1) Manual pause is never lifted in AUTO_EV_MODULATED even with huge export.
    cfg = _cfg(step_up_hold_seconds=0, ev_min_stop_seconds=0)
    plan_man, _ = evaluate(
        _snap(0, grid_power_w=-3500.0, battery_soc=80.0, ev_paused=True),
        cfg,
        OrchestratorState(),
    )
    assert plan_man.actions == ()
    assert plan_man.ev_wait_reason == "ev_manual_paused"

    # 2) 10% safety floor still pauses immediately (>100 W bat discharge) without 60 s hold.
    plan_10, _ = evaluate(
        _snap(
            0,
            battery_soc=10.0,
            battery_power_w=250.0,
            grid_power_w=0.0,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_mode="FV Exclusivo",
        ),
        cfg,
        OrchestratorState(),
    )
    assert [(a.target, a.action) for a in plan_10.actions] == [("ev_pause", "turn_on")]

    # 3) Degraded telemetry does not spam Mode 3 across 60 s latency and blocks increases.
    plan_deg1, st_deg = evaluate(
        _snap(
            45,
            local_sample_time=T0,
            ev_mode="FV + Minima Potencia",
            ev_min_amps_a=8,
        ),
        cfg,
        OrchestratorState(),
    )
    assert plan_deg1.degraded is True
    assert any(
        a.target == "ev_mode" and a.value == TRYDAN_MODE_SOLAR_ONLY
        for a in plan_deg1.actions
    )
    plan_deg2, _ = evaluate(
        _snap(
            55,
            local_sample_time=T0,
            ev_mode="FV + Minima Potencia",
            ev_min_amps_a=6,
        ),
        cfg,
        st_deg,
    )
    assert plan_deg2.actions == ()

    # 4) Observing / per-load shadow never emits real actions or mutates mode/pause ownership.
    cfg_obs = _cfg(load_modes={"pool": "observing", "heater": "observing", "ev": "observing"})
    plan_obs, st_obs = evaluate(
        _snap(
            0,
            battery_soc=18.0,
            battery_power_w=500.0,
            grid_power_w=0.0,
            ev_charging=True,
            ev_power_w=1500.0,
            ev_mode="FV Exclusivo",
        ),
        cfg_obs,
        OrchestratorState(ev_deficit_since=T0 - timedelta(seconds=65)),
    )
    assert plan_obs.actions == ()
    assert any(
        a.target == "ev_pause" and a.action == "turn_on"
        for a in plan_obs.simulated_actions
    )
    assert st_obs.ev_pause_owned is False
    assert st_obs.ev_mode_requested is None

    # 5) Configured ev_grid_assist keeps Mode 2 running on brief import while EWMA >= floor.
    cfg_assist = _cfg(ev_grid_assist_enabled=True, ev_grid_assist_block_p1=False)
    st_assist = OrchestratorState(
        ev_started_at=T0 - timedelta(minutes=10),
        ev_surplus_ewma_w=1150.0,
        ev_surplus_ewma_at=T0 - timedelta(seconds=10),
    )
    plan_assist, _ = evaluate(
        _snap(
            0,
            battery_soc=50.0,
            battery_power_w=0.0,
            grid_power_w=320.0,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_current_a=6.0,
            ev_min_amps_a=6,
            ev_mode="FV + Minima Potencia",
        ),
        cfg_assist,
        st_assist,
    )
    assert plan_assist.actions == ()
    assert plan_assist.ev_grid_assist_status == "active"


def test_pause_no_spam_during_confirm_and_resume_failure_respects_min_stop() -> None:
    """Avoid rapid pause turn_on spam during 30 s confirm and back off on failed resume."""
    cfg = _cfg(ev_pause_confirm_seconds=30, ev_min_stop_seconds=180)
    st = OrchestratorState(
        ev_pause_owned=True,
        ev_pause_confirmed=False,
        ev_pause_requested_at=T0,
    )
    # At t=10 s, switch still reads False while confirming: do not re-emit turn_on.
    plan_wait, st = evaluate(
        _snap(
            10,
            battery_soc=18.0,
            battery_power_w=500.0,
            grid_power_w=0.0,
            ev_charging=True,
            ev_power_w=1500.0,
            ev_paused=False,
        ),
        cfg,
        st,
    )
    assert plan_wait.actions == ()
    assert "ev_pause_confirming" in plan_wait.reasons

    # Failed resume at t=35 s resets ev_stopped_at so it waits ev_min_stop_seconds before retry.
    st_res = OrchestratorState(
        ev_pause_owned=True,
        ev_pause_confirmed=True,
        ev_stopped_at=T0 - timedelta(minutes=10),
        ev_pause_resume_requested_at=T0,
    )
    plan_fail, st_res = evaluate(
        _snap(
            35,
            grid_power_w=-2500.0,
            battery_power_w=0.0,
            ev_paused=True,
            ev_charging=False,
            ev_power_w=0.0,
        ),
        cfg,
        st_res,
    )
    assert "ev_resume_failed" in plan_fail.reasons
    assert st_res.ev_stopped_at == T0 + timedelta(seconds=35)
    plan_hold, _ = evaluate(
        _snap(
            75,
            grid_power_w=-2500.0,
            battery_power_w=0.0,
            ev_paused=True,
            ev_charging=False,
            ev_power_w=0.0,
        ),
        cfg,
        st_res,
    )
    assert plan_hold.actions == ()
    assert plan_hold.ev_wait_reason == "min_stop"


@pytest.mark.skipif(
    importlib.util.find_spec("homeassistant") is None,
    reason="homeassistant package not installed",
)
async def test_coordinator_ev_mode_commit_rollback_and_persistence(monkeypatch) -> None:
    """Coordinator commits ev_mode_requested only on success, persists, and avoids resends."""
    from custom_components.hass_solar_orchestrator import coordinator as integration

    cur_now = T0
    monkeypatch.setattr(integration.dt_util, "utcnow", lambda: cur_now)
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
        entry_id="trydan_dev3",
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
            CONF_EV_PAUSE_SWITCH_ENTITY: "switch.ev_pause",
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
    coord.config.settling_lock_seconds = 0
    coord.config.step_up_hold_seconds = 0
    coord.config.mode = OperatingMode.AUTO_EV_MODULATED
    coord.config.load_modes["ev"] = "active"
    coord.runtime_state.ev_step_up_since = T0 - timedelta(seconds=10)

    def report(eid: str, val: str, unit: str = "W") -> None:
        states[eid] = SimpleNamespace(
            state=val, attributes={"unit_of_measurement": unit}, last_reported=cur_now
        )

    report("sensor.solar", "3000")
    report("sensor.load", "500")
    report("sensor.grid", "-2500")
    report("sensor.bat_pwr", "0")
    report("sensor.bat_soc", "50", "%")
    report("binary_sensor.ev_conn", "on", "")
    report("binary_sensor.ev_chg", "off", "")
    report("sensor.ev_pwr", "0")
    report("number.ev_min_a", "6", "A")
    report("sensor.ev_mode", "FV Exclusivo", "")
    report("switch.ev_pause", "off", "")

    # Failed rest_command call must NOT mark ev_mode_requested pending.
    hass.services.async_call.side_effect = RuntimeError("timeout")
    await coord._async_update_data()
    assert hass.services.async_call.await_count == 2  # attempted ev_min_amps + ev_mode
    assert coord.runtime_state.ev_mode_requested is None
    assert coord.runtime_state.ev_mode_requested_at is None

    # Re-arm hold on tick +10 s, then retry succeeds at +20 s and marks Mode 2 pending.
    hass.services.async_call.side_effect = None
    hass.services.async_call.reset_mock()
    for offset_s in (10, 20):
        cur_now = T0 + timedelta(seconds=offset_s)
        for eid in list(states):
            states[eid] = SimpleNamespace(
                state=states[eid].state,
                attributes=states[eid].attributes,
                last_reported=cur_now,
            )
        await coord._async_update_data()
    assert coord.runtime_state.ev_mode_requested == TRYDAN_MODE_MODULATED
    assert coord.runtime_state.ev_mode_requested_at == T0 + timedelta(seconds=20)
    assert hass.services.async_call.await_count == 2  # ev_min_amps + ev_mode

    # 20 s later still reporting FV Exclusivo -> no resend during 60 s mode latency.
    hass.services.async_call.reset_mock()
    cur_now = T0 + timedelta(seconds=40)
    for eid in list(states):
        states[eid] = SimpleNamespace(
            state=states[eid].state,
            attributes=states[eid].attributes,
            last_reported=cur_now,
        )
    await coord._async_update_data()
    hass.services.async_call.assert_not_awaited()

    # Persist & restore preserves ev_mode_requested and ev_mode_requested_at.
    await coord.async_save_state()
    coord2 = integration.SolarOrchestratorCoordinator(hass, entry)
    coord2._store = coord._store
    await coord2.async_load_state()
    assert coord2.runtime_state.ev_mode_requested == TRYDAN_MODE_MODULATED
    assert coord2.runtime_state.ev_mode_requested_at == T0 + timedelta(seconds=20)
