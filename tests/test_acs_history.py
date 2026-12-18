"""5-minute hot-water history reconstruction from HA series."""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.hass_solar_orchestrator.acs_history import reconstruct

MAD = ZoneInfo("Europe/Madrid")


def at(hh, mm=0, ss=0, d=18):
    return datetime(2026, 12, d, hh, mm, ss, tzinfo=MAD)


def one(series, hh=10, mm=0):
    rows = reconstruct(series, at(hh, mm), at(hh, mm) + timedelta(minutes=5))
    assert len(rows) == 1
    return rows[0]


@pytest.mark.parametrize(("day", "count"), [(29, 276), (25, 300)])
def test_dst_days_use_utc_grid(day, count):
    month = 3 if day == 29 else 10
    start = datetime(2026, month, day, tzinfo=MAD)
    rows = reconstruct({}, start, datetime(2026, month, day + 1, tzinfo=MAD))
    assert len(rows) == count
    gaps = {b["t"].timestamp() - a["t"].timestamp() for a, b in pairwise_rows(rows)}
    assert gaps == {300.0}
    assert all(r["t"].tzinfo == MAD for r in rows)


def pairwise_rows(rows):
    return zip(rows, rows[1:], strict=False)


def test_start_is_floored_and_empty_series_are_none():
    rows = reconstruct({}, at(10, 2, 30), at(10, 10))
    assert [r["t"] for r in rows] == [at(10), at(10, 5)]
    row = rows[0]
    for key in ("temp", "end_temp", "liters", "kwh", "pv_kwh", "grid_kwh", "price"):
        assert row[key] is None
    assert row["coverage"]["heater_w"] == 0.0
    assert row["src"] == {"liters": None, "kwh": None}


def test_naive_and_unknown_sources_raise():
    with pytest.raises(ValueError):
        reconstruct({}, datetime(2026, 12, 18), at(11))
    with pytest.raises(ValueError):
        reconstruct({"temp": [(datetime(2026, 12, 18, 9), 40.0)]}, at(10), at(11))
    with pytest.raises(ValueError):
        reconstruct({"flow": []}, at(10), at(11))


def test_power_is_integrated_as_step():
    row = one({"heater_w": [(at(9, 58), 1200.0)]})
    assert row["kwh"] == pytest.approx(0.1)
    assert row["src"]["kwh"] == "heater_w"
    assert row["coverage"]["heater_w"] == 1.0


def test_expired_power_is_partial_and_none():
    row = one({"heater_w": [(at(4, 2), 1000.0)]})
    assert row["kwh"] is None
    assert row["coverage"]["heater_w"] == pytest.approx(0.4)


def test_none_sample_cuts_coverage():
    row = one({"heater_w": [(at(9), 1000.0), (at(10, 2), None)]})
    assert row["kwh"] is None
    assert row["coverage"]["heater_w"] == pytest.approx(0.4)


def test_signed_grid_and_battery():
    row = one(
        {
            "grid_w": [(at(9, 45), -500.0), (at(10, 2, 30), 600.0)],
            "battery_w": [(at(9, 45), 1200.0)],
            "pv_w": [(at(9, 45), 2400.0)],
        }
    )
    assert row["grid_kwh"] == pytest.approx(0.025)
    assert row["discharge_kwh"] == pytest.approx(0.1)
    assert row["pv_kwh"] == pytest.approx(0.2)
    assert one({"battery_w": [(at(9, 45), -1000.0)]})["discharge_kwh"] == 0.0


def test_inverter_series_expire_sooner_than_heater():
    row = one({"grid_w": [(at(9), 800.0)], "heater_w": [(at(9), 1000.0)]})
    assert row["grid_kwh"] is None
    assert row["coverage"]["grid_w"] == 0.0
    assert row["kwh"] is not None


def test_counter_delta_uses_boundaries():
    water = [(at(9), 100.0), (at(10, 1), 103.0), (at(10, 5), 104.0), (at(10, 7), 106.0)]
    rows = reconstruct({"water_total": water}, at(10), at(10, 10))
    # A report at the boundary closes the interval that ends there.
    assert rows[0]["liters"] == pytest.approx(4.0)
    assert rows[0]["src"]["liters"] == "water_total"
    assert rows[1]["liters"] == pytest.approx(2.0)


def test_flat_counter_across_long_gap_is_zero():
    flat = {"water_total": [(at(0), 100.0), (at(20), 100.0)]}
    assert one(flat, 14)["liters"] == 0.0
    moved = {"water_total": [(at(0), 100.0), (at(20), 105.0)]}
    assert one(moved, 14)["liters"] is None


def test_counter_reset_voids_interval():
    series = {"energy_total": [(at(9), 5.0), (at(10, 2), 0.01)]}
    rows = reconstruct(series, at(10), at(10, 10))
    assert rows[0]["kwh"] is None
    assert "energy_total_reset" in rows[0]["flags"]
    assert rows[1]["kwh"] == 0.0


def test_implausible_jump_is_rejected():
    row = one({"water_total": [(at(9), 100.0), (at(10, 2), 400.0)]})
    assert row["liters"] is None
    assert "water_total_jump" in row["flags"]


def test_counter_preferred_and_discrepancy_flagged():
    energy = [(at(9), 1.0), (at(10, 4), 1.1)]
    row = one({"energy_total": energy, "heater_w": [(at(9), 1200.0)]})
    assert row["kwh"] == pytest.approx(0.1)
    assert row["src"]["kwh"] == "energy_total"
    assert row["flags"] == []
    row = one({"energy_total": energy, "heater_w": [(at(9), 3000.0)]})
    assert row["kwh"] == pytest.approx(0.1)
    assert "kwh_discrepancy" in row["flags"]


def test_p10_is_fallback_when_plug_missing():
    row = one({"heater_w": [(at(10, 1), 1000.0)], "p10_w": [(at(9), 1050.0)]})
    assert row["src"]["kwh"] == "p10_w"
    assert row["kwh"] == pytest.approx(1050.0 * 300 / 3.6e6)


def test_temperatures_and_price_are_step_values_with_expiry():
    temps = [(at(10, 5), 42.0), (at(9, 59), 40.0), (at(10, 3), 41.0), (at(10, 3), 41.5)]
    row = one({"temp": temps, "price": [(at(9), 0.12)]})
    assert row["temp"] == 40.0
    assert row["end_temp"] == 42.0
    assert row["price"] == 0.12
    stale = one({"temp": [(at(8, 30), 40.0)], "price": [(at(7, 59), 0.12)]})
    assert stale["temp"] is None
    assert stale["price"] is None


def test_equal_neighbours_prove_a_held_price():
    held = one({"price": [(at(0), 0.08), (at(16), 0.08)]})
    assert held["price"] == 0.08
    changed = one({"price": [(at(0), 0.08), (at(16), 0.2)]})
    assert changed["price"] is None


def test_non_finite_and_out_of_range_are_gaps():
    row = one({"temp": [(at(9, 59), math.nan)], "heater_w": [(at(9), math.inf)]})
    assert row["temp"] is None
    assert row["kwh"] is None
    assert one({"temp": [(at(9, 59), 150.0)]})["temp"] is None
