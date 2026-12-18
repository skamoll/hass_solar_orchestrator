"""Tests for the ACS partial-day holdout (synthetic data, fake thermal/habits models)."""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.hass_solar_orchestrator import acs_replay
from custom_components.hass_solar_orchestrator.acs_replay import (
    STEP_KWH,
    evaluate_holdout,
    replay,
)

TZ = ZoneInfo("Europe/Madrid")
STEP = timedelta(minutes=5)
TRUE_MODEL = {"params": {"cap_kwh_per_c": 0.08}}  # differs from the 0.104 live reference


def fake_predict(model, temp, liters, kwh, minutes=5):
    cap = ((model or {}).get("params") or {}).get("cap_kwh_per_c", 0.104)
    t = temp + kwh / cap
    t = 20.0 + (t - 20.0) * math.exp(-0.0246 * minutes / 60)
    return t - liters / 80.0 * max(0.0, t - 15.0)


def fake_fit(rows):
    return TRUE_MODEL


def fake_forecast(rows, now, holidays=(), vacations=()):
    start = now.astimezone(UTC)
    slots = []
    for k in range(288):
        lt = (start + k * STEP).astimezone(TZ)
        draw = lt.hour in (7, 8, 20) and lt.minute < 30
        slots.append({"t": lt, "liters": 5.0 if draw else 0.0,
                      "reserve_liters": 6.0 if draw else 0.0})
    return {"slots": slots, "days": 3}


def midnight(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=TZ)


def make_rows(start: date, days: int) -> list[dict]:
    t = midnight(start).astimezone(UTC)
    end = midnight(start + timedelta(days=days)).astimezone(UTC)
    temp, rows = 45.0, []
    while t < end:
        lt = t.astimezone(TZ)
        liters = 5.0 if lt.hour in (7, 20) and lt.minute < 30 else 0.0
        kwh = STEP_KWH if 5 <= lt.hour < 7 and temp < 48.0 else 0.0
        end_temp = fake_predict(TRUE_MODEL, temp, liters, kwh)
        pv = 0.2 if 10 <= lt.hour < 16 else 0.0
        rows.append({
            "t": lt, "temp": temp, "end_temp": end_temp, "liters": liters, "kwh": kwh,
            "pv_kwh": pv, "surplus_kwh": pv, "grid_kwh": kwh, "discharge_kwh": 0.0,
            "price": 0.1 if lt.hour < 8 else 0.2,
        })
        temp, t = end_temp, t + STEP
    return rows


def split(day: date, hours: float | None = None, history_days: int = 2):
    rows = make_rows(day - timedelta(days=history_days), history_days + 1)
    cut = midnight(day)
    hist = [r for r in rows if r["t"] < cut]
    obs = [r for r in rows if r["t"] >= cut]
    if hours is not None:
        obs = obs[: int(hours * 12)]
    return hist, obs


def run(hist, obs, **kw):
    kw = {"fit": fake_fit, "predict": fake_predict, "forecast": fake_forecast,
          "comfort_times": None, **kw}
    return evaluate_holdout(hist, obs, **kw)


DAY = date(2026, 3, 5)


def test_no_leakage_and_history_after_midnight_dropped():
    seen = []

    def spy_fit(rows):
        seen.append(max(r["t"] for r in rows))
        return TRUE_MODEL

    def spy_forecast(rows, now, holidays=(), vacations=()):
        seen.append(max(r["t"] for r in rows))
        return fake_forecast(rows, now)

    hist, obs = split(DAY, 10)
    out = run(hist + obs, obs, fit=spy_fit, forecast=spy_forecast)
    assert out["input"]["history_dropped"] == len(obs)
    assert seen and all(t < midnight(DAY) for t in seen)


def test_partial_day_counts_only_complete_hours():
    hist, obs = split(DAY, 10.5)
    out = run(hist, obs)
    json.dumps(out)
    assert out["elapsed"]["hours"] == 10
    assert out["elapsed"]["rows"] == 120
    assert out["elapsed"]["cut_reason"] == "hora en curso incompleta"
    assert out["elapsed"]["until"] == "2026-03-05T10:00:00+01:00"
    assert obs[84]["t"].hour == 7 and obs[84]["t"].minute == 0
    assert obs[84]["temp"] == pytest.approx(48.356, abs=1e-3)  # 05-07 h heating reaches 48
    for name in ("real", "plan", "candidate"):
        assert out[name]["windows"] == {"07:00": True}
        assert out[name]["windows_known"] == 1
        assert out[name]["window_hit_rate"] == 1
    assert out["sim_skipped"] is None
    reserve = out["forecast"]["reserve"]
    assert [r["window"] for r in reserve["elapsed"]] == ["07:00"]
    assert [r["window"] for r in reserve["pending"]] == ["20:00"]
    assert "reserve" not in out["candidate"]


def test_cold_observation_misses_real_window():
    hist, obs = split(DAY, 10.5)
    obs[84] = dict(obs[84], temp=32.0)
    real = run(hist, obs)["real"]
    assert real["windows"] == {"07:00": False}
    assert real["windows_known"] == 1 and real["window_hit_rate"] == 0


def test_no_windows_elapsed_gives_none():
    hist, obs = split(DAY, 6)
    out = run(hist, obs)
    for name in ("real", "plan", "candidate"):
        assert out[name]["windows_known"] == 0
        assert out[name]["window_hit_rate"] is None
    assert len(out["forecast"]["reserve"]["pending"]) == 2


def test_gap_cuts_elapsed_span():
    hist, obs = split(DAY, 10)
    del obs[3 * 12 + 2]  # 03:10
    out = run(hist, obs)
    assert out["elapsed"]["hours"] == 3
    assert out["elapsed"]["cut_reason"].startswith("hueco")
    assert out["thermal"]["60min"]["model"]["n"] > 3 * 12  # chains after the gap still count


def test_less_than_one_hour_has_no_metrics():
    hist, obs = split(DAY, 0.5)
    out = run(hist, obs)
    assert out["elapsed"]["hours"] == 0
    assert out["real"] is None and out["plan"] is None and out["candidate"] is None
    assert out["thermal"]["60min"]["model"]["n"] == 0
    assert out["thermal"]["60min"]["delta_c"] is None
    json.dumps(out)


def test_missing_contract_fields_and_bad_rows():
    hist, obs = split(DAY, 8)
    obs = [{k: v for k, v in r.items() if k not in ("price", "surplus_kwh", "grid_kwh")}
           for r in obs]
    naive = dict(obs[-1], t=datetime(2026, 3, 5, 12, 0))
    obs += [naive, {"temp": 40.0}, "basura", dict(obs[0])]
    out = run(hist, obs)
    json.dumps(out)
    assert out["input"]["rejected"]["observed"] == 4
    assert out["elapsed"]["hours"] == 8
    real = out["real"]
    assert real["grid_kwh"] is None and real["unidentified"]["grid"] > 0
    assert out["plan"]["cost_eur"] is None


def test_unknown_initial_temp_skips_simulation():
    hist, obs = split(DAY, 3)
    obs[0] = dict(obs[0], temp=None)
    out = run(hist, obs)
    assert out["sim_skipped"] == "temperatura inicial desconocida"
    assert out["plan"] is None and out["real"] is not None


@pytest.mark.parametrize(("day", "rows", "hours"), [
    (date(2026, 10, 25), 300, 25),
    (date(2026, 3, 29), 276, 23),
])
def test_dst_full_day(day, rows, hours):
    out = run(*split(day))
    assert out["elapsed"]["rows"] == rows
    assert out["elapsed"]["hours"] == hours
    assert out["elapsed"]["cut_reason"] is None
    assert out["thermal"]["60min"]["model"]["n"] == rows - 11


def test_thermal_model_vs_reference():
    out = run(*split(DAY, 10))
    mae = out["thermal"]["60min"]
    assert mae["model"]["mae_c"] == 0.0
    assert mae["reference"]["mae_c"] > 0.0
    assert mae["model"]["n"] == mae["reference"]["n"] == 120 - 11
    assert mae["delta_c"] < 0
    ref = out["params"]["reference"]
    assert (ref["cap_kwh_per_c"], ref["ua_w_per_k"]) == (0.104, 2.56)
    ref["cap_kwh_per_c"] = 1.0  # the output is a copy, not the module reference
    assert acs_replay.REFERENCE_MODEL["params"]["cap_kwh_per_c"] == 0.104


def test_stray_previous_day_row_does_not_shift_day():
    hist, obs = split(DAY, 4)
    out = run(hist, [hist[-1], *obs])
    assert out["date"] == DAY.isoformat()
    assert out["input"]["other_day_rows"] == 1
    assert out["elapsed"]["hours"] == 4


def test_window_h_changes_reserve_without_global_mutation():
    hist, obs = split(DAY, 10)
    one = run(hist, obs)["forecast"]["reserve"]["elapsed"][0]
    three = run(hist, obs, window_h=3)["forecast"]["reserve"]["elapsed"][0]
    assert one["reserve_l"] == 36.0 and three["reserve_l"] == 72.0
    assert acs_replay.WINDOW_H == 3
    out = replay(make_rows(date(2026, 3, 2), 3), train_days=2, fit=fake_fit,
                 predict=fake_predict, forecast=fake_forecast, window_h=1)
    assert out["params"]["window_h"] == 1
    assert acs_replay.WINDOW_H == 3
    with pytest.raises(ValueError):
        run(hist, obs, window_h=2)
    with pytest.raises(ValueError):
        run(hist, [], window_h=True)


def test_empty_observed():
    hist, _ = split(DAY)
    out = run(hist, [])
    json.dumps(out)
    assert out["date"] is None and out["real"] is None
    assert out["elapsed"]["hours"] == 0
