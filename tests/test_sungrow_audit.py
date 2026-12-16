"""Audit regression tests for Sungrow SH6.0RS protection (dev4 fixes)."""

from __future__ import annotations

import importlib.util
import socket
from collections import UserDict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.hass_solar_orchestrator.const import (
    CONF_BATTERY_POWER_ENTITY,
    CONF_BATTERY_SOC_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_LOAD_POWER_ENTITY,
    CONF_SOLAR_POWER_ENTITY,
    DOMAIN,
    OperatingMode,
    SafetyState,
    TelemetrySource,
)
from custom_components.hass_solar_orchestrator.models import DispatchPlan
from custom_components.hass_solar_orchestrator.sungrow import (
    SUNGROW_MAX_SOC_ENTITY,
    SUNGROW_MIN_SOC_ENTITY,
    SUNGROW_MIN_SOC_REGISTER_ADDRESS,
    SUNGROW_MIN_SOC_TARGET_RAW,
    SUNGROW_MODBUS_HUB,
    SUNGROW_MODBUS_SLAVE,
    SUNGROW_PHYSICAL_SOC_ENTITY,
    SUNGROW_SYSTEM_STATE_ENTITY,
    SUNGROW_USABLE_SOC_ENTITY,
    SungrowProtectionState,
    SungrowSensorReading,
    SungrowSnapshot,
    evaluate_sungrow_protection,
    verify_sungrow_installation,
)

T0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)


def _mk_sungrow_snap(
    offset_s: int,
    *,
    min_val: float = 10.0,
    max_val: float = 100.0,
    verified: bool = True,
    verify_reason: str = "ok",
    min_valid: bool = True,
) -> SungrowSnapshot:
    ts = T0 + timedelta(seconds=offset_s)
    return SungrowSnapshot(
        verified_installation=verified,
        verify_reason=verify_reason,
        min_soc=SungrowSensorReading(
            SUNGROW_MIN_SOC_ENTITY,
            min_val if min_valid else None,
            ts if min_valid else None,
            min_valid,
            "ok" if min_valid else "stale",
        ),
        max_soc=SungrowSensorReading(SUNGROW_MAX_SOC_ENTITY, max_val, ts, True, "ok"),
        usable_soc=SungrowSensorReading(SUNGROW_USABLE_SOC_ENTITY, 50.0, ts, True, "ok"),
        system_state=SungrowSensorReading(SUNGROW_SYSTEM_STATE_ENTITY, 0.0, ts, True, "ok"),
        physical_soc=SungrowSensorReading(SUNGROW_PHYSICAL_SOC_ENTITY, 50.0, ts, True, "ok"),
        emergency=False,
    )


def _sungrow_entry_data() -> dict[str, str]:
    return {
        CONF_SOLAR_POWER_ENTITY: "sensor.sungrow_modbus_solar_power",
        CONF_LOAD_POWER_ENTITY: "sensor.sungrow_modbus_load_power",
        CONF_GRID_POWER_ENTITY: "sensor.sungrow_modbus_grid_power",
        CONF_BATTERY_POWER_ENTITY: "sensor.sungrow_modbus_battery_power",
        CONF_BATTERY_SOC_ENTITY: SUNGROW_USABLE_SOC_ENTITY,
    }


def _mk_dispatch_plan(
    *,
    effective_mode: OperatingMode = OperatingMode.AUTO_SOLAR,
    safety_state: SafetyState = SafetyState.NORMAL,
    degraded: bool = False,
) -> DispatchPlan:
    return DispatchPlan(
        effective_mode=effective_mode,
        degraded=degraded,
        telemetry_source=TelemetrySource.MODBUS,
        usable_surplus_w=0.0,
        ev_budget_w=0.0,
        recommended_ev_amps=6,
        recommended_heater_on=False,
        recommended_pool_on=False,
        decision_summary="test",
        safety_state=safety_state,
    )


def _make_mock_coordinator(monkeypatch: pytest.MonkeyPatch, now_ref: list[datetime]):
    import custom_components.hass_solar_orchestrator.coordinator as coord_mod

    monkeypatch.setattr(coord_mod.dt_util, "utcnow", lambda: now_ref[0])
    monkeypatch.setattr(coord_mod, "Store", MagicMock())
    monkeypatch.setattr(
        coord_mod.DataUpdateCoordinator,
        "__init__",
        lambda self, hass, *args, **kwargs: setattr(self, "hass", hass),
    )

    hass = MagicMock()
    states: dict[str, Any] = {}
    hass.states.get.side_effect = states.get
    hass.states.async_all.return_value = []
    hass.services.has_service.side_effect = lambda d, s: (d, s) == ("modbus", "write_register")

    modbus_calls: list[dict[str, Any]] = []
    notif_calls: list[tuple[str, dict[str, Any]]] = []

    async def _async_call(domain: str, service: str, data: dict[str, Any], **kwargs: Any) -> None:
        if (domain, service) == ("modbus", "write_register"):
            modbus_calls.append(dict(data))
        elif domain == "persistent_notification":
            notif_calls.append((service, dict(data)))

    hass.services.async_call = AsyncMock(side_effect=_async_call)
    hass.data = {coord_mod._MODBUS_HUBS_KEY: {SUNGROW_MODBUS_HUB: object()}}

    entry = SimpleNamespace(entry_id="audit_entry", data=_sungrow_entry_data(), options={})
    coord = coord_mod.SolarOrchestratorCoordinator(hass, entry)
    coord._store = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    coord.config.boot_grace_seconds = 0
    coord.config.mode = OperatingMode.AUTO_SOLAR
    coord.config.sungrow_protection_enabled = True
    coord.runtime_state.started_at = now_ref[0] - timedelta(seconds=120)

    def set_sungrow(
        *,
        min_soc: str = "10",
        max_soc: str = "100",
        usable_soc: str = "50",
        physical_soc: str = "50",
        system_state: str = "0",
        age_s: int = 0,
    ) -> None:
        ts = now_ref[0] - timedelta(seconds=age_s)
        for eid, val, unit in (
            ("sensor.sungrow_modbus_solar_power", "2000", "W"),
            ("sensor.sungrow_modbus_load_power", "800", "W"),
            ("sensor.sungrow_modbus_grid_power", "-1200", "W"),
            ("sensor.sungrow_modbus_battery_power", "0", "W"),
            (SUNGROW_USABLE_SOC_ENTITY, usable_soc, "%"),
            (SUNGROW_MIN_SOC_ENTITY, min_soc, "%"),
            (SUNGROW_MAX_SOC_ENTITY, max_soc, "%"),
            (SUNGROW_SYSTEM_STATE_ENTITY, system_state, None),
            (SUNGROW_PHYSICAL_SOC_ENTITY, physical_soc, "%"),
        ):
            attrs = {"unit_of_measurement": unit} if unit else {}
            states[eid] = SimpleNamespace(
                state=val,
                attributes=attrs,
                last_changed=ts,
                last_reported=ts,
                last_updated=ts,
            )

    return coord, hass, set_sungrow, modbus_calls, notif_calls


# --- 1. Mode PAUSED and SafetyState != NORMAL block writes ---


def test_pure_state_machine_blocks_paused_and_non_normal_safety_states() -> None:
    """PAUSED and any SafetyState != NORMAL must block writes and reset confirmation."""
    for mode in (OperatingMode.OBSERVING, OperatingMode.MANUAL_TOTAL, OperatingMode.PAUSED):
        st = SungrowProtectionState(confirm_count=2, last_confirm_reported_at=T0)
        out = evaluate_sungrow_protection(
            enabled=True,
            snap=_mk_sungrow_snap(10, min_val=10.0),
            state=st,
            now=T0 + timedelta(seconds=10),
            effective_mode=mode,
            in_boot_grace=False,
            degraded=False,
            safety_state=SafetyState.NORMAL,
        )
        assert out.should_write is False
        assert out.status == "paused_by_mode"
        assert st.confirm_count == 0
        assert st.last_confirm_reported_at is None

    for safety in (
        SafetyState.BOOT_GRACE,
        SafetyState.OBSERVING,
        SafetyState.MANUAL_TOTAL,
        SafetyState.DEGRADED,
        SafetyState.SAFE_HOLD,
    ):
        st = SungrowProtectionState(confirm_count=2, last_confirm_reported_at=T0)
        out = evaluate_sungrow_protection(
            enabled=True,
            snap=_mk_sungrow_snap(10, min_val=10.0),
            state=st,
            now=T0 + timedelta(seconds=10),
            effective_mode=OperatingMode.AUTO_SOLAR,
            in_boot_grace=(safety == SafetyState.BOOT_GRACE),
            degraded=(safety == SafetyState.DEGRADED),
            safety_state=safety,
        )
        assert out.should_write is False
        assert st.confirm_count == 0
        assert st.last_confirm_reported_at is None


@pytest.mark.skipif(
    importlib.util.find_spec("homeassistant") is None,
    reason="homeassistant package not installed",
)
@pytest.mark.asyncio
async def test_coordinator_blocks_write_in_paused_and_safe_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Coordinator never dispatches Modbus write in PAUSED or non-NORMAL safety_state."""
    now_ref = [T0]
    coord, _hass, set_sungrow, modbus_calls, _notifs = _make_mock_coordinator(monkeypatch, now_ref)

    # First test PAUSED via full _async_update_data across 4 distinct increasing samples.
    coord.config.mode = OperatingMode.PAUSED
    for _ in range(4):
        now_ref[0] += timedelta(seconds=60)
        set_sungrow(min_soc="10")
        plan = await coord._async_update_data()
        assert plan.sungrow_protection_status == "paused_by_mode"
    assert modbus_calls == []

    # Now switch to AUTO_SOLAR, but inject SafetyState.SAFE_HOLD directly into step.
    coord.config.mode = OperatingMode.AUTO_SOLAR
    for _ in range(4):
        now_ref[0] += timedelta(seconds=60)
        set_sungrow(min_soc="10")
        snap = coord._build_snapshot()
        plan = _mk_dispatch_plan(
            effective_mode=OperatingMode.AUTO_SOLAR,
            safety_state=SafetyState.SAFE_HOLD,
            degraded=False,
        )
        out_plan = await coord._async_step_sungrow_protection(snap, plan)
        assert out_plan.sungrow_protection_status == "safe_hold"
    assert modbus_calls == []


# --- 2. Strict increasing confirmation samples ---


def test_confirmation_requires_strictly_increasing_distinct_timestamps() -> None:
    """Duplicate or older/out-of-order timestamps must never advance confirm_count."""
    st = SungrowProtectionState()

    # Sample 1 at +20s -> confirm_count = 1
    out1 = evaluate_sungrow_protection(
        enabled=True,
        snap=_mk_sungrow_snap(20, min_val=10.0),
        state=st,
        now=T0 + timedelta(seconds=20),
        effective_mode=OperatingMode.AUTO_SOLAR,
        in_boot_grace=False,
        degraded=False,
        safety_state=SafetyState.NORMAL,
    )
    assert out1.status == "confirming"
    assert st.confirm_count == 1

    # Duplicate (+20s) and older (+10s) timestamps -> stay at 1!
    for offset in (20, 10, 20):
        out_dup = evaluate_sungrow_protection(
            enabled=True,
            snap=_mk_sungrow_snap(offset, min_val=10.0),
            state=st,
            now=T0 + timedelta(seconds=25),
            effective_mode=OperatingMode.AUTO_SOLAR,
            in_boot_grace=False,
            degraded=False,
            safety_state=SafetyState.NORMAL,
        )
        assert out_dup.should_write is False
        assert st.confirm_count == 1

    # Sample 2 at +40s -> confirm_count = 2
    out2 = evaluate_sungrow_protection(
        enabled=True,
        snap=_mk_sungrow_snap(40, min_val=10.0),
        state=st,
        now=T0 + timedelta(seconds=40),
        effective_mode=OperatingMode.AUTO_SOLAR,
        in_boot_grace=False,
        degraded=False,
        safety_state=SafetyState.NORMAL,
    )
    assert out2.status == "confirming"
    assert st.confirm_count == 2

    # Out-of-order (+30s) -> stays at 2!
    out_older = evaluate_sungrow_protection(
        enabled=True,
        snap=_mk_sungrow_snap(30, min_val=10.0),
        state=st,
        now=T0 + timedelta(seconds=45),
        effective_mode=OperatingMode.AUTO_SOLAR,
        in_boot_grace=False,
        degraded=False,
        safety_state=SafetyState.NORMAL,
    )
    assert out_older.should_write is False
    assert st.confirm_count == 2

    # Sample 3 at +60s -> confirm_count = 3 and should_write = True
    out3 = evaluate_sungrow_protection(
        enabled=True,
        snap=_mk_sungrow_snap(60, min_val=10.0),
        state=st,
        now=T0 + timedelta(seconds=60),
        effective_mode=OperatingMode.AUTO_SOLAR,
        in_boot_grace=False,
        degraded=False,
        safety_state=SafetyState.NORMAL,
    )
    assert out3.status == "writing"
    assert out3.should_write is True
    assert st.confirm_count == 3


# --- 3. Modbus hub sungrow_sh6rs check (DATA_MODBUS_HUBS, non-dict hass.data, absence, mocks) ---


def test_verify_sungrow_installation_never_ignores_absent_modbus_hub() -> None:
    """Missing modbus_hubs (None, empty, wrong hub, None hub value) must fail verification."""
    states = {
        eid: SimpleNamespace(state="10")
        for eid in (
            SUNGROW_MIN_SOC_ENTITY,
            SUNGROW_MAX_SOC_ENTITY,
            SUNGROW_SYSTEM_STATE_ENTITY,
            SUNGROW_USABLE_SOC_ENTITY,
        )
    }

    for hubs in (None, {}, {"other_hub": object()}, {SUNGROW_MODBUS_HUB: None}, MagicMock()):
        ok, reason = verify_sungrow_installation(
            entry_data=_sungrow_entry_data(),
            states_get=states.get,
            has_modbus_write_service=True,
            modbus_hubs=hubs,
        )
        assert ok is False
        assert reason == "modbus_hub_missing"

    ok, reason = verify_sungrow_installation(
        entry_data=_sungrow_entry_data(),
        states_get=states.get,
        has_modbus_write_service=True,
        modbus_hubs={SUNGROW_MODBUS_HUB: object()},
    )
    assert ok is True
    assert reason == "ok"


@pytest.mark.skipif(
    importlib.util.find_spec("homeassistant") is None,
    reason="homeassistant package not installed",
)
@pytest.mark.asyncio
async def test_coordinator_modbus_hub_lookup_handles_hasskey_mappings_and_mocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Coordinator checks DATA_MODBUS_HUBS across dict, MappingProxyType, UserDict & MagicMock."""
    from homeassistant.util.hass_dict import HassKey

    now_ref = [T0]
    coord, hass, set_sungrow, _modbus_calls, _notifs = _make_mock_coordinator(monkeypatch, now_ref)
    set_sungrow(min_soc="10")

    hub_key = HassKey("modbus")

    # 1. MappingProxyType (non-dict Mapping) with HassKey("modbus") -> verified
    hass.data = MappingProxyType({hub_key: {SUNGROW_MODBUS_HUB: object()}})
    assert coord._build_snapshot() is not None
    assert coord._last_sungrow_snapshot.verified_installation is True

    # 2. UserDict (non-dict Mapping) without modbus -> modbus_hub_missing (absence NOT ignored!)
    hass.data = UserDict({})
    coord._build_snapshot()
    assert coord._last_sungrow_snapshot.verified_installation is False
    assert coord._last_sungrow_snapshot.verify_reason == "modbus_hub_missing"

    # 3. Real HassDict/dict with wrong hub -> modbus_hub_missing
    hass.data = {hub_key: {"other_hub": object()}}
    coord._build_snapshot()
    assert coord._last_sungrow_snapshot.verified_installation is False
    assert coord._last_sungrow_snapshot.verify_reason == "modbus_hub_missing"

    # 4. Unconfigured MagicMock hass.data -> no crash, absence NOT ignored
    hass.data = MagicMock()
    coord._build_snapshot()
    assert coord._last_sungrow_snapshot.verified_installation is False
    assert coord._last_sungrow_snapshot.verify_reason == "modbus_hub_missing"

    # 5. Configured MagicMock hass.data.get returning mock hub mapping -> verified
    mock_data = MagicMock()
    mock_data.get.side_effect = lambda k: (
        {SUNGROW_MODBUS_HUB: MagicMock()} if k == "modbus" else None
    )
    hass.data = mock_data
    coord._build_snapshot()
    assert coord._last_sungrow_snapshot.verified_installation is True


@pytest.mark.skipif(
    importlib.util.find_spec("homeassistant") is None,
    reason="homeassistant package not installed",
)
@pytest.mark.asyncio
async def test_real_ha_missing_modbus_hub_blocks_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In real HomeAssistant, missing DATA_MODBUS_HUBS blocks writes even if service exists."""
    from homeassistant import bootstrap, loader
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant, State
    from homeassistant.util.hass_dict import HassKey

    import custom_components.hass_solar_orchestrator.coordinator as coord_mod

    now = T0
    monkeypatch.setattr(coord_mod.dt_util, "utcnow", lambda: now)
    (tmp_path / "custom_components").symlink_to(
        Path(__file__).resolve().parent.parent / "custom_components"
    )
    ha = HomeAssistant(str(tmp_path))
    ha.config.skip_pip = True
    loader.async_setup(ha)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        free_port = sock.getsockname()[1]
    await bootstrap.async_from_config_dict(
        {"http": {"server_host": "127.0.0.1", "server_port": free_port}}, ha
    )
    await ha.async_start()

    modbus_calls: list[dict[str, Any]] = []
    ha.services.async_register(
        "modbus", "write_register", lambda call: modbus_calls.append(dict(call.data))
    )

    def _set_states(ts: datetime) -> None:
        for eid, val, unit in (
            ("sensor.sungrow_modbus_solar_power", "2000", "W"),
            ("sensor.sungrow_modbus_load_power", "800", "W"),
            ("sensor.sungrow_modbus_grid_power", "-1200", "W"),
            ("sensor.sungrow_modbus_battery_power", "0", "W"),
            (SUNGROW_USABLE_SOC_ENTITY, "50", "%"),
            (SUNGROW_MIN_SOC_ENTITY, "10", "%"),
            (SUNGROW_MAX_SOC_ENTITY, "100", "%"),
            (SUNGROW_SYSTEM_STATE_ENTITY, "0", None),
        ):
            attrs = {"unit_of_measurement": unit} if unit else {}
            ha.states._states[eid] = State(  # type: ignore[attr-defined]
                eid, val, attrs, last_changed=ts, last_reported=ts, last_updated=ts
            )

    try:
        _set_states(now)
        entry = ConfigEntry(
            version=1,
            minor_version=1,
            domain=DOMAIN,
            title="Solar Orchestrator",
            data=_sungrow_entry_data(),
            options={},
            source="user",
            unique_id="sungrow_hub_test",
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

        # Without DATA_MODBUS_HUBS in ha.data -> unverified (modbus_hub_missing), no writes!
        for _ in range(3):
            now += timedelta(seconds=60)
            _set_states(now)
            await coord.async_refresh()
        assert modbus_calls == []
        assert coord.data.sungrow_protection_status == "unverified"
        assert coord.data.sungrow_diagnostics["verify_reason"] == "modbus_hub_missing"

        # Register DATA_MODBUS_HUBS with sungrow_sh6rs -> 3 increasing samples write 150!
        ha.data[HassKey("modbus")] = {SUNGROW_MODBUS_HUB: object()}
        for _ in range(3):
            now += timedelta(seconds=60)
            _set_states(now)
            await coord.async_refresh()
        assert len(modbus_calls) == 1
        assert modbus_calls[0] == {
            "hub": SUNGROW_MODBUS_HUB,
            "slave": SUNGROW_MODBUS_SLAVE,
            "address": SUNGROW_MIN_SOC_REGISTER_ADDRESS,
            "value": SUNGROW_MIN_SOC_TARGET_RAW,
        }
    finally:
        await ha.async_stop()


# --- 4. External change detection (rise >15%, drop, once per change, no spam, never lower) ---


@pytest.mark.skipif(
    importlib.util.find_spec("homeassistant") is None,
    reason="homeassistant package not installed",
)
@pytest.mark.asyncio
async def test_external_min_soc_changes_notify_once_no_spam_and_never_lower(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Detect external rises (>15%) & drops, notify persistently once per change, never lower."""
    now_ref = [T0]
    coord, _hass, set_sungrow, modbus_calls, notif_calls = _make_mock_coordinator(
        monkeypatch, now_ref
    )

    def _ext_notifs() -> list[dict[str, Any]]:
        return [
            d
            for svc, d in notif_calls
            if svc == "create"
            and d.get("notification_id") == f"{DOMAIN}_sungrow_min_soc_external_audit_entry"
        ]

    # Baseline at 15%: no external change notification.
    set_sungrow(min_soc="15")
    await coord._async_update_data()
    assert _ext_notifs() == []
    assert modbus_calls == []

    # Repeat 15%: still zero notifications.
    now_ref[0] += timedelta(seconds=60)
    set_sungrow(min_soc="15")
    await coord._async_update_data()
    assert _ext_notifs() == []

    # External rise 15% -> 22% (>15%): notified ONCE, never lowered, no spam on repeats.
    now_ref[0] += timedelta(seconds=60)
    set_sungrow(min_soc="22")
    await coord._async_update_data()
    assert len(_ext_notifs()) == 1
    assert "15.0% -> 22.0%" in _ext_notifs()[0]["message"]
    assert modbus_calls == []

    for _ in range(3):
        now_ref[0] += timedelta(seconds=60)
        set_sungrow(min_soc="22")
        await coord._async_update_data()
    assert len(_ext_notifs()) == 1
    assert modbus_calls == []

    # External drop 22% -> 18% (still >= 15%): notified ONCE, never lowered.
    now_ref[0] += timedelta(seconds=60)
    set_sungrow(min_soc="18")
    await coord._async_update_data()
    assert len(_ext_notifs()) == 2
    assert "22.0% -> 18.0%" in _ext_notifs()[1]["message"]
    assert modbus_calls == []

    # Even in PAUSED mode, external rise 18% -> 25% is detected once without writing.
    coord.config.mode = OperatingMode.PAUSED
    now_ref[0] += timedelta(seconds=60)
    set_sungrow(min_soc="25")
    await coord._async_update_data()
    assert len(_ext_notifs()) == 3
    assert "18.0% -> 25.0%" in _ext_notifs()[2]["message"]
    assert modbus_calls == []

    # State restoration preserves last_known_min_soc (no spam after restart).
    saved = coord._sungrow_state.as_dict()
    restored = SungrowProtectionState.from_dict(
        saved, now_ref[0], lambda r: datetime.fromisoformat(r) if isinstance(r, str) else None
    )
    assert restored.last_known_min_soc == 25.0
    coord._sungrow_state = restored
    now_ref[0] += timedelta(seconds=60)
    set_sungrow(min_soc="25")
    await coord._async_update_data()
    assert len(_ext_notifs()) == 3

    # External drop below 15% (25% -> 10%): notified ONCE, then 3 samples restore 15%.
    coord.config.mode = OperatingMode.AUTO_SOLAR
    now_ref[0] += timedelta(seconds=60)
    set_sungrow(min_soc="10")
    await coord._async_update_data()
    assert len(_ext_notifs()) == 4
    assert "25.0% -> 10.0%" in _ext_notifs()[3]["message"]
    assert modbus_calls == []

    # Samples 2 and 3 at 10% -> no spam, writes 150 on sample 3.
    now_ref[0] += timedelta(seconds=60)
    set_sungrow(min_soc="10")
    await coord._async_update_data()
    assert len(_ext_notifs()) == 4
    assert modbus_calls == []

    now_ref[0] += timedelta(seconds=60)
    set_sungrow(min_soc="10")
    await coord._async_update_data()
    assert len(modbus_calls) == 1
    assert len(_ext_notifs()) == 4

    # Verification read at 15% is our own write, NOT an external change!
    now_ref[0] += timedelta(seconds=60)
    set_sungrow(min_soc="15")
    plan_ok = await coord._async_update_data()
    assert plan_ok.sungrow_protection_status == "ok"
    assert len(_ext_notifs()) == 4

    # Second external drop 15% -> 10% AFTER cooldown still notifies once (not suppressed)!
    now_ref[0] += timedelta(seconds=310)
    set_sungrow(min_soc="10")
    await coord._async_update_data()
    assert len(_ext_notifs()) == 5
    assert "15.0% -> 10.0%" in _ext_notifs()[4]["message"]


# --- 5. Pre-write HA state confirmation aborts if Min SoC rose ---


@pytest.mark.skipif(
    importlib.util.find_spec("homeassistant") is None,
    reason="homeassistant package not installed",
)
@pytest.mark.asyncio
@pytest.mark.parametrize("new_min_soc", ["12", "18"])
async def test_pre_write_confirmation_aborts_if_ha_min_soc_rose(
    monkeypatch: pytest.MonkeyPatch, new_min_soc: str
) -> None:
    """Right before writing, re-read HA state; abort if Min SoC rose (both <15% and >=15%)."""
    now_ref = [T0]
    coord, _hass, set_sungrow, modbus_calls, notif_calls = _make_mock_coordinator(
        monkeypatch, now_ref
    )

    # Samples 1 and 2 at 10%
    for _ in range(2):
        now_ref[0] += timedelta(seconds=60)
        set_sungrow(min_soc="10")
        await coord._async_update_data()
    assert coord._sungrow_state.confirm_count == 2
    assert modbus_calls == []

    # Sample 3 snapshot built at 10%, then HA Min SoC rises right before write execution!
    now_ref[0] += timedelta(seconds=60)
    set_sungrow(min_soc="10")
    snap = coord._build_snapshot()
    set_sungrow(min_soc=new_min_soc)
    plan = _mk_dispatch_plan(
        effective_mode=OperatingMode.AUTO_SOLAR,
        safety_state=SafetyState.NORMAL,
        degraded=False,
    )
    out_plan = await coord._async_step_sungrow_protection(snap, plan)

    assert modbus_calls == []
    assert coord._sungrow_state.write_timestamps == []
    assert coord._sungrow_state.confirm_count == 0
    expected_status = "ok" if float(new_min_soc) >= 15.0 else "confirming"
    assert out_plan.sungrow_protection_status == expected_status
    ext_creates = [
        d
        for svc, d in notif_calls
        if svc == "create"
        and d.get("notification_id") == f"{DOMAIN}_sungrow_min_soc_external_audit_entry"
    ]
    assert len(ext_creates) == 1
    assert f"10.0% -> {float(new_min_soc):.1f}%" in ext_creates[0]["message"]


@pytest.mark.skipif(
    importlib.util.find_spec("homeassistant") is None,
    reason="homeassistant package not installed",
)
@pytest.mark.asyncio
async def test_pre_write_confirmation_proceeds_with_updated_value_if_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If HA Min SoC dropped right before write (10% -> 8%), notify drop and write 15%."""
    now_ref = [T0]
    coord, _hass, set_sungrow, modbus_calls, notif_calls = _make_mock_coordinator(
        monkeypatch, now_ref
    )

    for _ in range(2):
        now_ref[0] += timedelta(seconds=60)
        set_sungrow(min_soc="10")
        await coord._async_update_data()

    now_ref[0] += timedelta(seconds=60)
    set_sungrow(min_soc="10")
    snap = coord._build_snapshot()
    set_sungrow(min_soc="8")
    plan = _mk_dispatch_plan(
        effective_mode=OperatingMode.AUTO_SOLAR,
        safety_state=SafetyState.NORMAL,
        degraded=False,
    )
    out_plan = await coord._async_step_sungrow_protection(snap, plan)

    assert len(modbus_calls) == 1
    assert coord._sungrow_state.pre_write_min_soc == 8.0
    assert out_plan.sungrow_protection_status == "verifying"
    ext_creates = [
        d
        for svc, d in notif_calls
        if svc == "create"
        and d.get("notification_id") == f"{DOMAIN}_sungrow_min_soc_external_audit_entry"
    ]
    assert len(ext_creates) == 1
    assert "10.0% -> 8.0%" in ext_creates[0]["message"]
