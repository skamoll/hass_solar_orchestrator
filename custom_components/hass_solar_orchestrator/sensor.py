"""Sensor platform for Solar Excess Orchestrator."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import SolarOrchestratorCoordinator
from .entity import OrchestratorEntity
from .models import DispatchPlan


def _hourly_plan_attrs(c: SolarOrchestratorCoordinator) -> dict[str, Any]:
    payload = c.get_hourly_plan_payload()
    plan = payload["plan"] or {}
    return {
        "mode": "shadow",
        "summary": plan.get("summary"),
        "deadline": plan.get("deadline"),
        "energy_needed_kwh": plan.get("energy_needed_kwh"),
        "solar_kwh": plan.get("solar_kwh"),
        "grid_kwh": plan.get("grid_kwh"),
        "shortfall_kwh": plan.get("shortfall_kwh"),
        "est_grid_cost_eur": plan.get("est_grid_cost_eur"),
        "pv_coverage": plan.get("pv_coverage"),
        "price_coverage": plan.get("price_coverage"),
        "warnings": plan.get("warnings", []),
        "slots": plan.get("slots", []),
        "accuracy": payload["accuracy"],
    }


def _heater_plan_attrs(c: SolarOrchestratorCoordinator) -> dict[str, Any]:
    payload = c.get_heater_plan_payload()
    plan = payload["plan"] or {}
    return {
        "summary": plan.get("summary"),
        "comfort_times": payload["comfort_times"],
        "comfort_temp_c": payload["comfort_temp_c"],
        "windows": plan.get("windows", []),
        "solar_kwh": plan.get("solar_kwh"),
        "grid_kwh": plan.get("grid_kwh"),
        "est_grid_cost_eur": plan.get("est_grid_cost_eur"),
        "model": plan.get("model"),
        "warnings": plan.get("warnings", []),
        "slots": plan.get("slots", []),
    }


@dataclass(frozen=True, kw_only=True)
class OrchestratorSensorDescription(SensorEntityDescription):
    """Describe an orchestrator sensor."""

    value_fn: Callable[[SolarOrchestratorCoordinator, DispatchPlan], Any]
    attrs_fn: Callable[[SolarOrchestratorCoordinator, DispatchPlan], dict[str, Any] | None] = (
        lambda _c, _p: None
    )


SENSORS: tuple[OrchestratorSensorDescription, ...] = (
    OrchestratorSensorDescription(
        key="decision_summary",
        translation_key="decision_summary",
        value_fn=lambda _c, p: p.decision_summary[:255],
        attrs_fn=lambda c, p: {
            "effective_mode": p.effective_mode,
            "safety_state": p.safety_state.value,
            "traffic_light": p.traffic_light.value,
            "human_headline": p.human_headline,
            "reasons": list(p.reasons),
            "pending_actions": [
                {"target": a.target, "action": a.action, "value": a.value, "reason": a.reason}
                for a in p.actions
            ],
            "heater_solar_owned": c.runtime_state.heater_solar_owned,
            "pool_solar_owned": c.runtime_state.pool_solar_owned,
            "pool_cooldown_until": (
                c.runtime_state.pool_cooldown_until.isoformat()
                if c.runtime_state.pool_cooldown_until
                else None
            ),
            "handoff_waiting_for_off": c.runtime_state.handoff_waiting_for_off,
            "ev_grid_assist_status": p.ev_grid_assist_status,
            "ev_extra_start_margin_amps": p.ev_extra_start_margin_amps,
            "house_soc_floor": p.house_soc_floor,
            "ev_battery_soc_floor": p.ev_battery_soc_floor,
            "battery_soc_scale": p.battery_soc_scale,
            "battery_soc_source": p.battery_soc_source,
            "battery_soc_entity": p.battery_soc_entity,
            "battery_soc_used": p.battery_soc_used,
            "battery_low_reserve": p.battery_low_reserve,
            "ev_wait_reason": p.ev_wait_reason,
            "wait_reasons": dict(p.wait_reasons),
            "shadow_comparison": dict(p.shadow_comparison),
            "ev_paused": p.ev_paused,
            "ev_pause_owned": p.ev_pause_owned,
            "ev_pause_confirmed": p.ev_pause_confirmed,
            "ev_pause_switch_configured": p.ev_pause_switch_configured,
            "sungrow_protection_enabled": p.sungrow_protection_enabled,
            "sungrow_protection_status": p.sungrow_protection_status,
            "sungrow_emergency": p.sungrow_emergency,
            "battery_grid_charging": p.battery_grid_charging,
            "battery_grid_charge_w": p.battery_grid_charge_w,
            "sungrow_protection": dict(p.sungrow_diagnostics),
        },
    ),
    OrchestratorSensorDescription(
        key="traffic_light",
        translation_key="traffic_light",
        value_fn=lambda _c, p: p.traffic_light.value,
    ),
    OrchestratorSensorDescription(
        key="icp_headroom",
        translation_key="icp_headroom",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        value_fn=lambda _c, p: p.icp_headroom_w,
    ),
    OrchestratorSensorDescription(
        key="usable_surplus",
        translation_key="usable_surplus",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        value_fn=lambda _c, p: p.usable_surplus_w,
    ),
    OrchestratorSensorDescription(
        key="ev_budget",
        translation_key="ev_budget",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        value_fn=lambda _c, p: p.ev_budget_w,
    ),
    OrchestratorSensorDescription(
        key="recommended_ev_amps",
        translation_key="recommended_ev_amps",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        value_fn=lambda _c, p: p.recommended_ev_amps,
    ),
    OrchestratorSensorDescription(
        key="ev_grid_assist_power",
        translation_key="ev_grid_assist_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        value_fn=lambda _c, p: p.ev_grid_assist_w,
        attrs_fn=lambda _c, p: {
            "status": p.ev_grid_assist_status,
            "ev_surplus_ewma_w": p.ev_surplus_ewma_w,
            "ev_surplus_trend_w_per_min": p.ev_surplus_trend_w_per_min,
            "ev_grid_assist_session_wh": p.ev_grid_assist_session_wh,
            "ev_extra_start_margin_amps": p.ev_extra_start_margin_amps,
        },
    ),
    OrchestratorSensorDescription(
        key="ev_grid_assist_energy_today",
        translation_key="ev_grid_assist_energy_today",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        value_fn=lambda _c, p: p.ev_grid_assist_today_wh,
    ),
    OrchestratorSensorDescription(
        key="ev_hourly_plan",
        translation_key="ev_hourly_plan",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda c, _p: c.hourly_plan.status if c.hourly_plan else None,
        attrs_fn=lambda c, _p: _hourly_plan_attrs(c),
    ),
    OrchestratorSensorDescription(
        key="ev_plan_grid_energy",
        translation_key="ev_plan_grid_energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
        value_fn=lambda c, _p: round(c.hourly_plan.grid_kwh, 2) if c.hourly_plan else None,
    ),
    OrchestratorSensorDescription(
        key="heater_comfort_plan",
        translation_key="heater_comfort_plan",
        value_fn=lambda c, _p: c.heater_plan.status if c.heater_plan else None,
        attrs_fn=lambda c, _p: _heater_plan_attrs(c),
    ),
    OrchestratorSensorDescription(
        key="heater_next_comfort_temp",
        translation_key="heater_next_comfort_temp",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement="°C",
        suggested_display_precision=1,
        value_fn=lambda c, _p: (
            round(w.predicted_c, 1)
            if c.heater_plan and (w := c.heater_plan.next_window())
            else None
        ),
        attrs_fn=lambda c, _p: (
            {"at": w.at.isoformat(), "target_c": w.target_c, "met": w.met}
            if c.heater_plan and (w := c.heater_plan.next_window())
            else None
        ),
    ),
    OrchestratorSensorDescription(
        key="ev_solar_fraction_today",
        translation_key="ev_solar_fraction_today",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        value_fn=lambda _c, p: p.ev_solar_fraction_today_pct,
    ),
    OrchestratorSensorDescription(
        key="pool_minutes_today",
        translation_key="pool_minutes_today",
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        value_fn=lambda c, _p: round(c.runtime_state.pool_minutes_today, 1),
    ),
    OrchestratorSensorDescription(
        key="estimated_savings_today",
        translation_key="estimated_savings_today",
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement="EUR",
        value_fn=lambda _c, p: p.estimated_savings_today_eur,
    ),
    OrchestratorSensorDescription(
        key="grid_import_cost_today",
        translation_key="grid_import_cost_today",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="EUR",
        value_fn=lambda _c, p: p.grid_import_cost_today_eur,
    ),
    OrchestratorSensorDescription(
        key="grid_export_revenue_today",
        translation_key="grid_export_revenue_today",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="EUR",
        value_fn=lambda _c, p: p.grid_export_revenue_today_eur,
    ),
    OrchestratorSensorDescription(
        key="net_cost_today",
        translation_key="net_cost_today",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="EUR",
        value_fn=lambda _c, p: p.net_cost_today_eur,
    ),
    OrchestratorSensorDescription(
        key="telemetry_source",
        translation_key="telemetry_source",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda _c, p: p.telemetry_source.value,
        attrs_fn=lambda _c, p: {
            "battery_soc_source": p.battery_soc_source,
            "battery_soc_entity": p.battery_soc_entity,
            "battery_soc_scale": p.battery_soc_scale,
            "battery_soc_used": p.battery_soc_used,
            "freshness_by_source": dict(p.freshness_by_source),
            "sungrow_protection_status": p.sungrow_protection_status,
            "sungrow_physical_soc": p.sungrow_diagnostics.get("physical_soc"),
        },
    ),
    OrchestratorSensorDescription(
        key="sungrow_protection",
        translation_key="sungrow_protection",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda _c, p: p.sungrow_protection_status,
        attrs_fn=lambda _c, p: dict(p.sungrow_diagnostics),
    ),
    OrchestratorSensorDescription(
        key="ev_wait_reason",
        translation_key="ev_wait_reason",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda _c, p: p.ev_wait_reason or None,
        attrs_fn=lambda _c, p: {
            "why": p.why_by_device.get("ev", ""),
            "wait_reasons": dict(p.wait_reasons),
            "house_soc_floor": p.house_soc_floor,
            "ev_battery_soc_floor": p.ev_battery_soc_floor,
            "battery_soc_scale": p.battery_soc_scale,
            "battery_soc_source": p.battery_soc_source,
            "battery_soc_entity": p.battery_soc_entity,
            "battery_soc_used": p.battery_soc_used,
            "battery_low_reserve": p.battery_low_reserve,
            "shadow_comparison": dict(p.shadow_comparison),
            "ev_paused": p.ev_paused,
            "ev_pause_owned": p.ev_pause_owned,
            "ev_pause_confirmed": p.ev_pause_confirmed,
            "ev_pause_switch_configured": p.ev_pause_switch_configured,
            "sungrow_protection_enabled": p.sungrow_protection_enabled,
            "sungrow_protection_status": p.sungrow_protection_status,
            "sungrow_emergency": p.sungrow_emergency,
            "battery_grid_charging": p.battery_grid_charging,
            "battery_grid_charge_w": p.battery_grid_charge_w,
            "sungrow_protection": dict(p.sungrow_diagnostics),
        },
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Solar Excess Orchestrator sensors."""
    coordinator: SolarOrchestratorCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(OrchestratorSensor(coordinator, desc) for desc in SENSORS)


class OrchestratorSensor(OrchestratorEntity, SensorEntity):
    """Sensor entity exposing orchestrator telemetry and explanations."""

    entity_description: OrchestratorSensorDescription
    # The hourly plan's slot list changes every replan; keep it out of the recorder.
    _unrecorded_attributes = frozenset({"slots", "accuracy", "warnings", "windows", "model"})

    def __init__(
        self,
        coordinator: SolarOrchestratorCoordinator,
        description: OrchestratorSensorDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        """Return current sensor value."""
        plan = self.coordinator.data
        if plan is None:
            return None
        return self.entity_description.value_fn(self.coordinator, plan)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra diagnostic attributes."""
        plan = self.coordinator.data
        if plan is None:
            return None
        return self.entity_description.attrs_fn(self.coordinator, plan)
