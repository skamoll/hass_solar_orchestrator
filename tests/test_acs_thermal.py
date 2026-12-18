"""Tests de calibración térmica ACS con datos sintéticos deterministas."""

from __future__ import annotations

import json
import math
import random
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.hass_solar_orchestrator.acs_thermal import (
    AMBIENT_C,
    DEFAULTS,
    INLET_C,
    _clean,
    _segments,
    fit_thermal,
    predict_temp,
)

MADRID = ZoneInfo("Europe/Madrid")
T0 = datetime(2026, 11, 2, tzinfo=MADRID)
POWER_KWH = 1.054 * 5 / 60
BIG_DRAWS = {7 * 60: 12.0, 7 * 60 + 5: 20.0, 21 * 60: 30.0}  # volúmenes distintos: dead_l


def _true(kind: str = "single", dead: float = 0.0) -> dict:
    params = {
        "cap_kwh_per_c": 0.1163,
        "ua_w_per_k": 1.5,
        "veff_l": 100.0,
        "dead_l": dead,
        "max_c": 58.0,
        "ambient_c": AMBIENT_C,
        "inlet_c": INLET_C,
    }
    return {"kind": kind, "params": params}


def _heating(hm: int) -> bool:
    return 11 * 60 <= hm < 16 * 60 or 2 * 60 <= hm < 2 * 60 + 30


def _kwh(true: dict, temp: float, hm: int, cut: bool) -> float:
    p = true["params"]
    if cut or not _heating(hm):
        return 0.0
    kappa = p["ua_w_per_k"] / (1000 * p["cap_kwh_per_c"])
    base = AMBIENT_C + (temp - AMBIENT_C) * math.exp(-kappa * 5 / 60)
    return max(0.0, min(POWER_KWH, (p["max_c"] - base) * p["cap_kwh_per_c"]))


def _simulate(true: dict, days: int = 10, small_l: float = 2.0, seed: int = 7) -> list[dict]:
    rng = random.Random(seed)
    temps, steps, cut = [45.0], [], False
    for i in range(days * 288):
        t = T0 + timedelta(minutes=5 * i)
        hm = t.hour * 60 + t.minute
        small = small_l if rng.random() < 0.03 else 0.0
        liters = BIG_DRAWS.get(hm, small)
        cut = temps[-1] >= true["params"]["max_c"] - 1e-9 or (cut and temps[-1] > 52.0)
        kwh = _kwh(true, temps[-1], hm, cut)
        steps.append((t, liters, kwh))
        temps.append(predict_temp(true, temps[-1], liters, kwh))
    meas = [round((x + rng.gauss(0, 0.1)) / 0.5) * 0.5 for x in temps]
    return [
        {"t": t, "temp": meas[i], "end_temp": meas[i + 1], "liters": liters, "kwh": kwh,
         "pv_kwh": None, "grid_kwh": kwh, "discharge_kwh": 0.0, "price": 0.15}
        for i, (t, liters, kwh) in enumerate(steps)
    ]


def test_recovers_single_node_parameters_and_is_json_safe() -> None:
    model = fit_thermal(_simulate(_true()))
    p = model["params"]
    json.dumps(model, allow_nan=False)
    assert model["kind"] == "single"
    assert model["status"] == "ok" and model["fallback"] == []
    assert model["confidence"] == "high"
    assert p["cap_kwh_per_c"] == pytest.approx(0.1163, rel=0.08)
    assert p["ua_w_per_k"] == pytest.approx(1.5, rel=0.35)
    assert p["veff_l"] == pytest.approx(100.0, rel=0.15)
    assert p["max_c"] == pytest.approx(58.0, abs=1.0)
    assert p["dead_l"] == 0.0
    assert all(v >= 0 for v in model["stderr"].values())
    assert model["band_c"] is not None and model["band_c"] < 2.0


def test_two_zone_selected_out_of_sample_when_sensor_is_stratified() -> None:
    model = fit_thermal(_simulate(_true("two_zone", dead=10.0), small_l=4.0))
    val = model["validation"]
    assert model["kind"] == "two_zone"
    assert model["params"]["dead_l"] == 10.0
    metric = val["metric"]
    assert val["two_zone"][metric]["mae"] < val["single"][metric]["mae"]


def test_validation_is_chronological() -> None:
    model = fit_thermal(_simulate(_true(), days=4))
    val = model["validation"]
    assert datetime.fromisoformat(val["train_end"]) < datetime.fromisoformat(val["test_start"])
    assert val["n_train"] + val["n_test"] == model["n_valid"]


def test_scarce_data_falls_back_with_low_confidence() -> None:
    rows = _simulate(_true(), days=1)[:10]
    model = fit_thermal(rows)
    json.dumps(model, allow_nan=False)
    assert model["status"] == "fallback" and model["confidence"] == "low"
    assert model["kind"] == "single"
    assert model["validation"]["status"] == "insufficient"
    assert model["params"]["cap_kwh_per_c"] == DEFAULTS["cap_kwh_per_c"]
    assert set(model["fallback"]) == {"cap_kwh_per_c", "ua_w_per_k", "veff_l", "max_c"}
    assert fit_thermal([])["status"] == "fallback"
    assert 40.0 < predict_temp(model, 45.0, 0.0, 0.0) <= 45.0


def test_clean_ignores_missing_invalid_and_duplicates_without_imputing() -> None:
    good = {"t": T0, "temp": 50.0, "end_temp": 49.5, "liters": 0.0, "kwh": 0.0}
    bad = [
        {**good, "t": T0 + timedelta(minutes=5), "temp": None},
        {**good, "t": T0 + timedelta(minutes=10), "liters": None},
        {**good, "t": T0 + timedelta(minutes=15), "kwh": float("nan")},
        {**good, "t": T0 + timedelta(minutes=20), "liters": -3.0},
        {**good, "t": datetime(2026, 11, 2, 0, 25)},
        {**good, "t": T0 + timedelta(minutes=30), "temp": True},
        "no es dict",
    ]
    later = {**good, "t": T0 + timedelta(minutes=5), "temp": 49.5, "end_temp": 49.0}
    steps = _clean([later, *bad, good, {**good, "end_temp": 10.0}])
    assert [s["t"] for s in steps] == [T0, T0 + timedelta(minutes=5)]
    assert steps[0]["end"] == 49.5


def test_segments_break_on_gaps_and_temperature_jumps() -> None:
    def row(minute: int, temp: float, end: float) -> dict:
        t = T0 + timedelta(minutes=minute)
        return {"t": t, "temp": temp, "end_temp": end, "liters": 0.0, "kwh": 0.0}

    rows = [row(0, 50, 50), row(5, 50, 49.5), row(15, 49.5, 49.5), row(20, 45, 45)]
    assert [len(s) for s in _segments(_clean(rows))] == [2, 1, 1]


def test_dst_fall_back_keeps_repeated_hour_in_one_segment() -> None:
    base = datetime(2026, 10, 25, 0, 0, tzinfo=UTC)
    rows = [
        {"t": (base + timedelta(minutes=5 * i)).astimezone(MADRID), "temp": 50.0,
         "end_temp": 50.0, "liters": 0.0, "kwh": 0.0}
        for i in range(36)
    ]
    steps = _clean(rows)
    assert len(steps) == len(rows)
    assert len(_segments(steps)) == 1


def test_implausible_fit_falls_back_to_default() -> None:
    rows = _simulate(_true(), days=4)
    for r in rows:
        r["kwh"] *= 20  # capacidad aparente imposible (> 0.35 kWh/°C)
    model = fit_thermal(rows)
    assert model["source"]["cap_kwh_per_c"] == "default"
    assert "cap_kwh_per_c" in model["fallback"] and model["confidence"] == "low"


def test_predict_respects_cutoff_inlet_monotonicity_and_minutes() -> None:
    m = _true()
    assert predict_temp(m, 58.0, 0.0, 0.5) < 58.0
    assert predict_temp(m, 57.0, 0.0, 1.0) == pytest.approx(58.0)
    heats = [predict_temp(m, 40.0, 0.0, k) for k in (0.0, 0.03, 0.06, 0.09)]
    assert heats == sorted(heats)
    draws = [predict_temp(m, 50.0, liters, 0.0) for liters in (0.0, 5.0, 20.0, 60.0)]
    assert draws == sorted(draws, reverse=True)
    assert predict_temp(m, 50.0, 500.0, 0.0) == pytest.approx(INLET_C)
    assert predict_temp(m, 50.0, 0.0, 0.0, 60) < predict_temp(m, 50.0, 0.0, 0.0, 5) < 50.0
    assert predict_temp(m, 50.0, 0.0, 0.0, 0) == pytest.approx(50.0)
    two = _true("two_zone", dead=10.0)
    assert predict_temp(two, 50.0, 8.0, 0.0) == pytest.approx(predict_temp(two, 50.0, 0.0, 0.0))
    with pytest.raises(ValueError):
        predict_temp(m, float("nan"), 0.0, 0.0)
