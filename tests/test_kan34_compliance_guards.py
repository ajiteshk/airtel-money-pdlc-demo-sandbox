"""TDD tests for KAN-34: RBI recovery conduct guardrails, DPDP controls, and automated PII redaction."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest


IST = ZoneInfo("Asia/Kolkata")


def test_tc_028_17_rbi_calling_hours_gate_and_dnd_opt_out() -> None:
    from src.voicebot.compliance_guards import ComplianceGate

    gate = ComplianceGate(gcp_region="asia-south1")

    # 20:30 IST -> blocked
    blocked_late = gate.check_collection_call(
        now_ist=datetime(2026, 12, 29, 20, 30, tzinfo=IST),
        dnd_opted_out=False,
    )
    assert blocked_late.allowed is False
    assert "RBI_CALLING_HOURS" in blocked_late.reason

    # 07:30 IST -> blocked
    blocked_early = gate.check_collection_call(
        now_ist=datetime(2026, 12, 29, 7, 30, tzinfo=IST),
        dnd_opted_out=False,
    )
    assert blocked_early.allowed is False

    # 10:00 IST with DND opt-out -> blocked
    blocked_dnd = gate.check_collection_call(
        now_ist=datetime(2026, 12, 29, 10, 0, tzinfo=IST),
        dnd_opted_out=True,
    )
    assert blocked_dnd.allowed is False
    assert "OPT_OUT" in blocked_dnd.reason

    # 10:00 IST without DND -> allowed with lender ID & consent
    allowed = gate.check_collection_call(
        now_ist=datetime(2026, 12, 29, 10, 0, tzinfo=IST),
        dnd_opted_out=False,
    )
    assert allowed.allowed is True
    assert "Airtel Money Limited" in allowed.opening_disclosure


def test_tc_028_18_spoken_card_upi_otp_refusal_and_pii_redaction() -> None:
    from src.voicebot.compliance_guards import (
        detect_sensitive_payment_utterance,
        redact_pii,
    )

    utterance = "My card is 4111 2222 3333 4444, UPI is rahul@okaxis, OTP is 482910 and PAN ABCDE1234F"
    warning = detect_sensitive_payment_utterance(utterance)
    assert warning is not None
    assert "do not share" in warning.lower()
    assert "secure payment link" in warning.lower()

    scrubbed = redact_pii(utterance)
    assert "4111" not in scrubbed
    assert "rahul@okaxis" not in scrubbed
    assert "482910" not in scrubbed
    assert "ABCDE1234F" not in scrubbed
    assert "[REDACTED" in scrubbed


def test_tc_028_18_india_data_residency_assertion() -> None:
    from src.voicebot.compliance_guards import ComplianceGate

    assert ComplianceGate(gcp_region="asia-south1").gcp_region == "asia-south1"
    assert ComplianceGate(gcp_region="asia-south2").gcp_region == "asia-south2"

    with pytest.raises(ValueError, match="India"):
        ComplianceGate(gcp_region="europe-west1")
