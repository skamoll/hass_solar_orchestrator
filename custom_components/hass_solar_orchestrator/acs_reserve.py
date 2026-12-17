"""Observational hot-water reserve report (phase 3 of docs/acs-predictivo.md).

Pure functions, no Home Assistant imports and no control outputs: the report only
*describes* what the current :class:`HeaterPlan` would do against the forecast
:class:`Draw` events. The reactive engine remains the only source of orders.

Physics (same one-node model as :mod:`heater_planner`)::

    C·dT/dt = P·u(t) − UA·(T − T_amb)        heating clamped at the thermostat T_max
    dT/dL_in = −(T − T_inlet) / V_eff        L_in: litres leaving the tank (= inlet litres)

``Draw.liters`` are flow-meter (inlet / tank) litres. Mixing at the tap to ``target_c``
gives ``dT/dL_mix = −(target − T_inlet) / V_eff``, so the reserve of *mixed* litres at
``target_c`` is ``V_eff·(T − target)/(target − T_inlet)``. Both quantities are reported
and never confused.

Draws are simulated chronologically on a 15-minute grid split at draw boundaries,
with the heater on exactly where the plan schedules it (solar or grid). The
plan's own hourly demand profile (``HeaterStep.demand_l``) is deliberately ignored so
consumption is never counted twice. All arithmetic runs in UTC (DST-safe); times are
reported in the timezone of ``now``.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

from .acs_demand import Draw
from .heater_planner import (
    HORIZON_HOURS,
    STATUS_DISABLED,
    STATUS_NO_DATA,
    STEP_MINUTES,
    HeaterModel,
    HeaterPlan,
)

STATUS_OK = "ok"
STATUS_INVALID = "invalid"

RISK_LOW = "low"
RISK_MEDIUM = "medium"
RISK_HIGH = "high"
RISK_UNKNOWN = "unknown"

CONF_HIGH = "high"
CONF_MEDIUM = "medium"
CONF_LOW = "low"

CAUSE_PLAN = "plan"  # physics allows it, the plan does not heat enough
CAUSE_RECOVERY = "recovery_time"  # not enough time at full power since the previous state
CAUSE_CEILING = "physical_ceiling"  # thermostat cut-off below the required temperature

# Uncertainty band (stratification, probe position, effective volume).
VEFF_LOW_FACTOR = 0.75
VEFF_HIGH_FACTOR = 1.25
PROBE_UNCERTAINTY_C = 1.0

THERMAL_CHANGE_C = 2.0
PLAN_STALE_MINUTES = 60.0
CAP_FLOOR_KWH_PER_C = 0.0201  # learner lower bound: capacity collapsed, see phase 1
TEMP_RANGE_C = (0.0, 100.0)
_EPS_C = 1e-6


# --------------------------------------------------------------------------- helpers


def _finite(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _utc(dt: Any) -> tuple[datetime | None, bool]:
    """Return ``(utc_datetime, was_naive)``; ``None`` if not a datetime."""
    if not isinstance(dt, datetime):
        return None, False
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=UTC), True
    return dt.astimezone(UTC), False


def _r(val: float | None, nd: int = 1) -> float | None:
    return None if val is None else round(val, nd)


def _model_problem(model: Any) -> str | None:
    if not isinstance(model, HeaterModel):
        return "model_missing"
    vals = {
        k: _finite(getattr(model, k, None))
        for k in ("power_w", "cap_kwh_per_c", "ua_w_per_k", "ambient_c", "inlet_c", "max_c")
    }
    vals["veff_l"] = _finite(model.veff_l)
    if any(v is None for v in vals.values()):
        return "model_not_finite"
    if vals["power_w"] <= 0 or vals["cap_kwh_per_c"] <= 0 or vals["veff_l"] <= 0:
        return "model_non_positive"
    if vals["ua_w_per_k"] < 0 or vals["max_c"] <= vals["inlet_c"]:
        return "model_inconsistent"
    return None


@dataclass(slots=True)
class _Physics:
    """Thermal arithmetic for one model variant (nominal or pessimistic)."""

    model: HeaterModel
    veff_l: float
    target_c: float

    @property
    def span(self) -> float:
        return self.target_c - self.model.inlet_c

    def mixed_l(self, temp: float) -> float:
        return max(0.0, self.veff_l * (temp - self.target_c) / self.span)

    def inlet_l(self, temp: float) -> float:
        if temp <= self.target_c:
            return 0.0
        return self.veff_l * math.log((temp - self.model.inlet_c) / self.span)

    def required_start_c(self, liters: float) -> float:
        """Tank temperature needed so a draw of ``liters`` ends at ``target_c``."""
        return self.model.inlet_c + self.span * math.exp(liters / self.veff_l)

    def mixed_needed_l(self, liters: float) -> float:
        """Mixed-litre reserve consumed by a draw that ends exactly at the target."""
        return self.veff_l * math.expm1(liters / self.veff_l)

    def step(self, temp: float, hours: float, heating: bool) -> float:
        m = self.model
        k = m.ua_w_per_k / (m.cap_kwh_per_c * 1000.0)
        if heating and temp < m.max_c:
            rate = m.power_w / 1000.0 / m.cap_kwh_per_c  # °C/h without losses
            if k > 0:
                t_inf = m.ambient_c + rate / k
                temp = t_inf + (temp - t_inf) * math.exp(-k * hours)
            else:
                temp += rate * hours
            return min(m.max_c, temp)
        return m.ambient_c + (temp - m.ambient_c) * math.exp(-k * hours)

    def draw(self, temp: float, liters: float) -> float:
        inlet = self.model.inlet_c
        if liters <= 0 or temp <= inlet:
            return temp
        return inlet + (temp - inlet) * math.exp(-liters / self.veff_l)

    def minutes_full_power(self, from_c: float, to_c: float) -> float | None:
        """Minutes at full power (with standby losses); ``None`` if unreachable."""
        if to_c <= from_c:
            return 0.0
        m = self.model
        if to_c > m.max_c + _EPS_C:
            return None
        rate = m.power_w / 1000.0 / m.cap_kwh_per_c
        k = m.ua_w_per_k / (m.cap_kwh_per_c * 1000.0)
        if k <= 0:
            return (to_c - from_c) / rate * 60.0
        t_inf = m.ambient_c + rate / k
        if to_c >= t_inf:
            return None
        return math.log((t_inf - from_c) / (t_inf - to_c)) / k * 60.0


@dataclass(slots=True)
class _DrawIn:
    start: datetime
    end: datetime
    liters: float  # litres inside the simulated window
    total_l: float
    in_progress: bool


@dataclass(slots=True)
class _DrawSim:
    temp_before: float | None = None
    temp_min: float | None = None
    temp_after: float | None = None
    recovered_at: datetime | None = None


@dataclass(slots=True)
class _SimResult:
    draws: list[_DrawSim] = field(default_factory=list)
    reaches_target_at: datetime | None = None
    end_temp: float = 0.0
    min_temp: float = 0.0


# --------------------------------------------------------------------------- inputs


def _clean_draws(
    draws: Iterable[Any] | None, now_utc: datetime, warn: list[str]
) -> tuple[list[_DrawIn], list[tuple[datetime, float]], int, bool]:
    """Upcoming draws, past draws ``(end, liters)``, discarded count, naive flag."""
    upcoming: list[_DrawIn] = []
    past: list[tuple[datetime, float]] = []
    seen: set[tuple[datetime, datetime, float]] = set()
    bad = 0
    naive_any = False
    for item in draws or ():
        start, n1 = _utc(getattr(item, "start", None))
        end, n2 = _utc(getattr(item, "end", None))
        liters = _finite(getattr(item, "liters", None))
        if start is None or end is None or liters is None or liters <= 0 or end < start:
            bad += 1
            continue
        naive_any = naive_any or n1 or n2
        key = (start, end, round(liters, 6))
        if key in seen:  # identical duplicate: never count the same draw twice
            continue
        seen.add(key)
        if end <= now_utc and not (start == end == now_utc):
            past.append((end, liters))
            continue
        if start < now_utc:
            frac = (end - now_utc) / (end - start)
            upcoming.append(_DrawIn(now_utc, end, liters * frac, liters, True))
        else:
            upcoming.append(_DrawIn(start, end, liters, liters, False))
    if bad:
        warn.append(f"Se descartaron {bad} extracciones con datos inválidos.")
    if naive_any:
        warn.append("Extracciones sin zona horaria: se interpretan en UTC.")
    upcoming.sort(key=lambda d: (d.start, d.end))
    return upcoming, past, bad, naive_any


def _plan_on_intervals(plan: HeaterPlan | None) -> tuple[list[tuple[datetime, datetime]], datetime]:
    """Heating intervals (UTC) scheduled by the plan and the plan's last covered instant."""
    out: list[tuple[datetime, datetime]] = []
    last = datetime.min.replace(tzinfo=UTC)
    for st in getattr(plan, "steps", None) or ():
        start, _ = _utc(getattr(st, "start", None))
        hours = _finite(getattr(st, "hours", None))
        if start is None or hours is None or hours <= 0:
            continue
        end = start + timedelta(hours=hours)
        last = max(last, end)
        if bool(getattr(st, "solar", False)) or bool(getattr(st, "grid", False)):
            out.append((start, end))
    out.sort()
    return out, last


# --------------------------------------------------------------------------- simulation


def _boundaries(now_utc: datetime, end_utc: datetime, extra: Iterable[datetime]) -> list[datetime]:
    pts = {now_utc, end_utc}
    grid = now_utc.replace(second=0, microsecond=0)
    grid -= timedelta(minutes=grid.minute % STEP_MINUTES)
    grid += timedelta(minutes=STEP_MINUTES)
    while grid < end_utc:
        pts.add(grid)
        grid += timedelta(minutes=STEP_MINUTES)
    pts.update(t for t in extra if now_utc < t < end_utc)
    return sorted(pts)


def _simulate(
    phy: _Physics,
    temp0: float,
    points: list[datetime],
    draws: list[_DrawIn],
    heating_at: Any,
) -> _SimResult:
    """Chronological simulation; ``heating_at(t)`` tells whether the heater runs in [t, …)."""
    res = _SimResult(draws=[_DrawSim() for _ in draws])
    temp = temp0
    res.min_temp = temp
    if temp >= phy.target_c:
        res.reaches_target_at = points[0]

    def apply_instant(at: datetime) -> None:
        nonlocal temp
        for i, d in enumerate(draws):
            if d.start == d.end == at:
                ds = res.draws[i]
                ds.temp_before = temp
                temp = phy.draw(temp, d.liters)
                ds.temp_min = ds.temp_after = temp

    apply_instant(points[0])
    for a, b in zip(points, points[1:], strict=False):
        for i, d in enumerate(draws):
            if d.start == a and d.end > d.start:
                res.draws[i].temp_before = temp
        hours = (b - a).total_seconds() / 3600.0
        temp = phy.step(temp, hours, heating_at(a))
        seg_l = 0.0
        active: list[int] = []
        for i, d in enumerate(draws):
            if d.end > d.start and d.start <= a and b <= d.end:
                seg_l += d.liters * (b - a) / (d.end - d.start)
                active.append(i)
        temp = phy.draw(temp, seg_l)
        for i in active:
            ds = res.draws[i]
            ds.temp_min = temp if ds.temp_min is None else min(ds.temp_min, temp)
            if draws[i].end == b:
                ds.temp_after = temp
        apply_instant(b)
        res.min_temp = min(res.min_temp, temp)
        if temp >= phy.target_c:
            if res.reaches_target_at is None:
                res.reaches_target_at = b
            for i, d in enumerate(draws):
                ds = res.draws[i]
                if ds.recovered_at is None and ds.temp_after is not None and d.end <= b:
                    ds.recovered_at = b
    res.end_temp = temp
    return res


# --------------------------------------------------------------------------- report


def _invalid(
    now: Any, status: str, reason: str, target: Any, temp: Any, model: Any
) -> dict[str, Any]:
    gen = now.isoformat() if isinstance(now, datetime) else None
    return {
        "status": status,
        "observational": True,
        "generated_at": gen,
        "reason": reason,
        "target_c": _finite(target),
        "temp_c": _finite(temp),
        "reserve": None,
        "demand": None,
        "deficit": None,
        "risk": RISK_UNKNOWN,
        "next_draw": None,
        "draws": [],
        "recovery": None,
        "all_draws_viable": None,
        "confidence": CONF_LOW,
        "confidence_reasons": [reason],
        "recalc_recommended": status == STATUS_NO_DATA,
        "recalc_reasons": [],
        "warnings": [],
        "summary": "Reserva de agua caliente desconocida: " + reason.replace("_", " ") + ".",
        "model": model.as_dict() if isinstance(model, HeaterModel) else None,
    }


def reserve_report(
    now: datetime,
    temp_c: float | None,
    model: HeaterModel,
    draws: Iterable[Draw] | None,
    plan: HeaterPlan | None,
    target_c: float = 38.0,
) -> dict[str, Any]:
    """JSON-serialisable, observational hot-water reserve report.

    ``now`` should be timezone-aware (naive is read as UTC). ``draws`` are the forecast
    (or in-progress) draws in inlet litres; past draws only feed the recalculation hint.
    ``plan`` is the current :func:`build_heater_plan` result; its heating steps are
    replayed as they are. Nothing here issues or alters any order.
    """
    now_utc, now_naive = _utc(now)
    if now_utc is None:
        return _invalid(now, STATUS_INVALID, "invalid_time", target_c, temp_c, model)
    problem = _model_problem(model)
    if problem:
        return _invalid(now, STATUS_INVALID, problem, target_c, temp_c, model)
    target = _finite(target_c)
    if target is None or target <= model.inlet_c:
        return _invalid(now, STATUS_INVALID, "invalid_target", target_c, temp_c, model)
    temp = _finite(temp_c)
    if temp is None or not TEMP_RANGE_C[0] <= temp <= TEMP_RANGE_C[1]:
        return _invalid(now, STATUS_NO_DATA, "temperature_unknown", target_c, temp_c, model)

    tz: tzinfo = now.tzinfo if not now_naive and now.tzinfo else UTC

    def iso(dt: datetime | None) -> str | None:
        return None if dt is None else dt.astimezone(tz).isoformat()

    warnings: list[str] = []
    conf_medium: list[str] = []
    conf_severe: list[str] = []
    recalc: list[str] = []
    if now_naive:
        warnings.append("Hora actual sin zona horaria: se interpreta en UTC.")
        conf_medium.append("naive_time")

    upcoming, past, bad, naive_draws = _clean_draws(draws, now_utc, warnings)
    if bad or naive_draws:
        conf_medium.append("draw_data_quality")

    end_utc = now_utc + timedelta(hours=HORIZON_HOURS)
    upcoming = [d for d in upcoming if d.start < end_utc]
    if upcoming:
        end_utc = max(end_utc, max(d.end for d in upcoming))

    # ---- plan
    on_intervals, plan_last = _plan_on_intervals(plan)
    if plan is None:
        conf_medium.append("no_plan")
        recalc.append("no_plan")
        warnings.append("Sin plan del termo: se simula sin calentamiento previsto.")
    else:
        if plan.status == STATUS_NO_DATA:
            recalc.append("data_recovered")
            conf_medium.append("plan_without_data")
        elif plan.status == STATUS_DISABLED:
            conf_medium.append("plan_disabled")
        gen_utc, _ = _utc(plan.generated_at)
        if gen_utc is not None:
            age_min = (now_utc - gen_utc).total_seconds() / 60.0
            if age_min > PLAN_STALE_MINUTES or age_min < -STEP_MINUTES:
                recalc.append("plan_stale")
                conf_medium.append("plan_stale")
            if any(gen_utc < end <= now_utc for end, _ in past) or any(
                d.in_progress for d in upcoming
            ):
                recalc.append("consumption")
        plan_temp = _finite(plan.temp_now_c)
        if plan_temp is not None and abs(plan_temp - temp) >= THERMAL_CHANGE_C:
            recalc.append("thermal_change")
            conf_medium.append("thermal_change")
        if plan.steps and plan_last < end_utc - timedelta(minutes=STEP_MINUTES):
            warnings.append("El plan no cubre todo el horizonte: después se supone apagado.")
            conf_medium.append("plan_horizon_short")
        pm = plan.model or {}
        for key, val in model.as_dict().items():
            pv = _finite(pm.get(key)) if hasattr(pm, "get") else None
            if pv is not None and abs(pv - val) > max(1e-3, abs(val) * 0.02):
                conf_medium.append("plan_model_mismatch")
                break
    if not upcoming:
        # No forecast: an empty draw list says nothing about coverage.
        conf_severe.append("no_demand_forecast")
    if model.cap_kwh_per_c <= CAP_FLOOR_KWH_PER_C:
        conf_severe.append("capacity_at_floor")
        warnings.append("Capacidad térmica en el mínimo: probable calibración contaminada.")
    if target > model.max_c - 0.5:
        warnings.append(
            f"El termostato corta a {model.max_c:.1f} °C: el objetivo de {target:.1f} °C "
            "queda en el techo físico."
        )
    if temp > model.max_c + PROBE_UNCERTAINTY_C:
        warnings.append("La sonda supera el corte del termostato aprendido.")
        conf_medium.append("probe_above_cutoff")

    def plan_heating(at: datetime) -> bool:
        return any(s <= at < e for s, e in on_intervals)

    extra = [t for s, e in on_intervals for t in (s, e)]
    extra += [t for d in upcoming for t in (d.start, d.end)]
    points = _boundaries(now_utc, end_utc, extra)

    nominal = _Physics(model, model.veff_l, target)
    pessim = _Physics(model, model.veff_l * VEFF_LOW_FACTOR, target)
    optim = _Physics(model, model.veff_l * VEFF_HIGH_FACTOR, target)
    sim = _simulate(nominal, temp, points, upcoming, plan_heating)
    sim_p = _simulate(pessim, temp - PROBE_UNCERTAINTY_C, points, upcoming, plan_heating)
    sim_best = _simulate(nominal, temp, points, upcoming, lambda _at: True)

    # ---- per draw
    rows: list[dict[str, Any]] = []
    raw_after: list[float] = []
    raw_req: list[float] = []
    prev_end = now_utc
    prev_best_temp = temp
    tot_def_mixed = tot_def_inlet = tot_in = tot_mixed_needed = 0.0
    any_ceiling = False
    for i, d in enumerate(upcoming):
        s, sp, sb = sim.draws[i], sim_p.draws[i], sim_best.draws[i]
        before = s.temp_before if s.temp_before is not None else temp
        low = s.temp_min if s.temp_min is not None else before
        covered = low >= target - _EPS_C
        covered_p = (sp.temp_min if sp.temp_min is not None else -math.inf) >= target - _EPS_C
        best_low = sb.temp_min if sb.temp_min is not None else -math.inf
        viable = best_low >= target - _EPS_C
        req = nominal.required_start_c(d.liters)
        ceiling = req > model.max_c + _EPS_C
        any_ceiling = any_ceiling or ceiling
        need = nominal.minutes_full_power(prev_best_temp, req)
        gap = (d.start - prev_end).total_seconds() / 60.0
        def_mixed = def_inlet = 0.0
        cause = None
        if not covered:
            def_mixed = nominal.veff_l * (target - low) * math.exp(d.liters / nominal.veff_l)
            def_mixed /= nominal.span
            def_inlet = max(0.0, d.liters - min(d.liters, nominal.inlet_l(before)))
            cause = CAUSE_CEILING if ceiling else (CAUSE_PLAN if viable else CAUSE_RECOVERY)
        mixed_needed = nominal.mixed_needed_l(d.liters)
        tot_def_mixed += def_mixed
        tot_def_inlet += def_inlet
        tot_in += d.liters
        tot_mixed_needed += mixed_needed
        after = s.temp_after if s.temp_after is not None else low
        raw_after.append(after)
        raw_req.append(req)
        rows.append(
            {
                "start": iso(d.start),
                "end": iso(d.end),
                "in_progress": d.in_progress,
                "inlet_l": _r(d.liters),
                "total_inlet_l": _r(d.total_l),
                "mixed_needed_l": _r(mixed_needed),
                "temp_before_c": _r(before, 2),
                "temp_after_c": _r(after, 2),
                "required_start_c": _r(req, 2),
                "covered": covered,
                "covered_pessimistic": covered_p,
                "physically_viable": viable,
                "deficit_mixed_l": _r(def_mixed),
                "deficit_inlet_l": _r(def_inlet),
                "deficit_cause": cause,
                "gap_min": _r(gap),
                "full_power_min_needed": _r(need),
                "recovery_full_power_min": _r(nominal.minutes_full_power(after, target)),
                "plan_recovered_at": iso(s.recovered_at),
            }
        )
        prev_end = d.end
        prev_best_temp = sb.temp_after if sb.temp_after is not None else prev_best_temp

    # Preparation (≠ recovery to target): full-power minutes from the state left by
    # this draw up to the start temperature the next draw requires.
    for i, row in enumerate(rows):
        prep = None
        if i + 1 < len(rows):
            prep = nominal.minutes_full_power(raw_after[i], raw_req[i + 1])
        row["prep_next_full_power_min"] = _r(prep)

    # ---- risk
    if not rows:
        risk = RISK_UNKNOWN
    elif not rows[0]["covered"]:
        risk = RISK_HIGH
    elif not rows[0]["covered_pessimistic"] or any(not r["covered"] for r in rows[1:]):
        risk = RISK_MEDIUM
    else:
        risk = RISK_LOW

    # ---- confidence
    conf_reasons = list(dict.fromkeys(conf_severe + conf_medium))
    if conf_severe or len(set(conf_medium)) >= 2:
        confidence = CONF_LOW
    elif conf_medium:
        confidence = CONF_MEDIUM
    else:
        confidence = CONF_HIGH

    reserve = {
        "mixed_l": _r(nominal.mixed_l(temp)),
        "mixed_l_low": _r(pessim.mixed_l(temp - PROBE_UNCERTAINTY_C)),
        "mixed_l_high": _r(optim.mixed_l(temp + PROBE_UNCERTAINTY_C)),
        "inlet_l": _r(nominal.inlet_l(temp)),
        "ceiling_mixed_l": _r(nominal.mixed_l(model.max_c)),
        "end_of_horizon_mixed_l": _r(nominal.mixed_l(sim.end_temp)),
        "min_temp_c": _r(sim.min_temp, 2),
    }
    recovery = {
        "to_target_min_full_power": _r(nominal.minutes_full_power(temp, target)),
        "plan_reaches_target_at": iso(sim.reaches_target_at),
        "target_reachable": nominal.minutes_full_power(model.inlet_c, target) is not None,
    }
    next_draw = rows[0] if rows else None
    recalc = list(dict.fromkeys(recalc))

    parts = [
        f"Reserva ≈ {reserve['mixed_l']:.0f} L a {target:.0f} °C "
        f"({reserve['mixed_l_low']:.0f}–{reserve['mixed_l_high']:.0f})"
    ]
    if next_draw:
        start_local = upcoming[0].start.astimezone(tz)
        mark = "cubierta" if next_draw["covered"] else f"déficit ≈ {next_draw['deficit_mixed_l']} L"
        parts.append(f"próxima {start_local:%H:%M} ~{next_draw['inlet_l']:.0f} L {mark}")
    else:
        parts.append("sin previsión de consumo")
    parts.append(f"riesgo {risk}")
    if any_ceiling:
        parts.append("el corte del termostato impide cubrir alguna extracción")

    return {
        "status": STATUS_OK,
        "observational": True,
        "generated_at": iso(now_utc),
        "target_c": round(target, 2),
        "temp_c": round(temp, 2),
        "horizon_end": iso(end_utc),
        "reserve": reserve,
        "demand": {
            "draws": len(rows),
            "inlet_l": round(tot_in, 1),
            "mixed_needed_l": round(tot_mixed_needed, 1),
        },
        "deficit": {
            "mixed_l": round(tot_def_mixed, 1),
            "inlet_l": round(tot_def_inlet, 1),
            "draws_uncovered": sum(1 for r in rows if not r["covered"]),
            "physical_ceiling": any_ceiling,
        },
        "risk": risk,
        "next_draw": next_draw,
        "draws": rows,
        "recovery": recovery,
        # Unknown (not True) without forecast draws: all([]) would claim viability.
        "all_draws_viable": all(r["physically_viable"] for r in rows) if rows else None,
        "confidence": confidence,
        "confidence_reasons": conf_reasons,
        "recalc_recommended": bool(recalc),
        "recalc_reasons": recalc,
        "warnings": warnings,
        "summary": " · ".join(parts),
        "model": model.as_dict(),
    }
