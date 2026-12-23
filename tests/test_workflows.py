"""Offline workflow contract using synthetic frames and fake HID."""

import contextlib
import json

import pytest
from PIL import Image
from typer.testing import CliRunner

from ios_cli import cli, workflows
from ios_cli.backends.devicectl import DeviceCtlBackend
from ios_cli.backends.pmd3 import Pmd3Backend


def invoke(*args, code=0):
    result = CliRunner().invoke(cli.app, ["--udid", "fake", *args, "--json"])
    assert result.exit_code == code, (result.stdout, result.exception)
    body = json.loads(result.stdout)
    assert body["ok"] == (code == 0)
    return body


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected device call")

    @contextlib.asynccontextmanager
    async def tunnel(udid, mode):
        assert udid == "fake"
        yield None, "fake"

    monkeypatch.setattr(DeviceCtlBackend, "_run_json", unexpected)
    monkeypatch.setattr(cli, "open_rsd_tunnel", tunnel)
    monkeypatch.setattr(workflows, "open_rsd_tunnel", tunnel)
    events = []

    async def record(self, rsd, *args, **kwargs):
        events.append((args, kwargs))
        return {"action": "fake"}

    for op in ("tap", "drag", "press_button"):
        monkeypatch.setattr(Pmd3Backend, op, record)
    return events


def frames(monkeypatch, pages, size=(100, 200)):
    current = iter(pages)
    labels = []

    def capture(self, udid, path):
        nonlocal labels
        color, labels = next(current)
        Image.new("RGB", size, color).save(path)

    def ocr(path):
        return {"regions": [
            {"text": label, "center_px": [50, y], "bbox_px": [40, y-5, 60, y+5], "confidence": 0.99}
            for y, label in enumerate(labels, 20)
        ]}

    monkeypatch.setattr(DeviceCtlBackend, "capture_screenshot", capture)
    monkeypatch.setattr(workflows, "run_vision_ocr", ocr)


def test_read_and_match(monkeypatch, offline):
    frames(monkeypatch, [(0, ["Account", "AC", "ac"])] * 4)
    assert invoke("screen", "read")["data"]["regions"][0]["x"] == 50
    assert invoke("input", "tap-text", "ac")["data"]["match"]["y"] == 20
    assert invoke("input", "tap-text", "ac", "--exact", "--nth", "2")["data"]["match"]["y"] == 22
    miss = invoke("input", "tap-text", "Ac", "--nth", "4", code=6)
    assert miss["data"]["visible"] == ["Account", "AC", "ac"]
    assert len(offline) == 2 and offline[0][0] == (32768, 6554)


def test_waits(monkeypatch):
    frames(monkeypatch, [(0, []), (1, ["Ready"]), (1, []), (0, []), (0, [])])
    assert invoke("screen", "wait-text", "ready", "--interval", ".001")["data"]["match"]["text"] == "Ready"
    assert invoke("screen", "wait-stable", "--interval", ".001")["data"]["stable"]
    frames(monkeypatch, [(0, ["A"])])
    assert invoke("screen", "wait-text", "B", "--timeout", ".05", code=6)["data"]["visible"] == ["A"]


def test_landscape(monkeypatch, offline):
    frames(monkeypatch, [(1, ["A"])] * 2, (200, 100))
    invoke("input", "tap-text", "A", code=6)
    invoke("input", "tap-text", "A", "--orientation", "landscapeLeft")
    assert offline[0][0] == (52428, 16384)


def test_collect_region_and_end(monkeypatch, offline):
    frames(monkeypatch, [(0, ["clock", "A", "B"])] + [(1, ["bar", "B", "C"])] * 3)
    data = invoke("input", "scroll", "down", "--collect", "--region", "0,.105,1,.9", "--interval", ".001")["data"]
    assert data["items"] == ["A", "B", "C"]
    assert data["stop"] == "reached-end" and data["scrolls"] == 3
    x1, y1, x2, y2 = offline[0][0]
    assert x1 == x2 and y1 > y2


def test_scroll_until_and_limit(monkeypatch, offline):
    frames(monkeypatch, [(0, ["A"]), (1, ["B"]), (2, ["C"])])
    assert invoke("input", "scroll", "right", "--until", "A")["data"]["scrolls"] == 0
    miss = invoke("input", "scroll", "right", "--until", "D", "--max-scrolls", "1", "--interval", ".001", code=6)
    assert miss["data"]["stop"] == "max-scrolls" and miss["data"]["visible"] == ["C"]
    assert offline[0][0][0] > offline[0][0][2]
    invoke("input", "scroll", "left", "--region", "0,0,2,1", code=2)


def test_navigation_and_hold(offline):
    invoke("input", "home")
    invoke("input", "app-switcher")
    body = invoke("input", "long-press", "1", "2", "--coord", "hid")
    assert body["command"] == "input.long-press"
    assert offline == [(("home",), {"count": 1}), (("home",), {"count": 2}), ((1, 2), {"hold": 0.8})]


def test_open(monkeypatch):
    apps = [{"name": "Example", "bundleIdentifier": name} for name in ("org.a", "org.b")]
    calls = []
    monkeypatch.setattr(DeviceCtlBackend, "list_apps", lambda self, udid, include_all: apps)
    monkeypatch.setattr(DeviceCtlBackend, "launch_app", lambda self, *a, **kw: calls.append((a, kw)))
    assert len(invoke("app", "open", "Example", code=2)["data"]["candidates"]) == 2
    invoke("app", "open", "Missing", code=6)
    apps.pop()
    assert invoke("app", "open", "example")["data"]["bundle_id"] == "org.a"
    assert calls == [(("fake", "org.a"), {"terminate_existing": False})]
