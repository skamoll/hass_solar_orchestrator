"""Tests for the offline ACS replay (synthetic data, fake thermal/habits models)."""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.hass_solar_orchestrator.acs_replay import (
    STEP_KWH,
    _Ctx,
    _simulate,
    replay,
)
from custom_components.hass_solar_orchestrator.heater_planner import HeaterModel

TZ = ZoneInfo("Europe/Madrid")
STEP = timedelta(minutes=5)
DRAW_L = 5.0


def fake_predict(model, temp, liters, kwh, minutes=5):
    t = temp + kwh / 0.104
    t = 20.0 + (t - 20.0) * math.exp(-0.0246 * minutes / 60)
    return t - liters / 80.0 * max(0.0, t - 15.0)


def fake_fit(rows):
    return {"rows": len(rows)}


def fake_forecast(rows, now, holidays=(), vacations=()):
    start = now.astimezone(UTC)
    slots = []
    for k in range(288):
        lt = (start + k * STEP).astimezone(TZ)
        draw = lt.hour in (7, 20) and lt.minute < 30
        slots.append(
            {"t": lt, "liters": DRAW_L if draw else 0.0, "reserve_liters": 6.0 if draw else 0.0}
        )
    return {"slots": slots, "days": 3}


def make_rows(start: date, days: int) -> list[dict]:
    t = datetime(start.year, start.month, start.day, tzinfo=TZ).astimezone(UTC)
    end_day = start + timedelta(days=days)
    end = datetime(end_day.year, end_day.month, end_day.day, tzinfo=TZ).astimezone(UTC)
    temp, rows = 45.0, []
    while t < end:
        lt = t.astimezone(TZ)
        liters = DRAW_L if lt.hour in (7, 20) and lt.minute < 30 else 0.0
        kwh = STEP_KWH if 5 <= lt.hour < 7 and temp < 48.0 else 0.0
        end_temp = fake_predict(None, temp, liters, kwh)
        pv = 0.2 if 10 <= lt.hour < 16 else 0.0
        rows.append(
            {
                "t": lt, "temp": temp, "end_temp": end_temp, "liters": liters, "kwh": kwh,
                "pv_kwh": pv, "surplus_kwh": pv, "grid_kwh": kwh,
                "discharge_kwh": 0.0, "price": 0.1 if lt.hour < 8 else 0.2,
            }
        )
        temp, t = end_temp, t + STEP
    return rows


def run(rows, **kw):
    kw = {"fit": fake_fit, "predict": fake_predict, "forecast": fake_forecast, **kw}
    return replay(rows, train_days=2, **kw)


def test_no_future_leakage():
    seen: list[tuple[str, datetime, datetime | None]] = []

    def spy_fit(rows):
        seen.append(("fit", max(r["t"] for r in rows), None))
        return {}

    def spy_forecast(rows, now, holidays=(), vacations=()):
        seen.append(("forecast", max(r["t"] for r in rows), now))
        return fake_forecast(rows, now)

    out = run(make_rows(date(2026, 3, 2), 4), fit=spy_fit, forecast=spy_forecast)
    assert out["coverage"]["evaluated_days"] == 2
    midnights = [datetime.fromisoformat(d["date"]).replace(tzinfo=TZ) for d in out["days"]]
    fits = [s for s in seen if s[0] == "fit"]
    assert len(fits) == 2
    for (_, last, _), day0 in zip(fits, midnights, strict=True):
        assert last < day0
    for _, last, now in (s for s in seen if s[0] == "forecast"):
        assert last < now


def test_serialisable_and_exact_mae():
    out = run(make_rows(date(2026, 3, 2), 3))
    json.dumps(out)
    assert out["mae"]["5min"] == {"mae_c": 0.0, "n": 288}
    assert out["mae"]["60min"]["mae_c"] == 0.0
    assert set(out["summary"]) == {"real", "plan", "candidate"}
    assert out["limits"]


def test_incomplete_day_skipped():
    rows = make_rows(date(2026, 3, 2), 4)
    del rows[3 * 288 + 50]
    out = run(rows)
    assert out["coverage"]["evaluated_days"] == 1
    assert out["coverage"]["skipped_days"] == [{"date": "2026-03-05", "reason": "filas 287/288"}]


def test_dst_day_is_complete():
    rows = make_rows(date(2026, 10, 23), 3)
    out = run(rows)
    assert out["coverage"]["evaluated_days"] == 1
    assert out["days"][0]["date"] == "2026-10-25"
    assert out["days"][0]["mae"]["5min"]["n"] == 300
    assert out["days"][0]["mae"]["60min"]["mae_c"] == 0.0  # fall-back hour kept in order


def test_missing_values_are_not_invented():
    rows = make_rows(date(2026, 3, 2), 3)
    day = rows[2 * 288 :]
    heated = next(r for r in day if r["kwh"] > 0)
    heated["price"] = None
    day[100]["end_temp"] = None
    day[0]["discharge_kwh"] = 0.3
    day[0]["pv_kwh"] = 0.1
    day[0]["kwh"] = 0.05
    out = run(rows)
    real = out["days"][0]["real"]
    assert real["cost_eur"] is None and real["unidentified"]["price"] == 1
    assert real["grid_kwh"] is not None
    assert real["battery_kwh"] is None and real["unidentified"]["battery"] == 1
    assert out["days"][0]["mae"]["5min"]["n"] == 287
    assert out["days"][0]["plan"]["battery_kwh"] is None

    day[10]["liters"] = None
    out = run(rows)
    assert out["days"][0]["plan"] is None
    assert out["days"][0]["sim_skipped"]


def test_candidate_reserve_improves_morning_comfort():
    out = run(make_rows(date(2026, 3, 2), 3))
    day = out["days"][0]
    reserve = {r["window"]: r for r in day["candidate"]["reserve"]}
    assert reserve["07:00"]["target_c"] > 40.0
    assert day["candidate"]["hot_share"] > day["plan"]["hot_share"]
    assert day["candidate"]["kwh"] >= day["plan"]["kwh"]


def test_simulation_respects_thermostat():
    rows = make_rows(date(2026, 3, 2), 1)
    ctx = _Ctx(
        rows=rows, stamps=[], price_t=[], price_v=[], predict=fake_predict,
        comfort=40.0, thermostat=48.4, heater=HeaterModel(),
    )
    temps, energy = _simulate(ctx, {}, rows, 45.0, lambda i, row, temp: True)
    assert max(temps) <= 48.4
    assert 0 < sum(energy) < len(rows) * STEP_KWH
