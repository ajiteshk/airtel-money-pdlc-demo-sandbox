"""TDD tests for KAN-29: Airtel Money API Gateway client with HMAC signing, idempotency, and bounded retries."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

import pytest


class FakeSecretProvider:
    def __init__(self, primary: str, secondary: str | None = None) -> None:
        self._primary = primary
        self._secondary = secondary

    def get_active_keys(self) -> list[str]:
        keys = [self._primary]
        if self._secondary:
            keys.append(self._secondary)
        return keys


class StubTransport:
    def __init__(self, responses: list[tuple[int, dict[str, Any]]]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def send(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes,
        timeout_sec: float,
    ) -> tuple[int, dict[str, Any]]:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": body,
                "timeout_sec": timeout_sec,
            }
        )
        if not self._responses:
            raise RuntimeError("No stub response left")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_tc_028_16_hmac_signing_and_tls_enforcement() -> None:
    from src.voicebot.gateway_client import AirtelGatewayClient, GatewayConfig

    provider = FakeSecretProvider("unit-test-signing-key-v1")
    transport = StubTransport([(200, {"found": True, "sanctionedAmount": 150000})])
    client = AirtelGatewayClient(
        config=GatewayConfig(
            base_url="https://api.airtelmoney.in",
            client_id="google-voice-platform",
        ),
        secret_provider=provider,
        transport=transport,
        sleep_fn=lambda _: None,
    )

    resp = client.get(
        "/personal/loan/v1/loan-details/APP-001",
        correlation_id="sess-001",
    )
    assert resp["found"] is True
    assert len(transport.calls) == 1
    sent = transport.calls[0]
    assert sent["headers"]["X-Client-Id"] == "google-voice-platform"
    assert sent["headers"]["X-Correlation-Id"] == "sess-001"
    ts = sent["headers"]["X-Timestamp"]
    canonical = f"GET\n/personal/loan/v1/loan-details/APP-001\n{ts}\n".encode("utf-8")
    expected_sig = hmac.new(
        b"unit-test-signing-key-v1", canonical, hashlib.sha256
    ).hexdigest()
    assert sent["headers"]["X-Signature"] == expected_sig
    assert sent["timeout_sec"] == 4.0


def test_tc_028_16_rejects_plaintext_http_base_url() -> None:
    from src.voicebot.gateway_client import GatewayConfig

    with pytest.raises(ValueError, match="TLS"):
        GatewayConfig(base_url="http://api.airtelmoney.in", client_id="gvp")


def test_tc_028_16_verify_signature_with_dual_key_rotation_and_replay_window() -> None:
    from src.voicebot.gateway_client import verify_hmac_request

    now = int(time.time())
    keys = ["rotated-key-new", "rotated-key-old"]
    body = b'{"status":"ok"}'
    canonical = f"POST\n/nbfc/cpv-service/cpv/v1/ivr/callback\n{now}\n".encode("utf-8") + body
    sig_old = hmac.new(b"rotated-key-old", canonical, hashlib.sha256).hexdigest()

    assert verify_hmac_request(
        method="POST",
        path="/nbfc/cpv-service/cpv/v1/ivr/callback",
        timestamp=str(now),
        body=body,
        signature=sig_old,
        active_keys=keys,
        now_epoch=now,
    )

    stale_ts = now - 301
    stale_canonical = f"POST\n/nbfc/cpv-service/cpv/v1/ivr/callback\n{stale_ts}\n".encode("utf-8") + body
    sig_stale = hmac.new(b"rotated-key-new", stale_canonical, hashlib.sha256).hexdigest()
    assert not verify_hmac_request(
        method="POST",
        path="/nbfc/cpv-service/cpv/v1/ivr/callback",
        timestamp=str(stale_ts),
        body=body,
        signature=sig_stale,
        active_keys=keys,
        now_epoch=now,
    )


def test_tc_028_07_post_idempotency_and_bounded_retries_succeed() -> None:
    from src.voicebot.gateway_client import AirtelGatewayClient, GatewayConfig

    provider = FakeSecretProvider("unit-test-signing-key-v1")
    transport = StubTransport(
        [
            (503, {"error": "unavailable"}),
            (503, {"error": "unavailable"}),
            (200, {"acknowledged": True}),
        ]
    )
    sleeps: list[float] = []
    client = AirtelGatewayClient(
        config=GatewayConfig(
            base_url="https://api.airtelmoney.in",
            client_id="google-voice-platform",
        ),
        secret_provider=provider,
        transport=transport,
        sleep_fn=sleeps.append,
    )

    result = client.post(
        "/nbfc/cpv-service/cpv/v1/ivr/callback",
        payload={"Session_ID": "sess-99", "DTMF_Capture": "1"},
        correlation_id="sess-99",
        idempotency_key="sess-99:ivr-callback",
        max_retries=3,
    )
    assert result["acknowledged"] is True
    assert len(transport.calls) == 3
    assert all(
        c["headers"]["Idempotency-Key"] == "sess-99:ivr-callback"
        for c in transport.calls
    )
    assert len(sleeps) == 2
    assert transport.calls[0]["timeout_sec"] == 5.0


def test_tc_028_07_post_exhausts_retry_bound_and_opens_circuit_breaker() -> None:
    from src.voicebot.gateway_client import (
        AirtelGatewayClient,
        CircuitBreakerOpenError,
        GatewayConfig,
        GatewayRetryExhaustedError,
    )

    provider = FakeSecretProvider("unit-test-signing-key-v1")
    transport = StubTransport([(503, {"error": "down"})] * 5)
    client = AirtelGatewayClient(
        config=GatewayConfig(
            base_url="https://api.airtelmoney.in",
            client_id="google-voice-platform",
            circuit_failure_threshold=2,
        ),
        secret_provider=provider,
        transport=transport,
        sleep_fn=lambda _: None,
    )

    with pytest.raises(GatewayRetryExhaustedError) as exc_info:
        client.post(
            "/personal/loan/v1/collection/payment-link",
            payload={"loanAccountRef": "LN-1", "amount": 1000},
            correlation_id="sess-100",
            idempotency_key="sess-100:paylink",
            max_retries=2,
        )
    assert exc_info.value.attempts == 3  # 1 initial + 2 retries
    assert len(transport.calls) == 3

    # Next call trips circuit breaker immediately without invoking transport
    with pytest.raises(CircuitBreakerOpenError):
        client.post(
            "/personal/loan/v1/collection/payment-link",
            payload={"loanAccountRef": "LN-1", "amount": 1000},
            correlation_id="sess-101",
            idempotency_key="sess-101:paylink",
            max_retries=2,
        )
    assert len(transport.calls) == 3
