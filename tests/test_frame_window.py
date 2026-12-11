"""Tests for the pure relative frame-window policy."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from lookout.domain.frame_window import (
    MediaBounds,
    TimeWindow,
    WindowPolicy,
    evenly_spaced,
    fit_window_to_media,
    resolve_window,
    sampling_interval,
)


def test_default_window_is_five_seconds_before_and_after() -> None:
    anchor = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    window = resolve_window(anchor, [], WindowPolicy())
    assert window.duration_seconds == 10.0
    assert window.start == anchor - timedelta(seconds=5)
    assert window.end == anchor + timedelta(seconds=5)


def test_window_extends_to_cap_while_activity_continues() -> None:
    anchor = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    activity = [anchor - timedelta(seconds=s) for s in range(6, 41)]
    window = resolve_window(anchor, activity, WindowPolicy())
    assert (anchor - window.start).total_seconds() == 30.0
    assert window.extended_before == 25.0


def test_window_stops_after_five_seconds_quiet() -> None:
    anchor = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    short = [anchor - timedelta(seconds=s) for s in (6, 7, 8)]
    window = resolve_window(anchor, short, WindowPolicy())
    assert (anchor - window.start).total_seconds() == 10.0
    assert window.extended_before == 5.0


def test_post_side_extends_symmetrically() -> None:
    anchor = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    activity = [anchor + timedelta(seconds=s) for s in range(1, 21)]
    window = resolve_window(anchor, activity, WindowPolicy())
    assert (window.end - anchor).total_seconds() == 20.0


def test_sampling_interval_doubles_under_pressure() -> None:
    assert sampling_interval(0.5, pressure=True) == 1.0
    assert sampling_interval(0.5, pressure=False) == 0.5
    assert sampling_interval(4.0, pressure=True) == 5.0


def test_evenly_spaced_keeps_first_and_last() -> None:
    items = list(range(100))
    picked = evenly_spaced(items, 12)
    assert len(picked) == 12
    assert picked[0] == 0 and picked[-1] == 99


def test_evenly_spaced_returns_all_when_count_covers_items() -> None:
    assert evenly_spaced([1, 2, 3], 12) == [1, 2, 3]
    assert evenly_spaced([1, 2, 3], 1) == [1, 2, 3]


def test_fit_window_marks_clamped_media_and_subset() -> None:
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    # A request crossing the media start is clamped and marked.
    fitted, partial, reason = fit_window_to_media(
        TimeWindow(start=start - timedelta(seconds=2), end=start + timedelta(seconds=2)),
        MediaBounds(start, start + timedelta(seconds=4)),
    )
    assert fitted.start == start
    assert partial is True
    assert reason == "clamped_to_media"

    # A window inside longer media is an explicit analysis subset.
    _fitted, partial, reason = fit_window_to_media(
        TimeWindow(start=start + timedelta(seconds=2), end=start + timedelta(seconds=8)),
        MediaBounds(start, start + timedelta(seconds=10)),
    )
    assert partial is True
    assert reason == "analysis_window_subset"

    # A window covering the whole media is complete.
    _fitted, partial, reason = fit_window_to_media(
        TimeWindow(start=start, end=start + timedelta(seconds=10)),
        MediaBounds(start, start + timedelta(seconds=10)),
    )
    assert partial is False


def test_media_bounds_clamp_timestamps_to_media_edges() -> None:
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    end = start + timedelta(seconds=10)
    media = MediaBounds(start, end)
    assert media.clamp_moment(start - timedelta(seconds=1)) == start
    assert media.clamp_moment(end + timedelta(seconds=1)) == end

    clamped = media.clamp_window(
        TimeWindow(start=start - timedelta(seconds=5), end=end + timedelta(seconds=5))
    )
    assert clamped.start >= start
    assert clamped.end <= end
