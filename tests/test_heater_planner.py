"""Tests for the water-heater thermal model, learner and comfort planner."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.hass_solar_orchestrator.heater_planner import (
    STATUS_AT_RISK,
    STATUS_DISABLED,
    STATUS_GRID,
    STATUS_NO_DATA,
    STATUS_OK,
    HeaterLearner,
    HeaterModel,
    build_heater_plan,
    format_comfort_times,
    parse_comfort_times,
)

TZ = ZoneInfo("Europe/Madrid")


def _hours(start: datetime, n: int) -> list[datetime]:
    base = start.replace(minute=0, second=0, microsecond=0)
    return [base + timedelta(hours=i) for i in range(n)]


def _plan(now: datetime, **kw):
    args = {
        "enabled": True,
        "temp_c": 25.0,
        "model": HeaterModel(),
        "comfort_times": parse_comfort_times("07:00, 20:00"),
        "comfort_temp_c": 40.0,
        "solar_target_c": 48.0,
        "surplus_w_by_hour": {},
        "price_by_hour": {},
        "demand_l_by_hour": {},
        "base_load_w_by_hour": {},
        "import_limit_w": 5500.0,
    }
    args.update(kw)
    return build_heater_plan(now, **args)


def test_parse_comfort_times() -> None:
    specs = parse_comfort_times("20:00, 07:00;7:00, 25:00, x, lx 17:00@45, LMXJVSD 9:30, D 8:00@99")
    assert [str(s) for s in specs] == ["07:00", "09:30", "LX 17:00@45", "20:00"]
    assert parse_comfort_times(None) == ()
    assert format_comfort_times(specs) == "07:00, 09:30, LX 17:00@45, 20:00"


def test_disabled_and_no_data() -> None:
    now = datetime(2026, 11, 30, 14, 0, tzinfo=TZ)
    assert _plan(now, enabled=False).status == STATUS_DISABLED
    assert _plan(now, temp_c=None).status == STATUS_NO_DATA


def test_already_hot_needs_nothing() -> None:
    now = datetime(2026, 11, 30, 18, 0, tzinfo=TZ)
    plan = _plan(now, temp_c=48.0)
    assert plan.status == STATUS_OK
    assert plan.grid_kwh == 0
    assert all(w.met for w in plan.windows)


def test_grid_heating_goes_to_cheapest_latest_hours_before_window() -> None:
    now = datetime(2026, 11, 30, 22, 0, tzinfo=TZ)  # next window: 07:00
    prices = {h: 0.30 for h in _hours(now, 26)}
    for h in _hours(now, 26):
        if 0 <= h.hour < 8:
            prices[h] = 0.10  # P3
    plan = _plan(now, temp_c=25.0, price_by_hour=prices, comfort_times=parse_comfort_times("07:00"))
    assert plan.status == STATUS_GRID
    grid_steps = [s for s in plan.steps if s.grid]
    assert grid_steps
    assert all(s.price_eur_kwh == 0.10 for s in grid_steps)
    # "Just in time": the last grid step ends right before 07:00 (latest-first on ties).
    assert grid_steps[-1].start.hour == 6 and grid_steps[-1].start.minute == 45
    w = plan.windows[0]
    assert w.met and w.predicted_c >= 40.0
    # Roughly (41 - 25) °C * 0.104 kWh/°C plus standby losses.
    assert 1.6 < plan.grid_kwh < 2.4


def test_solar_first_with_grid_backup_only_after_the_sun() -> None:
    now = datetime(2026, 11, 30, 10, 0, tzinfo=TZ)
    surplus = {h: (2000.0 if 11 <= h.hour < 15 else 0.0) for h in _hours(now, 26)}
    times = parse_comfort_times("20:00")
    plan = _plan(now, temp_c=25.0, surplus_w_by_hour=surplus, comfort_times=times)
    assert plan.solar_kwh > 1.5
    assert plan.windows[0].predicted_c >= 40.0  # expected (with sun)
    assert plan.windows[0].met  # guaranteed even if the sun fails
    sun_end = max(s.start for s in plan.steps if s.solar)
    backup = [s for s in plan.steps if s.grid]
    assert backup and all(s.start > sun_end for s in backup)  # sun gets its chance first


def test_guarantee_holds_when_forecast_sun_is_too_late_to_matter() -> None:
    # 15:15 with sun forecast 15:15-16:00 and a 45 °C need at 19:00 (water at 22 °C).
    now = datetime(2026, 11, 30, 15, 17, tzinfo=TZ)
    surplus = {h: (1500.0 if h.hour == 15 else 0.0) for h in _hours(now, 26)}
    times = parse_comfort_times("LX 19:00@45")
    plan = _plan(now, temp_c=22.0, surplus_w_by_hour=surplus, comfort_times=times)
    w = plan.windows[0]
    assert w.target_c == 45.0 and w.met
    # Without any sun the backup alone reaches 45 °C by 19:00, so it must start by ~16:30.
    first_backup = min(s.start for s in plan.steps if s.grid)
    assert first_backup.hour <= 16


def test_unknown_or_limited_hours_make_it_at_risk() -> None:
    now = datetime(2026, 11, 30, 19, 30, tzinfo=TZ)  # 30 min before 20:00, water cold
    plan = _plan(now, temp_c=25.0, comfort_times=parse_comfort_times("20:00"))
    assert plan.status == STATUS_AT_RISK
    # It still heats now: every available step before the window is used.
    assert plan.grid_heat_now(now + timedelta(minutes=1))


def test_icp_limit_blocks_grid_heating() -> None:
    now = datetime(2026, 11, 30, 22, 0, tzinfo=TZ)
    plan = _plan(
        now,
        base_load_w_by_hour={h: 5000.0 for h in range(24)},
        import_limit_w=5500.0,
        comfort_times=parse_comfort_times("07:00"),
    )
    assert plan.grid_kwh == 0
    assert plan.status == STATUS_AT_RISK


def test_thermostat_cap_limits_comfort_and_warns() -> None:
    now = datetime(2026, 11, 30, 22, 0, tzinfo=TZ)
    plan = _plan(now, comfort_temp_c=60.0, comfort_times=parse_comfort_times("07:00"))
    assert plan.windows[0].target_c <= HeaterModel().max_c
    assert any("termostato" in w for w in plan.warnings)


def test_demand_lowers_prediction_and_triggers_heating() -> None:
    now = datetime(2026, 11, 30, 12, 0, tzinfo=TZ)
    kw = {"temp_c": 48.0, "comfort_times": parse_comfort_times("20:00")}
    dry = _plan(now, comfort_temp_c=30.0, **kw)
    wet = _plan(now, comfort_temp_c=30.0, demand_l_by_hour={h: 15.0 for h in range(24)}, **kw)
    assert wet.windows[0].predicted_c < dry.windows[0].predicted_c - 3
    # With a 40 °C comfort target the same draws force (cheap) grid heating.
    guarded = _plan(now, comfort_temp_c=40.0, demand_l_by_hour={h: 15.0 for h in range(24)}, **kw)
    assert guarded.grid_kwh > 0 and guarded.windows[0].met


def test_hourly_aggregation_and_dict() -> None:
    now = datetime(2026, 11, 30, 22, 10, tzinfo=TZ)
    plan = _plan(now, comfort_times=parse_comfort_times("07:00"))
    data = plan.as_dict()
    assert data["slots"][0]["start"].startswith("2026-11-30T22:00")
    assert abs(sum(s["fraction"] for s in data["slots"]) - 24.0) < 1e-6
    assert data["windows"][0]["at"].startswith("2026-12-01T07:00")


def test_learner_estimates_power_capacity_cutoff_and_ua() -> None:
    learner = HeaterLearner()
    t = datetime(2026, 11, 1, 10, 0, tzinfo=TZ)
    temp = 25.0
    # Heat 150 min at 1.2 kW with C = 0.12 kWh/°C, no draws, until the thermostat cuts.
    for _ in range(150 * 6):
        temp += 1.2 * (10 / 3600) / 0.12
        learner.observe(t, temp, 1200.0, 0.0, True)
        t += timedelta(seconds=10)
    for _ in range(6 * 60 * 6):  # 6 h idle; switch stays on (thermostat open)
        temp = 23.0 + (temp - 23.0) * pow(2.718281828, -0.025 * (10 / 3600))
        learner.observe(t, temp, 0.0, 0.0, True)
        t += timedelta(seconds=10)
    learner.observe(t, temp, 1200.0, 0.0, True)  # ends the idle window
    m = learner.model
    assert abs(m.power_w - 1200.0) < 30
    assert abs(m.cap_kwh_per_c - 0.12) < 0.01
    assert abs(m.max_c - 50.0) < 0.5
    assert learner.cutoff_samples
    # UA = k*C = 0.025 * 0.12 kWh/K/h = 3 W/K
    assert abs(m.ua_w_per_k - 3.0) < 0.4


def test_learner_demand_profile_and_persistence() -> None:
    learner = HeaterLearner()
    t = datetime(2026, 11, 1, 7, 0, tzinfo=TZ)
    while t < datetime(2026, 11, 1, 8, 0, 30, tzinfo=TZ):
        flow = 6.0 if t.minute < 10 else 0.0  # 60 L at 07:00-07:10
        learner.observe(t, 40.0, 0.0, flow, False)
        t += timedelta(seconds=10)
    assert abs(learner.demand_l_by_hour[7] - 60.0) < 2.0
    restored = HeaterLearner.from_dict(learner.as_dict())
    assert restored.demand_l_by_hour[7] == round(learner.demand_l_by_hour[7], 2)
    assert restored.model.as_dict() == learner.model.as_dict()
    assert HeaterLearner.from_dict({"model": {"power_w": "nan", "max_c": 999}}).model.max_c == 80.0


def test_weekday_specific_need_with_its_own_temperature() -> None:
    # Monday 2026-11-30 10:00: basketball (L, X) at 17:00 needs 45 °C; daily 20:00 at 40 °C.
    now = datetime(2026, 11, 30, 10, 0, tzinfo=TZ)
    plan = _plan(now, temp_c=30.0, comfort_times=parse_comfort_times("20:00, LX 17:00@45"))
    sport = next(w for w in plan.windows if w.at.hour == 17)
    assert sport.target_c == 45.0 and sport.met and sport.predicted_c >= 45.0
    # Tuesday: no 17:00 need.
    tue = _plan(
        now + timedelta(days=1), temp_c=30.0, comfort_times=parse_comfort_times("LX 17:00@45")
    )
    assert all(w.at.hour != 17 or w.at.weekday() != 1 for w in tue.windows)


def test_specs_from_ha_schedule_helper() -> None:
    from custom_components.hass_solar_orchestrator.heater_planner import specs_from_schedule

    schedule = {
        "monday": [
            {"from": "07:00:00", "to": "08:00:00"},
            {"from": "19:00:00", "to": "20:00:00", "data": {"temperatura": 45}},
        ],
        "tuesday": [{"from": "07:30:00", "to": "08:00:00", "data": {"temp": "bad"}}],
        "sunday": [{"from": "25:00:00", "to": "26:00:00"}, "junk"],
        "wednesday": "junk",
    }
    specs = specs_from_schedule(schedule)
    assert [str(s) for s in specs] == ["L 07:00", "M 07:30", "L 19:00@45"]
    assert specs_from_schedule(None) == ()
    # A Monday plan sees both Monday blocks, with the 45 °C one at 19:00.
    now = datetime(2026, 11, 30, 10, 0, tzinfo=TZ)
    plan = _plan(now, temp_c=30.0, comfort_times=specs)
    assert [(w.at.hour, w.target_c) for w in plan.windows] == [(19, 45.0), (7, 40.0)]


def test_format_groups_days_with_same_time_and_temperature() -> None:
    from custom_components.hass_solar_orchestrator.heater_planner import specs_from_schedule

    days = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    schedule = {
        d: [
            {"from": "07:00:00", "to": "08:00:00"},
            *(
                [{"from": "19:00:00", "to": "20:00:00", "data": {"temperatura": 45}}]
                if d in ("monday", "wednesday")
                else []
            ),
            {"from": "20:00:00", "to": "21:00:00"},
        ]
        for d in days
    }
    text = format_comfort_times(specs_from_schedule(schedule))
    assert text == "07:00, LX 19:00@45, 20:00"
    # Round-trip: the compact text parses back to the same needs.
    assert format_comfort_times(parse_comfort_times(text)) == text
