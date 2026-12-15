"""Throttled LinkedIn-session notifications (connect / re-validate).

Used by the login flow (auto-detects a stale session) and by a scheduled task
(emails users with no validated session). Throttled to at most once per
LINKEDIN_SESSION_EMAIL_THROTTLE_DAYS so users aren't spammed every automation cycle.
"""

import os
import time
from datetime import datetime, timedelta
from typing import Optional

from cqc_lem.utilities.db import (
    get_linkedin_session_email_sent_at,
    get_user_email,
    get_user_subscription_info,
    set_linkedin_session_email_sent_at,
)
from cqc_lem.utilities.email import (
    send_connect_linkedin_email,
    send_newsletter_draft_ready_email,
    send_session_revalidation_email,
)
from cqc_lem.utilities.engagement_mode import credential_collection_allowed
from cqc_lem.utilities.logger import log_debug, log_info, log_warning
from cqc_lem.utilities.trial_copy import is_trial_subscription


def _is_trial_account(user_id: int) -> bool:
    """Whether this user's emails get the trial wording (issue #2375); unreadable counts as trial."""
    return is_trial_subscription(get_user_subscription_info(user_id))


def notify_linkedin_session(user_id: int, revalidation: bool = False) -> bool:
    """Email the user to connect (revalidation=False) or reconnect (True) their LinkedIn
    session. Throttled per LINKEDIN_SESSION_EMAIL_THROTTLE_DAYS (default 7). Returns True
    only if an email was actually sent.

    Never sent to a suggest-only account (#2368): it connects by OAuth only, so a prompt to
    connect a session cookie would ask for a credential the API refuses to store.
    """
    if not credential_collection_allowed(user_id):
        log_debug("LinkedIn session email skipped — suggest-only account connects by OAuth only",
                  user_id=user_id)
        return False
    throttle_days = int(os.getenv("LINKEDIN_SESSION_EMAIL_THROTTLE_DAYS", "7"))
    last = get_linkedin_session_email_sent_at(user_id)
    if last and throttle_days > 0:
        try:
            if datetime.now() - last < timedelta(days=throttle_days):
                return False
        except TypeError:
            pass  # unexpected type — fall through and send

    email = get_user_email(user_id)
    if not email:
        return False

    sent = (send_session_revalidation_email(email) if revalidation
            else send_connect_linkedin_email(email, trial=_is_trial_account(user_id)))
    if sent:
        set_linkedin_session_email_sent_at(user_id)
        log_info(f"Sent LinkedIn session {'re-validation' if revalidation else 'connect'} "
                f"email to user_id {user_id}")
    return sent


TOKEN_EXPIRY_EMAIL_KEY = "lem:linkedin_token_expiry_email:{user_id}"


def notify_linkedin_token_expiring(user_id: int, days_remaining: Optional[int] = None,
                                   expires_on: Optional[str] = None) -> bool:
    """Email a user whose LinkedIn authorization is lapsing and could NOT be auto-renewed (issue
    #600). Throttled per-user to LINKEDIN_TOKEN_EMAIL_THROTTLE_DAYS (default 7) through Redis, so
    the daily renewal beat can run every day without spamming. **Fails open**: the reported bug was
    an expiry warning in the SPA with no email behind it, so a Redis outage degrades to at most one
    email a day rather than to silence. Returns True only if an email was actually sent.
    """
    throttle_days = int(os.getenv("LINKEDIN_TOKEN_EMAIL_THROTTLE_DAYS", "7"))
    key = TOKEN_EXPIRY_EMAIL_KEY.format(user_id=user_id)
    claimed_client = None
    if throttle_days > 0:
        try:
            from cqc_lem.utilities.linkedin.rate_limit import shared_redis_client
            client = shared_redis_client()
            if client is not None:
                if not client.set(key, "1", nx=True, ex=throttle_days * 86400):
                    return False
                claimed_client = client
        except Exception as e:
            log_warning("Could not read LinkedIn token email throttle — sending anyway", exc=e,
                        user_id=user_id, action_type="token_expiry")

    sent = False
    try:
        email = get_user_email(user_id)
        if email:
            from cqc_lem.utilities.email import send_linkedin_token_expiring_email
            sent = send_linkedin_token_expiring_email(email, days_remaining, expires_on,
                                                      trial=_is_trial_account(user_id))
        if sent:
            log_info("Sent LinkedIn token-expiring notice", user_id=user_id,
                     action_type="token_expiry")
    except Exception as e:
        log_warning("Could not send LinkedIn token-expiring notice", exc=e, user_id=user_id,
                    action_type="token_expiry")

    if not sent and claimed_client is not None:
        # The slot has to be claimed BEFORE the send (two workers must not both email), but holding
        # it after a send that never happened silences this user for a week — which is the exact
        # bug #600 exists to fix. Release it so tomorrow's pass tries again.
        try:
            claimed_client.delete(key)
        except Exception as e:
            log_warning("Could not release LinkedIn token email throttle after a failed send",
                        exc=e, user_id=user_id, action_type="token_expiry")
    return sent


PROXY_REQUIRED_EMAIL_KEY = "lem:proxy_required_email:{user_id}"
PROXY_UNREADABLE_SEEN_KEY = "lem:proxy_unreadable_first_seen:{user_id}"
#: How long `unreadable` must have persisted before it is emailed: one earlier daily pass, with slack
#: for beat jitter. A transient DB fault reads exactly like a proxy that will not decrypt.
PROXY_UNREADABLE_CONFIRM_SECONDS = 20 * 3600
#: Refreshed on every sighting, so it only lapses once `unreadable` has stopped being seen.
PROXY_UNREADABLE_SEEN_TTL_SECONDS = 14 * 86400


def _proxy_unreadable_persisted(user_id: int) -> bool:
    """Record this `unreadable` sighting; True only once one was first seen a pass or more ago.

    `read_user_proxy` answers `unreadable` for a database fault AND for a saved proxy that will not
    decrypt, and nothing outside it can tell which. Only the decrypt failure persists, so the
    "save your proxy again" email waits for a first-seen marker older than
    `PROXY_UNREADABLE_CONFIRM_SECONDS`. Fails toward NOT emailing: no Redis, or a Redis fault, is
    False — a wrong "save it again" email is worse than one sent a day late.
    """
    try:
        from cqc_lem.utilities.linkedin.rate_limit import shared_redis_client
        client = shared_redis_client()
        if client is None:
            return False
        key = PROXY_UNREADABLE_SEEN_KEY.format(user_id=user_id)
        now = int(time.time())
        client.set(key, str(now), nx=True, ex=PROXY_UNREADABLE_SEEN_TTL_SECONDS)
        client.expire(key, PROXY_UNREADABLE_SEEN_TTL_SECONDS)
        first_seen = client.get(key)
        if first_seen is None:
            return False
        if isinstance(first_seen, bytes):
            first_seen = first_seen.decode()
        return now - int(first_seen) >= PROXY_UNREADABLE_CONFIRM_SECONDS
    except Exception as e:
        log_debug("Proxy-unreadable marker unavailable — not emailing", exc=e, user_id=user_id,
                  action_type="proxy_required")
        return False


def clear_proxy_unreadable_marker(user_id: int) -> None:
    """Forget an `unreadable` sighting once the proxy reads as anything else.

    Without this a DB blip today and another next week would read as one persisting fault.
    """
    try:
        from cqc_lem.utilities.linkedin.rate_limit import shared_redis_client
        client = shared_redis_client()
        if client is not None:
            client.delete(PROXY_UNREADABLE_SEEN_KEY.format(user_id=user_id))
    except Exception as e:
        log_debug("Could not clear proxy-unreadable marker", exc=e, user_id=user_id,
                  action_type="proxy_required")


def notify_proxy_required(user_id: int, state: str) -> bool:
    """Email a user whose LinkedIn browser lanes are blocked because they have no usable proxy.

    The weekly nudge of the per-user proxy plan (PR 4). Throttled per user to
    `PROXY_REQUIRED_EMAIL_THROTTLE_DAYS` (default 7) through a Redis claim taken BEFORE the send, so
    two workers never both email; a send that did not happen releases it so tomorrow's pass tries
    again. A Redis outage fails open to at most one email a day, the same posture as
    `notify_linkedin_token_expiring`: silence is the failure this email exists to prevent.

    Never sent to a suggest-only account: its browser lanes are off for another reason, and the API
    refuses to store a proxy for it. The body carries the provider link and the Settings link only;
    nothing here reads the stored proxy URL.

    Args:
        user_id: The account.
        state: The `proxy.proxy_readiness` answer: `missing`, or `unreadable` (a saved proxy that
            cannot be read), which asks the user to save it again. `unreadable` is also what a DB
            fault reads as, so it is emailed only once it has persisted across daily passes
            (`_proxy_unreadable_persisted`); until then the skip is DEBUG.

    Returns:
        True only if an email was actually sent.
    """
    if not credential_collection_allowed(user_id):
        log_debug("Proxy-required email skipped — suggest-only account", user_id=user_id,
                  action_type="proxy_required")
        return False
    from cqc_lem.utilities.proxy import PROXY_UNREADABLE
    if state == PROXY_UNREADABLE:
        if not _proxy_unreadable_persisted(user_id):
            log_debug("Proxy-required email skipped — unreadable proxy not yet confirmed",
                      user_id=user_id, action_type="proxy_required")
            return False
    else:
        clear_proxy_unreadable_marker(user_id)
    throttle_days = int(os.getenv("PROXY_REQUIRED_EMAIL_THROTTLE_DAYS", "7"))
    key = PROXY_REQUIRED_EMAIL_KEY.format(user_id=user_id)
    claimed_client = None
    if throttle_days > 0:
        try:
            from cqc_lem.utilities.linkedin.rate_limit import shared_redis_client
            client = shared_redis_client()
            if client is not None:
                if not client.set(key, "1", nx=True, ex=throttle_days * 86400):
                    log_debug("Proxy-required email throttled — sent within the week",
                              user_id=user_id, action_type="proxy_required")
                    return False
                claimed_client = client
        except Exception as e:
            log_warning("Could not read proxy-required email throttle — sending anyway", exc=e,
                        user_id=user_id, action_type="proxy_required")

    sent = False
    try:
        email = get_user_email(user_id)
        if email:
            from cqc_lem.utilities.email import send_proxy_required_email
            from cqc_lem.utilities.proxy_settings import proxy_provider_name, proxy_signup_url
            sent = send_proxy_required_email(email, proxy_signup_url(), proxy_provider_name(),
                                             unreadable=(state == PROXY_UNREADABLE))
        if sent:
            log_info("Sent proxy-required notice", user_id=user_id, action_type="proxy_required")
    except Exception as e:
        log_warning("Could not send proxy-required notice", exc=e, user_id=user_id,
                    action_type="proxy_required")

    if not sent and claimed_client is not None:
        try:
            claimed_client.delete(key)
        except Exception as e:
            log_warning("Could not release proxy-required email throttle after a failed send",
                        exc=e, user_id=user_id, action_type="proxy_required")
    return sent


def notify_login_latched(user_id: int, cause: str) -> bool:
    """Email the owner that the login latch stopped their browser sessions (#3008).

    No throttle of its own: `login_latch._trip` calls this only from the one call that set the
    latch (a Redis `SET NX`), which is the once-per-episode claim. A suggest-only account never
    opens a browser, so it is never told.

    Args:
        user_id: The account.
        cause: `proxy_auth` or `not_signed_in`.

    Returns:
        True only if an email was actually sent.
    """
    if not credential_collection_allowed(user_id):
        log_debug("Login-latch email skipped — suggest-only account", user_id=user_id,
                  action_type="login")
        return False
    email = get_user_email(user_id)
    if not email:
        return False
    from cqc_lem.utilities.email import send_login_latched_email
    sent = send_login_latched_email(email, cause)
    if sent:
        log_info("Sent login-latch notice", user_id=user_id, action_type="login")
    return sent


PROXY_AWAY_UNSENT_KEY = "lem:proxy_away_unsent:{user_id}"
_PROXY_AWAY_UNSENT_TTL_SECONDS = 14 * 86400


def notify_proxy_away(user_id: int, exit_city: Optional[str], exit_km: Optional[int],
                      retry: bool = False) -> bool:
    """Email a user whose browser lanes the proxy location watchdog paused.

    Sent once per pause: the watchdog calls this on the check that flipped the account to `far`, and
    the stored `proxy_geo_state` is the claim, so no throttle is needed. The pause is already stored
    by then, so a send that fails leaves a Redis marker and the watchdog's next runs call again with
    `retry=True` while the account stays far; a retry with no marker sends nothing. Never sent to a
    suggest-only account, whose browser lanes are off for another reason.

    Args:
        user_id: The account.
        exit_city: The city the proxy now exits in, or None.
        exit_km: The distance from the Login Location, in whole kilometres, or None.
        retry: True for a still-paused account: send only if an earlier send failed.

    Returns:
        True only if an email was actually sent.
    """
    from cqc_lem.utilities.linkedin.rate_limit import shared_redis_client

    key = PROXY_AWAY_UNSENT_KEY.format(user_id=user_id)
    client = None
    try:
        client = shared_redis_client()
        if retry and (client is None or not client.exists(key)):
            return False
    except Exception as e:
        log_debug(f"Proxy-away retry marker unreadable: {type(e).__name__}", user_id=user_id,
                  action_type="proxy_location")
        if retry:
            return False
    if not credential_collection_allowed(user_id):
        log_debug("Proxy-away email skipped — suggest-only account", user_id=user_id,
                  action_type="proxy_location")
        return False
    sent = False
    try:
        email = get_user_email(user_id)
        if email:
            from cqc_lem.utilities.email import send_proxy_away_email
            sent = send_proxy_away_email(email, exit_city, exit_km)
        if sent:
            log_info("Sent proxy-away notice", user_id=user_id, action_type="proxy_location")
    except Exception as e:
        log_warning("Could not send proxy-away notice", exc=e, user_id=user_id,
                    action_type="proxy_location")
    if client is not None:
        try:
            if sent:
                client.delete(key)
            else:
                client.set(key, "1", ex=_PROXY_AWAY_UNSENT_TTL_SECONDS)
        except Exception as e:
            log_debug(f"Proxy-away retry marker not updated: {type(e).__name__}", user_id=user_id,
                      action_type="proxy_location")
    return sent

MEMBER_ANALYTICS_EMAIL_TIER_KEY ="lem:member_analytics_token_email:{user_id}:{tier}:{expires_on}"
MEMBER_ANALYTICS_EMAIL_DAILY_KEY = "lem:member_analytics_token_email_daily:{user_id}"


def notify_member_analytics_token_expiring(user_id: int, days_remaining: Optional[int],
                                           expires_on: Optional[str], tier: int) -> bool:
    """Email the owner that the CMA analytics token is lapsing.

    Once per warning tier (30 and 7 days) per expiry date, and at most once a day. A reconnect
    changes the expiry date, which restarts both tiers. Redis trouble fails open (the email goes
    out); a failed send releases the claims so tomorrow's pass retries.

    Returns:
        True only if an email was actually sent.
    """
    keys: list[tuple[str, int]] = [
        (MEMBER_ANALYTICS_EMAIL_TIER_KEY.format(
            user_id=user_id, tier=tier, expires_on=(expires_on or "unknown")[:10]), 31 * 86400),
        (MEMBER_ANALYTICS_EMAIL_DAILY_KEY.format(user_id=user_id), 86400),
    ]
    client = None
    claimed: list[str] = []
    try:
        from cqc_lem.utilities.linkedin.rate_limit import shared_redis_client
        client = shared_redis_client()
        if client is not None:
            for key, ttl in keys:
                if not client.set(key, "1", nx=True, ex=ttl):
                    for done in claimed:
                        client.delete(done)
                    return False
                claimed.append(key)
    except Exception as e:
        log_warning("Could not read analytics token email throttle — sending anyway", exc=e,
                    user_id=user_id, action_type="token_expiry")

    sent = False
    try:
        email = get_user_email(user_id)
        if email:
            from cqc_lem.utilities.email import send_member_analytics_token_expiring_email
            sent = send_member_analytics_token_expiring_email(email, days_remaining, expires_on)
        if sent:
            log_info("Sent analytics token-expiring notice", user_id=user_id, tier=tier,
                     action_type="token_expiry")
    except Exception as e:
        log_warning("Could not send analytics token-expiring notice", exc=e, user_id=user_id,
                    action_type="token_expiry")
    if not sent and client is not None:
        try:
            for done in claimed:
                client.delete(done)
        except Exception as e:
            log_warning("Could not release analytics token email throttle", exc=e,
                        user_id=user_id, action_type="token_expiry")
    return sent


def notify_onboarding_nudge(user_id: int, nudge: dict) -> bool:
    """Email a stalled user their next-best activation nudge (issue #500). Throttling is the caller's
    job — each nudge is one-shot per user via the onboarding_nudges ledger. Returns True only if an
    email was actually sent.
    """
    try:
        email = get_user_email(user_id)
        if not email:
            return False
        from cqc_lem.utilities.email import send_onboarding_nudge_email
        sent = send_onboarding_nudge_email(
            email,
            subject=nudge.get("subject") or "Finish setting up LinkedIn Engagement Manager",
            headline=nudge.get("headline") or "One step left",
            body=nudge.get("body") or "",
            cta_label=nudge.get("cta_label") or "Finish setup",
            cta_path=nudge.get("cta_path") or "/account",
        )
        if sent:
            from cqc_lem.utilities.observability import track_onboarding_nudge
            track_onboarding_nudge(user_id, str(nudge.get("key")))
            log_info(f"Sent onboarding nudge '{nudge.get('key')}'", user_id=user_id,
                     action_type="onboarding_nudge")
        return sent
    except Exception as e:
        log_warning("Could not send onboarding nudge", exc=e, user_id=user_id,
                    action_type="onboarding_nudge")
        return False


def notify_survey_prompt(user_id: int, survey: dict) -> bool:
    """Email an NPS/review invite (issue #501). One-shot per survey is the caller's job (the
    survey_prompts ledger). Returns True only if an email was actually sent.
    """
    try:
        email = get_user_email(user_id)
        if not email:
            return False
        from cqc_lem.utilities.email import send_survey_prompt_email
        sent = send_survey_prompt_email(
            email,
            subject=survey.get("subject") or "How are we doing?",
            headline=survey.get("headline") or "How are we doing?",
            body=survey.get("body") or "",
            cta_label=survey.get("cta_label") or "Answer",
            cta_path=survey.get("cta_path") or "/",
        )
        if sent:
            from cqc_lem.utilities.observability import track_survey_prompt
            track_survey_prompt(user_id, str(survey.get("key")))
            log_info(f"Sent survey prompt '{survey.get('key')}'", user_id=user_id,
                     action_type="survey_prompt")
        return sent
    except Exception as e:
        log_warning("Could not send survey prompt", exc=e, user_id=user_id,
                    action_type="survey_prompt")
        return False


def notify_shipped_fix(user_id: int, changelog_line: str, issue_number: int) -> bool:
    """Email a reporter that their fix shipped (issue #502). "Notified once" is the caller's job —
    the shipped_notice_recipients PK — so this stays a pure send. Returns True only if an email
    actually went out; a False keeps the reporter in the queue for the next pass.
    """
    try:
        email = get_user_email(user_id)
        if not email:
            return False
        from cqc_lem.utilities.email import send_shipped_fix_email
        sent = send_shipped_fix_email(email, changelog_line, issue_number)
        if sent:
            from cqc_lem.utilities.observability import track_shipped_notice
            track_shipped_notice(user_id, int(issue_number))
            log_info(f"Sent shipped-fix notice for issue #{issue_number}", user_id=user_id,
                     action_type="shipped_notice")
        return sent
    except Exception as e:
        log_warning("Could not send shipped-fix notice", exc=e, user_id=user_id,
                    action_type="shipped_notice")
        return False


def notify_faq_answer(user_id: int, question: str, answer: str) -> bool:
    """Send an asker the answer the auto-FAQ pass wrote for their question (issue #507). "Answered
    once" is the caller's job (the feedback row moves to `resolved`), so this stays a pure send.
    Returns True only if an email actually went out.
    """
    try:
        email = get_user_email(user_id)
        if not email:
            return False
        from cqc_lem.utilities.email import send_faq_answer_email
        sent = send_faq_answer_email(email, question, answer)
        if sent:
            log_info("Sent auto-FAQ answer", user_id=user_id, action_type="faq_answer")
        return sent
    except Exception as e:
        log_warning("Could not send auto-FAQ answer", exc=e, user_id=user_id,
                    action_type="faq_answer")
        return False


def notify_authenticity_hold(user_id: int, kind: str, score: Optional[int], issues: list) -> bool:
    """Email the user a draft was held because it never reached the authenticity floor (#2751).

    The email carries the concrete reasons so they can edit it. Non-fatal: True only if an email
    went out.
    """
    try:
        email = get_user_email(user_id)
        if not email:
            return False
        from html import escape

        from cqc_lem.utilities.email import _dispatch_email
        reasons = "".join(f"<li>{escape(str(i))}</li>" for i in (issues or [])) or \
            "<li>It read as generic.</li>"
        html = (f"<html><body style=\"font-family:Arial,Helvetica,sans-serif;color:#222;\">"
                f"<h2>A {escape(kind)} draft needs your edit</h2>"
                f"<p>It scored {score if score is not None else '?'} for authenticity after "
                f"three rewrites, so it was held and will not be sent on its own.</p>"
                f"<ul>{reasons}</ul>"
                f"<p>Edit it in your review queue, or approve it with a reason.</p></body></html>")
        sent = _dispatch_email(email, f"A {kind} draft needs your edit", html)
        if sent:
            log_info(f"Sent authenticity-hold email for a {kind} draft", user_id=user_id,
                     action_type="authenticity")
        return sent
    except Exception as e:
        log_warning("Could not send authenticity-hold email", exc=e, user_id=user_id,
                    action_type="authenticity")
        return False


def notify_content_generation_ready(user_id: int, ready_count: int, failed_count: int = 0) -> bool:
    """Email the user that their weekly content finished generating (issue #545). Sent once per
    run by the generation task — no throttling ledger, the run itself is the trigger. Non-fatal:
    returns True only if an email was actually sent.
    """
    try:
        if ready_count <= 0:
            return False
        email = get_user_email(user_id)
        if not email:
            return False
        from cqc_lem.utilities.email import send_content_generation_ready_email
        sent = send_content_generation_ready_email(email, ready_count, failed_count)
        if sent:
            log_info(f"Sent content-generation-ready email for {ready_count} post(s)",
                     user_id=user_id, action_type="content_generation")
        return sent
    except Exception as e:
        log_warning("Could not send content-generation-ready email", exc=e, user_id=user_id,
                    action_type="content_generation")
        return False


def notify_suppression_tripwire(user_id: int, reason: str) -> bool:
    """Email the user that the suppression tripwire paused their engagement automation (issue #629).
    No throttling ledger: the trip itself is one-shot per user until a human re-enables, so the task
    only ever calls this on the transition into a tripped state. Non-fatal — a failed send must not
    undo the pause, which is the part that actually protects the account.
    """
    try:
        email = get_user_email(user_id)
        if not email:
            return False
        from cqc_lem.utilities.email import send_suppression_tripwire_email
        sent = send_suppression_tripwire_email(email, reason)
        if sent:
            log_info("Sent suppression-tripwire notice", user_id=user_id,
                     action_type="rate_limit")
        return sent
    except Exception as e:
        log_warning("Could not send suppression-tripwire notice", exc=e, user_id=user_id,
                    action_type="rate_limit")
        return False


COVER_PENDING_EMAIL_KEY = "lem:newsletter_cover_pending_email:{edition_id}"


def notify_newsletter_cover_pending(user_id: int, edition_id: int, edition_title: str,
                                    scheduled_for, edition_publishes: bool = True) -> bool:
    """Email the author that an edition nearing its slot still has an unapproved cover (#1432).

    ONE-SHOT per edition: the reminder is about a specific slot, so re-sending it every time the
    beat runs would be nagging rather than informing. The claim is taken through Redis BEFORE the
    send, like `notify_linkedin_token_expiring`, and released again when the send fails — a
    reminder that never left must not silence the next pass. **Fails open**: a Redis outage
    degrades to at most one email per beat run, never to silence, because silence is the exact
    defect this exists to fix. Returns True only if an email was actually sent.

    `edition_publishes` says whether the BODY reaches that slot at all (issue #1135) — an
    unapproved draft on an account that did not opt into `auto_publish_newsletters` does not.
    """
    key = COVER_PENDING_EMAIL_KEY.format(edition_id=edition_id)
    claimed_client = None
    try:
        from cqc_lem.utilities.linkedin.rate_limit import shared_redis_client
        client = shared_redis_client()
        if client is not None:
            # 30 days: longer than any cadence gap, so one edition is only ever reminded once.
            if not client.set(key, "1", nx=True, ex=30 * 86400):
                return False
            claimed_client = client
    except Exception as e:
        log_warning("Could not read the newsletter cover reminder claim — sending anyway", exc=e,
                    user_id=user_id, action_type="newsletter_cover")

    sent = False
    try:
        email = get_user_email(user_id)
        if email:
            from cqc_lem.utilities.email import send_newsletter_cover_pending_email
            when = scheduled_for.strftime("%A, %B %d at %I:%M %p UTC") if hasattr(
                scheduled_for, "strftime") else str(scheduled_for)
            sent = send_newsletter_cover_pending_email(email, edition_title, when,
                                                       edition_publishes=edition_publishes)
        if sent:
            log_info("Sent newsletter cover-pending reminder", user_id=user_id,
                     action_type="newsletter_cover")
    except Exception as e:
        log_warning("Could not send the newsletter cover-pending reminder", exc=e, user_id=user_id,
                    action_type="newsletter_cover")

    if not sent and claimed_client is not None:
        try:
            claimed_client.delete(key)
        except Exception as e:
            log_warning("Could not release the newsletter cover reminder claim after a failed send",
                        exc=e, user_id=user_id, action_type="newsletter_cover")
    return sent


STALE_APPROVALS_EMAIL_KEY = "lem:stale_approvals_email:{user_id}:{day}"


def notify_stale_approvals(user_id: int, summary: dict, stale_hours: int) -> bool:
    """Email the author the daily stale-approval digest (#2625). ONE per user per UTC day.

    The claim is taken through Redis BEFORE the send and released when the send fails, like
    `notify_newsletter_cover_pending`. **Fails open**: a Redis outage degrades to at most one email
    per beat run, never to silence. Returns True only if an email was actually sent.
    """
    from datetime import timezone
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    key = STALE_APPROVALS_EMAIL_KEY.format(user_id=user_id, day=day)
    claimed_client = None
    try:
        from cqc_lem.utilities.linkedin.rate_limit import shared_redis_client
        client = shared_redis_client()
        if client is not None:
            if not client.set(key, "1", nx=True, ex=2 * 86400):
                return False
            claimed_client = client
    except Exception as e:
        log_warning("Could not read the stale-approvals claim — sending anyway", exc=e,
                    user_id=user_id, action_type="review_digest")

    sent = False
    try:
        email = get_user_email(user_id)
        if email:
            from cqc_lem.utilities.email import send_stale_approvals_email
            from cqc_lem.utilities.review_queue import LANE_LABELS
            by_lane = {LANE_LABELS.get(k, k): n for k, n in summary["by_lane"].items()}
            sent = send_stale_approvals_email(email, summary["total"], summary["stale_48h"],
                                              summary["oldest_age_hours"], by_lane, stale_hours)
        if sent:
            log_info("Sent stale-approvals digest", user_id=user_id, action_type="review_digest")
    except Exception as e:
        log_warning("Could not send the stale-approvals digest", exc=e, user_id=user_id,
                    action_type="review_digest")

    if not sent and claimed_client is not None:
        try:
            claimed_client.delete(key)
        except Exception as e:
            log_warning("Could not release the stale-approvals claim after a failed send",
                        exc=e, user_id=user_id, action_type="review_digest")
    return sent


def notify_newsletter_draft_ready(user_id: int, edition_title: str, scheduled_for,
                                  auto_publish: bool = True) -> bool:
    """Email the user that their newsletter draft is ready to review, and what its slot will do.

    `auto_publish` is the account's `auto_publish_newsletters` (issue #1135) — this email is the
    ONE place an opted-out author is told the draft needs their approval, so asserting the old
    "it auto-publishes" universally would tell exactly the people who must act that they need not.
    Non-fatal — returns True only if an email was actually sent.
    """
    try:
        email = get_user_email(user_id)
        if not email:
            return False
        when = scheduled_for.strftime("%A, %B %d at %I:%M %p UTC") if hasattr(
            scheduled_for, "strftime") else str(scheduled_for)
        sent = send_newsletter_draft_ready_email(email, edition_title, when,
                                                 auto_publish=auto_publish)
        if sent:
            log_info(f"Sent newsletter draft-ready email to user_id {user_id}")
        return sent
    except Exception as e:
        # WARNING: the user is never told their draft is waiting. On an auto-publishing account it
        # then ships unreviewed; on an opted-out one it waits for manual approval (never auto-ships).
        # One bounced send is a warning; a broken mailer is the defect.
        log_warning("Could not send newsletter draft-ready email", exc=e, user_id=user_id)
        return False
