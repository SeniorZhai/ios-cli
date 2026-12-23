"""Device selection and RSD tunnel routing (userspace -> native -> tunneld)."""

from __future__ import annotations

import contextlib
import os
import platform
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Optional

from ios_cli.models import DeviceSummary, ExitCode, IosCliError, TransportMode
from ios_cli.security.redact import redact_text


def _is_physical_device(device: DeviceSummary) -> bool:
    return device.reality is None or device.reality.strip().lower() == "physical"


def resolve_udid(
    explicit_udid: Optional[str],
    devices: list[DeviceSummary],
) -> str:
    """Resolve target device UDID from --udid, IOS_UDID, or single physical device."""
    target = (explicit_udid or os.environ.get("IOS_UDID") or "").strip()
    if target:
        if not devices:
            return target
        for dev in devices:
            if target in (dev.udid, dev.identifier, dev.name):
                return dev.udid
        raise IosCliError(
            ExitCode.DEVICE_OR_ENV_ERROR,
            "DEVICE_NOT_FOUND",
            f"Requested device '{target}' was not found among {len(devices)} connected device(s).",
            hint="Run `ios devices` to inspect connected devices and their UDIDs.",
        )

    physical_devices = [d for d in devices if _is_physical_device(d)]
    if len(physical_devices) == 0:
        if devices:
            raise IosCliError(
                ExitCode.DEVICE_OR_ENV_ERROR,
                "DEVICE_NOT_FOUND",
                "No physical iOS device found (only non-physical devices detected).",
                hint="Connect a paired physical iPhone via USB or Wi-Fi, or pass --udid <udid> explicitly.",
                retryable=True,
            )
        raise IosCliError(
            ExitCode.DEVICE_OR_ENV_ERROR,
            "DEVICE_NOT_FOUND",
            "No iOS device found.",
            hint="Connect a paired iPhone via USB or Wi-Fi and ensure it is trusted.",
            retryable=True,
        )
    if len(physical_devices) > 1:
        choices = ", ".join(f"{d.name or 'unnamed'} ({d.udid})" for d in physical_devices)
        raise IosCliError(
            ExitCode.DEVICE_OR_ENV_ERROR,
            "DEVICE_AMBIGUOUS",
            f"Multiple physical iOS devices detected ({len(physical_devices)}): {choices}.",
            hint="Specify --udid <udid> or set the IOS_UDID environment variable.",
        )
    return physical_devices[0].udid


async def _open_userspace_tunnel(udid: Optional[str]) -> tuple[Any, Callable[[], Awaitable[None]]]:
    from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel

    tunnel = UserspaceRsdTunnel(serial=udid)
    rsd = await tunnel.aopen()
    return rsd, tunnel.aclose


async def _open_native_tunnel(udid: Optional[str]) -> tuple[Any, Callable[[], Awaitable[None]]]:
    from pymobiledevice3.remote.native_tunnel import NativeRemotedTunnel

    tunnel = NativeRemotedTunnel(serial=udid)
    rsd = await tunnel.aopen()
    return rsd, tunnel.aclose


async def _open_tunneld_rsd(udid: Optional[str]) -> tuple[Any, Callable[[], Awaitable[None]]]:
    from pymobiledevice3.tunneld.api import get_tunneld_devices

    rsds = await get_tunneld_devices()
    if not rsds:
        raise IosCliError(
            ExitCode.CONNECTION_ERROR,
            "TUNNELD_UNAVAILABLE",
            "No devices available from tunneld.",
            hint="Start tunneld (`sudo pymobiledevice3 remote tunneld`) or use userspace/native transport.",
            retryable=True,
        )
    chosen = None
    for rsd in rsds:
        if udid is None or getattr(rsd, "udid", None) == udid:
            chosen = rsd
            break
    for rsd in rsds:
        if rsd is not chosen:
            with contextlib.suppress(Exception):
                await rsd.close()
    if chosen is None:
        raise IosCliError(
            ExitCode.DEVICE_OR_ENV_ERROR,
            "DEVICE_NOT_FOUND",
            f"Device '{udid}' not found in tunneld.",
        )
    return chosen, chosen.close


@contextlib.asynccontextmanager
async def open_rsd_tunnel(
    udid: Optional[str],
    transport: TransportMode = TransportMode.AUTO,
    *,
    userspace_opener: Optional[Callable[[Optional[str]], Awaitable[tuple[Any, Callable[[], Awaitable[None]]]]]] = None,
    native_opener: Optional[Callable[[Optional[str]], Awaitable[tuple[Any, Callable[[], Awaitable[None]]]]]] = None,
    tunneld_opener: Optional[Callable[[Optional[str]], Awaitable[tuple[Any, Callable[[], Awaitable[None]]]]]] = None,
) -> AsyncIterator[tuple[Any, str]]:
    """Open an RSD tunnel with deterministic fallback: userspace -> native -> tunneld."""
    openers: dict[str, Callable[[Optional[str]], Awaitable[tuple[Any, Callable[[], Awaitable[None]]]]]] = {
        "userspace": userspace_opener or _open_userspace_tunnel,
        "native": native_opener or _open_native_tunnel,
        "tunneld": tunneld_opener or _open_tunneld_rsd,
    }

    if transport == TransportMode.AUTO:
        order = ["userspace", "native", "tunneld"] if platform.system() == "Darwin" else ["userspace", "tunneld"]
    else:
        order = [transport.value]

    errors: list[str] = []
    rsd: Any = None
    closer: Optional[Callable[[], Awaitable[None]]] = None
    chosen_transport: Optional[str] = None

    for name in order:
        try:
            rsd, closer = await openers[name](udid)
            chosen_transport = name
            break
        except IosCliError as exc:
            if transport != TransportMode.AUTO:
                raise
            errors.append(f"{name}: {exc.message}")
        except Exception as exc:
            exc_name = type(exc).__name__
            msg = redact_text(str(exc)) or exc_name
            if transport != TransportMode.AUTO:
                raise IosCliError(
                    ExitCode.CONNECTION_ERROR,
                    "TUNNEL_CONNECT_FAILED",
                    f"Failed to open {name} tunnel: {msg}",
                    hint="Ensure the iPhone is unlocked, paired, and reachable.",
                    retryable=True,
                ) from exc
            errors.append(f"{name}: {exc_name}: {msg}")

    if rsd is None or chosen_transport is None:
        raise IosCliError(
            ExitCode.CONNECTION_ERROR,
            "TUNNEL_CONNECT_FAILED",
            "All RSD tunnel transports failed: " + "; ".join(errors),
            hint="Verify the device is unlocked and paired, or run `ios devices` to check connectivity.",
            retryable=True,
        )

    try:
        yield rsd, chosen_transport
    finally:
        if closer is not None:
            with contextlib.suppress(Exception):
                await closer()
