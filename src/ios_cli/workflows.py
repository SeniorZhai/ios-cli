"""Screen workflows use visual normalized points until the final backend call."""

from __future__ import annotations

import asyncio
import math
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Protocol

from PIL import Image

from ios_cli.backends.devicectl import DeviceCtlBackend
from ios_cli.backends.pmd3 import Pmd3Backend
from ios_cli.models import CoordSystem, ExitCode, IosCliError, Orientation, SwipeDirection, TransportMode
from ios_cli.router import open_rsd_tunnel
from ios_cli.vision.coords import resolve_orientation, to_hid
from ios_cli.vision.ocr import run_vision_ocr


class WaitBudget:
    """Include capture, cold compilation and OCR subprocesses in the polling timeout."""

    def __init__(self, seconds: float):
        if not math.isfinite(seconds) or seconds <= 0:
            raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_TIMEOUT", "Use a positive finite timeout.")
        self.deadline = time.monotonic() + seconds
        self.visible = []

    def run(self, *args, **kwargs):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise _miss(self.visible, "Wait timed out")
        kwargs["timeout"] = min(remaining, kwargs["timeout"])
        try:
            return subprocess.run(*args, **kwargs)
        except subprocess.TimeoutExpired as exc:
            if remaining > kwargs["timeout"]:
                raise
            raise _miss(self.visible, "Wait timed out") from exc


class Phone(Protocol):
    transport: str

    def capture(self, path: Path) -> None: ...
    def tap(self, x: float, y: float, orientation: Orientation) -> None: ...
    def scroll(self, x: float, y: float, dx: float, dy: float, orientation: Orientation) -> None: ...
    def navigate(self, action: str) -> None: ...
    def open_app(self, name: str) -> dict: ...


class CoreDevice:
    transport = "devicectl"

    def __init__(self, ctl: DeviceCtlBackend, udid: str, mode: TransportMode):
        self.ctl = ctl
        self.udid = udid
        self.mode = mode
        self.hid = Pmd3Backend()

    def _send(self, method, *args, **kwargs):
        async def run():
            async with open_rsd_tunnel(self.udid, self.mode) as (rsd, transport):
                self.transport = transport
                await method(rsd, *args, **kwargs)

        asyncio.run(run())

    def capture(self, path: Path) -> None:
        self.ctl.capture_screenshot(self.udid, path)

    def tap(self, x: float, y: float, orientation: Orientation) -> None:
        self._send(self.hid.tap, *to_hid(x, y, CoordSystem.NORM, orientation=orientation))

    def scroll(self, x: float, y: float, dx: float, dy: float, orientation: Orientation) -> None:
        start = to_hid(x - dx / 2, y - dy / 2, CoordSystem.NORM, orientation=orientation)
        end = to_hid(x + dx / 2, y + dy / 2, CoordSystem.NORM, orientation=orientation)
        self._send(self.hid.drag, *start, *end, steps=25, duration=0.4)

    def navigate(self, action: str) -> None:
        self._send(self.hid.press_button, "home", count=2 if action == "app-switcher" else 1)

    def open_app(self, name: str) -> dict:
        query = name.strip().casefold()
        candidates = {}
        for app in self.ctl.list_apps(self.udid, include_all=True):
            bundle = app.get("bundleIdentifier") or app.get("bundleID") or app.get("bundleId")
            if not bundle:
                continue
            labels = [app.get(key) for key in ("name", "displayName", "localizedName")]
            if query == bundle.casefold() or any(label and label.casefold() == query for label in labels):
                candidates[bundle] = next(filter(None, labels), bundle)
        if not candidates:
            raise IosCliError(ExitCode.OCR_RESOLVE_ERROR, "APP_NOT_FOUND", "No installed app matches that name.",
                              hint="Check ios app list --all and pass the exact name or bundle identifier.")
        if len(candidates) > 1:
            choices = ", ".join(f"{label} ({bundle})" for bundle, label in sorted(candidates.items()))
            raise IosCliError(ExitCode.VALIDATION_ERROR, "AMBIGUOUS_APP", f"Choose a bundle identifier from {choices}.",
                              data={"candidates": candidates})
        bundle = next(iter(candidates))
        self.ctl.launch_app(self.udid, bundle, terminate_existing=False)
        return {"name": candidates[bundle], "bundle_id": bundle}


def _region(value: str) -> tuple[float, float, float, float]:
    try:
        left, top, right, bottom = map(float, value.split(","))
        if 0 <= left < right <= 1 and 0 <= top < bottom <= 1:
            return left, top, right, bottom
    except ValueError:
        pass
    raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_REGION",
                      "Use normalized left,top,right,bottom in 0..1, with positive width and height.")


def _frame(phone: Phone, bounds: tuple, orientation: Orientation | None, *, ocr: bool, budget: WaitBudget | None):
    with tempfile.TemporaryDirectory(prefix="ios-screen-") as directory:
        path = Path(directory) / "frame.png"
        phone.capture(path)
        try:
            with Image.open(path) as image:
                w, h = image.size
                orient = resolve_orientation(w, h, orientation)
                left, top, right, bottom = bounds
                crop = image.crop((left * w, top * h, right * w, bottom * h))
                if not all(crop.size):
                    raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_REGION", "Region is smaller than a pixel.")
                signature = (crop.size, crop.convert("RGB").tobytes())
        except OSError as exc:
            raise IosCliError(ExitCode.EXECUTION_ERROR, "INVALID_CAPTURE", "Cannot read screenshot.") from exc
        regions = run_vision_ocr(path, runner=budget.run if budget else None)["regions"] if ocr else []
        boxes = []
        for region in regions:
            x, y = region["center_px"]
            if left <= x / w < right and top <= y / h < bottom:
                boxes.append({"text": region["text"], "confidence": region["confidence"], "x": x, "y": y,
                              "bbox_px": region["bbox_px"]})
        return {"width_px": w, "height_px": h, "orientation": orient, "coord": "px", "regions": boxes}, signature


def _match(frame: dict, text: str, exact: bool, nth: int) -> dict | None:
    query = text.strip().casefold()
    for box in frame["regions"]:
        label = box["text"].strip().casefold()
        if label == query or (not exact and query in label):
            nth -= 1
            if not nth:
                return box
    return None


def _miss(visible: list[str], reason: str, **extra) -> IosCliError:
    return IosCliError(ExitCode.OCR_RESOLVE_ERROR, "TARGET_MISSED", f"{reason}. Visible text {visible!r}",
                       data={"visible": visible, **extra})


def workflow(phone: Phone, action: str, *, text: str | None = None, exact: bool = False, nth: int = 1,
             region: str = "0,0,1,1", orientation: Orientation | None = None, timeout: float = 10,
             interval: float = 0.5, direction: SwipeDirection = SwipeDirection.DOWN, amount: float = 0.5,
             max_scrolls: int = 10, collect: bool = False, budget: WaitBudget | None = None) -> dict[str, Any]:
    if (text is not None and not text.strip()) or nth < 1:
        raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_TARGET", "Provide non-empty text and --nth >= 1.")
    if action in ("home", "app-switcher"):
        phone.navigate(action)
        return {"action": action}
    if action == "open":
        return phone.open_app(text.strip())
    if not (0 < amount <= 0.95 and max_scrolls >= 0 and math.isfinite(timeout) and timeout > 0
            and math.isfinite(interval) and interval > 0):
        raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_LIMIT",
                          "Use positive times, --amount in (0, 0.95] and --max-scrolls >= 0.")
    bounds = _region(region)
    left, top, right, bottom = bounds
    deadline = budget.deadline if budget else time.monotonic() + timeout
    previous = None
    stale = scrolls = 0
    items = {}
    visible = []
    waiting = action in ("wait-text", "wait-stable")
    while True:
        if waiting and time.monotonic() >= deadline:
            raise _miss(visible, "Wait timed out")
        frame, signature = _frame(phone, bounds, orientation, ocr=action != "wait-stable", budget=budget)
        visible = [box["text"] for box in frame["regions"]]
        if budget:
            budget.visible = visible
        if waiting and time.monotonic() > deadline:
            raise _miss(visible, "Wait timed out")
        if action == "read":
            return frame
        if action == "wait-stable" and previous == signature:
            return {"stable": True}
        hit = _match(frame, text, exact, nth) if text else None
        if action == "tap-text":
            if not hit:
                raise _miss(visible, "No matching occurrence")
            phone.tap(hit["x"] / frame["width_px"], hit["y"] / frame["height_px"], frame["orientation"])
            return {"match": hit, "coord": "px"}
        if action == "wait-text" and hit:
            return {"match": hit, "coord": "px"}
        if waiting:
            previous = signature
            time.sleep(max(0, min(interval, deadline - time.monotonic())))
            continue

        if collect:
            items.update(dict.fromkeys(visible))
        stale = stale + 1 if signature == previous else 0
        stop = None
        if hit:
            stop = "found"
        elif stale >= 2:
            stop = "reached-end"
        elif scrolls >= max_scrolls:
            stop = "max-scrolls"
        elif scrolls and not (text or collect):
            stop = "single"
        if stop:
            result = {"scrolls": scrolls, "stop": stop, "direction": direction, "items": list(items)}
            if text and not hit:
                raise _miss(visible, f"Target not found ({stop})", **result)
            return {**result, "match": hit, "visible": visible}
        previous = signature
        sx, sy = {"down": (0, -1), "up": (0, 1), "right": (-1, 0), "left": (1, 0)}[direction]
        phone.scroll((left + right) / 2, (top + bottom) / 2, sx * amount * (right - left),
                     sy * amount * (bottom - top), frame["orientation"])
        scrolls += 1
        time.sleep(interval)
