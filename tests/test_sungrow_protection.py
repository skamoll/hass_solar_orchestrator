"""Tests for opt-in Sungrow SH6.0RS protection and emergency/grid-charge coordination."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from custom_components.hass_solar_orchestrator.const import (
    CONF_BATTERY_POWER_ENTITY,
    CONF_BATTERY_SOC_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_HEATER_POWER_ENTITY,
    CONF_HEATER_SWITCH_ENTITY,
    CONF_LOAD_POWER_ENTITY,
    CONF_SOLAR_POWER_ENTITY,
    DOMAIN,
    OperatingMode,
    TelemetrySource,
)
from custom_components.hass_solar_orchestrator.engine import (
    compute_usable_surplus_w,
    evaluate,
)
from custom_components.hass_solar_orchestrator.models import (
    EnergySnapshot,
    OrchestratorConfig,
    OrchestratorState,
)
from custom_components.hass_solar_orchestrator.sungrow import (
    SUNGROW_EMERGENCY_SYSTEM_STATE,
    SUNGROW_MAX_SOC_ENTITY,
    SUNGROW_MIN_SOC_ENTITY,
    SUNGROW_MIN_SOC_REGISTER_ADDRESS,
    SUNGROW_MIN_SOC_TARGET_RAW,
    SUNGROW_MODBUS_HUB,
    SUNGROW_MODBUS_SLAVE,
    SUNGROW_PHYSICAL_SOC_ENTITY,
    SUNGROW_SYSTEM_STATE_ENTITY,
    SUNGROW_USABLE_SOC_ENTITY,
)

T0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)


def _snap(offset_s: int = 0, **kwargs: object) -> EnergySnapshot:
    now = T0 + timedelta(seconds=offset_s)
    defaults: dict[str, object] = {
        "now": now,
        "calendar_timezone": UTC,
        "solar_power_w": 0.0,
        "load_power_w": 4000.0,
        "grid_power_w": 7400.0,
        "battery_power_w": -3400.0,
        "battery_soc": 0.0,
        "local_sample_time": now,
        "solar_sample_time": now,
        "battery_sample_time": now,
        "battery_soc_sample_time": now,
        "battery_soc_source": "modbus",
        "battery_soc_entity": SUNGROW_USABLE_SOC_ENTITY,
        "battery_configured": True,
        "telemetry_source": TelemetrySource.MODBUS,
        "heater_on": True,
        "heater_power_w": 1000.0,
        "heater_power_sample_time": now,
        "heater_temp_c": 38.0,
        "ev_connected": True,
        "ev_charging": False,
        "ev_power_w": 0.0,
        "ev_current_a": 0.0,
        "ev_min_amps_a": 6,
        "ev_mode": "FV Exclusivo",
        "ev_sample_time": now,
        "ev_paused": False,
        "ev_pause_switch_configured": True,
        "ev_pause_switch_available": True,
    }
    defaults.update(kwargs)
    return EnergySnapshot(**defaults)  # type: ignore[arg-type]


def _cfg(**kwargs: object) -> OrchestratorConfig:
    cfg = OrchestratorConfig(
        mode=OperatingMode.AUTO_EV_MODULATED,
        load_modes={"pool": "active", "heater": "active", "ev": "active"},
        contracted_power_w=4000.0,
        icp_margin_w=500.0,
        boot_grace_seconds=0,
        settling_lock_seconds=0,
        heater_enabled=True,
        pool_enabled=True,
        heater_min_on_seconds=600,
        heater_min_off_seconds=300,
        heater_hold_seconds=300,
        pool_min_on_seconds=600,
        pool_min_off_seconds=600,
        pool_hold_seconds=300,
        aux_safe_rearm_seconds=180,
        ev_min_stop_seconds=180,
        step_up_hold_seconds=30,
        settle_seconds=10,
    )
    for k, v in kwargs.items():
        setattr(cfg, k, v)
    return cfg


def test_real_case_9_9_physical_0_usable_3400w_grid_charge_sheds_termo_and_alerts() -> None:
    """Real case: 3400W battery grid charge + 3000W house + 1000W managed termo on 3500/4000 ICP."""
    cfg = _cfg()
    state = OrchestratorState(
        heater_solar_owned=True,
        heater_last_changed_at=T0 - timedelta(seconds=60),
    )
    # Even if battery SoC were above floor, battery grid charging is never counted as surplus.
    snap_high = _snap(battery_soc=50.0, solar_power_w=1000.0, grid_power_w=6400.0)
    assert compute_usable_surplus_w(snap_high, cfg) == -6400.0

    snap = _snap(
        solar_power_w=0.0,
        load_power_w=4000.0,
        grid_power_w=7400.0,
        battery_power_w=-3400.0,
        battery_soc=0.0,
        heater_on=True,
        heater_power_w=1000.0,
        sungrow_emergency=True,
    )
    plan, next_state = evaluate(snap, cfg, state)

    assert plan.battery_grid_charging is True
    assert plan.battery_grid_charge_w == 3400.0
    assert plan.sungrow_emergency is True
    assert plan.usable_surplus_w == -7400.0
    assert any(a.target == "heater" and a.action == "turn_off" for a in plan.actions)
    assert next_state.heater_solar_owned is False
    assert next_state.aux_safe_rearm_until == T0 + timedelta(seconds=180)
    # 7400 W - 1000 W (termo) = 6400 W > 3500 W limit -> insufficient shedding alert!
    insuff = [a for a in plan.alerts if a.alert_id == "battery_grid_charge_shed_insufficient"]
    assert len(insuff) == 1
    assert insuff[0].severity == "critical"
    assert insuff[0].bypass_quiet_hours is True
    assert "Sungrow emergency" in plan.decision_summary
    assert "BatGrid 3400 W" in plan.decision_summary


def test_real_case_pauses_ev_and_never_touches_manual_quarantined_or_protected() -> None:
    """EV pauses via pause switch; manual, quarantined, and protected aux are untouched."""
    cfg = _cfg(protected_loads=("pool",))
    # Heater is manual (heater_solar_owned=False, heater_comfort_owned=False), pool is protected.
    state = OrchestratorState(heater_solar_owned=False, pool_solar_owned=True)
    snap = _snap(
        solar_power_w=0.0,
        load_power_w=4000.0,
        grid_power_w=8800.0,
        battery_power_w=-3400.0,
        heater_on=True,
        heater_power_w=1000.0,
        pool_on=True,
        pool_power_w=250.0,
        ev_charging=True,
        ev_power_w=1400.0,
        ev_mode="FV+Minima",
        sungrow_emergency=True,
    )
    plan, _ = evaluate(snap, cfg, state)
    assert any(a.target == "ev_pause" and a.action == "turn_on" for a in plan.actions)
    assert not any(a.target == "heater" for a in plan.actions)
    assert not any(a.target == "pool" for a in plan.actions)
    assert any(a.alert_id == "battery_grid_charge_shed_insufficient" for a in plan.alerts)

    # Quarantined heater is also untouched even if heater_solar_owned is True.
    state_q = OrchestratorState(heater_solar_owned=True, heater_quarantined=True)
    plan_q, _ = evaluate(snap, _cfg(), state_q)
    assert not any(a.target == "heater" for a in plan_q.actions)


def test_safe_rearm_waits_after_emergency_clears_and_inhibits_increases() -> None:
    """After emergency clears, loads do not immediately re-arm during safe re-arm hold."""
    cfg = _cfg(heater_hold_seconds=0, heater_min_off_seconds=0, step_up_hold_seconds=0)
    state = OrchestratorState(heater_solar_owned=True)
    snap0 = _snap(
        0,
        ev_connected=False,
        sungrow_emergency=True,
        grid_power_w=5000.0,
        battery_power_w=-3400.0,
    )
    plan0, state = evaluate(snap0, cfg, state)
    assert any(a.target == "heater" and a.action == "turn_off" for a in plan0.actions)

    # At +60s, emergency & grid charge cleared and huge solar surplus appears; handoff clears first.
    snap1 = _snap(
        60,
        ev_connected=False,
        sungrow_emergency=False,
        grid_power_w=-3000.0,
        solar_power_w=4000.0,
        load_power_w=1000.0,
        battery_power_w=0.0,
        battery_soc=30.0,
        heater_on=False,
        heater_power_w=0.0,
    )
    plan1, state = evaluate(snap1, cfg, state)
    assert not any(a.target == "heater" and a.action == "turn_on" for a in plan1.actions)
    assert "aux_safe_rearm_holding" in plan1.reasons

    # At +190s (after 180s safe rearm expires), heater can re-arm with sustained surplus.
    snap2 = _snap(
        190,
        ev_connected=False,
        sungrow_emergency=False,
        grid_power_w=-3000.0,
        solar_power_w=4000.0,
        load_power_w=1000.0,
        battery_power_w=0.0,
        battery_soc=30.0,
        heater_on=False,
        heater_power_w=0.0,
    )
    plan2, state = evaluate(snap2, cfg, state)
    assert "heater_export_holding" in plan2.reasons

    # Next tick after hold confirmation turns heater back on safely.
    snap3 = _snap(
        200,
        ev_connected=False,
        sungrow_emergency=False,
        grid_power_w=-3000.0,
        solar_power_w=4000.0,
        load_power_w=1000.0,
        battery_power_w=0.0,
        battery_soc=30.0,
        heater_on=False,
        heater_power_w=0.0,
    )
    plan3, _ = evaluate(snap3, cfg, state)
    assert any(a.target == "heater" and a.action == "turn_on" for a in plan3.actions)


def test_respects_observing_and_manual_total_during_emergency() -> None:
    """OBSERVING and MANUAL_TOTAL emit zero physical actions even during emergency."""
    snap = _snap(sungrow_emergency=True, grid_power_w=7400.0, battery_power_w=-3400.0)
    for mode in (OperatingMode.OBSERVING, OperatingMode.MANUAL_TOTAL):
        plan, _ = evaluate(snap, _cfg(mode=mode), OrchestratorState(heater_solar_owned=True))
        assert plan.actions == ()


# --- Coordinator & HA integration tests ---


def _setup_sungrow_states(
    hass,
    now: datetime,
    *,
    min_soc: str = "10",
    max_soc: str = "100",
    usable_soc: str = "0",
    physical_soc: str = "9.9",
    system_state: str = "0",
    min_soc_age_s: int = 0,
    physical_age_s: int = 0,
    house_w: str = "4000",
    grid_w: str = "4000",
    bat_w: str = "0",
    solar_w: str = "0",
    heater_on: str = "on",
    heater_w: str = "1000",
):
    from homeassistant.core import State

    def _set(eid: str, val: str, unit: str | None = None, age_s: int = 0) -> None:
        attrs = {"unit_of_measurement": unit} if unit else {}
        ts = now - timedelta(seconds=age_s)
        st = State(eid, val, attrs, last_changed=ts, last_reported=ts, last_updated=ts)
        hass.states._states[eid] = st  # type: ignore[attr-defined]

    _set("sensor.sungrow_modbus_solar_power", solar_w, "W")
    _set("sensor.sungrow_modbus_load_power", house_w, "W")
    _set("sensor.sungrow_modbus_grid_power", grid_w, "W")
    _set("sensor.sungrow_modbus_battery_power", bat_w, "W")
    _set(SUNGROW_USABLE_SOC_ENTITY, usable_soc, "%")
    _set(SUNGROW_MIN_SOC_ENTITY, min_soc, "%", age_s=min_soc_age_s)
    _set(SUNGROW_MAX_SOC_ENTITY, max_soc, "%", age_s=min_soc_age_s)
    _set(SUNGROW_SYSTEM_STATE_ENTITY, system_state)
    _set(SUNGROW_PHYSICAL_SOC_ENTITY, physical_soc, "%", age_s=physical_age_s)
    _set("switch.termo_electrico", heater_on)
    _set("sensor.termo_power", heater_w, "W")


@pytest.mark.skipif(
    importlib.util.find_spec("homeassistant") is None,
    reason="homeassistant package not installed",
)
@pytest.mark.asyncio
async def test_sungrow_opt_in_disabled_by_default_and_persists_via_admin_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sungrow protection is opt-in (False by default), enabled via admin service & persisted."""
    from homeassistant import bootstrap, loader
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    import custom_components.hass_solar_orchestrator.coordinator as coord_mod

    now = T0
    monkeypatch.setattr(coord_mod.dt_util, "utcnow", lambda: now)
    (tmp_path / "custom_components").symlink_to(
        Path(__file__).resolve().parent.parent / "custom_components"
    )
    ha = HomeAssistant(str(tmp_path))
    ha.config.skip_pip = True
    loader.async_setup(ha)
    await bootstrap.async_from_config_dict({}, ha)
    await ha.async_start()
    ha.data[coord_mod._MODBUS_HUBS_KEY] = {"sungrow_sh6rs": object()}

    modbus_calls: list[dict] = []
    notifs: dict[str, dict] = {}
    ha.services.async_register(
        "modbus",
        "write_register",
        lambda call: modbus_calls.append(dict(call.data)),
    )
    ha.services.async_register("switch", "turn_off", lambda call: None)
    ha.services.async_register(
        "persistent_notification",
        "create",
        lambda call: notifs.__setitem__(call.data["notification_id"], dict(call.data)),
    )
    ha.services.async_register(
        "persistent_notification",
        "dismiss",
        lambda call: notifs.pop(call.data["notification_id"], None),
    )

    try:
        _setup_sungrow_states(ha, now, min_soc="10", usable_soc="0", physical_soc="9.9")
        entry = ConfigEntry(
            version=1,
            minor_version=1,
            domain=DOMAIN,
            title="Solar Orchestrator",
            data={
                CONF_SOLAR_POWER_ENTITY: "sensor.sungrow_modbus_solar_power",
                CONF_LOAD_POWER_ENTITY: "sensor.sungrow_modbus_load_power",
                CONF_GRID_POWER_ENTITY: "sensor.sungrow_modbus_grid_power",
                CONF_BATTERY_POWER_ENTITY: "sensor.sungrow_modbus_battery_power",
                CONF_BATTERY_SOC_ENTITY: SUNGROW_USABLE_SOC_ENTITY,
                CONF_HEATER_SWITCH_ENTITY: "switch.termo_electrico",
                CONF_HEATER_POWER_ENTITY: "sensor.termo_power",
            },
            options={},
            source="user",
            unique_id="sungrow_test",
            discovery_keys={},
            subentries_data=None,
        )
        await ha.config_entries.async_add(entry)
        await ha.async_block_till_done()

        coord = ha.data[DOMAIN][entry.entry_id]
        assert coord.config.sungrow_protection_enabled is False
        assert coord.data.sungrow_protection_status == "disabled"
        assert modbus_calls == []

        # Enable persistently via admin service & set active mode + verified 4000W contract.
        await ha.services.async_call(
            DOMAIN,
            "set_sungrow_protection",
            {"config_entry_id": entry.entry_id, "enabled": True},
            blocking=True,
        )
        await ha.services.async_call(
            DOMAIN,
            "save_settings",
            {
                "config_entry_id": entry.entry_id,
                "data": {"contracted_power_w": 4000, "icp_margin_w": 500},
            },
            blocking=True,
        )
        await ha.services.async_call(
            DOMAIN,
            "set_mode",
            {"config_entry_id": entry.entry_id, "mode": OperatingMode.AUTO_EV_MODULATED.value},
            blocking=True,
        )
        await ha.services.async_call(
            DOMAIN,
            "set_load_mode",
            {"config_entry_id": entry.entry_id, "load_id": "heater", "mode": "active"},
            blocking=True,
        )
        coord.runtime_state.started_at = now - timedelta(seconds=120)
        coord.runtime_state.heater_solar_owned = True
        coord.runtime_state.heater_last_changed_at = now - timedelta(seconds=120)
        await coord.async_save_state()

        # Simulate HA restart by reloading entry: opt-in stays enabled!
        assert await ha.config_entries.async_reload(entry.entry_id)
        await ha.async_block_till_done()
        coord = ha.data[DOMAIN][entry.entry_id]
        assert coord.config.sungrow_protection_enabled is True
        coord.runtime_state.started_at = now - timedelta(seconds=120)

        # Sample 1 & 2 (10s later with same last_reported does NOT advance confirm_count!)
        await coord.async_refresh()
        assert coord.data.sungrow_protection_status == "confirming"
        assert coord.data.sungrow_diagnostics["confirm_count"] == 1
        assert modbus_calls == []

        now = now + timedelta(seconds=10)
        await coord.async_refresh()
        # Deduplicated by last_reported!
        assert coord.data.sungrow_diagnostics["confirm_count"] == 1

        # Sample 2 (new 60s last_reported)
        now = now + timedelta(seconds=50)
        _setup_sungrow_states(ha, now, min_soc="10", usable_soc="0", physical_soc="9.9")
        await coord.async_refresh()
        assert coord.data.sungrow_diagnostics["confirm_count"] == 2
        assert modbus_calls == []

        # Sample 3 (new 60s last_reported) -> writes 13058 = 150!
        now = now + timedelta(seconds=60)
        _setup_sungrow_states(ha, now, min_soc="10", usable_soc="0", physical_soc="9.9")
        await coord.async_refresh()
        assert len(modbus_calls) == 1
        assert modbus_calls[0] == {
            "hub": SUNGROW_MODBUS_HUB,
            "slave": SUNGROW_MODBUS_SLAVE,
            "address": SUNGROW_MIN_SOC_REGISTER_ADDRESS,
            "value": SUNGROW_MIN_SOC_TARGET_RAW,
        }
        assert coord.data.sungrow_protection_status == "verifying"

        # Next tick with same last_reported must NOT loop!
        now = now + timedelta(seconds=10)
        await coord.async_refresh()
        assert len(modbus_calls) == 1
        assert coord.data.sungrow_protection_status == "verifying"

        # Post-write reading arrives: Min SoC = 15, battery triggers 3400W grid charge!
        now = now + timedelta(seconds=50)
        _setup_sungrow_states(
            ha,
            now,
            min_soc="15",
            usable_soc="0",
            physical_soc="9.9",
            system_state=str(SUNGROW_EMERGENCY_SYSTEM_STATE),
            bat_w="-3400",
            grid_w="7400",
            house_w="4000",
            heater_on="on",
            heater_w="1000",
        )
        await coord.async_refresh()
        assert coord.data.sungrow_protection_status == "ok"
        assert coord.data.battery_grid_charging is True
        assert coord.data.sungrow_emergency is True
        # Physical SoC (9.9%) stays separate from usable SoC (0%) and triggers low alert.
        assert coord.data.battery_soc_used == 0.0
        assert coord.data.sungrow_diagnostics["physical_soc"] == 9.9
        assert any(a.alert_id == "sungrow_physical_soc_low" for a in coord.data.alerts)
        assert any(a.alert_id == "battery_grid_charge_shed_insufficient" for a in coord.data.alerts)
        # Diagnostic sensors exposed in HA state machine.
        diag_st = ha.states.get("sensor.solar_excess_orchestrator_sungrow_protection_status")
        assert diag_st is not None and diag_st.state == "ok"
        emg_st = ha.states.get(
            "binary_sensor.solar_excess_orchestrator_battery_emergency_or_grid_charge"
        )
        assert emg_st is not None and emg_st.state == "on"
        # Persistent notifications created for change, low physical SoC, and insufficient shedding.
        assert f"{DOMAIN}_sungrow_min_soc_change_{entry.entry_id}" in notifs
        assert f"{DOMAIN}_sungrow_physical_low_{entry.entry_id}" in notifs
        assert f"{DOMAIN}_shed_insufficient_{entry.entry_id}" in notifs
    finally:
        await ha.async_stop()


@pytest.mark.skipif(
    importlib.util.find_spec("homeassistant") is None,
    reason="homeassistant package not installed",
)
@pytest.mark.asyncio
async def test_sungrow_failures_limits_persisted_across_restart_and_never_lowers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify failures, verify timeout, persisted retry cap across restart, and >=15% guard."""
    from homeassistant import bootstrap, loader
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    import custom_components.hass_solar_orchestrator.coordinator as coord_mod

    now = T0
    monkeypatch.setattr(coord_mod.dt_util, "utcnow", lambda: now)
    (tmp_path / "custom_components").symlink_to(
        Path(__file__).resolve().parent.parent / "custom_components"
    )
    ha = HomeAssistant(str(tmp_path))
    ha.config.skip_pip = True
    loader.async_setup(ha)
    await bootstrap.async_from_config_dict({}, ha)
    await ha.async_start()
    ha.data[coord_mod._MODBUS_HUBS_KEY] = {"sungrow_sh6rs": object()}

    fail_writes = True
    modbus_calls: list[dict] = []

    def _mock_write(call) -> None:
        modbus_calls.append(dict(call.data))
        if fail_writes:
            raise RuntimeError("modbus timeout")

    ha.services.async_register("modbus", "write_register", _mock_write)

    try:
        _setup_sungrow_states(ha, now, min_soc="20", usable_soc="50", physical_soc="60")
        entry = ConfigEntry(
            version=1,
            minor_version=1,
            domain=DOMAIN,
            title="Solar Orchestrator",
            data={
                CONF_SOLAR_POWER_ENTITY: "sensor.sungrow_modbus_solar_power",
                CONF_LOAD_POWER_ENTITY: "sensor.sungrow_modbus_load_power",
                CONF_GRID_POWER_ENTITY: "sensor.sungrow_modbus_grid_power",
                CONF_BATTERY_POWER_ENTITY: "sensor.sungrow_modbus_battery_power",
                CONF_BATTERY_SOC_ENTITY: SUNGROW_USABLE_SOC_ENTITY,
            },
            options={},
            source="user",
            unique_id="sungrow_fail_test",
            discovery_keys={},
            subentries_data=None,
        )
        await ha.config_entries.async_add(entry)
        await ha.async_block_till_done()

        await ha.services.async_call(
            DOMAIN,
            "set_sungrow_protection",
            {"config_entry_id": entry.entry_id, "enabled": True},
            blocking=True,
        )
        await ha.services.async_call(
            DOMAIN,
            "set_mode",
            {"config_entry_id": entry.entry_id, "mode": OperatingMode.AUTO_SOLAR.value},
            blocking=True,
        )
        coord = ha.data[DOMAIN][entry.entry_id]
        coord.runtime_state.started_at = now - timedelta(seconds=120)

        # Min SoC = 20% -> NEVER lowers!
        for _ in range(3):
            now = now + timedelta(seconds=60)
            _setup_sungrow_states(ha, now, min_soc="20", usable_soc="50", physical_soc="60")
            await coord.async_refresh()
        assert modbus_calls == []
        assert coord.data.sungrow_protection_status == "ok"

        # Stale last_reported (200s > 180s) -> sensor_invalid, no write.
        now = now + timedelta(seconds=60)
        _setup_sungrow_states(
            ha, now, min_soc="10", min_soc_age_s=200, usable_soc="50", physical_soc="60"
        )
        await coord.async_refresh()
        assert coord.data.sungrow_protection_status == "sensor_invalid"
        assert modbus_calls == []

        # Out-of-range max_soc < 15% -> range_blocked, no write.
        now = now + timedelta(seconds=60)
        _setup_sungrow_states(
            ha, now, min_soc="10", max_soc="12", usable_soc="50", physical_soc="60"
        )
        await coord.async_refresh()
        assert coord.data.sungrow_protection_status == "range_blocked"
        assert modbus_calls == []

        # Trigger 3 consecutive failures: 1 write error, 1 post-write read <15%, 1 verify timeout.
        for attempt in range(3):
            if attempt >= 1:
                fail_writes = False
            for _ in range(3):
                now = now + timedelta(seconds=60)
                _setup_sungrow_states(
                    ha, now, min_soc="10", max_soc="100", usable_soc="50", physical_soc="60"
                )
                await coord.async_refresh()
            if attempt == 1:
                # Post-write reading arrives but min_soc stayed 10% (<15%) -> verify_failed!
                now = now + timedelta(seconds=60)
                _setup_sungrow_states(
                    ha, now, min_soc="10", max_soc="100", usable_soc="50", physical_soc="60"
                )
                await coord.async_refresh()
            elif attempt == 2:
                # Write succeeded, now advance >150s without new min_soc report -> verify timeout!
                now = now + timedelta(seconds=160)
                _setup_sungrow_states(
                    ha,
                    now,
                    min_soc="10",
                    min_soc_age_s=160,
                    max_soc="100",
                    usable_soc="50",
                    physical_soc="60",
                )
                await coord.async_refresh()
            # Advance past 300s cooldown before next attempt
            now = now + timedelta(seconds=310)

        assert len(modbus_calls) == 3
        now = now + timedelta(seconds=60)
        _setup_sungrow_states(
            ha, now, min_soc="10", max_soc="100", usable_soc="50", physical_soc="60"
        )
        await coord.async_refresh()
        assert coord.data.sungrow_protection_status == "locked_out"
        await coord.async_save_state()

        # Simulate HA restart -> locked_out & attempts persisted, ZERO new writes!
        assert await ha.config_entries.async_reload(entry.entry_id)
        await ha.async_block_till_done()
        coord = ha.data[DOMAIN][entry.entry_id]
        coord.runtime_state.started_at = now - timedelta(seconds=120)
        for _ in range(4):
            now = now + timedelta(seconds=60)
            _setup_sungrow_states(
                ha, now, min_soc="10", max_soc="100", usable_soc="50", physical_soc="60"
            )
            await coord.async_refresh()
        assert len(modbus_calls) == 3
        assert coord.data.sungrow_protection_status == "locked_out"
        assert any(a.alert_id == "sungrow_protection_failure" for a in coord.data.alerts)
    finally:
        await ha.async_stop()


@pytest.mark.skipif(
    importlib.util.find_spec("homeassistant") is None,
    reason="homeassistant package not installed",
)
@pytest.mark.asyncio
async def test_sungrow_rejects_unverified_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rejects Modbus writes if configured entities or device type do not match verified SH6.0RS."""
    from homeassistant import bootstrap, loader
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant, State

    import custom_components.hass_solar_orchestrator.coordinator as coord_mod

    now = T0
    monkeypatch.setattr(coord_mod.dt_util, "utcnow", lambda: now)
    (tmp_path / "custom_components").symlink_to(
        Path(__file__).resolve().parent.parent / "custom_components"
    )
    ha = HomeAssistant(str(tmp_path))
    ha.config.skip_pip = True
    loader.async_setup(ha)
    await bootstrap.async_from_config_dict({}, ha)
    await ha.async_start()

    modbus_calls: list[dict] = []
    ha.services.async_register(
        "modbus", "write_register", lambda call: modbus_calls.append(dict(call.data))
    )

    try:
        _setup_sungrow_states(ha, now, min_soc="10", usable_soc="0", physical_soc="9.9")
        # Wrong inverter model!
        ha.states._states["sensor.sungrow_modbus_device_type"] = State(  # type: ignore[attr-defined]
            "sensor.sungrow_modbus_device_type",
            "SH10RT",
            {},
            last_changed=now,
            last_reported=now,
            last_updated=now,
        )
        entry = ConfigEntry(
            version=1,
            minor_version=1,
            domain=DOMAIN,
            title="Solar Orchestrator",
            data={
                CONF_SOLAR_POWER_ENTITY: "sensor.sungrow_modbus_solar_power",
                CONF_LOAD_POWER_ENTITY: "sensor.sungrow_modbus_load_power",
                CONF_GRID_POWER_ENTITY: "sensor.sungrow_modbus_grid_power",
                CONF_BATTERY_POWER_ENTITY: "sensor.sungrow_modbus_battery_power",
                CONF_BATTERY_SOC_ENTITY: SUNGROW_USABLE_SOC_ENTITY,
            },
            options={},
            source="user",
            unique_id="sungrow_unverified",
            discovery_keys={},
            subentries_data=None,
        )
        await ha.config_entries.async_add(entry)
        await ha.async_block_till_done()
        await ha.services.async_call(
            DOMAIN,
            "set_sungrow_protection",
            {"config_entry_id": entry.entry_id, "enabled": True},
            blocking=True,
        )
        await ha.services.async_call(
            DOMAIN,
            "set_mode",
            {"config_entry_id": entry.entry_id, "mode": OperatingMode.AUTO_SOLAR.value},
            blocking=True,
        )
        coord = ha.data[DOMAIN][entry.entry_id]
        coord.runtime_state.started_at = now - timedelta(seconds=120)
        for _ in range(3):
            now = now + timedelta(seconds=60)
            _setup_sungrow_states(ha, now, min_soc="10", usable_soc="0", physical_soc="9.9")
            await coord.async_refresh()
        assert modbus_calls == []
        assert coord.data.sungrow_protection_status == "unverified"
        assert any(a.alert_id == "sungrow_protection_failure" for a in coord.data.alerts)
    finally:
        await ha.async_stop()


def test_sungrow_state_machine_respects_modes_degraded_boot_and_cloud_separation() -> None:
    """Pure Sungrow state machine respects passive/degraded/boot modes and cloud hysteresis."""
    from custom_components.hass_solar_orchestrator.sungrow import (
        SungrowProtectionState,
        SungrowSensorReading,
        SungrowSnapshot,
        evaluate_sungrow_protection,
    )

    def _mk_snap(offset_s: int, min_val: float = 10.0, phys_val: float | None = 9.9):
        ts = T0 + timedelta(seconds=offset_s)
        return SungrowSnapshot(
            verified_installation=True,
            verify_reason="ok",
            min_soc=SungrowSensorReading(SUNGROW_MIN_SOC_ENTITY, min_val, ts, True, "ok"),
            max_soc=SungrowSensorReading(SUNGROW_MAX_SOC_ENTITY, 100.0, ts, True, "ok"),
            usable_soc=SungrowSensorReading(SUNGROW_USABLE_SOC_ENTITY, 0.0, ts, True, "ok"),
            system_state=SungrowSensorReading(SUNGROW_SYSTEM_STATE_ENTITY, 0.0, ts, True, "ok"),
            physical_soc=SungrowSensorReading(
                SUNGROW_PHYSICAL_SOC_ENTITY,
                phys_val,
                ts if phys_val is not None else None,
                phys_val is not None,
                "ok" if phys_val is not None else "stale",
            ),
            emergency=False,
        )

    st = SungrowProtectionState()
    # Passive/boot/degraded modes never write and keep confirm_count reset.
    for kwargs in (
        {"effective_mode": OperatingMode.OBSERVING, "in_boot_grace": False, "degraded": False},
        {"effective_mode": OperatingMode.MANUAL_TOTAL, "in_boot_grace": False, "degraded": False},
        {"effective_mode": OperatingMode.AUTO_SOLAR, "in_boot_grace": True, "degraded": False},
        {"effective_mode": OperatingMode.AUTO_SOLAR, "in_boot_grace": False, "degraded": True},
    ):
        out = evaluate_sungrow_protection(
            enabled=True,
            snap=_mk_snap(10),
            state=st,
            now=T0 + timedelta(seconds=10),
            **kwargs,
        )
        assert out.should_write is False
        assert st.confirm_count == 0
        # Physical low alert still tracked from fresh cloud reading (9.9% < 12%).
        assert out.physical_low_active is True

    # Stale cloud sensor does not block Modbus confirmation; recovery >= 14.5% clears low flag.
    out_stale_cloud = evaluate_sungrow_protection(
        enabled=True,
        snap=_mk_snap(20, min_val=10.0, phys_val=None),
        state=st,
        now=T0 + timedelta(seconds=20),
        effective_mode=OperatingMode.AUTO_SOLAR,
        in_boot_grace=False,
        degraded=False,
    )
    assert out_stale_cloud.status == "confirming"
    assert st.confirm_count == 1

    out_recovered = evaluate_sungrow_protection(
        enabled=True,
        snap=_mk_snap(80, min_val=15.0, phys_val=15.0),
        state=st,
        now=T0 + timedelta(seconds=80),
        effective_mode=OperatingMode.AUTO_SOLAR,
        in_boot_grace=False,
        degraded=False,
    )
    assert out_recovered.status == "ok"
    assert out_recovered.physical_low_active is False
