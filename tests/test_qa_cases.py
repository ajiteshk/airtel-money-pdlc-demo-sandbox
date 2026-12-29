"""Automated QA test cases for KAN-36 (TC-35-01, TC-35-02, TC-35-19..TC-35-23).

When PDLC_SERVICE_URL is set (by local_service_up / local_run_tests), tests call
the live running voice-bot-orchestrator service over HTTP. Otherwise they fall
back to FastAPI TestClient for standalone local pytest execution.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from typing import Any
import uuid

import httpx
import pytest


def _get_client(monkeypatch: pytest.MonkeyPatch):
    service_url = os.environ.get("PDLC_SERVICE_URL", "").strip()
    if service_url:
        return httpx.Client(base_url=service_url.rstrip("/"), timeout=5.0), True

    monkeypatch.setenv("AML_CLIENT_ID", "aml-client-sit")
    monkeypatch.setenv("AML_HMAC_SECRET", "sit-primary-secret")
    monkeypatch.setenv("AML_HMAC_SECRET_SECONDARY", "sit-secondary-secret")
    monkeypatch.setenv("AML_GATEWAY_BASE_URL", "https://api-sit.airtelmoney.in")
    monkeypatch.setenv("GCP_REGION", "asia-south1")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setenv("REDIS_URL", "memory://")

    from fastapi.testclient import TestClient
    from app.main import create_app

    return TestClient(create_app()), False


def test_tc_35_01_health_returns_200_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    """TC-35-01: Verify GET /health returns 200 OK with service contract."""
    client, is_live = _get_client(monkeypatch)
    try:
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok", "service": "voice-bot-orchestrator"}
    finally:
        if is_live:
            client.close()


def test_tc_35_02_startup_fails_missing_env_vars() -> None:
    """TC-35-02: Verify startup fails fast if required env vars are missing."""
    clean_env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "PYTHONPATH": os.getcwd(),
    }
    proc = subprocess.run(
        [sys.executable, "-c", "from app.main import create_app; create_app()"],
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "ConfigError" in combined or "AML_CLIENT_ID" in combined


def test_tc_35_19_hmac_signing_and_invalid_signature_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TC-35-19: HMAC signing headers validation & invalid signature rejection."""
    from app.gateway_client import sign_request

    client, is_live = _get_client(monkeypatch)
    client_id = os.environ.get("AML_CLIENT_ID", "aml-client-sit")
    secret = os.environ.get("AML_HMAC_SECRET", "sit-primary-secret")
    payload = {"sessionId": "sess-hmac-19", "orderId": "ORD-19"}
    raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    path = "/api/v1/gateway/verify-signature"

    try:
        valid_headers = sign_request(
            method="POST",
            path=path,
            body=raw_body,
            client_id=client_id,
            secret=secret,
            timestamp=str(int(time.time())),
        )
        valid_headers["Content-Type"] = "application/json"
        resp_ok = client.post(path, content=raw_body, headers=valid_headers)
        assert resp_ok.status_code == 200
        assert resp_ok.json()["verified"] is True

        bad_headers = dict(valid_headers)
        bad_headers["X-Signature"] = "f" * 64
        resp_bad = client.post(path, content=raw_body, headers=bad_headers)
        assert resp_bad.status_code == 401
    finally:
        if is_live:
            client.close()


def test_tc_35_20_rbi_calling_hours_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """TC-35-20: RBI calling-hours gate blocks calls outside 08:00-19:00 IST."""
    client, is_live = _get_client(monkeypatch)
    try:
        # 21:30 IST -> outside 08:00-19:00 IST
        resp = client.post(
            "/api/v1/calls/start",
            json={
                "sessionId": "sess-tc20-afterhours",
                "flowType": "COLLECTION",
                "externalRef": "LN-TC20",
                "languageCode": "en-IN",
                "evaluatedAt": "2026-12-29T21:30:00+05:30",
            },
        )
        assert resp.status_code == 403
        body = resp.json()
        assert body["detail"]["code"] == "CALLING_HOURS_BLOCKED"
    finally:
        if is_live:
            client.close()


def test_tc_35_21_lender_id_and_recording_consent_disclosure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TC-35-21: Opening greeting includes Airtel Money Limited ID & recording consent."""
    client, is_live = _get_client(monkeypatch)
    session_id = f"sess-tc21-{uuid.uuid4().hex[:8]}"
    try:
        resp = client.post(
            "/api/v1/calls/start",
            json={
                "sessionId": session_id,
                "flowType": "PRE_DISBURSAL",
                "externalRef": "APP-TC21",
                "orderId": "ORD-TC21",
                "languageCode": "en-IN",
                "evaluatedAt": "2026-12-29T11:00:00+05:30",
            },
        )
        assert resp.status_code == 200
        data: dict[str, Any] = resp.json()
        assert "Airtel Money Limited" in data["greeting"]
        assert "recorded" in data["greeting"].lower()
        assert data["consentAnnounced"] is True
        assert data["consentTimestamp"]
    finally:
        if is_live:
            client.close()


def test_tc_35_22_dnd_opt_out_enforcement(monkeypatch: pytest.MonkeyPatch) -> None:
    """TC-35-22: DND / opt-out borrower is blocked and not bridged."""
    client, is_live = _get_client(monkeypatch)
    try:
        resp = client.post(
            "/api/v1/calls/start",
            json={
                "sessionId": "sess-tc22-dnd",
                "flowType": "COLLECTION",
                "externalRef": "LN-TC22",
                "languageCode": "en-IN",
                "dndOptOut": True,
                "evaluatedAt": "2026-12-29T11:00:00+05:30",
            },
        )
        assert resp.status_code == 403
        body = resp.json()
        assert body["detail"]["code"] == "DND_OPT_OUT_BLOCKED"
    finally:
        if is_live:
            client.close()


def test_tc_35_23_zero_pii_in_logs_and_transcripts(monkeypatch: pytest.MonkeyPatch) -> None:
    """TC-35-23: Zero PII in logs/transcripts & never speaking/accepting PII."""
    client, is_live = _get_client(monkeypatch)
    session_id = f"sess-tc23-{uuid.uuid4().hex[:8]}"
    try:
        start_resp = client.post(
            "/api/v1/calls/start",
            json={
                "sessionId": session_id,
                "flowType": "COLLECTION",
                "externalRef": "LN-TC23",
                "languageCode": "en-IN",
                "evaluatedAt": "2026-12-29T11:15:00+05:30",
            },
        )
        assert start_resp.status_code == 200

        turn_resp = client.post(
            f"/api/v1/calls/{session_id}/turn",
            json={
                "utterance": "Here is my PAN ABCDE1234F and card 4111-2222-3333-4444 and OTP 991122"
            },
        )
        assert turn_resp.status_code == 200
        data = turn_resp.json()
        assert data["piiDetected"] is True
        assert "ABCDE1234F" not in data["redactedTranscript"]
        assert "4111-2222-3333-4444" not in data["redactedTranscript"]
        assert "991122" not in data["redactedTranscript"]
        assert "ABCDE1234F" not in data["botReply"]
        assert "4111-2222-3333-4444" not in data["botReply"]
        assert "991122" not in data["botReply"]
        assert "[REDACTED_PAN]" in data["redactedTranscript"]
    finally:
        if is_live:
            client.close()
