"""Passive (shadow) hot-water observer: draws, day coverage, predictions and reserve.

No Home Assistant dependencies. It never emits orders: the coordinator only feeds it
sensor readings and exposes :meth:`AcsObserver.payload` as advisory information.

* Flow samples are timestamped with the sensor's real ``last_reported`` time and
  accepted only while that report is fresh; a stale sensor is an explicit gap.
* Raw samples live only in memory for the open episode (bounded) and are never
  persisted. Only bounded draw summaries and per-day coverage seconds persist.
* A local day counts as covered only when it is complete (DST aware), without long
  gaps, flow cut by a gap or a draw interrupted by a restart. Complete days without
  draws are valid zero-usage days.
* Predictions and the reserve report are cached and recomputed only when their
  inputs change or the cache ages out, never on every tick.
"""

from __future__ import annotations

import json
import logging
import math
from collections import deque
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any

from .acs_demand import (
    LOOKBACK_DAYS,
    MAX_PAUSE_SECONDS,
    MAX_SAMPLE_GAP_SECONDS,
    MIN_FLOW_L_MIN,
    Draw,
    detect_draws,
    predict_draws,
)

_LOGGER = logging.getLogger(__name__)

STORAGE_FORMAT = 1
# A flow report older than this is not trusted (sensor frozen or offline).
FLOW_MAX_AGE_S = 900.0
# Two consecutive fresh ticks further apart than this leave the interval uncovered.
MAX_TICK_GAP_S = 300.0
# Missing seconds tolerated in a local day before it stops counting as complete.
MAX_DAY_MISSING_S = 900.0
# Episode bounds: in-memory samples and duration of an open episode.
MAX_EPISODE_SAMPLES = 2000
MAX_EPISODE_S = 2 * 3600.0
# Persisted summaries.
MAX_EPISODES = 600
KEEP_DAYS = LOOKBACK_DAYS + 2
MAX_DRAW_LITERS = 1000.0
# Caches.
PREDICTION_TTL = timedelta(minutes=15)
RESERVE_TTL = timedelta(minutes=5)
RESERVE_TEMP_DELTA_C = 0.5
DEFAULT_TARGET_C = 38.0
MAX_PAYLOAD_DRAWS = 8

ReserveFn = Callable[..., Any]


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _parse(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return _utc(dt)


def _parse_day(raw: Any) -> date | None:
    if not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _local_midnight(day: date, tz: tzinfo) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(UTC)


def day_length_s(day: date, tz: tzinfo) -> float:
    """Real seconds of a local day (82800/90000 on DST changes)."""
    return (
        _local_midnight(day + timedelta(days=1), tz) - _local_midnight(day, tz)
    ).total_seconds()


def _default_reserve_fn() -> ReserveFn | None:
    """Import ``acs_reserve.reserve_report`` lazily; ``None`` while it does not exist."""
    try:
        from . import acs_reserve  # type: ignore[attr-defined]
    except ImportError:
        return None
    fn = getattr(acs_reserve, "reserve_report", None)
    return fn if callable(fn) else None


class AcsObserver:
    """Shadow observer of domestic hot-water usage."""

    def __init__(
        self,
        *,
        reserve_fn_loader: Callable[[], ReserveFn | None] = _default_reserve_fn,
        target_c: float = DEFAULT_TARGET_C,
    ) -> None:
        self._reserve_loader = reserve_fn_loader
        self.target_c = target_c
        self.holidays: set[date] = set()
        # Persisted (bounded) state.
        self._episodes: list[Draw] = []
        self._coverage: dict[date, float] = {}
        self._tainted: dict[date, str] = {}
        # Volatile state (never persisted).
        self._samples: deque[tuple[datetime, float | None]] = deque(maxlen=MAX_EPISODE_SAMPLES)
        self._last_report_ts: datetime | None = None
        self._last_fresh_tick: datetime | None = None
        self._last_value: float | None = None
        self._last_active_at: datetime | None = None
        self._episode_start: datetime | None = None
        self._restart_check = False
        self._restart_day: date | None = None
        self._dirty = True
        # Caches.
        self._covered_cache: set[date] | None = None
        self._covered_for: date | None = None
        self._predictions: list[Draw] = []
        self._predicted_at: datetime | None = None
        self._predicted_day: date | None = None
        self._reserve: dict[str, Any] = {"status": "pending"}
        self._reserve_at: datetime | None = None
        self._reserve_temp: float | None = None
        self._reserve_plan_id: int | None = None
        self._error: str | None = None
        self._fresh = False

    # ------------------------------------------------------------------ observe
    @property
    def episode_open(self) -> bool:
        return self._episode_start is not None

    @property
    def episodes(self) -> tuple[Draw, ...]:
        return tuple(self._episodes)

    def observe(
        self, now: datetime, flow_l_min: Any, reported_at: Any, tz: tzinfo
    ) -> None:
        """Feed one coordinator tick. Never raises on bad sensor data."""
        now = _utc(now)
        value = _finite(flow_l_min)
        if value is not None and value < 0.0:
            value = None
        ts = _utc(reported_at) if isinstance(reported_at, datetime) else None
        fresh = (
            value is not None
            and ts is not None
            and timedelta(0) <= now - ts <= timedelta(seconds=FLOW_MAX_AGE_S)
        )
        self._fresh = fresh
        if self._restart_check and fresh:
            self._restart_check = False
            if value is not None and value >= MIN_FLOW_L_MIN:
                self._taint(now.astimezone(tz).date(), "restart_during_flow")
        self._account_coverage(now, fresh, tz)

        if not fresh:
            if self._last_value is not None and self._last_value >= MIN_FLOW_L_MIN:
                self._taint(now.astimezone(tz).date(), "gap_during_flow")
            if self.episode_open:
                self._samples.append((now, None))
                self._close_episode(now, tz)
            self._samples.clear()
            self._last_value = None
            return

        assert ts is not None and value is not None
        if self._last_report_ts is not None and ts <= self._last_report_ts:
            self._maybe_close_idle(now, tz)
            return
        if (
            self._last_report_ts is not None
            and (ts - self._last_report_ts).total_seconds() > MAX_SAMPLE_GAP_SECONDS
        ):
            if self._last_value is not None and self._last_value >= MIN_FLOW_L_MIN:
                self._taint(ts.astimezone(tz).date(), "gap_during_flow")
            if self.episode_open:
                self._close_episode(now, tz)
            self._samples.clear()
        self._last_report_ts = ts
        self._last_value = value
        active = value >= MIN_FLOW_L_MIN
        if active:
            if self._episode_start is None:
                self._episode_start = ts
                # Keep only the previous sample as context for the new episode.
                prev = self._samples[-1] if self._samples else None
                self._samples.clear()
                if prev is not None and (ts - prev[0]).total_seconds() <= MAX_SAMPLE_GAP_SECONDS:
                    self._samples.append(prev)
            self._last_active_at = ts
            self._samples.append((ts, value))
            if (
                len(self._samples) >= MAX_EPISODE_SAMPLES
                or (ts - self._episode_start).total_seconds() >= MAX_EPISODE_S
            ):
                self._close_episode(now, tz)
            return
        if self.episode_open:
            self._samples.append((ts, value))
        else:
            self._samples.clear()
            self._samples.append((ts, value))
        self._maybe_close_idle(now, tz)

    def _maybe_close_idle(self, now: datetime, tz: tzinfo) -> None:
        if (
            self.episode_open
            and self._last_active_at is not None
            and (now - self._last_active_at).total_seconds() > MAX_PAUSE_SECONDS
            and (self._last_value is None or self._last_value < MIN_FLOW_L_MIN)
        ):
            self._close_episode(now, tz)

    def _close_episode(self, now: datetime, tz: tzinfo) -> None:
        samples = list(self._samples)
        last = samples[-1] if samples else None
        self._samples.clear()
        if last is not None and last[1] is not None:
            # Context for a continuing episode; never counted twice.
            self._samples.append(last)
        self._episode_start = None
        self._last_active_at = None
        for draw in detect_draws(samples):
            if 0.0 < draw.liters <= MAX_DRAW_LITERS:
                self._episodes.append(Draw(_utc(draw.start), _utc(draw.end), round(draw.liters, 2)))
                self._dirty = True
        self._prune(tz, now)

    def _taint(self, day: date, reason: str) -> None:
        if day not in self._tainted:
            self._tainted[day] = reason
            self._covered_cache = None
            self._dirty = True

    def _account_coverage(self, now: datetime, fresh: bool, tz: tzinfo) -> None:
        prev = self._last_fresh_tick
        self._last_fresh_tick = now if fresh else None
        if not fresh or prev is None:
            return
        gap = (now - prev).total_seconds()
        if gap <= 0.0 or gap > MAX_TICK_GAP_S:
            return
        cursor = prev
        while cursor < now:
            day = cursor.astimezone(tz).date()
            boundary = min(now, _local_midnight(day + timedelta(days=1), tz))
            if boundary <= cursor:  # defensive against odd tz data
                break
            self._coverage[day] = self._coverage.get(day, 0.0) + (boundary - cursor).total_seconds()
            cursor = boundary
        self._covered_cache = None

    def _prune(self, tz: tzinfo, now: datetime) -> None:
        oldest = _utc(now).astimezone(tz).date() - timedelta(days=KEEP_DAYS)
        cutoff = _local_midnight(oldest, tz)
        self._episodes = sorted(
            (d for d in self._episodes if d.start >= cutoff), key=lambda d: d.start
        )[-MAX_EPISODES:]
        for store in (self._coverage, self._tainted):
            for day in [d for d in store if d < oldest]:
                del store[day]

    # ----------------------------------------------------------------- coverage
    def covered_days(self, now: datetime, tz: tzinfo) -> set[date]:
        today = _utc(now).astimezone(tz).date()
        if self._covered_cache is None or self._covered_for != today:
            self._covered_for = today
            self._covered_cache = {
                day
                for day, secs in self._coverage.items()
                if day < today
                and day not in self._tainted
                and secs >= day_length_s(day, tz) - MAX_DAY_MISSING_S
            }
        return set(self._covered_cache)

    # ------------------------------------------------------------------ refresh
    def refresh(
        self,
        now: datetime,
        tz: tzinfo,
        *,
        temp_c: float | None,
        model: Any,
        plan: Any,
    ) -> None:
        """Update cached predictions and reserve when stale; failures stay local."""
        now = _utc(now)
        today = now.astimezone(tz).date()
        local_now = now.astimezone(tz)
        recomputed = False
        if (
            self._dirty
            or self._predicted_at is None
            or self._predicted_day != today
            or now - self._predicted_at >= PREDICTION_TTL
        ):
            self._prune(tz, now)
            covered = self.covered_days(now, tz)
            self._predicted_at = now
            self._predicted_day = today
            self._dirty = False
            try:
                self._predictions = predict_draws(self._episodes, local_now, covered, self.holidays)
                self._error = None
            except Exception as err:  # advisory only
                _LOGGER.debug("ACS prediction failed", exc_info=True)
                self._predictions = []
                self._error = f"predict: {type(err).__name__}"
            recomputed = True

        temp = _finite(temp_c)
        temp_changed = (temp is None) != (self._reserve_temp is None) or (
            temp is not None
            and self._reserve_temp is not None
            and abs(temp - self._reserve_temp) >= RESERVE_TEMP_DELTA_C
        )
        if (
            recomputed
            or temp_changed
            or self._reserve_at is None
            or id(plan) != self._reserve_plan_id
            or now - self._reserve_at >= RESERVE_TTL
        ):
            self._reserve_at = now
            self._reserve_temp = temp
            self._reserve_plan_id = id(plan)
            self._reserve = self._compute_reserve(local_now, temp, model, plan)

    def _compute_reserve(
        self, local_now: datetime, temp: float | None, model: Any, plan: Any
    ) -> dict[str, Any]:
        try:
            fn = self._reserve_loader()
        except Exception:
            fn = None
        if fn is None:
            return {"status": "unavailable"}
        try:
            report = fn(
                local_now, temp, model, list(self._predictions), plan, target_c=self.target_c
            )
            if not isinstance(report, Mapping):
                return {"status": "error", "error": "invalid_report"}
            # Round-trip guarantees a JSON-safe, detached copy.
            return json.loads(json.dumps(dict(report), allow_nan=False, default=str))
        except Exception as err:  # advisory only
            _LOGGER.debug("ACS reserve report failed", exc_info=True)
            return {"status": "error", "error": type(err).__name__}

    # ------------------------------------------------------------------ payload
    def payload(self, now: datetime, tz: tzinfo) -> dict[str, Any]:
        now = _utc(now)
        today = now.astimezone(tz).date()
        last = self._episodes[-1] if self._episodes else None
        return {
            "mode": "shadow",
            "covered_days": len(self.covered_days(now, tz)),
            "predictions": len(self._predictions),
            "reserve": json.loads(json.dumps(self._reserve)),
            "episodes": len(self._episodes),
            "episode_open": self.episode_open,
            "flow_fresh": self._fresh,
            "coverage_today_s": round(self._coverage.get(today, 0.0)),
            "incomplete_days": {d.isoformat(): r for d, r in sorted(self._tainted.items())},
            "next_draws": [
                {
                    "start": d.start.isoformat(),
                    "end": d.end.isoformat(),
                    "liters": round(d.liters, 1),
                }
                for d in self._predictions[:MAX_PAYLOAD_DRAWS]
            ],
            "last_episode": (
                {
                    "start": last.start.astimezone(tz).isoformat(),
                    "end": last.end.astimezone(tz).isoformat(),
                    "liters": round(last.liters, 1),
                }
                if last
                else None
            ),
            "predicted_at": self._predicted_at.isoformat() if self._predicted_at else None,
            "error": self._error,
        }

    # -------------------------------------------------------------- persistence
    def as_dict(self) -> dict[str, Any]:
        """Bounded summaries only; raw samples are never persisted."""
        open_at = self._episode_start.isoformat() if self._episode_start else None
        return {
            "format": STORAGE_FORMAT,
            "episodes": [
                [d.start.isoformat(), d.end.isoformat(), round(d.liters, 2)]
                for d in self._episodes[-MAX_EPISODES:]
            ],
            "coverage": {d.isoformat(): round(s, 1) for d, s in sorted(self._coverage.items())},
            "tainted": {d.isoformat(): r for d, r in sorted(self._tainted.items())},
            "open_episode_start": open_at,
        }

    @classmethod
    def from_dict(
        cls, raw: Any, now: datetime, tz: tzinfo, **kwargs: Any
    ) -> AcsObserver:
        """Restore sanitized summaries; anything malformed is dropped."""
        obs = cls(**kwargs)
        obs._restart_check = True
        if not isinstance(raw, Mapping) or raw.get("format") != STORAGE_FORMAT:
            return obs
        now_utc = _utc(now)
        episodes = raw.get("episodes")
        if isinstance(episodes, list):
            for item in episodes[-MAX_EPISODES:]:
                if not isinstance(item, (list, tuple)) or len(item) != 3:
                    continue
                start, end, liters = _parse(item[0]), _parse(item[1]), _finite(item[2])
                if (
                    start is None
                    or end is None
                    or liters is None
                    or not start < end <= now_utc
                    or not 0.0 < liters <= MAX_DRAW_LITERS
                ):
                    continue
                obs._episodes.append(Draw(start, end, liters))
        today = now_utc.astimezone(tz).date()
        coverage = raw.get("coverage")
        if isinstance(coverage, Mapping):
            for key, secs in coverage.items():
                day, value = _parse_day(key), _finite(secs)
                if day is not None and value is not None and day <= today and value > 0.0:
                    obs._coverage[day] = min(value, day_length_s(day, tz))
        tainted = raw.get("tainted")
        if isinstance(tainted, Mapping):
            for key, reason in tainted.items():
                day = _parse_day(key)
                if day is not None and day <= today:
                    obs._tainted[day] = str(reason)[:40]
        open_at = _parse(raw.get("open_episode_start"))
        if open_at is not None and open_at <= now_utc:
            obs._tainted.setdefault(open_at.astimezone(tz).date(), "restart_during_episode")
        obs._prune(tz, now_utc)
        return obs
