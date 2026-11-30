"""Tests for EV grid assist ('apoyo de red') algorithm, guards, persistence, and options."""

from __future__ import annotations

import importlib.util
import math
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.hass_solar_orchestrator.const import (
    CONF_EV_GRID_ASSIST_BLOCK_P1,
    CONF_EV_GRID_ASSIST_ENABLED,
    CONF_EV_GRID_ASSIST_FALLING_W_PER_MIN,
    CONF_EV_GRID_ASSIST_MAX_FRACTION,
    CONF_EV_GRID_ASSIST_MAX_PRICE_EUR,
    CONF_EV_GRID_ASSIST_MAX_STARTS_PER_HOUR,
    CONF_EV_GRID_ASSIST_SESSION_WH,
    CONF_EV_GRID_ASSIST_STOP_AFTER_SECONDS,
    CONF_EV_GRID_ASSIST_SUNSET_GUARD_MINUTES,
    CONF_EV_GRID_ASSIST_TAU_SECONDS,
    CONF_EVAL_INTERVAL_SECONDS,
    CONF_GRID_POWER_ENTITY,
    CONF_IMPORT_SHED_THRESHOLD_W,
    CONF_SOLAR_POWER_ENTITY,
    CONF_STALE_TIMEOUT_SECONDS,
    OperatingMode,
)
from custom_components.hass_solar_orchestrator.engine import (
    TRYDAN_MODE_MODULATED,
    TRYDAN_MODE_SOLAR_ONLY,
    evaluate,
)
from custom_components.hass_solar_orchestrator.models import (
    CONF_POOL_SEASON_ENABLED,
    CONF_POOL_SEASON_END,
    CONF_POOL_SEASON_START,
    EnergySnapshot,
    OrchestratorConfig,
    OrchestratorState,
)

# Saturday 2026-06-13 12:00 UTC (weekend -> P3 in manual_20td, never P1)
BASE_NOW = datetime(2026, 6, 13, 12, 0, tzinfo=UTC)


def _snap(
    now: datetime,
    *,
    solar_w: float = 2000.0,
    grid_w: float = -1800.0,
    bat_w: float = 0.0,
    bat_soc: float = 80.0,
    ev_connected: bool = True,
    ev_charging: bool = False,
    ev_power_w: float = 0.0,
    ev_current_a: float = 0.0,
    ev_min_amps_a: int = 6,
    ev_mode: str = "FV Exclusivo",
    ev_soc: float = 50.0,
    tariff_period: str | None = None,
    tariff_price_eur: float | None = None,
    next_sunset: datetime | None = None,
    stale_local: bool = False,
    stale_ev: bool = False,
) -> EnergySnapshot:
    local_ts = now - timedelta(seconds=120) if stale_local else now
    ev_ts = now - timedelta(seconds=120) if stale_ev else now
    return EnergySnapshot(
        now=now,
        calendar_timezone=UTC,
        solar_power_w=solar_w,
        load_power_w=max(0.0, solar_w + grid_w - ev_power_w),
        grid_power_w=grid_w,
        battery_power_w=bat_w,
        battery_soc=bat_soc,
        local_sample_time=local_ts,
        solar_sample_time=local_ts,
        battery_sample_time=local_ts,
        ev_sample_time=ev_ts,
        ev_connected=ev_connected,
        ev_charging=ev_charging,
        ev_power_w=ev_power_w,
        ev_current_a=ev_current_a,
        ev_min_amps_a=ev_min_amps_a,
        ev_mode=ev_mode,
        ev_soc=ev_soc,
        tariff_period=tariff_period,
        tariff_price_eur=tariff_price_eur,
        next_sunset=next_sunset,
    )


def _cfg(**overrides: object) -> OrchestratorConfig:
    defaults: dict[str, object] = {
        "mode": OperatingMode.AUTO_EV_MODULATED,
        "load_modes": {"pool": "active", "heater": "active", "ev": "active"},
        "heater_enabled": False,
        "pool_enabled": False,
        "boot_grace_seconds": 0,
        "settling_lock_seconds": 0,
        "settle_seconds": 10,
        "step_up_hold_seconds": 20,
        "ev_min_run_seconds": 180,
        "ev_min_stop_seconds": 180,
        "ev_grid_assist_enabled": True,
    }
    defaults.update(overrides)
    return OrchestratorConfig(**defaults)  # type: ignore[arg-type]


def _sim_oscillating_profile(*, assist_enabled: bool) -> tuple[int, int]:
    """Simulate a 1.2-1.5 kW oscillating solar surplus profile."""
    cfg = _cfg(
        ev_grid_assist_enabled=assist_enabled,
        nominal_voltage_v=230.0,
        ev_start_amps=6,
        ev_max_start_amps=6,
        step_up_margin_w=100.0,
        import_shed_threshold_w=150.0,
        step_up_hold_seconds=10,
        ev_min_run_seconds=60,
        ev_min_stop_seconds=60,
    )
    state = OrchestratorState()
    in_mod = False
    charging = False
    amps = 6
    starts = 0
    pauses = 0

    # 20 minutes at 10s ticks (120 ticks):
    # Oscillate strictly between 1200 W and 1500 W (120s at 1500 W, 120s at 1200 W)
    for idx in range(120):
        now = BASE_NOW + timedelta(seconds=idx * 10)
        avail_solar_w = 1500.0 if (idx // 12) % 2 == 0 else 1200.0

        ev_power_w = amps * cfg.nominal_voltage_v if (in_mod and charging) else 0.0
        grid_w = ev_power_w - avail_solar_w
        snap = _snap(
            now,
            solar_w=avail_solar_w + 400.0,
            grid_w=grid_w,
            ev_charging=charging,
            ev_power_w=ev_power_w,
            ev_current_a=float(amps) if charging else 0.0,
            ev_min_amps_a=amps,
            ev_mode="FV + Minima Potencia" if in_mod else "FV Exclusivo",
        )
        plan, state = evaluate(snap, cfg, state)
        for act in plan.actions:
            if act.target == "ev_mode" and act.value == TRYDAN_MODE_MODULATED:
                in_mod = True
                charging = True
                starts += 1
            elif act.target == "ev_mode" and act.value == TRYDAN_MODE_SOLAR_ONLY:
                in_mod = False
                charging = False
                pauses += 1
            elif act.target == "ev_min_amps" and act.value is not None:
                amps = int(act.value)
    return starts, pauses


def test_oscillating_surplus_avoids_cycling_when_enabled() -> None:
    """1.2-1.5 kW oscillating surplus has 1 start and 0 pauses with assist vs cycling disabled."""
    starts_on, pauses_on = _sim_oscillating_profile(assist_enabled=True)
    starts_off, pauses_off = _sim_oscillating_profile(assist_enabled=False)

    assert starts_on == 1
    assert pauses_on == 0
    assert starts_off >= 3
    assert pauses_off >= 2


def test_ewma_irregular_intervals_and_resets() -> None:
    """EWMA uses 1 - exp(-dt/tau) for irregular ticks and resets on disconnect/stale."""
    cfg = _cfg(ev_grid_assist_tau_seconds=300)
    state = OrchestratorState()

    # Tick 0: initialize EWMA at 1200 W
    t0 = BASE_NOW
    _, state = evaluate(_snap(t0, grid_w=-1200.0), cfg, state)
    assert state.ev_surplus_ewma_w == pytest.approx(1200.0)

    # Tick 1: 45s later, surplus = 900 W
    t1 = t0 + timedelta(seconds=45)
    alpha1 = 1.0 - math.exp(-45.0 / 300.0)
    expected1 = 1200.0 + alpha1 * (900.0 - 1200.0)
    _, state = evaluate(_snap(t1, grid_w=-900.0), cfg, state)
    assert state.ev_surplus_ewma_w == pytest.approx(expected1, rel=1e-4)

    # Tick 2: 120s later, surplus = 1500 W
    t2 = t1 + timedelta(seconds=120)
    alpha2 = 1.0 - math.exp(-120.0 / 300.0)
    expected2 = expected1 + alpha2 * (1500.0 - expected1)
    _, state = evaluate(_snap(t2, grid_w=-1500.0), cfg, state)
    assert state.ev_surplus_ewma_w == pytest.approx(expected2, rel=1e-4)

    # Stale sample resets EWMA
    t3 = t2 + timedelta(seconds=10)
    _, state = evaluate(_snap(t3, grid_w=-1500.0, stale_ev=True), cfg, state)
    assert state.ev_surplus_ewma_w is None
    assert state.ev_surplus_ewma_at is None

    # Re-initialize then disconnect resets EWMA
    t4 = t3 + timedelta(seconds=10)
    _, state = evaluate(_snap(t4, grid_w=-1100.0), cfg, state)
    assert state.ev_surplus_ewma_w == pytest.approx(1100.0)
    t5 = t4 + timedelta(seconds=10)
    _, state = evaluate(_snap(t5, grid_w=-1100.0, ev_connected=False), cfg, state)
    assert state.ev_surplus_ewma_w is None


def test_start_unchanged_and_no_step_up_on_assist() -> None:
    """Start still requires full solar start power, and step-up above 6A is surplus-only."""
    cfg = _cfg(ev_grid_assist_enabled=True)
    state = OrchestratorState()

    # Surplus 1500 W (< 7*222 + 150 = 1704 W): never starts on grid assist
    for i in range(6):
        snap = _snap(BASE_NOW + timedelta(seconds=i * 10), grid_w=-1500.0)
        plan, state = evaluate(snap, cfg, state)
        assert not any(
            a.target == "ev_mode" and a.value == TRYDAN_MODE_MODULATED for a in plan.actions
        )

    # Already charging at 6 A (1332 W) with 200 W grid import (1132 W solar):
    # stays at 6 A with assist, never steps up to 7 A.
    state = OrchestratorState(
        ev_started_at=BASE_NOW - timedelta(minutes=5),
        ev_surplus_ewma_w=1132.0,
        ev_surplus_ewma_at=BASE_NOW - timedelta(seconds=10),
    )
    for i in range(5):
        plan, state = evaluate(
            _snap(
                BASE_NOW + timedelta(seconds=i * 10),
                grid_w=200.0,
                ev_charging=True,
                ev_power_w=1332.0,
                ev_current_a=6.0,
                ev_min_amps_a=6,
                ev_mode="FV + Minima Potencia",
            ),
            cfg,
            state,
        )
        assert plan.recommended_ev_amps == 6
        assert not any(a.target == "ev_min_amps" and a.value == 7 for a in plan.actions)


def test_keep_and_stop_after_sustained_low_average() -> None:
    """Keeps at 6A while EWMA >= keep threshold; stops after stop_after_seconds below it."""
    cfg = _cfg(
        ev_grid_assist_tau_seconds=60,
        ev_grid_assist_stop_after_seconds=180,
        ev_min_run_seconds=180,
    )
    # P_min = 1332 W, keep_threshold = 1332 * 0.70 = 932.4 W
    state = OrchestratorState(
        ev_started_at=BASE_NOW - timedelta(minutes=10),
        ev_surplus_ewma_w=950.0,
        ev_surplus_ewma_at=BASE_NOW - timedelta(seconds=10),
    )

    # Solar drops to 850 W (grid import = 482 W > 300 W, but EWMA still drops gradually)
    paused = False
    pause_time: datetime | None = None
    for i in range(30):
        now = BASE_NOW + timedelta(seconds=i * 10)
        plan, state = evaluate(
            _snap(
                now,
                grid_w=482.0,  # 1332 - 850
                ev_charging=True,
                ev_power_w=1332.0,
                ev_current_a=6.0,
                ev_min_amps_a=6,
                ev_mode="FV + Minima Potencia",
            ),
            cfg,
            state,
        )
        if any(a.target == "ev_mode" and a.value == TRYDAN_MODE_SOLAR_ONLY for a in plan.actions):
            paused = True
            pause_time = now
            assert "ev_grid_assist_stop_low_avg" in plan.reasons
            break

    assert paused
    assert pause_time is not None
    # Must have waited at least 180s after EWMA crossed below 932.4 W
    assert (pause_time - BASE_NOW).total_seconds() >= 180


def test_p1_tariff_and_max_price_guards() -> None:
    """Assist is blocked during P1 (manual_20td and sensor period) and above max_price_eur."""
    # Monday 11:00 UTC -> P1 in manual_20td
    p1_time = datetime(2026, 6, 15, 11, 0, tzinfo=UTC)
    cfg = _cfg(tariff_mode="manual_20td", ev_grid_assist_block_p1=True)
    state = OrchestratorState(
        ev_started_at=p1_time - timedelta(minutes=10),
        ev_surplus_ewma_w=1100.0,
        ev_surplus_ewma_at=p1_time - timedelta(seconds=10),
    )
    plan, _ = evaluate(
        _snap(
            p1_time,
            grid_w=350.0,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_current_a=6.0,
            ev_min_amps_a=6,
            ev_mode="FV + Minima Potencia",
        ),
        cfg,
        state,
    )
    assert "ev_grid_assist_blocked:p1" in plan.reasons
    assert any(a.target == "ev_mode" and a.value == TRYDAN_MODE_SOLAR_ONLY for a in plan.actions)

    # Sensor mode with tariff_period == "P1"
    cfg_sensor = _cfg(tariff_mode="sensor", ev_grid_assist_block_p1=True)
    plan_s, _ = evaluate(
        _snap(
            BASE_NOW,
            grid_w=350.0,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_current_a=6.0,
            ev_min_amps_a=6,
            ev_mode="FV + Minima Potencia",
            tariff_period="P1",
        ),
        cfg_sensor,
        state,
    )
    assert "ev_grid_assist_blocked:p1" in plan_s.reasons

    # Price cap in sensor mode
    cfg_price = _cfg(
        tariff_mode="sensor", ev_grid_assist_block_p1=False, ev_grid_assist_max_price_eur=0.15
    )
    plan_p, _ = evaluate(
        _snap(
            BASE_NOW,
            grid_w=350.0,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_current_a=6.0,
            ev_min_amps_a=6,
            ev_mode="FV + Minima Potencia",
            tariff_price_eur=0.22,
        ),
        cfg_price,
        state,
    )
    assert "ev_grid_assist_blocked:price" in plan_p.reasons


def test_battery_discharge_never_used_for_assist() -> None:
    """House battery discharge blocks assist and counts as import."""
    cfg = _cfg()
    state = OrchestratorState(
        ev_started_at=BASE_NOW - timedelta(minutes=10),
        ev_surplus_ewma_w=1100.0,
        ev_surplus_ewma_at=BASE_NOW - timedelta(seconds=10),
    )
    plan, _ = evaluate(
        _snap(
            BASE_NOW,
            grid_w=0.0,
            bat_w=350.0,  # Battery discharging 350 W (> battery_discharge_shed_w=100)
            ev_charging=True,
            ev_power_w=1332.0,
            ev_current_a=6.0,
            ev_min_amps_a=6,
            ev_mode="FV + Minima Potencia",
        ),
        cfg,
        state,
    )
    assert "ev_grid_assist_blocked:battery" in plan.reasons
    assert any(a.target == "ev_mode" and a.value == TRYDAN_MODE_SOLAR_ONLY for a in plan.actions)


def test_falling_trend_and_sunset_guards() -> None:
    """Falling solar trend or proximity to sunset blocks assist."""
    cfg = _cfg(ev_grid_assist_falling_w_per_min=50.0, ev_grid_assist_sunset_guard_minutes=45)
    state_falling = OrchestratorState(
        ev_started_at=BASE_NOW - timedelta(minutes=10),
        ev_surplus_ewma_w=1100.0,
        ev_surplus_ewma_at=BASE_NOW - timedelta(seconds=10),
        ev_surplus_trend_w_per_min=-80.0,
    )
    plan_f, _ = evaluate(
        _snap(
            BASE_NOW,
            grid_w=350.0,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_current_a=6.0,
            ev_min_amps_a=6,
            ev_mode="FV + Minima Potencia",
        ),
        cfg,
        state_falling,
    )
    assert "ev_grid_assist_blocked:falling" in plan_f.reasons

    # Sunset in 30 minutes (< 45 min guard)
    state_sunset = OrchestratorState(
        ev_started_at=BASE_NOW - timedelta(minutes=10),
        ev_surplus_ewma_w=1100.0,
        ev_surplus_ewma_at=BASE_NOW - timedelta(seconds=10),
    )
    plan_s, _ = evaluate(
        _snap(
            BASE_NOW,
            grid_w=350.0,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_current_a=6.0,
            ev_min_amps_a=6,
            ev_mode="FV + Minima Potencia",
            next_sunset=BASE_NOW + timedelta(minutes=30),
        ),
        cfg,
        state_sunset,
    )
    assert "ev_grid_assist_blocked:sunset" in plan_s.reasons


def test_session_energy_budget_stops_when_exceeded() -> None:
    """When ev_grid_assist_session_wh > 0 and exceeded, assist stops."""
    cfg = _cfg(ev_grid_assist_session_wh=10.0)
    state = OrchestratorState(
        ev_started_at=BASE_NOW - timedelta(minutes=10),
        ev_surplus_ewma_w=1100.0,
        ev_surplus_ewma_at=BASE_NOW - timedelta(seconds=120),
        ev_grid_assist_last_tick=BASE_NOW - timedelta(seconds=120),
        ev_grid_assist_session_wh=9.0,
    )
    # 120s at 350W = 11.67 Wh -> session_wh becomes 20.67 > 10.0
    plan, next_state = evaluate(
        _snap(
            BASE_NOW,
            grid_w=350.0,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_current_a=6.0,
            ev_min_amps_a=6,
            ev_mode="FV + Minima Potencia",
        ),
        cfg,
        state,
    )
    assert next_state.ev_grid_assist_session_wh > 10.0
    assert "ev_grid_assist_blocked:budget" in plan.reasons
    assert any(a.target == "ev_mode" and a.value == TRYDAN_MODE_SOLAR_ONLY for a in plan.actions)


def test_adaptive_anti_cycling_and_midnight_reset() -> None:
    """More than max_starts_per_hour raises start margin by 1 A until local midnight."""
    cfg = _cfg(ev_grid_assist_max_starts_per_hour=3, step_up_hold_seconds=0)
    state = OrchestratorState(
        ev_start_timestamps=[
            BASE_NOW - timedelta(minutes=40),
            BASE_NOW - timedelta(minutes=30),
            BASE_NOW - timedelta(minutes=20),
        ],
        ev_assist_last_day=BASE_NOW.date().isoformat(),
    )
    # 4th start in 1 hour -> ev_extra_start_margin_amps becomes 1
    _, state = evaluate(_snap(BASE_NOW, grid_w=-1800.0), cfg, state)
    plan, state = evaluate(_snap(BASE_NOW + timedelta(seconds=1), grid_w=-1800.0), cfg, state)
    assert any(a.target == "ev_mode" and a.value == TRYDAN_MODE_MODULATED for a in plan.actions)
    assert state.ev_extra_start_margin_amps == 1
    assert plan.ev_extra_start_margin_amps == 1

    # Now stopped: 1800 W surplus is enough for normal start (7*222+150=1704 W),
    # but NOT for raised start (8*222+150=1926 W).
    t_later = BASE_NOW + timedelta(minutes=10)
    _, state = evaluate(_snap(t_later, grid_w=-1800.0), cfg, state)
    plan2, state = evaluate(_snap(t_later + timedelta(seconds=1), grid_w=-1800.0), cfg, state)
    assert not any(
        a.target == "ev_mode" and a.value == TRYDAN_MODE_MODULATED for a in plan2.actions
    )

    # Next day after midnight: margin resets to 0
    next_day = datetime(2026, 6, 14, 10, 0, tzinfo=UTC)
    _, state = evaluate(_snap(next_day, grid_w=-1800.0), cfg, state)
    plan3, state = evaluate(_snap(next_day + timedelta(seconds=1), grid_w=-1800.0), cfg, state)
    assert state.ev_extra_start_margin_amps == 0
    assert any(a.target == "ev_mode" and a.value == TRYDAN_MODE_MODULATED for a in plan3.actions)


def test_icp_overload_cuts_immediately_even_with_assist() -> None:
    """Real ICP overload bypasses assist and ev_min_run_seconds to cut immediately."""
    cfg = _cfg(contracted_power_w=5750.0, icp_margin_w=500.0, ev_min_run_seconds=180)
    state = OrchestratorState(
        ev_started_at=BASE_NOW - timedelta(seconds=20),  # within min_run_seconds
        ev_surplus_ewma_w=1100.0,
        ev_surplus_ewma_at=BASE_NOW - timedelta(seconds=10),
    )
    plan, _ = evaluate(
        _snap(
            BASE_NOW,
            grid_w=5400.0,  # > 5750 - 500 = 5250 W
            ev_charging=True,
            ev_power_w=1332.0,
            ev_current_a=6.0,
            ev_min_amps_a=6,
            ev_mode="FV + Minima Potencia",
        ),
        cfg,
        state,
    )
    assert any(a.target == "ev_mode" and a.value == TRYDAN_MODE_SOLAR_ONLY for a in plan.actions)


def test_disabled_flag_preserves_legacy_behaviour() -> None:
    """With ev_grid_assist_enabled=False, import above threshold pauses as in legacy."""
    cfg = _cfg(ev_grid_assist_enabled=False)
    state = OrchestratorState(ev_started_at=BASE_NOW - timedelta(minutes=10))
    plan, _ = evaluate(
        _snap(
            BASE_NOW,
            grid_w=350.0,
            ev_charging=True,
            ev_power_w=1332.0,
            ev_current_a=6.0,
            ev_min_amps_a=6,
            ev_mode="FV + Minima Potencia",
        ),
        cfg,
        state,
    )
    assert plan.ev_grid_assist_w == 0.0
    assert any(a.target == "ev_mode" and a.value == TRYDAN_MODE_SOLAR_ONLY for a in plan.actions)


@pytest.mark.skipif(
    importlib.util.find_spec("homeassistant") is None,
    reason="homeassistant package not installed",
)
async def test_coordinator_persists_and_restores_ewma_and_assist_state(monkeypatch) -> None:
    """Coordinator persists and restores EWMA, trend, Wh counters, and start timestamps."""
    from custom_components.hass_solar_orchestrator import coordinator as integration

    monkeypatch.setattr(integration.dt_util, "utcnow", lambda: BASE_NOW)
    monkeypatch.setattr(integration, "Store", MagicMock())
    monkeypatch.setattr(
        integration.DataUpdateCoordinator,
        "__init__",
        lambda self, hass, *args, **kwargs: setattr(self, "hass", hass),
    )

    hass = MagicMock()
    hass.states.get.return_value = None
    hass.states.async_all.return_value = []
    entry = SimpleNamespace(
        entry_id="test_assist",
        data={CONF_GRID_POWER_ENTITY: "sensor.grid", CONF_SOLAR_POWER_ENTITY: "sensor.solar"},
        options={CONF_EV_GRID_ASSIST_ENABLED: True},
    )
    coord = integration.SolarOrchestratorCoordinator(hass, entry)
    stored: dict[str, object] = {}

    async def fake_save(payload: dict[str, object]) -> None:
        stored.clear()
        stored.update(payload)

    coord._store = MagicMock()
    coord._store.async_save = AsyncMock(side_effect=fake_save)
    coord._store.async_load = AsyncMock(side_effect=lambda: dict(stored))

    coord.runtime_state.ev_surplus_ewma_w = 1125.5
    coord.runtime_state.ev_surplus_ewma_at = BASE_NOW - timedelta(seconds=15)
    coord.runtime_state.ev_surplus_trend_w_per_min = -12.3
    coord.runtime_state.ev_grid_assist_session_wh = 42.0
    coord.runtime_state.ev_grid_assist_today_wh = 120.5
    coord.runtime_state.ev_solar_today_wh = 880.0
    coord.runtime_state.ev_total_today_wh = 1000.5
    coord.runtime_state.ev_assist_last_day = BASE_NOW.date().isoformat()
    coord.runtime_state.ev_start_timestamps = [BASE_NOW - timedelta(minutes=10)]
    coord.runtime_state.ev_extra_start_margin_amps = 1

    await coord.async_save_state()

    coord2 = integration.SolarOrchestratorCoordinator(hass, entry)
    coord2._store = coord._store
    await coord2.async_load_state()

    assert coord2.runtime_state.ev_surplus_ewma_w == pytest.approx(1125.5)
    assert coord2.runtime_state.ev_surplus_ewma_at == BASE_NOW - timedelta(seconds=15)
    assert coord2.runtime_state.ev_surplus_trend_w_per_min == pytest.approx(-12.3)
    assert coord2.runtime_state.ev_grid_assist_session_wh == pytest.approx(42.0)
    assert coord2.runtime_state.ev_grid_assist_today_wh == pytest.approx(120.5)
    assert coord2.runtime_state.ev_extra_start_margin_amps == 1
    assert coord2.runtime_state.ev_start_timestamps == [BASE_NOW - timedelta(minutes=10)]


@pytest.mark.skipif(
    importlib.util.find_spec("homeassistant") is None,
    reason="homeassistant package not installed",
)
async def test_options_flow_validates_ev_grid_assist_bounds() -> None:
    """Options flow validates EV grid assist parameters and persists valid updates."""
    from custom_components.hass_solar_orchestrator.config_flow import SolarOrchestratorOptionsFlow

    entry = SimpleNamespace(
        entry_id="test_opt",
        data={},
        options={
            CONF_EVAL_INTERVAL_SECONDS: 10,
            CONF_STALE_TIMEOUT_SECONDS: 30,
            CONF_IMPORT_SHED_THRESHOLD_W: 300.0,
            CONF_POOL_SEASON_ENABLED: False,
            CONF_POOL_SEASON_START: "05-01",
            CONF_POOL_SEASON_END: "09-30",
        },
    )
    opt_flow = SolarOrchestratorOptionsFlow()
    with patch.object(SolarOrchestratorOptionsFlow, "config_entry", new=entry, create=True):
        base_payload = {
            CONF_EVAL_INTERVAL_SECONDS: 10,
            CONF_STALE_TIMEOUT_SECONDS: 30,
            "heater_start_export_w": 1150,
            "pool_start_export_w": 1050,
            CONF_IMPORT_SHED_THRESHOLD_W: 300,
            CONF_POOL_SEASON_ENABLED: False,
            CONF_POOL_SEASON_START: "05-01",
            CONF_POOL_SEASON_END: "09-30",
            CONF_EV_GRID_ASSIST_ENABLED: True,
            CONF_EV_GRID_ASSIST_MAX_FRACTION: 0.30,
            CONF_EV_GRID_ASSIST_TAU_SECONDS: 300,
            CONF_EV_GRID_ASSIST_STOP_AFTER_SECONDS: 180,
            CONF_EV_GRID_ASSIST_SESSION_WH: 0,
            CONF_EV_GRID_ASSIST_BLOCK_P1: True,
            CONF_EV_GRID_ASSIST_MAX_PRICE_EUR: 0.0,
            CONF_EV_GRID_ASSIST_FALLING_W_PER_MIN: 50.0,
            CONF_EV_GRID_ASSIST_SUNSET_GUARD_MINUTES: 45,
            CONF_EV_GRID_ASSIST_MAX_STARTS_PER_HOUR: 3,
        }

        bad = await opt_flow.async_step_init(
            {
                **base_payload,
                CONF_EV_GRID_ASSIST_MAX_FRACTION: 0.75,
                CONF_EV_GRID_ASSIST_TAU_SECONDS: 20,
            }
        )
        assert bad["type"] == "form"
        assert bad["errors"][CONF_EV_GRID_ASSIST_MAX_FRACTION] == "out_of_range"
        assert bad["errors"][CONF_EV_GRID_ASSIST_TAU_SECONDS] == "out_of_range"

        good = await opt_flow.async_step_init(base_payload)
        assert good["type"] == "create_entry"
        assert good["data"][CONF_EV_GRID_ASSIST_ENABLED] is True
        assert good["data"][CONF_EV_GRID_ASSIST_MAX_PRICE_EUR] is None


def _sim_cloud_dips(**overrides: object) -> tuple[int, int]:
    """One hour, 10 s ticks: 1850 W for the EV with a 3 min cloud to 1050 W every 8 min."""
    cfg = _cfg(
        nominal_voltage_v=230.0,
        step_up_margin_w=100.0,
        import_shed_threshold_w=150.0,
        **overrides,
    )
    state = OrchestratorState()
    in_mod = charging = False
    amps = 6
    starts = pauses = 0
    for idx in range(360):
        now = BASE_NOW + timedelta(seconds=idx * 10)
        solar = 1050.0 if 120 <= (idx * 10) % 480 < 300 else 1850.0
        ev_w = amps * 230.0 if (in_mod and charging) else 0.0
        snap = _snap(
            now,
            solar_w=solar + 400.0,
            grid_w=ev_w - solar,
            ev_charging=charging,
            ev_power_w=ev_w,
            ev_current_a=float(amps) if charging else 0.0,
            ev_min_amps_a=amps,
            ev_mode="FV + Minima Potencia" if in_mod else "FV Exclusivo",
        )
        plan, state = evaluate(snap, cfg, state)
        for act in plan.actions:
            if act.target == "ev_mode" and act.value == TRYDAN_MODE_MODULATED:
                in_mod = charging = True
                starts += 1
            elif act.target == "ev_mode" and act.value == TRYDAN_MODE_SOLAR_ONLY:
                in_mod = charging = False
                pauses += 1
            elif act.target == "ev_min_amps" and act.value is not None:
                amps = int(act.value)
    return starts, pauses


def test_passing_clouds_are_bridged_with_default_guards() -> None:
    """Regression: the default trend guard must not mistake a passing cloud for dusk."""
    assert _sim_cloud_dips() == (1, 0)
    starts_off, pauses_off = _sim_cloud_dips(ev_grid_assist_enabled=False)
    assert starts_off >= 6 and pauses_off >= 6


@pytest.mark.skipif(
    importlib.util.find_spec("homeassistant") is None,
    reason="homeassistant package not installed",
)
async def test_options_form_defaults_pass_their_own_selectors() -> None:
    """Every default the options form shows must be submittable as-is.

    Regression: the falling-threshold selector had min=10 while its default and
    documented "disabled" value is 0, so the form could never be saved.
    """
    from custom_components.hass_solar_orchestrator.config_flow import SolarOrchestratorOptionsFlow

    entry = SimpleNamespace(entry_id="defaults", data={}, options={})
    opt_flow = SolarOrchestratorOptionsFlow()
    with patch.object(SolarOrchestratorOptionsFlow, "config_entry", new=entry, create=True):
        form = await opt_flow.async_step_init()
    schema = form["data_schema"]
    defaults = {}
    for marker in schema.schema:
        default = marker.default() if callable(marker.default) else None
        if default is not None:
            defaults[str(marker)] = default
    schema(defaults)  # raises vol.Invalid if any default violates its selector
