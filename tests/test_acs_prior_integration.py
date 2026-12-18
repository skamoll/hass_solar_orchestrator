"""Coordinator wiring of the optional local ACS historical prior (acs_prior_<entry>.json)."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, date, datetime, timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

MAD = ZoneInfo("Europe/Madrid")
NOW = datetime(2026, 12, 18, 9, tzinfo=UTC)
LOCAL_NOW = NOW.astimezone(MAD)
PKG = "custom_components.hass_solar_orchestrator"
DEFAULT_CAP, DEFAULT_UA = 0.104, 2.56
PRIOR = {"cap_kwh_per_c": 0.2, "ua_w_per_k": 3.1, "days": 28, "mae_c": 0.8}


def _fake_module() -> ModuleType:
    """Stand-in honouring the acs_prior contract (expires 7 days after ``through``)."""
    mod = ModuleType(f"{PKG}.acs_prior")

    def validate_prior(raw, entry_id, now):
        try:
            through = date.fromisoformat(raw["through"])
        except (KeyError, TypeError, ValueError):
            return None
        if raw.get("entry_id") != entry_id or now.date() > through + timedelta(days=7):
            return None
        return {**{k: raw[k] for k in PRIOR}, "through": raw["through"], "source": "history"}

    def apply_prior(learner, prior):
        if learner.cap_source not in ("default", "stored") or learner.c_samples:
            return False
        learner.model.cap_kwh_per_c = prior["cap_kwh_per_c"]
        learner.model.ua_w_per_k = prior["ua_w_per_k"]
        learner.cap_source = "stored"
        return True

    mod.validate_prior = validate_prior
    mod.apply_prior = apply_prior
    return mod


@pytest.fixture
def env(monkeypatch, tmp_path):
    if importlib.util.find_spec("homeassistant") is None:
        pytest.skip("homeassistant package not installed")
    import custom_components.hass_solar_orchestrator as package
    from custom_components.hass_solar_orchestrator import coordinator as integration

    fake = _fake_module()
    monkeypatch.setitem(sys.modules, f"{PKG}.acs_prior", fake)
    monkeypatch.setattr(package, "acs_prior", fake, raising=False)
    monkeypatch.setattr(integration.dt_util, "utcnow", lambda: NOW)
    monkeypatch.setattr(integration.dt_util, "now", lambda *a, **k: LOCAL_NOW)
    monkeypatch.setattr(integration, "Store", MagicMock())
    monkeypatch.setattr(integration, "ir", MagicMock())
    monkeypatch.setattr(
        integration.DataUpdateCoordinator,
        "__init__",
        lambda self, hass, *args, **kwargs: setattr(self, "hass", hass),
    )

    def make(entry_id="abc123", stored=None, executor=True):
        hass = MagicMock()
        hass.states.get.return_value = None
        hass.states.async_all.return_value = []
        hass.services.async_call = AsyncMock()
        hass.config.config_dir = str(tmp_path)
        if executor:
            hass.async_add_executor_job = AsyncMock(side_effect=lambda f, *a: f(*a))
        data = {"grid_power_entity": "sensor.grid", "solar_power_entity": "sensor.solar"}
        entry = SimpleNamespace(entry_id=entry_id, data=data, options={})
        coord = integration.SolarOrchestratorCoordinator(hass, entry)
        coord._store = AsyncMock()
        coord._store.async_load.return_value = stored
        return coord

    def write(entry_id="abc123", through="2026-12-17", **extra):
        body = {"entry_id": entry_id, "through": through, **PRIOR, **extra}
        path = tmp_path / f"acs_prior_{entry_id}.json"
        path.write_text(json.dumps(body))
        return path

    return SimpleNamespace(make=make, write=write, tmp=tmp_path, mod=fake)


def _prior(coord) -> dict:
    payload = coord.get_heater_plan_payload()["historical_prior"]
    json.dumps(payload, allow_nan=False)
    return payload


async def _saved(coord) -> dict:
    await coord.async_save_state()
    return dict(coord._store.async_save.await_args.args[0])


async def test_clean_start_without_file_keeps_defaults(env):
    coord = env.make()
    await coord.async_load_state()
    assert _prior(coord) == {"status": "absent", "applied": False}
    assert coord._heater.model.cap_kwh_per_c == DEFAULT_CAP
    assert coord._heater.calibration_status == "uncalibrated"
    coord.hass.services.async_call.assert_not_awaited()


async def test_valid_file_applies_reference_values_on_clean_start(env):
    env.write()
    coord = env.make()
    await coord.async_load_state()
    payload = _prior(coord)
    assert payload["status"] == "active" and payload["applied"] is True
    assert payload["source"] == "history" and payload["through"] == "2026-12-17"
    assert payload["days"] == 28 and payload["mae_c"] == 0.8
    assert coord._heater.model.cap_kwh_per_c == 0.2
    assert coord._heater.model.ua_w_per_k == 3.1
    assert coord._heater.cap_confidence == "low"
    assert not coord._heater.c_samples and not coord._heater.k_samples
    coord.hass.services.async_call.assert_not_awaited()


async def test_prior_never_reaches_store_and_vanishes_after_deletion(env):
    path = env.write()
    coord = env.make()
    await coord.async_load_state()
    stored = await _saved(coord)
    model = stored["heater_learner"]["model"]
    assert (model["cap_kwh_per_c"], model["ua_w_per_k"]) == (DEFAULT_CAP, DEFAULT_UA)
    assert coord._heater.model.cap_kwh_per_c == 0.2  # live value untouched by saving

    path.unlink()
    restarted = env.make(stored=stored)
    await restarted.async_load_state()
    assert _prior(restarted)["status"] == "absent"
    assert restarted._heater.model.cap_kwh_per_c == DEFAULT_CAP
    assert restarted._heater.model.ua_w_per_k == DEFAULT_UA


async def test_restart_with_valid_file_reapplies_after_restore(env):
    env.write()
    first = env.make()
    await first.async_load_state()
    restarted = env.make(stored=await _saved(first))
    await restarted.async_load_state()
    assert _prior(restarted)["status"] == "active"
    assert restarted._heater.model.cap_kwh_per_c == 0.2


async def test_calibrated_learner_is_not_overwritten(env):
    env.write()
    seed = env.make()
    await seed.async_load_state()
    stored = await _saved(seed)
    stored["heater_learner"]["model"]["cap_kwh_per_c"] = 0.12
    stored["heater_learner"]["c_samples"] = [0.12, 0.121, 0.119]
    stored["heater_learner"]["calibration"]["cap_source"] = "learned"
    coord = env.make(stored=stored)
    await coord.async_load_state()
    payload = _prior(coord)
    assert payload["status"] == "not_applied" and payload["applied"] is False
    assert payload["cap_kwh_per_c"] == 0.2  # shown as reference only
    assert coord._heater.model.cap_kwh_per_c == pytest.approx(0.12)
    assert coord._heater.cap_source == "learned"


async def test_expired_file_is_rejected_at_load(env):
    env.write(through="2026-11-30")
    coord = env.make()
    await coord.async_load_state()
    assert _prior(coord) == {"status": "rejected", "applied": False}
    assert coord._heater.model.cap_kwh_per_c == DEFAULT_CAP


async def test_prior_expires_during_runtime_and_is_reverted(env):
    env.write(through="2026-12-17")
    coord = env.make()
    await coord.async_load_state()
    coord._check_prior(LOCAL_NOW + timedelta(seconds=30))
    assert _prior(coord)["status"] == "active"  # throttled, still valid
    coord._check_prior(datetime(2026, 12, 25, 0, 5, tzinfo=MAD))
    assert _prior(coord) == {"status": "expired", "applied": False}
    assert coord._heater.model.cap_kwh_per_c == DEFAULT_CAP
    assert coord._heater.model.ua_w_per_k == DEFAULT_UA
    assert coord._heater.cap_source == "default"


async def test_runtime_expiry_keeps_values_learned_meanwhile(env):
    env.write()
    coord = env.make()
    await coord.async_load_state()
    coord._heater.model.cap_kwh_per_c = 0.15
    coord._heater.c_samples = [0.15]
    coord._heater.cap_source = "learned"
    coord._check_prior(datetime(2026, 12, 25, 0, 5, tzinfo=MAD))
    assert coord._heater.model.cap_kwh_per_c == 0.15
    assert coord._heater.cap_source == "learned"
    assert coord._heater.model.ua_w_per_k == DEFAULT_UA  # not re-learned → reverted


async def test_ua_derived_from_prior_capacity_never_persists(env):
    env.write()
    coord = env.make()
    await coord.async_load_state()
    coord._heater.k_samples.append(5.0)  # UA = k·C computed with the prior capacity
    coord._heater.model.ua_w_per_k = 5.0
    learner = (await _saved(coord))["heater_learner"]
    assert learner["k_samples"] == []
    assert learner["model"]["ua_w_per_k"] == DEFAULT_UA
    coord._check_prior(datetime(2026, 12, 25, 0, 5, tzinfo=MAD))
    assert coord._heater.k_samples == []
    assert coord._heater.model.ua_w_per_k == DEFAULT_UA
    assert coord._heater.model.cap_kwh_per_c == DEFAULT_CAP


@pytest.mark.parametrize(
    ("content", "status"),
    [
        ("{not json", "invalid"),
        (b"\xff\xfe\x00", "invalid"),
        ("[1, 2]", "invalid"),
        ("x" * (256 * 1024 + 1), "too_large"),
    ],
)
async def test_damaged_or_oversized_files_are_discarded(env, content, status):
    path = env.tmp / "acs_prior_abc123.json"
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)
    coord = env.make()
    await coord.async_load_state()
    assert _prior(coord) == {"status": status, "applied": False}
    assert coord._heater.model.cap_kwh_per_c == DEFAULT_CAP


@pytest.mark.parametrize("entry_id", ["../evil", "a/b", "", "x" * 65])
async def test_unsafe_entry_id_never_touches_filesystem(env, entry_id):
    coord = env.make(entry_id=entry_id)
    await coord.async_load_state()
    assert _prior(coord)["status"] == "unsafe_path"


async def test_symlink_escaping_config_dir_is_refused(env, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "prior.json"
    outside.write_text(json.dumps({"entry_id": "abc123", "through": "2026-12-17", **PRIOR}))
    (env.tmp / "acs_prior_abc123.json").symlink_to(outside)
    coord = env.make()
    await coord.async_load_state()
    assert _prior(coord)["status"] == "unsafe_path"


async def test_load_never_raises_without_executor(env):
    env.write()
    coord = env.make(executor=False)  # plain MagicMock: awaiting it fails
    await coord.async_load_state()
    assert _prior(coord) == {"status": "error", "applied": False}
    assert coord._heater.model.cap_kwh_per_c == DEFAULT_CAP


async def test_real_module_rejects_foreign_payload_when_available(env, monkeypatch):
    monkeypatch.delitem(sys.modules, f"{PKG}.acs_prior")
    import custom_components.hass_solar_orchestrator as package

    monkeypatch.delattr(package, "acs_prior")
    real = pytest.importorskip(f"{PKG}.acs_prior")
    assert callable(real.validate_prior) and callable(real.apply_prior)
    (env.tmp / "acs_prior_abc123.json").write_text(json.dumps({"unexpected": True}))
    coord = env.make()
    await coord.async_load_state()
    assert _prior(coord) == {"status": "rejected", "applied": False}
    assert coord._heater.model.cap_kwh_per_c == DEFAULT_CAP
