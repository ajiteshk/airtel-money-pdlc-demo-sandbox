"""Stage 5 automated API/integration regression suite for KAN-36.

Supports live HTTP execution when PDLC_SERVICE_URL is set, otherwise falls back
to FastAPI TestClient(create_app()) with ephemeral per-session UUID credentials.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from typing import Iterator
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import ConfigError, load_settings
from app.gateway_client import sign_request
from app.main import create_app


def _unique_session_id(prefix: str = "kan36") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _unique_external_ref(prefix: str = "EXT") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


@pytest.fixture(scope="module")
def service_env() -> dict[str, str]:
    """Resolve service credentials from env (live mode) or ephemeral UUIDs (TestClient)."""
    if os.environ.get("PDLC_SERVICE_URL"):
        env = {
            "AML_CLIENT_ID": os.environ["AML_CLIENT_ID"],
            "AML_HMAC_SECRET": os.environ["AML_HMAC_SECRET"],
        }
        secondary = os.environ.get("AML_HMAC_SECRET_SECONDARY")
        if secondary:
            env["AML_HMAC_SECRET_SECONDARY"] = secondary
        return env
    return {
        "AML_CLIENT_ID": f"test-client-{uuid.uuid4().hex[:8]}",
        "AML_HMAC_SECRET": uuid.uuid4().hex,
        "AML_HMAC_SECRET_SECONDARY": uuid.uuid4().hex,
        "AML_GATEWAY_BASE_URL": "https://gateway.example.test",
    }


@pytest.fixture(scope="module")
def api_client(
    service_env: dict[str, str],
) -> Iterator[httpx.Client | TestClient]:
    base_url = os.environ.get("PDLC_SERVICE_URL", "").strip()
    if base_url:
        with httpx.Client(base_url=base_url.rstrip("/"), timeout=10.0) as client:
            yield client
        return

    mp = pytest.MonkeyPatch()
    for key, value in service_env.items():
        mp.setenv(key, value)
    mp.setenv("DATABASE_URL", "sqlite:///:memory:")
    mp.setenv("REDIS_URL", "memory://")
    try:
        app = create_app()
        with TestClient(app) as client:
            yield client
    finally:
        mp.undo()


def _start_valid_call(
    api_client: httpx.Client | TestClient,
    *,
    flow_type: str = "PRE_DISBURSAL",
    evaluated_at: str = "2026-12-29T10:30:00+05:30",
    dnd_opt_out: bool = False,
) -> tuple[str, httpx.Response]:
    session_id = _unique_session_id("sess")
    resp = api_client.post(
        "/api/v1/calls/start",
        json={
            "sessionId": session_id,
            "flowType": flow_type,
            "externalRef": _unique_external_ref("APP"),
            "orderId": f"ORD-{uuid.uuid4().hex[:8]}",
            "languageCode": "en-IN",
            "dndOptOut": dnd_opt_out,
            "evaluatedAt": evaluated_at,
        },
    )
    return session_id, resp


def test_tc_35_01_health_returns_ok(api_client: httpx.Client | TestClient) -> None:
    """TC-35-01: GET /health returns 200 OK with service status payload."""
    resp = api_client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "service": "voice-bot-orchestrator"}


@pytest.mark.parametrize(
    "missing_var",
    ["AML_CLIENT_ID", "AML_HMAC_SECRET", "AML_GATEWAY_BASE_URL"],
)
def test_tc_35_02_missing_required_env_fails_fast(
    monkeypatch: pytest.MonkeyPatch, missing_var: str
) -> None:
    """TC-35-02: Startup fails fast with ConfigError when required env vars are missing."""
    monkeypatch.setenv("AML_CLIENT_ID", f"client-{uuid.uuid4().hex[:8]}")
    monkeypatch.setenv("AML_HMAC_SECRET", uuid.uuid4().hex)
    monkeypatch.setenv("AML_GATEWAY_BASE_URL", "https://gateway.example.test")
    monkeypatch.delenv(missing_var, raising=False)

    with pytest.raises(ConfigError, match=missing_var):
        load_settings()


def test_tc_35_19_hmac_signature_validation_and_rejection(
    api_client: httpx.Client | TestClient,
    service_env: dict[str, str],
) -> None:
    """TC-35-19: Validate HMAC headers (primary, secondary rotation) and reject invalid auth."""
    path = "/api/v1/gateway/verify-signature"
    payload = {"event": "ping", "nonce": uuid.uuid4().hex}
    raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    client_id = service_env["AML_CLIENT_ID"]
    primary_secret = service_env["AML_HMAC_SECRET"]
    secondary_secret = service_env.get("AML_HMAC_SECRET_SECONDARY")

    # 1. Valid primary secret
    headers = sign_request(
        method="POST",
        path=path,
        body=raw_body,
        client_id=client_id,
        secret=primary_secret,
    )
    headers["Content-Type"] = "application/json"
    ok_resp = api_client.post(path, content=raw_body, headers=headers)
    assert ok_resp.status_code == 200
    assert ok_resp.json() == {"verified": True, "clientId": client_id}

    # 2. Valid secondary secret (rotation) when configured
    if secondary_secret:
        sec_headers = sign_request(
            method="POST",
            path=path,
            body=raw_body,
            client_id=client_id,
            secret=secondary_secret,
        )
        sec_headers["Content-Type"] = "application/json"
        sec_resp = api_client.post(path, content=raw_body, headers=sec_headers)
        assert sec_resp.status_code == 200
        assert sec_resp.json() == {"verified": True, "clientId": client_id}

    # 3. Missing headers -> 401
    missing_resp = api_client.post(
        path, content=raw_body, headers={"Content-Type": "application/json"}
    )
    assert missing_resp.status_code == 401
    assert missing_resp.json()["detail"]["code"] == "INVALID_HMAC_SIGNATURE"

    # 4. Wrong client ID -> 401
    wrong_client_headers = sign_request(
        method="POST",
        path=path,
        body=raw_body,
        client_id=f"wrong-{uuid.uuid4().hex[:8]}",
        secret=primary_secret,
    )
    wrong_client_headers["Content-Type"] = "application/json"
    wrong_client_resp = api_client.post(
        path, content=raw_body, headers=wrong_client_headers
    )
    assert wrong_client_resp.status_code == 401
    assert wrong_client_resp.json()["detail"]["code"] == "INVALID_HMAC_SIGNATURE"

    # 5. Tampered body -> 401
    tampered_body = json.dumps(
        {"event": "tampered", "nonce": uuid.uuid4().hex}, separators=(",", ":")
    ).encode("utf-8")
    tampered_resp = api_client.post(path, content=tampered_body, headers=headers)
    assert tampered_resp.status_code == 401
    assert tampered_resp.json()["detail"]["code"] == "INVALID_HMAC_SIGNATURE"

    # 6. Tampered signature -> 401
    bad_sig_headers = dict(headers)
    bad_sig_headers["X-Signature"] = uuid.uuid4().hex
    bad_sig_resp = api_client.post(path, content=raw_body, headers=bad_sig_headers)
    assert bad_sig_resp.status_code == 401
    assert bad_sig_resp.json()["detail"]["code"] == "INVALID_HMAC_SIGNATURE"


@pytest.mark.parametrize(
    "evaluated_at",
    [
        "2026-12-29T07:30:00+05:30",
        "2026-12-29T07:59:59+05:30",
        "2026-12-29T19:00:00+05:30",
        "2026-12-29T21:30:00+05:30",
    ],
)
def test_tc_35_20_rbi_calling_hours_gate_blocks_outside_window(
    api_client: httpx.Client | TestClient, evaluated_at: str
) -> None:
    """TC-35-20: RBI calling-hours gate blocks calls outside 08:00-19:00 IST."""
    _, resp = _start_valid_call(api_client, evaluated_at=evaluated_at)
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "CALLING_HOURS_BLOCKED"


@pytest.mark.parametrize(
    "evaluated_at",
    [
        "2026-12-29T08:00:00+05:30",
        "2026-12-29T10:30:00+05:30",
        "2026-12-29T18:59:59+05:30",
    ],
)
def test_tc_35_20_rbi_calling_hours_gate_allows_inside_window(
    api_client: httpx.Client | TestClient, evaluated_at: str
) -> None:
    """TC-35-20: RBI calling-hours gate allows calls inside 08:00-19:00 IST."""
    session_id, resp = _start_valid_call(api_client, evaluated_at=evaluated_at)
    assert resp.status_code == 200
    assert resp.json()["sessionId"] == session_id


@pytest.mark.parametrize("flow_type", ["PRE_DISBURSAL", "COLLECTION"])
def test_tc_35_21_lender_id_and_recording_consent_disclosure(
    api_client: httpx.Client | TestClient, flow_type: str
) -> None:
    """TC-35-21: Both flows announce Airtel Money Limited + recording consent."""
    session_id, resp = _start_valid_call(api_client, flow_type=flow_type)
    assert resp.status_code == 200
    body = resp.json()
    assert body["sessionId"] == session_id
    assert body["flowType"] == flow_type
    assert "Airtel Money Limited" in body["greeting"]
    assert "recorded with your consent" in body["greeting"].lower()
    assert body["consentAnnounced"] is True
    assert isinstance(body["consentTimestamp"], str)
    assert len(body["consentTimestamp"]) >= 19
    parsed = datetime.fromisoformat(body["consentTimestamp"])
    assert parsed.year >= 2026


def test_tc_35_22_dnd_opt_out_pre_call_and_mid_call(
    api_client: httpx.Client | TestClient,
) -> None:
    """TC-35-22: Pre-call DND blocks with 403; mid-call opt-out ends call with care contacts."""
    _, pre_resp = _start_valid_call(api_client, dnd_opt_out=True)
    assert pre_resp.status_code == 403
    assert pre_resp.json()["detail"]["code"] == "DND_OPT_OUT_BLOCKED"

    session_id, start_resp = _start_valid_call(api_client, dnd_opt_out=False)
    assert start_resp.status_code == 200

    turn_resp = api_client.post(
        f"/api/v1/calls/{session_id}/turn",
        json={"utterance": "Please do not call me again", "optOut": True},
    )
    assert turn_resp.status_code == 200
    body = turn_resp.json()
    assert body["sessionId"] == session_id
    assert body["callEnded"] is True
    assert body["redactedTranscript"] == "[OPT_OUT_REQUESTED]"
    assert "1800 3020" in body["botReply"]
    assert "wecare@airtelmoney.in" in body["botReply"]


def test_tc_35_22_unknown_session_returns_404(
    api_client: httpx.Client | TestClient,
) -> None:
    """TC-35-22: Unknown session ID returns 404 SESSION_NOT_FOUND."""
    unknown_id = _unique_session_id("missing")
    resp = api_client.post(
        f"/api/v1/calls/{unknown_id}/turn",
        json={"utterance": "hello", "optOut": False},
    )
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "SESSION_NOT_FOUND"


@pytest.mark.parametrize(
    "utterance,raw_token,placeholder",
    [
        ("My PAN is ABCDE1234F", "ABCDE1234F", "[REDACTED_PAN]"),
        ("Account number 12345678901234", "12345678901234", "[REDACTED_ACCOUNT]"),
        ("Card 4111-1111-1111-1111", "4111-1111-1111-1111", "[REDACTED_CARD]"),
        ("My UPI is tester.user@okaxis", "tester.user@okaxis", "[REDACTED_UPI]"),
        ("My OTP is 482910", "482910", "[REDACTED_OTP]"),
    ],
)
def test_tc_35_23_zero_pii_in_turn_transcript_and_reply(
    api_client: httpx.Client | TestClient,
    utterance: str,
    raw_token: str,
    placeholder: str,
) -> None:
    """TC-35-23: Synthetic PII is detected, redacted, and never echoed back."""
    session_id, start_resp = _start_valid_call(api_client)
    assert start_resp.status_code == 200

    turn_resp = api_client.post(
        f"/api/v1/calls/{session_id}/turn",
        json={"utterance": utterance, "optOut": False},
    )
    assert turn_resp.status_code == 200
    body = turn_resp.json()
    assert body["piiDetected"] is True
    assert raw_token not in body["redactedTranscript"]
    assert raw_token not in body["botReply"]
    assert placeholder in body["redactedTranscript"]
    assert "do not share" in body["botReply"].lower()


def test_tc_35_23_non_pii_turn_returns_false(
    api_client: httpx.Client | TestClient,
) -> None:
    """TC-35-23: Non-PII utterance returns piiDetected=False."""
    session_id, start_resp = _start_valid_call(api_client)
    assert start_resp.status_code == 200

    turn_resp = api_client.post(
        f"/api/v1/calls/{session_id}/turn",
        json={"utterance": "Yes, I would like to know my EMI due date.", "optOut": False},
    )
    assert turn_resp.status_code == 200
    body = turn_resp.json()
    assert body["piiDetected"] is False
    assert body["callEnded"] is False
