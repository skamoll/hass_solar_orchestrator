"""Restore of the history-derived ACS capacity prior."""

from __future__ import annotations

from custom_components.hass_solar_orchestrator.heater_planner import HeaterLearner


def _raw(samples: list[float]) -> dict:
    return {
        "model": {"cap_kwh_per_c": 0.2},
        "c_samples": samples,
        "calibration": {"cap_source": "history"},
    }


def test_history_source_persists_with_low_confidence() -> None:
    learner = HeaterLearner.from_dict(_raw([]))
    assert learner.cap_source == "history"
    assert learner.cap_confidence == "low"
    assert learner.model.cap_kwh_per_c == 0.2
    again = HeaterLearner.from_dict(learner.as_dict())
    assert again.cap_source == "history"


def test_history_source_does_not_displace_valid_calibration() -> None:
    learner = HeaterLearner.from_dict(_raw([0.1, 0.11, 0.12]))
    assert learner.cap_source == "learned"
    assert learner.model.cap_kwh_per_c == 0.11
    assert learner.cap_confidence == "medium"
