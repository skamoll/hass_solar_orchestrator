"""Water-heater thermal model, online learner and comfort planner.

Pure functions, no Home Assistant imports.

Model (one well-mixed node, validated on a 120 L electric storage heater):

    C·dT/dt = P·u(t) − UA·(T − T_amb) − draws

* heating:  ΔT = P[kW]·Δt[h] / C[kWh/K], clamped at the thermostat cut-off T_max
* standby:  T ← T_amb + (T − T_amb)·exp(−UA/C · Δt)
* draws:    T ← T − L/V_eff · (T − T_inlet)

The planner guarantees ``T ≥ comfort`` at every comfort time with the cheapest
energy: free solar surplus first (filling up to the solar target), then grid
steps chosen by price (latest first on ties, to minimise standby losses).
It only *recommends*; the reactive engine keeps every electrical safety guard.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any

STEP_MINUTES = 15
HORIZON_HOURS = 24
COMFORT_MARGIN_C = 1.0
DEFAULT_GRID_PRICE = 0.25  # €/kWh assumed for steps with unknown tariff

STATUS_DISABLED = "disabled"
STATUS_NO_DATA = "no_data"
STATUS_OK = "ok"  # comfort met without grid
STATUS_GRID = "grid_planned"  # comfort met with planned grid heating
STATUS_AT_RISK = "at_risk"  # a comfort time cannot be met

_LOGGER = logging.getLogger(__name__)

LEARNER_SCHEMA_VERSION = 2
MIN_CYCLE_COVERAGE = 0.98  # share of a cycle (heating + settle) with power AND temperature

# Why a heating cycle was not used as a calibration sample.
REJECT_COVERAGE = "insufficient_coverage"
REJECT_GAP = "gap"  # observations interrupted (restart, stalled coordinator)
REJECT_FLOW_UNKNOWN = "unknown_flow"
REJECT_DRAW = "draw_during_cycle"
REJECT_REHEAT = "reheated_before_peak"  # heating resumed while the peak settled
REJECT_SMALL = "too_small"
REJECT_OUT_OF_RANGE = "out_of_physical_range"  # kWh/°C outside the capacity bounds

# Calibration status exposed in HeaterLearner.as_dict().
CALIBRATION_UNCALIBRATED = "uncalibrated"
CALIBRATION_LEARNING = "learning"
CALIBRATION_OK = "calibrated"
CALIBRATION_INSUFFICIENT = "insufficient_coverage"


# --------------------------------------------------------------------------- model

DEFAULT_CAP_KWH_PER_C = 0.104


@dataclass(slots=True)
class HeaterModel:
    """Learned thermal parameters (defaults: measured on a 120 L electric heater)."""

    power_w: float = 1070.0
    cap_kwh_per_c: float = DEFAULT_CAP_KWH_PER_C
    ua_w_per_k: float = 2.56
    ambient_c: float = 23.0
    inlet_c: float = 16.0
    max_c: float = 48.4
    veff_l: float = 80.0

    @property
    def k_per_h(self) -> float:
        return self.ua_w_per_k / (self.cap_kwh_per_c * 1000.0)

    def minutes_to_heat(self, from_c: float, to_c: float) -> float:
        if to_c <= from_c:
            return 0.0
        return (to_c - from_c) * self.cap_kwh_per_c / (self.power_w / 1000.0) * 60.0

    def as_dict(self) -> dict[str, float]:
        return {
            "power_w": round(self.power_w, 1),
            "cap_kwh_per_c": round(self.cap_kwh_per_c, 4),
            "ua_w_per_k": round(self.ua_w_per_k, 3),
            "ambient_c": round(self.ambient_c, 2),
            "inlet_c": round(self.inlet_c, 2),
            "max_c": round(self.max_c, 2),
            "veff_l": round(self.veff_l, 1),
        }


_BOUNDS: dict[str, tuple[float, float]] = {
    "power_w": (300.0, 6000.0),
    "cap_kwh_per_c": (0.02, 0.5),
    "ua_w_per_k": (0.3, 15.0),
    "ambient_c": (0.0, 35.0),
    "inlet_c": (2.0, 30.0),
    "max_c": (30.0, 80.0),
    "veff_l": (20.0, 400.0),
}


# One or two cycles far from the reference are more likely a bad reading than a different tank.
CAP_TRUST_SAMPLES = 3
CAP_MAX_DEVIATION = 0.35  # against the reference
CAP_AGREEMENT = 0.20  # between cycles


def _learned_cap(samples: Sequence[float], reference: float) -> float | None:
    """Median capacity; until enough cycles agree, outliers against ``reference`` are ignored."""
    middle = median(samples)
    usable = [x for x in samples if abs(x / middle - 1.0) <= CAP_AGREEMENT]
    if len(usable) < max(CAP_TRUST_SAMPLES, len(samples) / 2):
        usable = [x for x in samples if abs(x / reference - 1.0) <= CAP_MAX_DEVIATION]
    return _clamp("cap_kwh_per_c", median(usable)) if usable else None


def _clamp(key: str, value: float) -> float:
    lo, hi = _BOUNDS[key]
    return min(hi, max(lo, value))


@dataclass(slots=True)
class HeaterLearner:
    """Online, robust (median-of-recent) estimation of the heater model and demand.

    Feed one sample per coordinator tick with :meth:`observe`.
    """

    model: HeaterModel = field(default_factory=HeaterModel)
    demand_l_by_hour: dict[int, float] = field(default_factory=dict)
    c_samples: list[float] = field(default_factory=list)
    k_samples: list[float] = field(default_factory=list)
    cutoff_samples: list[float] = field(default_factory=list)
    reference_cap: float = DEFAULT_CAP_KWH_PER_C  # configured or built-in, never learned
    # calibration diagnostics (persisted)
    cap_source: str = "default"  # learned | stored | configured | default
    last_cycle: dict[str, Any] | None = None
    rejected_cycles: dict[str, int] = field(default_factory=dict)
    discarded: list[dict[str, Any]] = field(default_factory=list)
    # transient state (not persisted)
    _last_t: datetime | None = None
    _cycle: dict[str, Any] | None = None
    _post: dict[str, Any] | None = None
    _idle: dict[str, Any] | None = None
    _hour: datetime | None = None
    _hour_l: float = 0.0
    _hour_cov_s: float = 0.0

    HEAT_W = 500.0
    IDLE_W = 20.0
    MAX_SAMPLES = 10
    MAX_TICK_S = 120.0
    SETTLE_S = 300.0

    def observe(
        self,
        now: datetime,
        temp_c: float | None,
        power_w: float | None,
        flow_l_min: float | None,
        switch_on: bool,
    ) -> None:
        """One coordinator tick. ``None`` means unknown/stale, never zero.

        A capacity sample only counts energy actually observed over a temperature rise
        actually observed: cycles whose power/temperature coverage is below
        ``MIN_CYCLE_COVERAGE``, interrupted by a gap, with unknown flow, with draws or
        reheated before the peak settled, or with an implausible kWh/°C ratio, are
        rejected without touching the model (see ``last_cycle``).
        """
        raw_dt = 0.0 if self._last_t is None else (now - self._last_t).total_seconds()
        gap = self._last_t is not None and not 0.0 <= raw_dt <= self.MAX_TICK_S
        self._last_t = now
        dt_s = raw_dt if 0.0 < raw_dt <= self.MAX_TICK_S else 0.0
        flow = max(0.0, flow_l_min or 0.0)
        self._observe_demand(now, flow if flow_l_min is not None else None, dt_s)
        if gap:  # unseen time: energy and peak of the running cycle are unknown
            self._reject(now, self._cycle or self._post, REJECT_GAP)
            self._cycle = self._post = None
        known = temp_c is not None and power_w is not None
        segment = self._cycle or self._post
        if segment is not None and dt_s > 0:
            segment["total_s"] += dt_s
            if known:
                segment["covered_s"] += dt_s
            if flow_l_min is None:
                segment["flow_unknown"] = True
            else:
                segment["flow_l"] += flow * dt_s / 60
        if temp_c is None or power_w is None:
            self._idle = None
            if self._cycle is not None and dt_s > 0:
                # Provisional: kept only if the next known sample is still heating.
                self._cycle["pending_kwh"] += self._cycle["last_w"] * dt_s / 3_600_000
                self._cycle["last_known"] = False
            if self._post is not None:
                self._post["thermostat"] = self._post["thermostat"] and switch_on
            return
        heating = power_w > self.HEAT_W
        if heating:
            m = self.model
            m.power_w = _clamp("power_w", m.power_w + 0.05 * (power_w - m.power_w))

        # --- heating cycles -> C and thermostat cut-off
        if heating:
            if self._cycle is None:
                if self._post is not None:
                    self._reject(now, self._post, REJECT_REHEAT)
                self._cycle = {
                    "t0": temp_c,
                    "kwh": 0.0,
                    "flow_l": 0.0,
                    "total_s": 0.0,
                    "covered_s": 0.0,
                    "flow_unknown": False,
                    "pending_kwh": 0.0,
                }
                self._post = None
            else:
                self._cycle["kwh"] += self._cycle["pending_kwh"] + power_w * dt_s / 3_600_000
                self._cycle["pending_kwh"] = 0.0
            self._cycle["last_w"] = power_w
            self._cycle["last_known"] = True
        elif self._cycle is not None:
            # Sensor lags the element: track the peak for 5 minutes after it stops.
            # The stop is only located if the previous sample was known and heating.
            clean_end = bool(self._cycle.get("last_known"))
            self._post = {
                **self._cycle,
                "end": now,
                "peak": temp_c,
                "clean_end": clean_end,
                "thermostat": switch_on and clean_end,
            }
            self._cycle = None
        if self._post is not None and not heating:
            self._post["peak"] = max(self._post["peak"], temp_c)
            # Relay off at any point while settling: maybe an external stop, not a cut-off.
            self._post["thermostat"] = self._post["thermostat"] and switch_on
            if (now - self._post["end"]).total_seconds() >= self.SETTLE_S:
                self._finish_cycle(self._post)
                self._post = None

        # --- idle decay -> UA (and ambient)
        idle = power_w < self.IDLE_W and flow < 0.05 and self._cycle is None
        if not idle:
            self._finish_idle()
            return
        if self._idle is None:
            self._idle = {"start": now, "t_first": None, "t0": None}
            return
        elapsed = (now - self._idle["start"]).total_seconds()
        if elapsed < 1200:  # let sensor and water settle after heating/draws
            return
        if self._idle["t0"] is None:
            self._idle["t0"] = temp_c
            self._idle["t_first"] = now
        self._idle["t_last"] = temp_c
        self._idle["now"] = now
        if elapsed >= 12 * 3600 and temp_c < 30.0:
            m = self.model
            m.ambient_c = _clamp("ambient_c", m.ambient_c + 0.001 * (temp_c - m.ambient_c))

    @staticmethod
    def _coverage(cyc: Mapping[str, Any]) -> float:
        total = float(cyc.get("total_s", 0.0))
        return float(cyc.get("covered_s", 0.0)) / total if total > 0 else 0.0

    def _cycle_problem(self, cyc: Mapping[str, Any]) -> str | None:
        if cyc.get("flow_unknown"):
            return REJECT_FLOW_UNKNOWN
        if self._coverage(cyc) < MIN_CYCLE_COVERAGE:
            return REJECT_COVERAGE
        if float(cyc["flow_l"]) >= 2.0:
            return REJECT_DRAW
        return None

    def _record(
        self, now: datetime, cyc: Mapping[str, Any] | None, reason: str | None, **extra: Any
    ) -> None:
        if cyc is None:
            return
        self.last_cycle = {
            "at": now.isoformat(),
            "accepted": reason is None,
            "reason": reason,
            "coverage": round(self._coverage(cyc), 3),
            "kwh": round(float(cyc.get("kwh", 0.0)), 4),
            **extra,
        }
        if reason is not None:
            self.rejected_cycles[reason] = self.rejected_cycles.get(reason, 0) + 1

    def _reject(self, now: datetime, cyc: Mapping[str, Any] | None, reason: str) -> None:
        self._record(now, cyc, reason)

    def _finish_cycle(self, cyc: Mapping[str, Any]) -> None:
        end = cyc["end"]
        d_t = float(cyc["peak"]) - float(cyc["t0"])
        problem = self._cycle_problem(cyc)
        if problem is None and not (d_t > 3.0 and cyc["kwh"] > 0.1):
            problem = REJECT_SMALL
        extra: dict[str, Any] = {"delta_c": round(d_t, 2)}
        if problem is None:
            ratio = float(cyc["kwh"]) / d_t
            lo, hi = _BOUNDS["cap_kwh_per_c"]
            if not lo <= ratio <= hi:
                # Never learn (nor clamp into) an implausible capacity: keep the model.
                problem = REJECT_OUT_OF_RANGE
                extra["cap_kwh_per_c"] = round(ratio, 5)
        self._record(end, cyc, problem, **extra)
        if problem is None:
            self._push(self.c_samples, cyc["kwh"] / d_t)
            cap = _learned_cap(self.c_samples, self.reference_cap)
            if cap is not None:
                self.model.cap_kwh_per_c = cap
                self.cap_source = "learned"
        if (
            problem != REJECT_OUT_OF_RANGE
            and self._cycle_problem(cyc) is None
            and cyc.get("clean_end", True)
            and cyc["thermostat"]
            and float(cyc["peak"]) > 30.0
        ):
            self._push(self.cutoff_samples, float(cyc["peak"]))
            self.model.max_c = _clamp("max_c", median(self.cutoff_samples))

    def _finish_idle(self) -> None:
        idle, self._idle = self._idle, None
        if not idle or idle.get("t0") is None or "now" not in idle:
            return
        hours = (idle["now"] - idle["t_first"]).total_seconds() / 3600
        t0, t1, amb = float(idle["t0"]), float(idle["t_last"]), self.model.ambient_c
        if hours < 3.0 or t0 < 34.0 or t1 - amb < 2.0 or t0 <= t1:
            return
        k = math.log((t0 - amb) / (t1 - amb)) / hours
        ua = k * self.model.cap_kwh_per_c * 1000.0
        if 0.0 < ua < 20.0:
            self._push(self.k_samples, ua)
            self.model.ua_w_per_k = _clamp("ua_w_per_k", median(self.k_samples))

    def _observe_demand(self, now: datetime, flow: float | None, dt_s: float) -> None:
        hour = now.replace(minute=0, second=0, microsecond=0)
        if self._hour is not None and hour != self._hour:
            if self._hour_cov_s >= 2700:
                litres = self._hour_l * 3600.0 / self._hour_cov_s
                h = self._hour.hour
                prev = self.demand_l_by_hour.get(h)
                self.demand_l_by_hour[h] = litres if prev is None else prev + 0.15 * (litres - prev)
            self._hour_l = self._hour_cov_s = 0.0
        self._hour = hour
        if flow is not None and dt_s > 0:
            self._hour_l += flow * dt_s / 60
            self._hour_cov_s += dt_s

    def _push(self, bucket: list[float], value: float) -> None:
        bucket.append(value)
        del bucket[: -self.MAX_SAMPLES]

    # calibration status -------------------------------------------------------
    @property
    def cap_confidence(self) -> str:
        n = len(self.c_samples) if self.cap_source == "learned" else 0
        return "high" if n >= 5 else "medium" if n >= 3 else "low"

    @property
    def calibration_status(self) -> str:
        if self.last_cycle and self.last_cycle.get("reason") == REJECT_COVERAGE:
            return CALIBRATION_INSUFFICIENT
        if self.cap_source != "learned" or not self.c_samples:
            return CALIBRATION_UNCALIBRATED
        return CALIBRATION_OK if len(self.c_samples) >= 3 else CALIBRATION_LEARNING

    # persistence --------------------------------------------------------------
    def as_dict(self) -> dict[str, Any]:
        return {
            "version": LEARNER_SCHEMA_VERSION,
            "model": self.model.as_dict(),
            "demand_l_by_hour": {str(h): round(v, 2) for h, v in self.demand_l_by_hour.items()},
            "c_samples": [round(x, 5) for x in self.c_samples],
            "k_samples": [round(x, 4) for x in self.k_samples],
            "cutoff_samples": [round(x, 2) for x in self.cutoff_samples],
            "calibration": {
                "status": self.calibration_status,
                "cap_source": self.cap_source,
                "cap_confidence": self.cap_confidence,
                "min_coverage": MIN_CYCLE_COVERAGE,
                "last_cycle": None if self.last_cycle is None else dict(self.last_cycle),
                "rejected_cycles": dict(self.rejected_cycles),
                "discarded": [dict(d) for d in self.discarded],
            },
        }

    @classmethod
    def from_dict(
        cls, raw: Mapping[str, Any] | None, defaults: HeaterModel | None = None
    ) -> HeaterLearner:
        """Restore, sanitising incompatible history idempotently.

        Capacity samples outside the physical bounds (left by the partial-energy bias)
        are dropped, and so is a stored capacity pinned at a bound without valid samples;
        UA samples derived from that capacity go too. Fallback: ``defaults`` (configured)
        or the built-in model, with low confidence. Valid calibrations are kept.
        """
        fallback = replace(defaults) if defaults is not None else HeaterModel()
        fallback_source = "configured" if defaults is not None else "default"
        learner = cls(
            model=replace(fallback),
            cap_source=fallback_source,
            reference_cap=fallback.cap_kwh_per_c,
        )
        if not isinstance(raw, Mapping):
            return learner
        model_raw = raw.get("model")
        raw_cap: float | None = None
        if isinstance(model_raw, Mapping):
            for key in _BOUNDS:
                val = _num(model_raw.get(key))
                if val is not None:
                    setattr(learner.model, key, _clamp(key, val))
            raw_cap = _num(model_raw.get("cap_kwh_per_c"))
        demand = raw.get("demand_l_by_hour")
        if isinstance(demand, Mapping):
            for k, v in demand.items():
                h, val = _int(k), _num(v)
                if h is not None and 0 <= h <= 23 and val is not None and 0 <= val < 2000:
                    learner.demand_l_by_hour[h] = val
        for key in ("c_samples", "k_samples", "cutoff_samples"):
            vals = raw.get(key)
            if isinstance(vals, list):
                clean = [x for x in (_num(v) for v in vals) if x is not None]
                setattr(learner, key, clean[-cls.MAX_SAMPLES :])
        learner._restore_diagnostics(raw.get("calibration"))
        learner._sanitise(raw_cap, fallback, fallback_source)
        return learner

    def _restore_diagnostics(self, raw: Any) -> None:
        if not isinstance(raw, Mapping):
            return
        last = raw.get("last_cycle")
        if isinstance(last, Mapping):
            self.last_cycle = {
                k: v
                for k, v in last.items()
                if isinstance(k, str) and (v is None or isinstance(v, str | bool | int | float))
            }
        rejected = raw.get("rejected_cycles")
        if isinstance(rejected, Mapping):
            for k, v in rejected.items():
                n = _int(v)
                if isinstance(k, str) and n is not None and n >= 0:
                    self.rejected_cycles[k] = n
        discarded = raw.get("discarded")
        if isinstance(discarded, list):
            for d in discarded:
                if isinstance(d, Mapping) and isinstance(d.get("key"), str):
                    self._note_discard(
                        d["key"],
                        str(d.get("reason", "")),
                        [x for x in (_num(v) for v in d.get("values") or []) if x is not None],
                        log=False,
                    )
        source = raw.get("cap_source")
        if source in ("learned", "stored", "configured", "default", "history"):
            self.cap_source = source

    def _note_discard(
        self, key: str, reason: str, values: Sequence[float], *, log: bool = True
    ) -> None:
        entry = {"key": key, "reason": reason, "values": [round(v, 5) for v in values][:10]}
        if entry in self.discarded:
            return
        self.discarded.append(entry)
        del self.discarded[: -self.MAX_SAMPLES]
        if log:
            _LOGGER.warning("Heater learner: discarded %s (%s): %s", key, reason, entry["values"])

    def _sanitise(self, raw_cap: float | None, fallback: HeaterModel, source: str) -> None:
        lo, hi = _BOUNDS["cap_kwh_per_c"]
        valid = [x for x in self.c_samples if lo <= x <= hi]
        bad = [x for x in self.c_samples if not lo <= x <= hi]
        self.c_samples = valid
        contaminated = bool(bad)
        if bad:
            self._note_discard("c_samples", "out_of_physical_range", bad)
        pinned = (
            raw_cap is not None
            and not valid
            and (raw_cap <= lo or raw_cap >= hi)
            and not math.isclose(raw_cap, fallback.cap_kwh_per_c)
        )
        if pinned:
            contaminated = True
            self._note_discard("cap_kwh_per_c", "pinned_at_bound_without_samples", [raw_cap])
        cap = _learned_cap(valid, self.reference_cap) if valid else None
        if cap is not None:
            self.model.cap_kwh_per_c = cap
            self.cap_source = "learned"
        elif valid and (raw_cap is None or math.isclose(raw_cap, median(valid), rel_tol=0.01)):
            # The stored capacity came from the outlier itself.
            self.model.cap_kwh_per_c = fallback.cap_kwh_per_c
            self.cap_source = source
        elif contaminated:
            self.model.cap_kwh_per_c = fallback.cap_kwh_per_c
            self.cap_source = source
        elif self.cap_source == "learned":
            self.cap_source = "stored" if raw_cap is not None else source
        if contaminated:
            # UA = k·C was computed with the discarded capacity.
            if self.k_samples:
                self._note_discard(
                    "k_samples", "derived_from_discarded_capacity", list(self.k_samples)
                )
            self.k_samples = []
            self.model.ua_w_per_k = fallback.ua_w_per_k
        self.k_samples = [x for x in self.k_samples if 0.0 < x < 20.0]
        self.cutoff_samples = [x for x in self.cutoff_samples if 30.0 <= x <= 80.0]


# --------------------------------------------------------------------------- plan


@dataclass(frozen=True, slots=True)
class ComfortWindow:
    at: datetime
    target_c: float
    predicted_c: float
    met: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "at": self.at.isoformat(),
            "target_c": round(self.target_c, 1),
            "predicted_c": round(self.predicted_c, 1),
            "met": self.met,
        }


@dataclass(frozen=True, slots=True)
class HeaterStep:
    start: datetime
    hours: float
    solar: bool
    grid: bool
    temp_end_c: float
    demand_l: float
    price_eur_kwh: float | None
    surplus_w: float


@dataclass(frozen=True, slots=True)
class HeaterPlan:
    generated_at: datetime
    status: str
    summary: str
    temp_now_c: float | None = None
    steps: tuple[HeaterStep, ...] = ()
    windows: tuple[ComfortWindow, ...] = ()
    solar_kwh: float = 0.0
    grid_kwh: float = 0.0
    est_grid_cost_eur: float = 0.0
    model: Mapping[str, float] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()

    def step_at(self, now: datetime) -> HeaterStep | None:
        for step in self.steps:
            if step.start <= now < step.start + timedelta(hours=step.hours):
                return step
        return None

    def grid_heat_now(self, now: datetime) -> bool:
        step = self.step_at(now)
        return bool(step and step.grid)

    def next_window(self) -> ComfortWindow | None:
        return self.windows[0] if self.windows else None

    def hourly(self) -> list[dict[str, Any]]:
        """Aggregate the 15-min steps into hourly slots for the UI."""
        out: dict[datetime, dict[str, Any]] = {}
        for s in self.steps:
            key = s.start.replace(minute=0, second=0, microsecond=0)
            row = out.setdefault(
                key,
                {
                    "start": key.isoformat(),
                    "solar_kwh": 0.0,
                    "grid_kwh": 0.0,
                    "temp_end_c": s.temp_end_c,
                    "demand_l": 0.0,
                    "price_eur_kwh": s.price_eur_kwh,
                    "surplus_w": 0.0,
                    "fraction": 0.0,
                },
            )
            energy = self.model.get("power_w", 1070.0) / 1000.0 * s.hours
            row["solar_kwh"] += energy if s.solar else 0.0
            row["grid_kwh"] += energy if s.grid else 0.0
            row["temp_end_c"] = s.temp_end_c
            row["demand_l"] += s.demand_l
            row["surplus_w"] = max(row["surplus_w"], s.surplus_w)
            row["fraction"] += s.hours
        for row in out.values():
            for key in ("solar_kwh", "grid_kwh", "demand_l", "fraction"):
                row[key] = round(row[key], 3)
            row["temp_end_c"] = round(row["temp_end_c"], 1)
        return list(out.values())

    def as_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "status": self.status,
            "summary": self.summary,
            "temp_now_c": None if self.temp_now_c is None else round(self.temp_now_c, 1),
            "solar_kwh": round(self.solar_kwh, 2),
            "grid_kwh": round(self.grid_kwh, 2),
            "est_grid_cost_eur": round(self.est_grid_cost_eur, 2),
            "windows": [w.as_dict() for w in self.windows],
            "slots": self.hourly(),
            "model": dict(self.model),
            "warnings": list(self.warnings),
        }


_DAY_CODES = "LMXJVSD"  # lunes..domingo (Python weekday 0..6)
_SPEC_RE = re.compile(
    r"^(?:(?P<days>[LMXJVSD]+)\s+)?(?P<h>\d{1,2}):(?P<m>\d{2})(?:@(?P<t>\d{2}(?:[.,]\d)?))?$"
)


@dataclass(frozen=True, slots=True, order=True)
class ComfortSpec:
    """A hot-water need: HH:MM, optionally only some weekdays and with its own temperature."""

    hour: int
    minute: int
    days: tuple[int, ...] = ()  # empty = every day
    temp_c: float | None = None  # None = the global comfort temperature

    def applies_to(self, weekday: int) -> bool:
        return not self.days or weekday in self.days

    def __str__(self) -> str:
        days = "".join(_DAY_CODES[d] for d in self.days)
        temp = "" if self.temp_c is None else f"@{self.temp_c:g}"
        return f"{days + ' ' if days else ''}{self.hour:02d}:{self.minute:02d}{temp}"


def parse_comfort_times(raw: str | Sequence[str] | None) -> tuple[ComfortSpec, ...]:
    """Parse comfort needs; invalid items are ignored.

    ``'07:00, 20:00, LX 17:00@45'`` -> daily 07:00 and 20:00 at the global temperature,
    plus Monday and Wednesday (L, X) 17:00 at 45 °C. Days: L M X J V S D.
    """
    if raw is None:
        return ()
    items = re.split(r"[,;]", raw) if isinstance(raw, str) else list(raw)
    out: set[ComfortSpec] = set()
    for item in items:
        m = _SPEC_RE.match(str(item).strip().upper())
        if not m:
            continue
        hh, mm = int(m["h"]), int(m["m"])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            continue
        days = tuple(sorted({_DAY_CODES.index(c) for c in m["days"]})) if m["days"] else ()
        temp = float(m["t"].replace(",", ".")) if m["t"] else None
        if temp is not None and not 30.0 <= temp <= 75.0:
            continue
        out.add(ComfortSpec(hh, mm, () if len(days) == 7 else days, temp))
    return tuple(sorted(out))


_SCHEDULE_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_TEMP_KEYS = ("temperatura", "temperature", "temp", "temp_c")


def specs_from_schedule(schedule: Mapping[str, Any] | None) -> tuple[ComfortSpec, ...]:
    """Comfort needs from a Home Assistant ``schedule`` helper (``schedule.get_schedule``).

    Each block means "hot water from its start time on that weekday"; an optional block
    datum ``temperatura`` (or ``temperature``/``temp``) sets its own temperature.
    """
    if not isinstance(schedule, Mapping):
        return ()
    out: set[ComfortSpec] = set()
    for weekday, day in enumerate(_SCHEDULE_DAYS):
        blocks = schedule.get(day)
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if not isinstance(block, Mapping):
                continue
            start = str(block.get("from", ""))
            try:
                hh, mm = (int(x) for x in start.split(":")[:2])
            except ValueError:
                continue
            if not (0 <= hh <= 23 and 0 <= mm <= 59):
                continue
            data = block.get("data") if isinstance(block.get("data"), Mapping) else {}
            temp = next((_num(data[k]) for k in _TEMP_KEYS if k in data), None)
            if temp is not None and not 30.0 <= temp <= 75.0:
                temp = None
            out.add(ComfortSpec(hh, mm, (weekday,), temp))
    return tuple(sorted(out))


def format_comfort_times(specs: Sequence[ComfortSpec]) -> str:
    """Compact text: same time and temperature on several days are merged.

    ``L 07:00, M 07:00, … D 07:00, L 19:00@45, X 19:00@45`` -> ``07:00, LX 19:00@45``.
    """
    groups: dict[tuple[int, int, float | None], set[int]] = {}
    for spec in specs:
        days = groups.setdefault((spec.hour, spec.minute, spec.temp_c), set())
        days.update(spec.days or range(7))
    merged = [
        ComfortSpec(hh, mm, () if len(days) == 7 else tuple(sorted(days)), temp)
        for (hh, mm, temp), days in groups.items()
    ]
    return ", ".join(str(s) for s in sorted(merged))


def build_heater_plan(
    now: datetime,
    *,
    enabled: bool,
    temp_c: float | None,
    model: HeaterModel,
    comfort_times: Sequence[ComfortSpec],
    comfort_temp_c: float,
    solar_target_c: float,
    surplus_w_by_hour: Mapping[datetime, float],
    price_by_hour: Mapping[datetime, float],
    demand_l_by_hour: Mapping[int, float],
    base_load_w_by_hour: Mapping[int, float],
    import_limit_w: float | None,
    max_grid_price_eur: float | None = None,
    ev_grid_w_by_hour: Mapping[datetime, float] | None = None,
) -> HeaterPlan:
    """Cheapest schedule that keeps the water at ``comfort_temp_c`` at every comfort time.

    ``now`` must be timezone-aware local time; series keys are local hour starts.
    ``surplus_w_by_hour`` is the PV surplus left for the heater (after house base load
    and the EV plan), as average W over each hour.
    """
    mdl = model.as_dict()
    if not enabled:
        return HeaterPlan(now, STATUS_DISABLED, "Garantía de agua caliente desactivada.", model=mdl)
    if temp_c is None:
        return HeaterPlan(
            now, STATUS_NO_DATA, "Temperatura del termo desconocida: sin plan.", model=mdl
        )
    tz = now.tzinfo or UTC
    solar_cap_c = min(solar_target_c, model.max_c)
    cap_c = model.max_c - 0.5
    warnings_list: list[str] = []
    wanted = [comfort_temp_c, *(c.temp_c for c in comfort_times if c.temp_c is not None)]
    if max(wanted) > cap_c:
        warnings_list.append(
            f"El termostato del termo corta a {model.max_c:.1f} °C: el confort se limita a "
            f"{cap_c:.1f} °C."
        )

    # ---- step grid (real time, DST-safe), first step partial up to the next boundary
    now_utc = now.astimezone(UTC)
    end_utc = now_utc + timedelta(hours=HORIZON_HOURS)
    starts: list[datetime] = [now_utc]
    boundary = now_utc.replace(second=0, microsecond=0)
    boundary -= timedelta(minutes=boundary.minute % STEP_MINUTES)
    boundary += timedelta(minutes=STEP_MINUTES)
    while boundary < end_utc:
        starts.append(boundary)
        boundary += timedelta(minutes=STEP_MINUTES)
    n = len(starts)
    hours = [
        ((starts[i + 1] if i + 1 < n else end_utc) - starts[i]).total_seconds() / 3600
        for i in range(n)
    ]
    local = [s.astimezone(tz) for s in starts]
    hour_keys = [ls.replace(minute=0, second=0, microsecond=0) for ls in local]
    surplus = [float(surplus_w_by_hour.get(k, 0.0)) for k in hour_keys]
    prices = [price_by_hour.get(k) for k in hour_keys]
    demand = [float(demand_l_by_hour.get(ls.hour, 0.0)) * hours[i] for i, ls in enumerate(local)]
    base_w = [float(base_load_w_by_hour.get(ls.hour, 400.0)) for ls in local]
    ev_grid_w = [float((ev_grid_w_by_hour or {}).get(k, 0.0)) for k in hour_keys]
    p_kw = model.power_w / 1000.0
    decay = [math.exp(-model.k_per_h * h) for h in hours]

    # ---- comfort windows inside the horizon: index of the step that starts at/after it
    windows: list[tuple[datetime, int, float]] = []
    day0 = now.astimezone(tz).date()
    for day_offset in (0, 1):
        day = day0 + timedelta(days=day_offset)
        for spec in comfort_times:
            if not spec.applies_to(day.weekday()):
                continue
            naive = datetime.combine(day, datetime.min.time())
            at = naive.replace(hour=spec.hour, minute=spec.minute, tzinfo=tz)
            at = at.astimezone(UTC).astimezone(tz)
            if not now < at <= end_utc:
                continue
            idx = next((i for i, s in enumerate(starts) if s >= at.astimezone(UTC)), n)
            target = min(spec.temp_c if spec.temp_c is not None else comfort_temp_c, cap_c)
            windows.append((at, idx, target))
    windows.sort()

    solar = [False] * n
    grid = [False] * n

    def simulate(with_solar: bool = True) -> list[float]:
        """Temperature at the END of each step (``with_solar=False``: the sun fails)."""
        temps: list[float] = []
        t = temp_c
        for i in range(n):
            if (with_solar and solar[i]) or grid[i]:
                t = min(model.max_c, t + p_kw * hours[i] / model.cap_kwh_per_c)
            t = model.ambient_c + (t - model.ambient_c) * decay[i]
            if demand[i] > 0:
                t -= demand[i] / model.veff_l * max(0.0, t - model.inlet_c)
            temps.append(t)
        return temps

    def temp_at(idx: int, temps: list[float]) -> float:
        """Temperature at the start of step ``idx`` (== end of the previous one)."""
        return temp_c if idx == 0 else temps[idx - 1]

    # 1) Free solar: heat whenever the surplus covers the element, up to the solar cap.
    t = temp_c
    for i in range(n):
        if surplus[i] >= model.power_w * 0.9 and t < solar_cap_c - 0.5:
            solar[i] = True
            t = min(model.max_c, t + p_kw * hours[i] / model.cap_kwh_per_c)
        t = model.ambient_c + (t - model.ambient_c) * decay[i]
        if demand[i] > 0:
            t -= demand[i] / model.veff_l * max(0.0, t - model.inlet_c)

    # 2) Grid backup per comfort window, planned AS IF THE SUN FAILED (a forecast is not
    #    energy): cheapest step first, latest on ties. Search first only after the last
    #    forecast solar step before the window, so the sun gets its chance and the
    #    engine (which heats only below target) uses the grid just if the sun fell short.
    temps = simulate(with_solar=False)
    unusable: set[int] = set()

    def _eligible(i: int) -> bool:
        return (
            not grid[i]
            and i not in unusable
            and (
                import_limit_w is None or base_w[i] + ev_grid_w[i] + model.power_w <= import_limit_w
            )
            and (max_grid_price_eur is None or prices[i] is None or prices[i] <= max_grid_price_eur)
        )

    for _at, w_idx, comfort_c in windows:
        last_solar = max((i for i in range(w_idx) if solar[i]), default=-1)
        for first in dict.fromkeys((last_solar + 1, 0)):
            for _ in range(n):
                if temp_at(w_idx, temps) >= comfort_c + COMFORT_MARGIN_C or w_idx == 0:
                    break
                candidates = [i for i in range(first, w_idx) if _eligible(i)]
                if not candidates:
                    break
                best = min(
                    candidates,
                    key=lambda i: (
                        prices[i] if prices[i] is not None else DEFAULT_GRID_PRICE,
                        -i,
                    ),
                )
                before = temp_at(w_idx, temps)
                grid[best] = True
                temps = simulate(with_solar=False)
                if temp_at(w_idx, temps) <= before + 1e-6:
                    grid[best] = False  # thermostat-capped: no gain, never pick it again
                    unusable.add(best)
                    temps = simulate(with_solar=False)

    guaranteed = temps
    temps = simulate(with_solar=True)  # expected trajectory, shown to the user

    comfort_windows = tuple(
        ComfortWindow(
            at=at,
            target_c=target,
            predicted_c=temp_at(idx, temps),
            met=temp_at(idx, guaranteed) >= target - 0.05,
        )
        for at, idx, target in windows
    )
    steps = tuple(
        HeaterStep(
            start=local[i],
            hours=hours[i],
            solar=solar[i],
            grid=grid[i],
            temp_end_c=temps[i],
            demand_l=demand[i],
            price_eur_kwh=prices[i],
            surplus_w=surplus[i],
        )
        for i in range(n)
    )
    solar_kwh = sum(p_kw * hours[i] for i in range(n) if solar[i])
    # Upper bound: backup steps run only if the water is still below target then.
    grid_kwh = sum(p_kw * hours[i] for i in range(n) if grid[i] and not solar[i])
    cost = sum(
        p_kw * hours[i] * (prices[i] if prices[i] is not None else DEFAULT_GRID_PRICE)
        for i in range(n)
        if grid[i] and not solar[i]
    )
    if any(prices[i] is None for i in range(n) if grid[i]):
        warnings_list.append(
            f"Hay horas de red sin precio conocido (se estiman a {DEFAULT_GRID_PRICE:.2f} €/kWh)."
        )
    if not comfort_times:
        warnings_list.append("No hay horas de confort configuradas: solo se usará el sol.")

    if any(not w.met for w in comfort_windows):
        status = STATUS_AT_RISK
    elif grid_kwh > 0:
        status = STATUS_GRID
    else:
        status = STATUS_OK
    summary = _summary(status, temp_c, comfort_windows, steps, solar_kwh, grid_kwh, cost)
    return HeaterPlan(
        generated_at=now,
        status=status,
        summary=summary,
        temp_now_c=temp_c,
        steps=steps,
        windows=comfort_windows,
        solar_kwh=solar_kwh,
        grid_kwh=grid_kwh,
        est_grid_cost_eur=cost,
        model=mdl,
        warnings=tuple(warnings_list),
    )


def _ranges(steps: Sequence[HeaterStep], attr: str) -> str:
    """'12:00–14:30, 05:15–06:00' for consecutive steps with ``attr`` True."""
    out: list[str] = []
    start: datetime | None = None
    end: datetime | None = None
    for s in steps:
        if getattr(s, attr):
            if start is None:
                start = s.start
            end = s.start + timedelta(hours=s.hours)
        elif start is not None and end is not None:
            out.append(f"{start:%H:%M}–{end:%H:%M}")
            start = end = None
    if start is not None and end is not None:
        out.append(f"{start:%H:%M}–{end:%H:%M}")
    return ", ".join(out)


def _summary(
    status: str,
    temp_c: float,
    windows: Sequence[ComfortWindow],
    steps: Sequence[HeaterStep],
    solar_kwh: float,
    grid_kwh: float,
    cost: float,
) -> str:
    parts = [f"Agua a {temp_c:.1f} °C"]
    if windows:
        w = windows[0]
        mark = "✅" if w.met else "⚠️"
        parts.append(f"{w.at:%H:%M} → {w.predicted_c:.1f} °C {mark}")
    if solar_kwh > 0.05:
        parts.append(f"sol {_ranges(steps, 'solar')}")
    if grid_kwh > 0.05:
        parts.append(
            f"red de respaldo {_ranges(steps, 'grid')} (máx. {grid_kwh:.1f} kWh, ~{cost:.2f} €)"
        )
    if status == STATUS_AT_RISK:
        parts.append("no se puede garantizar alguna hora de confort")
    return " · ".join(parts)


def _num(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _int(raw: Any) -> int | None:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None
