"""Pre-Disbursal Calling voice flow orchestrator and IVR callback integration."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Protocol


CARE_CONTACTS = "1800 3020 or email wecare@airtelmoney.in"
ACCEPT_TOKENS = frozenset({"yes", "haan", "han", "applied", "confirm", "confirmed", "ji"})
DECLINE_TOKENS = frozenset({"no", "nahi", "nahin", "not applied", "did not apply", "decline"})
DOUBT_TOKENS = frozenset({"emi", "interest", "rate", "tenure", "fee", "processing", "valid"})


class PreDisbursalGateway(Protocol):
    def get_loan_details(self, application_ref: str, correlation_id: str) -> dict[str, Any]: ...
    def submit_ivr_callback(
        self, payload: dict[str, Any], idempotency_key: str, correlation_id: str
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class PreDisbursalResult:
    session_id: str
    outcome: str
    dtmf_capture: str
    replay_count: int
    spoken_transcript: str


class PreDisbursalOrchestrator:
    """Runs the Pre-Disbursal Calling state machine with guaranteed fallback callback."""

    def __init__(
        self,
        gateway: PreDisbursalGateway,
        dlq_fn: Callable[[dict[str, Any]], None] | None = None,
        max_callback_retries: int = 3,
    ) -> None:
        self._gateway = gateway
        self._dlq_fn = dlq_fn
        self._max_callback_retries = max_callback_retries

    def _dispatch_callback_with_retry(
        self, payload: dict[str, Any], idempotency_key: str, correlation_id: str
    ) -> bool:
        total_attempts = self._max_callback_retries + 1
        for attempt in range(1, total_attempts + 1):
            try:
                self._gateway.submit_ivr_callback(
                    payload=payload,
                    idempotency_key=idempotency_key,
                    correlation_id=correlation_id,
                )
                return True
            except Exception:
                if attempt == total_attempts:
                    if self._dlq_fn is not None:
                        self._dlq_fn(
                            {
                                "sessionId": correlation_id,
                                "idempotencyKey": idempotency_key,
                                "attempts": attempt,
                                "payload": payload,
                            }
                        )
                    return False
        return False

    def run_call(
        self,
        session_id: str,
        application_ref: str,
        order_id: str,
        utterances: list[str],
        language: str = "en-IN",
    ) -> PreDisbursalResult:
        spoken: list[str] = []
        outcome = "FALLBACK"
        dtmf_capture = "0"
        caller_status = "ANSWERED"
        replay_count = 0

        try:
            loan = self._gateway.get_loan_details(application_ref, correlation_id=session_id)
            if not loan.get("found") or float(loan.get("sanctionedAmount", 0)) <= 0:
                spoken.append(
                    f"We could not verify your loan details at this moment. For assistance, call {CARE_CONTACTS}."
                )
                return PreDisbursalResult(
                    session_id=session_id,
                    outcome="FALLBACK",
                    dtmf_capture="0",
                    replay_count=0,
                    spoken_transcript=" ".join(spoken),
                )

            amount = loan["sanctionedAmount"]
            spoken.append(
                f"This call is recorded for quality and verification. "
                f"Hello, this is a call from Airtel Money Limited regarding your personal loan application for ₹{amount}."
            )
            prompt = (
                "Did you apply for this personal loan? Please let us know — "
                "the bot understands your spoken answer (yes / no) and proceeds accordingly."
            )
            spoken.append(prompt)

            idx = 0
            while idx < len(utterances):
                text = (utterances[idx] or "").strip().lower()
                idx += 1

                if not text:
                    if replay_count == 0:
                        replay_count = 1
                        spoken.append(prompt)
                        continue
                    outcome = "NO_INPUT"
                    dtmf_capture = "9"
                    caller_status = "NO_INPUT"
                    break

                if any(tok in text for tok in DOUBT_TOKENS):
                    spoken.append(
                        f"Your sanctioned amount is ₹{loan['sanctionedAmount']}, "
                        f"interest rate {loan['interestRatePctPerAnnum']}% per annum, "
                        f"tenure {loan['tenureMonths']} months, monthly EMI ₹{loan['emiMonthlyAmount']}, "
                        f"processing fee ₹{loan['processingFee']}, offer valid till {loan['offerValidTill']}."
                    )
                    spoken.append(prompt)
                    continue

                if any(tok in text for tok in DECLINE_TOKENS):
                    outcome = "DECLINE"
                    dtmf_capture = "2"
                    spoken.append(
                        f"Thank you. This loan will not be disbursed. For any assistance, call {CARE_CONTACTS}."
                    )
                    break

                if any(tok in text for tok in ACCEPT_TOKENS):
                    outcome = "ACCEPT"
                    dtmf_capture = "1"
                    spoken.append(
                        f"Thank you for confirming. Your loan will be disbursed shortly. "
                        f"For any clarification, call {CARE_CONTACTS}. Thank you for choosing Airtel Money Limited. Have a good day."
                    )
                    break

                # Ambiguous or unconfirmable speech routes strictly to fallback verification
                outcome = "FALLBACK"
                dtmf_capture = "0"
                spoken.append(f"Thank you. For any assistance, call {CARE_CONTACTS}.")
                break

            else:
                if outcome == "FALLBACK" and replay_count == 0 and not utterances:
                    outcome = "NO_INPUT"
                    dtmf_capture = "9"
                    caller_status = "NO_INPUT"

        except Exception:
            outcome = "FALLBACK"
            dtmf_capture = "0"
            caller_status = "SYSTEM_ERROR"
            spoken.append(f"We are unable to complete this call now. For assistance, call {CARE_CONTACTS}.")
        finally:
            callback_payload = {
                "metaData": {"orderId": order_id},
                "DTMF_Capture": dtmf_capture,
                "Caller_Status": caller_status,
                "Session_ID": session_id,
                "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            self._dispatch_callback_with_retry(
                payload=callback_payload,
                idempotency_key=f"{session_id}:ivr-callback",
                correlation_id=session_id,
            )

        return PreDisbursalResult(
            session_id=session_id,
            outcome=outcome,
            dtmf_capture=dtmf_capture,
            replay_count=replay_count,
            spoken_transcript=" ".join(spoken),
        )
