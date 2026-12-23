"""Machine-readable capabilities manifest synchronized with the live CLI command tree."""

from __future__ import annotations

from typing import Any

import typer

from ios_cli import __version__
from ios_cli.models import CoordSystem, ExitCode, FileDomain, MatchMode, Orientation, TextInputMode, TransportMode

COMMAND_BACKENDS: dict[str, str] = {
    "devices": "devicectl",
    "state": "devicectl",
    "capabilities": "local",
    "screen read": "devicectl+vision",
    "screen wait-text": "devicectl+vision",
    "screen wait-stable": "devicectl",
    "input tap-text": "devicectl+vision+pymobiledevice3",
    "input long-press": "pymobiledevice3",
    "input scroll": "devicectl+vision+pymobiledevice3",
    "input back": "unsupported",
    "input home": "pymobiledevice3",
    "input app-switcher": "pymobiledevice3",
    "app open": "devicectl",
    "screen capture": "devicectl|pymobiledevice3+vision",
    "screen resolve": "local+vision",
    "input tap": "pymobiledevice3",
    "input drag": "pymobiledevice3",
    "input swipe": "pymobiledevice3",
    "input multi-tap": "pymobiledevice3",
    "input multi-drag": "pymobiledevice3",
    "input text": "pymobiledevice3",
    "input key": "pymobiledevice3",
    "input button": "pymobiledevice3",
    "input batch": "pymobiledevice3",
    "device appearance": "pymobiledevice3",
    "device rotate": "pymobiledevice3",
    "device pasteboard": "pymobiledevice3",
    "app list": "devicectl",
    "app install": "devicectl",
    "app uninstall": "devicectl",
    "app launch": "devicectl",
    "app stop": "devicectl",
    "app signal": "devicectl",
    "app open-url": "devicectl",
    "app build": "xcodebuild",
    "app ls": "devicectl",
    "app pull": "devicectl",
    "app push": "devicectl",
    "skill show": "local",
    "skill install": "local",
}


def _collect_click_commands(group: Any, prefix: str = "") -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    subcommands = getattr(group, "commands", None)
    if not isinstance(subcommands, dict):
        return items
    for name, cmd in subcommands.items():
        full_name = f"{prefix} {name}".strip() if prefix else name
        if isinstance(getattr(cmd, "commands", None), dict):
            items.extend(_collect_click_commands(cmd, full_name))
        else:
            params: list[dict[str, Any]] = []
            for p in getattr(cmd, "params", []):
                params.append(
                    {
                        "name": p.name,
                        "opts": [*p.opts, *p.secondary_opts],
                        "kind": "option" if any(opt.startswith("-") for opt in p.opts) else "argument",
                        "required": bool(p.required),
                    }
                )
            items.append(
                {
                    "name": full_name,
                    "help": (cmd.help or "").strip().splitlines()[0] if getattr(cmd, "help", None) else "",
                    "backend": COMMAND_BACKENDS.get(full_name, "unknown"),
                    "params": params,
                }
            )
    return items


def build_capabilities_manifest(app: typer.Typer) -> dict[str, Any]:
    click_app = typer.main.get_command(app)
    commands = _collect_click_commands(click_app)
    return {
        "name": "ios-cli",
        "version": __version__,
        "envelope_fields": ["ok", "command", "udid", "transport", "data", "error"],
        "exit_codes": {code.name: int(code) for code in ExitCode},
        "transports": [t.value for t in TransportMode],
        "coord_systems": [c.value for c in CoordSystem],
        "orientations": [o.value for o in Orientation],
        "text_input_modes": [m.value for m in TextInputMode],
        "match_modes": [m.value for m in MatchMode],
        "file_domains": [d.value for d in FileDomain],
        "commands": commands,
    }
