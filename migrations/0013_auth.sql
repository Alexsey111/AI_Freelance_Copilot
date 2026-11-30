-- 0013: доступ и авторство (этап 1 плана продукта).
--
-- Вопросы, на которые отвечает миграция:
--   «кто имеет доступ к системе и что ему можно?» — users + роли;
--   «как входит агент/n8n?» — api_keys;
--   «кто именно нажал кнопку?» — audit_runs.user_id/actor.
--
-- Пароли и токены в открытом виде не хранятся: Argon2id и SHA-256 соответственно.

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username VARCHAR(64) NOT NULL UNIQUE,
    display_name VARCHAR(255) NOT NULL DEFAULT '',
    password_hash VARCHAR(255) NOT NULL,
    role VARCHAR(16) NOT NULL DEFAULT 'viewer',
    is_active BOOLEAN NOT NULL DEFAULT 1,
    last_login_at DATETIME,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash VARCHAR(64) NOT NULL UNIQUE,
    created_at DATETIME NOT NULL,
    expires_at DATETIME NOT NULL,
    revoked_at DATETIME
);

CREATE INDEX IF NOT EXISTS ix_auth_sessions_user_id ON auth_sessions (user_id);
CREATE INDEX IF NOT EXISTS ix_auth_sessions_expires_at ON auth_sessions (expires_at);

CREATE TABLE IF NOT EXISTS api_keys (
    id INTEGER PRIMARY KEY,
    name VARCHAR(64) NOT NULL UNIQUE,
    key_hash VARCHAR(64) NOT NULL UNIQUE,
    role VARCHAR(16) NOT NULL DEFAULT 'manager',
    is_active BOOLEAN NOT NULL DEFAULT 1,
    created_at DATETIME NOT NULL,
    last_used_at DATETIME
);

ALTER TABLE audit_runs ADD COLUMN user_id INTEGER REFERENCES users(id);

ALTER TABLE audit_runs ADD COLUMN actor VARCHAR(64);

CREATE INDEX IF NOT EXISTS ix_audit_runs_user_id ON audit_runs (user_id);
