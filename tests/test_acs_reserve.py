"""Tests for the observational hot-water reserve report (phase 3)."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.hass_solar_orchestrator.acs_demand import Draw
from custom_components.hass_solar_orchestrator.acs_reserve import (
    CAUSE_CEILING,
    CAUSE_PLAN,
    CAUSE_RECOVERY,
    reserve_report,
)
from custom_components.hass_solar_orchestrator.heater_planner import (
    HeaterModel,
    HeaterPlan,
    HeaterStep,
    build_heater_plan,
    parse_comfort_times,
)

TZ = ZoneInfo("Europe/Madrid")
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=TZ)


def _plan(
    now: datetime,
    model: HeaterModel,
    on: list[tuple[float, float]] | None = None,
    *,
    temp: float | None = None,
    demand_l: float = 0.0,
    status: str = "ok",
    generated_at: datetime | None = None,
    hours: float = 24.0,
) -> HeaterPlan:
    """Plan with 15-min steps; ``on`` holds (from_h, to_h) offsets with grid heating."""
    steps = []
    start = now.astimezone(UTC)
    for i in range(int(hours * 4)):
        h0 = i / 4
        heating = any(a <= h0 < b for a, b in (on or []))
        steps.append(
            HeaterStep(start + timedelta(hours=h0), 0.25, False, heating, 40.0, demand_l, 0.2, 0.0)
        )
    return HeaterPlan(
        generated_at or now,
        status,
        "",
        temp_now_c=temp,
        steps=tuple(steps),
        model=model.as_dict(),
    )


def _full_power_min(m: HeaterModel, from_c: float, to_c: float) -> float:
    """Independent closed form: minutes at full power with standby losses."""
    rate = m.power_w / 1000 / m.cap_kwh_per_c
    k = m.ua_w_per_k / (m.cap_kwh_per_c * 1000)
    t_inf = m.ambient_c + rate / k
    return math.log((t_inf - from_c) / (t_inf - to_c)) / k * 60


def _draw(start_h: float, minutes: float, liters: float, now: datetime = NOW) -> Draw:
    start = now + timedelta(hours=start_h)
    return Draw(start, start + timedelta(minutes=minutes), liters)


def test_reserve_mixed_vs_inlet_litres_and_json() -> None:
    m = HeaterModel()
    rep = reserve_report(NOW, 48.0, m, [], _plan(NOW, m, temp=48.0))
    json.dumps(rep)
    assert rep["status"] == "ok" and rep["observational"] is True
    res = rep["reserve"]
    assert res["mixed_l"] == pytest.approx(80 * 10 / 22, abs=0.1)
    assert res["inlet_l"] == pytest.approx(80 * math.log(32 / 22), abs=0.1)
    assert res["mixed_l"] > res["inlet_l"]  # never confuse mixed with inlet litres
    assert res["mixed_l_low"] < res["mixed_l"] < res["mixed_l_high"]
    assert res["ceiling_mixed_l"] == pytest.approx(80 * 10.4 / 22, abs=0.1)
    # Without forecast draws nothing is known about coverage: never "low" / viable.
    assert rep["risk"] == "unknown"
    assert rep["next_draw"] is None and rep["draws"] == []
    assert rep["all_draws_viable"] is None
    assert rep["confidence"] == "low"
    assert rep["confidence_reasons"] == ["no_demand_forecast"]
    assert "sin previsión" in rep["summary"]
    assert rep["generated_at"].endswith("+01:00")
    assert rep["recovery"]["to_target_min_full_power"] == 0.0


def test_covered_draw_low_risk() -> None:
    m = HeaterModel()
    rep = reserve_report(NOW, 47.0, m, [_draw(1, 10, 10)], _plan(NOW, m, temp=47.0))
    d = rep["next_draw"]
    assert d["covered"] and d["covered_pessimistic"] and d["physically_viable"]
    assert d["deficit_mixed_l"] == 0.0 and d["deficit_cause"] is None
    assert d["mixed_needed_l"] == pytest.approx(80 * math.expm1(10 / 80), abs=0.1)
    assert rep["risk"] == "low"
    assert rep["confidence"] == "high"
    assert rep["demand"] == {"draws": 1, "inlet_l": 10.0, "mixed_needed_l": d["mixed_needed_l"]}


def test_plan_power_is_replayed_and_hourly_demand_not_duplicated() -> None:
    m = HeaterModel()
    draws = [_draw(3, 10, 20)]
    off = reserve_report(NOW, 36.0, m, draws, _plan(NOW, m, temp=36.0))
    d = off["next_draw"]
    assert not d["covered"] and d["physically_viable"]
    assert d["deficit_cause"] == CAUSE_PLAN
    assert d["deficit_mixed_l"] > 0 and off["deficit"]["draws_uncovered"] == 1
    assert off["risk"] == "high"

    on = reserve_report(NOW, 36.0, m, draws, _plan(NOW, m, [(0, 1)], temp=36.0))
    assert on["next_draw"]["covered"]
    assert on["recovery"]["plan_reaches_target_at"] is not None
    # Plan steps carry their own hourly demand profile: it must be ignored.
    dup = reserve_report(NOW, 36.0, m, draws, _plan(NOW, m, [(0, 1)], temp=36.0, demand_l=50))
    assert dup["draws"] == on["draws"] and dup["reserve"] == on["reserve"]


def test_physical_ceiling_deficit() -> None:
    m = HeaterModel()
    rep = reserve_report(NOW, 48.0, m, [_draw(4, 15, 60)], _plan(NOW, m, [(0, 24)], temp=48.0))
    d = rep["next_draw"]
    assert d["required_start_c"] > m.max_c
    assert not d["covered"] and not d["physically_viable"]
    assert d["deficit_cause"] == CAUSE_CEILING
    assert d["full_power_min_needed"] is None
    assert rep["deficit"]["physical_ceiling"] is True
    assert rep["all_draws_viable"] is False
    assert "termostato" in rep["summary"]


def test_successive_draws_recovery_time() -> None:
    m = HeaterModel()
    plan = _plan(NOW, m, [(0, 24)], temp=48.0)
    tight = reserve_report(NOW, 48.0, m, [_draw(1, 5, 25), _draw(1.5, 5, 25)], plan)
    first, second = tight["draws"]
    assert first["covered"]
    assert not second["covered"] and not second["physically_viable"]
    assert second["deficit_cause"] == CAUSE_RECOVERY
    assert second["full_power_min_needed"] > second["gap_min"]
    assert tight["risk"] == "medium" and tight["all_draws_viable"] is False
    assert first["prep_next_full_power_min"] > second["gap_min"]
    assert second["prep_next_full_power_min"] is None  # last draw: nothing to prepare

    loose = reserve_report(NOW, 48.0, m, [_draw(1, 5, 25), _draw(3, 5, 25)], plan)
    first, second = loose["draws"]
    assert all(r["covered"] and r["physically_viable"] for r in loose["draws"])
    assert first["plan_recovered_at"] is not None
    assert loose["all_draws_viable"] is True
    # Recovery (back to the 38 °C target) and preparation (up to the start temperature
    # the next draw requires) are different magnitudes and are checked separately.
    assert first["temp_after_c"] == pytest.approx(39.7, abs=0.1)
    assert first["recovery_full_power_min"] == 0.0
    req = m.inlet_c + (38.0 - m.inlet_c) * math.exp(25 / m.veff_l)
    assert second["required_start_c"] == pytest.approx(req, abs=0.01)
    prep = first["prep_next_full_power_min"]
    assert prep == pytest.approx(_full_power_min(m, first["temp_after_c"], req), abs=0.2)
    assert prep == pytest.approx(39.0, abs=0.5)
    assert 0 < prep < second["gap_min"]

    # A draw that leaves the tank below the target does need recovery.
    deep = reserve_report(NOW, 48.0, m, [_draw(1, 5, 40)], plan)["draws"][0]
    assert deep["temp_after_c"] < 38.0
    rec = deep["recovery_full_power_min"]
    assert rec == pytest.approx(_full_power_min(m, deep["temp_after_c"], 38.0), abs=0.2)
    assert rec > 0


@pytest.mark.parametrize("temp", [None, float("nan"), True, "x", 150.0])
def test_unknown_temperature(temp) -> None:
    rep = reserve_report(NOW, temp, HeaterModel(), [], None)
    assert rep["status"] == "no_data" and rep["risk"] == "unknown"
    assert rep["recalc_recommended"] is True
    json.dumps(rep)


def test_invalid_inputs() -> None:
    assert reserve_report("now", 40, HeaterModel(), [], None)["status"] == "invalid"
    assert reserve_report(NOW, 40, None, [], None)["reason"] == "model_missing"
    bad = HeaterModel(veff_l=float("nan"))
    assert reserve_report(NOW, 40, bad, [], None)["reason"] == "model_not_finite"
    assert reserve_report(NOW, 40, HeaterModel(), [], None, 10.0)["reason"] == "invalid_target"
    assert reserve_report(NOW, 40, HeaterModel(), [], None, math.inf)["status"] == "invalid"


def test_invalid_and_duplicate_draws() -> None:
    m = HeaterModel()
    good = _draw(1, 10, 10)
    draws = [
        good,
        good,
        Draw(NOW, NOW - timedelta(minutes=1), 5),
        Draw(NOW, NOW, float("nan")),
        Draw(NOW, NOW, -3),
        object(),
    ]
    rep = reserve_report(NOW, 45.0, m, draws, _plan(NOW, m, temp=45.0))
    assert rep["status"] == "ok" and rep["demand"]["draws"] == 1
    assert "draw_data_quality" in rep["confidence_reasons"]
    assert any("inválidos" in w for w in rep["warnings"])


def test_in_progress_draw_counts_remaining_part_and_requests_recalc() -> None:
    m = HeaterModel()
    draw = Draw(NOW - timedelta(minutes=10), NOW + timedelta(minutes=10), 20)
    rep = reserve_report(NOW, 45.0, m, [draw], _plan(NOW, m, temp=45.0))
    d = rep["next_draw"]
    assert d["in_progress"] and d["inlet_l"] == 10.0 and d["total_inlet_l"] == 20.0
    assert "consumption" in rep["recalc_reasons"]


def test_recalc_and_confidence_reasons() -> None:
    m = HeaterModel()
    gen = NOW - timedelta(minutes=90)
    past = Draw(NOW - timedelta(minutes=40), NOW - timedelta(minutes=30), 30)
    plan = _plan(gen, m, temp=45.0, generated_at=gen)
    rep = reserve_report(NOW, 41.0, m, [past, _draw(2, 10, 10)], plan)
    assert set(rep["recalc_reasons"]) == {"plan_stale", "consumption", "thermal_change"}
    assert rep["recalc_recommended"] and rep["confidence"] == "low"

    recovered = reserve_report(NOW, 41.0, m, [], _plan(NOW, m, status="no_data"))
    assert "data_recovered" in recovered["recalc_reasons"]

    floor = HeaterModel(cap_kwh_per_c=0.02)
    low = reserve_report(NOW, 45.0, floor, [_draw(1, 10, 10)], _plan(NOW, m, temp=45.0))
    assert low["confidence"] == "low"
    assert {"capacity_at_floor", "plan_model_mismatch"} <= set(low["confidence_reasons"])

    none = reserve_report(NOW, 45.0, m, [_draw(1, 10, 10)], None)
    assert none["recalc_reasons"] == ["no_plan"] and none["confidence"] == "medium"

    short = reserve_report(NOW, 45.0, m, [_draw(1, 10, 10)], _plan(NOW, m, temp=45.0, hours=6))
    assert "plan_horizon_short" in short["confidence_reasons"]


def test_dst_fall_back_uses_real_elapsed_time() -> None:
    m = HeaterModel(ua_w_per_k=0.0)  # lossless: temperature rise is linear in real time
    now = datetime(2026, 10, 25, 1, 30, tzinfo=TZ)  # CEST, the 02:00-03:00 hour repeats
    draw_start = datetime(2026, 10, 25, 3, 0, tzinfo=TZ)  # 2.5 real hours later
    draw = Draw(draw_start, draw_start + timedelta(minutes=5), 5)
    rep = reserve_report(now, 15.0, m, [draw], _plan(now, m, [(0, 24)], temp=15.0))
    rate = m.power_w / 1000 / m.cap_kwh_per_c
    d = rep["next_draw"]
    assert d["temp_before_c"] == pytest.approx(15.0 + rate * 2.5, abs=0.01)
    assert d["gap_min"] == pytest.approx(150.0)
    assert rep["generated_at"].endswith("+02:00") and d["start"].endswith("+01:00")


def test_naive_now_is_read_as_utc() -> None:
    m = HeaterModel()
    naive = datetime(2026, 12, 17, 11, 0)
    rep = reserve_report(naive, 45.0, m, [], _plan(NOW, m, temp=45.0))
    assert rep["status"] == "ok" and "naive_time" in rep["confidence_reasons"]
    assert rep["generated_at"].endswith("+00:00")


def test_with_real_heater_plan() -> None:
    m = HeaterModel()
    plan = build_heater_plan(
        NOW,
        enabled=True,
        temp_c=33.0,
        model=m,
        comfort_times=parse_comfort_times("07:00"),
        comfort_temp_c=40.0,
        solar_target_c=46.0,
        surplus_w_by_hour={},
        price_by_hour={},
        demand_l_by_hour={7: 40.0},
        base_load_w_by_hour={},
        import_limit_w=None,
    )
    tomorrow = (NOW + timedelta(days=1)).replace(hour=7, minute=5)
    draw = Draw(tomorrow, tomorrow + timedelta(minutes=10), 30)
    rep = reserve_report(NOW, 33.0, m, [draw], plan)
    json.dumps(rep)
    assert rep["status"] == "ok"
    assert rep["next_draw"]["temp_before_c"] >= 40.0 - 0.5
    assert rep["recovery"]["to_target_min_full_power"] > 0
