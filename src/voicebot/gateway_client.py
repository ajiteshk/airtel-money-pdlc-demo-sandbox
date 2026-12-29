"""Airtel Money Limited API Gateway client with HMAC signing, idempotency, retries, and circuit breaking."""

from __future__ import annotations

import hashlib
import hmac
import json
import random
import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol


DEFAULT_REPLAY_WINDOW_SEC = 300
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


class SecretProvider(Protocol):
    """Provides active HMAC signing keys (primary first, previous key second for rotation)."""

    def get_active_keys(self) -> list[str]: ...


class HttpTransport(Protocol):
    """Minimal transport interface for TLS 1.3 HTTP requests."""

    def send(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes,
        timeout_sec: float,
    ) -> tuple[int, dict[str, Any]]: ...


class GatewayError(RuntimeError):
    """Base error for Airtel Money Gateway failures."""


class GatewayRetryExhaustedError(GatewayError):
    """Raised when bounded retries are exhausted."""

    def __init__(self, message: str, attempts: int, last_status: int | None = None) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.last_status = last_status


class CircuitBreakerOpenError(GatewayError):
    """Raised when the circuit breaker is open."""


@dataclass(frozen=True)
class GatewayConfig:
    base_url: str
    client_id: str
    connect_timeout_sec: float = 2.0
    get_read_timeout_sec: float = 4.0
    post_read_timeout_sec: float = 5.0
    base_backoff_sec: float = 0.1
    circuit_failure_threshold: int = 5
    circuit_reset_sec: float = 30.0

    def __post_init__(self) -> None:
        if not self.base_url.startswith("https://"):
            raise ValueError("Gateway base_url must use TLS (https://)")
        if not self.client_id.strip():
            raise ValueError("client_id must be non-empty")


def build_canonical_payload(method: str, path: str, timestamp: str, body: bytes) -> bytes:
    prefix = f"{method.upper()}\n{path}\n{timestamp}\n".encode("utf-8")
    return prefix + body


def compute_hmac_signature(
    method: str, path: str, timestamp: str, body: bytes, key: str
) -> str:
    canonical = build_canonical_payload(method, path, timestamp, body)
    return hmac.new(key.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


def verify_hmac_request(
    method: str,
    path: str,
    timestamp: str,
    body: bytes,
    signature: str,
    active_keys: list[str],
    now_epoch: int | None = None,
    replay_window_sec: int = DEFAULT_REPLAY_WINDOW_SEC,
) -> bool:
    """Verify HMAC-SHA256 request signature supporting dual-key rotation and replay window."""
    try:
        req_ts = int(timestamp)
    except ValueError:
        return False

    current = int(time.time()) if now_epoch is None else now_epoch
    if abs(current - req_ts) > replay_window_sec:
        return False

    for key in active_keys:
        expected = compute_hmac_signature(method, path, timestamp, body, key)
        if hmac.compare_digest(expected, signature):
            return True
    return False


class AirtelGatewayClient:
    """TLS-only HMAC-signed REST client for Airtel Money Limited's API Gateway."""

    def __init__(
        self,
        config: GatewayConfig,
        secret_provider: SecretProvider,
        transport: HttpTransport,
        clock_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        self._secret_provider = secret_provider
        self._transport = transport
        self._clock = clock_fn
        self._sleep = sleep_fn
        self._consecutive_failures = 0
        self._circuit_opened_at: float | None = None

    def _check_circuit(self) -> None:
        if self._circuit_opened_at is None:
            return
        if (self._clock() - self._circuit_opened_at) >= self._config.circuit_reset_sec:
            self._circuit_opened_at = None
            self._consecutive_failures = 0
            return
        raise CircuitBreakerOpenError("Airtel Gateway circuit breaker is open")

    def _record_success(self) -> None:
        self._consecutive_failures = 0
        self._circuit_opened_at = None

    def _record_failure(self) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._config.circuit_failure_threshold:
            self._circuit_opened_at = self._clock()

    def _sign_headers(
        self,
        method: str,
        path: str,
        body: bytes,
        correlation_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, str]:
        keys = self._secret_provider.get_active_keys()
        if not keys:
            raise GatewayError("No active HMAC signing keys available")
        ts = str(int(self._clock()))
        sig = compute_hmac_signature(method, path, ts, body, keys[0])
        headers = {
            "X-Client-Id": self._config.client_id,
            "X-Timestamp": ts,
            "X-Signature": sig,
            "X-Correlation-Id": correlation_id,
            "Content-Type": "application/json",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    def get(self, path: str, correlation_id: str, max_retries: int = 1) -> dict[str, Any]:
        return self._execute(
            method="GET",
            path=path,
            body=b"",
            correlation_id=correlation_id,
            idempotency_key=None,
            timeout_sec=self._config.get_read_timeout_sec,
            max_retries=max_retries,
        )

    def post(
        self,
        path: str,
        payload: dict[str, Any],
        correlation_id: str,
        idempotency_key: str,
        max_retries: int = 3,
    ) -> dict[str, Any]:
        if not idempotency_key.strip():
            raise ValueError("idempotency_key is required for POST mutations")
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return self._execute(
            method="POST",
            path=path,
            body=body,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            timeout_sec=self._config.post_read_timeout_sec,
            max_retries=max_retries,
        )

    def _execute(
        self,
        method: str,
        path: str,
        body: bytes,
        correlation_id: str,
        idempotency_key: str | None,
        timeout_sec: float,
        max_retries: int,
    ) -> dict[str, Any]:
        self._check_circuit()
        url = self._config.base_url.rstrip("/") + path
        last_status: int | None = None
        total_attempts = max_retries + 1

        for attempt in range(1, total_attempts + 1):
            headers = self._sign_headers(method, path, body, correlation_id, idempotency_key)
            try:
                status, data = self._transport.send(method, url, headers, body, timeout_sec)
            except Exception as exc:
                self._record_failure()
                if attempt == total_attempts:
                    raise GatewayRetryExhaustedError(
                        f"{method} {path} failed after {attempt} attempts: {exc}",
                        attempts=attempt,
                        last_status=last_status,
                    ) from exc
                self._sleep(self._backoff_delay(attempt))
                continue

            last_status = status
            if 200 <= status < 300:
                self._record_success()
                return data

            if status not in RETRYABLE_STATUS_CODES:
                raise GatewayError(f"{method} {path} returned non-retryable HTTP {status}")

            self._record_failure()
            if attempt == total_attempts:
                raise GatewayRetryExhaustedError(
                    f"{method} {path} exhausted {attempt} attempts with HTTP {status}",
                    attempts=attempt,
                    last_status=status,
                )
            self._sleep(self._backoff_delay(attempt))

        raise GatewayRetryExhaustedError(
            f"{method} {path} failed unexpectedly", attempts=total_attempts, last_status=last_status
        )

    def _backoff_delay(self, attempt: int) -> float:
        base = self._config.base_backoff_sec * (3 ** (attempt - 1))
        jitter = random.uniform(0.0, 0.05)
        return base + jitter
