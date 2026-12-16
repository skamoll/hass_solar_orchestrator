# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Configurable optional EV session pause switch (`ev_pause_switch_entity`, `on` = paused) in Config Flow / Reconfigure, coordinator, conflict detection, and diagnostics, with zero hardcoded entity IDs.
- True EV session pause at `<= ev_battery_soc_floor` in both `auto_solar` and `auto_ev_modulated` when the charger keeps drawing while the battery discharges (sustained or above shed threshold, including `FV Exclusivo`) or when modulated minimum (`ev_min_amps`) still sees a deficit, while preserving stable solar charging.
- Safe resume of orchestrator-owned pauses only (`ev_pause_owned`), gated by `ev_min_stop_seconds`, fresh telemetry, zero battery discharge, ICP headroom, and sustained net solar margin; never lifts manual pauses, and forgets pause ownership, confirmation, and session timers on EV disconnect (in any mode) or manual switch change while preserving ownership across mode switches during the same connected session.
- Readback confirmation for pause/resume and explicit alerts when the EV fails to stop (`ev_pause_not_stopped`), fails to resume (`ev_resume_failed`), or no pause switch is configured/available (`ev_pause_actuator_missing`).

## [0.6.8] - 2026-12-13

### Fixed
- Water heater no longer goes into quarantine when its mechanical thermostat has already cut off: ON at ~0 W with fresh water temperature within 1.5 °C of the learned cut-off is treated as thermostat idle at any time, not only before a comfort window.
- A heater switch that is briefly `unavailable` (plug reconnecting) no longer counts as an off/on, so it no longer erases the memory of the heating cycle that just ran.

### Added
- Repair issue asking for the real contracted power while the placeholder default (5750 W) is still in use; it clears as soon as the value is saved from the panel.

### Changed
- README and panel help: `house_soc_floor` only gates reclaiming battery-charging power as surplus. It never protects discharge (that reserve is set in the inverter) and uses the scale of the configured SoC entity.

## [0.6.2] - 2026-11-30

### Added
- Panel: visible weekly grid of the hot-water schedule (Mon–Sun × 24 h, blocks with their temperature, today and current time highlighted) in the heater plan card; click it to open Home Assistant's schedule editor.

## [0.6.1] - 2026-11-30

### Changed
- Shower times are shown grouped: the same time and temperature on several days are merged (`07:00, LX 19:00@45, 20:00` instead of one entry per day).

## [0.6.0] - 2026-11-30

### Added
- **Visual weekly schedule for hot water** using Home Assistant's native Schedule helper (Settings → Helpers → Schedule), reusable by any automation: each block means "hot water from this time on that weekday"; an optional block datum `temperatura: 45` sets its own temperature. Read via `schedule.get_schedule` every 5 min and on settings change. New setting `heater_comfort_schedule`; when empty, the text shower times are used.
- Panel: schedule field with an "✏️ Editar semana" button that opens HA's visual week editor; the plan card shows where the shower times come from.

## [0.5.3] - 2026-11-30

### Fixed
- Hot-water guarantee no longer relies on forecast sun: grid backup is planned as if the sun failed, placed after the last forecast solar step before each shower time (so the sun still gets its chance; the engine only heats from grid while the water is below target). Windows are "met" only if guaranteed without sun; the shown temperature still includes expected sun.
- Replan immediately after settings change and after a plan without data (e.g. first tick after a restart).

## [0.5.2] - 2026-11-30

### Fixed
- Conflict detection no longer blocks a load because of automations that merely mention it (notifications, audits, or conditions such as "only if the heater is off"). Only enabled automations whose service calls target an entity the orchestrator controls for that load (heater/pool switch, EV mode/current) count; automations without raw config are treated conservatively. Name patterns remain as fallback.

## [0.5.1] - 2026-11-30

### Added
- Comfort times can be limited to weekdays and carry their own temperature: `07:00, 20:00, LX 17:00@45` (days L M X J V S D; `@45` = 45 °C). Grid heating stops at the highest pending need.

## [0.5.0] - 2026-12-01

### Added
- **Hot-water comfort guarantee (the orchestrator decides when the water heater runs):** a learned thermal model of the heater (`heater_planner.py`: power, kWh/°C, standby loss UA, thermostat cut-off, ambient and hourly hot-water demand, persisted) plans 24 h in 15-min steps so the water is at least the comfort temperature at every configured shower time: free solar surplus first (filling up to the solar target as thermal storage), then grid heating in the cheapest and latest steps, within the ICP limit.
  - Engine: new comfort directive (`heater_comfort_heat_now`) turns the heater on from the grid only when requested and safe (ICP headroom, blocked/quarantine/external override, min-off time, load mode); comfort heating is not shed for grid import or pre-empted by other solar loads, but ICP overload still cuts it.
  - Fail-safes: no directive without a fresh plan and a water temperature reported in the last 30 min; a comfort run ends when the appliance thermostat cuts, and is capped at 4 h with an alert and a 2 h lockout.
  - Settings (panel → Configuración → Agua caliente garantizada): enable, shower times (`07:00,20:00`), minimum temperature.
  - Panel card "Plan del termo" (predicted water temperature per hour, solar/grid heating, expected draws, price strip, shower times, learned model) and sensors `heater_comfort_plan` and `heater_next_comfort_temp`.
- Study of the Junkers Elacell Excellence ES 120-5E with 30 days of real data: `docs/termo-junkers-elacell-es120-5e.md`.

## [0.4.2] - 2026-11-30

### Fixed
- Options form could not be saved: the "solar production falling threshold" selector required a minimum of 10 W/min while its default and documented "disabled" value is 0. A regression test now checks that every default in the options form passes its own selector.

## [0.4.1] - 2026-11-30

### Added
- **Zero-config hourly PV forecast for the planner:** reads the same hourly forecast as the Energy dashboard from any loaded Forecast.Solar, Solcast or Open-Meteo Solar Forecast entry (`energy.async_get_solar_forecast`), summing roof planes. Used when the configured forecast sensors expose no hourly attributes (e.g. core Forecast.Solar).
- **Hourly prices from the 2.0TD schedule:** with `tariff_mode = manual_20td`, every planned hour gets its P1/P2/P3 price, so grid top-up lands in the cheapest periods without a price sensor.

## [0.4.0] - 2026-11-30

### Added
- **EV grid assist:** bridges short solar dips with bounded grid power to stop charge/no-charge cycling.
- **Hourly EV plan (shadow mode, read-only):** new `planner.py` builds a 24 h, explainable plan to reach the EV target SoC by the target time — free solar first (respecting the charger minimum current), then the cheapest grid hours within the ICP limit. It never actuates.
  - Parses hourly PV forecasts (Solcast `detailedHourly`/`detailedForecast`, Open-Meteo/Forecast.Solar `wh_period`/`watts`) and hourly prices (PVPC `price_XXh`, Nord Pool `raw_today`/`raw_tomorrow`, generic lists) with unit normalization (€/kWh, c€/kWh, €/MWh) and DST-safe hour grids.
  - Learns the house base load per hour of day and scores each closed hour (planned vs. real EV energy, forecast vs. real PV) to report shadow accuracy; both persist across restarts.
  - New sensors `ev_hourly_plan` (diagnostic) and `ev_plan_grid_energy`; new options `ev_battery_kwh` and `solar_hourly_forecast_entities`.
- **Panel:** "Plan del VE · próximas horas" timeline card (solar/grid EV energy per hour, PV forecast, price strip, KPIs and shadow accuracy), plus refreshed panel visuals and assets.

## [0.3.2] - 2026-11-26

### Fixed
- Live energy flow (`V3-M11`): battery and grid lines now animate according to the power sign (grid import flows Red→Casa, battery charging flows Casa→Bat) instead of always showing discharge/export.
- Panel JS cache-buster is now the file's content hash instead of a fixed version string, so browsers reload the panel after every frontend change.

### Changed
- Every push to `main` now publishes a GitHub release automatically (auto-bumping the patch version when the current one is already released), so HACS offers each change as an update.

## [0.3.1] - 2026-11-25

### Added
- **Daily & Monthly Grid Economics (`EUR`):**
  - Integrated `grid_import_cost_today_eur`, `grid_export_revenue_today_eur`, and `net_cost_today_eur` (plus monthly totals) from `grid_power_w` and active tariff/export compensation in `engine.py`, persisted across restarts in `coordinator.py`.
  - Exposed 3 new monetary sensors (`grid_import_cost_today`, `grid_export_revenue_today`, `net_cost_today`) with EN/ES translations.
  - Added daily/monthly import cost, export revenue, and net cost rows to the `Solar Orchestrator` sidebar panel.

## [0.3.0] - 2026-11-23

### Added
- **Smart Water Heater (`1054 W` Real Calibration, Thermostat Idle & Real Shower Pattern):**
  - Corrected default water heater nominal power from `2000 W` to `1054 W` (`DEFAULT_HEATER_START_EXPORT_W = 1150 W`).
  - Mechanical thermostat cut detection (`>800 W` observed then `<100 W` fresh for `300 s` → `heater_thermostat_idle`) releases `1054 W` without triggering false quarantine (`unavailable`/`unknown`/stale never coerced to `0 W`).
  - Real shower pattern detector (`V3-M02`): triggers via flow `>= 2.5 L/min` (`45 s`), volume spike `>= 2 L` (`60 s`), or abrupt drop `ΔT <= -1.5 °C` (`10 min`) → blocks optimization `turn_off` for `15 min` post-flow (hard capped at `90 min`, persisted across restarts, never overrides electrical/ICP safety cuts).
  - One-touch `+ Ducha extra hoy` (`extra_shower_today`) expiring at local midnight.
- **Concurrent Surplus Sharing, Multi-Day Forecast & Proactive BYD/Climate:**
  - Simultaneous load sharing (`V3-M06`): Pool (`250 W`) + Heater (`1054 W`) + EV (`>= 6 A`) share surplus instead of rigid mutexes, stepping down EV amps first on deficit.
  - 3–5 day `weather.get_forecasts` daily integration (`30 min` cache) with `storm_alert` (`⛈️ Temporal en camino`) + enriched `climate.aire_comedor` solar advice (`800/500 W` hysteresis).
  - Unplugged BYD solar surplus alert (`zone.home >= 10 min`, `trydan_conectado == off`, surplus `>= 1400 W`, SoC `< 85%`) with 1-tap `Silenciar hoy` (`mute_ev_nag_today`).
  - Cloud-bridging leaky bucket (`0.2 kWh / 5 min / 0.5 kWh day`) tracked passively in `observing` metrics.
- **Granular Per-Load Activation, HA Conflict Interlock & Zero-Focus-Loss UX/UI:**
  - Independent `observing`/`active` toggles per load (`pool`, `heater`, `ev`) with automatic HA automation conflict detection (`detect_conflicts`).
  - 1-click HA Entity Auto-Discovery (`hass_solar_orchestrator/entities_scan`) with live ✅/⚠️ validation.
  - Refactored `solar-orchestrator-panel.js` with single-mount Shadow DOM + `requestAnimationFrame` surgical DOM patching (never loses input focus, scroll, or slider edits), animated CSS/SVG energy flow (`prefers-reduced-motion` safe), `fmtW()`, and filterable Blackbox with `×N` collapse + JSON export.

## [0.2.0] - 2026-11-23

### Added
- **Dedicated Home Assistant Sidebar Panel (`Solar Orchestrator`)**: Zero-build native Web Component (`frontend/solar-orchestrator-panel.js`) registered via `panel_custom` with two tabs: **Estado General** (visual live energy flow, "¿Qué pasa ahora?", ICP headroom bar, EV commitment/boost card, flex load radar, honest savings, local rotating Blackbox) and **Configuración** (1-touch profiles with impact preview, priority matrix with Casa locked #1, tariff/contracted power manager, live polarity/unit verifier, progressive disclosure advanced options).
- **10-Round Consejo de Sabios Unanimous Safety & Control**:
  - `Manual total` mode with auto-expiry strictly returning to `observing` (Modo Sombra) + persistent notification (`D1`).
  - Immutable anti-cut Denylist (`is_forbidden_entity` / `SecurityDenylistViolation`) + serialized executor with immediate queue purge on entering `observing`/`manual_total`.
  - Virtual power reservation (`virtual_power_reservation`) & `settling_lock` cooldown preventing double-dispatch on slow polling sensors.
  - `unavailable`/`unknown` telemetry never coerced to `0`, triggering `DEGRADED`/`SAFE_HOLD` and rendering `"—"` in UI.
  - WebSocket API (`hass_solar_orchestrator/snapshot`, `hass_solar_orchestrator/validate_entity`) and 8 native services (`services.yaml`).
  - New sensors (`traffic_light`, `icp_headroom`, `estimated_savings_today`) and acceptance test suite `tests/test_consejo_consensus.py` (`CA-1..CA-5`).

## [0.1.0] - 2026-11-23

### Added
- Pure Python deterministic orchestration engine (`engine.py` + `models.py`) with zero Home Assistant dependencies and unit test suite (`tests/test_engine.py`).
- Native Home Assistant integration (`ConfigFlow`, `OptionsFlow`, `Reconfigure`, persistent storage, `Repairs`, and bilingual `en`/`es` UI).
- Operating modes (`observing`, `auto_solar`, `auto_ev_modulated`, `force_ev`, `house_priority`, `paused`), live setpoints (`number`), load toggles (`switch`), and explanatory diagnostics (`sensor` + `binary_sensor`).
