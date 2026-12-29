from __future__ import annotations

import logging
from datetime import datetime, timezone
import pytest


@pytest.mark.parametrize(
    "ist_iso,expected",
    [
        ("2026-12-29T07:59:59+05:30", False),
        ("2026-12-29T08:00:00+05:30", True),
        ("2026-12-29T14:30:00+05:30", True),
        ("2026-12-29T18:59:59+05:30", True),
        ("2026-12-29T19:00:00+05:30", False),
        ("2026-12-29T22:15:00+05:30", False),
    ],
)
def test_rbi_calling_hours_gate_ist(ist_iso: str, expected: bool) -> None:
    from app.compliance import is_within_rbi_calling_hours

    dt = datetime.fromisoformat(ist_iso)
    assert is_within_rbi_calling_hours(dt) is expected


def test_pii_redaction_covers_pan_card_account_upi_otp_phone() -> None:
    from app.pii import contains_pii, redact_pii

    sample = (
        "My PAN is ABCDE1234F, card 4111-2222-3333-4444, "
        "account 12345678901234, UPI user.name@okhdfcbank, "
        "OTP is 482910, call me at 9876543210."
    )
    assert contains_pii(sample) is True
    redacted = redact_pii(sample)
    for secret in ("ABCDE1234F", "4111-2222-3333-4444", "12345678901234", "user.name@okhdfcbank", "482910", "9876543210"):
        assert secret not in redacted
    assert "[REDACTED_PAN]" in redacted
    assert "[REDACTED_CARD]" in redacted
    assert "[REDACTED_UPI]" in redacted
    assert "[REDACTED_OTP]" in redacted


def test_pii_log_filter_scrubs_log_records(caplog: pytest.LogCaptureFixture) -> None:
    from app.pii import PIIRedactionFilter

    logger = logging.getLogger("test.pii.filter")
    logger.addFilter(PIIRedactionFilter())
    with caplog.at_level(logging.INFO, logger="test.pii.filter"):
        logger.info("Caller shared PAN ABCDE1234F and UPI test@ybl")

    assert len(caplog.records) == 1
    msg = caplog.records[0].getMessage()
    assert "ABCDE1234F" not in msg
    assert "test@ybl" not in msg
    assert "[REDACTED_PAN]" in msg
    assert "[REDACTED_UPI]" in msg
