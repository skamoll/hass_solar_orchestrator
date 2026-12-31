"""Reconstruct 5-minute hot-water history rows from Home Assistant series.

Pure Python. Each row starts at ``t`` (aware Europe/Madrid) and holds temp/end_temp (°C),
liters, kwh, pv_kwh, grid_kwh, discharge_kwh and price, each numeric or None. Extra keys:
``src`` (chosen source), ``coverage`` (covered fraction per integrated power) and
``flags`` (counter resets/jumps, source discrepancies).

* Grid and integration run on UTC instants, so DST days give 276 or 300 rows.
* grid_w > 0 imports and battery_w > 0 discharges; only that sign is integrated.
* Powers are step functions held until the next sample or their expiry. HA logs on
  change only, so a steady value older than its expiry becomes a gap (None), never an
  invented value. Partial coverage yields None, never a scaled-up estimate.
* Counters are preferred over powers. Equal valid neighbours prove a counter was flat
  even across long silences; a decrease is a reset and voids the interval.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

MADRID = ZoneInfo("Europe/Madrid")
STEP_S = 300
STEP = timedelta(seconds=STEP_S)
POWER_KEYS = ("heater_w", "p10_w", "pv_w", "grid_w", "battery_w")
COUNTER_KEYS = ("water_total", "energy_total")
KEYS = frozenset((*POWER_KEYS, *COUNTER_KEYS, "temp", "price"))
_H = 3600
# Heater meters sit flat at 0 W for hours; inverter series report every few seconds, so a
# longer silence there is an outage. Temp/price also hold across equal neighbours.
EXPIRY_S = {
    "temp": _H,
    "price": 2 * _H,
    **dict.fromkeys(("heater_w", "p10_w"), 6 * _H),
    **dict.fromkeys(("pv_w", "grid_w", "battery_w"), 30 * 60),
}
COUNTER_EXPIRY_S = 12 * _H
RANGES = {
    "temp": (-20.0, 110.0),
    "price": (-1.0, 10.0),
    **dict.fromkeys(COUNTER_KEYS, (0.0, math.inf)),
    **dict.fromkeys(POWER_KEYS, (-50_000.0, 50_000.0)),
}
# Largest plausible counter increase per interval: 30 L/min and 10 kW.
MAX_STEP = {"water_total": 30.0 * STEP_S / 60, "energy_total": 10.0 * STEP_S / _H}
MIN_COVERAGE = 1.0
DISC_ABS_KWH = 0.02
DISC_REL = 0.25
_EPS = 1e-9

Series = tuple[list[datetime], list[float | None]]


def _aware(ts: object, name: str) -> datetime:
    if not isinstance(ts, datetime) or ts.utcoffset() is None:
        raise ValueError(f"{name}: se requiere datetime aware")
    return ts.astimezone(UTC)


def _floor(ts: datetime) -> datetime:
    epoch = int(ts.timestamp())
    return datetime.fromtimestamp(epoch - epoch % STEP_S, UTC)


def _num(key: str, value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    lo, hi = RANGES[key]
    v = float(value)
    return v if math.isfinite(v) and lo <= v <= hi else None


def _clean(key: str, samples: Iterable[tuple[datetime, float | None]]) -> Series:
    if key not in KEYS:
        raise ValueError(f"fuente desconocida: {key}")
    by_ts = {_aware(ts, key): _num(key, v) for ts, v in samples}
    times = sorted(by_ts)
    return times, [by_ts[t] for t in times]


def _held(vals: list[float | None], i: int) -> float | None:
    """Value proven unchanged at sample i: equal valid neighbours on both sides."""
    prev = next((vals[j] for j in range(i, -1, -1) if vals[j] is not None), None)
    nxt = next((vals[j] for j in range(i + 1, len(vals)) if vals[j] is not None), None)
    return prev if prev is not None and prev == nxt else None


def _step_at(ser: Series | None, x: datetime, expiry_s: float) -> float | None:
    """Last value at x within expiry, or beyond it when equal neighbours prove it held."""
    if ser is None:
        return None
    times, vals = ser
    i = bisect_right(times, x) - 1
    if i < 0:
        return None
    if vals[i] is not None and (x - times[i]).total_seconds() <= expiry_s:
        return vals[i]
    return _held(vals, i)


def _integrate(
    ser: Series | None, a: datetime, b: datetime, expiry_s: float
) -> tuple[float | None, float]:
    """kWh of max(W, 0) over [a, b) and covered fraction; None unless fully covered."""
    if ser is None:
        return None, 0.0
    times, vals = ser
    expiry = timedelta(seconds=expiry_s)
    energy = covered = 0.0
    i = max(bisect_right(times, a) - 1, 0)
    while i < len(times) and times[i] < b:
        ts, v = times[i], vals[i]
        nxt = times[i + 1] if i + 1 < len(times) else b
        lo, hi = max(ts, a), min(b, nxt, ts + expiry)
        if v is not None and hi > lo:
            seconds = (hi - lo).total_seconds()
            covered += seconds
            energy += max(v, 0.0) * seconds
        i += 1
    cov = covered / STEP_S
    value = energy / 3.6e6 if cov >= MIN_COVERAGE - _EPS else None
    return value, round(cov, 4)


def _delta(
    ser: Series | None, key: str, a: datetime, b: datetime, flags: list[str]
) -> float | None:
    if ser is None:
        return None
    times, vals = ser
    ca, cb = _step_at(ser, a, COUNTER_EXPIRY_S), _step_at(ser, b, COUNTER_EXPIRY_S)
    inside = vals[bisect_right(times, a) : bisect_right(times, b)]
    known = [v for v in (ca, *inside, cb) if v is not None]
    if any(y < x - _EPS for x, y in pairwise(known)):
        flags.append(f"{key}_reset")
        return None
    if ca is None or cb is None:
        return None
    if cb - ca > MAX_STEP[key]:
        flags.append(f"{key}_jump")
        return None
    return cb - ca


def _power(
    s: dict[str, Series], key: str, a: datetime, b: datetime, coverage: dict[str, float]
) -> float | None:
    value, coverage[key] = _integrate(s.get(key), a, b, EXPIRY_S[key])
    return value


def _energy(
    s: dict[str, Series], a: datetime, b: datetime, coverage: dict, flags: list[str]
) -> tuple[float | None, str | None]:
    cands = [("energy_total", _delta(s.get("energy_total"), "energy_total", a, b, flags))]
    cands += [(k, _power(s, k, a, b, coverage)) for k in ("heater_w", "p10_w")]
    known = [(k, v) for k, v in cands if v is not None]
    if not known:
        return None, None
    src, val = known[0]
    if any(abs(v - val) > max(DISC_ABS_KWH, DISC_REL * max(v, val)) for _, v in known[1:]):
        flags.append("kwh_discrepancy")
    return val, src


def _row(s: dict[str, Series], a: datetime) -> dict:
    b = a + STEP
    flags: list[str] = []
    coverage: dict[str, float] = {}
    liters = _delta(s.get("water_total"), "water_total", a, b, flags)
    kwh, kwh_src = _energy(s, a, b, coverage, flags)
    return {
        "t": a.astimezone(MADRID),
        "temp": _step_at(s.get("temp"), a, EXPIRY_S["temp"]),
        "end_temp": _step_at(s.get("temp"), b, EXPIRY_S["temp"]),
        "liters": liters,
        "kwh": kwh,
        "pv_kwh": _power(s, "pv_w", a, b, coverage),
        "grid_kwh": _power(s, "grid_w", a, b, coverage),
        "discharge_kwh": _power(s, "battery_w", a, b, coverage),
        "price": _step_at(s.get("price"), a, EXPIRY_S["price"]),
        "src": {"liters": "water_total" if liters is not None else None, "kwh": kwh_src},
        "coverage": coverage,
        "flags": flags,
    }


def reconstruct(
    series: dict[str, list[tuple[datetime, float | None]]], start: datetime, end: datetime
) -> list[dict]:
    """Return 5-minute rows covering [start, end), both floored to the 5-minute grid."""
    first, last = _floor(_aware(start, "start")), _floor(_aware(end, "end"))
    clean = {key: _clean(key, samples) for key, samples in series.items()}
    count = max(int((last - first).total_seconds()) // STEP_S, 0)
    return [_row(clean, first + i * STEP) for i in range(count)]
