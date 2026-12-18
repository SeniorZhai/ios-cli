"""Unit tests for 4-coordinate-system and 4-orientation conversions."""

from __future__ import annotations

import pytest

from ios_cli.models import CoordSystem, DisplayMetrics, ExitCode, IosCliError, Orientation
from ios_cli.vision.coords import (
    physical_norm_to_visual_norm,
    px_to_coord,
    to_hid,
    visual_norm_to_physical_norm,
)


def test_portrait_px_pt_norm_hid_conversions() -> None:
    metrics = DisplayMetrics(width_px=1200, height_px=2400, scale=3.0, orientation=Orientation.PORTRAIT)

    assert to_hid(600, 1200, CoordSystem.PX, metrics) == (32768, 32768)
    assert to_hid(200, 400, CoordSystem.PT, metrics) == (32768, 32768)
    assert to_hid(0.5, 0.5, CoordSystem.NORM, metrics) == (32768, 32768)
    assert to_hid(12345, 54321, CoordSystem.HID) == (12345, 54321)

    assert px_to_coord(600, 1200, CoordSystem.PX, metrics) == (600, 1200)
    assert px_to_coord(600, 1200, CoordSystem.PT, metrics) == (200.0, 400.0)
    assert px_to_coord(600, 1200, CoordSystem.NORM, metrics) == (0.5, 0.5)
    assert px_to_coord(600, 1200, CoordSystem.HID, metrics) == (32768, 32768)


@pytest.mark.parametrize(
    "orientation",
    [
        Orientation.PORTRAIT,
        Orientation.PORTRAIT_UPSIDE_DOWN,
        Orientation.LANDSCAPE_LEFT,
        Orientation.LANDSCAPE_RIGHT,
    ],
)
def test_four_orientation_round_trip(orientation: Orientation) -> None:
    u, v = 0.25, 0.8
    pu, pv = visual_norm_to_physical_norm(u, v, orientation)
    ru, rv = physical_norm_to_visual_norm(pu, pv, orientation)
    assert ru == pytest.approx(u, abs=1e-9)
    assert rv == pytest.approx(v, abs=1e-9)


def test_landscape_left_and_right_corners() -> None:
    metrics = DisplayMetrics(width_px=2400, height_px=1200, scale=3.0)

    # Top-left visual (0, 0) under landscapeLeft -> physical (1, 0) -> (65535, 0)
    assert to_hid(0, 0, CoordSystem.PX, metrics, Orientation.LANDSCAPE_LEFT) == (65535, 0)
    # Top-left visual (0, 0) under landscapeRight -> physical (0, 1) -> (0, 65535)
    assert to_hid(0, 0, CoordSystem.PX, metrics, Orientation.LANDSCAPE_RIGHT) == (0, 65535)
    # Portrait upside down (0, 0) -> (65535, 65535)
    portrait_metrics = DisplayMetrics(width_px=1200, height_px=2400, scale=3.0)
    assert to_hid(0, 0, CoordSystem.PX, portrait_metrics, Orientation.PORTRAIT_UPSIDE_DOWN) == (65535, 65535)


def test_unknown_landscape_orientation_fails_closed() -> None:
    metrics = DisplayMetrics(width_px=2400, height_px=1200, scale=3.0, orientation=None)
    with pytest.raises(IosCliError) as exc_info:
        to_hid(1200, 600, CoordSystem.PX, metrics)
    assert exc_info.value.exit_code == ExitCode.OCR_RESOLVE_ERROR
    assert exc_info.value.code == "UNKNOWN_LANDSCAPE_ORIENTATION"


def test_out_of_range_hid_and_norm_rejected() -> None:
    with pytest.raises(IosCliError) as exc_hid:
        to_hid(70000, 100, CoordSystem.HID)
    assert exc_hid.value.exit_code == ExitCode.VALIDATION_ERROR

    with pytest.raises(IosCliError) as exc_norm:
        to_hid(1.2, 0.5, CoordSystem.NORM)
    assert exc_norm.value.exit_code == ExitCode.VALIDATION_ERROR
