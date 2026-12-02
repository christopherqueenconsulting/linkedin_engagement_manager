-- MCP epic #2682, P7: the OAuth 2.1 authorization server for the LEM MCP server (issue #2692).
-- Additive only. Every timestamp is written by the application as a Python UTC value, never NOW().
-- `status` and `revoked_reason` are VARCHAR, never ENUM, so a new value needs no migration.
--
-- oauth_clients                 one row per dynamic client registration (RFC 7591). Public clients
--                               only: no secret is ever stored. `ever_granted` lets the cap evict
--                               a client nobody ever approved before it evicts a real one.
-- oauth_grants                  one row per consent. Fixed expiry chosen at consent (7/30/90 days).
--                               Live iff revoked_at IS NULL AND expires_at > now (and the client is
--                               enabled). `current_session_id` is the newest access token's
--                               `sessions.id` (INT, as V21 made it).
-- oauth_refresh_tokens          stored hashed; rotated on every use. Any reuse revokes the grant.
-- oauth_authorization_requests  one row per /authorize: pending -> approved|denied -> exchanged.
--                               The code is stored hashed, single use, 60 seconds.
--
-- sessions.oauth_grant_id       set on an OAuth access token's row. NO foreign key on purpose: an FK
--                               add on this hot table is a COPY rebuild that blocks every login for
--                               its duration. Orphans are cleaned by the oauth-housekeeping beat.
CREATE TABLE IF NOT EXISTS oauth_clients (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    client_id VARCHAR(64) NOT NULL UNIQUE,
    client_name VARCHAR(80) NULL,
    redirect_uris JSON NOT NULL,
    grant_types JSON NOT NULL,
    token_endpoint_auth_method VARCHAR(16) NOT NULL DEFAULT 'none',
    registered_ip_hash CHAR(64) NULL,
    registered_user_agent VARCHAR(255) NULL,
    ever_granted TINYINT(1) NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL,
    last_used_at DATETIME NULL,
    disabled_at DATETIME NULL,
    INDEX idx_oauth_clients_created (created_at),
    INDEX idx_oauth_clients_used (last_used_at)
);

CREATE TABLE IF NOT EXISTS oauth_grants (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    user_id INT NOT NULL,
    client_id VARCHAR(64) NOT NULL,
    scope VARCHAR(32) NOT NULL,
    resource VARCHAR(255) NOT NULL,
    redirect_uri VARCHAR(512) NOT NULL,
    client_name_at_consent VARCHAR(80) NULL,
    current_session_id INT NULL,
    created_at DATETIME NOT NULL,
    expires_at DATETIME NOT NULL,
    last_used_at DATETIME NULL,
    revoked_at DATETIME NULL,
    revoked_reason VARCHAR(32) NULL,
    INDEX idx_oauth_grants_user (user_id, revoked_at),
    INDEX idx_oauth_grants_client (client_id),
    INDEX idx_oauth_grants_scope_live (scope, revoked_at),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
    FOREIGN KEY (client_id) REFERENCES oauth_clients(client_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    token_hash CHAR(64) NOT NULL UNIQUE,
    grant_id BIGINT NOT NULL,
    created_at DATETIME NOT NULL,
    expires_at DATETIME NOT NULL,
    used_at DATETIME NULL,
    revoked_at DATETIME NULL,
    INDEX idx_oauth_rt_grant (grant_id),
    FOREIGN KEY (grant_id) REFERENCES oauth_grants(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS oauth_authorization_requests (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    handle_hash CHAR(64) NOT NULL UNIQUE,
    txn_hash CHAR(64) NOT NULL,
    client_id VARCHAR(64) NOT NULL,
    redirect_uri VARCHAR(512) NOT NULL,
    state VARCHAR(2048) NULL,
    code_challenge CHAR(43) NOT NULL,
    resource VARCHAR(255) NOT NULL,
    requested_scope VARCHAR(255) NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    user_id INT NULL,
    grant_id BIGINT NULL,
    code_hash CHAR(64) NULL UNIQUE,
    code_expires_at DATETIME NULL,
    created_at DATETIME NOT NULL,
    expires_at DATETIME NOT NULL,
    decided_at DATETIME NULL,
    exchanged_at DATETIME NULL,
    INDEX idx_oauth_req_expires (expires_at),
    FOREIGN KEY (client_id) REFERENCES oauth_clients(client_id) ON DELETE CASCADE
);

ALTER TABLE sessions ADD COLUMN oauth_grant_id BIGINT NULL;
ALTER TABLE sessions ADD INDEX idx_sessions_oauth_grant (oauth_grant_id);
