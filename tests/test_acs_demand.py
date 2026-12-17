"""Tests for pure ACS draw detection and 24-hour demand prediction."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.hass_solar_orchestrator.acs_demand import (
    Draw,
    detect_draws,
    predict_draws,
)

TZ = ZoneInfo("Europe/Madrid")


def _t(hour: int, minute: int = 0, second: int = 0, day: int = 1, tz=TZ) -> datetime:
    return datetime(2026, 11, day, hour, minute, second, tzinfo=tz)


# ------------------------------------------------------------------ detect_draws


def test_detect_draws_basic_integration_and_no_tail() -> None:
    assert detect_draws([]) == []
    assert detect_draws([(_t(7, 0), 8.0)]) == []
    # Ends on jump to 8.0 with no subsequent sample -> no invented tail.
    assert detect_draws([(_t(7, 0), 0.0), (_t(7, 1), 8.0)]) == []

    # 3 minutes at 8 L/min -> 24 L; stops at 07:04, no tail invented after 07:04.
    samples = [
        (_t(7, 0), 0.0),
        (_t(7, 1), 8.0),
        (_t(7, 2), 8.0),
        (_t(7, 3), 8.0),
        (_t(7, 4), 0.0),
        (_t(7, 5), 10.0),  # trailing single non-zero sample -> must not invent tail
    ]
    draws = detect_draws(samples)
    assert len(draws) == 1
    assert draws[0] == Draw(
        start=_t(7, 1).astimezone(UTC),
        end=_t(7, 4).astimezone(UTC),
        liters=24.0,
    )


def test_detect_draws_utc_real_time_across_dst() -> None:
    # Spring forward: 2026-03-29 02:00 -> 03:00 in Europe/Madrid.
    t0 = datetime(2026, 3, 29, 1, 59, tzinfo=TZ)
    t1 = datetime(2026, 3, 29, 3, 0, tzinfo=TZ)  # 1 real minute later
    t2 = datetime(2026, 3, 29, 3, 1, tzinfo=TZ)  # 2 real minutes later
    draws = detect_draws([(t0, 10.0), (t1, 10.0), (t2, 0.0)])
    assert len(draws) == 1
    assert draws[0].liters == 20.0
    assert (draws[0].end - draws[0].start) == timedelta(minutes=2)

    # Fall back: 2026-10-25 02:30+02:00 (fold=0) -> 02:00+01:00 (fold=1) = 30 real min.
    f0 = datetime(2026, 10, 25, 2, 58, tzinfo=TZ, fold=0)
    f1 = datetime(2026, 10, 25, 2, 0, tzinfo=TZ, fold=1)  # 2 real minutes later
    f2 = datetime(2026, 10, 25, 2, 1, tzinfo=TZ, fold=1)  # 3 real minutes later
    draws_fb = detect_draws([(f0, 8.0), (f1, 8.0), (f2, 0.0)])
    assert len(draws_fb) == 1
    assert draws_fb[0].liters == 24.0


def test_detect_draws_tolerates_brief_pause_and_splits_long_pause() -> None:
    # 60s pause inside a shower -> merged into one draw.
    samples = [
        (_t(7, 0), 8.0),
        (_t(7, 1), 8.0),
        (_t(7, 2), 0.0),
        (_t(7, 3), 8.0),
        (_t(7, 4), 8.0),
        (_t(7, 5), 0.0),
    ]
    merged = detect_draws(samples)
    assert len(merged) == 1
    assert merged[0].liters == 32.0
    assert merged[0].start == _t(7, 0).astimezone(UTC)
    assert merged[0].end == _t(7, 5).astimezone(UTC)

    # 180s pause -> two separate draws.
    samples_split = [
        (_t(7, 0), 8.0),
        (_t(7, 1), 8.0),
        (_t(7, 2), 0.0),
        (_t(7, 3), 0.0),
        (_t(7, 4), 0.0),
        (_t(7, 5), 8.0),
        (_t(7, 6), 8.0),
        (_t(7, 7), 0.0),
    ]
    split = detect_draws(samples_split)
    assert len(split) == 2
    assert [d.liters for d in split] == [16.0, 16.0]


def test_detect_draws_discards_noise_gaps_invalids_and_duplicates() -> None:
    # Low-flow noise & tiny short spike -> ignored.
    noise = [
        (_t(6, 0), 0.2),
        (_t(6, 1), 0.3),
        (_t(6, 2), 0.0),
        (_t(6, 3), 3.0),
        (_t(6, 3, 5), 0.0),  # 0.25 L spike
    ]
    assert detect_draws(noise) == []

    # Telemetry gap (10 min between 07:01 and 07:11) -> never integrated across gap.
    gap_samples = [
        (_t(7, 0), 8.0),
        (_t(7, 1), 8.0),  # 8 L on [07:00, 07:01]
        (_t(7, 11), 0.0),
    ]
    gap_draws = detect_draws(gap_samples)
    assert len(gap_draws) == 1
    assert gap_draws[0].liters == 8.0

    # Pure gap with only 2 points 10 min apart -> discarded.
    assert detect_draws([(_t(7, 0), 8.0), (_t(7, 10), 0.0)]) == []

    # Invalids, out-of-order, and duplicate timestamps (same instant in UTC & TZ).
    messy = [
        (_t(8, 2), 0.0),
        (_t(8, 1), 6.0),
        (_t(8, 1).astimezone(UTC), 9.0),  # duplicate instant -> latest (9.0) wins
        (_t(8, 0), 9.0),
        (_t(8, 1, 30), None),
        (_t(8, 1, 40), -5.0),
        (_t(8, 1, 50), math.nan),
        (_t(8, 1, 55), math.inf),
        (_t(8, 3), 0.0),
    ]
    # [08:00, 08:01] -> 9.0 L; invalid entries break [08:01, 08:02]; net = 9.0 L.
    messy_draws = detect_draws(messy)
    assert len(messy_draws) == 1
    assert messy_draws[0].liters == 9.0


# ------------------------------------------------------------------ predict_draws


def _make_draw(day: date, hour: int, minute: int, liters: float, dur_min: int = 5) -> Draw:
    start = datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)
    return Draw(start=start, end=start + timedelta(minutes=dur_min), liters=liters)


def test_predict_draws_insufficient_sample_returns_empty() -> None:
    now = datetime(2026, 12, 17, 6, 0, tzinfo=TZ)
    d1 = date(2026, 12, 15)
    d2 = date(2026, 12, 16)
    history = [_make_draw(d1, 7, 0, 38.0), _make_draw(d2, 7, 0, 38.0)]
    assert predict_draws(history, now, {d1, d2}, set()) == []
    assert predict_draws([], now, set(), set()) == []


def test_predict_draws_workday_weekend_holiday_and_zero_usage_days() -> None:
    # 2026-12-17 is Thursday (workday); 2026-12-18 is Friday (workday).
    now = datetime(2026, 12, 17, 6, 0, tzinfo=TZ)
    covered: set[date] = set()
    history: list[Draw] = []

    # 10 workdays in last 30 days: 8 with 07:00 shower (37 L), 2 zero-usage covered days.
    workdays = [date(2026, 12, d) for d in range(1, 17) if date(2026, 12, d).weekday() < 5]
    for i, wd in enumerate(workdays):
        covered.add(wd)
        if i < len(workdays) - 2:
            history.append(_make_draw(wd, 7, 0, 37.0))
    # One non-recurrent random draw on 1 workday -> must not be predicted.
    history.append(_make_draw(workdays[0], 14, 0, 30.0))

    # 4 weekend days: shower at 10:00 (42 L).
    weekends = [date(2026, 12, 5), date(2026, 12, 6), date(2026, 12, 12), date(2026, 12, 13)]
    for we in weekends:
        covered.add(we)
        history.append(_make_draw(we, 10, 0, 42.0))

    preds = predict_draws(history, now, covered, set())
    assert len(preds) == 1
    assert preds[0].start == datetime(2026, 12, 17, 7, 0, tzinfo=TZ)
    assert preds[0].liters == 37.0

    # Zero-usage dilution: if only 2 of 10 workdays had a 16:00 draw, do not predict it.
    history_sparse = history + [
        _make_draw(workdays[0], 16, 0, 30.0),
        _make_draw(workdays[1], 16, 0, 30.0),
    ]
    preds_sparse = predict_draws(history_sparse, now, covered, set())
    assert [p.start.hour for p in preds_sparse] == [7]

    # Holiday stratification: if tomorrow (2026-12-18) is a holiday with no holiday history,
    # it must NOT inherit workday pattern.
    preds_hol = predict_draws(history, now, covered, {date(2026, 12, 18)})
    assert [p.start.date() for p in preds_hol] == [date(2026, 12, 17)]

    # With 3 past holidays having 09:30 (45 L), predict 09:30 on holiday.
    past_holidays = {date(2026, 11, 20), date(2026, 11, 25), date(2026, 12, 8)}
    hol_history = history + [_make_draw(h, 9, 30, 45.0) for h in past_holidays]
    preds_hol_ok = predict_draws(
        hol_history,
        datetime(2026, 12, 17, 18, 0, tzinfo=TZ),
        covered | past_holidays,
        past_holidays | {date(2026, 12, 18)},
    )
    assert len(preds_hol_ok) == 1
    assert preds_hol_ok[0].start == datetime(2026, 12, 18, 9, 30, tzinfo=TZ)
    assert preds_hol_ok[0].liters == 45.0


def test_predict_draws_lookback_30_days_no_future_and_conservative_volume() -> None:
    now = datetime(2026, 12, 17, 6, 0, tzinfo=TZ)
    old_days = {date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4)}
    recent_days = {
        date(2026, 12, 10),
        date(2026, 12, 11),
        date(2026, 12, 14),
        date(2026, 12, 15),
        date(2026, 12, 16),
    }
    history = [
        # Older than 30 days -> ignored.
        *[_make_draw(d, 15, 0, 50.0) for d in old_days],
        # Last 30 days with an extreme 120 L outlier -> median (38 L) stays conservative.
        _make_draw(date(2026, 12, 10), 7, 0, 36.0),
        _make_draw(date(2026, 12, 11), 7, 0, 38.0),
        _make_draw(date(2026, 12, 14), 7, 0, 37.0),
        _make_draw(date(2026, 12, 15), 7, 0, 40.0),
        _make_draw(date(2026, 12, 16), 7, 0, 120.0),
        # Future leak in history -> must be ignored.
        _make_draw(date(2026, 12, 17), 19, 0, 60.0),
        _make_draw(date(2026, 12, 18), 19, 0, 60.0),
        _make_draw(date(2026, 12, 19), 19, 0, 60.0),
    ]
    preds = predict_draws(history, now, old_days | recent_days, set())
    assert len(preds) == 1
    assert preds[0].start == datetime(2026, 12, 17, 7, 0, tzinfo=TZ)
    assert preds[0].liters == 38.0


def test_predict_draws_successive_showers_and_avoids_repeating_realized() -> None:
    days = [
        date(2026, 12, 10),
        date(2026, 12, 11),
        date(2026, 12, 14),
        date(2026, 12, 15),
        date(2026, 12, 16),
    ]
    history: list[Draw] = []
    for d in days:
        history.append(_make_draw(d, 7, 0, 35.0))
        history.append(_make_draw(d, 7, 20, 42.0))

    # Before both showers -> predicts both distinct draws in order.
    preds_both = predict_draws(history, datetime(2026, 12, 17, 6, 0, tzinfo=TZ), set(days), set())
    assert [(p.start.hour, p.start.minute, p.liters) for p in preds_both] == [
        (7, 0, 35.0),
        (7, 20, 42.0),
    ]

    # At 07:10, first shower happened early at 06:55 -> today's 07:20 MUST remain,
    # plus tomorrow's 07:00 (which is < 24h ahead).
    hist_one_done = history + [_make_draw(date(2026, 12, 17), 6, 55, 34.0)]
    preds_second = predict_draws(
        hist_one_done, datetime(2026, 12, 17, 7, 10, tzinfo=TZ), set(days), set()
    )
    assert [(p.start.day, p.start.hour, p.start.minute, p.liters) for p in preds_second] == [
        (17, 7, 20, 42.0),
        (18, 7, 0, 35.0),
    ]

    # At 07:10, BOTH showers happened early (06:45 and 07:05) -> neither repeated today,
    # only tomorrow's 07:00 remains within 24h.
    hist_both_done = hist_one_done + [_make_draw(date(2026, 12, 17), 7, 5, 40.0)]
    preds_none = predict_draws(
        hist_both_done, datetime(2026, 12, 17, 7, 10, tzinfo=TZ), set(days), set()
    )
    assert [(p.start.day, p.start.hour, p.start.minute, p.liters) for p in preds_none] == [
        (18, 7, 0, 35.0),
    ]

    # At 06:50, tiny 2 L handwash at 06:45 must NOT cancel the 07:00 shower.
    hist_handwash = history + [_make_draw(date(2026, 12, 17), 6, 45, 2.0, dur_min=1)]
    preds_after_wash = predict_draws(
        hist_handwash, datetime(2026, 12, 17, 6, 50, tzinfo=TZ), set(days), set()
    )
    assert [(p.start.day, p.start.hour, p.start.minute) for p in preds_after_wash] == [
        (17, 7, 0),
        (17, 7, 20),
    ]

    # At 07:05 with 06:50 realized shower: today's 07:00 is past/done,
    # tomorrow's 07:00 (23h55m ahead) MUST still be predicted!
    hist_single = [_make_draw(d, 7, 0, 35.0) for d in days] + [
        _make_draw(date(2026, 12, 17), 6, 50, 35.0)
    ]
    preds_tmrw = predict_draws(
        hist_single, datetime(2026, 12, 17, 7, 5, tzinfo=TZ), set(days), set()
    )
    assert len(preds_tmrw) == 1
    assert preds_tmrw[0].start == datetime(2026, 12, 18, 7, 0, tzinfo=TZ)


def test_predict_draws_24h_horizon_across_dst_and_naive_mode() -> None:
    # 2026-03-28 08:30+01:00 -> +24 real hours is 2026-03-29 09:30+02:00 (spring forward).
    workdays = [date(2026, 3, 24), date(2026, 3, 25), date(2026, 3, 26), date(2026, 3, 27)]
    weekends = [date(2026, 3, 14), date(2026, 3, 15), date(2026, 3, 21), date(2026, 3, 22)]
    history = [
        *[
            Draw(
                start=datetime(d.year, d.month, d.day, 9, 0, tzinfo=TZ),
                end=datetime(d.year, d.month, d.day, 9, 5, tzinfo=TZ),
                liters=36.0,
            )
            for d in weekends
        ],
        *[
            Draw(
                start=datetime(d.year, d.month, d.day, 10, 0, tzinfo=TZ),
                end=datetime(d.year, d.month, d.day, 10, 5, tzinfo=TZ),
                liters=40.0,
            )
            for d in workdays
        ],
    ]
    now = datetime(2026, 3, 28, 8, 30, tzinfo=TZ)
    preds = predict_draws(history, now, set(workdays + weekends), set())
    # Both 2026-03-28 09:00+01:00 and 2026-03-29 09:00+02:00 are within 24 real hours!
    assert [p.start for p in preds] == [
        datetime(2026, 3, 28, 9, 0, tzinfo=TZ),
        datetime(2026, 3, 29, 9, 0, tzinfo=TZ),
    ]

    # Naive now works cleanly without TypeError.
    naive_now = datetime(2026, 3, 27, 8, 0)
    naive_history = [
        Draw(
            d.start.astimezone(UTC).replace(tzinfo=None),
            d.end.astimezone(UTC).replace(tzinfo=None),
            d.liters,
        )
        for d in history
    ]
    naive_preds = predict_draws(
        naive_history,
        naive_now,
        set(workdays + weekends),
        set(),
    )
    assert len(naive_preds) == 1
    assert naive_preds[0].start.tzinfo is None
