# Solar Excess Orchestrator for Home Assistant

A native Home Assistant custom integration (`hass_solar_orchestrator`) that unifies PV surplus orchestration across existing inverter telemetry (local Modbus with optional cloud fallback), EV chargers, and auxiliary loads (water heater, pool pump) through a single priority state machine and sidebar UI.

## What It Does

- **Single Control Authority:** Never opens duplicate Modbus TCP sockets. Reads your existing Home Assistant entities and resolves load priorities in one place:
  1. **House & Home Battery** — battery charging power is only counted as reclaimable surplus while battery SoC is at or above `house_soc_floor` (20% default), while `ev_battery_soc_floor` (10% default) protects a separate EV reserve on the configured `battery_soc_scale` (`configured`, `usable`, or `battery`, with no implicit conversion).
  2. **EV Charger** — `auto_solar` lets the charger run its autonomous solar mode while Home Assistant manages auxiliaries; `auto_ev_modulated` enables modulated current control (`T_settle >= 10 s`, `T_min_run/stop >= 180 s`), with optional `ev_pause_switch_entity` (`on` = paused), optional EV grid assist, and optional off-by-default night charge from the grid (00:00–08:00 once the home battery is idle).
  3. **Water Heater** — manages surplus allocation, respects manual switch-on until the water reaches its peak temperature, and uses measured power when available.
  4. **Pool Pump** — runs within a configured daily quota and seasonal window, with a 60-minute cooldown after forced yield persisted across restarts.
- **Confirmed Handoff:** When shedding a lower-priority load to allocate power upward, waits for `off` confirmation and a fresh post-off local sample before stepping up.
- **Fail-Safe `degraded` Mode & Shutdown Hook:** If local telemetry goes stale (`> 30 s` default), blocks starts/step-ups, raises an auto-clearing Home Assistant Repair, and returns the EV charger to autonomous solar mode.

## Requirements

- Home Assistant **2025.11.0** or newer.
- Existing Home Assistant sensors for solar power, house load power, and grid power (plus optional battery, cloud fallback, EV charger, water heater, pool pump, tariff, and forecast entities).

## Installation

### Home Assistant Marketplace

Requires **Home Assistant 2026.11** or newer.

1. Open **Settings** > **Marketplace** > **Add from link**.
2. Paste `https://github.com/skamoll/hass_solar_orchestrator` and install the integration.
3. Restart Home Assistant.

### Manual Installation

For Home Assistant versions earlier than 2026.11 (down to **2025.11.0**) or manual setups:

1. Copy `custom_components/hass_solar_orchestrator` into `<config>/custom_components/hass_solar_orchestrator`.
2. Restart Home Assistant.

## Configuration

1. Go to **Settings** > **Devices & Services** > **Add Integration** > **Solar Excess Orchestrator**.
2. Map your required power sensors and any optional battery, EV charger, water heater, pool pump, and notification entities.
3. Adjust thresholds, priorities, or seasonal schedules from the integration options or the **Solar Orchestrator** sidebar panel.

## Observation Mode (`observing`)

New setups start in **`observing`** (dry-run) mode. The orchestrator evaluates surplus, load budgets, target amps, and full decision explanations in `sensor.solar_excess_orchestrator_decision_summary` and the sidebar panel without actuating any relay or charger. Keep `observing` active until you confirm the decisions match your installation, then switch to **`auto_solar`** or **`auto_ev_modulated`**.

## Safety Note

- By default, the orchestrator never writes to your inverter or BMS.
- An explicit opt-in admin service (`hass_solar_orchestrator.set_sungrow_protection`) is available solely for verified Sungrow SH6.0RS + `sungrow_sh6rs` Modbus installations (raise-only Min SoC floor to 19% with preventive shedding).
- Always validate entity mappings and power signs in `observing` mode before enabling active control, and keep hardware protections configured on your inverter, EV charger, and appliances.

## License

Licensed under the [MIT License](LICENSE).
