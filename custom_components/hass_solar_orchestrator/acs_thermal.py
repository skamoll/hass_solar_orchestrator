"""Calibración térmica observacional del termo ACS (Python puro, sin controles).

Filas de 5 minutos (contrato común): t, temp, end_temp, liters, kwh (+ pv/grid/batería/precio,
que aquí no se usan). Un campo necesario ausente invalida la fila: nunca se imputa.

Modelo por intervalo de h horas, con k = ua / (1000·C):
  T1 = Ta + (T - Ta)·exp(-k·h)                     pérdidas
  T2 = min(T1 + kwh / C, max_c)  si T < max_c      resistencia con corte de termostato
  T' = T2 - φ·(T2 - Tin),  φ = min(1, max(0, L - dead_l) / veff_l)   extracción

"single": mono nodo (dead_l = 0). "two_zone": aproximación estratificada sin estado; los
primeros dead_l litros de cada intervalo salen de la zona superior sin enfriar la sonda.
Ta y Tin no están en las filas: son supuestos fijos declarados, no ajustados.

Calibración por régimen con agregados por tramo continuo (robusto a sondas cuantizadas)
y pendiente Huber por el origen. Se elige el tipo por validación temporal fuera de muestra
(primer 70 % entrena, último 30 % valida) y se reajusta con todos los datos.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from statistics import median

VERSION = 1
STEP = timedelta(minutes=5)
STEP_H = 5 / 60
GAP_TOL = timedelta(seconds=60)
JOIN_TOL_C = 0.6
KWH_ON = 0.01
LITERS_ON = 0.5
MAX_LITERS = 1000.0
MAX_KWH = 2.0
TEMP_RANGE = (0.0, 100.0)
AMBIENT_C = 23.0  # supuestos alineados con heater_planner.ThermalModel
INLET_C = 16.0
DEFAULTS = {
    "cap_kwh_per_c": 0.104,
    "ua_w_per_k": 2.56,
    "veff_l": 80.0,
    "dead_l": 0.0,
    "max_c": 48.4,
    "ambient_c": AMBIENT_C,
    "inlet_c": INLET_C,
}
# Cotas físicas: fuera de ellas el ajuste se descarta y se usa el valor por defecto.
CAP_RANGE = (0.0201, 0.35)  # suelo copiado de acs_reserve (capacidad colapsada)
VEFF_RANGE = (20.0, 400.0)
KAPPA_MAX_H = 0.5
MAX_C_RANGE = (40.0, 90.0)
MIN_RUNS = 3
IDLE_MIN_STEPS = 12
IDLE_SETTLE_STEPS = 3
HEAT_MIN_KWH = 0.2
DRAW_MIN_L = 1.0
CUT_CLUSTER_C = 2.0
DEAD_GRID = (0.0, 2.0, 5.0, 10.0, 20.0)
KINDS = ("single", "two_zone")
TRAIN_FRAC = 0.7
MIN_TEST = 36
MIN_ROLL = 6
ROLL_STEPS = 12
WIN_REL = 0.95
WIN_ABS_C = 0.05
HIGH_CONF_TEST = 288
HUBER_K = 1.345


def fit_thermal(rows: list[dict]) -> dict:
    """Calibra el termo y devuelve un modelo serializable a JSON (sin NaN ni datetimes)."""
    steps = _clean(rows)
    val = _validate(steps)
    model = _build(steps, _choose(val))
    defaults = sorted(k for k, v in model["source"].items() if v == "default")
    model.update(
        version=VERSION,
        n_rows=len(rows or ()),
        n_valid=len(steps),
        fallback=defaults,
        status=_status(defaults, model["source"]),
        confidence=_confidence(defaults, val),
        validation=val or {"status": "insufficient", "n_valid": len(steps)},
        band_c=_band(val, model["kind"]),
        assumptions={"ambient_c": AMBIENT_C, "inlet_c": INLET_C},
    )
    return model


def predict_temp(
    model: dict, temp: float, liters: float, kwh: float, minutes: float = 5
) -> float:
    """Temperatura final tras `minutes` con `liters` extraídos y `kwh` entregados."""
    vals = [_num(v) for v in (temp, liters, kwh, minutes)]
    if None in vals:
        raise ValueError("entrada no numérica o no finita")
    temp, liters, kwh, minutes = (float(v) for v in vals)
    p = {**DEFAULTS, **((model or {}).get("params") or {})}
    cap, veff = p["cap_kwh_per_c"], p["veff_l"]
    if cap <= 0 or veff <= 0:
        raise ValueError("capacidad o volumen efectivo no válidos")
    amb, kappa = p["ambient_c"], p["ua_w_per_k"] / (1000.0 * cap)
    out = amb + (temp - amb) * math.exp(-kappa * max(0.0, minutes) / 60.0)
    if kwh > 0 and temp < p["max_c"]:
        out = min(out + kwh / cap, p["max_c"])
    phi = min(1.0, max(0.0, liters - p["dead_l"]) / veff)
    return out - phi * (out - p["inlet_c"])


# --- limpieza y tramos -------------------------------------------------------------------


def _num(v: object) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    return float(v) if math.isfinite(v) else None


def _step(row: object) -> dict | None:
    if not isinstance(row, dict):
        return None
    t = row.get("t")
    if not isinstance(t, datetime) or t.utcoffset() is None:
        return None
    t = t.astimezone(UTC)  # tiempo real: deduplicado, orden y huecos correctos en DST
    vals = [_num(row.get(k)) for k in ("temp", "end_temp", "liters", "kwh")]
    if None in vals:
        return None
    temp, end, liters, kwh = vals
    lo, hi = TEMP_RANGE
    if not (lo <= temp <= hi and lo <= end <= hi):
        return None
    if not (0 <= liters <= MAX_LITERS and 0 <= kwh <= MAX_KWH):
        return None
    return {"t": t, "temp": temp, "end": end, "liters": liters, "kwh": kwh}


def _clean(rows: list[dict] | None) -> list[dict]:
    out, seen = [], set()
    for row in rows or ():
        s = _step(row)
        if s and s["t"] not in seen:
            seen.add(s["t"])
            out.append(s)
    return sorted(out, key=lambda s: s["t"])


def _joined(a: dict, b: dict) -> bool:
    return abs(b["t"] - a["t"] - STEP) <= GAP_TOL and abs(b["temp"] - a["end"]) <= JOIN_TOL_C


def _segments(steps: list[dict]) -> list[list[dict]]:
    segs: list[list[dict]] = []
    for s in steps:
        if segs and _joined(segs[-1][-1], s):
            segs[-1].append(s)
        else:
            segs.append([s])
    return segs


def _regime(s: dict) -> str:
    heat, draw = s["kwh"] > KWH_ON, s["liters"] >= LITERS_ON
    if heat and draw:
        return "mixed"
    return "heat" if heat else "draw" if draw else "idle"


def _runs(segs: list[list[dict]]) -> dict[str, list[list[dict]]]:
    runs: dict[str, list[list[dict]]] = {"heat": [], "idle": [], "draw": [], "mixed": []}
    for seg in segs:
        cur = [seg[0]]
        for s in seg[1:]:
            if _regime(s) != _regime(cur[-1]):
                runs[_regime(cur[-1])].append(cur)
                cur = []
            cur.append(s)
        runs[_regime(cur[-1])].append(cur)
    return runs


# --- estimadores robustos ---------------------------------------------------------------


def _huber_slope(pts: list[tuple[float, float]]) -> tuple[float, float, int] | None:
    """Pendiente y = b·x por el origen (IRLS Huber). Devuelve (b, error típico, n)."""
    pts = [(x, y) for x, y in pts if x > 0]
    if len(pts) < MIN_RUNS:
        return None
    b = sum(y for _, y in pts) / sum(x for x, _ in pts)
    w, scale = [1.0] * len(pts), 0.0
    for _ in range(20):
        res = [y - b * x for x, y in pts]
        scale = 1.4826 * median([abs(r) for r in res])
        if scale <= 1e-12:
            break
        w = [min(1.0, HUBER_K * scale / abs(r)) if r else 1.0 for r in res]
        b = _wsum(w, pts, lambda x, y: x * y) / _wsum(w, pts, lambda x, _: x * x)
    return b, scale / math.sqrt(_wsum(w, pts, lambda x, _: x * x)), len(pts)


def _wsum(w: list[float], pts: list[tuple[float, float]], f) -> float:
    return sum(wi * f(x, y) for wi, (x, y) in zip(w, pts, strict=True))


def _loss_pts(runs: dict, amb: float) -> list[tuple[float, float]]:
    pts = []
    for run in runs["idle"]:
        run = run[IDLE_SETTLE_STEPS:]
        if len(run) >= IDLE_MIN_STEPS:
            x = sum((s["temp"] - amb) * STEP_H for s in run)
            pts.append((x, sum(s["temp"] - s["end"] for s in run)))
    return pts


def _heat_pts(runs: dict, kappa: float, amb: float) -> list[tuple[float, float]]:
    pts = []
    for run in runs["heat"]:
        x = sum(s["kwh"] for s in run)
        if x >= HEAT_MIN_KWH:
            y = sum(s["end"] - s["temp"] + kappa * (s["temp"] - amb) * STEP_H for s in run)
            pts.append((x, y))
    return pts


def _draw_pts(runs: dict, kappa: float, dead: float) -> list[tuple[float, float]]:
    pts = []
    for run in runs["draw"]:
        if sum(s["liters"] for s in run) >= DRAW_MIN_L:
            x = sum(max(0.0, s["liters"] - dead) * (s["temp"] - INLET_C) for s in run)
            loss = sum(kappa * (s["temp"] - AMBIENT_C) * STEP_H for s in run)
            pts.append((x, sum(s["temp"] - s["end"] for s in run) - loss))
    return pts


def _fit_draw(runs: dict, kappa: float, kind: str) -> tuple[float, tuple | None]:
    best = None
    for dead in DEAD_GRID if kind == "two_zone" else (0.0,):
        pts = _draw_pts(runs, kappa, dead)
        fit = _huber_slope(pts)
        if fit and fit[0] > 0:
            cost = sum(abs(y - fit[0] * x) for x, y in pts)
            if best is None or cost < best[0]:
                best = (cost, dead, fit)
    return (best[1], best[2]) if best else (0.0, None)


def _fit_cutoff(segs: list[list[dict]]) -> tuple[float, float, int] | None:
    """Corte: grupo superior de temperaturas donde la resistencia pasa a reposo sin extraer."""
    ends = [
        a["end"]
        for seg in segs
        for a, b in pairwise(seg)
        if _regime(a) == "heat" and _regime(b) == "idle"
    ]
    top = [e for e in ends if ends and e >= max(ends) - CUT_CLUSTER_C]
    if len(top) < MIN_RUNS:
        return None
    m = median(top)
    return m, 1.4826 * median([abs(e - m) for e in top]), len(top)


# --- construcción del modelo ------------------------------------------------------------


def _record(m: dict, name: str, fit: tuple | None, default: float, ok=lambda v: v > 0) -> float:
    m["samples"][name] = fit[2] if fit else 0
    if fit and ok(fit[0]):
        m["raw"][name], m["source"][name], m["se"][name] = fit[0], "fit", fit[1]
    else:
        m["raw"][name], m["source"][name] = default, "default"
    return m["raw"][name]


def _build(steps: list[dict], kind: str) -> dict:
    segs = _segments(steps)
    runs = _runs(segs)
    d = DEFAULTS
    m: dict = {"raw": {}, "source": {}, "se": {}, "samples": {}}
    kappa_def = d["ua_w_per_k"] / (1000.0 * d["cap_kwh_per_c"])
    loss = _huber_slope(_loss_pts(runs, AMBIENT_C))
    kappa = _record(m, "ua_w_per_k", loss, kappa_def, lambda v: 0 <= v <= KAPPA_MAX_H)
    heat = _huber_slope(_heat_pts(runs, kappa, AMBIENT_C))
    _record(m, "cap_kwh_per_c", heat, 1.0 / d["cap_kwh_per_c"], _inv_in(CAP_RANGE))
    dead, draw = _fit_draw(runs, kappa, kind)
    _record(m, "veff_l", draw, 1.0 / d["veff_l"], _inv_in(VEFF_RANGE))
    hottest = max((s["end"] for s in steps), default=d["max_c"])
    lo, hi = MAX_C_RANGE
    _record(m, "max_c", _fit_cutoff(segs), max(d["max_c"], hottest), lambda v: lo <= v <= hi)
    return _public(m, kind, dead)


def _inv_in(bounds: tuple[float, float]):
    """Validador para estimadores inversos (1/C, 1/V) con cotas en unidades públicas."""
    lo, hi = bounds
    return lambda v: v > 0 and lo <= 1.0 / v <= hi


def _public(m: dict, kind: str, dead: float) -> dict:
    raw, se = m["raw"], m["se"]
    cap = 1.0 / raw["cap_kwh_per_c"]
    params = {
        "cap_kwh_per_c": cap,
        "ua_w_per_k": raw["ua_w_per_k"] * 1000.0 * cap,
        "veff_l": 1.0 / raw["veff_l"],
        "dead_l": dead,
        "max_c": raw["max_c"],
        "ambient_c": AMBIENT_C,
        "inlet_c": INLET_C,
    }
    stderr = {k: _abs_se(k, params[k], raw[k], v) for k, v in se.items()}
    return {
        "kind": kind,
        "params": {k: round(v, 6) for k, v in params.items()},
        "stderr": stderr,
        "source": dict(m["source"]),
        "samples": dict(m["samples"]),
    }


def _abs_se(name: str, value: float, raw: float, se: float) -> float:
    """Error típico en unidades públicas (relativo del estimador bruto · valor)."""
    if name == "max_c":
        return round(se, 4)
    return round(abs(value) * se / raw, 6) if raw > 0 else 0.0


# --- validación temporal ----------------------------------------------------------------


def _validate(steps: list[dict]) -> dict | None:
    cut = int(len(steps) * TRAIN_FRAC)
    train, test = steps[:cut], steps[cut:]
    if not train or len(test) < MIN_TEST:
        return None
    out = {
        "train_end": train[-1]["t"].isoformat(),
        "test_start": test[0]["t"].isoformat(),
        "n_train": len(train),
        "n_test": len(test),
    }
    for kind in KINDS:
        out[kind] = _score(_build(train, kind), test)
    out["metric"] = "h1" if out["single"]["h1"]["n"] >= MIN_ROLL else "step"
    return out


def _score(model: dict, steps: list[dict]) -> dict:
    one = [abs(_pred(model, s["temp"], s) - s["end"]) for s in steps]
    roll = [abs(_roll(model, w) - w[-1]["end"]) for w in _windows(steps)]
    return {"step": _stats(one), "h1": _stats(roll)}


def _pred(model: dict, temp: float, s: dict) -> float:
    return predict_temp(model, temp, s["liters"], s["kwh"])


def _roll(model: dict, win: list[dict]) -> float:
    temp = win[0]["temp"]
    for s in win:
        temp = _pred(model, temp, s)
    return temp


def _windows(steps: list[dict]) -> list[list[dict]]:
    return [
        seg[i : i + ROLL_STEPS]
        for seg in _segments(steps)
        for i in range(0, len(seg) - ROLL_STEPS + 1, ROLL_STEPS)
    ]


def _stats(errs: list[float]) -> dict:
    if not errs:
        return {"n": 0}
    e = sorted(errs)
    return {
        "n": len(e),
        "mae": round(sum(e) / len(e), 4),
        "rmse": round(math.sqrt(sum(x * x for x in e) / len(e)), 4),
        "p90": round(e[int(0.9 * (len(e) - 1))], 4),
    }


def _choose(val: dict | None) -> str:
    """Two-zone solo si mejora fuera de muestra más que el umbral; si no, mono nodo."""
    if not val:
        return "single"
    a, b = val["single"][val["metric"]], val["two_zone"][val["metric"]]
    if not a.get("n") or not b.get("n"):
        return "single"
    better = b["mae"] < a["mae"] * WIN_REL and a["mae"] - b["mae"] > WIN_ABS_C
    return "two_zone" if better else "single"


def _status(defaults: list[str], source: dict) -> str:
    if not defaults:
        return "ok"
    return "fallback" if len(defaults) == len(source) else "partial"


def _confidence(defaults: list[str], val: dict | None) -> str:
    if defaults or not val:
        return "low"
    return "high" if val["n_test"] >= HIGH_CONF_TEST else "medium"


def _band(val: dict | None, kind: str) -> float | None:
    """p90 del error absoluto fuera de muestra (°C) para el horizonte de la métrica."""
    if not val:
        return None
    return val[kind][val["metric"]].get("p90")
