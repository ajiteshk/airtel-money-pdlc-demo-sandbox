"""Call session persistence, Redis-compatible session locking, and zero-PII Kafka audit/DLQ producers."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable


LIFECYCLE_TOPIC = "aml.voicebot.call.lifecycle.v1"
DLQ_TOPIC = "aml.voicebot.callback.dlq.v1"

PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
PHONE_RE = re.compile(r"\b[6-9]\d{9}\b")
CARD_RE = re.compile(r"\b(?:\d[ -]*?){12,19}\b")


def validate_environment_isolation(env_name: str, db_host: str) -> None:
    """Prevent non-production environments from connecting to production database/broker hosts."""
    lower_env = env_name.strip().lower()
    lower_host = db_host.strip().lower()
    if lower_env != "prod" and ("prod" in lower_host or "production" in lower_host):
        raise ValueError(
            f"Non-production environment {env_name!r} cannot connect to production host {db_host!r}"
        )


def _contains_pii(obj: Any) -> bool:
    serialized = json.dumps(obj, sort_keys=True)
    return bool(PAN_RE.search(serialized) or PHONE_RE.search(serialized) or CARD_RE.search(serialized))


@dataclass(frozen=True)
class CallSessionRecord:
    session_id: str
    flow_type: str
    external_ref: str
    language_code: str
    state: str
    outcome_code: str
    callback_status: str
    payment_link_ref: str | None = None


class CallSessionStore:
    """Non-PII call session store (SQLite-backed for hermetic local testing, matching Postgres DDL)."""

    def __init__(self, db_path: str = ":memory:", hash_salt: str = "") -> None:
        if not hash_salt:
            raise ValueError("hash_salt must be non-empty")
        self._salt = hash_salt
        self._conn = sqlite3.connect(db_path)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS voice_call_sessions (
                session_id TEXT PRIMARY KEY,
                flow_type TEXT NOT NULL,
                external_ref_hash TEXT NOT NULL,
                language_code TEXT NOT NULL,
                state TEXT NOT NULL,
                outcome_code TEXT NOT NULL,
                callback_status TEXT NOT NULL,
                payment_link_ref TEXT,
                started_at TEXT NOT NULL,
                ended_at TEXT
            )
            """
        )
        self._conn.commit()

    def _hash_ref(self, ref: str) -> str:
        return hashlib.sha256(f"{self._salt}:{ref}".encode("utf-8")).hexdigest()

    def upsert(self, record: CallSessionRecord) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self._conn.execute(
            """
            INSERT INTO voice_call_sessions (
                session_id, flow_type, external_ref_hash, language_code,
                state, outcome_code, callback_status, payment_link_ref, started_at, ended_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                state=excluded.state,
                outcome_code=excluded.outcome_code,
                callback_status=excluded.callback_status,
                payment_link_ref=excluded.payment_link_ref,
                ended_at=excluded.ended_at
            """,
            (
                record.session_id,
                record.flow_type,
                self._hash_ref(record.external_ref),
                record.language_code,
                record.state,
                record.outcome_code,
                record.callback_status,
                record.payment_link_ref,
                now,
                now if record.state == "ENDED" else None,
            ),
        )
        self._conn.commit()

    def get(self, session_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM voice_call_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        return dict(row) if row is not None else None


class SessionLockManager:
    """Distributed per-call session lock with TTL (matches Redis call:lock:{sessionId})."""

    def __init__(
        self,
        clock_fn: Callable[[], float] = time.time,
        default_ttl_sec: int = 900,
    ) -> None:
        self._clock = clock_fn
        self._default_ttl = default_ttl_sec
        self._locks: dict[str, float] = {}

    def acquire(self, session_id: str, ttl_sec: int | None = None) -> bool:
        key = f"call:lock:{session_id}"
        now = self._clock()
        expires_at = self._locks.get(key)
        if expires_at is not None and expires_at > now:
            return False
        self._locks[key] = now + (ttl_sec if ttl_sec is not None else self._default_ttl)
        return True

    def release(self, session_id: str) -> None:
        self._locks.pop(f"call:lock:{session_id}", None)


class InMemoryKafkaBus:
    """Hermetic Kafka bus double for local unit/integration testing."""

    def __init__(self) -> None:
        self.messages: dict[str, list[dict[str, Any]]] = defaultdict(list)

    def publish(self, topic: str, key: str, value: dict[str, Any]) -> None:
        self.messages[topic].append(dict(value))


class VoicebotAuditProducer:
    """Zero-PII Kafka producer for lifecycle telemetry and callback DLQ."""

    def __init__(self, bus: InMemoryKafkaBus) -> None:
        self._bus = bus

    def emit_lifecycle(
        self,
        session_id: str,
        flow_type: str,
        event_type: str,
        language_code: str,
        state_from: str,
        state_to: str,
        outcome_code: str,
        http_status: int | None = None,
        latency_ms: int | None = None,
    ) -> dict[str, Any]:
        event = {
            "eventId": str(uuid.uuid4()),
            "sessionId": session_id,
            "flowType": flow_type,
            "eventType": event_type,
            "languageCode": language_code,
            "stateFrom": state_from,
            "stateTo": state_to,
            "outcomeCode": outcome_code,
            "httpStatus": http_status,
            "latencyMs": latency_ms,
            "timestampUtc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        if _contains_pii(event):
            raise ValueError("Refused to publish lifecycle event containing PII")
        self._bus.publish(LIFECYCLE_TOPIC, key=session_id, value=event)
        return event

    def emit_dlq(
        self,
        session_id: str,
        flow_type: str,
        target_endpoint: str,
        idempotency_key: str,
        payload: dict[str, Any],
        attempt_count: int,
        last_http_status: int | None,
        last_error_code: str,
    ) -> dict[str, Any]:
        if _contains_pii(payload):
            raise ValueError("Refused to publish DLQ payload containing PII")
        record = {
            "dlqId": str(uuid.uuid4()),
            "sessionId": session_id,
            "flowType": flow_type,
            "targetEndpoint": target_endpoint,
            "idempotencyKey": idempotency_key,
            "payloadJson": json.dumps(payload, sort_keys=True),
            "attemptCount": attempt_count,
            "lastHttpStatus": last_http_status,
            "lastErrorCode": last_error_code,
            "createdAtUtc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        self._bus.publish(DLQ_TOPIC, key=session_id, value=record)
        return record
