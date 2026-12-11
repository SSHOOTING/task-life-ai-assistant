CREATE TABLE IF NOT EXISTS channel_identities (
    channel TEXT NOT NULL CHECK (channel IN ('h5', 'wechat')),
    external_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (channel, external_id),
    UNIQUE (channel, user_id)
);

CREATE TABLE IF NOT EXISTS login_tokens (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('h5', 'wechat')),
    expires_at TEXT NOT NULL,
    used_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    session_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('h5', 'wechat')),
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS channel_delivery_attempts (
    attempt_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('wechat')),
    external_id TEXT NOT NULL,
    delivery_id TEXT,
    chunk_index INTEGER NOT NULL CHECK (chunk_index >= 0),
    text TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('sent', 'retryable', 'failed', 'unknown')
    ),
    platform_code TEXT,
    platform_response_json TEXT,
    error_text TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_login_tokens_user
    ON login_tokens(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_user
    ON auth_sessions(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_channel_delivery_attempts_user
    ON channel_delivery_attempts(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_channel_delivery_attempts_delivery
    ON channel_delivery_attempts(delivery_id, chunk_index);
