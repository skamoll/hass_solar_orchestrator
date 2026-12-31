"""Select platform for Solar Excess Orchestrator operating mode."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import BATTERY_SOC_SCALES, DOMAIN, OperatingMode
from .coordinator import SolarOrchestratorCoordinator
from .entity import OrchestratorEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Solar Excess Orchestrator select entity."""
    coordinator: SolarOrchestratorCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            OrchestratorModeSelect(coordinator),
            OrchestratorSocScaleSelect(coordinator),
        ]
    )


class OrchestratorModeSelect(OrchestratorEntity, SelectEntity):
    """Operating mode selector for Solar Excess Orchestrator."""

    _attr_translation_key = "operating_mode"
    _attr_options = [m.value for m in OperatingMode]

    def __init__(self, coordinator: SolarOrchestratorCoordinator) -> None:
        super().__init__(coordinator, "operating_mode")

    @property
    def current_option(self) -> str:
        """Return active operating mode."""
        return self.coordinator.config.mode.value

    async def async_select_option(self, option: str) -> None:
        """Switch operating mode safely (purging queue on observing/manual_total)."""
        await self.coordinator.async_set_mode(OperatingMode(option))


class OrchestratorSocScaleSelect(OrchestratorEntity, SelectEntity):
    """Configured SoC scale selector (no implicit conversion between scales)."""

    _attr_translation_key = "battery_soc_scale"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = list(BATTERY_SOC_SCALES)

    def __init__(self, coordinator: SolarOrchestratorCoordinator) -> None:
        super().__init__(coordinator, "battery_soc_scale")

    @property
    def current_option(self) -> str:
        """Return configured battery SoC scale."""
        return self.coordinator.config.battery_soc_scale

    async def async_select_option(self, option: str) -> None:
        """Persist selected battery SoC scale without implicit conversions."""
        await self.coordinator.async_save_settings({"battery_soc_scale": option})
