"""Regression tests for configuring EV pause switch via OptionsFlow."""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

if importlib.util.find_spec("homeassistant") is None:
    pytest.skip("homeassistant package not installed", allow_module_level=True)

import voluptuous as vol
from homeassistant.components.automation import DATA_COMPONENT
from homeassistant.data_entry_flow import FlowResultType

from custom_components.hass_solar_orchestrator import coordinator as integration
from custom_components.hass_solar_orchestrator.config_flow import SolarOrchestratorOptionsFlow
from custom_components.hass_solar_orchestrator.const import (
    CONF_EV_PAUSE_SWITCH_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_HEATER_SWITCH_ENTITY,
    CONF_SOLAR_POWER_ENTITY,
    OperatingMode,
)
from custom_components.hass_solar_orchestrator.models import LoadAction

NOW = datetime(2026, 6, 13, 10, tzinfo=UTC)
COMPONENT_DIR = (
    Path(__file__).resolve().parent.parent / "custom_components" / "hass_solar_orchestrator"
)


def _find_schema_key(schema: vol.Schema, target: str) -> Any:
    for key in schema.schema:
        if key == target:
            return key
    raise AssertionError(f"{target} not found in options schema")


async def _open_options_form(
    monkeypatch: pytest.MonkeyPatch,
    entry: SimpleNamespace,
) -> dict[str, Any]:
    monkeypatch.setattr(
        SolarOrchestratorOptionsFlow,
        "config_entry",
        property(lambda _self: entry),
    )
    flow = SolarOrchestratorOptionsFlow()
    result = await flow.async_step_init()
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "init"
    return result


async def _submit_options(
    monkeypatch: pytest.MonkeyPatch,
    entry: SimpleNamespace,
    user_input: dict[str, Any],
) -> dict[str, Any]:
    monkeypatch.setattr(
        SolarOrchestratorOptionsFlow,
        "config_entry",
        property(lambda _self: entry),
    )
    flow = SolarOrchestratorOptionsFlow()
    form = await flow.async_step_init()
    validated = form["data_schema"](user_input)
    result = await flow.async_step_init(validated)
    assert result["type"] == FlowResultType.CREATE_ENTRY
    return result["data"]


@pytest.fixture
def make_coordinator(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(integration.dt_util, "utcnow", lambda: NOW)
    monkeypatch.setattr(integration, "Store", MagicMock())
    monkeypatch.setattr(
        integration.DataUpdateCoordinator,
        "__init__",
        lambda self, hass, *args, **kwargs: setattr(self, "hass", hass),
    )

    def make(data: dict[str, Any] | None = None, options: dict[str, Any] | None = None):
        hass = MagicMock()
        states: dict[str, Any] = {}
        hass.states.get.side_effect = states.get
        hass.states.async_all.return_value = []
        hass.services.async_call = AsyncMock()
        entry = SimpleNamespace(
            entry_id="test",
            data={
                CONF_GRID_POWER_ENTITY: "sensor.grid",
                CONF_SOLAR_POWER_ENTITY: "sensor.solar",
                CONF_HEATER_SWITCH_ENTITY: "switch.water",
                **(data or {}),
            },
            options=dict(options or {}),
        )
        coord = integration.SolarOrchestratorCoordinator(hass, entry)
        coord._store = AsyncMock()
        coord.async_request_refresh = AsyncMock()
        coord.config.boot_grace_seconds = 0
        coord.config.mode = OperatingMode.AUTO_SOLAR
        coord.config.load_modes["ev"] = "active"
        coord.config.load_modes["heater"] = "active"

        def report(entity: str, value: str, unit: str = "W", age: int = 0) -> None:
            states[entity] = SimpleNamespace(
                state=value,
                attributes={"unit_of_measurement": unit, "friendly_name": entity},
                last_reported=NOW - timedelta(seconds=age),
            )

        report("sensor.grid", "-2000")
        report("sensor.solar", "2.5", "kW")
        report("switch.water", "off")
        return coord, report

    return make


async def test_existing_entry_can_add_and_remove_ev_pause_switch_via_options(
    monkeypatch: pytest.MonkeyPatch,
    make_coordinator,
) -> None:
    """Existing entries without ev_pause_switch_entity in data can add and remove it via options."""
    entry = SimpleNamespace(
        entry_id="existing",
        data={
            CONF_GRID_POWER_ENTITY: "sensor.grid",
            CONF_SOLAR_POWER_ENTITY: "sensor.solar",
            CONF_HEATER_SWITCH_ENTITY: "switch.water",
        },
        options={},
    )

    form = await _open_options_form(monkeypatch, entry)
    marker = _find_schema_key(form["data_schema"], CONF_EV_PAUSE_SWITCH_ENTITY)
    assert isinstance(marker, vol.Optional)
    assert marker.default is vol.UNDEFINED
    assert (marker.description or {}).get("suggested_value") is None
    with pytest.raises(vol.Invalid):
        form["data_schema"]({CONF_EV_PAUSE_SWITCH_ENTITY: "light.not_a_switch"})

    entry.options = await _submit_options(
        monkeypatch,
        entry,
        {CONF_EV_PAUSE_SWITCH_ENTITY: "switch.trydan_pausar_sesion"},
    )
    assert entry.options[CONF_EV_PAUSE_SWITCH_ENTITY] == "switch.trydan_pausar_sesion"

    reopened = await _open_options_form(monkeypatch, entry)
    reopened_marker = _find_schema_key(reopened["data_schema"], CONF_EV_PAUSE_SWITCH_ENTITY)
    assert (reopened_marker.description or {}).get("suggested_value") == (
        "switch.trydan_pausar_sesion"
    )

    coord, report = make_coordinator(data=entry.data, options=entry.options)
    report("switch.trydan_pausar_sesion", "on")
    snap = coord._build_snapshot()
    assert snap.ev_pause_switch_configured is True
    assert snap.ev_pause_switch_available is True
    assert snap.ev_paused is True

    report("switch.trydan_pausar_sesion", "off")
    await coord._async_execute_actions((LoadAction("ev_pause", "turn_on", reason="test"),))
    coord.hass.services.async_call.assert_awaited_once_with(
        "switch",
        "turn_on",
        {"entity_id": "switch.trydan_pausar_sesion"},
        blocking=True,
    )

    report("automation.pause_conflict", "on")
    coord.hass.data = {
        DATA_COMPONENT: SimpleNamespace(
            entities=[
                SimpleNamespace(
                    entity_id="automation.pause_conflict",
                    referenced_entities=set(),
                    raw_config={
                        "actions": [
                            {
                                "action": "switch.turn_on",
                                "target": {"entity_id": "switch.trydan_pausar_sesion"},
                            }
                        ]
                    },
                )
            ]
        )
    }
    conflicts = {c["entity_id"] for c in coord.detect_conflicts("ev")}
    assert conflicts == {"automation.pause_conflict"}

    # Clearing the optional selector removes it from options.
    entry.options = await _submit_options(monkeypatch, entry, {})
    assert CONF_EV_PAUSE_SWITCH_ENTITY not in entry.options
    cleared_form = await _open_options_form(monkeypatch, entry)
    cleared_marker = _find_schema_key(cleared_form["data_schema"], CONF_EV_PAUSE_SWITCH_ENTITY)
    assert (cleared_marker.description or {}).get("suggested_value") is None

    coord_cleared, _ = make_coordinator(data=entry.data, options=entry.options)
    snap_cleared = coord_cleared._build_snapshot()
    assert snap_cleared.ev_pause_switch_configured is False
    assert snap_cleared.ev_paused is False


async def test_options_ev_pause_switch_overrides_and_can_clear_data_entry(
    monkeypatch: pytest.MonkeyPatch,
    make_coordinator,
) -> None:
    """entry.options prevails over entry.data in flow, snapshot, actions, and conflict check."""
    entry = SimpleNamespace(
        entry_id="with_data",
        data={
            CONF_GRID_POWER_ENTITY: "sensor.grid",
            CONF_SOLAR_POWER_ENTITY: "sensor.solar",
            CONF_HEATER_SWITCH_ENTITY: "switch.water",
            CONF_EV_PAUSE_SWITCH_ENTITY: "switch.legacy_pause",
        },
        options={},
    )

    # Initial suggestion falls back to entry.data.
    initial_form = await _open_options_form(monkeypatch, entry)
    initial_marker = _find_schema_key(initial_form["data_schema"], CONF_EV_PAUSE_SWITCH_ENTITY)
    assert (initial_marker.description or {}).get("suggested_value") == "switch.legacy_pause"

    # Override via options.
    entry.options = await _submit_options(
        monkeypatch,
        entry,
        {CONF_EV_PAUSE_SWITCH_ENTITY: "switch.options_pause"},
    )
    override_form = await _open_options_form(monkeypatch, entry)
    override_marker = _find_schema_key(override_form["data_schema"], CONF_EV_PAUSE_SWITCH_ENTITY)
    assert (override_marker.description or {}).get("suggested_value") == "switch.options_pause"

    coord, report = make_coordinator(
        data=entry.data,
        options={**entry.options, CONF_HEATER_SWITCH_ENTITY: "switch.ignored_heater_option"},
    )
    report("switch.legacy_pause", "on")
    report("switch.options_pause", "off")
    report("switch.ignored_heater_option", "on")

    snap = coord._build_snapshot()
    assert snap.ev_pause_switch_configured is True
    assert snap.ev_paused is False
    # Other entities must not be read from entry.options.
    assert snap.heater_on is False

    await coord._async_execute_actions((LoadAction("ev_pause", "turn_on", reason="override"),))
    coord.hass.services.async_call.assert_awaited_once_with(
        "switch",
        "turn_on",
        {"entity_id": "switch.options_pause"},
        blocking=True,
    )

    report("automation.legacy_pause", "on")
    report("automation.options_pause", "on")
    coord.hass.data = {
        DATA_COMPONENT: SimpleNamespace(
            entities=[
                SimpleNamespace(
                    entity_id="automation.legacy_pause",
                    referenced_entities=set(),
                    raw_config={
                        "actions": [
                            {
                                "action": "switch.turn_on",
                                "target": {"entity_id": "switch.legacy_pause"},
                            }
                        ]
                    },
                ),
                SimpleNamespace(
                    entity_id="automation.options_pause",
                    referenced_entities=set(),
                    raw_config={
                        "actions": [
                            {
                                "action": "switch.turn_on",
                                "target": {"entity_id": "switch.options_pause"},
                            }
                        ]
                    },
                ),
            ]
        )
    }
    conflicts = {c["entity_id"] for c in coord.detect_conflicts("ev")}
    assert conflicts == {"automation.options_pause"}

    # Clearing via OptionsFlow suppresses entry.data without mutating entry.data.
    entry.options = await _submit_options(monkeypatch, entry, {})
    assert entry.data[CONF_EV_PAUSE_SWITCH_ENTITY] == "switch.legacy_pause"
    assert entry.options[CONF_EV_PAUSE_SWITCH_ENTITY] is None

    cleared_form = await _open_options_form(monkeypatch, entry)
    cleared_marker = _find_schema_key(cleared_form["data_schema"], CONF_EV_PAUSE_SWITCH_ENTITY)
    assert (cleared_marker.description or {}).get("suggested_value") is None

    coord_disabled, report_disabled = make_coordinator(data=entry.data, options=entry.options)
    report_disabled("switch.legacy_pause", "on")
    report_disabled("automation.legacy_pause", "on")
    coord_disabled.hass.data = coord.hass.data

    snap_disabled = coord_disabled._build_snapshot()
    assert snap_disabled.ev_pause_switch_configured is False
    assert snap_disabled.ev_paused is False
    assert coord_disabled.detect_conflicts("ev") == []

    await coord_disabled._async_execute_actions(
        (LoadAction("ev_pause", "turn_on", reason="disabled"),)
    )
    coord_disabled.hass.services.async_call.assert_not_awaited()
    assert coord_disabled.blackbox[0]["type"] == "action_error"


def test_options_translations_include_ev_pause_switch_entity() -> None:
    """strings.json, en.json, and es.json translate ev_pause_switch_entity under options."""
    for rel_path in ("strings.json", "translations/en.json", "translations/es.json"):
        payload = json.loads((COMPONENT_DIR / rel_path).read_text(encoding="utf-8"))
        option_labels = payload["options"]["step"]["init"]["data"]
        assert isinstance(option_labels.get(CONF_EV_PAUSE_SWITCH_ENTITY), str)
        assert option_labels[CONF_EV_PAUSE_SWITCH_ENTITY].strip()
