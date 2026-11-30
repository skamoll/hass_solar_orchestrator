"""Tests for the read-only hourly planner (shadow mode)."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.hass_solar_orchestrator.planner import (
    STATUS_AT_RISK,
    STATUS_NOT_CONNECTED,
    STATUS_REACHED,
    STATUS_SOLAR_ONLY,
    STATUS_SOLAR_PLUS_GRID,
    STATUS_UNKNOWN_SOC,
    BaseLoadLearner,
    HourOutcome,
    ShadowTracker,
    build_ev_hourly_plan,
    parse_price_series,
    parse_pv_forecast,
    resolve_deadline,
)

TZ = ZoneInfo("Europe/Madrid")
NOW = datetime(2026, 6, 15, 9, 30, tzinfo=TZ)


def _hours(start: datetime, n: int) -> list[datetime]:
    base = start.replace(minute=0, second=0, microsecond=0)
    return [base + timedelta(hours=i) for i in range(n)]


def _plan(**kw):
    args = {
        "ev_connected": True,
        "ev_soc": 50.0,
        "target_soc": 80.0,
        "battery_kwh": 60.0,
        "deadline": NOW.replace(hour=20, minute=0),
        "charger_min_w": 6 * 230.0,
        "charger_max_w": 16 * 230.0,
        "pv_kwh_by_hour": {},
        "price_by_hour": {},
        "base_load_w_by_hour": {},
        "allow_grid": False,
        "import_limit_w": 5500.0,
        "charge_efficiency": 1.0,
    }
    args.update(kw)
    return build_ev_hourly_plan(NOW, **args)


def test_trivial_statuses() -> None:
    assert _plan(ev_connected=False).status == STATUS_NOT_CONNECTED
    assert _plan(ev_soc=None).status == STATUS_UNKNOWN_SOC
    assert _plan(ev_soc=85.0).status == STATUS_REACHED


def test_solar_covers_need_chronologically() -> None:
    pv = {h: 5.0 for h in _hours(NOW, 12)}  # 5 kWh/h, base 400 W -> 4.6 kWh surplus
    plan = _plan(pv_kwh_by_hour=pv)
    assert plan.status == STATUS_SOLAR_ONLY
    assert abs(plan.energy_needed_kwh - 18.0) < 1e-6
    assert abs(plan.solar_kwh - 18.0) < 1e-6
    assert plan.grid_kwh == 0
    # Charger cap 3.68 kWh/h: first (half) hour limited by fraction, later hours by cap.
    assert plan.slots[0].ev_solar_kwh <= 16 * 230 / 1000 * 0.5 + 1e-6
    assert all(s.ev_solar_kwh <= 3.68 + 1e-6 for s in plan.slots)


def test_surplus_below_min_current_is_unusable() -> None:
    pv = {h: 1.5 for h in _hours(NOW, 12)}  # 1.1 kWh surplus < 1.38 kW minimum
    plan = _plan(pv_kwh_by_hour=pv)
    assert plan.solar_kwh == 0
    assert plan.status == STATUS_AT_RISK
    assert "faltarían" in plan.summary


def test_grid_topup_uses_cheapest_hours_and_icp() -> None:
    hours = _hours(NOW, 12)
    prices = {h: 0.30 for h in hours}
    cheap = hours[5]
    prices[cheap] = 0.05
    plan = _plan(
        ev_soc=75.0,  # need 3 kWh
        pv_kwh_by_hour={},
        price_by_hour=prices,
        allow_grid=True,
        import_limit_w=5500.0,
    )
    assert plan.status == STATUS_SOLAR_PLUS_GRID
    slot = next(s for s in plan.slots if s.start == cheap)
    assert abs(slot.ev_grid_kwh - 3.0) < 1e-6
    assert abs(plan.est_grid_cost_eur - 0.15) < 1e-6


def test_icp_limit_blocks_grid_charging() -> None:
    hours = _hours(NOW, 12)
    plan = _plan(
        price_by_hour={h: 0.1 for h in hours},
        base_load_w_by_hour={h.hour: 5000.0 for h in hours},
        allow_grid=True,
        import_limit_w=5500.0,  # only 500 W headroom < 1380 W minimum
    )
    assert plan.grid_kwh == 0
    assert plan.status == STATUS_AT_RISK


def test_max_grid_price_respected() -> None:
    hours = _hours(NOW, 12)
    plan = _plan(
        price_by_hour={h: 0.4 for h in hours},
        allow_grid=True,
        max_grid_price_eur=0.2,
    )
    assert plan.grid_kwh == 0
    assert any("precio máximo" in w for w in plan.warnings)


def test_parse_solcast_detailed_forecast_30min() -> None:
    attrs = {
        "detailedForecast": [
            {"period_start": "2026-06-15T10:00:00+02:00", "pv_estimate": 2.0},
            {"period_start": "2026-06-15T10:30:00+02:00", "pv_estimate": 4.0},
        ]
    }
    out = parse_pv_forecast(attrs, TZ)
    assert out == {datetime(2026, 6, 15, 10, tzinfo=TZ): 3.0}


def test_parse_wh_period() -> None:
    attrs = {"wh_period": {"2026-06-15T10:00:00+02:00": 1500, "2026-06-15T10:30:00+02:00": 500}}
    assert parse_pv_forecast(attrs, TZ) == {datetime(2026, 6, 15, 10, tzinfo=TZ): 2.0}


def test_parse_pvpc_and_nordpool_prices() -> None:
    pvpc = {"price_00h": 0.1, "price_13h": 0.05, "price_next_day_02h": 0.07}
    out = parse_price_series(pvpc, NOW, TZ)
    assert out[datetime(2026, 6, 15, 13, tzinfo=TZ)] == 0.05
    assert out[datetime(2026, 6, 16, 2, tzinfo=TZ)] == 0.07

    nordpool = {
        "raw_today": [
            {"start": "2026-06-15T10:00:00+02:00", "value": 0.10},
            {"start": "2026-06-15T10:15:00+02:00", "value": 0.20},
        ]
    }
    out = parse_price_series(nordpool, NOW, TZ)
    assert abs(out[datetime(2026, 6, 15, 10, tzinfo=TZ)] - 0.15) < 1e-9


def test_resolve_deadline_rolls_to_tomorrow() -> None:
    assert resolve_deadline(NOW, "07:30", TZ) == datetime(2026, 6, 16, 7, 30, tzinfo=TZ)
    assert resolve_deadline(NOW, "20:00", TZ) == datetime(2026, 6, 15, 20, 0, tzinfo=TZ)
    assert resolve_deadline(NOW, "garbage", TZ) is None


def test_shadow_tracker_scores_closed_hour() -> None:
    plan = _plan(pv_kwh_by_hour={h: 5.0 for h in _hours(NOW, 12)})
    tracker = ShadowTracker()
    t = datetime(2026, 6, 15, 10, 0, tzinfo=TZ)
    while t < datetime(2026, 6, 15, 11, 0, tzinfo=TZ):
        tracker.observe(t, 3000.0, 4000.0, plan)
        t += timedelta(seconds=10)
    closed = tracker.observe(t, 0.0, 0.0, plan)
    assert closed is not None
    assert abs(closed.actual_ev_kwh - 3.0) < 1e-6
    assert closed.coverage_s == 3600
    assert abs(closed.actual_pv_kwh - 4.0) < 0.01
    assert closed.planned_ev_kwh is not None
    acc = tracker.accuracy()
    assert acc["ev_hours"] == 1
    assert acc["pv_hours"] == 1
    # Round-trip persistence
    restored = HourOutcome.from_dict(closed.as_dict())
    assert restored is not None
    assert restored.as_dict() == closed.as_dict()


def test_shadow_tracker_ignores_poorly_observed_hour() -> None:
    tracker = ShadowTracker()
    tracker.observe(datetime(2026, 6, 15, 10, 0, tzinfo=TZ), 1000.0, 1000.0, None)
    tracker.observe(datetime(2026, 6, 15, 10, 0, 10, tzinfo=TZ), 1000.0, 1000.0, None)
    assert tracker.observe(datetime(2026, 6, 15, 11, 0, 5, tzinfo=TZ), 0, 0, None) is None
    assert tracker.history == []


def test_base_load_learner() -> None:
    learner = BaseLoadLearner(alpha=0.5, initial={"3": 300, "bad": 1, "30": 5})
    assert learner.by_hour == {3: 300.0}
    learner.observe(3, 500.0)
    assert learner.by_hour[3] == 400.0
    learner.observe(3, -5)
    assert learner.by_hour[3] == 400.0


def test_grid_never_uses_hours_without_price() -> None:
    hours = _hours(NOW, 12)
    plan = _plan(price_by_hour={hours[3]: 0.1}, allow_grid=True, ev_soc=70.0)  # need 6 kWh
    assert all(s.ev_grid_kwh == 0 for s in plan.slots if s.price_eur_kwh is None)
    assert plan.shortfall_kwh > 0
    assert plan.est_grid_cost_eur is not None


def test_price_units_are_normalized_or_rejected() -> None:
    base = {"price_10h": 15.0}
    assert parse_price_series({**base, "unit_of_measurement": "c€/kWh"}, NOW, TZ) == {
        datetime(2026, 6, 15, 10, tzinfo=TZ): 0.15
    }
    mwh = parse_price_series({"price_10h": 150.0, "unit_of_measurement": "EUR/MWh"}, NOW, TZ)
    assert abs(mwh[datetime(2026, 6, 15, 10, tzinfo=TZ)] - 0.15) < 1e-9
    assert parse_price_series({**base, "unit_of_measurement": "SEK/kWh"}, NOW, TZ) == {}


def test_malformed_rows_are_skipped() -> None:
    attrs = {
        "raw_today": [
            {"start": "not-a-date", "value": 1},
            {"start": "2026-06-15T10:00:00+02:00", "value": "x"},
            {"start": "2026-06-15T11:00:00+02:00", "value": 0.2},
        ]
    }
    assert parse_price_series(attrs, NOW, TZ) == {datetime(2026, 6, 15, 11, tzinfo=TZ): 0.2}


def test_dst_fall_back_keeps_25_real_hours() -> None:
    # 2026-10-25 Europe/Madrid: 03:00 CEST -> 02:00 CET (the day has 25 hours).
    now = datetime(2026, 10, 25, 0, 0, tzinfo=TZ)
    plan = build_ev_hourly_plan(
        now,
        ev_connected=True,
        ev_soc=0.0,
        target_soc=100.0,
        battery_kwh=200.0,
        deadline=datetime(2026, 10, 26, 0, 0, tzinfo=TZ),
        charger_min_w=1000.0,
        charger_max_w=1000.0,
        pv_kwh_by_hour={},
        price_by_hour={},
        base_load_w_by_hour={},
        allow_grid=False,
        import_limit_w=None,
    )
    assert len(plan.slots) == 24  # capped at the 24 h horizon, all real distinct hours
    instants = [s.start.astimezone(ZoneInfo("UTC")) for s in plan.slots]
    assert len(set(instants)) == len(instants)
    assert all(abs(s.fraction - 1.0) < 1e-9 for s in plan.slots)


def test_dst_spring_forward_deadline_is_real_instant() -> None:
    # 2026-03-29 Europe/Madrid: 02:00-03:00 does not exist.
    now = datetime(2026, 3, 28, 22, 0, tzinfo=TZ)
    dl = resolve_deadline(now, "02:30", TZ)
    assert dl is not None and dl > now
    assert dl.astimezone(ZoneInfo("UTC")).astimezone(TZ) == dl


def test_shadow_tracker_treats_stale_readings_as_gaps() -> None:
    tracker = ShadowTracker()
    t = datetime(2026, 6, 15, 10, 0, tzinfo=TZ)
    while t < datetime(2026, 6, 15, 11, 0, tzinfo=TZ):
        tracker.observe(t, None, 4000.0, None)  # EV reading stale for the whole hour
        t += timedelta(seconds=10)
    assert tracker.observe(t, 0.0, 0.0, None) is None
    assert tracker.history == []
