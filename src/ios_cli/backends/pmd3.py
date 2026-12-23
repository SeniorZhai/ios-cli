"""pymobiledevice3 CoreDevice / HID / Pasteboard / ScreenCapture backend."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any, Optional

from ios_cli.models import ExitCode, FileDomain, IosCliError, TextInputMode
from ios_cli.security.redact import redact_clipboard, redact_text

# Hardware button (usage_page, usage_code) mappings for IndigoHIDService
HARDWARE_BUTTONS: dict[str, tuple[int, int]] = {
    "home": (0x0C, 0x40),
    "lock": (0x0C, 0x30),
    "volume-up": (0x0C, 0xE9),
    "volume-down": (0x0C, 0xEA),
}

# Named virtual keyboard keys (HID Usage Page 0x07)
NAMED_KEY_USAGES: dict[str, int] = {
    "enter": 0x28,
    "escape": 0x29,
    "backspace": 0x2A,
    "tab": 0x2B,
    "space": 0x2C,
    "right": 0x4F,
    "left": 0x50,
    "down": 0x51,
    "up": 0x52,
}

KEY_LEFT_SHIFT = 0xE1
KEY_LEFT_GUI = 0xE3
KEY_V = 0x19
DIGITIZER_SURFACE_MAIN_TOUCHSCREEN = 257
TOUCHSCREEN_STATE_CONTACT = 0xC2
TOUCHSCREEN_STATE_RELEASE = 0x02
HID_BUTTON_STATE_DOWN = 1
HID_BUTTON_STATE_UP = 2
MEDIA_IN_USE_ERROR_CODE = 9022


def map_pmd3_exception(exc: BaseException) -> IosCliError:
    """Translate pymobiledevice3 exceptions to deterministic IosCliError exit codes."""
    if isinstance(exc, IosCliError):
        return exc

    name = type(exc).__name__
    msg = redact_text(str(exc)) or name
    code = getattr(exc, "code", None)

    if name in ("DeviceNotFoundError", "NoDeviceConnectedError", "_RemotePairingDeviceNotFoundError"):
        return IosCliError(ExitCode.DEVICE_OR_ENV_ERROR, "DEVICE_NOT_FOUND", msg, retryable=True)
    if name in ("PasscodeRequiredError",):
        return IosCliError(
            ExitCode.CONNECTION_ERROR,
            "DEVICE_LOCKED",
            msg,
            hint="Unlock the iPhone with its passcode and retry.",
            retryable=True,
        )
    if name in ("NotPairedError", "NotTrustedError", "FatalPairingError", "PairingError"):
        return IosCliError(
            ExitCode.CONNECTION_ERROR,
            "DEVICE_UNPAIRED",
            msg,
            hint="Pair and trust this Mac on the iPhone.",
        )
    if name in (
        "InvalidServiceError",
        "NotMountedError",
        "DeveloperDiskImageNotFoundError",
        "DeveloperModeIsNotEnabledError",
        "DeviceFeatureNotSupportedError",
        "DeviceVersionNotSupportedError",
    ):
        return IosCliError(
            ExitCode.DEVICE_OR_ENV_ERROR,
            "DDI_OR_FEATURE_UNAVAILABLE",
            msg,
            hint="Ensure Developer Mode is enabled, DDI is mounted, and the iOS version supports this feature.",
        )
    if name in ("UserspaceTunnelUnavailableError", "TunneldConnectionError", "ConnectionTerminatedError", "_RemotePairingError"):
        return IosCliError(ExitCode.CONNECTION_ERROR, "TUNNEL_ERROR", msg, retryable=True)
    if name == "CoreDeviceError" and code == MEDIA_IN_USE_ERROR_CODE:
        return IosCliError(
            ExitCode.EXECUTION_ERROR,
            "MEDIA_STREAM_CONFLICT",
            msg,
            hint="Close Camera or Voice Memos on the iPhone and retry.",
            retryable=True,
        )
    return IosCliError(ExitCode.EXECUTION_ERROR, "PMD3_EXECUTION_ERROR", msg)


@contextlib.asynccontextmanager
async def guarded_touch_session(
    rsd: Any,
    *,
    display_id: int = 1,
    touch_session_factory: Optional[Any] = None,
    display_service_cls: Optional[Any] = None,
) -> AsyncIterator[Any]:
    """Wrap pymobiledevice3 touch_session and guarantee stop_media_stream(stop_all=True) on error."""
    if touch_session_factory is None:
        from pymobiledevice3.remote.core_device.hid_service import touch_session as touch_session_factory
    if display_service_cls is None:
        from pymobiledevice3.remote.core_device.display_service import DisplayService as display_service_cls

    errored = False
    try:
        async with touch_session_factory(rsd, display_id=display_id) as hid:
            yield hid
    except (asyncio.CancelledError, KeyboardInterrupt):
        errored = True
        raise
    except Exception as exc:
        errored = True
        raise map_pmd3_exception(exc) from exc
    finally:
        if errored:
            with contextlib.suppress(Exception):
                await display_service_cls.stop_all_streams(rsd)


@contextlib.asynccontextmanager
async def guarded_file_service(
    rsd: Any,
    domain: FileDomain,
    identifier: str = "",
    *,
    file_service_cls: Optional[Any] = None,
) -> AsyncIterator[Any]:
    """Open FileServiceService and always close it to prevent dtfileserviced hangs."""
    if file_service_cls is None:
        from pymobiledevice3.remote.core_device.file_service import Domain, FileServiceService

        domain_map = {
            FileDomain.APP: Domain.APP_DATA_CONTAINER,
            FileDomain.GROUP: Domain.APP_GROUP_DATA_CONTAINER,
            FileDomain.TMP: Domain.TEMPORARY,
            FileDomain.CRASH: Domain.SYSTEM_CRASH_LOGS,
        }
        svc = FileServiceService(rsd, domain_map[domain], identifier)
    else:
        svc = file_service_cls(rsd, domain, identifier)

    try:
        await svc.connect()
        yield svc
    except Exception as exc:
        raise map_pmd3_exception(exc) from exc
    finally:
        with contextlib.suppress(Exception):
            await svc.close()


async def _do_tap(hid: Any, x: int, y: int, *, hold: float = 0.05) -> None:
    await hid.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, x, y, service_id=DIGITIZER_SURFACE_MAIN_TOUCHSCREEN)
    await asyncio.sleep(hold)
    await hid.send_touchscreen(TOUCHSCREEN_STATE_RELEASE, x, y, service_id=DIGITIZER_SURFACE_MAIN_TOUCHSCREEN)


async def _do_drag(
    hid: Any,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    *,
    steps: int = 30,
    duration: float = 0.6,
) -> None:
    safe_steps = max(1, steps)
    interval = max(0.0, duration) / safe_steps
    for i in range(safe_steps):
        t = i / safe_steps
        x = round(x1 + (x2 - x1) * t)
        y = round(y1 + (y2 - y1) * t)
        await hid.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, x, y, service_id=DIGITIZER_SURFACE_MAIN_TOUCHSCREEN)
        if interval > 0:
            await asyncio.sleep(interval)
    await hid.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, x2, y2, service_id=DIGITIZER_SURFACE_MAIN_TOUCHSCREEN)
    await hid.send_touchscreen(TOUCHSCREEN_STATE_RELEASE, x2, y2, service_id=DIGITIZER_SURFACE_MAIN_TOUCHSCREEN)


def _is_ascii_typeable(text: str) -> bool:
    from pymobiledevice3.remote.core_device.hid_service import ASCII_TO_HID

    return all(ch in ASCII_TO_HID for ch in text)


async def _type_ascii_via_hid(
    hid: Any,
    kb_service_id: int,
    text: str,
    *,
    char_delay: float = 0.04,
    inter_delay: float = 0.02,
) -> None:
    from pymobiledevice3.remote.core_device.hid_service import ASCII_TO_HID

    for ch in text:
        mapping = ASCII_TO_HID.get(ch)
        if mapping is None:
            raise IosCliError(
                ExitCode.VALIDATION_ERROR,
                "UNSUPPORTED_HID_CHAR",
                f"Character {ch!r} is not supported in HID keyboard mode.",
                hint="Use `--mode auto` or `--mode paste` for non-ASCII / Unicode text.",
            )
        usage, needs_shift = mapping
        if needs_shift:
            await hid.send_keyboard(kb_service_id, (KEY_LEFT_SHIFT,))
            await asyncio.sleep(char_delay)
        usages = (KEY_LEFT_SHIFT, usage) if needs_shift else (usage,)
        await hid.send_keyboard(kb_service_id, usages)
        await asyncio.sleep(char_delay)
        await hid.send_keyboard(kb_service_id, ())
        await asyncio.sleep(inter_delay)


async def _paste_via_keyboard(
    rsd: Any,
    hid: Any,
    kb_service_id: int,
    text: str,
    *,
    char_delay: float = 0.04,
    pasteboard_service_cls: Optional[Any] = None,
) -> None:
    if pasteboard_service_cls is None:
        from pymobiledevice3.remote.core_device.pasteboard_service import PasteboardService as pasteboard_service_cls

    async with pasteboard_service_cls(rsd) as pb:
        await pb.set_text(text)

    await hid.send_keyboard(kb_service_id, (KEY_LEFT_GUI,))
    await asyncio.sleep(char_delay)
    await hid.send_keyboard(kb_service_id, (KEY_LEFT_GUI, KEY_V))
    await asyncio.sleep(char_delay)
    await hid.send_keyboard(kb_service_id, ())


class Pmd3Backend:
    """Async wrapper over pymobiledevice3 CoreDevice / HID services."""

    def __init__(
        self,
        *,
        touch_session_factory: Optional[Any] = None,
        display_service_cls: Optional[Any] = None,
        indigo_service_cls: Optional[Any] = None,
        pasteboard_service_cls: Optional[Any] = None,
        config_service_cls: Optional[Any] = None,
        orientation_service_cls: Optional[Any] = None,
        screen_capture_service_cls: Optional[Any] = None,
    ) -> None:
        self._touch_session_factory = touch_session_factory
        self._display_service_cls = display_service_cls
        self._indigo_service_cls = indigo_service_cls
        self._pasteboard_service_cls = pasteboard_service_cls
        self._config_service_cls = config_service_cls
        self._orientation_service_cls = orientation_service_cls
        self._screen_capture_service_cls = screen_capture_service_cls

    async def tap(self, rsd: Any, x: int, y: int, *, hold: float = 0.05) -> dict[str, Any]:
        async with guarded_touch_session(
            rsd,
            touch_session_factory=self._touch_session_factory,
            display_service_cls=self._display_service_cls,
        ) as hid:
            await _do_tap(hid, x, y, hold=hold)
        return {"action": "tap", "hid_x": x, "hid_y": y, "hold": hold}

    async def drag(
        self,
        rsd: Any,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        steps: int = 30,
        duration: float = 0.6,
    ) -> dict[str, Any]:
        async with guarded_touch_session(
            rsd,
            touch_session_factory=self._touch_session_factory,
            display_service_cls=self._display_service_cls,
        ) as hid:
            await _do_drag(hid, x1, y1, x2, y2, steps=steps, duration=duration)
        return {
            "action": "drag",
            "from": [x1, y1],
            "to": [x2, y2],
            "steps": steps,
            "duration": duration,
        }

    async def multi_tap(
        self,
        rsd: Any,
        positions: Sequence[tuple[int, int]],
        *,
        hold: float = 0.05,
    ) -> dict[str, Any]:
        async with guarded_touch_session(
            rsd,
            touch_session_factory=self._touch_session_factory,
            display_service_cls=self._display_service_cls,
        ) as hid:
            await hid.multi_tap(list(positions), service_id=DIGITIZER_SURFACE_MAIN_TOUCHSCREEN, hold=hold)
        return {"action": "multi-tap", "positions": [list(p) for p in positions], "hold": hold}

    async def multi_drag(
        self,
        rsd: Any,
        paths: Sequence[tuple[int, int, int, int]],
        *,
        steps: int = 30,
        duration: float = 0.6,
    ) -> dict[str, Any]:
        async with guarded_touch_session(
            rsd,
            touch_session_factory=self._touch_session_factory,
            display_service_cls=self._display_service_cls,
        ) as hid:
            await hid.multi_drag(list(paths), steps=steps, duration=duration, service_id=DIGITIZER_SURFACE_MAIN_TOUCHSCREEN)
        return {
            "action": "multi-drag",
            "paths": [list(p) for p in paths],
            "steps": steps,
            "duration": duration,
        }

    async def type_text(
        self,
        rsd: Any,
        text: str,
        *,
        mode: TextInputMode = TextInputMode.AUTO,
        char_delay: float = 0.04,
        inter_delay: float = 0.02,
        secret: bool = False,
    ) -> dict[str, Any]:
        use_paste = mode == TextInputMode.PASTE or (mode == TextInputMode.AUTO and not _is_ascii_typeable(text))
        async with guarded_touch_session(
            rsd,
            touch_session_factory=self._touch_session_factory,
            display_service_cls=self._display_service_cls,
        ) as hid:
            kb_id = await hid.create_keyboard_service()
            if use_paste:
                await _paste_via_keyboard(
                    rsd,
                    hid,
                    kb_id,
                    text,
                    char_delay=char_delay,
                    pasteboard_service_cls=self._pasteboard_service_cls,
                )
            else:
                await _type_ascii_via_hid(hid, kb_id, text, char_delay=char_delay, inter_delay=inter_delay)
        return {
            "action": "text",
            "mode_used": "paste" if use_paste else "hid",
            "length": len(text),
            "secret": secret,
        }

    async def press_key(
        self,
        rsd: Any,
        key_name: str,
        *,
        count: int = 1,
        char_delay: float = 0.04,
        inter_delay: float = 0.02,
    ) -> dict[str, Any]:
        key_lower = key_name.lower()
        usage = NAMED_KEY_USAGES.get(key_lower)
        if usage is None:
            raise IosCliError(
                ExitCode.VALIDATION_ERROR,
                "INVALID_KEY",
                f"Unknown key '{key_name}'. Supported keys: {', '.join(sorted(NAMED_KEY_USAGES))}.",
            )
        async with guarded_touch_session(
            rsd,
            touch_session_factory=self._touch_session_factory,
            display_service_cls=self._display_service_cls,
        ) as hid:
            kb_id = await hid.create_keyboard_service()
            for _ in range(count):
                await hid.send_keyboard(kb_id, (usage,))
                await asyncio.sleep(char_delay)
                await hid.send_keyboard(kb_id, ())
                await asyncio.sleep(inter_delay)
        return {"action": "key", "key": key_lower, "count": count}

    async def press_button(self, rsd: Any, button_name: str, *, hold: float = 0.08, count: int = 1) -> dict[str, Any]:
        btn = button_name.lower()
        mapping = HARDWARE_BUTTONS.get(btn)
        if mapping is None:
            raise IosCliError(
                ExitCode.VALIDATION_ERROR,
                "INVALID_BUTTON",
                f"Unknown hardware button '{button_name}'. Supported: {', '.join(sorted(HARDWARE_BUTTONS))}.",
            )
        indigo_cls = self._indigo_service_cls
        if indigo_cls is None:
            from pymobiledevice3.remote.core_device.hid_service import IndigoHIDService as indigo_cls
        page, code = mapping
        try:
            async with indigo_cls(rsd) as svc:
                for _ in range(count):
                    await svc.send_button(page, code, HID_BUTTON_STATE_DOWN)
                    await asyncio.sleep(hold)
                    await svc.send_button(page, code, HID_BUTTON_STATE_UP)
                    await asyncio.sleep(0.1)
        except Exception as exc:
            raise map_pmd3_exception(exc) from exc
        return {"action": "button", "button": btn}

    async def run_batch(self, rsd: Any, actions: list[dict[str, Any]]) -> dict[str, Any]:
        """Execute a sequence of HID/input actions inside ONE touch_session."""
        if not actions:
            raise IosCliError(ExitCode.VALIDATION_ERROR, "EMPTY_BATCH", "Batch contains no actions.")
        executed: list[dict[str, Any]] = []
        kb_id: Optional[int] = None

        async with guarded_touch_session(
            rsd,
            touch_session_factory=self._touch_session_factory,
            display_service_cls=self._display_service_cls,
        ) as hid:
            for idx, item in enumerate(actions):
                op = str(item.get("op") or item.get("action") or "").lower()
                if op == "tap":
                    await _do_tap(hid, int(item["x"]), int(item["y"]), hold=float(item.get("hold", 0.05)))
                    executed.append({"index": idx, "op": "tap"})
                elif op in ("drag", "swipe"):
                    await _do_drag(
                        hid,
                        int(item["x1"]),
                        int(item["y1"]),
                        int(item["x2"]),
                        int(item["y2"]),
                        steps=int(item.get("steps", 30)),
                        duration=float(item.get("duration", 0.6)),
                    )
                    executed.append({"index": idx, "op": op})
                elif op == "multi_tap":
                    positions = [(int(p[0]), int(p[1])) for p in item["positions"]]
                    await hid.multi_tap(
                        positions,
                        service_id=DIGITIZER_SURFACE_MAIN_TOUCHSCREEN,
                        hold=float(item.get("hold", 0.05)),
                    )
                    executed.append({"index": idx, "op": "multi_tap"})
                elif op == "multi_drag":
                    paths = [(int(p[0]), int(p[1]), int(p[2]), int(p[3])) for p in item["paths"]]
                    await hid.multi_drag(
                        paths,
                        steps=int(item.get("steps", 30)),
                        duration=float(item.get("duration", 0.6)),
                        service_id=DIGITIZER_SURFACE_MAIN_TOUCHSCREEN,
                    )
                    executed.append({"index": idx, "op": "multi_drag"})
                elif op == "text":
                    if kb_id is None:
                        kb_id = await hid.create_keyboard_service()
                    text = str(item["text"])
                    mode = TextInputMode(str(item.get("mode", "auto")).lower())
                    use_paste = mode == TextInputMode.PASTE or (
                        mode == TextInputMode.AUTO and not _is_ascii_typeable(text)
                    )
                    if use_paste:
                        await _paste_via_keyboard(
                            rsd,
                            hid,
                            kb_id,
                            text,
                            pasteboard_service_cls=self._pasteboard_service_cls,
                        )
                    else:
                        await _type_ascii_via_hid(hid, kb_id, text)
                    executed.append({"index": idx, "op": "text", "length": len(text)})
                elif op == "key":
                    if kb_id is None:
                        kb_id = await hid.create_keyboard_service()
                    key_lower = str(item["key"]).lower()
                    usage = NAMED_KEY_USAGES.get(key_lower)
                    if usage is None:
                        raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_KEY", f"Unknown key '{key_lower}'.")
                    for _ in range(int(item.get("count", 1))):
                        await hid.send_keyboard(kb_id, (usage,))
                        await asyncio.sleep(float(item.get("char_delay", 0.04)))
                        await hid.send_keyboard(kb_id, ())
                        await asyncio.sleep(float(item.get("inter_delay", 0.02)))
                    executed.append({"index": idx, "op": "key", "key": key_lower})
                elif op in ("sleep", "wait"):
                    await asyncio.sleep(float(item.get("seconds", item.get("duration", 0.5))))
                    executed.append({"index": idx, "op": "sleep"})
                else:
                    raise IosCliError(
                        ExitCode.VALIDATION_ERROR,
                        "INVALID_BATCH_OP",
                        f"Unsupported batch op at index {idx}: {op!r}",
                    )

        return {"executed_count": len(executed), "actions": executed}

    async def get_appearance(self, rsd: Any) -> dict[str, Any]:
        cls = self._config_service_cls
        if cls is None:
            from pymobiledevice3.remote.core_device.configuration_service import ConfigurationService as cls
        try:
            async with cls(rsd) as svc:
                style = await svc.get_user_interface_style()
        except Exception as exc:
            raise map_pmd3_exception(exc) from exc
        return {"style": style}

    async def set_appearance(self, rsd: Any, style: str) -> dict[str, Any]:
        if style not in ("dark", "light"):
            raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_STYLE", "Style must be 'dark' or 'light'.")
        cls = self._config_service_cls
        if cls is None:
            from pymobiledevice3.remote.core_device.configuration_service import ConfigurationService as cls
        try:
            async with cls(rsd) as svc:
                await svc.set_user_interface_style(style)
        except Exception as exc:
            raise map_pmd3_exception(exc) from exc
        return {"style": style}

    async def rotate(self, rsd: Any, direction: str) -> dict[str, Any]:
        if direction not in ("left", "right"):
            raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_DIRECTION", "Direction must be 'left' or 'right'.")
        cls = self._orientation_service_cls
        if cls is None:
            from pymobiledevice3.remote.core_device.orientation_service import OrientationService as cls
        try:
            async with cls(rsd) as svc:
                res = await svc.rotate(direction)
        except Exception as exc:
            raise map_pmd3_exception(exc) from exc
        return res

    async def get_pasteboard(self, rsd: Any) -> dict[str, Any]:
        cls = self._pasteboard_service_cls
        if cls is None:
            from pymobiledevice3.remote.core_device.pasteboard_service import PasteboardService as cls
        try:
            async with cls(rsd) as svc:
                text = await svc.get_text()
        except Exception as exc:
            raise map_pmd3_exception(exc) from exc
        return {"text": text, "redacted_preview": redact_clipboard(text)}

    async def set_pasteboard(self, rsd: Any, text: str) -> dict[str, Any]:
        cls = self._pasteboard_service_cls
        if cls is None:
            from pymobiledevice3.remote.core_device.pasteboard_service import PasteboardService as cls
        try:
            async with cls(rsd) as svc:
                await svc.set_text(text)
        except Exception as exc:
            raise map_pmd3_exception(exc) from exc
        return {"length": len(text), "redacted_preview": redact_clipboard(text)}

    async def capture_screenshot_fast(
        self,
        rsd: Any,
        output_path: Path,
        *,
        display_unique_id: Optional[str] = None,
    ) -> dict[str, Any]:
        cls = self._screen_capture_service_cls
        if cls is None:
            from pymobiledevice3.remote.core_device.screen_capture_service import ScreenCaptureService as cls
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            async with cls(rsd) as svc:
                res = await svc.capture_screenshot(display_unique_id=display_unique_id, requested_format="png")
        except Exception as exc:
            raise map_pmd3_exception(exc) from exc
        image_bytes = res.get("image")
        if not isinstance(image_bytes, (bytes, bytearray)):
            raise IosCliError(ExitCode.EXECUTION_ERROR, "SCREENSHOT_EMPTY", "Device returned empty screenshot payload.")
        out.write_bytes(bytes(image_bytes))
        return {
            "path": str(out),
            "display_unique_id": res.get("displayUniqueID"),
            "format": res.get("imageFormat", "png"),
            "bytes": len(image_bytes),
        }
