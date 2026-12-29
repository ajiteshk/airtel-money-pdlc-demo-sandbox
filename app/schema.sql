-- PII-minimized Postgres/SQLite schema for voice-bot-orchestrator (KAN-35 / KAN-36)

CREATE TABLE IF NOT EXISTS call_sessions (
    session_id TEXT PRIMARY KEY,
    flow_type TEXT NOT NULL CHECK (flow_type IN ('PRE_DISBURSAL', 'COLLECTION')),
    external_ref TEXT NOT NULL,
    order_id TEXT,
    language_code TEXT NOT NULL DEFAULT 'en-IN',
    consent_announced INTEGER NOT NULL DEFAULT 0,
    consent_timestamp TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    prompt_replay_count INTEGER NOT NULL DEFAULT 0 CHECK (prompt_replay_count <= 1),
    terminal_outcome TEXT,
    gateway_status TEXT NOT NULL DEFAULT 'PENDING' CHECK (gateway_status IN ('PENDING', 'SUBMITTED', 'DLQ')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS payment_link_events (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES call_sessions(session_id),
    loan_account_ref TEXT NOT NULL,
    amount REAL NOT NULL CHECK (amount > 0),
    currency TEXT NOT NULL DEFAULT 'INR',
    reference_id TEXT,
    expires_at TEXT,
    idempotency_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('CREATED', 'FAILED')),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outbound_dlq (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    payload_redacted TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    next_retry_at TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'REPLAYED', 'DEAD'))
);
