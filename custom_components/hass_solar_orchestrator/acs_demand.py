"""Pure ACS (domestic hot water) draw detection and 24-hour demand prediction.

No Home Assistant dependencies. Flow samples are expected in L/min and
integrated in real UTC elapsed time so DST transitions never distort volumes.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from statistics import median

MIN_FLOW_L_MIN = 0.5
MIN_DRAW_LITERS = 1.0
MAX_SAMPLE_GAP_SECONDS = 120.0
MAX_PAUSE_SECONDS = 120.0

LOOKBACK_DAYS = 30
MIN_SAMPLE_DAYS = 3
MIN_RECURRENCE_RATIO = 0.5
MIN_RECURRENCE_COUNT = 2
CLUSTER_TOLERANCE_MINUTES = 45.0
REALIZED_MATCH_TOLERANCE_MINUTES = 45.0
REALIZED_MIN_VOLUME_RATIO = 0.4
REALIZED_LOOKBACK_HOURS = 12

_DAY_WORKDAY = "workday"
_DAY_WEEKEND = "weekend"
_DAY_HOLIDAY = "holiday"


@dataclass(frozen=True, slots=True)
class Draw:
    """Detected or predicted hot-water draw event."""

    start: datetime
    end: datetime
    liters: float


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _valid_flow(value: float | None) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        flow = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(flow) or flow < 0.0:
        return None
    return flow


@dataclass(slots=True)
class _MutableDraw:
    start: datetime
    end: datetime
    liters: float


def detect_draws(samples: Sequence[tuple[datetime, float | None]]) -> list[Draw]:
    """Detect hot-water draws from ``(timestamp, flow_l_min)`` samples.

    * Integrates volume in real UTC time (step-hold between consecutive valid samples).
    * Deduplicates identical UTC timestamps (keeping the latest entry) and sorts chronologically.
    * Discards invalid values (``None``, negative, non-finite), telemetry gaps
      (``dt > MAX_SAMPLE_GAP_SECONDS``), low-flow noise, and tiny sub-threshold blips.
    * Merges active bursts separated by brief pauses (``<= MAX_PAUSE_SECONDS``).
    * Never extrapolates a tail past the final observed sample or across gaps.
    """
    if len(samples) < 2:
        return []

    dedup: dict[datetime, tuple[int, float | None]] = {}
    for idx, (ts, raw_flow) in enumerate(samples):
        ts_utc = _to_utc(ts)
        dedup[ts_utc] = (idx, _valid_flow(raw_flow))

    ordered = sorted(dedup.items(), key=lambda item: (item[0], item[1][0]))
    if len(ordered) < 2:
        return []

    segments: list[tuple[datetime, datetime, float]] = []
    for (t_prev, (_, v_prev)), (t_curr, (_, v_curr)) in zip(ordered, ordered[1:], strict=False):
        dt_s = (t_curr - t_prev).total_seconds()
        if dt_s <= 0.0 or dt_s > MAX_SAMPLE_GAP_SECONDS:
            continue
        if v_prev is None or v_curr is None:
            continue
        if v_prev < MIN_FLOW_L_MIN:
            continue
        liters = v_prev * dt_s / 60.0
        if liters > 0.0:
            segments.append((t_prev, t_curr, liters))

    if not segments:
        return []

    merged: list[_MutableDraw] = [
        _MutableDraw(start=segments[0][0], end=segments[0][1], liters=segments[0][2])
    ]
    for seg_start, seg_end, seg_liters in segments[1:]:
        cur = merged[-1]
        pause_s = (seg_start - cur.end).total_seconds()
        if pause_s <= MAX_PAUSE_SECONDS:
            cur.end = seg_end
            cur.liters += seg_liters
        else:
            merged.append(_MutableDraw(start=seg_start, end=seg_end, liters=seg_liters))

    return [
        Draw(start=d.start, end=d.end, liters=d.liters)
        for d in merged
        if d.end > d.start and d.liters >= MIN_DRAW_LITERS
    ]


@dataclass(frozen=True, slots=True)
class _ObsDraw:
    day: date
    tod_min: float
    duration_s: float
    liters: float


@dataclass(frozen=True, slots=True)
class _SlotTemplate:
    tod_min: float
    duration_s: float
    liters: float


def _day_type(day: date, holidays: set[date]) -> str:
    if day in holidays:
        return _DAY_HOLIDAY
    if day.weekday() >= 5:
        return _DAY_WEEKEND
    return _DAY_WORKDAY


def _tod_minutes(dt_local: datetime) -> float:
    return dt_local.hour * 60.0 + dt_local.minute + dt_local.second / 60.0


def _tod_distance(a: float, b: float) -> float:
    diff = abs(a - b) % 1440.0
    return min(diff, 1440.0 - diff)


def _circular_median_tod(values: Sequence[float]) -> float:
    ref = values[0]
    unwrapped = [ref + ((v - ref + 720.0) % 1440.0 - 720.0) for v in values]
    return median(unwrapped) % 1440.0


def _cluster_center(cluster: Sequence[_ObsDraw]) -> float:
    return _circular_median_tod([obs.tod_min for obs in cluster])


def _cluster_day_draws(day_draws: dict[date, list[_ObsDraw]]) -> list[list[_ObsDraw]]:
    all_obs = sorted(
        (obs for obs_list in day_draws.values() for obs in obs_list),
        key=lambda o: o.tod_min,
    )
    if not all_obs:
        return []

    # Pass 1: greedy seeding enforcing at most one draw per day per cluster.
    clusters: list[list[_ObsDraw]] = []
    for obs in all_obs:
        best_idx: int | None = None
        best_dist = CLUSTER_TOLERANCE_MINUTES + 1.0
        for idx, cluster in enumerate(clusters):
            if any(x.day == obs.day for x in cluster):
                continue
            dist = _tod_distance(obs.tod_min, _cluster_center(cluster))
            if dist <= CLUSTER_TOLERANCE_MINUTES and dist < best_dist:
                best_dist = dist
                best_idx = idx
        if best_idx is None:
            clusters.append([obs])
        else:
            clusters[best_idx].append(obs)

    # Pass 2: iterative 1-to-1 per-day reassignment + disjoint cluster merging.
    for _ in range(3):
        centers = [_cluster_center(c) for c in clusters]
        reassigned: list[list[_ObsDraw]] = [[] for _ in clusters]
        extra: list[list[_ObsDraw]] = []

        for obs_list in day_draws.values():
            pairs = [
                (_tod_distance(obs.tod_min, center), obs_idx, ci)
                for obs_idx, obs in enumerate(obs_list)
                for ci, center in enumerate(centers)
                if _tod_distance(obs.tod_min, center) <= CLUSTER_TOLERANCE_MINUTES
            ]
            pairs.sort()
            used_obs: set[int] = set()
            used_clusters: set[int] = set()
            for _, obs_idx, ci in pairs:
                if obs_idx in used_obs or ci in used_clusters:
                    continue
                used_obs.add(obs_idx)
                used_clusters.add(ci)
                reassigned[ci].append(obs_list[obs_idx])
            for obs_idx, obs in enumerate(obs_list):
                if obs_idx not in used_obs:
                    extra.append([obs])

        merged = [c for c in reassigned if c] + extra

        # Merge disjoint clusters whose centers drifted within tolerance.
        did_merge = True
        while did_merge:
            did_merge = False
            best_pair: tuple[float, int, int] | None = None
            for i in range(len(merged)):
                days_i = {x.day for x in merged[i]}
                ci = _cluster_center(merged[i])
                for j in range(i + 1, len(merged)):
                    if not days_i.isdisjoint(x.day for x in merged[j]):
                        continue
                    dist = _tod_distance(ci, _cluster_center(merged[j]))
                    if dist <= CLUSTER_TOLERANCE_MINUTES and (
                        best_pair is None or dist < best_pair[0]
                    ):
                        best_pair = (dist, i, j)
            if best_pair is not None:
                _, i, j = best_pair
                merged[i] = merged[i] + merged[j]
                del merged[j]
                did_merge = True

        clusters = merged

    return clusters


def _learn_templates(
    history_local: Sequence[tuple[datetime, datetime, float]],
    eligible_days: set[date],
    holidays: set[date],
) -> dict[str, list[_SlotTemplate]]:
    days_by_type: dict[str, set[date]] = {
        _DAY_WORKDAY: set(),
        _DAY_WEEKEND: set(),
        _DAY_HOLIDAY: set(),
    }
    for d in eligible_days:
        days_by_type[_day_type(d, holidays)].add(d)

    draws_by_type: dict[str, dict[date, list[_ObsDraw]]] = {
        _DAY_WORKDAY: {},
        _DAY_WEEKEND: {},
        _DAY_HOLIDAY: {},
    }
    for start_loc, end_loc, liters in history_local:
        d = start_loc.date()
        if d not in eligible_days:
            continue
        dur_s = (end_loc.astimezone(UTC) - start_loc.astimezone(UTC)).total_seconds()
        if dur_s <= 0.0 or liters < MIN_DRAW_LITERS:
            continue
        dtype = _day_type(d, holidays)
        draws_by_type[dtype].setdefault(d, []).append(
            _ObsDraw(day=d, tod_min=_tod_minutes(start_loc), duration_s=dur_s, liters=liters)
        )

    templates: dict[str, list[_SlotTemplate]] = {}
    for dtype, days_set in days_by_type.items():
        n_days = len(days_set)
        if n_days < MIN_SAMPLE_DAYS:
            templates[dtype] = []
            continue
        clusters = _cluster_day_draws(draws_by_type[dtype])
        slots: list[_SlotTemplate] = []
        for cluster in clusters:
            n_occ = len({obs.day for obs in cluster})
            if n_occ < MIN_RECURRENCE_COUNT or (n_occ / n_days) < MIN_RECURRENCE_RATIO:
                continue
            slots.append(
                _SlotTemplate(
                    tod_min=_cluster_center(cluster),
                    duration_s=max(1.0, float(median(obs.duration_s for obs in cluster))),
                    liters=float(median(obs.liters for obs in cluster)),
                )
            )
        slots.sort(key=lambda s: s.tod_min)
        templates[dtype] = slots

    return templates


def _instantiate_slot(
    day: date, slot: _SlotTemplate, tz: tzinfo
) -> tuple[datetime, datetime, float]:
    total_seconds = round(slot.tod_min * 60.0)
    naive = datetime(day.year, day.month, day.day) + timedelta(seconds=total_seconds)
    # Round-trip through UTC so spring-forward nonexistent wall times resolve cleanly.
    start_local = naive.replace(tzinfo=tz).astimezone(UTC).astimezone(tz)
    end_local = (start_local.astimezone(UTC) + timedelta(seconds=slot.duration_s)).astimezone(tz)
    return start_local, end_local, slot.liters


def predict_draws(
    history: Sequence[Draw],
    now: datetime,
    covered_days: set[date],
    holidays: set[date],
) -> list[Draw]:
    """Predict recurring hot-water draws for the next 24 real hours from ``now``.

    * Learns only from complete local days in ``covered_days`` within the last 30
      calendar days strictly before ``now.date()`` (including zero-usage days).
    * Ignores any future draws (``draw.start >= now``).
    * Stratifies patterns by day type (workday, weekend, holiday); returns nothing
      for any day type with fewer than ``MIN_SAMPLE_DAYS`` covered days.
    * Preserves successive showers via 1-to-1 per-day clustering and uses median
      (conservative, outlier-resistant) volumes.
    * Suppresses upcoming slots already matched 1-to-1 by recent realized draws.
    """
    naive_mode = now.tzinfo is None
    local_tz: tzinfo = UTC if naive_mode else now.tzinfo  # type: ignore[assignment]
    now_local = now.replace(tzinfo=UTC) if naive_mode else now
    now_utc = now_local.astimezone(UTC)
    horizon_end_utc = now_utc + timedelta(hours=24)

    today_local = now_local.date()
    window_start_day = today_local - timedelta(days=LOOKBACK_DAYS)
    eligible_days = {d for d in covered_days if window_start_day <= d < today_local}
    if not eligible_days:
        return []

    past_history_local: list[tuple[datetime, datetime, float]] = []
    realized_recent_utc: list[tuple[datetime, float]] = []
    realized_cutoff_utc = now_utc - timedelta(hours=REALIZED_LOOKBACK_HOURS)

    for draw in history:
        start_utc = _to_utc(draw.start)
        if start_utc >= now_utc:
            continue
        end_utc = _to_utc(draw.end)
        if end_utc <= start_utc or not math.isfinite(draw.liters) or draw.liters <= 0.0:
            continue
        start_loc = start_utc.astimezone(local_tz)
        end_loc = end_utc.astimezone(local_tz)
        past_history_local.append((start_loc, end_loc, float(draw.liters)))
        if start_utc >= realized_cutoff_utc and draw.liters >= MIN_DRAW_LITERS:
            realized_recent_utc.append((start_utc, float(draw.liters)))

    templates = _learn_templates(past_history_local, eligible_days, holidays)

    # Candidate days spanning [now - 12h, now + 24h] so realized draws can match
    # earlier slots on the same day (preventing an already-done 07:00 shower from
    # cancelling an upcoming 07:20 successive shower).
    first_cand_day = realized_cutoff_utc.astimezone(local_tz).date()
    last_cand_day = horizon_end_utc.astimezone(local_tz).date()
    candidates: list[tuple[datetime, datetime, float]] = []
    day_cursor = first_cand_day
    while day_cursor <= last_cand_day:
        for slot in templates.get(_day_type(day_cursor, holidays), ()):
            candidates.append(_instantiate_slot(day_cursor, slot, local_tz))
        day_cursor += timedelta(days=1)

    if not candidates:
        return []

    # 1-to-1 greedy closest-in-time matching between realized draws and candidates.
    match_tol_s = REALIZED_MATCH_TOLERANCE_MINUTES * 60.0
    cand_utc = [(c_start.astimezone(UTC), c_liters) for c_start, _, c_liters in candidates]
    pairs: list[tuple[float, int, int]] = []
    for r_idx, (r_start, r_liters) in enumerate(realized_recent_utc):
        for c_idx, (c_start, c_liters) in enumerate(cand_utc):
            if r_liters < REALIZED_MIN_VOLUME_RATIO * c_liters:
                continue
            dt_s = abs((r_start - c_start).total_seconds())
            if dt_s <= match_tol_s:
                pairs.append((dt_s, r_idx, c_idx))
    pairs.sort()

    matched_realized: set[int] = set()
    suppressed_candidates: set[int] = set()
    for _, r_idx, c_idx in pairs:
        if r_idx in matched_realized or c_idx in suppressed_candidates:
            continue
        matched_realized.add(r_idx)
        suppressed_candidates.add(c_idx)

    predictions: list[Draw] = []
    for c_idx, (c_start, c_end, c_liters) in enumerate(candidates):
        if c_idx in suppressed_candidates:
            continue
        c_start_utc = c_start.astimezone(UTC)
        if not (now_utc <= c_start_utc < horizon_end_utc):
            continue
        if naive_mode:
            predictions.append(
                Draw(
                    start=c_start.replace(tzinfo=None),
                    end=c_end.replace(tzinfo=None),
                    liters=c_liters,
                )
            )
        else:
            predictions.append(Draw(start=c_start, end=c_end, liters=c_liters))

    predictions.sort(key=lambda d: d.start)
    return predictions
