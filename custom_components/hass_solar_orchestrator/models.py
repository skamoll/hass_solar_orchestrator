"""Pure Python data models for Solar Excess Orchestrator (zero Home Assistant dependencies)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, tzinfo

from .const import (
    DEFAULT_AUX_SAFE_REARM_SECONDS,
    DEFAULT_AUX_SHED_HOLD_SECONDS,
    DEFAULT_BATTERY_DISCHARGE_SHED_W,
    DEFAULT_BATTERY_SLACK_W,
    DEFAULT_BATTERY_SOC_SCALE,
    DEFAULT_BOOT_GRACE_SECONDS,
    DEFAULT_CONTRACTED_POWER_W,
    DEFAULT_EMERGENCY_IMPORT_W,
    DEFAULT_EV_BATTERY_SOC_FLOOR,
    DEFAULT_EV_DEFICIT_PAUSE_HOLD_SECONDS,
    DEFAULT_EV_GRID_ASSIST_BLOCK_P1,
    DEFAULT_EV_GRID_ASSIST_ENABLED,
    DEFAULT_EV_GRID_ASSIST_FALLING_W_PER_MIN,
    DEFAULT_EV_GRID_ASSIST_MAX_FRACTION,
    DEFAULT_EV_GRID_ASSIST_MAX_STARTS_PER_HOUR,
    DEFAULT_EV_GRID_ASSIST_SESSION_WH,
    DEFAULT_EV_GRID_ASSIST_STOP_AFTER_SECONDS,
    DEFAULT_EV_GRID_ASSIST_SUNSET_GUARD_MINUTES,
    DEFAULT_EV_GRID_ASSIST_TAU_SECONDS,
    DEFAULT_EV_LOW_RESERVE_CONFIRM_COUNT,
    DEFAULT_EV_MAX_AMPS,
    DEFAULT_EV_MIN_AMPS,
    DEFAULT_EV_MIN_RUN_SECONDS,
    DEFAULT_EV_MIN_STOP_SECONDS,
    DEFAULT_EV_MODE2_DEFICIT_HOLD_SECONDS,
    DEFAULT_EV_MODE_LATENCY_SECONDS,
    DEFAULT_EV_PAUSE_CONFIRM_SECONDS,
    DEFAULT_EV_START_AMPS,
    DEFAULT_EV_STARTUP_GRACE_SECONDS,
    DEFAULT_EV_TARGET_SOC,
    DEFAULT_EXPORT_COMP_EUR,
    DEFAULT_HEATER_HOLD_SECONDS,
    DEFAULT_HEATER_MIN_OFF_SECONDS,
    DEFAULT_HEATER_MIN_ON_SECONDS,
    DEFAULT_HEATER_NOMINAL_W,
    DEFAULT_HEATER_START_EXPORT_W,
    DEFAULT_HEATER_TARGET_TEMP,
    DEFAULT_HOUSE_SOC_FLOOR,
    DEFAULT_ICP_MARGIN_W,
    DEFAULT_IMPORT_SHED_THRESHOLD_W,
    DEFAULT_NOMINAL_VOLTAGE,
    DEFAULT_POOL_COOLDOWN_MINUTES,
    DEFAULT_POOL_DAILY_MAX_MINUTES,
    DEFAULT_POOL_HOLD_SECONDS,
    DEFAULT_POOL_MIN_OFF_SECONDS,
    DEFAULT_POOL_MIN_ON_SECONDS,
    DEFAULT_POOL_NOMINAL_W,
    DEFAULT_POOL_START_EXPORT_W,
    DEFAULT_PRIORITY_ORDER,
    DEFAULT_SETTLE_SECONDS,
    DEFAULT_SETTLING_LOCK_SECONDS,
    DEFAULT_STALE_TIMEOUT_SECONDS,
    DEFAULT_STEP_UP_HOLD_SECONDS,
    DEFAULT_STEP_UP_MARGIN_W,
    DEFAULT_SUNGROW_PROTECTION_ENABLED,
    DEFAULT_TARIFF_P1_EUR,
    DEFAULT_TARIFF_P2_EUR,
    DEFAULT_TARIFF_P3_EUR,
    GlobalTrafficLight,
    OperatingMode,
    ProfileName,
    SafetyState,
    TelemetrySource,
)

CONF_POOL_SEASON_ENABLED = "pool_season_enabled"
CONF_POOL_SEASON_START = "pool_season_start"
CONF_POOL_SEASON_END = "pool_season_end"
DEFAULT_POOL_SEASON_ENABLED = False
DEFAULT_POOL_SEASON_START = "05-01"
DEFAULT_POOL_SEASON_END = "09-30"
_MONTH_DAY_RE = re.compile(r"^(\d{2})-(\d{2})$")


def parse_month_day(value: object) -> tuple[int, int] | None:
    """Parse a strict MM-DD calendar string (allowing 02-29), or return None."""
    if not isinstance(value, str):
        return None
    match = _MONTH_DAY_RE.fullmatch(value.strip())
    if not match:
        return None
    month, day = int(match.group(1)), int(match.group(2))
    try:
        date(2024, month, day)
    except ValueError:
        return None
    return (month, day)


def is_valid_month_day(value: object) -> bool:
    """Return True if value is a valid MM-DD string."""
    return parse_month_day(value) is not None


def is_pool_in_season(now_local: datetime, config: OrchestratorConfig) -> bool:
    """Return True if the pool season is disabled (always in season) or now_local is in window."""
    if not config.pool_season_enabled:
        return True
    start = parse_month_day(config.pool_season_start)
    end = parse_month_day(config.pool_season_end)
    if start is None or end is None:
        return True
    cur = (now_local.month, now_local.day)
    if start <= end:
        return start <= cur <= end
    return cur >= start or cur <= end


@dataclass(frozen=True, slots=True)
class EnergySnapshot:
    """Point-in-time telemetry snapshot across inverter, EV charger, car, and loads."""

    now: datetime
    solar_power_w: float | None = None
    load_power_w: float | None = None
    grid_power_w: float | None = None  # + importing, - exporting
    # Same sign, read straight from the grid meter. The inverter register above is a ~30 s
    # average. Only used for the import limit; None = missing or stale, use the average.
    grid_meter_w: float | None = None
    grid_meter_sample_time: datetime | None = None
    battery_power_w: float | None = None  # - charging, + discharging
    battery_soc: float | None = None
    local_sample_time: datetime | None = None
    telemetry_source: TelemetrySource = TelemetrySource.MODBUS

    ev_connected: bool = False
    ev_charging: bool = False
    ev_power_w: float = 0.0
    ev_current_a: float = 0.0
    ev_min_amps_a: int = 6
    ev_mode: str = ""
    ev_soc: float | None = None
    ev_paused: bool = False
    ev_pause_switch_configured: bool = False
    ev_pause_switch_available: bool = True
    # Optional charger maximum-current number; None while its readback is unavailable.
    ev_max_current_configured: bool = False
    ev_max_current_a: float | None = None

    heater_on: bool = False
    # False when the switch reports unavailable/unknown: "off" is then not a real off.
    heater_switch_available: bool = True
    heater_temp_c: float | None = None
    heater_power_w: float | None = None
    heater_power_sample_time: datetime | None = None
    heater_flow_l_min: float | None = None
    heater_daily_water_l: float | None = None
    # Comfort planner directive (advisory input from the coordinator's heater plan):
    # grid heating is allowed right now to guarantee hot water at a comfort time.
    heater_comfort_heat_now: bool = False
    heater_comfort_target_c: float | None = None

    pool_on: bool = False
    pool_power_w: float | None = None

    solar_sample_time: datetime | None = None
    battery_sample_time: datetime | None = None
    battery_soc_sample_time: datetime | None = None
    battery_soc_source: str = ""
    battery_soc_entity: str = ""
    battery_configured: bool = False
    battery_sensor_invalid: bool = False
    ev_sample_time: datetime | None = None
    ev_sensor_invalid: bool = False
    ev_connection_known: bool = True
    ev_at_home: bool = False
    solar_forecast_today_kwh: float | None = None
    solar_forecast_tomorrow_kwh: float | None = None
    weather_daily_forecast: tuple[dict[str, object], ...] = ()
    outdoor_temp_c: float | None = None
    indoor_temp_c: float | None = None
    tariff_price_eur: float | None = None
    tariff_period: str | None = None
    next_sunset: datetime | None = None
    critical_sensor_invalid: bool = False
    sungrow_emergency: bool = False
    battery_floor_breach: bool = False
    calendar_timezone: tzinfo | None = None

    @property
    def calendar_time(self) -> datetime:
        """Local civil time for daily quotas and tariffs; timers use the sample instant."""
        return self.now.astimezone(self.calendar_timezone) if self.calendar_timezone else self.now


@dataclass(slots=True)
class OrchestratorConfig:
    """Configurable thresholds and safety invariants."""

    mode: OperatingMode = OperatingMode.OBSERVING
    profile: ProfileName = ProfileName.COMFORT
    stale_timeout_seconds: int = DEFAULT_STALE_TIMEOUT_SECONDS
    ev_stale_hold_seconds: int = 60
    house_soc_floor: float = DEFAULT_HOUSE_SOC_FLOOR
    ev_battery_soc_floor: float = DEFAULT_EV_BATTERY_SOC_FLOOR
    battery_soc_scale: str = DEFAULT_BATTERY_SOC_SCALE
    ev_target_soc: float = DEFAULT_EV_TARGET_SOC
    ev_min_amps: int = DEFAULT_EV_MIN_AMPS
    ev_max_amps: int = DEFAULT_EV_MAX_AMPS
    ev_start_amps: int = DEFAULT_EV_START_AMPS
    ev_max_start_amps: int = 8
    ev_max_step_up_amps: int = 2
    nominal_voltage_v: float = DEFAULT_NOMINAL_VOLTAGE
    step_up_margin_w: float = DEFAULT_STEP_UP_MARGIN_W
    step_up_hold_seconds: int = DEFAULT_STEP_UP_HOLD_SECONDS
    settle_seconds: int = DEFAULT_SETTLE_SECONDS
    ev_min_run_seconds: int = DEFAULT_EV_MIN_RUN_SECONDS
    ev_min_stop_seconds: int = DEFAULT_EV_MIN_STOP_SECONDS
    ev_pause_confirm_seconds: int = DEFAULT_EV_PAUSE_CONFIRM_SECONDS
    ev_mode_latency_seconds: int = DEFAULT_EV_MODE_LATENCY_SECONDS
    ev_deficit_pause_hold_seconds: int = DEFAULT_EV_DEFICIT_PAUSE_HOLD_SECONDS
    ev_startup_grace_seconds: int = DEFAULT_EV_STARTUP_GRACE_SECONDS
    ev_mode2_deficit_hold_seconds: int = DEFAULT_EV_MODE2_DEFICIT_HOLD_SECONDS
    ev_low_reserve_confirm_count: int = DEFAULT_EV_LOW_RESERVE_CONFIRM_COUNT

    ev_grid_assist_enabled: bool = DEFAULT_EV_GRID_ASSIST_ENABLED
    ev_grid_assist_max_fraction: float = DEFAULT_EV_GRID_ASSIST_MAX_FRACTION
    ev_grid_assist_tau_seconds: int = DEFAULT_EV_GRID_ASSIST_TAU_SECONDS
    ev_grid_assist_stop_after_seconds: int = DEFAULT_EV_GRID_ASSIST_STOP_AFTER_SECONDS
    ev_grid_assist_session_wh: float = DEFAULT_EV_GRID_ASSIST_SESSION_WH
    ev_grid_assist_block_p1: bool = DEFAULT_EV_GRID_ASSIST_BLOCK_P1
    ev_grid_assist_max_price_eur: float | None = None
    ev_grid_assist_falling_w_per_min: float = DEFAULT_EV_GRID_ASSIST_FALLING_W_PER_MIN
    ev_grid_assist_sunset_guard_minutes: int = DEFAULT_EV_GRID_ASSIST_SUNSET_GUARD_MINUTES
    ev_grid_assist_max_starts_per_hour: int = DEFAULT_EV_GRID_ASSIST_MAX_STARTS_PER_HOUR

    heater_enabled: bool = True
    heater_target_temp_c: float = DEFAULT_HEATER_TARGET_TEMP
    heater_nominal_w: float = DEFAULT_HEATER_NOMINAL_W
    heater_start_export_w: float = DEFAULT_HEATER_START_EXPORT_W
    heater_hold_seconds: int = DEFAULT_HEATER_HOLD_SECONDS
    heater_min_on_seconds: int = DEFAULT_HEATER_MIN_ON_SECONDS
    heater_min_off_seconds: int = DEFAULT_HEATER_MIN_OFF_SECONDS
    heater_comfort_enabled: bool = False
    heater_comfort_times: str = "07:00,20:00"
    heater_comfort_temp_c: float = 40.0
    heater_comfort_schedule: str = ""  # HA schedule helper (visual weekly editor), "" = text times
    heater_comfort_max_minutes: int = 240  # one comfort run never exceeds this (no-progress guard)
    heater_comfort_lockout_minutes: int = 120

    pool_enabled: bool = True
    pool_nominal_w: float = DEFAULT_POOL_NOMINAL_W
    pool_start_export_w: float = DEFAULT_POOL_START_EXPORT_W
    pool_hold_seconds: int = DEFAULT_POOL_HOLD_SECONDS
    pool_min_on_seconds: int = DEFAULT_POOL_MIN_ON_SECONDS
    pool_min_off_seconds: int = DEFAULT_POOL_MIN_OFF_SECONDS
    pool_daily_max_minutes: int = DEFAULT_POOL_DAILY_MAX_MINUTES
    pool_cooldown_minutes: int = DEFAULT_POOL_COOLDOWN_MINUTES
    pool_season_enabled: bool = DEFAULT_POOL_SEASON_ENABLED
    pool_season_start: str = DEFAULT_POOL_SEASON_START
    pool_season_end: str = DEFAULT_POOL_SEASON_END

    import_shed_threshold_w: float = DEFAULT_IMPORT_SHED_THRESHOLD_W
    emergency_import_w: float = DEFAULT_EMERGENCY_IMPORT_W
    aux_shed_hold_seconds: int = DEFAULT_AUX_SHED_HOLD_SECONDS
    aux_safe_rearm_seconds: int = DEFAULT_AUX_SAFE_REARM_SECONDS
    sungrow_protection_enabled: bool = DEFAULT_SUNGROW_PROTECTION_ENABLED
    # Runtime only: the night charge keeps the configured reserve; a forced charge does not.
    force_ev_keep_reserve: bool = False
    battery_slack_w: float = DEFAULT_BATTERY_SLACK_W
    battery_slack_soc_margin: float = 5.0
    battery_discharge_shed_w: float = DEFAULT_BATTERY_DISCHARGE_SHED_W

    contracted_power_w: float = DEFAULT_CONTRACTED_POWER_W
    icp_margin_w: float = DEFAULT_ICP_MARGIN_W
    # Import the supply holds without a time limit (0 = off: the contracted power rules).
    icp_continuous_w: float = 0.0
    # Above it, minutes = icp_burst_minutes * (500 / excess)^2, and never over icp_burst_w.
    icp_burst_w: float = 6000.0
    icp_burst_minutes: float = 10.0
    icp_warning_ratio_pct: float = 80.0
    boot_grace_seconds: int = DEFAULT_BOOT_GRACE_SECONDS
    settling_lock_seconds: int = DEFAULT_SETTLING_LOCK_SECONDS
    safe_hold_seconds: int = 60

    priority_order: tuple[str, ...] = DEFAULT_PRIORITY_ORDER
    protected_loads: tuple[str, ...] = ()
    blocked_loads: tuple[str, ...] = ()

    ev_target_time_hhmm: str = "07:30"
    ev_night_charge_enabled: bool = False  # opt-in: complete the target from the grid
    ev_grid_deadline_hhmm: str = "01:00"
    ev_boost_until: datetime | None = None
    ev_target_hold: str = ""

    manual_total_until: datetime | None = None
    vacation_until: datetime | None = None

    heater_override: str | None = None  # "on" | "off" | None
    heater_override_until: datetime | None = None
    pool_override: str | None = None  # "on" | "off" | None
    pool_override_until: datetime | None = None

    tariff_mode: str = "manual_20td"  # "manual_20td" | "sensor" | "conservative"
    tariff_p1_eur: float = DEFAULT_TARIFF_P1_EUR
    tariff_p2_eur: float = DEFAULT_TARIFF_P2_EUR
    tariff_p3_eur: float = DEFAULT_TARIFF_P3_EUR
    export_comp_eur: float = DEFAULT_EXPORT_COMP_EUR

    extra_shower_until: datetime | None = None
    extra_shower_temp_boost_c: float = 5.0
    ev_nag_muted_until: datetime | None = None
    shower_pattern_enabled: bool = True
    load_modes: dict[str, str] | None = None
    washer_min_surplus_w: float = 1500.0
    washer_min_headroom_w: float = 1800.0
    byd_unplugged_hold_seconds: int = 600
    byd_unplugged_min_surplus_w: float = 1400.0
    byd_unplugged_max_soc: float = 85.0
    climate_advice_on_surplus_w: float = 800.0
    climate_advice_off_surplus_w: float = 500.0
    climate_advice_hot_temp_c: float = 26.0
    climate_advice_cold_temp_c: float = 15.0

    @property
    def icp_limit_w(self) -> float:
        """Import that starts and increases may plan for (W)."""
        return max(0.0, (self.icp_continuous_w or self.contracted_power_w) - self.icp_margin_w)


@dataclass(slots=True)
class OrchestratorState:
    """Persisted runtime state across evaluations and restarts."""

    degraded: bool = False
    heater_solar_owned: bool = False
    heater_comfort_owned: bool = False  # started by the comfort guarantee (grid allowed)
    heater_comfort_since: datetime | None = None  # comfort time limit counts from here
    heater_comfort_lockout_until: datetime | None = None
    # Running because of a user's ON: when it ends, stop it or hand it back to solar/comfort.
    heater_override_owned: bool = False
    pool_override_owned: bool = False
    pool_solar_owned: bool = False
    pool_manual_blocked_today: bool = False
    pool_minutes_today: float = 0.0
    pool_last_tick: datetime | None = None
    pool_last_day: str | None = None
    pool_cooldown_until: datetime | None = None

    last_ev_command_at: datetime | None = None
    ev_started_at: datetime | None = None
    ev_zero_since: datetime | None = None
    ev_force_not_charging_since: datetime | None = None
    ev_zero_retry_at: datetime | None = None
    ev_stopped_at: datetime | None = None
    ev_step_up_since: datetime | None = None
    ev_step_down_confirm_count: int = 0
    ev_reserve_guard: bool = False
    ev_reserve_drop_amps: int | None = None
    ev_battery_invalid_since: datetime | None = None
    ev_pause_owned: bool = False
    ev_pause_confirmed: bool = False
    ev_pause_requested_at: datetime | None = None
    ev_pause_resume_requested_at: datetime | None = None
    ev_pause_resume_since: datetime | None = None
    ev_pause_resumed_at: datetime | None = None
    ev_mode_requested: int | None = None
    ev_mode_requested_at: datetime | None = None
    ev_deficit_since: datetime | None = None
    ev_mode2_deficit_since: datetime | None = None
    ev_pause_timestamps: list[datetime] = field(default_factory=list)
    # Rolling, in-memory only: EV draw and household import without the car.
    ev_power_history: list[tuple[datetime, float]] = field(default_factory=list)
    icp_burst_used_s: float = 0.0
    icp_burst_at: datetime | None = None
    icp_spike_sample: datetime | None = None  # meter reading over icp_burst_w, not confirmed yet
    grid_meter_history: list[tuple[datetime, float]] = field(default_factory=list)
    house_import_history: list[tuple[datetime, float]] = field(default_factory=list)
    # Same, but signed (sun left over is negative) and only while the car holds steady.
    house_net_history: list[tuple[datetime, float]] = field(default_factory=list)

    # Maximum-current ceiling. restore_a is the user's own limit (None = nothing owned);
    # prior_a holds our previous values that a late readback may still show.
    ev_max_restore_a: float | None = None
    ev_max_set_a: float | None = None
    ev_max_prior_a: list[float] = field(default_factory=list)
    ev_max_requested_at: datetime | None = None
    ev_max_confirmed_at: datetime | None = None
    ev_max_raise_since: datetime | None = None
    ev_max_raise_target: int | None = None
    ev_max_lowered_at: datetime | None = None
    ev_overdraw_since: datetime | None = None
    heater_no_fit_since: datetime | None = None  # it lacks room even with the car at its minimum
    ev_curve_eased_at: datetime | None = None  # last step down to spare the overload curve
    ev_force_overdraw_since: datetime | None = None  # forced charge: over the import limit
    ev_max_unconfirmed: bool = False
    ev_max_force_held: bool = False  # a forced charge lowered the maximum: raise it in steps

    heater_export_since: datetime | None = None
    pool_export_since: datetime | None = None
    aux_shed_since: datetime | None = None
    heater_shed_since: datetime | None = None
    aux_safe_rearm_until: datetime | None = None

    handoff_waiting_for_off: str | None = None
    handoff_off_confirmed_at: datetime | None = None
    handoff_preempt_winner: str | None = None

    started_at: datetime | None = None
    degraded_since: datetime | None = None
    last_valid_local_at: datetime | None = None
    ev_stale_since: datetime | None = None
    settling_until: datetime | None = None
    virtual_reserved_w: float = 0.0

    heater_last_changed_at: datetime | None = None
    pool_last_changed_at: datetime | None = None
    heater_quarantined: bool = False
    pool_quarantined: bool = False
    ev_quarantined: bool = False
    heater_discrepancy_count: int = 0
    pool_discrepancy_count: int = 0

    ev_external_override_until: datetime | None = None
    heater_external_override_until: datetime | None = None
    pool_external_override_until: datetime | None = None

    savings_today_eur: float = 0.0
    savings_month_eur: float = 0.0
    grid_import_cost_today_eur: float = 0.0
    grid_import_cost_month_eur: float = 0.0
    grid_export_revenue_today_eur: float = 0.0
    grid_export_revenue_month_eur: float = 0.0
    savings_last_tick: datetime | None = None
    savings_last_day: str | None = None
    savings_last_month: str | None = None
    manual_total_expired: bool = False

    heater_seen_active_draw: bool = False
    heater_low_power_since: datetime | None = None
    heater_on_seen_at: datetime | None = None
    heater_no_draw_since: datetime | None = None  # first low reading taken after the switch-on
    heater_not_drawing: bool = False  # on, but a second reading confirms that it takes nothing
    heater_thermostat_idle: bool = False
    # Switched on by hand: first reading of the current run without draw (water at its peak).
    heater_manual_low_since: datetime | None = None
    heater_manual_peak: bool = False
    heater_manual_heated: bool = False  # this run really drew power before the peak
    shower_flow_since: datetime | None = None
    shower_veto_started_at: datetime | None = None
    shower_veto_until: datetime | None = None
    shower_temp_history: list[tuple[datetime, float]] = field(default_factory=list)
    shower_water_history: list[tuple[datetime, float]] = field(default_factory=list)

    ev_at_home_since: datetime | None = None
    ev_nag_sent_day: str | None = None

    cloud_pocket_day: str | None = None
    cloud_pocket_used_kwh_today: float = 0.0
    cloud_pocket_episode_started_at: datetime | None = None
    cloud_pocket_episode_kwh: float = 0.0
    cloud_pocket_last_tick: datetime | None = None
    climate_advice_active: bool = False

    ev_surplus_ewma_w: float | None = None
    ev_surplus_ewma_at: datetime | None = None
    ev_surplus_trend_w_per_min: float = 0.0
    ev_grid_assist_low_since: datetime | None = None
    ev_grid_assist_session_wh: float = 0.0
    ev_grid_assist_last_tick: datetime | None = None
    ev_grid_assist_today_wh: float = 0.0
    ev_solar_today_wh: float = 0.0
    ev_total_today_wh: float = 0.0
    ev_assist_last_day: str | None = None
    ev_start_timestamps: list[datetime] = field(default_factory=list)
    ev_extra_start_margin_amps: int = 0


@dataclass(frozen=True, slots=True)
class LoadAction:
    """Single deterministic actuator intention emitted by the engine."""

    target: str  # "ev_mode", "ev_min_amps", "ev_max_amps", "ev_pause", "heater", "pool"
    action: str  # "set", "turn_on", "turn_off"
    value: int | float | str | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class AlertItem:
    """Grouped operational or safety alert."""

    alert_id: str
    severity: str  # "info" | "warning" | "critical"
    title: str
    detail: str
    target: str = "system"


@dataclass(frozen=True, slots=True)
class FlexLoadStatus:
    """Per-load status, timers, and override info for the radar UI."""

    load_id: str
    name: str
    state: str  # "on" | "off" | "waiting" | "blocked" | "protected" | "quarantined" | "override"
    reason: str
    power_w: float | None
    min_on_remaining_s: int = 0
    min_off_remaining_s: int = 0
    protected: bool = False
    blocked: bool = False
    override_until: datetime | None = None
    quarantined: bool = False


@dataclass(frozen=True, slots=True)
class EvCommitmentStatus:
    """EV departure commitment & boost state."""

    target_soc: float
    target_time_hhmm: str
    allow_grid_topup: bool
    grid_deadline_hhmm: str
    status: str  # "on_track" | "needs_grid" | "at_risk" | "unknown_soc" | "reached"
    boost_active: bool
    boost_until: datetime | None = None
    external_override_until: datetime | None = None


@dataclass(frozen=True, slots=True)
class DispatchPlan:
    """Complete evaluation output for telemetry, UI explanation, and execution."""

    effective_mode: OperatingMode
    degraded: bool
    telemetry_source: TelemetrySource
    usable_surplus_w: float
    ev_budget_w: float
    recommended_ev_amps: int
    recommended_heater_on: bool
    recommended_pool_on: bool
    decision_summary: str
    reasons: tuple[str, ...] = field(default_factory=tuple)
    actions: tuple[LoadAction, ...] = field(default_factory=tuple)
    simulated_actions: tuple[LoadAction, ...] = field(default_factory=tuple)
    traffic_light: GlobalTrafficLight = GlobalTrafficLight.SHADOW
    safety_state: SafetyState = SafetyState.OBSERVING
    icp_headroom_w: float | None = None
    icp_load_ratio_pct: float | None = None
    settling_remaining_s: int = 0
    human_headline: str = ""
    why_by_device: dict[str, str] = field(default_factory=dict)
    flex_loads: tuple[FlexLoadStatus, ...] = field(default_factory=tuple)
    ev_commitment: EvCommitmentStatus | None = None
    washer_suggestion: str | None = None
    battery_advice: str | None = None
    alerts: tuple[AlertItem, ...] = field(default_factory=tuple)
    estimated_savings_today_eur: float | None = None
    estimated_savings_month_eur: float | None = None
    grid_import_cost_today_eur: float | None = None
    grid_import_cost_month_eur: float | None = None
    grid_export_revenue_today_eur: float | None = None
    grid_export_revenue_month_eur: float | None = None
    net_cost_today_eur: float | None = None
    net_cost_month_eur: float | None = None
    savings_formula: str = ""
    freshness_by_source: dict[str, int | None] = field(default_factory=dict)
    heater_thermostat_idle: bool = False
    shower_veto_active: bool = False
    shower_veto_until: datetime | None = None
    extra_shower_active: bool = False
    byd_unplugged_surplus_alert: bool = False
    storm_alert: bool = False
    climate_advice: str | None = None
    cloud_pocket_used_kwh_today: float = 0.0
    cloud_pocket_episode_kwh: float = 0.0
    load_modes: dict[str, str] = field(default_factory=dict)
    pool_in_season: bool = True
    ev_grid_assist_w: float = 0.0
    ev_surplus_ewma_w: float | None = None
    ev_surplus_trend_w_per_min: float = 0.0
    ev_grid_assist_session_wh: float = 0.0
    ev_grid_assist_today_wh: float = 0.0
    ev_solar_fraction_today_pct: float | None = None
    ev_extra_start_margin_amps: int = 0
    ev_grid_assist_status: str = "disabled"
    house_soc_floor: float = DEFAULT_HOUSE_SOC_FLOOR
    ev_battery_soc_floor: float = DEFAULT_EV_BATTERY_SOC_FLOOR
    battery_soc_scale: str = DEFAULT_BATTERY_SOC_SCALE
    battery_soc_source: str = ""
    battery_soc_entity: str = ""
    battery_soc_used: float | None = None
    battery_low_reserve: bool = False
    ev_wait_reason: str = ""
    wait_reasons: dict[str, str] = field(default_factory=dict)
    shadow_comparison: dict[str, object] = field(default_factory=dict)
    ev_paused: bool = False
    ev_pause_owned: bool = False
    ev_pause_confirmed: bool = False
    ev_pause_switch_configured: bool = False
    sungrow_protection_enabled: bool = False
    sungrow_protection_status: str = "disabled"
    sungrow_emergency: bool = False
    battery_grid_charging: bool = False
    battery_grid_charge_w: float = 0.0
    sungrow_diagnostics: dict[str, object] = field(default_factory=dict)
