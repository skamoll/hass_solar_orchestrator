"""Read-only hourly planner (shadow mode).

Pure functions, no Home Assistant imports. The planner NEVER actuates anything: it
produces an explainable 24 h recommendation for the EV commitment (target SoC by a
deadline) from an hourly PV forecast, hourly prices and a learned house base load.
The coordinator records the recommendation and later compares it against what
really happened (EV energy delivered, PV produced), so the plan's accuracy can be
measured before it is ever allowed to drive actuators.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

PLAN_HORIZON_HOURS = 24
DEFAULT_BASE_LOAD_W = 400.0
DEFAULT_CHARGE_EFFICIENCY = 0.90

STATUS_NOT_CONNECTED = "not_connected"
STATUS_UNKNOWN_SOC = "unknown_soc"
STATUS_REACHED = "reached"
STATUS_SOLAR_ONLY = "solar_only"
STATUS_SOLAR_PLUS_GRID = "solar_plus_grid"
STATUS_AT_RISK = "at_risk"
STATUS_NO_DATA = "no_data"


# --------------------------------------------------------------------------- models


@dataclass(frozen=True, slots=True)
class PlanSlot:
    """One hour (or the partial first/last hour) of the plan."""

    start: datetime
    fraction: float  # portion of the hour inside [now, deadline]
    pv_kwh: float | None
    base_load_kwh: float
    price_eur_kwh: float | None
    ev_solar_kwh: float = 0.0
    ev_grid_kwh: float = 0.0

    @property
    def ev_kwh(self) -> float:
        return self.ev_solar_kwh + self.ev_grid_kwh

    def as_dict(self) -> dict[str, Any]:
        return {
            "start": self.start.isoformat(),
            "fraction": round(self.fraction, 3),
            "pv_kwh": None if self.pv_kwh is None else round(self.pv_kwh, 3),
            "base_load_kwh": round(self.base_load_kwh, 3),
            "price_eur_kwh": None if self.price_eur_kwh is None else round(self.price_eur_kwh, 5),
            "ev_solar_kwh": round(self.ev_solar_kwh, 3),
            "ev_grid_kwh": round(self.ev_grid_kwh, 3),
        }


@dataclass(frozen=True, slots=True)
class HourlyPlan:
    """Explainable, read-only EV plan."""

    generated_at: datetime
    deadline: datetime | None
    status: str
    summary: str
    energy_needed_kwh: float = 0.0  # at the wall (includes charging losses)
    solar_kwh: float = 0.0
    grid_kwh: float = 0.0
    shortfall_kwh: float = 0.0
    est_grid_cost_eur: float | None = None
    pv_coverage: float = 0.0  # share of slots with PV forecast data
    price_coverage: float = 0.0  # share of slots with price data
    slots: tuple[PlanSlot, ...] = ()
    assumptions: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def planned_ev_kwh_for_hour(self, hour_start: datetime) -> float | None:
        for slot in self.slots:
            if slot.start == hour_start:
                return slot.ev_kwh
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "deadline": self.deadline.isoformat() if self.deadline else None,
            "status": self.status,
            "summary": self.summary,
            "energy_needed_kwh": round(self.energy_needed_kwh, 2),
            "solar_kwh": round(self.solar_kwh, 2),
            "grid_kwh": round(self.grid_kwh, 2),
            "shortfall_kwh": round(self.shortfall_kwh, 2),
            "est_grid_cost_eur": (
                None if self.est_grid_cost_eur is None else round(self.est_grid_cost_eur, 2)
            ),
            "pv_coverage": round(self.pv_coverage, 2),
            "price_coverage": round(self.price_coverage, 2),
            "slots": [s.as_dict() for s in self.slots],
            "assumptions": list(self.assumptions),
            "warnings": list(self.warnings),
        }


@dataclass(slots=True)
class HourOutcome:
    """Shadow comparison of one closed hour: what the plan said vs what happened."""

    hour_start: datetime
    planned_ev_kwh: float | None
    actual_ev_kwh: float
    forecast_pv_kwh: float | None
    actual_pv_kwh: float
    coverage_s: float  # seconds of the hour actually observed

    def as_dict(self) -> dict[str, Any]:
        return {
            "hour_start": self.hour_start.isoformat(),
            "planned_ev_kwh": (
                None if self.planned_ev_kwh is None else round(self.planned_ev_kwh, 3)
            ),
            "actual_ev_kwh": round(self.actual_ev_kwh, 3),
            "forecast_pv_kwh": (
                None if self.forecast_pv_kwh is None else round(self.forecast_pv_kwh, 3)
            ),
            "actual_pv_kwh": round(self.actual_pv_kwh, 3),
            "coverage_s": round(self.coverage_s),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> HourOutcome | None:
        start = _parse_dt(raw.get("hour_start"))
        if start is None:
            return None
        try:
            return cls(
                hour_start=start,
                planned_ev_kwh=_opt_float(raw.get("planned_ev_kwh")),
                actual_ev_kwh=float(raw.get("actual_ev_kwh") or 0.0),
                forecast_pv_kwh=_opt_float(raw.get("forecast_pv_kwh")),
                actual_pv_kwh=float(raw.get("actual_pv_kwh") or 0.0),
                coverage_s=float(raw.get("coverage_s") or 0.0),
            )
        except (TypeError, ValueError):
            return None


@dataclass(slots=True)
class ShadowTracker:
    """Integrates real EV/PV energy per hour and closes hours against the plan."""

    max_history: int = 72
    min_coverage_s: float = 2700.0  # need >= 45 min observed to score an hour
    history: list[HourOutcome] = field(default_factory=list)
    _hour: datetime | None = None
    _ev_kwh: float = 0.0
    _pv_kwh: float = 0.0
    _covered_s: float = 0.0
    _last_t: datetime | None = None
    _last_ev_w: float | None = None
    _last_pv_w: float | None = None
    _planned_ev: float | None = None
    _forecast_pv: float | None = None

    def observe(
        self,
        now: datetime,
        ev_power_w: float | None,
        pv_power_w: float | None,
        plan: HourlyPlan | None,
    ) -> HourOutcome | None:
        """Feed one sample. Returns the outcome of an hour that just closed, if any."""
        hour = _hour_floor(now, now.tzinfo or UTC)
        if self._last_t is not None and self._hour is not None:
            dt_s = (now - self._last_t).total_seconds()
            # Ignore gaps (restarts, stalls): they are not evidence of zero energy.
            # Stale/missing readings (None) are gaps too: holding an old value would
            # invent energy and corrupt the accuracy metrics.
            fresh = self._last_ev_w is not None and self._last_pv_w is not None
            if fresh and 0 < dt_s <= 120:
                # Only the part of the interval inside the open hour counts for it
                # (UTC arithmetic: wall-clock +1 h is wrong across DST changes).
                hour_end = self._hour.astimezone(UTC) + timedelta(hours=1)
                in_hour_s = (min(now, hour_end) - self._last_t).total_seconds()
                if in_hour_s > 0:
                    self._covered_s += in_hour_s
                    # Left-rectangle: a power reading holds until the next sample.
                    if self._last_ev_w is not None:
                        self._ev_kwh += max(0.0, self._last_ev_w) * in_hour_s / 3_600_000
                    if self._last_pv_w is not None:
                        self._pv_kwh += max(0.0, self._last_pv_w) * in_hour_s / 3_600_000
        closed: HourOutcome | None = None
        if self._hour is not None and hour != self._hour:
            closed = self._close()
        if self._hour != hour:
            self._hour = hour
            self._ev_kwh = self._pv_kwh = self._covered_s = 0.0
            self._planned_ev = plan.planned_ev_kwh_for_hour(hour) if plan else None
            self._forecast_pv = None
            if plan:
                for slot in plan.slots:
                    if slot.start == hour and slot.pv_kwh is not None and slot.fraction > 0:
                        self._forecast_pv = slot.pv_kwh / slot.fraction
                        break
        self._last_t = now
        self._last_ev_w = ev_power_w
        self._last_pv_w = pv_power_w
        return closed

    def _close(self) -> HourOutcome | None:
        if self._hour is None or self._covered_s < self.min_coverage_s:
            return None
        scale = 3600.0 / self._covered_s  # extrapolate small gaps to a full hour
        outcome = HourOutcome(
            hour_start=self._hour,
            planned_ev_kwh=self._planned_ev,
            actual_ev_kwh=self._ev_kwh * scale,
            forecast_pv_kwh=self._forecast_pv,
            actual_pv_kwh=self._pv_kwh * scale,
            coverage_s=self._covered_s,
        )
        self.history.append(outcome)
        del self.history[: -self.max_history]
        return outcome

    def accuracy(self) -> dict[str, Any]:
        """Aggregate shadow metrics. Only hours with both sides are scored."""
        ev = [
            (o.planned_ev_kwh, o.actual_ev_kwh)
            for o in self.history
            if o.planned_ev_kwh is not None
        ]
        pv = [
            (o.forecast_pv_kwh, o.actual_pv_kwh)
            for o in self.history
            if o.forecast_pv_kwh is not None
        ]
        return {
            "hours_scored": len(self.history),
            "ev_hours": len(ev),
            "ev_mae_kwh": _mae(ev),
            "ev_planned_kwh": round(sum(p for p, _ in ev), 2),
            "ev_actual_kwh": round(sum(a for _, a in ev), 2),
            "pv_hours": len(pv),
            "pv_mae_kwh": _mae(pv),
            "pv_bias_pct": _bias_pct(pv),
        }


# --------------------------------------------------------------------------- planner


def build_ev_hourly_plan(
    now: datetime,
    *,
    ev_connected: bool,
    ev_soc: float | None,
    target_soc: float,
    battery_kwh: float,
    deadline: datetime | None,
    charger_min_w: float,
    charger_max_w: float,
    pv_kwh_by_hour: Mapping[datetime, float],
    price_by_hour: Mapping[datetime, float],
    base_load_w_by_hour: Mapping[int, float],
    allow_grid: bool,
    import_limit_w: float | None,
    max_grid_price_eur: float | None = None,
    charge_efficiency: float = DEFAULT_CHARGE_EFFICIENCY,
    grid_window_minutes: tuple[int, int] | None = None,
) -> HourlyPlan:
    """Plan EV energy per hour until ``deadline``: free solar first, then cheapest grid.

    All datetimes must be timezone-aware and in the same zone as the series keys
    (hour starts). The plan is advisory; the reactive engine keeps every safety guard.
    """
    assumptions = (
        "La batería de casa tiene prioridad pero no se modela su carga: el excedente "
        "solar estimado es optimista mientras la batería no esté llena.",
        f"Eficiencia de carga del VE {charge_efficiency:.0%}.",
        "Consumo base de la casa aprendido por hora del día (sin VE, termo ni piscina).",
    )
    if not ev_connected:
        return HourlyPlan(
            now,
            deadline,
            STATUS_NOT_CONNECTED,
            "VE no conectado: sin plan de carga.",
            assumptions=assumptions,
        )
    if ev_soc is None:
        return HourlyPlan(
            now,
            deadline,
            STATUS_UNKNOWN_SOC,
            "SoC del VE desconocido: no se puede estimar la energía necesaria.",
            assumptions=assumptions,
        )
    if ev_soc >= target_soc:
        return HourlyPlan(
            now,
            deadline,
            STATUS_REACHED,
            f"Objetivo alcanzado ({ev_soc:.0f}% ≥ {target_soc:.0f}%).",
            assumptions=assumptions,
        )
    if deadline is None or deadline <= now:
        return HourlyPlan(
            now, deadline, STATUS_NO_DATA, "Hora objetivo no válida.", assumptions=assumptions
        )

    eff = min(1.0, max(0.5, charge_efficiency))
    need_kwh = max(0.0, (target_soc - ev_soc) / 100.0 * battery_kwh) / eff
    # Horizon in real hours (UTC): aware local arithmetic is wall-clock and breaks on DST.
    deadline = min(deadline, now.astimezone(UTC) + timedelta(hours=PLAN_HORIZON_HOURS))

    # Build the slot grid.
    # Iterate real (UTC) hours so DST transitions neither invent nor drop an hour;
    # keys stay local-aware datetimes, which compare by instant with the series keys.
    slots: list[dict[str, Any]] = []
    tz = now.tzinfo or UTC
    hour_utc = _hour_floor(now, tz).astimezone(UTC)
    while hour_utc < deadline:
        hour = hour_utc.astimezone(tz)
        seg_start = max(hour_utc, now)
        seg_end = min(hour_utc + timedelta(hours=1), deadline)
        frac = max(0.0, (seg_end - seg_start).total_seconds() / 3600.0)
        if frac > 0:
            local_hour = hour.hour
            base_w = base_load_w_by_hour.get(local_hour, DEFAULT_BASE_LOAD_W)
            pv_full = pv_kwh_by_hour.get(hour)
            slots.append(
                {
                    "start": hour,
                    "frac": frac,
                    "pv": None if pv_full is None else pv_full * frac,
                    "base_w": base_w,
                    "price": price_by_hour.get(hour),
                    "solar": 0.0,
                    "grid": 0.0,
                }
            )
        hour_utc += timedelta(hours=1)

    if not slots:
        return HourlyPlan(
            now,
            deadline,
            STATUS_NO_DATA,
            "Sin horas hasta la hora objetivo.",
            assumptions=assumptions,
        )

    warnings: list[str] = []
    pv_cov = sum(1 for s in slots if s["pv"] is not None) / len(slots)
    price_cov = sum(1 for s in slots if s["price"] is not None) / len(slots)
    if pv_cov < 1.0:
        warnings.append(f"Previsión FV horaria incompleta ({pv_cov:.0%} de las horas).")
    if allow_grid and price_cov < 1.0:
        warnings.append(f"Precios horarios incompletos ({price_cov:.0%} de las horas).")

    # 1) Free solar, chronologically (it cannot be shifted in time).
    remaining = need_kwh
    for s in slots:
        if remaining <= 1e-6:
            break
        if s["pv"] is None:
            continue
        surplus_kwh = max(0.0, s["pv"] - s["base_w"] * s["frac"] / 1000.0)
        avg_surplus_w = surplus_kwh * 1000.0 / s["frac"]
        if avg_surplus_w < charger_min_w:
            continue  # the charger cannot modulate below its minimum current
        cap_kwh = charger_max_w * s["frac"] / 1000.0
        take = min(surplus_kwh, cap_kwh, remaining)
        s["solar"] = take
        remaining -= take
    solar_total = need_kwh - remaining

    # 2) Grid top-up in the cheapest hours (only if allowed).
    grid_total = 0.0
    cost = 0.0
    if remaining > 1e-6 and allow_grid:

        def _key(s: dict[str, Any]) -> tuple[int, float, datetime]:
            price = s["price"]
            return (1 if price is None else 0, 0.0 if price is None else price, s["start"])

        for s in sorted(slots, key=_key):
            if remaining <= 1e-6:
                break
            price = s["price"]
            if price is None:
                continue  # unknown tariff: never present it as a "cheap hour"
            if grid_window_minutes is not None:
                hour_min = s["start"].hour * 60
                if not (
                    grid_window_minutes[0] < hour_min + 60 and hour_min < grid_window_minutes[1]
                ):
                    continue
            if max_grid_price_eur is not None and price > max_grid_price_eur:
                continue
            limit_w = charger_max_w
            if import_limit_w is not None:
                limit_w = min(limit_w, max(0.0, import_limit_w - s["base_w"]))
            if limit_w < charger_min_w:
                continue
            cap_kwh = limit_w * s["frac"] / 1000.0 - s["solar"]
            if cap_kwh <= 1e-6:
                continue
            take = min(cap_kwh, remaining)
            s["grid"] = take
            remaining -= take
            grid_total += take
            cost += take * price
        if max_grid_price_eur is not None and remaining > 1e-6:
            warnings.append(
                f"Algunas horas superan el precio máximo ({max_grid_price_eur:.3f} €/kWh)."
            )

    shortfall = max(0.0, remaining)
    if shortfall > 0.05:
        status = STATUS_AT_RISK
    elif grid_total > 0.05:
        status = STATUS_SOLAR_PLUS_GRID
    else:
        status = STATUS_SOLAR_ONLY
    if pv_cov == 0.0 and (not allow_grid or price_cov == 0.0) and status == STATUS_AT_RISK:
        status = STATUS_NO_DATA

    plan_slots = tuple(
        PlanSlot(
            start=s["start"],
            fraction=s["frac"],
            pv_kwh=s["pv"],
            base_load_kwh=s["base_w"] * s["frac"] / 1000.0,
            price_eur_kwh=s["price"],
            ev_solar_kwh=s["solar"],
            ev_grid_kwh=s["grid"],
        )
        for s in slots
    )
    est_cost = round(cost, 4) if grid_total > 0 else (0.0 if grid_total == 0 else None)
    summary = _summary(
        status,
        need_kwh,
        solar_total,
        grid_total,
        shortfall,
        plan_slots,
        est_cost,
        target_soc,
        deadline,
        allow_grid,
    )
    return HourlyPlan(
        generated_at=now,
        deadline=deadline,
        status=status,
        summary=summary,
        energy_needed_kwh=need_kwh,
        solar_kwh=solar_total,
        grid_kwh=grid_total,
        shortfall_kwh=shortfall,
        est_grid_cost_eur=est_cost,
        pv_coverage=pv_cov,
        price_coverage=price_cov,
        slots=plan_slots,
        assumptions=assumptions,
        warnings=tuple(warnings),
    )


def _summary(
    status: str,
    need: float,
    solar: float,
    grid: float,
    shortfall: float,
    slots: tuple[PlanSlot, ...],
    cost: float | None,
    target_soc: float,
    deadline: datetime,
    allow_grid: bool,
) -> str:
    when = deadline.strftime("%H:%M")
    head = f"Faltan {need:.1f} kWh para {target_soc:.0f}% a las {when}"
    if status == STATUS_NO_DATA:
        return f"{head}: sin previsión FV ni precios para planificar."
    parts = [head]
    if solar > 0.05:
        hours = [s.start.strftime("%H") for s in slots if s.ev_solar_kwh > 0.05]
        parts.append(f"{solar:.1f} kWh solares ({hours[0]}–{int(hours[-1]) + 1:02d} h)")
    if grid > 0.05:
        hours = [s.start.strftime("%H") for s in slots if s.ev_grid_kwh > 0.05]  # chronological
        cost_txt = f", ~{cost:.2f} €" if cost is not None else ""
        parts.append(f"{grid:.1f} kWh de red en horas baratas ({', '.join(hours)} h{cost_txt})")
    if shortfall > 0.05:
        why = "" if allow_grid else " (apoyo de red desactivado)"
        parts.append(f"no alcanzaría: faltarían {shortfall:.1f} kWh{why}")
    return " · ".join(parts)


# --------------------------------------------------------------------------- parsing


def parse_pv_forecast(attributes: Mapping[str, Any], tz: tzinfo) -> dict[datetime, float]:
    """Extract hourly PV energy (kWh per hour start) from common forecast sensors.

    Supports Solcast (``detailedHourly`` / ``detailedForecast`` with ``period_start`` +
    ``pv_estimate`` in kW), Open-Meteo Solar Forecast / Forecast.Solar style
    ``wh_period`` dicts (Wh per period), and ``watts`` dicts (average W per period).
    """
    out: dict[datetime, float] = {}
    for key in ("detailedHourly", "detailedForecast", "detailed_hourly", "detailed_forecast"):
        rows = attributes.get(key)
        if isinstance(rows, list) and rows:
            points: list[tuple[datetime, float]] = []
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                start = _parse_dt(row.get("period_start") or row.get("start"), tz)
                kw = _opt_float(row.get("pv_estimate"))
                if start is not None and kw is not None:
                    points.append((start, kw * 1000.0))
            _accumulate_power(points, out, tz)
            if out:
                return out
    wh = attributes.get("wh_period") or attributes.get("wh_hours")
    if isinstance(wh, Mapping) and wh:
        for raw_ts, raw_val in wh.items():
            start = _parse_dt(raw_ts, tz)
            val = _opt_float(raw_val)
            if start is not None and val is not None:
                hour = _hour_floor(start, tz)
                out[hour] = out.get(hour, 0.0) + max(0.0, val) / 1000.0
        if out:
            return out
    watts = attributes.get("watts")
    if isinstance(watts, Mapping) and watts:
        points = []
        for raw_ts, raw_val in watts.items():
            start = _parse_dt(raw_ts, tz)
            val = _opt_float(raw_val)
            if start is not None and val is not None:
                points.append((start, val))
        _accumulate_power(points, out, tz)
    return out


def price_unit_factor(unit: str | None) -> float | None:
    """Multiplier to convert a tariff unit into €/kWh; ``None`` if unsupported."""
    if unit is None or not str(unit).strip():
        return 1.0  # most price sensors omit it; assume €/kWh as the tariff entity does
    u = str(unit).strip().lower().replace(" ", "").replace("eur", "€")
    if u.endswith("/kwh"):
        cur = u[: -len("/kwh")]
        if cur in ("€", ""):
            return 1.0
        if cur in ("c€", "ct", "c", "cent", "cents", "cts", "ct€", "c€ent"):
            return 0.01
        return None
    if u.endswith("/mwh") and u[: -len("/mwh")] in ("€", ""):
        return 0.001
    return None


def parse_price_series(
    attributes: Mapping[str, Any],
    now: datetime,
    tz: tzinfo,
) -> dict[datetime, float]:
    """Unit-aware wrapper: prices normalized to €/kWh, empty if the unit is unknown."""
    factor = price_unit_factor(attributes.get("unit_of_measurement") or attributes.get("unit"))
    if factor is None:
        return {}
    return {h: v * factor for h, v in _parse_price_series_raw(attributes, now, tz).items()}


def _parse_price_series_raw(
    attributes: Mapping[str, Any],
    now: datetime,
    tz: tzinfo,
) -> dict[datetime, float]:
    """Extract hourly prices (€/kWh per hour start) from common tariff sensors.

    Supports PVPC/ESIOS (``price_00h``… and ``price_next_day_00h``…), Nord Pool
    (``raw_today`` / ``raw_tomorrow``, also 15-min, averaged per hour) and generic
    ``prices`` / ``forecast`` / ``data`` lists with a start and a price/value.
    """
    out: dict[datetime, float] = {}
    today = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    for day_offset, prefix in ((0, "price_"), (1, "price_next_day_")):
        for h in range(24):
            val = _opt_float(attributes.get(f"{prefix}{h:02d}h"))
            if val is not None:
                day = today.replace(tzinfo=None) + timedelta(days=day_offset)
                with contextlib.suppress(ValueError, OverflowError):
                    out[_localize(day.replace(hour=h), tz)] = val
    if out:
        return out

    buckets: dict[datetime, list[float]] = {}
    for key in (
        "raw_today",
        "raw_tomorrow",
        "prices",
        "forecast",
        "data",
        "prices_today",
        "prices_tomorrow",
    ):
        rows = attributes.get(key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            start = _parse_dt(
                row.get("start")
                or row.get("start_time")
                or row.get("startsAt")
                or row.get("datetime")
                or row.get("time"),
                tz,
            )
            val = _opt_float(row["value"] if "value" in row else row.get("price", row.get("total")))
            if start is not None and val is not None:
                buckets.setdefault(_hour_floor(start, tz), []).append(val)
    return {h: sum(v) / len(v) for h, v in buckets.items()}


def resolve_deadline(now: datetime, hhmm: str, tz: tzinfo) -> datetime | None:
    """Next local occurrence of HH:MM strictly after ``now``."""
    try:
        hh, mm = (int(x) for x in hhmm.strip().split(":", 1))
        local = now.astimezone(tz)
        cand = _localize(
            local.replace(tzinfo=None, hour=hh, minute=mm, second=0, microsecond=0), tz
        )
    except (ValueError, AttributeError):
        return None
    if cand <= now:
        naive = local.replace(tzinfo=None, hour=hh, minute=mm, second=0, microsecond=0)
        cand = _localize(naive + timedelta(days=1), tz)
    # Round-trip through UTC so a nonexistent (spring-forward) time becomes a real instant.
    return cand.astimezone(UTC).astimezone(tz)


class BaseLoadLearner:
    """Exponential moving average of house base load (W) per local hour of day."""

    def __init__(self, alpha: float = 0.01, initial: Mapping[int, float] | None = None) -> None:
        self.alpha = alpha
        self.by_hour: dict[int, float] = {}
        for k, v in (initial or {}).items():
            try:
                hour, val = int(k), float(v)
            except (TypeError, ValueError):
                continue
            if 0 <= hour <= 23 and val >= 0:
                self.by_hour[hour] = val

    def observe(self, local_hour: int, base_w: float | None) -> None:
        if base_w is None or base_w < 0 or base_w > 30000:
            return
        prev = self.by_hour.get(local_hour)
        self.by_hour[local_hour] = base_w if prev is None else prev + self.alpha * (base_w - prev)

    def as_dict(self) -> dict[str, float]:
        return {str(h): round(v, 1) for h, v in sorted(self.by_hour.items())}


# --------------------------------------------------------------------------- helpers


def _accumulate_power(
    points: Iterable[tuple[datetime, float]], out: dict[datetime, float], tz: tzinfo
) -> None:
    """Integrate average-power points (each valid until the next one) into hourly kWh."""
    pts = sorted((ts.astimezone(UTC), w) for ts, w in points)  # real-time arithmetic
    if not pts:
        return
    default_step = timedelta(hours=1)
    if len(pts) >= 2:
        default_step = min(
            (b[0] - a[0] for a, b in zip(pts, pts[1:], strict=False) if b[0] > a[0]),
            default=default_step,
        )
    for i, (start, w) in enumerate(pts):
        end = pts[i + 1][0] if i + 1 < len(pts) else start + default_step
        end = min(end, start + default_step)  # don't stretch across data gaps
        hours = (end - start).total_seconds() / 3600.0
        if hours <= 0:
            continue
        hour = _hour_floor(start, tz)
        out[hour] = out.get(hour, 0.0) + max(0.0, w) * hours / 1000.0


def _hour_floor(ts: datetime, tz: tzinfo) -> datetime:
    return ts.astimezone(tz).replace(minute=0, second=0, microsecond=0)


def _localize(naive: datetime, tz: tzinfo) -> datetime:
    localize = getattr(tz, "localize", None)  # pytz compatibility
    if callable(localize):
        return localize(naive)
    return naive.replace(tzinfo=tz)


def _parse_dt(raw: Any, tz: tzinfo | None = None) -> datetime | None:
    """Parse ISO strings/datetimes; any malformed value yields None (never raises)."""
    try:
        if isinstance(raw, datetime):
            dt = raw
        elif isinstance(raw, str) and raw.strip():
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        else:
            return None
        if dt.tzinfo is None:
            if tz is None:
                return None
            dt = _localize(dt, tz)
        return dt.astimezone(tz) if tz is not None else dt
    except (ValueError, OverflowError, TypeError):
        return None


def _opt_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if val == val else None  # NaN guard


def _mae(pairs: list[tuple[float, float]]) -> float | None:
    if not pairs:
        return None
    return round(sum(abs(p - a) for p, a in pairs) / len(pairs), 3)


def _bias_pct(pairs: list[tuple[float, float]]) -> float | None:
    actual = sum(a for _, a in pairs)
    if not pairs or actual <= 0.1:
        return None
    return round((sum(p for p, _ in pairs) - actual) / actual * 100.0, 1)
