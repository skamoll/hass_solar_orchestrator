"""Opt-in Sungrow SH6.0RS Modbus protection and sensor validation (zero HA imports)."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .const import (
    CONF_BATTERY_POWER_ENTITY,
    CONF_BATTERY_SOC_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_SOLAR_POWER_ENTITY,
    OperatingMode,
    SafetyState,
)

# Verified exclusive target installation parameters (SH6.0RS on hub sungrow_sh6rs).
SUNGROW_INVERTER_MODEL = "SH6.0RS"
SUNGROW_MODBUS_HUB = "sungrow_sh6rs"
SUNGROW_MODBUS_SLAVE = 1
SUNGROW_MIN_SOC_REGISTER_ADDRESS = 13058
SUNGROW_MIN_SOC_TARGET_PCT = 15.0
SUNGROW_MIN_SOC_TARGET_RAW = 150
SUNGROW_EMERGENCY_SYSTEM_STATE = 16385

SUNGROW_MIN_SOC_ENTITY = "sensor.sungrow_modbus_battery_min_soc"
SUNGROW_MAX_SOC_ENTITY = "sensor.sungrow_modbus_battery_max_soc"
SUNGROW_SYSTEM_STATE_ENTITY = "sensor.sungrow_modbus_system_state"
SUNGROW_USABLE_SOC_ENTITY = "sensor.sungrow_modbus_battery_level"
SUNGROW_PHYSICAL_SOC_ENTITY = "sensor.battery1_soc_de_bateria"
SUNGROW_DEVICE_TYPE_ENTITY = "sensor.sungrow_modbus_device_type"

SUNGROW_SLOW_STALE_SECONDS = 180
SUNGROW_CLOUD_STALE_SECONDS = 1800
SUNGROW_CONFIRM_SAMPLES = 3
SUNGROW_VERIFY_TIMEOUT_SECONDS = 150
SUNGROW_WRITE_COOLDOWN_SECONDS = 300
SUNGROW_ATTEMPT_WINDOW_SECONDS = 86400
SUNGROW_MAX_ATTEMPTS_IN_WINDOW = 3
SUNGROW_MAX_CONSECUTIVE_FAILURES = 3
SUNGROW_PHYSICAL_LOW_ON_PCT = 12.0
SUNGROW_PHYSICAL_LOW_OFF_PCT = 14.5


def _parse_iso_dt(raw: Any, parse_dt: Callable[[Any], datetime | None]) -> datetime | None:
    return parse_dt(raw)


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return num if math.isfinite(num) else None


@dataclass(frozen=True, slots=True)
class SungrowSensorReading:
    """Validated reading for a single Sungrow or cloud SoC sensor."""

    entity_id: str
    value: float | None
    last_reported: datetime | None
    valid: bool
    reason: str = "ok"


@dataclass(frozen=True, slots=True)
class SungrowSnapshot:
    """Point-in-time readings and installation verification for Sungrow protection."""

    verified_installation: bool
    verify_reason: str
    min_soc: SungrowSensorReading
    max_soc: SungrowSensorReading
    usable_soc: SungrowSensorReading
    system_state: SungrowSensorReading
    physical_soc: SungrowSensorReading
    emergency: bool


@dataclass(slots=True)
class SungrowProtectionState:
    """Persisted + runtime state for Sungrow SH6.0RS Min-SoC protection."""

    write_timestamps: list[datetime] = field(default_factory=list)
    consecutive_failures: int = 0
    last_write_at: datetime | None = None
    last_verified_at: datetime | None = None
    last_error: str | None = None
    last_change_summary: str | None = None
    pending_verify_since: datetime | None = None
    pre_write_reported_at: datetime | None = None
    pre_write_min_soc: float | None = None
    physical_low_active: bool = False
    last_known_min_soc: float | None = None
    last_external_change_summary: str | None = None

    # Transient runtime confirmation & reporting
    confirm_count: int = 0
    last_confirm_reported_at: datetime | None = None
    status: str = "disabled"

    def prune_window(self, now: datetime) -> None:
        """Keep write attempt timestamps inside the 24h anti-loop window."""
        cutoff = now - timedelta(seconds=SUNGROW_ATTEMPT_WINDOW_SECONDS)
        self.write_timestamps = [t for t in self.write_timestamps if cutoff <= t <= now]

    def as_dict(self) -> dict[str, Any]:
        """Serialize persisted fields for HA Store."""
        return {
            "write_timestamps": [t.isoformat() for t in self.write_timestamps],
            "consecutive_failures": self.consecutive_failures,
            "last_write_at": self.last_write_at.isoformat() if self.last_write_at else None,
            "last_verified_at": (
                self.last_verified_at.isoformat() if self.last_verified_at else None
            ),
            "last_error": self.last_error,
            "last_change_summary": self.last_change_summary,
            "pending_verify_since": (
                self.pending_verify_since.isoformat() if self.pending_verify_since else None
            ),
            "pre_write_reported_at": (
                self.pre_write_reported_at.isoformat() if self.pre_write_reported_at else None
            ),
            "pre_write_min_soc": self.pre_write_min_soc,
            "physical_low_active": self.physical_low_active,
            "last_known_min_soc": self.last_known_min_soc,
            "last_external_change_summary": self.last_external_change_summary,
        }

    @classmethod
    def from_dict(
        cls,
        raw: Any,
        now: datetime,
        parse_dt: Callable[[Any], datetime | None],
    ) -> SungrowProtectionState:
        """Restore persisted Sungrow protection state across restarts."""
        if not isinstance(raw, dict):
            return cls()
        cutoff = now - timedelta(seconds=SUNGROW_ATTEMPT_WINDOW_SECONDS)
        write_ts: list[datetime] = []
        raw_ts = raw.get("write_timestamps")
        if isinstance(raw_ts, list):
            for item in raw_ts:
                dt_val = _parse_iso_dt(item, parse_dt)
                if dt_val is not None and cutoff <= dt_val <= now:
                    write_ts.append(dt_val)

        def _past_dt(key: str) -> datetime | None:
            dt_val = _parse_iso_dt(raw.get(key), parse_dt)
            if dt_val is not None and dt_val > now:
                return None
            return dt_val

        failures_raw = raw.get("consecutive_failures", 0)
        failures = int(failures_raw) if isinstance(failures_raw, int) and failures_raw >= 0 else 0
        pre_soc = _finite_number(raw.get("pre_write_min_soc"))
        last_known = _finite_number(raw.get("last_known_min_soc"))
        if last_known is not None and not 0.0 <= last_known <= 100.0:
            last_known = None
        return cls(
            write_timestamps=write_ts,
            consecutive_failures=failures,
            last_write_at=_past_dt("last_write_at"),
            last_verified_at=_past_dt("last_verified_at"),
            last_error=str(raw["last_error"]) if raw.get("last_error") else None,
            last_change_summary=(
                str(raw["last_change_summary"]) if raw.get("last_change_summary") else None
            ),
            pending_verify_since=_past_dt("pending_verify_since"),
            pre_write_reported_at=_past_dt("pre_write_reported_at"),
            pre_write_min_soc=pre_soc,
            physical_low_active=raw.get("physical_low_active") is True,
            last_known_min_soc=last_known,
            last_external_change_summary=(
                str(raw["last_external_change_summary"])
                if raw.get("last_external_change_summary")
                else None
            ),
        )


def _read_pct_sensor(
    states_get: Callable[[str], Any],
    entity_id: str,
    now: datetime,
    max_age_s: int,
) -> SungrowSensorReading:
    st = states_get(entity_id)
    if st is None:
        return SungrowSensorReading(entity_id, None, None, False, "missing")
    raw_state = str(getattr(st, "state", "")).strip()
    if raw_state.lower() in ("unknown", "unavailable", "none", ""):
        return SungrowSensorReading(entity_id, None, None, False, "unavailable")
    val = _finite_number(raw_state)
    if val is None or not 0.0 <= val <= 100.0:
        return SungrowSensorReading(entity_id, None, None, False, "out_of_range")
    attrs = getattr(st, "attributes", None) or {}
    unit = str(attrs.get("unit_of_measurement", "")).strip()
    if unit and unit != "%":
        return SungrowSensorReading(entity_id, None, None, False, "invalid_unit")
    ts = getattr(st, "last_reported", None)
    if ts is None:
        ts = getattr(st, "last_updated", None)
    if not isinstance(ts, datetime):
        return SungrowSensorReading(entity_id, val, None, False, "missing_timestamp")
    age = (now - ts).total_seconds()
    if age < 0.0 or age > max_age_s:
        return SungrowSensorReading(entity_id, val, ts, False, "stale")
    return SungrowSensorReading(entity_id, val, ts, True, "ok")


def _read_system_state(
    states_get: Callable[[str], Any],
    entity_id: str,
    now: datetime,
    max_age_s: int,
) -> SungrowSensorReading:
    st = states_get(entity_id)
    if st is None:
        return SungrowSensorReading(entity_id, None, None, False, "missing")
    raw_state = str(getattr(st, "state", "")).strip()
    if raw_state.lower() in ("unknown", "unavailable", "none", ""):
        return SungrowSensorReading(entity_id, None, None, False, "unavailable")
    val = _finite_number(raw_state)
    if val is None or not val.is_integer() or not 0 <= int(val) <= 65535:
        return SungrowSensorReading(entity_id, None, None, False, "out_of_range")
    ts = getattr(st, "last_reported", None)
    if ts is None:
        ts = getattr(st, "last_updated", None)
    if not isinstance(ts, datetime):
        return SungrowSensorReading(entity_id, val, None, False, "missing_timestamp")
    age = (now - ts).total_seconds()
    if age < 0.0 or age > max_age_s:
        return SungrowSensorReading(entity_id, val, ts, False, "stale")
    return SungrowSensorReading(entity_id, float(int(val)), ts, True, "ok")


def verify_sungrow_installation(
    *,
    entry_data: Mapping[str, Any],
    states_get: Callable[[str], Any],
    has_modbus_write_service: bool,
    modbus_hubs: Any = None,
) -> tuple[bool, str]:
    """Verify this entry matches the exclusive SH6.0RS + sungrow_sh6rs Modbus installation."""
    if not has_modbus_write_service:
        return False, "modbus_write_service_missing"
    if not isinstance(modbus_hubs, Mapping) or modbus_hubs.get(SUNGROW_MODBUS_HUB) is None:
        return False, "modbus_hub_missing"

    solar_ent = str(entry_data.get(CONF_SOLAR_POWER_ENTITY) or "")
    grid_ent = str(entry_data.get(CONF_GRID_POWER_ENTITY) or "")
    bat_pwr_ent = str(entry_data.get(CONF_BATTERY_POWER_ENTITY) or "")
    bat_soc_ent = str(entry_data.get(CONF_BATTERY_SOC_ENTITY) or "")
    if not (
        solar_ent.startswith("sensor.sungrow_modbus_")
        and grid_ent.startswith("sensor.sungrow_modbus_")
        and bat_pwr_ent.startswith("sensor.sungrow_modbus_")
        and bat_soc_ent == SUNGROW_USABLE_SOC_ENTITY
    ):
        return False, "unverified_entry_entities"

    dev_st = states_get(SUNGROW_DEVICE_TYPE_ENTITY)
    if dev_st is not None:
        dev_raw = str(getattr(dev_st, "state", "")).strip()
        if (
            dev_raw
            and dev_raw.lower() not in ("unknown", "unavailable", "none")
            and SUNGROW_INVERTER_MODEL.lower() not in dev_raw.lower()
        ):
            return False, "unexpected_inverter_model"

    for eid in (
        SUNGROW_MIN_SOC_ENTITY,
        SUNGROW_MAX_SOC_ENTITY,
        SUNGROW_SYSTEM_STATE_ENTITY,
        SUNGROW_USABLE_SOC_ENTITY,
    ):
        if states_get(eid) is None:
            return False, f"missing_{eid}"
    return True, "ok"


def read_sungrow_snapshot(
    *,
    entry_data: Mapping[str, Any],
    states_get: Callable[[str], Any],
    has_modbus_write_service: bool,
    now: datetime,
    fast_stale_seconds: int,
    modbus_hubs: Any = None,
) -> SungrowSnapshot:
    """Read and validate all Sungrow Modbus and delayed cloud physical SoC sensors."""
    verified, verify_reason = verify_sungrow_installation(
        entry_data=entry_data,
        states_get=states_get,
        has_modbus_write_service=has_modbus_write_service,
        modbus_hubs=modbus_hubs,
    )
    min_soc = _read_pct_sensor(states_get, SUNGROW_MIN_SOC_ENTITY, now, SUNGROW_SLOW_STALE_SECONDS)
    max_soc = _read_pct_sensor(states_get, SUNGROW_MAX_SOC_ENTITY, now, SUNGROW_SLOW_STALE_SECONDS)
    usable_soc = _read_pct_sensor(states_get, SUNGROW_USABLE_SOC_ENTITY, now, fast_stale_seconds)
    system_state = _read_system_state(
        states_get, SUNGROW_SYSTEM_STATE_ENTITY, now, SUNGROW_SLOW_STALE_SECONDS
    )
    physical_soc = _read_pct_sensor(
        states_get, SUNGROW_PHYSICAL_SOC_ENTITY, now, SUNGROW_CLOUD_STALE_SECONDS
    )
    emergency = (
        system_state.valid
        and system_state.value is not None
        and int(system_state.value) == SUNGROW_EMERGENCY_SYSTEM_STATE
    )
    return SungrowSnapshot(
        verified_installation=verified,
        verify_reason=verify_reason,
        min_soc=min_soc,
        max_soc=max_soc,
        usable_soc=usable_soc,
        system_state=system_state,
        physical_soc=physical_soc,
        emergency=emergency,
    )


@dataclass(frozen=True, slots=True)
class SungrowStepOutcome:
    """Result of one Sungrow protection evaluation step."""

    status: str
    should_write: bool = False
    event_type: str | None = None  # "verified_change" | "verify_failed" | "verify_timeout" | None
    event_detail: str | None = None
    failure_alert_message: str | None = None
    physical_low_active: bool = False
    external_change_detail: str | None = None


def invalid_sungrow_sensors(snap: SungrowSnapshot) -> list[str]:
    """Return human-readable reasons for any invalid or stale required Modbus sensor."""
    return [
        f"{r.entity_id} ({r.reason})"
        for r in (snap.min_soc, snap.max_soc, snap.usable_soc, snap.system_state)
        if not r.valid
    ]


def detect_sungrow_external_change(
    state: SungrowProtectionState, snap: SungrowSnapshot
) -> str | None:
    """Detect external changes to Min SoC (up or down, including >15%) once per transition."""
    if not snap.verified_installation or not snap.min_soc.valid or snap.min_soc.value is None:
        return None
    cur_min = snap.min_soc.value
    prev_known = state.last_known_min_soc
    if prev_known is None:
        state.last_known_min_soc = cur_min
        return None
    if abs(cur_min - prev_known) <= 1e-3:
        return None
    state.last_known_min_soc = cur_min
    if cur_min > prev_known:
        state.confirm_count = 0
        state.last_confirm_reported_at = None
    direction = "subido" if cur_min > prev_known else "bajado"
    reserve_note = (
        " (reserva superior respetada; no se baja)."
        if cur_min >= SUNGROW_MIN_SOC_TARGET_PCT
        else "."
    )
    msg = (
        f"Min SoC Sungrow ha {direction} externamente: "
        f"{prev_known:.1f}% -> {cur_min:.1f}%{reserve_note}"
    )
    state.last_external_change_summary = msg
    return msg


def evaluate_sungrow_protection(
    *,
    enabled: bool,
    snap: SungrowSnapshot,
    state: SungrowProtectionState,
    now: datetime,
    effective_mode: OperatingMode,
    in_boot_grace: bool,
    degraded: bool,
    safety_state: SafetyState | None = None,
) -> SungrowStepOutcome:
    """Evaluate Sungrow Min-SoC protection state machine without executing I/O."""
    state.prune_window(now)
    if not enabled:
        state.confirm_count = 0
        state.last_confirm_reported_at = None
        state.physical_low_active = False
        state.last_known_min_soc = None
        state.last_external_change_summary = None
        state.status = "disabled"
        return SungrowStepOutcome(status="disabled", physical_low_active=False)

    # Physical cloud SoC (delayed, never mixed with usable SoC or blocking Modbus).
    if snap.physical_soc.valid and snap.physical_soc.value is not None:
        if snap.physical_soc.value < SUNGROW_PHYSICAL_LOW_ON_PCT:
            state.physical_low_active = True
        elif snap.physical_soc.value >= SUNGROW_PHYSICAL_LOW_OFF_PCT:
            state.physical_low_active = False

    event_type: str | None = None
    event_detail: str | None = None

    # 1. Check post-write verification read if a write was recently dispatched.
    if state.pending_verify_since is not None:
        fresh_post_sample = (
            snap.min_soc.valid
            and snap.min_soc.last_reported is not None
            and (
                state.pre_write_reported_at is None
                or snap.min_soc.last_reported > state.pre_write_reported_at
            )
        )
        if fresh_post_sample and snap.min_soc.value is not None:
            prev_val = state.pre_write_min_soc
            state.pending_verify_since = None
            state.pre_write_reported_at = None
            state.pre_write_min_soc = None
            state.confirm_count = 0
            state.last_confirm_reported_at = None
            state.last_known_min_soc = snap.min_soc.value
            if snap.min_soc.value >= SUNGROW_MIN_SOC_TARGET_PCT:
                state.consecutive_failures = 0
                state.last_verified_at = now
                state.last_error = None
                prev_txt = f"{prev_val:.1f}%" if prev_val is not None else "<15%"
                summary = f"Min SoC elevado {prev_txt} -> {snap.min_soc.value:.1f}% y verificado"
                state.last_change_summary = summary
                state.status = "ok"
                return SungrowStepOutcome(
                    status="ok",
                    event_type="verified_change",
                    event_detail=summary,
                    physical_low_active=state.physical_low_active,
                )
            err = (
                f"Lectura posterior Min SoC={snap.min_soc.value:.1f}% "
                f"(esperado >= {SUNGROW_MIN_SOC_TARGET_PCT:.0f}%)"
            )
            state.consecutive_failures += 1
            state.last_error = err
            event_type = "verify_failed"
            event_detail = err
        elif (now - state.pending_verify_since).total_seconds() >= SUNGROW_VERIFY_TIMEOUT_SECONDS:
            state.pending_verify_since = None
            state.pre_write_reported_at = None
            state.pre_write_min_soc = None
            state.confirm_count = 0
            state.last_confirm_reported_at = None
            err = "Tiempo agotado esperando lectura posterior de Min SoC tras escritura Modbus"
            state.consecutive_failures += 1
            state.last_error = err
            event_type = "verify_timeout"
            event_detail = err
        else:
            state.status = "verifying"
            return SungrowStepOutcome(
                status="verifying",
                physical_low_active=state.physical_low_active,
            )

    # 2. Respect unverified installation.
    if not snap.verified_installation:
        state.confirm_count = 0
        state.last_confirm_reported_at = None
        state.status = "unverified"
        return SungrowStepOutcome(
            status="unverified",
            event_type=event_type,
            event_detail=event_detail,
            failure_alert_message=(
                f"Instalación SH6.0RS/sungrow_sh6rs no verificada ({snap.verify_reason})."
            ),
            physical_low_active=state.physical_low_active,
        )

    # 2b. Detect any external Min SoC change (rise >15%, drop, or any delta) once per change.
    external_change_detail = detect_sungrow_external_change(state, snap)

    # 3. Respect passive, manual, paused, boot grace, degraded, and non-NORMAL safety states.
    if (
        effective_mode
        in (
            OperatingMode.OBSERVING,
            OperatingMode.MANUAL_TOTAL,
            OperatingMode.PAUSED,
        )
        or in_boot_grace
    ):
        state.confirm_count = 0
        state.last_confirm_reported_at = None
        state.status = "paused_by_mode"
        return SungrowStepOutcome(
            status="paused_by_mode",
            event_type=event_type,
            event_detail=event_detail,
            failure_alert_message=event_detail,
            physical_low_active=state.physical_low_active,
            external_change_detail=external_change_detail,
        )
    if degraded or safety_state == SafetyState.DEGRADED:
        state.confirm_count = 0
        state.last_confirm_reported_at = None
        state.status = "degraded"
        return SungrowStepOutcome(
            status="degraded",
            event_type=event_type,
            event_detail=event_detail,
            failure_alert_message=event_detail,
            physical_low_active=state.physical_low_active,
            external_change_detail=external_change_detail,
        )
    if safety_state is not None and safety_state != SafetyState.NORMAL:
        state.confirm_count = 0
        state.last_confirm_reported_at = None
        blocked_status = (
            "paused_by_mode"
            if safety_state
            in (SafetyState.OBSERVING, SafetyState.MANUAL_TOTAL, SafetyState.BOOT_GRACE)
            else safety_state.value
        )
        state.status = blocked_status
        return SungrowStepOutcome(
            status=blocked_status,
            event_type=event_type,
            event_detail=event_detail,
            failure_alert_message=event_detail,
            physical_low_active=state.physical_low_active,
            external_change_detail=external_change_detail,
        )

    # 4. Validate freshness and ranges of all required Modbus sensors.
    invalid_sensors = invalid_sungrow_sensors(snap)
    if invalid_sensors:
        state.confirm_count = 0
        state.last_confirm_reported_at = None
        state.status = "sensor_invalid"
        return SungrowStepOutcome(
            status="sensor_invalid",
            event_type=event_type,
            event_detail=event_detail,
            failure_alert_message=(
                "Sensores Modbus Sungrow no válidos o caducados: " + ", ".join(invalid_sensors)
            ),
            physical_low_active=state.physical_low_active,
            external_change_detail=external_change_detail,
        )

    min_val = snap.min_soc.value
    max_val = snap.max_soc.value
    assert min_val is not None and max_val is not None

    if max_val < SUNGROW_MIN_SOC_TARGET_PCT or min_val > max_val:
        state.confirm_count = 0
        state.last_confirm_reported_at = None
        state.status = "range_blocked"
        return SungrowStepOutcome(
            status="range_blocked",
            event_type=event_type,
            event_detail=event_detail,
            failure_alert_message=(
                f"Rango inconsistente en batería Sungrow (min={min_val:.1f}%, max={max_val:.1f}%)."
            ),
            physical_low_active=state.physical_low_active,
            external_change_detail=external_change_detail,
        )

    # 5. Never lower Min SoC if already >= 15%.
    if min_val >= SUNGROW_MIN_SOC_TARGET_PCT:
        state.confirm_count = 0
        state.last_confirm_reported_at = None
        state.status = "ok"
        return SungrowStepOutcome(
            status="ok",
            event_type=event_type,
            event_detail=event_detail,
            failure_alert_message=event_detail,
            physical_low_active=state.physical_low_active,
            external_change_detail=external_change_detail,
        )

    # 6. Retry limits & cooldown persisted across restarts (anti-loop).
    if state.consecutive_failures >= SUNGROW_MAX_CONSECUTIVE_FAILURES:
        state.confirm_count = 0
        state.last_confirm_reported_at = None
        state.status = "locked_out"
        return SungrowStepOutcome(
            status="locked_out",
            event_type=event_type,
            event_detail=event_detail,
            failure_alert_message=(
                f"Protección Sungrow bloqueada tras {state.consecutive_failures} fallos "
                f"({state.last_error or 'error Modbus'}). Requiere revisión y reactivación admin."
            ),
            physical_low_active=state.physical_low_active,
            external_change_detail=external_change_detail,
        )

    if len(state.write_timestamps) >= SUNGROW_MAX_ATTEMPTS_IN_WINDOW:
        state.confirm_count = 0
        state.last_confirm_reported_at = None
        state.status = "retry_limit_reached"
        return SungrowStepOutcome(
            status="retry_limit_reached",
            event_type=event_type,
            event_detail=event_detail,
            failure_alert_message=(
                f"Límite diario de {SUNGROW_MAX_ATTEMPTS_IN_WINDOW} escrituras Modbus Sungrow "
                "alcanzado; escritura inhibida para evitar bucles."
            ),
            physical_low_active=state.physical_low_active,
            external_change_detail=external_change_detail,
        )

    if (
        state.last_write_at is not None
        and (now - state.last_write_at).total_seconds() < SUNGROW_WRITE_COOLDOWN_SECONDS
    ):
        state.status = "cooldown"
        return SungrowStepOutcome(
            status="cooldown",
            event_type=event_type,
            event_detail=event_detail,
            failure_alert_message=event_detail,
            physical_low_active=state.physical_low_active,
            external_change_detail=external_change_detail,
        )

    # 7. Multi-sample confirmation on strictly increasing last_reported timestamps.
    rep_ts = snap.min_soc.last_reported
    if rep_ts is not None and (
        state.last_confirm_reported_at is None or rep_ts > state.last_confirm_reported_at
    ):
        state.confirm_count += 1
        state.last_confirm_reported_at = rep_ts

    if state.confirm_count < SUNGROW_CONFIRM_SAMPLES:
        state.status = "confirming"
        return SungrowStepOutcome(
            status="confirming",
            event_type=event_type,
            event_detail=event_detail,
            failure_alert_message=event_detail,
            physical_low_active=state.physical_low_active,
            external_change_detail=external_change_detail,
        )

    state.status = "writing"
    return SungrowStepOutcome(
        status="writing",
        should_write=True,
        event_type=event_type,
        event_detail=event_detail,
        failure_alert_message=event_detail,
        physical_low_active=state.physical_low_active,
        external_change_detail=external_change_detail,
    )
