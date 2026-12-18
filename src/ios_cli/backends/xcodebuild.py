"""xcodebuild backend for ARCHS=arm64 iOS device builds and .app discovery."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

from ios_cli.models import ExitCode, IosCliError
from ios_cli.security.redact import redact_text

RunnerFn = Callable[..., subprocess.CompletedProcess[str]]


class XcodeBuildBackend:
    """Wrapper for `xcodebuild` targeting physical arm64 iOS devices."""

    def __init__(self, *, runner: Optional[RunnerFn] = None, timeout: float = 900.0) -> None:
        self._runner = runner or subprocess.run
        self._timeout = timeout

    def build(
        self,
        *,
        scheme: str,
        project: Optional[Path] = None,
        workspace: Optional[Path] = None,
        configuration: str = "Debug",
        derived_data: Optional[Path] = None,
        destination: str = "generic/platform=iOS",
        archs: str = "arm64",
        code_sign: bool = True,
        skip_package_plugin_validation: bool = False,
        extra_args: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        if bool(project) == bool(workspace):
            raise IosCliError(
                ExitCode.VALIDATION_ERROR,
                "INVALID_BUILD_TARGET",
                "Specify exactly one of --project (.xcodeproj) or --workspace (.xcworkspace).",
            )
        if not scheme or not scheme.strip():
            raise IosCliError(
                ExitCode.VALIDATION_ERROR,
                "MISSING_SCHEME",
                "--scheme must not be empty.",
            )
        if self._runner is subprocess.run and shutil.which("xcodebuild") is None:
            raise IosCliError(
                ExitCode.DEVICE_OR_ENV_ERROR,
                "XCODEBUILD_NOT_FOUND",
                "`xcodebuild` was not found in PATH.",
                hint="Install Xcode and verify `xcode-select -p`.",
            )

        cmd: list[str] = ["xcodebuild"]
        if project is not None:
            cmd.extend(["-project", str(project)])
        if workspace is not None:
            cmd.extend(["-workspace", str(workspace)])

        cmd.extend(
            [
                "-scheme",
                scheme,
                "-configuration",
                configuration,
                "-destination",
                destination,
                f"ARCHS={archs}",
                "ONLY_ACTIVE_ARCH=YES",
            ]
        )

        effective_derived = Path(derived_data) if derived_data is not None else Path.cwd() / ".build" / "ios-derived-data"
        cmd.extend(["-derivedDataPath", str(effective_derived)])

        if not code_sign:
            cmd.extend(["CODE_SIGNING_ALLOWED=NO", "CODE_SIGNING_REQUIRED=NO"])
        if skip_package_plugin_validation:
            cmd.append("-skipPackagePluginValidation")
        if extra_args:
            cmd.extend(extra_args)
        cmd.append("build")

        try:
            proc = self._runner(
                cmd,
                capture_output=True,
                text=True,
                timeout=self._timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise IosCliError(
                ExitCode.EXECUTION_ERROR,
                "XCODEBUILD_TIMEOUT",
                f"xcodebuild timed out after {self._timeout:.0f}s.",
            ) from exc
        except OSError as exc:
            raise IosCliError(
                ExitCode.DEVICE_OR_ENV_ERROR,
                "XCODEBUILD_EXEC_ERROR",
                f"Failed to launch xcodebuild: {redact_text(str(exc))}",
            ) from exc

        if proc.returncode != 0:
            tail = "\n".join((proc.stderr or proc.stdout or "").splitlines()[-20:])
            raise IosCliError(
                ExitCode.EXECUTION_ERROR,
                "XCODEBUILD_FAILED",
                f"xcodebuild failed (exit {proc.returncode}): {redact_text(tail)}",
            )

        app_path = self._discover_app_bundle(effective_derived, configuration, scheme)
        return {
            "scheme": scheme,
            "configuration": configuration,
            "destination": destination,
            "archs": archs,
            "code_sign": code_sign,
            "derived_data": str(effective_derived),
            "app_path": str(app_path) if app_path else None,
            "command": cmd,
        }

    def _discover_app_bundle(
        self,
        derived_data: Path,
        configuration: str,
        scheme: str,
    ) -> Optional[Path]:
        products_dir = derived_data / "Build" / "Products" / f"{configuration}-iphoneos"
        if not products_dir.is_dir():
            return None
        candidates = sorted(products_dir.glob("*.app"))
        if not candidates:
            return None
        for app in candidates:
            if app.stem.lower() == scheme.lower():
                return app
        return candidates[0]
