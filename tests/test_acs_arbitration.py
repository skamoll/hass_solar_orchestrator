"""Tests for the observational heater relay arbitration."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from custom_components.hass_solar_orchestrator.acs_arbitration import (
    OWNER_COMFORT,
    OWNER_EXTERNAL,
    OWNER_MANUAL,
    OWNER_NONE,
    OWNER_UNKNOWN,
    OWNER_UNOWNED_ON,
    POWER_MAX_AGE_S,
    REC_HOLD,
    REC_OBSERVE,
    REC_RELEASE,
    REC_TAKE,
    ArbitrationInput,
    from_runtime,
    recommend,
)
from custom_components.hass_solar_orchestrator.models import (
    EnergySnapshot,
    OrchestratorConfig,
    OrchestratorState,
)

TZ = ZoneInfo("Europe/Madrid")


def at(hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(2026, 12, 17, hh, mm, ss, tzinfo=TZ)


def base(now: datetime, **kw) -> ArbitrationInput:
    """Free relay, every reading fresh, reserve at high risk, ample headroom."""
    fields = {
        "now": now,
        "power_w": 0.0,
        "power_at": now,
        "temp_c": 35.0,
        "temp_at": now,
        "flow_l_min": 0.0,
        "flow_at": now,
        "reserve_risk": "high",
        "reserve_at": now,
        "headroom_w": 4000.0,
        "headroom_at": now,
        "battery_soc": 60.0,
        "soc_at": now,
        "battery_low_reserve": False,
    }
    fields.update(kw)
    return ArbitrationInput(**fields)


def on(now: datetime, watts: float = 1030.0, **kw) -> ArbitrationInput:
    return base(now, relay_on=True, power_w=watts, **kw)


# --------------------------------------------------------------- 17 December episode


def test_dec17_first_draw_relay_off_shower_blocks_takeover() -> None:
    res = recommend(base(at(6, 50), flow_l_min=4.0, shower_veto_active=True))
    assert res.owner == OWNER_NONE
    assert res.draw_active
    assert res.recommendation == REC_OBSERVE
    assert res.reason == "shower_veto"
    assert not res.takeover_allowed


def test_dec17_second_draw_external_heating_is_not_ours() -> None:
    res = recommend(on(at(7, 25), flow_l_min=4.0, shower_veto_active=True))
    assert res.owner == OWNER_UNOWNED_ON
    assert res.activity == "heating"
    assert res.draw_active
    assert res.recommendation == REC_OBSERVE
    assert not res.takeover_allowed


def test_dec17_recovery_heating_without_flags_infers_no_transfer() -> None:
    res = recommend(on(at(8, 30), temp_c=38.0, flow_l_min=0.178))
    assert res.owner == OWNER_UNOWNED_ON
    assert res.activity == "heating"
    assert not res.draw_active
    assert res.reason == OWNER_UNOWNED_ON
    assert not res.takeover_allowed


def test_dec17_plug_lag_marks_power_stale() -> None:
    now = at(8, 30)
    res = recommend(on(now, power_at=now - timedelta(seconds=300)))
    assert res.activity == "power_unknown"
    assert "stale_power" in res.blockers
    assert not res.takeover_allowed


@pytest.mark.parametrize(("age", "stale"), [(POWER_MAX_AGE_S, False), (POWER_MAX_AGE_S + 1, True)])
def test_power_age_boundary(age: float, stale: bool) -> None:
    now = at(8, 30)
    res = recommend(on(now, power_at=now - timedelta(seconds=age)))
    assert ("stale_power" in res.blockers) is stale
    assert (res.activity == "power_unknown") is stale


def test_dec17_thermostat_cut_is_idle_not_release() -> None:
    inp = on(at(8, 59), watts=50.0, temp_c=43.0, thermostat_idle=True, comfort_owned=True)
    res = recommend(inp)
    assert res.owner == OWNER_COMFORT
    assert res.activity == "thermostat_idle"
    assert (res.recommendation, res.reason) == (REC_HOLD, "thermostat_idle")


def test_low_power_without_engine_idle_flag_is_not_idle() -> None:
    assert recommend(on(at(8, 59), watts=50.0)).activity == "low_power"


def test_stale_power_never_reads_as_idle() -> None:
    now = at(8, 59)
    inp = on(now, watts=0.0, thermostat_idle=True, power_at=now - timedelta(minutes=10))
    assert recommend(inp).activity == "power_unknown"


# --------------------------------------------------------------- take / block


def test_take_only_with_fresh_data_risk_and_headroom() -> None:
    res = recommend(base(at(12, 0)))
    assert (res.recommendation, res.reason) == (REC_TAKE, "reserve_risk")
    assert res.takeover_allowed
    assert res.blockers == ()


def test_insufficient_headroom_blocks_take() -> None:
    res = recommend(base(at(12, 0), headroom_w=1200.0))
    assert (res.recommendation, res.reason) == (REC_OBSERVE, "margin_insufficient")


@pytest.mark.parametrize(
    ("change", "blocker"),
    [
        ({"headroom_at": at(11, 59)}, "stale_margin"),
        ({"headroom_w": None}, "stale_margin"),
        ({"temp_at": at(11, 0)}, "stale_temperature"),
        ({"temp_c": None}, "stale_temperature"),
        ({"reserve_at": at(10, 0)}, "stale_reserve"),
        ({"reserve_risk": None}, "stale_reserve"),
        ({"temp_at": at(12, 5)}, "stale_temperature"),  # future sample
        ({"quarantined": True}, "quarantine"),
        ({"relay_available": False}, "relay_unknown"),
        ({"flow_l_min": None}, "stale_flow"),
        ({"flow_at": None}, "stale_flow"),
        ({"flow_at": at(11, 57)}, "stale_flow"),
        ({"flow_at": at(12, 1)}, "stale_flow"),  # future sample
        ({"flow_at": datetime(2026, 12, 17, 12, 0)}, "stale_flow"),  # naive mark
        ({"flow_l_min": 4.0}, "draw_active"),
        ({"shower_veto_active": True}, "shower_veto"),
        ({"battery_low_reserve": True}, "battery_low_reserve"),
        ({"battery_low_reserve": None}, "battery_reserve_unknown"),
        ({"battery_soc": None}, "stale_soc"),
        ({"soc_at": None}, "stale_soc"),
        ({"soc_at": at(11, 0)}, "stale_soc"),
        ({"soc_at": at(12, 1)}, "stale_soc"),
        ({"reserve_at": at(12, 1)}, "stale_reserve"),
        ({"headroom_at": at(12, 1)}, "stale_margin"),
        ({"headroom_w": float("nan")}, "stale_margin"),
        ({"headroom_w": float("inf")}, "stale_margin"),
        ({"flow_l_min": float("nan")}, "stale_flow"),
        ({"temp_c": float("inf")}, "stale_temperature"),
        ({"battery_soc": float("nan")}, "stale_soc"),
        ({"nominal_w": float("nan")}, "invalid_nominal"),
        ({"manual_override": "off"}, "manual"),
        ({"manual_total_until": at(13, 0)}, "manual"),
        ({"external_override_until": at(12, 30)}, "external_override"),
    ],
)
def test_blockers_forbid_take(change: dict, blocker: str) -> None:
    res = recommend(replace(base(at(12, 0)), **change))
    assert blocker in res.blockers
    assert not res.takeover_allowed


def test_low_or_unknown_reserve_does_not_take() -> None:
    assert recommend(base(at(12, 0), reserve_risk="low")).reason == "reserve_ok"
    assert recommend(base(at(12, 0), reserve_risk="unknown")).reason == "reserve_unknown"


def test_relay_unavailable_is_unknown_not_off() -> None:
    res = recommend(base(at(12, 0), relay_available=False))
    assert (res.owner, res.activity) == (OWNER_UNKNOWN, "unknown")


# --------------------------------------------------------------- manual / external


def test_manual_override_owns_until_expiry() -> None:
    now = at(12, 0)
    active = recommend(on(now, manual_override="on", manual_until=now + timedelta(hours=1)))
    assert (active.owner, active.recommendation) == (OWNER_MANUAL, REC_OBSERVE)
    expired = recommend(on(now, manual_override="on", manual_until=now - timedelta(seconds=1)))
    assert expired.owner == OWNER_UNOWNED_ON


def test_manual_total_blocks_owned_heater() -> None:
    now = at(12, 0)
    res = recommend(on(now, solar_owned=True, manual_total_until=now + timedelta(hours=1)))
    assert res.owner == OWNER_MANUAL
    assert "manual" in res.blockers


def test_external_override_window() -> None:
    now = at(12, 0)
    res = recommend(base(now, external_override_until=now + timedelta(minutes=30)))
    assert res.owner == OWNER_EXTERNAL
    assert not res.takeover_allowed


# --------------------------------------------------------------- owned relay


def test_owned_margin_deficit_recommends_release() -> None:
    res = recommend(on(at(12, 0), solar_owned=True, headroom_w=-200.0, reserve_risk="low"))
    assert (res.recommendation, res.reason) == (REC_RELEASE, "margin_deficit")


def test_shower_veto_keeps_owned_heater() -> None:
    res = recommend(on(at(7, 25), solar_owned=True, shower_veto_active=True))
    assert (res.recommendation, res.reason) == (REC_HOLD, "shower_veto")


def test_icp_deficit_outranks_shower_veto() -> None:
    inp = on(at(7, 25), solar_owned=True, headroom_w=-200.0, shower_veto_active=True)
    assert recommend(inp).recommendation == REC_RELEASE


def test_icp_deficit_outranks_high_reserve_risk() -> None:
    res = recommend(on(at(7, 40), comfort_owned=True, headroom_w=-200.0))
    assert (res.recommendation, res.reason) == (REC_RELEASE, "margin_deficit")


def test_stale_margin_never_releases() -> None:
    res = recommend(on(at(12, 0), solar_owned=True, headroom_w=-200.0, headroom_at=at(11, 0)))
    assert res.recommendation == REC_HOLD


def test_owned_flag_with_relay_off_is_a_discrepancy() -> None:
    res = recommend(base(at(12, 0), solar_owned=True))
    assert (res.recommendation, res.reason) == (REC_HOLD, "owned_relay_off")


def test_quarantine_holds_owned_heater() -> None:
    res = recommend(on(at(12, 0), solar_owned=True, quarantined=True, headroom_w=-500.0))
    assert (res.recommendation, res.reason) == (REC_HOLD, "quarantine")


# --------------------------------------------------------------- adapter


def test_from_runtime_reuses_engine_state() -> None:
    now = at(7, 25)
    snap = EnergySnapshot(
        now=now,
        local_sample_time=now,
        heater_on=True,
        heater_temp_c=33.0,
        heater_power_w=1030.0,
        heater_power_sample_time=now - timedelta(seconds=10),
        heater_flow_l_min=4.0,
    )
    state = OrchestratorState(shower_veto_until=now + timedelta(minutes=15))
    reserve = {"status": "ok", "risk": "high", "generated_at": now.isoformat()}
    inp = from_runtime(snap, state, OrchestratorConfig(), reserve, headroom_w=3000.0)
    res = recommend(inp)
    assert inp.shower_veto_active
    assert res.owner == OWNER_UNOWNED_ON
    assert not res.takeover_allowed
    json.dumps(res.as_dict())


def test_from_runtime_invalid_reserve_is_stale() -> None:
    now = at(12, 0)
    snap = EnergySnapshot(now=now, local_sample_time=now, heater_temp_c=35.0)
    reserve = {"status": "no_data", "risk": "unknown", "generated_at": now.isoformat()}
    inp = from_runtime(snap, OrchestratorState(), OrchestratorConfig(), reserve, 4000.0)
    assert "stale_reserve" in recommend(inp).blockers


def _plan(**kw) -> SimpleNamespace:
    fields = {
        "shower_veto_active": False,
        "heater_thermostat_idle": False,
        "icp_headroom_w": 4000.0,
        "battery_low_reserve": False,
    }
    fields.update(kw)
    return SimpleNamespace(**fields)


def _runtime(now: datetime, flow: float = 0.0, plan=None, **marks) -> ArbitrationInput:
    snap = EnergySnapshot(
        now=now,
        local_sample_time=now,
        heater_temp_c=35.0,
        heater_flow_l_min=flow,
        battery_soc=60.0,
        battery_soc_sample_time=now,
    )
    reserve = {"status": "ok", "risk": "high", "generated_at": now.isoformat()}
    cfg = OrchestratorConfig()
    return from_runtime(snap, OrchestratorState(), cfg, reserve, 4000.0, plan=plan, **marks)


def test_from_runtime_without_marks_never_dates_values_now() -> None:
    inp = _runtime(at(12, 0), flow=4.0, plan=_plan())
    assert (inp.temp_at, inp.flow_at) == (None, None)
    res = recommend(inp)
    assert {"stale_temperature", "stale_flow"} <= set(res.blockers)
    assert not res.draw_active
    assert not res.takeover_allowed


def test_from_runtime_fresh_marks_allow_take() -> None:
    now = at(12, 0)
    res = recommend(_runtime(now, plan=_plan(), temp_at=now - timedelta(seconds=30), flow_at=now))
    assert res.blockers == ()
    assert res.takeover_allowed


def test_from_runtime_active_draw_blocks_take() -> None:
    now = at(12, 0)
    res = recommend(_runtime(now, flow=4.0, plan=_plan(), temp_at=now, flow_at=now))
    assert res.draw_active
    assert "draw_active" in res.blockers
    assert not res.takeover_allowed


def test_from_runtime_stale_marks_block_take() -> None:
    now = at(12, 0)
    old = now - timedelta(hours=1)
    res = recommend(_runtime(now, flow=4.0, plan=_plan(), temp_at=old, flow_at=old))
    assert {"stale_temperature", "stale_flow"} <= set(res.blockers)
    assert not res.draw_active
    assert not res.takeover_allowed


def test_from_runtime_battery_reserve_veto() -> None:
    now = at(12, 0)
    low = recommend(_runtime(now, plan=_plan(battery_low_reserve=True), temp_at=now, flow_at=now))
    assert "battery_low_reserve" in low.blockers
    assert not low.takeover_allowed
    unknown = recommend(_runtime(now, temp_at=now, flow_at=now))  # no DispatchPlan
    assert "battery_reserve_unknown" in unknown.blockers
    assert not unknown.takeover_allowed


def test_from_runtime_stale_soc_blocks_take() -> None:
    now = at(12, 0)
    inp = replace(_runtime(now, plan=_plan(), temp_at=now, flow_at=now), soc_at=at(11, 0))
    res = recommend(inp)
    assert "stale_soc" in res.blockers
    assert not res.takeover_allowed


def test_from_runtime_prefers_dispatch_plan_outputs() -> None:
    now = at(12, 0)
    snap = EnergySnapshot(now=now, local_sample_time=now)
    state = OrchestratorState(shower_veto_until=now + timedelta(minutes=5))
    plan = _plan(heater_thermostat_idle=True, icp_headroom_w=-50.0)
    inp = from_runtime(snap, state, OrchestratorConfig(), None, 9999.0, plan=plan)
    assert (inp.shower_veto_active, inp.thermostat_idle, inp.headroom_w) == (False, True, -50.0)
    assert inp.battery_low_reserve is False


def test_from_runtime_marks_are_keyword_only() -> None:
    snap = EnergySnapshot(now=at(12, 0))
    with pytest.raises(TypeError):
        from_runtime(snap, OrchestratorState(), OrchestratorConfig(), None, 0.0, at(12, 0))
