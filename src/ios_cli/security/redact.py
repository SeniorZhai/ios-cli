"""Redaction helpers for secrets, tokens, mnemonics, clipboard contents, and UDIDs."""

from __future__ import annotations

import re
from typing import Any, Optional

_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9\-._~+/]+=*")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_API_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{16,}|AIza[0-9A-Za-z_-]{30,})\b"
)
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]+PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]+PRIVATE KEY-----"
)
_HEX_KEY_RE = re.compile(r"\b(?:0x)?[0-9a-fA-F]{64}\b")
_KV_SECRET_RE = re.compile(
    r"(?i)(\b(?:token|secret|password|passwd|pin|passcode|api[_-]?key|private[_-]?key)\s*[:=]\s*)([^\s,;\"']+)"
)
_MNEMONIC_CANDIDATE_RE = re.compile(r"\b(?:[a-z]{3,8}\s+){11,23}[a-z]{3,8}\b")


def redact_udid(udid: Optional[str]) -> Optional[str]:
    if not udid:
        return udid
    if len(udid) <= 10:
        return "****"
    return f"{udid[:6]}...{udid[-4:]}"


def redact_clipboard(content: Optional[str]) -> str:
    if content is None:
        return "[REDACTED:CLIPBOARD empty]"
    return f"[REDACTED:CLIPBOARD len={len(content)}]"


def redact_text(text: str, *, redact_mnemonics: bool = True) -> str:
    if not text:
        return text
    out = _PEM_RE.sub("[REDACTED:PRIVATE_KEY]", text)
    out = _BEARER_RE.sub(r"\1[REDACTED:TOKEN]", out)
    out = _JWT_RE.sub("[REDACTED:JWT]", out)
    out = _API_TOKEN_RE.sub("[REDACTED:TOKEN]", out)
    out = _HEX_KEY_RE.sub("[REDACTED:HEX_KEY]", out)
    out = _KV_SECRET_RE.sub(r"\1[REDACTED:SECRET]", out)
    if redact_mnemonics:
        def _maybe_redact_mnemonic(match: re.Match[str]) -> str:
            words = match.group(0).split()
            if len(words) in (12, 15, 18, 21, 24):
                return "[REDACTED:MNEMONIC]"
            return match.group(0)

        out = _MNEMONIC_CANDIDATE_RE.sub(_maybe_redact_mnemonic, out)
    return out


def redact_obj(value: Any, *, redact_clipboard_fields: bool = True) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact_obj(item, redact_clipboard_fields=redact_clipboard_fields) for item in value]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for k, v in value.items():
            key_lower = str(k).lower()
            if redact_clipboard_fields and key_lower in ("clipboard", "pasteboard", "pasteboard_text"):
                result[k] = redact_clipboard(v if isinstance(v, str) else str(v))
            elif key_lower in ("password", "passcode", "pin", "secret", "token", "private_key"):
                result[k] = "[REDACTED:SECRET]"
            else:
                result[k] = redact_obj(v, redact_clipboard_fields=redact_clipboard_fields)
        return result
    return value
