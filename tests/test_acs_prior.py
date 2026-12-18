"""Tests del prior térmico ACS desde historial (datos sintéticos deterministas)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.hass_solar_orchestrator.acs_prior import (
    _complete_run,
    _slots,
    apply_prior,
    build_prior,
    clear_prior,
    load_prior,
    prior_path,
    restore_learner,
    validate_prior,
)
from custom_components.hass_solar_orchestrator.acs_thermal import (
    AMBIENT_C,
    INLET_C,
    _clean,
    predict_temp,
)
from custom_components.hass_solar_orchestrator.heater_planner import (
    CALIBRATION_UNCALIBRATED,
    HeaterLearner,
    HeaterModel,
)

MADRID = ZoneInfo("Europe/Madrid")
ENTRY = "abc123"
HEAT_KWH = 1.07 * 5 / 60
DRAWS = {(7, 0): 10.0, (7, 5): 10.0, (21, 0): 10.0}


def _true(cap: float = 0.11, ua: float = 2.8) -> dict:
    p = {"cap_kwh_per_c": cap, "ua_w_per_k": ua, "veff_l": 80.0, "dead_l": 0.0,
         "max_c": 60.0, "ambient_c": AMBIENT_C, "inlet_c": INLET_C}
    return {"kind": "single", "params": p}


def _rows(first: date, days: int, cap: float = 0.11, ua: float = 2.8) -> list[dict]:
    model, temp, rows = _true(cap, ua), 45.0, []
    t = datetime.combine(first, time(), MADRID).astimezone(UTC)
    end = datetime.combine(first + timedelta(days=days), time(), MADRID).astimezone(UTC)
    while t < end:
        local = t.astimezone(MADRID)
        liters = DRAWS.get((local.hour, local.minute), 0.0)
        kwh = HEAT_KWH if 12 <= local.hour < 14 and temp < 55.0 else 0.0
        nxt = predict_temp(model, temp, liters, kwh)
        rows.append({"t": local, "temp": temp, "end_temp": nxt, "liters": liters, "kwh": kwh})
        temp, t = nxt, t + timedelta(minutes=5)
    return rows


@pytest.fixture(scope="module")
def october() -> list[dict]:
    return _rows(date(2026, 10, 1), 31)


@pytest.fixture(scope="module")
def built(october: list[dict]) -> dict:
    return build_prior(october, ENTRY)


def _ok_raw(**over: object) -> dict:
    raw = {"version": 1, "entry_id": ENTRY, "source": "history", "status": "ok",
           "reason": None, "cap_kwh_per_c": 0.11, "ua_w_per_k": 2.8, "mae_c": 0.3,
           "n_h1": 100, "n_valid": 8000, "days": 30, "through": "2026-11-30",
           "fit": {"cap_kwh_per_c": "fit", "ua_w_per_k": "fit"},
           "samples": {"cap_kwh_per_c": 30, "ua_w_per_k": 30}}
    return {**raw, **over}


def _at(day: date, hour: int = 12) -> datetime:
    return datetime.combine(day, time(hour), MADRID)


# --- build_prior ----------------------------------------------------------------------------


def test_dst_days_have_real_slot_counts() -> None:
    assert _slots(date(2026, 3, 29)) == 276
    assert _slots(date(2026, 10, 25)) == 300
    assert _slots(date(2026, 10, 24)) == 288


def test_build_prior_fits_last_30_days_including_dst(built: dict, october: list) -> None:
    assert built["status"] == "ok" and built["reason"] is None
    assert built["source"] == "history" and built["entry_id"] == ENTRY
    assert built["days"] == 30 and built["through"] == "2026-10-31"
    assert built["cap_kwh_per_c"] == pytest.approx(0.11, rel=0.03)
    assert built["ua_w_per_k"] == pytest.approx(2.8, rel=0.05)
    assert built["mae_c"] <= 2.0
    assert not {"veff_l", "dead_l", "max_c", "kind"} & set(built)
    again = build_prior(list(reversed(october)), ENTRY)
    assert json.dumps(again, sort_keys=True, allow_nan=False) == json.dumps(built, sort_keys=True)


def test_spring_dst_day_counts_as_complete() -> None:
    prior = build_prior(_rows(date(2026, 3, 23), 10), ENTRY)
    assert prior["status"] == "ok" and prior["days"] == 10 and prior["through"] == "2026-04-01"


def test_autumn_dst_day_needs_300_slot_coverage(october: list[dict]) -> None:
    def hole(t: datetime) -> bool:  # 20 filas: 280/300 < 95 % (con 288 pasaría)
        early = t.hour == 4 or (t.hour == 5 and t.minute < 40)
        return t.date() == date(2026, 10, 25) and early

    prior = build_prior([r for r in october if not hole(r["t"])], ENTRY)
    assert prior["reason"] == "insufficient_days" and prior["days"] == 6


def test_unaligned_timestamps_still_count() -> None:
    rows = [{**r, "t": r["t"] + timedelta(seconds=7)} for r in _rows(date(2026, 10, 1), 2)]
    assert _complete_run(_clean(rows)) == [date(2026, 10, 1), date(2026, 10, 2)]
    assert build_prior(iter(_rows(date(2026, 10, 1), 8)), ENTRY)["status"] == "ok"


def test_partial_last_day_is_excluded() -> None:
    rows = _rows(date(2026, 10, 1), 13)
    rows = [r for r in rows if not (r["t"].date() == date(2026, 10, 13) and r["t"].hour >= 12)]
    assert build_prior(rows, ENTRY)["through"] == "2026-10-12"


def test_gap_breaks_continuity() -> None:
    rows = [r for r in _rows(date(2026, 10, 1), 14)
            if not (r["t"].date() == date(2026, 10, 5) and 3 <= r["t"].hour < 6)]
    prior = build_prior(rows, ENTRY)
    assert prior["days"] == 9 and prior["through"] == "2026-10-14"


def test_too_few_days_rejected() -> None:
    prior = build_prior(_rows(date(2026, 10, 1), 5), ENTRY)
    assert prior["status"] == "rejected" and prior["reason"] == "insufficient_days"
    assert build_prior(None, ENTRY)["status"] == "rejected"


def test_far_from_reference_rejected() -> None:
    prior = build_prior(_rows(date(2026, 10, 1), 10, cap=0.13), ENTRY)
    assert prior["status"] == "rejected" and prior["reason"] == "far_from_reference"


# --- validate_prior -------------------------------------------------------------------------


def test_validate_built_prior_normalizes(built: dict) -> None:
    out = validate_prior(built, ENTRY, _at(date(2026, 11, 1)))
    assert set(out) == {"cap_kwh_per_c", "ua_w_per_k", "days", "mae_c", "through", "source"}
    assert out["through"] == "2026-10-31" and out["source"] == "history"


@pytest.mark.parametrize(("days", "ok"), [(1, True), (35, True), (36, False), (0, False)])
def test_expiration(days: int, ok: bool) -> None:
    now = _at(date(2026, 11, 30) + timedelta(days=days))
    assert (validate_prior(_ok_raw(), ENTRY, now) is not None) is ok


@pytest.mark.parametrize(
    "over",
    [{"entry_id": "other"}, {"status": "rejected"}, {"source": "learned"}, {"version": 2},
     {"mae_c": 2.5}, {"mae_c": float("nan")}, {"n_h1": 3}, {"n_valid": 100}, {"days": 3},
     {"days": True}, {"through": "ayer"}, {"cap_kwh_per_c": 0.104 * 1.16},
     {"ua_w_per_k": 2.56 * 0.74}, {"fit": {"cap_kwh_per_c": "default", "ua_w_per_k": "fit"}},
     {"samples": {"cap_kwh_per_c": 2, "ua_w_per_k": 30}}],
)
def test_validate_rejects(over: dict) -> None:
    assert validate_prior(_ok_raw(**over), ENTRY, _at(date(2026, 12, 1))) is None


def test_validate_edges_and_bad_inputs() -> None:
    now = _at(date(2026, 12, 1))
    edge = _ok_raw(cap_kwh_per_c=0.104 * 1.15, ua_w_per_k=2.56 * 0.75, mae_c=2.0)
    assert validate_prior(edge, ENTRY, now) is not None
    assert validate_prior(_ok_raw(), ENTRY, now.replace(tzinfo=None)) is None
    assert validate_prior(None, ENTRY, now) is None
    assert validate_prior([], ENTRY, now) is None


# --- learner --------------------------------------------------------------------------------


PRIOR = {"cap_kwh_per_c": 0.11, "ua_w_per_k": 2.8, "days": 30, "mae_c": 0.3,
         "through": "2026-11-30", "source": "history"}


def test_apply_on_default_learner_keeps_low_confidence() -> None:
    learner, ref = HeaterLearner(), HeaterModel()
    assert apply_prior(learner, PRIOR) is True
    m = learner.model
    assert (m.cap_kwh_per_c, m.ua_w_per_k) == (0.11, 2.8)
    assert (m.max_c, m.power_w, m.veff_l, m.ambient_c) == (
        ref.max_c, ref.power_w, ref.veff_l, ref.ambient_c)
    assert learner.cap_source == "history" and learner.cap_confidence == "low"
    assert learner.calibration_status == CALIBRATION_UNCALIBRATED
    assert learner.c_samples == learner.k_samples == []
    assert apply_prior(learner, PRIOR) is True  # idempotente


@pytest.mark.parametrize("source", ["configured", "learned", "stored"])
def test_apply_never_overrides_configured_or_learned(source: str) -> None:
    learner = HeaterLearner(cap_source=source)
    assert apply_prior(learner, PRIOR) is False
    assert learner.model == HeaterModel() and learner.cap_source == source


def test_apply_rejects_with_samples_or_bad_prior() -> None:
    learner = HeaterLearner(c_samples=[0.1])
    assert apply_prior(learner, PRIOR) is False and learner.cap_source == "default"
    assert apply_prior(HeaterLearner(), None) is False
    assert apply_prior(HeaterLearner(), {**PRIOR, "cap_kwh_per_c": 0.2}) is False


def test_apply_keeps_learned_losses() -> None:
    learner = HeaterLearner(k_samples=[3.0])
    learner.model.ua_w_per_k = 3.0
    assert apply_prior(learner, PRIOR) is True
    assert learner.model.cap_kwh_per_c == 0.11 and learner.model.ua_w_per_k == 3.0


def test_clear_prior_only_without_samples() -> None:
    learner = HeaterLearner()
    apply_prior(learner, PRIOR)
    clear_prior(learner)
    assert learner.model == HeaterModel() and learner.cap_source == "default"
    sampled = HeaterLearner(cap_source="history", c_samples=[0.11])
    sampled.model.cap_kwh_per_c = 0.11
    clear_prior(sampled)
    assert sampled.cap_source == "history" and sampled.model.cap_kwh_per_c == 0.11
    learned = HeaterLearner(cap_source="learned")
    clear_prior(learned)
    assert learned.cap_source == "learned"


def test_serialization_round_trip() -> None:
    learner = HeaterLearner()
    apply_prior(learner, PRIOR)
    raw = json.loads(json.dumps(learner.as_dict(), allow_nan=False))
    assert raw["calibration"]["cap_source"] == "history"
    plain = HeaterLearner.from_dict(raw)
    assert plain.cap_source == "history" and plain.model.cap_kwh_per_c == 0.11
    again = restore_learner(raw, PRIOR)
    assert again.cap_source == "history" and again.model.cap_kwh_per_c == 0.11
    expired = restore_learner(raw, None)
    assert expired.cap_source == "default" and expired.model == HeaterModel()
    conf = HeaterModel(cap_kwh_per_c=0.1, ua_w_per_k=2.0)
    configured = restore_learner(raw, PRIOR, conf)
    assert configured.cap_source == "configured"
    assert configured.model.cap_kwh_per_c == 0.1 and configured.model.ua_w_per_k == 2.0


# --- archivo local --------------------------------------------------------------------------


def test_load_prior_file(tmp_path, built: dict) -> None:
    now = _at(date(2026, 11, 2))
    assert load_prior(tmp_path, ENTRY, now) is None
    path = prior_path(tmp_path, ENTRY)
    assert path.name == f"acs_prior_{ENTRY}.json"
    path.write_text("{roto", encoding="utf-8")
    assert load_prior(tmp_path, ENTRY, now) is None
    path.write_text(json.dumps(built), encoding="utf-8")
    assert load_prior(tmp_path, ENTRY, now)["through"] == "2026-10-31"
    assert load_prior(tmp_path, "../x", now) is None  # nunca escapa de config
    with pytest.raises(ValueError):
        prior_path(tmp_path, "../x")
