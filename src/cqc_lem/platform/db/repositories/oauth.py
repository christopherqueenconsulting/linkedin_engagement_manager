"""Every SQL statement behind the MCP OAuth 2.1 authorization server (issue #2692).

`api/oauth/` is the protocol surface; this module is its storage. `cqc_lem.utilities.db` re-exports
every public name below, so importers keep using the facade, and tests patch a name where it LIVES.

Four tables (`V20261202185526__add_mcp_oauth_tables.sql`): registered public clients, one grant per
consent, its rotating refresh tokens, and one authorization request per `/authorize`. An access token
is an ordinary `sessions` row (scope `mcp` / `mcp_outreach`) carrying `oauth_grant_id`, so the MCP
gate, the scope surfaces, the budgets and the kill switch apply to it unchanged.

Rules every function here keeps:

* Every SQL time comparison takes a Python `datetime.now(timezone.utc)` parameter, never `NOW()`.
* Codes and tokens are stored only as `hash_session_token` digests; nothing here logs one.
* A grant is live iff `revoked_at IS NULL AND expires_at > now` and its client is enabled. Every
  revocation goes through `auth._revoke_grants`, which revokes the grant's refresh tokens and session
  rows in the same transaction, grant row locked first.
* One lock order: users, authorization request, grants, sessions. Approve locks the users row
  exclusively; code exchange and refresh lock it SHARED first (`_share_lock_user`).
* A reader whose empty answer would be read as a fact raises `OAuthStoreUnavailable` instead.
"""

import json
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hmac import compare_digest
from typing import Any, Optional

import mysql.connector
from mysql.connector.abstracts import MySQLCursorAbstract

from cqc_lem.platform.db.connection import db_cursor
from cqc_lem.platform.db.enums import AuthAuditEvent
from cqc_lem.platform.db.repositories.auth import (
    SESSION_SCOPE_MCP,
    SESSION_SCOPE_MCP_OUTREACH,
    _insert_session_row,
    _revoke_grants,
    insert_auth_event_row,
)
from cqc_lem.utilities.crypto import hash_session_token
from cqc_lem.utilities.logger import log_error, log_info

# Both start with `MCP_TOKEN_PREFIX` ("lem_mcp_"), so every scanner and leak path already matches them.
OAUTH_ACCESS_PREFIX = "lem_mcp_at_"
OAUTH_REFRESH_PREFIX = "lem_mcp_rt_"
OAUTH_CLIENT_ID_PREFIX = "lem_mcpc_"

OAUTH_ACCESS_TTL_SECONDS = 3600
OAUTH_CODE_TTL_SECONDS = 60
OAUTH_REQUEST_TTL_SECONDS = 600
OAUTH_CLIENT_CAP = 5000
OAUTH_GRANT_CAP = 10
# A never-granted client this young is never evicted at the cap: it may be mid-consent right now.
OAUTH_EVICT_MIN_AGE = timedelta(hours=1)
# A refresh token presented again within this window, when it is the immediately previous one, is
# most likely a lost response. The family is revoked either way; only the alarm level drops.
OAUTH_REFRESH_GRACE_SECONDS = 30

REQUEST_PENDING = "pending"
REQUEST_APPROVED = "approved"
REQUEST_DENIED = "denied"
REQUEST_EXCHANGED = "exchanged"


class OAuthStoreUnavailable(Exception):
    """A read or write did not run, so nothing is known. The caller answers 503, never "not found"."""


class OAuthClientCapReached(Exception):
    """Registration is at `OAUTH_CLIENT_CAP` and no never-granted client could be evicted."""


class OAuthGrantCapReached(Exception):
    """The user already holds `OAUTH_GRANT_CAP` live grants; nothing was written.

    Attributes:
        live_grants: The user's live grants, so the consent page can offer to revoke one.
    """

    def __init__(self, live_grants: list[dict]) -> None:
        """Carry the live grants out of the rolled-back transaction."""
        super().__init__("grant cap reached")
        self.live_grants = live_grants


def _utc(value: Any) -> Optional[datetime]:
    """A stored DATETIME (naive UTC) as an aware UTC datetime; None passes through."""
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _json_list(raw: Any) -> list:
    """A JSON column as a Python list, whatever shape the driver handed back."""
    if isinstance(raw, list):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except ValueError:
            return []
        return value if isinstance(value, list) else []
    return []


def _same(stored: Any, presented: str) -> bool:
    """Constant-time string equality. Bytes, because `compare_digest` refuses non-ASCII `str`."""
    return compare_digest(str(stored).encode("utf-8"), str(presented).encode("utf-8"))


def scope_set(scope: str) -> frozenset[str]:
    """The scopes a grant of `scope` covers: `mcp_outreach` implies `mcp`."""
    if scope == SESSION_SCOPE_MCP_OUTREACH:
        return frozenset({SESSION_SCOPE_MCP, SESSION_SCOPE_MCP_OUTREACH})
    return frozenset({SESSION_SCOPE_MCP})


def scope_string(scope: str) -> str:
    """The space-separated `scope` a token response carries for a grant of `scope`."""
    return "mcp mcp_outreach" if scope == SESSION_SCOPE_MCP_OUTREACH else "mcp"


# --- clients ---------------------------------------------------------------------------------------


def register_oauth_client(client_name: Optional[str], redirect_uris: list[str],
                          grant_types: list[str], ip_hash: Optional[str],
                          user_agent: Optional[str], cap: int = OAUTH_CLIENT_CAP) -> dict:
    """Store one public client and return its row. The cap evicts a never-granted client first.

    At the cap, the oldest client that never received a grant and is over an hour old is deleted to
    make room; registration flooding can therefore never touch a client a user actually approved.

    Returns:
        `{client_id, client_id_issued_at}`.

    Raises:
        OAuthClientCapReached: At the cap with nothing evictable.
        OAuthStoreUnavailable: The write did not run.
    """
    now = datetime.now(timezone.utc)
    client_id = OAUTH_CLIENT_ID_PREFIX + secrets.token_hex(16)
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute("SELECT COUNT(*) FROM oauth_clients")
            row = cursor.fetchone()
            count = int(row[0]) if row else 0
            if count >= cap:
                cursor.execute(
                    "DELETE FROM oauth_clients WHERE ever_granted = 0 AND created_at < %s "
                    "ORDER BY id LIMIT 1",
                    (now - OAUTH_EVICT_MIN_AGE,),
                )
                if not cursor.rowcount:
                    raise OAuthClientCapReached()
            cursor.execute(
                "INSERT INTO oauth_clients (client_id, client_name, redirect_uris, grant_types, "
                "token_endpoint_auth_method, registered_ip_hash, registered_user_agent, "
                "created_at) VALUES (%s, %s, %s, %s, 'none', %s, %s, %s)",
                (client_id, client_name, json.dumps(list(redirect_uris)),
                 json.dumps(list(grant_types)), ip_hash, (user_agent or None) and user_agent[:255],
                 now),
            )
    except mysql.connector.Error as err:
        log_error("Could not register an OAuth client", exc=err)
        raise OAuthStoreUnavailable() from err
    return {"client_id": client_id, "client_id_issued_at": int(now.timestamp())}


def get_oauth_client(client_id: str) -> Optional[dict]:
    """The ENABLED client `client_id`, or None when there is no such enabled client.

    Returns:
        `{client_id, client_name, redirect_uris (list), grant_types (list), created_at}` or None.

    Raises:
        OAuthStoreUnavailable: The read did not run.
    """
    if not client_id or len(client_id) > 64:
        return None
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                "SELECT client_id, client_name, redirect_uris, grant_types, created_at "
                "FROM oauth_clients WHERE client_id = %s AND disabled_at IS NULL",
                (client_id,),
            )
            row = cursor.fetchone()
    except mysql.connector.Error as err:
        log_error("Could not read an OAuth client", exc=err)
        raise OAuthStoreUnavailable() from err
    if not row:
        return None
    row = dict(row)
    row["redirect_uris"] = _json_list(row.get("redirect_uris"))
    row["grant_types"] = _json_list(row.get("grant_types"))
    return row


# --- authorization requests ------------------------------------------------------------------------


def create_authorization_request(handle_hash: str, txn_hash: str, client_id: str,
                                 redirect_uri: str, state: Optional[str], code_challenge: str,
                                 resource: str, requested_scope: Optional[str]) -> None:
    """Store one pending authorization request, valid for `OAUTH_REQUEST_TTL_SECONDS`.

    Raises:
        OAuthStoreUnavailable: The write did not run.
    """
    now = datetime.now(timezone.utc)
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute(
                "INSERT INTO oauth_authorization_requests (handle_hash, txn_hash, client_id, "
                "redirect_uri, state, code_challenge, resource, requested_scope, status, "
                "created_at, expires_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (handle_hash, txn_hash, client_id, redirect_uri, state, code_challenge, resource,
                 requested_scope, REQUEST_PENDING, now,
                 now + timedelta(seconds=OAUTH_REQUEST_TTL_SECONDS)),
            )
    except mysql.connector.Error as err:
        log_error("Could not store an OAuth authorization request", exc=err)
        raise OAuthStoreUnavailable() from err


def get_authorization_request(handle_hash: str) -> Optional[dict]:
    """The authorization request behind a consent handle, with its client's name and dates.

    Returns:
        The request row plus `client_name`, `client_registered_at` and `client_disabled`, or None.

    Raises:
        OAuthStoreUnavailable: The read did not run.
    """
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                "SELECT r.id, r.txn_hash, r.client_id, r.redirect_uri, r.state, r.resource, "
                "r.requested_scope, r.status, r.created_at, r.expires_at, "
                "c.client_name, c.created_at AS client_registered_at, "
                "c.disabled_at AS client_disabled_at FROM oauth_authorization_requests r "
                "JOIN oauth_clients c ON c.client_id = r.client_id WHERE r.handle_hash = %s",
                (handle_hash,),
            )
            row = cursor.fetchone()
    except mysql.connector.Error as err:
        log_error("Could not read an OAuth authorization request", exc=err)
        raise OAuthStoreUnavailable() from err
    if not row:
        return None
    row = dict(row)
    row["client_disabled"] = row.pop("client_disabled_at", None) is not None
    return row


def list_live_grants(user_id: int) -> list[dict]:
    """The user's live grants, newest first, for the consent page's supersede and cap notices.

    Raises:
        OAuthStoreUnavailable: The read did not run.
    """
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                "SELECT g.id AS grant_id, g.client_id, g.client_name_at_consent AS client_name, "
                "g.redirect_uri, g.created_at, g.last_used_at FROM oauth_grants g "
                "JOIN oauth_clients c ON c.client_id = g.client_id "
                "WHERE g.user_id = %s AND g.revoked_at IS NULL AND g.expires_at > %s "
                "AND c.disabled_at IS NULL ORDER BY g.id DESC",
                (user_id, datetime.now(timezone.utc)),
            )
            return [dict(r) for r in (cursor.fetchall() or [])]
    except mysql.connector.Error as err:
        log_error("Could not list live OAuth grants", exc=err, user_id=user_id)
        raise OAuthStoreUnavailable() from err


def deny_authorization_request(handle_hash: str, user_id: int) -> Optional[dict]:
    """Move a pending, unexpired request to `denied` and audit it, atomically.

    Returns:
        `{client_id, redirect_uri, state}` of the denied request, or None when it was not pending.

    Raises:
        OAuthStoreUnavailable: The write did not run.
    """
    now = datetime.now(timezone.utc)
    try:
        with db_cursor(dictionary=True, commit=True) as cursor:
            cursor.execute(
                "UPDATE oauth_authorization_requests SET status = %s, decided_at = %s, "
                "user_id = %s WHERE handle_hash = %s AND status = %s AND expires_at > %s",
                (REQUEST_DENIED, now, user_id, handle_hash, REQUEST_PENDING, now),
            )
            if not cursor.rowcount:
                return None
            cursor.execute(
                "SELECT client_id, redirect_uri, state FROM oauth_authorization_requests "
                "WHERE handle_hash = %s",
                (handle_hash,),
            )
            row = dict(cursor.fetchone() or {})
            return row or None
    except mysql.connector.Error as err:
        log_error("Could not deny an OAuth authorization request", exc=err, user_id=user_id)
        raise OAuthStoreUnavailable() from err


@dataclass
class ApprovedGrant:
    """What an approval wrote: the code goes back to the client, the rest to the audit and email."""

    grant_id: int
    client_id: str
    redirect_uri: str
    state: Optional[str]
    scope: str
    superseded_grant_ids: list[int] = field(default_factory=list)


def approve_authorization_request(handle_hash: str, user_id: int, scope: str, ttl_days: int,
                                  code_hash: str, audit_details: dict,
                                  grant_cap: int = OAUTH_GRANT_CAP) -> Optional[ApprovedGrant]:
    """Approve a pending request: supersede, cap, insert the grant and attach the code, in ONE txn.

    The user's row is locked first, so two concurrent approvals for one account serialise and the
    cap holds. A live grant of this user for the same `client_id` OR the same exact `redirect_uri`
    is revoked (`superseded`) first. The code (stored hashed) is valid `OAUTH_CODE_TTL_SECONDS`.

    Args:
        handle_hash: The consent handle's digest.
        user_id: The approving account.
        scope: `mcp` or `mcp_outreach`, as the user chose at consent.
        ttl_days: The grant's fixed life.
        code_hash: The digest of the code the caller generated.
        audit_details: Extra `mcp_oauth_granted` details (destination, redirect host, ttl).
        grant_cap: Live grants allowed per account.

    Returns:
        The approved grant, or None when the request was not pending, has expired, or its client is
        disabled (nothing was written).

    Raises:
        OAuthGrantCapReached: The account is at the cap after superseding; nothing was written.
        OAuthStoreUnavailable: The transaction did not run.
    """
    now = datetime.now(timezone.utc)
    try:
        with db_cursor(dictionary=True, commit=True) as cursor:
            cursor.execute("SELECT id FROM users WHERE id = %s FOR UPDATE", (user_id,))
            if cursor.fetchone() is None:
                return None
            cursor.execute(
                "SELECT r.id, r.client_id, r.redirect_uri, r.state, r.resource, c.client_name "
                "FROM oauth_authorization_requests r JOIN oauth_clients c "
                "ON c.client_id = r.client_id WHERE r.handle_hash = %s AND r.status = %s "
                # `OF r`: the client row is NOT locked here. A refresh locks grant then client, so
                # locking the client before the grants below would invert that order.
                "AND r.expires_at > %s AND c.disabled_at IS NULL FOR UPDATE OF r",
                (handle_hash, REQUEST_PENDING, now),
            )
            request = cursor.fetchone()
            if not request:
                return None
            request = dict(request)
            superseded = _revoke_grants(
                cursor, "user_id = %s AND (client_id = %s OR redirect_uri = %s)",
                (user_id, request["client_id"], request["redirect_uri"]), "superseded", now)
            cursor.execute(
                "SELECT g.id AS grant_id, g.client_id, g.client_name_at_consent AS client_name, "
                "g.redirect_uri, g.created_at, g.last_used_at FROM oauth_grants g "
                "WHERE g.user_id = %s AND g.revoked_at IS NULL AND g.expires_at > %s "
                "ORDER BY g.id DESC",
                (user_id, now),
            )
            live = [dict(r) for r in (cursor.fetchall() or [])]
            if len(live) >= grant_cap:
                # Raised INSIDE the block: `db_cursor` then never commits, so the supersede above is
                # rolled back with everything else.
                raise OAuthGrantCapReached(live)
            cursor.execute(
                "INSERT INTO oauth_grants (user_id, client_id, scope, resource, redirect_uri, "
                "client_name_at_consent, created_at, expires_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (user_id, request["client_id"], scope, request["resource"],
                 request["redirect_uri"], request.get("client_name"), now,
                 now + timedelta(days=int(ttl_days))),
            )
            grant_id = int(cursor.lastrowid)
            cursor.execute(
                "UPDATE oauth_authorization_requests SET status = %s, decided_at = %s, "
                "user_id = %s, grant_id = %s, code_hash = %s, code_expires_at = %s "
                "WHERE id = %s AND status = %s",
                (REQUEST_APPROVED, now, user_id, grant_id, code_hash,
                 now + timedelta(seconds=OAUTH_CODE_TTL_SECONDS), request["id"], REQUEST_PENDING),
            )
            cursor.execute("UPDATE oauth_clients SET ever_granted = 1 WHERE client_id = %s",
                           (request["client_id"],))
            superseded_ids = [int(g["id"]) for g in superseded]
            insert_auth_event_row(cursor, AuthAuditEvent.MCP_OAUTH_GRANTED, user_id=user_id,
                                  details={"grant_id": grant_id, "client_id": request["client_id"],
                                           "scope": scope, "ttl_days": int(ttl_days),
                                           "superseded_grant_id": (superseded_ids[0]
                                                                   if superseded_ids else None),
                                           **audit_details})
            return ApprovedGrant(grant_id=grant_id, client_id=request["client_id"],
                                 redirect_uri=request["redirect_uri"], state=request.get("state"),
                                 scope=scope, superseded_grant_ids=superseded_ids)
    except mysql.connector.Error as err:
        log_error("Could not approve an OAuth authorization request", exc=err, user_id=user_id)
        raise OAuthStoreUnavailable() from err


# --- the token endpoint ----------------------------------------------------------------------------


@dataclass
class TokenOutcome:
    """The result of one token-endpoint exchange.

    `outcome` is `issued`, `invalid_grant`, `invalid_scope`, `code_reused` or `refresh_reused`.
    Tokens are set only when `issued`; the caller puts them in the response body and nowhere else.
    """

    outcome: str
    access_token: Optional[str] = None
    refresh_token: Optional[str] = None
    expires_in: Optional[int] = None
    scope: Optional[str] = None
    grant_id: Optional[int] = None
    user_id: Optional[int] = None
    within_grace: bool = False


def _grant_live(grant: dict, now: datetime) -> bool:
    """Is this locked grant row live (unrevoked, unexpired, client enabled)?"""
    expires = _utc(grant.get("expires_at"))
    return (grant.get("revoked_at") is None and expires is not None and expires > now
            and not grant.get("client_disabled"))


def _share_lock_user(cursor: MySQLCursorAbstract, user_id: Optional[int]) -> None:
    """Take the user's row lock SHARED, before any grant lock. Caller's txn.

    The ONE lock order for OAuth writes is users -> authorization request -> grants -> sessions.
    Approve takes the users row EXCLUSIVE first and then locks every live grant of that user; a
    token issue holds its grant lock while it INSERTs into `sessions`, whose foreign-key check needs
    a shared lock on the same users row. Without this lock taken first, the two wait on each other
    and InnoDB rolls one back (1213, a 503). Shared, so refreshes for one user never wait on each
    other here.
    """
    if user_id is not None:
        cursor.execute("SELECT id FROM users WHERE id = %s FOR SHARE", (int(user_id),))
        cursor.fetchone()


def _lock_grant(cursor: MySQLCursorAbstract, grant_id: int) -> Optional[dict]:
    """Lock and read one grant row with its client's disabled flag."""
    cursor.execute(
        "SELECT g.id, g.user_id, g.client_id, g.scope, g.expires_at, g.revoked_at, "
        "g.current_session_id, g.client_name_at_consent, g.redirect_uri, "
        "(c.disabled_at IS NOT NULL) AS client_disabled FROM oauth_grants g "
        "JOIN oauth_clients c ON c.client_id = g.client_id WHERE g.id = %s FOR UPDATE OF g",
        (grant_id,),
    )
    row = cursor.fetchone()
    return dict(row) if row else None


def _issue_tokens(cursor: MySQLCursorAbstract, grant: dict, now: datetime,
                  label: str) -> TokenOutcome:
    """Insert an access session and a refresh token for a live, locked grant. Caller's txn.

    The access token lives `min(OAUTH_ACCESS_TTL_SECONDS, grant remaining)`, so it can never outlive
    its grant; the refresh token expires with the grant and is never extended.
    """
    grant_expires = _utc(grant["expires_at"])
    remaining = int((grant_expires - now).total_seconds()) if grant_expires else 0
    ttl = max(1, min(OAUTH_ACCESS_TTL_SECONDS, remaining))
    access = _insert_session_row(cursor, int(grant["user_id"]), None, None, label,
                                 grant["scope"], False, 0, OAUTH_ACCESS_PREFIX,
                                 oauth_grant_id=int(grant["id"]), touch_last_login=False,
                                 seconds=ttl)
    session_id = cursor.lastrowid
    refresh = OAUTH_REFRESH_PREFIX + secrets.token_hex(32)
    cursor.execute(
        "INSERT INTO oauth_refresh_tokens (token_hash, grant_id, created_at, expires_at) "
        "VALUES (%s, %s, %s, %s)",
        (hash_session_token(refresh), int(grant["id"]), now, grant["expires_at"]),
    )
    cursor.execute(
        "UPDATE oauth_grants SET current_session_id = %s, last_used_at = %s WHERE id = %s",
        (session_id, now, int(grant["id"])),
    )
    cursor.execute("UPDATE oauth_clients SET last_used_at = %s WHERE client_id = %s",
                   (now, grant["client_id"]))
    return TokenOutcome("issued", access_token=access, refresh_token=refresh, expires_in=ttl,
                        scope=scope_string(grant["scope"]), grant_id=int(grant["id"]),
                        user_id=int(grant["user_id"]))


def exchange_authorization_code(code_hash: str, client_id: str, redirect_uri: str,
                                challenge_from_verifier: str, label: str) -> TokenOutcome:
    """Exchange an authorization code for tokens: lock, validate, and only then consume.

    A wrong `client_id`, `redirect_uri` or verifier leaves the code untouched, so a party that saw
    the code cannot burn it and make the real exchange read as reuse. A second exchange of a code
    that WAS consumed revokes the grant (`code_reused`).

    Args:
        code_hash: The digest of the presented code.
        client_id: The authenticated client.
        redirect_uri: The `redirect_uri` form field, compared as a string.
        challenge_from_verifier: `b64url(sha256(code_verifier))`, compared in constant time.
        label: The access session's label.

    Raises:
        OAuthStoreUnavailable: The transaction did not run.
    """
    now = datetime.now(timezone.utc)
    try:
        with db_cursor(dictionary=True, commit=True) as cursor:
            # The approving user, read WITHOUT a lock (it never changes once set), so the users row
            # is locked before the request and the grant: `_share_lock_user`.
            cursor.execute("SELECT user_id FROM oauth_authorization_requests WHERE code_hash = %s",
                           (code_hash,))
            owner = cursor.fetchone()
            if not owner:
                return TokenOutcome("invalid_grant")
            _share_lock_user(cursor, owner.get("user_id"))
            cursor.execute(
                "SELECT id, client_id, redirect_uri, code_challenge, status, grant_id, "
                "code_expires_at FROM oauth_authorization_requests WHERE code_hash = %s FOR UPDATE",
                (code_hash,),
            )
            request = cursor.fetchone()
            if not request:
                return TokenOutcome("invalid_grant")
            request = dict(request)
            if request["status"] == REQUEST_EXCHANGED:
                revoked = _revoke_grants(cursor, "id = %s", (request["grant_id"],), "code_reused",
                                         now)
                user_id = int(revoked[0]["user_id"]) if revoked else None
                insert_auth_event_row(cursor, AuthAuditEvent.MCP_OAUTH_CODE_REUSED,
                                      user_id=user_id, success=False,
                                      details={"grant_id": request["grant_id"],
                                               "client_id": request["client_id"]})
                return TokenOutcome("code_reused", grant_id=request["grant_id"], user_id=user_id)
            code_expires = _utc(request.get("code_expires_at"))
            if (request["status"] != REQUEST_APPROVED or code_expires is None
                    or code_expires <= now):
                return TokenOutcome("invalid_grant")
            if (not _same(request["client_id"], client_id)
                    or not _same(request["redirect_uri"], redirect_uri)
                    or not _same(request["code_challenge"], challenge_from_verifier)):
                return TokenOutcome("invalid_grant")
            grant = _lock_grant(cursor, int(request["grant_id"]))
            if not grant or not _grant_live(grant, now):
                return TokenOutcome("invalid_grant")
            cursor.execute(
                "UPDATE oauth_authorization_requests SET status = %s, exchanged_at = %s "
                "WHERE id = %s AND status = %s",
                (REQUEST_EXCHANGED, now, request["id"], REQUEST_APPROVED),
            )
            if not cursor.rowcount:
                return TokenOutcome("invalid_grant")
            return _issue_tokens(cursor, grant, now, label)
    except mysql.connector.Error as err:
        log_error("Could not exchange an OAuth authorization code", exc=err)
        raise OAuthStoreUnavailable() from err


def rotate_refresh_token(token_hash: str, client_id: str, requested_scope: Optional[set[str]],
                         label: str) -> TokenOutcome:
    """Rotate a refresh token: lock grant then token, check, and issue a new pair.

    ANY reuse of a used or revoked token revokes the whole grant (`refresh_reused`); `within_grace`
    marks the likely-lost-response case (the immediately previous token, superseded at most
    `OAUTH_REFRESH_GRACE_SECONDS` ago), which the caller logs at INFO with no email.

    The current-session backstop: a grant whose current access row is missing or revoked is revoked
    (`session_revoked`). Eager revocation makes that unreachable in normal operation.

    Args:
        token_hash: The digest of the presented refresh token.
        client_id: The authenticated client.
        requested_scope: The `scope` form field as a set, or None when absent.
        label: The new access session's label.

    Raises:
        OAuthStoreUnavailable: The transaction did not run.
    """
    now = datetime.now(timezone.utc)
    try:
        with db_cursor(dictionary=True, commit=True) as cursor:
            # The grant's owner, read WITHOUT a lock (it never changes), so the users row is locked
            # before the grant: `_share_lock_user`.
            cursor.execute(
                "SELECT t.grant_id, g.user_id FROM oauth_refresh_tokens t "
                "JOIN oauth_grants g ON g.id = t.grant_id WHERE t.token_hash = %s",
                (token_hash,),
            )
            found = cursor.fetchone()
            if not found:
                return TokenOutcome("invalid_grant")
            _share_lock_user(cursor, found.get("user_id"))
            grant = _lock_grant(cursor, int(found["grant_id"]))
            cursor.execute(
                "SELECT id, grant_id, expires_at, used_at, revoked_at FROM oauth_refresh_tokens "
                "WHERE token_hash = %s FOR UPDATE",
                (token_hash,),
            )
            token = cursor.fetchone()
            if not grant or not token:
                return TokenOutcome("invalid_grant")
            token = dict(token)
            if not _same(grant["client_id"], client_id):
                return TokenOutcome("invalid_grant")
            if not _grant_live(grant, now):
                return TokenOutcome("invalid_grant")
            if token.get("used_at") is not None or token.get("revoked_at") is not None:
                return _refresh_reused(cursor, grant, token, now)
            token_expires = _utc(token.get("expires_at"))
            if token_expires is None or token_expires <= now:
                return TokenOutcome("invalid_grant")
            if not _current_session_live(cursor, grant):
                _revoke_grants(cursor, "id = %s", (grant["id"],), "session_revoked", now)
                return TokenOutcome("invalid_grant", grant_id=int(grant["id"]))
            if requested_scope is not None and not requested_scope <= scope_set(grant["scope"]):
                return TokenOutcome("invalid_scope")
            cursor.execute("UPDATE oauth_refresh_tokens SET used_at = %s WHERE id = %s",
                           (now, token["id"]))
            issued = _issue_tokens(cursor, grant, now, label)
            cursor.execute(
                "DELETE FROM sessions WHERE oauth_grant_id = %s AND expires_at < %s AND id <> %s",
                (int(grant["id"]), now - timedelta(days=1), int(grant.get("current_session_id") or 0)),
            )
            return issued
    except mysql.connector.Error as err:
        log_error("Could not rotate an OAuth refresh token", exc=err)
        raise OAuthStoreUnavailable() from err


def _current_session_live(cursor: MySQLCursorAbstract, grant: dict) -> bool:
    """The backstop: does the grant's current access row still exist unrevoked?"""
    session_id = grant.get("current_session_id")
    if not session_id:
        return False
    cursor.execute("SELECT revoked_at FROM sessions WHERE id = %s", (int(session_id),))
    row = cursor.fetchone()
    return bool(row) and row.get("revoked_at") is None


def _refresh_reused(cursor: MySQLCursorAbstract, grant: dict, token: dict,
                    now: datetime) -> TokenOutcome:
    """Revoke the family for a reused refresh token and audit it; decide the alarm level."""
    used_at = _utc(token.get("used_at"))
    cursor.execute("SELECT COUNT(*) AS n FROM oauth_refresh_tokens WHERE grant_id = %s AND id > %s",
                   (int(grant["id"]), int(token["id"])))
    newer = cursor.fetchone() or {}
    within_grace = (used_at is not None and token.get("revoked_at") is None
                    and (now - used_at).total_seconds() <= OAUTH_REFRESH_GRACE_SECONDS
                    and int(newer.get("n") or 0) == 1)
    _revoke_grants(cursor, "id = %s", (grant["id"],), "refresh_reused", now)
    insert_auth_event_row(cursor, AuthAuditEvent.MCP_OAUTH_REFRESH_REUSED,
                          user_id=int(grant["user_id"]), success=False,
                          details={"grant_id": int(grant["id"]), "client_id": grant["client_id"],
                                   "within_grace": within_grace})
    return TokenOutcome("refresh_reused", grant_id=int(grant["id"]), user_id=int(grant["user_id"]),
                        within_grace=within_grace)


# --- revocation and listing ------------------------------------------------------------------------


def revoke_oauth_grant(user_id: Optional[int], grant_id: int, reason: str) -> Optional[dict]:
    """Revoke one grant, scoped to `user_id` when given. Audited in the same transaction.

    Returns:
        `{id, user_id, client_id}` of the revoked grant, or None when no live grant matched.

    Raises:
        OAuthStoreUnavailable: The write did not run.
    """
    now = datetime.now(timezone.utc)
    where, params = ("id = %s", (int(grant_id),))
    if user_id is not None:
        where, params = ("id = %s AND user_id = %s", (int(grant_id), int(user_id)))
    try:
        with db_cursor(dictionary=True, commit=True) as cursor:
            revoked = _revoke_grants(cursor, where, params, reason, now)
    except mysql.connector.Error as err:
        log_error("Could not revoke an OAuth grant", exc=err, user_id=user_id)
        raise OAuthStoreUnavailable() from err
    return revoked[0] if revoked else None


def revoke_grant_by_token(client_id: Optional[str], token: str, reason: str = "client"
                          ) -> Optional[dict]:
    """RFC 7009: revoke the grant behind a refresh token or an OAuth access token.

    Revocation is by possession: an absent `client_id` still revokes; a present one must match the
    grant's client. A PAT, another client's token or an unknown token changes nothing.

    Returns:
        `{id, user_id, client_id}` when a grant was revoked, else None.

    Raises:
        OAuthStoreUnavailable: The write did not run.
    """
    token_hash = hash_session_token(token)
    if not token_hash:
        return None
    now = datetime.now(timezone.utc)
    try:
        with db_cursor(dictionary=True, commit=True) as cursor:
            cursor.execute("SELECT grant_id FROM oauth_refresh_tokens WHERE token_hash = %s",
                           (token_hash,))
            row = cursor.fetchone()
            if not row:
                cursor.execute(
                    "SELECT oauth_grant_id AS grant_id FROM sessions WHERE session_token = %s "
                    "AND oauth_grant_id IS NOT NULL",
                    (token_hash,),
                )
                row = cursor.fetchone()
            if not row or not row.get("grant_id"):
                return None
            grant_id = int(row["grant_id"])
            if client_id is not None:
                cursor.execute("SELECT client_id FROM oauth_grants WHERE id = %s", (grant_id,))
                owner = cursor.fetchone()
                if not owner or not _same(owner["client_id"], client_id):
                    return None
            revoked = _revoke_grants(cursor, "id = %s", (grant_id,), reason, now)
    except mysql.connector.Error as err:
        log_error("Could not revoke an OAuth grant by token", exc=err)
        raise OAuthStoreUnavailable() from err
    return revoked[0] if revoked else None


def list_oauth_grants(user_id: int, limit: int = 50) -> Optional[list[dict]]:
    """The user's grants for the Agents tab: every live one first, then recent dead ones.

    Returns:
        Rows of `{grant_id, client_id, client_name, redirect_uri, scope, created_at, last_used_at,
        expires_at, revoked_at, revoked_reason}`, or None when the read failed (never `[]`).
    """
    try:
        with db_cursor(dictionary=True) as cursor:
            cursor.execute(
                "SELECT id AS grant_id, client_id, client_name_at_consent AS client_name, "
                "redirect_uri, scope, created_at, last_used_at, expires_at, revoked_at, "
                "revoked_reason FROM oauth_grants WHERE user_id = %s "
                "ORDER BY (revoked_at IS NULL AND expires_at > %s) DESC, id DESC LIMIT %s",
                (user_id, datetime.now(timezone.utc), int(limit)),
            )
            return [dict(r) for r in (cursor.fetchall() or [])]
    except mysql.connector.Error as err:
        log_error("Could not list OAuth grants", exc=err, user_id=user_id)
        return None


def oauth_housekeeping() -> Optional[dict[str, int]]:
    """Delete what the OAuth tables no longer need. Idempotent; DB only.

    Deletes: pending/denied requests a day past expiry and approved/exchanged ones a day after their
    decision; never-granted clients 30 days old; clients with no live grant idle 180 days (their
    grants cascade); refresh rows used, revoked or expired over 7 days ago; and `sessions` rows whose
    grant is missing, or was revoked or expired over 7 days ago.

    Returns:
        Rows deleted per set, or None when the transaction failed (logged).
    """
    now = datetime.now(timezone.utc)
    day, week = now - timedelta(days=1), now - timedelta(days=7)
    counts: dict[str, int] = {}
    try:
        with db_cursor(commit=True) as cursor:
            cursor.execute(
                "DELETE FROM oauth_authorization_requests WHERE "
                "(status IN (%s, %s) AND expires_at < %s) OR "
                "(status IN (%s, %s) AND decided_at < %s)",
                (REQUEST_PENDING, REQUEST_DENIED, day, REQUEST_APPROVED, REQUEST_EXCHANGED, day),
            )
            counts["requests"] = cursor.rowcount or 0
            cursor.execute(
                "DELETE FROM sessions WHERE oauth_grant_id IS NOT NULL AND (NOT EXISTS "
                "(SELECT 1 FROM oauth_grants g WHERE g.id = sessions.oauth_grant_id) OR EXISTS "
                "(SELECT 1 FROM oauth_grants g WHERE g.id = sessions.oauth_grant_id AND "
                "(g.revoked_at < %s OR g.expires_at < %s)))",
                (week, week),
            )
            counts["sessions"] = cursor.rowcount or 0
            cursor.execute(
                "DELETE FROM oauth_refresh_tokens WHERE used_at < %s OR revoked_at < %s "
                "OR expires_at < %s",
                (week, week, week),
            )
            counts["refresh_tokens"] = cursor.rowcount or 0
            cursor.execute(
                "DELETE FROM oauth_clients WHERE ever_granted = 0 AND created_at < %s",
                (now - timedelta(days=30),),
            )
            counts["never_granted_clients"] = cursor.rowcount or 0
            cursor.execute(
                "DELETE FROM oauth_clients WHERE COALESCE(last_used_at, created_at) < %s AND "
                "NOT EXISTS (SELECT 1 FROM oauth_grants g WHERE g.client_id = oauth_clients.client_id "
                "AND g.revoked_at IS NULL AND g.expires_at > %s)",
                (now - timedelta(days=180), now),
            )
            counts["idle_clients"] = cursor.rowcount or 0
    except mysql.connector.Error as err:
        log_error("OAuth housekeeping failed", exc=err)
        return None
    log_info("OAuth housekeeping done", **{f"deleted_{k}": v for k, v in counts.items()})
    return counts
