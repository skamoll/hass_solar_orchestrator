"""Pure 24-hour hot-water habit forecast from 5-minute history rows.

Only complete previous local days (Europe/Madrid) are used; a complete day with
zero draws is a real observation, a missing or partial day is ignored, never
treated as zero. The conservative reserve is a weighted quantile of each day's
cumulative curve (a quantile of sums, never a sum of per-slot quantiles), read a
few slots ahead so an early first draw is not diluted by later days.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from datetime import date, datetime, time, timedelta
from itertools import groupby
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Madrid")
STEP_SECONDS = 300
HORIZON_SLOTS = 288
MAX_DAYS = 42
HALF_LIFE_DAYS = 14.0
SAME_WEEKDAY_BONUS = 1.5
RESERVE_QUANTILE = 0.9
EARLY_SLOTS = 3
FULL_CONFIDENCE_DAYS = 7.0
FALLBACK_PENALTY = 0.5

Profile = dict[int, float]


def forecast_habits(
    rows: Sequence[dict],
    now: datetime,
    holidays: Iterable = (),
    vacations: Iterable = (),
) -> dict:
    """Forecast expected and reserve liters for the next 24 hours in 5-minute slots.

    ``holidays``/``vacations`` accept dates or ``(start, end)`` inclusive date tuples.
    ``reserve_liters`` per slot sums to ``reserve_cumulative_liters`` from ``now``.
    """
    now = now.astimezone(TZ)
    hol, vac = tuple(holidays), tuple(vacations)
    days = _complete_days(rows, now.date())
    out: list[dict] = []
    offset = 0.0
    for target, group in groupby(_horizon(now), key=lambda t: t.date()):
        part, offset = _segment(target, list(group), days, (hol, vac), offset)
        out.extend(part)
    return {"slots": out, "days": len(days)}


def _horizon(now: datetime) -> list[datetime]:
    start = math.floor(now.timestamp() / STEP_SECONDS) * STEP_SECONDS
    return [
        datetime.fromtimestamp(start + i * STEP_SECONDS, TZ) for i in range(HORIZON_SLOTS)
    ]


def _liters(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return float(value)


def _complete_days(rows: Sequence[dict], today: date) -> list[tuple[date, Profile]]:
    by_day: dict[date, dict[int, tuple[int, float]]] = {}
    for row in rows:
        t, liters = row.get("t"), _liters(row.get("liters"))
        if not isinstance(t, datetime) or t.tzinfo is None or liters is None:
            continue
        local = t.astimezone(TZ)
        if 1 <= (today - local.date()).days <= MAX_DAYS:
            slot = int(local.timestamp()) // STEP_SECONDS
            by_day.setdefault(local.date(), {})[slot] = (_key(local), liters)
    return [
        (day, _profile(entries.values()))
        for day, entries in sorted(by_day.items())
        if len(entries) >= _day_slots(day)
    ]


def _day_slots(day: date) -> int:
    start = datetime.combine(day, time(), TZ).timestamp()
    end = datetime.combine(day + timedelta(days=1), time(), TZ).timestamp()
    return int(end - start) // STEP_SECONDS


def _profile(entries: Iterable[tuple[int, float]]) -> Profile:
    profile: Profile = {}
    for key, liters in entries:
        profile[key] = profile.get(key, 0.0) + liters
    return profile


def _key(t: datetime) -> int:
    return t.hour * 12 + t.minute // 5


def _contains(items: tuple, day: date) -> bool:
    for item in items:
        if isinstance(item, tuple) and len(item) == 2:
            start, end = _as_date(item[0]), _as_date(item[1])
        else:
            start = end = _as_date(item)
        if start <= day <= end:
            return True
    return False


def _as_date(value: date) -> date:
    return value.astimezone(TZ).date() if isinstance(value, datetime) else value


def _kind(day: date, calendars: tuple[tuple, tuple]) -> str:
    holidays, vacations = calendars
    if _contains(vacations, day):
        return "vacation"
    if _contains(holidays, day) or day.weekday() >= 5:
        return "holiday"
    return "workday"


def _weight(target: date, day: date) -> float:
    weight = 0.5 ** ((target - day).days / HALF_LIFE_DAYS)
    return weight * (SAME_WEEKDAY_BONUS if target.weekday() == day.weekday() else 1.0)


def _pool(target: date, days: list, calendars: tuple) -> tuple | None:
    kind = _kind(target, calendars)
    same = [(d, p) for d, p in days if _kind(d, calendars) == kind]
    chosen, penalty = (same, 1.0) if same else (days, FALLBACK_PENALTY)
    if not chosen:
        return None
    return [_weight(target, d) for d, _ in chosen], [p for _, p in chosen], penalty


def _segment(
    target: date, times: list[datetime], days: list, calendars: tuple, offset: float
) -> tuple[list[dict], float]:
    pool = _pool(target, days, calendars)
    if pool is None:
        return [_slot(t, None, None, None, 0.0) for t in times], offset
    weights, profiles, penalty = pool
    keys = [_key(t) for t in times]
    expected = [_mean(weights, profiles, k) for k in keys]
    levels = _reserve_levels(weights, profiles, keys, expected, offset)
    conf = _confidence(weights, penalty)
    out, prev = [], offset
    for t, liters, level in zip(times, expected, levels, strict=True):
        out.append(_slot(t, liters, level - prev, level, conf))
        prev = level
    return out, prev


def _slot(t, liters, reserve, cumulative, conf) -> dict:
    def rnd(value):
        return None if value is None else round(value, 3)

    return {
        "t": t,
        "liters": rnd(liters),
        "reserve_liters": rnd(reserve),
        "reserve_cumulative_liters": rnd(cumulative),
        "confidence": conf,
    }


def _mean(weights: list[float], profiles: list[Profile], key: int) -> float:
    total = sum(w * p.get(key, 0.0) for w, p in zip(weights, profiles, strict=True))
    return total / sum(weights)


def _cumulative(values: Iterable[float]) -> list[float]:
    out, acc = [], 0.0
    for value in values:
        acc += value
        out.append(acc)
    return out


def _reserve_levels(weights, profiles, keys, expected, offset) -> list[float]:
    curves = [_cumulative(p.get(k, 0.0) for k in keys) for p in profiles]
    mean_curve = _cumulative(expected)
    last, levels, prev = len(keys) - 1, [], offset
    for i, mean_level in enumerate(mean_curve):
        ahead = min(i + EARLY_SLOTS, last)
        quantile = _quantile([c[ahead] for c in curves], weights, RESERVE_QUANTILE)
        prev = max(prev, offset + max(quantile, mean_level))
        levels.append(prev)
    return levels


def _quantile(values: list[float], weights: list[float], q: float) -> float:
    pairs = sorted(zip(values, weights, strict=True))
    limit, acc = q * sum(weights), 0.0
    for value, weight in pairs:
        acc += weight
        if acc >= limit - 1e-12:
            return value
    return pairs[-1][0]


def _confidence(weights: list[float], penalty: float) -> float:
    effective = sum(weights) ** 2 / sum(w * w for w in weights)
    return round(min(1.0, effective / FULL_CONFIDENCE_DAYS) * penalty, 2)
