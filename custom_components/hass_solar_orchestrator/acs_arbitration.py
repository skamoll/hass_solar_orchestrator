"""Observational relay-ownership arbitration for the water heater (ACS).

Pure recommendation, no Home Assistant imports, no calls and no control outputs. The
reactive engine stays the only source of orders. Ownership comes only from explicit
runtime flags (``heater_solar_owned`` / ``heater_comfort_owned``, overrides): a relay
that is on, even drawing power, never transfers ownership by itself. Taking control is
blocked whenever the data it would rely on is missing or stale.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from .const import (
    DEFAULT_STALE_TIMEOUT_SECONDS,
    HEATER_IDLE_ACTIVE_MIN_W,
    HEATER_IDLE_THRESHOLD_W,
    SHOWER_FLOW_THRESHOLD_L_MIN,
)

POWER_MAX_AGE_S = 120.0  # same freshness the engine requires to declare thermostat idle
TEMP_MAX_AGE_S = 600.0
FLOW_MAX_AGE_S = 120.0
MARGIN_MAX_AGE_S = float(DEFAULT_STALE_TIMEOUT_SECONDS)
RESERVE_MAX_AGE_S = 3600.0
SOC_MAX_AGE_S = float(DEFAULT_STALE_TIMEOUT_SECONDS)
TAKE_MARGIN_W = 300.0  # headroom required above the heater nominal power

OWNER_SOLAR = "solar"
OWNER_COMFORT = "comfort"
OWNER_MANUAL = "manual"
OWNER_EXTERNAL = "external"  # explicit external-override window detected by the engine
OWNER_UNOWNED_ON = "unowned_on"  # relay on, nobody claims it
OWNER_NONE = "none"
OWNER_UNKNOWN = "unknown"
_OURS = (OWNER_SOLAR, OWNER_COMFORT)

REC_OBSERVE = "observe"
REC_HOLD = "hold"
REC_TAKE = "take"
REC_RELEASE = "release"

_HARD = ("quarantine", "manual", "external_override", "relay_unknown")
_RISK_TAKE = ("high", "medium")


@dataclass(frozen=True, slots=True)
class ArbitrationInput:
    """Current readings and engine state; times are sample instants (aware)."""

    now: datetime
    relay_on: bool = False
    relay_available: bool = True
    power_w: float | None = None
    power_at: datetime | None = None
    temp_c: float | None = None
    temp_at: datetime | None = None
    flow_l_min: float | None = None
    flow_at: datetime | None = None
    solar_owned: bool = False
    comfort_owned: bool = False
    thermostat_idle: bool = False
    shower_veto_active: bool = False
    quarantined: bool = False
    manual_override: str | None = None  # "on" | "off" | None
    manual_until: datetime | None = None
    manual_total_until: datetime | None = None
    external_override_until: datetime | None = None
    reserve_risk: str | None = None
    reserve_at: datetime | None = None
    headroom_w: float | None = None
    headroom_at: datetime | None = None
    nominal_w: float = 1040.0
    battery_soc: float | None = None
    soc_at: datetime | None = None
    battery_low_reserve: bool | None = None  # DispatchPlan flag; None = unknown


@dataclass(frozen=True, slots=True)
class Arbitration:
    """Advisory result; never an order."""

    owner: str
    activity: str
    draw_active: bool
    recommendation: str
    reason: str
    blockers: tuple[str, ...]
    takeover_allowed: bool
    observational: bool = True

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["blockers"] = list(self.blockers)
        return out


# --------------------------------------------------------------------------- helpers


def _fresh(now: datetime, at: datetime | None, max_age_s: float) -> bool:
    """Real sample within age; future, missing or naive/aware-mixed marks are not fresh."""
    if at is None:
        return False
    try:
        age = (now - at).total_seconds()
    except TypeError:
        return False
    return 0.0 <= age <= max_age_s


def _valid(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return math.isfinite(value)
    return True


def _stale(now: datetime, value: Any, at: datetime | None, max_age_s: float) -> bool:
    return not _valid(value) or not _fresh(now, at, max_age_s)


def _until(now: datetime, until: datetime | None) -> bool:
    return until is not None and now < until


def _manual(inp: ArbitrationInput) -> bool:
    if _until(inp.now, inp.manual_total_until):
        return True
    if inp.manual_override not in ("on", "off"):
        return False
    return inp.manual_until is None or inp.now < inp.manual_until


def _power(inp: ArbitrationInput) -> float | None:
    if _stale(inp.now, inp.power_w, inp.power_at, POWER_MAX_AGE_S):
        return None
    return inp.power_w


def _flow(inp: ArbitrationInput) -> float | None:
    if _stale(inp.now, inp.flow_l_min, inp.flow_at, FLOW_MAX_AGE_S):
        return None
    return inp.flow_l_min


def _battery_blockers(inp: ArbitrationInput) -> tuple[tuple[str, bool], ...]:
    return (
        ("battery_low_reserve", inp.battery_low_reserve is True),
        ("battery_reserve_unknown", inp.battery_low_reserve is None),
        ("stale_soc", _stale(inp.now, inp.battery_soc, inp.soc_at, SOC_MAX_AGE_S)),
    )


# --------------------------------------------------------------------------- facts


def owner_of(inp: ArbitrationInput) -> str:
    """Owner from explicit evidence only; relay and power never transfer ownership."""
    if _manual(inp):
        return OWNER_MANUAL
    if _until(inp.now, inp.external_override_until):
        return OWNER_EXTERNAL
    if inp.comfort_owned:
        return OWNER_COMFORT
    if inp.solar_owned:
        return OWNER_SOLAR
    if not inp.relay_available:
        return OWNER_UNKNOWN
    return OWNER_UNOWNED_ON if inp.relay_on else OWNER_NONE


def activity_of(inp: ArbitrationInput) -> str:
    """Physical state of the element; stale power is unknown, never idle or zero."""
    if not inp.relay_available:
        return "unknown"
    if not inp.relay_on:
        return "off"
    pwr = _power(inp)
    if pwr is None:
        return "power_unknown"
    if inp.thermostat_idle and pwr < HEATER_IDLE_ACTIVE_MIN_W:
        return "thermostat_idle"
    if pwr >= HEATER_IDLE_ACTIVE_MIN_W:
        return "heating"
    return "low_power" if pwr < HEATER_IDLE_THRESHOLD_W else "partial"


def draw_active(inp: ArbitrationInput) -> bool:
    if inp.shower_veto_active:
        return True
    flow = _flow(inp)
    return flow is not None and flow >= SHOWER_FLOW_THRESHOLD_L_MIN


def blockers_of(inp: ArbitrationInput) -> tuple[str, ...]:
    """Everything that forbids taking control, tightest first."""
    now = inp.now
    checks = (
        ("quarantine", inp.quarantined),
        ("manual", _manual(inp)),
        ("external_override", _until(now, inp.external_override_until)),
        ("relay_unknown", not inp.relay_available),
        ("shower_veto", inp.shower_veto_active),
        ("draw_active", draw_active(inp)),
        ("stale_flow", _flow(inp) is None),
        ("stale_power", inp.relay_on and _power(inp) is None),
        ("stale_temperature", _stale(now, inp.temp_c, inp.temp_at, TEMP_MAX_AGE_S)),
        ("stale_reserve", _stale(now, inp.reserve_risk, inp.reserve_at, RESERVE_MAX_AGE_S)),
        ("stale_margin", _stale(now, inp.headroom_w, inp.headroom_at, MARGIN_MAX_AGE_S)),
        ("invalid_nominal", not _valid(inp.nominal_w) or inp.nominal_w <= 0),
        *_battery_blockers(inp),
    )
    return tuple(name for name, hit in checks if hit)


# --------------------------------------------------------------------------- decision


def _decide_owned(inp: ArbitrationInput, act: str, blk: tuple[str, ...]) -> tuple[str, str]:
    if not inp.relay_on:
        return REC_HOLD, "owned_relay_off"  # discrepancy: no transfer is inferred
    hard = [b for b in blk if b in _HARD]
    if hard:
        return REC_HOLD, hard[0]
    # The ICP limit outranks the shower veto and the reserve, as in the engine.
    if "stale_margin" not in blk and (inp.headroom_w or 0.0) < 0:
        return REC_RELEASE, "margin_deficit"
    if inp.shower_veto_active:
        return REC_HOLD, "shower_veto"
    if act == "thermostat_idle":
        return REC_HOLD, "thermostat_idle"
    return REC_HOLD, "owned_running"


def _decide_free(inp: ArbitrationInput, blk: tuple[str, ...]) -> tuple[str, str]:
    if blk:
        return REC_OBSERVE, blk[0]
    if inp.reserve_risk not in _RISK_TAKE:
        return REC_OBSERVE, "reserve_ok" if inp.reserve_risk == "low" else "reserve_unknown"
    if (inp.headroom_w or 0.0) < inp.nominal_w + TAKE_MARGIN_W:
        return REC_OBSERVE, "margin_insufficient"
    return REC_TAKE, "reserve_risk"


def recommend(inp: ArbitrationInput) -> Arbitration:
    """Observational recommendation of who should own the heater relay."""
    owner = owner_of(inp)
    act = activity_of(inp)
    blk = blockers_of(inp)
    if owner in _OURS:
        rec, reason = _decide_owned(inp, act, blk)
    elif owner == OWNER_NONE:
        rec, reason = _decide_free(inp, blk)
    else:
        rec, reason = REC_OBSERVE, owner  # manual, external, unowned_on or unknown
    return Arbitration(
        owner=owner,
        activity=act,
        draw_active=draw_active(inp),
        recommendation=rec,
        reason=reason,
        blockers=blk,
        takeover_allowed=rec == REC_TAKE,
    )


# --------------------------------------------------------------------------- adapter


def _reserve_fields(reserve: Any) -> tuple[str | None, datetime | None]:
    if not hasattr(reserve, "get") or reserve.get("status") != "ok":
        return None, None
    try:
        at = datetime.fromisoformat(str(reserve.get("generated_at")))
    except ValueError:
        return None, None
    return reserve.get("risk"), at


def from_runtime(
    snapshot: Any,
    state: Any,
    config: Any,
    reserve: Any = None,
    headroom_w: float | None = None,
    *,
    temp_at: datetime | None = None,
    flow_at: datetime | None = None,
    plan: Any = None,
) -> ArbitrationInput:
    """Build the input from EnergySnapshot, OrchestratorState and OrchestratorConfig.

    The snapshot carries no sample time for temperature or flow, so ``temp_at`` and
    ``flow_at`` must be the real sensor update instants; without them the reading is
    treated as stale (blocks takeover, flow never counts as a draw). Power keeps its
    own sample time. ``reserve`` is a :func:`reserve_report` dict and ``headroom_w``
    the dispatch ICP headroom, sampled with the inverter telemetry. When the engine's
    ``DispatchPlan`` is given, its veto, idle flag, headroom and house battery reserve
    flag are reused verbatim; without it the battery reserve is unknown (blocks take).
    """
    now = snapshot.now
    risk, reserve_at = _reserve_fields(reserve)
    veto = _until(now, state.shower_veto_until)
    idle = bool(state.heater_thermostat_idle)
    low_reserve: bool | None = None
    if plan is not None:
        veto = bool(plan.shower_veto_active)
        idle = bool(plan.heater_thermostat_idle)
        headroom_w = plan.icp_headroom_w
        low_reserve = bool(plan.battery_low_reserve)
    return ArbitrationInput(
        now=now,
        relay_on=bool(snapshot.heater_on),
        relay_available=bool(snapshot.heater_switch_available),
        power_w=snapshot.heater_power_w,
        power_at=snapshot.heater_power_sample_time,
        temp_c=snapshot.heater_temp_c,
        temp_at=temp_at,
        flow_l_min=snapshot.heater_flow_l_min,
        flow_at=flow_at,
        solar_owned=bool(state.heater_solar_owned),
        comfort_owned=bool(state.heater_comfort_owned),
        thermostat_idle=idle,
        shower_veto_active=veto,
        quarantined=bool(state.heater_quarantined),
        manual_override=config.heater_override,
        manual_until=config.heater_override_until,
        manual_total_until=config.manual_total_until,
        external_override_until=state.heater_external_override_until,
        reserve_risk=risk,
        reserve_at=reserve_at,
        headroom_w=headroom_w,
        headroom_at=snapshot.local_sample_time,
        nominal_w=float(config.heater_nominal_w),
        battery_soc=snapshot.battery_soc,
        soc_at=snapshot.battery_soc_sample_time,
        battery_low_reserve=low_reserve,
    )
