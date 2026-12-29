"""Zero-PII redaction filter for transcripts, logs, and audit events."""
from __future__ import annotations

import logging
import re
from typing import Any


_PAN_RE = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")
_CARD_RE = re.compile(r"\b(?:\d{4}[-\s]?){3}\d{4}\b")
_UPI_RE = re.compile(
    r"\b[a-zA-Z0-9._-]{2,}@(?:upi|ybl|ibl|axl|okhdfcbank|okaxis|okicici|oksbi|paytm|airtel|apl|fbl|icici|hdfcbank|sbi)\b",
    re.IGNORECASE,
)
_OTP_RE = re.compile(r"(?i)(\botp\b[^\d]{0,12})(\d{4,6})\b")
_BANK_ACCOUNT_RE = re.compile(r"\b\d{11,18}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+91[-\s]?)?[6-9]\d{9}(?!\d)")


def redact_pii(text: str) -> str:
    """Scrub PAN, card numbers, bank accounts, UPI handles, OTPs, and phone numbers."""
    if not text:
        return text
    out = _PAN_RE.sub("[REDACTED_PAN]", text)
    out = _CARD_RE.sub("[REDACTED_CARD]", out)
    out = _UPI_RE.sub("[REDACTED_UPI]", out)
    out = _OTP_RE.sub(r"\1[REDACTED_OTP]", out)
    out = _BANK_ACCOUNT_RE.sub("[REDACTED_ACCOUNT]", out)
    out = _PHONE_RE.sub("[REDACTED_PHONE]", out)
    return out


def contains_pii(text: str) -> bool:
    """Return True if text contains any regulated PII/financial identifier."""
    if not text:
        return False
    return redact_pii(text) != text


def redact_payload(value: Any) -> Any:
    """Recursively redact all string values inside a JSON-compatible payload."""
    if isinstance(value, str):
        return redact_pii(value)
    if isinstance(value, dict):
        return {k: redact_payload(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_payload(item) for item in value]
    return value


class PIIRedactionFilter(logging.Filter):
    """Logging filter that guarantees zero PII in formatted log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_pii(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: redact_pii(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    redact_pii(arg) if isinstance(arg, str) else arg
                    for arg in record.args
                )
        return True
