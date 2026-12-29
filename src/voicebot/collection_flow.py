"""Collection Tele-calling Reminder voice flow, payment link minting, and disposition recording."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Protocol


CARE_CONTACTS = "1800 3020 or email wecare@airtelmoney.in"
ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[+-]\d{2}:\d{2}|Z)")
DEFAULT_LOCK_TTL_SEC = 900


class RedisSessionLock(Protocol):
    """Redis-compatible distributed lock & short-lived session cache (call:lock:{sessionId})."""

    def acquire(self, key: str, ttl_sec: int) -> bool: ...
    def get(self, key: str) -> str | None: ...
    def set(self, key: str, value: str, ttl_sec: int) -> None: ...


class InMemoryRedisLock:
    """In-memory Redis-compatible double for hermetic local testing."""

    def __init__(self, clock_fn: Callable[[], float] = time.time) -> None:
        self._clock = clock_fn
        self._locks: dict[str, float] = {}
        self._values: dict[str, tuple[str, float]] = {}

    def acquire(self, key: str, ttl_sec: int) -> bool:
        now = self._clock()
        exp = self._locks.get(key)
        if exp is not None and exp > now:
            return False
        self._locks[key] = now + ttl_sec
        return True

    def get(self, key: str) -> str | None:
        entry = self._values.get(key)
        if entry is None:
            return None
        val, exp = entry
        if exp <= self._clock():
            self._values.pop(key, None)
            return None
        return val

    def set(self, key: str, value: str, ttl_sec: int) -> None:
        self._values[key] = (value, self._clock() + ttl_sec)


class CollectionGateway(Protocol):
    def get_emi_dues(self, loan_account_ref: str, correlation_id: str) -> dict[str, Any]: ...
    def generate_payment_link(
        self, payload: dict[str, Any], idempotency_key: str, correlation_id: str
    ) -> dict[str, Any]: ...
    def record_disposition(
        self, payload: dict[str, Any], idempotency_key: str, correlation_id: str
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class CollectionResult:
    session_id: str
    disposition: str
    payment_link_ref: str | None
    escalated_to_agent: bool
    replay_count: int
    spoken_transcript: str


class CollectionOrchestrator:
    """Runs Collection reminder calls with capped single-mint payment links and guaranteed dispositions."""

    def __init__(
        self,
        gateway: CollectionGateway,
        transfer_fn: Callable[[str], None] | None = None,
        redis_lock: RedisSessionLock | None = None,
    ) -> None:
        self._gateway = gateway
        self._transfer_fn = transfer_fn
        self._redis_lock: RedisSessionLock = redis_lock or InMemoryRedisLock()

    def mint_payment_link_once(
        self,
        session_id: str,
        loan_account_ref: str,
        requested_amount: float,
        total_outstanding: float,
        currency: str = "INR",
    ) -> dict[str, Any]:
        lock_key = f"call:lock:{session_id}:paylink"
        cache_key = f"call:paylink:{session_id}"

        cached = self._redis_lock.get(cache_key)
        if cached is not None:
            return json.loads(cached)

        if not self._redis_lock.acquire(lock_key, ttl_sec=DEFAULT_LOCK_TTL_SEC):
            cached_after = self._redis_lock.get(cache_key)
            if cached_after is not None:
                return json.loads(cached_after)
            raise RuntimeError(f"Payment link mint already in progress for session {session_id}")

        capped_amount = min(float(requested_amount), float(total_outstanding))
        if capped_amount <= 0:
            raise ValueError("Payment link amount must be positive")

        result = self._gateway.generate_payment_link(
            payload={
                "loanAccountRef": loan_account_ref,
                "amount": int(capped_amount) if capped_amount.is_integer() else capped_amount,
                "currency": currency,
                "description": "Personal Loan EMI Payment",
            },
            idempotency_key=f"{session_id}:paylink",
            correlation_id=session_id,
        )
        self._redis_lock.set(cache_key, json.dumps(result, sort_keys=True), ttl_sec=DEFAULT_LOCK_TTL_SEC)
        return result

    def run_call(
        self,
        session_id: str,
        loan_account_ref: str,
        utterances: list[str],
    ) -> CollectionResult:
        spoken: list[str] = []
        disposition = "NOT_REACHABLE"
        follow_up_at: str | None = None
        notes = "Automated collection call outcome"
        payment_link_ref: str | None = None
        escalated = False
        replay_count = 0

        dues = self._gateway.get_emi_dues(loan_account_ref, correlation_id=session_id)
        emi_amount = dues["nextEmiAmount"]
        due_date = dues["nextDueDate"]
        total_outstanding = dues["totalOutstanding"]
        currency = dues.get("currency", "INR")

        spoken.append(
            "This call is recorded with consent. Hello, this is a call from Airtel Money Limited "
            "regarding the EMI on your personal loan."
        )
        due_prompt = f"Your EMI of ₹{emi_amount} was due on {due_date}. Can you make the payment today?"
        spoken.append(due_prompt)

        idx = 0
        while idx < len(utterances):
            raw = (utterances[idx] or "").strip()
            text = raw.lower()
            idx += 1

            if not text:
                if replay_count == 0:
                    replay_count = 1
                    spoken.append(due_prompt)
                    continue
                disposition = "NOT_REACHABLE"
                notes = "No input after single prompt replay"
                break

            if "refuse" in text or "dispute" in text or "won't pay" in text:
                disposition = "REFUSED"
                notes = "Borrower refused or disputed EMI"
                break

            if "already paid" in text or "paid yesterday" in text:
                disposition = "ALREADY_PAID"
                notes = "Borrower stated EMI already paid"
                break

            if "call back" in text or "callback" in text:
                disposition = "CALL_BACK"
                follow_up_at = self._extract_or_default_followup(raw)
                notes = "Borrower requested callback"
                break

            if "promise" in text or "will pay on" in text:
                disposition = "PROMISE_TO_PAY"
                follow_up_at = self._extract_or_default_followup(raw)
                notes = "Borrower provided promise to pay"
                break

            if "pay now" in text or "send link" in text or "yes" in text:
                disposition = "FOLLOW_UP"
                follow_up_at = self._extract_or_default_followup(raw)
                try:
                    link_resp = self.mint_payment_link_once(
                        session_id=session_id,
                        loan_account_ref=loan_account_ref,
                        requested_amount=emi_amount,
                        total_outstanding=total_outstanding,
                        currency=currency,
                    )
                    payment_link_ref = link_resp["referenceId"]
                    notes = f"Hosted payment link minted ({payment_link_ref})"
                    spoken.append(
                        "Thank you. I'm sending you a secure payment link now — you can complete the payment using it."
                    )
                except Exception:
                    payment_link_ref = None
                    notes = "Payment link gateway unavailable; follow-up required"
                    spoken.append(
                        f"Sorry, we could not generate the payment link right now. For assistance, call {CARE_CONTACTS}."
                    )
                break

            disposition = "FOLLOW_UP"
            follow_up_at = self._extract_or_default_followup(raw)
            notes = "Unclear response; scheduled follow-up"
            break

        disp_payload: dict[str, Any] = {
            "loanAccountRef": loan_account_ref,
            "disposition": disposition,
            "notes": notes,
        }
        if disposition in {"PROMISE_TO_PAY", "CALL_BACK", "FOLLOW_UP"}:
            disp_payload["followUpAt"] = follow_up_at or self._default_followup_iso()

        disp_resp = self._gateway.record_disposition(
            payload=disp_payload,
            idempotency_key=f"{session_id}:disposition",
            correlation_id=session_id,
        )

        if disp_resp.get("escalateToAgent"):
            escalated = True
            spoken.append("Let me connect you to our agent.")
            if self._transfer_fn is not None:
                self._transfer_fn(session_id)
        else:
            spoken.append(f"For any assistance, call {CARE_CONTACTS}. Thank you.")

        return CollectionResult(
            session_id=session_id,
            disposition=disposition,
            payment_link_ref=payment_link_ref,
            escalated_to_agent=escalated,
            replay_count=replay_count,
            spoken_transcript=" ".join(spoken),
        )

    def _extract_or_default_followup(self, text: str) -> str:
        match = ISO_TS_RE.search(text)
        if match:
            return match.group(0)
        return self._default_followup_iso()

    @staticmethod
    def _default_followup_iso() -> str:
        return (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat().replace("+00:00", "Z")
