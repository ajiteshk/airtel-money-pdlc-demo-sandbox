"""TDD tests for KAN-31: Pre-Disbursal Calling voice flow orchestrator & IVR callback integration."""

from __future__ import annotations

from typing import Any

import pytest


class FakePreDisbursalGateway:
    def __init__(
        self,
        loan_response: dict[str, Any] | Exception,
        callback_responses: list[dict[str, Any] | Exception] | None = None,
    ) -> None:
        self.loan_response = loan_response
        self.callback_responses = list(callback_responses or [{"acknowledged": True}])
        self.callbacks: list[dict[str, Any]] = []

    def get_loan_details(self, application_ref: str, correlation_id: str) -> dict[str, Any]:
        if isinstance(self.loan_response, Exception):
            raise self.loan_response
        return dict(self.loan_response)

    def submit_ivr_callback(
        self, payload: dict[str, Any], idempotency_key: str, correlation_id: str
    ) -> dict[str, Any]:
        self.callbacks.append(
            {
                "payload": dict(payload),
                "idempotency_key": idempotency_key,
                "correlation_id": correlation_id,
            }
        )
        resp = self.callback_responses.pop(0) if self.callback_responses else {"acknowledged": True}
        if isinstance(resp, Exception):
            raise resp
        return resp


VALID_LOAN = {
    "found": True,
    "currentStage": "PRE_DISBURSAL",
    "currency": "INR",
    "sanctionedAmount": 150000,
    "interestRatePctPerAnnum": 14.5,
    "tenureMonths": 24,
    "emiMonthlyAmount": 7237,
    "processingFee": 2500,
    "offerValidTill": "2026-12-31",
    "message": "OK",
}


def test_tc_028_01_accept_flow_submits_dtmf_1() -> None:
    from src.voicebot.pre_disbursal_flow import PreDisbursalOrchestrator

    gw = FakePreDisbursalGateway(VALID_LOAN)
    orch = PreDisbursalOrchestrator(gw)
    result = orch.run_call(
        session_id="sess-pd-1",
        application_ref="APP-101",
        order_id="ORD-101",
        utterances=["Yes, I applied for this loan"],
        language="en-IN",
    )
    assert result.outcome == "ACCEPT"
    assert result.dtmf_capture == "1"
    assert "150000" in result.spoken_transcript or "1,50,000" in result.spoken_transcript
    assert "1800 3020" in result.spoken_transcript
    assert "wecare@airtelmoney.in" in result.spoken_transcript
    assert len(gw.callbacks) == 1
    assert gw.callbacks[0]["payload"]["DTMF_Capture"] == "1"
    assert gw.callbacks[0]["payload"]["metaData"]["orderId"] == "ORD-101"


def test_tc_028_02_hindi_doubt_qa_then_accept() -> None:
    from src.voicebot.pre_disbursal_flow import PreDisbursalOrchestrator

    gw = FakePreDisbursalGateway(VALID_LOAN)
    orch = PreDisbursalOrchestrator(gw)
    result = orch.run_call(
        session_id="sess-pd-2",
        application_ref="APP-102",
        order_id="ORD-102",
        utterances=["What is the EMI and interest rate?", "Haan, maine apply kiya hai"],
        language="hi-IN",
    )
    assert result.outcome == "ACCEPT"
    assert result.dtmf_capture == "1"
    assert "7237" in result.spoken_transcript
    assert "14.5" in result.spoken_transcript


def test_tc_028_03_explicit_decline_routes_to_fallback() -> None:
    from src.voicebot.pre_disbursal_flow import PreDisbursalOrchestrator

    gw = FakePreDisbursalGateway(VALID_LOAN)
    orch = PreDisbursalOrchestrator(gw)
    result = orch.run_call(
        session_id="sess-pd-3",
        application_ref="APP-103",
        order_id="ORD-103",
        utterances=["No, I did not apply for this loan"],
        language="en-IN",
    )
    assert result.outcome == "DECLINE"
    assert result.dtmf_capture != "1"
    assert "will not be disbursed" in result.spoken_transcript
    assert len(gw.callbacks) == 1
    assert gw.callbacks[0]["payload"]["DTMF_Capture"] != "1"


def test_tc_028_04_no_input_replays_once_then_fallback() -> None:
    from src.voicebot.pre_disbursal_flow import PreDisbursalOrchestrator

    gw = FakePreDisbursalGateway(VALID_LOAN)
    orch = PreDisbursalOrchestrator(gw)
    result = orch.run_call(
        session_id="sess-pd-4",
        application_ref="APP-104",
        order_id="ORD-104",
        utterances=["", ""],
        language="en-IN",
    )
    assert result.outcome == "NO_INPUT"
    assert result.replay_count == 1
    assert result.dtmf_capture != "1"
    assert len(gw.callbacks) == 1


def test_tc_028_05_ambiguous_or_disconnect_never_maps_to_accept() -> None:
    from src.voicebot.pre_disbursal_flow import PreDisbursalOrchestrator

    gw = FakePreDisbursalGateway(VALID_LOAN)
    orch = PreDisbursalOrchestrator(gw)
    result = orch.run_call(
        session_id="sess-pd-5",
        application_ref="APP-105",
        order_id="ORD-105",
        utterances=["maybe later I am driving"],
        language="en-IN",
    )
    assert result.outcome == "FALLBACK"
    assert result.dtmf_capture != "1"
    assert len(gw.callbacks) == 1


def test_tc_028_06_loan_not_found_or_api_error_graceful_fallback() -> None:
    from src.voicebot.pre_disbursal_flow import PreDisbursalOrchestrator

    gw_not_found = FakePreDisbursalGateway({"found": False, "sanctionedAmount": 0})
    res1 = PreDisbursalOrchestrator(gw_not_found).run_call(
        session_id="sess-pd-6a",
        application_ref="APP-404",
        order_id="ORD-404",
        utterances=["yes"],
        language="en-IN",
    )
    assert res1.outcome == "FALLBACK"
    assert res1.dtmf_capture != "1"
    assert len(gw_not_found.callbacks) == 1

    gw_err = FakePreDisbursalGateway(RuntimeError("503 Service Unavailable"))
    res2 = PreDisbursalOrchestrator(gw_err).run_call(
        session_id="sess-pd-6b",
        application_ref="APP-503",
        order_id="ORD-503",
        utterances=["yes"],
        language="en-IN",
    )
    assert res2.outcome == "FALLBACK"
    assert res2.dtmf_capture != "1"
    assert len(gw_err.callbacks) == 1
