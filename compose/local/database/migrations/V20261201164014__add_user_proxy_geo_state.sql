-- Per-user proxy location watchdog: where the user's proxy last exited, judged against their Login
-- Location. `proxy_geo_state` is `near` or `far` (NULL = never judged: no Login Location, or the
-- exit could not be located). `far` pauses the account's LinkedIn browser lanes until a later check
-- reads `near` (proxy.proxy_readiness answers `away`). Saving a new proxy clears all four.
-- Additive only: four NULLable columns.

ALTER TABLE users
    ADD COLUMN proxy_geo_state VARCHAR(16) NULL AFTER proxy_last_check,
    ADD COLUMN proxy_exit_city VARCHAR(100) NULL AFTER proxy_geo_state,
    ADD COLUMN proxy_exit_km INT NULL AFTER proxy_exit_city,
    ADD COLUMN proxy_geo_checked_at DATETIME NULL AFTER proxy_exit_km;
