"""Prior térmico ACS desde historial (Python puro, sin controles).

build_prior: hasta 30 días locales (Europe/Madrid, DST incluido) completos y continuos de
filas del contrato acs_thermal -> fit_thermal -> JSON con capacidad y pérdidas. Solo se
exportan esos dos parámetros (los de dos zonas, veff/dead_l, y el corte nunca se transfieren)
y se juzgan con el error h1 del modelo mono nodo. Determinista: no lee el reloj.

validate_prior: entrada, frescura (<= 35 días), muestras, error h1 <= 2 °C y cercanía a la
referencia (15 % capacidad, 25 % pérdidas). apply_prior/clear_prior: valor de referencia de
baja confianza en HeaterLearner, solo con origen por defecto y sin muestras de capacidad.

HeaterLearner.from_dict conserva cap_source="history" con el valor guardado; restore_learner
lo descarta (valores y origen) y reaplica solo el prior vigente, así un prior caducado o un
valor configurado prevalecen.
El archivo opcional /config/acs_prior_<entry_id>.json se lee con load_prior (E/S bloqueante:
ejecutar en el executor de HA).
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .acs_thermal import DEFAULTS, MIN_RUNS, STEP, _clean, _num, fit_thermal
from .heater_planner import HeaterLearner, HeaterModel

VERSION = 1
SOURCE = "history"
MADRID = ZoneInfo("Europe/Madrid")
MAX_DAYS = 30
MIN_DAYS = 7
DAY_COVERAGE = 0.95  # filas válidas por día local sobre los slots de 5 min reales
MIN_VALID = 1900  # ~7 días al 95 %
MIN_H1 = 24
MAX_MAE_C = 2.0
MAX_AGE_DAYS = 35
KEYS = ("cap_kwh_per_c", "ua_w_per_k")
REF = {k: DEFAULTS[k] for k in KEYS}
TOL = {"cap_kwh_per_c": 0.15, "ua_w_per_k": 0.25}
EPS = 1e-9
_ENTRY_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


# --- construcción -------------------------------------------------------------------------


def build_prior(rows: list[dict] | None, entry_id: str) -> dict:
    """Prior JSON (status ok|rejected) a partir de filas; sin reloj interno."""
    base = {"version": VERSION, "entry_id": str(entry_id), "source": SOURCE}
    rows = list(rows or ())
    days = _complete_run(_clean(rows))
    if len(days) < MIN_DAYS:
        return {**base, "status": "rejected", "reason": "insufficient_days", "days": len(days)}
    lo, hi = _bounds(days[0])[0], _bounds(days[-1])[1]
    picked = [r for r in rows or () if _inside(r, lo, hi)]
    prior = {**base, **_summary(fit_thermal(picked))}
    prior.update(days=len(days), through=days[-1].isoformat())
    reason = _problem(prior)
    return {**prior, "status": "rejected" if reason else "ok", "reason": reason}


def _bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time(), MADRID).astimezone(UTC)
    end = datetime.combine(day + timedelta(days=1), time(), MADRID).astimezone(UTC)
    return start, end


def _slots(day: date) -> int:
    start, end = _bounds(day)  # en UTC: 276/300 slots en los días de cambio de hora
    return (end - start) // STEP


def _complete_run(steps: list[dict]) -> list[date]:
    """Último tramo de días locales completos consecutivos (máx. MAX_DAYS)."""
    size = int(STEP.total_seconds())
    buckets = {int(s["t"].timestamp()) // size for s in steps}  # robusto a desfases
    counts = Counter(datetime.fromtimestamp(b * size, MADRID).date() for b in buckets)
    run: list[date] = []
    for day in sorted(d for d, n in counts.items() if n >= DAY_COVERAGE * _slots(d)):
        if run and day - run[-1] != timedelta(days=1):
            run = []
        run.append(day)
    return run[-MAX_DAYS:]


def _inside(row: object, lo: datetime, hi: datetime) -> bool:
    t = row.get("t") if isinstance(row, dict) else None
    return isinstance(t, datetime) and t.utcoffset() is not None and lo <= t < hi


def _summary(model: dict) -> dict:
    h1 = ((model.get("validation") or {}).get("single") or {}).get("h1") or {}
    params = model["params"]
    return {
        "cap_kwh_per_c": round(params["cap_kwh_per_c"], 5),
        "ua_w_per_k": round(params["ua_w_per_k"], 4),
        "mae_c": h1.get("mae"),
        "n_h1": h1.get("n", 0),
        "n_valid": model["n_valid"],
        "fit": {k: model["source"][k] for k in KEYS},
        "samples": {k: model["samples"][k] for k in KEYS},
    }


# --- validación ---------------------------------------------------------------------------


def _int(v: object) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _near(p: Mapping) -> bool:
    for k in KEYS:
        v = _num(p.get(k))
        if v is None or abs(v / REF[k] - 1.0) > TOL[k] + EPS:
            return False
    return True


def _problem(p: Mapping) -> str | None:
    fit, samples = p.get("fit"), p.get("samples")
    if not isinstance(fit, Mapping) or any(fit.get(k) != "fit" for k in KEYS):
        return "not_fitted"
    if not isinstance(samples, Mapping) or any(
        (_int(samples.get(k)) or 0) < MIN_RUNS for k in KEYS
    ):
        return "samples"
    days, n_valid, n_h1 = (_int(p.get(k)) for k in ("days", "n_valid", "n_h1"))
    if days is None or not MIN_DAYS <= days <= MAX_DAYS:
        return "days"
    if n_valid is None or n_valid < MIN_VALID:
        return "samples"
    if not _h1_ok(n_h1, n_valid, _num(p.get("mae_c"))):
        return "validation"
    return None if _near(p) else "far_from_reference"


def _h1_ok(n_h1: int | None, n_valid: int, mae: float | None) -> bool:
    """Métricas h1 posibles: MIN_H1 <= n_h1 <= n_valid y 0 <= mae <= MAX_MAE_C."""
    n_ok = n_h1 is not None and MIN_H1 <= n_h1 <= n_valid
    return n_ok and mae is not None and 0.0 <= mae <= MAX_MAE_C


def _date(v: object) -> date | None:
    try:
        return date.fromisoformat(v) if isinstance(v, str) else None
    except ValueError:
        return None


def validate_prior(raw: object, entry_id: str, now: datetime) -> dict | None:
    """Prior normalizado o None si no es aplicable en `now` (aware)."""
    if not isinstance(raw, Mapping) or not isinstance(now, datetime) or now.utcoffset() is None:
        return None
    head = (raw.get("version"), raw.get("source"), raw.get("status"), raw.get("entry_id"))
    if head != (VERSION, SOURCE, "ok", entry_id):
        return None
    through = _date(raw.get("through"))
    age = (now.astimezone(MADRID).date() - through).days if through else -1
    if not 0 < age <= MAX_AGE_DAYS or _problem(raw):
        return None
    return {
        "cap_kwh_per_c": float(raw["cap_kwh_per_c"]),
        "ua_w_per_k": float(raw["ua_w_per_k"]),
        "days": raw["days"],
        "mae_c": float(raw["mae_c"]),
        "through": through.isoformat(),
        "source": SOURCE,
    }


# --- learner ------------------------------------------------------------------------------


def apply_prior(learner: HeaterLearner, prior: Mapping | None) -> bool:
    """Capacidad (y pérdidas sin muestras UA) de referencia; no toca muestras ni límites."""
    ok = isinstance(prior, Mapping) and prior.get("source") == SOURCE and _near(prior)
    if not ok or learner.cap_source not in ("default", SOURCE) or learner.c_samples:
        return False
    learner.model.cap_kwh_per_c = float(prior["cap_kwh_per_c"])
    if not learner.k_samples:
        learner.model.ua_w_per_k = float(prior["ua_w_per_k"])
    learner.cap_source = SOURCE  # cap_confidence sigue "low": solo cuenta "learned"
    return True


def clear_prior(learner: HeaterLearner) -> None:
    """Vuelve a los valores por defecto solo si el prior sigue sin muestras válidas."""
    if learner.cap_source != SOURCE or learner.c_samples:
        return
    ref = HeaterModel()
    learner.model.cap_kwh_per_c = ref.cap_kwh_per_c
    if not learner.k_samples:
        learner.model.ua_w_per_k = ref.ua_w_per_k
    learner.cap_source = "default"


def restore_learner(
    raw: Mapping[str, Any] | None,
    prior: Mapping | None = None,
    defaults: HeaterModel | None = None,
) -> HeaterLearner:
    """from_dict que no confunde un prior guardado con un valor configurado o por defecto."""
    learner = HeaterLearner.from_dict(_strip_history(raw), defaults)
    apply_prior(learner, prior)
    return learner


def _strip_history(raw: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    calib = raw.get("calibration") if isinstance(raw, Mapping) else None
    if not isinstance(calib, Mapping) or calib.get("cap_source") != SOURCE:
        return raw
    model = dict(raw["model"]) if isinstance(raw.get("model"), Mapping) else {}
    model.pop("cap_kwh_per_c", None)
    if not raw.get("k_samples"):
        model.pop("ua_w_per_k", None)
    calib = {k: v for k, v in calib.items() if k != "cap_source"}
    return {**raw, "model": model, "calibration": calib}


# --- archivo local opcional ---------------------------------------------------------------


def prior_path(config_dir: str | Path, entry_id: str) -> Path:
    if not isinstance(entry_id, str) or not _ENTRY_RE.fullmatch(entry_id):
        raise ValueError("entry_id no válido para nombre de archivo")
    return Path(config_dir) / f"acs_prior_{entry_id}.json"


def load_prior(config_dir: str | Path, entry_id: str, now: datetime) -> dict | None:
    """Lee y valida el prior local; ausente, ilegible o inválido -> None."""
    try:
        raw = json.loads(prior_path(config_dir, entry_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return validate_prior(raw, entry_id, now)
