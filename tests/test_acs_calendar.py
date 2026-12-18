"""Calendar (comfort_times) and decision-leak checks for the ACS replay."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from custom_components.hass_solar_orchestrator import acs_replay as ar
from custom_components.hass_solar_orchestrator.heater_planner import HeaterModel

TZ = ZoneInfo("Europe/Madrid")
CAL = "07:00, SD 14:00, V 15:00, LX 19:00@45, MJ 20:00"


def _rows(start: date, days: int, **over):
    t = datetime(start.year, start.month, start.day, tzinfo=TZ).astimezone(UTC)
    end_d = start + timedelta(days=days)
    end = datetime(end_d.year, end_d.month, end_d.day, tzinfo=TZ).astimezone(UTC)
    out = []
    while t < end:
        row = {
            "t": t, "temp": 42.0, "end_temp": 42.0, "liters": 1.0, "kwh": 0.0,
            "pv_kwh": 1.0, "grid_kwh": 0.0, "discharge_kwh": 0.0, "price": 0.1,
        }
        out.append({**row, **over})
        t += timedelta(minutes=5)
    return out


def _predict(model, temp, liters, kwh, minutes=5):
    return temp - 0.01 * (liters or 0.0) + 10.0 * kwh


def _run(rows, **kw):
    return ar.replay(
        rows, train_days=1, fit=lambda h: None, predict=_predict,
        forecast=lambda *a, **k: {"slots": [], "days": 0}, **kw,
    )


def _day(out, iso):
    return next(d for d in out["days"] if d["date"] == iso)


# 2026-12-18 is Friday; 19 Saturday, 20 Sunday, 21 Monday.
ROWS = _rows(date(2026, 12, 18), 4)


def test_calendar_windows_follow_weekdays_and_temperatures():
    out = _run(ROWS, comfort_times=CAL)
    sat, mon = _day(out, "2026-12-19"), _day(out, "2026-12-21")
    assert set(sat["real"]["windows"]) == {"07:00", "14:00"}
    assert mon["real"]["windows"] == {"07:00": True, "19:00": False}  # 42 °C < 45 °C
    for name in ("plan", "candidate"):
        assert set(mon[name]["windows"]) == {"07:00", "19:00"}
    reserve = {r["window"]: r["target_c"] for r in mon["candidate"]["reserve"]}
    assert reserve == {"07:00": 40.0, "19:00": 45.0}
    assert "LX 19:00@45" in out["params"]["comfort_times"]


def test_default_matches_explicit_daily_windows():
    assert _run(ROWS)["days"] == _run(ROWS, comfort_times="07:00, 20:00")["days"]


def test_invalid_calendar_raises():
    with pytest.raises(ValueError):
        _run(ROWS, comfort_times="nonsense")


def test_solar_uses_only_finished_surplus_not_gross_pv():
    step = SimpleNamespace(solar=True, grid=False)
    plan = SimpleNamespace(step_at=lambda t: step, windows=[])
    wants = ar._controller(lambda t, temp: plan)
    rows = _rows(date(2026, 12, 18), 1)[:3]
    assert not wants(0, rows[0], 40.0)  # huge pv_kwh, no surplus
    rows[1]["surplus_kwh"] = 1.0
    assert not wants(1, rows[1], 40.0)  # current step not finished yet
    assert wants(2, rows[2], 40.0)  # previous finished step had surplus


def test_prices_are_last_known_before_now():
    rows = _rows(date(2026, 12, 18), 1)
    for i, r in enumerate(rows):
        r["price"] = float(i)
    now = rows[100]["t"]
    t, v = ar._price_series(rows)
    prices = ar._visible_prices(SimpleNamespace(price_t=t, price_v=v), now)
    assert prices and set(prices.values()) == {99.0}
    assert ar._visible_prices(SimpleNamespace(price_t=t, price_v=v), rows[0]["t"]) == {}


def test_simulated_grid_ignores_real_discharge():
    row = {"pv_kwh": 1.0, "discharge_kwh": 1.0, "grid_kwh": 0.0}
    e = ar.STEP_KWH
    assert ar._grid_bounds(row, e, real=False) == (e, e)
    assert ar._grid_bounds({**row, "surplus_kwh": 1.0}, e, real=False) == (0.0, e)


def test_aggregate_keeps_real_days_with_skipped_simulation():
    out = _run(ROWS)
    days = [*out["days"], {**out["days"][0], "plan": None, "candidate": None}]
    real, plan = ar._aggregate(days, "real"), ar._aggregate(days, "plan")
    assert real["days"] == len(days) and plan["days"] == len(days) - 1
    assert real["liters"] == pytest.approx(sum(d["real"]["liters"] for d in days))
    assert real["unidentified"]["grid"] == 0


def test_default_specs_plan_like_original_dated_windows():
    ctx = ar._Ctx(
        rows=[], stamps=[], price_t=[], price_v=[], predict=_predict,
        comfort=40.0, thermostat=60.0, heater=HeaterModel(max_c=60.0),
    )
    d = date(2026, 12, 21)
    old = ar._base_specs([d, d + timedelta(days=1)])
    for hh, mm in ((0, 0), (12, 0), (23, 55)):
        now = datetime(d.year, d.month, d.day, hh, mm, tzinfo=TZ)
        a = ar._plan(ctx, now, 35.0, old, {}, {})
        b = ar._plan(ctx, now, 35.0, list(ar.DEFAULT_SPECS), {}, {})
        assert a.windows == b.windows


def test_dst_day_counts_every_row():
    out = _run(_rows(date(2026, 10, 24), 2))  # 25 Oct 2026 has 25 h
    day = _day(out, "2026-10-25")
    assert day["real"]["liters"] == 300.0
    assert out["summary"]["real"]["liters"] == 300.0
