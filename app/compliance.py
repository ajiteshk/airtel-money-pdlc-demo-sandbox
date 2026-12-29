"""RBI recovery conduct & DPDP Act 2023 compliance gates."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo


IST = ZoneInfo("Asia/Kolkata")
RBI_CALLING_START = time(8, 0, 0)
RBI_CALLING_END = time(19, 0, 0)

PUBLIC_CARE_PHONE = "1800 3020"
PUBLIC_CARE_EMAIL = "wecare@airtelmoney.in"


@dataclass(frozen=True)
class GateResult:
    allowed: bool
    code: str | None = None
    reason: str | None = None


def is_within_rbi_calling_hours(now: datetime | None = None) -> bool:
    """Return True iff `now` falls within 08:00-19:00 IST (half-open [08:00, 19:00))."""
    ref = now if now is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    ist_time = ref.astimezone(IST).time()
    return RBI_CALLING_START <= ist_time < RBI_CALLING_END


def evaluate_pre_call_gates(
    *,
    dnd_opt_out: bool,
    evaluated_at: datetime | None = None,
) -> GateResult:
    """Enforce server-side RBI calling-hours and DND/opt-out gates before dialing."""
    if dnd_opt_out:
        return GateResult(
            allowed=False,
            code="DND_OPT_OUT_BLOCKED",
            reason="Borrower is on DND registry or has opted out of outbound calls.",
        )
    if not is_within_rbi_calling_hours(evaluated_at):
        return GateResult(
            allowed=False,
            code="CALLING_HOURS_BLOCKED",
            reason="Outbound calls are permitted only between 08:00 and 19:00 IST per RBI conduct.",
        )
    return GateResult(allowed=True)


def build_consent_greeting(flow_type: str) -> str:
    """Build mandatory Airtel Money Limited lender ID + recording consent opening."""
    consent_prefix = (
        "Hello, this is a call from Airtel Money Limited, "
        "and this call is recorded with your consent."
    )
    if flow_type == "PRE_DISBURSAL":
        return (
            f"{consent_prefix} We are calling regarding your personal loan application "
            f"with Airtel Money Limited."
        )
    return (
        f"{consent_prefix} We are calling regarding the EMI reminder on your "
        f"Airtel Money Limited personal loan."
    )
