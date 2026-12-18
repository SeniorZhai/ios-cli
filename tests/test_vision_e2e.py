"""End-to-end test for real macOS Vision.framework OCR, Pillow annotation, metadata round-trip, and resolve."""

from __future__ import annotations

import json
import platform
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont

from ios_cli.models import CoordSystem, ExitCode, IosCliError, MatchMode, Orientation
from ios_cli.vision.annotate import (
    PNG_TEXT_KEY,
    annotate_screenshot,
    load_regions_metadata,
    resolve_target,
    sidecar_path_for,
)
from ios_cli.vision.ocr import ensure_vision_binary, run_vision_ocr


def _pick_cjk_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    ]
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _create_synthetic_ui_png(path: Path) -> None:
    img = Image.new("RGB", (900, 1600), color=(248, 249, 251))
    draw = ImageDraw.Draw(img)
    title_font = _pick_cjk_font(48)
    btn_font = _pick_cjk_font(42)

    draw.text((80, 120), "Settings", fill=(20, 20, 20), font=title_font)

    # Button 1 (English)
    draw.rounded_rectangle([80, 360, 820, 480], radius=16, fill=(255, 255, 255), outline=(200, 205, 212), width=3)
    draw.text((130, 395), "Account Security", fill=(15, 23, 42), font=btn_font)

    # Button 2 (Chinese)
    draw.rounded_rectangle([80, 620, 820, 740], radius=16, fill=(0, 122, 255))
    draw.text((340, 655), "立即确认", fill=(255, 255, 255), font=btn_font)

    # Button 3 (Mixed)
    draw.rounded_rectangle([80, 900, 820, 1020], radius=16, fill=(235, 238, 242))
    draw.text((280, 935), "Cancel 取消", fill=(30, 30, 30), font=btn_font)

    img.save(path, format="PNG")


@pytest.mark.skipif(platform.system() != "Darwin", reason="macOS Vision.framework required")
def test_real_vision_ocr_annotate_and_resolve_e2e(tmp_path: Path) -> None:
    raw_png = tmp_path / "synthetic.png"
    annotated_png = tmp_path / "annotated.png"
    cache_dir = tmp_path / "cache-bin"

    _create_synthetic_ui_png(raw_png)

    binary = ensure_vision_binary(cache_dir=cache_dir)
    assert binary.is_file()

    ocr_result = run_vision_ocr(raw_png, languages=["zh-Hans", "en-US"], cache_dir=cache_dir)
    assert ocr_result["image_width"] == 900
    assert ocr_result["image_height"] == 1600
    texts = [r["text"] for r in ocr_result["regions"]]
    joined = " | ".join(texts)
    assert "Settings" in joined
    assert any("确认" in t for t in texts)
    assert any("Cancel" in t or "取消" in t for t in texts)

    ann = annotate_screenshot(
        raw_png,
        annotated_png,
        ocr_result,
        scale=3.0,
        orientation=Orientation.PORTRAIT,
    )
    assert annotated_png.is_file()
    sc = sidecar_path_for(annotated_png)
    assert sc.is_file()
    assert ann["region_count"] == len(ocr_result["regions"])

    # Verify PNG tEXt chunk embedded
    with Image.open(annotated_png) as im:
        embedded_raw = im.info.get(PNG_TEXT_KEY)
        assert isinstance(embedded_raw, str)
        embedded_doc = json.loads(embedded_raw)
        assert len(embedded_doc["regions"]) == ann["region_count"]

    # Resolve via sidecar (--text Chinese -> HID coords)
    meta_sidecar = load_regions_metadata(annotated_png)
    res_zh = resolve_target(meta_sidecar, text="确认", coord=CoordSystem.HID)
    assert len(res_zh["matches"]) == 1
    match_zh = res_zh["matches"][0]
    assert 0 <= match_zh["x"] <= 65535
    assert 0 <= match_zh["y"] <= 65535

    # Remove sidecar and verify fallback to PNG tEXt chunk works seamlessly
    sc.unlink()
    meta_png = load_regions_metadata(annotated_png)
    res_tpl = resolve_target(meta_png, template="tap #1", coord=CoordSystem.PX)
    assert res_tpl["resolved_string"].startswith("tap ")

    res_regex = resolve_target(meta_png, regex="Settings|Account", match=MatchMode.ALL, coord=CoordSystem.PT)
    assert len(res_regex["matches"]) >= 2

    # Unmatched text must fail closed with exit code 6
    with pytest.raises(IosCliError) as exc_info:
        resolve_target(meta_png, text="NON_EXISTENT_WIDGET_999")
    assert exc_info.value.exit_code == ExitCode.OCR_RESOLVE_ERROR
