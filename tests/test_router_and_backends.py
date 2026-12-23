"""100% mocked unit tests for router, devicectl, pmd3, and xcodebuild backends."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ios_cli.backends.devicectl import DeviceCtlBackend
from ios_cli.backends.pmd3 import Pmd3Backend, guarded_file_service, guarded_touch_session
from ios_cli.backends.xcodebuild import XcodeBuildBackend
from ios_cli.models import DeviceSummary, ExitCode, FileDomain, IosCliError, TextInputMode, TransportMode
from ios_cli.router import open_rsd_tunnel, resolve_udid


# ---------------------------------------------------------------------------
# Router tests
# ---------------------------------------------------------------------------
def test_resolve_udid_single_empty_ambiguous_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IOS_UDID", raising=False)
    d1 = DeviceSummary(udid="TEST-UDID-0001", name="Test Phone 1", reality="physical")
    d2 = DeviceSummary(udid="TEST-UDID-0002", name="Test Phone 2", reality="physical")

    assert resolve_udid(None, [d1]) == "TEST-UDID-0001"

    with pytest.raises(IosCliError) as exc_empty:
        resolve_udid(None, [])
    assert exc_empty.value.exit_code == ExitCode.DEVICE_OR_ENV_ERROR

    with pytest.raises(IosCliError) as exc_multi:
        resolve_udid(None, [d1, d2])
    assert exc_multi.value.exit_code == ExitCode.DEVICE_OR_ENV_ERROR
    assert exc_multi.value.code == "DEVICE_AMBIGUOUS"

    monkeypatch.setenv("IOS_UDID", "TEST-UDID-0002")
    assert resolve_udid(None, [d1, d2]) == "TEST-UDID-0002"


def test_missing_reality_requires_explicit_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IOS_UDID", raising=False)
    unknown = DeviceSummary(udid="UNKNOWN")
    phone = DeviceSummary(udid="PHONE", reality="physical")

    with pytest.raises(IosCliError) as exc:
        resolve_udid(None, [unknown])
    assert exc.value.code == "DEVICE_NOT_FOUND"
    assert resolve_udid(None, [unknown, phone]) == "PHONE"
    assert resolve_udid("UNKNOWN", [unknown, phone]) == "UNKNOWN"


def test_resolve_udid_auto_selects_physical_only_and_keeps_explicit_simulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IOS_UDID", raising=False)
    phone1 = DeviceSummary(udid="PHYS-0001", name="iPhone 17", reality="physical")
    phone2 = DeviceSummary(udid="PHYS-0002", name="iPhone 16", reality="physical")
    sim1 = DeviceSummary(udid="SIM-0001", name="iPhone 17 Pro Sim", reality="simulated", tunnel_state="unavailable")
    sim2 = DeviceSummary(udid="SIM-0002", name="iPad Sim", reality="simulated", tunnel_state="unavailable")

    # Simulators only -> DEVICE_NOT_FOUND (neither auto-selected nor ambiguous)
    for only_sims in ([sim1], [sim1, sim2]):
        with pytest.raises(IosCliError) as exc_sim:
            resolve_udid(None, only_sims)
        assert exc_sim.value.exit_code == ExitCode.DEVICE_OR_ENV_ERROR
        assert exc_sim.value.code == "DEVICE_NOT_FOUND"

    # Single physical mixed with shutdown simulators -> auto-select physical device
    assert resolve_udid(None, [sim1, phone1, sim2]) == "PHYS-0001"

    # Multiple physical devices (with or without simulators) -> DEVICE_AMBIGUOUS listing physical only
    with pytest.raises(IosCliError) as exc_multi:
        resolve_udid(None, [phone1, sim1, phone2])
    assert exc_multi.value.exit_code == ExitCode.DEVICE_OR_ENV_ERROR
    assert exc_multi.value.code == "DEVICE_AMBIGUOUS"
    assert "PHYS-0001" in exc_multi.value.message
    assert "PHYS-0002" in exc_multi.value.message
    assert "SIM-0001" not in exc_multi.value.message

    # Explicit --udid or IOS_UDID still resolves simulators unchanged
    assert resolve_udid("SIM-0001", [phone1, sim1]) == "SIM-0001"
    monkeypatch.setenv("IOS_UDID", "SIM-0002")
    assert resolve_udid(None, [phone1, sim2]) == "SIM-0002"


def test_devicectl_lists_simulators_and_cli_auto_selects_physical_device(monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from ios_cli import cli

    monkeypatch.delenv("IOS_UDID", raising=False)
    sample_devices = [
        {
            "identifier": "CORE-SIM-1",
            "hardwareProperties": {"udid": "SIM-SHUTDOWN-1", "productType": "iPhone17,2", "reality": "simulated"},
            "deviceProperties": {"name": "iPhone 17 Pro (Shutdown)", "osVersionNumber": "27.3"},
            "connectionProperties": {"tunnelState": "unavailable"},
        },
        {
            "identifier": "CORE-PHYS-1",
            "properties": {
                "hardware": {"udid": "PHYS-REAL-1", "productType": "iPhone17,1", "reality": "physical"},
                "device": {"name": "Real iPhone", "osVersionNumber": "27.3"},
                "connection": {"transportType": "wired", "tunnelState": "connected"},
            },
        },
    ]

    def fake_run_json(self: DeviceCtlBackend, args: list[str], **_kwargs: Any) -> dict[str, Any]:
        if args == ["list", "devices"]:
            return {"info": {"outcome": "success"}, "result": {"devices": sample_devices}}
        if args[:3] == ["device", "info", "details"]:
            return {"info": {"outcome": "success"}, "result": {"udid": args[-1]}}
        return {"info": {"outcome": "success"}, "result": {}}

    monkeypatch.setattr(DeviceCtlBackend, "_run_json", fake_run_json)
    runner = CliRunner()

    # `ios devices` continues listing simulators alongside physical devices
    res_devices = runner.invoke(cli.app, ["devices", "--json"])
    assert res_devices.exit_code == 0, res_devices.stdout
    body_devices = json.loads(res_devices.stdout)
    assert body_devices["data"]["count"] == 2
    assert {d["udid"]: d["reality"] for d in body_devices["data"]["devices"]} == {
        "SIM-SHUTDOWN-1": "simulated",
        "PHYS-REAL-1": "physical",
    }

    # Without --udid, auto-selects only the physical device
    res_state = runner.invoke(cli.app, ["state", "--json"])
    assert res_state.exit_code == 0, res_state.stdout
    body_state = json.loads(res_state.stdout)
    assert body_state["udid"] == "PHYS-REAL-1"

    # Explicit --udid still targets the simulator unchanged
    res_sim_state = runner.invoke(cli.app, ["--udid", "SIM-SHUTDOWN-1", "state", "--json"])
    assert res_sim_state.exit_code == 0, res_sim_state.stdout
    assert json.loads(res_sim_state.stdout)["udid"] == "SIM-SHUTDOWN-1"


@pytest.mark.asyncio
async def test_open_rsd_tunnel_fallback_order_and_close() -> None:
    calls: list[str] = []
    closed: list[str] = []

    async def fail_userspace(_udid: str | None) -> Any:
        calls.append("userspace")
        raise RuntimeError("userspace unavailable")

    async def ok_native(_udid: str | None) -> Any:
        calls.append("native")

        async def _close() -> None:
            closed.append("native")

        return object(), _close

    async def unused_tunneld(_udid: str | None) -> Any:
        calls.append("tunneld")
        raise AssertionError("tunneld should not be called")

    async with open_rsd_tunnel(
        "TEST-UDID-0001",
        TransportMode.AUTO,
        userspace_opener=fail_userspace,
        native_opener=ok_native,
        tunneld_opener=unused_tunneld,
    ) as (_rsd, transport):
        assert transport == "native"

    assert calls == ["userspace", "native"]
    assert closed == ["native"]


# ---------------------------------------------------------------------------
# DeviceCtl backend tests
# ---------------------------------------------------------------------------
def _mk_proc(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["xcrun"], returncode=returncode, stdout=stdout, stderr=stderr)


def test_devicectl_list_devices_and_graceful_state_degradation() -> None:
    def fake_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[6:8] == ["list", "devices"]:
            return _mk_proc(
                json.dumps(
                    {
                        "info": {"outcome": "success"},
                        "result": {
                            "devices": [
                                {
                                    "identifier": "ID-1",
                                    "hardwareProperties": {"udid": "TEST-UDID-0001", "productType": "iPhone17,1"},
                                    "deviceProperties": {"name": "Test Phone", "osVersionNumber": "27.3"},
                                    "connectionProperties": {"transportType": "wired", "tunnelState": "unavailable"},
                                }
                            ]
                        },
                    }
                )
            )
        # Simulate tunnel not ready for all device info probes
        return _mk_proc(
            json.dumps(
                {
                    "info": {"outcome": "failure"},
                    "error": {"domain": "CoreDeviceError", "userInfo": {"NSLocalizedDescription": "Tunnel unavailable"}},
                }
            ),
            returncode=1,
        )

    backend = DeviceCtlBackend(runner=fake_runner)
    devices = backend.list_devices()
    assert len(devices) == 1
    assert devices[0].udid == "TEST-UDID-0001"

    state = backend.get_state("TEST-UDID-0001")
    assert state["degraded"] is True
    assert state["basic"]["udid"] == "TEST-UDID-0001"
    assert len(state["degraded_reasons"]) == 5


def test_devicectl_preserve_data_install_and_uninstall_guard(tmp_path: Path) -> None:
    app_bundle = tmp_path / "MyApp.app"
    app_bundle.mkdir()
    invoked: list[list[str]] = []

    def fake_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        invoked.append(cmd)
        return _mk_proc(json.dumps({"info": {"outcome": "success"}, "result": {"bundleID": "com.example.myapp"}}))

    backend = DeviceCtlBackend(runner=fake_runner)
    res = backend.install_app("TEST-UDID-0001", app_bundle)
    assert res["preserve_data"] is True
    assert len(invoked) == 1
    assert "install" in invoked[0]
    assert "uninstall" not in invoked[0]

    with pytest.raises(IosCliError) as exc_guard:
        backend.uninstall_app("TEST-UDID-0001", "com.example.myapp", confirm=False)
    assert exc_guard.value.exit_code == ExitCode.SECURITY_BLOCKED

    res_un = backend.uninstall_app("TEST-UDID-0001", "com.example.myapp", confirm=True)
    assert res_un["uninstalled"] is True


# ---------------------------------------------------------------------------
# pymobiledevice3 backend tests
# ---------------------------------------------------------------------------
class _FakeHID:
    def __init__(self, fail_on_touch: bool = False) -> None:
        self.touch_events: list[tuple[int, int, int]] = []
        self.key_events: list[tuple[int, tuple[int, ...]]] = []
        self.kb_created = 0
        self.fail_on_touch = fail_on_touch

    async def send_touchscreen(self, state: int, x: int, y: int, service_id: int = 257) -> None:
        if self.fail_on_touch:
            raise RuntimeError("boom during touch")
        self.touch_events.append((state, x, y))

    async def create_keyboard_service(self) -> int:
        self.kb_created += 1
        return 0x100002001

    async def send_keyboard(self, service_id: int, usages: tuple[int, ...] = ()) -> None:
        self.key_events.append((service_id, tuple(usages)))


class _FakeDisplayService:
    stop_calls = 0

    @classmethod
    async def stop_all_streams(cls, _rsd: Any) -> dict[str, Any]:
        cls.stop_calls += 1
        return {"stopped": True}


class _FakePasteboard:
    last_text: str | None = None

    def __init__(self, _rsd: Any) -> None:
        pass

    async def __aenter__(self) -> "_FakePasteboard":
        return self

    async def __aexit__(self, *_args: Any) -> None:
        pass

    async def set_text(self, text: str) -> dict[str, Any]:
        type(self).last_text = text
        return {}


@pytest.mark.asyncio
async def test_pmd3_batch_uses_single_touch_session_and_supports_cjk_paste() -> None:
    sessions_opened = 0
    fake_hid = _FakeHID()

    @contextlib.asynccontextmanager
    async def fake_touch_session(_rsd: Any, *, display_id: int = 1) -> Any:
        nonlocal sessions_opened
        sessions_opened += 1
        yield fake_hid

    backend = Pmd3Backend(
        touch_session_factory=fake_touch_session,
        display_service_cls=_FakeDisplayService,
        pasteboard_service_cls=_FakePasteboard,
    )
    res = await backend.run_batch(
        object(),
        [
            {"op": "tap", "x": 1000, "y": 2000, "hold": 0.0},
            {"op": "text", "text": "中文测试", "mode": "auto"},
            {"op": "key", "key": "enter", "char_delay": 0.0, "inter_delay": 0.0},
        ],
    )
    assert sessions_opened == 1
    assert res["executed_count"] == 3
    assert _FakePasteboard.last_text == "中文测试"
    assert fake_hid.kb_created == 1


@pytest.mark.asyncio
async def test_guarded_touch_session_stops_media_stream_on_exception() -> None:
    _FakeDisplayService.stop_calls = 0
    fake_hid = _FakeHID(fail_on_touch=True)

    @contextlib.asynccontextmanager
    async def fake_touch_session(_rsd: Any, *, display_id: int = 1) -> Any:
        yield fake_hid

    with pytest.raises(IosCliError) as exc_info:
        async with guarded_touch_session(
            object(),
            touch_session_factory=fake_touch_session,
            display_service_cls=_FakeDisplayService,
        ) as hid:
            await hid.send_touchscreen(0xC2, 100, 200)

    assert exc_info.value.exit_code == ExitCode.EXECUTION_ERROR
    assert _FakeDisplayService.stop_calls == 1


@pytest.mark.asyncio
async def test_guarded_touch_session_preserves_cancelled_error_and_stops_once() -> None:
    _FakeDisplayService.stop_calls = 0

    @contextlib.asynccontextmanager
    async def fake_touch_session(_rsd: Any, *, display_id: int = 1) -> Any:
        yield _FakeHID()

    with pytest.raises(asyncio.CancelledError):
        async with guarded_touch_session(
            object(),
            touch_session_factory=fake_touch_session,
            display_service_cls=_FakeDisplayService,
        ):
            raise asyncio.CancelledError()

    assert _FakeDisplayService.stop_calls == 1


def test_runtime_pymobiledevice3_dynamic_imports_resolve() -> None:
    from pymobiledevice3.remote.core_device.configuration_service import ConfigurationService
    from pymobiledevice3.remote.core_device.display_service import DisplayService
    from pymobiledevice3.remote.core_device.file_service import Domain, FileServiceService
    from pymobiledevice3.remote.core_device.hid_service import (
        ASCII_TO_HID,
        IndigoHIDService,
        UniversalHIDServiceService,
        touch_session,
    )
    from pymobiledevice3.remote.core_device.orientation_service import OrientationService
    from pymobiledevice3.remote.core_device.pasteboard_service import PasteboardService
    from pymobiledevice3.remote.core_device.screen_capture_service import ScreenCaptureService
    from pymobiledevice3.remote.native_tunnel import NativeRemotedTunnel
    from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
    from pymobiledevice3.tunneld.api import get_tunneld_devices

    assert inspect.iscoroutinefunction(get_tunneld_devices)
    assert hasattr(UserspaceRsdTunnel, "aopen") and hasattr(UserspaceRsdTunnel, "aclose")
    assert hasattr(NativeRemotedTunnel, "aopen") and hasattr(NativeRemotedTunnel, "aclose")
    assert callable(touch_session)
    assert UniversalHIDServiceService is not None
    assert IndigoHIDService is not None
    assert hasattr(DisplayService, "stop_all_streams")
    assert PasteboardService is not None
    assert ConfigurationService is not None
    assert OrientationService is not None
    assert ScreenCaptureService is not None
    assert Domain is not None and FileServiceService is not None
    assert isinstance(ASCII_TO_HID, dict) and "a" in ASCII_TO_HID


@pytest.mark.asyncio
async def test_guarded_file_service_always_closes_on_error() -> None:
    closed = False

    class _FakeFileService:
        def __init__(self, _rsd: Any, _domain: Any, _ident: str) -> None:
            pass

        async def connect(self) -> None:
            pass

        async def close(self) -> None:
            nonlocal closed
            closed = True

    with pytest.raises(IosCliError):
        async with guarded_file_service(object(), FileDomain.APP, "com.example.myapp", file_service_cls=_FakeFileService):
            raise RuntimeError("simulated file op error")

    assert closed is True


# ---------------------------------------------------------------------------
# xcodebuild backend tests
# ---------------------------------------------------------------------------
def test_xcodebuild_project_workspace_flags_and_app_discovery(tmp_path: Path) -> None:
    derived = tmp_path / "DerivedData"
    products = derived / "Build" / "Products" / "Debug-iphoneos" / "MyApp.app"
    products.mkdir(parents=True)
    captured_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(cmd)
        return _mk_proc(stdout="** BUILD SUCCEEDED **")

    xb = XcodeBuildBackend(runner=fake_runner)

    res_proj = xb.build(
        project=tmp_path / "MyApp.xcodeproj",
        scheme="MyApp",
        derived_data=derived,
        code_sign=False,
        skip_package_plugin_validation=True,
    )
    assert res_proj["app_path"] == str(products)
    cmd0 = captured_cmds[0]
    assert "-project" in cmd0
    assert "-destination" in cmd0 and "generic/platform=iOS" in cmd0
    assert "ARCHS=arm64" in cmd0
    assert "CODE_SIGNING_ALLOWED=NO" in cmd0
    assert "-skipPackagePluginValidation" in cmd0

    res_ws = xb.build(
        workspace=tmp_path / "MyApp.xcworkspace",
        scheme="MyApp",
        derived_data=derived,
    )
    assert "-workspace" in captured_cmds[1]
    assert res_ws["app_path"] == str(products)

    # Reject neither or both project/workspace
    with pytest.raises(IosCliError) as exc_both:
        xb.build(project=tmp_path / "MyApp.xcodeproj", workspace=tmp_path / "MyApp.xcworkspace", scheme="MyApp")
    assert exc_both.value.exit_code == ExitCode.VALIDATION_ERROR
