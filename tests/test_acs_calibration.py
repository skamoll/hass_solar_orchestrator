"""Hot-water thermal calibration: sample validation, coverage, gaps, flow and migration."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.hass_solar_orchestrator.heater_planner import (
    CALIBRATION_INSUFFICIENT,
    CALIBRATION_OK,
    CALIBRATION_UNCALIBRATED,
    REJECT_COVERAGE,
    REJECT_DRAW,
    REJECT_FLOW_UNKNOWN,
    REJECT_GAP,
    REJECT_OUT_OF_RANGE,
    HeaterLearner,
    HeaterModel,
)

TZ = ZoneInfo("Europe/Madrid")
T0 = datetime(2026, 12, 17, 8, 0, tzinfo=TZ)
DEFAULT_CAP = HeaterModel().cap_kwh_per_c


def _run(
    learner: HeaterLearner,
    start: datetime,
    seconds: int,
    temp: Callable[[int], float | None],
    power: Callable[[int], float | None],
    flow: Callable[[int], float | None] = lambda s: 0.0,
    switch: Callable[[int], bool] = lambda s: True,
    step: int = 10,
) -> datetime:
    for s in range(0, seconds, step):
        learner.observe(start + timedelta(seconds=s), temp(s), power(s), flow(s), switch(s))
    return start + timedelta(seconds=seconds)


def _continuous_cycle(learner: HeaterLearner, start: datetime = T0, **kw) -> datetime:
    """Doc case: 1040 W for 3600 s, 30 -> 40 °C, then rest (C ≈ 0.10371 kWh/°C)."""
    return _run(
        learner,
        start,
        4000,
        temp=lambda s: 30.0 + min(s, 3600) / 360,
        power=lambda s: 1040.0 if s < 3600 else 0.0,
        **kw,
    )


def _short_cycle(learner: HeaterLearner, start: datetime = T0) -> datetime:
    """Real regression: 1040 W for 400 s, 30 -> 40 °C linear, no flow, then rest."""
    return _run(
        learner,
        start,
        800,
        temp=lambda s: 30.0 + min(s, 400) / 40,
        power=lambda s: 1040.0 if s < 400 else 0.0,
    )


def _learned(n: int = 3) -> HeaterLearner:
    learner = HeaterLearner()
    t = T0
    for _ in range(n):
        t = _continuous_cycle(learner, t)
    return learner


def test_continuous_cycle_is_accepted() -> None:
    learner = HeaterLearner()
    _continuous_cycle(learner)
    assert learner.c_samples == [pytest.approx(0.10371, abs=1e-4)]
    assert learner.model.cap_kwh_per_c == pytest.approx(0.10371, abs=1e-4)
    assert learner.last_cycle["accepted"] is True
    assert learner.cap_source == "learned"


def test_valid_cycles_calibrate() -> None:
    learner = _learned(3)
    assert len(learner.c_samples) == 3
    assert learner.calibration_status == CALIBRATION_OK
    assert learner.cap_confidence == "medium"
    assert learner.model.cap_kwh_per_c == pytest.approx(0.10371, abs=1e-4)
    assert learner.model.max_c == pytest.approx(40.0, abs=0.1)


def test_out_of_range_sample_rejected_before_learning() -> None:
    learner = HeaterLearner()
    before = learner.model.as_dict()
    _short_cycle(learner)
    # Before the fix 0.01127 was stored and the model clamped to 0.020.
    assert learner.c_samples == []
    assert learner.cutoff_samples == []
    after = learner.model.as_dict()
    after.pop("power_w"), before.pop("power_w")  # power is measured directly, may adapt
    assert after == before
    assert learner.model.cap_kwh_per_c == DEFAULT_CAP
    assert learner.cap_source == "default"
    assert learner.calibration_status == CALIBRATION_UNCALIBRATED
    last = learner.last_cycle
    assert last["accepted"] is False
    assert last["reason"] == REJECT_OUT_OF_RANGE
    assert last["cap_kwh_per_c"] == pytest.approx(0.01127, abs=1e-4)
    assert learner.rejected_cycles == {REJECT_OUT_OF_RANGE: 1}
    assert learner.discarded == []  # reserved for migration records


def test_out_of_range_sample_keeps_previous_calibration() -> None:
    learner = _learned(3)
    samples, cutoffs = list(learner.c_samples), list(learner.cutoff_samples)
    cap, max_c = learner.model.cap_kwh_per_c, learner.model.max_c
    _short_cycle(learner, T0 + timedelta(seconds=12_000))
    assert learner.c_samples == samples
    assert learner.cutoff_samples == cutoffs
    assert learner.model.cap_kwh_per_c == cap
    assert learner.model.max_c == max_c
    assert learner.calibration_status == CALIBRATION_OK


def test_rejection_diagnostic_survives_restore() -> None:
    learner = HeaterLearner()
    _short_cycle(learner)
    restored = HeaterLearner.from_dict(learner.as_dict())
    assert restored.last_cycle["reason"] == REJECT_OUT_OF_RANGE
    assert restored.rejected_cycles == {REJECT_OUT_OF_RANGE: 1}
    assert restored.discarded == learner.discarded
    assert restored.model.cap_kwh_per_c == DEFAULT_CAP


def test_partial_power_coverage_is_rejected_and_never_lowers_capacity() -> None:
    learner = _learned(3)
    cap = learner.model.cap_kwh_per_c
    samples = list(learner.c_samples)
    _run(
        learner,
        T0 + timedelta(seconds=12_000),
        4000,
        temp=lambda s: 30.0 + min(s, 3600) / 360,
        power=lambda s: (1040.0 if s < 3600 else 0.0) if s % 300 < 30 else None,
    )
    assert learner.last_cycle["reason"] == REJECT_COVERAGE
    assert learner.c_samples == samples
    assert learner.model.cap_kwh_per_c == cap
    assert learner.calibration_status == CALIBRATION_INSUFFICIENT


def test_partial_power_coverage_from_scratch() -> None:
    learner = HeaterLearner()
    _run(
        learner,
        T0,
        4000,
        temp=lambda s: 30.0 + min(s, 3600) / 360,
        power=lambda s: (1040.0 if s < 3600 else 0.0) if s % 300 < 30 else None,
    )
    assert learner.c_samples == []
    assert learner.model.cap_kwh_per_c == DEFAULT_CAP
    assert learner.last_cycle["coverage"] < 0.98


def test_gap_discards_running_cycle() -> None:
    learner = HeaterLearner()

    def temp(s: int) -> float:
        return 30.0 + min(s, 1800) / 360

    _run(learner, T0, 1800, temp=temp, power=lambda s: 1040.0)
    # 210 s without observations (restart / stalled coordinator), then rest.
    _run(
        learner,
        T0 + timedelta(seconds=2000),
        600,
        temp=lambda s: temp(1800),
        power=lambda s: 0.0,
    )
    assert learner.rejected_cycles == {REJECT_GAP: 1}
    assert learner.last_cycle["reason"] == REJECT_GAP
    assert learner.c_samples == []
    assert learner.model.cap_kwh_per_c == DEFAULT_CAP


@pytest.mark.parametrize(
    ("flow", "reason"),
    [(lambda s: None, REJECT_FLOW_UNKNOWN), (lambda s: 6.0, REJECT_DRAW)],
)
def test_unknown_or_drawing_flow_gives_no_sample(flow, reason) -> None:
    learner = HeaterLearner()
    _continuous_cycle(learner, flow=flow)
    assert learner.last_cycle["reason"] == reason
    assert learner.c_samples == []
    assert learner.cutoff_samples == []
    assert learner.model.cap_kwh_per_c == DEFAULT_CAP


def test_external_switch_off_is_not_a_thermostat_cutoff() -> None:
    learner = HeaterLearner()
    _continuous_cycle(learner, switch=lambda s: s < 3600)
    assert learner.c_samples == [pytest.approx(0.10371, abs=1e-4)]
    assert learner.cutoff_samples == []
    assert learner.model.max_c == HeaterModel().max_c


# ------------------------------------------------------------------ migration

LEGACY = {
    "model": {"power_w": 1035.0, "cap_kwh_per_c": 0.02, "ua_w_per_k": 0.4, "max_c": 48.0},
    "c_samples": [0.01175, 0.00848, 0.01106],
    "k_samples": [0.4, 0.5],
    "cutoff_samples": [48.0, 48.2],
}


def test_legacy_store_is_sanitised() -> None:
    learner = HeaterLearner.from_dict(LEGACY)
    assert learner.model.cap_kwh_per_c == DEFAULT_CAP
    assert learner.model.ua_w_per_k == HeaterModel().ua_w_per_k
    assert learner.c_samples == []
    assert learner.k_samples == []
    assert learner.cutoff_samples == [48.0, 48.2]
    assert learner.cap_source == "default"
    assert learner.cap_confidence == "low"
    assert learner.calibration_status == CALIBRATION_UNCALIBRATED
    reasons = {d["key"]: d["reason"] for d in learner.discarded}
    assert reasons["c_samples"] == "out_of_physical_range"
    assert "k_samples" in reasons


def test_legacy_store_falls_back_to_configured() -> None:
    configured = HeaterModel(cap_kwh_per_c=0.09, ua_w_per_k=3.0)
    learner = HeaterLearner.from_dict(LEGACY, defaults=configured)
    assert learner.model.cap_kwh_per_c == 0.09
    assert learner.model.ua_w_per_k == 3.0
    assert learner.cap_source == "configured"


def test_migration_is_idempotent() -> None:
    once = HeaterLearner.from_dict(LEGACY)
    twice = HeaterLearner.from_dict(once.as_dict())
    thrice = HeaterLearner.from_dict(twice.as_dict())
    assert twice.as_dict() == once.as_dict()
    assert thrice.as_dict() == once.as_dict()
    assert len(thrice.discarded) == len(once.discarded)


def test_valid_calibration_from_other_heater_is_kept() -> None:
    raw = {
        "model": {"cap_kwh_per_c": 0.2, "ua_w_per_k": 4.0},
        "c_samples": [0.19, 0.2, 0.21],
        "k_samples": [4.0],
        "calibration": {"cap_source": "learned"},
    }
    learner = HeaterLearner.from_dict(raw)
    assert learner.model.cap_kwh_per_c == pytest.approx(0.2)
    assert learner.model.ua_w_per_k == 4.0
    assert learner.k_samples == [4.0]
    assert learner.discarded == []
    assert learner.cap_source == "learned"
    assert HeaterLearner.from_dict(learner.as_dict()).as_dict() == learner.as_dict()


def test_mixed_samples_keep_only_valid_ones() -> None:
    raw = {"model": {"cap_kwh_per_c": 0.05}, "c_samples": [0.1, 0.008, 0.11]}
    learner = HeaterLearner.from_dict(raw)
    assert learner.c_samples == [0.1, 0.11]
    assert learner.model.cap_kwh_per_c == pytest.approx(0.105)
    assert learner.discarded[0]["values"] == [0.008]
    assert HeaterLearner.from_dict(learner.as_dict()).as_dict() == learner.as_dict()
