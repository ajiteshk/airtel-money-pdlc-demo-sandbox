from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


def test_load_settings_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import load_settings

    monkeypatch.setenv("HOST", "127.0.0.1")
    monkeypatch.setenv("PORT", "8090")
    monkeypatch.setenv("AML_CLIENT_ID", "aml-client-sit")
    monkeypatch.setenv("AML_HMAC_SECRET", "sit-primary-secret-value")
    monkeypatch.setenv("AML_HMAC_SECRET_SECONDARY", "sit-secondary-secret-value")
    monkeypatch.setenv("AML_GATEWAY_BASE_URL", "https://api-sit.airtelmoney.in")
    monkeypatch.setenv("GCP_REGION", "asia-south1")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setenv("REDIS_URL", "memory://")

    settings = load_settings()
    assert settings.host == "127.0.0.1"
    assert settings.port == 8090
    assert settings.aml_client_id == "aml-client-sit"
    assert settings.aml_hmac_secret == "sit-primary-secret-value"
    assert settings.aml_hmac_secret_secondary == "sit-secondary-secret-value"
    assert settings.gcp_region == "asia-south1"


@pytest.mark.parametrize(
    "missing_key",
    ["AML_CLIENT_ID", "AML_HMAC_SECRET", "AML_GATEWAY_BASE_URL"],
)
def test_load_settings_missing_required_raises(
    monkeypatch: pytest.MonkeyPatch, missing_key: str
) -> None:
    from app.config import ConfigError, load_settings

    monkeypatch.setenv("AML_CLIENT_ID", "aml-client-sit")
    monkeypatch.setenv("AML_HMAC_SECRET", "sit-secret")
    monkeypatch.setenv("AML_GATEWAY_BASE_URL", "https://api-sit.airtelmoney.in")
    monkeypatch.delenv(missing_key, raising=False)

    with pytest.raises(ConfigError, match=missing_key):
        load_settings()


def test_load_settings_rejects_non_india_region(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import ConfigError, load_settings

    monkeypatch.setenv("AML_CLIENT_ID", "aml-client-sit")
    monkeypatch.setenv("AML_HMAC_SECRET", "sit-secret")
    monkeypatch.setenv("AML_GATEWAY_BASE_URL", "https://api-sit.airtelmoney.in")
    monkeypatch.setenv("GCP_REGION", "us-central1")

    with pytest.raises(ConfigError, match="asia-south1|asia-south2"):
        load_settings()


def test_load_settings_rejects_plaintext_http_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import ConfigError, load_settings

    monkeypatch.setenv("AML_CLIENT_ID", "aml-client-sit")
    monkeypatch.setenv("AML_HMAC_SECRET", "sit-secret")
    monkeypatch.setenv("AML_GATEWAY_BASE_URL", "http://api-sit.airtelmoney.in")
    monkeypatch.delenv("ALLOW_LOCAL_HTTP_GATEWAY", raising=False)

    with pytest.raises(ConfigError, match="HTTPS|TLS"):
        load_settings()


def test_load_settings_rejects_production_db_host(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import ConfigError, load_settings

    monkeypatch.setenv("AML_CLIENT_ID", "aml-client-sit")
    monkeypatch.setenv("AML_HMAC_SECRET", "sit-secret")
    monkeypatch.setenv("AML_GATEWAY_BASE_URL", "https://api-sit.airtelmoney.in")
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@prod-db.airtelmoney.internal:5432/aml")

    with pytest.raises(ConfigError, match="production|prod"):
        load_settings()


def test_health_endpoint_returns_exact_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient
    from app.main import create_app

    monkeypatch.setenv("AML_CLIENT_ID", "aml-client-sit")
    monkeypatch.setenv("AML_HMAC_SECRET", "sit-secret")
    monkeypatch.setenv("AML_GATEWAY_BASE_URL", "https://api-sit.airtelmoney.in")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setenv("REDIS_URL", "memory://")

    client = TestClient(create_app())
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "service": "voice-bot-orchestrator"}
