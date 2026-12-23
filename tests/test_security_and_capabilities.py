"""Unit tests for security guards, redaction, and capabilities manifest sync."""

from __future__ import annotations

import click
import pytest
import typer

from ios_cli.capabilities import COMMAND_BACKENDS, build_capabilities_manifest
from ios_cli.cli import app
from ios_cli.models import ExitCode, IosCliError
from ios_cli.security.guards import require_uninstall_confirmation, validate_sandbox_path
from ios_cli.security.redact import redact_clipboard, redact_obj, redact_text, redact_udid


def test_uninstall_guard_and_sandbox_path_guards() -> None:
    with pytest.raises(IosCliError) as exc_un:
        require_uninstall_confirmation("com.example.myapp", confirm=False)
    assert exc_un.value.exit_code == ExitCode.SECURITY_BLOCKED

    require_uninstall_confirmation("com.example.myapp", confirm=True)

    for bad in ("", "   ", ".", "../etc/passwd", "Documents/../../secret", "/etc/passwd", "a\\b"):
        with pytest.raises(IosCliError) as exc_path:
            validate_sandbox_path(bad, allow_empty=False)
        assert exc_path.value.exit_code == ExitCode.SECURITY_BLOCKED

    assert validate_sandbox_path("Documents/config.json", allow_empty=False) == "Documents/config.json"


def test_redaction_covers_tokens_keys_mnemonics_clipboard_and_udid() -> None:
    sample = (
        "Authorization: Bearer abc123XYZ.token "
        "jwt=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NSJ9.signature123 "
        "api_key=supersecretvalue "
        "seed: abandon ability able about above absent absorb abstract absurd abuse access accident"
    )
    redacted = redact_text(sample)
    assert "abc123XYZ.token" not in redacted
    assert "eyJhbGciOiJIUzI1NiJ9" not in redacted
    assert "supersecretvalue" not in redacted
    assert "abandon ability able" not in redacted
    assert "[REDACTED:TOKEN]" in redacted
    assert "[REDACTED:JWT]" in redacted
    assert "[REDACTED:MNEMONIC]" in redacted

    assert redact_clipboard("my-secret-clipboard") == "[REDACTED:CLIPBOARD len=19]"
    assert redact_udid("00008101-0011223344556677") == "000081...6677"

    obj = redact_obj({"clipboard": "secret text", "token": "tok123", "ok": True})
    assert obj["clipboard"].startswith("[REDACTED:CLIPBOARD")
    assert obj["token"] == "[REDACTED:SECRET]"
    assert obj["ok"] is True


def test_capabilities_manifest_strictly_matches_registered_cli_commands() -> None:
    manifest = build_capabilities_manifest(app)
    manifest_names = {c["name"] for c in manifest["commands"]}

    # Independently walk Click tree
    click_root = typer.main.get_command(app)
    actual_names: set[str] = set()

    def _walk(group: object, prefix: str = "") -> None:
        subcommands = getattr(group, "commands", None)
        if isinstance(subcommands, dict):
            for name, sub in subcommands.items():
                full = f"{prefix} {name}".strip() if prefix else name
                if isinstance(getattr(sub, "commands", None), dict):
                    _walk(sub, full)
                else:
                    actual_names.add(full)

    _walk(click_root)

    assert manifest_names == actual_names
    assert set(COMMAND_BACKENDS.keys()) == actual_names
    assert all(c["backend"] != "unknown" for c in manifest["commands"])
    options = {c["name"]: {opt for p in c["params"] for opt in p["opts"]} for c in manifest["commands"]}
    assert {"--code-sign", "--no-code-sign"} <= options["app build"]
    assert {"--terminate-existing", "--no-terminate-existing"} <= options["app launch"]


def test_cli_batch_missing_file_returns_json_exit_2() -> None:
    import json
    from typer.testing import CliRunner

    runner = CliRunner()
    result = runner.invoke(app, ["input", "batch", "--file", "/nonexistent-ios-cli-batch.json", "--json"])
    assert result.exit_code == int(ExitCode.VALIDATION_ERROR)
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["command"] == "input.batch"
    assert payload["error"]["code"] == "BATCH_FILE_READ_FAILED"


def test_cli_corrupted_screenshot_returns_validation_error(tmp_path) -> None:
    from ios_cli.backends.devicectl import DeviceCtlBackend
    from ios_cli.cli import _metrics_from_screenshot_or_device

    bad_png = tmp_path / "corrupt.png"
    bad_png.write_bytes(b"not a valid png file")
    with pytest.raises(IosCliError) as exc_info:
        _metrics_from_screenshot_or_device(bad_png, None, DeviceCtlBackend(), None)
    assert exc_info.value.exit_code == ExitCode.VALIDATION_ERROR
    assert exc_info.value.code == "INVALID_IMAGE_FILE"


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_cli_version_flags_return_exit_0(flag: str) -> None:
    from typer.testing import CliRunner

    runner = CliRunner()
    result = runner.invoke(app, [flag])
    assert result.exit_code == 0
    assert result.stdout.strip() == "ios-cli 0.1.0"
