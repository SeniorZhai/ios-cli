"""macOS Vision.framework OCR helper compilation, caching, and invocation."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional

from ios_cli.models import ExitCode, IosCliError
from ios_cli.security.redact import redact_text

DEFAULT_CACHE_DIR = Path.home() / ".cache" / "ios-cli" / "bin"
SWIFT_SOURCE_PATH = Path(__file__).with_name("vision_ocr.swift")

RunnerFn = Callable[..., subprocess.CompletedProcess[str]]


def swift_source_sha256(source_path: Path = SWIFT_SOURCE_PATH) -> str:
    return hashlib.sha256(source_path.read_bytes()).hexdigest()


def ensure_vision_binary(
    *,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    source_path: Path = SWIFT_SOURCE_PATH,
    runner: Optional[RunnerFn] = None,
) -> Path:
    """Compile and cache the native Swift Vision OCR binary keyed by source SHA-256."""
    digest = swift_source_sha256(source_path)
    binary_path = cache_dir / f"vision-ocr-{digest}"
    if binary_path.is_file() and os.access(binary_path, os.X_OK):
        return binary_path

    exec_fn = runner or subprocess.run
    if exec_fn is subprocess.run and shutil.which("swiftc") is None:
        raise IosCliError(
            ExitCode.DEVICE_OR_ENV_ERROR,
            "SWIFTC_NOT_FOUND",
            "`swiftc` was not found in PATH.",
            hint="Install Xcode Command Line Tools (`xcode-select --install`).",
        )

    cache_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="vision-ocr-", dir=str(cache_dir))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        cmd = [
            "swiftc",
            "-O",
            "-framework",
            "Vision",
            "-framework",
            "CoreGraphics",
            "-framework",
            "ImageIO",
            "-framework",
            "Foundation",
            str(source_path),
            "-o",
            str(tmp_path),
        ]
        proc = exec_fn(cmd, capture_output=True, text=True, timeout=120.0, check=False)
        if proc.returncode != 0:
            raise IosCliError(
                ExitCode.EXECUTION_ERROR,
                "VISION_OCR_COMPILE_FAILED",
                f"Failed to compile vision_ocr.swift: {redact_text((proc.stderr or proc.stdout or '').strip())}",
            )
        os.chmod(tmp_path, 0o755)
        os.replace(tmp_path, binary_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return binary_path


def run_vision_ocr(
    image_path: Path,
    *,
    languages: Optional[list[str]] = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    runner: Optional[RunnerFn] = None,
) -> dict[str, Any]:
    """Run native macOS Vision OCR on an image and return numbered, reading-order regions."""
    img = Path(image_path)
    if not img.is_file():
        raise IosCliError(ExitCode.VALIDATION_ERROR, "IMAGE_NOT_FOUND", f"Screenshot file not found: {img}")

    binary = ensure_vision_binary(cache_dir=cache_dir, runner=runner)
    langs = languages or ["zh-Hans", "en-US"]
    exec_fn = runner or subprocess.run
    cmd = [str(binary), str(img), "--lang", ",".join(langs)]
    try:
        proc = exec_fn(cmd, capture_output=True, text=True, timeout=60.0, check=False)
    except subprocess.TimeoutExpired as exc:
        raise IosCliError(ExitCode.EXECUTION_ERROR, "VISION_OCR_TIMEOUT", "Vision OCR timed out.") from exc

    if proc.returncode != 0:
        raise IosCliError(
            ExitCode.EXECUTION_ERROR,
            "VISION_OCR_FAILED",
            f"Vision OCR failed: {redact_text((proc.stderr or proc.stdout or '').strip())}",
        )

    try:
        raw = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise IosCliError(ExitCode.EXECUTION_ERROR, "VISION_OCR_BAD_JSON", f"Invalid Vision OCR JSON: {exc}") from exc

    width = int(raw["image_width"])
    height = int(raw["image_height"])
    observations = list(raw.get("observations") or [])

    # Sort stably top-to-bottom (row bucket ~1.5% of height), then left-to-right
    row_bucket = max(12, round(height * 0.015))
    observations.sort(key=lambda o: (int(o["bbox_px"][1]) // row_bucket, int(o["bbox_px"][0])))

    regions: list[dict[str, Any]] = []
    for idx, obs in enumerate(observations, start=1):
        regions.append(
            {
                "id": idx,
                "label": f"#{idx}",
                "text": obs["text"],
                "confidence": round(float(obs.get("confidence", 0.0)), 4),
                "bbox_px": [int(v) for v in obs["bbox_px"]],
                "center_px": [int(v) for v in obs["center_px"]],
                "norm_box": [
                    round(float(obs["norm_x"]), 6),
                    round(float(obs["norm_y"]), 6),
                    round(float(obs["norm_w"]), 6),
                    round(float(obs["norm_h"]), 6),
                ],
            }
        )

    return {
        "image_width": width,
        "image_height": height,
        "languages": langs,
        "regions": regions,
    }
