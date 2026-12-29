"""SIP/SRTP Media Bridge and Gemini Live multi-lingual session foundation (India region)."""

from __future__ import annotations

from dataclasses import dataclass, field


ALLOWED_INDIA_REGIONS = frozenset({"asia-south1", "asia-south2"})
ALLOWED_FLOW_TYPES = frozenset({"PRE_DISBURSAL", "COLLECTION"})
ALLOWED_SRTP_CIPHERS = frozenset({"AES_256_CM_HMAC_SHA1_80", "AEAD_AES_256_GCM"})


@dataclass(frozen=True)
class BridgeConfig:
    gcp_region: str = "asia-south1"
    require_mtls: bool = True
    require_srtp: bool = True
    allowed_languages: tuple[str, ...] = ("en-IN", "hi-IN", "ta-IN", "te-IN", "kn-IN", "mr-IN")

    def __post_init__(self) -> None:
        if self.gcp_region not in ALLOWED_INDIA_REGIONS:
            raise ValueError(
                f"Region {self.gcp_region!r} violates India data residency (allowed: {sorted(ALLOWED_INDIA_REGIONS)})"
            )


@dataclass
class SipCallSession:
    session_id: str
    flow_type: str
    language_code: str
    application_ref: str | None = None
    order_id: str | None = None
    loan_account_ref: str | None = None
    consent_announced: bool = False
    transferred_to: str | None = None


class SipMediaBridge:
    """Terminates mTLS SIP signaling + SRTP media and tracks active India-region sessions."""

    def __init__(self, config: BridgeConfig) -> None:
        self._config = config
        self._sessions: dict[str, SipCallSession] = {}

    def accept_invite(
        self,
        headers: dict[str, str],
        mtls_verified: bool,
        srtp_cipher: str,
    ) -> SipCallSession:
        if self._config.require_mtls and not mtls_verified:
            raise PermissionError("SIP INVITE rejected: mTLS client certificate not verified")
        if self._config.require_srtp and srtp_cipher not in ALLOWED_SRTP_CIPHERS:
            raise PermissionError("SIP INVITE rejected: unsupported or missing SRTP cipher")

        flow_type = headers.get("X-AML-Flow-Type", "").strip().upper()
        if flow_type not in ALLOWED_FLOW_TYPES:
            raise ValueError(f"Unsupported flowType: {flow_type!r}")

        session_id = headers.get("X-AML-Session-Id", "").strip()
        if not session_id:
            raise ValueError("Missing X-AML-Session-Id correlation header")

        language = headers.get("X-AML-Language", "en-IN").strip()
        if language not in self._config.allowed_languages:
            language = "en-IN"

        session = SipCallSession(
            session_id=session_id,
            flow_type=flow_type,
            language_code=language,
            application_ref=headers.get("X-AML-Application-Ref"),
            order_id=headers.get("X-AML-Order-Id"),
            loan_account_ref=headers.get("X-AML-Loan-Account-Ref"),
            consent_announced=True,
        )
        self._sessions[session_id] = session
        return session

    def initiate_sip_refer(self, session_id: str, target_queue_uri: str) -> dict[str, str]:
        if session_id not in self._sessions:
            raise KeyError(f"Unknown SIP session: {session_id}")
        if not target_queue_uri.startswith("sips:"):
            raise ValueError("Transfer target URI must use encrypted SIP (sips:)")
        self._sessions[session_id].transferred_to = target_queue_uri
        return {
            "method": "REFER",
            "session_id": session_id,
            "refer_to": target_queue_uri,
        }


@dataclass
class GeminiLiveSessionManager:
    """Manages Gemini Live BIDI turn-taking, barge-in latch, and deterministic phase updates."""

    session_id: str
    language_code: str
    active_phase: str = "INIT"
    _staged_phase: str | None = None
    _audio_streaming: bool = False
    _was_interrupted: bool = False
    committed_phases: list[str] = field(default_factory=list)

    def stage_phase(self, next_phase: str) -> None:
        if next_phase != self.active_phase:
            self._staged_phase = next_phase

    def on_audio_chunk_started(self) -> None:
        self._audio_streaming = True

    def on_barge_in(self) -> None:
        self._was_interrupted = True
        self._audio_streaming = False

    def on_turn_idle(self) -> None:
        self._audio_streaming = False
        self._was_interrupted = False

    def should_forward_turn_complete(
        self, has_pending_tools: bool, turn_audio_bytes: int, turn_text: str
    ) -> bool:
        if has_pending_tools:
            return False
        if turn_audio_bytes == 0 and not turn_text.strip():
            return False
        if self._was_interrupted:
            self._was_interrupted = False
            return False
        return True

    def commit_staged_phase_if_idle(self) -> bool:
        if self._audio_streaming or self._staged_phase is None:
            return False
        if self._staged_phase == self.active_phase:
            self._staged_phase = None
            return False
        self.active_phase = self._staged_phase
        self._staged_phase = None
        self.committed_phases.append(self.active_phase)
        return True
