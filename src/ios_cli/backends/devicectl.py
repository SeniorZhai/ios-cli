"""xcrun devicectl backend using --json-output - for structured responses."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

from ios_cli.models import DeviceSummary, DisplayMetrics, ExitCode, FileDomain, IosCliError
from ios_cli.security.guards import require_uninstall_confirmation, validate_sandbox_path
from ios_cli.security.redact import redact_text

RunnerFn = Callable[..., subprocess.CompletedProcess[str]]


class DeviceCtlBackend:
    """Thin structured wrapper around `xcrun devicectl`."""

    def __init__(
        self,
        *,
        runner: Optional[RunnerFn] = None,
        timeout: float = 60.0,
    ) -> None:
        self._runner = runner or subprocess.run
        self._timeout = timeout

    def _run_json(
        self,
        args: list[str],
        *,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        if self._runner is subprocess.run and shutil.which("xcrun") is None:
            raise IosCliError(
                ExitCode.DEVICE_OR_ENV_ERROR,
                "XCRUN_NOT_FOUND",
                "`xcrun` was not found in PATH.",
                hint="Install Xcode Command Line Tools (`xcode-select --install`).",
            )
        effective_timeout = timeout or self._timeout
        cmd = ["xcrun", "devicectl", "--json-output", "-", "--timeout", str(int(effective_timeout)), *args]
        try:
            proc = self._runner(
                cmd,
                capture_output=True,
                text=True,
                timeout=effective_timeout + 5.0,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise IosCliError(
                ExitCode.CONNECTION_ERROR,
                "DEVICECTL_TIMEOUT",
                f"devicectl timed out after {effective_timeout:.0f}s.",
                retryable=True,
            ) from exc
        except OSError as exc:
            raise IosCliError(
                ExitCode.DEVICE_OR_ENV_ERROR,
                "DEVICECTL_EXEC_ERROR",
                f"Failed to execute xcrun devicectl: {redact_text(str(exc))}",
            ) from exc

        payload: dict[str, Any] = {}
        stdout = (proc.stdout or "").strip()
        if stdout:
            try:
                parsed = json.loads(stdout)
                if isinstance(parsed, dict):
                    payload = parsed
            except json.JSONDecodeError:
                payload = {}

        if proc.returncode != 0 or payload.get("info", {}).get("outcome") == "failure":
            raise self._map_error(payload, proc.stderr or "", proc.returncode)
        return payload

    def _map_error(self, payload: dict[str, Any], stderr: str, returncode: int) -> IosCliError:
        err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        domain = str(err.get("domain") or "")
        code = err.get("code")
        user_info = err.get("userInfo") if isinstance(err.get("userInfo"), dict) else {}
        desc = (
            user_info.get("NSLocalizedDescription")
            or err.get("localizedDescription")
            or stderr.strip()
            or f"devicectl exited with code {returncode}"
        )
        desc_str = redact_text(str(desc))
        lower = desc_str.lower()

        if "passcode" in lower or "locked" in lower:
            return IosCliError(
                ExitCode.CONNECTION_ERROR,
                "DEVICE_LOCKED",
                desc_str,
                hint="Unlock the iPhone on-device and retry.",
                retryable=True,
            )
        if "not paired" in lower or "unpaired" in lower or "trust" in lower:
            return IosCliError(
                ExitCode.CONNECTION_ERROR,
                "DEVICE_UNPAIRED",
                desc_str,
                hint="Pair and trust this Mac on the iPhone.",
            )
        if "tunnel" in lower or "coredevice" in domain.lower() and "connect" in lower:
            return IosCliError(
                ExitCode.CONNECTION_ERROR,
                "TUNNEL_UNAVAILABLE",
                desc_str,
                hint="Verify USB/Wi-Fi connectivity and CoreDevice tunnel state.",
                retryable=True,
            )
        if "no device" in lower or "unable to find" in lower or "not found" in lower and "device" in lower:
            return IosCliError(
                ExitCode.DEVICE_OR_ENV_ERROR,
                "DEVICE_NOT_FOUND",
                desc_str,
                retryable=True,
            )
        code_suffix = f" (code {code})" if code is not None else ""
        return IosCliError(
            ExitCode.EXECUTION_ERROR,
            "DEVICECTL_FAILED",
            f"{desc_str}{code_suffix}",
        )

    def list_devices(self) -> list[DeviceSummary]:
        payload = self._run_json(["list", "devices"])
        raw_devices = payload.get("result", {}).get("devices", [])
        devices: list[DeviceSummary] = []
        for item in raw_devices:
            props = item.get("properties") or {}
            hw = item.get("hardwareProperties") or props.get("hardware") or {}
            dp = item.get("deviceProperties") or props.get("device") or {}
            cp = item.get("connectionProperties") or props.get("connection") or {}
            udid = hw.get("udid") or item.get("identifier") or ""
            if not udid:
                continue
            raw_reality = hw.get("reality") or (props.get("hardware") or {}).get("reality")
            reality = str(raw_reality).strip() if raw_reality else None
            devices.append(
                DeviceSummary(
                    udid=str(udid),
                    identifier=item.get("identifier"),
                    name=str(dp.get("name") or hw.get("marketingName") or ""),
                    model=hw.get("productType") or hw.get("marketingName"),
                    os_version=dp.get("osVersionNumber"),
                    connection_type=cp.get("transportType"),
                    pairing_state=cp.get("pairingState"),
                    tunnel_state=cp.get("tunnelState"),
                    reality=reality,
                    available=cp.get("tunnelState") in ("connected", "available", None),
                )
            )
        return devices

    def get_state(self, udid: str) -> dict[str, Any]:
        """Query device state with graceful degradation when CoreDevice tunnel is not ready."""
        state: dict[str, Any] = {
            "udid": udid,
            "degraded": False,
            "degraded_reasons": [],
            "details": None,
            "lock_state": None,
            "appearance": None,
            "displays": None,
            "ddi_services": None,
        }
        probes = [
            ("details", ["device", "info", "details", "--device", udid]),
            ("lock_state", ["device", "info", "lockState", "--device", udid]),
            ("appearance", ["device", "info", "appearance", "--device", udid]),
            ("displays", ["device", "info", "displays", "--device", udid]),
            ("ddi_services", ["device", "info", "ddiServices", "--device", udid]),
        ]
        succeeded = 0
        for key, args in probes:
            try:
                res = self._run_json(args)
                state[key] = res.get("result", res)
                succeeded += 1
            except IosCliError as exc:
                state["degraded"] = True
                state["degraded_reasons"].append({"probe": key, "code": exc.code, "message": exc.message})

        if succeeded == 0:
            # Graceful fallback to basic listing metadata before failing
            try:
                devices = self.list_devices()
                match = next((d for d in devices if udid in (d.udid, d.identifier)), None)
                if match is not None:
                    state["basic"] = match.model_dump()
                    return state
            except IosCliError:
                pass
            raise IosCliError(
                ExitCode.CONNECTION_ERROR,
                "STATE_UNAVAILABLE",
                f"Unable to read state for device '{udid}'.",
                hint="Ensure the device is connected, unlocked, and its CoreDevice tunnel is active.",
                retryable=True,
            )
        return state

    def get_display_metrics(self, udid: str) -> Optional[DisplayMetrics]:
        try:
            payload = self._run_json(["device", "info", "displays", "--device", udid])
        except IosCliError:
            return None
        displays = payload.get("result", {}).get("displays") or []
        if not displays:
            return None
        primary = displays[0]
        mode = primary.get("currentMode") or primary
        size = mode.get("size") or {}
        width = size.get("width") or primary.get("pixelWidth") or primary.get("width")
        height = size.get("height") or primary.get("pixelHeight") or primary.get("height")
        scale = primary.get("scale") or primary.get("scaleFactor") or 3.0
        if width and height:
            return DisplayMetrics(width_px=int(width), height_px=int(height), scale=float(scale))
        return None

    def list_apps(
        self,
        udid: str,
        *,
        include_all: bool = False,
        bundle_id: Optional[str] = None,
        search: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        args = ["device", "info", "apps", "--device", udid]
        if include_all:
            args.append("--include-all-apps")
        if bundle_id:
            args.extend(["--bundle-id", bundle_id])
        if search:
            args.extend(["--search", search])
        payload = self._run_json(args)
        apps = payload.get("result", {}).get("apps", [])
        return list(apps) if isinstance(apps, list) else []

    def install_app(self, udid: str, app_path: Path) -> dict[str, Any]:
        """Preserve-data overwrite install via `devicectl device install app`."""
        resolved = Path(app_path)
        if not resolved.exists():
            raise IosCliError(
                ExitCode.VALIDATION_ERROR,
                "APP_PATH_NOT_FOUND",
                f"App bundle not found: {resolved}",
            )
        payload = self._run_json(["device", "install", "app", "--device", udid, str(resolved)])
        return {
            "installed_path": str(resolved),
            "preserve_data": True,
            "result": payload.get("result", {}),
        }

    def uninstall_app(self, udid: str, bundle_id: str, *, confirm: bool = False) -> dict[str, Any]:
        require_uninstall_confirmation(bundle_id, confirm)
        payload = self._run_json(["device", "uninstall", "app", "--device", udid, bundle_id])
        return {"bundle_id": bundle_id, "uninstalled": True, "result": payload.get("result", {})}

    def launch_app(
        self,
        udid: str,
        bundle_id: str,
        *,
        terminate_existing: bool = True,
        start_stopped: bool = False,
        args: Optional[list[str]] = None,
        env: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        cmd = ["device", "process", "launch", "--device", udid]
        if terminate_existing:
            cmd.append("--terminate-existing")
        if start_stopped:
            cmd.append("--start-stopped")
        if env:
            cmd.extend(["--environment-variables", json.dumps(env)])
        cmd.append(bundle_id)
        if args:
            cmd.extend(args)
        payload = self._run_json(cmd)
        return payload.get("result", {})

    def list_processes(self, udid: str) -> list[dict[str, Any]]:
        payload = self._run_json(["device", "info", "processes", "--device", udid])
        procs = payload.get("result", {}).get("runningProcesses", [])
        return list(procs) if isinstance(procs, list) else []

    def stop_app(self, udid: str, target: str, *, force: bool = False) -> dict[str, Any]:
        pid: Optional[int] = None
        if target.isdigit():
            pid = int(target)
        else:
            procs = self.list_processes(udid)
            for proc in procs:
                exe = str(proc.get("executable") or "")
                bundle = str(proc.get("bundleIdentifier") or "")
                if target == bundle or (target and target in exe):
                    raw_pid = proc.get("processIdentifier")
                    if isinstance(raw_pid, int):
                        pid = raw_pid
                        break
        if pid is None:
            raise IosCliError(
                ExitCode.EXECUTION_ERROR,
                "PROCESS_NOT_FOUND",
                f"No running process matched '{target}'.",
            )
        if force:
            return self.signal_process(udid, pid, "SIGKILL")
        payload = self._run_json(["device", "process", "terminate", "--device", udid, "--pid", str(pid)])
        return {"pid": pid, "terminated": True, "result": payload.get("result", {})}

    def signal_process(self, udid: str, pid: int, signal_name: str) -> dict[str, Any]:
        payload = self._run_json(
            ["device", "process", "signal", "--device", udid, "--pid", str(pid), "--signal", str(signal_name)]
        )
        return {"pid": pid, "signal": str(signal_name), "result": payload.get("result", {})}

    def open_url(self, udid: str, url: str) -> dict[str, Any]:
        if not url.strip():
            raise IosCliError(ExitCode.VALIDATION_ERROR, "INVALID_URL", "URL must not be empty.")
        payload = self._run_json(["device", "process", "openURL", "--device", udid, url])
        return {"url": url, "result": payload.get("result", {})}

    def list_files(
        self,
        udid: str,
        bundle_id: str,
        path: str = ".",
        *,
        domain: FileDomain = FileDomain.APP,
    ) -> dict[str, Any]:
        safe_path = validate_sandbox_path(path, allow_empty=True, role="list")
        cmd = [
            "device",
            "info",
            "files",
            "--device",
            udid,
            "--domain-type",
            domain.to_devicectl(),
            "--domain-identifier",
            bundle_id,
            "--subdirectory",
            safe_path,
        ]
        payload = self._run_json(cmd)
        return payload.get("result", {})

    def pull_file(
        self,
        udid: str,
        bundle_id: str,
        remote_path: str,
        local_path: Path,
        *,
        domain: FileDomain = FileDomain.APP,
    ) -> dict[str, Any]:
        safe_remote = validate_sandbox_path(remote_path, allow_empty=False, role="source")
        cmd = [
            "device",
            "copy",
            "from",
            "--device",
            udid,
            "--domain-type",
            domain.to_devicectl(),
            "--domain-identifier",
            bundle_id,
            "--source",
            safe_remote,
            "--destination",
            str(local_path),
        ]
        payload = self._run_json(cmd)
        return {
            "source": safe_remote,
            "destination": str(local_path),
            "domain": domain.value,
            "result": payload.get("result", {}),
        }

    def push_file(
        self,
        udid: str,
        bundle_id: str,
        local_path: Path,
        remote_path: str,
        *,
        domain: FileDomain = FileDomain.APP,
    ) -> dict[str, Any]:
        safe_remote = validate_sandbox_path(remote_path, allow_empty=False, role="destination")
        src = Path(local_path)
        if not src.exists():
            raise IosCliError(
                ExitCode.VALIDATION_ERROR,
                "LOCAL_FILE_NOT_FOUND",
                f"Local source file not found: {src}",
            )
        cmd = [
            "device",
            "copy",
            "to",
            "--device",
            udid,
            "--domain-type",
            domain.to_devicectl(),
            "--domain-identifier",
            bundle_id,
            "--source",
            str(src),
            "--destination",
            safe_remote,
        ]
        payload = self._run_json(cmd)
        return {
            "source": str(src),
            "destination": safe_remote,
            "domain": domain.value,
            "result": payload.get("result", {}),
        }

    def capture_screenshot(
        self,
        udid: str,
        output_path: Path,
        *,
        display_unique_id: Optional[str] = None,
    ) -> dict[str, Any]:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            "device",
            "capture",
            "screenshot",
            "--device",
            udid,
            "--destination",
            str(out),
        ]
        if display_unique_id:
            cmd.extend(["--display-unique-id", display_unique_id])
        payload = self._run_json(cmd)
        return {
            "path": str(out),
            "result": payload.get("result", {}),
        }
