"""Tests for the pure 24-hour hot-water habit forecast."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from custom_components.hass_solar_orchestrator.acs_habits import forecast_habits

TZ = ZoneInfo("Europe/Madrid")
MONDAY = date(2026, 11, 30)
NOW = datetime(2026, 11, 30, 0, 0, tzinfo=TZ)


def _day(day: date, draws: dict | None = None, skip: tuple = ()) -> list[dict]:
    draws = draws or {}
    ts = datetime.combine(day, time(), TZ).timestamp()
    end = datetime.combine(day + timedelta(days=1), time(), TZ).timestamp()
    rows = []
    while ts < end:
        t = datetime.fromtimestamp(ts, TZ)
        hm = (t.hour, t.minute)
        liters = None if hm in skip else draws.get(hm, 0.0)
        rows.append({"t": t, "temp": None, "liters": liters, "kwh": None})
        ts += 300
    return rows


def _d(n: int) -> date:
    return date(2026, 11, n)


def _at(result: dict, hour: int, minute: int) -> dict:
    return next(s for s in result["slots"] if (s["t"].hour, s["t"].minute) == (hour, minute))


def _total(result: dict) -> float:
    return sum(s["liters"] for s in result["slots"])


def test_empty_history_is_unknown_not_zero() -> None:
    now = datetime(2026, 11, 30, 7, 3, 20, tzinfo=TZ)
    result = forecast_habits([], now)
    slots = result["slots"]
    assert result["days"] == 0
    assert len(slots) == 288
    assert slots[0]["t"] == datetime(2026, 11, 30, 7, 0, tzinfo=TZ)
    assert all(s["t"].tzinfo is not None for s in slots)
    pairs = zip(slots, slots[1:], strict=False)
    assert all(b["t"].timestamp() - a["t"].timestamp() == 300 for a, b in pairs)
    assert all(s["liters"] is None and s["reserve_liters"] is None for s in slots)
    assert all(s["confidence"] == 0.0 for s in slots)


def test_zero_day_counts_but_missing_or_partial_day_does_not() -> None:
    assert MONDAY.weekday() == 0
    shower = _day(_d(23), {(7, 0): 60.0})
    partial = _day(_d(25), {(7, 0): 200.0}, skip=((12, 0),))
    today = _day(MONDAY, {(1, 0): 500.0})
    base = forecast_habits(shower + partial + today, NOW)
    assert base["days"] == 1
    assert abs(_total(base) - 60.0) < 0.01

    with_zero = forecast_habits(shower + partial + _day(_d(24)), NOW)
    assert with_zero["days"] == 2
    assert 0.0 < _total(with_zero) < 60.0


def test_recent_days_weigh_more() -> None:
    rows = _day(_d(3), {(7, 0): 100.0}) + _day(_d(26), {(7, 0): 20.0})
    assert _total(forecast_habits(rows, NOW)) < 60.0


def test_weekday_holiday_uses_weekend_profile() -> None:
    rows = _day(_d(27), {(7, 0): 50.0}) + _day(_d(28), {(10, 0): 80.0})
    workday = forecast_habits(rows, NOW)
    assert _at(workday, 7, 0)["liters"] == 50.0
    assert _at(workday, 10, 0)["liters"] == 0.0
    holiday = forecast_habits(rows, NOW, holidays=(MONDAY,))
    assert _at(holiday, 7, 0)["liters"] == 0.0
    assert _at(holiday, 10, 0)["liters"] == 80.0


def test_vacation_ranges_and_dates_select_vacation_days() -> None:
    rows = _day(_d(20)) + _day(_d(27), {(7, 0): 60.0})
    until = datetime(2026, 12, 1, 9, 0, tzinfo=TZ)
    vacations = ((MONDAY, until), _d(20))
    result = forecast_habits(rows, NOW, vacations=vacations)
    assert _total(result) == 0.0
    assert result["slots"][-1]["reserve_cumulative_liters"] == 0.0


def test_missing_kind_falls_back_with_lower_confidence() -> None:
    rows = [r for n in range(23, 28) for r in _day(_d(n), {(7, 0): 40.0})]
    sunday = datetime(2026, 12, 6, 0, 0, tzinfo=TZ)
    assert sunday.weekday() == 6
    result = forecast_habits(rows, sunday)
    assert _at(result, 7, 0)["liters"] == 40.0
    assert 0.0 < result["slots"][0]["confidence"] <= 0.5
    workday = forecast_habits(rows, NOW)
    assert workday["slots"][0]["confidence"] > result["slots"][0]["confidence"]


def test_early_first_draw_is_not_diluted() -> None:
    rows = []
    for n in range(23, 28):
        when = (6, 50) if n % 2 else (7, 10)
        rows += _day(_d(n), {when: 60.0})
    result = forecast_habits(rows, NOW)
    assert _at(result, 6, 50)["liters"] < 60.0
    assert _at(result, 6, 50)["reserve_cumulative_liters"] >= 60.0
    assert abs(_total(result) - 60.0) < 0.01


def test_reserve_is_quantile_of_sums_not_sum_of_quantiles() -> None:
    rows = []
    for n, hour in zip(range(23, 28), (6, 8, 10, 12, 14), strict=True):
        rows += _day(_d(n), {(hour, 0): 40.0})
    slots = forecast_habits(rows, NOW)["slots"]
    final = slots[-1]["reserve_cumulative_liters"]
    assert 40.0 - 0.01 <= final <= 40.0 + 0.01
    assert abs(sum(s["reserve_liters"] for s in slots) - final) < 0.01
    assert all(s["reserve_liters"] >= 0.0 for s in slots)


def test_horizon_crossing_midnight_switches_kind_and_accumulates() -> None:
    rows = [r for n in (21, 22) for r in _day(_d(n), {(9, 0): 80.0})]
    rows += [r for n in range(23, 27) for r in _day(_d(n), {(20, 0): 30.0})]
    result = forecast_habits(rows, datetime(2026, 11, 27, 18, 0, tzinfo=TZ))
    slots = result["slots"]
    assert {s["t"].date() for s in slots} == {_d(27), _d(28)}
    friday = next(s for s in slots if s["t"] == datetime(2026, 11, 27, 20, 0, tzinfo=TZ))
    saturday = _at(result, 9, 0)
    assert friday["liters"] == 30.0 and saturday["liters"] == 80.0
    assert friday["reserve_cumulative_liters"] >= 30.0
    assert saturday["reserve_cumulative_liters"] >= 110.0
    final = slots[-1]["reserve_cumulative_liters"]
    assert abs(sum(s["reserve_liters"] for s in slots) - final) < 0.01


def test_dst_days_count_as_complete_and_horizon_steps_in_real_time() -> None:
    fall_back = date(2026, 10, 25)
    assert len(_day(fall_back)) == 300
    history = forecast_habits(_day(fall_back), datetime(2026, 10, 26, 12, tzinfo=TZ))
    assert history["days"] == 1

    slots = forecast_habits([], datetime(2026, 10, 25, 0, 0, tzinfo=TZ))["slots"]
    assert len(slots) == 288
    assert slots[-1]["t"] == datetime(2026, 10, 25, 22, 55, tzinfo=TZ)
    pairs = zip(slots, slots[1:], strict=False)
    assert all(b["t"].timestamp() - a["t"].timestamp() == 300 for a, b in pairs)
