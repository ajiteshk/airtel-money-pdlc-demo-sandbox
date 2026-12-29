"""FastAPI HTTP runtime for voice-bot-orchestrator (KAN-36)."""
from __future__ import annotations

from datetime import datetime
import logging
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from app.compliance import (
    PUBLIC_CARE_EMAIL,
    PUBLIC_CARE_PHONE,
    build_consent_greeting,
    evaluate_pre_call_gates,
)
from app.config import Settings, load_settings
from app.events import TOPIC_CALL_LIFECYCLE, InMemoryAuditEventPublisher
from app.gateway_client import verify_signature
from app.pii import PIIRedactionFilter, contains_pii, redact_pii
from app.storage import CallRepository, InMemorySessionCache


logger = logging.getLogger("voice_bot_orchestrator")
logger.addFilter(PIIRedactionFilter())


class StartCallRequest(BaseModel):
    sessionId: str = Field(..., min_length=1)
    flowType: Literal["PRE_DISBURSAL", "COLLECTION"]
    externalRef: str = Field(..., min_length=1)
    orderId: str | None = None
    languageCode: str = "en-IN"
    dndOptOut: bool = False
    evaluatedAt: str | None = None


class CallTurnRequest(BaseModel):
    utterance: str = ""
    optOut: bool = False


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the voice-bot-orchestrator FastAPI application."""
    cfg = settings if settings is not None else load_settings()
    repo = CallRepository(cfg.database_url)
    cache = InMemorySessionCache()
    events = InMemoryAuditEventPublisher()

    application = FastAPI(title="voice-bot-orchestrator", version="0.1.0")
    application.state.settings = cfg
    application.state.repo = repo
    application.state.cache = cache
    application.state.events = events

    @application.get("/health")
    def health() -> dict[str, str]:
        if not (repo.ping() and cache.ping()):
            raise HTTPException(
                status_code=503,
                detail={"status": "unhealthy", "service": "voice-bot-orchestrator"},
            )
        return {"status": "ok", "service": "voice-bot-orchestrator"}

    @application.post("/api/v1/calls/start")
    def start_call(req: StartCallRequest) -> dict[str, object]:
        eval_dt = datetime.fromisoformat(req.evaluatedAt) if req.evaluatedAt else None
        gate = evaluate_pre_call_gates(
            dnd_opt_out=req.dndOptOut,
            evaluated_at=eval_dt,
        )
        if not gate.allowed:
            logger.info(
                "Call blocked sessionId=%s flowType=%s code=%s",
                req.sessionId,
                req.flowType,
                gate.code,
            )
            raise HTTPException(
                status_code=403,
                detail={"code": gate.code, "reason": gate.reason},
            )

        greeting = build_consent_greeting(req.flowType)
        session = repo.create_session(
            session_id=req.sessionId,
            flow_type=req.flowType,
            external_ref=req.externalRef,
            order_id=req.orderId,
            language_code=req.languageCode,
            consent_announced=True,
        )
        cache.set_session(req.sessionId, session)
        events.publish(
            TOPIC_CALL_LIFECYCLE,
            {
                "eventType": "CALL_STARTED",
                "sessionId": req.sessionId,
                "flowType": req.flowType,
                "externalRef": req.externalRef,
                "languageCode": req.languageCode,
                "consentAnnounced": True,
            },
        )
        return {
            "sessionId": req.sessionId,
            "flowType": req.flowType,
            "greeting": greeting,
            "consentAnnounced": True,
            "consentTimestamp": session["consent_timestamp"],
        }

    @application.post("/api/v1/calls/{session_id}/turn")
    def call_turn(session_id: str, req: CallTurnRequest) -> dict[str, object]:
        session = repo.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail={"code": "SESSION_NOT_FOUND"})

        if req.optOut:
            repo.update_session_status(
                session_id, terminal_outcome="OPT_OUT", ended=True
            )
            events.publish(
                TOPIC_CALL_LIFECYCLE,
                {
                    "eventType": "CALL_ENDED",
                    "sessionId": session_id,
                    "flowType": session["flow_type"],
                    "externalRef": session["external_ref"],
                    "terminalOutcome": "OPT_OUT",
                },
            )
            return {
                "sessionId": session_id,
                "piiDetected": False,
                "redactedTranscript": "[OPT_OUT_REQUESTED]",
                "botReply": (
                    f"We have recorded your opt-out preference and will end this call now. "
                    f"For assistance, call {PUBLIC_CARE_PHONE} or email {PUBLIC_CARE_EMAIL}."
                ),
                "callEnded": True,
            }

        pii_found = contains_pii(req.utterance)
        redacted = redact_pii(req.utterance)
        logger.info("Turn processed sessionId=%s transcript=%s", session_id, redacted)

        if pii_found:
            reply = (
                "For your security, please do not share PAN, bank account, card, UPI, "
                "or OTP details on this call. Airtel Money Limited never asks for sensitive "
                "payment credentials over voice."
            )
        else:
            reply = "Thank you for your response. Let us continue with your Airtel Money Limited request."

        return {
            "sessionId": session_id,
            "piiDetected": pii_found,
            "redactedTranscript": redacted,
            "botReply": reply,
            "callEnded": False,
        }

    @application.post("/api/v1/gateway/verify-signature")
    async def verify_gateway_signature(request: Request) -> dict[str, object]:
        client_id = request.headers.get("X-Client-Id", "")
        timestamp = request.headers.get("X-Timestamp", "")
        signature = request.headers.get("X-Signature", "")
        raw_body = await request.body()

        if client_id != cfg.aml_client_id or not verify_signature(
            method=request.method,
            path=request.url.path,
            body=raw_body,
            signature=signature,
            timestamp=timestamp,
            primary_secret=cfg.aml_hmac_secret,
            secondary_secret=cfg.aml_hmac_secret_secondary,
        ):
            raise HTTPException(
                status_code=401,
                detail={"code": "INVALID_HMAC_SIGNATURE"},
            )
        return {"verified": True, "clientId": client_id}

    return application


def __getattr__(name: str) -> FastAPI:
    if name == "app":
        return create_app()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
