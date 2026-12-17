"""Shadow hot-water observer: episodes, coverage, cache, reserve and coordinator wiring."""

from __future__ import annotations

import importlib.util
import json
import math
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from custom_components.hass_solar_orchestrator import acs_observer as mod
from custom_components.hass_solar_orchestrator.acs_demand import Draw
from custom_components.hass_solar_orchestrator.acs_observer import AcsObserver, day_length_s

MAD = ZoneInfo("Europe/Madrid")


def local(y, m, d, hh=0, mm=0, ss=0):
    return datetime(y, m, d, hh, mm, ss, tzinfo=MAD)


def no_reserve():
    return None


def run(obs, start, end, step_s, flow_fn, report_fn=None):
    """Tick the observer; ``report_fn(t)`` gives the sensor's last_reported (default t).

    Advances in UTC: adding a timedelta to an aware local datetime is wall-clock
    arithmetic and would skip (October) or revisit (March) DST hours.
    """
    t = start.astimezone(UTC)
    end = end.astimezone(UTC)
    while t <= end:
        rep = report_fn(t) if report_fn else t
        obs.observe(t, flow_fn(rep), rep, MAD)
        t += timedelta(seconds=step_s)
    return t


def zero(_t):
    return 0.0


# --------------------------------------------------------------------- episodes
def test_control_case_two_showers_with_pause_are_separate_bounded_episodes():
    obs = AcsObserver(reserve_fn_loader=no_reserve)

    def flow(t):
        lt = t.astimezone(MAD)
        hm = (lt.hour, lt.minute, lt.second)
        if (6, 46, 0) <= hm < (6, 53, 0) and not (6, 49, 0) <= hm < (6, 49, 40):
            return 4.0
        if (7, 20, 0) <= hm < (7, 31, 0):
            return 4.2
        return 0.0

    run(obs, local(2026, 12, 17, 6, 40), local(2026, 12, 17, 7, 40), 10, flow)
    eps = obs.episodes
    assert len(eps) == 2
    assert eps[0].start == local(2026, 12, 17, 6, 46).astimezone(UTC)
    assert eps[0].liters == pytest.approx(4.0 * 380 / 60, abs=0.01)
    assert eps[1].liters == pytest.approx(4.2 * 11, abs=0.01)
    assert not obs.episode_open
    assert len(obs._samples) <= 1  # raw buffer released after each episode


def test_episode_samples_are_bounded_and_long_flow_is_split():
    obs = AcsObserver(reserve_fn_loader=no_reserve)
    start = local(2026, 12, 17, 1)
    run(obs, start, start + timedelta(hours=3), 5, lambda _t: 1.0)
    assert len(obs._samples) <= mod.MAX_EPISODE_SAMPLES
    assert len(obs.episodes) >= 1
    # Split episodes never double count: total equals integrated flow so far.
    assert sum(d.liters for d in obs.episodes) <= 3 * 60 * 1.0 + 0.01


def test_repeated_reads_of_same_report_are_not_integrated_twice():
    obs = AcsObserver(reserve_fn_loader=no_reserve)
    start = local(2026, 12, 17, 7)
    # Sensor reports every 30 s, the coordinator ticks every 10 s.
    run(
        obs,
        start,
        start + timedelta(minutes=10),
        10,
        lambda t: 6.0 if t < start + timedelta(minutes=5) else 0.0,
        report_fn=lambda t: start + timedelta(seconds=((t - start).seconds // 30) * 30),
    )
    assert len(obs.episodes) == 1
    assert obs.episodes[0].liters == pytest.approx(30.0, abs=0.01)


def test_stale_last_reported_is_not_fresh_and_adds_nothing():
    obs = AcsObserver(reserve_fn_loader=no_reserve)
    frozen = local(2026, 12, 17, 6)
    run(
        obs,
        frozen + timedelta(hours=1),
        frozen + timedelta(hours=2),
        60,
        lambda _t: 8.0,
        report_fn=lambda _t: frozen,
    )
    assert obs.episodes == ()
    assert obs.payload(frozen + timedelta(hours=2), MAD)["flow_fresh"] is False
    assert obs._coverage == {}


@pytest.mark.parametrize("bad", [None, "unknown", float("nan"), float("inf"), -3.0, True])
def test_invalid_flow_values_are_gaps(bad):
    obs = AcsObserver(reserve_fn_loader=no_reserve)
    t = local(2026, 12, 17, 7)
    obs.observe(t, bad, t, MAD)
    obs.observe(t + timedelta(seconds=10), bad, "not a datetime", MAD)
    assert obs.episodes == ()
    assert not obs._fresh


# --------------------------------------------------------------------- coverage
def test_complete_zero_usage_days_are_covered():
    obs = AcsObserver(reserve_fn_loader=no_reserve)
    run(obs, local(2026, 12, 14), local(2026, 12, 17, 0, 1), 60, zero)
    assert obs.covered_days(local(2026, 12, 17, 0, 1), MAD) == {
        date(2026, 12, 14),
        date(2026, 12, 15),
        date(2026, 12, 16),
    }
    assert obs.episodes == ()


def test_partial_first_day_and_today_are_not_covered():
    obs = AcsObserver(reserve_fn_loader=no_reserve)
    run(obs, local(2026, 12, 15, 0, 20), local(2026, 12, 17, 10), 60, zero)
    assert obs.covered_days(local(2026, 12, 17, 10), MAD) == {date(2026, 12, 16)}


def test_stale_gap_breaks_coverage_of_that_day():
    obs = AcsObserver(reserve_fn_loader=no_reserve)
    gap_from, gap_to = local(2026, 12, 15, 10), local(2026, 12, 15, 10, 30)

    def report(t):
        return gap_from - timedelta(seconds=1000) if gap_from <= t < gap_to else t

    run(obs, local(2026, 12, 14), local(2026, 12, 17, 0, 1), 60, zero, report)
    assert obs.covered_days(local(2026, 12, 17, 1), MAD) == {
        date(2026, 12, 14),
        date(2026, 12, 16),
    }


def test_tick_gap_from_ha_downtime_is_uncovered():
    obs = AcsObserver(reserve_fn_loader=no_reserve)
    run(obs, local(2026, 12, 15), local(2026, 12, 15, 12), 60, zero)
    run(obs, local(2026, 12, 15, 12, 30), local(2026, 12, 16, 0, 5), 60, zero)
    assert date(2026, 12, 15) not in obs.covered_days(local(2026, 12, 16, 1), MAD)


def test_gap_while_flowing_taints_day():
    obs = AcsObserver(reserve_fn_loader=no_reserve)
    freeze = local(2026, 12, 15, 7, 5)

    def report(t):
        return freeze if freeze <= t < freeze + timedelta(minutes=16) else t

    def flow(t):
        return 6.0 if local(2026, 12, 15, 7) <= t <= freeze else 0.0

    run(obs, local(2026, 12, 15), local(2026, 12, 16, 0, 5), 30, flow, report)
    assert obs._tainted[date(2026, 12, 15)] == "gap_during_flow"
    assert date(2026, 12, 15) not in obs.covered_days(local(2026, 12, 16, 1), MAD)


@pytest.mark.parametrize(
    ("day", "seconds"),
    [(date(2026, 10, 25), 90000), (date(2026, 3, 29), 82800)],
)
def test_dst_day_lengths_and_coverage(day, seconds):
    assert day_length_s(day, MAD) == seconds
    nxt = day + timedelta(days=1)
    start = local(day.year, day.month, day.day)
    end = local(nxt.year, nxt.month, nxt.day, 0, 1)
    obs = AcsObserver(reserve_fn_loader=no_reserve)
    run(obs, start, end, 60, zero)
    assert obs._coverage[day] == pytest.approx(seconds)
    assert obs.covered_days(local(nxt.year, nxt.month, nxt.day, 1), MAD) == {day}


# ------------------------------------------------------------ restart/persistence
def test_persistence_is_bounded_summary_without_raw_samples():
    obs = AcsObserver(reserve_fn_loader=no_reserve)
    start = local(2026, 12, 16, 7)
    run(
        obs,
        local(2026, 12, 16),
        start + timedelta(minutes=3),
        10,
        lambda t: 5.0 if t >= start else 0.0,
    )
    assert obs.episode_open
    stored = obs.as_dict()
    text = json.dumps(stored, allow_nan=False)
    assert set(stored) == {"format", "episodes", "coverage", "tainted", "open_episode_start"}
    assert "5.0" not in text  # no raw flow values

    now = start + timedelta(minutes=10)
    restored = AcsObserver.from_dict(json.loads(text), now, MAD, reserve_fn_loader=no_reserve)
    assert restored._tainted[date(2026, 12, 16)] == "restart_during_episode"
    assert restored._coverage == obs._coverage
    assert not restored.episode_open and len(restored._samples) == 0


def test_restart_resuming_during_flow_taints_today():
    restored = AcsObserver.from_dict(
        None, local(2026, 12, 17, 7), MAD, reserve_fn_loader=no_reserve
    )
    t = local(2026, 12, 17, 7)
    restored.observe(t, 7.0, t, MAD)
    assert restored._tainted[date(2026, 12, 17)] == "restart_during_flow"


def test_from_dict_sanitizes_and_prunes():
    now = local(2026, 12, 17, 12)
    raw = {
        "format": 1,
        "episodes": [
            ["bad", "x", 3],
            [local(2026, 12, 16, 7).isoformat(), local(2026, 12, 16, 7, 8).isoformat(), "nan"],
            [local(2026, 12, 16, 7).isoformat(), local(2026, 12, 16, 6).isoformat(), 10],
            [local(2026, 12, 18, 7).isoformat(), local(2026, 12, 18, 7, 8).isoformat(), 10],
            [local(2026, 10, 1, 7).isoformat(), local(2026, 10, 1, 7, 8).isoformat(), 10],
            [local(2026, 12, 16, 7).isoformat(), local(2026, 12, 16, 7, 8).isoformat(), 30.5],
            "junk",
        ],
        "coverage": {"bad": 5, "2026-12-15": 1e9, "2026-12-14": "nan", "2027-01-01": 100},
        "tainted": {"2026-12-13": "x" * 100, 5: "y"},
    }
    obs = AcsObserver.from_dict(raw, now, MAD, reserve_fn_loader=no_reserve)
    assert [d.liters for d in obs.episodes] == [30.5]
    assert obs._coverage == {date(2026, 12, 15): 86400.0}
    assert len(obs._tainted[date(2026, 12, 13)]) == 40
    assert AcsObserver.from_dict({"format": 99}, now, MAD).episodes == ()
    assert AcsObserver.from_dict("garbage", now, MAD).episodes == ()


# -------------------------------------------------------------- predictions/cache
def _week_with_morning_showers():
    obs = AcsObserver(reserve_fn_loader=no_reserve)

    def flow(t):
        lt = t.astimezone(MAD)
        return 6.0 if lt.hour == 7 and lt.minute < 8 else 0.0

    run(obs, local(2026, 12, 10), local(2026, 12, 17, 0, 30), 60, flow)
    return obs


def test_predictions_learn_from_covered_days_and_payload_is_json():
    obs = _week_with_morning_showers()
    assert len(obs.covered_days(local(2026, 12, 17, 0, 30), MAD)) == 7
    obs.refresh(local(2026, 12, 17, 0, 30), MAD, temp_c=45.0, model=None, plan=None)
    payload = obs.payload(local(2026, 12, 17, 0, 30), MAD)
    json.dumps(payload, allow_nan=False)
    assert payload["mode"] == "shadow"
    assert payload["covered_days"] == 7
    assert payload["predictions"] >= 1
    first = datetime.fromisoformat(payload["next_draws"][0]["start"])
    assert first.astimezone(MAD).hour == 7
    assert payload["reserve"] == {"status": "unavailable"}


def test_predictions_are_cached_between_ticks(monkeypatch):
    obs = AcsObserver(reserve_fn_loader=no_reserve)
    calls = []
    real = mod.predict_draws

    def counting(*args, **kwargs):
        calls.append(args[1])
        return real(*args, **kwargs)

    monkeypatch.setattr(mod, "predict_draws", counting)
    t = local(2026, 12, 17, 8)
    for i in range(60):
        obs.refresh(t + timedelta(seconds=10 * i), MAD, temp_c=40.0, model=None, plan=None)
    assert len(calls) == 1
    obs.refresh(t + timedelta(minutes=16), MAD, temp_c=40.0, model=None, plan=None)
    assert len(calls) == 2
    stop = t + timedelta(minutes=20)
    run(
        obs,
        t + timedelta(minutes=17),
        t + timedelta(minutes=25),
        10,
        lambda x: 5.0 if x < stop else 0.0,
    )
    obs.refresh(t + timedelta(minutes=25), MAD, temp_c=40.0, model=None, plan=None)
    assert len(calls) == 3  # new episode invalidates the cache


def test_prediction_failure_is_isolated(monkeypatch):
    obs = AcsObserver(reserve_fn_loader=no_reserve)
    monkeypatch.setattr(mod, "predict_draws", MagicMock(side_effect=ValueError("boom")))
    obs.refresh(local(2026, 12, 17, 8), MAD, temp_c=None, model=None, plan=None)
    payload = obs.payload(local(2026, 12, 17, 8), MAD)
    assert payload["predictions"] == 0
    assert payload["error"] == "predict: ValueError"


# ---------------------------------------------------------------------- reserve
def test_reserve_contract_and_cache():
    calls = []
    plan = object()
    model = object()

    def reserve_report(now, temp_c, model_, draws, plan_, target_c=38.0):
        calls.append((now, temp_c, model_, draws, plan_, target_c))
        return {"status": "ok", "deficit_l": 0.0, "at": now}

    obs = _week_with_morning_showers()
    obs._reserve_loader = lambda: reserve_report
    t = local(2026, 12, 17, 0, 30)
    obs.refresh(t, MAD, temp_c=50.0, model=model, plan=plan)
    obs.refresh(t + timedelta(seconds=30), MAD, temp_c=50.2, model=model, plan=plan)
    assert len(calls) == 1
    now, temp, model_, draws, plan_, target = calls[0]
    assert now.tzinfo is not None and temp == 50.0 and model_ is model and plan_ is plan
    assert target == 38.0
    assert draws and all(isinstance(d, Draw) for d in draws)
    reserve = obs.payload(t, MAD)["reserve"]
    assert reserve["status"] == "ok" and isinstance(reserve["at"], str)
    obs.refresh(t + timedelta(seconds=60), MAD, temp_c=49.0, model=model, plan=plan)
    assert len(calls) == 2  # significant temperature change
    obs.refresh(t + timedelta(seconds=70), MAD, temp_c=49.0, model=model, plan=object())
    assert len(calls) == 3  # new heater plan


@pytest.mark.parametrize(
    ("fn", "expected"),
    [
        (MagicMock(side_effect=RuntimeError("x")), {"status": "error", "error": "RuntimeError"}),
        (lambda *a, **k: {"x": math.nan}, {"status": "error", "error": "ValueError"}),
        (lambda *a, **k: [1, 2], {"status": "error", "error": "invalid_report"}),
    ],
)
def test_reserve_failures_are_isolated(fn, expected):
    obs = AcsObserver(reserve_fn_loader=lambda: fn)
    obs.refresh(local(2026, 12, 17, 8), MAD, temp_c=40.0, model=None, plan=None)
    assert obs.payload(local(2026, 12, 17, 8), MAD)["reserve"] == expected


def test_reserve_loader_failure_is_unavailable():
    def broken():
        raise RuntimeError("import exploded")

    obs = AcsObserver(reserve_fn_loader=broken)
    obs.refresh(local(2026, 12, 17, 8), MAD, temp_c=40.0, model=None, plan=None)
    assert obs.payload(local(2026, 12, 17, 8), MAD)["reserve"] == {"status": "unavailable"}


# ---------------------------------------------------------------- coordinator
NOW = datetime(2026, 6, 13, 10, tzinfo=UTC)


@pytest.fixture
def make_coordinator(monkeypatch):
    if importlib.util.find_spec("homeassistant") is None:
        pytest.skip("homeassistant package not installed")
    from custom_components.hass_solar_orchestrator import coordinator as integration
    from custom_components.hass_solar_orchestrator.const import (
        CONF_GRID_POWER_ENTITY,
        CONF_HEATER_FLOW_ENTITY,
        CONF_HEATER_SWITCH_ENTITY,
        CONF_SOLAR_POWER_ENTITY,
        OperatingMode,
    )

    monkeypatch.setattr(integration.dt_util, "utcnow", lambda: NOW)
    monkeypatch.setattr(integration, "Store", MagicMock())
    monkeypatch.setattr(
        integration.DataUpdateCoordinator,
        "__init__",
        lambda self, hass, *args, **kwargs: setattr(self, "hass", hass),
    )

    def make():
        hass = MagicMock()
        states = {}
        hass.states.get.side_effect = states.get
        hass.states.async_all.return_value = []
        hass.services.async_call = AsyncMock()
        entry = SimpleNamespace(
            entry_id="test",
            data={
                CONF_GRID_POWER_ENTITY: "sensor.grid",
                CONF_SOLAR_POWER_ENTITY: "sensor.solar",
                CONF_HEATER_SWITCH_ENTITY: "switch.water",
                CONF_HEATER_FLOW_ENTITY: "sensor.flow",
            },
            options={},
        )
        coord = integration.SolarOrchestratorCoordinator(hass, entry)
        coord._store = AsyncMock()
        coord.async_request_refresh = AsyncMock()
        coord.config.boot_grace_seconds = 0
        coord.config.mode = OperatingMode.OBSERVING

        def report(entity, value, unit="W", age=0):
            states[entity] = SimpleNamespace(
                state=value,
                attributes={"unit_of_measurement": unit},
                last_reported=NOW - timedelta(seconds=age),
            )

        report("sensor.grid", "-2000")
        report("sensor.solar", "2.5", "kW")
        report("switch.water", "off")
        report("sensor.flow", "6.5", "L/min")
        return coord, report

    return make


async def test_coordinator_exposes_shadow_payload_and_persists_summary(make_coordinator):
    coord, _ = make_coordinator()
    plan = await coord._async_update_data()
    acs = coord.get_heater_plan_payload()["acs"]
    assert acs["mode"] == "shadow"
    assert isinstance(acs["covered_days"], int) and isinstance(acs["predictions"], int)
    assert isinstance(acs["reserve"], dict)
    assert acs["flow_fresh"] is True and acs["episode_open"] is True
    json.dumps(acs, allow_nan=False)
    assert coord._store.async_save.await_count == 1  # only the existing checkpoint
    stored = coord._store.async_save.await_args.args[0]
    assert set(stored["acs_observer"]) == {
        "format",
        "episodes",
        "coverage",
        "tainted",
        "open_episode_start",
    }
    assert not plan.actions
    coord.hass.services.async_call.assert_not_awaited()


async def test_coordinator_isolates_observer_failures(make_coordinator, monkeypatch):
    baseline, _ = make_coordinator()
    expected = await baseline._async_update_data()

    coord, _ = make_coordinator()
    monkeypatch.setattr(coord._acs, "observe", MagicMock(side_effect=RuntimeError("boom")))
    monkeypatch.setattr(coord._acs, "payload", MagicMock(side_effect=RuntimeError("boom")))
    plan = await coord._async_update_data()
    assert plan.actions == expected.actions
    assert plan.simulated_actions == expected.simulated_actions
    assert coord.get_heater_plan_payload()["acs"] == {"mode": "shadow", "error": "RuntimeError"}
    assert coord._store.async_save.await_count == baseline._store.async_save.await_count
    coord.hass.services.async_call.assert_not_awaited()


async def test_coordinator_restores_observer_and_discards_corrupt_state(make_coordinator):
    coord, _ = make_coordinator()
    await coord._async_update_data()
    stored = dict(coord._store.async_save.await_args.args[0])
    restarted, _ = make_coordinator()
    restarted._store.async_load.return_value = stored
    await restarted.async_load_state()
    assert restarted._acs._tainted  # episode open at save → day marked incomplete

    corrupt, _ = make_coordinator()
    corrupt._store.async_load.return_value = {
        **stored,
        "acs_observer": {"format": 1, "episodes": 5},
    }
    await corrupt.async_load_state()
    assert corrupt._acs.episodes == ()
