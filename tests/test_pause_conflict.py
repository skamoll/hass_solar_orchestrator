"""Regression tests for EV conflict detection and pause/notify false positives."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

if importlib.util.find_spec("homeassistant") is None:
    pytest.skip("homeassistant package not installed", allow_module_level=True)

from homeassistant.components.automation import DATA_COMPONENT
from homeassistant.exceptions import ServiceValidationError

from custom_components.hass_solar_orchestrator import coordinator as integration
from custom_components.hass_solar_orchestrator.const import (
    CONF_EV_MIN_CURRENT_ENTITY,
    CONF_EV_MODE_ENTITY,
    CONF_EV_MODE_SERVICE,
    CONF_EV_PAUSE_SWITCH_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_SOLAR_POWER_ENTITY,
)

NOW = datetime(2026, 12, 16, 11, 0, tzinfo=UTC)


@pytest.fixture
def make_ev_coordinator(monkeypatch):
    """Build an EV-configured coordinator with mocked HA state and automation registry."""
    monkeypatch.setattr(integration.dt_util, "utcnow", lambda: NOW)
    monkeypatch.setattr(integration, "Store", MagicMock())
    monkeypatch.setattr(
        integration.DataUpdateCoordinator,
        "__init__",
        lambda self, hass, *args, **kwargs: setattr(self, "hass", hass),
    )

    def make(automations: list[SimpleNamespace]):
        hass = MagicMock()
        auto_states = {
            ent.entity_id: SimpleNamespace(
                state="on",
                attributes={"friendly_name": ent.entity_id},
            )
            for ent in automations
        }
        hass.states.get.side_effect = auto_states.get
        hass.states.async_all.return_value = []
        hass.services.async_call = AsyncMock()
        hass.data = {DATA_COMPONENT: SimpleNamespace(entities=automations)}
        entry = SimpleNamespace(
            entry_id="test_ev",
            data={
                CONF_GRID_POWER_ENTITY: "sensor.grid",
                CONF_SOLAR_POWER_ENTITY: "sensor.solar",
                CONF_EV_MODE_ENTITY: "sensor.trydan_modo_fv",
                CONF_EV_MODE_SERVICE: "rest_command.trydan_modo_fv",
                CONF_EV_MIN_CURRENT_ENTITY: "number.trydan_intensidad_minima",
                CONF_EV_PAUSE_SWITCH_ENTITY: "switch.trydan_pausa",
            },
            options={},
        )
        coord = integration.SolarOrchestratorCoordinator(hass, entry)
        coord._store = AsyncMock()
        coord.async_request_refresh = AsyncMock()
        coord.config.boot_grace_seconds = 0
        return coord

    return make


def _auto(
    entity_id: str,
    actions: list[dict] | dict | None = None,
    *,
    refs: tuple[str, ...] = (),
    has_raw: bool = True,
    legacy_action_key: bool = False,
) -> SimpleNamespace:
    ent = SimpleNamespace(entity_id=entity_id, referenced_entities=set(refs))
    if has_raw:
        key = "action" if legacy_action_key else "actions"
        ent.raw_config = {key: [] if actions is None else actions}
    return ent


async def test_notify_alert_with_controlled_ids_in_message_allows_ev_active(make_ev_coordinator):
    """Real regression: notify.send_message to notify.alerta mentioning Trydan IDs is safe."""
    autos = [
        _auto(
            "automation.alerta_trydan_modo_fv",
            [
                {
                    "action": "notify.send_message",
                    "target": {"entity_id": "notify.alerta"},
                    "data": {
                        "title": "Aviso Trydan sensor.trydan_modo_fv",
                        "message": (
                            "Estado sensor.trydan_modo_fv anómalo; "
                            "revisar rest_command.trydan_modo_fv"
                        ),
                        "observaciones": "switch.trydan_pausa no tocado",
                    },
                }
            ],
            refs=("sensor.trydan_modo_fv", "notify.alerta"),
        ),
        _auto(
            "automation.alerta_trydan_target_str",
            [
                {
                    "service": "notify.send_message",
                    "target": "notify.alerta",
                    "data": {
                        "message": ("sensor.trydan_modo_fv y rest_command.trydan_modo_fv en texto")
                    },
                }
            ],
            legacy_action_key=True,
        ),
        _auto(
            "automation.observacion_logbook_y_notificacion",
            [
                {
                    "action": "logbook.log",
                    "data": {
                        "name": "Observación EV",
                        "message": "sensor.trydan_modo_fv cambió",
                        "entity_id": "sensor.trydan_modo_fv",
                    },
                },
                {
                    "action": "persistent_notification.create",
                    "data": {
                        "title": "sensor.trydan_modo_fv",
                        "message": "rest_command.trydan_modo_fv observado",
                    },
                },
                {
                    "action": "script.enviar_aviso",
                    "data": {
                        "observaciones": "number.trydan_intensidad_minima y switch.trydan_pausa",
                    },
                },
            ],
        ),
        _auto(
            "automation.prefijo_distinto_no_subcadena",
            [
                {
                    "action": "switch.turn_on",
                    "target": {"entity_id": "switch.trydan_pausa_manual"},
                },
                {"action": "rest_command.trydan_modo_fv_estado"},
            ],
        ),
        _auto(
            "automation.choose_solo_observa_condicion",
            [
                {
                    "choose": [
                        {
                            "conditions": [
                                {
                                    "condition": "state",
                                    "entity_id": "sensor.trydan_modo_fv",
                                    "state": "Exclusive",
                                }
                            ],
                            "sequence": [
                                {
                                    "action": "notify.send_message",
                                    "target": {"entity_id": "notify.alerta"},
                                    "data": {"message": "rest_command.trydan_modo_fv"},
                                }
                            ],
                        }
                    ]
                }
            ],
        ),
    ]
    coord = make_ev_coordinator(autos)

    assert coord.detect_conflicts("ev") == []
    await coord.async_set_load_mode("ev", "active")
    assert coord.config.load_modes["ev"] == "active"


@pytest.mark.parametrize(
    "auto_factory",
    [
        pytest.param(
            lambda: _auto(
                "automation.ev_rest_action",
                [{"action": "rest_command.trydan_modo_fv", "data": {"modo": 3}}],
            ),
            id="rest_command_action",
        ),
        pytest.param(
            lambda: _auto(
                "automation.ev_rest_service",
                [{"service": "rest_command.trydan_modo_fv", "data": {"modo": 3}}],
                legacy_action_key=True,
            ),
            id="rest_command_service",
        ),
        pytest.param(
            lambda: _auto(
                "automation.ev_amps_target",
                [
                    {
                        "action": "number.set_value",
                        "target": {"entity_id": "number.trydan_intensidad_minima"},
                        "data": {"value": 8},
                    }
                ],
            ),
            id="number_set_value_target_entity_id",
        ),
        pytest.param(
            lambda: _auto(
                "automation.ev_amps_data",
                [
                    {
                        "service": "number.set_value",
                        "data": {"entity_id": "number.trydan_intensidad_minima", "value": 8},
                    }
                ],
                legacy_action_key=True,
            ),
            id="number_set_value_data_entity_id",
        ),
        pytest.param(
            lambda: _auto(
                "automation.ev_pause_target",
                [
                    {
                        "action": "switch.turn_on",
                        "target": {"entity_id": "switch.trydan_pausa"},
                    }
                ],
            ),
            id="switch_turn_on_target_entity_id",
        ),
        pytest.param(
            lambda: _auto(
                "automation.ev_pause_data",
                [
                    {
                        "service": "switch.turn_off",
                        "data": {"entity_id": "switch.trydan_pausa"},
                    }
                ],
                legacy_action_key=True,
            ),
            id="switch_turn_off_data_entity_id",
        ),
        pytest.param(
            lambda: _auto(
                "automation.ev_choose_nested",
                [
                    {
                        "choose": [
                            {
                                "conditions": [
                                    {"condition": "state", "entity_id": "sun.sun", "state": "on"}
                                ],
                                "sequence": [{"action": "rest_command.trydan_modo_fv"}],
                            }
                        ]
                    }
                ],
            ),
            id="choose_sequence",
        ),
        pytest.param(
            lambda: _auto(
                "automation.ev_choose_default",
                [
                    {
                        "choose": [
                            {
                                "conditions": [],
                                "sequence": [
                                    {
                                        "action": "notify.send_message",
                                        "target": {"entity_id": "notify.alerta"},
                                        "data": {"message": "ok"},
                                    }
                                ],
                            }
                        ],
                        "default": [
                            {
                                "action": "switch.turn_off",
                                "target": {"entity_id": "switch.trydan_pausa"},
                            }
                        ],
                    }
                ],
            ),
            id="choose_default",
        ),
        pytest.param(
            lambda: _auto(
                "automation.ev_template_target",
                [
                    {
                        "action": "switch.turn_on",
                        "target": {
                            "entity_id": (
                                "{{ 'switch.trydan_pausa' if is_state('input_boolean.x', 'on') "
                                "else 'switch.otra' }}"
                            )
                        },
                    }
                ],
            ),
            id="template_target_entity_id",
        ),
        pytest.param(
            lambda: _auto(
                "automation.ev_template_data",
                [
                    {
                        "action": "number.set_value",
                        "data": {
                            "entity_id": "{% if true %}number.trydan_intensidad_minima{% endif %}",
                            "value": 6,
                        },
                    }
                ],
            ),
            id="template_data_entity_id",
        ),
        pytest.param(
            lambda: _auto(
                "automation.ev_template_service",
                [{"action": "{{ 'rest_command.trydan_modo_fv' }}"}],
            ),
            id="template_service_name",
        ),
        pytest.param(
            lambda: _auto(
                "automation.ev_no_raw_fallback",
                refs=("rest_command.trydan_modo_fv",),
                has_raw=False,
            ),
            id="conservative_fallback_without_raw_config",
        ),
    ],
)
async def test_real_ev_conflicts_still_block_active_mode(make_ev_coordinator, auto_factory):
    """Real EV actuation, nested choose, templates, and missing raw_config still block active."""
    ent = auto_factory()
    coord = make_ev_coordinator([ent])

    conflicts = coord.detect_conflicts("ev")
    assert [c["entity_id"] for c in conflicts] == [ent.entity_id]

    with pytest.raises(ServiceValidationError):
        await coord.async_set_load_mode("ev", "active")
    assert coord.config.load_modes["ev"] == "observing"
