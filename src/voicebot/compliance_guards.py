"""RBI recovery conduct guardrails, DPDP India data residency controls, and automated PII redaction."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo


IST = ZoneInfo("Asia/Kolkata")
ALLOWED_INDIA_REGIONS = frozenset({"asia-south1", "asia-south2"})
RBI_START_HOUR_IST = 8
RBI_END_HOUR_IST = 19

CARD_OR_ACCOUNT_RE = re.compile(r"\b(?:\d[ -]?){12,19}\b")
PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
UPI_RE = re.compile(r"\b[a-zA-Z0-9._-]{2,}@[a-zA-Z]{2,}\b")
OTP_RE = re.compile(r"(?i)\b(?:otp|pin|cvv)\s*(?:is|:)?\s*\d{3,8}\b")
PHONE_RE = re.compile(r"\b[6-9]\d{9}\b")

SENSITIVE_WARNING = (
    "Please do not share any card, bank, UPI, or OTP details on this call. "
    "Payment can only be made on Airtel Money Limited's secure payment link."
)


@dataclass(frozen=True)
class ComplianceDecision:
    allowed: bool
    reason: str
    opening_disclosure: str = ""


class ComplianceGate:
    """Enforces India data residency (DPDP Act 2023) and RBI recovery conduct for Collection calls."""

    def __init__(self, gcp_region: str = "asia-south1") -> None:
        if gcp_region not in ALLOWED_INDIA_REGIONS:
            raise ValueError(
                f"Region {gcp_region!r} violates India data residency (DPDP Act 2023)"
            )
        self.gcp_region = gcp_region

    def check_collection_call(
        self, now_ist: datetime, dnd_opted_out: bool
    ) -> ComplianceDecision:
        if dnd_opted_out:
            return ComplianceDecision(
                allowed=False,
                reason="BLOCKED_DND_OPT_OUT",
            )

        ist_dt = now_ist.astimezone(IST)
        if not (RBI_START_HOUR_IST <= ist_dt.hour < RBI_END_HOUR_IST):
            return ComplianceDecision(
                allowed=False,
                reason=f"BLOCKED_RBI_CALLING_HOURS ({ist_dt.strftime('%H:%M')} IST outside 08:00-19:00 IST)",
            )

        return ComplianceDecision(
            allowed=True,
            reason="ALLOWED",
            opening_disclosure=(
                "This call is recorded with your consent. "
                "Hello, this is a call from Airtel Money Limited regarding the EMI on your personal loan."
            ),
        )


def detect_sensitive_payment_utterance(utterance: str) -> str | None:
    """Return immediate refusal prompt if borrower utters card, UPI, OTP, or bank details."""
    if (
        CARD_OR_ACCOUNT_RE.search(utterance)
        or UPI_RE.search(utterance)
        or OTP_RE.search(utterance)
        or PAN_RE.search(utterance)
    ):
        return SENSITIVE_WARNING
    return None


def redact_pii(text: str) -> str:
    """Scrub PAN, card/account numbers, UPI IDs, OTP/CVV/PINs, and phone numbers from text/logs."""
    scrubbed = CARD_OR_ACCOUNT_RE.sub("[REDACTED_CARD_OR_ACCT]", text)
    scrubbed = PAN_RE.sub("[REDACTED_PAN]", scrubbed)
    scrubbed = UPI_RE.sub("[REDACTED_UPI]", scrubbed)
    scrubbed = OTP_RE.sub("[REDACTED_OTP]", scrubbed)
    scrubbed = PHONE_RE.sub("[REDACTED_PHONE]", scrubbed)
    return scrubbed
