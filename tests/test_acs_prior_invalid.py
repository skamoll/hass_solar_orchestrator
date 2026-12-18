"""Métricas imposibles en el prior ACS: mae_c negativo o n_h1 > n_valid."""

from __future__ import annotations

from datetime import date, datetime, time

import pytest

from custom_components.hass_solar_orchestrator.acs_prior import (
    MADRID,
    _problem,
    validate_prior,
)

ENTRY = "e1"
NOW = datetime.combine(date(2026, 12, 1), time(12), MADRID)


def _raw(**over: object) -> dict:
    raw = {"version": 1, "entry_id": ENTRY, "source": "history", "status": "ok",
           "reason": None, "cap_kwh_per_c": 0.11, "ua_w_per_k": 2.8, "mae_c": 0.3,
           "n_h1": 100, "n_valid": 8000, "days": 30, "through": "2026-11-30",
           "fit": {"cap_kwh_per_c": "fit", "ua_w_per_k": "fit"},
           "samples": {"cap_kwh_per_c": 30, "ua_w_per_k": 30}}
    return {**raw, **over}


@pytest.mark.parametrize("over", [{"mae_c": -0.1}, {"n_h1": 8001}])
def test_impossible_metrics_rejected(over: dict) -> None:
    assert _problem(_raw(**over)) == "validation"
    assert validate_prior(_raw(**over), ENTRY, NOW) is None


@pytest.mark.parametrize("over", [{"mae_c": 0.0}, {"n_h1": 8000}])
def test_boundary_metrics_accepted(over: dict) -> None:
    assert _problem(_raw(**over)) is None
    assert validate_prior(_raw(**over), ENTRY, NOW) is not None
