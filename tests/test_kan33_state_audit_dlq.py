"""TDD tests for KAN-33: Call session Postgres store, Redis locking, and zero-PII Kafka audit/DLQ pipeline."""

from __future__ import annotations

import pytest


def test_call_session_store_hashes_external_ref_and_enforces_non_prod_isolation() -> None:
    from src.voicebot.state_audit_dlq import (
        CallSessionRecord,
        CallSessionStore,
        validate_environment_isolation,
    )

    with pytest.raises(ValueError, match="production"):
        validate_environment_isolation(env_name="staging", db_host="prod-pg.airtelmoney.internal")

    validate_environment_isolation(env_name="sit", db_host="127.0.0.1")

    store = CallSessionStore(db_path=":memory:", hash_salt="unit-test-salt")
    rec = CallSessionRecord(
        session_id="sess-db-1",
        flow_type="PRE_DISBURSAL",
        external_ref="APP-998877",
        language_code="hi-IN",
        state="ENDED",
        outcome_code="ACCEPT",
        callback_status="SENT",
        payment_link_ref=None,
    )
    store.upsert(rec)
    fetched = store.get("sess-db-1")
    assert fetched is not None
    assert fetched["session_id"] == "sess-db-1"
    assert fetched["external_ref_hash"] != "APP-998877"
    assert len(fetched["external_ref_hash"]) == 64
    assert fetched["callback_status"] == "SENT"


def test_redis_session_lock_ttl_and_mutual_exclusion() -> None:
    from src.voicebot.state_audit_dlq import SessionLockManager

    now = [1000.0]
    locks = SessionLockManager(clock_fn=lambda: now[0], default_ttl_sec=900)

    assert locks.acquire("sess-lock-1") is True
    assert locks.acquire("sess-lock-1") is False

    # After 900s TTL expires, lock can be re-acquired
    now[0] += 901.0
    assert locks.acquire("sess-lock-1") is True
    locks.release("sess-lock-1")
    assert locks.acquire("sess-lock-1") is True


def test_kafka_lifecycle_and_dlq_producers_enforce_zero_pii() -> None:
    from src.voicebot.state_audit_dlq import (
        DLQ_TOPIC,
        LIFECYCLE_TOPIC,
        InMemoryKafkaBus,
        VoicebotAuditProducer,
    )

    bus = InMemoryKafkaBus()
    producer = VoicebotAuditProducer(bus)

    producer.emit_lifecycle(
        session_id="sess-k-1",
        flow_type="COLLECTION",
        event_type="OUTCOME_SUBMITTED",
        language_code="en-IN",
        state_from="DUE_PROMPT",
        state_to="CLOSE",
        outcome_code="PROMISE_TO_PAY",
        http_status=200,
        latency_ms=145,
    )
    assert len(bus.messages[LIFECYCLE_TOPIC]) == 1
    msg = bus.messages[LIFECYCLE_TOPIC][0]
    assert msg["sessionId"] == "sess-k-1"
    assert msg["outcomeCode"] == "PROMISE_TO_PAY"

    # Rejects PII fields (e.g., PAN or phone) in DLQ/lifecycle payloads
    with pytest.raises(ValueError, match="PII"):
        producer.emit_dlq(
            session_id="sess-k-2",
            flow_type="PRE_DISBURSAL",
            target_endpoint="/nbfc/cpv-service/cpv/v1/ivr/callback",
            idempotency_key="sess-k-2:ivr-callback",
            payload={"notes": "PAN ABCDE1234F phone 9876543210"},
            attempt_count=3,
            last_http_status=503,
            last_error_code="SERVICE_UNAVAILABLE",
        )

    producer.emit_dlq(
        session_id="sess-k-2",
        flow_type="PRE_DISBURSAL",
        target_endpoint="/nbfc/cpv-service/cpv/v1/ivr/callback",
        idempotency_key="sess-k-2:ivr-callback",
        payload={"Session_ID": "sess-k-2", "DTMF_Capture": "0"},
        attempt_count=3,
        last_http_status=503,
        last_error_code="SERVICE_UNAVAILABLE",
    )
    assert len(bus.messages[DLQ_TOPIC]) == 1
