-- Widen users.subscription_current_period_end from TIMESTAMP (max 2038-01-19 03:14:07 UTC) to
-- DATETIME so a comp or test account can carry an end date past 2038 (issue #3075).
--
-- UTC handling: a TIMESTAMP is stored as UTC and converted through the session time zone, a
-- DATETIME is stored verbatim. The app connects with time_zone '+00:00' (platform/db/connection.py),
-- so every stored wall clock is already UTC. Pin this session to '+00:00' too, so the in-place
-- conversion copies the same wall clock the app has always read and no value shifts.
--
-- users.trial_ends_at stays TIMESTAMP: the 14-day trial never nears 2038, and it is compared
-- against NOW() in the engagement gates.
--
-- Rollback: ALTER TABLE users MODIFY COLUMN subscription_current_period_end TIMESTAMP NULL;
-- (SET time_zone = '+00:00' first). It fails while any row holds a date past 2038-01-19: clear
-- those rows first.
--
-- Guarded so a replay after a partial application is a no-op.
SET time_zone = '+00:00';

SET @_col_type = (
    SELECT DATA_TYPE
    FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME   = 'users'
      AND COLUMN_NAME  = 'subscription_current_period_end'
);
SET @_ddl = IF(
    @_col_type = 'timestamp',
    'ALTER TABLE users MODIFY COLUMN subscription_current_period_end DATETIME NULL',
    'DO 0'
);
PREPARE _lem_v20261223220846 FROM @_ddl;
EXECUTE _lem_v20261223220846;
DEALLOCATE PREPARE _lem_v20261223220846;
