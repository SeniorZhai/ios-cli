"""Safety guards for destructive operations and sandbox file transfers."""

from __future__ import annotations

from pathlib import PurePosixPath

from ios_cli.models import ExitCode, IosCliError


def require_uninstall_confirmation(bundle_id: str, confirm: bool) -> None:
    """Block app uninstall unless --confirm is explicitly provided."""
    if not bundle_id or not bundle_id.strip():
        raise IosCliError(
            ExitCode.VALIDATION_ERROR,
            "INVALID_BUNDLE_ID",
            "Bundle identifier must not be empty.",
        )
    if not confirm:
        raise IosCliError(
            ExitCode.SECURITY_BLOCKED,
            "UNINSTALL_CONFIRMATION_REQUIRED",
            f"Refusing to uninstall '{bundle_id}' without explicit --confirm flag.",
            hint="App data will be permanently deleted on uninstall. Re-run with --confirm only if authorized.",
        )


def validate_sandbox_path(path: str, *, allow_empty: bool = False, role: str = "target") -> str:
    """Validate a device sandbox relative path against traversal and empty values."""
    if path is None:
        path = ""
    if "\x00" in path:
        raise IosCliError(
            ExitCode.SECURITY_BLOCKED,
            "INVALID_SANDBOX_PATH",
            f"Sandbox {role} path contains NUL byte.",
        )
    stripped = path.strip()
    if not stripped:
        if allow_empty:
            return "."
        raise IosCliError(
            ExitCode.SECURITY_BLOCKED,
            "EMPTY_TARGET_PATH",
            f"Sandbox {role} path must not be empty.",
            hint="Provide an explicit relative path inside the container (e.g. 'Documents/config.json').",
        )
    if "\\" in stripped:
        raise IosCliError(
            ExitCode.SECURITY_BLOCKED,
            "PATH_TRAVERSAL_BLOCKED",
            f"Backslashes are not allowed in sandbox {role} path: {stripped!r}",
        )
    posix = PurePosixPath(stripped)
    if posix.is_absolute():
        raise IosCliError(
            ExitCode.SECURITY_BLOCKED,
            "PATH_TRAVERSAL_BLOCKED",
            f"Absolute paths are not allowed for sandbox {role} path: {stripped!r}",
            hint="Use a path relative to the container root.",
        )
    if ".." in posix.parts:
        raise IosCliError(
            ExitCode.SECURITY_BLOCKED,
            "PATH_TRAVERSAL_BLOCKED",
            f"Path traversal ('..') is blocked in sandbox {role} path: {stripped!r}",
        )
    normalized = str(posix)
    if normalized in ("", ".") and not allow_empty:
        raise IosCliError(
            ExitCode.SECURITY_BLOCKED,
            "EMPTY_TARGET_PATH",
            f"Sandbox {role} path must point to a concrete path, not container root.",
        )
    return normalized
