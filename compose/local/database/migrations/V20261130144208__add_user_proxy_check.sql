-- Per-user proxy, PR 1 (.claude/plans/per-user-proxy-required.md): the outcome of the user's last
-- "Test connection" and when it last passed. users.proxy_url itself is not altered here: it is now
-- sealed at rest (SECRET_FIELD_PROXY_URL), and the API caps the plaintext URL
-- (proxy_settings.MAX_PROXY_URL_CHARS) so its envelope still fits the existing VARCHAR(500).
-- Additive only: two NULLable columns.

ALTER TABLE users
    ADD COLUMN proxy_verified_at DATETIME NULL AFTER proxy_url,
    ADD COLUMN proxy_last_check VARCHAR(32) NULL AFTER proxy_verified_at;
