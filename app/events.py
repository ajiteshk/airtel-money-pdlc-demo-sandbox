"""Zero-PII Kafka / Pub/Sub audit event publishers."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Protocol
import uuid

from app.pii import PIIRedactionFilter, redact_payload


TOPIC_CALL_LIFECYCLE = "voicebot.call.lifecycle.v1"
TOPIC_OUTCOME_SUBMITTED = "voicebot.outcome.submitted.v1"
TOPIC_PAYMENT_LINK_REQUESTED = "voicebot.payment_link.requested.v1"
TOPIC_DLQ_ENQUEUED = "voicebot.dlq.enqueued.v1"

ALLOWED_TOPICS = frozenset(
    {
        TOPIC_CALL_LIFECYCLE,
        TOPIC_OUTCOME_SUBMITTED,
        TOPIC_PAYMENT_LINK_REQUESTED,
        TOPIC_DLQ_ENQUEUED,
    }
)

logger = logging.getLogger(__name__)
logger.addFilter(PIIRedactionFilter())


class AuditEventPublisher(Protocol):
    def publish(self, topic: str, payload: dict[str, Any]) -> dict[str, Any]: ...


class InMemoryAuditEventPublisher:
    """Zero-PII audit event publisher storing redacted envelopes for local/test runs."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def publish(self, topic: str, payload: dict[str, Any]) -> dict[str, Any]:
        if topic not in ALLOWED_TOPICS:
            raise ValueError(f"Unsupported audit topic: {topic}")
        sanitized = redact_payload(payload)
        sanitized.setdefault("eventId", str(uuid.uuid4()))
        sanitized.setdefault("timestamp", datetime.now(timezone.utc).isoformat())
        envelope = {"topic": topic, "payload": sanitized}
        self.events.append(envelope)
        logger.info("Audit event published topic=%s eventId=%s", topic, sanitized["eventId"])
        return envelope
