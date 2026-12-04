"""Every SQL statement LEM runs against the auth tables.

Split out of `cqc_lem.utilities.db` (issue #1154). The fail-soft reader contract and the
secret-sealing rules described there apply here unchanged; `cqc_lem.utilities.db`
re-exports every name below, so existing importers and patch targets keep resolving.
"""

import hashlib
import json
from datetime import (
    datetime,
    timedelta,
    timezone,
)
from typing import Optional

import mysql.connector
from mysql.connector import errorcode
from mysql.connector.abstracts import MySQLCursorAbstract

from cqc_lem.platform.db import connection as _connection
from cqc_lem.platform.db.connection import db_cursor
from cqc_lem.platform.db.enums import AuthAuditEvent
from cqc_lem.platform.db.shared import (
    AUTH_FACTOR_PASSKEY,
    SESSION_SCOPE_FULL,
)
from cqc_lem.utilities.crypto import (
    decrypt_secret,
    encrypt_secret,
    hash_client_ip,
    hash_session_token,
)
from cqc_lem.utilities.env_constants import (
    SESSION_ABSOLUTE_MAX_DAYS,
    SESSION_IDLE_HOURS,
)
from cqc_lem.utilities.logger import log_error, log_warning


def create_pin_for_email(email: str, pin_hash: str) -> bool:
    """Issue a login PIN for an email address, expiring in 10 minutes.

    Any unused PIN for that address is deleted first, so only the newest code can ever be redeemed — a
    resend invalidates the code in the earlier email instead of leaving two live at once. The caller
    passes the HASH; the plaintext PIN never reaches this table.
    """
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute("DELETE FROM email_pin_auth WHERE email = %s AND used = 0", (email,))
            expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
            cursor.execute(
                "INSERT INTO email_pin_auth (email, pin, expires_at) VALUES (%s, %s, %s)",
                (email, pin_hash, expires_at),
            )
            return cursor.rowcount == 1
    except mysql.connector.Error as err:
        log_error(f"Could not create PIN for {email}", exc=err)
        return False
def delete_pin_for_email(email: str) -> None:
    """Remove all unused PINs for an email — called when email send fails after DB write."""
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute("DELETE FROM email_pin_auth WHERE email = %s AND used = 0", (email,))
    except mysql.connector.Error as err:
        log_error(f"Could not delete PIN for {email}", exc=err)
def get_pin_lockout(email: str) -> Optional[datetime]:
    """When this email's PIN entry is locked until, or None. Read by the API so a locked account
    gets a 429 with a wait time instead of an indistinguishable 401.
    """
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                """SELECT MAX(locked_until) AS locked_until FROM email_pin_auth
                   WHERE email = %s AND used = 0 AND locked_until > %s""",
                (email, datetime.now(timezone.utc)),
            )
            row = cursor.fetchone()
            return row.get('locked_until') if row else None
    except mysql.connector.Error as err:
        log_error(f"Could not read PIN lockout for {email}", exc=err)
        return None
def verify_pin_for_email(email: str, pin_hash: str) -> bool:
    """Consume a PIN. Wrong guesses increment `attempts` and lock the outstanding PIN once
    PIN_MAX_ATTEMPTS is reached (issue #745, 2b) — a 6-digit space is otherwise walkable.

    A new /auth/email/init clears the unused rows and therefore the lock; that path is bounded
    separately by the per-email request limiter in `utilities/auth_rate_limit.py`.
    """
    from cqc_lem.utilities.env_constants import PIN_LOCKOUT_MINUTES, PIN_MAX_ATTEMPTS
    connection = _connection.get_db_connection()
    cursor = connection.cursor(dictionary=True)
    try:
        now = datetime.now(timezone.utc)
        cursor.execute(
            """SELECT id FROM email_pin_auth
               WHERE email = %s AND used = 0 AND locked_until > %s LIMIT 1""",
            (email, now),
        )
        if cursor.fetchone():
            return False

        cursor.execute(
            """SELECT id FROM email_pin_auth
               WHERE email = %s AND pin = %s AND used = 0 AND expires_at > %s
               ORDER BY id DESC LIMIT 1""",
            (email, pin_hash, now),
        )
        row = cursor.fetchone()
        if row:
            cursor.execute("UPDATE email_pin_auth SET used = 1 WHERE id = %s", (row['id'],))
            connection.commit()
            return True

        cursor.execute(
            """UPDATE email_pin_auth
                  SET attempts = attempts + 1,
                      locked_until = CASE WHEN attempts + 1 >= %s THEN %s ELSE locked_until END
                WHERE email = %s AND used = 0""",
            (PIN_MAX_ATTEMPTS, now + timedelta(minutes=PIN_LOCKOUT_MINUTES), email),
        )
        connection.commit()
        return False
    except mysql.connector.Error as err:
        log_error(f"Could not verify PIN for {email}", exc=err)
        return False
    finally:
        cursor.close()
        connection.close()
SESSION_SCOPE_ENROLL = "enroll"
# An `agent` session (issue #1026) belongs to a headless automation — no browser, no ceremony, no
# mailbox round trip. It is minted ONCE by a human in the SPA (step-up gated, like the extension
# token) and then held by a machine, so it is scoped to the queueing surface and nothing else: it
# can read the review queues and CREATE pending work for a human to approve. It can never approve,
# touch a credential, move the account, or mint another token.
SESSION_SCOPE_AGENT = "agent"
# An `observer` session is the read-only sibling of `agent`: held by an operations agent that must
# SEE the account (queues, preferences, automation state, dashboard, its own audit trail) and can
# change nothing. Same mint ceremony as `agent` (human, step-up, fixed TTL, cannot mint a
# successor); the difference is enforced in the one API resolver, which limits it to read verbs.
SESSION_SCOPE_OBSERVER = "observer"
# An `operator` session is the maintenance seat: the agent's queueing surface plus a short reviewed
# list of non-destructive maintenance routes, and approval authority ONLY on an account whose
# `users.account_kind` is internal or sandbox. Same mint ceremony as `agent`.
SESSION_SCOPE_OPERATOR = "operator"
# An `assist` session (#2647 P4) is held by the LEM Assist browser extension: it may GET the approved
# comment queue and POST that one comment as posted, and nothing else.
SESSION_SCOPE_ASSIST = "assist"
# The two end-user MCP seats (epic #2682, `docs/agent-mcp-plan.md` §3). Held by the user's own coding
# agent, presented ONLY as a bearer at `POST /api/mcp`, and refused on raw `/api` unless the request
# carries this worker's in-process dispatch secret. `mcp` reads the user's own content, analytics,
# plan and settings; `mcp_outreach` adds the PII lists (DMs, leads, lead signals, catch-ups,
# targets) and is opted into at mint.
SESSION_SCOPE_MCP = "mcp"
SESSION_SCOPE_MCP_OUTREACH = "mcp_outreach"
MCP_SESSION_SCOPES = frozenset({SESSION_SCOPE_MCP, SESSION_SCOPE_MCP_OUTREACH})
# Every MCP token starts with this, so a leaked one is recognisable in a paste or a secret scanner.
# The hash covers the WHOLE string, prefix included, so `resolve_session` needs no change for it.
MCP_TOKEN_PREFIX = "lem_mcp_"
# Scopes whose expiry is fixed at mint and never slid by `resolve_session`. Every one of them is a
# credential a machine holds on a schedule, so a sliding window would make it renew forever.
FIXED_TTL_SCOPES = frozenset({SESSION_SCOPE_AGENT, SESSION_SCOPE_OBSERVER, SESSION_SCOPE_OPERATOR,
                              SESSION_SCOPE_ASSIST, *MCP_SESSION_SCOPES})
# One MCP tool call resolves its token once at the gate and again on every inner loopback call, so
# an unthrottled `last_seen_at` write would be N row writes per tool call. Mcp scopes only; every
# other seat keeps writing it on each request (plan appendix, critique M7).
MCP_LAST_SEEN_THROTTLE_SECONDS = 60


class SessionStoreUnavailable(Exception):
    """The session lookup did not RUN, so nothing is known about the token either way.

    `resolve_session` answers None for that, which is right for a browser (sign in again) and wrong
    for the MCP gate: telling an agent "invalid token, create a new one" during a database blip
    sends its user to mint a credential they did not need. `resolve_session_checked` raises this
    instead, and the gate answers 503 `mcp_unavailable`.
    """


def _last_seen_is_fresh(last_seen_at: Optional[datetime], now: datetime) -> bool:
    """Was `last_seen_at` written within the MCP throttle window?"""
    if last_seen_at is None:
        return False
    if last_seen_at.tzinfo is None:
        last_seen_at = last_seen_at.replace(tzinfo=timezone.utc)
    return now - last_seen_at < timedelta(seconds=MCP_LAST_SEEN_THROTTLE_SECONDS)


def _resolve_session_row(token: str, raise_on_fault: bool,
                         mutate_scopes: Optional[frozenset] = None) -> Optional[dict]:
    """The one implementation behind `resolve_session` and `resolve_session_checked`.

    Returns `{user_id, scope, session_id, expires_at, oauth_grant_id}` for a live token, None for an
    unknown, expired or revoked one. A database fault is None, or `SessionStoreUnavailable` when
    `raise_on_fault` is set. `oauth_grant_id` is set only on an OAuth access token's row (#2692).

    `mutate_scopes`, when given, is the only set of scopes this lookup may WRITE for: a session of
    any other scope is read and nothing about it changes, neither its expiry nor `last_seen_at`.
    None keeps `resolve_session`'s behaviour, which writes for every scope.
    """
    token_hash = hash_session_token(token)
    if not token_hash:
        return None
    if raise_on_fault:
        try:
            connection = _connection.get_db_connection()
        except mysql.connector.Error as err:
            log_error("Could not validate session token", exc=err)
            raise SessionStoreUnavailable() from err
    else:
        # Unchanged for every other caller: a connect failure propagates exactly as it always has.
        connection = _connection.get_db_connection()
    cursor = connection.cursor(dictionary=True)
    try:
        now = datetime.now(timezone.utc)
        cursor.execute(
            "SELECT id, user_id, created_at, scope, expires_at, last_seen_at, oauth_grant_id "
            "FROM sessions WHERE session_token = %s AND expires_at > %s AND revoked_at IS NULL",
            (token_hash, now),
        )
        row = cursor.fetchone()
        if not row:
            return None

        scope = row.get('scope') or SESSION_SCOPE_FULL
        found = {"user_id": row['user_id'], "scope": scope, "session_id": row.get('id'),
                 "expires_at": row.get('expires_at'),
                 "oauth_grant_id": row.get('oauth_grant_id')}
        if mutate_scopes is not None and scope not in mutate_scopes:
            return found

        if scope in FIXED_TTL_SCOPES:
            # An agent (or observer) session's life is FIXED at mint, never slid (issue #1026). Sliding it is
            # wrong in both directions. Sliding by SESSION_IDLE_HOURS — what every other session
            # gets — would rewrite the 90-day expiry to 24 hours on the FIRST request, silently
            # destroying the one thing `ttl_hours` exists to provide and leaving the weekly agent
            # dead every run exactly as before. Sliding by the granted TTL instead would be worse:
            # a machine calling on a schedule renews forever, so the credential with the widest
            # time window would be the only one with no ceiling at all. A fixed expiry gives a real
            # deadline that only a human ceremony can extend, which is also why the absolute cap
            # (SESSION_ABSOLUTE_MAX_DAYS, counted from first login) is not applied here — it exists
            # to bound a sliding window, and there is none to bound.
            if scope in MCP_SESSION_SCOPES and _last_seen_is_fresh(row.get('last_seen_at'), now):
                return found
            cursor.execute(
                "UPDATE sessions SET last_seen_at = %s WHERE session_token = %s",
                (now, token_hash),
            )
            connection.commit()
            return found

        new_expiry = now + timedelta(hours=SESSION_IDLE_HOURS)
        created_at = row.get('created_at')
        if created_at is not None:
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            absolute_cap = created_at + timedelta(days=SESSION_ABSOLUTE_MAX_DAYS)
            if new_expiry > absolute_cap:
                new_expiry = absolute_cap
        cursor.execute(
            "UPDATE sessions SET expires_at = %s, last_seen_at = %s WHERE session_token = %s",
            (new_expiry, now, token_hash),
        )
        connection.commit()
        found["expires_at"] = new_expiry
        return found
    except mysql.connector.Error as err:
        log_error("Could not validate session token", exc=err)
        if raise_on_fault:
            raise SessionStoreUnavailable() from err
        return None
    finally:
        cursor.close()
        connection.close()


def resolve_session_checked(token: str,
                            mutate_scopes: Optional[frozenset] = None) -> Optional[dict]:
    """`resolve_session` for a caller that must tell "no such token" from "could not look".

    Returns `{user_id, scope, session_id, expires_at, oauth_grant_id}` for a live token and None
    for an unknown, expired or revoked one, with the same expiry and `last_seen_at` rules as
    `resolve_session`.

    Args:
        token: The presented token.
        mutate_scopes: When given, the only scopes this lookup may write for. The MCP gate passes
            `MCP_SESSION_SCOPES`: it refuses every other scope, so a browser session presented
            there must come out of the lookup exactly as it went in, its idle window unslid.

    Raises:
        SessionStoreUnavailable: The lookup did not run (a database fault).
    """
    return _resolve_session_row(token, raise_on_fault=True, mutate_scopes=mutate_scopes)


def resolve_session(token: str) -> Optional[dict]:
    """Validate a session token and, if live, slide its expiry forward — returning WHO it is and
    WHAT it may do in one read.

    Sliding idle window (SESSION_IDLE_HOURS) so an active user never has to request a new PIN,
    bounded by an absolute cap (SESSION_ABSOLUTE_MAX_DAYS from first login) for security.
    Expired/unknown/revoked tokens return None so the caller forces a fresh PIN.

    An `agent` or `observer` session is the exception and does not slide at all — its expiry is
    whatever `create_session(ttl_hours=...)` granted, fixed from mint (`FIXED_TTL_SCOPES`). See the
    fixed-TTL branch in `_resolve_session_row` for why.

    The presented token is hashed before lookup (#745, 2b) — the plaintext never touches SQL.

    `scope` rides along because the API resolver has to decide, on the SAME request, whether a
    restricted session (`extension`, `enroll`) may reach the path it is calling (2c.1, issue #905).
    Reading it separately would double a query every authenticated request already makes.

    An `mcp` / `mcp_outreach` session also skips the `last_seen_at` write when it already
    happened within `MCP_LAST_SEEN_THROTTLE_SECONDS`. A database fault answers None; a caller
    that must tell that apart from an unknown token uses `resolve_session_checked`.
    """
    resolved = _resolve_session_row(token, raise_on_fault=False)
    if resolved is None:
        return None
    return {"user_id": resolved["user_id"], "scope": resolved["scope"]}
def get_session_id(token: str) -> Optional[int]:
    """Row id of a live session, for audit rows that name the session that acted."""
    token_hash = hash_session_token(token)
    if not token_hash:
        return None
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                "SELECT id FROM sessions WHERE session_token = %s AND revoked_at IS NULL",
                (token_hash,),
            )
            row = cursor.fetchone()
            return row['id'] if row else None
    except mysql.connector.Error as err:
        log_error("Could not resolve session id", exc=err)
        return None
def delete_session(token: str) -> bool:
    """Revoke one session by its token.

    `sessions.session_token` stores an unkeyed SHA-256, so the token is hashed before the DELETE. True
    means the statement ran, NOT that a session existed — a caller cannot use it to probe whether a token
    was valid.
    """
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute("DELETE FROM sessions WHERE session_token = %s", (hash_session_token(token),))
            return True
    except mysql.connector.Error as err:
        log_error("Could not delete session", exc=err)
        return False
# --- MCP OAuth grants: eager revocation (#2692, `docs/mcp-server.md` "OAuth") ---------------------
#
# A grant's liveness is a property of its own row, so EVERY path that revokes `sessions` rows revokes
# the affected grants in the same transaction, and grants FIRST. Lock order is grants, then
# sessions: a refresh holds its grant row lock while it inserts the new access row, so a revoke that
# takes the grant lock waits for it, and its sessions UPDATE then sees the refresh's committed row.

# Kept in step with `oauth.py`'s `OAUTH_GRANT_AUDIT_LIMIT`: an audit row lists at most this many ids.
_GRANT_AUDIT_IDS = 20


def _revoke_grants(cursor: MySQLCursorAbstract, where_sql: str, params: tuple, reason: str,
                   now: datetime, audit: bool = True,
                   count_live_sessions: bool = False) -> list[dict]:
    """Revoke every live OAuth grant matching `where_sql`, with its refresh tokens and sessions.

    Runs on the caller's DICTIONARY cursor, inside the caller's transaction. The grant rows are
    locked first (`FOR UPDATE`); their session rows are revoked whether or not they have expired,
    so an idle grant leaves nothing behind. Writes one `mcp_oauth_revoked` audit row per user when
    `audit` is set. Raises whatever the driver raises.

    Args:
        cursor: A dictionary cursor in the caller's transaction.
        where_sql: A condition on `oauth_grants` columns, with `%s` placeholders.
        params: The values for `where_sql`.
        reason: Stored as `revoked_reason` (at most 32 characters).
        now: The UTC time to stamp.
        audit: Write the per-user audit rows.
        count_live_sessions: Also count, per grant, the UNEXPIRED session rows this call revokes,
            for a caller that reports a revoked-sessions total. It is a locking read taken after
            the grant locks, so the lock order holds and it counts the rows the UPDATE changes.

    Returns:
        `[{id, user_id, client_id}]` for each grant revoked by this call, each with
        `live_sessions` (an int) added when `count_live_sessions` is set.
    """
    cursor.execute(
        f"SELECT id, user_id, client_id FROM oauth_grants WHERE ({where_sql}) "
        "AND revoked_at IS NULL FOR UPDATE",
        tuple(params),
    )
    rows = [dict(r) for r in (cursor.fetchall() or [])]
    if not rows:
        return []
    ids = tuple(int(r["id"]) for r in rows)
    marks = ", ".join(["%s"] * len(ids))
    cursor.execute(
        f"UPDATE oauth_grants SET revoked_at = %s, revoked_reason = %s WHERE id IN ({marks}) "
        "AND revoked_at IS NULL",
        (now, (reason or "")[:32], *ids),
    )
    cursor.execute(
        f"UPDATE oauth_refresh_tokens SET revoked_at = %s WHERE grant_id IN ({marks}) "
        "AND revoked_at IS NULL",
        (now, *ids),
    )
    if count_live_sessions:
        cursor.execute(
            f"SELECT oauth_grant_id, COUNT(*) AS n FROM sessions WHERE oauth_grant_id IN ({marks}) "
            "AND revoked_at IS NULL AND expires_at > %s GROUP BY oauth_grant_id FOR UPDATE",
            (*ids, now),
        )
        live = {int(r["oauth_grant_id"]): int(r["n"]) for r in (cursor.fetchall() or [])}
        for row in rows:
            row["live_sessions"] = live.get(int(row["id"]), 0)
    cursor.execute(
        f"UPDATE sessions SET revoked_at = %s WHERE oauth_grant_id IN ({marks}) "
        "AND revoked_at IS NULL",
        (now, *ids),
    )
    if audit:
        per_user: dict[int, list[dict]] = {}
        for row in rows:
            per_user.setdefault(int(row["user_id"]), []).append(row)
        for uid, grants in sorted(per_user.items()):
            details: dict = {"reason": (reason or "")[:32], "count": len(grants),
                             "grant_ids": [int(g["id"]) for g in grants][:_GRANT_AUDIT_IDS],
                             "client_ids": sorted({g["client_id"] for g in grants})[:_GRANT_AUDIT_IDS]}
            if len(grants) == 1:
                details["grant_id"] = int(grants[0]["id"])
                details["client_id"] = grants[0]["client_id"]
            insert_auth_event_row(cursor, AuthAuditEvent.MCP_OAUTH_REVOKED, user_id=uid,
                                  details=details)
    return rows


def _revoke_grant_for_refresh_hash(cursor: MySQLCursorAbstract, token_hash: str, reason: str,
                                   now: datetime) -> Optional[dict]:
    """Revoke the live grant behind an OAuth refresh token's hash, on the caller's cursor.

    Returns:
        `{user_id, session_id: None, scope, label}` when a live grant was revoked, else None.
    """
    cursor.execute(
        "SELECT g.id, g.user_id, g.scope FROM oauth_refresh_tokens t "
        "JOIN oauth_grants g ON g.id = t.grant_id WHERE t.token_hash = %s "
        "AND g.revoked_at IS NULL",
        (token_hash,),
    )
    row = cursor.fetchone()
    if not row:
        return None
    if not _revoke_grants(cursor, "id = %s", (row["id"],), reason, now):
        return None
    return {"user_id": row["user_id"], "session_id": None, "scope": row.get("scope"),
            "label": "Connected app"}


def _revoke_oauth_access_row(cursor: MySQLCursorAbstract, session_id: int, grant_where: str,
                             grant_params: tuple, reason: str, now: datetime) -> bool:
    """Revoke an OAuth access row's whole grant, then the row itself; say whether the ROW was live.

    `_revoke_grants` revokes every session of the grant, this row included, so a per-row UPDATE
    after it matches nothing and cannot tell "revoked now" from "already revoked". The grant row is
    therefore locked first (the order every revoke keeps), and the access row is read under a lock
    BEFORE the grant is revoked: that read is the answer. Runs on the caller's DICTIONARY cursor,
    inside the caller's transaction.

    Args:
        cursor: A dictionary cursor in the caller's transaction.
        session_id: The access row's `sessions.id`.
        grant_where: A condition on `oauth_grants` selecting the row's grant, with `%s` placeholders.
        grant_params: The values for `grant_where`.
        reason: The grant's `revoked_reason`.
        now: The UTC time to stamp.

    Returns:
        True when the access row was unrevoked as this transaction found it; it is revoked now.
    """
    cursor.execute(f"SELECT id FROM oauth_grants WHERE {grant_where} FOR UPDATE", grant_params)
    cursor.fetchall()
    cursor.execute("SELECT id FROM sessions WHERE id = %s AND revoked_at IS NULL FOR UPDATE",
                   (session_id,))
    live = cursor.fetchone() is not None
    _revoke_grants(cursor, grant_where, grant_params, reason, now)
    # Changes the row only when its grant was no longer live, so `_revoke_grants` skipped it.
    cursor.execute("UPDATE sessions SET revoked_at = %s WHERE id = %s AND revoked_at IS NULL",
                   (now, session_id))
    return live


def revoke_session(user_id: int, session_id: int) -> bool:
    """Revoke ONE session. Scoped by user_id on purpose — a session id from another account must
    never be revocable by guessing the number.

    A row that is an OAuth access token (#2692) revokes its whole grant first, in the same
    transaction, so the connected app cannot refresh its way back in.
    """
    try:
        with db_cursor(dictionary=True, commit=True) as cursor:
            now = datetime.now(timezone.utc)
            cursor.execute(
                "SELECT oauth_grant_id FROM sessions WHERE id = %s AND user_id = %s",
                (session_id, user_id),
            )
            row = cursor.fetchone()
            if row and row.get("oauth_grant_id"):
                return _revoke_oauth_access_row(cursor, session_id, "id = %s AND user_id = %s",
                                                (row["oauth_grant_id"], user_id), "user", now)
            cursor.execute(
                "UPDATE sessions SET revoked_at = %s WHERE id = %s AND user_id = %s "
                "AND revoked_at IS NULL",
                (now, session_id, user_id),
            )
            return cursor.rowcount > 0
    except mysql.connector.Error as err:
        log_error(f"Could not revoke session {session_id}", exc=err, user_id=user_id)
        return False
def revoke_other_sessions(user_id: int, keep_token: Optional[str] = None) -> int:
    """Revoke every session except the one presenting `keep_token` (None revokes all). Returns how
    many rows were revoked — "sign out everywhere", and what an email change triggers.

    Every OAuth grant the user holds (#2692) is revoked too, first and in the same transaction, idle
    ones included: a connected app must not survive "sign out everywhere" by refreshing.
    """
    keep_hash = hash_session_token(keep_token)
    try:
        with db_cursor(dictionary=True, commit=True) as cursor:
            now = datetime.now(timezone.utc)
            # Grants FIRST (#2692, eager revocation): a refresh racing this holds the grant row
            # lock, so this waits for it and the sessions UPDATE below then sees its new row.
            grants = _revoke_grants(cursor, "user_id = %s", (user_id,), "session_revoked", now,
                                    count_live_sessions=True)
            oauth_revoked = sum(int(g.get("live_sessions") or 0) for g in grants)
            if keep_hash:
                cursor.execute(
                    "UPDATE sessions SET revoked_at = %s WHERE user_id = %s AND revoked_at IS NULL "
                    "AND session_token <> %s",
                    (now, user_id, keep_hash),
                )
            else:
                cursor.execute(
                    "UPDATE sessions SET revoked_at = %s WHERE user_id = %s AND revoked_at IS NULL",
                    (now, user_id),
                )
            # The grants' live access rows were revoked above, so this UPDATE no longer sees them.
            return (cursor.rowcount or 0) + oauth_revoked
    except mysql.connector.Error as err:
        log_error("Could not revoke sessions", exc=err, user_id=user_id)
        return 0
def insert_auth_event_row(cursor: MySQLCursorAbstract, event: AuthAuditEvent,
                          user_id: Optional[int] = None, email: Optional[str] = None,
                          ip: Optional[str] = None, user_agent: Optional[str] = None,
                          session_id: Optional[int] = None, success: bool = True,
                          details: Optional[dict] = None) -> None:
    """Insert one `auth_audit_log` row on the caller's cursor, inside the caller's transaction.

    For a change whose audit row must commit or roll back WITH it (`set_user_account_kind`). Raises
    whatever the driver raises; `record_auth_event` is the best-effort, own-transaction form.
    """
    cursor.execute(
        "INSERT INTO auth_audit_log (user_id, email, event, ip_hash, user_agent, session_id, "
        "success, details) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (user_id, email, str(event), hash_client_ip(ip),
         user_agent[:512] if user_agent else None, session_id, 1 if success else 0,
         json.dumps(details) if details else None),
    )
def record_auth_event(event: AuthAuditEvent, user_id: Optional[int] = None,
                      email: Optional[str] = None, ip: Optional[str] = None,
                      user_agent: Optional[str] = None, session_id: Optional[int] = None,
                      success: bool = True, details: Optional[dict] = None) -> bool:
    """Append one row to `auth_audit_log`. Best effort — an audit write must never fail a login,
    but a failure is logged so a silently blind audit trail is visible.
    """
    try:
        with db_cursor(commit=True) as cursor:
            insert_auth_event_row(cursor, event, user_id=user_id, email=email, ip=ip,
                                  user_agent=user_agent, session_id=session_id, success=success,
                                  details=details)
            return True
    except mysql.connector.Error as err:
        log_warning(f"Could not write auth audit row for {event}", user_id=user_id)
        log_error("Could not write auth audit row", exc=err)
        return False
def get_auth_audit_events(user_id: int, limit: int = 20) -> list[dict]:
    """Recent auth history for the account page — what a user needs to spot a login they didn't
    make. Returns no IP hash: it is stored for forensics, not for display.
    """
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                "SELECT event, success, user_agent, created_at FROM auth_audit_log "
                "WHERE user_id = %s ORDER BY id DESC LIMIT %s",
                (user_id, int(limit)),
            )
            return cursor.fetchall() or []
    except mysql.connector.Error as err:
        log_error("Could not read auth audit", exc=err, user_id=user_id)
        return []
_ADMIN_AUDIT_LOG_FIELDS = "id, user_id, email, event, success, user_agent, session_id, details, created_at"


def list_auth_audit_log_for_admin(user_id: Optional[int] = None,
                                  limit: int = 50, offset: int = 0) -> Optional[list]:
    """The admin-facing audit viewer's page (issue #1603, Phase 2 of #1450).

    Never selects `ip_hash` — it is stored for forensics, not for an admin screen. `None`, never
    `[]`, on a fault, for the same reason as the user-list queries: an empty page reads as "nothing
    happened", which a DB error must not be able to say.
    """
    where, params = ("WHERE user_id = %s", [int(user_id)]) if user_id is not None else ("", [])
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                f"SELECT {_ADMIN_AUDIT_LOG_FIELDS} FROM auth_audit_log {where} "
                "ORDER BY id DESC LIMIT %s OFFSET %s",
                (*params, int(limit), int(offset)))
            return cursor.fetchall() or []
    except mysql.connector.Error as err:
        log_error("Could not list auth audit log for admin", exc=err)
        return None


def count_auth_audit_log_for_admin(user_id: Optional[int] = None) -> Optional[int]:
    """The denominator for `list_auth_audit_log_for_admin`'s page. `None`, never 0, on a fault."""
    where, params = ("WHERE user_id = %s", (int(user_id),)) if user_id is not None else ("", ())
    try:
        with db_cursor() as cursor:
            cursor.execute(f"SELECT COUNT(*) FROM auth_audit_log {where}", params)
            row = cursor.fetchone()
            return int(row[0]) if row else 0
    except mysql.connector.Error as err:
        log_error("Could not count auth audit log for admin", exc=err)
        return None
AUTH_FACTOR_TOTP = "totp"
# `secret` is the TOTP seed at rest. The field name is the encryption AAD (see crypto.py) —
# renaming it orphans every enrolled authenticator, exactly like the 2a columns.
TOTP_SECRET_FIELD = "user_auth_factors.secret"
def get_user_passkey_credential_ids(user_id: int) -> list[str]:
    """Credential ids already enrolled — passed to the browser as `excludeCredentials` so the same
    authenticator cannot be registered twice, and as `allowCredentials` for a non-discoverable one.
    """
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                """SELECT credential_id FROM user_auth_factors
                   WHERE user_id = %s AND kind = %s AND confirmed_at IS NOT NULL""",
                (user_id, AUTH_FACTOR_PASSKEY),
            )
            return [row["credential_id"] for row in cursor.fetchall() if row.get("credential_id")]
    except mysql.connector.Error as err:
        log_error("Could not list passkeys", exc=err, user_id=user_id)
        return []
def update_factor_counter(factor_id: int, counter: int) -> bool:
    """Persist a factor's monotonic counter after a successful verification.

    ONE column for both kinds because both are the same idea: a passkey's WebAuthn signature count,
    and an authenticator app's accepted TOTP time step. Each must strictly INCREASE, and that is
    what makes a cloned authenticator (a counter that went backwards) and a re-typed TOTP code
    (the same 30-second step twice) fail instead of pass.
    """
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute(
                "UPDATE user_auth_factors SET sign_count = %s, last_used_at = %s WHERE id = %s",
                (int(counter), datetime.now(timezone.utc), factor_id),
            )
            return cursor.rowcount >= 0
    except mysql.connector.Error as err:
        log_error(f"Could not update counter for factor {factor_id}", exc=err)
        return False
def upsert_totp_factor(user_id: int, secret: str, label: Optional[str] = None) -> Optional[int]:
    """Start (or restart) TOTP enrolment. The row lands UNCONFIRMED — `confirmed_at IS NULL` — so a
    secret that was generated and never proven can never satisfy a login. Restarting replaces any
    unconfirmed attempt rather than accumulating dead seeds.

    A CONFIRMED row is deliberately left alone here, and `auth_factors.begin_totp_enrollment` is
    what refuses to call this while one exists: an account holds at most one authenticator app, and
    silently deleting the working one to start an enrolment nobody may finish would hand a stolen
    session a way to take the factor off the account.
    """
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute(
                "DELETE FROM user_auth_factors WHERE user_id = %s AND kind = %s AND confirmed_at IS NULL",
                (user_id, AUTH_FACTOR_TOTP),
            )
            cursor.execute(
                """INSERT INTO user_auth_factors (user_id, kind, label, secret)
                   VALUES (%s, %s, %s, %s)""",
                (user_id, AUTH_FACTOR_TOTP, (label or "Authenticator app")[:120],
                 encrypt_secret(secret, user_id, TOTP_SECRET_FIELD)),
            )
            return cursor.lastrowid
    except mysql.connector.Error as err:
        log_error("Could not start TOTP enrolment", exc=err, user_id=user_id)
        return None
def get_totp_factor(user_id: int, confirmed_only: bool = True) -> Optional[dict]:
    """The account's TOTP factor with its secret decrypted. Returns None when the envelope cannot
    be opened — a caller that got the raw envelope back would compare a code against ciphertext and
    reject every valid one silently.
    """
    try:
        with db_cursor(dictionary=True) as cursor:
            sql = """SELECT id, secret, label, confirmed_at, sign_count FROM user_auth_factors
                     WHERE user_id = %s AND kind = %s"""
            if confirmed_only:
                sql += " AND confirmed_at IS NOT NULL"
            sql += " ORDER BY id DESC LIMIT 1"
            cursor.execute(sql, (user_id, AUTH_FACTOR_TOTP))
            row = cursor.fetchone()
            if not row:
                return None
            row["secret"] = decrypt_secret(row.get("secret"), user_id, TOTP_SECRET_FIELD)
            return row if row["secret"] else None
    except mysql.connector.Error as err:
        log_error("Could not read TOTP factor", exc=err, user_id=user_id)
        return None
def confirm_totp_factor(factor_id: int, user_id: int) -> bool:
    """Mark a TOTP seed proven. Scoped by user_id so a guessed factor id cannot confirm someone
    else's enrolment, and idempotent-safe: only an unconfirmed row is touched.
    """
    try:
        with db_cursor(commit=True) as cursor:
            now = datetime.now(timezone.utc)
            cursor.execute(
                """UPDATE user_auth_factors SET confirmed_at = %s, last_used_at = %s
                   WHERE id = %s AND user_id = %s AND confirmed_at IS NULL""",
                (now, now, factor_id, user_id),
            )
            return cursor.rowcount > 0
    except mysql.connector.Error as err:
        log_error(f"Could not confirm TOTP factor {factor_id}", exc=err)
        return False
def touch_auth_factor(factor_id: int) -> bool:
    """Stamp `last_used_at` on a factor so the Security card can show when it was last actually used.

    Reports True whenever the UPDATE ran, matched or not: this is bookkeeping alongside a verification
    that already succeeded, and a vanished factor id must not turn that into a failure.
    """
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute("UPDATE user_auth_factors SET last_used_at = %s WHERE id = %s",
                           (datetime.now(timezone.utc), factor_id))
            return cursor.rowcount >= 0
    except mysql.connector.Error as err:
        log_error(f"Could not touch auth factor {factor_id}", exc=err)
        return False
def list_auth_factors(user_id: int, confirmed_only: bool = True) -> list[dict]:
    """The account's strong factors for the Security card. Never returns a secret or a public key —
    only what a person needs to recognise a factor before removing it.
    """
    try:
        with db_cursor(dictionary=True) as cursor:
            sql = """SELECT id, kind, label, created_at, last_used_at, confirmed_at
                     FROM user_auth_factors WHERE user_id = %s"""
            if confirmed_only:
                sql += " AND confirmed_at IS NOT NULL"
            sql += " ORDER BY id"
            cursor.execute(sql, (user_id,))
            return cursor.fetchall() or []
    except mysql.connector.Error as err:
        log_error("Could not list auth factors", exc=err, user_id=user_id)
        return []
def count_auth_factors(user_id: int) -> int:
    """How many CONFIRMED strong factors the account holds. The one question the login path and the
    step-up gate both ask, so it is one indexed COUNT rather than a list the caller measures.

    Raises:
        mysql.connector.Error: the count could not be read. It deliberately does NOT answer 0, which
            is the same answer as "this account enrolled nothing" — and `has_strong_factor` is the
            sole gate deciding whether an email PIN alone may mint a full session (issue #745
            phase 2c), so a swallowed error demoted an enrolled account's second factor exactly
            while the database was unhappy. The sibling `count_challenge_attempts` fails closed on
            a sentinel because its ONE caller tests `spent < 0`; this has 11, so the honest move is
            to refuse to answer and let the request surface as a server error — no session is
            minted either way, and that is what failing closed means here. Returning a truthy
            sentinel instead would be worse than the bug: `list_auth_factors` answers `[]` on this
            same fault, so the account would be handed a second-factor challenge offering no
            methods at all.
    """
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                """SELECT COUNT(*) AS n FROM user_auth_factors
                   WHERE user_id = %s AND confirmed_at IS NOT NULL""",
                (user_id,),
            )
            row = cursor.fetchone()
            return int(row["n"]) if row else 0
    except mysql.connector.Error as err:
        log_error("Could not count auth factors — refusing to answer rather than report zero",
                  exc=err, user_id=user_id)
        raise
def delete_auth_factor(user_id: int, factor_id: int) -> bool:
    """Remove ONE factor. Scoped by user_id — a factor id from another account must never be
    removable by guessing the number.
    """
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute("DELETE FROM user_auth_factors WHERE id = %s AND user_id = %s",
                           (factor_id, user_id))
            return cursor.rowcount > 0
    except mysql.connector.Error as err:
        log_error(f"Could not delete auth factor {factor_id}", exc=err, user_id=user_id)
        return False
def replace_recovery_codes(user_id: int, code_hashes: list[str]) -> bool:
    """Install a fresh set of recovery codes, invalidating every previous one — including the ones
    already spent, since a regenerate is the user saying "the old sheet is gone".
    """
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute("DELETE FROM user_recovery_codes WHERE user_id = %s", (user_id,))
            if code_hashes:
                cursor.executemany(
                    "INSERT INTO user_recovery_codes (user_id, code_hash) VALUES (%s, %s)",
                    [(user_id, h) for h in code_hashes],
                )
            return True
    except mysql.connector.Error as err:
        log_error("Could not store recovery codes", exc=err, user_id=user_id)
        return False
def get_unused_recovery_codes(user_id: int) -> list[dict]:
    """The account's unspent recovery codes as `(id, code_hash)` rows — never a usable code.

    Verification hashes the candidate against each row and then spends the winning id through
    `consume_recovery_code`, which is where the single-use guarantee lives. [] on a read error, which
    fails closed (no code can be verified).
    """
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                "SELECT id, code_hash FROM user_recovery_codes WHERE user_id = %s AND used_at IS NULL",
                (user_id,),
            )
            return cursor.fetchall() or []
    except mysql.connector.Error as err:
        log_error("Could not read recovery codes", exc=err, user_id=user_id)
        return []
def consume_recovery_code(user_id: int, code_id: int) -> bool:
    """Spend one code. The `used_at IS NULL` predicate is the single-use guarantee: two requests
    racing the same code produce one winner, because MySQL only lets one UPDATE match.
    """
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute(
                """UPDATE user_recovery_codes SET used_at = %s
                   WHERE id = %s AND user_id = %s AND used_at IS NULL""",
                (datetime.now(timezone.utc), code_id, user_id),
            )
            return cursor.rowcount > 0
    except mysql.connector.Error as err:
        log_error(f"Could not consume recovery code {code_id}", exc=err)
        return False
def count_recovery_codes(user_id: int) -> tuple[int, int]:
    """(unused, total) — what the account page shows so a user knows when to regenerate."""
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                """SELECT COUNT(*) AS total, SUM(used_at IS NULL) AS unused
                   FROM user_recovery_codes WHERE user_id = %s""",
                (user_id,),
            )
            row = cursor.fetchone() or {}
            return int(row.get("unused") or 0), int(row.get("total") or 0)
    except mysql.connector.Error as err:
        log_error("Could not count recovery codes", exc=err, user_id=user_id)
        return 0, 0
def create_auth_challenge(purpose: str, expires_at: datetime, user_id: Optional[int] = None,
                          challenge: Optional[str] = None,
                          initial_attempts: int = 0) -> Optional[str]:
    """Open a ceremony and return the HANDLE to the caller only — the row stores its SHA-256, the
    same posture as a session token. Expired rows are swept opportunistically here rather than by a
    beat: the table is only ever written on this path, so this is where growth happens.

    `initial_attempts` carries a guessing budget already spent into the new row. Without it the
    per-handle counter is no bound at all on a second-factor login: a fresh handle costs one more
    round of the stage before it, so the same 6-digit code space could be walked five guesses at a
    time forever (see `count_challenge_attempts`).
    """
    import secrets as _secrets
    handle = _secrets.token_urlsafe(24)
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute("DELETE FROM auth_challenges WHERE expires_at < %s",
                           (datetime.now(timezone.utc) - timedelta(hours=1),))
            cursor.execute(
                """INSERT INTO auth_challenges (handle_hash, user_id, purpose, challenge, expires_at,
                                                attempts)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (hash_session_token(handle), user_id, purpose, challenge, expires_at,
                 max(0, int(initial_attempts))),
            )
            return handle
    except mysql.connector.Error as err:
        log_error(f"Could not create auth challenge ({purpose})", exc=err)
        return None
def consume_auth_challenge(handle: str, purpose: str) -> Optional[dict]:
    """Claim a ceremony exactly once and return it, or None when it is unknown, expired, already
    used, or for a different purpose.

    The claim is an UPDATE with `consumed_at IS NULL` in the predicate, not a SELECT-then-UPDATE:
    two replays of one assertion must not both find an unconsumed row.
    """
    handle_hash = hash_session_token(handle)
    if not handle_hash:
        return None
    connection = _connection.get_db_connection()
    cursor = connection.cursor(dictionary=True)
    try:
        now = datetime.now(timezone.utc)
        cursor.execute(
            """UPDATE auth_challenges SET consumed_at = %s
               WHERE handle_hash = %s AND purpose = %s AND consumed_at IS NULL AND expires_at > %s""",
            (now, handle_hash, purpose, now),
        )
        if cursor.rowcount != 1:
            connection.commit()
            return None
        cursor.execute(
            "SELECT id, user_id, purpose, challenge FROM auth_challenges WHERE handle_hash = %s",
            (handle_hash,),
        )
        row = cursor.fetchone()
        connection.commit()
        return row
    except mysql.connector.Error as err:
        log_error(f"Could not consume auth challenge ({purpose})", exc=err)
        return None
    finally:
        cursor.close()
        connection.close()
def claim_auth_challenge_attempt(handle: str, purpose: str,
                                 max_attempts: int) -> Optional[dict]:
    """Count ONE attempt against a live challenge and return it, or None when the handle is
    unknown, expired, already finished, or out of attempts.

    This is `consume_auth_challenge`'s sibling for the one ceremony a user can legitimately get
    wrong: typing a 6-digit code. Consuming on first touch would mean a single mistyped digit ends
    the login with no way back but the whole email round trip, so the handle survives a wrong code
    and is burned by the `max_attempts`-th one — atomically, in the same statement that counts it,
    so two concurrent guesses cannot both be the last.

    The count is in MySQL rather than the Redis limiter in front of it on purpose: that limiter
    fails open (utilities/auth_rate_limit.py), and a guessing bound that disappears when Redis does
    is not a bound.
    """
    handle_hash = hash_session_token(handle)
    if not handle_hash:
        return None
    connection = _connection.get_db_connection()
    cursor = connection.cursor(dictionary=True)
    try:
        now = datetime.now(timezone.utc)
        cursor.execute(
            # consumed_at is assigned BEFORE attempts on purpose: MySQL evaluates SET expressions
            # left to right against the values assigned so far, so `attempts` here is still the
            # pre-increment count and `attempts + 1` is the attempt being claimed. Incrementing
            # first would make this read the new value and burn the handle one attempt early.
            """UPDATE auth_challenges
                  SET consumed_at = IF(attempts + 1 >= %s, %s, NULL),
                      attempts = attempts + 1
                WHERE handle_hash = %s AND purpose = %s AND consumed_at IS NULL
                  AND expires_at > %s""",
            (int(max_attempts), now, handle_hash, purpose, now),
        )
        if cursor.rowcount != 1:
            connection.commit()
            return None
        cursor.execute(
            "SELECT id, user_id, purpose, challenge, attempts FROM auth_challenges "
            "WHERE handle_hash = %s",
            (handle_hash,),
        )
        row = cursor.fetchone()
        connection.commit()
        return row
    except mysql.connector.Error as err:
        log_error(f"Could not claim auth challenge attempt ({purpose})", exc=err)
        return None
    finally:
        cursor.close()
        connection.close()
def count_challenge_attempts(user_id: int, purpose: str, since: datetime) -> int:
    """How many guesses this account has already spent on `purpose` since `since`.

    The per-handle counter in `claim_auth_challenge_attempt` bounds ONE pending login; this bounds
    the ACCOUNT. They are not the same bound, and only this one is real: re-running the stage that
    issues the handle mints a fresh counter, so an attacker who can reach that stage (an unbounded
    PIN bypass, or a compromised mailbox — threat T2, the one 2c exists to defeat) otherwise gets
    five guesses per round with nothing accumulating.
    """
    try:
        with db_cursor() as cursor:
            cursor.execute(
                """SELECT COALESCE(SUM(attempts), 0) FROM auth_challenges
                    WHERE user_id = %s AND purpose = %s AND created_at >= %s""",
                (user_id, purpose, since),
            )
            row = cursor.fetchone()
            return int(row[0]) if row and row[0] is not None else 0
    except mysql.connector.Error as err:
        log_error(f"Could not count auth challenge attempts ({purpose})", exc=err)
        # Fail CLOSED: an unreadable counter must not read as an empty one, or the bound it exists
        # to enforce disappears exactly when the database is unhappy.
        return -1
def clear_challenge_attempts(user_id: int, purpose: str) -> bool:
    """Zero this account's spent guesses — called only after a factor actually verified. A correct
    code is proof, and the same proof is what clears the Redis buckets on every other login path;
    without it a user who fat-fingered a code stays part-throttled into their next sign-in.
    """
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute(
                "UPDATE auth_challenges SET attempts = 0 WHERE user_id = %s AND purpose = %s",
                (user_id, purpose),
            )
            return True
    except mysql.connector.Error as err:
        log_error(f"Could not clear auth challenge attempts ({purpose})", exc=err)
        return False
def finish_auth_challenge(handle: str) -> bool:
    """Burn a challenge that has served its purpose — the success half of
    `claim_auth_challenge_attempt`, which leaves the handle live while attempts remain.
    """
    handle_hash = hash_session_token(handle)
    if not handle_hash:
        return False
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute(
                "UPDATE auth_challenges SET consumed_at = %s "
                "WHERE handle_hash = %s AND consumed_at IS NULL",
                (datetime.now(timezone.utc), handle_hash),
            )
            return cursor.rowcount > 0
    except mysql.connector.Error as err:
        log_error("Could not finish auth challenge", exc=err)
        return False
def mark_session_verified(token: str) -> bool:
    """Stamp `sessions.last_verified_at` — this session just proved a strong factor, which is what
    the step-up gate reads. Live sessions only: a revoked row must not become verified.
    """
    token_hash = hash_session_token(token)
    if not token_hash:
        return False
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute(
                "UPDATE sessions SET last_verified_at = %s WHERE session_token = %s "
                "AND revoked_at IS NULL",
                (datetime.now(timezone.utc), token_hash),
            )
            return cursor.rowcount > 0
    except mysql.connector.Error as err:
        log_error("Could not mark session verified", exc=err)
        return False
def get_session_auth_state(token: str) -> Optional[dict]:
    """(`last_verified_at`, `scope`) for a live session — everything the step-up gate needs in one
    read. None when the token names no live session.
    """
    token_hash = hash_session_token(token)
    if not token_hash:
        return None
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                "SELECT user_id, last_verified_at, scope FROM sessions "
                "WHERE session_token = %s AND revoked_at IS NULL AND expires_at > %s",
                (token_hash, datetime.now(timezone.utc)),
            )
            return cursor.fetchone()
    except mysql.connector.Error as err:
        log_error("Could not read session auth state", exc=err)
        return None
def release_enrollment_scope(token: str) -> bool:
    """Promote an `enroll`-held session to a full one — the account just enrolled a strong factor,
    so the hold that forced it here is over (2c.1, issue #905).

    Conditional on the CURRENT scope in the same statement: a `full`, `recovery` or `extension`
    session enrolling a factor must not be widened by this, and two concurrent enrolments cannot
    both promote. Returns False for the ordinary case where nothing was held — not an error.
    """
    token_hash = hash_session_token(token)
    if not token_hash:
        return False
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute(
                "UPDATE sessions SET scope = %s WHERE session_token = %s AND scope = %s",
                (SESSION_SCOPE_FULL, token_hash, SESSION_SCOPE_ENROLL),
            )
            return cursor.rowcount > 0
    except mysql.connector.Error as err:
        log_error("Could not release enrollment scope", exc=err)
        return False
def set_session_scope(token: str, scope: str) -> bool:
    """Set a session's scope outright (issue #905 / #1026).

    Unlike `release_enrollment_scope` this does not check the scope it is replacing, so it can widen a
    session as easily as narrow one. False when the token does not hash or no row matched.
    """
    token_hash = hash_session_token(token)
    if not token_hash:
        return False
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute("UPDATE sessions SET scope = %s WHERE session_token = %s", (scope, token_hash))
            return cursor.rowcount > 0
    except mysql.connector.Error as err:
        log_error("Could not set session scope", exc=err)
        return False
def get_app_credential(name: str) -> Optional[str]:
    """The stored value for `name`, or None when unset/unreadable. A DB problem returns None so the
    caller falls back to its env seed rather than losing the credential entirely.
    """
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute("SELECT value FROM app_credentials WHERE name=%s", (name,))
            row = cursor.fetchone()
            value = (row or {}).get("value")
            return str(value) if value else None
    except mysql.connector.Error as err:
        log_warning(f"Could not read app credential {name}", exc=err)
        return None
def set_app_credential(name: str, value: Optional[str], note: Optional[str] = None) -> bool:
    """Upsert a named app credential. Returns True when it was stored."""
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute(
                "INSERT INTO app_credentials (name, value, note) VALUES (%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE value=VALUES(value), note=VALUES(note)",
                (name, value, note))
            return True
    except mysql.connector.Error as err:
        log_error(f"Could not store app credential {name}", exc=err)
        return False
def get_app_credential_updated_at(name: str) -> Optional[datetime]:
    """When `name` was last written, or None when it has never been stored here."""
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute("SELECT updated_at FROM app_credentials WHERE name=%s", (name,))
            row = cursor.fetchone()
            return (row or {}).get("updated_at")
    except mysql.connector.Error as err:
        log_warning(f"Could not read app credential timestamp for {name}", exc=err)
        return None


def _credential_id_hash(credential_id: Optional[str]) -> Optional[str]:
    """SHA-256 of a base64url credential id — what carries the UNIQUE index and every lookup.

    A credential id is public (the browser hands it to any site that asks), so this is a length
    normaliser, not a secret-protection measure: raw ids run past what MySQL will index.
    """
    if not credential_id:
        return None
    return hashlib.sha256(credential_id.encode("utf-8")).hexdigest()
def add_passkey_factor(user_id: int, credential_id: str, public_key: str, sign_count: int = 0,
                       label: Optional[str] = None, transports: Optional[str] = None) -> Optional[int]:
    """Store a verified passkey. Confirmed on insert — a registration response only reaches here
    after `verify_registration_response` accepted it, so there is no unproven state to hold.
    """
    try:
        with db_cursor(commit=True) as cursor:
            now = datetime.now(timezone.utc)
            cursor.execute(
                """INSERT INTO user_auth_factors
                   (user_id, kind, label, credential_id, credential_id_hash, public_key, sign_count,
                    transports, confirmed_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (user_id, AUTH_FACTOR_PASSKEY, (label or "Passkey")[:120], credential_id,
                 _credential_id_hash(credential_id), public_key, int(sign_count),
                 (transports or None), now),
            )
            return cursor.lastrowid
    except mysql.connector.Error as err:
        if err.errno == errorcode.ER_DUP_ENTRY:
            log_warning("Passkey already registered", user_id=user_id)
            return None
        log_error("Could not store passkey", exc=err, user_id=user_id)
        return None
def get_passkey_by_credential_id(credential_id: str) -> Optional[dict]:
    """The stored passkey for a credential id, with the user it belongs to. This is how a
    discoverable-credential login resolves WHO is signing in — the assertion names the credential,
    not the account.
    """
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                """SELECT id, user_id, credential_id, public_key, sign_count, label
                   FROM user_auth_factors
                   WHERE credential_id_hash = %s AND kind = %s AND confirmed_at IS NOT NULL""",
                (_credential_id_hash(credential_id), AUTH_FACTOR_PASSKEY),
            )
            return cursor.fetchone()
    except mysql.connector.Error as err:
        log_error("Could not look up passkey", exc=err)
        return None


def create_session(user_id: int, user_agent: Optional[str] = None,
                   ip: Optional[str] = None, label: Optional[str] = None,
                   scope: str = SESSION_SCOPE_FULL, verified: bool = False,
                   ttl_hours: Optional[int] = None, token_prefix: str = "") -> Optional[str]:
    """Mint a session and return the token to the CALLER ONLY — the row stores its SHA-256.

    Since #745 (2b) `sessions.session_token` holds the hash, so a DB dump hands over no live
    session. The device facts (user agent, pseudonymised IP, label) are what make per-device
    revocation possible on the account page.

    `verified=True` stamps the session as having proven a strong factor AT MINT TIME (2c) — a
    passkey login or PIN+TOTP. It is deliberately not the default: an email-PIN login and a
    recovery-code login both mint a session that cannot yet touch LinkedIn credentials.

    `ttl_hours` overrides the idle window for sessions that are NOT idle-driven (issue #1026). A
    headless agent runs on a schedule — a weekly one would find a 24h session dead every single
    run — so its row gets an explicit, longer life. It is still an ordinary revocable row on the
    Security card, so a long TTL is not a one-way door.

    `token_prefix` is prepended to the random part (`lem_mcp_` for an MCP token), so a leaked token
    is recognisable. The stored hash covers the whole string, so resolving it is unchanged.
    """
    hours = ttl_hours if ttl_hours is not None else SESSION_IDLE_HOURS
    try:
        with db_cursor(commit=True) as cursor:
            return _insert_session_row(cursor, user_id, user_agent, ip, label, scope, verified,
                                       hours, token_prefix)
    except mysql.connector.Error as err:
        log_error("Could not create session", exc=err, user_id=user_id)
        return None


def _insert_session_row(cursor: MySQLCursorAbstract, user_id: int, user_agent: Optional[str],
                        ip: Optional[str], label: Optional[str], scope: str, verified: bool,
                        hours: int, token_prefix: str, oauth_grant_id: Optional[int] = None,
                        touch_last_login: bool = True, seconds: Optional[int] = None) -> str:
    """Insert one session row on the caller's cursor and return its token. Raises on a fault.

    `hours` is the row's life, already decided by the caller; `seconds`, when given, replaces it
    (an OAuth access token is capped at its grant's expiry to the second). `oauth_grant_id` marks
    the row as an OAuth access token (#2692), which the PAT readers below exclude. A machine refresh
    is not a login, so the OAuth issuer passes `touch_last_login=False`.
    """
    import secrets
    token = token_prefix + secrets.token_hex(32)
    now = datetime.now(timezone.utc)
    expires_at = now + (timedelta(seconds=seconds) if seconds is not None
                        else timedelta(hours=hours))
    if oauth_grant_id is None:
        cursor.execute(
            "INSERT INTO sessions (session_token, user_id, expires_at, user_agent, ip_hash, "
            "last_seen_at, label, scope, last_verified_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (hash_session_token(token), user_id, expires_at, (user_agent or None),
             hash_client_ip(ip), now, (label or _device_label(user_agent)), scope,
             now if verified else None),
        )
    else:
        cursor.execute(
            "INSERT INTO sessions (session_token, user_id, expires_at, user_agent, ip_hash, "
            "last_seen_at, label, scope, last_verified_at, oauth_grant_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (hash_session_token(token), user_id, expires_at, (user_agent or None),
             hash_client_ip(ip), now, (label or _device_label(user_agent)), scope,
             now if verified else None, int(oauth_grant_id)),
        )
    if touch_last_login:
        cursor.execute(
            "UPDATE users SET last_login = %s WHERE id = %s",
            (now, user_id),
        )
    return token
def _device_label(user_agent: Optional[str]) -> str:
    """A short, human-readable name for a session row ("Chrome on macOS"). Best effort: the account
    page has to show the user something they can recognise before they revoke it.
    """
    if not user_agent:
        return "Unknown device"
    ua = user_agent.lower()
    browser = next((name for token, name in (
        ("edg/", "Edge"), ("opr/", "Opera"), ("chrome", "Chrome"), ("firefox", "Firefox"),
        ("safari", "Safari")) if token in ua), "Browser")
    platform = next((name for token, name in (
        ("iphone", "iPhone"), ("ipad", "iPad"), ("android", "Android"), ("mac os", "macOS"),
        ("macintosh", "macOS"), ("windows", "Windows"), ("linux", "Linux")) if token in ua),
        "unknown OS")
    return f"{browser} on {platform}"
def get_session_user_id(token: str) -> Optional[int]:
    """The user behind a live session token, or None. Thin wrapper over `resolve_session` so there
    stays exactly ONE place that validates a token and slides its expiry.
    """
    resolved = resolve_session(token)
    return resolved["user_id"] if resolved else None
def list_user_sessions(user_id: int, current_token: Optional[str] = None) -> list[dict]:
    """Live sessions for the account page. Never returns a token or a hash — the caller gets the
    row id it revokes by, plus enough device detail to recognise it. `is_current` is resolved here
    so the SPA never has to compare tokens.
    """
    current_hash = hash_session_token(current_token)
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                "SELECT id, session_token, label, user_agent, created_at, last_seen_at, expires_at, scope "
                "FROM sessions WHERE user_id = %s AND revoked_at IS NULL AND expires_at > %s "
                "AND oauth_grant_id IS NULL "
                "ORDER BY COALESCE(last_seen_at, created_at) DESC",
                (user_id, datetime.now(timezone.utc)),
            )
            sessions = []
            for row in cursor.fetchall():
                sessions.append({
                    "id": row["id"],
                    "label": row.get("label") or _device_label(row.get("user_agent")),
                    "created_at": row.get("created_at"),
                    "last_seen_at": row.get("last_seen_at"),
                    "expires_at": row.get("expires_at"),
                    "is_current": bool(current_hash) and row.get("session_token") == current_hash,
                    "scope": row.get("scope") or SESSION_SCOPE_FULL,
                })
            return sessions
    except mysql.connector.Error as err:
        log_error("Could not list sessions", exc=err, user_id=user_id)
        return []



# --- MCP token management (epic #2682, `docs/agent-mcp-plan.md` §3.5) --------------------------
#
# Every reader below answers None (or raises), never `[]` or 0, on a fault. Each feeds a decision a
# person acts on: a token cap that read 0 on a fault would let an eleventh mint through, and an empty
# "connected agents" list reads as "nothing can reach my account".


def _scope_params(scopes: "frozenset[str] | tuple[str, ...] | set[str]") -> tuple[str, tuple]:
    """`(placeholders, values)` for an `IN (...)` over a non-empty scope set, in a stable order."""
    ordered = tuple(sorted({str(s) for s in scopes}))
    if not ordered:
        raise ValueError("at least one scope is required")
    return ", ".join(["%s"] * len(ordered)), ordered


def _like_prefix(prefix: str) -> str:
    r"""A LIKE pattern matching `prefix` literally: `mcp_` must not read `_` as "any character"."""
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "%"


def count_active_sessions(user_id: int, scopes: "frozenset[str] | tuple[str, ...]") -> Optional[int]:
    """How many live (unrevoked, unexpired) sessions this user holds in `scopes`.

    Returns:
        The count, or None when it could not be read.
    """
    placeholders, values = _scope_params(scopes)
    try:
        with db_cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM sessions WHERE user_id = %s AND scope IN ({placeholders}) "
                "AND revoked_at IS NULL AND expires_at > %s AND oauth_grant_id IS NULL",
                (user_id, *values, datetime.now(timezone.utc)),
            )
            row = cursor.fetchone()
            return int(row[0]) if row else 0
    except mysql.connector.Error as err:
        log_error("Could not count active sessions", exc=err, user_id=user_id)
        return None


def get_owned_session(user_id: int, session_id: int,
                      scopes: "frozenset[str] | tuple[str, ...]") -> Optional[dict]:
    """The caller's own LIVE session `session_id`, when its scope is one of `scopes`.

    Scoped by `user_id` in SQL, so another account's session id is indistinguishable from one that
    does not exist.

    Returns:
        `{id, label, scope, created_at, expires_at}`, or None when no such live session is owned.

    Raises:
        SessionStoreUnavailable: The lookup did not run.
    """
    placeholders, values = _scope_params(scopes)
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                "SELECT id, label, scope, created_at, expires_at FROM sessions "
                f"WHERE id = %s AND user_id = %s AND scope IN ({placeholders}) "
                "AND revoked_at IS NULL AND expires_at > %s AND oauth_grant_id IS NULL",
                (int(session_id), user_id, *values, datetime.now(timezone.utc)),
            )
            return cursor.fetchone()
    except mysql.connector.Error as err:
        log_error("Could not read an owned session", exc=err, user_id=user_id)
        raise SessionStoreUnavailable() from err


def list_sessions_by_scope(user_id: int, scopes: "frozenset[str] | tuple[str, ...]",
                           limit: int = 50) -> Optional[list[dict]]:
    """This user's sessions in `scopes`: every LIVE row first, then recent dead ones up to `limit`.

    Live-first in SQL, so a live token can never be pushed off the list by a pile of revoked or
    expired ones, whatever `limit` is. Newest first within each group. Never returns a token or a
    hash. `revoked_at` and `expires_at` are what lets the SPA grey out a dead row rather than hide it.

    Returns:
        Rows of `{id, label, scope, created_at, last_seen_at, expires_at, revoked_at}`, or None
        when the read failed.
    """
    placeholders, values = _scope_params(scopes)
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                "SELECT id, label, scope, created_at, last_seen_at, expires_at, revoked_at "
                f"FROM sessions WHERE user_id = %s AND scope IN ({placeholders}) "
                "AND oauth_grant_id IS NULL "
                "ORDER BY (revoked_at IS NULL AND expires_at > %s) DESC, id DESC LIMIT %s",
                (user_id, *values, datetime.now(timezone.utc), int(limit)),
            )
            return cursor.fetchall() or []
    except mysql.connector.Error as err:
        log_error("Could not list sessions by scope", exc=err, user_id=user_id)
        return None


def list_auth_audit_events(user_id: int, prefix: Optional[str] = None,
                           exclude_prefix: Optional[str] = None,
                           limit: int = 50) -> Optional[list[dict]]:
    """Recent `auth_audit_log` rows for one user, optionally narrowed by event-name prefix.

    `prefix` keeps only events starting with it; `exclude_prefix` drops them (the Security card
    uses that so machine rows cannot push human sign-ins out of its last 20). Both match the prefix
    literally. Never selects `ip_hash`.

    Returns:
        Rows of `{event, success, user_agent, details, created_at}`, or None when the read failed.
    """
    where = ["user_id = %s"]
    params: list = [user_id]
    if prefix:
        where.append("event LIKE %s")
        params.append(_like_prefix(prefix))
    if exclude_prefix:
        where.append("event NOT LIKE %s")
        params.append(_like_prefix(exclude_prefix))
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                "SELECT event, success, user_agent, details, created_at FROM auth_audit_log "
                f"WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT %s",
                (*params, int(limit)),
            )
            return cursor.fetchall() or []
    except mysql.connector.Error as err:
        log_error("Could not list auth audit events", exc=err, user_id=user_id)
        return None


def revoke_session_by_token(token: str) -> Optional[dict]:
    """Revoke the live session behind a presented token, at once — the token-exposure path.

    For a token that turned up somewhere it must never be (an MCP query string), so it is revoked
    whatever its scope. The lookup neither slides the expiry nor touches `last_seen_at`.

    An OAuth access token (#2692) revokes its whole grant, first and in the same transaction, so an
    older access token of the family still revokes the family. An OAuth REFRESH token is matched
    too, and revokes its grant (`session_id` is then None).

    Returns:
        `{user_id, session_id, scope, label}` for the session revoked, or None when the token matched no
        live session or the write failed (logged).
    """
    token_hash = hash_session_token(token)
    if not token_hash:
        return None
    try:
        with db_cursor(dictionary=True, commit=True) as cursor:
            now = datetime.now(timezone.utc)
            cursor.execute(
                "SELECT id, user_id, scope, label, oauth_grant_id FROM sessions "
                "WHERE session_token = %s AND revoked_at IS NULL AND expires_at > %s",
                (token_hash, now),
            )
            row = cursor.fetchone()
            if not row:
                return _revoke_grant_for_refresh_hash(cursor, token_hash, "exposed", now)
            if row.get("oauth_grant_id"):
                revoked = _revoke_oauth_access_row(cursor, row["id"], "id = %s",
                                                   (row["oauth_grant_id"],), "exposed", now)
            else:
                cursor.execute(
                    "UPDATE sessions SET revoked_at = %s WHERE id = %s AND revoked_at IS NULL",
                    (now, row["id"]),
                )
                revoked = bool(cursor.rowcount)
            if not revoked:
                return None
            return {"user_id": row["user_id"], "session_id": row["id"],
                    "scope": row.get("scope") or SESSION_SCOPE_FULL, "label": row.get("label")}
    except mysql.connector.Error as err:
        log_error("Could not revoke an exposed session", exc=err)
        return None


def revoke_sessions_by_scope(scopes: "frozenset[str] | tuple[str, ...]", reason: str,
                             event: AuthAuditEvent = AuthAuditEvent.MCP_SESSIONS_REVOKED
                             ) -> Optional[int]:
    """Revoke every live session in `scopes`, fleet-wide, writing one audit row per affected user.

    The audit rows commit in the SAME transaction as the revoke, so the record and the change can
    never disagree. This is the rollback's "revoke all" (`scripts/mcp_revoke_all.py`), replacing raw
    SQL that would leave no trail.

    Every OAuth grant in `scopes` is revoked too (#2692), first, whether or not its access token is
    still live: an idle connector holds only an expired access row, and must not refresh its way
    past a "revoke all". Each user's audit row counts the grants it revoked, and its `revoked`
    count, like the returned total, includes the live access rows revoked through those grants.

    Args:
        scopes: The session scopes to revoke.
        reason: Why, kept in each audit row's `details` (truncated to 64 characters).
        event: The audit event to write per user.

    Returns:
        How many sessions were revoked, or None when the transaction failed (nothing changed).
    """
    placeholders, values = _scope_params(scopes)
    now = datetime.now(timezone.utc)
    try:
        with db_cursor(dictionary=True, commit=True) as cursor:
            # Grants FIRST (the lock order every revoke keeps), counting their live access rows:
            # the sessions count below runs after them and no longer sees those rows.
            grants = _revoke_grants(cursor, f"scope IN ({placeholders})", values, "revoke_all",
                                    now, count_live_sessions=True)
            grants_per_user: dict[int, int] = {}
            sessions_per_user: dict[int, int] = {}
            for grant in grants:
                uid = grant["user_id"]
                grants_per_user[uid] = grants_per_user.get(uid, 0) + 1
                sessions_per_user[uid] = (sessions_per_user.get(uid, 0)
                                          + int(grant.get("live_sessions") or 0))
            # A locking read, so it counts exactly the rows the UPDATE below changes.
            cursor.execute(
                "SELECT user_id, COUNT(*) AS n FROM sessions "
                f"WHERE scope IN ({placeholders}) AND revoked_at IS NULL AND expires_at > %s "
                "GROUP BY user_id FOR UPDATE",
                (*values, now),
            )
            per_user = cursor.fetchall() or []
            if not per_user and not grants:
                return 0
            if per_user:
                cursor.execute(
                    f"UPDATE sessions SET revoked_at = %s WHERE scope IN ({placeholders}) "
                    "AND revoked_at IS NULL AND expires_at > %s",
                    (now, *values, now),
                )
            for row in per_user:
                uid = row["user_id"]
                sessions_per_user[uid] = sessions_per_user.get(uid, 0) + int(row["n"])
            total = sum(sessions_per_user.values())
            for uid in sorted(set(sessions_per_user) | set(grants_per_user)):
                details = {"reason": (reason or "")[:64], "revoked": sessions_per_user.get(uid, 0),
                           "scopes": list(values)}
                if uid in grants_per_user:
                    details["oauth_grants_revoked"] = grants_per_user[uid]
                insert_auth_event_row(cursor, event, user_id=uid, details=details)
            return total
    except mysql.connector.Error as err:
        log_error("Could not revoke sessions by scope", exc=err)
        return None



class SessionCapReached(Exception):
    """`create_session_within_cap` found the account already at its cap; nothing was inserted."""


def create_session_within_cap(user_id: int, scopes: "frozenset[str] | tuple[str, ...]", cap: int,
                              scope: str, user_agent: Optional[str] = None,
                              ip: Optional[str] = None, label: Optional[str] = None,
                              ttl_hours: Optional[int] = None,
                              token_prefix: str = "") -> tuple[Optional[str], Optional[int]]:
    """Mint a session only while the user holds fewer than `cap` live sessions in `scopes`.

    The count and the insert run in ONE transaction that first takes the user's row lock
    (`SELECT ... FOR UPDATE` on `users`). A second concurrent mint for the same account waits on
    that lock and then counts the first one's row, so two mints cannot both pass the cap. Mints
    for different accounts never wait on each other.

    Returns:
        `(token, session_id)` on success, or `(None, None)` when the transaction failed (logged;
        nothing was inserted).

    Raises:
        SessionCapReached: The account is already at `cap`; nothing was inserted.
    """
    placeholders, values = _scope_params(scopes)
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute("SELECT id FROM users WHERE id = %s FOR UPDATE", (user_id,))
            if cursor.fetchone() is None:
                log_warning("Session mint refused: no such user", user_id=user_id)
                return None, None
            cursor.execute(
                f"SELECT COUNT(*) FROM sessions WHERE user_id = %s AND scope IN ({placeholders}) "
                "AND revoked_at IS NULL AND expires_at > %s AND oauth_grant_id IS NULL",
                (user_id, *values, datetime.now(timezone.utc)),
            )
            row = cursor.fetchone()
            live = int((row[0] if not isinstance(row, dict) else next(iter(row.values())))
                       if row else 0)
            if live >= cap:
                raise SessionCapReached()
            token = _insert_session_row(
                cursor, user_id, user_agent, ip, label, scope, False,
                ttl_hours if ttl_hours is not None else SESSION_IDLE_HOURS, token_prefix)
            return token, cursor.lastrowid
    except mysql.connector.Error as err:
        log_error("Could not create a capped session", exc=err, user_id=user_id)
        return None, None
