"""Coordinate conversions across px, pt, norm, and CoreDevice HID (0..65535)."""

from __future__ import annotations

from typing import Optional

from ios_cli.models import CoordSystem, DisplayMetrics, ExitCode, IosCliError, Orientation


def resolve_orientation(
    width_px: int,
    height_px: int,
    orientation: Optional[Orientation],
) -> Orientation:
    """Resolve screen orientation; fail-closed for landscape when orientation is unknown."""
    if orientation is not None:
        return orientation
    if width_px > height_px:
        raise IosCliError(
            ExitCode.OCR_RESOLVE_ERROR,
            "UNKNOWN_LANDSCAPE_ORIENTATION",
            f"Image is landscape ({width_px}x{height_px}) but orientation is unknown.",
            hint="Pass --orientation landscapeLeft or --orientation landscapeRight instead of guessing.",
        )
    return Orientation.PORTRAIT


def visual_norm_to_physical_norm(u: float, v: float, orientation: Orientation) -> tuple[float, float]:
    """Inverse-rotate visual normalized coords (0..1) into physical portrait panel coords (0..1)."""
    if orientation == Orientation.PORTRAIT:
        return u, v
    if orientation == Orientation.PORTRAIT_UPSIDE_DOWN:
        return 1.0 - u, 1.0 - v
    if orientation == Orientation.LANDSCAPE_LEFT:
        return 1.0 - v, u
    if orientation == Orientation.LANDSCAPE_RIGHT:
        return v, 1.0 - u
    raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_ORIENTATION", f"Unsupported orientation: {orientation}")


def physical_norm_to_visual_norm(u_phys: float, v_phys: float, orientation: Orientation) -> tuple[float, float]:
    """Forward-rotate physical portrait panel coords (0..1) into visual normalized coords (0..1)."""
    if orientation == Orientation.PORTRAIT:
        return u_phys, v_phys
    if orientation == Orientation.PORTRAIT_UPSIDE_DOWN:
        return 1.0 - u_phys, 1.0 - v_phys
    if orientation == Orientation.LANDSCAPE_LEFT:
        return v_phys, 1.0 - u_phys
    if orientation == Orientation.LANDSCAPE_RIGHT:
        return 1.0 - v_phys, u_phys
    raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_ORIENTATION", f"Unsupported orientation: {orientation}")


def clamp_hid(value: float) -> int:
    return max(0, min(65535, round(value)))


def to_hid(
    x: float,
    y: float,
    coord: CoordSystem,
    metrics: Optional[DisplayMetrics] = None,
    orientation: Optional[Orientation] = None,
) -> tuple[int, int]:
    """Convert a point from px/pt/norm/hid into CoreDevice physical HID 0..65535."""
    if coord == CoordSystem.HID:
        if not (0 <= x <= 65535 and 0 <= y <= 65535):
            raise IosCliError(
                ExitCode.VALIDATION_ERROR,
                "HID_COORD_OUT_OF_RANGE",
                f"HID coordinates must be within 0..65535, got ({x}, {y}).",
            )
        return round(x), round(y)

    if coord == CoordSystem.NORM:
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            raise IosCliError(
                ExitCode.VALIDATION_ERROR,
                "NORM_COORD_OUT_OF_RANGE",
                f"Normalized coordinates must be within 0..1, got ({x}, {y}).",
            )
        u, v = float(x), float(y)
        if metrics is not None:
            eff_orient = resolve_orientation(metrics.width_px, metrics.height_px, orientation or metrics.orientation)
        else:
            eff_orient = orientation or Orientation.PORTRAIT
    else:
        if metrics is None or metrics.width_px <= 0 or metrics.height_px <= 0:
            raise IosCliError(
                ExitCode.VALIDATION_ERROR,
                "MISSING_DISPLAY_METRICS",
                f"Converting '{coord.value}' coordinates requires image/display dimensions.",
                hint="Pass --screenshot <annotated.png> or use --coord hid|norm.",
            )
        eff_orient = resolve_orientation(metrics.width_px, metrics.height_px, orientation or metrics.orientation)
        if coord == CoordSystem.PX:
            u = float(x) / float(metrics.width_px)
            v = float(y) / float(metrics.height_px)
        elif coord == CoordSystem.PT:
            u = (float(x) * metrics.scale) / float(metrics.width_px)
            v = (float(y) * metrics.scale) / float(metrics.height_px)
        else:
            raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_COORD_SYSTEM", f"Unsupported coord: {coord}")

    u_phys, v_phys = visual_norm_to_physical_norm(u, v, eff_orient)
    return clamp_hid(u_phys * 65535.0), clamp_hid(v_phys * 65535.0)


def px_to_coord(
    px_x: float,
    px_y: float,
    target: CoordSystem,
    metrics: DisplayMetrics,
    orientation: Optional[Orientation] = None,
) -> tuple[float | int, float | int]:
    """Convert screenshot pixel coordinates into the requested coordinate system."""
    if metrics.width_px <= 0 or metrics.height_px <= 0:
        raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_DISPLAY_METRICS", "Display dimensions must be positive.")

    if target == CoordSystem.PX:
        return round(px_x), round(px_y)
    if target == CoordSystem.PT:
        return round(px_x / metrics.scale, 2), round(px_y / metrics.scale, 2)
    if target == CoordSystem.NORM:
        return round(px_x / metrics.width_px, 6), round(px_y / metrics.height_px, 6)
    if target == CoordSystem.HID:
        return to_hid(px_x, px_y, CoordSystem.PX, metrics=metrics, orientation=orientation)
    raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_COORD_SYSTEM", f"Unsupported coord: {target}")
