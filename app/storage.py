"""PII-minimized persistence repository and Redis/memory session cache."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
import uuid

from app.pii import redact_payload, redact_pii


SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class CallRepository:
    """Repository for call_sessions, payment_link_events, and outbound_dlq."""

    def __init__(self, database_url: str = "sqlite:///:memory:") -> None:
        self._database_url = database_url
        self._lock = threading.Lock()
        if database_url.startswith("sqlite:///"):
            db_path = database_url[len("sqlite:///") :]
        elif database_url == "sqlite:///:memory:":
            db_path = ":memory:"
        else:
            # Local lower-env fallback when running without live Postgres driver
            db_path = ":memory:"
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        sql = SCHEMA_PATH.read_text(encoding="utf-8")
        with self._lock:
            self._conn.executescript(sql)
            self._conn.commit()

    def ping(self) -> bool:
        with self._lock:
            cur = self._conn.execute("SELECT 1")
            return cur.fetchone() is not None

    def create_session(
        self,
        *,
        session_id: str,
        flow_type: str,
        external_ref: str,
        order_id: str | None,
        language_code: str,
        consent_announced: bool,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        consent_ts = now if consent_announced else None
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO call_sessions (
                    session_id, flow_type, external_ref, order_id, language_code,
                    consent_announced, consent_timestamp, started_at,
                    prompt_replay_count, gateway_status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 'PENDING', ?, ?)
                """,
                (
                    session_id,
                    flow_type,
                    external_ref,
                    order_id,
                    language_code,
                    1 if consent_announced else 0,
                    consent_ts,
                    now,
                    now,
                    now,
                ),
            )
            self._conn.commit()
        return self.get_session(session_id) or {}

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM call_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            return dict(row) if row is not None else None

    def update_session_status(
        self,
        session_id: str,
        *,
        gateway_status: str | None = None,
        terminal_outcome: str | None = None,
        ended: bool = False,
    ) -> None:
        now = _utc_now_iso()
        updates = ["updated_at = ?"]
        params: list[Any] = [now]
        if gateway_status is not None:
            updates.append("gateway_status = ?")
            params.append(gateway_status)
        if terminal_outcome is not None:
            updates.append("terminal_outcome = ?")
            params.append(terminal_outcome)
        if ended:
            updates.append("ended_at = ?")
            params.append(now)
        params.append(session_id)
        with self._lock:
            self._conn.execute(
                f"UPDATE call_sessions SET {', '.join(updates)} WHERE session_id = ?",
                tuple(params),
            )
            self._conn.commit()

    def record_payment_link_event(
        self,
        *,
        session_id: str,
        loan_account_ref: str,
        amount: float,
        currency: str,
        reference_id: str | None,
        expires_at: str | None,
        idempotency_key: str,
        status: str,
    ) -> str:
        event_id = str(uuid.uuid4())
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO payment_link_events (
                    id, session_id, loan_account_ref, amount, currency,
                    reference_id, expires_at, idempotency_key, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    session_id,
                    loan_account_ref,
                    amount,
                    currency,
                    reference_id,
                    expires_at,
                    idempotency_key,
                    status,
                    now,
                ),
            )
            self._conn.commit()
        return event_id

    def list_payment_links(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM payment_link_events WHERE session_id = ?", (session_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def enqueue_dlq(
        self,
        *,
        session_id: str,
        endpoint: str,
        idempotency_key: str,
        payload: dict[str, Any],
        attempt_count: int,
        last_error: str,
    ) -> str:
        dlq_id = str(uuid.uuid4())
        next_retry = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        redacted_json = json.dumps(redact_payload(payload), separators=(",", ":"))
        redacted_error = redact_pii(last_error)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO outbound_dlq (
                    id, session_id, endpoint, idempotency_key, payload_redacted,
                    attempt_count, last_error, next_retry_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')
                """,
                (
                    dlq_id,
                    session_id,
                    endpoint,
                    idempotency_key,
                    redacted_json,
                    attempt_count,
                    redacted_error,
                    next_retry,
                ),
            )
            self._conn.commit()
        return dlq_id

    def list_dlq(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM outbound_dlq").fetchall()
            return [dict(r) for r in rows]


class InMemorySessionCache:
    """Thread-safe TTL session cache and dedup lock (Redis interface compatible)."""

    def __init__(self, default_ttl_sec: int = 1800) -> None:
        self._default_ttl_sec = default_ttl_sec
        self._lock = threading.Lock()
        self._store: dict[str, tuple[Any, float]] = {}

    def ping(self) -> bool:
        return True

    def _purge_expired(self, key: str) -> None:
        entry = self._store.get(key)
        if entry is not None and entry[1] <= time.monotonic():
            del self._store[key]

    def set_session(self, session_id: str, data: dict[str, Any], ttl_sec: int | None = None) -> None:
        ttl = ttl_sec if ttl_sec is not None else self._default_ttl_sec
        with self._lock:
            self._store[f"session:{session_id}"] = (redact_payload(data), time.monotonic() + ttl)

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        key = f"session:{session_id}"
        with self._lock:
            self._purge_expired(key)
            entry = self._store.get(key)
            return entry[0] if entry is not None else None

    def acquire_dedup_lock(self, session_id: str, operation: str, ttl_sec: int = 120) -> bool:
        key = f"dedup:{session_id}:{operation}"
        with self._lock:
            self._purge_expired(key)
            if key in self._store:
                return False
            self._store[key] = (True, time.monotonic() + ttl_sec)
            return True

    def release_dedup_lock(self, session_id: str, operation: str) -> None:
        key = f"dedup:{session_id}:{operation}"
        with self._lock:
            self._store.pop(key, None)
