"""Core data models, exit codes, and error types for ios-cli."""

from __future__ import annotations

from enum import Enum, IntEnum
from typing import Any, Optional

from pydantic import BaseModel, Field


class ExitCode(IntEnum):
    OK = 0
    VALIDATION_ERROR = 2
    DEVICE_OR_ENV_ERROR = 3
    CONNECTION_ERROR = 4
    EXECUTION_ERROR = 5
    OCR_RESOLVE_ERROR = 6
    SECURITY_BLOCKED = 7


class TransportMode(str, Enum):
    AUTO = "auto"
    USERSPACE = "userspace"
    NATIVE = "native"
    TUNNELD = "tunneld"


class CoordSystem(str, Enum):
    PX = "px"
    PT = "pt"
    NORM = "norm"
    HID = "hid"


class Orientation(str, Enum):
    PORTRAIT = "portrait"
    PORTRAIT_UPSIDE_DOWN = "portraitUpsideDown"
    LANDSCAPE_LEFT = "landscapeLeft"
    LANDSCAPE_RIGHT = "landscapeRight"


class TextInputMode(str, Enum):
    AUTO = "auto"
    HID = "hid"
    PASTE = "paste"


class MatchMode(str, Enum):
    FIRST = "first"
    ALL = "all"


class FileDomain(str, Enum):
    APP = "app"
    GROUP = "group"
    TMP = "tmp"
    CRASH = "crash"

    def to_devicectl(self) -> str:
        return {
            FileDomain.APP: "appDataContainer",
            FileDomain.GROUP: "appGroupDataContainer",
            FileDomain.TMP: "temporary",
            FileDomain.CRASH: "systemCrashLogs",
        }[self]


class SwipeDirection(str, Enum):
    UP = "up"
    DOWN = "down"
    LEFT = "left"
    RIGHT = "right"


class ErrorDetail(BaseModel):
    code: str
    message: str
    hint: Optional[str] = None
    retryable: bool = False


class ResponseEnvelope(BaseModel):
    ok: bool
    command: str
    udid: Optional[str] = None
    transport: Optional[str] = None
    data: Any = None
    error: Optional[ErrorDetail] = None


class DeviceSummary(BaseModel):
    udid: str
    identifier: Optional[str] = None
    name: str = ""
    model: Optional[str] = None
    os_version: Optional[str] = None
    connection_type: Optional[str] = None
    pairing_state: Optional[str] = None
    tunnel_state: Optional[str] = None
    reality: Optional[str] = None
    available: bool = True


class DisplayMetrics(BaseModel):
    width_px: int
    height_px: int
    scale: float = Field(default=3.0, gt=0)
    orientation: Optional[Orientation] = None


class IosCliError(Exception):
    """Structured error mapped to a deterministic CLI exit code and JSON envelope."""

    def __init__(
        self,
        exit_code: ExitCode,
        code: str,
        message: str,
        *,
        hint: Optional[str] = None,
        retryable: bool = False,
        data: Any = None,
    ) -> None:
        super().__init__(message)
        self.data = data
        self.exit_code = exit_code
        self.code = code
        self.message = message
        self.hint = hint
        self.retryable = retryable

    def to_detail(self) -> ErrorDetail:
        return ErrorDetail(
            code=self.code,
            message=self.message,
            hint=self.hint,
            retryable=self.retryable,
        )
