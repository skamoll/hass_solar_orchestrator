"""Config flow and options flow for Solar Excess Orchestrator."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    BATTERY_SOC_SCALES,
    CONF_ALERT_NOTIFY_ENTITY,
    CONF_BATTERY_POWER_ENTITY,
    CONF_BATTERY_SLACK_W,
    CONF_BATTERY_SOC_ENTITY,
    CONF_BATTERY_SOC_SCALE,
    CONF_CLIMATE_ENTITY,
    CONF_CLOUD_BATTERY_POWER_ENTITY,
    CONF_CLOUD_BATTERY_SOC_ENTITY,
    CONF_CLOUD_GRID_POWER_ENTITY,
    CONF_CLOUD_PV_POWER_ENTITY,
    CONF_EV_BATTERY_KWH,
    CONF_EV_BATTERY_SOC_FLOOR,
    CONF_EV_CHARGING_ENTITY,
    CONF_EV_CONNECTED_ENTITY,
    CONF_EV_CURRENT_ENTITY,
    CONF_EV_GRID_ASSIST_BLOCK_P1,
    CONF_EV_GRID_ASSIST_ENABLED,
    CONF_EV_GRID_ASSIST_FALLING_W_PER_MIN,
    CONF_EV_GRID_ASSIST_MAX_FRACTION,
    CONF_EV_GRID_ASSIST_MAX_PRICE_EUR,
    CONF_EV_GRID_ASSIST_MAX_STARTS_PER_HOUR,
    CONF_EV_GRID_ASSIST_SESSION_WH,
    CONF_EV_GRID_ASSIST_STOP_AFTER_SECONDS,
    CONF_EV_GRID_ASSIST_SUNSET_GUARD_MINUTES,
    CONF_EV_GRID_ASSIST_TAU_SECONDS,
    CONF_EV_MAX_AMPS,
    CONF_EV_MAX_CURRENT_ENTITY,
    CONF_EV_MIN_AMPS,
    CONF_EV_MIN_CURRENT_ENTITY,
    CONF_EV_MODE_ENTITY,
    CONF_EV_MODE_SERVICE,
    CONF_EV_PAUSE_SWITCH_ENTITY,
    CONF_EV_POWER_ENTITY,
    CONF_EV_SOC_ENTITY,
    CONF_EV_START_AMPS,
    CONF_EV_TARGET_SOC,
    CONF_EV_TRACKER_ENTITY,
    CONF_EVAL_INTERVAL_SECONDS,
    CONF_GRID_METER_POWER_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_HEATER_DAILY_WATER_ENTITY,
    CONF_HEATER_FLOW_ENTITY,
    CONF_HEATER_POWER_ENTITY,
    CONF_HEATER_START_EXPORT_W,
    CONF_HEATER_SWITCH_ENTITY,
    CONF_HEATER_TARGET_TEMP,
    CONF_HEATER_TEMP_ENTITY,
    CONF_HOUSE_SOC_FLOOR,
    CONF_IMPORT_SHED_THRESHOLD_W,
    CONF_LOAD_POWER_ENTITY,
    CONF_POOL_COOLDOWN_MINUTES,
    CONF_POOL_DAILY_MAX_MINUTES,
    CONF_POOL_POWER_ENTITY,
    CONF_POOL_START_EXPORT_W,
    CONF_POOL_SWITCH_ENTITY,
    CONF_SOLAR_FORECAST_ENTITY,
    CONF_SOLAR_HOURLY_FORECAST_ENTITIES,
    CONF_SOLAR_POWER_ENTITY,
    CONF_STALE_TIMEOUT_SECONDS,
    CONF_TARIFF_PRICE_ENTITY,
    CONF_WEATHER_ENTITY,
    DEFAULT_BATTERY_SLACK_W,
    DEFAULT_BATTERY_SOC_SCALE,
    DEFAULT_EV_BATTERY_KWH,
    DEFAULT_EV_BATTERY_SOC_FLOOR,
    DEFAULT_EV_GRID_ASSIST_BLOCK_P1,
    DEFAULT_EV_GRID_ASSIST_ENABLED,
    DEFAULT_EV_GRID_ASSIST_FALLING_W_PER_MIN,
    DEFAULT_EV_GRID_ASSIST_MAX_FRACTION,
    DEFAULT_EV_GRID_ASSIST_MAX_STARTS_PER_HOUR,
    DEFAULT_EV_GRID_ASSIST_SESSION_WH,
    DEFAULT_EV_GRID_ASSIST_STOP_AFTER_SECONDS,
    DEFAULT_EV_GRID_ASSIST_SUNSET_GUARD_MINUTES,
    DEFAULT_EV_GRID_ASSIST_TAU_SECONDS,
    DEFAULT_EV_MAX_AMPS,
    DEFAULT_EV_MIN_AMPS,
    DEFAULT_EV_START_AMPS,
    DEFAULT_EV_TARGET_SOC,
    DEFAULT_EVAL_INTERVAL_SECONDS,
    DEFAULT_HEATER_START_EXPORT_W,
    DEFAULT_HEATER_TARGET_TEMP,
    DEFAULT_HOUSE_SOC_FLOOR,
    DEFAULT_IMPORT_SHED_THRESHOLD_W,
    DEFAULT_POOL_COOLDOWN_MINUTES,
    DEFAULT_POOL_DAILY_MAX_MINUTES,
    DEFAULT_POOL_START_EXPORT_W,
    DEFAULT_STALE_TIMEOUT_SECONDS,
    DOMAIN,
    SHARED_OPTION_KEYS,
)
from .models import (
    CONF_POOL_SEASON_ENABLED,
    CONF_POOL_SEASON_END,
    CONF_POOL_SEASON_START,
    DEFAULT_POOL_SEASON_ENABLED,
    DEFAULT_POOL_SEASON_END,
    DEFAULT_POOL_SEASON_START,
    is_valid_month_day,
)


def _entity_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    d = defaults or {}
    fields = {
        vol.Required(key, default=d.get(key, default)): EntitySelector(
            EntitySelectorConfig(domain="sensor")
        )
        for key, default in (
            (CONF_SOLAR_POWER_ENTITY, "sensor.sungrow_modbus_solar_power"),
            (CONF_LOAD_POWER_ENTITY, "sensor.sungrow_modbus_load_power"),
            (CONF_GRID_POWER_ENTITY, "sensor.sungrow_modbus_grid_power"),
        )
    }
    for key, domains in (
        (CONF_GRID_METER_POWER_ENTITY, "sensor"),
        (CONF_BATTERY_POWER_ENTITY, "sensor"),
        (CONF_BATTERY_SOC_ENTITY, "sensor"),
        (CONF_CLOUD_PV_POWER_ENTITY, "sensor"),
        (CONF_CLOUD_GRID_POWER_ENTITY, "sensor"),
        (CONF_CLOUD_BATTERY_POWER_ENTITY, "sensor"),
        (CONF_CLOUD_BATTERY_SOC_ENTITY, "sensor"),
        (CONF_EV_CONNECTED_ENTITY, None),
        (CONF_EV_CHARGING_ENTITY, None),
        (CONF_EV_POWER_ENTITY, "sensor"),
        (CONF_EV_CURRENT_ENTITY, None),
        (CONF_EV_MIN_CURRENT_ENTITY, "number"),
        (CONF_EV_MAX_CURRENT_ENTITY, "number"),
        (CONF_EV_MODE_ENTITY, None),
        (CONF_EV_PAUSE_SWITCH_ENTITY, "switch"),
        (CONF_EV_SOC_ENTITY, "sensor"),
        (CONF_HEATER_SWITCH_ENTITY, "switch"),
        (CONF_HEATER_TEMP_ENTITY, "sensor"),
        (CONF_HEATER_POWER_ENTITY, "sensor"),
        (CONF_POOL_SWITCH_ENTITY, "switch"),
        (CONF_POOL_POWER_ENTITY, "sensor"),
        (CONF_TARIFF_PRICE_ENTITY, "sensor"),
        (CONF_SOLAR_FORECAST_ENTITY, "sensor"),
        (CONF_HEATER_FLOW_ENTITY, "sensor"),
        (CONF_HEATER_DAILY_WATER_ENTITY, "sensor"),
        (CONF_EV_TRACKER_ENTITY, ["person", "device_tracker"]),
        (CONF_WEATHER_ENTITY, "weather"),
        (CONF_CLIMATE_ENTITY, "climate"),
    ):
        marker = vol.Optional(key)
        if d.get(key):
            marker.description = {"suggested_value": d[key]}
        fields[marker] = EntitySelector(EntitySelectorConfig(domain=domains) if domains else {})
    hourly_marker = vol.Optional(CONF_SOLAR_HOURLY_FORECAST_ENTITIES)
    if d.get(CONF_SOLAR_HOURLY_FORECAST_ENTITIES):
        hourly_marker.description = {"suggested_value": d[CONF_SOLAR_HOURLY_FORECAST_ENTITIES]}
    fields[hourly_marker] = EntitySelector(EntitySelectorConfig(domain="sensor", multiple=True))
    fields[vol.Optional(CONF_EV_MODE_SERVICE, default=d.get(CONF_EV_MODE_SERVICE, ""))] = (
        TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
    )
    return vol.Schema(fields)


class SolarOrchestratorConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Solar Excess Orchestrator."""

    VERSION = 1

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        if user_input is not None:
            return self.async_create_entry(
                title="Solar Excess Orchestrator",
                data=user_input,
                options={
                    CONF_EVAL_INTERVAL_SECONDS: DEFAULT_EVAL_INTERVAL_SECONDS,
                    CONF_STALE_TIMEOUT_SECONDS: DEFAULT_STALE_TIMEOUT_SECONDS,
                    CONF_HOUSE_SOC_FLOOR: DEFAULT_HOUSE_SOC_FLOOR,
                    CONF_EV_BATTERY_SOC_FLOOR: DEFAULT_EV_BATTERY_SOC_FLOOR,
                    CONF_BATTERY_SOC_SCALE: DEFAULT_BATTERY_SOC_SCALE,
                    CONF_EV_TARGET_SOC: DEFAULT_EV_TARGET_SOC,
                    CONF_EV_MIN_AMPS: DEFAULT_EV_MIN_AMPS,
                    CONF_EV_MAX_AMPS: DEFAULT_EV_MAX_AMPS,
                    CONF_EV_START_AMPS: DEFAULT_EV_START_AMPS,
                    CONF_HEATER_TARGET_TEMP: DEFAULT_HEATER_TARGET_TEMP,
                    CONF_HEATER_START_EXPORT_W: DEFAULT_HEATER_START_EXPORT_W,
                    CONF_POOL_START_EXPORT_W: DEFAULT_POOL_START_EXPORT_W,
                    CONF_POOL_DAILY_MAX_MINUTES: DEFAULT_POOL_DAILY_MAX_MINUTES,
                    CONF_POOL_COOLDOWN_MINUTES: DEFAULT_POOL_COOLDOWN_MINUTES,
                    CONF_IMPORT_SHED_THRESHOLD_W: DEFAULT_IMPORT_SHED_THRESHOLD_W,
                    CONF_BATTERY_SLACK_W: DEFAULT_BATTERY_SLACK_W,
                    CONF_POOL_SEASON_ENABLED: True,
                    CONF_POOL_SEASON_START: DEFAULT_POOL_SEASON_START,
                    CONF_POOL_SEASON_END: DEFAULT_POOL_SEASON_END,
                },
            )
        return self.async_show_form(step_id="user", data_schema=_entity_schema())

    async def async_step_reconfigure(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Handle entity mapping reconfiguration in place."""
        reconfigure_entry = self._get_reconfigure_entry()
        opts = getattr(reconfigure_entry, "options", {})
        if user_input is not None:
            mapped = _entity_schema().schema
            return self.async_update_and_abort(
                reconfigure_entry,
                options={k: v for k, v in opts.items() if k != CONF_EV_MAX_CURRENT_ENTITY},
                data={k: v for k, v in reconfigure_entry.data.items() if k not in mapped}
                | user_input,
            )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_entity_schema(
                {
                    **reconfigure_entry.data,
                    CONF_EV_MAX_CURRENT_ENTITY: opts.get(
                        CONF_EV_MAX_CURRENT_ENTITY,
                        reconfigure_entry.data.get(CONF_EV_MAX_CURRENT_ENTITY),
                    ),
                }
            ),
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return SolarOrchestratorOptionsFlow()


class SolarOrchestratorOptionsFlow(OptionsFlow):
    """Handle options flow for Solar Excess Orchestrator."""

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Manage orchestrator thresholds."""
        errors: dict[str, str] = {}
        loaded = getattr(self.hass, "data", {}).get(DOMAIN, {})
        coordinator = loaded.get(getattr(self.config_entry, "entry_id", None))
        if user_input is not None:
            for key in (CONF_POOL_SEASON_START, CONF_POOL_SEASON_END):
                val = user_input.get(key)
                if not is_valid_month_day(val):
                    errors[key] = "invalid_month_day"
            assist_bounds: tuple[tuple[str, float, float], ...] = (
                (CONF_EV_GRID_ASSIST_MAX_FRACTION, 0.0, 0.5),
                (CONF_EV_GRID_ASSIST_TAU_SECONDS, 60.0, 900.0),
                (CONF_EV_GRID_ASSIST_STOP_AFTER_SECONDS, 30.0, 900.0),
                (CONF_EV_GRID_ASSIST_SESSION_WH, 0.0, 50000.0),
                (CONF_EV_GRID_ASSIST_FALLING_W_PER_MIN, 0.0, 500.0),
                (CONF_EV_GRID_ASSIST_SUNSET_GUARD_MINUTES, 0.0, 180.0),
                (CONF_EV_GRID_ASSIST_MAX_STARTS_PER_HOUR, 1.0, 10.0),
                (CONF_EV_BATTERY_SOC_FLOOR, 0.0, 100.0),
            )
            for key, low, high in assist_bounds:
                if key in user_input:
                    try:
                        num = float(user_input[key])
                    except (TypeError, ValueError):
                        errors[key] = "invalid_number"
                    else:
                        if not low <= num <= high:
                            errors[key] = "out_of_range"
            max_price_raw = user_input.get(CONF_EV_GRID_ASSIST_MAX_PRICE_EUR)
            if max_price_raw is not None:
                try:
                    if not 0.0 <= float(max_price_raw) <= 2.0:
                        errors[CONF_EV_GRID_ASSIST_MAX_PRICE_EUR] = "out_of_range"
                except (TypeError, ValueError):
                    errors[CONF_EV_GRID_ASSIST_MAX_PRICE_EUR] = "invalid_number"
            if not errors:
                cleaned = dict(user_input)
                cleaned[CONF_POOL_SEASON_START] = str(cleaned[CONF_POOL_SEASON_START]).strip()
                cleaned[CONF_POOL_SEASON_END] = str(cleaned[CONF_POOL_SEASON_END]).strip()
                if cleaned.get(CONF_EV_GRID_ASSIST_MAX_PRICE_EUR) in (None, 0, 0.0):
                    cleaned[CONF_EV_GRID_ASSIST_MAX_PRICE_EUR] = None
                merged_options = {**self.config_entry.options, **cleaned}
                max_entity = cleaned.get(CONF_EV_MAX_CURRENT_ENTITY)
                if max_entity:
                    merged_options[CONF_EV_MAX_CURRENT_ENTITY] = max_entity.strip()
                elif getattr(self.config_entry, "data", {}).get(CONF_EV_MAX_CURRENT_ENTITY):
                    merged_options[CONF_EV_MAX_CURRENT_ENTITY] = None
                else:
                    merged_options.pop(CONF_EV_MAX_CURRENT_ENTITY, None)
                raw_pause_entity = cleaned.get(CONF_EV_PAUSE_SWITCH_ENTITY)
                pause_entity = (
                    raw_pause_entity.strip()
                    if isinstance(raw_pause_entity, str)
                    else raw_pause_entity
                )
                if pause_entity:
                    merged_options[CONF_EV_PAUSE_SWITCH_ENTITY] = pause_entity
                elif getattr(self.config_entry, "data", {}).get(CONF_EV_PAUSE_SWITCH_ENTITY):
                    merged_options[CONF_EV_PAUSE_SWITCH_ENTITY] = None
                else:
                    merged_options.pop(CONF_EV_PAUSE_SWITCH_ENTITY, None)
                if coordinator is not None:
                    # Home Assistant does not reload when the options end up unchanged, yet
                    # the value in use may differ (set in the panel): apply it directly.
                    changed = {
                        key: cleaned[key]
                        for key in SHARED_OPTION_KEYS
                        if key in cleaned and cleaned[key] != getattr(coordinator.config, key)
                    }
                    if changed:
                        await coordinator.async_save_settings(changed)
                return self.async_create_entry(title="", data=merged_options)

        opts = self.config_entry.options
        # Some options can also be changed at runtime: show, and send back, the values in use.
        live = (
            {key: getattr(coordinator.config, key) for key in SHARED_OPTION_KEYS}
            if coordinator is not None
            else {}
        )
        src = user_input if user_input is not None else {**opts, **live}
        if user_input is not None:
            raw_pause = user_input.get(CONF_EV_PAUSE_SWITCH_ENTITY)
        elif CONF_EV_PAUSE_SWITCH_ENTITY in opts:
            raw_pause = opts.get(CONF_EV_PAUSE_SWITCH_ENTITY)
        else:
            raw_pause = getattr(self.config_entry, "data", {}).get(CONF_EV_PAUSE_SWITCH_ENTITY)
        pause_switch = raw_pause.strip() if isinstance(raw_pause, str) else raw_pause
        max_marker = vol.Optional(CONF_EV_MAX_CURRENT_ENTITY)
        max_entity = src.get(
            CONF_EV_MAX_CURRENT_ENTITY,
            getattr(self.config_entry, "data", {}).get(CONF_EV_MAX_CURRENT_ENTITY),
        )
        if max_entity:
            max_marker.description = {"suggested_value": max_entity}
        ev_pause_marker = vol.Optional(CONF_EV_PAUSE_SWITCH_ENTITY)
        if pause_switch:
            ev_pause_marker.description = {"suggested_value": pause_switch}
        alert_marker = vol.Optional(CONF_ALERT_NOTIFY_ENTITY)
        if src.get(CONF_ALERT_NOTIFY_ENTITY):
            alert_marker.description = {"suggested_value": src[CONF_ALERT_NOTIFY_ENTITY]}
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_EVAL_INTERVAL_SECONDS,
                    default=src.get(CONF_EVAL_INTERVAL_SECONDS, DEFAULT_EVAL_INTERVAL_SECONDS),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=5, max=60, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="s"
                    )
                ),
                vol.Required(
                    CONF_STALE_TIMEOUT_SECONDS,
                    default=src.get(CONF_STALE_TIMEOUT_SECONDS, DEFAULT_STALE_TIMEOUT_SECONDS),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=15,
                        max=300,
                        step=5,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="s",
                    )
                ),
                vol.Required(
                    CONF_HEATER_START_EXPORT_W,
                    default=src.get(CONF_HEATER_START_EXPORT_W, DEFAULT_HEATER_START_EXPORT_W),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=500,
                        max=5000,
                        step=50,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="W",
                    )
                ),
                vol.Required(
                    CONF_POOL_START_EXPORT_W,
                    default=src.get(CONF_POOL_START_EXPORT_W, DEFAULT_POOL_START_EXPORT_W),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=300,
                        max=3000,
                        step=50,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="W",
                    )
                ),
                vol.Required(
                    CONF_IMPORT_SHED_THRESHOLD_W,
                    default=src.get(CONF_IMPORT_SHED_THRESHOLD_W, DEFAULT_IMPORT_SHED_THRESHOLD_W),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=100,
                        max=2000,
                        step=50,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="W",
                    )
                ),
                vol.Required(
                    CONF_POOL_SEASON_ENABLED,
                    default=bool(src.get(CONF_POOL_SEASON_ENABLED, DEFAULT_POOL_SEASON_ENABLED)),
                ): BooleanSelector(),
                vol.Required(
                    CONF_POOL_SEASON_START,
                    default=str(src.get(CONF_POOL_SEASON_START, DEFAULT_POOL_SEASON_START)),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Required(
                    CONF_POOL_SEASON_END,
                    default=str(src.get(CONF_POOL_SEASON_END, DEFAULT_POOL_SEASON_END)),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Required(
                    CONF_EV_GRID_ASSIST_ENABLED,
                    default=bool(
                        src.get(CONF_EV_GRID_ASSIST_ENABLED, DEFAULT_EV_GRID_ASSIST_ENABLED)
                    ),
                ): BooleanSelector(),
                vol.Required(
                    CONF_EV_GRID_ASSIST_MAX_FRACTION,
                    default=float(
                        src.get(
                            CONF_EV_GRID_ASSIST_MAX_FRACTION, DEFAULT_EV_GRID_ASSIST_MAX_FRACTION
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(min=0.0, max=0.5, step=0.05, mode=NumberSelectorMode.BOX)
                ),
                vol.Required(
                    CONF_EV_GRID_ASSIST_TAU_SECONDS,
                    default=int(
                        src.get(CONF_EV_GRID_ASSIST_TAU_SECONDS, DEFAULT_EV_GRID_ASSIST_TAU_SECONDS)
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=60,
                        max=900,
                        step=30,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="s",
                    )
                ),
                vol.Required(
                    CONF_EV_GRID_ASSIST_STOP_AFTER_SECONDS,
                    default=int(
                        src.get(
                            CONF_EV_GRID_ASSIST_STOP_AFTER_SECONDS,
                            DEFAULT_EV_GRID_ASSIST_STOP_AFTER_SECONDS,
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=30,
                        max=900,
                        step=30,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="s",
                    )
                ),
                vol.Required(
                    CONF_EV_GRID_ASSIST_SESSION_WH,
                    default=float(
                        src.get(CONF_EV_GRID_ASSIST_SESSION_WH, DEFAULT_EV_GRID_ASSIST_SESSION_WH)
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0,
                        max=50000,
                        step=100,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="Wh",
                    )
                ),
                vol.Required(
                    CONF_EV_GRID_ASSIST_BLOCK_P1,
                    default=bool(
                        src.get(CONF_EV_GRID_ASSIST_BLOCK_P1, DEFAULT_EV_GRID_ASSIST_BLOCK_P1)
                    ),
                ): BooleanSelector(),
                vol.Optional(
                    CONF_EV_GRID_ASSIST_MAX_PRICE_EUR,
                    default=float(src.get(CONF_EV_GRID_ASSIST_MAX_PRICE_EUR) or 0.0),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.0,
                        max=2.0,
                        step=0.01,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="EUR/kWh",
                    )
                ),
                vol.Required(
                    CONF_EV_BATTERY_KWH,
                    default=float(src.get(CONF_EV_BATTERY_KWH, DEFAULT_EV_BATTERY_KWH)),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=5.0,
                        max=200.0,
                        step=0.5,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="kWh",
                    )
                ),
                vol.Required(
                    CONF_EV_GRID_ASSIST_FALLING_W_PER_MIN,
                    default=float(
                        src.get(
                            CONF_EV_GRID_ASSIST_FALLING_W_PER_MIN,
                            DEFAULT_EV_GRID_ASSIST_FALLING_W_PER_MIN,
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0,
                        max=500,
                        step=10,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="W/min",
                    )
                ),
                vol.Required(
                    CONF_EV_GRID_ASSIST_SUNSET_GUARD_MINUTES,
                    default=int(
                        src.get(
                            CONF_EV_GRID_ASSIST_SUNSET_GUARD_MINUTES,
                            DEFAULT_EV_GRID_ASSIST_SUNSET_GUARD_MINUTES,
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0,
                        max=180,
                        step=5,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="min",
                    )
                ),
                vol.Required(
                    CONF_EV_BATTERY_SOC_FLOOR,
                    default=float(src.get(CONF_EV_BATTERY_SOC_FLOOR, DEFAULT_EV_BATTERY_SOC_FLOOR)),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0,
                        max=100,
                        step=5,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="%",
                    )
                ),
                vol.Required(
                    CONF_BATTERY_SOC_SCALE,
                    default=str(
                        src.get(CONF_BATTERY_SOC_SCALE, DEFAULT_BATTERY_SOC_SCALE)
                        if src.get(CONF_BATTERY_SOC_SCALE) in BATTERY_SOC_SCALES
                        else DEFAULT_BATTERY_SOC_SCALE
                    ),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=list(BATTERY_SOC_SCALES),
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key="battery_soc_scale",
                    )
                ),
                vol.Required(
                    CONF_EV_GRID_ASSIST_MAX_STARTS_PER_HOUR,
                    default=int(
                        src.get(
                            CONF_EV_GRID_ASSIST_MAX_STARTS_PER_HOUR,
                            DEFAULT_EV_GRID_ASSIST_MAX_STARTS_PER_HOUR,
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(min=1, max=10, step=1, mode=NumberSelectorMode.BOX)
                ),
                max_marker: EntitySelector(EntitySelectorConfig(domain="number")),
                ev_pause_marker: EntitySelector(EntitySelectorConfig(domain="switch")),
                alert_marker: EntitySelector(EntitySelectorConfig(domain="notify")),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
