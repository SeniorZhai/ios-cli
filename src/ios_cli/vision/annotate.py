"""Pillow bounding-box annotation, sidecar + PNG tEXt metadata, and region resolution."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw, ImageFont, PngImagePlugin

from ios_cli.models import CoordSystem, DisplayMetrics, ExitCode, IosCliError, MatchMode, Orientation
from ios_cli.vision.coords import px_to_coord

PNG_TEXT_KEY = "ios-cli-regions"
_HASH_REF_RE = re.compile(r"#(\d+)\b")


def sidecar_path_for(image_path: Path) -> Path:
    return Path(f"{image_path}.regions.json")


def _load_font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    candidates = [
        "/System/Library/Fonts/SFNS.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
    ]
    for font_path in candidates:
        if Path(font_path).is_file():
            try:
                return ImageFont.truetype(font_path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def annotate_screenshot(
    source_png: Path,
    output_png: Path,
    ocr_result: dict[str, Any],
    *,
    scale: float = 3.0,
    orientation: Optional[Orientation] = None,
) -> dict[str, Any]:
    """Draw #1..#N boxes onto output_png and persist metadata to both PNG tEXt and sidecar JSON."""
    src = Path(source_png)
    dst = Path(output_png)
    dst.parent.mkdir(parents=True, exist_ok=True)

    with Image.open(src) as img_raw:
        img = img_raw.convert("RGBA")
        width, height = img.size

    draw = ImageDraw.Draw(img)
    font_size = max(14, min(28, round(min(width, height) * 0.022)))
    font = _load_font(font_size)

    regions: list[dict[str, Any]] = list(ocr_result.get("regions") or [])
    for region in regions:
        x1, y1, x2, y2 = region["bbox_px"]
        label = region["label"]
        draw.rectangle([x1, y1, x2, y2], outline=(255, 59, 48, 255), width=2)

        text_bbox = draw.textbbox((0, 0), label, font=font)
        tw = text_bbox[2] - text_bbox[0]
        th = text_bbox[3] - text_bbox[1]
        pad = 3
        lx = x1
        ly = y1 - th - pad * 2
        if ly < 0:
            ly = y1 + 1
        if lx + tw + pad * 2 > width:
            lx = max(0, width - tw - pad * 2)
        draw.rectangle([lx, ly, lx + tw + pad * 2, ly + th + pad * 2], fill=(20, 20, 20, 230))
        draw.text((lx + pad, ly + pad - text_bbox[1]), label, fill=(255, 255, 255, 255), font=font)

    metadata: dict[str, Any] = {
        "schema_version": "1.0",
        "image": {"width_px": width, "height_px": height},
        "display": {"scale": float(scale)},
        "orientation": orientation.value if orientation else None,
        "regions": regions,
    }
    metadata_json = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))

    pnginfo = PngImagePlugin.PngInfo()
    pnginfo.add_text(PNG_TEXT_KEY, metadata_json)
    img.convert("RGB").save(dst, format="PNG", pnginfo=pnginfo)

    sc_path = sidecar_path_for(dst)
    sc_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {
        "annotated_path": str(dst),
        "regions_path": str(sc_path),
        "width_px": width,
        "height_px": height,
        "scale": float(scale),
        "orientation": metadata["orientation"],
        "region_count": len(regions),
        "metadata": metadata,
    }


def load_regions_metadata(path: Path) -> dict[str, Any]:
    """Load regions metadata from a .regions.json file, companion sidecar, or embedded PNG tEXt chunk."""
    target = Path(path)
    if not target.exists():
        raise IosCliError(ExitCode.OCR_RESOLVE_ERROR, "REGIONS_FILE_NOT_FOUND", f"File not found: {target}")

    if target.suffix.lower() == ".json":
        try:
            return json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise IosCliError(ExitCode.OCR_RESOLVE_ERROR, "REGIONS_JSON_INVALID", str(exc)) from exc

    # Check companion sidecar first
    sc = sidecar_path_for(target)
    if sc.is_file():
        try:
            return json.loads(sc.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass

    # Fallback to embedded PNG tEXt chunk
    try:
        with Image.open(target) as img:
            embedded = img.info.get(PNG_TEXT_KEY)
            if isinstance(embedded, str) and embedded.strip():
                return json.loads(embedded)
    except Exception as exc:
        raise IosCliError(
            ExitCode.OCR_RESOLVE_ERROR,
            "PNG_METADATA_READ_FAILED",
            f"Failed to read embedded OCR metadata from {target}: {exc}",
        ) from exc

    raise IosCliError(
        ExitCode.OCR_RESOLVE_ERROR,
        "REGIONS_METADATA_MISSING",
        f"No OCR regions metadata found in sidecar ({sc.name}) or PNG tEXt chunk '{PNG_TEXT_KEY}'.",
        hint="Capture with `ios screen capture --annotate -o <path>` first.",
    )


def resolve_target(
    metadata: dict[str, Any],
    *,
    template: Optional[str] = None,
    text: Optional[str] = None,
    regex: Optional[str] = None,
    region_id: Optional[int] = None,
    match: MatchMode = MatchMode.FIRST,
    coord: CoordSystem = CoordSystem.PX,
    orientation: Optional[Orientation] = None,
    scale_override: Optional[float] = None,
) -> dict[str, Any]:
    """Resolve UI regions by #N template, id, substring text, or regex into target coordinates."""
    selectors = sum(x is not None for x in (template, text, regex, region_id))
    if selectors != 1:
        raise IosCliError(
            ExitCode.VALIDATION_ERROR,
            "INVALID_RESOLVE_SELECTOR",
            "Specify exactly one of --string, --text, --regex, or --id.",
        )

    img_info = metadata.get("image") or {}
    disp_info = metadata.get("display") or {}
    meta_orient_raw = metadata.get("orientation")
    meta_orient = Orientation(meta_orient_raw) if meta_orient_raw else None
    eff_orient = orientation or meta_orient

    metrics = DisplayMetrics(
        width_px=int(img_info["width_px"]),
        height_px=int(img_info["height_px"]),
        scale=float(scale_override or disp_info.get("scale", 3.0)),
        orientation=eff_orient,
    )
    regions: list[dict[str, Any]] = list(metadata.get("regions") or [])
    by_id = {int(r["id"]): r for r in regions}

    def _format_match(r: dict[str, Any]) -> dict[str, Any]:
        cx, cy = r["center_px"]
        tx, ty = px_to_coord(cx, cy, coord, metrics, orientation=eff_orient)
        return {
            "id": int(r["id"]),
            "label": r["label"],
            "text": r["text"],
            "confidence": r.get("confidence"),
            "bbox_px": r["bbox_px"],
            "center_px": [cx, cy],
            "coord": coord.value,
            "x": tx,
            "y": ty,
        }

    if template is not None:
        refs = [int(m.group(1)) for m in _HASH_REF_RE.finditer(template)]
        if not refs:
            raise IosCliError(
                ExitCode.OCR_RESOLVE_ERROR,
                "NO_REGION_REFERENCE",
                f"Template {template!r} contains no '#N' region reference.",
            )
        resolved_items: list[dict[str, Any]] = []

        def _replace(m: re.Match[str]) -> str:
            rid = int(m.group(1))
            reg = by_id.get(rid)
            if reg is None:
                raise IosCliError(
                    ExitCode.OCR_RESOLVE_ERROR,
                    "REGION_ID_NOT_FOUND",
                    f"Region #{rid} was not found in metadata.",
                )
            formatted = _format_match(reg)
            resolved_items.append(formatted)
            return f"{formatted['x']} {formatted['y']}"

        rendered = _HASH_REF_RE.sub(_replace, template)
        return {
            "resolved_string": rendered,
            "coord": coord.value,
            "matches": resolved_items,
        }

    matched_regions: list[dict[str, Any]] = []
    if region_id is not None:
        reg = by_id.get(int(region_id))
        if reg is not None:
            matched_regions = [reg]
    elif text is not None:
        needle = text.lower()
        matched_regions = [r for r in regions if needle in str(r.get("text", "")).lower()]
    elif regex is not None:
        try:
            pattern = re.compile(regex)
        except re.error as exc:
            raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_REGEX", f"Invalid regex: {exc}") from exc
        matched_regions = [r for r in regions if pattern.search(str(r.get("text", "")))]

    if not matched_regions:
        raise IosCliError(
            ExitCode.OCR_RESOLVE_ERROR,
            "TARGET_NOT_FOUND",
            "No OCR region matched the requested selector.",
        )

    selected = matched_regions[:1] if match == MatchMode.FIRST else matched_regions
    formatted_matches = [_format_match(r) for r in selected]
    primary = formatted_matches[0]
    return {
        "resolved_string": f"{primary['x']} {primary['y']}",
        "coord": coord.value,
        "match_mode": match.value,
        "matches": formatted_matches,
    }
