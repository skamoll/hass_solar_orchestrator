"""Meter bounds in the ACS replay: never inverted intervals, signed prices."""

from __future__ import annotations

import pytest

from custom_components.hass_solar_orchestrator.acs_replay import _battery, _energy, _grid_bounds


def row(pv=0.0, dis=0.0, grid=0.0, price=0.1):
    return {"pv_kwh": pv, "discharge_kwh": dis, "grid_kwh": grid, "price": price}


def test_desynced_meters_are_unidentified_not_inverted():
    rows = [row(grid=0.5), row(grid=1.0)]
    assert _grid_bounds(rows[0], 1.0, real=True) is None
    assert _battery(rows[0], 1.0) is None
    out = _energy(rows, [1.0, 1.0], real=True)
    assert out["grid_kwh"] is None and out["cost_eur"] is None
    assert out["battery_kwh"] is None
    assert out["unidentified"]["grid"] == 1 and out["unidentified"]["battery"] == 1


def test_inversion_within_tolerance_collapses():
    lo, hi = _grid_bounds(row(pv=0.3, grid=0.7 - 1e-12), 1.0, real=True)
    assert lo <= hi and hi - lo < 1e-9


def test_battery_zero_discharge_but_unbalanced():
    assert _battery(row(pv=0.2, grid=0.5), 1.0) is None
    assert _battery(row(pv=0.2, grid=0.8), 1.0) == 0.0
    assert _battery({"discharge_kwh": 0.0}, 1.0) == 0.0


def test_battery_all_from_battery_needs_enough_discharge():
    assert _battery(row(dis=0.4), 1.0) is None
    assert _battery(row(dis=1.2), 1.0) == pytest.approx(1.0)


def test_negative_price_orders_cost():
    out = _energy([row(pv=0.5, grid=1.0, price=-0.2)], [1.0], real=True)
    assert out["grid_kwh"] == [0.5, 1.0]
    assert out["cost_eur"] == [-0.2, -0.1]


def test_simulation_ignores_real_battery():
    r = row(dis=5.0, grid=0.0)
    assert _grid_bounds(r, 1.0, real=False) == (1.0, 1.0)
    out = _energy([r], [1.0], real=False)
    assert out["battery_kwh"] is None and out["grid_kwh"] == [1.0, 1.0]


def test_mixed_rows_keep_ordered_intervals():
    rows = [row(pv=0.2, dis=0.3, grid=0.6, price=-0.1), row(grid=0.4, price=0.3)]
    out = _energy(rows, [0.8, 0.2], real=True)
    assert out["grid_kwh"][0] <= out["grid_kwh"][1]
    assert out["cost_eur"][0] <= out["cost_eur"][1]
