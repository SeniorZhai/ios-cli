"""Typer CLI entrypoint for `ios`."""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Optional

import typer
from PIL import Image, UnidentifiedImageError

from ios_cli import __version__
from ios_cli.backends.devicectl import DeviceCtlBackend
from ios_cli.backends.pmd3 import Pmd3Backend
from ios_cli.backends.xcodebuild import XcodeBuildBackend
from ios_cli.capabilities import build_capabilities_manifest
from ios_cli.models import (
    CoordSystem,
    DisplayMetrics,
    ExitCode,
    FileDomain,
    IosCliError,
    MatchMode,
    Orientation,
    ResponseEnvelope,
    SwipeDirection,
    TextInputMode,
    TransportMode,
)
from ios_cli.router import open_rsd_tunnel, resolve_udid
from ios_cli.security.redact import redact_obj, redact_text, redact_udid
from ios_cli.skill.installer import install_skills, read_skill_markdown
from ios_cli.vision.annotate import annotate_screenshot, load_regions_metadata, resolve_target
from ios_cli.vision.coords import to_hid
from ios_cli.vision.ocr import run_vision_ocr
from ios_cli.workflows import CoreDevice, WaitBudget, workflow


@dataclass
class CliConfig:
    udid: Optional[str] = None
    transport: TransportMode = TransportMode.AUTO
    as_json: bool = False
    timeout: float = 60.0
    redact_device_udid: bool = False


class IosGroup(typer.core.TyperGroup):
    def parse_args(self, ctx, args):
        ctx.meta["json_requested"] = "--json" in args
        try:
            return super().parse_args(ctx, args)
        except typer.core._click.exceptions.UsageError as exc:
            self._usage_error(ctx, exc)

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except typer.core._click.exceptions.UsageError as exc:
            self._usage_error(ctx, exc)

    def _usage_error(self, ctx, exc):
        if not ctx.meta.get("json_requested"):
            raise exc
        ctx.obj = ctx.obj or CliConfig()
        target = exc.ctx or ctx
        names = []
        while target.parent:
            names.append(target.info_name)
            target = target.parent
        command = ".".join(reversed(names)) or "ios"
        _fail(ctx, command, IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_ARGUMENTS",
                                       "Invalid arguments. Check command help."), as_json_override=True)


app = typer.Typer(
    cls=IosGroup,
    name="ios",
    help="Agent-friendly physical iOS device CLI.",
    no_args_is_help=True,
    add_completion=False,
)
screen_app = typer.Typer(help="Capture, annotate, read, resolve and wait for screen changes.", no_args_is_help=True)
input_app = typer.Typer(help="Inject touch, drag, swipe, keyboard, and hardware button input.", no_args_is_help=True)
device_app = typer.Typer(help="Control device appearance, orientation, and pasteboard.", no_args_is_help=True)
app_cmd = typer.Typer(help="Build, install, launch, stop, and inspect apps and sandbox files.", no_args_is_help=True)
skill_app = typer.Typer(help="Display or install the bundled ios-cli SKILL.md.", no_args_is_help=True)

app.add_typer(screen_app, name="screen")
app.add_typer(input_app, name="input")
app.add_typer(device_app, name="device")
app.add_typer(app_cmd, name="app")
app.add_typer(skill_app, name="skill")


def _cfg(ctx: typer.Context) -> CliConfig:
    if isinstance(ctx.obj, CliConfig):
        return ctx.obj
    cfg = CliConfig()
    ctx.obj = cfg
    return cfg


def _emit(
    ctx: typer.Context,
    command: str,
    *,
    data: Any = None,
    udid: Optional[str] = None,
    transport: Optional[str] = None,
    as_json_override: bool = False,
    plain_text: Optional[str] = None,
) -> None:
    cfg = _cfg(ctx)
    use_json = cfg.as_json or as_json_override
    display_udid = redact_udid(udid) if (udid and cfg.redact_device_udid) else udid
    if use_json:
        envelope = ResponseEnvelope(
            ok=True,
            command=command,
            udid=display_udid,
            transport=transport,
            data=data,
            error=None,
        )
        typer.echo(envelope.model_dump_json(indent=2))
        return
    if plain_text is not None:
        typer.echo(plain_text)
    else:
        typer.echo(json.dumps(data, ensure_ascii=False, indent=2))


def _fail(
    ctx: typer.Context,
    command: str,
    exc: IosCliError,
    *,
    udid: Optional[str] = None,
    transport: Optional[str] = None,
    as_json_override: bool = False,
) -> None:
    cfg = _cfg(ctx)
    use_json = cfg.as_json or as_json_override
    display_udid = redact_udid(udid) if (udid and cfg.redact_device_udid) else udid
    detail = exc.to_detail()
    detail.message = redact_text(detail.message)
    if detail.hint:
        detail.hint = redact_text(detail.hint)
    if use_json:
        envelope = ResponseEnvelope(
            ok=False,
            command=command,
            udid=display_udid,
            transport=transport,
            data=redact_obj(exc.data),
            error=detail,
        )
        typer.echo(envelope.model_dump_json(indent=2))
    else:
        typer.echo(f"Error [{detail.code}]: {detail.message}", err=True)
        if detail.hint:
            typer.echo(f"Hint: {detail.hint}", err=True)
    raise typer.Exit(int(exc.exit_code))


def _resolve_device_udid(cfg: CliConfig, backend: DeviceCtlBackend) -> str:
    if cfg.udid:
        return cfg.udid
    devices = backend.list_devices()
    return resolve_udid(cfg.udid, devices)


def _metrics_from_screenshot_or_device(
    screenshot: Optional[Path],
    udid: Optional[str],
    devicectl: DeviceCtlBackend,
    orientation: Optional[Orientation],
) -> Optional[DisplayMetrics]:
    if screenshot is not None:
        try:
            meta = load_regions_metadata(screenshot)
            img = meta.get("image") or {}
            disp = meta.get("display") or {}
            meta_orient = Orientation(meta["orientation"]) if meta.get("orientation") else None
            return DisplayMetrics(
                width_px=int(img["width_px"]),
                height_px=int(img["height_px"]),
                scale=float(disp.get("scale", 3.0)),
                orientation=orientation or meta_orient,
            )
        except IosCliError:
            if screenshot.is_file():
                try:
                    with Image.open(screenshot) as im:
                        w, h = im.size
                except (OSError, UnidentifiedImageError) as exc:
                    raise IosCliError(
                        ExitCode.VALIDATION_ERROR,
                        "INVALID_IMAGE_FILE",
                        f"Failed to open image '{screenshot}': {exc}",
                    ) from exc
                return DisplayMetrics(width_px=w, height_px=h, scale=3.0, orientation=orientation)
            raise
    if udid:
        metrics = devicectl.get_display_metrics(udid)
        if metrics is not None and orientation is not None:
            metrics.orientation = orientation
        return metrics
    return None


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"ios-cli {__version__}")
        raise typer.Exit(0)


@app.callback()
def root_callback(
    ctx: typer.Context,
    udid: Annotated[Optional[str], typer.Option(
        "--udid", envvar="IOS_UDID", help="Target a UDID. By default, select the only device marked physical."
    )] = None,
    transport: Annotated[TransportMode, typer.Option("--transport", help="RSD tunnel transport.")] = TransportMode.AUTO,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
    timeout: Annotated[float, typer.Option("--timeout", help="Command timeout in seconds.")] = 60.0,
    redact_device_udid: Annotated[bool, typer.Option("--redact-udid", help="Mask UDID in output.")] = False,
    version: Annotated[
        bool,
        typer.Option("--version", "-V", callback=_version_callback, is_eager=True, help="Show version and exit."),
    ] = False,
) -> None:
    _ = version
    ctx.obj = CliConfig(
        udid=udid,
        transport=transport,
        as_json=as_json,
        timeout=timeout,
        redact_device_udid=redact_device_udid,
    )


@app.command("devices")
def cmd_devices(
    ctx: typer.Context,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """List connected and paired iOS devices, including simulators."""
    cfg = _cfg(ctx)
    backend = DeviceCtlBackend(timeout=cfg.timeout)
    try:
        devices = backend.list_devices()
        data = [d.model_dump() for d in devices]
        if cfg.redact_device_udid:
            for item in data:
                item["udid"] = redact_udid(item.get("udid"))
        _emit(ctx, "devices", data={"devices": data, "count": len(data)}, transport="devicectl", as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "devices", exc, transport="devicectl", as_json_override=as_json)


@app.command("state")
def cmd_state(
    ctx: typer.Context,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Inspect device state (details, lock state, appearance, displays, DDI)."""
    cfg = _cfg(ctx)
    backend = DeviceCtlBackend(timeout=cfg.timeout)
    udid: Optional[str] = None
    try:
        udid = _resolve_device_udid(cfg, backend)
        state = backend.get_state(udid)
        _emit(ctx, "state", data=state, udid=udid, transport="devicectl", as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "state", exc, udid=udid, transport="devicectl", as_json_override=as_json)


@app.command("capabilities")
def cmd_capabilities(
    ctx: typer.Context,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Print machine-readable CLI capabilities, exit codes, and backend mapping."""
    manifest = build_capabilities_manifest(app)
    _emit(ctx, "capabilities", data=manifest, transport="local", as_json_override=as_json)


# ---------------------------------------------------------------------------
# screen subcommands
# ---------------------------------------------------------------------------
@screen_app.command("capture")
def cmd_screen_capture(
    ctx: typer.Context,
    output: Annotated[Path, typer.Option("-o", "--output", help="Destination PNG file path.")],
    annotate: Annotated[bool, typer.Option("-a", "--annotate", help="Run Vision OCR and draw #1..#N boxes.")] = False,
    fast: Annotated[bool, typer.Option("--fast", help="Use pymobiledevice3 ScreenCaptureService over RSD.")] = False,
    lang: Annotated[str, typer.Option("--lang", help="Comma-separated Vision OCR languages.")] = "zh-Hans,en-US",
    display_id: Annotated[Optional[str], typer.Option("--display-id", help="Optional display unique ID.")] = None,
    orientation: Annotated[Optional[Orientation], typer.Option("--orientation", help="Known screen orientation.")] = None,
    scale: Annotated[Optional[float], typer.Option("--scale", help="Override display scale factor (e.g. 2 or 3).")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Capture a device screenshot, optionally running macOS Vision OCR annotation."""
    cfg = _cfg(ctx)
    devicectl = DeviceCtlBackend(timeout=cfg.timeout)
    pmd3 = Pmd3Backend()
    udid: Optional[str] = None
    transport_used = "devicectl"
    try:
        udid = _resolve_device_udid(cfg, devicectl)
        if fast:
            async def _capture_fast() -> tuple[dict[str, Any], str]:
                async with open_rsd_tunnel(udid, cfg.transport) as (rsd, tname):
                    res = await pmd3.capture_screenshot_fast(rsd, output, display_unique_id=display_id)
                    return res, tname

            result, transport_used = asyncio.run(_capture_fast())
        else:
            result = devicectl.capture_screenshot(udid, output, display_unique_id=display_id)

        if annotate:
            eff_scale = scale
            if eff_scale is None:
                metrics = devicectl.get_display_metrics(udid)
                eff_scale = metrics.scale if metrics else 3.0
            langs = [part.strip() for part in lang.split(",") if part.strip()]
            ocr_res = run_vision_ocr(output, languages=langs)
            ann = annotate_screenshot(output, output, ocr_res, scale=eff_scale, orientation=orientation)
            result = {
                "path": str(output),
                "annotated": True,
                "regions_path": ann["regions_path"],
                "width_px": ann["width_px"],
                "height_px": ann["height_px"],
                "scale": ann["scale"],
                "orientation": ann["orientation"],
                "region_count": ann["region_count"],
                "regions": ocr_res["regions"],
            }
        else:
            try:
                with Image.open(output) as im:
                    w, h = im.size
            except (OSError, UnidentifiedImageError) as exc:
                raise IosCliError(
                    ExitCode.VALIDATION_ERROR,
                    "INVALID_IMAGE_FILE",
                    f"Failed to open captured image '{output}': {exc}",
                ) from exc
            result = {"path": str(output), "annotated": False, "width_px": w, "height_px": h}

        _emit(ctx, "screen.capture", data=result, udid=udid, transport=transport_used, as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "screen.capture", exc, udid=udid, transport=transport_used, as_json_override=as_json)


@screen_app.command("resolve")
def cmd_screen_resolve(
    ctx: typer.Context,
    source: Annotated[Path, typer.Option("--from", "--screenshot", help="Annotated PNG or .regions.json path.")],
    string: Annotated[Optional[str], typer.Option("--string", help="Template string containing #N references.")] = None,
    text: Annotated[Optional[str], typer.Option("--text", help="Case-insensitive substring match against OCR text.")] = None,
    regex: Annotated[Optional[str], typer.Option("--regex", help="Regex match against OCR text.")] = None,
    region_id: Annotated[Optional[int], typer.Option("--id", help="Exact numeric region ID.")] = None,
    match: Annotated[MatchMode, typer.Option("--match", help="Return first match or all matches.")] = MatchMode.FIRST,
    coord: Annotated[CoordSystem, typer.Option("--coord", help="Output coordinate system.")] = CoordSystem.PX,
    orientation: Annotated[Optional[Orientation], typer.Option("--orientation", help="Screen orientation override.")] = None,
    scale: Annotated[Optional[float], typer.Option("--scale", help="Scale override for pt conversion.")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Resolve UI element coordinates from an annotated screenshot or regions JSON."""
    try:
        meta = load_regions_metadata(source)
        resolved = resolve_target(
            meta,
            template=string,
            text=text,
            regex=regex,
            region_id=region_id,
            match=match,
            coord=coord,
            orientation=orientation,
            scale_override=scale,
        )
        _emit(
            ctx,
            "screen.resolve",
            data=resolved,
            transport="local",
            as_json_override=as_json,
            plain_text=resolved["resolved_string"],
        )
    except IosCliError as exc:
        _fail(ctx, "screen.resolve", exc, transport="local", as_json_override=as_json)


# ---------------------------------------------------------------------------
# input subcommands
# ---------------------------------------------------------------------------
JsonOption = Annotated[bool, typer.Option("--json", help="Emit a JSON envelope.")]
RegionOption = Annotated[str, typer.Option("--region", help="Normalized left,top,right,bottom.")]
OrientationOption = Annotated[Optional[Orientation], typer.Option("--orientation", help="Screen orientation.")]
ExactOption = Annotated[bool, typer.Option("--exact", help="Match the entire label, ignoring case.")]
NthOption = Annotated[int, typer.Option("--nth", help="Occurrence in reading order, starting at 1.")]


def _workflow(ctx: typer.Context, as_json: bool, **options: Any) -> None:
    cfg = _cfg(ctx)
    command = f"{ctx.parent.info_name}.{ctx.info_name}"
    phone = None
    udid = None
    try:
        budget = WaitBudget(options["timeout"]) if "timeout" in options else None
        ctl = DeviceCtlBackend(timeout=cfg.timeout, runner=budget.run if budget else None)
        udid = _resolve_device_udid(cfg, ctl)
        phone = CoreDevice(ctl, udid, cfg.transport)
        result = workflow(phone, ctx.info_name, budget=budget, **options)
        _emit(ctx, command, data=result, udid=udid, transport=phone.transport, as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, command, exc, udid=udid, transport=phone.transport if phone else None, as_json_override=as_json)


@screen_app.command("read")
def cmd_read(ctx: typer.Context, region: RegionOption = "0,0,1,1", orientation: OrientationOption = None,
             as_json: JsonOption = False) -> None:
    """Read visible labels and their tap centers in screenshot pixels."""
    _workflow(ctx, as_json, region=region, orientation=orientation)


@screen_app.command("wait-text")
def cmd_wait_text(ctx: typer.Context, text: str, exact: ExactOption = False, nth: NthOption = 1,
                  timeout: float = 10, interval: float = 0.5, region: RegionOption = "0,0,1,1",
                  orientation: OrientationOption = None, as_json: JsonOption = False) -> None:
    """Wait for a label within a timeout in seconds."""
    _workflow(ctx, as_json, text=text, exact=exact, nth=nth, timeout=timeout, interval=interval,
              region=region, orientation=orientation)


@screen_app.command("wait-stable")
def cmd_wait_stable(ctx: typer.Context, timeout: float = 10, interval: float = 0.5,
                    region: RegionOption = "0,0,1,1", orientation: OrientationOption = None,
                    as_json: JsonOption = False) -> None:
    """Wait for two identical pixel samples in a row. Exclude animations with --region."""
    _workflow(ctx, as_json, timeout=timeout, interval=interval, region=region, orientation=orientation)


@input_app.command("tap-text")
def cmd_tap_text(ctx: typer.Context, text: str, exact: ExactOption = False, nth: NthOption = 1,
                 region: RegionOption = "0,0,1,1", orientation: OrientationOption = None,
                 as_json: JsonOption = False) -> None:
    """Tap the requested case-insensitive substring or exact OCR label."""
    _workflow(ctx, as_json, text=text, exact=exact, nth=nth, region=region, orientation=orientation)


@input_app.command("scroll")
def cmd_scroll(
    ctx: typer.Context,
    direction: Annotated[SwipeDirection, typer.Argument(help="Content to reveal, opposite to finger motion.")],
    until: Annotated[Optional[str], typer.Option("--until", help="Stop at this label.")] = None,
    collect: Annotated[bool, typer.Option("--collect", help="Collect distinct labels in order.")] = False,
    exact: ExactOption = False, nth: NthOption = 1, amount: float = 0.5, max_scrolls: int = 10,
    interval: float = 0.5, region: RegionOption = "0,0,1,1", orientation: OrientationOption = None,
    as_json: JsonOption = False,
) -> None:
    """Scroll once or walk a list until a match, two unchanged frames or the limit."""
    _workflow(ctx, as_json, text=until, exact=exact, nth=nth, direction=direction, collect=collect,
              max_scrolls=max_scrolls, amount=amount, interval=interval, region=region, orientation=orientation)


@input_app.command("back")
def cmd_back(ctx: typer.Context, as_json: JsonOption = False) -> None:
    """Report that iOS has no system Back command."""
    error = IosCliError(ExitCode.VALIDATION_ERROR, "UNSUPPORTED_CAPABILITY", "iOS has no system Back command.")
    _fail(ctx, "input.back", error, as_json_override=as_json)


@input_app.command("home")
@input_app.command("app-switcher")
def cmd_navigate(ctx: typer.Context, as_json: JsonOption = False) -> None:
    """Show the Home Screen or the app switcher."""
    _workflow(ctx, as_json)


@app_cmd.command("open")
def cmd_open(ctx: typer.Context, name: str, as_json: JsonOption = False) -> None:
    """Open an installed app by exact localized name or bundle identifier."""
    _workflow(ctx, as_json, text=name)


@input_app.command("long-press")
def cmd_long_press(ctx: typer.Context, x: float, y: float, duration: float = 0.8,
                   coord: CoordSystem = CoordSystem.PX, screenshot: Optional[Path] = None,
                   orientation: OrientationOption = None, as_json: JsonOption = False) -> None:
    """Hold a point for the requested duration in seconds."""
    if not 0 < duration <= 60:
        _fail(ctx, "input.long-press", IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_DURATION",
                                                  "Use a duration in (0, 60]."), as_json_override=as_json)
    cmd_input_tap(ctx, x, y, coord, screenshot, orientation, duration, as_json)


@input_app.command("tap")
def cmd_input_tap(
    ctx: typer.Context,
    x: Annotated[float, typer.Argument(help="X coordinate.")],
    y: Annotated[float, typer.Argument(help="Y coordinate.")],
    coord: Annotated[CoordSystem, typer.Option("--coord", help="Input coordinate system.")] = CoordSystem.PX,
    screenshot: Annotated[Optional[Path], typer.Option("--screenshot", help="Screenshot for px/pt dimensions.")] = None,
    orientation: Annotated[Optional[Orientation], typer.Option("--orientation", help="Screen orientation.")] = None,
    hold: Annotated[float, typer.Option("--hold", help="Touch hold duration in seconds.")] = 0.05,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Tap at (x, y) using CoreDevice HID touchscreen."""
    cfg = _cfg(ctx)
    devicectl = DeviceCtlBackend(timeout=cfg.timeout)
    pmd3 = Pmd3Backend()
    udid: Optional[str] = None
    tname: Optional[str] = None
    try:
        udid = _resolve_device_udid(cfg, devicectl)
        metrics = None if coord == CoordSystem.HID else _metrics_from_screenshot_or_device(screenshot, udid, devicectl, orientation)
        hx, hy = to_hid(x, y, coord, metrics=metrics, orientation=orientation)

        async def _run() -> tuple[dict[str, Any], str]:
            async with open_rsd_tunnel(udid, cfg.transport) as (rsd, tn):
                return await pmd3.tap(rsd, hx, hy, hold=hold), tn

        res, tname = asyncio.run(_run())
        _emit(ctx, f"input.{ctx.info_name}", data=res, udid=udid, transport=tname, as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, f"input.{ctx.info_name}", exc, udid=udid, transport=tname, as_json_override=as_json)


@input_app.command("drag")
def cmd_input_drag(
    ctx: typer.Context,
    x1: Annotated[float, typer.Argument(help="Start X.")],
    y1: Annotated[float, typer.Argument(help="Start Y.")],
    x2: Annotated[float, typer.Argument(help="End X.")],
    y2: Annotated[float, typer.Argument(help="End Y.")],
    coord: Annotated[CoordSystem, typer.Option("--coord", help="Input coordinate system.")] = CoordSystem.PX,
    screenshot: Annotated[Optional[Path], typer.Option("--screenshot", help="Screenshot for px/pt dimensions.")] = None,
    orientation: Annotated[Optional[Orientation], typer.Option("--orientation", help="Screen orientation.")] = None,
    steps: Annotated[int, typer.Option("--steps", help="Interpolated steps.")] = 30,
    duration: Annotated[float, typer.Option("--duration", help="Drag duration in seconds.")] = 0.6,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Drag from (x1, y1) to (x2, y2)."""
    cfg = _cfg(ctx)
    devicectl = DeviceCtlBackend(timeout=cfg.timeout)
    pmd3 = Pmd3Backend()
    udid: Optional[str] = None
    tname: Optional[str] = None
    try:
        udid = _resolve_device_udid(cfg, devicectl)
        metrics = None if coord == CoordSystem.HID else _metrics_from_screenshot_or_device(screenshot, udid, devicectl, orientation)
        hx1, hy1 = to_hid(x1, y1, coord, metrics=metrics, orientation=orientation)
        hx2, hy2 = to_hid(x2, y2, coord, metrics=metrics, orientation=orientation)

        async def _run() -> tuple[dict[str, Any], str]:
            async with open_rsd_tunnel(udid, cfg.transport) as (rsd, tn):
                return await pmd3.drag(rsd, hx1, hy1, hx2, hy2, steps=steps, duration=duration), tn

        res, tname = asyncio.run(_run())
        _emit(ctx, "input.drag", data=res, udid=udid, transport=tname, as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "input.drag", exc, udid=udid, transport=tname, as_json_override=as_json)


@input_app.command("swipe")
def cmd_input_swipe(
    ctx: typer.Context,
    direction: Annotated[SwipeDirection, typer.Argument(help="Swipe direction: up, down, left, right.")],
    distance: Annotated[float, typer.Option("--distance", help="Normalized swipe distance (0.1..0.9).")] = 0.5,
    steps: Annotated[int, typer.Option("--steps", help="Interpolated steps.")] = 25,
    duration: Annotated[float, typer.Option("--duration", help="Swipe duration in seconds.")] = 0.35,
    orientation: Annotated[Optional[Orientation], typer.Option("--orientation", help="Screen orientation.")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Swipe in a cardinal direction across screen center."""
    cfg = _cfg(ctx)
    devicectl = DeviceCtlBackend(timeout=cfg.timeout)
    pmd3 = Pmd3Backend()
    udid: Optional[str] = None
    tname: Optional[str] = None
    try:
        if not (0.05 <= distance <= 0.95):
            raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_DISTANCE", "distance must be within 0.05..0.95.")
        half = distance / 2.0
        vecs = {
            SwipeDirection.UP: (0.5, 0.5 + half, 0.5, 0.5 - half),
            SwipeDirection.DOWN: (0.5, 0.5 - half, 0.5, 0.5 + half),
            SwipeDirection.LEFT: (0.5 + half, 0.5, 0.5 - half, 0.5),
            SwipeDirection.RIGHT: (0.5 - half, 0.5, 0.5 + half, 0.5),
        }
        u1, v1, u2, v2 = vecs[direction]
        udid = _resolve_device_udid(cfg, devicectl)
        hx1, hy1 = to_hid(u1, v1, CoordSystem.NORM, orientation=orientation)
        hx2, hy2 = to_hid(u2, v2, CoordSystem.NORM, orientation=orientation)

        async def _run() -> tuple[dict[str, Any], str]:
            async with open_rsd_tunnel(udid, cfg.transport) as (rsd, tn):
                res = await pmd3.drag(rsd, hx1, hy1, hx2, hy2, steps=steps, duration=duration)
                res["action"] = "swipe"
                res["direction"] = direction.value
                return res, tn

        res, tname = asyncio.run(_run())
        _emit(ctx, "input.swipe", data=res, udid=udid, transport=tname, as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "input.swipe", exc, udid=udid, transport=tname, as_json_override=as_json)


@input_app.command("multi-tap")
def cmd_input_multi_tap(
    ctx: typer.Context,
    coords: Annotated[list[float], typer.Argument(help="Pairs of X Y per finger (1..5 fingers).")],
    coord: Annotated[CoordSystem, typer.Option("--coord", help="Input coordinate system.")] = CoordSystem.HID,
    screenshot: Annotated[Optional[Path], typer.Option("--screenshot", help="Screenshot for px/pt dimensions.")] = None,
    orientation: Annotated[Optional[Orientation], typer.Option("--orientation", help="Screen orientation.")] = None,
    hold: Annotated[float, typer.Option("--hold", help="Hold duration in seconds.")] = 0.05,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Simultaneously tap with 1 to 5 fingers."""
    cfg = _cfg(ctx)
    devicectl = DeviceCtlBackend(timeout=cfg.timeout)
    pmd3 = Pmd3Backend()
    udid: Optional[str] = None
    tname: Optional[str] = None
    try:
        if len(coords) % 2 != 0 or not (2 <= len(coords) <= 10):
            raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_COORDS", "Provide 1..5 (X, Y) coordinate pairs.")
        udid = _resolve_device_udid(cfg, devicectl)
        metrics = None if coord == CoordSystem.HID else _metrics_from_screenshot_or_device(screenshot, udid, devicectl, orientation)
        positions = [
            to_hid(coords[i], coords[i + 1], coord, metrics=metrics, orientation=orientation)
            for i in range(0, len(coords), 2)
        ]

        async def _run() -> tuple[dict[str, Any], str]:
            async with open_rsd_tunnel(udid, cfg.transport) as (rsd, tn):
                return await pmd3.multi_tap(rsd, positions, hold=hold), tn

        res, tname = asyncio.run(_run())
        _emit(ctx, "input.multi-tap", data=res, udid=udid, transport=tname, as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "input.multi-tap", exc, udid=udid, transport=tname, as_json_override=as_json)


@input_app.command("multi-drag")
def cmd_input_multi_drag(
    ctx: typer.Context,
    coords: Annotated[list[float], typer.Argument(help="Groups of X1 Y1 X2 Y2 per finger (1..5 fingers).")],
    coord: Annotated[CoordSystem, typer.Option("--coord", help="Input coordinate system.")] = CoordSystem.HID,
    screenshot: Annotated[Optional[Path], typer.Option("--screenshot", help="Screenshot for px/pt dimensions.")] = None,
    orientation: Annotated[Optional[Orientation], typer.Option("--orientation", help="Screen orientation.")] = None,
    steps: Annotated[int, typer.Option("--steps", help="Interpolated steps.")] = 30,
    duration: Annotated[float, typer.Option("--duration", help="Drag duration in seconds.")] = 0.6,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Simultaneously drag 1 to 5 fingers (e.g. pinch / zoom)."""
    cfg = _cfg(ctx)
    devicectl = DeviceCtlBackend(timeout=cfg.timeout)
    pmd3 = Pmd3Backend()
    udid: Optional[str] = None
    tname: Optional[str] = None
    try:
        if len(coords) % 4 != 0 or not (4 <= len(coords) <= 20):
            raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_COORDS", "Provide 1..5 (X1 Y1 X2 Y2) groups.")
        udid = _resolve_device_udid(cfg, devicectl)
        metrics = None if coord == CoordSystem.HID else _metrics_from_screenshot_or_device(screenshot, udid, devicectl, orientation)
        paths: list[tuple[int, int, int, int]] = []
        for i in range(0, len(coords), 4):
            x1, y1 = to_hid(coords[i], coords[i + 1], coord, metrics=metrics, orientation=orientation)
            x2, y2 = to_hid(coords[i + 2], coords[i + 3], coord, metrics=metrics, orientation=orientation)
            paths.append((x1, y1, x2, y2))

        async def _run() -> tuple[dict[str, Any], str]:
            async with open_rsd_tunnel(udid, cfg.transport) as (rsd, tn):
                return await pmd3.multi_drag(rsd, paths, steps=steps, duration=duration), tn

        res, tname = asyncio.run(_run())
        _emit(ctx, "input.multi-drag", data=res, udid=udid, transport=tname, as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "input.multi-drag", exc, udid=udid, transport=tname, as_json_override=as_json)


@input_app.command("text")
def cmd_input_text(
    ctx: typer.Context,
    content: Annotated[Optional[str], typer.Argument(help="Text to type (omit when using --stdin).")] = None,
    use_stdin: Annotated[bool, typer.Option("--stdin", help="Read text from stdin.")] = False,
    mode: Annotated[TextInputMode, typer.Option("--mode", help="auto|hid|paste (paste supports CJK/Unicode).")] = TextInputMode.AUTO,
    secret: Annotated[bool, typer.Option("--secret", help="Mark input as sensitive (never echoed).")] = False,
    char_delay: Annotated[float, typer.Option("--char-delay", help="Key hold delay in seconds.")] = 0.04,
    inter_delay: Annotated[float, typer.Option("--inter-delay", help="Inter-key delay in seconds.")] = 0.02,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Type text via virtual HID keyboard or Pasteboard + Cmd+V."""
    cfg = _cfg(ctx)
    devicectl = DeviceCtlBackend(timeout=cfg.timeout)
    pmd3 = Pmd3Backend()
    udid: Optional[str] = None
    tname: Optional[str] = None
    try:
        text_val = sys.stdin.read() if use_stdin else content
        if text_val is None or text_val == "":
            raise IosCliError(ExitCode.VALIDATION_ERROR, "EMPTY_TEXT", "Provide text argument or pass --stdin.")
        udid = _resolve_device_udid(cfg, devicectl)

        async def _run() -> tuple[dict[str, Any], str]:
            async with open_rsd_tunnel(udid, cfg.transport) as (rsd, tn):
                return (
                    await pmd3.type_text(
                        rsd,
                        text_val,
                        mode=mode,
                        char_delay=char_delay,
                        inter_delay=inter_delay,
                        secret=secret,
                    ),
                    tn,
                )

        res, tname = asyncio.run(_run())
        _emit(ctx, "input.text", data=res, udid=udid, transport=tname, as_json_override=as_json)
    except IosCliError as exc:
        if secret and exc.code != "EMPTY_TEXT":
            exc = IosCliError(exc.exit_code, exc.code, "Secret input failed. Verify focus and input mode.")
        _fail(ctx, "input.text", exc, udid=udid, transport=tname, as_json_override=as_json)


@input_app.command("key")
def cmd_input_key(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Named key (enter, backspace, escape, tab, space, left, right, up, down).")],
    count: Annotated[int, typer.Option("--count", min=1, help="Number of key presses.")] = 1,
    char_delay: Annotated[float, typer.Option("--char-delay", help="Key hold delay in seconds.")] = 0.04,
    inter_delay: Annotated[float, typer.Option("--inter-delay", help="Inter-key delay in seconds.")] = 0.02,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Press a named virtual keyboard key."""
    cfg = _cfg(ctx)
    devicectl = DeviceCtlBackend(timeout=cfg.timeout)
    pmd3 = Pmd3Backend()
    udid: Optional[str] = None
    tname: Optional[str] = None
    try:
        udid = _resolve_device_udid(cfg, devicectl)

        async def _run() -> tuple[dict[str, Any], str]:
            async with open_rsd_tunnel(udid, cfg.transport) as (rsd, tn):
                return await pmd3.press_key(rsd, name, count=count, char_delay=char_delay, inter_delay=inter_delay), tn

        res, tname = asyncio.run(_run())
        _emit(ctx, "input.key", data=res, udid=udid, transport=tname, as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "input.key", exc, udid=udid, transport=tname, as_json_override=as_json)


@input_app.command("button")
def cmd_input_button(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Hardware button: home, lock, volume-up, volume-down.")],
    hold: Annotated[float, typer.Option("--hold", help="Button hold duration in seconds.")] = 0.08,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Press a physical hardware button via IndigoHIDService."""
    cfg = _cfg(ctx)
    devicectl = DeviceCtlBackend(timeout=cfg.timeout)
    pmd3 = Pmd3Backend()
    udid: Optional[str] = None
    tname: Optional[str] = None
    try:
        udid = _resolve_device_udid(cfg, devicectl)

        async def _run() -> tuple[dict[str, Any], str]:
            async with open_rsd_tunnel(udid, cfg.transport) as (rsd, tn):
                return await pmd3.press_button(rsd, name, hold=hold), tn

        res, tname = asyncio.run(_run())
        _emit(ctx, "input.button", data=res, udid=udid, transport=tname, as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "input.button", exc, udid=udid, transport=tname, as_json_override=as_json)


@input_app.command("batch")
def cmd_input_batch(
    ctx: typer.Context,
    file: Annotated[Optional[Path], typer.Option("--file", "-f", help="JSON file with list of actions.")] = None,
    use_stdin: Annotated[bool, typer.Option("--stdin", help="Read JSON action list from stdin.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Execute a sequence of HID actions inside a single touch_session."""
    cfg = _cfg(ctx)
    devicectl = DeviceCtlBackend(timeout=cfg.timeout)
    pmd3 = Pmd3Backend()
    udid: Optional[str] = None
    tname: Optional[str] = None
    try:
        if file is not None:
            try:
                raw = file.read_text(encoding="utf-8")
            except OSError as exc:
                raise IosCliError(
                    ExitCode.VALIDATION_ERROR,
                    "BATCH_FILE_READ_FAILED",
                    f"Failed to read batch file '{file}': {exc}",
                ) from exc
        elif use_stdin:
            raw = sys.stdin.read()
        else:
            raise IosCliError(ExitCode.VALIDATION_ERROR, "MISSING_BATCH_INPUT", "Specify --file <path> or --stdin.")
        try:
            actions = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_BATCH_JSON", f"Invalid JSON: {exc}") from exc
        if not isinstance(actions, list):
            raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_BATCH_FORMAT", "Batch input must be a JSON array.")

        udid = _resolve_device_udid(cfg, devicectl)

        async def _run() -> tuple[dict[str, Any], str]:
            async with open_rsd_tunnel(udid, cfg.transport) as (rsd, tn):
                return await pmd3.run_batch(rsd, actions), tn

        res, tname = asyncio.run(_run())
        _emit(ctx, "input.batch", data=res, udid=udid, transport=tname, as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "input.batch", exc, udid=udid, transport=tname, as_json_override=as_json)


# ---------------------------------------------------------------------------
# device subcommands
# ---------------------------------------------------------------------------
@device_app.command("appearance")
def cmd_device_appearance(
    ctx: typer.Context,
    action: Annotated[str, typer.Argument(help="'get' or 'set'.")] = "get",
    style: Annotated[Optional[str], typer.Argument(help="When setting: 'dark' or 'light'.")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Get or set device UI appearance (dark/light)."""
    cfg = _cfg(ctx)
    devicectl = DeviceCtlBackend(timeout=cfg.timeout)
    pmd3 = Pmd3Backend()
    udid: Optional[str] = None
    tname: Optional[str] = None
    try:
        udid = _resolve_device_udid(cfg, devicectl)

        async def _run() -> tuple[dict[str, Any], str]:
            async with open_rsd_tunnel(udid, cfg.transport) as (rsd, tn):
                if action == "get":
                    return await pmd3.get_appearance(rsd), tn
                if action == "set":
                    if not style:
                        raise IosCliError(ExitCode.VALIDATION_ERROR, "MISSING_STYLE", "Provide 'dark' or 'light'.")
                    return await pmd3.set_appearance(rsd, style), tn
                raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_ACTION", "Use 'get' or 'set'.")

        res, tname = asyncio.run(_run())
        _emit(ctx, "device.appearance", data=res, udid=udid, transport=tname, as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "device.appearance", exc, udid=udid, transport=tname, as_json_override=as_json)


@device_app.command("rotate")
def cmd_device_rotate(
    ctx: typer.Context,
    direction: Annotated[str, typer.Argument(help="'left' (CCW) or 'right' (CW).")],
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Rotate the device 90 degrees left or right."""
    cfg = _cfg(ctx)
    devicectl = DeviceCtlBackend(timeout=cfg.timeout)
    pmd3 = Pmd3Backend()
    udid: Optional[str] = None
    tname: Optional[str] = None
    try:
        udid = _resolve_device_udid(cfg, devicectl)

        async def _run() -> tuple[dict[str, Any], str]:
            async with open_rsd_tunnel(udid, cfg.transport) as (rsd, tn):
                return await pmd3.rotate(rsd, direction), tn

        res, tname = asyncio.run(_run())
        _emit(ctx, "device.rotate", data=res, udid=udid, transport=tname, as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "device.rotate", exc, udid=udid, transport=tname, as_json_override=as_json)


@device_app.command("pasteboard")
def cmd_device_pasteboard(
    ctx: typer.Context,
    action: Annotated[str, typer.Argument(help="'get' or 'set'.")] = "get",
    content: Annotated[Optional[str], typer.Argument(help="Text to copy when action is 'set'.")] = None,
    use_stdin: Annotated[bool, typer.Option("--stdin", help="Read clipboard text from stdin.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Read or write the device pasteboard."""
    cfg = _cfg(ctx)
    devicectl = DeviceCtlBackend(timeout=cfg.timeout)
    pmd3 = Pmd3Backend()
    udid: Optional[str] = None
    tname: Optional[str] = None
    try:
        udid = _resolve_device_udid(cfg, devicectl)

        async def _run() -> tuple[dict[str, Any], str]:
            async with open_rsd_tunnel(udid, cfg.transport) as (rsd, tn):
                if action == "get":
                    return await pmd3.get_pasteboard(rsd), tn
                if action == "set":
                    val = sys.stdin.read() if use_stdin else content
                    if val is None:
                        raise IosCliError(ExitCode.VALIDATION_ERROR, "MISSING_CONTENT", "Provide text or --stdin.")
                    return await pmd3.set_pasteboard(rsd, val), tn
                raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_ACTION", "Use 'get' or 'set'.")

        res, tname = asyncio.run(_run())
        _emit(ctx, "device.pasteboard", data=res, udid=udid, transport=tname, as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "device.pasteboard", exc, udid=udid, transport=tname, as_json_override=as_json)


# ---------------------------------------------------------------------------
# app subcommands
# ---------------------------------------------------------------------------
@app_cmd.command("list")
def cmd_app_list(
    ctx: typer.Context,
    include_all: Annotated[bool, typer.Option("--all", help="Include default and removable system apps.")] = False,
    bundle_id: Annotated[Optional[str], typer.Option("--bundle-id", help="Exact bundle ID filter.")] = None,
    search: Annotated[Optional[str], typer.Option("--search", help="Case-insensitive search filter.")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """List installed applications on the device."""
    cfg = _cfg(ctx)
    backend = DeviceCtlBackend(timeout=cfg.timeout)
    udid: Optional[str] = None
    try:
        udid = _resolve_device_udid(cfg, backend)
        apps = backend.list_apps(udid, include_all=include_all, bundle_id=bundle_id, search=search)
        _emit(ctx, "app.list", data={"apps": apps, "count": len(apps)}, udid=udid, transport="devicectl", as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "app.list", exc, udid=udid, transport="devicectl", as_json_override=as_json)


@app_cmd.command("install")
def cmd_app_install(
    ctx: typer.Context,
    app_path: Annotated[Path, typer.Argument(help="Path to .app bundle or .ipa.")],
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Install an app in-place, preserving existing app data."""
    cfg = _cfg(ctx)
    backend = DeviceCtlBackend(timeout=cfg.timeout)
    udid: Optional[str] = None
    try:
        udid = _resolve_device_udid(cfg, backend)
        res = backend.install_app(udid, app_path)
        _emit(ctx, "app.install", data=res, udid=udid, transport="devicectl", as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "app.install", exc, udid=udid, transport="devicectl", as_json_override=as_json)


@app_cmd.command("uninstall")
def cmd_app_uninstall(
    ctx: typer.Context,
    bundle_id: Annotated[str, typer.Argument(help="Bundle identifier to uninstall.")],
    confirm: Annotated[bool, typer.Option("--confirm", help="Required explicit confirmation for destructive uninstall.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Uninstall an app (requires explicit --confirm)."""
    cfg = _cfg(ctx)
    backend = DeviceCtlBackend(timeout=cfg.timeout)
    udid: Optional[str] = None
    try:
        from ios_cli.security.guards import require_uninstall_confirmation

        require_uninstall_confirmation(bundle_id, confirm)
        udid = _resolve_device_udid(cfg, backend)
        res = backend.uninstall_app(udid, bundle_id, confirm=confirm)
        _emit(ctx, "app.uninstall", data=res, udid=udid, transport="devicectl", as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "app.uninstall", exc, udid=udid, transport="devicectl", as_json_override=as_json)


@app_cmd.command("launch")
def cmd_app_launch(
    ctx: typer.Context,
    bundle_id: Annotated[str, typer.Argument(help="Bundle identifier to launch.")],
    terminate_existing: Annotated[bool, typer.Option("--terminate-existing/--no-terminate-existing")] = True,
    start_stopped: Annotated[bool, typer.Option("--start-stopped")] = False,
    arg: Annotated[Optional[list[str]], typer.Option("--arg", help="Launch argument (repeatable).")] = None,
    env: Annotated[Optional[list[str]], typer.Option("--env", help="Environment KEY=VAL (repeatable).")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Launch an installed application."""
    cfg = _cfg(ctx)
    backend = DeviceCtlBackend(timeout=cfg.timeout)
    udid: Optional[str] = None
    try:
        env_map: dict[str, str] = {}
        for item in env or []:
            if "=" not in item:
                raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_ENV", f"Expected KEY=VALUE, got {item!r}.")
            k, v = item.split("=", 1)
            env_map[k] = v
        udid = _resolve_device_udid(cfg, backend)
        res = backend.launch_app(
            udid,
            bundle_id,
            terminate_existing=terminate_existing,
            start_stopped=start_stopped,
            args=arg,
            env=env_map or None,
        )
        _emit(ctx, "app.launch", data=res, udid=udid, transport="devicectl", as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "app.launch", exc, udid=udid, transport="devicectl", as_json_override=as_json)


@app_cmd.command("stop")
def cmd_app_stop(
    ctx: typer.Context,
    target: Annotated[str, typer.Argument(help="Bundle identifier or numeric PID.")],
    force: Annotated[bool, typer.Option("--force", help="Send SIGKILL instead of terminate.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Stop a running application by bundle ID or PID."""
    cfg = _cfg(ctx)
    backend = DeviceCtlBackend(timeout=cfg.timeout)
    udid: Optional[str] = None
    try:
        udid = _resolve_device_udid(cfg, backend)
        res = backend.stop_app(udid, target, force=force)
        _emit(ctx, "app.stop", data=res, udid=udid, transport="devicectl", as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "app.stop", exc, udid=udid, transport="devicectl", as_json_override=as_json)


@app_cmd.command("signal")
def cmd_app_signal(
    ctx: typer.Context,
    pid: Annotated[int, typer.Argument(help="Target process ID.")],
    signal_name: Annotated[str, typer.Argument(help="Signal name or number (e.g. SIGTERM, SIGKILL).")],
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Send a POSIX signal to a running process."""
    cfg = _cfg(ctx)
    backend = DeviceCtlBackend(timeout=cfg.timeout)
    udid: Optional[str] = None
    try:
        udid = _resolve_device_udid(cfg, backend)
        res = backend.signal_process(udid, pid, signal_name)
        _emit(ctx, "app.signal", data=res, udid=udid, transport="devicectl", as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "app.signal", exc, udid=udid, transport="devicectl", as_json_override=as_json)


@app_cmd.command("open-url")
def cmd_app_open_url(
    ctx: typer.Context,
    url: Annotated[str, typer.Argument(help="URL or deep link to open on the device.")],
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Open a URL or custom scheme on the device."""
    cfg = _cfg(ctx)
    backend = DeviceCtlBackend(timeout=cfg.timeout)
    udid: Optional[str] = None
    try:
        udid = _resolve_device_udid(cfg, backend)
        res = backend.open_url(udid, url)
        _emit(ctx, "app.open-url", data=res, udid=udid, transport="devicectl", as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "app.open-url", exc, udid=udid, transport="devicectl", as_json_override=as_json)


@app_cmd.command("build")
def cmd_app_build(
    ctx: typer.Context,
    scheme: Annotated[str, typer.Option("--scheme", help="Xcode scheme name.")],
    project: Annotated[Optional[Path], typer.Option("--project", help="Path to .xcodeproj.")] = None,
    workspace: Annotated[Optional[Path], typer.Option("--workspace", help="Path to .xcworkspace.")] = None,
    configuration: Annotated[str, typer.Option("--configuration", help="Build configuration.")] = "Debug",
    derived_data: Annotated[Optional[Path], typer.Option("--derived-data", help="DerivedData directory.")] = None,
    destination: Annotated[str, typer.Option("--destination", help="xcodebuild destination.")] = "generic/platform=iOS",
    archs: Annotated[str, typer.Option("--archs", help="Target architectures.")] = "arm64",
    code_sign: Annotated[bool, typer.Option("--code-sign/--no-code-sign", help="Enable or disable code signing.")] = True,
    skip_package_plugin_validation: Annotated[
        bool,
        typer.Option("--skip-package-plugin-validation", help="Pass -skipPackagePluginValidation to xcodebuild."),
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Build an arm64 iOS app bundle via xcodebuild and report the .app path."""
    cfg = _cfg(ctx)
    backend = XcodeBuildBackend(timeout=max(cfg.timeout, 900.0))
    try:
        res = backend.build(
            scheme=scheme,
            project=project,
            workspace=workspace,
            configuration=configuration,
            derived_data=derived_data,
            destination=destination,
            archs=archs,
            code_sign=code_sign,
            skip_package_plugin_validation=skip_package_plugin_validation,
        )
        _emit(ctx, "app.build", data=res, transport="xcodebuild", as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "app.build", exc, transport="xcodebuild", as_json_override=as_json)


@app_cmd.command("ls")
def cmd_app_ls(
    ctx: typer.Context,
    bundle_id: Annotated[str, typer.Argument(help="App bundle ID or App Group ID.")],
    path: Annotated[str, typer.Argument(help="Relative path inside container.")] = ".",
    domain: Annotated[FileDomain, typer.Option("--domain", help="Container domain.")] = FileDomain.APP,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """List files in an app or app-group sandbox container."""
    cfg = _cfg(ctx)
    backend = DeviceCtlBackend(timeout=cfg.timeout)
    udid: Optional[str] = None
    try:
        udid = _resolve_device_udid(cfg, backend)
        res = backend.list_files(udid, bundle_id, path, domain=domain)
        _emit(ctx, "app.ls", data=res, udid=udid, transport="devicectl", as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "app.ls", exc, udid=udid, transport="devicectl", as_json_override=as_json)


@app_cmd.command("pull")
def cmd_app_pull(
    ctx: typer.Context,
    bundle_id: Annotated[str, typer.Argument(help="App bundle ID or App Group ID.")],
    remote_path: Annotated[str, typer.Argument(help="Relative file path inside container.")],
    local_path: Annotated[Path, typer.Argument(help="Local destination file or directory.")],
    domain: Annotated[FileDomain, typer.Option("--domain", help="Container domain.")] = FileDomain.APP,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Copy a file from an app sandbox container to the local host."""
    cfg = _cfg(ctx)
    backend = DeviceCtlBackend(timeout=cfg.timeout)
    udid: Optional[str] = None
    try:
        udid = _resolve_device_udid(cfg, backend)
        res = backend.pull_file(udid, bundle_id, remote_path, local_path, domain=domain)
        _emit(ctx, "app.pull", data=res, udid=udid, transport="devicectl", as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "app.pull", exc, udid=udid, transport="devicectl", as_json_override=as_json)


@app_cmd.command("push")
def cmd_app_push(
    ctx: typer.Context,
    bundle_id: Annotated[str, typer.Argument(help="App bundle ID or App Group ID.")],
    local_path: Annotated[Path, typer.Argument(help="Local source file.")],
    remote_path: Annotated[str, typer.Argument(help="Relative destination path inside container.")],
    domain: Annotated[FileDomain, typer.Option("--domain", help="Container domain.")] = FileDomain.APP,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Copy a local file into an app sandbox container."""
    cfg = _cfg(ctx)
    backend = DeviceCtlBackend(timeout=cfg.timeout)
    udid: Optional[str] = None
    try:
        from ios_cli.security.guards import validate_sandbox_path

        validate_sandbox_path(remote_path, allow_empty=False, role="destination")
        udid = _resolve_device_udid(cfg, backend)
        res = backend.push_file(udid, bundle_id, local_path, remote_path, domain=domain)
        _emit(ctx, "app.push", data=res, udid=udid, transport="devicectl", as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "app.push", exc, udid=udid, transport="devicectl", as_json_override=as_json)


# ---------------------------------------------------------------------------
# skill subcommands
# ---------------------------------------------------------------------------
@skill_app.command("show")
def cmd_skill_show() -> None:
    """Print the bundled ios-cli SKILL.md to stdout."""
    typer.echo(read_skill_markdown(), nl=False)


@skill_app.command("install")
def cmd_skill_install(
    ctx: typer.Context,
    target: Annotated[
        str,
        typer.Option("--target", help="Target: all|canonical|claude|codex|agents|gemini (alias: agy)."),
    ] = "all",
    canonical_dir: Annotated[
        Optional[Path],
        typer.Option("--canonical-dir", help="Override canonical skill directory."),
    ] = None,
    custom_dirs: Annotated[
        Optional[list[Path]],
        typer.Option("--dir", help="Additional custom directory to write SKILL.md into (repeatable)."),
    ] = None,
    copy: Annotated[bool, typer.Option("--copy", help="Copy SKILL.md instead of symlinking agent directories.")] = False,
    force: Annotated[bool, typer.Option("--force", help="Allow replacing existing directories or mismatched symlinks.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Preview planned actions without modifying files.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON envelope.")] = False,
) -> None:
    """Install the bundled ios-cli SKILL.md into canonical and agent skill directories."""
    try:
        res = install_skills(
            target=target,
            canonical_dir=canonical_dir,
            custom_dirs=custom_dirs,
            copy=copy,
            force=force,
            dry_run=dry_run,
        )
        _emit(ctx, "skill.install", data=redact_obj(res), transport="local", as_json_override=as_json)
    except IosCliError as exc:
        _fail(ctx, "skill.install", exc, transport="local", as_json_override=as_json)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
