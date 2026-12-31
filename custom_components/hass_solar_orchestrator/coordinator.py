"""Home Assistant coordinator for Solar Excess Orchestrator."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import math
import re
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import Event, HomeAssistant, valid_entity_id
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from . import acs_arbitration
from .acs_observer import AcsObserver
from .const import (
    BATTERY_SOC_POLL_MARGIN_SECONDS,
    BATTERY_SOC_SCALE_USABLE,
    BATTERY_SOC_SCALES,
    CONF_ALERT_NOTIFY_ENTITY,
    CONF_BATTERY_POWER_ENTITY,
    CONF_BATTERY_SLACK_W,
    CONF_BATTERY_SOC_ENTITY,
    CONF_BATTERY_SOC_SCALE,
    CONF_BOOT_GRACE_SECONDS,
    CONF_CLIMATE_ENTITY,
    CONF_CLOUD_BATTERY_POWER_ENTITY,
    CONF_CLOUD_BATTERY_SOC_ENTITY,
    CONF_CLOUD_GRID_POWER_ENTITY,
    CONF_CLOUD_PV_POWER_ENTITY,
    CONF_CONTRACTED_POWER_W,
    CONF_EV_BATTERY_KWH,
    CONF_EV_BATTERY_SOC_FLOOR,
    CONF_EV_CHARGING_ENTITY,
    CONF_EV_CONNECTED_ENTITY,
    CONF_EV_CURRENT_ENTITY,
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
    CONF_EV_MAX_AMPS,
    CONF_EV_MAX_CURRENT_ENTITY,
    CONF_EV_MIN_AMPS,
    CONF_EV_MIN_CURRENT_ENTITY,
    CONF_EV_MODE_ENTITY,
    CONF_EV_MODE_SERVICE,
    CONF_EV_PAUSE_SWITCH_ENTITY,
    CONF_EV_POWER_ENTITY,
    CONF_EV_SOC_ENTITY,
    CONF_EV_START_AMPS,
    CONF_EV_TARGET_SOC,
    CONF_EV_TRACKER_ENTITY,
    CONF_EVAL_INTERVAL_SECONDS,
    CONF_GRID_METER_POWER_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_HEATER_DAILY_WATER_ENTITY,
    CONF_HEATER_FLOW_ENTITY,
    CONF_HEATER_POWER_ENTITY,
    CONF_HEATER_START_EXPORT_W,
    CONF_HEATER_SWITCH_ENTITY,
    CONF_HEATER_TARGET_TEMP,
    CONF_HEATER_TEMP_ENTITY,
    CONF_HOUSE_SOC_FLOOR,
    CONF_ICP_MARGIN_W,
    CONF_IMPORT_SHED_THRESHOLD_W,
    CONF_LOAD_POWER_ENTITY,
    CONF_POOL_COOLDOWN_MINUTES,
    CONF_POOL_DAILY_MAX_MINUTES,
    CONF_POOL_POWER_ENTITY,
    CONF_POOL_START_EXPORT_W,
    CONF_POOL_SWITCH_ENTITY,
    CONF_SETTLING_LOCK_SECONDS,
    CONF_SOLAR_FORECAST_ENTITY,
    CONF_SOLAR_HOURLY_FORECAST_ENTITIES,
    CONF_SOLAR_POWER_ENTITY,
    CONF_STALE_TIMEOUT_SECONDS,
    CONF_SUNGROW_PROTECTION_ENABLED,
    CONF_TARIFF_PRICE_ENTITY,
    CONF_WEATHER_ENTITY,
    DEFAULT_BATTERY_SLACK_W,
    DEFAULT_BATTERY_SOC_SCALE,
    DEFAULT_BOOT_GRACE_SECONDS,
    DEFAULT_CONTRACTED_POWER_W,
    DEFAULT_EV_BATTERY_KWH,
    DEFAULT_EV_BATTERY_SOC_FLOOR,
    DEFAULT_EV_GRID_ASSIST_BLOCK_P1,
    DEFAULT_EV_GRID_ASSIST_ENABLED,
    DEFAULT_EV_GRID_ASSIST_FALLING_W_PER_MIN,
    DEFAULT_EV_GRID_ASSIST_MAX_FRACTION,
    DEFAULT_EV_GRID_ASSIST_MAX_STARTS_PER_HOUR,
    DEFAULT_EV_GRID_ASSIST_SESSION_WH,
    DEFAULT_EV_GRID_ASSIST_STOP_AFTER_SECONDS,
    DEFAULT_EV_GRID_ASSIST_SUNSET_GUARD_MINUTES,
    DEFAULT_EV_GRID_ASSIST_TAU_SECONDS,
    DEFAULT_EV_MAX_AMPS,
    DEFAULT_EV_MIN_AMPS,
    DEFAULT_EV_START_AMPS,
    DEFAULT_EV_TARGET_SOC,
    DEFAULT_EVAL_INTERVAL_SECONDS,
    DEFAULT_EXTERNAL_OVERRIDE_MINUTES,
    DEFAULT_HEATER_START_EXPORT_W,
    DEFAULT_HEATER_TARGET_TEMP,
    DEFAULT_HOUSE_SOC_FLOOR,
    DEFAULT_ICP_MARGIN_W,
    DEFAULT_IMPORT_SHED_THRESHOLD_W,
    DEFAULT_MANUAL_TOTAL_MINUTES,
    DEFAULT_POOL_COOLDOWN_MINUTES,
    DEFAULT_POOL_DAILY_MAX_MINUTES,
    DEFAULT_POOL_START_EXPORT_W,
    DEFAULT_SETTLING_LOCK_SECONDS,
    DEFAULT_STALE_TIMEOUT_SECONDS,
    DEFAULT_SUNGROW_PROTECTION_ENABLED,
    DOMAIN,
    GRID_METER_STALE_SECONDS,
    HEATER_CUTOFF_IDLE_MARGIN_C,
    HEATER_POWER_MAX_AGE_SECONDS,
    HEATER_THERMOSTAT_HYSTERESIS_C,
    MAX_BLACKBOX_ENTRIES,
    REASON_BATTERY_FLOOR,
    SHARED_OPTION_KEYS,
    GlobalTrafficLight,
    OperatingMode,
    ProfileName,
    SafetyState,
    TelemetrySource,
)
from .engine import (
    TRYDAN_MODE_MODULATED,
    TRYDAN_MODE_SOLAR_ONLY,
    SecurityDenylistViolation,
    ev_max_release_value,
    evaluate,
    evaluate_profile_preview,
    forget_ev_max,
    icp_grid_w,
    is_battery_power_reliable,
    is_forbidden_entity,
    manual_20td_period,
    mark_ev_max_write,
    reconcile_ev_max,
)
from .heater_planner import (
    CALIBRATION_OK,
    COMFORT_MARGIN_C,
    ComfortSpec,
    HeaterLearner,
    HeaterPlan,
    build_heater_plan,
    format_comfort_times,
    parse_comfort_times,
    specs_from_schedule,
)
from .models import (
    CONF_POOL_SEASON_ENABLED,
    CONF_POOL_SEASON_END,
    CONF_POOL_SEASON_START,
    DEFAULT_POOL_SEASON_ENABLED,
    DEFAULT_POOL_SEASON_END,
    DEFAULT_POOL_SEASON_START,
    AlertItem,
    DispatchPlan,
    EnergySnapshot,
    LoadAction,
    OrchestratorConfig,
    OrchestratorState,
    is_pool_in_season,
    is_valid_month_day,
)
from .night_charge import NightChargeState, NightInputs, night_window
from .night_charge import step as night_step
from .planner import (
    DEFAULT_CHARGE_EFFICIENCY,
    PLAN_HORIZON_HOURS,
    BaseLoadLearner,
    HourlyPlan,
    HourOutcome,
    ShadowTracker,
    build_ev_hourly_plan,
    parse_price_series,
    parse_pv_forecast,
    price_unit_factor,
    resolve_deadline,
)
from .sungrow import (
    BATTERY_FLOOR_MAX_PENDING,
    BATTERY_FLOOR_REAL_PCT,
    SUNGROW_MAX_ATTEMPTS_IN_WINDOW,
    SUNGROW_MAX_CONSECUTIVE_FAILURES,
    SUNGROW_MIN_SOC_REGISTER_ADDRESS,
    SUNGROW_MIN_SOC_TARGET_PCT,
    SUNGROW_MIN_SOC_TARGET_RAW,
    SUNGROW_MODBUS_HUB,
    SUNGROW_MODBUS_SLAVE,
    SungrowProtectionState,
    SungrowSnapshot,
    detect_sungrow_external_change,
    estimate_real_soc,
    evaluate_battery_floor,
    evaluate_sungrow_protection,
    invalid_sungrow_sensors,
    read_sungrow_snapshot,
)

try:
    from homeassistant.components.modbus.const import DATA_MODBUS_HUBS as _MODBUS_HUBS_KEY
except Exception:  # pragma: no cover - modbus optional runtime dependency may be absent
    try:
        from homeassistant.util.hass_dict import HassKey

        _MODBUS_HUBS_KEY: Any = HassKey("modbus")
    except Exception:  # pragma: no cover
        _MODBUS_HUBS_KEY = "modbus"

_LOGGER = logging.getLogger(__name__)
STORAGE_VERSION = 1
_CHECKPOINT_SECONDS = 300
_COMFORT_GRACE = timedelta(hours=1)
_WEATHER_CACHE_TTL_SECONDS = 1800.0
_WEATHER_CACHE_MAX_AGE_SECONDS = 21600.0
_WEATHER_BACKOFF_BASE_SECONDS = 60.0
_WEATHER_BACKOFF_MAX_SECONDS = 1800.0
_LOADS = ("ev", "heater", "pool")

# Past-event timestamps in OrchestratorState: persisted across restarts and
# validated on restore (parse errors or future timestamps are dropped).
_PAST_TIMESTAMP_STATE_FIELDS: tuple[str, ...] = (
    "pool_last_tick",
    "last_ev_command_at",
    "ev_started_at",
    "ev_zero_retry_at",
    "ev_force_not_charging_since",
    "ev_stopped_at",
    "ev_step_up_since",
    "ev_pause_requested_at",
    "ev_pause_resume_requested_at",
    "ev_pause_resume_since",
    "ev_pause_resumed_at",
    "ev_mode_requested_at",
    "ev_deficit_since",
    "ev_mode2_deficit_since",
    "ev_max_requested_at",
    "ev_max_confirmed_at",
    "ev_max_raise_since",
    "ev_overdraw_since",
    "ev_battery_invalid_since",
    "heater_export_since",
    "pool_export_since",
    "aux_shed_since",
    "heater_shed_since",
    "handoff_off_confirmed_at",
    "degraded_since",
    "last_valid_local_at",
    "heater_comfort_since",
    "ev_stale_since",
    "heater_last_changed_at",
    "pool_last_changed_at",
    "savings_last_tick",
    "heater_low_power_since",
    "shower_flow_since",
    "shower_veto_started_at",
    "ev_at_home_since",
    "cloud_pocket_episode_started_at",
    "cloud_pocket_last_tick",
    "ev_surplus_ewma_at",
    "ev_grid_assist_low_since",
    "ev_grid_assist_last_tick",
    "icp_burst_at",
)

# Future-expiration (*_until) timestamps in OrchestratorState: persisted across
# restarts and validated on restore (parse errors are dropped).
_UNTIL_TIMESTAMP_STATE_FIELDS: tuple[str, ...] = (
    "pool_cooldown_until",
    "settling_until",
    "ev_external_override_until",
    "heater_external_override_until",
    "pool_external_override_until",
    "shower_veto_until",
    "heater_comfort_lockout_until",
    "aux_safe_rearm_until",
)

# Boot-scoped timestamps intentionally reset on restart (e.g. BOOT_GRACE).
_TRANSIENT_TIMESTAMP_STATE_FIELDS: tuple[str, ...] = (
    "started_at",
    "ev_zero_since",
    "ev_max_lowered_at",
    "ev_curve_eased_at",
    "heater_no_fit_since",
    "ev_force_overdraw_since",
    "heater_manual_low_since",
    "heater_on_seen_at",
    "heater_no_draw_since",
    "icp_spike_sample",
)
_CLOCK_SETTINGS = (
    "ev_target_time_hhmm",
    "ev_grid_deadline_hhmm",
)
_BOOL_SETTINGS = (
    "heater_enabled",
    "pool_enabled",
    "pool_season_enabled",
    "ev_night_charge_enabled",
    "heater_comfort_enabled",
)
_MONTH_DAY_SETTINGS = ("pool_season_start", "pool_season_end")
_NUMBER_SETTINGS = {
    "contracted_power_w": (1000, math.inf),
    "icp_margin_w": (0, math.inf),
    "icp_continuous_w": (0, 15000),
    "icp_burst_w": (0, 15000),
    "icp_burst_minutes": (0, 30),
    "house_soc_floor": (0, 100),
    "ev_battery_soc_floor": (0, 100),
    "ev_target_soc": (20, 100),
    "ev_max_amps": (6, 32),
    "battery_slack_w": (0, 600),
    "heater_target_temp_c": (30, 75),
    "heater_comfort_temp_c": (30, 65),
    "pool_daily_max_minutes": (0, 720),
    **dict.fromkeys(
        ("tariff_p1_eur", "tariff_p2_eur", "tariff_p3_eur", "export_comp_eur"),
        (-math.inf, math.inf),
    ),
}


# Sungrow answers 0x7FFFFFFF / 0xFFFFFFFF when it has no data. No home reaches this power.
MAX_PLAUSIBLE_POWER_W = 100_000.0


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _parse_dt(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return dt_util.as_utc(datetime.fromisoformat(raw))
    except (TypeError, ValueError, OverflowError):
        return None


_PRIOR_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_PRIOR_MAX_BYTES = 256 * 1024
_PRIOR_RECHECK = timedelta(minutes=1)
_PRIOR_KEYS = ("source", "cap_kwh_per_c", "ua_w_per_k", "days", "mae_c", "through")


def _read_prior_file(config_dir: str, entry_id: str) -> tuple[str, Any]:
    """Executor job: read ``<config>/acs_prior_<entry_id>.json`` safely (status, raw)."""
    if not isinstance(entry_id, str) or not _PRIOR_ID_RE.fullmatch(entry_id):
        return "unsafe_path", None
    base = Path(config_dir).resolve()
    path = (base / f"acs_prior_{entry_id}.json").resolve()
    if path.parent != base:
        return "unsafe_path", None
    if not path.is_file():
        return "absent", None
    if path.stat().st_size > _PRIOR_MAX_BYTES:
        return "too_large", None
    with path.open("rb") as fh:
        data = fh.read(_PRIOR_MAX_BYTES + 1)
    if len(data) > _PRIOR_MAX_BYTES:
        return "too_large", None
    try:
        raw = json.loads(data.decode("utf-8"))
    except ValueError:  # includes UnicodeDecodeError and JSONDecodeError
        return "invalid", None
    return ("loaded", raw) if isinstance(raw, dict) else ("invalid", None)


def _learner_ref(learner: HeaterLearner) -> tuple[float, float, str, tuple[float, ...]]:
    model = learner.model
    return (model.cap_kwh_per_c, model.ua_w_per_k, learner.cap_source, tuple(learner.k_samples))


def _restore_ref(learner: HeaterLearner, ref: tuple, *, cap: bool = True) -> None:
    if cap:
        learner.model.cap_kwh_per_c, learner.cap_source = ref[0], ref[2]
    learner.model.ua_w_per_k = ref[1]
    learner.k_samples = list(ref[3])


def _revert_learner(learner: HeaterLearner, undo: tuple[tuple, tuple]) -> None:
    """Undo the prior unless the capacity was genuinely re-learned since applying it.

    UA samples are k·C with the live capacity, so while the prior capacity is in use they
    are derived from it and go with it (same rule as the learner's own sanitising).
    """
    before, after = undo
    model = learner.model
    if math.isclose(model.cap_kwh_per_c, after[0]) and learner.cap_source == after[2]:
        _restore_ref(learner, before)
    elif math.isclose(model.ua_w_per_k, after[1]) and tuple(learner.k_samples) == after[3]:
        _restore_ref(learner, before, cap=False)


_HEATER_TEMP_MAX_AGE = timedelta(minutes=30)
_ENERGY_FORECAST_DOMAINS = frozenset(
    {"forecast_solar", "solcast_solar", "open_meteo_solar_forecast"}
)


# Electrical protections the engine already decided to run despite the shower veto.
_SAFETY_OFF_REASONS = frozenset(
    {
        "degraded_grid_import",
        "icp_overload",
        "battery_emergency_or_grid_charge",
        REASON_BATTERY_FLOOR,
        "user_override_off",  # an explicit order beats the shower veto
    }
)
_MODE_NAMES = {
    OperatingMode.OBSERVING: "observación",
    OperatingMode.AUTO_SOLAR: "automático solar",
    OperatingMode.AUTO_EV_MODULATED: "automático con coche modulado",
    OperatingMode.FORCE_EV: "carga forzada del coche",
    OperatingMode.HOUSE_PRIORITY: "prioridad de la casa",
    OperatingMode.PAUSED: "pausado",
    OperatingMode.MANUAL_TOTAL: "manual total",
}
# Walking every automation's action tree is costly; the denylist is still checked each tick.
_CONFLICT_SCAN_SECONDS = 60.0
# A service call that raised may still have reached the device (e.g. a lost reply).
_LATE_EFFECT_SECONDS = 60.0

_CONDITION_KEYS = frozenset({"condition", "conditions", "if", "while", "until"})
ACS_CONF_LOW = "low"
ACS_CONF_REASON_UNCALIBRATED = "heater_not_calibrated"


def cap_acs_confidence(payload: Mapping[str, Any], calibration_status: str) -> dict[str, Any]:
    """Return a copy of the ACS payload with reserve confidence capped to low.

    Applies only when the HeaterLearner is not ``calibrated``. Never mutates the
    input (cached reports) and is purely observational: no control path reads it.
    """
    out = dict(payload)
    reserve = payload.get("reserve")
    if calibration_status == CALIBRATION_OK or not isinstance(reserve, Mapping):
        return out
    if "confidence" not in reserve:
        return out
    rep = dict(reserve)
    rep["confidence"] = ACS_CONF_LOW
    prev = rep.get("confidence_reasons")
    reasons = (
        [r for r in prev if r != ACS_CONF_REASON_UNCALIBRATED] if isinstance(prev, list) else []
    )
    reasons.append(ACS_CONF_REASON_UNCALIBRATED)
    rep["confidence_reasons"] = reasons
    rep["heater_calibration_status"] = calibration_status
    out["reserve"] = rep
    return out


_RELIABLE_CONFIDENCE = ("medium", "high")
_SCAN_ROLE_CONF = {
    "solar_power": CONF_SOLAR_POWER_ENTITY,
    "grid_power": CONF_GRID_POWER_ENTITY,
    "battery_soc": CONF_BATTERY_SOC_ENTITY,
    "ev_soc": CONF_EV_SOC_ENTITY,
    "ev_connected": CONF_EV_CONNECTED_ENTITY,
    "ev_min_amps": CONF_EV_MIN_CURRENT_ENTITY,
    "heater_switch": CONF_HEATER_SWITCH_ENTITY,
    "heater_power": CONF_HEATER_POWER_ENTITY,
    "heater_temp": CONF_HEATER_TEMP_ENTITY,
    "heater_flow": CONF_HEATER_FLOW_ENTITY,
    "pool_switch": CONF_POOL_SWITCH_ENTITY,
    "weather": CONF_WEATHER_ENTITY,
    "solar_forecast": CONF_SOLAR_FORECAST_ENTITY,
}


def _arbitration_unavailable(reason: str) -> dict[str, Any]:
    """Safe advisory placeholder: never offers a takeover."""
    return {
        "observational": True,
        "recommendation": "observe",
        "reason": reason,
        "takeover_allowed": False,
        "forecast_reliable": False,
    }


def reliable_reserve(acs: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Reserve report usable for arbitration, or ``None`` without a reliable forecast."""
    reserve = acs.get("reserve")
    if acs.get("error") or not acs.get("predictions") or not isinstance(reserve, Mapping):
        return None
    if reserve.get("status") != "ok":
        return None
    return reserve if reserve.get("confidence") in _RELIABLE_CONFIDENCE else None


_OBSERVATION_DOMAINS = frozenset({"notify", "persistent_notification", "logbook", "system_log"})
_TARGET_ID_RE = re.compile(r"(?<![a-z0-9_.])[a-z0-9_]+\.[a-z0-9_]+(?![a-z0-9_.])")


def _extract_target_tokens(value: Any) -> list[str]:
    """Extract normalized domain.name tokens from a target/entity value or template."""
    if isinstance(value, str):
        return _TARGET_ID_RE.findall(value.lower())
    if isinstance(value, (list, tuple, set)):
        tokens: list[str] = []
        for item in value:
            tokens.extend(_extract_target_tokens(item))
        return tokens
    if isinstance(value, dict):
        return _extract_target_tokens(value.get("entity_id"))
    return []


def _service_call_targets(node: Any) -> list[str]:
    """Targeted service names and entity IDs in an automation action tree.

    Conditions (``if``/``choose`` conditions, ``while``/``until``) are skipped, as are
    notification/observation text payloads (e.g. ``notify`` ``data.message``), so an
    automation that only *checks* or *reports* an entity is not treated as controlling it.
    """
    found: list[str] = []
    if isinstance(node, list):
        for item in node:
            found.extend(_service_call_targets(item))
    elif isinstance(node, dict):
        service = node.get("action") or node.get("service")
        if isinstance(service, str) and "." in service:
            domain = service.split(".", 1)[0].strip().lower()
            if "{" in service or domain not in _OBSERVATION_DOMAINS:
                found.extend(_extract_target_tokens(service))
                found.extend(_extract_target_tokens(node.get("target")))
                found.extend(_extract_target_tokens(node.get("entity_id")))
                data = node.get("data")
                if isinstance(data, dict):
                    found.extend(_extract_target_tokens(data.get("entity_id")))
        for key, value in node.items():
            if (
                key not in _CONDITION_KEYS
                and key not in ("target", "data")
                and isinstance(value, (list, dict))
            ):
                found.extend(_service_call_targets(value))
    return found


class SolarOrchestratorCoordinator(DataUpdateCoordinator[DispatchPlan]):
    """Coordinates snapshot acquisition, pure engine evaluation, and serialized execution."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.entry = entry
        interval_s = int(
            entry.options.get(CONF_EVAL_INTERVAL_SECONDS, DEFAULT_EVAL_INTERVAL_SECONDS)
        )
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(seconds=interval_s),
        )
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}_{entry.entry_id}"
        )
        self._pilot_fault: int | None = None
        self._pilot_pause_at: datetime | None = None
        self._exec_lock = asyncio.Lock()
        self._pending_actions: deque[LoadAction] = deque()
        self._queue_generation = 0
        self._next_checkpoint = 0.0
        self._checkpoint_pending = False
        self._urgent_save = False
        self._degraded_since: datetime | None = None
        # The contracted power is site-specific; the default is only a placeholder.
        self._contracted_power_confirmed = False
        self.config = self._build_config()
        # Options this instance was built with. Fixed: entry.options already holds the new
        # values when the old instance saves its state on the way out of a reload.
        self._options_seen = {key: getattr(self.config, key) for key in SHARED_OPTION_KEYS}
        self._pre_vacation: dict[str, Any] | None = None
        self._mode_before_boost: OperatingMode | None = None
        self._session_target: int | None = None
        self._night = NightChargeState()
        self._night_detail = ""
        self._night_soc: tuple[float, datetime] | None = None
        self.runtime_state = OrchestratorState(started_at=dt_util.utcnow())
        self.blackbox: deque[dict[str, Any]] = deque(maxlen=MAX_BLACKBOX_ENTRIES)
        self._last_snapshot: EnergySnapshot | None = None
        self._expected_ev_paused: bool | None = None
        # Fixed for this load: Reconfigure changes entry.data before unloading, and the
        # limit must be given back to the entity it was taken from.
        self._ev_max_entity = self._resolve_ev_max_entity()
        self._expected_heater_on: bool | None = None
        self._expected_pool_on: bool | None = None
        self._heater_last_discrepancy_sample_at: datetime | None = None
        self._heater_discrepancy_cycle_at: datetime | None = None
        self._pool_last_discrepancy_sample_at: datetime | None = None
        self._pool_discrepancy_cycle_at: datetime | None = None
        self._last_ev_pause_alert_ids: frozenset[str] = frozenset()
        self._weather_cache: list[dict[str, Any]] = []
        self._weather_cache_at: datetime | None = None
        self._weather_failures: int = 0
        self._weather_next_retry_at: datetime | None = None
        self._weather_last_error: str | None = None
        self._weather_last_error_at: datetime | None = None
        self._active_conflicts: list[dict[str, Any]] = []
        self._conflict_cache: dict[str, tuple[float, list[dict[str, str]]]] = {}
        self._late_effects: dict[str, tuple[bool, dict[str, Any], datetime]] = {}
        self._late_peak_order: datetime | None = None  # panel order the late stop belongs to
        # Read-only hourly planner (shadow): never feeds actuators.
        self.hourly_plan: HourlyPlan | None = None
        self._hourly_plan_at: datetime | None = None
        self._base_load = BaseLoadLearner()
        self._shadow = ShadowTracker()
        # Water-heater thermal model + hot-water comfort plan (drives the engine directive).
        self._heater = HeaterLearner()
        self._comfort_next: tuple[datetime, float] | None = None  # upcoming comfort time, target
        self._comfort_missed: tuple[datetime, float] | None = None  # heat until, target
        # Passive hot-water observer (shadow only): never feeds actuators.
        self._acs = AcsObserver()
        # Observational relay arbitration (volatile, never persisted nor acted upon).
        self._acs_arbitration: dict[str, Any] = _arbitration_unavailable("not_computed")
        # Optional historical prior (local file): low-confidence reference values only.
        self._reset_prior("not_loaded")
        self.heater_plan: HeaterPlan | None = None
        self._schedule_specs: tuple[ComfortSpec, ...] = ()
        self._schedule_raw: dict[str, Any] = {}
        self._schedule_at: datetime | None = None
        self._schedule_error: str | None = None
        # Hourly PV forecast from HA energy platforms (Forecast.Solar, Solcast, Open-Meteo…).
        self._energy_pv: dict[datetime, float] = {}
        self._energy_pv_at: datetime | None = None
        self._energy_pv_source: str | None = None
        self._sungrow_state = SungrowProtectionState()
        self._last_sungrow_snapshot: SungrowSnapshot | None = None
        self._floor_alert_retry_at: datetime | None = None
        self._floor_since: datetime | None = None
        self._floor_checked = False
        self._failed_targets: set[str] = set()  # orders of this tick the actuator rejected
        self._sungrow_diagnostics: dict[str, Any] = {}
        self._sungrow_active_notifications: set[str] = set()
        if self.config.load_modes is None:
            self.config.load_modes = {"pool": "observing", "heater": "observing", "ev": "observing"}

    def _build_config(self) -> OrchestratorConfig:
        opts = self.entry.options
        return OrchestratorConfig(
            mode=OperatingMode(opts.get("mode", OperatingMode.OBSERVING)),
            stale_timeout_seconds=int(
                opts.get(CONF_STALE_TIMEOUT_SECONDS, DEFAULT_STALE_TIMEOUT_SECONDS)
            ),
            house_soc_floor=float(opts.get(CONF_HOUSE_SOC_FLOOR, DEFAULT_HOUSE_SOC_FLOOR)),
            ev_battery_soc_floor=float(
                opts.get(CONF_EV_BATTERY_SOC_FLOOR, DEFAULT_EV_BATTERY_SOC_FLOOR)
            ),
            battery_soc_scale=(
                str(opts[CONF_BATTERY_SOC_SCALE])
                if opts.get(CONF_BATTERY_SOC_SCALE) in BATTERY_SOC_SCALES
                else DEFAULT_BATTERY_SOC_SCALE
            ),
            ev_target_soc=float(opts.get(CONF_EV_TARGET_SOC, DEFAULT_EV_TARGET_SOC)),
            ev_min_amps=int(opts.get(CONF_EV_MIN_AMPS, DEFAULT_EV_MIN_AMPS)),
            ev_max_amps=int(opts.get(CONF_EV_MAX_AMPS, DEFAULT_EV_MAX_AMPS)),
            ev_start_amps=int(opts.get(CONF_EV_START_AMPS, DEFAULT_EV_START_AMPS)),
            heater_enabled=bool(opts.get("heater_enabled", True)),
            heater_target_temp_c=float(
                opts.get(CONF_HEATER_TARGET_TEMP, DEFAULT_HEATER_TARGET_TEMP)
            ),
            heater_start_export_w=float(
                opts.get(CONF_HEATER_START_EXPORT_W, DEFAULT_HEATER_START_EXPORT_W)
            ),
            pool_enabled=bool(opts.get("pool_enabled", True)),
            pool_start_export_w=float(
                opts.get(CONF_POOL_START_EXPORT_W, DEFAULT_POOL_START_EXPORT_W)
            ),
            pool_daily_max_minutes=int(
                opts.get(CONF_POOL_DAILY_MAX_MINUTES, DEFAULT_POOL_DAILY_MAX_MINUTES)
            ),
            pool_cooldown_minutes=int(
                opts.get(CONF_POOL_COOLDOWN_MINUTES, DEFAULT_POOL_COOLDOWN_MINUTES)
            ),
            pool_season_enabled=bool(
                opts.get(CONF_POOL_SEASON_ENABLED, DEFAULT_POOL_SEASON_ENABLED)
            ),
            pool_season_start=(
                str(opts[CONF_POOL_SEASON_START]).strip()
                if is_valid_month_day(opts.get(CONF_POOL_SEASON_START))
                else DEFAULT_POOL_SEASON_START
            ),
            pool_season_end=(
                str(opts[CONF_POOL_SEASON_END]).strip()
                if is_valid_month_day(opts.get(CONF_POOL_SEASON_END))
                else DEFAULT_POOL_SEASON_END
            ),
            import_shed_threshold_w=float(
                opts.get(CONF_IMPORT_SHED_THRESHOLD_W, DEFAULT_IMPORT_SHED_THRESHOLD_W)
            ),
            battery_slack_w=float(opts.get(CONF_BATTERY_SLACK_W, DEFAULT_BATTERY_SLACK_W)),
            contracted_power_w=float(opts.get(CONF_CONTRACTED_POWER_W, DEFAULT_CONTRACTED_POWER_W)),
            icp_margin_w=float(opts.get(CONF_ICP_MARGIN_W, DEFAULT_ICP_MARGIN_W)),
            boot_grace_seconds=int(opts.get(CONF_BOOT_GRACE_SECONDS, DEFAULT_BOOT_GRACE_SECONDS)),
            settling_lock_seconds=int(
                opts.get(CONF_SETTLING_LOCK_SECONDS, DEFAULT_SETTLING_LOCK_SECONDS)
            ),
            ev_grid_assist_enabled=bool(
                opts.get(CONF_EV_GRID_ASSIST_ENABLED, DEFAULT_EV_GRID_ASSIST_ENABLED)
            ),
            ev_grid_assist_max_fraction=float(
                opts.get(CONF_EV_GRID_ASSIST_MAX_FRACTION, DEFAULT_EV_GRID_ASSIST_MAX_FRACTION)
            ),
            ev_grid_assist_tau_seconds=int(
                opts.get(CONF_EV_GRID_ASSIST_TAU_SECONDS, DEFAULT_EV_GRID_ASSIST_TAU_SECONDS)
            ),
            ev_grid_assist_stop_after_seconds=int(
                opts.get(
                    CONF_EV_GRID_ASSIST_STOP_AFTER_SECONDS,
                    DEFAULT_EV_GRID_ASSIST_STOP_AFTER_SECONDS,
                )
            ),
            ev_grid_assist_session_wh=float(
                opts.get(CONF_EV_GRID_ASSIST_SESSION_WH, DEFAULT_EV_GRID_ASSIST_SESSION_WH)
            ),
            ev_grid_assist_block_p1=bool(
                opts.get(CONF_EV_GRID_ASSIST_BLOCK_P1, DEFAULT_EV_GRID_ASSIST_BLOCK_P1)
            ),
            ev_grid_assist_max_price_eur=(
                float(opts[CONF_EV_GRID_ASSIST_MAX_PRICE_EUR])
                if opts.get(CONF_EV_GRID_ASSIST_MAX_PRICE_EUR) is not None
                and float(opts[CONF_EV_GRID_ASSIST_MAX_PRICE_EUR]) > 0.0
                else None
            ),
            ev_grid_assist_falling_w_per_min=float(
                opts.get(
                    CONF_EV_GRID_ASSIST_FALLING_W_PER_MIN,
                    DEFAULT_EV_GRID_ASSIST_FALLING_W_PER_MIN,
                )
            ),
            ev_grid_assist_sunset_guard_minutes=int(
                opts.get(
                    CONF_EV_GRID_ASSIST_SUNSET_GUARD_MINUTES,
                    DEFAULT_EV_GRID_ASSIST_SUNSET_GUARD_MINUTES,
                )
            ),
            ev_grid_assist_max_starts_per_hour=int(
                opts.get(
                    CONF_EV_GRID_ASSIST_MAX_STARTS_PER_HOUR,
                    DEFAULT_EV_GRID_ASSIST_MAX_STARTS_PER_HOUR,
                )
            ),
            sungrow_protection_enabled=bool(
                opts.get(CONF_SUNGROW_PROTECTION_ENABLED, DEFAULT_SUNGROW_PROTECTION_ENABLED)
            ),
        )

    def _record_blackbox(
        self,
        event_type: str,
        message: str,
        *,
        target: str = "system",
        executed: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "ts": dt_util.utcnow().isoformat(),
            "mode": self.config.mode.value,
            "type": event_type,
            "target": target,
            "message": message,
            "executed": executed,
        }
        if extra:
            entry["extra"] = extra
        self.blackbox.appendleft(entry)
        if executed or event_type in (
            "mode_change",
            "denylist_block",
            "external_override",
            "quarantine",
            "conflict",
            "override",
            "sungrow_protection",
            "sungrow_external_change",
            "sungrow_write",
            "sungrow_write_aborted",
            "sungrow_verified",
            "sungrow_error",
        ):
            self._urgent_save = True

    async def async_load_state(self) -> None:
        """Load persisted counters, ownership flags, Blackbox, and mode."""
        raw = await self._store.async_load()
        if not isinstance(raw, dict) or not raw:
            self.runtime_state.started_at = dt_util.utcnow()
            self._sync_contracted_power_issue()
            await self._async_load_acs_prior()
            return
        if "mode" in raw:
            with contextlib.suppress(ValueError):
                self.config.mode = OperatingMode(raw["mode"])
        if "profile" in raw:
            with contextlib.suppress(ValueError):
                self.config.profile = ProfileName(raw["profile"])
        settings = {
            key: raw[key]
            for key in (
                *_NUMBER_SETTINGS,
                *_BOOL_SETTINGS,
                *_CLOCK_SETTINGS,
                *_MONTH_DAY_SETTINGS,
                "tariff_mode",
                "battery_soc_scale",
                "heater_comfort_times",
                "heater_comfort_schedule",
            )
            if key in raw
        }
        seen = raw.get("options_seen")
        if isinstance(seen, dict):
            for key, value in self._options_seen.items():
                if key in seen and seen[key] != value:
                    settings.pop(key, None)  # changed in the options flow since the last save
                    self._urgent_save = True
        try:
            self._apply_settings(settings)
        except ServiceValidationError as err:
            self.config.mode = OperatingMode.OBSERVING
            self._notify_downgrade("system", str(err))
            _LOGGER.warning(
                "Stored settings invalid, using entry defaults in observing mode: %s", err
            )

        if "priority_order" in raw and isinstance(raw["priority_order"], list):
            ordered_loads = [load for load in raw["priority_order"] if load in _LOADS]
            self.config.priority_order = ("house", *dict.fromkeys((*ordered_loads, *_LOADS)))
        if "protected_loads" in raw and isinstance(raw["protected_loads"], list):
            self.config.protected_loads = tuple(
                dict.fromkeys(x for x in raw["protected_loads"] if x in _LOADS)
            )
        if "blocked_loads" in raw and isinstance(raw["blocked_loads"], list):
            self.config.blocked_loads = tuple(
                dict.fromkeys(x for x in raw["blocked_loads"] if x in _LOADS)
            )

        self.config.manual_total_until = _parse_dt(raw.get("manual_total_until"))
        self.config.ev_boost_until = _parse_dt(raw.get("ev_boost_until"))
        self._night = NightChargeState.from_dict(raw.get("night_charge"))
        fault = raw.get("ev_pilot_fault")
        if type(fault) is int and fault in (4, 5, 6):
            self._pilot_fault = fault
        target = raw.get("ev_session_target")
        if isinstance(target, int) and 20 <= target <= 100:
            self._session_target = target
            self.config.ev_target_hold = str(raw.get("ev_target_hold") or "")
        self.config.vacation_until = _parse_dt(raw.get("vacation_until"))
        if isinstance(raw.get("pre_vacation"), dict):
            self._pre_vacation = raw["pre_vacation"]
        self.config.extra_shower_until = _parse_dt(raw.get("extra_shower_until"))
        self.config.ev_nag_muted_until = _parse_dt(raw.get("ev_nag_muted_until"))
        if self.config.ev_boost_until and self.config.mode == OperatingMode.FORCE_EV:
            try:
                self._mode_before_boost = OperatingMode(
                    raw.get("mode_before_boost") or OperatingMode.AUTO_EV_MODULATED
                )
            except ValueError:
                self._mode_before_boost = OperatingMode.OBSERVING
        for load in ("heater", "pool"):
            override = raw.get(f"{load}_override")
            until = _parse_dt(raw.get(f"{load}_override_until"))
            if override in ("on", "off") and until:
                setattr(self.config, f"{load}_override", override)
                setattr(self.config, f"{load}_override_until", until)
        if isinstance(raw.get("load_modes"), dict):
            self.config.load_modes = {
                k: "active" if raw["load_modes"].get(k) == "active" else "observing" for k in _LOADS
            }

        now = dt_util.utcnow()
        restored_timestamps: dict[str, datetime | None] = {}
        for key in _PAST_TIMESTAMP_STATE_FIELDS:
            dt_val = _parse_dt(raw.get(key))
            if dt_val is not None and dt_val > now:
                _LOGGER.warning("Dropping future stored timestamp for %s: %s", key, dt_val)
                dt_val = None
            restored_timestamps[key] = dt_val
        for key in _UNTIL_TIMESTAMP_STATE_FIELDS:
            restored_timestamps[key] = _parse_dt(raw.get(key))

        burst_at = restored_timestamps["icp_burst_at"]
        icp_burst_used_s = 0.0
        if burst_at is not None and now - burst_at < timedelta(hours=1):
            icp_burst_used_s = max(0.0, _finite_float(raw.get("icp_burst_used_s")) or 0.0)
        else:
            restored_timestamps["icp_burst_at"] = None  # Nor charge the gap to the first reading.

        raw_ev_starts = raw.get("ev_start_timestamps")
        ev_start_timestamps: list[datetime] = []
        if isinstance(raw_ev_starts, list):
            cutoff = now - timedelta(hours=1)
            for item in raw_ev_starts:
                dt_val = _parse_dt(item)
                if dt_val is not None and cutoff <= dt_val <= now:
                    ev_start_timestamps.append(dt_val)

        raw_ev_pauses = raw.get("ev_pause_timestamps")
        ev_pause_timestamps: list[datetime] = []
        if isinstance(raw_ev_pauses, list):
            cutoff = now - timedelta(hours=1)
            for item in raw_ev_pauses:
                dt_val = _parse_dt(item)
                if dt_val is not None and cutoff <= dt_val <= now:
                    ev_pause_timestamps.append(dt_val)

        raw_ev_mode_req = raw.get("ev_mode_requested")
        ev_mode_requested = (
            raw_ev_mode_req
            if not isinstance(raw_ev_mode_req, bool)
            and raw_ev_mode_req in (TRYDAN_MODE_MODULATED, TRYDAN_MODE_SOLAR_ONLY)
            else None
        )

        self.runtime_state = OrchestratorState(
            started_at=now,
            heater_solar_owned=raw.get("heater_solar_owned") is True,
            heater_comfort_owned=raw.get("heater_comfort_owned") is True,
            heater_override_owned=raw.get("heater_override_owned") is True,
            pool_override_owned=raw.get("pool_override_owned") is True,
            pool_solar_owned=raw.get("pool_solar_owned") is True,
            pool_manual_blocked_today=bool(raw.get("pool_manual_blocked_today", False)),
            pool_minutes_today=_finite_float(raw.get("pool_minutes_today")) or 0.0,
            pool_last_day=raw.get("pool_last_day"),
            heater_quarantined=bool(raw.get("heater_quarantined", False)),
            pool_quarantined=bool(raw.get("pool_quarantined", False)),
            ev_quarantined=bool(raw.get("ev_quarantined", False)),
            ev_reserve_guard=raw.get("ev_reserve_guard") is True,
            ev_max_force_held=raw.get("ev_max_force_held") is True,
            icp_burst_used_s=icp_burst_used_s,
            savings_today_eur=_finite_float(raw.get("savings_today_eur")) or 0.0,
            savings_month_eur=_finite_float(raw.get("savings_month_eur")) or 0.0,
            grid_import_cost_today_eur=_finite_float(raw.get("grid_import_cost_today_eur")) or 0.0,
            grid_import_cost_month_eur=_finite_float(raw.get("grid_import_cost_month_eur")) or 0.0,
            grid_export_revenue_today_eur=_finite_float(raw.get("grid_export_revenue_today_eur"))
            or 0.0,
            grid_export_revenue_month_eur=_finite_float(raw.get("grid_export_revenue_month_eur"))
            or 0.0,
            savings_last_day=raw.get("savings_last_day"),
            savings_last_month=raw.get("savings_last_month"),
            heater_seen_active_draw=raw.get("heater_seen_active_draw") is True,
            handoff_waiting_for_off=raw.get("handoff_waiting_for_off")
            if raw.get("handoff_waiting_for_off") in ("pool", "heater")
            else None,
            ev_surplus_ewma_w=_finite_float(raw.get("ev_surplus_ewma_w")),
            ev_surplus_trend_w_per_min=_finite_float(raw.get("ev_surplus_trend_w_per_min")) or 0.0,
            ev_grid_assist_session_wh=_finite_float(raw.get("ev_grid_assist_session_wh")) or 0.0,
            ev_grid_assist_today_wh=_finite_float(raw.get("ev_grid_assist_today_wh")) or 0.0,
            ev_solar_today_wh=_finite_float(raw.get("ev_solar_today_wh")) or 0.0,
            ev_total_today_wh=_finite_float(raw.get("ev_total_today_wh")) or 0.0,
            ev_assist_last_day=raw.get("ev_assist_last_day"),
            ev_start_timestamps=ev_start_timestamps,
            ev_pause_timestamps=ev_pause_timestamps,
            ev_extra_start_margin_amps=int(raw.get("ev_extra_start_margin_amps") or 0),
            ev_pause_owned=raw.get("ev_pause_owned") is True,
            ev_pause_confirmed=raw.get("ev_pause_confirmed") is True,
            ev_mode_requested=ev_mode_requested,
            ev_max_restore_a=_finite_float(raw.get("ev_max_restore_a")),
            ev_max_set_a=_finite_float(raw.get("ev_max_set_a")),
            ev_max_prior_a=[
                amps
                for amps in map(_finite_float, raw.get("ev_max_prior_a") or [])
                if amps is not None
            ],
            **restored_timestamps,
        )
        if self._ev_max_entity is None or raw.get("ev_max_entity") != self._ev_max_entity:
            forget_ev_max(self.runtime_state)  # Never apply one entity's limit to another.
        self._expected_ev_paused = (
            raw.get("expected_ev_paused")
            if isinstance(raw.get("expected_ev_paused"), bool)
            else None
        )
        self._expected_heater_on = (
            raw.get("expected_heater_on")
            if isinstance(raw.get("expected_heater_on"), bool)
            else None
        )
        self._expected_pool_on = (
            raw.get("expected_pool_on") if isinstance(raw.get("expected_pool_on"), bool) else None
        )
        self._heater_last_discrepancy_sample_at = None
        self._heater_discrepancy_cycle_at = self.runtime_state.heater_last_changed_at
        self._pool_last_discrepancy_sample_at = None
        self._pool_discrepancy_cycle_at = self.runtime_state.pool_last_changed_at
        self._heater = HeaterLearner.from_dict(raw.get("heater_learner"))
        try:
            self._acs = AcsObserver.from_dict(
                raw.get("acs_observer"), now, dt_util.get_default_time_zone()
            )
        except Exception:
            _LOGGER.exception("Stored ACS observer state discarded")
            self._acs = AcsObserver()
        base_load = raw.get("planner_base_load_w")
        if isinstance(base_load, dict):
            self._base_load = BaseLoadLearner(initial=base_load)
        shadow_hist = raw.get("planner_shadow_history")
        if isinstance(shadow_hist, list):
            self._shadow.history = [
                o
                for o in (HourOutcome.from_dict(x) for x in shadow_hist if isinstance(x, dict))
                if o is not None
            ][-self._shadow.max_history :]
        history = raw.get("blackbox")
        for item in reversed(history[:MAX_BLACKBOX_ENTRIES] if isinstance(history, list) else []):
            if isinstance(item, dict):
                self.blackbox.appendleft(item)
        self._contracted_power_confirmed = (
            raw.get("contracted_power_confirmed") is True
            or abs(self.config.contracted_power_w - DEFAULT_CONTRACTED_POWER_W) > 0.5
        )
        if isinstance(raw.get("sungrow_protection_enabled"), bool):
            self.config.sungrow_protection_enabled = raw["sungrow_protection_enabled"]
        self._sungrow_state = SungrowProtectionState.from_dict(
            raw.get("sungrow_protection"), now, _parse_dt
        )
        await self._async_load_acs_prior()  # after the learner restore
        self._sync_contracted_power_issue()
        self._record_blackbox("startup", "Integración iniciada en periodo BOOT_GRACE")

    # ------------------------------------------------------------ historical prior
    def _reset_prior(self, status: str) -> None:
        self._prior: dict[str, Any] | None = None
        self._prior_raw: dict[str, Any] | None = None
        self._prior_undo: tuple[tuple, tuple] | None = None
        self._prior_checked_at: datetime | None = None
        self._prior_status = status

    async def _async_load_acs_prior(self) -> None:
        """Load the optional local prior; never raises nor touches actuators."""
        self._reset_prior("absent")
        try:
            from . import acs_prior
        except ImportError:
            self._prior_status = "unavailable"
            return
        try:
            status, raw = await self.hass.async_add_executor_job(
                _read_prior_file, self.hass.config.config_dir, self.entry.entry_id
            )
            if raw is None:
                self._prior_status = status
                return
            self._activate_prior(acs_prior, raw, dt_util.now())
        except Exception:
            _LOGGER.debug("ACS historical prior not loaded", exc_info=True)
            self._reset_prior("error")

    def _activate_prior(self, mod: Any, raw: dict[str, Any], now: datetime) -> None:
        prior = mod.validate_prior(raw, self.entry.entry_id, now)
        if not isinstance(prior, dict):
            self._prior_status = "rejected"
            return
        before = _learner_ref(self._heater)
        try:
            applied = mod.apply_prior(self._heater, prior) is True
        except Exception:
            _restore_ref(self._heater, before)
            raise
        after = _learner_ref(self._heater)
        self._prior, self._prior_raw, self._prior_checked_at = prior, raw, now
        self._prior_undo = (before, after) if applied and after != before else None
        self._prior_status = "active" if self._prior_undo else "not_applied"

    def _check_prior(self, now: datetime) -> None:
        """Revalidate expiry (no file IO, throttled); drop the prior once stale."""
        if self._prior is None:
            return
        last = self._prior_checked_at
        if last is not None and timedelta(0) <= now - last < _PRIOR_RECHECK:
            return
        self._prior_checked_at = now
        try:
            from . import acs_prior

            valid = acs_prior.validate_prior(self._prior_raw, self.entry.entry_id, now)
        except Exception:
            _LOGGER.debug("ACS historical prior revalidation failed", exc_info=True)
            valid = None
        if isinstance(valid, dict):
            return
        if self._prior_undo:
            _revert_learner(self._heater, self._prior_undo)
        self._reset_prior("expired")

    def _persisted_learner(self) -> dict[str, Any]:
        """Learner state without prior reference values (they never reach the Store)."""
        if not self._prior_undo:
            return self._heater.as_dict()
        learner = copy.deepcopy(self._heater)
        _revert_learner(learner, self._prior_undo)
        return learner.as_dict()

    def _prior_payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": self._prior_status,
            "applied": self._prior_undo is not None,
        }
        if self._prior is not None:
            for key in _PRIOR_KEYS:
                value = self._prior.get(key)
                if isinstance(value, float) and not math.isfinite(value):
                    value = None
                out[key] = value
        return out

    def _sync_contracted_power_issue(self) -> None:
        """Ask for the real contracted power while the placeholder default is in use."""
        issue_id = f"contracted_power_unconfirmed_{self.entry.entry_id}"
        if self._contracted_power_confirmed:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="contracted_power_unconfirmed",
            translation_placeholders={"default_w": f"{DEFAULT_CONTRACTED_POWER_W:.0f}"},
        )

    async def async_save_state(self) -> None:
        """Persist runtime counters, settings, and rotating local Blackbox."""
        payload = {
            "mode": self.config.mode.value,
            "profile": self.config.profile.value,
            "heater_enabled": self.config.heater_enabled,
            "pool_enabled": self.config.pool_enabled,
            "house_soc_floor": self.config.house_soc_floor,
            "ev_battery_soc_floor": self.config.ev_battery_soc_floor,
            "battery_soc_scale": self.config.battery_soc_scale,
            "ev_target_soc": self.config.ev_target_soc,
            "ev_max_amps": self.config.ev_max_amps,
            "heater_target_temp_c": self.config.heater_target_temp_c,
            "heater_comfort_enabled": self.config.heater_comfort_enabled,
            "heater_comfort_times": self.config.heater_comfort_times,
            "heater_comfort_temp_c": self.config.heater_comfort_temp_c,
            "heater_comfort_schedule": self.config.heater_comfort_schedule,
            "heater_learner": self._persisted_learner(),
            "heater_comfort_owned": self.runtime_state.heater_comfort_owned,
            "pool_daily_max_minutes": self.config.pool_daily_max_minutes,
            "pool_season_enabled": self.config.pool_season_enabled,
            "pool_season_start": self.config.pool_season_start,
            "pool_season_end": self.config.pool_season_end,
            "battery_slack_w": self.config.battery_slack_w,
            "contracted_power_w": self.config.contracted_power_w,
            "contracted_power_confirmed": self._contracted_power_confirmed,
            "icp_margin_w": self.config.icp_margin_w,
            "icp_continuous_w": self.config.icp_continuous_w,
            "icp_burst_w": self.config.icp_burst_w,
            "icp_burst_minutes": self.config.icp_burst_minutes,
            "priority_order": list(self.config.priority_order),
            "protected_loads": list(self.config.protected_loads),
            "blocked_loads": list(self.config.blocked_loads),
            "ev_target_time_hhmm": self.config.ev_target_time_hhmm,
            "ev_night_charge_enabled": self.config.ev_night_charge_enabled,
            "ev_grid_deadline_hhmm": self.config.ev_grid_deadline_hhmm,
            "tariff_mode": self.config.tariff_mode,
            "tariff_p1_eur": self.config.tariff_p1_eur,
            "tariff_p2_eur": self.config.tariff_p2_eur,
            "tariff_p3_eur": self.config.tariff_p3_eur,
            "export_comp_eur": self.config.export_comp_eur,
            "manual_total_until": (
                self.config.manual_total_until.isoformat()
                if self.config.manual_total_until
                else None
            ),
            "ev_boost_until": (
                self.config.ev_boost_until.isoformat() if self.config.ev_boost_until else None
            ),
            "vacation_until": (
                self.config.vacation_until.isoformat() if self.config.vacation_until else None
            ),
            "extra_shower_until": (
                self.config.extra_shower_until.isoformat()
                if self.config.extra_shower_until
                else None
            ),
            "ev_nag_muted_until": (
                self.config.ev_nag_muted_until.isoformat()
                if self.config.ev_nag_muted_until
                else None
            ),
            "load_modes": dict(self.config.load_modes or {}),
            "heater_solar_owned": self.runtime_state.heater_solar_owned,
            "pool_solar_owned": self.runtime_state.pool_solar_owned,
            "pool_manual_blocked_today": self.runtime_state.pool_manual_blocked_today,
            "pool_minutes_today": round(self.runtime_state.pool_minutes_today, 2),
            "pool_last_day": self.runtime_state.pool_last_day,
            "heater_quarantined": self.runtime_state.heater_quarantined,
            "pool_quarantined": self.runtime_state.pool_quarantined,
            "ev_quarantined": self.runtime_state.ev_quarantined,
            "savings_today_eur": self.runtime_state.savings_today_eur,
            "savings_month_eur": self.runtime_state.savings_month_eur,
            "grid_import_cost_today_eur": self.runtime_state.grid_import_cost_today_eur,
            "grid_import_cost_month_eur": self.runtime_state.grid_import_cost_month_eur,
            "grid_export_revenue_today_eur": self.runtime_state.grid_export_revenue_today_eur,
            "grid_export_revenue_month_eur": self.runtime_state.grid_export_revenue_month_eur,
            "savings_last_day": self.runtime_state.savings_last_day,
            "savings_last_month": self.runtime_state.savings_last_month,
            "blackbox": list(self.blackbox)[:MAX_BLACKBOX_ENTRIES],
        }
        payload["options_seen"] = dict(self._options_seen)
        payload["pre_vacation"] = self._pre_vacation
        payload["heater_override_owned"] = self.runtime_state.heater_override_owned
        payload["pool_override_owned"] = self.runtime_state.pool_override_owned
        payload["heater_seen_active_draw"] = self.runtime_state.heater_seen_active_draw
        payload["handoff_waiting_for_off"] = self.runtime_state.handoff_waiting_for_off
        payload["ev_surplus_ewma_w"] = self.runtime_state.ev_surplus_ewma_w
        payload["ev_surplus_trend_w_per_min"] = self.runtime_state.ev_surplus_trend_w_per_min
        payload["ev_grid_assist_session_wh"] = round(
            self.runtime_state.ev_grid_assist_session_wh, 2
        )
        payload["ev_grid_assist_today_wh"] = round(self.runtime_state.ev_grid_assist_today_wh, 2)
        payload["ev_solar_today_wh"] = round(self.runtime_state.ev_solar_today_wh, 2)
        payload["ev_total_today_wh"] = round(self.runtime_state.ev_total_today_wh, 2)
        payload["ev_assist_last_day"] = self.runtime_state.ev_assist_last_day
        payload["ev_start_timestamps"] = [
            t.isoformat() for t in self.runtime_state.ev_start_timestamps
        ]
        payload["ev_pause_timestamps"] = [
            t.isoformat() for t in self.runtime_state.ev_pause_timestamps
        ]
        payload["ev_extra_start_margin_amps"] = self.runtime_state.ev_extra_start_margin_amps
        payload["ev_pilot_fault"] = self._pilot_fault
        payload["ev_session_target"] = self._session_target
        payload["ev_target_hold"] = self.config.ev_target_hold
        payload["night_charge"] = self._night.as_dict()
        payload["mode_before_boost"] = self._mode_before_boost
        payload["planner_base_load_w"] = self._base_load.as_dict()
        payload["planner_shadow_history"] = [o.as_dict() for o in self._shadow.history]
        payload["expected_ev_paused"] = self._expected_ev_paused
        payload["ev_pause_owned"] = self.runtime_state.ev_pause_owned
        payload["ev_pause_confirmed"] = self.runtime_state.ev_pause_confirmed
        payload["ev_mode_requested"] = self.runtime_state.ev_mode_requested
        payload["ev_reserve_guard"] = self.runtime_state.ev_reserve_guard
        payload["ev_max_force_held"] = self.runtime_state.ev_max_force_held
        # A restart does not cool the breaker down: the time already spent still counts.
        payload["icp_burst_used_s"] = round(self.runtime_state.icp_burst_used_s, 1)
        payload["ev_max_entity"] = self._ev_max_entity
        payload["ev_max_restore_a"] = self.runtime_state.ev_max_restore_a
        payload["ev_max_set_a"] = self.runtime_state.ev_max_set_a
        payload["ev_max_prior_a"] = list(self.runtime_state.ev_max_prior_a)
        payload["expected_heater_on"] = self._expected_heater_on
        payload["expected_pool_on"] = self._expected_pool_on
        payload["sungrow_protection_enabled"] = self.config.sungrow_protection_enabled
        payload["sungrow_protection"] = self._sungrow_state.as_dict()
        try:
            payload["acs_observer"] = self._acs.as_dict()
        except Exception:
            _LOGGER.exception("ACS observer state not serializable; skipped")
        for load in ("heater", "pool"):
            payload[f"{load}_override"] = getattr(self.config, f"{load}_override")
            until = getattr(self.config, f"{load}_override_until")
            payload[f"{load}_override_until"] = until.isoformat() if until else None
        for key in (*_PAST_TIMESTAMP_STATE_FIELDS, *_UNTIL_TIMESTAMP_STATE_FIELDS):
            value = getattr(self.runtime_state, key)
            payload[key] = value.isoformat() if value else None
        self._urgent_save = False
        self._checkpoint_pending = False
        self._next_checkpoint = time.monotonic() + _CHECKPOINT_SECONDS
        try:
            await self._store.async_save(payload)
        except Exception:
            self._urgent_save = True
            self._checkpoint_pending = True
            raise

    def _read_float_w(self, entity_id: str | None) -> tuple[float | None, datetime | None]:
        """Read a power sensor safely (never float(x, 0) on unavailable/unknown)."""
        if not entity_id:
            return None, None
        st = self.hass.states.get(entity_id)
        if st is None or st.state in ("unknown", "unavailable", "none", ""):
            return None, None
        val = _finite_float(st.state)
        unit = str(st.attributes.get("unit_of_measurement", "W")).strip()
        if val is None or unit not in ("W", "kW", "w", "kw"):
            return None, None
        if unit.lower() == "kw":
            val *= 1000.0
        if not abs(val) <= MAX_PLAUSIBLE_POWER_W:
            return None, None
        ts = getattr(st, "last_reported", None) or st.last_updated
        return val, ts

    def _read_float(self, entity_id: str | None) -> float | None:
        return self._read_float_with_ts(entity_id)[0]

    def _read_float_with_ts(self, entity_id: str | None) -> tuple[float | None, datetime | None]:
        if not entity_id:
            return None, None
        st = self.hass.states.get(entity_id)
        if st is None or st.state in ("unknown", "unavailable", "none", ""):
            return None, None
        val = _finite_float(st.state)
        if val is None:
            return None, None
        ts = getattr(st, "last_reported", None) or getattr(st, "last_updated", None)
        return val, ts

    def _read_soc_with_ts(self, entity_id: str | None) -> tuple[float | None, datetime | None]:
        """Read a battery SoC; Sungrow's "no data" (0xFFFF) would arrive as 6553.5 %."""
        val, ts = self._read_float_with_ts(entity_id)
        return (val, ts) if val is not None and 0.0 <= val <= 100.0 else (None, None)

    def _read_bool(self, entity_id: str | None) -> bool:
        if not entity_id:
            return False
        st = self.hass.states.get(entity_id)
        return st is not None and st.state == "on"

    def _read_str(self, entity_id: str | None) -> str:
        if not entity_id:
            return ""
        st = self.hass.states.get(entity_id)
        if st is None or st.state in ("unknown", "unavailable", "none"):
            return ""
        return st.state

    def _pilot_code(self) -> int | None:
        """Read the local V2C REST sensor. -1 denotes missing or stale diagnostics."""
        entity = self.entry.data.get(CONF_EV_MODE_ENTITY)
        if not entity:
            return None
        st = self.hass.states.get(entity)
        attrs = st.attributes if st else {}
        if entity != "sensor.trydan_modo_fv" and "ChargeState" not in attrs:
            return None
        code = attrs.get("ChargeState")
        if type(code) is not int or code not in (0, 1, 2, 4, 5, 6):
            return -1
        ts = getattr(st, "last_reported", None) or getattr(st, "last_updated", None)
        if not ts or not 0 <= (dt_util.utcnow() - ts).total_seconds() <= 135:
            return -1
        if st.state in ("unknown", "unavailable"):
            return -1
        return code

    def _pilot_block(self) -> str:
        code = self._pilot_code()
        faults = {
            4: "F · fallo del sistema o fuga",
            5: "E · fallo del piloto o tierra",
            6: "D · ventilación requerida",
        }
        if code in faults and self._pilot_fault != code:
            self._pilot_fault = code
            self.runtime_state.ev_quarantined = True
            self._urgent_save = True
            self._record_blackbox("quarantine", f"Trydan {faults[code]}", target="ev")
        if self._pilot_fault is not None:
            return f"Trydan {faults[self._pilot_fault]}. Bloqueado hasta revisión manual."
        if code == -1:
            return "Sin diagnóstico reciente del Trydan. Rearme inhibido."
        return ""

    def _guard_pilot_plan(
        self, plan: DispatchPlan, snap: EnergySnapshot, detail: str
    ) -> DispatchPlan:
        fault = self._pilot_fault is not None
        reason = "ev_pilot_fault" if fault else "ev_pilot_unverified"
        actions = tuple(a for a in plan.actions if not a.target.startswith("ev"))
        if (
            snap.ev_pause_switch_available
            and snap.ev_pause_switch_configured
            and not snap.ev_paused
            and (snap.ev_connected or snap.ev_power_w > 50)
            and (fault or snap.ev_power_w > 50)
            and (self.config.load_modes or {}).get("ev") == "active"
            and self.config.mode not in (OperatingMode.OBSERVING, OperatingMode.MANUAL_TOTAL)
            and (
                self._pilot_pause_at is None
                or (snap.now - self._pilot_pause_at).total_seconds() >= 60
            )
        ):
            actions = (LoadAction("ev_pause", "turn_on", reason=reason), *actions)
            self._pilot_pause_at = snap.now
        alert = AlertItem(
            reason, "critical" if fault else "warning", "Protección del Trydan", detail, "ev"
        )
        return replace(
            plan,
            actions=actions,
            alerts=(alert, *plan.alerts),
            simulated_actions=tuple(
                a for a in plan.simulated_actions if not a.target.startswith("ev")
            ),
            reasons=(reason, *plan.reasons),
            ev_wait_reason=reason,
            why_by_device={**plan.why_by_device, "ev": detail},
            human_headline=detail,
            decision_summary=detail,
            traffic_light=GlobalTrafficLight.CRITICAL if fault else GlobalTrafficLight.WARNING,
        )

    def _ev_pause_switch_entity(self) -> str | None:
        """Return the configured EV pause switch, preferring entry.options over entry.data."""
        if CONF_EV_PAUSE_SWITCH_ENTITY in self.entry.options:
            raw = self.entry.options[CONF_EV_PAUSE_SWITCH_ENTITY]
        else:
            raw = self.entry.data.get(CONF_EV_PAUSE_SWITCH_ENTITY)
        if isinstance(raw, str):
            raw = raw.strip()
        return str(raw) if raw else None

    def _resolve_ev_max_entity(self) -> str | None:
        """Return the optional charger maximum-current number, if usable."""
        raw = self.entry.options.get(
            CONF_EV_MAX_CURRENT_ENTITY, self.entry.data.get(CONF_EV_MAX_CURRENT_ENTITY)
        )
        entity_id = raw.strip() if isinstance(raw, str) else ""
        if not entity_id:
            return None
        if entity_id == self.entry.data.get(CONF_EV_MIN_CURRENT_ENTITY):
            _LOGGER.warning("EV maximum current entity ignored: same as minimum (%s)", entity_id)
            return None
        return entity_id

    async def _async_write_ev_max(self, value: Any) -> None:
        """Write the charger maximum current, never above the user's own limit."""
        entity_id = self._ev_max_entity
        self._validate_target_entity(entity_id)
        number = _finite_float(value)
        user_limit = self.runtime_state.ev_max_restore_a
        if (
            entity_id is None
            or not entity_id.startswith("number.")
            or number is None
            or user_limit is None
            or not 0 < number <= user_limit
        ):
            raise ServiceValidationError("Entidad o intensidad máxima de recarga inválida.")
        await self.hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": entity_id, "value": value},
            blocking=True,
        )

    async def _async_give_back_ev_max(self, snapshot: EnergySnapshot) -> None:
        """Restore the user's maximum where the engine emits no commands at all."""
        value = ev_max_release_value(snapshot, self.config, self.runtime_state)
        if value is None or (snapshot.battery_floor_breach and not snapshot.ev_paused):
            return
        async with self._exec_lock:
            if self._pilot_block():
                return
            mark_ev_max_write(snapshot, self.runtime_state, value)
            try:
                await self._async_write_ev_max(value)
            except Exception as err:
                _LOGGER.warning("Could not restore EV maximum current (%s A): %s", value, err)
                self._record_blackbox("action_error", f"ev_max_amps.set: {err}", target="ev")
            else:
                self._record_blackbox(
                    "action",
                    f"ev_max_amps.set({value}) · ev_max_restore_user_limit",
                    target="ev",
                    executed=True,
                )

    async def async_release_ev_max_current(self) -> None:
        """Give the maximum current back when the config entry is unloaded."""
        if self._ev_max_entity is None or self.runtime_state.ev_max_restore_a is None:
            return
        try:
            snapshot = self._build_snapshot()
            reconcile_ev_max(snapshot, self.config, self.runtime_state)
            # A reload while charging is not an exit: lifting the ceiling would leave the
            # car unbounded through boot grace. The stored ownership resumes afterwards.
            reload_while_charging = (
                self._resolve_ev_max_entity() == self._ev_max_entity
                and getattr(self.entry, "disabled_by", None) is None
                and self.config.mode in (OperatingMode.AUTO_EV_MODULATED, OperatingMode.FORCE_EV)
                and snapshot.ev_power_w > 50.0
            )
            if not reload_while_charging:
                await self._async_give_back_ev_max(snapshot)
            await self.async_save_state()
        except Exception:
            _LOGGER.exception("EV maximum current not restored on unload")

    def _vehicle_soc_ready(self, now: datetime) -> bool:
        value, timestamp = self._read_float_with_ts(self.entry.data.get(CONF_EV_SOC_ENTITY))
        return bool(
            value is not None
            and 0 <= value <= 100
            and timestamp is not None
            and 0 <= (now - timestamp).total_seconds() <= 600
        )

    def _clear_ev_target(self) -> None:
        self._session_target = None
        self.config.ev_target_hold = ""

    def _check_ev_target(self, snap: EnergySnapshot) -> None:
        target = self._session_target
        if target is None:
            return
        disconnected = snap.ev_connection_known and not snap.ev_connected
        if disconnected:
            self._clear_ev_target()
        elif self.config.ev_target_hold:
            return
        elif not self._vehicle_soc_ready(snap.now) or snap.ev_soc is None:
            # Restored sessions may precede the BYD entity by a few seconds.
            # Only defer while dispatch is passive. Never extend the deadline.
            started = self.runtime_state.started_at
            if (
                started is not None
                and 0 <= (snap.now - started).total_seconds() < self.config.boot_grace_seconds
                and self.config.mode == OperatingMode.FORCE_EV
                and self.config.ev_boost_until
                and snap.now < self.config.ev_boost_until
            ):
                return
            self.config.ev_target_hold = "Sin datos recientes del coche"
        elif snap.ev_soc >= target:
            self.config.ev_target_hold = f"Objetivo del {target} % alcanzado"
        elif self.config.ev_boost_until and snap.now < self.config.ev_boost_until:
            return
        else:
            self.config.ev_target_hold = "Fin del plazo de carga"
        if self.config.mode == OperatingMode.FORCE_EV:
            self.config.mode = self._mode_before_boost or OperatingMode.AUTO_EV_MODULATED
        self._mode_before_boost = None
        self.config.ev_boost_until = None
        self._urgent_save = True
        self._record_blackbox(
            "override", self.config.ev_target_hold or "VE desconectado", target="ev"
        )

    def _night_dispatch(
        self, snap: EnergySnapshot, dispatch: OrchestratorConfig, pilot_block: str | None
    ) -> OrchestratorConfig:
        """Overlay the opt-in night charge on this tick only; the chosen mode stays put."""
        cfg, state = self.config, self.runtime_state
        if not cfg.ev_night_charge_enabled:
            self._night, self._night_detail = NightChargeState(), "Desactivada."
            return dispatch
        booting = (
            state.started_at is not None
            and 0 <= (snap.now - state.started_at).total_seconds() < cfg.boot_grace_seconds
        )
        manual_pause = snap.ev_paused and not state.ev_pause_owned and not booting
        ext_until = state.ev_external_override_until
        human = manual_pause or (ext_until is not None and snap.now < ext_until)
        block = (
            "El orquestador no está en un modo automático."
            if cfg.mode not in (OperatingMode.AUTO_SOLAR, OperatingMode.AUTO_EV_MODULATED)
            else "El coche está en modo Sombra."
            if (cfg.load_modes or {}).get("ev") != "active"
            else pilot_block
            if pilot_block
            else "El coche está bloqueado, protegido o en cuarentena."
            if state.ev_quarantined or "ev" in (*cfg.blocked_loads, *cfg.protected_loads)
            else "Hay otra sesión de carga en curso."
            if cfg.ev_boost_until or cfg.ev_target_hold or self._session_target is not None
            else "Falta confirmar la potencia contratada."
            if not self._contracted_power_confirmed
            else "El interruptor de pausa del coche no está disponible."
            if not (snap.ev_pause_switch_configured and snap.ev_pause_switch_available)
            and not booting
            else "Pausa o cambio manual del coche."
            if human
            else None
        )
        if snap.ev_soc is not None and self._vehicle_soc_ready(snap.now):
            _, soc_at = self._read_float_with_ts(self.entry.data.get(CONF_EV_SOC_ENTITY))
            self._night_soc = (snap.ev_soc, soc_at or snap.now)
        # A missing sample does not make the previous one old.
        known = self._night_soc
        ev_soc = known[0] if known and (snap.now - known[1]).total_seconds() <= 600 else None
        volts = cfg.nominal_voltage_v
        battery_power = snap.battery_power_w if is_battery_power_reliable(snap, cfg) else None
        soc, floor = snap.battery_soc, cfg.ev_battery_soc_floor
        previous = self._night.status
        decision = night_step(
            self._night,
            NightInputs(
                now=snap.now,
                local=snap.now.astimezone(dt_util.get_default_time_zone()),
                window=night_window(cfg.ev_grid_deadline_hhmm, cfg.ev_target_time_hhmm),
                block=block,
                human=human,
                transient=self._pilot_fault is None
                and (
                    bool(pilot_block)
                    or (snap.ev_pause_switch_configured and not snap.ev_pause_switch_available)
                )
                and cfg.mode in (OperatingMode.AUTO_SOLAR, OperatingMode.AUTO_EV_MODULATED)
                and (cfg.load_modes or {}).get("ev") == "active"
                and not state.ev_quarantined
                and "ev" not in (*cfg.blocked_loads, *cfg.protected_loads),
                connected=snap.ev_connected or not snap.ev_connection_known,
                soc=ev_soc,
                booting=booting,
                target_soc=cfg.ev_target_soc,
                battery_kwh=float(
                    self.entry.options.get(CONF_EV_BATTERY_KWH, DEFAULT_EV_BATTERY_KWH)
                ),
                charge_efficiency=DEFAULT_CHARGE_EFFICIENCY,
                ev_power_w=snap.ev_power_w or 0.0,
                room_w=None
                if (night_grid_w := icp_grid_w(snap)) is None
                else cfg.icp_limit_w - max(0.0, night_grid_w, snap.grid_power_w or 0.0),
                min_charge_w=cfg.ev_min_amps * volts + cfg.step_up_margin_w,
                battery_configured=snap.battery_configured,
                battery_power_w=battery_power,
                # Near the reserve the engine only follows the sun, until the usable
                # charge is exhausted and the grid is the only source left.
                battery_ready=not snap.battery_configured
                or (
                    soc is not None
                    and (
                        (soc == 0 and cfg.battery_soc_scale == BATTERY_SOC_SCALE_USABLE)
                        or floor <= 0
                        or (soc > floor + 2 and not state.ev_reserve_guard)
                    )
                ),
            ),
        )
        self._night_detail = decision.detail
        if self._night.status != previous:
            self._urgent_save = True  # A restart must not forget it is done or cancelled.
            self._record_blackbox("override", f"Carga nocturna: {decision.detail}", target="ev")
        if decision.charge:
            return replace(dispatch, mode=OperatingMode.FORCE_EV, force_ev_keep_reserve=True)
        if decision.hold:
            return replace(dispatch, ev_target_hold=decision.hold)
        return dispatch

    def _build_snapshot(self) -> EnergySnapshot:
        data = self.entry.data
        now = dt_util.utcnow()

        solar_w, solar_ts = self._read_float_w(data.get(CONF_SOLAR_POWER_ENTITY))
        load_w, _ = self._read_float_w(data.get(CONF_LOAD_POWER_ENTITY))
        grid_w, grid_ts = self._read_float_w(data.get(CONF_GRID_POWER_ENTITY))
        bat_power_entity = data.get(CONF_BATTERY_POWER_ENTITY)
        bat_soc_entity = data.get(CONF_BATTERY_SOC_ENTITY)
        bat_w, bat_ts = self._read_float_w(bat_power_entity)
        bat_soc, bat_soc_ts = self._read_soc_with_ts(bat_soc_entity)
        battery_configured = bool(bat_power_entity or bat_soc_entity)
        battery_soc_entity_used = str(bat_soc_entity) if bat_soc_entity else ""
        battery_soc_source = (
            "modbus"
            if (bat_soc_entity and bat_soc is not None)
            else ("unavailable" if bat_soc_entity else "none")
        )

        def _is_fresh(ts: datetime | None, margin_s: float = 0.0) -> bool:
            return (
                ts is not None
                and 0 <= (now - ts).total_seconds() <= self.config.stale_timeout_seconds + margin_s
            )

        critical_invalid = any(not _is_fresh(ts) for ts in (grid_ts, solar_ts))
        source = TelemetrySource.MODBUS
        local_ts = grid_ts or solar_ts
        battery_sensor_invalid = False

        if grid_w is None or solar_w is None:
            cloud_solar_w, cloud_solar_ts = self._read_float_w(data.get(CONF_CLOUD_PV_POWER_ENTITY))
            cloud_grid_w, cloud_grid_ts = self._read_float_w(data.get(CONF_CLOUD_GRID_POWER_ENTITY))
            cloud_bat_w, cloud_bat_ts = self._read_float_w(
                data.get(CONF_CLOUD_BATTERY_POWER_ENTITY)
            )
            cloud_soc_entity = data.get(CONF_CLOUD_BATTERY_SOC_ENTITY)
            cloud_soc, cloud_soc_ts = self._read_soc_with_ts(cloud_soc_entity)
            fresh_cloud_solar = cloud_solar_w if _is_fresh(cloud_solar_ts) else None
            fresh_cloud_grid = cloud_grid_w if _is_fresh(cloud_grid_ts) else None
            fresh_cloud_bat = cloud_bat_w if _is_fresh(cloud_bat_ts) else None
            if fresh_cloud_grid is not None or fresh_cloud_solar is not None:
                solar_w = solar_w if solar_w is not None else fresh_cloud_solar
                grid_w = grid_w if grid_w is not None else fresh_cloud_grid
                bat_w = bat_w if bat_w is not None else fresh_cloud_bat
                if bat_soc is None and cloud_soc is not None:
                    bat_soc = cloud_soc
                    bat_soc_ts = cloud_soc_ts
                    battery_soc_source = "cloud_fallback"
                    battery_soc_entity_used = str(cloud_soc_entity or "")
                source = TelemetrySource.CLOUD_FALLBACK
            else:
                source = TelemetrySource.UNAVAILABLE

        if source == TelemetrySource.MODBUS and battery_configured:
            if bat_power_entity and (bat_w is None or not _is_fresh(bat_ts)):
                battery_sensor_invalid = True
            soc_fresh = _is_fresh(bat_soc_ts, BATTERY_SOC_POLL_MARGIN_SECONDS)
            if bat_soc_entity and (bat_soc is None or not soc_fresh):
                battery_sensor_invalid = True
                if bat_soc is None:
                    battery_soc_source = "unavailable"
            if bat_soc_entity and bat_soc is not None and not soc_fresh:
                battery_soc_source = "stale"

        ev_min_raw = self._read_float(data.get(CONF_EV_MIN_CURRENT_ENTITY))
        ev_power_w, ev_ts = self._read_float_w(data.get(CONF_EV_POWER_ENTITY))
        ev_connected_raw = self._read_str(data.get(CONF_EV_CONNECTED_ENTITY))
        ev_mode_raw = self._read_str(data.get(CONF_EV_MODE_ENTITY))
        ev_pause_entity = self._ev_pause_switch_entity()
        ev_pause_switch_configured = bool(ev_pause_entity)
        ev_pause_raw = self._read_str(ev_pause_entity)
        ev_pause_switch_available = (not ev_pause_entity) or (ev_pause_raw in ("on", "off"))
        ev_paused = ev_pause_raw == "on"
        ev_max_raw = self._read_float(self._ev_max_entity)
        if ev_max_raw is not None and ev_max_raw <= 0:
            ev_max_raw = None
        # A missing maximum only holds back increases; it must not mark EV telemetry stale,
        # which would disable the deficit protections.
        ev_sensor_invalid = False
        if data.get(CONF_EV_POWER_ENTITY) and (ev_power_w is None or not _is_fresh(ev_ts)):
            ev_sensor_invalid = True
        if data.get(CONF_EV_MIN_CURRENT_ENTITY) and ev_min_raw is None:
            ev_sensor_invalid = True
        if data.get(CONF_EV_CONNECTED_ENTITY) and ev_connected_raw not in ("on", "off"):
            ev_sensor_invalid = True
        if data.get(CONF_EV_MODE_ENTITY) and not ev_mode_raw:
            ev_sensor_invalid = True
        tariff_entity = data.get(CONF_TARIFF_PRICE_ENTITY)
        tariff_price = self._read_float(tariff_entity)
        tariff_period: str | None = None
        if tariff_entity:
            t_st = self.hass.states.get(tariff_entity)
            if t_st is not None:
                raw_period = t_st.attributes.get("period") or t_st.attributes.get("tariff_period")
                if isinstance(raw_period, str) and raw_period.strip():
                    tariff_period = raw_period.strip()
        sun_st = self.hass.states.get("sun.sun")
        next_sunset: datetime | None = None
        if sun_st is not None:
            next_sunset = _parse_dt(sun_st.attributes.get("next_setting"))
        solar_forecast_tomorrow = self._read_float(data.get(CONF_SOLAR_FORECAST_ENTITY))
        heater_pwr, heater_pwr_ts = self._read_float_w(data.get(CONF_HEATER_POWER_ENTITY))
        heater_flow = self._read_float(data.get(CONF_HEATER_FLOW_ENTITY))
        heater_daily_water = self._read_float(data.get(CONF_HEATER_DAILY_WATER_ENTITY))
        ev_at_home = self._read_str(data.get(CONF_EV_TRACKER_ENTITY)).lower() == "home"
        weather_id = data.get(CONF_WEATHER_ENTITY)
        w_st = self.hass.states.get(weather_id) if weather_id else None
        outdoor_temp = (
            float(w_st.attributes["temperature"])
            if w_st and isinstance(w_st.attributes.get("temperature"), (int, float))
            else None
        )
        climate_id = data.get(CONF_CLIMATE_ENTITY)
        c_st = self.hass.states.get(climate_id) if climate_id else None
        indoor_temp = (
            float(c_st.attributes["current_temperature"])
            if c_st and isinstance(c_st.attributes.get("current_temperature"), (int, float))
            else None
        )
        sungrow_snap = read_sungrow_snapshot(
            entry_data=data,
            states_get=self.hass.states.get,
            has_modbus_write_service=self.hass.services.has_service("modbus", "write_register"),
            now=now,
            fast_stale_seconds=self.config.stale_timeout_seconds,
            modbus_hubs=self._get_modbus_hubs(),
        )
        self._last_sungrow_snapshot = sungrow_snap

        # Direct meter: only next to a live local reading and with the overload curve, which is
        # what keeps a brief peak from cutting the car.
        meter_w, meter_ts = self._read_float_w(data.get(CONF_GRID_METER_POWER_ENTITY))
        if (
            self.config.icp_continuous_w <= 0
            or source != TelemetrySource.MODBUS
            or meter_ts is None
            or not 0 <= (now - meter_ts).total_seconds() <= GRID_METER_STALE_SECONDS
        ):
            meter_w, meter_ts = None, None

        snap = EnergySnapshot(
            now=now,
            calendar_timezone=dt_util.as_local(now).tzinfo,
            solar_power_w=solar_w,
            load_power_w=load_w,
            grid_power_w=grid_w,
            grid_meter_w=meter_w,
            grid_meter_sample_time=meter_ts,
            battery_power_w=bat_w,
            battery_soc=bat_soc,
            local_sample_time=local_ts,
            solar_sample_time=solar_ts,
            battery_sample_time=bat_ts,
            battery_soc_sample_time=bat_soc_ts,
            battery_soc_source=battery_soc_source,
            battery_soc_entity=battery_soc_entity_used,
            battery_configured=battery_configured,
            battery_sensor_invalid=battery_sensor_invalid,
            ev_sample_time=ev_ts,
            ev_sensor_invalid=ev_sensor_invalid,
            ev_connection_known=ev_connected_raw in ("on", "off"),
            ev_at_home=ev_at_home,
            telemetry_source=source,
            ev_connected=self._read_bool(data.get(CONF_EV_CONNECTED_ENTITY)),
            ev_charging=self._read_bool(data.get(CONF_EV_CHARGING_ENTITY)),
            ev_power_w=ev_power_w or 0.0,
            ev_current_a=self._read_float(data.get(CONF_EV_CURRENT_ENTITY)) or 0.0,
            ev_min_amps_a=int(ev_min_raw) if ev_min_raw is not None else self.config.ev_min_amps,
            ev_mode=self._read_str(data.get(CONF_EV_MODE_ENTITY)),
            ev_soc=self._read_float(data.get(CONF_EV_SOC_ENTITY)),
            ev_paused=ev_paused,
            ev_pause_switch_configured=ev_pause_switch_configured,
            ev_pause_switch_available=ev_pause_switch_available,
            ev_max_current_configured=self._ev_max_entity is not None,
            ev_max_current_a=ev_max_raw,
            heater_on=self._read_bool(data.get(CONF_HEATER_SWITCH_ENTITY)),
            heater_switch_available=(
                not data.get(CONF_HEATER_SWITCH_ENTITY)
                or self._read_str(data.get(CONF_HEATER_SWITCH_ENTITY)) in ("on", "off")
            ),
            heater_temp_c=self._read_float(data.get(CONF_HEATER_TEMP_ENTITY)),
            heater_power_w=heater_pwr,
            heater_power_sample_time=heater_pwr_ts,
            heater_flow_l_min=heater_flow,
            heater_daily_water_l=heater_daily_water,
            pool_on=self._read_bool(data.get(CONF_POOL_SWITCH_ENTITY)),
            pool_power_w=self._read_float_w(data.get(CONF_POOL_POWER_ENTITY))[0],
            tariff_price_eur=tariff_price,
            tariff_period=tariff_period,
            next_sunset=next_sunset,
            solar_forecast_tomorrow_kwh=solar_forecast_tomorrow,
            weather_daily_forecast=(
                tuple(self._weather_cache) if self._weather_cache_is_valid(now) else ()
            ),
            outdoor_temp_c=outdoor_temp,
            indoor_temp_c=indoor_temp,
            critical_sensor_invalid=critical_invalid,
            sungrow_emergency=bool(
                self.config.sungrow_protection_enabled and sungrow_snap.emergency
            ),
        )
        self._last_snapshot = snap
        return snap

    def _reset_load_discrepancy(self, load_id: str, *, clear_sample: bool = True) -> None:
        """Reset W-return discrepancy tracking for a load on cycle change or clear."""
        if load_id == "heater":
            self.runtime_state.heater_discrepancy_count = 0
            self._heater_discrepancy_cycle_at = None
            if clear_sample:
                self._heater_last_discrepancy_sample_at = None
        elif load_id == "pool":
            self.runtime_state.pool_discrepancy_count = 0
            self._pool_discrepancy_cycle_at = None
            if clear_sample:
                self._pool_last_discrepancy_sample_at = None

    def _handle_heater_low_power(self, snapshot: EnergySnapshot, now: datetime) -> bool:
        """Return True if low heater draw is explained by thermostat cut-off or met target."""
        window = self.heater_plan.next_window() if self.heater_plan else None
        temp_fresh = snapshot.heater_temp_c is not None and self._heater_temp_fresh(now)
        idle_band_c = HEATER_CUTOFF_IDLE_MARGIN_C + HEATER_THERMOSTAT_HYSTERESIS_C
        at_cutoff = (
            temp_fresh
            and snapshot.heater_temp_c is not None
            and snapshot.heater_temp_c >= self._heater.model.max_c - idle_band_c
        )
        comfort_met = (
            temp_fresh
            and snapshot.heater_temp_c is not None
            and self.runtime_state.heater_comfort_owned
            and window is not None
            and now < window.at
            and snapshot.heater_temp_c >= window.target_c
        )
        if at_cutoff or comfort_met:
            # The target is already met. A mechanical thermostat can refuse
            # to draw immediately, even though the relay is working.
            self.runtime_state.heater_thermostat_idle = True
            self.runtime_state.heater_discrepancy_count = 0
            return True
        return False

    def _step_load_w_return(
        self,
        *,
        load_id: str,
        now: datetime,
        power_w: float | None,
        sample_time: datetime | None,
        last_changed_at: datetime | None,
        quarantined: bool,
        skip_reason_active: bool,
        quarantine_msg: str,
        on_low_power: Callable[[], bool] | None = None,
    ) -> None:
        """Count up to 3 fresh, post-order, strictly increasing W-return discrepancy samples."""
        cycle_attr = f"_{load_id}_discrepancy_cycle_at"
        last_sample_attr = f"_{load_id}_last_discrepancy_sample_at"
        count_attr = f"{load_id}_discrepancy_count"
        quarantined_attr = f"{load_id}_quarantined"

        prev_cycle_at: datetime | None = getattr(self, cycle_attr)
        if last_changed_at is None:
            if prev_cycle_at is not None:
                self._reset_load_discrepancy(load_id, clear_sample=True)
            return
        if prev_cycle_at is not None and last_changed_at != prev_cycle_at:
            self._reset_load_discrepancy(load_id, clear_sample=True)
        setattr(self, cycle_attr, last_changed_at)

        if quarantined:
            return
        if skip_reason_active:
            setattr(self.runtime_state, count_attr, 0)
            return
        if (now - last_changed_at).total_seconds() < 30.0:
            return
        if power_w is None or sample_time is None:
            return
        sample_age_s = (now - sample_time).total_seconds()
        if sample_age_s < 0.0 or sample_age_s > 120.0:
            return
        if sample_time < last_changed_at:
            return
        last_sample_at: datetime | None = getattr(self, last_sample_attr)
        if last_sample_at is not None and sample_time <= last_sample_at:
            return

        setattr(self, last_sample_attr, sample_time)
        if power_w >= 20.0:
            setattr(self.runtime_state, count_attr, 0)
            return
        if on_low_power is not None and on_low_power():
            return
        count = int(getattr(self.runtime_state, count_attr)) + 1
        setattr(self.runtime_state, count_attr, count)
        if count >= 3:
            setattr(self.runtime_state, quarantined_attr, True)
            if load_id == "heater":
                self._hourly_plan_at = None
            self._record_blackbox("quarantine", quarantine_msg, target=load_id)

    def _adopt_late_effects(self, snapshot: EnergySnapshot) -> None:
        """Take ownership of orders that raised but did reach the switch.

        Otherwise our own pause would look like a manual one and never be resumed.
        """
        observed = {
            "ev_pause": snapshot.ev_paused if snapshot.ev_pause_switch_available else None,
            "heater": snapshot.heater_on if snapshot.heater_switch_available else None,
            "pool": (
                snapshot.pool_on
                if self._read_str(self.entry.data.get(CONF_POOL_SWITCH_ENTITY)) in ("on", "off")
                else None
            ),
        }
        for target, (wanted, changes, at) in list(self._late_effects.items()):
            if not 0.0 <= (snapshot.now - at).total_seconds() <= _LATE_EFFECT_SECONDS:
                del self._late_effects[target]
            elif observed[target] is wanted:
                del self._late_effects[target]
                for key, value in changes.items():
                    setattr(self.runtime_state, key, value)
                if (
                    target == "heater"
                    and not wanted
                    and self._late_peak_order is not None
                    and self.config.heater_override_until == self._late_peak_order
                ):
                    self._drop_override("heater")  # the same order, not a newer one
                setattr(
                    self,
                    "_expected_ev_paused" if target == "ev_pause" else f"_expected_{target}_on",
                    wanted,
                )
                self._urgent_save = True
                self._record_blackbox(
                    "action", "La orden dio error, pero el equipo la aplicó.", target=target
                )

    def _notify_downgrade(self, load_id: str, detail: str) -> None:
        """Never fall back to shadow silently: raise a repair issue."""
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"control_downgraded_{load_id}_{self.entry.entry_id}",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key="control_downgraded",
            translation_placeholders={"load": load_id, "detail": detail},
        )

    def _clear_downgrade(self, load_id: str) -> None:
        ir.async_delete_issue(
            self.hass, DOMAIN, f"control_downgraded_{load_id}_{self.entry.entry_id}"
        )

    def _check_w_return_and_external(self, snapshot: EnergySnapshot) -> None:
        """Verify W-return feedback & detect external manual changes (M18/M19)."""
        now = snapshot.now
        started = self.runtime_state.started_at
        if (
            started is not None
            and 0.0 <= (now - started).total_seconds() < self.config.boot_grace_seconds
        ):
            # Right after a restart a switch may report a restored, not real, state for a
            # moment. That is not a person: judge it once the boot grace is over.
            return
        if (
            self._expected_ev_paused is not None
            and snapshot.ev_pause_switch_configured
            and snapshot.ev_pause_switch_available
            and snapshot.ev_paused != self._expected_ev_paused
        ):
            pending_confirm = (
                self._expected_ev_paused is True
                and not self.runtime_state.ev_pause_confirmed
                and self.runtime_state.ev_pause_requested_at is not None
            ) or (
                self._expected_ev_paused is False
                and self.runtime_state.ev_pause_resume_requested_at is not None
            )
            if not pending_confirm:
                self.runtime_state.ev_external_override_until = now + timedelta(
                    minutes=DEFAULT_EXTERNAL_OVERRIDE_MINUTES
                )
                self._expected_ev_paused = None
                self.runtime_state.ev_pause_owned = False
                self.runtime_state.ev_pause_confirmed = False
                self.runtime_state.ev_pause_requested_at = None
                self.runtime_state.ev_pause_resume_requested_at = None
                self.runtime_state.ev_pause_resume_since = None
                self._record_blackbox(
                    "external_override",
                    "Cambio externo detectado en pausa VE: control VE pausado 30 min",
                    target="ev",
                )
        heater_switch_state = self._read_str(self.entry.data.get(CONF_HEATER_SWITCH_ENTITY))
        if self._expected_heater_on is None:
            self._reset_load_discrepancy("heater", clear_sample=True)
        elif heater_switch_state in ("on", "off"):
            if snapshot.heater_on != self._expected_heater_on:
                self.runtime_state.heater_external_override_until = now + timedelta(
                    minutes=DEFAULT_EXTERNAL_OVERRIDE_MINUTES
                )
                self._expected_heater_on = None
                self.runtime_state.heater_solar_owned = False
                self.runtime_state.heater_comfort_owned = False
                self._drop_override("heater")
                self._reset_load_discrepancy("heater", clear_sample=True)
                self._record_blackbox(
                    "external_override",
                    "Cambio externo detectado en Termo: control pausado 30 min",
                    target="heater",
                )
            elif not self._expected_heater_on:
                self._reset_load_discrepancy("heater", clear_sample=True)
            else:
                self._step_load_w_return(
                    load_id="heater",
                    now=now,
                    power_w=snapshot.heater_power_w,
                    sample_time=snapshot.heater_power_sample_time,
                    last_changed_at=self.runtime_state.heater_last_changed_at,
                    quarantined=self.runtime_state.heater_quarantined,
                    skip_reason_active=(
                        self.runtime_state.heater_thermostat_idle
                        or self.runtime_state.heater_seen_active_draw
                    ),
                    quarantine_msg="Termo en cuarentena: ON sin consumo real en W",
                    on_low_power=lambda: self._handle_heater_low_power(snapshot, now),
                )

        pool_in_season = is_pool_in_season(snapshot.calendar_time, self.config)
        if not pool_in_season:
            if self._expected_pool_on is not None and not snapshot.pool_on:
                self._expected_pool_on = None
            self._reset_load_discrepancy("pool", clear_sample=True)
        elif self._expected_pool_on is None:
            self._reset_load_discrepancy("pool", clear_sample=True)
        elif self._read_str(self.entry.data.get(CONF_POOL_SWITCH_ENTITY)) in ("on", "off"):
            if snapshot.pool_on != self._expected_pool_on:
                self.runtime_state.pool_external_override_until = now + timedelta(
                    minutes=DEFAULT_EXTERNAL_OVERRIDE_MINUTES
                )
                self._expected_pool_on = None
                self.runtime_state.pool_solar_owned = False
                self._drop_override("pool")
                self._reset_load_discrepancy("pool", clear_sample=True)
                self._record_blackbox(
                    "external_override",
                    "Cambio externo detectado en Depuradora: control pausado 30 min",
                    target="pool",
                )
            elif not self._expected_pool_on:
                self._reset_load_discrepancy("pool", clear_sample=True)
            else:
                _, pool_pwr_ts = self._read_float_w(self.entry.data.get(CONF_POOL_POWER_ENTITY))
                self._step_load_w_return(
                    load_id="pool",
                    now=now,
                    power_w=snapshot.pool_power_w,
                    sample_time=pool_pwr_ts,
                    last_changed_at=self.runtime_state.pool_last_changed_at,
                    quarantined=self.runtime_state.pool_quarantined,
                    skip_reason_active=False,
                    quarantine_msg="Depuradora en cuarentena: ON sin consumo real en W",
                )

    def _drop_override(self, load_id: str) -> None:
        """Forget a panel/service override: the last human action at the switch wins."""
        setattr(self.config, f"{load_id}_override", None)
        setattr(self.config, f"{load_id}_override_until", None)
        setattr(self.runtime_state, f"{load_id}_override_owned", False)

    def _end_vacation(self) -> None:
        """Undo what the vacation profile switched, keeping any change made meanwhile."""
        saved = self._pre_vacation
        if saved is None and self.config.profile == ProfileName.VACATION:
            saved = {}  # started by a version that did not store the previous values
        self.config.vacation_until = None
        self._pre_vacation = None
        if saved is None:
            return
        self.config.heater_enabled = self.config.heater_enabled or (
            saved.get("heater_enabled") is not False
        )
        self.config.pool_enabled = self.config.pool_enabled and (
            saved.get("pool_enabled") is not False
        )
        if self.config.profile == ProfileName.VACATION:
            try:
                self.config.profile = ProfileName(saved.get("profile"))
            except ValueError:
                self.config.profile = ProfileName.COMFORT
        self._hourly_plan_at = None

    def _validate_target_entity(self, entity_id: str | None) -> None:
        """Enforce immutable anti-cut Denylist before any physical call."""
        if not entity_id or not valid_entity_id(entity_id):
            raise ServiceValidationError("Falta una entidad o servicio válido para la carga.")
        if is_forbidden_entity(entity_id):
            raise SecurityDenylistViolation(
                f"Acción bloqueada por Denylist inmutable sobre entidad prohibida: {entity_id}"
            )

    def purge_pending_actions(self) -> int:
        """Clear any queued actions immediately when entering Sombra or Manual total."""
        self._queue_generation += 1
        count = len(self._pending_actions)
        self._pending_actions.clear()
        return count

    async def _async_execute_actions(
        self,
        actions: tuple[LoadAction, ...],
        on_success: Callable[[LoadAction], None] | None = None,
        on_error: Callable[[LoadAction], None] | None = None,
    ) -> None:
        """Execute emitted actuator actions sequentially under a lock with Denylist guard."""
        if self.config.mode == OperatingMode.MANUAL_TOTAL:
            actions = tuple(act for act in actions if act.reason == REASON_BATTERY_FLOOR)
        if self.config.mode == OperatingMode.OBSERVING or (
            self.config.mode == OperatingMode.MANUAL_TOTAL and not actions
        ):
            self.purge_pending_actions()
            return
        if not actions:
            return
        generation = self._queue_generation
        data = self.entry.data
        async with self._exec_lock:
            if generation != self._queue_generation:
                return
            self._pending_actions.extend(actions)
            while self._pending_actions:
                if self.config.mode == OperatingMode.OBSERVING or (
                    self.config.mode == OperatingMode.MANUAL_TOTAL
                    and self._pending_actions[0].reason != REASON_BATTERY_FLOOR
                ):
                    self.purge_pending_actions()
                    return
                act = self._pending_actions.popleft()
                grp = "ev" if act.target.startswith("ev") else act.target
                if (
                    grp == "ev"
                    and self._pilot_block()
                    and not (act.target == "ev_pause" and act.action == "turn_on")
                ):
                    self._record_blackbox("action_skipped", "Protección del piloto", target="ev")
                    continue
                if (self.config.load_modes or {}).get(grp, "observing") != "active":
                    self._record_blackbox(
                        "simulated",
                        f"[Carga en Sombra] Omitida orden real {act.target}.{act.action}",
                        target=act.target,
                        executed=False,
                    )
                    continue
                if (
                    act.target == "heater"
                    and act.action == "turn_off"
                    and act.reason not in _SAFETY_OFF_REASONS
                    and self.runtime_state.shower_veto_until is not None
                    and dt_util.utcnow() < self.runtime_state.shower_veto_until
                ):
                    self._record_blackbox(
                        "shower_pattern",
                        "Veto de ducha activo: turn_off retenido en el punto de envío",
                        target="heater",
                        executed=False,
                    )
                    continue
                try:
                    if act.target in ("heater", "pool") and act.action in ("turn_on", "turn_off"):
                        key = (
                            CONF_HEATER_SWITCH_ENTITY
                            if act.target == "heater"
                            else CONF_POOL_SWITCH_ENTITY
                        )
                        entity_id = data.get(key)
                        self._validate_target_entity(entity_id)
                        if not entity_id.startswith("switch."):
                            raise ServiceValidationError("Se requiere una entidad switch.")
                        current = self._read_str(entity_id)
                        if current not in ("on", "off"):
                            raise ServiceValidationError("No consta el estado del interruptor.")
                        if current == ("on" if act.action == "turn_on" else "off"):
                            self._record_blackbox(
                                "action_skipped",
                                "El interruptor ya está en el estado solicitado.",
                                target=act.target,
                            )
                            continue
                        await self.hass.services.async_call(
                            "switch",
                            act.action,
                            {"entity_id": entity_id},
                            blocking=True,
                        )
                        setattr(self, f"_expected_{act.target}_on", act.action == "turn_on")
                    elif act.target == "ev_pause" and act.action in ("turn_on", "turn_off"):
                        entity_id = self._ev_pause_switch_entity()
                        self._validate_target_entity(entity_id)
                        if not entity_id.startswith("switch."):
                            raise ServiceValidationError("Se requiere una entidad switch.")
                        current = self._read_str(entity_id)
                        if current not in ("on", "off"):
                            raise ServiceValidationError("No consta el estado del interruptor.")
                        if current == ("on" if act.action == "turn_on" else "off"):
                            self._record_blackbox(
                                "action_skipped",
                                "El interruptor ya está en el estado solicitado.",
                                target=act.target,
                            )
                            continue
                        await self.hass.services.async_call(
                            "switch",
                            act.action,
                            {"entity_id": entity_id},
                            blocking=True,
                        )
                        self._expected_ev_paused = act.action == "turn_on"
                    elif act.target == "ev_min_amps" and act.action == "set":
                        entity_id = data.get(CONF_EV_MIN_CURRENT_ENTITY)
                        self._validate_target_entity(entity_id)
                        if (
                            not entity_id.startswith("number.")
                            or not isinstance(act.value, int)
                            or not self.config.ev_min_amps <= act.value <= self.config.ev_max_amps
                        ):
                            raise ServiceValidationError("Entidad o corriente de recarga inválida.")
                        await self.hass.services.async_call(
                            "number",
                            "set_value",
                            {"entity_id": entity_id, "value": act.value},
                            blocking=True,
                        )
                    elif act.target == "ev_max_amps" and act.action == "set":
                        await self._async_write_ev_max(act.value)
                    elif act.target == "ev_mode" and act.action == "set" and act.value is not None:
                        svc = str(data.get(CONF_EV_MODE_SERVICE) or "").strip()
                        self._validate_target_entity(svc)
                        domain_name, service_name = svc.split(".", 1)
                        await self.hass.services.async_call(
                            domain_name,
                            service_name,
                            {"modo": int(act.value)},
                            blocking=True,
                        )
                    else:
                        raise ServiceValidationError("Orden de actuador no válida.")
                    if on_success is not None:
                        on_success(act)
                    self._record_blackbox(
                        "action",
                        f"{act.target}.{act.action}({act.value}) · {act.reason}",
                        target=act.target,
                        executed=True,
                    )
                except SecurityDenylistViolation as err:
                    self._failed_targets.add(act.target)
                    _LOGGER.error("%s", err)
                    self._record_blackbox("denylist_block", str(err), target=act.target)
                    if grp in ("pool", "heater") and self.config.load_modes is not None:
                        self.config.load_modes[grp] = "observing"
                        self._notify_downgrade(grp, str(err))
                        self._urgent_save = True
                        continue
                    self.config.mode = OperatingMode.OBSERVING
                    self._notify_downgrade("system", str(err))
                    self.purge_pending_actions()
                    return
                except Exception as err:
                    self._failed_targets.add(act.target)
                    if on_error is not None and not isinstance(err, ServiceValidationError):
                        on_error(act)
                    _LOGGER.warning(
                        "Failed orchestrator action %s.%s(%s): %s",
                        act.target,
                        act.action,
                        act.value,
                        err,
                    )
                    self._record_blackbox(
                        "action_error",
                        f"{act.target}.{act.action}: {err}",
                        target=act.target,
                    )

    def _weather_cache_is_valid(self, now: datetime) -> bool:
        """Return True if cached weather forecast is present and within validity."""
        if not self._weather_cache or self._weather_cache_at is None:
            return False
        age = (now - self._weather_cache_at).total_seconds()
        return 0.0 <= age <= _WEATHER_CACHE_MAX_AGE_SECONDS

    async def _async_refresh_weather_cache(self) -> None:
        """Fetch 3-5 day daily weather forecast with 30-min cache and backoff (V3-M05)."""
        now = dt_util.utcnow()
        if (
            self._weather_cache_at is not None
            and (now - self._weather_cache_at).total_seconds() > _WEATHER_CACHE_MAX_AGE_SECONDS
        ):
            self._weather_cache = []
        if (
            self._weather_cache_at is not None
            and 0.0 <= (now - self._weather_cache_at).total_seconds() < _WEATHER_CACHE_TTL_SECONDS
        ):
            return
        if self._weather_next_retry_at is not None and now < self._weather_next_retry_at:
            return
        weather_id = self.entry.data.get(CONF_WEATHER_ENTITY)
        if not weather_id or not self.hass.states.get(weather_id):
            return
        try:
            resp = await self.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"entity_id": weather_id, "type": "daily"},
                blocking=True,
                return_response=True,
            )
            fc = (resp or {}).get(weather_id, {}).get("forecast")
            if not isinstance(fc, list):
                raise ValueError("Invalid weather forecast payload")
        except Exception as err:
            self._weather_failures += 1
            backoff_s = min(
                _WEATHER_BACKOFF_MAX_SECONDS,
                _WEATHER_BACKOFF_BASE_SECONDS * (2 ** (self._weather_failures - 1)),
            )
            self._weather_next_retry_at = now + timedelta(seconds=backoff_s)
            self._weather_last_error = str(err) or type(err).__name__
            self._weather_last_error_at = now
            _LOGGER.warning(
                "Weather forecast fetch failed (attempt %d, retry in %.0fs): %s",
                self._weather_failures,
                backoff_s,
                self._weather_last_error,
            )
            return
        self._weather_cache = fc[:5]
        self._weather_cache_at = now
        self._weather_failures = 0
        self._weather_next_retry_at = None
        self._weather_last_error = None
        self._weather_last_error_at = None

    async def _async_update_data(self) -> DispatchPlan:
        await self._async_refresh_weather_cache()
        try:
            await self._async_refresh_comfort_schedule()
        except Exception:
            _LOGGER.exception("Comfort schedule refresh failed; using last known blocks")
        try:
            await self._async_refresh_energy_pv_forecast()
        except Exception:
            _LOGGER.exception("Energy-platform PV forecast refresh failed; planner unaffected")
        self._active_conflicts = self.detect_all_conflicts(max_age_s=_CONFLICT_SCAN_SECONDS)
        snapshot = self._build_snapshot()
        self._adopt_late_effects(snapshot)
        pilot_block = self._pilot_block()
        self._check_ev_target(snapshot)
        if self.config.ev_boost_until and snapshot.now >= self.config.ev_boost_until:
            if self.config.mode == OperatingMode.FORCE_EV and self._mode_before_boost:
                self.config.mode = self._mode_before_boost
            self.config.ev_boost_until = None
            self._mode_before_boost = None
            self._record_blackbox("override", "Carga inmediata del VE finalizada", target="ev")
        if self.config.vacation_until and snapshot.now >= self.config.vacation_until:
            self._end_vacation()
            self._record_blackbox("override", "Vacaciones finalizadas: ajustes previos repuestos")
        self._check_w_return_and_external(snapshot)
        previous_state = self.runtime_state
        snapshot = self._with_heater_directive(snapshot)
        snapshot, floor_event = self._with_battery_floor(snapshot)
        dispatch = self.config
        if self._session_target is not None:
            dispatch = replace(self.config, ev_target_soc=self._session_target)
        dispatch = self._night_dispatch(snapshot, dispatch, pilot_block)
        if pilot_block:
            modes = {**(dispatch.load_modes or {}), "ev": "observing"}
            dispatch = replace(dispatch, load_modes=modes)
        plan, next_state = evaluate(snapshot, dispatch, previous_state)
        if pilot_block:
            plan = self._guard_pilot_plan(plan, snapshot, pilot_block)
            if self._pilot_fault is None and any(
                a.target == "ev_pause" and a.action == "turn_on" for a in plan.actions
            ):
                # Ours to lift once the diagnosis is back. A real fault stays for a person.
                next_state.ev_pause_owned = True
                next_state.ev_pause_confirmed = False
                next_state.ev_pause_requested_at = snapshot.now
                next_state.ev_pause_resume_requested_at = None
                next_state.ev_pause_resume_since = None
                next_state.ev_stopped_at = snapshot.now
                next_state.last_ev_command_at = snapshot.now
        plan = await self._async_step_sungrow_protection(snapshot, plan)
        # Publish observations immediately, but commit switch-related transitions only
        # when the corresponding HA service actually returns successfully.
        pending_changes: dict[str, dict[str, Any]] = {}
        ev_pause_keys = (
            "ev_pause_owned",
            "ev_pause_confirmed",
            "ev_pause_requested_at",
            "ev_pause_resume_requested_at",
            "ev_pause_resume_since",
            "ev_stopped_at",
            "last_ev_command_at",
            "ev_pause_timestamps",
        )
        ev_mode_keys = ("ev_mode_requested", "ev_mode_requested_at")
        for act in plan.actions:
            if act.target == "ev_pause":
                pending_changes["ev_pause"] = {
                    key: getattr(next_state, key) for key in ev_pause_keys
                }
                for key in ev_pause_keys:
                    setattr(next_state, key, getattr(previous_state, key))
                continue
            if act.target == "ev_mode":
                pending_changes["ev_mode"] = {key: getattr(next_state, key) for key in ev_mode_keys}
                for key in ev_mode_keys:
                    setattr(next_state, key, getattr(previous_state, key))
                continue
            if act.target not in ("heater", "pool"):
                continue
            keys = [
                f"{act.target}_solar_owned",
                f"{act.target}_override_owned",
                f"{act.target}_last_changed_at",
            ]
            if act.target == "heater":
                # A failed or vetoed turn_off must not leave the heater on and unowned.
                keys.extend(("heater_comfort_owned", "heater_comfort_since"))
            if (
                act.target == "pool"
                and next_state.pool_cooldown_until != previous_state.pool_cooldown_until
            ):
                keys.append("pool_cooldown_until")
            if act.action == "turn_off":
                # The engine clears the shed hold timer when it emits the shed; a failed
                # shed must retry on the next tick, not wait a whole new hold period.
                keys.append("heater_shed_since" if act.target == "heater" else "aux_shed_since")
                if next_state.handoff_waiting_for_off == act.target:
                    keys.extend(("handoff_waiting_for_off", "handoff_off_confirmed_at"))
            pending_changes[act.target] = {key: getattr(next_state, key) for key in keys}
            for key in keys:
                setattr(next_state, key, getattr(previous_state, key))
        self.runtime_state = next_state

        def commit_action(act: LoadAction) -> None:
            self._late_effects.pop(act.target, None)  # A good retry supersedes the failure.
            for key, value in pending_changes.get(act.target, {}).items():
                setattr(next_state, key, value)
            if act.target == "heater" and act.reason == "heater_manual_peak":
                self._drop_override("heater")  # or the next tick would switch it on again

        def remember_failed(act: LoadAction) -> None:
            if act.target in ("ev_pause", "heater", "pool"):
                self._late_effects[act.target] = (
                    act.action == "turn_on",
                    dict(pending_changes.get(act.target, {})),
                    snapshot.now,
                )
            if act.target == "heater":
                self._late_peak_order = (
                    self.config.heater_override_until
                    if act.reason == "heater_manual_peak"
                    else None
                )

        # D1: If Manual total expired, persist transition back to OBSERVING & notify
        if next_state.manual_total_expired:
            self.config.mode = OperatingMode.OBSERVING
            self.config.manual_total_until = None
            self.purge_pending_actions()
            self._record_blackbox(
                "mode_change",
                "Manual total expirado: retorno automático a Modo Sombra (observing)",
            )
            with contextlib.suppress(Exception):
                await self.hass.services.async_call(
                    "persistent_notification",
                    "create",
                    {
                        "title": "Solar Orchestrator: Manual total finalizado",
                        "message": (
                            "El temporizador de Manual total ha caducado y el sistema ha vuelto "
                            "por seguridad a Modo Sombra (solo observación)."
                        ),
                        "notification_id": f"{DOMAIN}_manual_expired",
                    },
                    blocking=False,
                )

        if self.config.mode == OperatingMode.OBSERVING and plan.simulated_actions:
            for sim in plan.simulated_actions:
                self._record_blackbox(
                    "simulated",
                    f"[Sombra] Propondría {sim.target}.{sim.action}({sim.value}) · {sim.reason}",
                    target=sim.target,
                    executed=False,
                )

        issue_id = f"degraded_telemetry_{self.entry.entry_id}"
        if plan.degraded:
            if self._degraded_since is None:
                self._degraded_since = snapshot.now
            elif (snapshot.now - self._degraded_since) >= timedelta(minutes=2):
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="degraded_telemetry",
                )
        else:
            if self._degraded_since is not None:
                self._degraded_since = None
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)

        try:
            self._update_hourly_plan(snapshot)
        except Exception:
            # The planner is advisory: a bug there must never disturb the control loop.
            _LOGGER.exception("Hourly planner failed; control loop unaffected")

        try:
            self._update_acs_observer(snapshot)
        except Exception:
            # Shadow observer: its failures never touch orders, relays or the plan.
            _LOGGER.exception("ACS observer failed; control loop unaffected")

        self._update_acs_arbitration(snapshot, plan)

        ev_pause_alert_ids = frozenset(
            a.alert_id
            for a in plan.alerts
            if a.alert_id
            in (
                "ev_pause_not_stopped",
                "ev_resume_failed",
                "ev_pause_actuator_missing",
                "ev_max_current_unconfirmed",
                "ev_pause_rate_limit",
                "ev_max_overdraw",
            )
        )
        for alert in plan.alerts:
            if (
                alert.alert_id in ev_pause_alert_ids
                and alert.alert_id not in self._last_ev_pause_alert_ids
            ):
                self._record_blackbox("alert", f"{alert.title}: {alert.detail}", target="ev")
        self._last_ev_pause_alert_ids = ev_pause_alert_ids

        actions = plan.actions
        if (
            next_state.ev_max_restore_a is not None
            and next_state.ev_max_restore_a != previous_state.ev_max_restore_a
        ):
            # Never take ownership without a durable copy of the user's limit.
            try:
                await self.async_save_state()
            except Exception:
                _LOGGER.exception("EV limit not saved; deferring maximum current control")
                forget_ev_max(next_state)
                actions = tuple(act for act in actions if act.target != "ev_max_amps")
                self._record_blackbox(
                    "action_error", "No se pudo guardar el máximo original del VE.", target="ev"
                )

        self._failed_targets.clear()
        if actions:
            await self._async_execute_actions(actions, commit_action, remember_failed)
        if floor_event is not None:
            self._queue_battery_floor_alert(floor_event, snapshot, actions)
        self._check_floor_loads_stopped(snapshot)
        await self._async_send_battery_floor_alert()

        if (
            self.config.mode in (OperatingMode.OBSERVING, OperatingMode.MANUAL_TOTAL)
            or (self.config.load_modes or {}).get("ev", "observing") != "active"
        ):
            await self._async_give_back_ev_max(snapshot)

        self._checkpoint_pending = True
        if self._urgent_save or time.monotonic() >= self._next_checkpoint:
            try:
                await self.async_save_state()
            except Exception:
                # Actions already ran; failing the refresh would hide the plan and mark
                # every entity unavailable. Flags stay set, so the next tick retries.
                _LOGGER.exception("Failed to persist orchestrator state; will retry")
        return plan

    def _with_battery_floor(self, snapshot: EnergySnapshot) -> tuple[EnergySnapshot, str | None]:
        """Flag a discharge below the real battery floor, whatever the mode or the order."""
        snap = self._last_sungrow_snapshot
        if snap is None:
            return snapshot, None
        event = evaluate_battery_floor(
            enabled=self.config.sungrow_protection_enabled,
            snap=snap,
            state=self._sungrow_state,
            battery_power_w=(
                snapshot.battery_power_w
                if is_battery_power_reliable(snapshot, self.config)
                else None
            ),
            now=snapshot.now,
        )
        if event is not None:
            self._urgent_save = True
        return replace(snapshot, battery_floor_breach=self._sungrow_state.floor_active), event

    def _queue_battery_floor_alert(
        self, event: str, snapshot: EnergySnapshot, actions: tuple[LoadAction, ...]
    ) -> None:
        """Explain who is discharging the battery, how it got past the block and the response."""
        snap = self._last_sungrow_snapshot
        if snap is None:
            return
        state = self._sungrow_state
        real = estimate_real_soc(snap)
        # At usable 0 the estimate stays at the configured minimum however low the battery is.
        at_zero = snap.usable_soc.valid and snap.usable_soc.value == 0
        charge = [
            "real sin dato Modbus"
            if real is None
            else f"real {real:.0f}% o menos (calculado)"
            if at_zero
            else f"real {real:.0f}% (Modbus)"
        ]
        if snap.usable_soc.valid and snap.usable_soc.value is not None:
            charge.append(f"útil {snap.usable_soc.value:.0f}%")
        cloud = snap.physical_soc
        if cloud.valid and cloud.value is not None and cloud.last_reported is not None:
            age_min = (snapshot.now - cloud.last_reported).total_seconds() / 60
            charge.append(f"nube {cloud.value:.0f}% hace {age_min:.0f} min")
        lines = [f"Batería: {', '.join(charge)}."]
        if event == "recovered":
            lines.append("La batería se ha recuperado. Las cargas vuelven a su control normal.")
            self._append_floor_alert("\n".join(["✅ Reserva de batería recuperada", *lines]))
            self._record_blackbox("battery_floor", " ".join(lines), target="battery")
            return

        car_w = max(0.0, snapshot.ev_power_w or 0.0)
        heater_w = max(0.0, snapshot.heater_power_w or 0.0) if snapshot.heater_on else 0.0
        if snapshot.heater_on and snapshot.heater_power_w is None:
            heater_w = self.config.heater_nominal_w
        pool_w = max(0.0, snapshot.pool_power_w or 0.0) if snapshot.pool_on else 0.0
        uses = [
            (name, watts)
            for name, watts in (("coche", car_w), ("termo", heater_w), ("piscina", pool_w))
            if watts > 50
        ]
        if snapshot.load_power_w is not None:
            rest_w = max(0.0, snapshot.load_power_w - car_w - heater_w - pool_w)
            uses.append(("resto de la casa", rest_w))
        uses.sort(key=lambda item: item[1], reverse=True)
        discharge = (
            f"{max(0.0, snapshot.battery_power_w):.0f} W"
            if is_battery_power_reliable(snapshot, self.config)
            and snapshot.battery_power_w is not None
            else "sin dato fiable"
        )
        lines.append(
            f"Descarga: {discharge}. Consumos: "
            + (", ".join(f"{name} {watts:.0f} W" for name, watts in uses) or "sin datos")
            + "."
        )
        lines.append(f"Modo del orquestador: {_MODE_NAMES[self.config.mode]}.")
        min_soc = snap.min_soc.value if snap.min_soc.valid else None
        if min_soc is None:
            cause = "no se puede leer el mínimo configurado en el inversor."
        elif min_soc < SUNGROW_MIN_SOC_TARGET_PCT:
            cause = (
                f"el mínimo del inversor está en {min_soc:.0f}% y debería ser "
                f"{SUNGROW_MIN_SOC_TARGET_PCT:.0f}%."
            )
            if state.last_external_change_summary:
                cause += f" Último cambio externo: {state.last_external_change_summary}"
        else:
            cause = (
                f"el mínimo del inversor es correcto ({min_soc:.0f}%), pero no lo ha respetado "
                "o es el consumo propio del inversor o de la batería."
            )
        lines.append(f"Cómo se ha saltado el bloqueo: {cause}")
        if event == "low":
            title = f"⚠️ Batería de casa por debajo del {BATTERY_FLOOR_REAL_PCT:.0f}% real"
            lines.append("No se está descargando ahora, así que no he parado nada.")
        else:
            title = "🚨 La batería de casa se descarga por debajo de su reserva"
            names = {"ev_pause": "coche", "heater": "termo", "pool": "piscina"}
            load_modes = self.config.load_modes or {}
            stopped = [
                names[act.target]
                for act in actions
                if act.reason == REASON_BATTERY_FLOOR
                and act.target in names
                and self.config.mode != OperatingMode.OBSERVING
                and load_modes.get("ev" if act.target == "ev_pause" else act.target) == "active"
            ]
            failed = [names[t] for t in names if t in self._failed_targets and names[t] in stopped]
            stopped = [name for name in stopped if name not in failed]
            if (
                (car_w > 50 or self._ev_unverified(snapshot))
                and "coche" not in (*stopped, *failed)
                and self.config.mode != OperatingMode.OBSERVING
                and load_modes.get("ev") == "active"
            ):
                # No order this tick: already asked for, or there is no switch to ask.
                can_pause = (
                    snapshot.ev_pause_switch_configured and snapshot.ev_pause_switch_available
                )
                (stopped if can_pause else failed).append("coche")
            if failed:
                lines.append(
                    f"❌ No he podido parar: {', '.join(failed)}. Sigo intentándolo; compruébalo."
                )
            if stopped or not failed:
                lines.append(
                    f"Orden de parada enviada a: {', '.join(stopped)}."
                    if stopped
                    else "No he parado nada: el orquestador está en modo observación."
                    if self.config.mode == OperatingMode.OBSERVING
                    else "No hay ninguna carga gestionada encendida que pueda parar."
                )
        self._append_floor_alert("\n".join([title, *lines]))
        self._record_blackbox("battery_floor", " ".join([title, *lines]), target="battery")

    @staticmethod
    def _ev_unverified(snapshot: EnergySnapshot) -> bool:
        """Return True if the car may be charging but the charger's data cannot tell."""
        return (
            snapshot.ev_sensor_invalid
            and not snapshot.ev_paused
            and (snapshot.ev_connected or not snapshot.ev_connection_known)
        )

    def _check_floor_loads_stopped(self, snapshot: EnergySnapshot) -> None:
        """Warn once per episode if a managed load still draws power two minutes later."""
        if not self._sungrow_state.floor_active or self.config.mode == OperatingMode.OBSERVING:
            self._floor_since, self._floor_checked = None, False
            return
        if self._floor_since is None:
            self._floor_since = snapshot.now
        if self._floor_checked or (snapshot.now - self._floor_since).total_seconds() < 120:
            return
        load_modes = self.config.load_modes or {}
        running = [
            name
            for load, name, on in (
                ("ev", "coche", snapshot.ev_power_w > 50 or self._ev_unverified(snapshot)),
                ("heater", "termo", snapshot.heater_on),
                ("pool", "piscina", snapshot.pool_on),
            )
            if on and load_modes.get(load) == "active"
        ]
        if not running:
            return
        self._floor_checked = True
        text = f"No consta que se hayan parado: {', '.join(running)}. Páralos a mano."
        self._append_floor_alert(f"🚨 La batería sigue bajo su reserva\n{text}")
        self._record_blackbox("battery_floor", text, target="battery")

    def _append_floor_alert(self, message: str) -> None:
        # Telegram rejects a whole message with one unpaired Markdown character.
        pending = self._sungrow_state.floor_pending_alerts
        pending.append(re.sub(r"[_*`\[\]]", " ", message))
        del pending[:-BATTERY_FLOOR_MAX_PENDING]
        self._floor_alert_retry_at = None

    async def _async_send_battery_floor_alert(self) -> None:
        """Deliver pending alerts in order; keep them and retry once a minute on failure."""
        pending = self._sungrow_state.floor_pending_alerts
        now = dt_util.utcnow()
        if not pending or (
            self._floor_alert_retry_at is not None and now < self._floor_alert_retry_at
        ):
            return
        message = pending[0]
        title, _, body = message.partition("\n")
        await self._async_notify_persistent(
            f"{DOMAIN}_battery_floor_{self.entry.entry_id}", title, body
        )
        entity_id = self.entry.options.get(CONF_ALERT_NOTIFY_ENTITY)
        if entity_id:
            try:
                async with asyncio.timeout(10):
                    await self.hass.services.async_call(
                        "notify",
                        "send_message",
                        {"entity_id": entity_id, "message": message},
                        blocking=True,
                    )
            except Exception as err:
                _LOGGER.warning("Battery floor alert not delivered, will retry: %s", err)
                self._floor_alert_retry_at = now + timedelta(seconds=60)
                return
        pending.pop(0)
        self._urgent_save = True

    def _get_modbus_hubs(self) -> Any:
        """Return HA Modbus hubs mapping via DATA_MODBUS_HUBS HassKey, tolerating non-dict mocks."""
        hass_data = getattr(self.hass, "data", None)
        if isinstance(hass_data, Mapping):
            if _MODBUS_HUBS_KEY in hass_data:
                return hass_data[_MODBUS_HUBS_KEY]
            if "modbus" in hass_data:
                return hass_data["modbus"]
            return None
        get_fn = getattr(hass_data, "get", None)
        if callable(get_fn):
            hubs = get_fn(_MODBUS_HUBS_KEY)
            if hubs is None:
                hubs = get_fn("modbus")
            return hubs
        return None

    async def _async_notify_external_min_soc(self, message: str) -> None:
        """Create/update a persistent notification once per external Min-SoC change."""
        notification_id = f"{DOMAIN}_sungrow_min_soc_external_{self.entry.entry_id}"
        title = "Solar Orchestrator: Cambio externo en Min SoC Sungrow"
        if getattr(self, "_sungrow_notif_payloads", None) is None:
            self._sungrow_notif_payloads = {}
        self._sungrow_notif_payloads[notification_id] = (title, message)
        with contextlib.suppress(Exception):
            await self.hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": title,
                    "message": message,
                    "notification_id": notification_id,
                },
                blocking=False,
            )

    async def _async_confirm_sungrow_before_write(
        self,
        prior_snap: SungrowSnapshot,
        now: datetime,
    ) -> tuple[bool, SungrowSnapshot, float | None, datetime | None, str | None]:
        """Re-read current HA Sungrow state before Modbus write; abort if Min SoC rose."""
        fresh_snap = read_sungrow_snapshot(
            entry_data=self.entry.data,
            states_get=self.hass.states.get,
            has_modbus_write_service=self.hass.services.has_service("modbus", "write_register"),
            now=now,
            fast_stale_seconds=self.config.stale_timeout_seconds,
            modbus_hubs=self._get_modbus_hubs(),
        )
        self._last_sungrow_snapshot = fresh_snap

        if not fresh_snap.verified_installation:
            self._sungrow_state.confirm_count = 0
            self._sungrow_state.last_confirm_reported_at = None
            self._sungrow_state.status = "unverified"
            return (
                False,
                fresh_snap,
                None,
                None,
                f"Instalación SH6.0RS/sungrow_sh6rs no verificada ({fresh_snap.verify_reason}).",
            )

        invalid = invalid_sungrow_sensors(fresh_snap)
        if invalid or fresh_snap.min_soc.value is None or fresh_snap.max_soc.value is None:
            self._sungrow_state.confirm_count = 0
            self._sungrow_state.last_confirm_reported_at = None
            self._sungrow_state.status = "sensor_invalid"
            msg = (
                "Sensores Modbus Sungrow no válidos o caducados: " + ", ".join(invalid)
                if invalid
                else "Sensores Modbus Sungrow no válidos antes de escribir."
            )
            return False, fresh_snap, None, None, msg

        fresh_min = fresh_snap.min_soc.value
        fresh_max = fresh_snap.max_soc.value
        if fresh_max < SUNGROW_MIN_SOC_TARGET_PCT or fresh_min > fresh_max:
            self._sungrow_state.confirm_count = 0
            self._sungrow_state.last_confirm_reported_at = None
            self._sungrow_state.status = "range_blocked"
            return (
                False,
                fresh_snap,
                None,
                None,
                f"Rango inconsistente en batería Sungrow (min={fresh_min:.1f}%, "
                f"max={fresh_max:.1f}%).",
            )

        ext_msg = detect_sungrow_external_change(self._sungrow_state, fresh_snap)
        if ext_msg:
            self._urgent_save = True
            self._record_blackbox("sungrow_external_change", ext_msg, target="sungrow")
            await self._async_notify_external_min_soc(ext_msg)

        prev_min = prior_snap.min_soc.value
        if fresh_min >= SUNGROW_MIN_SOC_TARGET_PCT:
            self._sungrow_state.confirm_count = 0
            self._sungrow_state.last_confirm_reported_at = None
            self._sungrow_state.status = "ok"
            return False, fresh_snap, None, None, None

        if prev_min is not None and fresh_min > prev_min:
            self._sungrow_state.confirm_count = 0
            self._sungrow_state.last_confirm_reported_at = None
            self._sungrow_state.status = "confirming"
            self._urgent_save = True
            self._record_blackbox(
                "sungrow_write_aborted",
                f"Escritura Modbus abortada: Min SoC subió en HA "
                f"({prev_min:.1f}% -> {fresh_min:.1f}%).",
                target="sungrow",
            )
            return False, fresh_snap, None, None, None

        return True, fresh_snap, fresh_min, fresh_snap.min_soc.last_reported, None

    async def _async_notify_persistent(
        self, notification_id: str, title: str, message: str
    ) -> None:
        """Create or update a persistent notification only when content changes."""
        if getattr(self, "_sungrow_notif_payloads", None) is None:
            self._sungrow_notif_payloads: dict[str, tuple[str, str]] = {}
        payload = (title, message)
        if self._sungrow_notif_payloads.get(notification_id) == payload:
            return
        self._sungrow_notif_payloads[notification_id] = payload
        with contextlib.suppress(Exception):
            await self.hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": title,
                    "message": message,
                    "notification_id": notification_id,
                },
                blocking=False,
            )

    async def _async_dismiss_persistent(self, notification_id: str) -> None:
        """Dismiss a persistent notification if we previously raised it."""
        if getattr(self, "_sungrow_notif_payloads", None) is None:
            self._sungrow_notif_payloads = {}
        if self._sungrow_notif_payloads.pop(notification_id, None) is None:
            return
        with contextlib.suppress(Exception):
            await self.hass.services.async_call(
                "persistent_notification",
                "dismiss",
                {"notification_id": notification_id},
                blocking=False,
            )

    def _build_sungrow_diagnostics(
        self, sungrow_snap: SungrowSnapshot | None, plan: DispatchPlan
    ) -> dict[str, Any]:
        """Build structured diagnostics payload for Sungrow SH6.0RS protection."""
        st = self._sungrow_state
        st.prune_window(dt_util.utcnow())

        def _sensor_dict(r: Any) -> dict[str, Any] | None:
            if r is None:
                return None
            return {
                "entity_id": r.entity_id,
                "value": r.value,
                "valid": r.valid,
                "reason": r.reason,
                "last_reported": r.last_reported.isoformat() if r.last_reported else None,
            }

        shed_insufficient = any(
            a.alert_id == "battery_grid_charge_shed_insufficient" for a in plan.alerts
        )
        return {
            "enabled": self.config.sungrow_protection_enabled,
            "verified_installation": (
                sungrow_snap.verified_installation if sungrow_snap else False
            ),
            "verify_reason": sungrow_snap.verify_reason if sungrow_snap else "not_sampled",
            "status": st.status,
            "hub": SUNGROW_MODBUS_HUB,
            "slave": SUNGROW_MODBUS_SLAVE,
            "register_address": SUNGROW_MIN_SOC_REGISTER_ADDRESS,
            "target_min_soc_pct": SUNGROW_MIN_SOC_TARGET_PCT,
            "min_soc": (
                sungrow_snap.min_soc.value
                if (sungrow_snap and sungrow_snap.min_soc.valid)
                else None
            ),
            "max_soc": (
                sungrow_snap.max_soc.value
                if (sungrow_snap and sungrow_snap.max_soc.valid)
                else None
            ),
            "usable_soc": (
                sungrow_snap.usable_soc.value
                if (sungrow_snap and sungrow_snap.usable_soc.valid)
                else None
            ),
            "physical_soc": (
                sungrow_snap.physical_soc.value
                if (sungrow_snap and sungrow_snap.physical_soc.valid)
                else None
            ),
            "physical_soc_note": "cloud_delayed_never_mixed_with_usable",
            "physical_soc_low": st.physical_low_active,
            "system_state": (
                int(sungrow_snap.system_state.value)
                if (
                    sungrow_snap
                    and sungrow_snap.system_state.valid
                    and sungrow_snap.system_state.value is not None
                )
                else None
            ),
            "emergency": plan.sungrow_emergency,
            "battery_grid_charging": plan.battery_grid_charging,
            "battery_grid_charge_w": plan.battery_grid_charge_w,
            "confirm_count": st.confirm_count,
            "attempts_in_window": len(st.write_timestamps),
            "max_attempts_in_window": SUNGROW_MAX_ATTEMPTS_IN_WINDOW,
            "consecutive_failures": st.consecutive_failures,
            "max_consecutive_failures": SUNGROW_MAX_CONSECUTIVE_FAILURES,
            "last_write_at": st.last_write_at.isoformat() if st.last_write_at else None,
            "last_verified_at": st.last_verified_at.isoformat() if st.last_verified_at else None,
            "last_error": st.last_error,
            "last_change_summary": st.last_change_summary,
            "last_known_min_soc": st.last_known_min_soc,
            "last_external_change_summary": st.last_external_change_summary,
            "shed_insufficient": shed_insufficient,
            "sensors": {
                "min_soc": _sensor_dict(sungrow_snap.min_soc if sungrow_snap else None),
                "max_soc": _sensor_dict(sungrow_snap.max_soc if sungrow_snap else None),
                "usable_soc": _sensor_dict(sungrow_snap.usable_soc if sungrow_snap else None),
                "physical_soc": _sensor_dict(sungrow_snap.physical_soc if sungrow_snap else None),
                "system_state": _sensor_dict(sungrow_snap.system_state if sungrow_snap else None),
            },
        }

    async def _async_step_sungrow_protection(
        self, snapshot: EnergySnapshot, plan: DispatchPlan
    ) -> DispatchPlan:
        """Evaluate opt-in Sungrow SH6.0RS protection, execute safe writes, and expose status."""
        sungrow_snap = self._last_sungrow_snapshot
        if sungrow_snap is None:
            sungrow_snap = read_sungrow_snapshot(
                entry_data=self.entry.data,
                states_get=self.hass.states.get,
                has_modbus_write_service=self.hass.services.has_service("modbus", "write_register"),
                now=snapshot.now,
                fast_stale_seconds=self.config.stale_timeout_seconds,
                modbus_hubs=self._get_modbus_hubs(),
            )
            self._last_sungrow_snapshot = sungrow_snap

        outcome = evaluate_sungrow_protection(
            enabled=self.config.sungrow_protection_enabled,
            snap=sungrow_snap,
            state=self._sungrow_state,
            now=snapshot.now,
            effective_mode=plan.effective_mode,
            in_boot_grace=(plan.safety_state == SafetyState.BOOT_GRACE),
            degraded=plan.degraded,
            safety_state=plan.safety_state,
        )
        failure_msg = outcome.failure_alert_message
        extra_alerts: list[AlertItem] = []

        if outcome.external_change_detail:
            self._urgent_save = True
            self._record_blackbox(
                "sungrow_external_change",
                outcome.external_change_detail,
                target="sungrow",
            )
            await self._async_notify_external_min_soc(outcome.external_change_detail)

        if (
            outcome.should_write
            and self.config.sungrow_protection_enabled
            and sungrow_snap.verified_installation
            and plan.effective_mode
            not in (OperatingMode.OBSERVING, OperatingMode.MANUAL_TOTAL, OperatingMode.PAUSED)
            and plan.safety_state == SafetyState.NORMAL
            and not plan.degraded
            and sungrow_snap.min_soc.valid
            and sungrow_snap.min_soc.value is not None
            and sungrow_snap.min_soc.value < SUNGROW_MIN_SOC_TARGET_PCT
        ):
            (
                can_write,
                sungrow_snap,
                pre_val,
                pre_reported_at,
                abort_failure_msg,
            ) = await self._async_confirm_sungrow_before_write(sungrow_snap, snapshot.now)
            if abort_failure_msg is not None:
                failure_msg = abort_failure_msg
            if can_write and pre_val is not None:
                self._sungrow_state.write_timestamps.append(snapshot.now)
                self._sungrow_state.last_write_at = snapshot.now
                self._sungrow_state.pending_verify_since = snapshot.now
                self._sungrow_state.pre_write_reported_at = pre_reported_at
                self._sungrow_state.pre_write_min_soc = pre_val
                self._sungrow_state.confirm_count = 0
                self._sungrow_state.last_confirm_reported_at = None
                self._urgent_save = True
                try:
                    await self.hass.services.async_call(
                        "modbus",
                        "write_register",
                        {
                            "hub": SUNGROW_MODBUS_HUB,
                            "slave": SUNGROW_MODBUS_SLAVE,
                            "address": SUNGROW_MIN_SOC_REGISTER_ADDRESS,
                            "value": SUNGROW_MIN_SOC_TARGET_RAW,
                        },
                        blocking=True,
                    )
                except Exception as err:
                    self._sungrow_state.pending_verify_since = None
                    self._sungrow_state.pre_write_reported_at = None
                    self._sungrow_state.pre_write_min_soc = None
                    self._sungrow_state.consecutive_failures += 1
                    err_msg = (
                        "Fallo al escribir registro Modbus "
                        f"{SUNGROW_MIN_SOC_REGISTER_ADDRESS}: {err}"
                    )
                    self._sungrow_state.last_error = err_msg
                    self._sungrow_state.status = (
                        "locked_out"
                        if self._sungrow_state.consecutive_failures
                        >= SUNGROW_MAX_CONSECUTIVE_FAILURES
                        else "write_failed"
                    )
                    self._record_blackbox("sungrow_error", err_msg, target="sungrow")
                    failure_msg = err_msg
                else:
                    self._sungrow_state.status = "verifying"
                    change_msg = (
                        f"Min SoC {pre_val:.1f}% < {SUNGROW_MIN_SOC_TARGET_PCT:g}%: registro "
                        f"{SUNGROW_MIN_SOC_REGISTER_ADDRESS}={SUNGROW_MIN_SOC_TARGET_RAW}, "
                        "pendiente verificación."
                    )
                    self._sungrow_state.last_change_summary = change_msg
                    self._record_blackbox(
                        "sungrow_write", change_msg, target="sungrow", executed=True
                    )
                    await self._async_notify_persistent(
                        f"{DOMAIN}_sungrow_min_soc_change_{self.entry.entry_id}",
                        "Solar Orchestrator: Protección Sungrow Min SoC",
                        change_msg,
                    )

        if outcome.event_type == "verified_change" and outcome.event_detail:
            self._urgent_save = True
            self._record_blackbox(
                "sungrow_verified", outcome.event_detail, target="sungrow", executed=True
            )
            await self._async_notify_persistent(
                f"{DOMAIN}_sungrow_min_soc_change_{self.entry.entry_id}",
                "Solar Orchestrator: Min SoC Sungrow verificado",
                outcome.event_detail,
            )
        elif outcome.event_type in ("verify_failed", "verify_timeout") and outcome.event_detail:
            self._urgent_save = True
            self._record_blackbox("sungrow_error", outcome.event_detail, target="sungrow")

        failure_nid = f"{DOMAIN}_sungrow_failure_{self.entry.entry_id}"
        if self.config.sungrow_protection_enabled and failure_msg:
            sev = (
                "critical"
                if self._sungrow_state.status
                in ("locked_out", "retry_limit_reached", "write_failed", "range_blocked")
                else "warning"
            )
            extra_alerts.append(
                AlertItem(
                    alert_id="sungrow_protection_failure",
                    severity=sev,
                    title="Protección Sungrow: incidencia",
                    detail=failure_msg,
                    target="sungrow",
                )
            )
            await self._async_notify_persistent(
                failure_nid,
                "Solar Orchestrator: Fallo protección Sungrow",
                failure_msg,
            )
        elif self._sungrow_state.last_error is None or not self.config.sungrow_protection_enabled:
            await self._async_dismiss_persistent(failure_nid)

        phys_nid = f"{DOMAIN}_sungrow_physical_low_{self.entry.entry_id}"
        if self.config.sungrow_protection_enabled and self._sungrow_state.physical_low_active:
            phys_val = sungrow_snap.physical_soc.value
            phys_txt = f"{phys_val:.1f}%" if phys_val is not None else "bajo"
            phys_msg = (
                f"SoC físico en nube ({sungrow_snap.physical_soc.entity_id}) = {phys_txt}. "
                "Lectura física con retraso, mantenida separada del SoC útil."
            )
            extra_alerts.append(
                AlertItem(
                    alert_id="sungrow_physical_soc_low",
                    severity=(
                        "critical" if (phys_val is not None and phys_val <= 13.0) else "warning"
                    ),
                    title="Batería física baja (nube)",
                    detail=phys_msg,
                    target="sungrow",
                )
            )
            await self._async_notify_persistent(
                phys_nid,
                "Solar Orchestrator: Batería física baja",
                phys_msg,
            )
        else:
            await self._async_dismiss_persistent(phys_nid)

        shed_insuff = next(
            (a for a in plan.alerts if a.alert_id == "battery_grid_charge_shed_insufficient"),
            None,
        )
        shed_nid = f"{DOMAIN}_shed_insufficient_{self.entry.entry_id}"
        if shed_insuff is not None:
            await self._async_notify_persistent(shed_nid, shed_insuff.title, shed_insuff.detail)
        else:
            await self._async_dismiss_persistent(shed_nid)

        diag = self._build_sungrow_diagnostics(sungrow_snap, plan)
        self._sungrow_diagnostics = diag
        alerts = (*plan.alerts, *extra_alerts)
        force_ev_target = self._session_target or self.config.ev_target_soc
        force_ev_target_reached = (
            snapshot.ev_soc is not None and snapshot.ev_soc >= force_ev_target
        ) or bool(self.config.ev_target_hold)
        force_ev_delivering = snapshot.ev_power_w > 50 or (
            snapshot.ev_charging and (snapshot.ev_current_a or 0) > 0.5
        )
        force_ev_not_charging = (
            self.config.mode == OperatingMode.FORCE_EV
            and not force_ev_target_reached
            and not force_ev_delivering
            and (not snapshot.ev_paused or self.runtime_state.ev_pause_owned)
        )
        force_ev_notification_id = f"{DOMAIN}_force_ev_not_charging_{self.entry.entry_id}"
        if force_ev_not_charging:
            if self.runtime_state.ev_force_not_charging_since is None:
                self.runtime_state.ev_force_not_charging_since = snapshot.now
                self._urgent_save = True
            force_ev_wait_s = (
                snapshot.now - self.runtime_state.ev_force_not_charging_since
            ).total_seconds()
            if force_ev_wait_s >= 120:
                wait_detail = (
                    plan.why_by_device.get("ev") or plan.ev_wait_reason or "sin diagnóstico"
                )
                if not snapshot.ev_connected:
                    wait_detail = "El coche no aparece conectado."
                elif snapshot.ev_paused:
                    wait_detail = "La sesión figura pausada."
                force_ev_detail = (
                    f"El modo de carga forzada lleva {round(force_ev_wait_s / 60)} min sin "
                    f"consumo confirmado del coche. Diagnóstico: {wait_detail} "
                    f"Margen ICP: {plan.icp_headroom_w:.0f} W."
                    if plan.icp_headroom_w is not None
                    else (
                        f"El modo de carga forzada lleva {round(force_ev_wait_s / 60)} min "
                        f"sin consumo confirmado del coche. Diagnóstico: {wait_detail}"
                    )
                )
                force_ev_alert = AlertItem(
                    alert_id="force_ev_not_charging",
                    severity="warning",
                    title="Carga forzada del coche interrumpida",
                    detail=force_ev_detail,
                    target="ev",
                )
                alerts = (*alerts, force_ev_alert)
                await self._async_notify_persistent(
                    force_ev_notification_id,
                    force_ev_alert.title,
                    # No live figures here: a changing text would be re-sent every tick.
                    "El modo de carga forzada sigue activo, pero el coche lleva más de "
                    "2 min sin consumo confirmado. El panel muestra el diagnóstico.",
                )
        else:
            if self.runtime_state.ev_force_not_charging_since is not None:
                self.runtime_state.ev_force_not_charging_since = None
                self._urgent_save = True
            await self._async_dismiss_persistent(force_ev_notification_id)
        summary = plan.decision_summary
        if self.config.sungrow_protection_enabled:
            summary = f"{summary} | Sungrow {self._sungrow_state.status}"
        return replace(
            plan,
            alerts=alerts,
            decision_summary=summary,
            sungrow_protection_enabled=self.config.sungrow_protection_enabled,
            sungrow_protection_status=self._sungrow_state.status,
            sungrow_diagnostics=diag,
        )

    async def async_set_sungrow_protection(self, enabled: bool) -> None:
        """Enable or disable opt-in Sungrow SH6.0RS protection persistently (admin)."""
        self.config.sungrow_protection_enabled = bool(enabled)
        if enabled:
            self._sungrow_state.consecutive_failures = 0
            self._sungrow_state.last_error = None
            self._sungrow_state.pending_verify_since = None
            self._sungrow_state.pre_write_reported_at = None
            self._sungrow_state.pre_write_min_soc = None
            self._sungrow_state.confirm_count = 0
            self._sungrow_state.last_confirm_reported_at = None
            self._record_blackbox(
                "sungrow_protection",
                "Protección Sungrow SH6.0RS activada (opt-in)",
                target="sungrow",
            )
        else:
            self._sungrow_state.confirm_count = 0
            self._sungrow_state.last_confirm_reported_at = None
            self._sungrow_state.pending_verify_since = None
            self._sungrow_state.pre_write_reported_at = None
            self._sungrow_state.pre_write_min_soc = None
            self._sungrow_state.physical_low_active = False
            self._sungrow_state.last_known_min_soc = None
            self._sungrow_state.last_external_change_summary = None
            self._sungrow_state.status = "disabled"
            await self._async_dismiss_persistent(f"{DOMAIN}_sungrow_failure_{self.entry.entry_id}")
            await self._async_dismiss_persistent(
                f"{DOMAIN}_sungrow_physical_low_{self.entry.entry_id}"
            )
            await self._async_dismiss_persistent(
                f"{DOMAIN}_sungrow_min_soc_external_{self.entry.entry_id}"
            )
            self._record_blackbox(
                "sungrow_protection",
                "Protección Sungrow SH6.0RS desactivada",
                target="sungrow",
            )
        await self.async_save_state()
        await self.async_request_refresh()

    async def async_set_mode(
        self, mode: OperatingMode, duration_minutes: int | None = None
    ) -> None:
        """Switch operating mode cleanly, purging queues on Sombra/Manual total."""
        now = dt_util.utcnow()
        self.config.ev_boost_until = None
        self._mode_before_boost = None
        self._clear_ev_target()
        self._night.cancel()
        self._clear_downgrade("system")
        self.config.mode = mode
        if mode == OperatingMode.MANUAL_TOTAL:
            mins = duration_minutes or DEFAULT_MANUAL_TOTAL_MINUTES
            self.config.manual_total_until = now + timedelta(minutes=max(1, min(1440, mins)))
            self.runtime_state.ev_mode_requested = None
            self.runtime_state.ev_mode_requested_at = None
            self.runtime_state.ev_deficit_since = None
            self.purge_pending_actions()
            self._record_blackbox("mode_change", f"Manual total activado ({mins} min)")
        elif mode == OperatingMode.OBSERVING:
            self.config.manual_total_until = None
            self.runtime_state.ev_mode_requested = None
            self.runtime_state.ev_mode_requested_at = None
            self.runtime_state.ev_deficit_since = None
            self.purge_pending_actions()
            self._record_blackbox("mode_change", "Modo Sombra activado (cola purgada)")
        else:
            self.config.manual_total_until = None
            self.purge_pending_actions()
            self._record_blackbox("mode_change", f"Modo cambiado a {mode.value}")
        await self.async_save_state()
        await self.async_request_refresh()

    async def async_apply_profile(
        self,
        profile: ProfileName,
        *,
        vacation_until: str | None = None,
        preview_only: bool = False,
    ) -> dict[str, str]:
        """Preview or apply a 1-touch profile (M10)."""
        preview = evaluate_profile_preview(profile, self.config)
        if preview_only:
            return preview

        vacation_end = _parse_dt(vacation_until)
        if profile == ProfileName.VACATION and (
            vacation_end is None or vacation_end <= dt_util.utcnow()
        ):
            raise ServiceValidationError("El perfil Vacaciones exige una fecha de fin.")

        if profile == ProfileName.VACATION:
            if self._pre_vacation is None and self.config.profile != ProfileName.VACATION:
                self._pre_vacation = {
                    "profile": self.config.profile.value,
                    "heater_enabled": self.config.heater_enabled,
                    "pool_enabled": self.config.pool_enabled,
                }
        else:
            self._end_vacation()
        self.config.profile = profile
        if profile == ProfileName.SAVING:
            self.config.house_soc_floor = 30.0
            self.config.ev_night_charge_enabled = False
        elif profile == ProfileName.COMFORT:
            self.config.house_soc_floor = 20.0
        elif profile == ProfileName.FAST_CHARGE:
            self._clear_ev_target()
            self.config.ev_boost_until = None
            self._mode_before_boost = None
            self.purge_pending_actions()
            self.config.mode = OperatingMode.FORCE_EV
        elif profile == ProfileName.VACATION:
            self.config.heater_enabled = False
            self.config.pool_enabled = True
            self.config.vacation_until = vacation_end

        self._record_blackbox("profile", f"Perfil aplicado: {profile.value}")
        await self.async_save_state()
        await self.async_request_refresh()
        return preview

    async def async_set_priorities(
        self,
        priority_order: list[str],
        protected_loads: list[str] | None = None,
        blocked_loads: list[str] | None = None,
    ) -> None:
        """Update load priority matrix with Casa locked #1 (M11)."""
        if not priority_order or priority_order[0] != "house":
            raise ServiceValidationError("La carga 'house' (Casa) debe permanecer fija en #1.")
        if len(priority_order) != 4 or set(priority_order[1:]) != set(_LOADS):
            raise ServiceValidationError("Las prioridades deben incluir cada carga una sola vez.")
        for group in (protected_loads or [], blocked_loads or []):
            if not set(group) <= set(_LOADS) or len(group) != len(set(group)):
                raise ServiceValidationError("Lista de cargas inválida.")
        self.config.priority_order = tuple(priority_order)
        if protected_loads is not None:
            self.config.protected_loads = tuple(protected_loads)
        if blocked_loads is not None:
            self.config.blocked_loads = tuple(blocked_loads)
        self._record_blackbox("config", f"Prioridades actualizadas: {priority_order}")
        await self.async_save_state()
        await self.async_request_refresh()

    async def async_set_ev_commitment(
        self,
        target_soc: float,
        target_time_hhmm: str,
        allow_grid_topup: bool,
        grid_deadline_hhmm: str,
    ) -> None:
        """Update EV departure commitment atomically (M04)."""
        self._apply_settings(
            {
                "ev_target_soc": target_soc,
                "ev_target_time_hhmm": target_time_hhmm,
                "ev_night_charge_enabled": allow_grid_topup,
                "ev_grid_deadline_hhmm": grid_deadline_hhmm,
            }
        )
        self._record_blackbox(
            "ev_commitment",
            (
                f"Meta VE: {self.config.ev_target_soc:.0f}% a las {target_time_hhmm} "
                f"(red={allow_grid_topup})"
            ),
            target="ev",
        )
        await self.async_save_state()
        await self.async_request_refresh()

    async def async_override_load(
        self,
        load_id: str,
        action: str,
        duration_minutes: int = 60,
        *,
        target_soc: int | None = None,
    ) -> None:
        """Apply expiring 1-touch override or EV boost (M04/M06)."""
        allowed_actions = ("auto", "charge_now") if load_id == "ev" else ("auto", "on", "off")
        if load_id not in _LOADS or action not in allowed_actions:
            raise ServiceValidationError("Acción no válida para la carga indicada.")
        now = dt_util.utcnow()
        until = now + timedelta(minutes=max(5, min(1440, duration_minutes)))
        if load_id == "ev" and action == "charge_now" and (detail := self._pilot_block()):
            raise ServiceValidationError(detail)
        if target_soc is not None:
            snap = self._build_snapshot()
            if self.config.mode == OperatingMode.FORCE_EV:
                deadline = self.config.ev_boost_until
                if (
                    deadline is None
                    or deadline <= now
                    or self._mode_before_boost
                    not in (OperatingMode.AUTO_SOLAR, OperatingMode.AUTO_EV_MODULATED)
                ):
                    raise ServiceValidationError("Sin sesión temporal automática vigente.")
                until = min(deadline, until)
            elif self.config.mode not in (
                OperatingMode.AUTO_SOLAR,
                OperatingMode.AUTO_EV_MODULATED,
            ):
                raise ServiceValidationError("Comprueba el modo automático.")
            if (
                load_id != "ev"
                or action != "charge_now"
                or not 20 <= target_soc <= 100
                or not snap.ev_connected
                or not self._vehicle_soc_ready(now)
                or snap.ev_soc is None
                or snap.ev_soc >= target_soc
                or not snap.ev_pause_switch_configured
                or not snap.ev_pause_switch_available
                or (snap.ev_paused and not self.runtime_state.ev_pause_owned)
                or (self.config.load_modes or {}).get("ev") != "active"
                or "ev" in self.config.blocked_loads
                or self.runtime_state.ev_quarantined
            ):
                raise ServiceValidationError(
                    "Comprueba modo automático, conexión, pausa y nivel BYD."
                )
        if load_id == "ev":
            self._night.cancel()
            self._clear_ev_target()
        if load_id == "ev" and action == "charge_now":
            self._session_target = target_soc
            self.config.ev_boost_until = until
            if self.config.mode not in (OperatingMode.OBSERVING, OperatingMode.MANUAL_TOTAL):
                if self._mode_before_boost is None:
                    self._mode_before_boost = self.config.mode
                self.config.mode = OperatingMode.FORCE_EV
            self._record_blackbox(
                "override",
                f"Cargar VE hasta {target_soc} % · {until.isoformat()}"
                if target_soc is not None
                else f"Cargar ahora VE ({duration_minutes} min)",
                target="ev",
            )
        elif load_id == "ev" and action == "auto":
            self.config.ev_boost_until = None
            if self.config.mode == OperatingMode.FORCE_EV:
                self.config.mode = self._mode_before_boost or OperatingMode.AUTO_EV_MODULATED
            self._mode_before_boost = None
            self._record_blackbox("override", "VE devuelto a automático", target="ev")
        if load_id in ("heater", "pool"):
            # The order is explicit: it ends the pause left by an earlier manual change, and
            # a later change at the switch must be recognised as such.
            setattr(self.runtime_state, f"{load_id}_external_override_until", None)
            entity = CONF_HEATER_SWITCH_ENTITY if load_id == "heater" else CONF_POOL_SWITCH_ENTITY
            if action != "auto" and self._read_str(self.entry.data.get(entity)) == action:
                setattr(self, f"_expected_{load_id}_on", action == "on")
        if load_id == "heater":
            self.config.heater_override = None if action == "auto" else action
            self.config.heater_override_until = None if action == "auto" else until
            self._record_blackbox("override", f"Termo override={action}", target="heater")
        elif load_id == "pool":
            self.config.pool_override = None if action == "auto" else action
            self.config.pool_override_until = None if action == "auto" else until
            self._record_blackbox("override", f"Depuradora override={action}", target="pool")
        await self.async_save_state()
        await self.async_request_refresh()

    def _apply_settings(self, settings: dict[str, Any]) -> None:
        """Validate the whole patch before changing live control parameters."""
        updates: dict[str, Any] = {}
        for key, value in settings.items():
            if key in _NUMBER_SETTINGS:
                low, high = _NUMBER_SETTINGS[key]
                number = _finite_float(value)
                if number is None or not low <= number <= high:
                    raise ServiceValidationError(f"Valor numérico fuera de rango para {key}.")
                if key in ("ev_max_amps", "pool_daily_max_minutes"):
                    if not number.is_integer():
                        raise ServiceValidationError(f"{key} debe ser un entero.")
                    updates[key] = int(number)
                else:
                    updates[key] = number
            elif (
                key in _BOOL_SETTINGS
                and isinstance(value, bool)
                or (
                    key in _CLOCK_SETTINGS
                    and isinstance(value, str)
                    and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value)
                )
                or (
                    key in _MONTH_DAY_SETTINGS
                    and isinstance(value, str)
                    and is_valid_month_day(value)
                )
                or (key == "tariff_mode" and value in ("manual_20td", "sensor", "conservative"))
                or (key == "battery_soc_scale" and value in BATTERY_SOC_SCALES)
            ):
                updates[key] = value.strip() if key in _MONTH_DAY_SETTINGS else value
            elif key == "heater_comfort_times" and isinstance(value, str):
                times = parse_comfort_times(value)
                if value.strip() and not times:
                    raise ServiceValidationError(
                        "Horas de agua caliente no válidas (formato HH:MM, separadas por comas)."
                    )
                updates[key] = format_comfort_times(times)
            elif key == "heater_comfort_schedule" and isinstance(value, str):
                entity_id = value.strip()
                if entity_id and not (
                    entity_id.startswith("schedule.") and valid_entity_id(entity_id)
                ):
                    raise ServiceValidationError(
                        "La programación debe ser un ayudante de HA tipo schedule.xxx."
                    )
                updates[key] = entity_id
            else:
                raise ServiceValidationError(f"Ajuste o valor no válido para {key}.")
        if updates.get("icp_margin_w", self.config.icp_margin_w) >= updates.get(
            "contracted_power_w", self.config.contracted_power_w
        ):
            raise ServiceValidationError(
                "El margen ICP debe ser inferior a la potencia contratada."
            )
        if updates.get("ev_max_amps", self.config.ev_max_amps) < self.config.ev_min_amps:
            raise ServiceValidationError("La corriente máxima debe alcanzar el mínimo del VE.")
        for key, value in updates.items():
            setattr(self.config, key, value)

    async def async_save_settings(self, data: dict[str, Any]) -> None:
        """Save tariff, contracted power, ICP margin, and advanced settings (M13/M14)."""
        self._apply_settings(data)
        if "contracted_power_w" in data:
            self._contracted_power_confirmed = True
            self._sync_contracted_power_issue()
        self._hourly_plan_at = None  # replan now with the new settings
        self._schedule_at = None
        self._record_blackbox("config", "Ajustes actualizados desde panel")
        await self.async_save_state()
        await self.async_request_refresh()

    async def async_restore_defaults(self, section: str = "all") -> None:
        """Restore recommended safe defaults (M14)."""
        if section in ("all", "safety"):
            # The contracted power is a fact of the installation, not a preference.
            self.config.icp_margin_w = DEFAULT_ICP_MARGIN_W
            self.config.icp_continuous_w = 0.0
            self.config.icp_burst_w = 6000.0
            self.config.icp_burst_minutes = 10.0
            self.config.house_soc_floor = DEFAULT_HOUSE_SOC_FLOOR
            self.config.ev_battery_soc_floor = DEFAULT_EV_BATTERY_SOC_FLOOR
            self.config.battery_soc_scale = DEFAULT_BATTERY_SOC_SCALE
        if section in ("all", "loads"):
            self.config.ev_max_amps = DEFAULT_EV_MAX_AMPS
            self.config.heater_target_temp_c = DEFAULT_HEATER_TARGET_TEMP
            self.config.pool_daily_max_minutes = DEFAULT_POOL_DAILY_MAX_MINUTES
        self._record_blackbox("config", f"Valores recomendados restaurados ({section})")
        await self.async_save_state()
        await self.async_request_refresh()

    async def async_clear_quarantine(self, load_id: str) -> None:
        """Clear quarantine flag on a load after user inspection."""
        if load_id == "heater":
            self.runtime_state.heater_quarantined = False
            self.runtime_state.heater_discrepancy_count = 0
            self._hourly_plan_at = None
        elif load_id == "pool":
            self.runtime_state.pool_quarantined = False
            self.runtime_state.pool_discrepancy_count = 0
        elif load_id == "ev":
            if self._pilot_block() and (
                self._pilot_code() != 0
                or self._read_str(self.entry.data.get(CONF_EV_CONNECTED_ENTITY)) != "off"
            ):
                raise ServiceValidationError("Revisa el Trydan y desconecta el coche.")
            self._pilot_fault = None
            self.runtime_state.ev_quarantined = False
        self._record_blackbox(
            "quarantine_cleared", f"Cuarentena limpiada para {load_id}", target=load_id
        )
        await self.async_save_state()
        await self.async_request_refresh()

    def _controlled_entities(self, load_id: str) -> tuple[str, ...]:
        """Entities the orchestrator writes for a load (what a competing automation would hit)."""
        data = {**self.entry.data, **self.entry.options}
        keys = {
            "heater": (CONF_HEATER_SWITCH_ENTITY,),
            "pool": (CONF_POOL_SWITCH_ENTITY,),
            "ev": (
                CONF_EV_MODE_ENTITY,
                CONF_EV_CURRENT_ENTITY,
                CONF_EV_MIN_CURRENT_ENTITY,
                CONF_EV_MAX_CURRENT_ENTITY,
                CONF_EV_PAUSE_SWITCH_ENTITY,
                CONF_EV_MODE_SERVICE,
            ),
        }.get(load_id, ())
        entities: list[str] = []
        for key in keys:
            val = (
                self._ev_pause_switch_entity()
                if key == CONF_EV_PAUSE_SWITCH_ENTITY
                else data.get(key)
            )
            if val:
                entities.append(str(val))
        return tuple(entities)

    def detect_conflicts(self, load_id: str) -> list[dict[str, str]]:
        """Detect enabled HA automations that ACT on the same load (V3-M10).

        An automation conflicts only if its actions target an entity the orchestrator
        controls for this load; automations that merely read it (notifications, audits,
        conditions) are ignored. Without raw config, any reference counts (conservative).
        Falls back to name patterns when automations or control entities are unknown.
        """
        targets = self._controlled_entities(load_id)
        # Reject forbidden auxiliary relays before allocating power. An invalid pool
        # mapping must never put the EV and scheduled hot water into shadow mode.
        if load_id in ("pool", "heater"):
            for entity_id in targets:
                if is_forbidden_entity(entity_id.lower()):
                    return [
                        {
                            "load": load_id,
                            "entity_id": entity_id,
                            "alias": "Relé protegido por la lista de exclusión",
                        }
                    ]
        component = None
        with contextlib.suppress(Exception):
            from homeassistant.components.automation import DATA_COMPONENT

            hass_data = self.hass.data
            component = hass_data.get(DATA_COMPONENT) if isinstance(hass_data, dict) else None
        conflicts: list[dict[str, str]] = []
        if targets and component is not None:
            for ent in list(getattr(component, "entities", ())):
                st = self.hass.states.get(ent.entity_id)
                if st is None or st.state != "on":
                    continue
                raw = getattr(ent, "raw_config", None)
                if isinstance(raw, dict):
                    called = set(_service_call_targets(raw.get("actions", raw.get("action"))))
                    hit = any(t.strip().lower() in called for t in targets)
                else:
                    refs = {
                        str(r).strip().lower()
                        for r in (getattr(ent, "referenced_entities", set()) or set())
                    }
                    hit = any(t.strip().lower() in refs for t in targets)
                if hit:
                    conflicts.append(
                        {
                            "load": load_id,
                            "entity_id": ent.entity_id,
                            "alias": str(st.attributes.get("friendly_name", ent.entity_id)),
                        }
                    )
            return conflicts
        patterns = {
            "heater": ("termo", "water_heater"),
            "ev": ("trydan", "wallbox", "carga_coche", "ev_charg"),
            "pool": ("depuradora", "piscina", "pool"),
        }
        keys = patterns.get(load_id, ())
        for st in self.hass.states.async_all("automation"):
            if st.state != "on":
                continue
            eid = st.entity_id.lower()
            if any(k in eid for k in keys):
                conflicts.append(
                    {
                        "load": load_id,
                        "entity_id": st.entity_id,
                        "alias": str(st.attributes.get("friendly_name", st.entity_id)),
                    }
                )
        return conflicts

    def _scan_conflicts(self, load_id: str, max_age_s: float) -> list[dict[str, str]]:
        cached = self._conflict_cache.get(load_id)
        forbidden = load_id in ("pool", "heater") and any(
            is_forbidden_entity(e.lower()) for e in self._controlled_entities(load_id)
        )
        if cached and not forbidden and 0.0 <= time.monotonic() - cached[0] < max_age_s:
            return cached[1]
        found = self.detect_conflicts(load_id)
        self._conflict_cache[load_id] = (time.monotonic(), found)
        return found

    def detect_all_conflicts(self, *, max_age_s: float = 0.0) -> list[dict[str, str]]:
        """Return conflicts across all granular loads and auto-degrade if active."""
        all_c: list[dict[str, str]] = []
        for lid in ("pool", "heater", "ev"):
            c = self._scan_conflicts(lid, max_age_s)
            all_c.extend(c)
            if c and (self.config.load_modes or {}).get(lid) == "active":
                if self.config.load_modes is None:
                    self.config.load_modes = {}
                self.config.load_modes[lid] = "observing"
                self._urgent_save = True
                self._notify_downgrade(lid, c[0]["entity_id"])
                self._record_blackbox(
                    "conflict",
                    f"Conflicto detectado en {lid} ({c[0]['entity_id']}): vuelto a observing",
                    target=lid,
                )
        return all_c

    def scan_entities(self) -> dict[str, Any]:
        """Auto-discover candidate HA entities with live validation badges (V3-M09)."""
        role_patterns = {
            "solar_power": ("sungrow", "solar_power", "pv_power"),
            "grid_power": ("sungrow", "grid_power", "red"),
            "battery_soc": ("sungrow", "battery_soc", "bateria"),
            "ev_soc": ("ev_soc", "nivel_de_bateria"),
            "ev_connected": ("trydan_conectado", "ev_connected"),
            "ev_min_amps": ("trydan_intensidad_minima", "ev_min"),
            "heater_switch": ("switch.termo", "switch.water_heater"),
            "heater_power": ("termo_electrico_energy_power", "termo_power"),
            "heater_temp": ("temperatura_del_agua_ajustada", "termo_temp"),
            "heater_flow": ("caudal_instantaneo",),
            "pool_switch": ("switch.depuradora", "switch.piscina", "switch.pool"),
            "weather": ("weather.",),
            "solar_forecast": ("forecast_tomorrow", "energy_production_tomorrow"),
        }
        data = {**self.entry.data, **self.entry.options}
        all_states = self.hass.states.async_all()
        roles: dict[str, Any] = {}
        for role, pats in role_patterns.items():
            # The entity the user already mapped wins over any guess by name.
            mapped = data.get(_SCAN_ROLE_CONF[role])
            matches = [st for st in all_states if mapped and st.entity_id == mapped] or [
                st for st in all_states if any(p in st.entity_id.lower() for p in pats)
            ]
            if not matches:
                roles[role] = {"status": "missing", "selected": None, "candidates": [], "live": "—"}
                continue
            best = matches[0]
            valid = best.state not in ("unknown", "unavailable", "none", "")
            status = "ok" if (valid and len(matches) == 1) else "warning"
            unit = str(best.attributes.get("unit_of_measurement", "")).strip()
            roles[role] = {
                "status": status,
                "selected": best.entity_id,
                "candidates": [m.entity_id for m in matches[:6]],
                "live": f"{best.state} {unit}".strip(),
            }
        return {"roles": roles, "conflicts": self.detect_all_conflicts()}

    async def async_set_load_mode(self, load_id: str, mode: str) -> None:
        """Set per-load observing/active mode with conflict interlock (V3-M10)."""
        if mode not in ("observing", "active") or load_id not in ("pool", "heater", "ev"):
            raise ServiceValidationError("Carga o modo inválido.")
        if mode == "active":
            conflicts = self.detect_conflicts(load_id)
            if conflicts:
                names = ", ".join(c["entity_id"] for c in conflicts)
                self._record_blackbox(
                    "conflict",
                    f"Bloqueado paso a active para {load_id}: {names}",
                    target=load_id,
                )
                raise ServiceValidationError(
                    f"Conflicto en {load_id}. Revisa la asignación o automatización de {names}"
                )
        if self.config.load_modes is None:
            self.config.load_modes = {"pool": "observing", "heater": "observing", "ev": "observing"}
        self.config.load_modes[load_id] = mode
        self._conflict_cache.pop(load_id, None)
        self._clear_downgrade(load_id)
        self._record_blackbox("mode_change", f"Carga {load_id} -> {mode}", target=load_id)
        await self.async_save_state()
        await self.async_request_refresh()

    async def async_trigger_extra_shower(self) -> None:
        """Activate 1-touch Extra Shower demand until local midnight (V3-M03)."""
        local_now = dt_util.now()
        local_end = local_now.replace(hour=23, minute=59, second=59, microsecond=0)
        self.config.extra_shower_until = dt_util.as_utc(local_end)
        self._record_blackbox(
            "override", "Ducha extra / Visitas activada hasta medianoche", target="heater"
        )
        await self.async_save_state()
        await self.async_request_refresh()

    async def async_mute_ev_nag_today(self) -> None:
        """Mute BYD unplugged alert until local midnight (V3-M04)."""
        local_now = dt_util.now()
        local_end = local_now.replace(hour=23, minute=59, second=59, microsecond=0)
        self.config.ev_nag_muted_until = dt_util.as_utc(local_end)
        self.runtime_state.ev_nag_sent_day = local_now.date().isoformat()
        self._record_blackbox("override", "Aviso BYD desenchufado silenciado hoy", target="ev")
        await self.async_save_state()
        await self.async_request_refresh()

    def get_filtered_blackbox(
        self,
        *,
        equipment: str | None = None,
        event_type: str | None = None,
        collapse: bool = True,
    ) -> list[dict[str, Any]]:
        """Filter Blackbox and collapse consecutive identical entries (V3-M12)."""
        items = [
            e
            for e in self.blackbox
            if (not equipment or e.get("target") == equipment)
            and (not event_type or e.get("type") == event_type)
        ]
        if not collapse:
            return items
        grouped: list[dict[str, Any]] = []
        for entry in items:
            if (
                grouped
                and grouped[-1].get("target") == entry.get("target")
                and grouped[-1].get("type") == entry.get("type")
                and grouped[-1].get("message") == entry.get("message")
            ):
                grouped[-1]["count"] = grouped[-1].get("count", 1) + 1
                grouped[-1]["first_ts"] = entry.get("ts")
            else:
                copy_e = dict(entry)
                copy_e["count"] = 1
                copy_e["first_ts"] = entry.get("ts")
                grouped.append(copy_e)
        return grouped

    def _update_hourly_plan(self, snapshot: EnergySnapshot) -> None:
        """Learn base load, score the shadow plan, and replan (read-only, every 5 min)."""
        now = snapshot.now
        tz = dt_util.get_default_time_zone()
        local_now = now.astimezone(tz)
        if snapshot.load_power_w is not None and not snapshot.critical_sensor_invalid:
            flex_w = max(0.0, snapshot.ev_power_w or 0.0)
            if snapshot.heater_on and snapshot.heater_power_w is not None:
                flex_w += max(0.0, snapshot.heater_power_w)
            if snapshot.pool_on and snapshot.pool_power_w is not None:
                flex_w += max(0.0, snapshot.pool_power_w)
            self._base_load.observe(local_now.hour, max(0.0, snapshot.load_power_w - flex_w))

        stale = timedelta(seconds=self.config.stale_timeout_seconds)

        def _fresh(
            value: float | None, ts: datetime | None, max_age: timedelta = stale
        ) -> float | None:
            if value is None or ts is None or now - ts > max_age:
                return None
            return value

        heater_ts = snapshot.heater_power_sample_time
        self._check_prior(local_now)
        self._heater.observe(
            local_now,
            snapshot.heater_temp_c if self._heater_temp_fresh(now) else None,
            _fresh(
                snapshot.heater_power_w,
                heater_ts,
                timedelta(seconds=HEATER_POWER_MAX_AGE_SECONDS),
            )
            if heater_ts is not None
            else snapshot.heater_power_w,
            snapshot.heater_flow_l_min,
            snapshot.heater_on,
        )

        closed = self._shadow.observe(
            local_now,
            _fresh(snapshot.ev_power_w, snapshot.ev_sample_time),
            _fresh(
                snapshot.solar_power_w, snapshot.solar_sample_time or snapshot.local_sample_time
            ),
            self.hourly_plan,
        )
        if closed is not None:
            self._checkpoint_pending = True

        if (
            self._hourly_plan_at is not None
            and now - self._hourly_plan_at < timedelta(minutes=5)
            and self._hourly_plan_at.astimezone(tz).hour == local_now.hour
            # A plan without data (e.g. first tick after a restart) is retried every tick.
            and not (self.heater_plan is not None and self.heater_plan.status == "no_data")
        ):
            return
        # Mark the attempt first: a persistent planner error retries every 5 min, not per tick.
        self._hourly_plan_at = now
        opts = self.entry.options
        data = {**self.entry.data, **opts}
        pv_series: dict[datetime, float] = {}
        forecast_ids = data.get(CONF_SOLAR_HOURLY_FORECAST_ENTITIES) or []
        if isinstance(forecast_ids, str):
            forecast_ids = [forecast_ids]
        for entity_id in forecast_ids:
            st = self.hass.states.get(entity_id)
            if st is not None:
                for hour, kwh in parse_pv_forecast(st.attributes, tz).items():
                    pv_series.setdefault(hour, kwh)
        if not pv_series and self._energy_pv:
            # Sensors without hourly attributes (e.g. core Forecast.Solar): use the
            # Energy-dashboard forecast automatically.
            pv_series = dict(self._energy_pv)
        price_series: dict[datetime, float] = {}
        tariff_id = data.get(CONF_TARIFF_PRICE_ENTITY)
        price_unit_ok = True
        if tariff_id and (t_st := self.hass.states.get(tariff_id)) is not None:
            price_series = parse_price_series(t_st.attributes, local_now, tz)
            price_unit_ok = (
                price_unit_factor(
                    t_st.attributes.get("unit_of_measurement") or t_st.attributes.get("unit")
                )
                is not None
            )
        if not price_series and self.config.tariff_mode == "manual_20td":
            # Known 2.0TD schedule: derive every hour's price from its P1/P2/P3 period.
            prices = {
                "P1": self.config.tariff_p1_eur,
                "P2": self.config.tariff_p2_eur,
                "P3": self.config.tariff_p3_eur,
            }
            hour0 = local_now.replace(minute=0, second=0, microsecond=0).astimezone(UTC)
            for i in range(PLAN_HORIZON_HOURS + 1):
                h_local = (hour0 + timedelta(hours=i)).astimezone(tz)
                price_series[h_local] = prices[manual_20td_period(h_local)]
        if not price_series and price_unit_ok and snapshot.tariff_price_eur is not None:
            price_series = {
                local_now.replace(minute=0, second=0, microsecond=0): snapshot.tariff_price_eur
            }
        cfg = self.config
        volts = cfg.nominal_voltage_v
        self.hourly_plan = build_ev_hourly_plan(
            local_now,
            ev_connected=snapshot.ev_connected,
            ev_soc=snapshot.ev_soc,
            target_soc=cfg.ev_target_soc,
            battery_kwh=float(opts.get(CONF_EV_BATTERY_KWH, DEFAULT_EV_BATTERY_KWH)),
            deadline=resolve_deadline(local_now, cfg.ev_target_time_hhmm, tz),
            charger_min_w=cfg.ev_min_amps * volts,
            charger_max_w=cfg.ev_max_amps * volts,
            pv_kwh_by_hour=pv_series,
            price_by_hour=price_series,
            base_load_w_by_hour=self._base_load.by_hour,
            allow_grid=cfg.ev_night_charge_enabled,
            grid_window_minutes=night_window(cfg.ev_grid_deadline_hhmm, cfg.ev_target_time_hhmm)
            or (0, 0),
            import_limit_w=cfg.icp_limit_w,
        )

        # Hot-water comfort plan: PV surplus left after house base load and the EV plan.
        ev_solar = {
            sl.start: sl.ev_solar_kwh / max(sl.fraction, 1e-6) for sl in self.hourly_plan.slots
        }
        surplus_w: dict[datetime, float] = {}
        for hour, kwh in pv_series.items():
            base = self._base_load.by_hour.get(hour.astimezone(tz).hour, 400.0)
            surplus_w[hour] = max(0.0, kwh * 1000.0 - base - ev_solar.get(hour, 0.0) * 1000.0)
        heater_blocked = self.runtime_state.heater_quarantined
        self.heater_plan = build_heater_plan(
            local_now,
            enabled=cfg.heater_comfort_enabled and cfg.heater_enabled,
            temp_c=snapshot.heater_temp_c if self._heater_temp_fresh(now) else None,
            model=self._heater.model,
            comfort_times=self._comfort_specs(),
            comfort_temp_c=cfg.heater_comfort_temp_c,
            solar_target_c=cfg.heater_target_temp_c,
            surplus_w_by_hour={} if heater_blocked else surplus_w,
            price_by_hour=price_series,
            demand_l_by_hour=self._heater.demand_l_by_hour,
            base_load_w_by_hour=self._base_load.by_hour,
            import_limit_w=(0.0 if heater_blocked else cfg.icp_limit_w),
            # The car's grid charge yields to hot water in the engine: it takes no hours here.
        )
        if heater_blocked:
            self.heater_plan = replace(
                self.heater_plan,
                warnings=(
                    *self.heater_plan.warnings,
                    "Termo en cuarentena: el orquestador no puede iniciar el calentamiento.",
                ),
            )

    async def _async_refresh_energy_pv_forecast(self) -> None:
        """Zero-config hourly PV forecast via HA energy platforms (every 15 min).

        Any loaded integration exposing ``energy.async_get_solar_forecast`` (the
        same source as the Energy dashboard) is used; multiple entries (e.g. one
        Forecast.Solar entry per roof plane) are summed.
        """
        now = dt_util.utcnow()
        if self._energy_pv_at is not None and now - self._energy_pv_at < timedelta(minutes=15):
            return
        self._energy_pv_at = now
        tz = dt_util.get_default_time_zone()
        total: dict[datetime, float] = {}
        sources: list[str] = []
        for entry in self.hass.config_entries.async_entries():
            if (
                entry.domain not in _ENERGY_FORECAST_DOMAINS
                or entry.state is not ConfigEntryState.LOADED
            ):
                continue
            try:
                integration = await async_get_integration(self.hass, entry.domain)
                platform = await integration.async_get_platform("energy")
                fetch = getattr(platform, "async_get_solar_forecast", None)
                if fetch is None:
                    continue
                data = await fetch(self.hass, entry.entry_id)
            except Exception:  # one broken provider must not hide the others
                _LOGGER.debug("No energy forecast from %s", entry.domain, exc_info=True)
                continue
            if not isinstance(data, dict):
                continue
            series = parse_pv_forecast(data, tz)
            if not series:
                continue
            sources.append(entry.domain)
            for hour, kwh in series.items():
                total[hour] = total.get(hour, 0.0) + kwh
        self._energy_pv = total
        self._energy_pv_source = ", ".join(sorted(set(sources))) or None

    async def _async_refresh_comfort_schedule(self) -> None:
        """Read the HA schedule helper (visual weekly editor) every 5 min or on change."""
        entity_id = self.config.heater_comfort_schedule
        now = dt_util.utcnow()
        if not entity_id:
            self._schedule_specs, self._schedule_error = (), None
            self._schedule_raw = {}
            return
        if (
            self._schedule_at is not None
            and self._hourly_plan_at is not None
            and now - self._schedule_at < timedelta(minutes=5)
        ):
            return
        self._schedule_at = now
        if self.hass.states.get(entity_id) is None:
            self._schedule_error = f"No existe la programación {entity_id}."
            return
        response = await self.hass.services.async_call(
            "schedule",
            "get_schedule",
            {"entity_id": entity_id},
            blocking=True,
            return_response=True,
        )
        blocks = response.get(entity_id) if isinstance(response, dict) else None
        self._schedule_raw = blocks if isinstance(blocks, dict) else {}
        self._schedule_specs = specs_from_schedule(blocks)
        self._schedule_error = None if self._schedule_specs else f"{entity_id} no tiene bloques."

    def _comfort_specs(self) -> tuple[ComfortSpec, ...]:
        """Comfort needs: the schedule helper when configured, else the text times."""
        if self.config.heater_comfort_schedule:
            return self._schedule_specs
        return parse_comfort_times(self.config.heater_comfort_times)

    def _heater_temp_fresh(self, now: datetime) -> bool:
        """Water temperature reported recently enough to drive grid heating."""
        entity_id = {**self.entry.data, **self.entry.options}.get(CONF_HEATER_TEMP_ENTITY)
        st = self.hass.states.get(entity_id or "")
        if st is None or _finite_float(st.state) is None:
            return False
        ts = getattr(st, "last_reported", None) or getattr(st, "last_updated", None)
        return isinstance(ts, datetime) and now - ts <= _HEATER_TEMP_MAX_AGE

    def _track_missed_comfort(self, snapshot: EnergySnapshot, plan: HeaterPlan) -> None:
        """Water still cold when its comfort time arrives: keep heating for up to one hour."""
        now, temp = snapshot.now, snapshot.heater_temp_c
        due = self._comfort_next
        if due is not None and now >= due[0]:
            late = now - due[0] > timedelta(minutes=10)  # restart or a long gap: unknown
            if not late and temp is not None and temp < due[1] - COMFORT_MARGIN_C:
                self._comfort_missed = (due[0] + _COMFORT_GRACE, due[1])
                self._record_blackbox(
                    "alert",
                    f"Agua a {temp:.0f} °C a la hora prevista (objetivo {due[1]:.0f} °C). "
                    "Sigo calentando hasta una hora más.",
                    target="heater",
                )
        self._comfort_next = next(((w.at, w.target_c) for w in plan.windows if w.at > now), None)
        missed = self._comfort_missed
        if missed is not None and (now >= missed[0] or temp is None or temp >= missed[1]):
            self._comfort_missed = None

    def _with_heater_directive(self, snapshot: EnergySnapshot) -> EnergySnapshot:
        """Attach the comfort planner's 'grid heating allowed now' to the snapshot.

        Fail-safe: no directive (so no grid heating) without a fresh plan AND a fresh
        water temperature — a frozen sensor must never keep the heater on.
        """

        def _reset_live_margin() -> EnergySnapshot:
            self._heater_live_margin_since = None
            self._heater_live_margin_active = False
            return snapshot

        plan = self.heater_plan
        if (
            plan is None
            or not self.config.heater_comfort_enabled
            or not isinstance(plan.generated_at, datetime)
            or plan.generated_at.tzinfo is None
            or snapshot.now < plan.generated_at
            or snapshot.now - plan.generated_at > timedelta(minutes=20)
            or not self._heater_temp_fresh(snapshot.now)
        ):
            return _reset_live_margin()
        local_now = snapshot.now.astimezone(dt_util.get_default_time_zone())
        self._track_missed_comfort(snapshot, plan)
        if plan.grid_heat_now(local_now):
            _reset_live_margin()
            # Stop temperature: the highest need still ahead (e.g. 45 °C for sport days).
            needs = [w.target_c for w in plan.windows] or [self.config.heater_comfort_temp_c]
            target = min(max(needs) + COMFORT_MARGIN_C, self._heater.model.max_c - 0.3)
            return replace(snapshot, heater_comfort_heat_now=True, heater_comfort_target_c=target)

        if self._comfort_missed is not None:
            _reset_live_margin()
            target = min(self._comfort_missed[1], self._heater.model.max_c - 0.3)
            return replace(snapshot, heater_comfort_heat_now=True, heater_comfort_target_c=target)

        # Opportunistic live-margin backup: only in the last hour before an unmet comfort
        # window, conditioned on engine/safety protections and sustained electrical margin.
        unmet_last_hour = [
            w
            for w in plan.windows
            if not w.met
            and isinstance(w.at, datetime)
            and w.at.tzinfo is not None
            and timedelta(0) < (w.at - local_now) <= timedelta(hours=1)
        ]
        if not unmet_last_hour:
            return _reset_live_margin()
        window = min(unmet_last_hour, key=lambda w: w.at)
        target = min(window.target_c, self._heater.model.max_c - 0.3)
        if (
            snapshot.heater_temp_c is None
            or not math.isfinite(snapshot.heater_temp_c)
            or not math.isfinite(target)
            or snapshot.heater_temp_c >= target
        ):
            return _reset_live_margin()

        cfg = self.config
        state = self.runtime_state
        now = snapshot.now
        manual_override = cfg.heater_override in ("on", "off") and (
            cfg.heater_override_until is None or now < cfg.heater_override_until
        )
        if (
            not cfg.heater_enabled
            or state.heater_quarantined
            or "heater" in cfg.blocked_loads
            or cfg.mode
            in (OperatingMode.PAUSED, OperatingMode.MANUAL_TOTAL, OperatingMode.HOUSE_PRIORITY)
            or manual_override
            or (cfg.vacation_until is not None and now < cfg.vacation_until)
            or (
                state.heater_external_override_until is not None
                and now < state.heater_external_override_until
            )
            or (
                state.heater_comfort_lockout_until is not None
                and now < state.heater_comfort_lockout_until
            )
            or (state.aux_safe_rearm_until is not None and now < state.aux_safe_rearm_until)
            or state.handoff_waiting_for_off is not None
            or not snapshot.heater_switch_available
            or state.heater_thermostat_idle
        ):
            return _reset_live_margin()

        stale_s = float(cfg.stale_timeout_seconds)
        if (
            snapshot.critical_sensor_invalid
            or snapshot.telemetry_source != TelemetrySource.MODBUS
            or snapshot.grid_power_w is None
            or not math.isfinite(snapshot.grid_power_w)
            or snapshot.solar_power_w is None
            or not math.isfinite(snapshot.solar_power_w)
            or snapshot.local_sample_time is None
            or not (0.0 <= (now - snapshot.local_sample_time).total_seconds() <= stale_s)
            or (
                snapshot.solar_sample_time is not None
                and not (0.0 <= (now - snapshot.solar_sample_time).total_seconds() <= stale_s)
            )
            or snapshot.sungrow_emergency
            or snapshot.battery_sensor_invalid
        ):
            return _reset_live_margin()

        has_battery = (
            snapshot.battery_configured
            or snapshot.battery_power_w is not None
            or snapshot.battery_soc is not None
            or snapshot.battery_sample_time is not None
            or snapshot.battery_soc_sample_time is not None
        )
        bat_discharge_w = 0.0
        if has_battery:
            bat_soc_ts = snapshot.battery_soc_sample_time or snapshot.battery_sample_time
            if (
                snapshot.battery_power_w is None
                or not math.isfinite(snapshot.battery_power_w)
                or (
                    snapshot.battery_sample_time is not None
                    and not (0.0 <= (now - snapshot.battery_sample_time).total_seconds() <= stale_s)
                )
                or snapshot.battery_soc is None
                or not math.isfinite(snapshot.battery_soc)
                or (
                    bat_soc_ts is not None
                    and not (
                        0.0
                        <= (now - bat_soc_ts).total_seconds()
                        <= stale_s + BATTERY_SOC_POLL_MARGIN_SECONDS
                    )
                )
            ):
                return _reset_live_margin()
            bat_w = snapshot.battery_power_w
            bat_discharge_w = max(0.0, bat_w)
            bat_grid_charge_w = (
                min(-bat_w, snapshot.grid_power_w)
                if (bat_w < 0.0 and snapshot.grid_power_w > 0.0)
                else 0.0
            )
            if bat_discharge_w > 0.0 or bat_grid_charge_w >= 500.0:
                return _reset_live_margin()

        if (
            not math.isfinite(cfg.contracted_power_w)
            or cfg.contracted_power_w <= 0.0
            or not math.isfinite(cfg.icp_margin_w)
            or cfg.icp_margin_w < 0.0
            or not math.isfinite(cfg.heater_nominal_w)
            or cfg.heater_nominal_w <= 0.0
            or not math.isfinite(self._heater.model.power_w)
            or self._heater.model.power_w <= 0.0
        ):
            return _reset_live_margin()

        limit_w = cfg.icp_limit_w
        if limit_w <= 0.0:
            return _reset_live_margin()

        heater_required_w = max(cfg.heater_nominal_w, self._heater.model.power_w)
        grid_import_w = max(0.0, snapshot.grid_power_w)

        settling_active = state.settling_until is not None and now < state.settling_until
        reserved_w = max(0.0, state.virtual_reserved_w) if settling_active else 0.0
        if (
            settling_active
            and snapshot.heater_on
            and state.heater_comfort_owned
            and state.heater_last_changed_at is not None
            and 0.0
            <= (now - state.heater_last_changed_at).total_seconds()
            <= cfg.settling_lock_seconds
        ):
            reserved_w = max(0.0, reserved_w - cfg.heater_nominal_w)

        if snapshot.heater_on:
            measured_w = (
                max(0.0, snapshot.heater_power_w)
                if (snapshot.heater_power_w is not None and math.isfinite(snapshot.heater_power_w))
                else heater_required_w
            )
            additional_heater_w = (
                0.0 if measured_w >= 500.0 else max(0.0, heater_required_w - measured_w)
            )
        else:
            additional_heater_w = heater_required_w

        projected_import_w = grid_import_w + bat_discharge_w + reserved_w + additional_heater_w

        already_active = bool(
            getattr(self, "_heater_live_margin_active", False)
            or (state.heater_comfort_owned and snapshot.heater_on)
        )
        if already_active:
            if projected_import_w <= limit_w:
                self._heater_live_margin_active = True
                if not isinstance(getattr(self, "_heater_live_margin_since", None), datetime):
                    self._heater_live_margin_since = now
                return replace(
                    snapshot,
                    heater_comfort_heat_now=True,
                    heater_comfort_target_c=target,
                )
            return _reset_live_margin()

        if (
            not snapshot.heater_on
            and state.heater_last_changed_at is not None
            and 0.0
            <= (now - state.heater_last_changed_at).total_seconds()
            < cfg.heater_min_off_seconds
        ):
            return _reset_live_margin()

        start_buffer_w = 100.0
        if projected_import_w + start_buffer_w > limit_w:
            return _reset_live_margin()

        since = getattr(self, "_heater_live_margin_since", None)
        if not isinstance(since, datetime) or now < since:
            self._heater_live_margin_since = now
            self._heater_live_margin_active = False
            return snapshot
        if (now - since).total_seconds() < 60.0:
            self._heater_live_margin_active = False
            return snapshot

        self._heater_live_margin_active = True
        return replace(snapshot, heater_comfort_heat_now=True, heater_comfort_target_c=target)

    def _update_acs_observer(self, snapshot: EnergySnapshot) -> None:
        """Feed the passive hot-water observer (read-only; heavy work is cached)."""
        now = snapshot.now
        tz = dt_util.get_default_time_zone()
        data = {**self.entry.data, **self.entry.options}
        flow, reported_at = self._read_float_with_ts(data.get(CONF_HEATER_FLOW_ENTITY))
        self._acs.observe(now, flow, reported_at, tz)
        self._acs.refresh(
            now,
            tz,
            temp_c=snapshot.heater_temp_c if self._heater_temp_fresh(now) else None,
            model=self._heater.model,
            plan=self.heater_plan,
        )

    def _acs_observer_payload(self) -> dict[str, Any]:
        payload = self._acs.payload(dt_util.utcnow(), dt_util.get_default_time_zone())
        return cap_acs_confidence(payload, self._heater.calibration_status)

    def _sensor_ts(self, conf_key: str) -> datetime | None:
        """Real ``last_reported`` instant of a numeric sensor; ``None`` if unusable."""
        data = {**self.entry.data, **self.entry.options}
        value, ts = self._read_float_with_ts(data.get(conf_key))
        return ts if value is not None and isinstance(ts, datetime) else None

    def _compute_acs_arbitration(
        self, snapshot: EnergySnapshot, plan: DispatchPlan
    ) -> dict[str, Any]:
        reserve = reliable_reserve(self._acs_observer_payload())
        inp = acs_arbitration.from_runtime(
            snapshot,
            self.runtime_state,
            self.config,
            reserve,
            temp_at=self._sensor_ts(CONF_HEATER_TEMP_ENTITY),
            flow_at=self._sensor_ts(CONF_HEATER_FLOW_ENTITY),
            plan=plan,
        )
        out = acs_arbitration.recommend(inp).as_dict()
        out["forecast_reliable"] = reserve is not None
        if reserve is None:
            out["takeover_allowed"] = False  # never offer takeover without a forecast
            if out.get("recommendation") == "take":
                out.update(recommendation="observe", reason="forecast_unreliable")
        return out

    def _update_acs_arbitration(self, snapshot: EnergySnapshot, plan: DispatchPlan) -> None:
        """Observational only: never touches plan, orders, ownership or persistence."""
        try:
            self._acs_arbitration = self._compute_acs_arbitration(snapshot, plan)
        except Exception as err:
            _LOGGER.debug("ACS arbitration failed; control loop unaffected", exc_info=True)
            self._acs_arbitration = {
                **_arbitration_unavailable("error"),
                "error": type(err).__name__,
            }

    def _acs_payload(self) -> dict[str, Any]:
        try:
            payload = self._acs_observer_payload()
            payload["arbitration"] = dict(self._acs_arbitration)
            return payload
        except Exception as err:
            _LOGGER.debug("ACS observer payload failed", exc_info=True)
            return {"mode": "shadow", "error": type(err).__name__}

    def get_heater_plan_payload(self) -> dict[str, Any]:
        """JSON payload for the hot-water comfort plan card and sensor."""
        return {
            "enabled": self.config.heater_comfort_enabled,
            "comfort_times": format_comfort_times(self._comfort_specs()),
            "comfort_source": self.config.heater_comfort_schedule or "texto",
            "comfort_schedule_error": self._schedule_error,
            "comfort_schedule": self._schedule_raw,
            "comfort_temp_c": self.config.heater_comfort_temp_c,
            "plan": self.heater_plan.as_dict() if self.heater_plan else None,
            "learner": self._heater.as_dict(),
            "acs": self._acs_payload(),
            "historical_prior": self._prior_payload(),
        }

    def get_hourly_plan_payload(self) -> dict[str, Any]:
        """JSON payload: current read-only plan plus shadow accuracy."""
        return {
            "mode": "shadow",
            "pv_forecast_source": self._energy_pv_source,
            "plan": self.hourly_plan.as_dict() if self.hourly_plan else None,
            "accuracy": self._shadow.accuracy(),
            "recent_hours": [o.as_dict() for o in self._shadow.history[-24:]],
            "base_load_w_by_hour": self._base_load.as_dict(),
        }

    def get_panel_snapshot(self) -> dict[str, Any]:
        """Build JSON-serializable payload for the custom sidebar Web Component."""
        plan = getattr(self, "data", None)
        snap = self._last_snapshot
        telemetry_source = (
            snap.telemetry_source.value if snap else TelemetrySource.UNAVAILABLE.value
        )
        if snap and snap.telemetry_source == TelemetrySource.CLOUD_FALLBACK:
            telemetry_status = TelemetrySource.CLOUD_FALLBACK.value
        elif plan is None or plan.degraded:
            telemetry_status = "degraded"
        else:
            telemetry_status = "ok"
        pool_in_season = (
            plan.pool_in_season
            if plan is not None
            else is_pool_in_season(snap.calendar_time if snap else dt_util.now(), self.config)
        )
        return {
            "entry_id": self.entry.entry_id,
            "mode": self.config.mode.value,
            "profile": self.config.profile.value,
            "manual_total_until": (
                self.config.manual_total_until.isoformat()
                if self.config.manual_total_until
                else None
            ),
            "load_modes": dict(
                self.config.load_modes
                or {"pool": "observing", "heater": "observing", "ev": "observing"}
            ),
            "conflicts": list(self._active_conflicts),
            "snapshot": {
                "solar_w": snap.solar_power_w if snap else None,
                "house_w": snap.load_power_w if snap else None,
                "grid_w": snap.grid_power_w if snap else None,
                "grid_meter_w": snap.grid_meter_w if snap else None,
                "battery_w": snap.battery_power_w if snap else None,
                "battery_soc": snap.battery_soc if snap else None,
                "battery_soc_source": snap.battery_soc_source if snap else "none",
                "battery_soc_entity": snap.battery_soc_entity if snap else "",
                "battery_soc_scale": self.config.battery_soc_scale,
                "ev_power_w": snap.ev_power_w if snap else None,
                "ev_soc": snap.ev_soc if snap else None,
                "ev_soc_ready": self._vehicle_soc_ready(dt_util.utcnow()),
                "ev_session_target": self._session_target,
                "ev_target_hold": self.config.ev_target_hold,
                "ev_night_charge": {"status": self._night.status, "detail": self._night_detail},
                "ev_pause_ready": bool(
                    snap and snap.ev_pause_switch_configured and snap.ev_pause_switch_available
                ),
                "ev_current_a": snap.ev_current_a if snap else None,
                "ev_connected": snap.ev_connected if snap else False,
                "ev_charging": snap.ev_charging if snap else False,
                "ev_at_home": snap.ev_at_home if snap else False,
                "heater_on": snap.heater_on if snap else False,
                "heater_temp_c": snap.heater_temp_c if snap else None,
                "heater_power_w": snap.heater_power_w if snap else None,
                "pool_on": snap.pool_on if snap else False,
                "pool_power_w": snap.pool_power_w if snap else None,
                "pool_minutes_today": round(self.runtime_state.pool_minutes_today, 1),
                "pool_daily_max_minutes": self.config.pool_daily_max_minutes,
                "pool_in_season": pool_in_season,
                "solar_forecast_tomorrow_kwh": snap.solar_forecast_tomorrow_kwh if snap else None,
                "weather_daily_forecast": list(snap.weather_daily_forecast) if snap else [],
                "weather_fetch_failed": self._weather_failures > 0,
                "weather_failures": self._weather_failures,
                "weather_last_error": self._weather_last_error,
                "weather_last_error_at": (
                    self._weather_last_error_at.isoformat() if self._weather_last_error_at else None
                ),
                "weather_next_retry_at": (
                    self._weather_next_retry_at.isoformat() if self._weather_next_retry_at else None
                ),
                "weather_cache_at": (
                    self._weather_cache_at.isoformat() if self._weather_cache_at else None
                ),
                "telemetry_source": telemetry_source,
                "telemetry_status": telemetry_status,
                "cloud_fallback": telemetry_status == TelemetrySource.CLOUD_FALLBACK.value,
                "tariff_price_eur": snap.tariff_price_eur if snap else None,
            },
            "plan": {
                "traffic_light": plan.traffic_light.value if plan else "shadow",
                "safety_state": plan.safety_state.value if plan else "observing",
                "degraded": plan.degraded if plan else True,
                "telemetry_source": telemetry_source,
                "telemetry_status": telemetry_status,
                "pool_in_season": pool_in_season,
                "usable_surplus_w": plan.usable_surplus_w if plan else 0.0,
                "icp_headroom_w": plan.icp_headroom_w if plan else None,
                "icp_load_ratio_pct": plan.icp_load_ratio_pct if plan else None,
                "settling_remaining_s": plan.settling_remaining_s if plan else 0,
                "human_headline": plan.human_headline if plan else "Inicializando...",
                "why_by_device": plan.why_by_device if plan else {},
                "flex_loads": [asdict(x) for x in plan.flex_loads] if plan else [],
                "ev_commitment": asdict(plan.ev_commitment)
                if (plan and plan.ev_commitment)
                else None,
                "washer_suggestion": plan.washer_suggestion if plan else None,
                "battery_advice": plan.battery_advice if plan else None,
                "heater_thermostat_idle": plan.heater_thermostat_idle if plan else False,
                "shower_veto_active": plan.shower_veto_active if plan else False,
                "shower_veto_until": (
                    plan.shower_veto_until.isoformat()
                    if (plan and plan.shower_veto_until)
                    else None
                ),
                "extra_shower_active": plan.extra_shower_active if plan else False,
                "byd_unplugged_surplus_alert": plan.byd_unplugged_surplus_alert if plan else False,
                "storm_alert": plan.storm_alert if plan else False,
                "climate_advice": plan.climate_advice if plan else None,
                "cloud_pocket_used_kwh_today": plan.cloud_pocket_used_kwh_today if plan else 0.0,
                "alerts": [asdict(a) for a in plan.alerts] if plan else [],
                "estimated_savings_today_eur": plan.estimated_savings_today_eur if plan else None,
                "estimated_savings_month_eur": plan.estimated_savings_month_eur if plan else None,
                "grid_import_cost_today_eur": plan.grid_import_cost_today_eur if plan else None,
                "grid_import_cost_month_eur": plan.grid_import_cost_month_eur if plan else None,
                "grid_export_revenue_today_eur": (
                    plan.grid_export_revenue_today_eur if plan else None
                ),
                "grid_export_revenue_month_eur": (
                    plan.grid_export_revenue_month_eur if plan else None
                ),
                "net_cost_today_eur": plan.net_cost_today_eur if plan else None,
                "net_cost_month_eur": plan.net_cost_month_eur if plan else None,
                "savings_formula": plan.savings_formula if plan else "",
                "freshness_by_source": plan.freshness_by_source if plan else {},
                "simulated_actions": [asdict(a) for a in plan.simulated_actions] if plan else [],
                "ev_grid_assist_w": plan.ev_grid_assist_w if plan else 0.0,
                "ev_surplus_ewma_w": plan.ev_surplus_ewma_w if plan else None,
                "ev_surplus_trend_w_per_min": plan.ev_surplus_trend_w_per_min if plan else 0.0,
                "ev_grid_assist_session_wh": plan.ev_grid_assist_session_wh if plan else 0.0,
                "ev_grid_assist_today_wh": plan.ev_grid_assist_today_wh if plan else 0.0,
                "ev_solar_fraction_today_pct": (plan.ev_solar_fraction_today_pct if plan else None),
                "ev_extra_start_margin_amps": plan.ev_extra_start_margin_amps if plan else 0,
                "ev_grid_assist_status": plan.ev_grid_assist_status if plan else "disabled",
                "house_soc_floor": (plan.house_soc_floor if plan else self.config.house_soc_floor),
                "ev_battery_soc_floor": (
                    plan.ev_battery_soc_floor if plan else self.config.ev_battery_soc_floor
                ),
                "battery_soc_scale": (
                    plan.battery_soc_scale if plan else self.config.battery_soc_scale
                ),
                "battery_soc_source": plan.battery_soc_source if plan else "",
                "battery_soc_entity": plan.battery_soc_entity if plan else "",
                "battery_soc_used": plan.battery_soc_used if plan else None,
                "battery_low_reserve": plan.battery_low_reserve if plan else False,
                "ev_wait_reason": plan.ev_wait_reason if plan else "",
                "ev_reserve_action": next(
                    (
                        key
                        for key in (
                            "ev_reserve_telemetry_missing",
                            "force_ev_reserve_solar",
                            "force_ev_reserve_grid",
                        )
                        if plan and key in plan.reasons
                    ),
                    "",
                ),
                "wait_reasons": plan.wait_reasons if plan else {},
                "shadow_comparison": plan.shadow_comparison if plan else {},
                "ev_paused": plan.ev_paused if plan else False,
                "ev_pause_owned": plan.ev_pause_owned if plan else False,
                "ev_pause_confirmed": plan.ev_pause_confirmed if plan else False,
                "ev_pause_switch_configured": (plan.ev_pause_switch_configured if plan else False),
                "sungrow_protection_enabled": self.config.sungrow_protection_enabled,
                "sungrow_protection_status": (
                    plan.sungrow_protection_status if plan else self._sungrow_state.status
                ),
                "sungrow_emergency": plan.sungrow_emergency if plan else False,
                "battery_grid_charging": plan.battery_grid_charging if plan else False,
                "battery_grid_charge_w": plan.battery_grid_charge_w if plan else 0.0,
                "sungrow_protection": (
                    dict(plan.sungrow_diagnostics) if plan else dict(self._sungrow_diagnostics)
                ),
            },
            "config": {
                "sungrow_protection_enabled": self.config.sungrow_protection_enabled,
                "ev_grid_assist_enabled": self.config.ev_grid_assist_enabled,
                "contracted_power_w": self.config.contracted_power_w,
                "icp_margin_w": self.config.icp_margin_w,
                "icp_continuous_w": self.config.icp_continuous_w,
                "icp_burst_w": self.config.icp_burst_w,
                "icp_burst_minutes": self.config.icp_burst_minutes,
                "house_soc_floor": self.config.house_soc_floor,
                "ev_battery_soc_floor": self.config.ev_battery_soc_floor,
                "battery_soc_scale": self.config.battery_soc_scale,
                "ev_target_soc": self.config.ev_target_soc,
                "ev_max_amps": self.config.ev_max_amps,
                "ev_night_charge_enabled": self.config.ev_night_charge_enabled,
                "ev_target_time_hhmm": self.config.ev_target_time_hhmm,
                "ev_grid_deadline_hhmm": self.config.ev_grid_deadline_hhmm,
                "heater_enabled": self.config.heater_enabled,
                "heater_target_temp_c": self.config.heater_target_temp_c,
                "heater_comfort_enabled": self.config.heater_comfort_enabled,
                "heater_comfort_times": self.config.heater_comfort_times,
                "heater_comfort_temp_c": self.config.heater_comfort_temp_c,
                "heater_comfort_schedule": self.config.heater_comfort_schedule,
                "pool_enabled": self.config.pool_enabled,
                "pool_daily_max_minutes": self.config.pool_daily_max_minutes,
                "pool_season_enabled": self.config.pool_season_enabled,
                "pool_season_start": self.config.pool_season_start,
                "pool_season_end": self.config.pool_season_end,
                "priority_order": list(self.config.priority_order),
                "protected_loads": list(self.config.protected_loads),
                "blocked_loads": list(self.config.blocked_loads),
                "tariff_mode": self.config.tariff_mode,
                "tariff_p1_eur": self.config.tariff_p1_eur,
                "tariff_p2_eur": self.config.tariff_p2_eur,
                "tariff_p3_eur": self.config.tariff_p3_eur,
                "export_comp_eur": self.config.export_comp_eur,
                "entities": dict(self.entry.data),
            },
            "blackbox": self.get_filtered_blackbox()[:50],
            "hourly_plan": self.get_hourly_plan_payload(),
            "heater_plan": self.get_heater_plan_payload(),
        }

    async def async_shutdown(self) -> None:
        """Stop coordinator refreshes and flush counters on config entry unload."""
        await super().async_shutdown()
        if self._checkpoint_pending or self._urgent_save:
            await self.async_save_state()

    async def async_handle_shutdown(self, _event: Event | None = None) -> None:
        """Attempt safe Trydan fallback (Mode 3 + 6 A) on orderly HA shutdown."""
        if self.config.mode in (OperatingMode.OBSERVING, OperatingMode.MANUAL_TOTAL):
            self.purge_pending_actions()
            if self._checkpoint_pending or self._urgent_save:
                await self.async_save_state()
            return
        safe_actions = (
            LoadAction(
                target="ev_min_amps",
                action="set",
                value=self.config.ev_min_amps,
                reason="ha_shutdown",
            ),
            LoadAction(
                target="ev_mode",
                action="set",
                value=TRYDAN_MODE_SOLAR_ONLY,
                reason="ha_shutdown",
            ),
        )
        try:
            await self._async_execute_actions(safe_actions)
        finally:
            if self._checkpoint_pending or self._urgent_save:
                await self.async_save_state()
