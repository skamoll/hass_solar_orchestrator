"""Offline chronological replay of hot-water (ACS) strategies.

Pure Python, no Home Assistant imports and no control outputs. ``replay(rows)``
trains on the first days, then evaluates every later *complete* day using only rows
strictly before the decision time:

* thermal MAE of ``acs_thermal.predict_temp`` at 5 min and chained 60 min;
* ``real``: what the house actually did;
* ``plan``: current :func:`build_heater_plan` (history demand, windows 07/20);
* ``candidate``: same planner with reserve temperature and anticipation from
  ``acs_habits.forecast_habits``.

Both simulated strategies replay the real draws with a 1.03 kW element and the
thermostat. The thermal model is opaque: it is only passed back to ``predict``.
"""

from __future__ import annotations

import importlib
from bisect import bisect_left
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .heater_planner import (
    ComfortSpec,
    HeaterModel,
    HeaterPlan,
    build_heater_plan,
    parse_comfort_times,
)

TZ = ZoneInfo("Europe/Madrid")
STEP = timedelta(minutes=5)
POWER_KW = 1.03
STEP_KWH = POWER_KW * 5 / 60
WINDOWS = ((7, 0), (20, 0))
WINDOW_H = 3  # reserve covers forecast draws up to 3 h after the window
LEAD_MIN = 30  # anticipation: the candidate wants the reserve 30 min early
REPLAN_STEPS = 12  # replan every hour
CHAIN_STEPS = 12  # 60-min open-loop horizon
SURPLUS_DAYS = 3
FIELDS = (
    "temp", "end_temp", "liters", "kwh", "pv_kwh", "surplus_kwh", "grid_kwh",
    "discharge_kwh", "price",
)
LIMITS = (
    "Cada día simulado arranca de la temperatura real a las 00:00.",
    "El planificador usa HeaterModel por defecto con 1.03 kW y el termostato indicado;"
    " el modelo de acs_thermal solo se usa para predecir.",
    "Excedente previsto = surplus_kwh medio por hora de días previos; sin surplus_kwh"
    " es 0 (la PV bruta no se usa como excedente).",
    "Solar ejecutado solo si el surplus_kwh del paso anterior ya finalizado cubre el 90 %"
    " del termo; sin dato cuenta como 0.",
    "Precio decidido = último precio conocido antes del instante de decisión.",
    "Red del termo real: max(0, e-pv-descarga) ≤ red ≤ min(e, red importada);"
    " en simulación max(0, e-surplus) ≤ red ≤ e (sin descarga contrafactual).",
    "Batería atribuida solo si pv=0 y red=0 (todo batería) o descarga=0; en simulación"
    " no es identificable.",
    "Hábitos pronosticados una vez al inicio del día; reserva sin datos cuenta como 0 L.",
    "Franjas antes de las 00:30 pierden la anticipación del candidato (cae en el día"
    " anterior).",
    "El intervalo en que salta el termostato cuenta 5 min completos de energía.",
)
DEFAULT_SPECS = tuple(ComfortSpec(h, m) for h, m in WINDOWS)

Row = Mapping[str, Any]
Predict = Callable[..., float]


def _num(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if val == val and abs(val) != float("inf") else None


def _r(val: float | None, nd: int = 3) -> float | None:
    return None if val is None else round(val, nd)


def _local(t: datetime) -> datetime:
    return t.astimezone(TZ)


def _midnight(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=TZ)


def _utc_add(t: datetime, delta: timedelta) -> datetime:
    return (t.astimezone(UTC) + delta).astimezone(TZ)


def _hour(t: datetime) -> datetime:
    return _local(t).replace(minute=0, second=0, microsecond=0)


@dataclass(slots=True)
class _Ctx:
    rows: list[Row]
    stamps: list[datetime]
    price_t: list[datetime]  # UTC stamps of rows with a known price
    price_v: list[float]
    predict: Predict
    comfort: float
    thermostat: float
    heater: HeaterModel
    specs: tuple[ComfortSpec, ...] = DEFAULT_SPECS

    def before(self, now: datetime) -> list[Row]:
        return self.rows[: bisect_left(self.stamps, now.astimezone(UTC))]


# ----------------------------------------------------------------------------- days


def _group(rows: Sequence[Row]) -> dict[date, list[Row]]:
    days: dict[date, list[Row]] = {}
    for row in rows:
        days.setdefault(_local(row["t"]).date(), []).append(row)
    return days


def _incomplete(d: date, rows: Sequence[Row]) -> str | None:
    start = _midnight(d).astimezone(UTC)
    end = _midnight(d + timedelta(days=1)).astimezone(UTC)
    expected = int((end - start) / STEP)
    got = {r["t"].astimezone(UTC) for r in rows}
    if len(rows) != expected or len(got) != expected:
        return f"filas {len(rows)}/{expected}"
    if any((t - start) % STEP for t in got):
        return "marcas no alineadas a 5 min"
    return None


# ------------------------------------------------------------------------ history inputs


def _hod_mean(rows: Sequence[Row], key: str) -> dict[int, float]:
    """Mean per local hour of day of ``key``, as amount per hour (known intervals only)."""
    tot: dict[int, float] = {}
    cnt: dict[int, int] = {}
    for r in rows:
        val = _num(r.get(key))
        if val is not None:
            h = _local(r["t"]).hour
            tot[h] = tot.get(h, 0.0) + val
            cnt[h] = cnt.get(h, 0) + 1
    return {h: tot[h] / cnt[h] * 12 for h in tot}


def _hour_keys(now: datetime) -> list[datetime]:
    first = _hour(now)
    return [_hour(_utc_add(first, timedelta(hours=k))) for k in range(26)]


def _surplus(history: Sequence[Row], now: datetime) -> dict[datetime, float]:
    since = _utc_add(_midnight(_local(now).date()), timedelta(days=-SURPLUS_DAYS))
    recent = [r for r in history if r["t"] >= since]
    surplus = _hod_mean(recent, "surplus_kwh")  # history rows are already finished
    return {k: surplus[k.hour] * 1000 for k in _hour_keys(now) if k.hour in surplus}


def _price_series(rows: Sequence[Row]) -> tuple[list[datetime], list[float]]:
    known = [(r["t"].astimezone(UTC), _num(r.get("price"))) for r in rows]
    known = [(t, p) for t, p in known if p is not None]
    return [t for t, _ in known], [p for _, p in known]


def _visible_prices(ctx: _Ctx, now: datetime) -> dict[datetime, float]:
    """Last price known strictly before ``now``, held flat over the horizon."""
    i = bisect_left(ctx.price_t, now.astimezone(UTC))
    return dict.fromkeys(_hour_keys(now), ctx.price_v[i - 1]) if i else {}


# ------------------------------------------------------------------------- strategies


def _plan(
    ctx: _Ctx,
    now: datetime,
    temp: float,
    specs: Sequence[ComfortSpec],
    demand: Mapping[int, float],
    surplus: Mapping[datetime, float],
) -> HeaterPlan:
    return build_heater_plan(
        now,
        enabled=True,
        temp_c=temp,
        model=ctx.heater,
        comfort_times=specs,
        comfort_temp_c=ctx.comfort,
        solar_target_c=ctx.thermostat,
        surplus_w_by_hour=surplus,
        price_by_hour=_visible_prices(ctx, now),
        demand_l_by_hour=demand,
        base_load_w_by_hour={},
        import_limit_w=None,
    )


def _controller(make_plan: Callable[[datetime, float], HeaterPlan]) -> Callable[..., bool]:
    """Engine stand-in: solar if the last *finished* step had surplus, grid below target."""
    state: dict[str, Any] = {"surplus": 0.0}

    def wants(i: int, row: Row, temp: float) -> bool:
        surplus = state["surplus"]
        state["surplus"] = _num(row.get("surplus_kwh")) or 0.0  # known only after the step
        if i % REPLAN_STEPS == 0 or "plan" not in state:
            state["plan"] = make_plan(row["t"], temp)
        plan = state["plan"]
        step = plan.step_at(row["t"])
        if step is None:
            return False
        if step.solar and surplus >= 0.9 * STEP_KWH:
            return True
        target = next((w.target_c for w in plan.windows if w.at > row["t"]), None)
        return step.grid and target is not None and temp < target + 1.0

    return wants


def _base_specs(days: Sequence[date]) -> list[ComfortSpec]:
    return [ComfortSpec(h, m, (d.weekday(),)) for d in days for h, m in WINDOWS]


def _day_windows(
    specs: Sequence[ComfortSpec], d: date, comfort: float
) -> dict[tuple[int, int], float]:
    """(hour, minute) -> required temperature for the specs applying on ``d``."""
    out: dict[tuple[int, int], float] = {}
    for s in specs:
        if s.applies_to(d.weekday()):
            temp = comfort if s.temp_c is None else s.temp_c
            out[(s.hour, s.minute)] = max(temp, out.get((s.hour, s.minute), temp))
    return out


def _reserve_target(
    ctx: _Ctx, model: Any, draws: Sequence[float], lo: float, hi: float = 80.0,
    floor: float | None = None,
) -> float:
    """Lowest start temperature keeping ≥ ``floor`` through ``draws`` without heating."""
    floor = ctx.comfort if floor is None else floor

    def ok(t0: float) -> bool:
        t = t0
        for liters in draws:
            t = ctx.predict(model, t, liters, 0.0, minutes=5)
            if t < floor:
                return False
        return True

    if not draws or ok(lo):
        return lo
    if not ok(hi):
        return hi
    for _ in range(20):
        mid = (lo + hi) / 2
        lo, hi = (lo, mid) if ok(mid) else (mid, hi)
    return hi


def _candidate_specs(
    ctx: _Ctx, model: Any, d: date, slots: Sequence[Mapping[str, Any]]
) -> tuple[list[ComfortSpec], list[dict[str, Any]]]:
    nxt = (d + timedelta(days=1)).weekday()
    specs = [ComfortSpec(s.hour, s.minute, (nxt,), s.temp_c) for s in ctx.specs
             if s.applies_to(nxt)]
    info = []
    for (h, m), floor in sorted(_day_windows(ctx.specs, d, ctx.comfort).items()):
        at = _midnight(d).replace(hour=h, minute=m)
        start = _utc_add(at, timedelta(minutes=-LEAD_MIN))
        end = _utc_add(at, timedelta(hours=WINDOW_H))
        draws = [
            _num(s.get("reserve_liters")) or 0.0 for s in slots if start <= s["t"] < end
        ]
        hi = max(80.0, floor)
        need = _reserve_target(ctx, model, draws, floor, hi, floor=floor)
        target = min(round(need, 1), ctx.thermostat)  # never above the thermostat
        lt = _local(start)
        specs.append(ComfortSpec(lt.hour, lt.minute, (lt.weekday(),), target))
        info.append({
            "window": f"{h:02d}:{m:02d}", "reserve_l": _r(sum(draws), 1), "target_c": target,
            "required_c": _r(need, 1), "required_at_search_limit": need >= hi,
            "ceiling_limited": need > ctx.thermostat,
        })
    return specs, info


def _slot_demand(slots: Sequence[Mapping[str, Any]]) -> dict[int, float]:
    out: dict[int, float] = {}
    for s in slots:
        liters = _num(s.get("liters"))
        if liters is not None:
            h = _local(s["t"]).hour
            out[h] = out.get(h, 0.0) + liters
    return out


# ------------------------------------------------------------------------- simulation


def _simulate(
    ctx: _Ctx, model: Any, rows: Sequence[Row], temp: float, wants: Callable[..., bool]
) -> tuple[list[float], list[float]]:
    temps: list[float] = []
    energy: list[float] = []
    for i, row in enumerate(rows):
        on = wants(i, row, temp) and temp < ctx.thermostat  # wants() also replans
        kwh = STEP_KWH if on else 0.0
        nxt = ctx.predict(model, temp, _num(row["liters"]), kwh, minutes=5)
        temps.append(temp)
        energy.append(kwh)
        temp = min(nxt, ctx.thermostat) if on else nxt
    return temps, energy


def _mae(model: Any, predict: Predict, rows: Sequence[Row]) -> dict[str, Any]:
    errs: dict[int, list[float]] = {1: [], CHAIN_STEPS: []}
    for i in range(len(rows)):
        for n, bucket in errs.items():
            err = _chain_error(model, predict, rows[i : i + n], n)
            if err is not None:
                bucket.append(err)
    return {
        f"{n * 5}min": {"mae_c": _r(sum(e) / len(e) if e else None), "n": len(e)}
        for n, e in errs.items()
    }


def _chain_error(model: Any, predict: Predict, rows: Sequence[Row], n: int) -> float | None:
    if len(rows) < n:
        return None
    temp = _num(rows[0].get("temp"))
    end = _num(rows[-1].get("end_temp"))
    if temp is None or end is None:
        return None
    for r in rows:
        liters, kwh = _num(r.get("liters")), _num(r.get("kwh"))
        if liters is None or kwh is None:
            return None
        temp = predict(model, temp, liters, kwh, minutes=5)
    return abs(temp - end)


# ---------------------------------------------------------------------------- metrics


def _grid_bounds(row: Row, e: float, real: bool) -> tuple[float, float] | None:
    if e <= 0:
        return 0.0, 0.0
    if not real:  # the real battery discharge says nothing about a simulated heater
        return max(0.0, e - (_num(row.get("surplus_kwh")) or 0.0)), e
    meters = _meters(row)
    if meters is None:
        return None
    pv, dis, grid = meters
    return _ordered(max(0.0, e - pv - dis), min(e, grid))


def _meters(row: Row) -> tuple[float, float, float] | None:
    vals = tuple(_num(row.get(k)) for k in ("pv_kwh", "discharge_kwh", "grid_kwh"))
    return None if None in vals else vals  # type: ignore[return-value]


def _ordered(lo: float, hi: float, eps: float = 1e-9) -> tuple[float, float] | None:
    """Unsynchronised meters can invert the bounds: then the split is not identifiable."""
    if lo > hi + eps:
        return None
    return min(lo, hi), max(lo, hi)


def _battery(row: Row, e: float) -> float | None:
    if e <= 0:
        return 0.0
    meters = _meters(row)
    if meters is None:
        return 0.0 if _num(row.get("discharge_kwh")) == 0 else None
    pv, dis, grid = meters
    hi = min(e, dis)
    b = _ordered(max(0.0, e - pv - grid), hi)
    return hi if b is not None and b[1] - b[0] <= 1e-9 else None


def _energy(rows: Sequence[Row], energy: Sequence[float | None], real: bool) -> dict[str, Any]:
    lo = hi = c_lo = c_hi = bat = 0.0
    miss_grid = miss_price = miss_bat = 0
    for row, e in zip(rows, energy, strict=True):
        if e is None:
            miss_grid += 1
            miss_bat += 1
            continue
        bounds = _grid_bounds(row, e, real)
        b = _battery(row, e) if real else None
        if b is None:
            miss_bat += 1
        else:
            bat += b
        if bounds is None:
            miss_grid += 1
            continue
        lo, hi = lo + bounds[0], hi + bounds[1]
        price = _num(row.get("price"))
        if bounds[1] > 0 and price is None:
            miss_price += 1
        elif bounds[1] > 0:  # negative prices swap which bound is cheaper
            costs = (bounds[0] * price, bounds[1] * price)
            c_lo, c_hi = c_lo + min(costs), c_hi + max(costs)
    known = [e for e in energy if e is not None]
    return {
        "kwh": _r(sum(known)) if len(known) == len(energy) else None,
        "grid_kwh": None if miss_grid else [_r(lo), _r(hi)],
        "cost_eur": None if miss_grid or miss_price else [_r(c_lo, 4), _r(c_hi, 4)],
        "battery_kwh": None if miss_bat else _r(bat),
        "unidentified": {"grid": miss_grid, "price": miss_price, "battery": miss_bat},
    }


def _comfort(
    rows: Sequence[Row], temps: Sequence[float | None], comfort: float,
    targets: Mapping[tuple[int, int], float] | None = None,
) -> dict[str, Any]:
    targets = dict.fromkeys(WINDOWS, comfort) if targets is None else targets
    windows: dict[str, Any] = {}
    hot = total = 0.0
    for row, temp in zip(rows, temps, strict=True):
        lt = _local(row["t"])
        need = targets.get((lt.hour, lt.minute))
        if need is not None:
            windows[f"{lt:%H:%M}"] = None if temp is None else bool(temp >= need - 0.05)
        liters = _num(row.get("liters"))
        if liters and temp is not None:
            total += liters
            hot += liters if temp >= comfort else 0.0
    known = [t for t in temps if t is not None]
    return {
        "windows": windows,
        "hot_share": _r(hot / total if total else None),
        "hot_liters": _r(hot, 1),
        "liters": _r(total, 1),
        "min_c": _r(min(known) if known else None, 2),
    }


def _metrics(
    rows: Sequence[Row], temps: Sequence[float | None], energy: Sequence[float | None],
    comfort: float, real: bool, targets: Mapping[tuple[int, int], float] | None = None,
) -> dict[str, Any]:
    return {**_comfort(rows, temps, comfort, targets), **_energy(rows, energy, real)}


# -------------------------------------------------------------------------------- day


def _sim_problem(rows: Sequence[Row]) -> str | None:
    if _num(rows[0].get("temp")) is None:
        return "temperatura inicial desconocida"
    if any(_num(r.get("liters")) is None for r in rows):
        return "litros desconocidos en algún intervalo"
    return None


def _evaluate_day(
    ctx: _Ctx, d: date, rows: list[Row], fit: Callable[..., Any], forecast: Callable[..., Any],
    holidays: Sequence[Any], vacations: Sequence[Any],
) -> dict[str, Any]:
    now = _midnight(d)
    history = ctx.before(now)
    model = fit(history)
    targets = _day_windows(ctx.specs, d, ctx.comfort)
    out: dict[str, Any] = {
        "date": d.isoformat(),
        "history_rows": len(history),
        "mae": _mae(model, ctx.predict, rows),
        "real": _metrics(
            rows, [_num(r.get("temp")) for r in rows], [_num(r.get("kwh")) for r in rows],
            ctx.comfort, real=True, targets=targets,
        ),
    }
    problem = _sim_problem(rows)
    if problem:
        return {**out, "plan": None, "candidate": None, "sim_skipped": problem}
    habits = forecast(history, now, holidays=holidays, vacations=vacations)
    slots = list(habits.get("slots") or [])
    surplus = _surplus(history, now)
    base = list(ctx.specs)  # the planner filters by weekday over today and tomorrow
    demand = _hod_mean(history, "liters")
    cand_specs, reserve = _candidate_specs(ctx, model, d, slots)
    cand_demand = _slot_demand(slots)
    strategies = {
        "plan": lambda t, temp: _plan(ctx, t, temp, base, demand, surplus),
        "candidate": lambda t, temp: _plan(ctx, t, temp, cand_specs, cand_demand, surplus),
    }
    temp0 = _num(rows[0]["temp"])
    for name, make in strategies.items():
        temps, energy = _simulate(ctx, model, rows, temp0, _controller(make))
        out[name] = _metrics(rows, temps, energy, ctx.comfort, real=False, targets=targets)
    out["candidate"]["reserve"] = reserve
    out["habits_days"] = habits.get("days")
    return out


# ---------------------------------------------------------------------------- summary


def _sum_or_none(vals: list[Any]) -> Any:
    if not vals or any(v is None for v in vals):
        return None
    if isinstance(vals[0], list):
        return [_r(sum(v[0] for v in vals), 4), _r(sum(v[1] for v in vals), 4)]
    return _r(sum(vals), 4)


def _aggregate(days: Sequence[Mapping[str, Any]], name: str) -> dict[str, Any]:
    """Totals over every day where ``name`` was evaluated (all its rows/hours)."""
    items = [d[name] for d in days if d.get(name)]
    hits = [w for m in items for w in m["windows"].values() if w is not None]
    liters = sum(m.get("liters") or 0.0 for m in items)
    hot = sum(m.get("hot_liters") or 0.0 for m in items)
    unknown = {
        k: sum((m.get("unidentified") or {}).get(k, 0) for m in items)
        for k in ("grid", "price", "battery")
    }
    return {
        "days": len(items),
        "window_hit_rate": _r(sum(hits) / len(hits) if hits else None),
        "windows_known": len(hits),
        "min_c": _r(min((m["min_c"] for m in items if m["min_c"] is not None), default=None)),
        "liters": _r(liters, 1),
        "hot_share": _r(hot / liters if liters else None),
        **{k: _sum_or_none([m[k] for m in items]) for k in ("kwh", "grid_kwh", "cost_eur")},
        "battery_kwh": _sum_or_none([m["battery_kwh"] for m in items]),
        "unidentified": unknown,
    }


def _mae_summary(days: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out = {}
    for key in (f"{5}min", f"{CHAIN_STEPS * 5}min"):
        parts = [d["mae"][key] for d in days if d["mae"][key]["n"]]
        n = sum(p["n"] for p in parts)
        total = sum(p["mae_c"] * p["n"] for p in parts)
        out[key] = {"mae_c": _r(total / n if n else None), "n": n}
    return out


def _coverage(rows: Sequence[Row]) -> dict[str, Any]:
    n = len(rows)
    return {
        "rows": n,
        "known_share": {
            f: _r(sum(_num(r.get(f)) is not None for r in rows) / n if n else None)
            for f in FIELDS
        },
    }


# -------------------------------------------------------------------------------- API


def _default(module: str, name: str) -> Any:
    return getattr(importlib.import_module(f".{module}", __package__), name)


def replay(
    rows: Sequence[Row],
    *,
    train_days: int = 7,
    comfort_c: float = 40.0,
    thermostat_c: float | None = None,
    holidays: Sequence[Any] = (),
    vacations: Sequence[Any] = (),
    fit: Callable[..., Any] | None = None,
    predict: Predict | None = None,
    forecast: Callable[..., Any] | None = None,
    comfort_times: str | Sequence[str] | None = None,
) -> dict[str, Any]:
    """Chronological day-by-day evaluation; JSON-serialisable result.

    ``comfort_times`` uses :func:`parse_comfort_times` syntax (``"07:00, SD 14:00,
    LX 19:00@45"``); ``None`` keeps the daily 07:00 and 20:00 windows.
    """
    fit = fit or _default("acs_thermal", "fit_thermal")
    predict = predict or _default("acs_thermal", "predict_temp")
    forecast = forecast or _default("acs_habits", "forecast_habits")
    specs = DEFAULT_SPECS if comfort_times is None else parse_comfort_times(comfort_times)
    if not specs:
        raise ValueError(f"comfort_times sin franjas válidas: {comfort_times!r}")
    ordered = sorted(rows, key=lambda r: r["t"].astimezone(UTC))  # DST-safe order
    thermostat = HeaterModel().max_c if thermostat_c is None else thermostat_c
    price_t, price_v = _price_series(ordered)
    ctx = _Ctx(
        rows=ordered,
        stamps=[r["t"].astimezone(UTC) for r in ordered],
        price_t=price_t,
        price_v=price_v,
        predict=predict,
        comfort=comfort_c,
        thermostat=thermostat,
        heater=HeaterModel(power_w=POWER_KW * 1000, max_c=thermostat),
        specs=specs,
    )
    groups = _group(ordered)
    dates = sorted(groups)
    evaluated, skipped = [], []
    for d in dates[train_days:]:
        reason = _incomplete(d, groups[d])
        if reason:
            skipped.append({"date": d.isoformat(), "reason": reason})
            continue
        evaluated.append(_evaluate_day(ctx, d, groups[d], fit, forecast, holidays, vacations))
    return {
        "params": {
            "train_days": train_days, "comfort_c": comfort_c, "thermostat_c": thermostat,
            "power_kw": POWER_KW, "windows": [f"{h:02d}:{m:02d}" for h, m in WINDOWS],
            "comfort_times": ", ".join(str(s) for s in specs),
            "lead_min": LEAD_MIN, "window_h": WINDOW_H, "replan_min": REPLAN_STEPS * 5,
        },
        "coverage": {
            **_coverage(ordered),
            "days": len(dates),
            "training_days": [d.isoformat() for d in dates[:train_days]],
            "evaluated_days": len(evaluated),
            "skipped_days": skipped,
        },
        "mae": _mae_summary(evaluated),
        "summary": {n: _aggregate(evaluated, n) for n in ("real", "plan", "candidate")},
        "days": evaluated,
        "limits": list(LIMITS),
    }
