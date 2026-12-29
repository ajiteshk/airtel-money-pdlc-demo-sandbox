from __future__ import annotations

import time
import uuid
import httpx
import pytest


def _ephemeral_key() -> str:
    return uuid.uuid4().hex


def test_hmac_signing_and_dual_secret_rotation() -> None:
    from app.gateway_client import sign_request, verify_signature

    primary_key = _ephemeral_key()
    secondary_key = _ephemeral_key()
    body = b'{"metaData":{"orderId":"ORD-1"},"DTMF_Capture":"1"}'
    ts = str(int(time.time()))
    headers = sign_request(
        method="POST",
        path="/nbfc/cpv-service/cpv/v1/ivr/callback",
        body=body,
        client_id="aml-client-sit",
        secret=primary_key,
        timestamp=ts,
    )
    assert headers["X-Client-Id"] == "aml-client-sit"
    assert headers["X-Timestamp"] == ts
    assert len(headers["X-Signature"]) == 64

    # Verifies with primary key
    assert verify_signature(
        method="POST",
        path="/nbfc/cpv-service/cpv/v1/ivr/callback",
        body=body,
        signature=headers["X-Signature"],
        timestamp=ts,
        primary_secret=primary_key,
        secondary_secret=secondary_key,
    )

    # Verifies request signed with secondary (rotation) key
    old_headers = sign_request(
        method="POST",
        path="/nbfc/cpv-service/cpv/v1/ivr/callback",
        body=body,
        client_id="aml-client-sit",
        secret=secondary_key,
        timestamp=ts,
    )
    assert verify_signature(
        method="POST",
        path="/nbfc/cpv-service/cpv/v1/ivr/callback",
        body=body,
        signature=old_headers["X-Signature"],
        timestamp=ts,
        primary_secret=primary_key,
        secondary_secret=secondary_key,
    )

    # Rejects tampered signature
    assert not verify_signature(
        method="POST",
        path="/nbfc/cpv-service/cpv/v1/ivr/callback",
        body=body,
        signature="0" * 64,
        timestamp=ts,
        primary_secret=primary_key,
        secondary_secret=secondary_key,
    )

    # Rejects expired timestamp outside +/- 300s replay window
    stale_ts = str(int(time.time()) - 400)
    stale_headers = sign_request(
        method="POST",
        path="/nbfc/cpv-service/cpv/v1/ivr/callback",
        body=body,
        client_id="aml-client-sit",
        secret=primary_key,
        timestamp=stale_ts,
    )
    assert not verify_signature(
        method="POST",
        path="/nbfc/cpv-service/cpv/v1/ivr/callback",
        body=body,
        signature=stale_headers["X-Signature"],
        timestamp=stale_ts,
        primary_secret=primary_key,
    )


def test_idempotency_key_builders() -> None:
    from app.gateway_client import (
        disposition_idempotency_key,
        ivr_callback_idempotency_key,
        payment_link_idempotency_key,
    )

    assert ivr_callback_idempotency_key("sess-123") == "sess-123:ivr-callback"
    assert payment_link_idempotency_key("sess-123", 8500.4) == "sess-123:payment-link:8500"
    assert disposition_idempotency_key("sess-123") == "sess-123:disposition"


def test_bounded_retries_and_dlq_on_ivr_callback_exhaustion() -> None:
    from app.events import InMemoryAuditEventPublisher
    from app.gateway_client import AMLGatewayClient, GatewayRequestError
    from app.storage import CallRepository, InMemorySessionCache

    attempts: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(dict(request.headers))
        return httpx.Response(503, json={"error": "upstream_unavailable"})

    repo = CallRepository("sqlite:///:memory:")
    repo.create_session(
        session_id="sess-dlq-1",
        flow_type="PRE_DISBURSAL",
        external_ref="APP-9001",
        order_id="ORD-9001",
        language_code="en-IN",
        consent_announced=True,
    )
    cache = InMemorySessionCache()
    publisher = InMemoryAuditEventPublisher()

    client = AMLGatewayClient(
        base_url="https://api-sit.airtelmoney.in",
        client_id="aml-client-sit",
        hmac_secret=_ephemeral_key(),
        repo=repo,
        cache=cache,
        event_publisher=publisher,
        transport=httpx.MockTransport(handler),
        base_backoff_sec=0.001,
    )

    with pytest.raises(GatewayRequestError):
        client.submit_ivr_callback(
            session_id="sess-dlq-1",
            order_id="ORD-9001",
            dtmf_capture="1",
            caller_status="ACCEPT",
        )

    # 1 initial + 3 bounded retries = 4 total attempts
    assert len(attempts) == 4
    idemp_keys = {h["idempotency-key"] for h in attempts}
    assert idemp_keys == {"sess-dlq-1:ivr-callback"}

    dlq_rows = repo.list_dlq()
    assert len(dlq_rows) == 1
    assert dlq_rows[0]["session_id"] == "sess-dlq-1"
    assert dlq_rows[0]["idempotency_key"] == "sess-dlq-1:ivr-callback"
    assert dlq_rows[0]["status"] == "PENDING"
    assert dlq_rows[0]["attempt_count"] == 4

    session = repo.get_session("sess-dlq-1")
    assert session is not None
    assert session["gateway_status"] == "DLQ"

    dlq_events = [e for e in publisher.events if e["topic"] == "voicebot.dlq.enqueued.v1"]
    assert len(dlq_events) == 1
    assert dlq_events[0]["payload"]["sessionId"] == "sess-dlq-1"


def test_circuit_breaker_opens_at_50_pct_over_20_calls() -> None:
    from app.gateway_client import CircuitBreaker, CircuitBreakerOpenError

    cb = CircuitBreaker(window_size=20, error_threshold=0.5, cooldown_sec=60.0)
    for _ in range(10):
        cb.record_success()
    for _ in range(10):
        cb.record_failure()

    with pytest.raises(CircuitBreakerOpenError):
        cb.allow_request()


def test_redis_dedup_lock_prevents_concurrent_duplicate_dispatch() -> None:
    from app.storage import InMemorySessionCache

    cache = InMemorySessionCache()
    assert cache.acquire_dedup_lock("sess-1", "ivr-callback", ttl_sec=60) is True
    assert cache.acquire_dedup_lock("sess-1", "ivr-callback", ttl_sec=60) is False
    cache.release_dedup_lock("sess-1", "ivr-callback")
    assert cache.acquire_dedup_lock("sess-1", "ivr-callback", ttl_sec=60) is True
