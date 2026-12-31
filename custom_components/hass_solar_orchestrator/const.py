"""Constants for Solar Excess Orchestrator."""

from __future__ import annotations

from enum import StrEnum

DOMAIN = "hass_solar_orchestrator"
PANEL_URL_PATH = "solar-orchestrator"
PANEL_COMPONENT_NAME = "solar-orchestrator-panel"
PANEL_STATIC_URL = "/hass_solar_orchestrator_static"

CONF_SOLAR_POWER_ENTITY = "solar_power_entity"
CONF_LOAD_POWER_ENTITY = "load_power_entity"
CONF_GRID_POWER_ENTITY = "grid_power_entity"
CONF_GRID_METER_POWER_ENTITY = "grid_meter_power_entity"
CONF_BATTERY_POWER_ENTITY = "battery_power_entity"
CONF_BATTERY_SOC_ENTITY = "battery_soc_entity"
CONF_CLOUD_PV_POWER_ENTITY = "cloud_pv_power_entity"
CONF_CLOUD_GRID_POWER_ENTITY = "cloud_grid_power_entity"
CONF_CLOUD_BATTERY_POWER_ENTITY = "cloud_battery_power_entity"
CONF_CLOUD_BATTERY_SOC_ENTITY = "cloud_battery_soc_entity"

CONF_EV_CONNECTED_ENTITY = "ev_connected_entity"
CONF_EV_CHARGING_ENTITY = "ev_charging_entity"
CONF_EV_POWER_ENTITY = "ev_power_entity"
CONF_EV_CURRENT_ENTITY = "ev_current_entity"
CONF_EV_MIN_CURRENT_ENTITY = "ev_min_current_entity"
CONF_EV_MAX_CURRENT_ENTITY = "ev_max_current_entity"
CONF_EV_MODE_ENTITY = "ev_mode_entity"
CONF_EV_PAUSE_SWITCH_ENTITY = "ev_pause_switch_entity"
CONF_EV_SOC_ENTITY = "ev_soc_entity"
CONF_EV_MODE_SERVICE = "ev_mode_service"

CONF_HEATER_SWITCH_ENTITY = "heater_switch_entity"
CONF_HEATER_TEMP_ENTITY = "heater_temp_entity"
CONF_HEATER_POWER_ENTITY = "heater_power_entity"

CONF_POOL_SWITCH_ENTITY = "pool_switch_entity"
CONF_POOL_POWER_ENTITY = "pool_power_entity"

CONF_TARIFF_PRICE_ENTITY = "tariff_price_entity"
CONF_SOLAR_FORECAST_ENTITY = "solar_forecast_entity"
CONF_HEATER_FLOW_ENTITY = "heater_flow_entity"
CONF_HEATER_DAILY_WATER_ENTITY = "heater_daily_water_entity"
CONF_EV_TRACKER_ENTITY = "ev_tracker_entity"
CONF_WEATHER_ENTITY = "weather_entity"
CONF_CLIMATE_ENTITY = "climate_entity"

CONF_EVAL_INTERVAL_SECONDS = "eval_interval_seconds"
CONF_STALE_TIMEOUT_SECONDS = "stale_timeout_seconds"
CONF_HOUSE_SOC_FLOOR = "house_soc_floor"
CONF_EV_BATTERY_SOC_FLOOR = "ev_battery_soc_floor"
CONF_BATTERY_SOC_SCALE = "battery_soc_scale"
CONF_EV_TARGET_SOC = "ev_target_soc"
CONF_EV_MIN_AMPS = "ev_min_amps"
CONF_EV_MAX_AMPS = "ev_max_amps"
CONF_EV_START_AMPS = "ev_start_amps"
CONF_HEATER_TARGET_TEMP = "heater_target_temp"
CONF_HEATER_START_EXPORT_W = "heater_start_export_w"
CONF_POOL_START_EXPORT_W = "pool_start_export_w"
CONF_POOL_DAILY_MAX_MINUTES = "pool_daily_max_minutes"
CONF_POOL_COOLDOWN_MINUTES = "pool_cooldown_minutes"
CONF_IMPORT_SHED_THRESHOLD_W = "import_shed_threshold_w"
CONF_BATTERY_SLACK_W = "battery_slack_w"
CONF_CONTRACTED_POWER_W = "contracted_power_w"
CONF_ICP_MARGIN_W = "icp_margin_w"
CONF_EV_BATTERY_KWH = "ev_battery_kwh"
CONF_SOLAR_HOURLY_FORECAST_ENTITIES = "solar_hourly_forecast_entities"
CONF_BOOT_GRACE_SECONDS = "boot_grace_seconds"
CONF_SETTLING_LOCK_SECONDS = "settling_lock_seconds"
CONF_SUNGROW_PROTECTION_ENABLED = "sungrow_protection_enabled"
CONF_EV_GRID_ASSIST_ENABLED = "ev_grid_assist_enabled"
CONF_EV_GRID_ASSIST_MAX_FRACTION = "ev_grid_assist_max_fraction"
CONF_EV_GRID_ASSIST_TAU_SECONDS = "ev_grid_assist_tau_seconds"
CONF_EV_GRID_ASSIST_STOP_AFTER_SECONDS = "ev_grid_assist_stop_after_seconds"
CONF_EV_GRID_ASSIST_SESSION_WH = "ev_grid_assist_session_wh"
CONF_EV_GRID_ASSIST_BLOCK_P1 = "ev_grid_assist_block_p1"
CONF_EV_GRID_ASSIST_MAX_PRICE_EUR = "ev_grid_assist_max_price_eur"
CONF_EV_GRID_ASSIST_FALLING_W_PER_MIN = "ev_grid_assist_falling_w_per_min"
CONF_EV_GRID_ASSIST_SUNSET_GUARD_MINUTES = "ev_grid_assist_sunset_guard_minutes"
CONF_EV_GRID_ASSIST_MAX_STARTS_PER_HOUR = "ev_grid_assist_max_starts_per_hour"

DEFAULT_EVAL_INTERVAL_SECONDS = 10
DEFAULT_STALE_TIMEOUT_SECONDS = 30
# The SoC register is polled every 30 s: with the plain timeout a poll one second late
# would discard a good reading.
BATTERY_SOC_POLL_MARGIN_SECONDS = 15
# The direct meter is polled every 5 s; older than this, the averaged register is used instead.
GRID_METER_STALE_SECONDS = 15
DEFAULT_HOUSE_SOC_FLOOR = 20
DEFAULT_EV_BATTERY_SOC_FLOOR = 10
# Forced charge, usable scale: from ENTER down the car leaves room for the battery's share.
FORCE_HANDOVER_SOC_ENTER = 3.0
FORCE_HANDOVER_SOC_EXIT = 10.0
REASON_BATTERY_FLOOR = "battery_floor_breach"
CONF_ALERT_NOTIFY_ENTITY = "alert_notify_entity"
BATTERY_SOC_SCALE_CONFIGURED = "configured"
BATTERY_SOC_SCALE_USABLE = "usable"
BATTERY_SOC_SCALE_BATTERY = "battery"
BATTERY_SOC_SCALES: tuple[str, ...] = (
    BATTERY_SOC_SCALE_CONFIGURED,
    BATTERY_SOC_SCALE_USABLE,
    BATTERY_SOC_SCALE_BATTERY,
)
DEFAULT_BATTERY_SOC_SCALE = BATTERY_SOC_SCALE_CONFIGURED
DEFAULT_EV_TARGET_SOC = 90
DEFAULT_EV_MIN_AMPS = 6
DEFAULT_EV_MAX_AMPS = 32
DEFAULT_EV_START_AMPS = 7
DEFAULT_NOMINAL_VOLTAGE = 222.0
DEFAULT_STEP_UP_MARGIN_W = 150.0
DEFAULT_STEP_UP_HOLD_SECONDS = 30
DEFAULT_SETTLE_SECONDS = 10
DEFAULT_EV_MIN_RUN_SECONDS = 180
DEFAULT_EV_MIN_STOP_SECONDS = 180
DEFAULT_EV_PAUSE_CONFIRM_SECONDS = 30
DEFAULT_EV_MODE_LATENCY_SECONDS = 60
DEFAULT_EV_DEFICIT_PAUSE_HOLD_SECONDS = 60
DEFAULT_EV_STARTUP_GRACE_SECONDS = 30
DEFAULT_EV_MODE2_DEFICIT_HOLD_SECONDS = 20
DEFAULT_EV_LOW_RESERVE_CONFIRM_COUNT = 2
DEFAULT_EV_GRID_ASSIST_ENABLED = False
DEFAULT_EV_GRID_ASSIST_MAX_FRACTION = 0.30
DEFAULT_EV_GRID_ASSIST_TAU_SECONDS = 300
DEFAULT_EV_GRID_ASSIST_STOP_AFTER_SECONDS = 180
DEFAULT_EV_GRID_ASSIST_SESSION_WH = 0.0
DEFAULT_EV_GRID_ASSIST_BLOCK_P1 = True
# 0 = off. A short-window trend cannot tell a passing cloud from dusk, so a default
# threshold would block assist exactly during clouds; dusk is covered by the sunset
# guard and the sustained-low-average stop.
DEFAULT_EV_GRID_ASSIST_FALLING_W_PER_MIN = 0.0
DEFAULT_EV_GRID_ASSIST_SUNSET_GUARD_MINUTES = 45
DEFAULT_EV_GRID_ASSIST_MAX_STARTS_PER_HOUR = 3
EV_GRID_ASSIST_NOISE_TOLERANCE_W = 100.0
DEFAULT_HEATER_TARGET_TEMP = 45.0
DEFAULT_HEATER_NOMINAL_W = 1054.0
DEFAULT_HEATER_START_EXPORT_W = 1150.0
DEFAULT_HEATER_HOLD_SECONDS = 300
DEFAULT_HEATER_MIN_ON_SECONDS = 600
DEFAULT_HEATER_MIN_OFF_SECONDS = 300
HEATER_POWER_MAX_AGE_SECONDS = 120  # plugs report every minute at best
HEATER_IDLE_THRESHOLD_W = 100.0
HEATER_IDLE_ACTIVE_MIN_W = 800.0
HEATER_IDLE_EXIT_W = 300.0
HEATER_IDLE_HOLD_SECONDS = 300
HEATER_NO_DRAW_CONFIRM_SECONDS = 50  # two readings of a plug that reports every minute
HEATER_MANUAL_PEAK_HOLD_SECONDS = 120  # and two separate low readings
# A heater ON at ~0 W with water this close to the learned thermostat cut-off is idle,
# not broken: the mechanical thermostat has simply reached its set point.
HEATER_CUTOFF_IDLE_MARGIN_C = 1.5
# After its cut a mechanical thermostat does not close again until the water is several degrees
# colder: no draw in that band is normal, not a fault.
HEATER_THERMOSTAT_HYSTERESIS_C = 8.0
HEATER_SATISFIED_RETRY_MINUTES = 30

SHOWER_FLOW_THRESHOLD_L_MIN = 2.5
SHOWER_FLOW_HOLD_SECONDS = 45
SHOWER_DELTA_L_60S = 2.0
SHOWER_DELTA_T_C = -1.5
SHOWER_VETO_COOLDOWN_MINUTES = 15
SHOWER_VETO_MAX_MINUTES = 90

CLOUD_POCKET_EPISODE_MAX_KWH = 0.2
CLOUD_POCKET_EPISODE_MAX_SECONDS = 300
CLOUD_POCKET_DAILY_MAX_KWH = 0.5
DEFAULT_POOL_NOMINAL_W = 250.0
DEFAULT_POOL_START_EXPORT_W = 1050.0
DEFAULT_POOL_HOLD_SECONDS = 300
DEFAULT_POOL_MIN_ON_SECONDS = 600
DEFAULT_POOL_MIN_OFF_SECONDS = 600
DEFAULT_POOL_DAILY_MAX_MINUTES = 360
DEFAULT_POOL_COOLDOWN_MINUTES = 60
DEFAULT_IMPORT_SHED_THRESHOLD_W = 300.0
DEFAULT_EMERGENCY_IMPORT_W = 1000.0
DEFAULT_AUX_SHED_HOLD_SECONDS = 600
DEFAULT_AUX_SAFE_REARM_SECONDS = 180
DEFAULT_BATTERY_SLACK_W = 0.0
DEFAULT_BATTERY_DISCHARGE_SHED_W = 100.0
BATTERY_GRID_CHARGE_THRESHOLD_W = 500.0
DEFAULT_SUNGROW_PROTECTION_ENABLED = False
DEFAULT_CONTRACTED_POWER_W = 5750.0
DEFAULT_EV_BATTERY_KWH = 60.0
DEFAULT_ICP_MARGIN_W = 500.0
DEFAULT_BOOT_GRACE_SECONDS = 30
DEFAULT_SETTLING_LOCK_SECONDS = 15
DEFAULT_MANUAL_TOTAL_MINUTES = 60
DEFAULT_EXTERNAL_OVERRIDE_MINUTES = 30
DEFAULT_TARIFF_P1_EUR = 0.24
DEFAULT_TARIFF_P2_EUR = 0.16
DEFAULT_TARIFF_P3_EUR = 0.10
DEFAULT_EXPORT_COMP_EUR = 0.06
DEFAULT_PRIORITY_ORDER: tuple[str, ...] = ("house", "ev", "heater", "pool")
MAX_BLACKBOX_ENTRIES = 200

FORBIDDEN_ENTITY_PATTERNS: tuple[str, ...] = (
    r".*general.*",
    r".*(?:^|[._-])icp(?:$|[._-]).*",
    r".*diferencial.*",
    r".*inverter.*",
    r".*inversor.*",
    r".*(?:^|[._-])bms(?:$|[._-]).*",
    r".*(?:^|[._-])byd(?:$|[._-]).*",
    r".*frigorifico.*",
    r".*nevera.*",
    r".*router.*",
    r".*server.*",
)


class OperatingMode(StrEnum):
    """Top-level orchestrator operating modes."""

    OBSERVING = "observing"
    AUTO_SOLAR = "auto_solar"
    AUTO_EV_MODULATED = "auto_ev_modulated"
    FORCE_EV = "force_ev"
    HOUSE_PRIORITY = "house_priority"
    PAUSED = "paused"
    MANUAL_TOTAL = "manual_total"


class ProfileName(StrEnum):
    """One-touch user profiles."""

    SAVING = "saving"
    COMFORT = "comfort"
    FAST_CHARGE = "fast_charge"
    VACATION = "vacation"


class SafetyState(StrEnum):
    """Safety state machine states for the power arbiter."""

    BOOT_GRACE = "boot_grace"
    OBSERVING = "observing"
    NORMAL = "normal"
    DEGRADED = "degraded"
    SAFE_HOLD = "safe_hold"
    MANUAL_TOTAL = "manual_total"


class GlobalTrafficLight(StrEnum):
    """Global status indicator for the sidebar panel."""

    OPTIMAL = "optimal"
    WARNING = "warning"
    CRITICAL = "critical"
    SHADOW = "shadow"
    MANUAL = "manual"


class TelemetrySource(StrEnum):
    """Active telemetry source."""

    MODBUS = "modbus"
    CLOUD_FALLBACK = "cloud_fallback"
    UNAVAILABLE = "unavailable"


# Options editable both in the options flow and at runtime (panel, services): the last
# writer wins.
SHARED_OPTION_KEYS = (
    CONF_EV_BATTERY_SOC_FLOOR,
    CONF_BATTERY_SOC_SCALE,
    "pool_season_enabled",
    "pool_season_start",
    "pool_season_end",
)
