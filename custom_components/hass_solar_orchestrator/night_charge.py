"""Night-time EV grid charge: when to run it, as pure logic without Home Assistant.

The inverter chooses its own source: with charge left, the house battery would feed the car
first. A run therefore starts only once that battery has been idle for a while and stops if
it wakes up. The engine keeps every current, contracted-power and reserve limit.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any

# 2.0TD valley hours common to every day. Weekends and holidays are valley all day, but
# buying grid energy at midday would compete with the sun.
NIGHT_END_MINUTES = 8 * 60
BATTERY_IDLE_W = 50.0
BATTERY_IDLE_SECONDS = 300
BATTERY_DISCHARGE_W = 100.0
BATTERY_DISCHARGE_SECONDS = 180
RETRY_SECONDS = 900
# A dropped poll of the charger must not end a running charge.
TRANSIENT_BLOCK_SECONDS = 60
# The SoC may freeze while still being reported: never deliver much more than needed.
ENERGY_MARGIN = 1.15

WAITING = "waiting"
CHARGING = "charging"
LOST = "lost"
DONE = "done"
CANCELLED = "cancelled"
_STATUSES = (WAITING, CHARGING, LOST, DONE, CANCELLED)


def _minutes(hhmm: str) -> int:
    hour, minute = hhmm.split(":", 1)
    return int(hour) * 60 + int(minute)


def night_window(start_hhmm: str, end_hhmm: str) -> tuple[int, int] | None:
    """(start, end) in local minutes of the day, inside 00:00-08:00; None if empty."""
    start, end = _minutes(start_hhmm), _minutes(end_hhmm)
    if start >= NIGHT_END_MINUTES:
        start = 0
    if not 0 < end <= NIGHT_END_MINUTES:
        end = NIGHT_END_MINUTES
    return (start, end) if start < end else None


@dataclass(slots=True)
class NightChargeState:
    """Progress of the current night (persisted)."""

    night: str = ""
    status: str = WAITING
    start_soc: float | None = None
    delivered_wh: float = 0.0
    ended_at: datetime | None = None
    battery_idle_since: datetime | None = None
    battery_discharging_since: datetime | None = None
    last_tick: datetime | None = None
    blocked_since: datetime | None = None

    def cancel(self) -> None:
        """A person took over: do not start again this night."""
        if self.status != WAITING or self.start_soc is not None:
            self.status = CANCELLED

    def as_dict(self) -> dict[str, Any]:
        """Serialize for storage."""
        return {k: v.isoformat() if isinstance(v, datetime) else v for k, v in asdict(self).items()}

    @classmethod
    def from_dict(cls, raw: Any) -> NightChargeState:
        """Restore; anything invalid starts a clean state."""
        if not isinstance(raw, Mapping) or raw.get("status") not in _STATUSES:
            return cls()
        try:
            soc, ended = raw.get("start_soc"), raw.get("ended_at")
            return cls(
                night=str(raw["night"]),
                status=raw["status"],
                start_soc=None if soc is None else float(soc),
                delivered_wh=float(raw["delivered_wh"]),
                ended_at=datetime.fromisoformat(ended) if ended else None,
            )
        except (KeyError, TypeError, ValueError):
            return cls()


@dataclass(frozen=True, slots=True)
class NightInputs:
    """Everything one step needs. ``block`` explains why the car may not be managed."""

    now: datetime
    local: datetime
    window: tuple[int, int] | None
    block: str | None
    human: bool  # manual pause or external change
    transient: bool  # the block is a missing reading, not a decision or a fault
    connected: bool
    soc: float | None  # None when missing or too old
    booting: bool
    target_soc: float
    battery_kwh: float
    charge_efficiency: float
    ev_power_w: float
    room_w: float | None  # contracted margin left, None if unlimited
    min_charge_w: float
    battery_configured: bool
    battery_power_w: float | None  # None when unreliable
    battery_ready: bool  # the engine would feed the car from the grid at this SoC


@dataclass(frozen=True, slots=True)
class NightDecision:
    """``charge`` = force the charge now; ``hold`` = keep the car paused with this text."""

    charge: bool
    detail: str
    hold: str = ""


def step(state: NightChargeState, inp: NightInputs) -> NightDecision:
    """Advance one tick, updating ``state`` in place."""
    elapsed_s = (inp.now - state.last_tick).total_seconds() if state.last_tick else 0.0
    state.last_tick = inp.now
    minute = inp.local.hour * 60 + inp.local.minute
    if inp.window is None or not inp.window[0] <= minute < inp.window[1]:
        if state.status in (CHARGING, LOST):
            state.status = DONE
        state.battery_idle_since = state.battery_discharging_since = None
        if inp.window is None:
            return NightDecision(False, "La hora de inicio es posterior a la hora objetivo.")
        return NightDecision(False, "Fuera del horario nocturno.")
    night = inp.local.date().isoformat()
    if state.night != night:
        state.night = night
        state.status = WAITING
        state.start_soc = state.ended_at = None
        state.delivered_wh = 0.0

    if state.status == CHARGING and 0.0 < elapsed_s <= 60.0:
        state.delivered_wh += max(0.0, inp.ev_power_w) * elapsed_s / 3600.0

    # Battery timers run in every state, so a block that ends does not restart the wait.
    power_w = inp.battery_power_w
    idle = not inp.battery_configured or (power_w is not None and abs(power_w) <= BATTERY_IDLE_W)
    state.battery_idle_since = (state.battery_idle_since or inp.now) if idle else None
    discharging = inp.battery_configured and power_w is not None and power_w > BATTERY_DISCHARGE_W
    state.battery_discharging_since = (
        (state.battery_discharging_since or inp.now) if discharging else None
    )

    if state.status == CANCELLED:
        return NightDecision(False, "Cancelada esta noche por una orden manual.")
    state.blocked_since = (state.blocked_since or inp.now) if inp.block is not None else None
    if inp.block is not None:
        if inp.human:
            state.cancel()
        elif (
            state.status == CHARGING
            and inp.transient
            and (inp.now - state.blocked_since).total_seconds() < TRANSIENT_BLOCK_SECONDS
        ):
            return NightDecision(True, inp.block)
        elif state.status == CHARGING:
            _stop(state, inp.now)
        return NightDecision(False, inp.block)
    if not inp.connected:
        state.status = WAITING
        state.start_soc = None
        state.delivered_wh = 0.0
        return NightDecision(False, "Coche desconectado.")
    if state.status == DONE:
        return NightDecision(False, "Terminada por esta noche.", hold="Carga nocturna terminada")
    if inp.soc is None:
        if state.status == CHARGING and inp.booting:
            return NightDecision(True, "Esperando el dato del coche tras el arranque.")
        if state.status in (CHARGING, LOST):
            if state.status == CHARGING:
                _stop(state, inp.now)
                state.status = LOST
            text = "Sin datos recientes del coche"
            return NightDecision(False, f"{text}: carga detenida.", hold=text)
        return NightDecision(False, "Sin datos recientes del coche.")
    if inp.soc >= inp.target_soc:
        if state.start_soc is None:
            return NightDecision(False, "El coche ya está en su objetivo.")
        state.status = DONE
        return NightDecision(False, "Objetivo alcanzado.", hold="Carga nocturna terminada")
    if state.start_soc is not None:
        need_wh = (inp.target_soc - state.start_soc) * 10.0 * inp.battery_kwh
        if state.delivered_wh >= need_wh / inp.charge_efficiency * ENERGY_MARGIN:
            state.status = DONE
            return NightDecision(
                False,
                "Entregada la energía prevista, aunque el coche no informa del objetivo.",
                hold="Carga nocturna terminada",
            )

    if state.status == CHARGING:
        if (
            state.battery_discharging_since is not None
            and (inp.now - state.battery_discharging_since).total_seconds()
            >= BATTERY_DISCHARGE_SECONDS
        ):
            _stop(state, inp.now)
            return NightDecision(False, "Detenida: la batería de casa alimentaba el coche.")
        if inp.ev_power_w <= 50.0:
            return NightDecision(True, "Carga con red solicitada; el coche aún no consume.")
        return NightDecision(True, "Cargando con red en horas valle.")

    hold = "Sin datos recientes del coche" if state.status == LOST else ""
    if state.ended_at is not None and inp.now - state.ended_at < timedelta(seconds=RETRY_SECONDS):
        return NightDecision(False, "Espera antes de reintentar.", hold=hold)
    if not inp.battery_ready:
        return NightDecision(False, "Espera a que se agote la batería de casa.", hold=hold)
    if (
        state.battery_idle_since is None
        or (inp.now - state.battery_idle_since).total_seconds() < BATTERY_IDLE_SECONDS
    ):
        return NightDecision(False, "Espera a que la batería de casa deje de descargar.", hold=hold)
    if inp.room_w is not None and inp.room_w < inp.min_charge_w:
        return NightDecision(False, "Sin margen de potencia contratada.", hold=hold)
    state.status = CHARGING
    if state.start_soc is None:
        state.start_soc = inp.soc
    return NightDecision(True, "Cargando con red en horas valle.")


def _stop(state: NightChargeState, now: datetime) -> None:
    state.status = WAITING
    state.ended_at = now
