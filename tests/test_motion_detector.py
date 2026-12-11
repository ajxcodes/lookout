"""Unit tests for the extracted per-camera motion scorer."""

from __future__ import annotations

import io

from PIL import Image

from lookout.adapters.continuous_recorder import MotionScorer


def _jpeg(seed: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 36), (seed % 255, 40, 90)).save(buf, format="JPEG")
    return buf.getvalue()


def test_motion_scorer_returns_zero_for_first_frame_and_tracks_difference() -> None:
    scorer = MotionScorer()

    assert scorer.score("cam1", _jpeg(10)) == 0.0
    different = scorer.score("cam1", _jpeg(200))
    assert different is not None and different > 0.015

    # A third camera's state is independent: its first frame is still 0.0.
    assert scorer.score("cam2", _jpeg(200)) == 0.0
    # The first camera keeps its own previous frame.
    assert scorer.score("cam1", _jpeg(200)) == 0.0


def test_motion_scorer_reset_drops_previous_frames() -> None:
    scorer = MotionScorer()
    scorer.score("cam1", _jpeg(10))
    scorer.score("cam1", _jpeg(200))
    scorer.reset("cam1")
    assert scorer.score("cam1", _jpeg(10)) == 0.0

    scorer.score("cam2", _jpeg(10))
    scorer.reset_all()
    assert scorer.score("cam2", _jpeg(10)) == 0.0


def test_motion_scorer_returns_none_for_invalid_frame() -> None:
    assert MotionScorer().score("cam1", b"not-a-jpeg") is None
