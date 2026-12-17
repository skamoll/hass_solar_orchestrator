"""ACS observational confidence is capped while the heater is not calibrated."""

from __future__ import annotations

import copy

import pytest

from custom_components.hass_solar_orchestrator import coordinator as integration
from custom_components.hass_solar_orchestrator.heater_planner import (
    CALIBRATION_INSUFFICIENT,
    CALIBRATION_LEARNING,
    CALIBRATION_OK,
    CALIBRATION_UNCALIBRATED,
)

REASON = integration.ACS_CONF_REASON_UNCALIBRATED


def _payload(conf: str = "high", reasons: list[str] | None = None) -> dict:
    return {
        "mode": "shadow",
        "reserve": {"status": "ok", "confidence": conf, "confidence_reasons": reasons or []},
    }


@pytest.mark.parametrize(
    "status", [CALIBRATION_UNCALIBRATED, CALIBRATION_LEARNING, CALIBRATION_INSUFFICIENT]
)
def test_capped_to_low_with_reason(status: str) -> None:
    src = _payload("high", ["x"])
    before = copy.deepcopy(src)
    out = integration.cap_acs_confidence(src, status)
    assert out["reserve"]["confidence"] == "low"
    assert out["reserve"]["confidence_reasons"] == ["x", REASON]
    assert out["reserve"]["heater_calibration_status"] == status
    assert src == before  # cached report untouched


def test_calibrated_left_alone() -> None:
    src = _payload("high")
    out = integration.cap_acs_confidence(src, CALIBRATION_OK)
    assert out == src
    assert out["reserve"]["confidence"] == "high"


def test_reason_not_duplicated_and_non_ok_reserve_untouched() -> None:
    out = integration.cap_acs_confidence(_payload("low", [REASON]), CALIBRATION_UNCALIBRATED)
    assert out["reserve"]["confidence_reasons"] == [REASON]
    unavailable = {"mode": "shadow", "reserve": {"status": "unavailable"}}
    assert integration.cap_acs_confidence(unavailable, CALIBRATION_UNCALIBRATED) == unavailable
