"""Deterministic secret & proprietary netlist redaction for logs and evidence bundles."""

from __future__ import annotations

import re

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Provider API keys / tokens
    (re.compile(r"\bgsk_[A-Za-z0-9]{16,}\b"), "[REDACTED_GROQ_KEY]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b"), "[REDACTED_GEMINI_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bcsk_[A-Za-z0-9_-]{16,}\b"), "[REDACTED_CODESIGN_KEY]"),
    (re.compile(r"\bwhsec_[A-Za-z0-9_-]{16,}\b"), "[REDACTED_WEBHOOK_SECRET]"),
    # Authorization headers
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]{12,}=*"), r"\1[REDACTED_BEARER]"),
    # Database / Redis URLs with embedded credentials
    (re.compile(r"(?i)((?:postgres(?:ql(?:\+psycopg\d?)?)?|rediss?)://[^:/@\s]+:)([^@\s]+)(@)"), r"\1[REDACTED]\3"),
    # Common secret env assignments
    (
        re.compile(
            r"(?im)^(\s*(?:LLM_API_KEY|AWS_SECRET_ACCESS_KEY|S3_SECRET_ACCESS_KEY|POSTGRES_PASSWORD|"
            r"CODESIGN_BOOTSTRAP_[A-Z_]*KEY|SIGNING_SECRET)\s*[=:]\s*)([^\r\n#]+)"
        ),
        r"\1[REDACTED]",
    ),
    # PEM private keys
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL),
        "[REDACTED_PRIVATE_KEY]",
    ),
)

_CONFIDENTIAL_BLOCK_RE = re.compile(
    r"(?is)//\s*@CONFIDENTIAL_BEGIN.*?//\s*@CONFIDENTIAL_END"
)
_SUBCKT_BODY_RE = re.compile(
    r"(?ims)^(\.subckt\s+[^\r\n]+)\r?\n(.*?)^(\.ends[^\r\n]*)"
)


def redact_secrets(text: str) -> str:
    """Scrub API keys, tokens, credentials, and private keys from log/diff text."""
    out = text
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def redact_netlist(text: str) -> str:
    """Redact confidential RTL blocks and SPICE `.subckt` internals for external sharing."""
    out = redact_secrets(text)
    out = _CONFIDENTIAL_BLOCK_RE.sub("// [REDACTED_CONFIDENTIAL_BLOCK]", out)
    out = _SUBCKT_BODY_RE.sub(r"\1\n* [REDACTED_NETLIST_INTERNALS]\n\3", out)
    return out


def redact_bytes(data: bytes, *, include_netlist: bool = False) -> bytes:
    """Redact UTF-8 text payloads safely; leave binary files (e.g. GDSII) untouched."""
    try:
        decoded = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    cleaned = redact_netlist(decoded) if include_netlist else redact_secrets(decoded)
    return cleaned.encode("utf-8")
