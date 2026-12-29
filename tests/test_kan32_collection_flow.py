"""TDD tests for KAN-32: Collection Tele-calling Reminder flow, payment link minting & disposition recording."""

from __future__ import annotations

from typing import Any

import pytest


class FakeCollectionGateway:
    def __init__(
        self,
        dues: dict[str, Any],
        payment_link_response: dict[str, Any] | Exception | None = None,
    ) -> None:
        self.dues = dict(dues)
        self.payment_link_response = payment_link_response or {
            "link": "https://pay.airtelmoney.in/pl/abc123",
            "referenceId": "PAYREF-7890",
            "amount": 7237,
            "currency": "INR",
            "expiresAt": "2026-12-30T17:55:00Z",
        }
        self.payment_link_calls: list[dict[str, Any]] = []
        self.disposition_calls: list[dict[str, Any]] = []

    def get_emi_dues(self, loan_account_ref: str, correlation_id: str) -> dict[str, Any]:
        return dict(self.dues)

    def generate_payment_link(
        self, payload: dict[str, Any], idempotency_key: str, correlation_id: str
    ) -> dict[str, Any]:
        self.payment_link_calls.append({"payload": dict(payload), "idempotency_key": idempotency_key})
        if isinstance(self.payment_link_response, Exception):
            raise self.payment_link_response
        return dict(self.payment_link_response)

    def record_disposition(
        self, payload: dict[str, Any], idempotency_key: str, correlation_id: str
    ) -> dict[str, Any]:
        self.disposition_calls.append({"payload": dict(payload), "idempotency_key": idempotency_key})
        escalate = payload.get("disposition") == "REFUSED"
        return {
            "recorded": True,
            "escalateToAgent": escalate,
            "message": "Disposition recorded",
        }


SAMPLE_DUES = {
    "currency": "INR",
    "totalOutstanding": 45000,
    "totalOverdue": 7237,
    "overdueInstallments": 1,
    "nextDueDate": "2026-12-25",
    "nextEmiAmount": 7237,
    "lastBounceDate": "2026-12-25",
    "bounceCharges": 500,
    "accountStatus": "OVERDUE",
}


def test_tc_028_08_will_pay_now_mints_single_capped_payment_link() -> None:
    from src.voicebot.collection_flow import CollectionOrchestrator

    gw = FakeCollectionGateway(SAMPLE_DUES)
    orch = CollectionOrchestrator(gw)
    res = orch.run_call(
        session_id="sess-col-08",
        loan_account_ref="LN-987654",
        utterances=["I will pay now"],
    )
    assert res.disposition == "FOLLOW_UP"
    assert res.payment_link_ref == "PAYREF-7890"
    assert len(gw.payment_link_calls) == 1
    assert gw.payment_link_calls[0]["payload"]["amount"] == 7237
    assert gw.payment_link_calls[0]["idempotency_key"] == "sess-col-08:paylink"
    assert len(gw.disposition_calls) == 1


def test_tc_028_09_and_10_promise_to_pay_and_callback_require_followup_at() -> None:
    from src.voicebot.collection_flow import CollectionOrchestrator

    gw1 = FakeCollectionGateway(SAMPLE_DUES)
    res1 = CollectionOrchestrator(gw1).run_call(
        session_id="sess-col-09",
        loan_account_ref="LN-987654",
        utterances=["I promise to pay on 2026-12-31T17:00:00+05:30"],
    )
    assert res1.disposition == "PROMISE_TO_PAY"
    assert gw1.disposition_calls[0]["payload"]["followUpAt"] == "2026-12-31T17:00:00+05:30"

    gw2 = FakeCollectionGateway(SAMPLE_DUES)
    res2 = CollectionOrchestrator(gw2).run_call(
        session_id="sess-col-10",
        loan_account_ref="LN-987654",
        utterances=["Please call back at 2026-12-30T10:00:00+05:30"],
    )
    assert res2.disposition == "CALL_BACK"
    assert gw2.disposition_calls[0]["payload"]["followUpAt"] == "2026-12-30T10:00:00+05:30"


def test_tc_028_11_refused_escalates_to_human_agent() -> None:
    from src.voicebot.collection_flow import CollectionOrchestrator

    gw = FakeCollectionGateway(SAMPLE_DUES)
    escalations: list[str] = []
    orch = CollectionOrchestrator(gw, transfer_fn=escalations.append)
    res = orch.run_call(
        session_id="sess-col-11",
        loan_account_ref="LN-987654",
        utterances=["I refuse to pay, this charge is disputed"],
    )
    assert res.disposition == "REFUSED"
    assert res.escalated_to_agent is True
    assert escalations == ["sess-col-11"]
    assert "connect you to our agent" in res.spoken_transcript


def test_tc_028_12_and_13_already_paid_and_no_input_replay_once() -> None:
    from src.voicebot.collection_flow import CollectionOrchestrator

    gw_paid = FakeCollectionGateway(SAMPLE_DUES)
    res_paid = CollectionOrchestrator(gw_paid).run_call(
        session_id="sess-col-12",
        loan_account_ref="LN-987654",
        utterances=["I have already paid yesterday"],
    )
    assert res_paid.disposition == "ALREADY_PAID"
    assert len(gw_paid.payment_link_calls) == 0

    gw_silent = FakeCollectionGateway(SAMPLE_DUES)
    res_silent = CollectionOrchestrator(gw_silent).run_call(
        session_id="sess-col-13",
        loan_account_ref="LN-987654",
        utterances=["", ""],
    )
    assert res_silent.disposition == "NOT_REACHABLE"
    assert res_silent.replay_count == 1
    assert gw_silent.disposition_calls[0]["payload"]["disposition"] == "NOT_REACHABLE"


def test_tc_028_14_and_15_amount_cap_single_mint_and_payment_link_5xx() -> None:
    from src.voicebot.collection_flow import CollectionOrchestrator, InMemoryRedisLock

    shared_redis = InMemoryRedisLock()
    gw_cap = FakeCollectionGateway(SAMPLE_DUES)
    orch1 = CollectionOrchestrator(gw_cap, redis_lock=shared_redis)
    orch2 = CollectionOrchestrator(gw_cap, redis_lock=shared_redis)
    # Requesting amount > totalOutstanding caps at totalOutstanding (45000)
    capped = orch1.mint_payment_link_once(
        session_id="sess-col-14",
        loan_account_ref="LN-987654",
        requested_amount=50000,
        total_outstanding=45000,
        currency="INR",
    )
    assert gw_cap.payment_link_calls[0]["payload"]["amount"] == 45000
    # Second call from a separate orchestrator sharing Redis lock returns cached result without re-minting
    second = orch2.mint_payment_link_once(
        session_id="sess-col-14",
        loan_account_ref="LN-987654",
        requested_amount=7237,
        total_outstanding=45000,
        currency="INR",
    )
    assert second["referenceId"] == capped["referenceId"]
    assert len(gw_cap.payment_link_calls) == 1

    # Payment link 5xx never fabricates a URL and records FOLLOW_UP
    gw_err = FakeCollectionGateway(SAMPLE_DUES, payment_link_response=RuntimeError("503"))
    res_err = CollectionOrchestrator(gw_err).run_call(
        session_id="sess-col-15",
        loan_account_ref="LN-987654",
        utterances=["I will pay now"],
    )
    assert res_err.payment_link_ref is None
    assert res_err.disposition == "FOLLOW_UP"
    assert "1800 3020" in res_err.spoken_transcript
