"""Airtel Money Limited API Gateway client with TLS 1.2+, HMAC, retries, CB, and DLQ."""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import hashlib
import hmac
import json
import random
import ssl
import time
from typing import Any

import httpx

from app.events import (
    TOPIC_DLQ_ENQUEUED,
    TOPIC_OUTCOME_SUBMITTED,
    AuditEventPublisher,
)
from app.storage import CallRepository, InMemorySessionCache


REPLAY_WINDOW_SECONDS = 300
GET_TIMEOUT_SEC = 2.0
POST_TIMEOUT_SEC = 3.0


class GatewayRequestError(RuntimeError):
    """Raised when an outbound AML API Gateway request fails after retries."""


class CircuitBreakerOpenError(GatewayRequestError):
    """Raised when the gateway circuit breaker is open."""


class DuplicateDispatchError(GatewayRequestError):
    """Raised when a concurrent duplicate mutation is blocked by Redis dedup lock."""


def _canonical_string(method: str, path: str, timestamp: str, body: bytes) -> bytes:
    body_hash = hashlib.sha256(body).hexdigest()
    return f"{method.upper()}\n{path}\n{timestamp}\n{body_hash}".encode("utf-8")


def sign_request(
    *,
    method: str,
    path: str,
    body: bytes,
    client_id: str,
    secret: str,
    timestamp: str | None = None,
) -> dict[str, str]:
    """Produce HMAC-SHA256 authentication headers for Airtel Money API Gateway."""
    ts = timestamp if timestamp is not None else str(int(time.time()))
    canonical = _canonical_string(method, path, ts, body)
    signature = hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    return {
        "X-Client-Id": client_id,
        "X-Timestamp": ts,
        "X-Signature": signature,
    }


def verify_signature(
    *,
    method: str,
    path: str,
    body: bytes,
    signature: str,
    timestamp: str,
    primary_secret: str,
    secondary_secret: str | None = None,
    now_epoch: int | None = None,
    replay_window_sec: int = REPLAY_WINDOW_SECONDS,
) -> bool:
    """Verify HMAC signature with dual-secret rotation and replay protection."""
    try:
        ts_int = int(timestamp)
    except (TypeError, ValueError):
        return False

    current = now_epoch if now_epoch is not None else int(time.time())
    if abs(current - ts_int) > replay_window_sec:
        return False

    canonical = _canonical_string(method, path, timestamp, body)
    for candidate_secret in (primary_secret, secondary_secret):
        if not candidate_secret:
            continue
        expected = hmac.new(
            candidate_secret.encode("utf-8"), canonical, hashlib.sha256
        ).hexdigest()
        if hmac.compare_digest(expected, signature):
            return True
    return False


def ivr_callback_idempotency_key(session_id: str) -> str:
    return f"{session_id}:ivr-callback"


def payment_link_idempotency_key(session_id: str, amount: float) -> str:
    return f"{session_id}:payment-link:{round(amount)}"


def disposition_idempotency_key(session_id: str) -> str:
    return f"{session_id}:disposition"


class CircuitBreaker:
    """Sliding-window circuit breaker (opens at >=50% error rate over 20 calls)."""

    def __init__(
        self,
        window_size: int = 20,
        error_threshold: float = 0.5,
        cooldown_sec: float = 30.0,
    ) -> None:
        self._window_size = window_size
        self._error_threshold = error_threshold
        self._cooldown_sec = cooldown_sec
        self._results: deque[bool] = deque(maxlen=window_size)
        self._opened_at: float | None = None

    def allow_request(self) -> None:
        if self._opened_at is not None:
            if (time.monotonic() - self._opened_at) < self._cooldown_sec:
                raise CircuitBreakerOpenError("AML API Gateway circuit breaker is open")
            self._opened_at = None
            self._results.clear()

    def record_success(self) -> None:
        self._results.append(True)

    def record_failure(self) -> None:
        self._results.append(False)
        if len(self._results) >= self._window_size:
            failures = sum(1 for ok in self._results if not ok)
            if (failures / len(self._results)) >= self._error_threshold:
                self._opened_at = time.monotonic()


def _create_tls12_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


class AMLGatewayClient:
    """HTTP client for Airtel Money Limited API Gateway."""

    def __init__(
        self,
        *,
        base_url: str,
        client_id: str,
        hmac_secret: str,
        repo: CallRepository,
        cache: InMemorySessionCache,
        event_publisher: AuditEventPublisher,
        transport: httpx.BaseTransport | None = None,
        base_backoff_sec: float = 0.2,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._client_id = client_id
        self._hmac_secret = hmac_secret
        self._repo = repo
        self._cache = cache
        self._events = event_publisher
        self._cb = CircuitBreaker()
        self._base_backoff_sec = base_backoff_sec
        self._client = httpx.Client(
            base_url=self._base_url,
            verify=_create_tls12_ssl_context(),
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def _send_with_retries(
        self,
        *,
        method: str,
        path: str,
        payload: dict[str, Any] | None,
        timeout_sec: float,
        max_retries: int,
        idempotency_key: str | None = None,
    ) -> tuple[httpx.Response, int]:
        raw_body = (
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
            if payload is not None
            else b""
        )
        last_exc: Exception | None = None
        attempts = 0

        for attempt in range(max_retries + 1):
            self._cb.allow_request()
            attempts += 1
            headers = sign_request(
                method=method,
                path=path,
                body=raw_body,
                client_id=self._client_id,
                secret=self._hmac_secret,
            )
            if payload is not None:
                headers["Content-Type"] = "application/json"
            if idempotency_key is not None:
                headers["Idempotency-Key"] = idempotency_key

            try:
                resp = self._client.request(
                    method=method,
                    url=path,
                    content=raw_body if payload is not None else None,
                    headers=headers,
                    timeout=timeout_sec,
                )
                if resp.status_code < 500:
                    self._cb.record_success()
                    return resp, attempts
                self._cb.record_failure()
                last_exc = GatewayRequestError(
                    f"Gateway returned HTTP {resp.status_code} on {method} {path}"
                )
            except httpx.HTTPError as exc:
                self._cb.record_failure()
                last_exc = exc

            if attempt < max_retries:
                delay = self._base_backoff_sec * (2**attempt) + random.uniform(
                    0.0, self._base_backoff_sec * 0.25
                )
                time.sleep(delay)

        raise GatewayRequestError(
            f"Exhausted {attempts} attempts for {method} {path}: {last_exc}"
        ) from last_exc

    def get_loan_details(self, application_ref: str) -> dict[str, Any]:
        path = f"/personal/loan/v1/loan-details/{application_ref}"
        resp, _ = self._send_with_retries(
            method="GET",
            path=path,
            payload=None,
            timeout_sec=GET_TIMEOUT_SEC,
            max_retries=2,
        )
        resp.raise_for_status()
        return resp.json()

    def get_emi_dues(self, loan_account_ref: str) -> dict[str, Any]:
        path = f"/personal/loan/v1/collection/emi-dues/{loan_account_ref}"
        resp, _ = self._send_with_retries(
            method="GET",
            path=path,
            payload=None,
            timeout_sec=GET_TIMEOUT_SEC,
            max_retries=2,
        )
        resp.raise_for_status()
        return resp.json()

    def submit_ivr_callback(
        self,
        *,
        session_id: str,
        order_id: str,
        dtmf_capture: str,
        caller_status: str,
    ) -> dict[str, Any]:
        path = "/nbfc/cpv-service/cpv/v1/ivr/callback"
        idemp_key = ivr_callback_idempotency_key(session_id)
        if not self._cache.acquire_dedup_lock(session_id, "ivr-callback"):
            raise DuplicateDispatchError(f"Duplicate ivr-callback dispatch for {session_id}")

        payload = {
            "metaData": {"orderId": order_id},
            "DTMF_Capture": dtmf_capture,
            "Caller_Status": caller_status,
            "Session_ID": session_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        try:
            resp, _ = self._send_with_retries(
                method="POST",
                path=path,
                payload=payload,
                timeout_sec=POST_TIMEOUT_SEC,
                max_retries=3,
                idempotency_key=idemp_key,
            )
            self._repo.update_session_status(session_id, gateway_status="SUBMITTED")
            self._events.publish(
                TOPIC_OUTCOME_SUBMITTED,
                {
                    "sessionId": session_id,
                    "flowType": "PRE_DISBURSAL",
                    "endpoint": path,
                    "outcomeCode": caller_status,
                    "gatewayHttpStatus": resp.status_code,
                    "idempotencyKey": idemp_key,
                },
            )
            return resp.json() if resp.content else {"status": "ok"}
        except GatewayRequestError as exc:
            self._repo.enqueue_dlq(
                session_id=session_id,
                endpoint=path,
                idempotency_key=idemp_key,
                payload=payload,
                attempt_count=4,
                last_error=str(exc),
            )
            self._repo.update_session_status(session_id, gateway_status="DLQ")
            self._events.publish(
                TOPIC_DLQ_ENQUEUED,
                {
                    "sessionId": session_id,
                    "endpoint": path,
                    "idempotencyKey": idemp_key,
                    "errorClass": type(exc).__name__,
                    "attemptCount": 4,
                },
            )
            raise
        finally:
            self._cache.release_dedup_lock(session_id, "ivr-callback")
