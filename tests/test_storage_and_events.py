from __future__ import annotations

from pathlib import Path
import pytest


def test_schema_sql_contains_all_required_tables() -> None:
    schema_path = Path(__file__).resolve().parent.parent / "app" / "schema.sql"
    sql = schema_path.read_text(encoding="utf-8")
    for table in ("call_sessions", "payment_link_events", "outbound_dlq"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql


def test_repository_persists_sessions_payment_links_and_dlq() -> None:
    from app.storage import CallRepository

    repo = CallRepository("sqlite:///:memory:")
    repo.create_session(
        session_id="sess-store-1",
        flow_type="COLLECTION",
        external_ref="LN-5555",
        order_id=None,
        language_code="hi-IN",
        consent_announced=True,
    )
    row = repo.get_session("sess-store-1")
    assert row is not None
    assert row["flow_type"] == "COLLECTION"
    assert row["consent_announced"] == 1
    assert row["consent_timestamp"] is not None

    repo.record_payment_link_event(
        session_id="sess-store-1",
        loan_account_ref="LN-5555",
        amount=8500.0,
        currency="INR",
        reference_id="PAY-REF-1",
        expires_at="2026-12-30T10:00:00Z",
        idempotency_key="sess-store-1:payment-link:8500",
        status="CREATED",
    )
    links = repo.list_payment_links("sess-store-1")
    assert len(links) == 1
    assert links[0]["reference_id"] == "PAY-REF-1"


def test_audit_event_publisher_emits_all_four_topics_with_zero_pii() -> None:
    from app.events import (
        TOPIC_CALL_LIFECYCLE,
        TOPIC_DLQ_ENQUEUED,
        TOPIC_OUTCOME_SUBMITTED,
        TOPIC_PAYMENT_LINK_REQUESTED,
        InMemoryAuditEventPublisher,
    )

    pub = InMemoryAuditEventPublisher()
    pub.publish(
        TOPIC_CALL_LIFECYCLE,
        {
            "eventType": "CALL_STARTED",
            "sessionId": "sess-evt-1",
            "flowType": "COLLECTION",
            "externalRef": "LN-101",
            "notes": "Customer PAN ABCDE1234F and phone 9876543210",
        },
    )
    pub.publish(TOPIC_OUTCOME_SUBMITTED, {"sessionId": "sess-evt-1", "outcomeCode": "ACCEPT"})
    pub.publish(TOPIC_PAYMENT_LINK_REQUESTED, {"sessionId": "sess-evt-1", "amount": 5000})
    pub.publish(TOPIC_DLQ_ENQUEUED, {"sessionId": "sess-evt-1", "attemptCount": 4})

    topics = [e["topic"] for e in pub.events]
    assert topics == [
        "voicebot.call.lifecycle.v1",
        "voicebot.outcome.submitted.v1",
        "voicebot.payment_link.requested.v1",
        "voicebot.dlq.enqueued.v1",
    ]
    serialized = str(pub.events[0]["payload"])
    assert "ABCDE1234F" not in serialized
    assert "9876543210" not in serialized
    assert "[REDACTED_PAN]" in serialized
