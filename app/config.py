"""Fail-fast runtime configuration for voice-bot-orchestrator."""
from __future__ import annotations

from dataclasses import dataclass
import os
import re
from urllib.parse import urlparse


ALLOWED_GCP_REGIONS = frozenset({"asia-south1", "asia-south2"})
_PROD_HOST_RE = re.compile(r"(^|[.-])(prod|production)([.-]|$)", re.IGNORECASE)


class ConfigError(ValueError):
    """Raised when required startup configuration is missing or invalid."""


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    aml_client_id: str
    aml_hmac_secret: str
    aml_hmac_secret_secondary: str | None
    aml_gateway_base_url: str
    gcp_region: str
    database_url: str
    redis_url: str
    allow_local_http_gateway: bool = False


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"Missing required environment variable: {name}")
    return value


def _validate_non_prod_host(url: str, env_name: str) -> None:
    if url.startswith("sqlite:") or url.startswith("memory:"):
        return
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip()
    if host and _PROD_HOST_RE.search(host):
        raise ConfigError(
            f"{env_name} must not point to a production host in lower/local environments"
        )


def load_settings() -> Settings:
    """Load and validate startup configuration, failing fast on any violation."""
    host = os.environ.get("HOST", "0.0.0.0").strip()
    if not host:
        raise ConfigError("HOST must not be empty")

    raw_port = os.environ.get("PORT", "8080").strip()
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ConfigError(f"Invalid PORT value: {raw_port}") from exc
    if not (1 <= port <= 65535):
        raise ConfigError(f"PORT out of valid range (1-65535): {port}")

    aml_client_id = _require_env("AML_CLIENT_ID")
    aml_hmac_secret = _require_env("AML_HMAC_SECRET")
    aml_hmac_secret_secondary = (
        os.environ.get("AML_HMAC_SECRET_SECONDARY", "").strip() or None
    )
    aml_gateway_base_url = _require_env("AML_GATEWAY_BASE_URL")

    allow_local_http = (
        os.environ.get("ALLOW_LOCAL_HTTP_GATEWAY", "false").strip().lower() == "true"
    )
    parsed_gw = urlparse(aml_gateway_base_url)
    if parsed_gw.scheme == "https":
        if not parsed_gw.hostname:
            raise ConfigError("AML_GATEWAY_BASE_URL must include a valid hostname")
    elif (
        allow_local_http
        and parsed_gw.scheme == "http"
        and parsed_gw.hostname in {"127.0.0.1", "localhost"}
    ):
        pass
    else:
        raise ConfigError(
            "AML_GATEWAY_BASE_URL must use HTTPS (TLS 1.2+); plaintext HTTP is forbidden"
        )

    gcp_region = os.environ.get("GCP_REGION", "asia-south1").strip()
    if gcp_region not in ALLOWED_GCP_REGIONS:
        raise ConfigError(
            f"GCP_REGION must be an India region ({', '.join(sorted(ALLOWED_GCP_REGIONS))}); got {gcp_region}"
        )

    database_url = os.environ.get(
        "DATABASE_URL", "sqlite:///./voice_bot_orchestrator_local.db"
    ).strip()
    redis_url = os.environ.get("REDIS_URL", "memory://").strip()

    _validate_non_prod_host(database_url, "DATABASE_URL")
    _validate_non_prod_host(redis_url, "REDIS_URL")

    return Settings(
        host=host,
        port=port,
        aml_client_id=aml_client_id,
        aml_hmac_secret=aml_hmac_secret,
        aml_hmac_secret_secondary=aml_hmac_secret_secondary,
        aml_gateway_base_url=aml_gateway_base_url.rstrip("/"),
        gcp_region=gcp_region,
        database_url=database_url,
        redis_url=redis_url,
        allow_local_http_gateway=allow_local_http,
    )
