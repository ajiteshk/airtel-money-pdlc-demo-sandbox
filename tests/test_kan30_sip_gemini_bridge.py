"""TDD tests for KAN-30: SIP/SRTP media bridge and Gemini Live multi-lingual session foundation."""

from __future__ import annotations

import pytest


def test_parse_sip_invite_correlation_headers_and_enforce_india_region() -> None:
    from src.voicebot.sip_gemini_bridge import (
        BridgeConfig,
        SipMediaBridge,
    )

    bridge = SipMediaBridge(
        BridgeConfig(
            gcp_region="asia-south1",
            require_mtls=True,
            require_srtp=True,
            allowed_languages=("en-IN", "hi-IN", "ta-IN", "te-IN"),
        )
    )
    session = bridge.accept_invite(
        headers={
            "X-AML-Flow-Type": "PRE_DISBURSAL",
            "X-AML-Application-Ref": "APP-1001",
            "X-AML-Order-Id": "ORD-9001",
            "X-AML-Session-Id": "sess-sip-1",
            "X-AML-Language": "hi-IN",
        },
        mtls_verified=True,
        srtp_cipher="AES_256_CM_HMAC_SHA1_80",
    )
    assert session.flow_type == "PRE_DISBURSAL"
    assert session.application_ref == "APP-1001"
    assert session.order_id == "ORD-9001"
    assert session.session_id == "sess-sip-1"
    assert session.language_code == "hi-IN"
    assert session.consent_announced is True


def test_rejects_non_india_region_or_unencrypted_sip_media() -> None:
    from src.voicebot.sip_gemini_bridge import BridgeConfig, SipMediaBridge

    with pytest.raises(ValueError, match="India"):
        BridgeConfig(gcp_region="us-central1")

    bridge = SipMediaBridge(BridgeConfig(gcp_region="asia-south1"))
    with pytest.raises(PermissionError, match="mTLS"):
        bridge.accept_invite(
            headers={"X-AML-Flow-Type": "COLLECTION", "X-AML-Session-Id": "s1"},
            mtls_verified=False,
            srtp_cipher="AES_256_CM_HMAC_SHA1_80",
        )
    with pytest.raises(PermissionError, match="SRTP"):
        bridge.accept_invite(
            headers={"X-AML-Flow-Type": "COLLECTION", "X-AML-Session-Id": "s1"},
            mtls_verified=True,
            srtp_cipher="",
        )


def test_gemini_live_turn_gating_and_deterministic_phase_update() -> None:
    from src.voicebot.sip_gemini_bridge import GeminiLiveSessionManager

    mgr = GeminiLiveSessionManager(session_id="sess-live-1", language_code="en-IN")
    mgr.stage_phase("PROMPT")
    # While audio is actively streaming, context update must NOT fire mid-turn
    mgr.on_audio_chunk_started()
    assert mgr.should_forward_turn_complete(has_pending_tools=True, turn_audio_bytes=0, turn_text="") is False
    assert mgr.commit_staged_phase_if_idle() is False

    # Interruption latch discards abort turn_complete
    mgr.on_barge_in()
    assert mgr.should_forward_turn_complete(has_pending_tools=False, turn_audio_bytes=120, turn_text="hi") is False

    # Once idle at turn boundary, staged phase commits cleanly once (diff-gated)
    mgr.on_turn_idle()
    assert mgr.commit_staged_phase_if_idle() is True
    assert mgr.active_phase == "PROMPT"
    assert mgr.commit_staged_phase_if_idle() is False


def test_sip_refer_human_agent_transfer() -> None:
    from src.voicebot.sip_gemini_bridge import BridgeConfig, SipMediaBridge

    bridge = SipMediaBridge(BridgeConfig(gcp_region="asia-south2"))
    session = bridge.accept_invite(
        headers={
            "X-AML-Flow-Type": "COLLECTION",
            "X-AML-Loan-Account-Ref": "LN-555",
            "X-AML-Session-Id": "sess-col-1",
            "X-AML-Language": "en-IN",
        },
        mtls_verified=True,
        srtp_cipher="AEAD_AES_256_GCM",
    )
    transfer = bridge.initiate_sip_refer(
        session_id=session.session_id,
        target_queue_uri="sips:collections-agent@airtelmoney.in",
    )
    assert transfer["method"] == "REFER"
    assert transfer["refer_to"] == "sips:collections-agent@airtelmoney.in"
    assert transfer["session_id"] == "sess-col-1"
