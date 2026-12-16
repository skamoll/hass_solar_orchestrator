"""Pure deterministic decision engine for Solar Excess Orchestrator."""

from __future__ import annotations

import math
import re
from dataclasses import replace
from datetime import datetime, timedelta

from .const import (
    BATTERY_GRID_CHARGE_THRESHOLD_W,
    CLOUD_POCKET_DAILY_MAX_KWH,
    CLOUD_POCKET_EPISODE_MAX_KWH,
    CLOUD_POCKET_EPISODE_MAX_SECONDS,
    EV_GRID_ASSIST_NOISE_TOLERANCE_W,
    FORBIDDEN_ENTITY_PATTERNS,
    HEATER_IDLE_ACTIVE_MIN_W,
    HEATER_IDLE_EXIT_W,
    HEATER_IDLE_HOLD_SECONDS,
    HEATER_IDLE_THRESHOLD_W,
    SHOWER_DELTA_L_60S,
    SHOWER_DELTA_T_C,
    SHOWER_FLOW_HOLD_SECONDS,
    SHOWER_FLOW_THRESHOLD_L_MIN,
    SHOWER_VETO_COOLDOWN_MINUTES,
    SHOWER_VETO_MAX_MINUTES,
    GlobalTrafficLight,
    OperatingMode,
    ProfileName,
    SafetyState,
    TelemetrySource,
)
from .models import (
    AlertItem,
    DispatchPlan,
    EnergySnapshot,
    EvCommitmentStatus,
    FlexLoadStatus,
    LoadAction,
    OrchestratorConfig,
    OrchestratorState,
    is_pool_in_season,
)

TRYDAN_MODE_MODULATED = 2  # FV + Minima Potencia
TRYDAN_MODE_SOLAR_ONLY = 3  # FV Exclusivo (autonomous safe fallback)
_FORBIDDEN_REGEXES = tuple(re.compile(p, re.IGNORECASE) for p in FORBIDDEN_ENTITY_PATTERNS)
_FLEX_LOADS: tuple[str, ...] = ("ev", "heater", "pool")
_BAD_WEATHER_CONDITIONS = frozenset({"rainy", "pouring", "lightning-rainy", "snowy"})


class SecurityDenylistViolation(Exception):
    """Raised if an action ever targets a forbidden critical entity."""


def is_forbidden_entity(entity_id: str) -> bool:
    """Return True if entity_id matches the immutable anti-cut Denylist."""
    return any(rx.match(entity_id) for rx in _FORBIDDEN_REGEXES)


def compute_voltage(snapshot: EnergySnapshot, config: OrchestratorConfig) -> float:
    """Estimate real AC voltage from Trydan readings with safe nominal fallback."""
    if (
        _is_ev_fresh(snapshot, config)
        and snapshot.ev_power_w > 1000.0
        and snapshot.ev_current_a >= 6.0
    ):
        est = snapshot.ev_power_w / snapshot.ev_current_a
        if 180.0 < est < 255.0:
            return est
    return config.nominal_voltage_v


def _is_battery_power_reliable(snapshot: EnergySnapshot, config: OrchestratorConfig) -> bool:
    """Return True if battery power telemetry is present, valid, and fresh."""
    if snapshot.battery_sensor_invalid or snapshot.battery_power_w is None:
        return False
    if snapshot.battery_sample_time is not None:
        age = (snapshot.now - snapshot.battery_sample_time).total_seconds()
        return 0.0 <= age <= config.stale_timeout_seconds
    return True


def _is_battery_soc_reliable(snapshot: EnergySnapshot, config: OrchestratorConfig) -> bool:
    """Return True if battery SoC telemetry is present, valid, and fresh."""
    if snapshot.battery_sensor_invalid or snapshot.battery_soc is None:
        return False
    sample_ts = snapshot.battery_soc_sample_time or snapshot.battery_sample_time
    if sample_ts is not None:
        age = (snapshot.now - sample_ts).total_seconds()
        return 0.0 <= age <= config.stale_timeout_seconds
    return True


def _battery_readings_reliable_for_increase(
    snapshot: EnergySnapshot, config: OrchestratorConfig
) -> bool:
    """Return True when battery readings needed for load increases are reliable.

    If a house has no battery configured/present, returns True so pure solar exports
    keep working. If a battery is configured or partially reported, missing or stale
    battery power/SoC readings block battery-dependent increases.
    """
    if snapshot.battery_sensor_invalid:
        return False
    if snapshot.battery_configured:
        return _is_battery_power_reliable(snapshot, config) and _is_battery_soc_reliable(
            snapshot, config
        )
    if snapshot.battery_power_w is not None and not _is_battery_soc_reliable(snapshot, config):
        return False
    if snapshot.battery_soc is not None and not _is_battery_power_reliable(snapshot, config):
        return False
    if snapshot.battery_sample_time is not None and not _is_battery_power_reliable(
        snapshot, config
    ):
        return False
    return snapshot.battery_soc_sample_time is None or _is_battery_soc_reliable(snapshot, config)


def _battery_grid_charge_w(snapshot: EnergySnapshot, config: OrchestratorConfig) -> float:
    """Return battery charging power drawn concurrently with grid import (W)."""
    if (
        not _is_battery_power_reliable(snapshot, config)
        or snapshot.battery_power_w is None
        or snapshot.battery_power_w >= 0.0
        or snapshot.grid_power_w is None
        or snapshot.grid_power_w <= 0.0
    ):
        return 0.0
    return min(-snapshot.battery_power_w, snapshot.grid_power_w)


def compute_usable_surplus_w(snapshot: EnergySnapshot, config: OrchestratorConfig) -> float:
    """Compute usable solar surplus (W) respecting house battery SoC floor.

    Positive grid_power_w means importing; negative means exporting.
    Negative battery_power_w means charging; positive means discharging.
    Never implicitly converts between usable SoC and total battery SoC, and never
    coerces missing/stale SoC or battery power into reclaimable surplus.
    """
    if snapshot.grid_power_w is None:
        return 0.0

    export_w = -snapshot.grid_power_w
    if not (
        _is_battery_power_reliable(snapshot, config) and _is_battery_soc_reliable(snapshot, config)
    ):
        return export_w

    bat_w = snapshot.battery_power_w
    soc = snapshot.battery_soc
    assert bat_w is not None and soc is not None

    if (
        snapshot.sungrow_emergency
        or _battery_grid_charge_w(snapshot, config) >= BATTERY_GRID_CHARGE_THRESHOLD_W
    ):
        return export_w

    battery_charge_reclaim_w = -bat_w if (bat_w < 0.0 and soc >= config.house_soc_floor) else 0.0
    slack_w = (
        config.battery_slack_w
        if soc >= (config.house_soc_floor + config.battery_slack_soc_margin)
        else 0.0
    )
    return export_w + battery_charge_reclaim_w + slack_w


def _compute_ev_available_surplus_w(
    snapshot: EnergySnapshot,
    config: OrchestratorConfig,
    ev_fresh: bool,
) -> float:
    """Compute EV-available solar surplus (W); battery discharge counts as import.

    EV charging never diverts battery charging power while at or below the EV reserve
    (<= ev_battery_soc_floor) or below the house charge floor (< house_soc_floor).
    """
    if snapshot.grid_power_w is None:
        return 0.0
    export_w = -snapshot.grid_power_w
    bat_power_ok = _is_battery_power_reliable(snapshot, config)
    bat_soc_ok = _is_battery_soc_reliable(snapshot, config)
    bat_w = (
        snapshot.battery_power_w if (snapshot.battery_power_w is not None and bat_power_ok) else 0.0
    )
    emergency_or_grid_charge = (
        snapshot.sungrow_emergency
        or _battery_grid_charge_w(snapshot, config) >= BATTERY_GRID_CHARGE_THRESHOLD_W
    )
    battery_charge_reclaim_w = (
        -bat_w
        if (
            not emergency_or_grid_charge
            and bat_power_ok
            and bat_soc_ok
            and snapshot.battery_soc is not None
            and bat_w < 0.0
            and snapshot.battery_soc > config.ev_battery_soc_floor
            and snapshot.battery_soc >= config.house_soc_floor
        )
        else 0.0
    )
    battery_discharge_w = max(0.0, bat_w)
    ev_power_now = snapshot.ev_power_w if (snapshot.ev_charging and ev_fresh) else 0.0
    return ev_power_now + export_w + battery_charge_reclaim_w - battery_discharge_w


def _update_ev_assist_metrics(
    snapshot: EnergySnapshot,
    config: OrchestratorConfig,
    state: OrchestratorState,
    *,
    degraded: bool,
    ev_fresh: bool,
    ev_avail_surplus_w: float,
) -> None:
    """Update EV surplus EWMA, trend, daily Wh counters, and midnight rollover."""
    day_key = snapshot.calendar_time.date().isoformat()
    if state.ev_assist_last_day != day_key:
        state.ev_assist_last_day = day_key
        state.ev_grid_assist_today_wh = 0.0
        state.ev_solar_today_wh = 0.0
        state.ev_total_today_wh = 0.0
        state.ev_extra_start_margin_amps = 0

    if not snapshot.ev_connected or degraded or not ev_fresh:
        state.ev_surplus_ewma_w = None
        state.ev_surplus_ewma_at = None
        state.ev_surplus_trend_w_per_min = 0.0
        state.ev_grid_assist_low_since = None
        state.ev_grid_assist_last_tick = None
        if not snapshot.ev_connected:
            state.ev_grid_assist_session_wh = 0.0
        return

    tau = max(1.0, float(config.ev_grid_assist_tau_seconds))
    if state.ev_surplus_ewma_w is None or state.ev_surplus_ewma_at is None:
        state.ev_surplus_ewma_w = ev_avail_surplus_w
        state.ev_surplus_ewma_at = snapshot.now
        state.ev_surplus_trend_w_per_min = 0.0
    else:
        dt = (snapshot.now - state.ev_surplus_ewma_at).total_seconds()
        if dt > 0.0:
            prev_ewma = state.ev_surplus_ewma_w
            alpha = 1.0 - math.exp(-dt / tau)
            new_ewma = prev_ewma + alpha * (ev_avail_surplus_w - prev_ewma)
            inst_slope = ((new_ewma - prev_ewma) / dt) * 60.0
            tau_trend = min(tau, 150.0)
            alpha_trend = 1.0 - math.exp(-dt / tau_trend)
            state.ev_surplus_ewma_w = new_ewma
            state.ev_surplus_ewma_at = snapshot.now
            state.ev_surplus_trend_w_per_min += alpha_trend * (
                inst_slope - state.ev_surplus_trend_w_per_min
            )

    in_modulated = bool(snapshot.ev_mode and "minima" in snapshot.ev_mode.lower())
    if not in_modulated:
        state.ev_grid_assist_session_wh = 0.0
        state.ev_grid_assist_low_since = None

    if (
        snapshot.ev_charging
        and snapshot.ev_power_w > 0.0
        and state.ev_grid_assist_last_tick is not None
    ):
        dt_wh = (snapshot.now - state.ev_grid_assist_last_tick).total_seconds()
        if 0.0 < dt_wh <= max(120.0, config.stale_timeout_seconds * 4.0):
            grid_imp_w = max(0.0, snapshot.grid_power_w or 0.0)
            assist_w = min(snapshot.ev_power_w, grid_imp_w)
            wh_total = snapshot.ev_power_w * (dt_wh / 3600.0)
            wh_grid = assist_w * (dt_wh / 3600.0)
            wh_solar = max(0.0, snapshot.ev_power_w - assist_w) * (dt_wh / 3600.0)
            state.ev_total_today_wh += wh_total
            state.ev_solar_today_wh += wh_solar
            if config.mode == OperatingMode.AUTO_EV_MODULATED and in_modulated:
                state.ev_grid_assist_today_wh += wh_grid
                if config.ev_grid_assist_enabled:
                    state.ev_grid_assist_session_wh += wh_grid
    state.ev_grid_assist_last_tick = snapshot.now


def _ev_grid_assist_block_reason(
    snapshot: EnergySnapshot,
    config: OrchestratorConfig,
    state: OrchestratorState,
    *,
    degraded: bool,
    ev_fresh: bool,
    bat_discharge_w: float,
    ev_low_reserve: bool = False,
    battery_reliable: bool = True,
) -> str | None:
    """Return guard failure reason preventing EV grid assist, or None if allowed."""
    if not config.ev_grid_assist_enabled:
        return "disabled"
    if degraded or not ev_fresh:
        return "stale"
    if not battery_reliable:
        return "battery_telemetry"
    if ev_low_reserve:
        return "low_reserve"
    if bat_discharge_w > config.battery_discharge_shed_w:
        return "battery"
    if config.ev_grid_assist_block_p1:
        if (
            config.tariff_mode == "manual_20td"
            and manual_20td_period(snapshot.calendar_time) == "P1"
        ):
            return "p1"
        if (
            config.tariff_mode == "sensor"
            and snapshot.tariff_period is not None
            and snapshot.tariff_period.strip().upper() == "P1"
        ):
            return "p1"
    if config.ev_grid_assist_max_price_eur is not None:
        price = _effective_tariff_price(snapshot, config)
        if price is not None and price > config.ev_grid_assist_max_price_eur:
            return "price"
    if (
        config.ev_grid_assist_session_wh > 0.0
        and state.ev_grid_assist_session_wh > config.ev_grid_assist_session_wh
    ):
        return "budget"
    if snapshot.next_sunset is not None and config.ev_grid_assist_sunset_guard_minutes > 0:
        secs_to_sunset = (snapshot.next_sunset - snapshot.now).total_seconds()
        if 0.0 <= secs_to_sunset <= config.ev_grid_assist_sunset_guard_minutes * 60.0:
            return "sunset"
    if (
        config.ev_grid_assist_falling_w_per_min > 0.0
        and state.ev_surplus_trend_w_per_min < -config.ev_grid_assist_falling_w_per_min
    ):
        return "falling"
    return None


def _effective_heater_draw_w(
    snapshot: EnergySnapshot,
    config: OrchestratorConfig,
    state: OrchestratorState,
) -> float:
    """Use measured heater power and release reserve when thermostat is idle."""
    if not snapshot.heater_on or state.heater_thermostat_idle:
        return 0.0
    if snapshot.heater_power_w is not None:
        return max(0.0, snapshot.heater_power_w)
    return config.heater_nominal_w


def _is_local_fresh(snapshot: EnergySnapshot, config: OrchestratorConfig) -> bool:
    """Return True if local Modbus telemetry is present, valid, and fresh."""
    if (
        snapshot.critical_sensor_invalid
        or snapshot.telemetry_source != TelemetrySource.MODBUS
        or snapshot.grid_power_w is None
        or snapshot.solar_power_w is None
        or snapshot.local_sample_time is None
    ):
        return False
    age = (snapshot.now - snapshot.local_sample_time).total_seconds()
    return 0.0 <= age <= config.stale_timeout_seconds


def _is_ev_fresh(snapshot: EnergySnapshot, config: OrchestratorConfig) -> bool:
    """Return True if EV charger telemetry is fresh (or no EV timestamp is tracked)."""
    if snapshot.ev_sensor_invalid:
        return False
    if snapshot.ev_sample_time is None:
        return True
    age = (snapshot.now - snapshot.ev_sample_time).total_seconds()
    return 0.0 <= age <= config.stale_timeout_seconds


def _sample_age_s(now: datetime, sample_time: datetime | None) -> int | None:
    if sample_time is None:
        return None
    return max(0, int((now - sample_time).total_seconds()))


def _rollover_pool_daily(
    snapshot: EnergySnapshot,
    state: OrchestratorState,
    *,
    pool_in_season: bool = True,
) -> None:
    """Accumulate real pool runtime (>150 W if measured) and reset at local midnight."""
    day_key = snapshot.calendar_time.date().isoformat()
    if state.pool_last_day is None:
        state.pool_last_day = day_key
    elif state.pool_last_day != day_key:
        state.pool_last_day = day_key
        state.pool_minutes_today = 0.0
        state.pool_manual_blocked_today = False
        state.pool_cooldown_until = None

    pool_actually_drawing = (
        pool_in_season
        and snapshot.pool_on
        and (snapshot.pool_power_w is None or snapshot.pool_power_w > 150.0)
    )
    if pool_actually_drawing and state.pool_last_tick is not None:
        dt_min = max(0.0, (snapshot.now - state.pool_last_tick).total_seconds() / 60.0)
        if dt_min <= 5.0:
            state.pool_minutes_today += dt_min
    state.pool_last_tick = snapshot.now


def _update_heater_thermostat_idle(
    snapshot: EnergySnapshot,
    state: OrchestratorState,
) -> None:
    """Detect mechanical thermostat cut (<100 W fresh after >800 W) without false 0W."""
    if not snapshot.heater_switch_available:
        # A plug reconnecting reports unavailable for a moment: that is not an "off",
        # so keep what was learned about the current heating cycle.
        state.heater_low_power_since = None
        return
    if not snapshot.heater_on:
        state.heater_seen_active_draw = False
        state.heater_low_power_since = None
        state.heater_thermostat_idle = False
        return

    # Never coerce unavailable/None or stale power (>120 s) to 0 W!
    if snapshot.heater_power_w is None:
        state.heater_low_power_since = None
        state.heater_thermostat_idle = False
        return
    if snapshot.heater_power_sample_time is not None:
        age_s = (snapshot.now - snapshot.heater_power_sample_time).total_seconds()
        if age_s > 120.0 or age_s < 0.0:
            state.heater_low_power_since = None
            state.heater_thermostat_idle = False
            return

    pwr = snapshot.heater_power_w
    if pwr >= HEATER_IDLE_ACTIVE_MIN_W:
        state.heater_seen_active_draw = True

    if state.heater_thermostat_idle and pwr > HEATER_IDLE_EXIT_W:
        state.heater_thermostat_idle = False
        state.heater_low_power_since = None
        return

    if state.heater_seen_active_draw and pwr < HEATER_IDLE_THRESHOLD_W:
        if state.heater_low_power_since is None:
            state.heater_low_power_since = snapshot.now
        elif (
            snapshot.now - state.heater_low_power_since
        ).total_seconds() >= HEATER_IDLE_HOLD_SECONDS:
            state.heater_thermostat_idle = True
    else:
        state.heater_low_power_since = None


def _update_shower_pattern(
    snapshot: EnergySnapshot,
    config: OrchestratorConfig,
    state: OrchestratorState,
    reasons: list[str],
) -> bool:
    """Detect active shower via flow, rapid water delta, or abrupt ΔT drop (V3-M02)."""
    now = snapshot.now
    if not config.shower_pattern_enabled:
        return False

    # Clear veto if max 90 min hard cap or cooldown elapsed
    if state.shower_veto_until is not None and now >= state.shower_veto_until:
        state.shower_veto_until = None
        state.shower_veto_started_at = None

    triggered = False
    if (
        snapshot.heater_flow_l_min is not None
        and snapshot.heater_flow_l_min >= SHOWER_FLOW_THRESHOLD_L_MIN
    ):
        if state.shower_flow_since is None:
            state.shower_flow_since = now
        elif (now - state.shower_flow_since).total_seconds() >= SHOWER_FLOW_HOLD_SECONDS:
            triggered = True
            reasons.append("shower_pattern_flow")
    else:
        state.shower_flow_since = None

    # Volume delta >= 2 L in 60 s (discarding counter resets)
    if snapshot.heater_daily_water_l is not None:
        cutoff_v = now - timedelta(seconds=60)
        state.shower_water_history = [
            (ts, val) for ts, val in state.shower_water_history if ts >= cutoff_v
        ]
        state.shower_water_history.append((now, snapshot.heater_daily_water_l))
        if len(state.shower_water_history) >= 2:
            oldest_v = state.shower_water_history[0][1]
            delta_v = snapshot.heater_daily_water_l - oldest_v
            if delta_v >= SHOWER_DELTA_L_60S:
                triggered = True
                reasons.append("shower_pattern_volume_spike")

    # Abrupt temperature drop <= -1.5 °C in 10 min
    if snapshot.heater_temp_c is not None:
        cutoff_t = now - timedelta(minutes=10)
        state.shower_temp_history = [
            (ts, val) for ts, val in state.shower_temp_history if ts >= cutoff_t
        ]
        state.shower_temp_history.append((now, snapshot.heater_temp_c))
        if len(state.shower_temp_history) >= 2:
            max_recent_t = max(val for _, val in state.shower_temp_history)
            if (snapshot.heater_temp_c - max_recent_t) <= SHOWER_DELTA_T_C:
                triggered = True
                reasons.append("shower_pattern_temp_drop")

    if triggered:
        if state.shower_veto_started_at is None:
            state.shower_veto_started_at = now
        hard_cap = state.shower_veto_started_at + timedelta(minutes=SHOWER_VETO_MAX_MINUTES)
        if now < hard_cap:
            candidate_until = now + timedelta(minutes=SHOWER_VETO_COOLDOWN_MINUTES)
            state.shower_veto_until = min(candidate_until, hard_cap)

    return state.shower_veto_until is not None and now < state.shower_veto_until


def _update_cloud_pocket_metrics(
    snapshot: EnergySnapshot,
    state: OrchestratorState,
) -> None:
    """Track passive cloud-bridging budget in metrics/observing only (V3-C3)."""
    day_key = snapshot.calendar_time.date().isoformat()
    if state.cloud_pocket_day != day_key:
        state.cloud_pocket_day = day_key
        state.cloud_pocket_used_kwh_today = 0.0
        state.cloud_pocket_episode_kwh = 0.0
        state.cloud_pocket_episode_started_at = None

    bat_discharge_w = max(0.0, snapshot.battery_power_w or 0.0)
    if bat_discharge_w > 50.0 and state.cloud_pocket_last_tick is not None:
        dt_s = max(0.0, (snapshot.now - state.cloud_pocket_last_tick).total_seconds())
        if dt_s <= 120.0:
            if state.cloud_pocket_episode_started_at is None:
                state.cloud_pocket_episode_started_at = snapshot.now
            ep_elapsed = (snapshot.now - state.cloud_pocket_episode_started_at).total_seconds()
            delta_kwh = (bat_discharge_w / 1000.0) * (dt_s / 3600.0)
            if (
                ep_elapsed <= CLOUD_POCKET_EPISODE_MAX_SECONDS
                and state.cloud_pocket_episode_kwh < CLOUD_POCKET_EPISODE_MAX_KWH
                and state.cloud_pocket_used_kwh_today < CLOUD_POCKET_DAILY_MAX_KWH
            ):
                state.cloud_pocket_episode_kwh = round(
                    state.cloud_pocket_episode_kwh + delta_kwh, 4
                )
                state.cloud_pocket_used_kwh_today = round(
                    state.cloud_pocket_used_kwh_today + delta_kwh, 4
                )
    else:
        state.cloud_pocket_episode_started_at = None
        state.cloud_pocket_episode_kwh = 0.0
    state.cloud_pocket_last_tick = snapshot.now


def _evaluate_storm_alert(snapshot: EnergySnapshot) -> bool:
    """Return True if >= 2 of the next 3 forecast days are rainy/stormy/heavily cloudy."""
    if not snapshot.weather_daily_forecast:
        return False
    bad_days = 0
    for day in snapshot.weather_daily_forecast[:3]:
        cond = str(day.get("condition", "")).lower()
        cloud = day.get("cloud_coverage")
        precip = day.get("precipitation_probability")
        if cond in _BAD_WEATHER_CONDITIONS or (
            cond == "cloudy"
            and (
                (isinstance(cloud, (int, float)) and cloud >= 80)
                or (isinstance(precip, (int, float)) and precip >= 60)
            )
        ):
            bad_days += 1
    return bad_days >= 2


def manual_20td_period(calendar_time: datetime) -> str:
    """Return Spanish 2.0TD tariff period ('P1', 'P2', or 'P3') for local civil time."""
    hour = calendar_time.hour
    weekday = calendar_time.weekday()
    if weekday >= 5 or hour < 8:
        return "P3"
    if (10 <= hour < 14) or (18 <= hour < 22):
        return "P1"
    return "P2"


def _effective_tariff_price(snapshot: EnergySnapshot, config: OrchestratorConfig) -> float | None:
    """Resolve current import tariff price in EUR/kWh, or None if unconfigured."""
    if config.tariff_mode == "conservative":
        return None
    if config.tariff_mode == "sensor":
        return snapshot.tariff_price_eur
    if config.tariff_mode == "manual_20td":
        period = manual_20td_period(snapshot.calendar_time)
        return {
            "P1": config.tariff_p1_eur,
            "P2": config.tariff_p2_eur,
            "P3": config.tariff_p3_eur,
        }[period]
    return config.tariff_p1_eur


def _update_savings(
    snapshot: EnergySnapshot,
    config: OrchestratorConfig,
    state: OrchestratorState,
) -> tuple[
    float | None,
    float | None,
    float | None,
    float | None,
    float | None,
    float | None,
    float | None,
    float | None,
    str,
]:
    """Accumulate estimated savings, grid import cost, export revenue, and net cost."""
    price_eur = _effective_tariff_price(snapshot, config)
    formula = "Ahorro = (Autoconsumo_kWh * Tarifa_Red) + (Exportado_kWh * Compensacion)"
    day_key = snapshot.calendar_time.date().isoformat()
    month_key = snapshot.calendar_time.strftime("%Y-%m")
    if state.savings_last_day != day_key:
        state.savings_last_day = day_key
        state.savings_today_eur = 0.0
        state.grid_import_cost_today_eur = 0.0
        state.grid_export_revenue_today_eur = 0.0
    if state.savings_last_month != month_key:
        state.savings_last_month = month_key
        state.savings_month_eur = 0.0
        state.grid_import_cost_month_eur = 0.0
        state.grid_export_revenue_month_eur = 0.0

    if price_eur is None:
        state.savings_last_tick = snapshot.now
        return None, None, None, None, None, None, None, None, formula

    if state.savings_last_tick is not None and snapshot.grid_power_w is not None:
        dt_h = max(0.0, (snapshot.now - state.savings_last_tick).total_seconds() / 3600.0)
        if dt_h <= 0.25:
            import_kw = max(0.0, snapshot.grid_power_w) / 1000.0
            export_kw = max(0.0, -snapshot.grid_power_w) / 1000.0
            local_now = snapshot.calendar_time
            midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
            # Limit each bucket to the part of the sample interval inside that period.
            day_h = min(dt_h, (snapshot.now - midnight).total_seconds() / 3600)
            month_h = min(dt_h, (snapshot.now - midnight.replace(day=1)).total_seconds() / 3600)
            import_rate = import_kw * price_eur
            export_rate = export_kw * config.export_comp_eur
            state.grid_import_cost_today_eur += import_rate * day_h
            state.grid_import_cost_month_eur += import_rate * month_h
            state.grid_export_revenue_today_eur += export_rate * day_h
            state.grid_export_revenue_month_eur += export_rate * month_h
            if snapshot.solar_power_w is not None:
                solar_kw = max(0.0, snapshot.solar_power_w) / 1000.0
                self_consumed_kw = max(0.0, solar_kw - export_kw)
                value_rate = self_consumed_kw * price_eur + export_rate
                state.savings_today_eur += value_rate * day_h
                state.savings_month_eur += value_rate * month_h
    state.savings_last_tick = snapshot.now
    net_today = round(state.grid_import_cost_today_eur - state.grid_export_revenue_today_eur, 2)
    net_month = round(state.grid_import_cost_month_eur - state.grid_export_revenue_month_eur, 2)
    return (
        round(state.savings_today_eur, 2),
        round(state.savings_month_eur, 2),
        round(state.grid_import_cost_today_eur, 2),
        round(state.grid_import_cost_month_eur, 2),
        round(state.grid_export_revenue_today_eur, 2),
        round(state.grid_export_revenue_month_eur, 2),
        net_today,
        net_month,
        formula,
    )


def _remaining_seconds(now: datetime, until: datetime | None) -> int:
    if until is None or now >= until:
        return 0
    return int(math.ceil((until - now).total_seconds()))


def _compute_icp(
    snapshot: EnergySnapshot,
    config: OrchestratorConfig,
    virtual_reserved_w: float,
) -> tuple[float | None, float | None]:
    """Compute live ICP headroom (W) and load percentage (%)."""
    if snapshot.grid_power_w is None or config.contracted_power_w <= 0:
        return None, None
    effective_limit_w = max(0.0, config.contracted_power_w - config.icp_margin_w)
    import_w = max(0.0, snapshot.grid_power_w) + max(0.0, virtual_reserved_w)
    headroom_w = round(effective_limit_w - import_w, 1)
    ratio_pct = round(min(200.0, (import_w / config.contracted_power_w) * 100.0), 1)
    return headroom_w, ratio_pct


def _build_battery_advice(snapshot: EnergySnapshot, config: OrchestratorConfig) -> str | None:
    """Read-only seasonal battery & solar headroom advice (M16, D2: zero BMS writes)."""
    if snapshot.battery_soc is None or snapshot.solar_forecast_tomorrow_kwh is None:
        return None
    tomorrow_kwh = snapshot.solar_forecast_tomorrow_kwh
    if tomorrow_kwh >= 18.0:
        return (
            f"Mañana previsión alta ({tomorrow_kwh:.1f} kWh): "
            f"deja hueco solar (reserva sugerida {int(config.house_soc_floor)}%)"
        )
    if tomorrow_kwh <= 8.0:
        return (
            f"Mañana previsión baja ({tomorrow_kwh:.1f} kWh): "
            "conviene conservar reserva de batería (>= 40%)"
        )
    return (
        f"Previsión mañana {tomorrow_kwh:.1f} kWh: "
        f"reserva actual {int(config.house_soc_floor)}% equilibrada"
    )


def _compute_ev_commitment(
    snapshot: EnergySnapshot,
    config: OrchestratorConfig,
) -> EvCommitmentStatus:
    """Compute EV departure commitment status (M04)."""
    boost_active = config.ev_boost_until is not None and snapshot.now < config.ev_boost_until
    if not snapshot.ev_connected:
        status = "on_track"
    elif snapshot.ev_soc is None:
        status = "unknown_soc"
    elif snapshot.ev_soc >= config.ev_target_soc:
        status = "reached"
    elif config.ev_allow_grid_topup:
        status = "needs_grid"
    else:
        status = "on_track"

    return EvCommitmentStatus(
        target_soc=config.ev_target_soc,
        target_time_hhmm=config.ev_target_time_hhmm,
        allow_grid_topup=config.ev_allow_grid_topup,
        grid_deadline_hhmm=config.ev_grid_deadline_hhmm,
        status=status,
        boost_active=boost_active,
        boost_until=config.ev_boost_until if boost_active else None,
    )


def evaluate_profile_preview(
    profile: ProfileName,
    config: OrchestratorConfig,
) -> dict[str, str]:
    """Return human-readable impact diff before applying a 1-touch profile (M10)."""
    if profile == ProfileName.SAVING:
        return {
            "profile": profile.value,
            "house_soc_floor": f"{config.house_soc_floor:.0f}% -> 30%",
            "ev_allow_grid_topup": f"{config.ev_allow_grid_topup} -> False",
            "summary": (
                "Prioriza autoconsumo y protege la batería hasta el 30% sin apoyo de red al VE."
            ),
        }
    if profile == ProfileName.COMFORT:
        return {
            "profile": profile.value,
            "house_soc_floor": f"{config.house_soc_floor:.0f}% -> 20%",
            "ev_allow_grid_topup": f"{config.ev_allow_grid_topup} -> True",
            "summary": (
                "Equilibrio diario: reserva 20% y apoyo de red en valle si el VE lo necesita."
            ),
        }
    if profile == ProfileName.FAST_CHARGE:
        return {
            "profile": profile.value,
            "mode": f"{config.mode.value} -> force_ev",
            "summary": (
                "Carga rápida del VE hasta el SoC objetivo respetando siempre el margen ICP."
            ),
        }
    return {
        "profile": profile.value,
        "heater_enabled": f"{config.heater_enabled} -> False",
        "pool_enabled": f"{config.pool_enabled} -> True",
        "summary": (
            "Modo Vacaciones: desactiva termo eléctrico y mantiene depuradora solo con excedente."
        ),
    }


def _resolve_ev_wait(
    *,
    snapshot: EnergySnapshot,
    config: OrchestratorConfig,
    state: OrchestratorState,
    effective_mode: OperatingMode,
    degraded: bool,
    ev_fresh: bool,
    battery_reliable: bool,
    ev_low_reserve: bool,
    ev_ext_paused: bool,
    in_boot_grace: bool,
    handoff_active: bool,
    settling_rem_s: int,
    reasons: list[str],
    ev_grid_assist_status: str,
    rec_ev_amps: int,
    ev_grid_assist_w: float,
) -> tuple[str, str]:
    """Return (machine_wait_reason, human_explanation) for the EV charger."""
    in_modulated = bool(snapshot.ev_mode and "minima" in snapshot.ev_mode.lower())
    if effective_mode == OperatingMode.MANUAL_TOTAL:
        return ("manual_total", "Manual total activo: control VE en pausa.")
    if effective_mode == OperatingMode.PAUSED:
        return ("paused", "Orquestador pausado: Trydan en FV Exclusivo.")
    if effective_mode == OperatingMode.HOUSE_PRIORITY:
        return ("house_priority", "Prioridad casa/batería: Trydan en FV Exclusivo.")
    if in_boot_grace:
        return ("boot_grace", "Gracia de arranque activa: sin cambios físicos.")
    if degraded:
        return ("degraded_telemetry", "Telemetría local degradada: arranques congelados.")
    if ev_ext_paused:
        return ("external_override", "Pausa por cambio externo en el cargador.")
    if "ev" in config.blocked_loads:
        return ("blocked", "Carga del VE bloqueada por configuración.")
    if state.ev_quarantined:
        return ("quarantined", "VE en cuarentena por seguridad.")
    if not snapshot.ev_connected:
        return ("not_connected", "Vehículo desconectado.")
    if snapshot.ev_soc is not None and snapshot.ev_soc >= config.ev_target_soc:
        return (
            "target_soc_reached",
            f"Objetivo BYD alcanzado ({snapshot.ev_soc:.0f}% >= {config.ev_target_soc:.0f}%).",
        )
    if not ev_fresh:
        return ("ev_telemetry_stale", "Telemetría del cargador VE no disponible u obsoleta.")
    if "heater_comfort_priority" in reasons:
        return ("comfort_heater_priority", "Esperando prioridad de agua caliente.")
    if "ev_pause_failed_to_stop" in reasons:
        return (
            "ev_pause_failed_to_stop",
            "Alerta: el VE sigue cargando tras activar la pausa de sesión.",
        )
    if "ev_resume_failed" in reasons:
        return (
            "ev_resume_failed",
            "Alerta: no se pudo desactivar el interruptor de pausa del VE.",
        )
    if "ev_manual_paused" in reasons or (
        snapshot.ev_pause_switch_configured
        and snapshot.ev_pause_switch_available
        and snapshot.ev_paused
        and not state.ev_pause_owned
    ):
        return (
            "ev_manual_paused",
            "Pausa manual activa en el cargador (switch de pausa ON).",
        )
    if "ev_pause_confirming" in reasons:
        return (
            "ev_pause_confirming",
            "Confirmando parada del cargador VE tras orden de pausa.",
        )
    if "ev_resume_confirming" in reasons:
        return (
            "ev_resume_confirming",
            "Confirmando reanudación del cargador VE.",
        )
    if "ev_resume_holding" in reasons:
        return (
            "holding_sustained_surplus",
            "Esperando margen solar neto estable antes de reanudar el VE.",
        )
    if "ev_resume_waiting_min_stop" in reasons:
        return ("min_stop", "Esperando tiempo mínimo de parada antes de reanudar.")
    if "ev_resume_blocked_battery_discharge" in reasons:
        return (
            "low_reserve_battery_discharging",
            "Reanudación bloqueada: la batería sigue descargando.",
        )
    soc_txt = f"{snapshot.battery_soc:.0f}%" if snapshot.battery_soc is not None else "—"
    low_res_cmp = (
        "<="
        if snapshot.battery_soc is not None and snapshot.battery_soc >= config.ev_battery_soc_floor
        else "<"
    )
    if "ev_low_reserve_battery_discharge" in reasons and effective_mode == OperatingMode.AUTO_SOLAR:
        return (
            "low_reserve_battery_discharging",
            f"Reserva baja ({soc_txt} {low_res_cmp} {config.ev_battery_soc_floor:.0f}%)"
            " con descarga de batería.",
        )
    if (
        snapshot.ev_pause_switch_configured
        and snapshot.ev_paused
        and state.ev_pause_owned
        and effective_mode in (OperatingMode.AUTO_SOLAR, OperatingMode.AUTO_EV_MODULATED)
    ):
        if ev_low_reserve:
            return (
                "low_reserve_no_net_solar",
                f"Reserva baja ({soc_txt} {low_res_cmp} {config.ev_battery_soc_floor:.0f}%): "
                "VE pausado esperando solar neta estable.",
            )
        return (
            "ev_paused_waiting_surplus",
            "VE pausado por el orquestador: esperando margen solar neto estable.",
        )
    if effective_mode in (OperatingMode.AUTO_SOLAR, OperatingMode.OBSERVING):
        return ("auto_solar_mode_3", f"Modo {effective_mode.value}: Trydan en FV Exclusivo.")
    if "ev_blocked_battery_telemetry_unreliable" in reasons or not battery_reliable:
        return (
            "battery_telemetry_unreliable",
            "Falta lectura fiable de batería para aumentar carga.",
        )
    if "ev_blocked_low_reserve_battery_discharge" in reasons or (
        "ev_low_reserve_battery_discharge" in reasons
        and "ev_hold_min_run_6a" not in reasons
        and "ev_waiting_settle_before_drop" not in reasons
    ):
        return (
            "low_reserve_battery_discharging",
            f"Reserva baja ({soc_txt} {low_res_cmp} {config.ev_battery_soc_floor:.0f}%)"
            " con descarga de batería.",
        )
    if handoff_active:
        return ("handoff_waiting", "Esperando confirmación de cesión de potencia.")
    if "ev_fv_exclusivo_deficit_holding" in reasons:
        return (
            "ev_deficit_confirming",
            "Déficit solar en FV Exclusivo: filtrando nube breve antes de pausar.",
        )
    if "ev_mode_pending" in reasons or "force_ev_mode_pending" in reasons:
        return ("ev_mode_pending", "Esperando confirmación de cambio de modo del Trydan.")
    if settling_rem_s > 0:
        return ("settling", f"Esperando estabilización ({settling_rem_s} s).")
    if "ev_start_holding" in reasons or "ev_step_up_holding" in reasons:
        return (
            "holding_sustained_surplus",
            "Esperando excedente solar sostenido antes de arrancar/subir.",
        )
    if "force_ev_waiting_min_stop" in reasons or (
        not in_modulated
        and state.ev_stopped_at is not None
        and (snapshot.now - state.ev_stopped_at).total_seconds() < config.ev_min_stop_seconds
    ):
        return ("min_stop", "Esperando tiempo mínimo de parada anti-ciclos.")
    if "ev_hold_min_run_6a" in reasons:
        return ("min_run_hold", "Manteniendo 6 A hasta completar tiempo mínimo de marcha.")
    if any(
        r.endswith((":icp_headroom", ":icp_low")) or r == "force_ev_paused_icp_overload"
        for r in reasons
    ):
        return ("icp_headroom", "Esperando margen ICP disponible.")
    if any(
        r.endswith(":decrease_this_tick") or r == "force_ev_deferred_after_shed" for r in reasons
    ):
        return ("decrease_this_tick", "Diferido tras reducción en el mismo ciclo.")
    if any(
        r.endswith(":ev_settle")
        or r in ("ev_waiting_settle_before_drop", "force_ev_step_up_settling")
        for r in reasons
    ):
        return ("settling", "Esperando asentamiento entre comandos del cargador.")
    if any(r.startswith("ev_waits_for_priority:") for r in reasons):
        return ("waiting_priority", "Esperando turno frente a carga de mayor prioridad.")
    if ev_grid_assist_status == "active":
        return (
            "grid_assist_active",
            f"VE {rec_ev_amps} A · Apoyo red {round(ev_grid_assist_w)} W "
            f"(EWMA {round(state.ev_surplus_ewma_w or 0.0)} W).",
        )
    if ev_grid_assist_status == "stopped_low_avg":
        return ("stopped_low_avg", f"VE {rec_ev_amps} A · Parado por media solar baja.")
    if "ev_wait_low_reserve_no_net_solar" in reasons or (ev_low_reserve and not in_modulated):
        return (
            "low_reserve_no_net_solar",
            f"Reserva baja ({soc_txt} {low_res_cmp} {config.ev_battery_soc_floor:.0f}%): "
            "sin solar neta sostenida.",
        )
    if not in_modulated and effective_mode == OperatingMode.AUTO_EV_MODULATED:
        return ("insufficient_surplus", "Esperando excedente solar suficiente para arrancar.")
    if ev_grid_assist_status.startswith("blocked:") and ev_grid_assist_status != "blocked:disabled":
        block_code = ev_grid_assist_status.split(":", 1)[1]
        return (
            f"grid_assist_blocked_{block_code}",
            f"VE {rec_ev_amps} A · Apoyo red bloqueado ({block_code}).",
        )
    if "ev_safety_paused_to_mode_3" in reasons:
        if ev_low_reserve:
            return (
                "low_reserve_no_net_solar",
                f"Reserva baja ({soc_txt} {low_res_cmp} {config.ev_battery_soc_floor:.0f}%): "
                "sin solar neta sostenida.",
            )
        return (
            "insufficient_surplus",
            "Sin excedente solar suficiente: paso a FV Exclusivo.",
        )
    if "ev_waiting_real_power" in reasons:
        return (
            "waiting_ev_power",
            "Esperando consumo real fresco del VE antes de escalar amperios.",
        )
    if snapshot.ev_min_amps_a >= config.ev_max_amps and in_modulated:
        return ("max_amps_reached", f"VE al máximo configurado ({rec_ev_amps} A).")
    return (
        "charging" if in_modulated else "ready",
        f"VE {rec_ev_amps} A (reserva VE {int(config.ev_battery_soc_floor)}%, "
        f"suelo carga {int(config.house_soc_floor)}%).",
    )


def _build_shadow_comparison(
    *,
    snapshot: EnergySnapshot,
    rec_ev_amps: int,
    rec_heater_on: bool,
    rec_pool_on: bool,
    simulated_actions: list[LoadAction],
    ev_wait_reason: str,
    is_shadow: bool,
) -> dict[str, object]:
    """Compare live actuator state against shadow-proposed state without sending orders."""
    live_in_mod = bool(snapshot.ev_mode and "minima" in snapshot.ev_mode.lower())
    live_mode = 2 if live_in_mod else (3 if snapshot.ev_mode else None)
    proposed_mode = live_mode
    proposed_paused = snapshot.ev_paused
    for act in simulated_actions:
        if act.target == "ev_mode" and act.value is not None:
            proposed_mode = int(act.value)
        elif act.target == "ev_pause":
            proposed_paused = act.action == "turn_on"

    differences: list[str] = []
    if snapshot.ev_connected:
        if proposed_mode is not None and live_mode is not None and proposed_mode != live_mode:
            differences.append(f"EV modo: vivo={live_mode} vs propuesta={proposed_mode}")
        if snapshot.ev_pause_switch_configured and proposed_paused != snapshot.ev_paused:
            differences.append(
                f"EV pausa: vivo={'ON' if snapshot.ev_paused else 'OFF'} vs "
                f"propuesta={'ON' if proposed_paused else 'OFF'}"
            )
        if rec_ev_amps != snapshot.ev_min_amps_a:
            differences.append(
                f"EV A min: vivo={snapshot.ev_min_amps_a}A vs propuesta={rec_ev_amps}A"
            )
    if rec_heater_on != snapshot.heater_on:
        differences.append(
            f"Termo: vivo={'ON' if snapshot.heater_on else 'OFF'} vs "
            f"propuesta={'ON' if rec_heater_on else 'OFF'}"
        )
    if rec_pool_on != snapshot.pool_on:
        differences.append(
            f"Depuradora: vivo={'ON' if snapshot.pool_on else 'OFF'} vs "
            f"propuesta={'ON' if rec_pool_on else 'OFF'}"
        )
    return {
        "shadow_active": is_shadow,
        "diverges": bool(differences or simulated_actions),
        "ev_wait_reason": ev_wait_reason,
        "live": {
            "ev_mode": snapshot.ev_mode,
            "ev_paused": snapshot.ev_paused,
            "ev_charging": snapshot.ev_charging,
            "ev_current_a": snapshot.ev_current_a,
            "ev_min_amps_a": snapshot.ev_min_amps_a,
            "ev_power_w": round(snapshot.ev_power_w, 1),
            "heater_on": snapshot.heater_on,
            "pool_on": snapshot.pool_on,
        },
        "proposed": {
            "ev_mode": proposed_mode,
            "ev_paused": proposed_paused,
            "ev_amps": rec_ev_amps,
            "heater_on": rec_heater_on,
            "pool_on": rec_pool_on,
            "actions": [
                {
                    "target": a.target,
                    "action": a.action,
                    "value": a.value,
                    "reason": a.reason,
                }
                for a in simulated_actions
            ],
        },
        "differences": differences,
    }


def evaluate(
    snapshot: EnergySnapshot,
    config: OrchestratorConfig,
    prev_state: OrchestratorState,
) -> tuple[DispatchPlan, OrchestratorState]:
    """Evaluate one telemetry tick and return (DispatchPlan, next OrchestratorState)."""
    state = replace(prev_state)
    pool_in_season = is_pool_in_season(snapshot.calendar_time, config)
    _rollover_pool_daily(snapshot, state, pool_in_season=pool_in_season)
    _update_heater_thermostat_idle(snapshot, state)
    _update_cloud_pocket_metrics(snapshot, state)
    reasons: list[str] = []
    actions: list[LoadAction] = []
    simulated_actions: list[LoadAction] = []
    alerts: list[AlertItem] = []

    shower_veto_active = _update_shower_pattern(snapshot, config, state, reasons)
    extra_shower_active = (
        config.extra_shower_until is not None and snapshot.now < config.extra_shower_until
    )

    if state.settling_until is not None and snapshot.now >= state.settling_until:
        state.settling_until = None
        state.virtual_reserved_w = 0.0
    settling_rem_s = _remaining_seconds(snapshot.now, state.settling_until)
    reserved0_w = max(0.0, state.virtual_reserved_w)  # pending reservations at tick start

    effective_mode = config.mode
    state.manual_total_expired = False
    if config.mode == OperatingMode.MANUAL_TOTAL:
        if config.manual_total_until is not None and snapshot.now >= config.manual_total_until:
            effective_mode = OperatingMode.OBSERVING
            state.manual_total_expired = True
            reasons.append("manual_total_expired_returned_to_observing")
            alerts.append(
                AlertItem(
                    alert_id="manual_total_expired",
                    severity="info",
                    title="Manual total finalizado",
                    detail=(
                        "Por seguridad ha vuelto a Modo Sombra. Pulsa Activar si deseas reanudar."
                    ),
                    bypass_quiet_hours=False,
                )
            )
        else:
            reasons.append("mode_manual_total")

    in_boot_grace = False
    if state.started_at is not None and config.boot_grace_seconds > 0:
        elapsed_boot = (snapshot.now - state.started_at).total_seconds()
        if elapsed_boot < config.boot_grace_seconds:
            in_boot_grace = True
            reasons.append("boot_grace_active")

    local_fresh = _is_local_fresh(snapshot, config)
    degraded = not local_fresh
    state.degraded = degraded
    if degraded:
        if state.degraded_since is None:
            state.degraded_since = snapshot.now
    else:
        state.degraded_since = None

    safe_hold = (
        degraded
        and state.degraded_since is not None
        and (snapshot.now - state.degraded_since).total_seconds() >= config.safe_hold_seconds
    )

    ev_fresh = _is_ev_fresh(snapshot, config)
    if not ev_fresh:
        if state.ev_stale_since is None:
            state.ev_stale_since = snapshot.now
    else:
        state.ev_stale_since = None

    ev_stale_safe_fallback = (
        not ev_fresh
        and state.ev_stale_since is not None
        and (snapshot.now - state.ev_stale_since).total_seconds() >= config.ev_stale_hold_seconds
    )

    bat_power_reliable = _is_battery_power_reliable(snapshot, config)
    bat_soc_reliable = _is_battery_soc_reliable(snapshot, config)
    battery_reliable = _battery_readings_reliable_for_increase(snapshot, config)
    ev_low_reserve = (
        bat_soc_reliable
        and snapshot.battery_soc is not None
        and snapshot.battery_soc <= config.ev_battery_soc_floor
    )

    raw_surplus_w = compute_usable_surplus_w(snapshot, config)
    usable_surplus_w = raw_surplus_w - max(0.0, state.virtual_reserved_w)
    voltage_v = compute_voltage(snapshot, config)
    ev_avail_surplus_w = _compute_ev_available_surplus_w(snapshot, config, ev_fresh)
    _update_ev_assist_metrics(
        snapshot,
        config,
        state,
        degraded=degraded,
        ev_fresh=ev_fresh,
        ev_avail_surplus_w=ev_avail_surplus_w,
    )
    ev_budget_w = ev_avail_surplus_w - max(0.0, state.virtual_reserved_w)
    icp_headroom_w, icp_ratio_pct = _compute_icp(snapshot, config, state.virtual_reserved_w)
    battery_grid_charge_w = round(_battery_grid_charge_w(snapshot, config), 1)
    battery_grid_charging = battery_grid_charge_w >= BATTERY_GRID_CHARGE_THRESHOLD_W
    battery_emergency_or_grid_charge = snapshot.sungrow_emergency or battery_grid_charging
    if snapshot.sungrow_emergency:
        reasons.append("sungrow_emergency")
    if battery_grid_charging:
        reasons.append("battery_grid_charging")

    handoff_active = False
    if state.handoff_waiting_for_off is not None:
        target_is_off = (state.handoff_waiting_for_off == "pool" and not snapshot.pool_on) or (
            state.handoff_waiting_for_off == "heater" and not snapshot.heater_on
        )
        if not target_is_off:
            handoff_active = True
            reasons.append(f"handoff_waiting_off:{state.handoff_waiting_for_off}")
        elif state.handoff_off_confirmed_at is None:
            state.handoff_off_confirmed_at = snapshot.now
            handoff_active = True
            reasons.append(f"handoff_waiting_post_off_sample:{state.handoff_waiting_for_off}")
        elif (
            snapshot.local_sample_time is not None
            and snapshot.local_sample_time <= state.handoff_off_confirmed_at
        ):
            handoff_active = True
            reasons.append(f"handoff_waiting_fresh_sample:{state.handoff_waiting_for_off}")
        else:
            state.handoff_waiting_for_off = None
            state.handoff_off_confirmed_at = None
            state.handoff_preempt_winner = None

    rec_ev_amps = int(snapshot.ev_min_amps_a)
    rec_heater_on = snapshot.heater_on
    rec_pool_on = snapshot.pool_on

    is_global_passive = (
        effective_mode in (OperatingMode.OBSERVING, OperatingMode.MANUAL_TOTAL) or in_boot_grace
    )

    def _target_group(target: str) -> str:
        if target.startswith("ev"):
            return "ev"
        return target

    def _is_load_active(target: str) -> bool:
        if is_global_passive:
            return False
        if config.load_modes is None:
            return True
        return config.load_modes.get(_target_group(target), "observing") == "active"

    def _emit(act: LoadAction, nominal_delta_w: float = 0.0) -> None:
        simulated_actions.append(act)
        if _is_load_active(act.target):
            actions.append(act)
            if nominal_delta_w > 0.0 and config.settling_lock_seconds > 0:
                state.settling_until = snapshot.now + timedelta(
                    seconds=config.settling_lock_seconds
                )
                state.virtual_reserved_w += nominal_delta_w

    def _is_protected(load_id: str) -> bool:
        return load_id in config.protected_loads

    def _is_blocked(load_id: str) -> bool:
        return load_id in config.blocked_loads

    def _cycle_lock_remaining(load_id: str) -> int:
        if load_id == "heater" and snapshot.heater_on and state.heater_last_changed_at is not None:
            rem = config.heater_min_on_seconds - int(
                (snapshot.now - state.heater_last_changed_at).total_seconds()
            )
            return max(0, rem)
        if load_id == "pool" and snapshot.pool_on and state.pool_last_changed_at is not None:
            rem = config.pool_min_on_seconds - int(
                (snapshot.now - state.pool_last_changed_at).total_seconds()
            )
            return max(0, rem)
        return 0

    # Tick-local allocation ledger: no increase may follow a decrease in the same tick, and
    # every increase consumes from one shared budget / ICP headroom.
    tick: dict[str, float | bool] = {"decreased": False, "granted_w": 0.0, "freed_w": 0.0}

    if battery_emergency_or_grid_charge and not is_global_passive:
        state.aux_safe_rearm_until = snapshot.now + timedelta(
            seconds=config.aux_safe_rearm_seconds
        )
    elif (
        not battery_emergency_or_grid_charge
        and state.aux_safe_rearm_until is not None
        and snapshot.now >= state.aux_safe_rearm_until
    ):
        state.aux_safe_rearm_until = None
    aux_rearm_hold_active = (
        state.aux_safe_rearm_until is not None and snapshot.now < state.aux_safe_rearm_until
    )

    def _mirrors(load_id: str) -> bool:
        """True if this load's decisions reflect reality (executed, or a global shadow sim).

        A per-load observing load in an otherwise active system never really changes, so
        its simulated actions must neither consume budget nor block/free real loads.
        """
        return is_global_passive or _is_load_active(load_id)

    def _mark_decrease(load_id: str) -> None:
        if _mirrors(load_id):
            tick["decreased"] = True

    def _icp_room_w(*, include_reserved: bool = True) -> float | None:
        """Common ICP headroom: limit - real import - pending reservations - tick grants.

        Export is never credited as headroom: a passing cloud turns it into import at once.
        """
        if snapshot.grid_power_w is None or config.contracted_power_w <= 0:
            return None
        room_w = max(0.0, config.contracted_power_w - config.icp_margin_w) - max(
            0.0, snapshot.grid_power_w
        )
        if include_reserved:
            room_w -= reserved0_w + float(tick["granted_w"])
        return room_w

    def _headroom_ok(delta_w: float) -> bool:
        """One headroom rule for every step-up, whether net importing or exporting."""
        room_w = _icp_room_w()
        return room_w is None or room_w >= delta_w + config.step_up_margin_w

    def _ev_cmd_mark(*, started: bool = False, stopped: bool = False) -> None:
        """Record EV actuator timers only for commands that really execute (never shadow)."""
        if not _is_load_active("ev"):
            return
        state.last_ev_command_at = snapshot.now
        if started:
            state.ev_started_at = snapshot.now
            if config.ev_grid_assist_enabled:
                cutoff = snapshot.now - timedelta(hours=1)
                recent = [t for t in state.ev_start_timestamps if t >= cutoff]
                recent.append(snapshot.now)
                state.ev_start_timestamps = recent
                if len(recent) > config.ev_grid_assist_max_starts_per_hour:
                    state.ev_extra_start_margin_amps = 1
        if stopped:
            state.ev_stopped_at = snapshot.now

    def _pending_ev_mode() -> int | None:
        """Return requested EV mode while waiting up to ev_mode_latency_seconds for confirmation."""
        if state.ev_mode_requested is None or state.ev_mode_requested_at is None:
            return None
        elapsed = (snapshot.now - state.ev_mode_requested_at).total_seconds()
        if 0.0 <= elapsed < config.ev_mode_latency_seconds:
            return state.ev_mode_requested
        return None

    def _emit_ev_mode(
        mode_val: int, reason: str, *, stopped: bool = False, started: bool = False
    ) -> bool:
        """Emit an EV mode command unless that exact mode is already pending confirmation."""
        if _pending_ev_mode() == mode_val:
            return False
        _emit(
            LoadAction(
                target="ev_mode",
                action="set",
                value=mode_val,
                reason=reason,
            )
        )
        if stopped:
            _mark_decrease("ev")
        pause_confirm_pending = (
            state.ev_pause_owned
            and not state.ev_pause_confirmed
            and state.ev_pause_requested_at is not None
        )
        _ev_cmd_mark(started=started, stopped=stopped and not pause_confirm_pending)
        if _is_load_active("ev"):
            state.ev_mode_requested = mode_val
            state.ev_mode_requested_at = snapshot.now
        return True

    def _ensure_trydan_safe(reason: str) -> None:
        was_pending_safe = _pending_ev_mode() == TRYDAN_MODE_SOLAR_ONLY
        if snapshot.ev_min_amps_a != config.ev_min_amps:
            settle_safe_ok = (
                not was_pending_safe
                or state.last_ev_command_at is None
                or (snapshot.now - state.last_ev_command_at).total_seconds()
                >= config.settle_seconds
            )
            if settle_safe_ok:
                _emit(
                    LoadAction(
                        target="ev_min_amps",
                        action="set",
                        value=config.ev_min_amps,
                        reason=reason,
                    )
                )
                _mark_decrease("ev")
        if snapshot.ev_mode and "exclusivo" not in snapshot.ev_mode.lower():
            _emit_ev_mode(TRYDAN_MODE_SOLAR_ONLY, reason, stopped=True)

    def _priority_rank(load_id: str) -> int:
        order = config.priority_order
        return order.index(load_id) if load_id in order else len(order)

    def _outranks(load_a: str, load_b: str) -> bool:
        """True if load_a has strictly higher priority than load_b in priority_order."""
        return _priority_rank(load_a) < _priority_rank(load_b)

    def _aux_turn_on(load_id: str, reason: str, nominal_w: float) -> None:
        """Start an aux load; claim solar ownership only if the command really executes.

        In shadow/observing modes the action is only simulated, so claiming ownership
        would let a later active mode turn off a load the user switched on by hand.
        """
        nonlocal rec_heater_on, rec_pool_on
        if load_id == "heater":
            rec_heater_on = True
        else:
            rec_pool_on = True
        _emit(LoadAction(target=load_id, action="turn_on", reason=reason), nominal_w)
        if _mirrors(load_id):
            tick["granted_w"] = float(tick["granted_w"]) + nominal_w
        if not _is_load_active(load_id):
            return
        if load_id == "heater":
            state.heater_solar_owned = True
            state.heater_last_changed_at = snapshot.now
        else:
            state.pool_solar_owned = True
            state.pool_last_changed_at = snapshot.now

    def _aux_turn_off(load_id: str, reason: str, *, cooldown: bool, handoff: bool) -> None:
        """Stop an aux load; mutate ownership/handoff state only if it really executes."""
        nonlocal rec_heater_on, rec_pool_on
        if load_id == "heater":
            rec_heater_on = False
            freed = _effective_heater_draw_w(snapshot, config, state)
        else:
            rec_pool_on = False
            freed = (
                snapshot.pool_power_w
                if snapshot.pool_power_w is not None
                else config.pool_nominal_w
            )
        _emit(LoadAction(target=load_id, action="turn_off", reason=reason))
        _mark_decrease(load_id)
        if _mirrors(load_id):
            tick["freed_w"] = float(tick["freed_w"]) + max(0.0, freed)
        if not _is_load_active(load_id):
            return
        if load_id == "heater":
            state.heater_solar_owned = False
            state.heater_comfort_owned = False
            state.heater_last_changed_at = snapshot.now
            state.heater_shed_since = None
        else:
            state.pool_solar_owned = False
            state.pool_last_changed_at = snapshot.now
            state.aux_shed_since = None
            if cooldown:
                state.pool_cooldown_until = snapshot.now + timedelta(
                    minutes=config.pool_cooldown_minutes
                )
        if handoff:
            state.handoff_waiting_for_off = load_id
            state.handoff_off_confirmed_at = None

    heater_ext_paused = (
        state.heater_external_override_until is not None
        and snapshot.now < state.heater_external_override_until
    )
    pool_ext_paused = (
        state.pool_external_override_until is not None
        and snapshot.now < state.pool_external_override_until
    )
    heater_override_on = (
        config.heater_override == "on"
        and config.heater_override_until is not None
        and snapshot.now < config.heater_override_until
    )
    pool_override_on = (
        config.pool_override == "on"
        and config.pool_override_until is not None
        and snapshot.now < config.pool_override_until
    )

    def _shed_solar_aux(reason: str, *, force_safety: bool = False) -> bool:
        shed_any = False
        if (
            pool_in_season
            and snapshot.pool_on
            and rec_pool_on
            and state.pool_solar_owned
            and not pool_override_on
            and not pool_ext_paused
            and not state.pool_quarantined
            and not _is_protected("pool")
            and (force_safety or _cycle_lock_remaining("pool") == 0)
        ):
            _aux_turn_off("pool", reason, cooldown=True, handoff=True)
            shed_any = True
        # V3-M02: shower_veto blocks optimization turn_off, NEVER electrical safety cuts
        if (
            snapshot.heater_on
            and rec_heater_on
            and (state.heater_solar_owned or (force_safety and state.heater_comfort_owned))
            and not heater_override_on
            and not heater_ext_paused
            and not state.heater_quarantined
            and not _is_protected("heater")
            and (force_safety or (not shower_veto_active and _cycle_lock_remaining("heater") == 0))
        ):
            _aux_turn_off("heater", reason, cooldown=False, handoff=True)
            shed_any = True
        return shed_any

    def _shed_aux_for_icp_deficit(deficit_w: float, reason: str) -> None:
        """Shed solar-owned aux loads in reverse priority order until deficit_w <= 0."""
        if deficit_w <= 0.0:
            return
        for aux_id in sorted(("heater", "pool"), key=_priority_rank, reverse=True):
            if aux_id == "pool":
                can_shed = (
                    pool_in_season
                    and snapshot.pool_on
                    and rec_pool_on
                    and state.pool_solar_owned
                    and not pool_override_on
                    and not pool_ext_paused
                    and not state.pool_quarantined
                    and not _is_protected("pool")
                    and _cycle_lock_remaining("pool") == 0
                )
                freed_w = (
                    snapshot.pool_power_w
                    if snapshot.pool_power_w is not None
                    else config.pool_nominal_w
                )
            else:
                can_shed = (
                    snapshot.heater_on
                    and rec_heater_on
                    and state.heater_solar_owned
                    and not heater_override_on
                    and not heater_ext_paused
                    and not state.heater_quarantined
                    and not _is_protected("heater")
                    and not shower_veto_active
                    and _cycle_lock_remaining("heater") == 0
                )
                freed_w = _effective_heater_draw_w(snapshot, config, state)
            if not can_shed:
                continue
            _aux_turn_off(aux_id, reason, cooldown=(aux_id == "pool"), handoff=True)
            deficit_w -= max(0.0, freed_w)
            if deficit_w <= 0.0:
                break

    if effective_mode == OperatingMode.MANUAL_TOTAL:
        safety_state = SafetyState.MANUAL_TOTAL
    elif in_boot_grace:
        safety_state = SafetyState.BOOT_GRACE
    elif safe_hold:
        safety_state = SafetyState.SAFE_HOLD
    elif degraded:
        safety_state = SafetyState.DEGRADED
    elif effective_mode == OperatingMode.OBSERVING:
        safety_state = SafetyState.OBSERVING
    else:
        safety_state = SafetyState.NORMAL

    icp_low = icp_headroom_w is not None and icp_headroom_w < 0.0
    if icp_low:
        alerts.append(
            AlertItem(
                alert_id="icp_headroom_low",
                severity="critical",
                title="Margen ICP reducido",
                detail=(
                    f"Margen restante {icp_headroom_w:.0f} W. "
                    "Se bloquean arranques y se prioriza reducción modulada."
                ),
                target="icp",
                bypass_quiet_hours=True,
            )
        )

    ev_actively_charging = ev_fresh and snapshot.ev_power_w > 50.0
    ev_real_power_for_step_up = ev_actively_charging and (
        snapshot.ev_min_amps_a <= config.ev_min_amps
        or snapshot.ev_power_w >= (snapshot.ev_min_amps_a - 1) * voltage_v
    )
    raw_in_modulated = bool(snapshot.ev_mode and "minima" in snapshot.ev_mode.lower())
    raw_in_solar_only = bool(snapshot.ev_mode and "exclusivo" in snapshot.ev_mode.lower())
    if (
        not snapshot.ev_connected
        or effective_mode == OperatingMode.MANUAL_TOTAL
        or (state.ev_mode_requested == TRYDAN_MODE_MODULATED and raw_in_modulated)
        or (state.ev_mode_requested == TRYDAN_MODE_SOLAR_ONLY and raw_in_solar_only)
        or (
            state.ev_mode_requested_at is not None
            and not (
                0.0
                <= (snapshot.now - state.ev_mode_requested_at).total_seconds()
                < config.ev_mode_latency_seconds
            )
        )
    ):
        state.ev_mode_requested = None
        state.ev_mode_requested_at = None
    ev_pause_manual = (
        snapshot.ev_pause_switch_configured
        and snapshot.ev_pause_switch_available
        and snapshot.ev_paused
        and not state.ev_pause_owned
    )

    if not snapshot.ev_connected:
        state.ev_pause_owned = False
        state.ev_pause_confirmed = False
        state.ev_pause_requested_at = None
        state.ev_pause_resume_requested_at = None
        state.ev_pause_resume_since = None
        state.ev_stopped_at = None
        state.ev_started_at = None
        state.ev_step_up_since = None
        state.last_ev_command_at = None
        state.ev_step_down_confirm_count = 0
        state.ev_deficit_since = None
    elif not snapshot.ev_pause_switch_configured:
        state.ev_pause_owned = False
        state.ev_pause_confirmed = False
        state.ev_pause_requested_at = None
        state.ev_pause_resume_requested_at = None
        state.ev_pause_resume_since = None
    elif not snapshot.ev_pause_switch_available:
        if _is_load_active("ev"):
            state.ev_pause_resume_since = None
    elif state.ev_pause_owned:
        if snapshot.ev_paused:
            if not state.ev_pause_confirmed:
                if not ev_fresh:
                    reasons.append("ev_pause_confirming")
                elif not ev_actively_charging:
                    if _is_load_active("ev"):
                        state.ev_pause_confirmed = True
                        state.ev_pause_requested_at = None
                        state.ev_stopped_at = snapshot.now
                elif state.ev_pause_requested_at is not None:
                    elapsed_pause = (snapshot.now - state.ev_pause_requested_at).total_seconds()
                    if elapsed_pause >= config.ev_pause_confirm_seconds:
                        reasons.append("ev_pause_failed_to_stop")
                        alerts.append(
                            AlertItem(
                                alert_id="ev_pause_not_stopped",
                                severity="critical",
                                title="VE no se detiene tras pausa",
                                detail=(
                                    "El interruptor de pausa está activo, pero el VE "
                                    f"continúa cargando ({round(snapshot.ev_power_w)} W)."
                                ),
                                target="ev",
                                bypass_quiet_hours=True,
                            )
                        )
                    else:
                        reasons.append("ev_pause_confirming")
                else:
                    reasons.append("ev_pause_confirming")
            else:
                if state.ev_pause_resume_requested_at is None and ev_actively_charging:
                    reasons.append("ev_pause_failed_to_stop")
                    alerts.append(
                        AlertItem(
                            alert_id="ev_pause_not_stopped",
                            severity="critical",
                            title="VE sigue cargando estando pausado",
                            detail=(
                                "El interruptor de pausa está activo, pero el VE "
                                f"continúa cargando ({round(snapshot.ev_power_w)} W)."
                            ),
                            target="ev",
                            bypass_quiet_hours=True,
                        )
                    )
                if state.ev_pause_resume_requested_at is not None:
                    elapsed_res = (
                        snapshot.now - state.ev_pause_resume_requested_at
                    ).total_seconds()
                    if elapsed_res >= config.ev_pause_confirm_seconds:
                        reasons.append("ev_resume_failed")
                        alerts.append(
                            AlertItem(
                                alert_id="ev_resume_failed",
                                severity="warning",
                                title="VE no reanuda tras quitar pausa",
                                detail=(
                                    "Se ordenó reanudar la sesión, pero el interruptor de "
                                    "pausa continúa activo."
                                ),
                                target="ev",
                                bypass_quiet_hours=True,
                            )
                        )
                        state.ev_pause_resume_requested_at = None
                        state.ev_pause_resume_since = None
                        if _is_load_active("ev"):
                            state.ev_stopped_at = snapshot.now
                    else:
                        reasons.append("ev_resume_confirming")
        else:
            if state.ev_pause_resume_requested_at is not None:
                state.ev_pause_owned = False
                state.ev_pause_confirmed = False
                state.ev_pause_requested_at = None
                state.ev_pause_resume_requested_at = None
                state.ev_pause_resume_since = None
            elif state.ev_pause_requested_at is not None:
                elapsed_req = (snapshot.now - state.ev_pause_requested_at).total_seconds()
                if elapsed_req >= config.ev_pause_confirm_seconds:
                    reasons.append("ev_pause_failed_to_stop")
                    alerts.append(
                        AlertItem(
                            alert_id="ev_pause_not_stopped",
                            severity="critical",
                            title="Interruptor de pausa VE no responde",
                            detail=(
                                "Se ordenó pausar el VE, pero el interruptor continúa desactivado."
                            ),
                            target="ev",
                            bypass_quiet_hours=True,
                        )
                    )
                    if (
                        effective_mode
                        not in (
                            OperatingMode.AUTO_SOLAR,
                            OperatingMode.AUTO_EV_MODULATED,
                            OperatingMode.FORCE_EV,
                        )
                        or not _is_load_active("ev")
                        or degraded
                    ):
                        state.ev_pause_owned = False
                        state.ev_pause_confirmed = False
                        state.ev_pause_requested_at = None
                        state.ev_pause_resume_since = None
                else:
                    reasons.append("ev_pause_confirming")
            else:
                was_confirmed = state.ev_pause_confirmed
                state.ev_pause_owned = False
                state.ev_pause_confirmed = False
                state.ev_pause_requested_at = None
                state.ev_pause_resume_requested_at = None
                state.ev_pause_resume_since = None
                if (
                    was_confirmed
                    and _is_load_active("ev")
                    and (
                        state.ev_external_override_until is None
                        or snapshot.now >= state.ev_external_override_until
                    )
                ):
                    state.ev_external_override_until = snapshot.now + timedelta(minutes=30)

    ev_ext_paused = (
        state.ev_external_override_until is not None
        and snapshot.now < state.ev_external_override_until
    )

    def _release_disallowed_solar_aux() -> None:
        """Turn off solar-owned aux loads that became blocked or disabled."""
        if (
            snapshot.heater_on
            and state.heater_solar_owned
            and rec_heater_on
            and not state.heater_quarantined
            and not heater_ext_paused
        ):
            if _is_blocked("heater"):
                _aux_turn_off("heater", "heater_blocked", cooldown=False, handoff=True)
                reasons.append("heater_blocked_off")
            elif not config.heater_enabled:
                _aux_turn_off("heater", "heater_disabled", cooldown=False, handoff=True)
                reasons.append("heater_disabled_off")
        if (
            snapshot.pool_on
            and state.pool_solar_owned
            and rec_pool_on
            and not state.pool_quarantined
            and not pool_ext_paused
        ):
            if _is_blocked("pool"):
                _aux_turn_off("pool", "pool_blocked", cooldown=False, handoff=True)
                reasons.append("pool_blocked_off")
            elif not config.pool_enabled:
                _aux_turn_off("pool", "pool_disabled", cooldown=False, handoff=True)
                reasons.append("pool_disabled_off")
            elif not pool_in_season:
                _aux_turn_off("pool", "pool_out_of_season", cooldown=False, handoff=True)
                reasons.append("pool_out_of_season_off")
            elif state.pool_manual_blocked_today:
                _aux_turn_off("pool", "pool_manual_blocked_today", cooldown=False, handoff=True)
                reasons.append("pool_manual_blocked_off")
        if (
            not pool_in_season
            and not snapshot.pool_on
            and state.pool_solar_owned
            and _is_load_active("pool")
        ):
            state.pool_solar_owned = False

    def _handle_stale_ev_fallback(in_mod: bool) -> None:
        nonlocal rec_ev_amps
        reasons.append("ev_telemetry_stale")
        if ev_stale_safe_fallback and in_mod and snapshot.ev_charging and not ev_ext_paused:
            if snapshot.ev_min_amps_a > config.ev_min_amps:
                rec_ev_amps = config.ev_min_amps
                _emit(
                    LoadAction(
                        target="ev_min_amps",
                        action="set",
                        value=config.ev_min_amps,
                        reason="ev_stale_safe_fallback",
                    )
                )
                _mark_decrease("ev")
                _ev_cmd_mark()
                reasons.append("ev_stale_drop_to_min")
            else:
                reasons.append("ev_stale_safe_hold")

    comfort_target_c = snapshot.heater_comfort_target_c
    comfort_req = (
        config.heater_comfort_enabled
        and snapshot.heater_comfort_heat_now
        and snapshot.heater_temp_c is not None
        and comfort_target_c is not None
        and snapshot.heater_temp_c < comfort_target_c
    )
    comfort_locked = (
        state.heater_comfort_lockout_until is not None
        and snapshot.now < state.heater_comfort_lockout_until
    )
    comfort_priority = (
        comfort_req
        and not comfort_locked
        and config.heater_enabled
        and not _is_blocked("heater")
        and not state.heater_quarantined
        and not heater_ext_paused
        and not battery_emergency_or_grid_charge
        and not aux_rearm_hold_active
        and _mirrors("heater")
    )

    ev_grid_assist_w = 0.0
    ev_grid_assist_status = "disabled" if not config.ev_grid_assist_enabled else "standby"
    pause_requested_this_tick = False

    def _shed_managed_for_battery_emergency() -> None:
        """Preventively shed managed aux loads during emergency or battery grid charging."""
        if not (
            icp_low
            or battery_grid_charging
            or (
                snapshot.sungrow_emergency
                and (
                    (snapshot.grid_power_w or 0.0) > config.import_shed_threshold_w
                    or usable_surplus_w <= 0.0
                )
            )
        ):
            return
        force_icp = icp_low or (icp_headroom_w is not None and icp_headroom_w < 500.0)
        for aux_id in sorted(("pool", "heater"), key=_priority_rank, reverse=True):
            if aux_id == "pool":
                if (
                    pool_in_season
                    and snapshot.pool_on
                    and rec_pool_on
                    and state.pool_solar_owned
                    and not pool_override_on
                    and not pool_ext_paused
                    and not state.pool_quarantined
                    and not _is_protected("pool")
                    and (force_icp or _cycle_lock_remaining("pool") == 0)
                ):
                    _aux_turn_off(
                        "pool",
                        "battery_emergency_or_grid_charge",
                        cooldown=True,
                        handoff=True,
                    )
                    reasons.append("pool_shed_battery_emergency")
            elif (
                snapshot.heater_on
                and rec_heater_on
                and (state.heater_solar_owned or state.heater_comfort_owned)
                and not heater_override_on
                and not heater_ext_paused
                and not state.heater_quarantined
                and not _is_protected("heater")
                and (
                    force_icp
                    or (not shower_veto_active and _cycle_lock_remaining("heater") == 0)
                )
            ):
                _aux_turn_off(
                    "heater",
                    "battery_emergency_or_grid_charge",
                    cooldown=False,
                    handoff=True,
                )
                reasons.append("heater_shed_battery_emergency")

    def _request_ev_true_pause(reason_cmd: str, reason_plan: str) -> None:
        nonlocal rec_ev_amps, pause_requested_this_tick
        rec_ev_amps = config.ev_min_amps
        pause_requested_this_tick = True
        if snapshot.ev_pause_switch_configured:
            if not snapshot.ev_pause_switch_available:
                reasons.append("ev_pause_switch_unavailable")
                alerts.append(
                    AlertItem(
                        alert_id="ev_pause_actuator_missing",
                        severity="warning",
                        title="Interruptor de pausa VE no disponible",
                        detail=(
                            "El VE sigue cargando con reserva baja de batería y el "
                            "interruptor de pausa no está disponible."
                        ),
                        target="ev",
                        bypass_quiet_hours=True,
                    )
                )
            elif not snapshot.ev_paused:
                last_pause_attempt_at = max(
                    (
                        ts
                        for ts in (state.ev_pause_requested_at, state.ev_stopped_at)
                        if ts is not None
                    ),
                    default=None,
                )
                pending_pause_req = (
                    state.ev_pause_requested_at is not None
                    and last_pause_attempt_at is not None
                    and 0.0
                    <= (snapshot.now - last_pause_attempt_at).total_seconds()
                    < config.ev_pause_confirm_seconds
                )
                if not pending_pause_req:
                    _emit(LoadAction(target="ev_pause", action="turn_on", reason=reason_cmd))
                    _mark_decrease("ev")
                    _ev_cmd_mark(stopped=True)
                if _is_load_active("ev"):
                    state.ev_pause_owned = True
                    state.ev_pause_confirmed = False
                    if state.ev_pause_requested_at is None:
                        state.ev_pause_requested_at = snapshot.now
                    state.ev_pause_resume_requested_at = None
                    state.ev_pause_resume_since = None
        else:
            reasons.append("ev_pause_actuator_missing")
            deficit_ctx = (
                "con reserva baja de batería"
                if ev_low_reserve
                else "y persiste déficit solar"
            )
            alerts.append(
                AlertItem(
                    alert_id="ev_pause_actuator_missing",
                    severity="warning",
                    title="Falta interruptor de pausa VE",
                    detail=(
                        f"Modo 3 (FV Exclusivo) no detiene el VE {deficit_ctx}. "
                        "Configura un interruptor de pausa de sesión para detenerlo."
                    ),
                    target="ev",
                    bypass_quiet_hours=True,
                )
            )
        _ensure_trydan_safe(reason_cmd)
        if _is_load_active("ev"):
            state.ev_step_down_confirm_count = 0
        state.ev_deficit_since = None
        if reason_plan not in reasons:
            reasons.append(reason_plan)

    if (
        (
            effective_mode not in (OperatingMode.AUTO_SOLAR, OperatingMode.AUTO_EV_MODULATED)
            and not (effective_mode == OperatingMode.FORCE_EV and comfort_priority)
        )
        or degraded
    ) and _is_load_active("ev"):
        state.ev_step_down_confirm_count = 0

    if effective_mode == OperatingMode.MANUAL_TOTAL:
        state.ev_deficit_since = None
        reasons.append("manual_total_active_zero_commands")
    elif effective_mode == OperatingMode.PAUSED:
        state.ev_deficit_since = None
        reasons.append("mode_paused")
        if _is_load_active("ev"):
            state.ev_pause_resume_since = None
            if snapshot.ev_paused:
                state.ev_pause_resume_requested_at = None
        _release_disallowed_solar_aux()
        _shed_solar_aux("paused")
        _ensure_trydan_safe("paused_safe_fallback")
    elif effective_mode == OperatingMode.HOUSE_PRIORITY:
        state.ev_deficit_since = None
        reasons.append("mode_house_priority")
        if _is_load_active("ev"):
            state.ev_pause_resume_since = None
            if snapshot.ev_paused:
                state.ev_pause_resume_requested_at = None
        _release_disallowed_solar_aux()
        _shed_solar_aux("house_priority")
        _ensure_trydan_safe("house_priority_safe_fallback")
    elif degraded:
        state.ev_deficit_since = None
        reasons.append("degraded_stale_or_missing_local_modbus")
        if _is_load_active("ev"):
            state.ev_pause_resume_since = None
            if snapshot.ev_paused:
                state.ev_pause_resume_requested_at = None
        alerts.append(
            AlertItem(
                alert_id="degraded_telemetry",
                severity="warning",
                title="Telemetría degradada",
                detail="Falta dato local fresco o válido. Arranques y subidas congelados.",
                target="telemetry",
                bypass_quiet_hours=True,
            )
        )
        _release_disallowed_solar_aux()
        _ensure_trydan_safe("degraded_safe_fallback")
        if (
            snapshot.grid_power_w is not None
            and snapshot.grid_power_w > config.import_shed_threshold_w
        ):
            _shed_solar_aux("degraded_grid_import", force_safety=True)
            reasons.append("degraded_shed_aux")
        elif safe_hold:
            # Surplus that justified solar-owned loads can no longer be verified: release
            # them (respecting cycle locks / shower veto) instead of running blind for hours.
            _shed_solar_aux("safe_hold_unverified_surplus")
            reasons.append("safe_hold_shed_aux")
    elif effective_mode == OperatingMode.FORCE_EV and not comfort_priority:
        state.ev_deficit_since = None
        reasons.append("mode_force_ev")
        _release_disallowed_solar_aux()
        ev_full = snapshot.ev_soc is not None and snapshot.ev_soc >= config.ev_target_soc
        if ev_full:
            reasons.append("ev_target_soc_reached")
            _ensure_trydan_safe("ev_target_soc_reached")
        elif _is_blocked("ev") and not ev_ext_paused and not state.ev_quarantined:
            reasons.append("ev_blocked")
            _ensure_trydan_safe("ev_blocked")
        elif ev_pause_manual:
            reasons.append("ev_manual_paused")
        elif snapshot.ev_connected and not _is_blocked("ev") and not state.ev_quarantined:
            if battery_emergency_or_grid_charge:
                _shed_managed_for_battery_emergency()
            # Setpoint follows the common ICP headroom (export is not credited): ev_max_amps
            # alone (32 A ≈ 7.1 kW) exceeds typical contracted power.
            ev_draw_w = snapshot.ev_power_w if (snapshot.ev_charging and ev_fresh) else 0.0
            room_real_w = _icp_room_w(include_reserved=False)
            room_w = _icp_room_w()
            in_modulated = bool(snapshot.ev_mode and "minima" in snapshot.ev_mode.lower())
            pending_mode = _pending_ev_mode()
            if (
                battery_emergency_or_grid_charge
                and not ev_ext_paused
                and not _is_protected("ev")
                and (
                    icp_low
                    or battery_grid_charging
                    or max(0.0, snapshot.grid_power_w or 0.0) > config.import_shed_threshold_w
                )
                and (ev_actively_charging or in_modulated or pending_mode == TRYDAN_MODE_MODULATED)
            ):
                _request_ev_true_pause(
                    "battery_emergency_or_grid_charge",
                    "ev_paused_battery_emergency",
                )
                wants_mode = False
            else:
                wants_mode = (
                    bool(snapshot.ev_mode)
                    and not in_modulated
                    and pending_mode != TRYDAN_MODE_MODULATED
                )
            if room_w is not None and not battery_emergency_or_grid_charge:
                ev_target_w = config.ev_max_amps * voltage_v
                ev_needed_delta_w = max(0.0, ev_target_w - ev_draw_w)
                if wants_mode or snapshot.ev_min_amps_a < config.ev_max_amps:
                    deficit_w = ev_needed_delta_w + config.step_up_margin_w - room_w
                else:
                    deficit_w = 0.0
                if room_real_w is not None and room_real_w < 0.0:
                    deficit_w = max(deficit_w, -room_real_w)
                _shed_aux_for_icp_deficit(deficit_w, "force_ev_priority")
            settle_ok = (
                state.last_ev_command_at is None
                or (snapshot.now - state.last_ev_command_at).total_seconds()
                >= config.settle_seconds
            )
            stop_elapsed = (
                state.ev_stopped_at is None
                or (snapshot.now - state.ev_stopped_at).total_seconds()
                >= config.ev_min_stop_seconds
            )
            real_icp_over = room_real_w is not None and room_real_w < 0.0
            down_cap_a = (
                math.floor((ev_draw_w + room_real_w) / voltage_v)
                if real_icp_over and room_real_w is not None
                else None
            )
            if pause_requested_this_tick:
                pass
            elif down_cap_a is not None and down_cap_a < config.ev_min_amps:
                # Even min amps do not fit under the ICP: fall back to solar-only mode.
                rec_ev_amps = config.ev_min_amps
                _ensure_trydan_safe("force_ev_icp_overload")
                reasons.append("force_ev_paused_icp_overload")
            elif down_cap_a is not None and down_cap_a < snapshot.ev_min_amps_a:
                # Step-downs are safety-relevant: immediate, no settle wait.
                rec_ev_amps = down_cap_a
                _emit(
                    LoadAction(
                        target="ev_min_amps",
                        action="set",
                        value=down_cap_a,
                        reason="force_ev_icp_cap",
                    )
                )
                _mark_decrease("ev")
                _ev_cmd_mark()
                if _mirrors("ev") and ev_actively_charging:
                    tick["freed_w"] = float(tick["freed_w"]) + max(
                        0.0, ev_draw_w - down_cap_a * voltage_v
                    )
                reasons.append(f"force_ev_icp_step_down:{down_cap_a}A")
            elif not ev_fresh:
                _handle_stale_ev_fallback(in_modulated)
            elif (
                snapshot.ev_pause_switch_configured and snapshot.ev_paused and state.ev_pause_owned
            ):
                if not state.ev_pause_confirmed:
                    if (
                        "ev_pause_confirming" not in reasons
                        and "ev_pause_failed_to_stop" not in reasons
                    ):
                        reasons.append("ev_pause_confirming")
                elif (
                    not ev_ext_paused
                    and not battery_emergency_or_grid_charge
                    and not aux_rearm_hold_active
                    and snapshot.ev_pause_switch_available
                    and state.ev_pause_resume_requested_at is None
                    and stop_elapsed
                    and settle_ok
                    and not tick["decreased"]
                ):
                    _emit(
                        LoadAction(
                            target="ev_pause",
                            action="turn_off",
                            reason="force_ev_resume",
                        )
                    )
                    _ev_cmd_mark()
                    if _is_load_active("ev"):
                        state.ev_pause_resume_requested_at = snapshot.now
                    reasons.append("ev_resumed_force_ev")
                elif not stop_elapsed:
                    reasons.append("force_ev_waiting_min_stop")
            elif (
                not in_modulated
                and pending_mode != TRYDAN_MODE_MODULATED
                and not stop_elapsed
            ):
                rec_ev_amps = config.ev_min_amps
                reasons.append("force_ev_waiting_min_stop")
            else:
                up_cap_a = (
                    config.ev_max_amps
                    if room_w is None
                    else min(
                        config.ev_max_amps,
                        math.floor((ev_draw_w + room_w - config.step_up_margin_w) / voltage_v),
                    )
                )
                can_scale_up = wants_mode or (
                    in_modulated and pending_mode is None and ev_real_power_for_step_up
                )
                wants_up = can_scale_up and up_cap_a > snapshot.ev_min_amps_a
                if battery_emergency_or_grid_charge or aux_rearm_hold_active:
                    reasons.append("force_ev_inhibited_battery_emergency")
                elif (wants_mode or wants_up) and tick["decreased"]:
                    reasons.append("force_ev_deferred_after_shed")
                else:
                    if wants_mode:
                        _emit_ev_mode(TRYDAN_MODE_MODULATED, "force_ev")
                    elif pending_mode == TRYDAN_MODE_MODULATED and not in_modulated:
                        reasons.append("force_ev_mode_pending")
                    elif (
                        in_modulated
                        and pending_mode is None
                        and up_cap_a > snapshot.ev_min_amps_a
                        and not ev_real_power_for_step_up
                    ):
                        reasons.append("ev_waiting_real_power")
                    if wants_up and (settling_rem_s > 0 or not settle_ok):
                        reasons.append("force_ev_step_up_settling")
                    elif wants_up:
                        rec_ev_amps = up_cap_a
                        _emit(
                            LoadAction(
                                target="ev_min_amps",
                                action="set",
                                value=up_cap_a,
                                reason="force_ev",
                            ),
                            nominal_delta_w=max(0.0, up_cap_a * voltage_v - ev_draw_w),
                        )
                        _ev_cmd_mark()
    else:
        is_modulated_mode = effective_mode == OperatingMode.AUTO_EV_MODULATED
        in_modulated = bool(snapshot.ev_mode and "minima" in snapshot.ev_mode.lower())
        ev_wants_solar = (
            snapshot.ev_connected
            and not _is_blocked("ev")
            and not state.ev_quarantined
            and (snapshot.ev_soc is None or snapshot.ev_soc < config.ev_target_soc)
        )
        settle_ok = (
            state.last_ev_command_at is None
            or (snapshot.now - state.last_ev_command_at).total_seconds() >= config.settle_seconds
        )
        grid_import_w = max(0.0, snapshot.grid_power_w or 0.0)
        bat_discharge_w = (
            max(0.0, snapshot.battery_power_w)
            if (snapshot.battery_power_w is not None and bat_power_reliable)
            else 0.0
        )
        effective_import_w = grid_import_w + bat_discharge_w
        aux_over_budget = (
            grid_import_w > config.import_shed_threshold_w
            or bat_discharge_w > config.battery_discharge_shed_w
        )

        target_heater_temp = (
            config.heater_target_temp_c + config.extra_shower_temp_boost_c
            if extra_shower_active
            else config.heater_target_temp_c
        )
        heater_temp_ok = (
            snapshot.heater_temp_c is not None and snapshot.heater_temp_c >= target_heater_temp
        )
        heater_controllable = (
            not _is_blocked("heater") and not state.heater_quarantined and not heater_ext_paused
        )
        heater_can_turn_off_opt = (
            not shower_veto_active
            and not _is_protected("heater")
            and _cycle_lock_remaining("heater") == 0
        )
        pool_cooldown_active = (
            state.pool_cooldown_until is not None and snapshot.now < state.pool_cooldown_until
        )
        pool_quota_exhausted = state.pool_minutes_today >= config.pool_daily_max_minutes
        pool_controllable = (
            pool_in_season
            and not _is_blocked("pool")
            and not state.pool_quarantined
            and not pool_ext_paused
        )
        pool_can_turn_off_opt = not _is_protected("pool") and _cycle_lock_remaining("pool") == 0

        # ================= Phase 1: every decrease (safety first) =================
        _release_disallowed_solar_aux()
        if battery_emergency_or_grid_charge:
            _shed_managed_for_battery_emergency()
        # Real (measured, not virtual) ICP overload: cut solar-owned aux loads right away,
        # bypassing cycle locks and shower veto — the main breaker must never trip.
        if (
            snapshot.grid_power_w is not None
            and config.contracted_power_w > 0
            and snapshot.grid_power_w > config.contracted_power_w - config.icp_margin_w
            and _shed_solar_aux("icp_overload", force_safety=True)
        ):
            reasons.append("icp_overload_shed_aux")

        ev_increase_kind: str | None = None

        def _evaluate_fv_exclusivo_pause_or_resume(*, allow_start: bool) -> None:
            nonlocal ev_increase_kind
            if ev_ext_paused:
                reasons.append("ev_external_override_paused")
                state.ev_deficit_since = None
                if _is_load_active("ev"):
                    state.ev_step_down_confirm_count = 0
                    state.ev_pause_resume_since = None
                return
            if ev_pause_manual:
                reasons.append("ev_manual_paused")
                state.ev_deficit_since = None
                if _is_load_active("ev"):
                    state.ev_step_down_confirm_count = 0
                return
            if not ev_wants_solar:
                state.ev_deficit_since = None
                if _is_load_active("ev"):
                    state.ev_step_down_confirm_count = 0
                    state.ev_pause_resume_since = None
                return
            if not snapshot.ev_pause_switch_available and state.ev_pause_owned:
                reasons.append("ev_pause_switch_unavailable")
                state.ev_deficit_since = None
                if _is_load_active("ev"):
                    state.ev_step_down_confirm_count = 0
                    state.ev_pause_resume_since = None
                return
            if snapshot.ev_pause_switch_configured and snapshot.ev_paused and state.ev_pause_owned:
                state.ev_deficit_since = None
                if _is_load_active("ev"):
                    state.ev_step_down_confirm_count = 0
                if not state.ev_pause_confirmed:
                    if _is_load_active("ev"):
                        state.ev_pause_resume_since = None
                    if (
                        "ev_pause_confirming" not in reasons
                        and "ev_pause_failed_to_stop" not in reasons
                    ):
                        reasons.append("ev_pause_confirming")
                    return
                if state.ev_pause_resume_requested_at is not None:
                    return
                stop_elapsed = (
                    state.ev_stopped_at is None
                    or (snapshot.now - state.ev_stopped_at).total_seconds()
                    >= config.ev_min_stop_seconds
                )
                if not stop_elapsed:
                    reasons.append("ev_resume_waiting_min_stop")
                    if _is_load_active("ev"):
                        state.ev_pause_resume_since = None
                elif not ev_fresh:
                    reasons.append("ev_telemetry_stale")
                    if _is_load_active("ev"):
                        state.ev_pause_resume_since = None
                elif not battery_reliable:
                    reasons.append("ev_blocked_battery_telemetry_unreliable")
                    if _is_load_active("ev"):
                        state.ev_pause_resume_since = None
                elif bat_discharge_w > 0.0:
                    reasons.append("ev_resume_blocked_battery_discharge")
                    if _is_load_active("ev"):
                        state.ev_pause_resume_since = None
                elif not snapshot.ev_pause_switch_available:
                    reasons.append("ev_pause_switch_unavailable")
                    if _is_load_active("ev"):
                        state.ev_pause_resume_since = None
                elif battery_emergency_or_grid_charge or aux_rearm_hold_active:
                    reasons.append("ev_resume_blocked_battery_emergency")
                    if _is_load_active("ev"):
                        state.ev_pause_resume_since = None
                else:
                    ev_increase_kind = "resume"
                return
            if (
                state.ev_pause_owned
                and state.ev_pause_requested_at is not None
                and 0.0
                <= (snapshot.now - state.ev_pause_requested_at).total_seconds()
                < config.ev_pause_confirm_seconds
            ):
                state.ev_deficit_since = None
                if (
                    "ev_pause_confirming" not in reasons
                    and "ev_pause_failed_to_stop" not in reasons
                ):
                    reasons.append("ev_pause_confirming")
                return

            if (
                battery_emergency_or_grid_charge
                and ev_actively_charging
                and not _is_protected("ev")
                and (
                    icp_low
                    or battery_grid_charging
                    or grid_import_w > config.import_shed_threshold_w
                )
            ):
                state.ev_deficit_since = None
                _request_ev_true_pause(
                    "battery_emergency_or_grid_charge",
                    "ev_paused_battery_emergency",
                )
                return

            # Not paused by switch: guard against sustained/important battery drain in Mode 3.
            low_reserve_fv_discharging = (
                ev_low_reserve
                and ev_actively_charging
                and bat_power_reliable
                and bat_discharge_w > 0.0
            )
            if low_reserve_fv_discharging:
                state.ev_deficit_since = None
                if _is_load_active("ev"):
                    state.ev_step_down_confirm_count += 1
                important_discharge = bat_discharge_w > config.battery_discharge_shed_w
                sustained_discharge = (
                    _is_load_active("ev")
                    and state.ev_step_down_confirm_count >= config.ev_low_reserve_confirm_count
                )
                if important_discharge or sustained_discharge or state.ev_pause_owned:
                    _request_ev_true_pause(
                        "low_reserve_battery_discharge",
                        "ev_low_reserve_battery_discharge",
                    )
                else:
                    reasons.append("ev_low_reserve_discharge_confirming")
                return

            if _is_load_active("ev"):
                state.ev_step_down_confirm_count = 0

            fv_deficit = (
                bat_discharge_w > config.battery_discharge_shed_w
                or grid_import_w > config.import_shed_threshold_w
                or effective_import_w > config.import_shed_threshold_w
                or icp_low
            )
            if is_modulated_mode and ev_actively_charging and fv_deficit:
                if icp_low:
                    state.ev_deficit_since = None
                    _request_ev_true_pause(
                        "icp_overload_ev_charging", "ev_fv_exclusivo_deficit"
                    )
                elif state.ev_deficit_since is None:
                    state.ev_deficit_since = snapshot.now
                    reasons.append("ev_fv_exclusivo_deficit_holding")
                elif (
                    snapshot.now - state.ev_deficit_since
                ).total_seconds() < config.ev_deficit_pause_hold_seconds:
                    reasons.append("ev_fv_exclusivo_deficit_holding")
                else:
                    state.ev_deficit_since = None
                    _request_ev_true_pause(
                        "ev_fv_exclusivo_deficit", "ev_fv_exclusivo_deficit"
                    )
                return
            state.ev_deficit_since = None

            if allow_start and not battery_emergency_or_grid_charge and not aux_rearm_hold_active:
                stop_elapsed = (
                    state.ev_stopped_at is None
                    or (snapshot.now - state.ev_stopped_at).total_seconds()
                    >= config.ev_min_stop_seconds
                )
                if stop_elapsed and state.ev_pause_requested_at is None and not fv_deficit:
                    ev_increase_kind = "start"

        if comfort_priority:
            # Release the EV's grid floor and wait for measured headroom before starting.
            if not ev_ext_paused and not state.ev_quarantined and not _is_blocked("ev"):
                _ensure_trydan_safe("heater_comfort_priority")
            if _is_load_active("ev"):
                state.ev_pause_resume_since = None
            reasons.append("heater_comfort_priority")
            _evaluate_fv_exclusivo_pause_or_resume(allow_start=False)
        elif effective_mode in (OperatingMode.OBSERVING, OperatingMode.AUTO_SOLAR):
            _ensure_trydan_safe("auto_solar_single_loop_mode_3")
            reasons.append("trydan_local_fv_exclusivo")
            _evaluate_fv_exclusivo_pause_or_resume(allow_start=False)
        elif is_modulated_mode:
            pending_mode = _pending_ev_mode()
            effective_in_modulated = in_modulated or (
                pending_mode == TRYDAN_MODE_MODULATED and ev_actively_charging
            )
            low_reserve_discharging = (
                not ev_ext_paused
                and not ev_pause_manual
                and ev_wants_solar
                and ev_fresh
                and effective_in_modulated
                and ev_low_reserve
                and bat_power_reliable
                and bat_discharge_w > 0.0
            )
            low_reserve_min_mod_deficit = (
                not ev_ext_paused
                and not ev_pause_manual
                and ev_wants_solar
                and ev_fresh
                and effective_in_modulated
                and ev_low_reserve
                and snapshot.ev_min_amps_a <= config.ev_min_amps
                and effective_import_w > config.battery_discharge_shed_w
            )
            if effective_in_modulated and (
                low_reserve_discharging or low_reserve_min_mod_deficit
            ):
                if _is_load_active("ev"):
                    state.ev_step_down_confirm_count += 1
            elif effective_in_modulated and _is_load_active("ev"):
                state.ev_step_down_confirm_count = 0
            sustained_low_reserve_discharge = (
                low_reserve_discharging
                and _is_load_active("ev")
                and state.ev_step_down_confirm_count >= config.ev_low_reserve_confirm_count
            )
            sustained_low_reserve_deficit = (
                low_reserve_min_mod_deficit
                and _is_load_active("ev")
                and state.ev_step_down_confirm_count >= config.ev_low_reserve_confirm_count
            )
            immediate_low_reserve_min_mod_deficit = low_reserve_min_mod_deficit and (
                grid_import_w > config.import_shed_threshold_w
                or effective_import_w > config.import_shed_threshold_w
            )
            emergency_import = (
                grid_import_w >= config.emergency_import_w
                or effective_import_w >= config.emergency_import_w
                or icp_low
                or (ev_low_reserve and bat_discharge_w > config.battery_discharge_shed_w)
                or sustained_low_reserve_discharge
                or immediate_low_reserve_min_mod_deficit
                or sustained_low_reserve_deficit
            )
            min_run_elapsed = (
                state.ev_started_at is None
                or (snapshot.now - state.ev_started_at).total_seconds() >= config.ev_min_run_seconds
            )

            def _ev_pause_to_mode_3(reason_cmd: str, reason_plan: str) -> None:
                nonlocal rec_ev_amps
                if min_run_elapsed or emergency_import:
                    if ev_low_reserve and (
                        ev_actively_charging
                        or low_reserve_discharging
                        or low_reserve_min_mod_deficit
                    ):
                        _request_ev_true_pause(reason_cmd, reason_plan)
                        return
                    rec_ev_amps = config.ev_min_amps
                    if snapshot.ev_min_amps_a != config.ev_min_amps:
                        _emit(
                            LoadAction(
                                target="ev_min_amps",
                                action="set",
                                value=config.ev_min_amps,
                                reason=reason_cmd,
                            )
                        )
                        _mark_decrease("ev")
                    _emit_ev_mode(TRYDAN_MODE_SOLAR_ONLY, reason_cmd, stopped=True)
                    if _is_load_active("ev"):
                        state.ev_step_down_confirm_count = 0
                    reasons.append(reason_plan)
                else:
                    rec_ev_amps = config.ev_min_amps
                    reasons.append("ev_hold_min_run_6a")

            def _ev_safety_import_reduce(import_w: float) -> None:
                nonlocal rec_ev_amps
                if not (settle_ok or emergency_import):
                    reasons.append("ev_waiting_settle_before_drop")
                    return
                excess_w = max(import_w, abs(icp_headroom_w or 0.0) if icp_low else 0.0)
                drop_a = max(1, math.ceil(excess_w / voltage_v))
                next_a = snapshot.ev_min_amps_a - drop_a
                if next_a < config.ev_min_amps:
                    _ev_pause_to_mode_3("safety_drop_below_min", "ev_safety_paused_to_mode_3")
                else:
                    rec_ev_amps = next_a
                    _emit(
                        LoadAction(
                            target="ev_min_amps",
                            action="set",
                            value=next_a,
                            reason="safety_import_reduction",
                        )
                    )
                    _mark_decrease("ev")
                    _ev_cmd_mark()
                    if _mirrors("ev") and ev_actively_charging:
                        tick["freed_w"] = float(tick["freed_w"]) + max(
                            0.0, (snapshot.ev_min_amps_a - next_a) * voltage_v
                        )
                    reasons.append(f"ev_safety_step_down:{next_a}A")

            if ev_ext_paused:
                state.ev_deficit_since = None
                reasons.append("ev_external_override_paused")
                if _is_load_active("ev"):
                    state.ev_pause_resume_since = None
            elif ev_pause_manual:
                state.ev_deficit_since = None
                reasons.append("ev_manual_paused")
                if in_modulated or pending_mode == TRYDAN_MODE_MODULATED:
                    _ensure_trydan_safe("ev_manual_paused")
            elif not ev_wants_solar:
                state.ev_deficit_since = None
                reasons.append("ev_not_connected_or_full")
                if _is_load_active("ev"):
                    state.ev_pause_resume_since = None
                _ensure_trydan_safe("ev_idle_or_full")
            elif not ev_fresh:
                state.ev_deficit_since = None
                if _is_load_active("ev"):
                    state.ev_pause_resume_since = None
                in_mod_for_stale = (
                    in_modulated and pending_mode != TRYDAN_MODE_SOLAR_ONLY
                ) or (pending_mode == TRYDAN_MODE_MODULATED and snapshot.ev_charging)
                if (
                    grid_import_w > config.import_shed_threshold_w
                    or bat_discharge_w > config.battery_discharge_shed_w
                    or icp_low
                ) and in_mod_for_stale:
                    _ev_safety_import_reduce(effective_import_w)
                else:
                    _handle_stale_ev_fallback(in_mod_for_stale)
            elif (
                snapshot.ev_pause_switch_configured and snapshot.ev_paused and state.ev_pause_owned
            ):
                state.ev_deficit_since = None
                if in_modulated:
                    _ensure_trydan_safe("ev_paused_mode_3")
                _evaluate_fv_exclusivo_pause_or_resume(allow_start=False)
            elif pending_mode == TRYDAN_MODE_SOLAR_ONLY:
                state.ev_deficit_since = None
                if (
                    (icp_low or battery_emergency_or_grid_charge)
                    and ev_actively_charging
                    and snapshot.ev_pause_switch_configured
                    and not _is_protected("ev")
                ):
                    if battery_emergency_or_grid_charge:
                        _request_ev_true_pause(
                            "battery_emergency_or_grid_charge",
                            "ev_paused_battery_emergency",
                        )
                    else:
                        _request_ev_true_pause(
                            "icp_overload_ev_charging", "ev_fv_exclusivo_deficit"
                        )
                elif ev_low_reserve and (
                    ev_actively_charging or low_reserve_discharging or low_reserve_min_mod_deficit
                ):
                    if (
                        bat_discharge_w > config.battery_discharge_shed_w
                        or sustained_low_reserve_discharge
                        or immediate_low_reserve_min_mod_deficit
                        or sustained_low_reserve_deficit
                    ):
                        _request_ev_true_pause(
                            "low_reserve_battery_discharge",
                            "ev_low_reserve_battery_discharge",
                        )
                    else:
                        reasons.append("ev_low_reserve_discharge_confirming")
                else:
                    reasons.append("ev_mode_pending")
            elif (
                battery_emergency_or_grid_charge
                and not _is_protected("ev")
                and (ev_actively_charging or in_modulated or pending_mode == TRYDAN_MODE_MODULATED)
                and (
                    icp_low
                    or battery_grid_charging
                    or grid_import_w > config.import_shed_threshold_w
                )
            ):
                state.ev_deficit_since = None
                _request_ev_true_pause(
                    "battery_emergency_or_grid_charge",
                    "ev_paused_battery_emergency",
                )
            elif not in_modulated and pending_mode != TRYDAN_MODE_MODULATED:
                _evaluate_fv_exclusivo_pause_or_resume(allow_start=True)
            elif pending_mode == TRYDAN_MODE_MODULATED and not ev_actively_charging:
                state.ev_deficit_since = None
                if (
                    emergency_import
                    or grid_import_w > config.import_shed_threshold_w
                    or bat_discharge_w > config.battery_discharge_shed_w
                    or effective_import_w > config.import_shed_threshold_w
                    or (ev_low_reserve and bat_discharge_w > 0.0)
                    or icp_low
                ):
                    _ev_pause_to_mode_3(
                        "safety_abort_pending_start", "ev_safety_paused_to_mode_3"
                    )
                else:
                    reasons.append("ev_mode_pending")
            else:
                state.ev_deficit_since = None
                if emergency_import:
                    if config.ev_grid_assist_enabled:
                        assist_block = _ev_grid_assist_block_reason(
                            snapshot,
                            config,
                            state,
                            degraded=degraded,
                            ev_fresh=ev_fresh,
                            bat_discharge_w=bat_discharge_w,
                            ev_low_reserve=ev_low_reserve,
                            battery_reliable=battery_reliable,
                        )
                        if assist_block is not None:
                            ev_grid_assist_status = f"blocked:{assist_block}"
                            reasons.append(f"ev_grid_assist_blocked:{assist_block}")
                    if ev_low_reserve and bat_discharge_w > 0.0:
                        reasons.append("ev_low_reserve_battery_discharge")
                    _ev_safety_import_reduce(effective_import_w)
                elif config.ev_grid_assist_enabled:
                    p_min_w = config.ev_min_amps * voltage_v
                    keep_threshold_w = p_min_w * (1.0 - config.ev_grid_assist_max_fraction)
                    ewma_w = (
                        state.ev_surplus_ewma_w
                        if state.ev_surplus_ewma_w is not None
                        else ev_avail_surplus_w
                    )
                    if ewma_w < keep_threshold_w:
                        if state.ev_grid_assist_low_since is None:
                            state.ev_grid_assist_low_since = snapshot.now
                    else:
                        state.ev_grid_assist_low_since = None
                    low_avg_expired = (
                        state.ev_grid_assist_low_since is not None
                        and (snapshot.now - state.ev_grid_assist_low_since).total_seconds()
                        >= config.ev_grid_assist_stop_after_seconds
                    )
                    assist_block = _ev_grid_assist_block_reason(
                        snapshot,
                        config,
                        state,
                        degraded=degraded,
                        ev_fresh=ev_fresh,
                        bat_discharge_w=bat_discharge_w,
                        ev_low_reserve=ev_low_reserve,
                        battery_reliable=battery_reliable,
                    )
                    max_assist_w = p_min_w * config.ev_grid_assist_max_fraction
                    assist_import_limit_w = max(
                        config.import_shed_threshold_w,
                        max_assist_w + EV_GRID_ASSIST_NOISE_TOLERANCE_W,
                    )

                    if assist_block is not None:
                        ev_grid_assist_status = f"blocked:{assist_block}"
                        if (
                            grid_import_w > config.import_shed_threshold_w
                            or bat_discharge_w > config.battery_discharge_shed_w
                            or (ev_low_reserve and bat_discharge_w > 0.0)
                        ):
                            reasons.append(f"ev_grid_assist_blocked:{assist_block}")
                            if ev_low_reserve and bat_discharge_w > 0.0:
                                reasons.append("ev_low_reserve_battery_discharge")
                            _ev_safety_import_reduce(effective_import_w)
                        else:
                            ev_increase_kind = "step_up"
                    elif low_avg_expired:
                        ev_grid_assist_status = "stopped_low_avg"
                        if settle_ok:
                            _ev_pause_to_mode_3(
                                "ev_grid_assist_stop_low_avg", "ev_grid_assist_stop_low_avg"
                            )
                        else:
                            reasons.append("ev_waiting_settle_before_drop")
                    elif effective_import_w > assist_import_limit_w:
                        reclaimable_to_min_w = max(
                            0.0, (snapshot.ev_min_amps_a - config.ev_min_amps) * voltage_v
                        )
                        if (
                            snapshot.ev_min_amps_a > config.ev_min_amps
                            and ewma_w >= keep_threshold_w
                            and (effective_import_w - reclaimable_to_min_w) <= assist_import_limit_w
                        ):
                            if settle_ok:
                                drop_a = max(1, math.ceil(effective_import_w / voltage_v))
                                next_a = max(config.ev_min_amps, snapshot.ev_min_amps_a - drop_a)
                                rec_ev_amps = next_a
                                _emit(
                                    LoadAction(
                                        target="ev_min_amps",
                                        action="set",
                                        value=next_a,
                                        reason="safety_import_reduction",
                                    )
                                )
                                _mark_decrease("ev")
                                _ev_cmd_mark()
                                reasons.append(f"ev_safety_step_down:{next_a}A")
                            else:
                                reasons.append("ev_waiting_settle_before_drop")
                        else:
                            _ev_safety_import_reduce(effective_import_w)
                    elif (
                        snapshot.ev_min_amps_a > config.ev_min_amps
                        and grid_import_w > config.import_shed_threshold_w
                    ):
                        if settle_ok:
                            drop_a = max(1, math.ceil(grid_import_w / voltage_v))
                            next_a = max(config.ev_min_amps, snapshot.ev_min_amps_a - drop_a)
                            rec_ev_amps = next_a
                            _emit(
                                LoadAction(
                                    target="ev_min_amps",
                                    action="set",
                                    value=next_a,
                                    reason="safety_import_reduction",
                                )
                            )
                            _mark_decrease("ev")
                            _ev_cmd_mark()
                            reasons.append(f"ev_safety_step_down:{next_a}A")
                        else:
                            reasons.append("ev_waiting_settle_before_drop")
                    else:
                        if grid_import_w > 0.0 and snapshot.ev_charging:
                            ev_grid_assist_w = round(min(snapshot.ev_power_w, grid_import_w), 1)
                        if ev_grid_assist_w > 0.0 or ewma_w < p_min_w:
                            ev_grid_assist_status = "active"
                            reasons.append(f"ev_grid_assist:{round(ev_grid_assist_w)}W")
                        else:
                            ev_grid_assist_status = "standby"
                        if grid_import_w <= config.import_shed_threshold_w:
                            ev_increase_kind = "step_up"
                elif (
                    grid_import_w > config.import_shed_threshold_w
                    or bat_discharge_w > config.battery_discharge_shed_w
                    or (ev_low_reserve and bat_discharge_w > 0.0)
                    or icp_low
                ):
                    reasons.append("ev_grid_assist_blocked:disabled")
                    if ev_low_reserve and bat_discharge_w > 0.0:
                        reasons.append("ev_low_reserve_battery_discharge")
                    _ev_safety_import_reduce(effective_import_w)
                elif (
                    ev_fresh
                    and not ev_actively_charging
                    and pending_mode is None
                    and ev_budget_w < config.ev_min_amps * voltage_v
                ):
                    _ev_pause_to_mode_3(
                        "ev_no_power_insufficient_surplus", "ev_safety_paused_to_mode_3"
                    )
                else:
                    ev_increase_kind = "step_up"

                if ev_increase_kind == "step_up":
                    if pending_mode is not None:
                        ev_increase_kind = None
                        reasons.append("ev_mode_pending")
                    elif not ev_real_power_for_step_up:
                        ev_increase_kind = None
                        reasons.append("ev_waiting_real_power")

        # Heater decreases (1054 W real + shower veto M02 + extra shower M03)
        if not (snapshot.heater_on and state.heater_solar_owned):
            state.heater_shed_since = None
        if (
            heater_controllable
            and snapshot.heater_on
            and state.heater_solar_owned
            and rec_heater_on
        ):
            # Lower-priority solar-owned pool still on: shed that first.
            lower_aux_still_on = (
                pool_in_season
                and snapshot.pool_on
                and state.pool_solar_owned
                and rec_pool_on
                and _outranks("heater", "pool")
            )
            if heater_temp_ok and heater_can_turn_off_opt:
                _aux_turn_off("heater", "heater_target_temp", cooldown=False, handoff=True)
                reasons.append("heater_reached_target_temp")
            elif (
                aux_over_budget
                and heater_can_turn_off_opt
                and not handoff_active
                and not state.heater_comfort_owned
                and not comfort_priority
            ):
                # Surplus vanished (clouds): a solar-started heater must not keep drawing
                # ~1 kW from grid or house battery until it reaches temperature.
                if lower_aux_still_on:
                    reasons.append("heater_shed_deferred_lower_priority_on")
                elif state.heater_shed_since is None:
                    state.heater_shed_since = snapshot.now
                    reasons.append("heater_shed_holding")
                elif (
                    snapshot.now - state.heater_shed_since
                ).total_seconds() >= config.aux_shed_hold_seconds:
                    _aux_turn_off("heater", "heater_grid_or_bat", cooldown=False, handoff=True)
                    reasons.append("heater_shed_grid_or_bat")
            elif not aux_over_budget:
                state.heater_shed_since = None

        # Hot-water comfort guarantee (planner directive; grid allowed while it holds)
        if (
            state.heater_comfort_owned
            and not snapshot.heater_on
            and (
                state.heater_last_changed_at is None
                or (snapshot.now - state.heater_last_changed_at).total_seconds() > 120
            )
        ):
            state.heater_comfort_owned = False  # switched off outside the orchestrator
        comfort_running_s = (
            (snapshot.now - state.heater_last_changed_at).total_seconds()
            if state.heater_comfort_owned and state.heater_last_changed_at is not None
            else 0.0
        )
        if (
            state.heater_comfort_owned
            and snapshot.heater_on
            and rec_heater_on
            and (
                state.heater_thermostat_idle
                or comfort_running_s >= config.heater_comfort_max_minutes * 60
            )
        ):
            # No-progress guards: the appliance thermostat already cut (water is hot), or
            # the run exceeded the physical maximum (frozen probe / failed element).
            timed_out = not state.heater_thermostat_idle
            _aux_turn_off(
                "heater",
                "heater_comfort_timeout" if timed_out else "heater_comfort_thermostat",
                cooldown=False,
                handoff=False,
            )
            if timed_out:
                state.heater_comfort_lockout_until = snapshot.now + timedelta(
                    minutes=config.heater_comfort_lockout_minutes
                )
                alerts.append(
                    AlertItem(
                        alert_id="heater_comfort_timeout",
                        severity="warning",
                        target="heater",
                        title="Termo: calentamiento de confort detenido",
                        detail=(
                            f"Ha superado {config.heater_comfort_max_minutes} min sin alcanzar "
                            "la temperatura. Revisa la sonda del agua y el termostato del termo."
                        ),
                    )
                )
            reasons.append("heater_comfort_timeout" if timed_out else "heater_comfort_thermostat")
            state.heater_comfort_owned = False
        elif (
            state.heater_comfort_owned
            and snapshot.heater_on
            and rec_heater_on
            and heater_controllable
            and not comfort_req
            and _cycle_lock_remaining("heater") == 0
        ):
            if not aux_over_budget and not heater_temp_ok:
                # Solar now covers it: hand the heater over to normal surplus control.
                state.heater_comfort_owned = False
                reasons.append("heater_comfort_to_solar")
            elif not _is_protected("heater"):
                _aux_turn_off("heater", "heater_comfort_done", cooldown=False, handoff=False)
                reasons.append("heater_comfort_done")
        elif (
            comfort_req
            and not comfort_locked
            and heater_controllable
            and config.heater_enabled
            and not snapshot.heater_on
            and not rec_heater_on
            and not tick["decreased"]
            and not icp_low
            and (icp_headroom_w is None or icp_headroom_w >= config.heater_nominal_w)
            and (
                state.heater_last_changed_at is None
                or (snapshot.now - state.heater_last_changed_at).total_seconds()
                >= config.heater_min_off_seconds
            )
        ):
            _aux_turn_on("heater", "heater_comfort_grid", config.heater_nominal_w)
            if _is_load_active("heater"):
                state.heater_comfort_owned = True
            reasons.append("heater_comfort_grid")
        elif comfort_req and snapshot.heater_on and state.heater_solar_owned:
            # Already heating on solar: keep it running through clouds until comfort.
            state.heater_comfort_owned = True

        if comfort_priority and not rec_heater_on:
            reasons.append("heater_comfort_waiting")
            alerts.append(
                AlertItem(
                    alert_id="heater_comfort_waiting",
                    severity="warning",
                    target="heater",
                    title="Agua caliente: arranque previsto pendiente",
                    detail=(
                        "El termo espera margen eléctrico o que termine una protección de ciclo."
                    ),
                )
            )

        # Pool decreases (250 W, daily quota M07)
        if not snapshot.pool_on:
            state.aux_shed_since = None
        elif pool_controllable and rec_pool_on:
            if pool_quota_exhausted and not _is_protected("pool"):
                _aux_turn_off("pool", "pool_daily_quota", cooldown=False, handoff=False)
                reasons.append("pool_daily_quota_reached")
            elif state.pool_solar_owned and pool_can_turn_off_opt:
                lower_aux_still_on = (
                    snapshot.heater_on
                    and state.heater_solar_owned
                    and rec_heater_on
                    and _outranks("pool", "heater")
                )
                if aux_over_budget:
                    if lower_aux_still_on:
                        reasons.append("pool_shed_deferred_lower_priority_on")
                    elif state.aux_shed_since is None:
                        state.aux_shed_since = snapshot.now
                        reasons.append("pool_shed_holding")
                    elif (
                        snapshot.now - state.aux_shed_since
                    ).total_seconds() >= config.aux_shed_hold_seconds:
                        _aux_turn_off("pool", "pool_grid_or_bat", cooldown=True, handoff=False)
                        reasons.append("pool_shed_grid_or_bat")
                else:
                    state.aux_shed_since = None

        # ============ Phase 2/3: priority-ordered allocation of increases ============
        def _ev_auto_reclaim_w() -> float:
            """EV draw the Trydan gives back by itself (solar-following above its floor)."""
            if not ev_fresh or not snapshot.ev_charging:
                return 0.0
            floor_w = snapshot.ev_min_amps_a * voltage_v if in_modulated else 0.0
            return max(0.0, snapshot.ev_power_w - floor_w)

        def _ev_cmd_reclaim_w() -> float:
            """EV floor above min amps that can be released with an explicit step-down."""
            if not (
                is_modulated_mode
                and in_modulated
                and _pending_ev_mode() is None
                and snapshot.ev_charging
                and settle_ok
                and not ev_ext_paused
                and _mirrors("ev")
            ):
                return 0.0
            return max(0.0, (snapshot.ev_min_amps_a - config.ev_min_amps) * voltage_v)

        def _aux_preemptible_w(load_id: str) -> float:
            """Draw of a solar-owned aux load that may be switched off for a higher one."""
            if not _mirrors(load_id):
                return 0.0
            if load_id == "heater":
                if (
                    heater_controllable
                    and snapshot.heater_on
                    and rec_heater_on
                    and state.heater_solar_owned
                    and not state.heater_comfort_owned
                    and heater_can_turn_off_opt
                ):
                    return _effective_heater_draw_w(snapshot, config, state)
                return 0.0
            if (
                pool_controllable
                and snapshot.pool_on
                and rec_pool_on
                and state.pool_solar_owned
                and pool_can_turn_off_opt
            ):
                return (
                    snapshot.pool_power_w
                    if snapshot.pool_power_w is not None
                    else config.pool_nominal_w
                )
            return 0.0

        def _reclaim_from_lower(load_id: str) -> tuple[float, list[tuple[str, float]]]:
            """(auto-reclaim W, [(victim, W)] lowest priority first) below load_id."""
            auto_w = 0.0
            victims: list[tuple[str, float]] = []
            for other in sorted(_FLEX_LOADS, key=_priority_rank, reverse=True):
                if other == load_id or not _outranks(load_id, other):
                    continue
                if other == "ev":
                    auto_w += _ev_auto_reclaim_w()
                    freed_w = _ev_cmd_reclaim_w()
                else:
                    freed_w = _aux_preemptible_w(other)
                if freed_w > 0.0:
                    victims.append((other, freed_w))
            return auto_w, victims

        def _available_surplus_w() -> float:
            """Shared surplus budget (export + eligible battery reclaim - reservations - grants)."""
            return usable_surplus_w - float(tick["granted_w"])

        def _candidate(load_id: str) -> dict[str, object] | None:
            """Eligible increase for load_id with its budget, requirement and power delta."""
            if comfort_priority:
                return None
            spare_w = _available_surplus_w()
            if load_id == "heater":
                if snapshot.battery_configured and not bat_power_reliable:
                    if "battery_telemetry_unreliable" not in reasons:
                        reasons.append("battery_telemetry_unreliable")
                    return None
                if not (
                    heater_controllable
                    and config.heater_enabled
                    and not snapshot.heater_on
                    and not rec_heater_on
                    and not heater_temp_ok
                ):
                    return None
                auto_w, victims = _reclaim_from_lower("heater")
                return {
                    "own": spare_w,
                    "auto": auto_w,
                    "victims": victims,
                    "req": config.heater_start_export_w,
                    "delta": config.heater_nominal_w,
                }
            if load_id == "pool":
                if snapshot.battery_configured and not bat_power_reliable:
                    if "battery_telemetry_unreliable" not in reasons:
                        reasons.append("battery_telemetry_unreliable")
                    return None
                if not (
                    pool_controllable
                    and config.pool_enabled
                    and not snapshot.pool_on
                    and not state.pool_manual_blocked_today
                    and not pool_cooldown_active
                    and not pool_quota_exhausted
                    and bat_discharge_w < config.battery_discharge_shed_w
                ):
                    return None
                auto_w, victims = _reclaim_from_lower("pool")
                return {
                    "own": spare_w,
                    "auto": auto_w,
                    "victims": victims,
                    "req": config.pool_start_export_w,
                    "delta": config.pool_nominal_w,
                }
            if ev_increase_kind is None:
                return None
            if state.ev_pause_owned and not snapshot.ev_pause_switch_available:
                reasons.append("ev_pause_switch_unavailable")
                return None
            if not battery_reliable:
                reasons.append("ev_blocked_battery_telemetry_unreliable")
                return None
            if ev_low_reserve and bat_discharge_w > 0.0:
                reasons.append("ev_blocked_low_reserve_battery_discharge")
                return None
            if ev_increase_kind == "resume":
                if bat_discharge_w > 0.0:
                    reasons.append("ev_resume_blocked_battery_discharge")
                    return None
                extra_a = state.ev_extra_start_margin_amps if config.ev_grid_assist_enabled else 0
                req_amps = max(config.ev_min_amps, config.ev_start_amps + extra_a)
                ev_spare_w = ev_budget_w - float(tick["granted_w"])
                return {
                    "own": ev_spare_w,
                    "auto": 0.0,
                    "victims": [],
                    "req": req_amps * voltage_v + config.step_up_margin_w,
                    "delta": req_amps * voltage_v,
                    "amps": req_amps,
                }
            auto_w, victims = _reclaim_from_lower("ev")
            ev_spare_w = ev_budget_w - float(tick["granted_w"])
            if ev_increase_kind == "start":
                extra_a = state.ev_extra_start_margin_amps if config.ev_grid_assist_enabled else 0
                req_amps = max(config.ev_min_amps, config.ev_start_amps + extra_a)
                start_a = min(
                    config.ev_max_amps,
                    max(config.ev_min_amps, math.floor(ev_spare_w / voltage_v)),
                    config.ev_max_start_amps,
                )
                return {
                    "own": ev_spare_w,
                    "auto": auto_w,
                    "victims": victims,
                    "req": req_amps * voltage_v + config.step_up_margin_w,
                    "delta": start_a * voltage_v,
                    "amps": start_a,
                }
            ev_draw_w = snapshot.ev_power_w if (snapshot.ev_charging and ev_fresh) else 0.0
            own_target_a = min(
                config.ev_max_amps,
                math.floor((ev_spare_w - config.step_up_margin_w) / voltage_v),
            )
            step_a = min(config.ev_max_step_up_amps, own_target_a - snapshot.ev_min_amps_a)
            if step_a <= 0:
                pot_target_a = min(
                    config.ev_max_amps,
                    math.floor(
                        (ev_spare_w + sum(w for _, w in victims) - config.step_up_margin_w)
                        / voltage_v
                    ),
                )
                step_a = min(config.ev_max_step_up_amps, pot_target_a - snapshot.ev_min_amps_a)
                if step_a <= 0:
                    return None
            target_a = snapshot.ev_min_amps_a + step_a
            return {
                "own": ev_spare_w,
                "auto": auto_w,
                "victims": victims,
                "req": target_a * voltage_v + config.step_up_margin_w,
                "delta": max(0.0, target_a * voltage_v - ev_draw_w),
                "amps": target_a,
            }

        def _fire_increase(load_id: str, cand: dict[str, object]) -> None:
            nonlocal rec_ev_amps
            delta_w = float(cand["delta"])  # type: ignore[arg-type]
            if load_id == "heater":
                _aux_turn_on("heater", "heater_surplus", delta_w)
                reasons.append("heater_started")
                return
            if load_id == "pool":
                _aux_turn_on("pool", "pool_surplus", delta_w)
                reasons.append("pool_started")
                return
            if ev_increase_kind == "resume":
                _emit(
                    LoadAction(
                        target="ev_pause",
                        action="turn_off",
                        reason="ev_resume_net_solar",
                    ),
                    nominal_delta_w=delta_w,
                )
                _ev_cmd_mark()
                if _is_load_active("ev"):
                    state.ev_pause_resume_requested_at = snapshot.now
                    state.ev_pause_resume_since = None
                reasons.append("ev_resumed_net_solar")
                if _mirrors("ev"):
                    tick["granted_w"] = float(tick["granted_w"]) + delta_w
                return
            amps = int(cand["amps"])  # type: ignore[call-overload]
            rec_ev_amps = amps
            if ev_increase_kind == "start":
                _emit(
                    LoadAction(
                        target="ev_min_amps", action="set", value=amps, reason="ev_start_surplus"
                    ),
                    nominal_delta_w=delta_w,
                )
                _emit_ev_mode(TRYDAN_MODE_MODULATED, "ev_start_surplus", started=True)
                reasons.append(f"ev_started:{amps}A")
            else:
                _emit(
                    LoadAction(
                        target="ev_min_amps",
                        action="set",
                        value=amps,
                        reason="ev_surplus_step_up",
                    ),
                    nominal_delta_w=delta_w,
                )
                _ev_cmd_mark()
                reasons.append(f"ev_step_up:{amps}A")
            if _mirrors("ev"):
                tick["granted_w"] = float(tick["granted_w"]) + delta_w

        def _preempt(victim: str, for_load: str) -> None:
            nonlocal rec_ev_amps
            reason = f"{victim}_yield_to_{for_load}"
            if victim == "pool":
                _aux_turn_off("pool", reason, cooldown=True, handoff=True)
            elif victim == "heater":
                _aux_turn_off("heater", reason, cooldown=False, handoff=True)
            else:
                rec_ev_amps = config.ev_min_amps
                _emit(
                    LoadAction(
                        target="ev_min_amps", action="set", value=config.ev_min_amps, reason=reason
                    )
                )
                _mark_decrease("ev")
                _ev_cmd_mark()
            reasons.append(reason)

        hold_attr = {
            "ev": "ev_pause_resume_since" if ev_increase_kind == "resume" else "ev_step_up_since",
            "heater": "heater_export_since",
            "pool": "pool_export_since",
        }
        hold_s = {
            "ev": config.step_up_hold_seconds,
            "heater": config.heater_hold_seconds,
            "pool": config.pool_hold_seconds,
        }
        holding_reason = {
            "ev": (
                "ev_resume_holding"
                if ev_increase_kind == "resume"
                else ("ev_start_holding" if ev_increase_kind == "start" else "ev_step_up_holding")
            ),
            "heater": "heater_export_holding",
            "pool": "pool_export_holding",
        }

        def _set_hold(load_id: str, attr: str, value: datetime | None) -> None:
            setattr(state, attr, value)

        if (
            handoff_active
            or settling_rem_s > 0
            or battery_emergency_or_grid_charge
            or aux_rearm_hold_active
        ):
            # Measurements still include a pending change, or battery emergency/grid charge
            # / safe re-arm hold is active: inhibit all increases and clear hold timers.
            for lid, attr in hold_attr.items():
                if not (handoff_active and lid == state.handoff_preempt_winner):
                    _set_hold(lid, attr, None)
            if battery_emergency_or_grid_charge:
                reasons.append("increases_inhibited_battery_emergency")
            elif aux_rearm_hold_active:
                reasons.append("aux_safe_rearm_holding")
        else:
            blocked_by: str | None = None
            for load_id in sorted(_FLEX_LOADS, key=_priority_rank):
                attr = hold_attr[load_id]
                cand = _candidate(load_id)
                if cand is None:
                    _set_hold(load_id, attr, None)
                    continue
                victims: list[tuple[str, float]] = cand["victims"]  # type: ignore[assignment]
                own_w = float(cand["own"]) + float(cand["auto"])  # type: ignore[arg-type]
                req_w = float(cand["req"])  # type: ignore[arg-type]
                if own_w + sum(w for _, w in victims) < req_w:
                    _set_hold(load_id, attr, None)
                    if load_id == "ev" and ev_low_reserve:
                        reasons.append("ev_wait_low_reserve_no_net_solar")
                    continue
                if blocked_by is not None:
                    # A higher-priority load is competing for this power: it goes first.
                    _set_hold(load_id, attr, None)
                    reasons.append(f"{load_id}_waits_for_priority:{blocked_by}")
                    continue
                real_contender = _mirrors(load_id)
                since = getattr(state, attr)
                if since is None or (snapshot.now - since).total_seconds() < hold_s[load_id]:
                    if since is None:
                        _set_hold(load_id, attr, snapshot.now)
                    reasons.append(holding_reason[load_id])
                    if real_contender:
                        blocked_by = load_id
                    continue
                if own_w >= req_w:
                    gate = (
                        "decrease_this_tick"
                        if tick["decreased"]
                        else "icp_low"
                        if icp_low
                        else "ev_settle"
                        if load_id == "ev" and not settle_ok
                        else "icp_headroom"
                        if not _headroom_ok(float(cand["delta"]))  # type: ignore[arg-type]
                        else None
                    )
                    if gate is not None:
                        reasons.append(f"{load_id}_increase_deferred:{gate}")
                        if real_contender:
                            blocked_by = load_id
                        continue
                    _set_hold(load_id, attr, None)
                    _fire_increase(load_id, cand)
                    continue
                # Power exists only if a lower-priority load yields: shed now, start on a
                # later tick (never increase and decrease in the same tick).
                if not real_contender:
                    continue
                blocked_by = load_id
                if tick["decreased"] or float(tick["granted_w"]) > 0.0:
                    reasons.append(f"{load_id}_preempt_deferred")
                    continue
                needed_w = req_w - own_w
                preempted_aux = False
                for victim, freed_w in victims:
                    if needed_w <= 0.0:
                        break
                    _preempt(victim, load_id)
                    if victim in ("pool", "heater") and _is_load_active(victim):
                        preempted_aux = True
                    needed_w -= freed_w
                if preempted_aux:
                    state.handoff_preempt_winner = load_id

        if (
            not pause_requested_this_tick
            and _is_load_active("ev")
            and state.ev_pause_owned
            and not snapshot.ev_paused
            and state.ev_pause_requested_at is not None
            and (snapshot.now - state.ev_pause_requested_at).total_seconds()
            >= config.ev_pause_confirm_seconds
        ):
            state.ev_pause_owned = False
            state.ev_pause_confirmed = False
            state.ev_pause_requested_at = None

    if battery_emergency_or_grid_charge:
        projected_icp_headroom_w = (
            icp_headroom_w + float(tick["freed_w"]) if icp_headroom_w is not None else None
        )
        icp_limit_w = max(0.0, config.contracted_power_w - config.icp_margin_w)
        alerts.append(
            AlertItem(
                alert_id="battery_emergency_or_grid_charge",
                severity="critical" if icp_low else "warning",
                title="Emergencia / carga de red en batería",
                detail=(
                    f"Estado Sungrow emergencia={snapshot.sungrow_emergency}, "
                    f"carga de red batería={battery_grid_charge_w:.0f} W. "
                    "No se contabiliza como excedente y se inhiben incrementos."
                ),
                target="sungrow",
                bypass_quiet_hours=True,
            )
        )
        if projected_icp_headroom_w is not None and projected_icp_headroom_w < 0.0:
            reasons.append("battery_grid_charge_shed_insufficient")
            alerts.append(
                AlertItem(
                    alert_id="battery_grid_charge_shed_insufficient",
                    severity="critical",
                    title="Deslastre insuficiente ante carga de batería",
                    detail=(
                        f"Tras deslastrar {float(tick['freed_w']):.0f} W de cargas controlables, "
                        f"el déficit frente al límite ICP ({icp_limit_w:.0f} W de "
                        f"{config.contracted_power_w:.0f} W) sigue siendo "
                        f"{abs(projected_icp_headroom_w):.0f} W por cargas "
                        "base/manuales/protegidas."
                    ),
                    target="icp",
                    bypass_quiet_hours=True,
                )
            )

    # BYD in home with sun & unplugged alert (V3-M04)
    if snapshot.ev_at_home:
        if state.ev_at_home_since is None:
            state.ev_at_home_since = snapshot.now
    else:
        state.ev_at_home_since = None

    day_key = snapshot.calendar_time.date().isoformat()
    nag_muted = (
        config.ev_nag_muted_until is not None and snapshot.now < config.ev_nag_muted_until
    ) or (state.ev_nag_sent_day == day_key)
    byd_unplugged_alert = (
        snapshot.ev_at_home
        and state.ev_at_home_since is not None
        and (snapshot.now - state.ev_at_home_since).total_seconds()
        >= config.byd_unplugged_hold_seconds
        and not snapshot.ev_connected
        and not degraded
        and usable_surplus_w >= config.byd_unplugged_min_surplus_w
        and snapshot.ev_soc is not None
        and snapshot.ev_soc < config.byd_unplugged_max_soc
        and not nag_muted
    )
    if byd_unplugged_alert:
        alerts.append(
            AlertItem(
                alert_id="byd_unplugged_surplus",
                severity="info",
                title="Enchufa el BYD para aprovechar el excedente",
                detail=(
                    f"Coche en casa con {snapshot.ev_soc:.0f}% SoC y "
                    f"{round(usable_surplus_w)} W de sol sin usar."
                ),
                target="ev",
                bypass_quiet_hours=False,
            )
        )

    # Storm alert (V3-M05) & climate advice (V3-M08)
    storm_alert = _evaluate_storm_alert(snapshot)
    if usable_surplus_w >= config.climate_advice_on_surplus_w and not degraded:
        state.climate_advice_active = True
    elif usable_surplus_w < config.climate_advice_off_surplus_w or degraded:
        state.climate_advice_active = False

    climate_advice: str | None = None
    if (
        state.climate_advice_active
        and snapshot.outdoor_temp_c is not None
        and (
            snapshot.outdoor_temp_c > config.climate_advice_hot_temp_c
            or snapshot.outdoor_temp_c < config.climate_advice_cold_temp_c
        )
    ):
        climate_advice = (
            f"Buen momento para climatizar comedor ({round(usable_surplus_w)} W solares, "
            f"ext {snapshot.outdoor_temp_c:.1f}°C)"
        )

    if effective_mode == OperatingMode.MANUAL_TOTAL:
        traffic_light = GlobalTrafficLight.MANUAL
    elif effective_mode == OperatingMode.OBSERVING:
        traffic_light = GlobalTrafficLight.SHADOW
    elif icp_low or safe_hold:
        traffic_light = GlobalTrafficLight.CRITICAL
    elif degraded or (icp_ratio_pct is not None and icp_ratio_pct >= config.icp_warning_ratio_pct):
        traffic_light = GlobalTrafficLight.WARNING
    else:
        traffic_light = GlobalTrafficLight.OPTIMAL

    (
        savings_today,
        savings_month,
        import_cost_today,
        import_cost_month,
        export_rev_today,
        export_rev_month,
        net_cost_today,
        net_cost_month,
        savings_formula,
    ) = _update_savings(snapshot, config, state)
    battery_advice = _build_battery_advice(snapshot, config)
    ev_commitment = _compute_ev_commitment(snapshot, config)

    washer_suggestion: str | None = None
    if (
        not degraded
        and not icp_low
        and usable_surplus_w >= config.washer_min_surplus_w
        and (icp_headroom_w is None or icp_headroom_w >= config.washer_min_headroom_w)
    ):
        washer_suggestion = (
            f"Buen momento para lavadora o lavavajillas ({round(usable_surplus_w)} W de excedente)"
        )

    heater_min_on_rem = _cycle_lock_remaining("heater")
    pool_min_on_rem = _cycle_lock_remaining("pool")
    flex_loads = (
        FlexLoadStatus(
            load_id="heater",
            name="Termo eléctrico",
            state=(
                "quarantined"
                if state.heater_quarantined
                else "protected"
                if _is_protected("heater")
                else "blocked"
                if _is_blocked("heater")
                else "on"
                if snapshot.heater_on
                else "off"
            ),
            reason=(
                "En cuarentena por discrepancia de retorno"
                if state.heater_quarantined
                else "🚿 Ducha detectada / Veto activo"
                if shower_veto_active
                else "Reposo termostato (<100 W)"
                if state.heater_thermostat_idle
                else "Ciclo protegido activo"
                if heater_min_on_rem > 0
                else ("Calentando con excedente" if rec_heater_on else "En espera de excedente")
            ),
            power_w=snapshot.heater_power_w,
            min_on_remaining_s=heater_min_on_rem,
            protected=_is_protected("heater"),
            blocked=_is_blocked("heater"),
            quarantined=state.heater_quarantined,
        ),
        FlexLoadStatus(
            load_id="pool",
            name="Depuradora piscina",
            state=(
                "out_of_season"
                if not pool_in_season
                else "quarantined"
                if state.pool_quarantined
                else "protected"
                if _is_protected("pool")
                else "blocked"
                if _is_blocked("pool")
                else "on"
                if snapshot.pool_on
                else "off"
            ),
            reason=(
                f"Fuera de temporada ({config.pool_season_start} a {config.pool_season_end})"
                if not pool_in_season
                else "En cuarentena por discrepancia de retorno"
                if state.pool_quarantined
                else (
                    f"Cuota diaria {int(state.pool_minutes_today)}/"
                    f"{config.pool_daily_max_minutes} min"
                )
            ),
            power_w=snapshot.pool_power_w,
            min_on_remaining_s=pool_min_on_rem if pool_in_season else 0,
            protected=_is_protected("pool") if pool_in_season else False,
            blocked=_is_blocked("pool") if pool_in_season else False,
            quarantined=state.pool_quarantined if pool_in_season else False,
        ),
    )

    ev_wait_reason, ev_wait_text = _resolve_ev_wait(
        snapshot=snapshot,
        config=config,
        state=state,
        effective_mode=effective_mode,
        degraded=degraded,
        ev_fresh=ev_fresh,
        battery_reliable=battery_reliable,
        ev_low_reserve=ev_low_reserve,
        ev_ext_paused=ev_ext_paused,
        in_boot_grace=in_boot_grace,
        handoff_active=handoff_active,
        settling_rem_s=settling_rem_s,
        reasons=reasons,
        ev_grid_assist_status=ev_grid_assist_status,
        rec_ev_amps=rec_ev_amps,
        ev_grid_assist_w=ev_grid_assist_w,
    )
    wait_reasons = {
        "ev": ev_wait_reason,
        "heater": (
            "holding"
            if "heater_export_holding" in reasons
            else "comfort_waiting"
            if "heater_comfort_waiting" in reasons
            else "quarantined"
            if state.heater_quarantined
            else "shower_veto"
            if shower_veto_active
            else "none"
        ),
        "pool": (
            "holding"
            if "pool_export_holding" in reasons
            else "cooldown"
            if (state.pool_cooldown_until is not None and snapshot.now < state.pool_cooldown_until)
            else "quota_exhausted"
            if state.pool_minutes_today >= config.pool_daily_max_minutes
            else "out_of_season"
            if not pool_in_season
            else "none"
        ),
    }

    ev_why = (
        f"Modo Sombra (sin actuar): {ev_wait_text}" if not _is_load_active("ev") else ev_wait_text
    )
    why_by_device = {
        "house": "Prioridad #1 inamovible: el consumo doméstico nunca se recorta.",
        "ev": ev_why,
        "heater": flex_loads[0].reason,
        "pool": flex_loads[1].reason,
    }

    freshness_by_source = {
        "modbus_grid": _sample_age_s(snapshot.now, snapshot.local_sample_time),
        "modbus_solar": _sample_age_s(
            snapshot.now, snapshot.solar_sample_time or snapshot.local_sample_time
        ),
        "battery": _sample_age_s(
            snapshot.now, snapshot.battery_sample_time or snapshot.local_sample_time
        ),
        "battery_soc": _sample_age_s(
            snapshot.now,
            snapshot.battery_soc_sample_time
            or snapshot.battery_sample_time
            or snapshot.local_sample_time,
        ),
        "ev": _sample_age_s(snapshot.now, snapshot.ev_sample_time),
    }
    shadow_comparison = _build_shadow_comparison(
        snapshot=snapshot,
        rec_ev_amps=rec_ev_amps,
        rec_heater_on=rec_heater_on,
        rec_pool_on=rec_pool_on,
        simulated_actions=simulated_actions,
        ev_wait_reason=ev_wait_reason,
        is_shadow=(is_global_passive or not _is_load_active("ev")),
    )

    heater_draw = _effective_heater_draw_w(snapshot, config, state)
    mode_prefix = (
        "Observing (dry-run)" if effective_mode == OperatingMode.OBSERVING else effective_mode.value
    )
    pool_summary = (
        f"Pool {'on' if rec_pool_on else 'off'} "
        f"({int(state.pool_minutes_today)}/{config.pool_daily_max_minutes} min)"
        if pool_in_season
        else "Pool out_of_season"
    )
    assist_summary = (
        f" | Assist {round(ev_grid_assist_w)} W"
        if ev_grid_assist_status == "active"
        else (
            f" | Assist {ev_grid_assist_status}"
            if ev_grid_assist_status.startswith("blocked:")
            or ev_grid_assist_status == "stopped_low_avg"
            else ""
        )
    )
    battery_emg_summary = ""
    if snapshot.sungrow_emergency:
        battery_emg_summary += " | Sungrow emergency"
    if battery_grid_charging:
        battery_emg_summary += f" | BatGrid {round(battery_grid_charge_w)} W"
    summary = (
        f"{mode_prefix}: surplus {round(usable_surplus_w)} W | "
        f"EV {rec_ev_amps} A{assist_summary} | "
        f"Heater {'on' if rec_heater_on else 'off'} ({round(heater_draw)} W) | "
        f"{pool_summary}{battery_emg_summary}"
    )

    if effective_mode == OperatingMode.OBSERVING:
        human_headline = (
            f"Modo Sombra (sin actuar): excedente {round(usable_surplus_w)} W · "
            f"propondría VE {rec_ev_amps} A"
        )
    elif effective_mode == OperatingMode.MANUAL_TOTAL:
        human_headline = "Manual total activo: orquestador en pausa completa."
    elif degraded:
        human_headline = "Telemetría degradada: arranques congelados por seguridad."
    else:
        pool_headline = (
            f"Depuradora {'ON' if rec_pool_on else 'OFF'}"
            if pool_in_season
            else "Depuradora fuera de temporada"
        )
        human_headline = (
            f"Excedente {round(usable_surplus_w)} W · VE {rec_ev_amps} A · "
            f"Termo {'ON' if rec_heater_on else 'OFF'} · "
            f"{pool_headline}"
        )

    effective_load_modes = (
        dict(config.load_modes)
        if config.load_modes is not None
        else {"pool": "active", "heater": "active", "ev": "active"}
    )

    ev_solar_fraction_pct = (
        round(100.0 * state.ev_solar_today_wh / state.ev_total_today_wh, 1)
        if state.ev_total_today_wh > 0.0
        else None
    )

    return (
        DispatchPlan(
            effective_mode=effective_mode,
            degraded=degraded,
            telemetry_source=snapshot.telemetry_source,
            usable_surplus_w=round(usable_surplus_w, 1),
            ev_budget_w=round(ev_budget_w, 1),
            recommended_ev_amps=rec_ev_amps,
            recommended_heater_on=rec_heater_on,
            recommended_pool_on=rec_pool_on,
            decision_summary=summary,
            reasons=tuple(reasons),
            actions=tuple(actions),
            simulated_actions=tuple(simulated_actions),
            traffic_light=traffic_light,
            safety_state=safety_state,
            icp_headroom_w=icp_headroom_w,
            icp_load_ratio_pct=icp_ratio_pct,
            settling_remaining_s=settling_rem_s,
            human_headline=human_headline,
            why_by_device=why_by_device,
            flex_loads=flex_loads,
            ev_commitment=ev_commitment,
            washer_suggestion=washer_suggestion,
            battery_advice=battery_advice,
            alerts=tuple(alerts),
            estimated_savings_today_eur=savings_today,
            estimated_savings_month_eur=savings_month,
            grid_import_cost_today_eur=import_cost_today,
            grid_import_cost_month_eur=import_cost_month,
            grid_export_revenue_today_eur=export_rev_today,
            grid_export_revenue_month_eur=export_rev_month,
            net_cost_today_eur=net_cost_today,
            net_cost_month_eur=net_cost_month,
            savings_formula=savings_formula,
            freshness_by_source=freshness_by_source,
            heater_thermostat_idle=state.heater_thermostat_idle,
            shower_veto_active=shower_veto_active,
            shower_veto_until=state.shower_veto_until,
            extra_shower_active=extra_shower_active,
            byd_unplugged_surplus_alert=byd_unplugged_alert,
            storm_alert=storm_alert,
            climate_advice=climate_advice,
            cloud_pocket_used_kwh_today=state.cloud_pocket_used_kwh_today,
            cloud_pocket_episode_kwh=state.cloud_pocket_episode_kwh,
            load_modes=effective_load_modes,
            pool_in_season=pool_in_season,
            ev_grid_assist_w=ev_grid_assist_w,
            ev_surplus_ewma_w=(
                round(state.ev_surplus_ewma_w, 1) if state.ev_surplus_ewma_w is not None else None
            ),
            ev_surplus_trend_w_per_min=round(state.ev_surplus_trend_w_per_min, 1),
            ev_grid_assist_session_wh=round(state.ev_grid_assist_session_wh, 1),
            ev_grid_assist_today_wh=round(state.ev_grid_assist_today_wh, 1),
            ev_solar_fraction_today_pct=ev_solar_fraction_pct,
            ev_extra_start_margin_amps=(
                state.ev_extra_start_margin_amps if config.ev_grid_assist_enabled else 0
            ),
            ev_grid_assist_status=ev_grid_assist_status,
            house_soc_floor=config.house_soc_floor,
            ev_battery_soc_floor=config.ev_battery_soc_floor,
            battery_soc_scale=config.battery_soc_scale,
            battery_soc_source=snapshot.battery_soc_source or snapshot.telemetry_source.value,
            battery_soc_entity=snapshot.battery_soc_entity,
            battery_soc_used=snapshot.battery_soc,
            battery_low_reserve=ev_low_reserve,
            ev_wait_reason=ev_wait_reason,
            wait_reasons=wait_reasons,
            shadow_comparison=shadow_comparison,
            ev_paused=snapshot.ev_paused,
            ev_pause_owned=state.ev_pause_owned,
            ev_pause_confirmed=state.ev_pause_confirmed,
            ev_pause_switch_configured=snapshot.ev_pause_switch_configured,
            sungrow_protection_enabled=config.sungrow_protection_enabled,
            sungrow_emergency=snapshot.sungrow_emergency,
            battery_grid_charging=battery_grid_charging,
            battery_grid_charge_w=battery_grid_charge_w,
        ),
        state,
    )
