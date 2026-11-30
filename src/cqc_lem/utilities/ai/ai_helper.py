"""Per-content-type generation — every post archetype, newsletter, carousel, video and image LEM ships.

This module is where the MODEL-TIER assignment lives — which alias (`lem-simple` / `lem-medium` /
`lem-complex`) a given piece of content is worth. What to SAY is owned elsewhere and imported:
blueprints from `content_framework`, grounding from `content_research`, voice + prefs + promo policy
from `content_alignment` (aliased under `_` names to keep this module's long-standing internal API
stable). Never add a parallel per-content-type prompt helper — add to the shared core instead.

Every generation goes through `_call_llm` rather than the client directly. That is what puts a user
and a feature on the call for cost attribution, and prices it by the model LiteLLM actually served
instead of the tier that was asked for.
"""

import os
import random
import re
import time
from datetime import datetime
from typing import Any, Optional

import openai

# Imported for its NAME, not its use: `get_flux_image_via_replicate` reaches Replicate through
# `image_gen.run_replicate_bounded`, and the tests patch `ai_helper.replicate.run`, so this module
# must expose the attribute. `noqa` rather than `lgtm` because the CI auto-fixer is ruff, which
# honours only the former — it deleted this line once and took two test files down with it.
import replicate
from dotenv import load_dotenv

from cqc_lem import assets_dir
from cqc_lem.utilities.ai import (
    authenticity_loop as _authenticity_loop,
    comment_candidates as _comment_candidates,
    content_framework as _framework,
    slop_lint as _slop,
    story_bank as _story_bank,
    voice_exemplars as _voice_exemplars,
)
from cqc_lem.utilities.ai.client import attribution_metadata, client

# The ONE alignment core (voice + prefs + LEM purpose + promo policy) shared by newsletters,
# posts, and comments. The underscore aliases keep this module's long-standing internal API
# (and the tests that import it) stable while the definitions live in exactly one place.
from cqc_lem.utilities.ai.content_alignment import (
    COMMENT_LENGTH_CHARS as _COMMENT_LENGTH_CHARS,
    DEFAULT_ENGAGEMENT_INTENTION as _DEFAULT_ENGAGEMENT_INTENTION,
    NEWSLETTER_SOFT_PROMO_NOTE as _NEWSLETTER_SOFT_PROMO_NOTE,
    NO_SELF_PROMO_GUARDRAIL as _NO_SELF_PROMO_GUARDRAIL,
    OWN_POST_COMMENT as _OWN_POST_COMMENT,
    alignment_directive as _alignment_directive,
    focus_directive as _focus_directive,
    humanize_text as _humanize_text,
    humanize_title as _humanize_title,
    intention_directive as _intention_directive,
    language_directive as _language_directive,
    lead_magnet_preserve_note as _lead_magnet_preserve_note,
    mechanical_edit_text as _mechanical_edit_text,
    repair_directive as _repair_directive,
    scrub_comment_text as _scrub_comment_text,
    select_focus_topic as _select_focus_topic,
    style_directive as _style_directive,
    voice_reference as _voice_reference,
)
from cqc_lem.utilities.ai.content_research import research_topic
from cqc_lem.utilities.ai.fact_consistency import named_source_material
from cqc_lem.utilities.ai.outbound_qa import (
    SURFACE_DM as OUTBOUND_SURFACE_DM,
    refusal_reason as outbound_refusal_reason,
)
from cqc_lem.utilities.ai.sensitive_info import redact_messages
from cqc_lem.utilities.ai.tools import search_recent_news

# create_runway_video lives in video_models (model abstraction); re-exported here
# so existing `from ai_helper import create_runway_video` imports keep working.
# The redundant `as create_runway_video` alias marks it an intentional re-export.
from cqc_lem.utilities.ai.video_models import (
    AUDIO_DIRECTION_LEAD,
    AUDIO_DIRECTION_MARKER,
    create_runway_video as create_runway_video,  # noqa: F401
    supports_audio,
)
from cqc_lem.utilities.avatar.guardrails import AVATAR_SURFACE_POST_IMAGE
from cqc_lem.utilities.carousel_creator import (
    CAROUSEL_SLIDE_BODY_MAX_CHARS,
    carousel_limits_directive,
    carousel_model_for_stage,
    carousel_schema_hint,
)
from cqc_lem.utilities.env_constants import DEFAULT_IMAGE_MODEL, DEFAULT_IMAGE_RATIO, DEFAULT_VIDEO_MODEL
from cqc_lem.utilities.flags import NEWSLETTER_EDITOR, VIDEO_MOTION_LINT_HOLD, flag_enabled
from cqc_lem.utilities.geocoding import DEFAULT_CONTENT_LANGUAGE
from cqc_lem.utilities.linkedin.profile import LinkedInProfile
from cqc_lem.utilities.linkedin_formatter import (
    PLAIN_PUNCTUATION_DIRECTIVE,
    enforce_post_readability,
    linkedin_post_format_directive,
    normalize_public_text,
)
from cqc_lem.utilities.logger import log_debug, log_error, log_info, log_warning
from cqc_lem.utilities.observability import (
    FEATURE_COMMENT,
    FEATURE_CONTENT,
    FEATURE_NEWSLETTER,
    current_llm_attribution,
    llm_pipeline,
    llm_step,
    track_comment_gate,
    track_motion_prompt_check,
    track_slop_retry,
)
from cqc_lem.utilities.profile_skills_window import profile_skills_directive as _profile_skills_directive
from cqc_lem.utilities.utils import create_folder_if_not_exists, save_video_url_to_dir

# Load .env file
load_dotenv()

# Ordered writer tier for third-party-facing text: comments and DMs (#2750). Not latency-routed.
VOICE_TIER = "lem-voice"

# Re-exported ON PURPOSE, and declared here rather than suppressed per-line: `ai_helper` aliases
# these so its long-standing internal API stays stable while the definitions live in exactly one
# place, and `replicate` must be an attribute of this module because the media tests patch
# `ai_helper.replicate.run`. `__all__` is the one declaration ruff (F401) and CodeQL
# (py/unused-import) both understand. A per-line ruff directive is invisible to CodeQL, and an
# lgtm marker is invisible to ruff, so a single marker left whichever tool was blind free to
# delete or flag them.
__all__ = [
    "replicate",
    "create_runway_video",
    "_COMMENT_LENGTH_CHARS",
    "_DEFAULT_ENGAGEMENT_INTENTION",
]



def _attach_routing_metadata(kwargs: dict, user_id, feature) -> None:
    """Send this call's (user, feature) to the LiteLLM proxy as request `metadata`, so the complexity
    router can look the call's cost-aware routing bucket up (issue #494) and PostHog can attribute
    the `$ai_generation` the proxy emits (issue #647). Same two dimensions cost is attributed by —
    the experiment bucket, the spend bucket and the analytics person must mean the same thing.

    The client attaches this from the ambient scope for every request already; doing it here is what
    lets `_call_llm`'s explicit `_track_user_id`/`_track_feature` beat that scope. Only tier aliases
    are routable, so nothing is attached to raw provider models. Best-effort: an existing
    `extra_body` from the caller wins over ours.
    """
    if not str(kwargs.get("model") or "").startswith("lem-"):
        return
    extra_body = kwargs.setdefault("extra_body", {})
    if not isinstance(extra_body, dict) or "metadata" in extra_body:
        return
    extra_body["metadata"] = attribution_metadata(user_id, feature)


def _resolve_serving_model(response, requested_model: str) -> str:
    """The model LiteLLM actually served the call with, after routing/fallback/down-routing.

    LiteLLM returns the deployed model id in `response.model` (OpenAI SDK shape) or inside
    `_hidden_params.model` / `_hidden_params.model_id`. When neither is present, the requested
    alias is the best fallback — spend is then priced by the tier the caller asked for.
    """
    if response is None:
        return requested_model
    serving = getattr(response, "model", None)
    if serving:
        return str(serving)
    hidden = getattr(response, "_hidden_params", None) or {}
    for key in ("model", "model_id"):
        val = hidden.get(key)
        if val:
            return str(val)
    return requested_model


def _first_choice(response) -> "Optional[Any]":
    """Safely extract the first completion choice from an LLM response.

    Some proxy / edge responses return a response object with `choices=None`
    (or an empty list) instead of raising. Treating that as "no usable output"
    lets the caller degrade gracefully rather than surfacing a TypeError into
    error tracking (issue #768).
    """
    try:
        choices = getattr(response, "choices", None)
        if choices and len(choices) > 0:
            return choices[0]
    except Exception:
        pass
    return None


def _call_llm(**kwargs):
    """Thin wrapper around client.chat.completions.create that logs model, latency, and token usage.

    Cost attribution: pass `_track_user_id` / `_track_feature` to say who and what this call is for —
    both are popped before the LiteLLM call. Omitted values fall back to the ambient
    `llm_attribution()` scope, then to the running Celery task's name. The serving model (what
    LiteLLM actually ran) is captured from the response and passed to `track_llm_call` separately
    from the requested tier alias, and the proxy's own price for the call is booked when it reports
    one, so the ledger agrees with `$ai_generation` (issue #2131).
    """
    track_user_id = kwargs.pop("_track_user_id", None)
    track_feature = kwargs.pop("_track_feature", None)
    model = kwargs.get("model", "unknown")
    if "messages" in kwargs:
        # Deterministic sensitive-info check (#2750): SSNs and Luhn-valid card numbers never leave
        # the process, whichever provider the tier routes to.
        kwargs["messages"] = redact_messages(kwargs["messages"])
    start = time.time()
    log_debug("LLM call starting", ai_model=model)

    def _attribution():
        from cqc_lem.utilities.observability import FEATURE_SYSTEM, current_llm_attribution
        ambient_user_id, ambient_feature = current_llm_attribution()
        return (
            track_user_id if track_user_id is not None else ambient_user_id,
            track_feature or ambient_feature or FEATURE_SYSTEM,
        )

    try:
        try:
            _attach_routing_metadata(kwargs, *_attribution())
        except Exception:
            pass  # attribution is observability, never a reason to lose the generation
        response = client.chat.completions.create(**kwargs)
        duration_ms = int((time.time() - start) * 1000)
        usage = getattr(response, "usage", None)
        prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
        completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0
        serving_model = _resolve_serving_model(response, model)
        log_debug(
            f"LLM call completed in {duration_ms}ms — {prompt_tokens}+{completion_tokens} tokens"
            f" (serving: {serving_model})",
            ai_model=serving_model,
            model_tier=model,
            duration_ms=duration_ms,
        )
        try:
            from cqc_lem.utilities.observability import llm_cache_hit, llm_response_cost, track_llm_call
            user_id, feature = _attribution()
            track_llm_call(
                model=model,
                serving_model=serving_model,
                model_tier=model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                latency_ms=duration_ms,
                success=True,
                user_id=user_id,
                feature=feature,
                cached=llm_cache_hit(response),
                response_cost=llm_response_cost(response),
            )
        except Exception:
            pass
        return response
    except Exception as exc:
        duration_ms = int((time.time() - start) * 1000)
        if getattr(exc, "expected_refusal", False):
            # The free-trial daily AI cap refused it before anything was sent (#2378): no spend, no
            # failed call to count, and the gate already logged the transition once.
            log_debug("LLM call refused by the free-trial daily AI cap", ai_model=model)
            raise
        if isinstance(exc, openai.APIConnectionError):
            # The proxy dropped or never answered (deploy restart, host reboot). Transient and
            # retried by the caller's next cycle, and several callers fail open on it, so a single
            # blip is a warning; a proxy that stays unreachable repeats and escalates (#2557).
            log_warning(f"LLM call failed after {duration_ms}ms — proxy connection error", exc=exc,
                        ai_model=model, duration_ms=duration_ms)
        else:
            log_error(f"LLM call failed after {duration_ms}ms", exc=exc, ai_model=model, duration_ms=duration_ms)
        try:
            from cqc_lem.utilities.observability import track_llm_call
            user_id, feature = _attribution()
            track_llm_call(model=model, prompt_tokens=0, completion_tokens=0, latency_ms=duration_ms,
                           success=False, user_id=user_id, feature=feature)
        except Exception:
            pass
        raise


# Retrieve OpenAI API key from environment variables
# openai.api_key = os.getenv("OPENAI_API_KEY") #<---- This is done be default


def generate_ai_response_test():
    """Fixed demo call that proves the completion round-trip works — no pipeline calls it.

    Prompt, persona and post are all hardcoded, and it names `gpt-4o-mini` directly instead of a
    tier alias, so nothing here is a pattern to copy into real content generation.
    """
    post_content = "Today was a good day to go outside"
    post_img_url = None,
    expertise = "dog that speaks to humans"

    prompt = f"Please tell me:\n\n'{post_content}'"

    content = [{"type": "text", "text": prompt}]

    if post_img_url:
        content.append({
            "type": "image_url",
            "image_url": {"url": f"{post_img_url}"},
        })

    # System prompt to be included in every request
    system_prompt = {
        "role": "system",
        "content": f"""Act like a {expertise}. Respond to all user prompts with 'bark bark' followed by your response to the prompt then ending in 'bark bark'"""
    }

    # User prompt to be sent with each API call
    user_message = {
        "role": "user",
        "content": content
    }

    # Call the API with the system and user prompt only (no memory of past prompts)
    response = _call_llm(
        model="gpt-4o-mini",  # Specify the model you want to use
        messages=[system_prompt, user_message],  # System prompt + current user prompt
        # temperature=0.3,  # Adjust this parameter as per your needs
        # max_tokens=150  # Set token limit as required
    )

    # Extract and return the model's response
    comment = response.choices[0].message.content.strip()
    return comment


# Volatile profile fields deliberately EXCLUDED from the synthesis INPUT. `recent_activities` is the
# root of "LEM drift" — it is dominated by whatever the user is building / posting THIS week, which
# the model otherwise pulls in as subject matter. The synthesis is about who the user IS and how they
# SOUND (durable voice + expertise), never their current projects. password/email are PII with no
# voice value.
_SYNTHESIS_EXCLUDE_FIELDS = {"recent_activities", "password", "email"}


def synthesize_profile(profile: "LinkedInProfile") -> str:
    """Distill a LinkedInProfile into a SHORT, DURABLE voice/expertise brief used as the VOICE, TONE
    and CREDIBILITY reference for that user's future comments and posts — dropped into every
    generation prompt in place of the bloated full profile JSON.

    It captures who they are (role, industry/domain), core expertise, the audience they serve, their
    tone/voice characteristics, and credibility points/values. It DELIBERATELY EXCLUDES the volatile
    "currently building X / working on Y" noise in `recent_activities` (stripped from the input, and
    hard-excluded again in the prompt) so nothing here can reintroduce project/self-promo drift.
    """
    import json as _json
    durable = profile.model_dump(mode="json", exclude=_SYNTHESIS_EXCLUDE_FIELDS)
    durable_json = _json.dumps(durable, default=str)

    # Best-effort durable enrichment (reuses the existing industry helper). Never fatal.
    industries = ""
    try:
        industries = get_industries_of_profile_from_ai(profile) or ""
    except Exception as exc:
        log_warning("Profile synthesis: industry enrichment failed", exc=exc)

    system_prompt = {
        "role": "system",
        "content": (
            "You distill a LinkedIn profile into a SHORT, DURABLE voice-and-expertise brief. This brief "
            "will be used ONLY as a VOICE, TONE, and CREDIBILITY reference when writing the person's "
            "future LinkedIn comments and posts — capture who they ARE and how they SOUND, never what "
            "they happen to be doing this week.\n\n"
            "Produce a few tight bullet lines covering:\n"
            "- Who they are: role, industry/domain, seniority\n"
            "- Core expertise: the topics they can speak to with genuine authority\n"
            "- Audience they serve or want to reach\n"
            "- Tone & voice characteristics: how they phrase things (e.g. plain-spoken, data-driven, warm)\n"
            "- Credibility points and values: durable proof, not news\n\n"
            "HARD EXCLUSIONS: Do NOT name, describe, or allude to any specific project, product, app, "
            "tool, platform, or 'currently building / working on / launching' activity. Distill only "
            "DURABLE themes. " + _NO_SELF_PROMO_GUARDRAIL + " Keep it under ~150 words. Output ONLY the "
            "brief as plain bullet lines — no preamble, no headings, no self-promotion."
        ),
    }
    user_prompt = {
        "role": "user",
        "content": ("Durable profile data (volatile recent activity has already been removed):\n"
                    + durable_json
                    + (f"\n\nLikely industries: {industries}" if industries else "")),
    }
    response = _call_llm(model="lem-medium", messages=[system_prompt, user_prompt], temperature=0.3)
    content = response.choices[0].message.content
    return content.strip() if content is not None else ""


def get_or_create_profile_synthesis(user_id: int, profile: "LinkedInProfile" = None,
                                    max_age_days: int = 7) -> "str | None":
    """Return the user's cached profile synthesis, lazily generating + persisting it when missing or
    stale so generation never breaks before the first weekly refresh. Returns the cached value (even
    if stale) or None when there is nothing to synthesize from — callers pass the result straight to
    the generators, which fall back to the guarded full JSON when it is None.
    """
    from cqc_lem.utilities.db import get_profile_synthesis, set_profile_synthesis
    cached_text = None
    try:
        row = get_profile_synthesis(user_id)
    except Exception as exc:
        log_warning("Could not read cached profile synthesis", exc=exc, user_id=user_id)
        row = None
    if row:
        cached_text, generated_at = row
        # Only trust a real datetime for the staleness check — a non-datetime (bad/legacy data, or a
        # mocked row) must fall through to regeneration rather than crash on the comparison.
        if cached_text and isinstance(generated_at, datetime):
            if (datetime.now() - generated_at).days < max_age_days:
                return cached_text

    if profile is None:
        from cqc_lem.utilities.linkedin.helper import load_profile_for_user
        profile = load_profile_for_user(user_id)
    if profile is None:
        return cached_text

    try:
        text = synthesize_profile(profile)
    except Exception as exc:
        log_warning("Profile synthesis generation failed; using cached", exc=exc, user_id=user_id)
        return cached_text
    if not text:
        return cached_text
    try:
        set_profile_synthesis(user_id, text)
    except Exception as exc:
        log_warning("Could not persist profile synthesis", exc=exc, user_id=user_id)
    return text


def _humanize_comment(text: str, profile_synthesis: "str | None", prefs: "dict | None") -> str:
    """Humanize a comment or reply (issue #416 — A5), then scrub what the humanizer lets through.

    Every comment surface finishes here so the scrub cannot be skipped by one of them: the text the
    gates grade is the text that is stored and posted.
    """
    return _scrub_comment_text(_humanize_text(text, content_type="comment",
                                              profile_synthesis=profile_synthesis, prefs=prefs))


def lint_repaired(draft: "str | None", content_type: str, redraft, prefs: dict = None,
                  **log_ctx) -> "str | None":
    """Deterministic slop lint + bounded regeneration for the short-form surfaces (issue #625 / D1).

    `redraft(directive)` produces a fresh draft with the lint's constraints appended to the writer's
    system prompt; it is called at most `slop_max_attempts(content_type) - 1` times. Returns the
    best draft we got — these surfaces (seed comments, thread replies, DMs) have no review queue to
    hold a draft in, so a still-slopped one ships with a structured warning rather than nothing at
    all. The feed comment path and the post gate are the two that actually block; see
    `generate_ai_response` and `evaluate_post_gates`.

    `prefs` carries the author's `comment_style`, whose phrases banned BY NAME are HARD on the
    comment surfaces (issue #2113) — so they steer the regeneration here like any other HARD check.

    The budget is resolved for THIS surface, not globally (issue #1434): these are `lem-medium`
    calls at volume, so `SLOP_LINT_MAX_ATTEMPTS_COMMENT` has to be able to say something different
    from `SLOP_LINT_MAX_ATTEMPTS_NEWSLETTER`. Passing the surface the caller already handed us is
    what keeps that knob from being a no-op everywhere except the newsletter.

    Two rules the newsletter loop got first and this one did not until issue #1536, both free —
    every report below is already computed, and nothing here adds an LLM call. `redraft` returns a
    fresh draft, not an edit, so it can come back carrying MORE violations than the one it replaced;
    `keep_retry` keeps whichever of the two ranks better, so the budget can no longer end on the
    worse draft. That costs more here than on the newsletter: these surfaces have no review queue,
    so the draft the loop ends on is the one that SHIPS. And each regeneration emits `slop_retry`
    with the surface the caller passed in, because the returned draft only records what was still
    firing when the budget ran out — whether a retry cleared its check or traded it for a different
    one is not recoverable from the sent text afterwards.
    """
    current = draft
    if not current:
        return current
    user_id = log_ctx.get("user_id")
    max_attempts = _slop.slop_max_attempts(content_type)
    report = _slop.lint_report(current, content_type, prefs=prefs)
    attempt = 1
    while not report["passes"] and attempt < max_attempts:
        attempt += 1
        nxt = redraft(_slop.slop_retry_directive(report["hard"]))
        nxt_report = _slop.lint_report(nxt, content_type, prefs=prefs) if nxt else None
        kept = bool(nxt) and _slop.keep_retry(report, nxt_report)
        track_slop_retry(content_type, _slop.retry_outcome(report, nxt_report),
                         before=report, after=nxt_report, attempt=attempt,
                         max_attempts=max_attempts, kept=kept, user_id=user_id)
        if not nxt:
            break
        if kept:
            current, report = nxt, nxt_report
    if not report["passes"]:
        log_warning(f"{content_type} still trips the AI-slop lint after "
                    f"{max_attempts} attempt(s); sending anyway: "
                    + "; ".join(_slop.violation_reasons(report["hard"])), **log_ctx)
    return current


def _comment_contract_variant(user_id: int = None) -> "str | None":
    """This user's arm of the comment-contract prompt experiment (issue #652). Never raises: a
    PostHog problem must cost us the experiment, not the comment. None (like any unknown arm) is
    the control: the no-persona, no-mandatory-question prompt (#2626).
    """
    try:
        from cqc_lem.utilities.experiments import COMMENT_CONTRACT_PROMPT, resolve_variant
        return resolve_variant(COMMENT_CONTRACT_PROMPT, user_id)
    except Exception as e:
        log_warning("Comment-contract experiment lookup failed — using the control prompt", exc=e,
                    user_id=user_id, action_type="comment")
        return None


# A card whose body never scraped reaches the drafter as empty, as whitespace, or — the shape seen
# live (issue #1833) — as nothing but the post's own `https://lnkd.in/...` shortlink. Both forms are
# matched: with a scheme, and the scheme-less `lnkd.in/xxxx` a stripped anchor leaves behind. A URL
# needs a path here, so a domain mentioned inside a real sentence is not treated as one.
_URL_ONLY_TOKEN_RE = re.compile(r"(?:https?://|www\.)\S+|\b(?:[a-z0-9-]+\.)+[a-z]{2,}/\S*",
                                re.IGNORECASE)


def _has_readable_post_body(post_content: Any) -> bool:
    """Report whether a scraped target post carries a body a comment can be grounded in.

    Args:
        post_content: The target post's text exactly as the caller holds it — may be None or a
            non-string, because it comes straight off a Selenium read.

    Returns:
        True when anything other than URLs, whitespace and punctuation survives; False for the
        three shapes a failed scrape produces — empty, whitespace-only, and URL-only (a bare
        shortlink, with or without trailing punctuation). A real body that merely CONTAINS a URL
        still has words left over, so it reads as readable.
    """
    text = str(post_content or "").strip()
    if not text:
        return False
    remainder = _URL_ONLY_TOKEN_RE.sub(" ", text)
    return bool(re.sub(r"[\W_]+", "", remainder, flags=re.UNICODE))


@llm_pipeline("comment_generation", feature=FEATURE_COMMENT)
def generate_ai_response(post_content: Any, profile: LinkedInProfile,
                         post_img_url: "str | None" = None, post_comment: str = None,
                         prefs: dict = None, profile_synthesis: str = None,
                         blueprint: dict = None, research: dict = None,
                         recent_comments: list = None, user_id: int = None,
                         post_id: "str | int | None" = None) -> "str | None":
    """Feed comment in the user's voice, GROUNDED IN THE TARGET POST (that contract never changes).
    `blueprint` assigns this comment's ANGLE from the shared comment menu (Expander, Storyteller,
    Questioner, ... — see content_framework) so a day's comments vary in approach; callers that track
    per-run rotation pass one in, otherwise a fresh angle is selected here. `research` is optional
    {'findings','sources'} background material — comment research is OFF by default (comments run at
    high volume; the target post is the primary grounding, see content_research cost policy), so a
    normal call adds NO research API cost.

    Every fresh feed comment must clear the QUALITY CONTRACT and the similarity gate before it ships
    (issue #617): a draft that opens on validation filler, misses the target post's specifics, adds
    nothing, or near-duplicates one of `recent_comments` is regenerated with an explicit fix-list up
    to `comment_gate_max_attempts()` times — and if it still fails, this returns None so the caller
    SKIPS the post. A template comment costs reach; a skipped post costs one comment.

    A number the draft attaches to "we"/"our"/"I" answers to that same contract (issue #1834): it
    must trace to the target post, to the `research` findings that were actually supplied, or to the
    user's story bank, because a comment publishes under the user's name with nobody reading it
    first. An invented one — "we logged 1,200 errors per week, then 300" — becomes a fix-list entry
    on the SAME retry budget, and a draft that keeps inventing one is skipped like any other failure.

    That grounding contract is ENFORCED, not just promised (issue #1833): a `post_content` with no
    readable body in it — empty, whitespace, or nothing but the post's own shortlink — never reaches
    the model, because a model handed no post invents one. This returns None on that path too, so
    the caller skips the post through the same branch the quality gate already uses. `post_id` is
    log context only — the post's URN, card key or permalink, whatever the caller holds — because it
    names WHICH post scraped empty, and an empty body is a scraper defect rather than a quiet no-op.

    An attached `post_img_url` does NOT exempt a post from that check, deliberately: the comment
    contract asks the model to react to a SPECIFIC point in the post and quote it back, which is
    exactly what an image cannot supply, and the observed failure was the model filling that gap with
    an invented statistic. A caption-less image post is skipped, not commented on blind.

    Replying to a specific comment (`post_comment`) keeps its own acknowledge-and-answer contract and
    is not gated here.

    The contract's closing ask is the pilot LLM prompt experiment (issue #652): `user_id` decides the
    arm, and it is scoped to FRESH FEED comments only because that is the only surface the #628 T+24h
    sweep measures author-reply rate on — the seed and second-wave comments would add exposures the
    metric can never cover.
    """
    # Refuse to draft against a post that never arrived (issue #1833). Checked BEFORE any research
    # or generation call, so an unreadable card costs nothing. Reply drafting is a separate contract
    # (the comment being answered is the grounding) and is deliberately not gated here.
    if post_comment is None and not _has_readable_post_body(post_content):
        log_warning("Target post has no readable body (empty or URL-only) — skipping rather than "
                    "commenting ungrounded", user_id=user_id, post_id=post_id,
                    action_type="comment")
        track_comment_gate(user_id, {
            "surface": "comment", "outcome": GATE_SKIPPED_NO_POST_BODY,
            "post_body": POST_BODY_UNREADABLE, "grounding": GROUNDING_UNCHECKED, "attempts": 0,
            "max_attempts": _framework.comment_gate_max_attempts()})
        return None

    image_attached = "(image attached)" if post_img_url else ""
    _no_hashtags = "" if (prefs and prefs.get("use_hashtags")) else " without using any hashtags"
    # NOT "as the author of the LinkedIn Content" — this function comments on SOMEONE ELSE'S post, so
    # a reply here is a fellow commenter replying to a specific comment on that post, never its author
    # (issue #2001 — a mislabeled role read as confusable with an initial, top-level comment).
    user_comment = f"\n\nRespond to this Comment Directly: <comment>{post_comment}</comment>\n\nThis is a REPLY to that specific comment, not a fresh top-level comment — you are a fellow commenter on this post, not its author. Keep your response short and sweet{_no_hashtags}.\n\n" if post_comment else ""

    # Angle rotation applies to fresh feed comments only — replying to a specific comment already has
    # its own fixed contract (acknowledge + respond directly).
    if blueprint is None and post_comment is None:
        blueprint = _framework.select_blueprint("comment")
    blueprint_block = _framework.blueprint_directive("comment", blueprint) if post_comment is None else ""

    # Optional, tightly-gated background facts: research_topic returns empty immediately unless the
    # `comment-research-enabled` flag (default COMMENT_RESEARCH_ENABLED) is on, so the default path
    # makes NO research call. `user_id` is what lets a rollout reach one cohort (issue #651).
    if research is None and post_comment is None:
        research = research_topic(str(post_content or "")[:300], content_type="comment", prefs=prefs,
                                  user_id=user_id)
    findings = str((research or {}).get("findings") or "").strip()
    research_block = (
        "\n\nOptional background facts (use at most ONE, only when it genuinely strengthens the "
        "comment; never let it replace engaging with the post itself, and never invent numbers "
        "beyond it):\n" + findings[:1200] + "\n") if findings else ""

    prompt = (f"""Please write a comment in response to the LinkedIn Content below, in the voice of the following LinkedIn User.

                Voice reference — the user's profile, provided for TONE and CREDIBILITY ONLY. Do NOT make the
                comment about the user, their company, or anything they are building:\n\n{_voice_reference(profile, profile_synthesis)}\n\n

                The SUBJECT of your comment is this LinkedIn Content{image_attached} — engage with what it actually says:
                <content>'{post_content}'</content>

                {user_comment}
                {_intention_directive(prefs)}
                {_style_directive(prefs)}
                {_language_directive(user_id)}
                {_profile_skills_directive(user_id)}
                {research_block}

                Only provide the final comment once it perfectly reflects the LinkedIn user’s style

                Do not surround your response in quotes or added any additional system text.

                Take a deep breath and work on this problem step-by-step.""")

    # Few-shot from the user's own writing (#2627). Empty unless VOICE_EXEMPLARS is on and the user
    # has enough embedded exemplars, in which case the prompt is byte-identical to before.
    exemplars = (_voice_exemplars.nearest_voice_exemplars(user_id, str(post_content or "")[:1000])
                 if post_comment is None and user_id else [])
    prompt += _voice_exemplars.exemplar_block(exemplars)

    content = [{"type": "text", "text": prompt}]

    if post_img_url:
        content.append({
            "type": "image_url",
            "image_url": {"url": f"{post_img_url}"},
        })

    # System prompt to be included in every request. The control has no persona and no mandatory
    # closing question (#2626: 98% of shipped comments ended on one); the old prompt is the named
    # legacy arm of the comment-contract experiment.
    legacy_prompt = False
    if post_comment is None:
        try:
            from cqc_lem.utilities.experiments import COMMENT_CONTRACT_LEGACY
            legacy_prompt = _comment_contract_variant(user_id) == COMMENT_CONTRACT_LEGACY
        except Exception:
            legacy_prompt = False
    if legacy_prompt:
        system_head = """You are an expert LinkedIn engagement strategist writing a comment AS the LinkedIn
        user whose profile is provided. Your single goal is to EARN A REPLY: on LinkedIn, comment threads
        (back-and-forth conversation) drive far more reach than likes, so you are starting a conversation,
        not delivering a monologue.
"""
        system_rules = """
        Then follow these rules exactly:
        - React to ONE specific point from the post (paraphrase or lightly quote it) so it's clearly a
          real reply. NEVER open with generic praise like "Great post!", "Well said", or "Thanks for
          sharing" — those earn no algorithmic credit and read as a bot.
        - Add exactly ONE genuine insight or perspective that moves the conversation forward and stays ON
          the post's topic. You may speak from the user's expertise, but the insight must be ABOUT the
          post's subject — never a pivot to the user's own projects, products, or work.
        - END with a single, natural, open-ended question aimed at the author that invites them to reply.
        - Keep it SHORT and human — a few sentences, conversational, varied sentence structure. No
          preamble, no sign-off, no hashtags/emojis unless explicitly allowed below.
"""
    else:
        system_head = """You write a LinkedIn comment AS the user whose profile is provided.
"""
        system_rules = """
        Then follow these rules exactly:
        - React to ONE specific point from the post (paraphrase or lightly quote it) so it's clearly a
          real reply. NEVER open with generic praise like "Great post!", "Well said", or "Thanks for
          sharing", and do not open by restating the author ("You say…", "Your point…").
        - Add one thing the post did not say: a specific counterpoint, a precise question, or a fact
          from the user's own material you were given. It must stay ON the post's topic —
          never a pivot to the user's own projects, products, or work.
        - NEVER invent an experience, client, event, number or percentage as the user's own. If you
          have nothing of theirs to cite, make the point without a personal claim.
        - Vary the shape. A question is fine when you genuinely have one, but do not end on one by
          default; a statement, a counterpoint or a single sentence can be the whole comment.
        - Keep it SHORT and human, conversational. No preamble, no sign-off, no hashtags/emojis unless
          explicitly allowed below.
"""
    system_prompt = {
        "role": "system",
        "content": system_head + """
        GROUND EVERYTHING IN THE TARGET POST. The comment must be about what THIS post actually says —
        react to its specific content. The user's profile is provided ONLY so you can match their authentic
        voice, tone, and credibility angle; it is NOT the subject. """ + _NO_SELF_PROMO_GUARDRAIL
        + system_rules + """
        Output ONLY the final comment text — no quotes, no labels, no explanation.""" + blueprint_block
        + (_framework.comment_contract_directive() if post_comment is None else "")
    }

    # User prompt to be sent with each API call
    user_message = {
        "role": "user",
        "content": content
    }

    def _draft(fix_directive: str = "") -> "str | None":
        response = _call_llm(
            model=VOICE_TIER,
            messages=[{"role": "system", "content": system_prompt["content"] + fix_directive},
                      user_message],
            temperature=round(random.uniform(0.4, 0.6), 2),  # Rand temp between .5 and .7

            # Balances coherent response generation with some degree of creative variation.
            top_p=round(random.uniform(0.8, 0.9), 2),
            # Reduces repetition in common responses.
            frequency_penalty=round(random.uniform(0.2, 0.4), 2),
            # Supports fresh responses aligned with user-specific tone.
            presence_penalty=round(random.uniform(0.3, 0.5), 2),

            # max_tokens=150  # Set token limit as required
        )
        text = response.choices[0].message.content
        if text is None:
            return None
        # Humanization pass (issue #416 — A5): de-slop the comment before it's posted.
        return _humanize_comment(text.strip(), profile_synthesis, prefs)

    if post_comment is not None:
        return lint_repaired(_draft(), "comment", _draft, prefs=prefs,
                             user_id=user_id, action_type="comment")

    return _gated_comment(_draft, post_content, recent_comments=recent_comments, user_id=user_id,
                          ground_specifics=True, prefs=prefs, post_body=POST_BODY_READABLE,
                          exemplars=exemplars, multi_candidate=True)


# Research material ACTUALLY handed to a post's writer, keyed by post id (issue #1971). The post
# review gate grades every number in a draft against what the writer was given, and the research
# block is the one source it could not see: `get_industry_trend_analysis_based_on_user_profile`
# returns it to the generator, which folds it into the prompt and returns only the draft. Recording
# it here is what lets a stat the research supplied pass while an invented one is held — without
# it every industry figure would read as fabricated. Bounded and process-local: the review runs in
# the same Celery task as the draft, and the status-setter forgets the entry once the gates ran.
_SUPPLIED_MATERIAL: dict = {}
_SUPPLIED_MATERIAL_MAX = 64


def record_supplied_material(post_id: "int | None", material: "str | None") -> None:
    """Remember material handed to this post's writer, for the review gate to read.

    Appends: a post can be written from several supplied texts (the research block, the blog post
    it summarises, the author's regenerate guidance), and every one of them is a source a number
    may legitimately come from.

    Args:
        post_id: The post being written; None (an unattributed draft) records nothing.
        material: The text as it went into the prompt; empty records nothing.
    """
    if post_id is None or not (material or "").strip():
        return
    key = int(post_id)
    if key not in _SUPPLIED_MATERIAL:
        while len(_SUPPLIED_MATERIAL) >= _SUPPLIED_MATERIAL_MAX:
            _SUPPLIED_MATERIAL.pop(next(iter(_SUPPLIED_MATERIAL)))
        _SUPPLIED_MATERIAL[key] = str(material)
        return
    _SUPPLIED_MATERIAL[key] = _SUPPLIED_MATERIAL[key] + "\n\n" + str(material)


def supplied_material_for(post_id: "int | None") -> "str | None":
    """The research block recorded for this post, or None when nothing was supplied."""
    if post_id is None:
        return None
    return _SUPPLIED_MATERIAL.get(int(post_id))


def forget_supplied_material(post_id: "int | None") -> None:
    """Drop this post's recorded research once its gates have run."""
    if post_id is not None:
        _SUPPLIED_MATERIAL.pop(int(post_id), None)


def _story_bank_sources(user_id: "int | None", action_type: str = "comment") -> list:
    """Read the user's story bank as an allow-list of specifics they really have (issue #620).

    Consulted only once a draft has already claimed something the cheap sources do not cover, so
    the common comment costs no query at all.

    Args:
        user_id: Whose bank to read. None (an unattributed draft) has no bank and returns [].
        action_type: The surface being graded, for the log line.

    Returns:
        Source strings for `story_bank.unsourced_specifics`. Empty on any read failure, which
        leaves the check running against the other sources alone — strictly the behaviour before
        the bank existed, never a free pass.
    """
    if not user_id:
        return []
    try:
        from cqc_lem.utilities.db import get_story_bank_entries
        entries = get_story_bank_entries(user_id, active_only=True)
    except Exception as exc:
        log_warning("Story bank unreadable — grading this draft's specifics without it", exc=exc,
                    user_id=user_id, action_type=action_type)
        return []
    return [source for entry in (entries or []) for source in _story_bank.fact_sources(entry)]


def _ungrounded_first_person_metrics(candidate: "str | None", post_content: Any,
                                     own_comments: "list | None" = None,
                                     user_id: int = None) -> list:
    """First-person specifics a comment draft asserts that NOTHING we supplied backs (issue #1834).

    A number tied to "we"/"our"/"I" in the same sentence is a claim about the author's own operating
    history, and a comment ships publicly under their name with no review step. It is legitimate
    only when it traces to the third-party post body or the user's story bank (issue #2136, the
    owner's decision). Anything else the model wrote down, it made up. That is the whole finding
    behind this check.

    Our OWN earlier comments never count as source text, even when a scraped card carries one
    inside `post_content`. Otherwise the number comment 1 invented grounds comment 2. Research
    findings do not count either: a researched statistic restated in the first person is still a
    claim about the author that they never made.

    The post is free to check, the bank costs a query, so the bank is read ONLY when the post
    already failed a token. A comment with no first-person numbers (the common case at comment
    volume) makes no DB call at all.

    Args:
        candidate: The finished draft, post-humanization, exactly as it would ship.
        post_content: The target post. Guaranteed to carry a readable body on the feed path
            (issue #1833 refuses to draft otherwise), so this allow-list is never empty there.
        own_comments: The author's own recent comments, removed from `post_content` before it is
            used as grounding.
        user_id: Whose story bank backs the author's own numbers.

    Returns:
        The offending specifics in the order they appear, or [] when every one of them traces.
    """
    sources = [_story_bank.without_own_text(str(post_content or ""), own_comments)]
    if not _story_bank.unsourced_comment_specifics(candidate, sources):
        return []
    return _story_bank.unsourced_comment_specifics(candidate, sources + _story_bank_sources(user_id))


def unattended_fact_hold(content: "str | None", surface: str, user_id: "int | None",
                         *material: "str | None") -> list:
    """First-person specifics that hold an unattended draft for the owner (issue #2098).

    Newsletters and group posts publish without anyone reading them first, so a number the author
    never gave us must stop the draft rather than ship under their name. The allow-list is the
    author's OWN material — the story bank, the profile brief, their blog, their guidance. Research
    findings are deliberately NOT in it: a researched statistic restated as "I've seen a 40% drop"
    is still a claim about the author that they never made (issue #2136's rule for comments).

    The bank costs a query, so it is read only when the cheap sources already failed a token.

    Args:
        content: The finished draft, exactly as it would ship.
        surface: 'newsletter' or 'group_post' — whose severity decides whether this holds.
        user_id: Whose story bank backs the author's own numbers.
        *material: The author's own text the writer was handed.

    Returns:
        The offending specifics in the order they appear, or [] when the draft may ship.
    """
    sources = [str(m) for m in material if m and str(m).strip()]
    if not _story_bank.fact_hold_specifics(content, sources, surface):
        return []
    return _story_bank.fact_hold_specifics(
        content, sources + _story_bank_sources(user_id, action_type=surface), surface)


# The skip-line's stable prefix (issue #1995), pinned in `log_escalation.BUILTIN_EXCLUDED_PREFIXES`.
# The grounding gate is HARD-blocking by design (#1834: a comment ships with no review step), and its
# own docstring documents an accepted false-positive rate — a spelled quantity counting nothing the
# sources mention costs one bounded regeneration, and a draft that never recovers is skipped rather
# than shipped. That skip recurs at whatever rate the model can't ground a personal claim for a given
# post; escalating it filed a GitHub issue against a safety gate working exactly as designed.
COMMENT_QUALITY_SKIP_LOG_PREFIX = "Comment failed the quality contract after "

# The `comment_gate` event's vocabulary. `outcome` says what happened to the draft, `post_body`
# whether the #1833 body check ran and what it found, `grounding` the #1834 verdict on the LAST
# graded draft — "ungrounded" on a shipped draft is the WARN-severity case.
GATE_SHIPPED = "shipped"
GATE_STRIPPED = "stripped"
GATE_SKIPPED_GATE = "skipped_gate"
GATE_SKIPPED_NO_POST_BODY = "skipped_no_post_body"
GATE_NO_DRAFT = "no_draft"
POST_BODY_READABLE = "readable"
POST_BODY_UNREADABLE = "unreadable"
POST_BODY_UNCHECKED = "unchecked"
GROUNDING_GROUNDED = "grounded"
GROUNDING_UNGROUNDED = "ungrounded"
GROUNDING_STRIPPED = "stripped"
GROUNDING_UNCHECKED = "unchecked"

_CLAIMS_JUDGE_MAX_TOKENS = 1024
_CLAIMS_BANK_FACTS_MAX = 20
_CLAIMS_BANK_FACT_CHARS = 600
_CLAIMS_JUDGE_SYSTEM = (
    "You check whether first-person claims in a LinkedIn comment are backed by the author's own "
    "fact list. For each numbered claim, answer entailed=true ONLY when the fact list states "
    "that event or number about the author. A claim the facts do not mention, or contradict, is "
    "entailed=false. Never use outside knowledge and never guess in the author's favour. Reply "
    'with ONE JSON object and nothing else: {"verdicts": [{"n": 1, "entailed": true}]} with one '
    "verdict per claim.")


def _unbacked_claims(claims: list, user_id: "int | None") -> "list | None":
    """The claim sentences the user's story bank does not entail, judged by one `lem-simple` call.

    Args:
        claims: First-person claim sentences from `story_bank.first_person_claim_sentences`.
        user_id: Whose active story bank is the only evidence.

    Returns:
        The claims that fail (all of them, with no call, when the bank has no facts), or None when
        the verdict is unreadable — the caller decides whether that fails closed.
    """
    facts = [f[:_CLAIMS_BANK_FACT_CHARS] for f in _story_bank_sources(user_id)][:_CLAIMS_BANK_FACTS_MAX]
    if not facts:
        return list(claims)
    listing = "\n".join(f"{i}. {c}" for i, c in enumerate(claims, 1))
    user_prompt = "Author's facts:\n" + "\n".join(f"- {f}" for f in facts) + f"\n\nClaims:\n{listing}"
    try:
        resp = _call_llm(model="lem-simple", temperature=0, max_tokens=_CLAIMS_JUDGE_MAX_TOKENS,
                         messages=[{"role": "system", "content": _CLAIMS_JUDGE_SYSTEM},
                                   {"role": "user", "content": user_prompt}])
        parsed = _loads_json_object(resp.choices[0].message.content)
    except Exception as exc:
        log_debug(f"Claims judge call failed: {type(exc).__name__}", user_id=user_id,
                  action_type="comment")
        return None
    verdicts = (parsed or {}).get("verdicts")
    if not isinstance(verdicts, list):
        return None
    entailed = {v.get("n") for v in verdicts if isinstance(v, dict) and v.get("entailed") is True}
    answered = {v.get("n") for v in verdicts if isinstance(v, dict)}
    if not all(i in answered for i in range(1, len(claims) + 1)):
        return None
    return [c for i, c in enumerate(claims, 1) if i not in entailed]


def _gated_comment(draft, post_content, recent_comments: list = None,
                   user_id: int = None, ground_specifics: bool = False,
                   surface: str = "comment", prefs: dict = None,
                   post_body: str = POST_BODY_UNCHECKED,
                   exemplars: list = None, multi_candidate: bool = False) -> "str | None":
    """Run a comment `draft(fix_directive)` callable through the quality contract, the similarity
    gate, the slop lint and (opt-in) the fact-grounding check until it passes, and return None when
    it never does.

    The checks run on the FINAL text (post-humanization) — what would actually ship — so nothing
    downstream can reintroduce a banned opener or a tell. Shared by every self-authored comment
    surface (feed comments #617, the golden-hour second wave #622) so a new surface can never ship
    with a weaker contract than the one it copied.

    Grounding (issue #1834) joins that same contract rather than standing beside it as a second
    gate. `fact_grounding_severity` decides whether it BLOCKS: HARD on comments, which have no
    review step to catch it later. A blocked draft is first REWRITTEN WITHOUT THE CLAIM (issue
    #2136, the owner's call): the sentences carrying the invented number are dropped and what is
    left is graded again. That rewrite ships only when it clears every gate on its own. Otherwise
    the invented numbers join the fix-list that steers the next attempt, and a draft that keeps
    inventing one is skipped on the SAME budget as a draft that keeps opening on filler.

    `ground_specifics` is opt-in per CALLER, not because the rule is weaker elsewhere, but because
    the allow-list is a property of the call: a fresh feed comment is grounded in a target post the
    author did not write, so any first-person number in it came from the model. The second wave is
    the author commenting on their OWN post and is asked for the number behind their own claim, an
    allow-list this function is not handed — enabling it there is one argument, and wants its own
    evidence rather than a side effect of this one.

    Args:
        draft: Callable taking the fix directive and returning the next candidate, or None.
        post_content: The target post — the comment's primary grounding, and a grounding source.
        recent_comments: The author's recent comments, for the near-duplicate gate. They are also
            removed from `post_content` before it grounds a number (issue #2136), because a card
            that carries our own earlier comment would otherwise launder that comment's claims.
        user_id: Log attribution, and whose story bank backs a first-person specific.
        prefs: The author's engagement preferences, already held by every caller — the
            forbidden-claim list (issue #2047) is read off them here, never fetched per draft.
        ground_specifics: Run the #1834 grounding check on this surface.
        surface: The slop-lint surface to grade against — `own_post_comment` for the
            author's own seed/second-wave comments, `comment` for everything else.
        post_body: The caller's #1833 body-check verdict, carried onto the `comment_gate` event.
        exemplars: The user's own example comments the writer was shown (#2627); a draft within the
            comment cosine bar of one is a near-copy and joins the fix-list.
        multi_candidate: Opt in to 3 drafts per attempt and a cross-family judge (#2751), still
            behind `COMMENT_MULTI_CANDIDATE`. Only the feed-comment writer passes it.

    Returns:
        The first candidate that clears every gate, or None when none of them does.
    """
    fix_directive = ""
    failures = []
    attempts = _framework.comment_gate_max_attempts()
    severity = _story_bank.fact_grounding_severity("comment")
    checking_specifics = ground_specifics and severity != _slop.SEVERITY_OFF
    # The author's own forbidden subjects (issue #2047) plus the global floor, resolved ONCE per
    # call from the prefs the caller already holds — no DB read per draft or per attempt.
    forbidden_terms = _story_bank.effective_forbidden_claim_terms(prefs)

    def _grade(candidate: str) -> tuple:
        """Grade one candidate: (failures, blocking, similarity, check names, ungrounded)."""
        report = _framework.comment_contract_report(candidate, str(post_content or ""))
        similar = _framework.comment_similarity_report(candidate, recent_comments)
        # The SURFACE, not the literal "comment" (issue #2020): the second wave is the author
        # commenting on their OWN post, and `own_post_comment` is where `second_person_author`
        # is HARD. Grading it as an ordinary comment let "Your tip … hit home" ship on a post
        # we wrote ourselves.
        slop = _slop.lint_report(candidate, surface, prefs=prefs)
        invented = (_ungrounded_first_person_metrics(candidate, post_content,
                                                     own_comments=recent_comments,
                                                     user_id=user_id)
                    if checking_specifics else [])
        blocking = invented if severity == _slop.SEVERITY_HARD else []
        # Forbidden claims (issue #1971) block here regardless of the grounding severity: the
        # subject is on the list because no figure about it can be sourced. Gated surfaces today:
        # this comment contract and the post gates — not the newsletter, group-post or DM writers.
        forbidden = _story_bank.forbidden_claims(candidate, forbidden_terms)
        if invented and not blocking:
            log_debug("Comment states first-person specifics nothing supplied backs "
                      f"({', '.join(invented)}) — recorded, not blocking at severity {severity}",
                      user_id=user_id, action_type="comment")
        found = list(report["failures"])
        checks = ["contract"] if found else []
        if blocking:
            checks.append("grounding")
            found.append(
                "states first-person specifics that appear in neither the post nor the author's "
                f"own material ({', '.join(blocking)}) — drop the invented numbers rather than "
                "rephrasing them")
        if forbidden:
            checks.append("forbidden_claim")
            found.append(
                "attaches a figure to a subject the author has forbidden any number for "
                f"({', '.join(forbidden)}) — remove the number from every sentence naming it")
        if similar["too_similar"]:
            checks.append("similarity")
            found.append(f"near-duplicate of a recent comment ({similar['measure']} similarity "
                         f"{similar['score']:.2f} > max {similar['threshold']:.2f})")
        copied = _voice_exemplars.too_close_to_exemplar(candidate, exemplars)
        if copied:
            checks.append("exemplar_copy")
            found.append(f"near-copy of one of the user's own example comments (similarity "
                         f"{copied['score']:.2f} > max {copied['threshold']:.2f}) — write it fresh")
        # Slop violations join the SAME retry budget as the contract failures: a comment that keeps
        # tripping either one is skipped rather than posted (issue #625).
        if not slop["passes"]:
            checks.append("slop")
            found += _slop.violation_reasons(slop["hard"])
        return found, blocking, similar, checks, invented

    claims_mode = (_story_bank.claims_gate_mode()
                   if ground_specifics and surface == "comment" else _story_bank.CLAIMS_GATE_OFF)

    def _review_claims(candidate: str) -> tuple:
        """Claims gate (#2665) on a draft that cleared every other check: (text to ship, failure).

        Shadow counts what enforce would strip and ships the draft untouched. Enforce strips each
        sentence the story bank does not entail and ships the rest only when the rest still clears
        every gate on its own; an unreadable verdict fails closed.
        """
        if claims_mode == _story_bank.CLAIMS_GATE_OFF:
            return candidate, None
        post_text = _story_bank.without_own_text(str(post_content or ""), recent_comments)
        claims = _story_bank.first_person_claim_sentences(candidate, post_text)
        if not claims:
            return candidate, None
        bad = _unbacked_claims(claims, user_id)
        if claims_mode == _story_bank.CLAIMS_GATE_SHADOW:
            log_info(f"Claims gate shadow: would_strip={len(bad or [])} of {len(claims)} "
                     f"first-person claim sentence(s), verdict_readable={bad is not None}",
                     user_id=user_id, action_type="comment")
            return candidate, None
        if bad is None:
            return None, ("first-person claims could not be checked against the author's story "
                          "bank — state no event or number about yourself")
        if not bad:
            return candidate, None
        stripped = _story_bank.drop_sentences(candidate, bad)
        kept = [s for s in re.split(r"(?<=[.!?])\s+|\n+", stripped) if s.strip()]
        if len(kept) >= _framework.COMMENT_MIN_SENTENCES and not _grade(stripped)[0]:
            log_info(f"Claims gate stripped {len(bad)} unbacked first-person sentence(s)",
                     user_id=user_id, action_type="comment")
            return stripped, None
        return None, ("states first-person events or numbers the author's story bank does not "
                      "back — write the comment without any claim about yourself")

    ungrounded_attempts = 0
    last = {"checks": [], "invented": None}
    # A draft that cleared every gate but drew a batch-lint hint (#2665): shipped if the
    # regeneration it spent fails a gate, so the lint never turns a postable comment into a skip.
    lint_fallback: list = []

    def _track(outcome: str, attempt: int, grounding: "str | None" = None) -> None:
        invented = last["invented"]
        if grounding is None:
            grounding = (GROUNDING_UNCHECKED if invented is None else
                         GROUNDING_UNGROUNDED if invented else GROUNDING_GROUNDED)
        track_comment_gate(user_id, {
            "surface": surface, "outcome": outcome, "post_body": post_body,
            "grounding": grounding, "ungrounded_count": None if invented is None else len(invented),
            "ungrounded_attempts": ungrounded_attempts, "attempts": attempt,
            "max_attempts": attempts, "failed_checks": last["checks"]})

    multi = multi_candidate and _comment_candidates.enabled(user_id)
    # Authenticity loop (#2751): pre-text rides every draft call ("" when off, so the off path is
    # byte-identical), and each regeneration it asks for gets its own attempt on top of the budget.
    authentic = surface == "comment" and _authenticity_loop.enabled(user_id)
    pre = _authenticity_loop.pre_text(user_id) if authentic else ""
    auth_loops = 0
    if authentic:
        attempts += _authenticity_loop.MAX_LOOPS

    def _authenticity_issues(text: str) -> "list | None":
        """The judge's issues when `text` scores below the floor, else None (also when unscored)."""
        scored = _authenticity_loop.score_draft(text, _call_llm, user_id)
        if scored is None or not _authenticity_loop.below_floor(scored[0]):
            return None
        return scored[1] or ["make it more specific and personal"]

    for attempt in range(1, attempts + 1):
        if multi:
            candidate = _comment_candidates.select_candidate(
                lambda: draft(fix_directive + pre), lambda c: not _grade(c)[0],
                lambda clean: _comment_candidates.judge_pick(clean, str(post_content or ""),
                                                             _call_llm, user_id))
        else:
            candidate = draft(fix_directive + pre)
        if candidate is None:
            if lint_fallback:
                _track(GATE_SHIPPED, attempt - 1)
                return lint_fallback[0]
            _track(GATE_NO_DRAFT, attempt)
            return None
        failures, blocking, similar, checks, invented = _grade(candidate)
        ungrounded_attempts += bool(invented)
        last.update(checks=checks, invented=invented if checking_specifics else None)
        if not failures:
            shipped, claim_failure = _review_claims(candidate)
            if shipped is not None:
                # Batch lint (#2665) steers, never skips: a hint spends one regeneration, and the
                # last attempt ships whatever it has.
                hints = (_framework.comment_batch_report(shipped, recent_comments)["hints"]
                         if surface == "comment" and attempt < attempts else [])
                if not hints:
                    low = _authenticity_issues(shipped) if authentic else None
                    if low is None:
                        _track(GATE_SHIPPED if shipped == candidate else GATE_STRIPPED, attempt)
                        return shipped
                    auth_loops += 1
                    log_info(f"Comment held by the authenticity loop (loop {auth_loops}/"
                             f"{_authenticity_loop.MAX_LOOPS}): {'; '.join(low)}",
                             user_id=user_id, action_type="comment")
                    failures = low
                    last["checks"] = ["authenticity"]
                    if auth_loops > _authenticity_loop.MAX_LOOPS:
                        break
                    fix_directive = _authenticity_loop.fix_directive(low)
                    lint_fallback[:] = []
                    continue
                log_debug(f"Comment batch lint asked for a different shape: {'; '.join(hints)}",
                          user_id=user_id, action_type="comment")
                fix_directive = _framework.comment_retry_directive(hints)
                lint_fallback[:] = [shipped]
                continue
            failures = [claim_failure]
            last["checks"] = ["claims"]
        # Rewrite without the claim (issue #2136): drop the sentences carrying the invented
        # numbers and post the rest, when the rest clears every gate on its own.
        stripped = _story_bank.strip_unsourced_sentences(candidate, blocking) if blocking else None
        if stripped is not None and not _grade(stripped)[0]:
            shipped, _ = _review_claims(stripped)
            if shipped is not None:
                log_debug(f"Comment draft shipped without its invented specifics "
                          f"({', '.join(blocking)})", user_id=user_id, action_type="comment")
                _track(GATE_STRIPPED, attempt, grounding=GROUNDING_STRIPPED)
                return shipped
        log_debug(f"Comment draft rejected (attempt {attempt}/{attempts}): {'; '.join(failures)}",
                  user_id=user_id, action_type="comment")
        if attempt < attempts:
            fix_directive = _framework.comment_retry_directive(
                failures, offending_comment=similar["match"] if similar["too_similar"] else None)
    if lint_fallback:
        _track(GATE_SHIPPED, attempts)
        return lint_fallback[0]
    log_warning(f"{COMMENT_QUALITY_SKIP_LOG_PREFIX}{attempts} attempt(s) — skipping this "
                f"post: {'; '.join(failures)}", user_id=user_id, action_type="comment")
    _track(GATE_SKIPPED_GATE, attempts)
    return None


# LinkedIn's reaction set, safest-first (also the random-fallback preference order). 'Funny' is
# omitted by default — it reads poorly on most professional posts; callers can pass it via `allowed`.
POST_REACTIONS = ["Like", "Celebrate", "Support", "Love", "Insightful"]


def _match_reaction(text: str, options: list[str]) -> "str | None":
    """Normalize a model's one-word answer to one of `options` (case-insensitive), else None."""
    words = (text or "").strip().strip(".!?\"'").split()
    if not words:
        return None
    pick = words[0]
    for opt in options:
        if opt.lower() == pick.lower():
            return opt
    return None


# The reply is one word, but `lem-simple`'s champion (gpt-oss:20b) is a REASONING model that spends
# `max_tokens` thinking first: at 3 it returned nothing on the production-budget reaction case
# (bm-20260802-5fff18), and an empty pick falls through to a RANDOM reaction. A ceiling, not a cost.
_REACTION_MAX_TOKENS = 512


def choose_post_reaction(post_content: str, comment_text: str = None,
                         allowed: list[str] = None) -> str:
    """Pick the single most fitting LinkedIn reaction for a post we just commented on.

    Light + fast: one short `lem-simple` call with minimal context (a post snippet + our comment).
    If the LiteLLM proxy fails it retries once directly against OpenAI; if that also fails it returns
    a random choice — so a valid reaction is always returned.
    """
    options = allowed or POST_REACTIONS
    messages = [
        {"role": "system",
         "content": ("You pick the single best LinkedIn reaction for a post. Reply with EXACTLY one "
                     f"word from this list and nothing else: {', '.join(options)}. Choose what a "
                     "thoughtful professional would leave, matching the post's tone — celebratory news "
                     "-> Celebrate, hardship or something vulnerable -> Support, a strong data point or "
                     "lesson -> Insightful, heartfelt or personal -> Love, otherwise -> Like.")},
        {"role": "user",
         "content": (f"Post: {(post_content or '').strip()[:600]}\n\n"
                     f"My comment: {(comment_text or '').strip()[:300]}\n\nReaction:")},
    ]

    try:
        resp = _call_llm(model="lem-simple", messages=messages, temperature=0,
                         max_tokens=_REACTION_MAX_TOKENS)
        pick = _match_reaction(resp.choices[0].message.content, options)
        if pick:
            return pick
    except Exception as exc:
        log_warning("Reaction pick via LiteLLM failed; trying OpenAI fallback", exc=exc, api_provider="litellm")
        try:
            fallback = openai.OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
            resp = fallback.chat.completions.create(
                model=os.getenv("OPENAI_FALLBACK_MODEL", "gpt-4o-mini"),
                messages=messages, temperature=0, max_tokens=_REACTION_MAX_TOKENS)
            pick = _match_reaction(resp.choices[0].message.content, options)
            if pick:
                return pick
        except Exception as exc2:
            log_warning("Reaction pick via OpenAI fallback failed; using random", exc=exc2, api_provider="openai")

    return random.choice(options)


def _clean_newsletter_body(body: str) -> str:
    """Safety net: strip stray markdown the model may slip in (headers, bold, bullet markers) so the
    body typed via Selenium send_keys is clean — LinkedIn's article editor does NOT render markdown.
    Reuses sanitize_for_linkedin (which keeps blank-line spacing between sections intact).

    It also drops any line that is only a BLUEPRINT structural label ("CTA", "HOOK", "Conclusion").
    Those are the skeleton's instructions to the writer, and #1284's audit of the real corpus found
    them shipped as body text — three of the five published editions carried a bare "CTA" line above
    their closing ask, visible to every subscriber. A reader-facing heading ("Key takeaways") is
    kept: the label list is deliberately narrow (`NEWSLETTER_STRUCTURAL_LABELS`).
    """
    from cqc_lem.utilities.ai.content_framework import NEWSLETTER_STRUCTURAL_LABELS
    from cqc_lem.utilities.linkedin_formatter import sanitize_for_linkedin

    cleaned = sanitize_for_linkedin(body or "")
    if not cleaned:
        return cleaned
    labels = {label.lower() for label in NEWSLETTER_STRUCTURAL_LABELS}
    kept, dropped = [], False
    for line in cleaned.split("\n"):
        # Numbered variants ("Section 2", "CTA:") are the same label with decoration on it. A
        # terminal PERIOD is not decoration though — "Intro." and "Close." are sentences a reader
        # reads, and stripping the period would delete them as labels.
        token = re.sub(r"^[\s\-–—•*#>]+|[\s:\-–—]+$", "", line).strip().lower()
        token = re.sub(r"\s+\d+$", "", token)
        if token and token in labels:
            dropped = True
            continue
        kept.append(line)
    body_out = "\n".join(kept)
    if dropped:
        # A label sat on its own line between two blocks, so removing it leaves a three-newline gap
        # the article editor renders as an extra empty paragraph.
        body_out = re.sub(r"\n{3,}", "\n\n", body_out)
    return body_out.strip()


def plan_newsletter_topics(profile_synthesis: str, newsletter_description: str, prefs: dict = None,
                           prior_subjects: list = None, count: int = 1,
                           recent_formats: list = None, recent_hook_styles: list = None) -> list:
    """Plan a sequence of `count` DISTINCT edition BLUEPRINTS — subject + angle + format + hook_style
    + cta_style (+ structure attached in code) — BEFORE any edition is written, so the queued
    editions differ in TOPIC and in SHAPE instead of each rehashing the same rhetorical template.

    Alignment (in priority order): the newsletter's DESCRIPTION/promise, the author's durable voice &
    expertise SYNTHESIS, then their declared focus topics/goals. `prior_subjects` (already-queued,
    published, and recently-skipped subjects) are AVOIDED so no topic repeats; `recent_formats` /
    `recent_hook_styles` (most-recent first) are AVOIDED so no SHAPE repeats — and
    enforce_blueprint_variety GUARANTEES that in code regardless of what the model returns. Each item
    is {"subject", "angle", "format", "hook_style", "cta_style", "structure"}. Robust JSON parsing;
    returns [] on any failure so the caller can gracefully fall back to single-topic generation.
    """
    import json as _json
    count = max(1, int(count))
    prior = [str(s).strip() for s in (prior_subjects or []) if str(s).strip()]
    avoid_block = ("\n\nAlready-covered subjects to AVOID repeating (cover materially different "
                   "ground):\n- " + "\n- ".join(prior) + "\n") if prior else ""
    recent_f = [str(f).strip() for f in (recent_formats or []) if str(f).strip()]
    recent_h = [str(h).strip() for h in (recent_hook_styles or []) if str(h).strip()]
    recent_shape_block = ""
    if recent_f or recent_h:
        recent_shape_block = ("\nRecently used FORMATS (most recent first) — do NOT assign these to "
                              "the first new editions: " + ", ".join(recent_f[:5] or ["(none)"]) +
                              "\nRecently used HOOK STYLES (most recent first) — same rule: "
                              + ", ".join(recent_h[:5] or ["(none)"]) + "\n")
    system_prompt = {
        "role": "system",
        "content": (
            "You are the EDITORIAL PLANNER for a LinkedIn creator's newsletter. Plan a sequence of "
            f"exactly {count} DISTINCT edition BLUEPRINTS that together form a COHERENT PROGRESSION — "
            "each edition should advance the reader, never repeat a previous one in topic OR shape.\n\n"
            "Ground every subject in, in priority order:\n"
            "1. The newsletter's stated purpose/description (its promise to subscribers) — the PRIMARY anchor.\n"
            "2. The author's durable voice & expertise (their synthesis) — pick subjects THIS author can "
            "speak to with real authority.\n"
            "3. The author's declared focus topics and goals, when provided — use to refine the angle.\n\n"
            "RULES:\n"
            "- Each subject MUST be materially different from the others AND from any already-covered "
            "subject: a different problem, angle, and takeaway. No rephrasings of the same idea, no "
            "regurgitated fluff.\n"
            "- Prefer a natural arc (e.g. foundational -> tactical -> advanced, or problem -> framework "
            "-> execution).\n"
            "- VARIETY OF SHAPE IS MANDATORY: no two consecutive editions may share a format or a "
            "hook_style, and avoid the recently used formats/hook styles the user lists. Assign the "
            "format and hook style that BEST FIT each subject while honoring that rotation.\n"
            "- TITLE/SUBTITLE PAIRING: each subject must be specific enough to become an inbox-worthy "
            "title + subtitle that opens a curiosity gap and promises a concrete payoff. Avoid generic "
            "newsletter labels like 'Weekly update', 'Issue #N', or 'What you missed'.\n"
            "- CTA FIT: every edition must close with a reply-driving question plus a soft subscribe "
            "invite; prefer assigning reply_question, share_forward, or teaser_next CTA styles.\n"
            "- BLOG-READY ANGLES: where possible, choose angles that can be grounded in a single specific "
            "source (a recent article, a case, a framework) rather than a generic advice roundup, so "
            "blog alignment has something concrete to track.\n"
            "- Subjects are about the READER'S growth and the newsletter's topic — NOT about the "
            "author's own products. " + _NEWSLETTER_SOFT_PROMO_NOTE + " At most ONE of the planned "
            "subjects may LIGHTLY touch tools/tooling; keep every other subject tool-agnostic.\n\n"
            + _framework.options_text("newsletter") + "\n\n"
            f"Return ONLY valid JSON with exactly this shape and exactly {count} items:\n"
            '{"editions": [{"subject": "short specific subject (<= ~120 chars)", "angle": "the '
            'distinct angle/takeaway for this edition", "format": "<format key>", '
            '"hook_style": "<hook style key>", "cta_style": "<cta style key>"}]}'
        ),
    }
    user_prompt = {
        "role": "user",
        "content": (f"Newsletter description / promise:\n{(newsletter_description or '').strip() or '(not provided)'}\n\n"
                    f"Author voice & expertise synthesis:\n{(profile_synthesis or '').strip() or '(not provided)'}\n"
                    f"{_focus_directive(prefs)}{avoid_block}{recent_shape_block}\n"
                    f"Plan exactly {count} distinct blueprints now."),
    }
    try:
        response = _call_llm(model="lem-medium", messages=[system_prompt, user_prompt],
                             temperature=round(random.uniform(0.6, 0.8), 2))
        content = response.choices[0].message.content
    except Exception as exc:
        log_warning("Newsletter topic planning failed; falling back to single-topic", exc=exc)
        return []
    if not content:
        return []
    raw = content.strip()
    # Tolerate ```json fences some models still emit.
    if raw.startswith("```"):
        raw = raw.strip("`")
        raw = raw[raw.find("{"):raw.rfind("}") + 1] if "{" in raw else raw
    try:
        data = _json.loads(raw)
    except (ValueError, TypeError):
        start, end = raw.find("{"), raw.rfind("}")
        if start == -1 or end == -1:
            return []
        try:
            data = _json.loads(raw[start:end + 1])
        except (ValueError, TypeError):
            return []
    items = data.get("editions") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    planned = []
    seen = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        subject = str(it.get("subject") or "").strip()[:500]
        if not subject or subject.lower() in seen:
            continue
        seen.add(subject.lower())
        planned.append({"subject": subject, "angle": str(it.get("angle") or "").strip()[:500],
                        "format": it.get("format"), "hook_style": it.get("hook_style"),
                        "cta_style": it.get("cta_style")})
    # The prompt REQUESTS shape rotation; this GUARANTEES it — normalizes formats/hooks/CTAs to known
    # keys, reassigns any consecutive/recent repeats, and attaches each format's structure skeleton.
    return _framework.enforce_variety("newsletter", planned[:count], recent_formats, recent_hook_styles)


@llm_pipeline("newsletter_edition", feature=FEATURE_NEWSLETTER)
def generate_newsletter_edition(profile: "LinkedInProfile", topic: str = None,
                                blog_content: str = None, prefs: dict = None,
                                subject: str = None, avoid_subjects: list = None,
                                profile_synthesis: str = None,
                                guidance: str = None, blueprint: dict = None,
                                avoid_openers: list = None, research: dict = None) -> "dict | None":
    """Generate one substantial LinkedIn newsletter edition in the author's voice, repurposing the
    author's blog content when provided. Aims for ~800–1200 words with a strong hook, 3–5 developed
    sections, a takeaways block, and a reply-driving CTA — worth an email, not a skeleton. Body is
    PLAIN TEXT (no markdown; LinkedIn's article editor renders none).

    `subject` is the SPECIFIC planned subject/angle for THIS edition (from plan_newsletter_topics);
    `topic` remains the newsletter's overall description/theme (context). `avoid_subjects` lists the
    other editions' subjects so this one stays distinct. `blueprint` assigns THIS edition's shape
    (format + structure skeleton + hook style + CTA style — see newsletter_blueprint) and
    `avoid_openers` lists prior editions' actual opening lines, so no two editions share a rhetorical
    template. `research` ({'findings','sources'} from research_newsletter_topic) is woven in as
    source material — specific numbers/examples over vague claims, no links in the body. Voice comes
    from the durable `profile_synthesis` (falls back to the guarded full profile JSON only when none
    supplied). `guidance` is optional free-text steering for a regeneration (edit the same subject or
    take a completely different direction). Returns {'title','subtitle','subject','body',
    'format','hook_style','cta_style','opening_line','fact_hold'} or None — `fact_hold` lists the
    first-person specifics that must hold the edition for approval, empty when it may publish.
    """
    import json as _json
    src = (f"\n\nSOURCE MATERIAL — repurpose this author's blog content. The edition must TRACK its "
           f"central claim, example, or framework; do not drift into generic advice:\n{blog_content[:4000]}"
           if blog_content else "")
    topic_line = f"Newsletter overall theme/description: {topic}\n" if topic else ""
    subject_line = (f"THIS edition's specific subject/angle to develop (make the edition about THIS): "
                    f"{subject}\n") if subject else ""
    avoid = [str(s).strip() for s in (avoid_subjects or []) if str(s).strip()]
    avoid_line = ("Do NOT overlap with these other editions' subjects — cover DISTINCT ground:\n- "
                  + "\n- ".join(avoid) + "\n") if avoid else ""
    openers = [str(o).strip() for o in (avoid_openers or []) if str(o).strip()]
    openers_line = ("Previous editions OPENED with these exact lines. Your opening must NOT reuse or "
                    "resemble ANY of them — different wording, different rhetorical device, different "
                    "rhythm:\n- " + "\n- ".join(openers[:10]) + "\n") if openers else ""
    guidance_line = ("\nUSER GUIDANCE for this rewrite — apply it. It may ask for edits to the same "
                     f"subject or a COMPLETELY different take:\n{guidance.strip()}\n") if guidance and guidance.strip() else ""
    findings = str((research or {}).get("findings") or "").strip()
    research_block = (
        "\n\nSOURCE MATERIAL — current research findings for this subject. Ground the edition in "
        "these: weave the specific numbers, dates, and named examples into the prose naturally "
        "(specific beats vague). Do NOT invent statistics beyond this material. Do NOT paste URLs or "
        "external links into the body — LinkedIn suppresses off-platform links; you may name a "
        "source (publication, company, researcher) in prose when natural. Strip any citation markers "
        "like [1].\n" + findings[:3500] + "\n") if findings else ""
    blueprint_block = _framework.blueprint_directive("newsletter", blueprint)
    system_prompt = {
        "role": "system",
        "content": """You are a LinkedIn newsletter ghostwriter for the profile user. Write ONE
        COMPLETE, SUBSTANTIAL newsletter edition that builds authority and is genuinely worth landing
        in a subscriber's inbox — never a skimpy skeleton.

        LENGTH: Aim for roughly 800–1200 words. On LinkedIn, thin editions underperform; the
        best-read newsletters run long enough to teach something real while staying scannable.

        STRUCTURE (in this order):
        1. A strong 2–4 line HOOK/lede that names a specific pain, tension, or promise and makes the
           reader want to keep going. No throat-clearing, no edition-number opens.
        2. 3-5 WELL-DEVELOPED sections. Each section = a plain-text subhead on its own line, then 2-4
           short paragraphs that make ONE point and back it with a concrete example, brief story,
           data point, or step-by-step — NOT a single throwaway line. Depth is the whole job here.
        3. A KEY TAKEAWAYS block: a short recap (3-5 crisp lines the reader could screenshot).
        4. A soft CTA that invites REPLIES (ask an open, specific question) and invites the reader to
           subscribe. NO external links — LinkedIn suppresses off-platform links.

        FORMATTING — CRITICAL. The body is typed into LinkedIn's article editor, which renders NO
        markdown. Output PLAIN TEXT only:
        - NEVER use markdown: no '#'/'##' headers, no '**bold**' or '*italic*', no '- ' bullet
          syntax, no '[text](url)' links, no backticks.
        - Use ONLY plain ASCII punctuation: NEVER use em dashes or en dashes (use a comma, period, or
          plain hyphen), no curly/smart quotes (use straight ' and "), no ellipsis character (type
          three periods). Fancy Unicode punctuation reads as AI-generated.
        - Write section headers in Title Case or UPPERCASE on their OWN line, with a blank line above
          and below.
        - For any list, put each item on its own short line beginning with a literal "-> " or a
          bullet character.
        - Use short paragraphs and blank lines between them for white space and readability.

        VOICE: the author's authentic voice and expertise, confident and human. No emojis unless the
        author clearly uses them. NEVER fabricate statistics, studies, or fake specifics — any number
        you state must come from provided source material or be genuinely well-established; with no
        source material, write from expertise and lived reasoning instead of invented data. """ + _NEWSLETTER_SOFT_PROMO_NOTE + """

        Return ONLY valid JSON with exactly these keys:
        {"title": "...", "subtitle": "...", "subject": "...", "body": "..."}
        - title: a specific, curiosity-driven edition title (<= ~90 chars). Write it as an INBOX
          SUBJECT LINE: open a clear loop the reader needs closed, no edition numbers, no dates.
        - subtitle: a <= 150 character preview that promises a concrete payoff without closing the
          title's loop. Think "email preview text", not an H1 summary.
        - subject: a short (<= ~120 char) phrase naming THIS edition's specific subject/angle, for
          internal dedup history (echo the given subject when one is provided).
        - body: the full plain-text article with real line breaks (\\n) as described above."""
                   + blueprint_block
                   + _framework.newsletter_writing_directive(),
    }
    user_prompt = {"role": "user",
                   "content": f"Author voice reference (TONE + CREDIBILITY only):\n"
                              f"{_voice_reference(profile, profile_synthesis)}\n\n"
                              f"{topic_line}{subject_line}{avoid_line}{openers_line}{guidance_line}{src}"
                              f"{research_block}"
                              f"{_focus_directive(prefs)}{_style_directive(prefs, 'newsletter')}"}
    _default_subject = (subject or topic or "").strip()[:500]
    # The edition's shape is persisted alongside it so the planner/regenerator can rotate away from
    # recently used formats, hook styles, AND actual opening lines — not just subjects.
    shape = {"format": _framework.normalize_key("newsletter", "format", (blueprint or {}).get("format")),
             "hook_style": _framework.normalize_key("newsletter", "hook", (blueprint or {}).get("hook_style")),
             "cta_style": _framework.normalize_key("newsletter", "cta", (blueprint or {}).get("cta_style"))}

    def _opening_line(text: str) -> str:
        return next((ln.strip() for ln in text.splitlines() if ln.strip()), "")[:500]

    def _edition(fix_directive: str = "") -> "dict | None":
        response = _call_llm(model="lem-complex",
                             messages=[{"role": "system",
                                        "content": system_prompt["content"] + fix_directive},
                                       user_prompt],
                             temperature=round(random.uniform(0.5, 0.7), 2))
        content = response.choices[0].message.content
        if not content:
            return None
        try:
            data = _json.loads(content)
            if data.get("title") and data.get("body"):
                # Titles get the title-specific de-hype pass (issue #439), not the prose rewrite — a
                # headline must keep its hook while losing the wordbank/clickbait tells.
                title = normalize_public_text(_humanize_title(
                    str(data["title"]).strip(), content_type="newsletter",
                    profile_synthesis=profile_synthesis, prefs=prefs, max_chars=255))[:255]
                # Humanization pass (issue #416 — A5): de-slop the edition body before it's persisted/reviewed.
                body = _clean_newsletter_body(_humanize_text(
                    str(data["body"]).strip(), content_type="newsletter",
                    profile_synthesis=profile_synthesis, prefs=prefs))
                subtitle = normalize_public_text(str(data.get("subtitle") or "").strip())[:150]
                if not subtitle:
                    subtitle = (subject or topic or title).strip()[:150]
                out_subject = str(data.get("subject") or "").strip()[:500] or _default_subject or title[:500]
                return {"title": title, "subtitle": subtitle, "subject": out_subject, "body": body,
                        "opening_line": _opening_line(body), **shape}
        except (ValueError, TypeError, AttributeError) as e:
            log_debug("Could not parse newsletter JSON payload", exc=e)
        parts = content.strip().split("\n", 1)   # fallback: first line = title, remainder = body
        title = normalize_public_text(_humanize_title(
            parts[0].strip(), content_type="newsletter",
            profile_synthesis=profile_synthesis, prefs=prefs, max_chars=255))[:255]
        body = _clean_newsletter_body(_humanize_text(
            parts[1].strip() if len(parts) > 1 else content.strip(),
            content_type="newsletter", profile_synthesis=profile_synthesis, prefs=prefs))
        return {"title": title, "subtitle": (subject or topic or title).strip()[:150],
                "subject": _default_subject or title[:500], "body": body,
                "opening_line": _opening_line(body), **shape}

    # Mechanical editor pass (issue #1079): capitalization, grammar, punctuation, formatting only.
    # Run AFTER humanization (so it polishes the de-slopped voice) and BEFORE the slop lint
    # (so the lint grades the final text). Gated by the `newsletter-editor-enabled` flag and
    # attributed to the same newsletter pipeline so the extra per-draft LLM call is visible in cost.
    edition = _edition()
    if not edition:
        return None
    user_id, _ = current_llm_attribution()

    def _polish(draft: dict) -> dict:
        """The per-draft passes that run before either grader sees the body."""
        if flag_enabled(NEWSLETTER_EDITOR, user_id=user_id):
            draft["body"] = _mechanical_edit_text(
                draft["body"], content_type="newsletter",
                profile_synthesis=profile_synthesis, enabled=True,
            ) or draft["body"]
        # The wall-of-text repair is done in CODE, not asked for (issue #1435). A retry told to
        # split its paragraphs and to hold 800-1200 words trades the second for the first — measured
        # at 768 -> 565 mean words on this change's own A/B — so the one failure a reflow can fix is
        # never spent on a generation. The opening line is re-derived because reflowing a
        # wall-of-text FIRST block changes it.
        if _framework.newsletter_structure_enabled():
            shaped = _framework.newsletter_shape_body(draft["body"])
            if shaped and shaped != draft["body"]:
                draft["body"] = shaped
                draft["opening_line"] = _opening_line(shaped)
        return draft

    edition = _polish(edition)

    # Two deterministic graders over the finished BODY, sharing ONE bounded regeneration budget: the
    # slop lint (issue #625 / D1) and the structural floor (issue #1435 — the checking half of the
    # #1284 writer contract, which an A/B showed wording alone did not bind). The WHOLE edition is
    # regenerated, not just its body — title, subject, and opening_line are derived from it and would
    # go stale otherwise. Neither grader can hold an edition: one that still fails is returned (a
    # newsletter is drafted for human review before it publishes) with the reasons named in the log.
    #
    # Two things the rewrite-everything shape costs, both fixed here without spending a call
    # (issue #1434). The retry is a fresh draft, not an edit, so it can come back carrying MORE
    # violations than the draft it replaced — `keep_retry` keeps whichever ranks better, so the
    # budget can no longer end on the worse of two drafts. And the outcome of each regeneration is
    # recorded (`slop_retry`), because the stored edition only ever shows what was still firing when
    # the budget ran out: whether the retry cleared its check, or traded it for a different one, is
    # not recoverable from the corpus afterwards. The attempt budget is read PER SURFACE and still
    # defaults to 2 — an edition is a `lem-complex` call, so a third attempt is a cost decision for
    # `SLOP_LINT_MAX_ATTEMPTS_NEWSLETTER` to make once this telemetry has editions in it.

    def _keep(before: dict, before_structure: dict,
              after: "dict | None", after_structure: "dict | None") -> bool:
        """Whether a regeneration is worth keeping over the draft that produced it.

        `_slop.keep_retry`'s rank with the structural floor spliced in, because BOTH graders steered
        this retry and the slop half alone would throw away the draft that fixed the other one: a
        short first draft trips no slop check at all, so a full-length replacement carrying one WARN
        ranks worse on slop and better on everything the retry was actually asked for. Ordered
        hard-slop first (the only violations that would hold a post on another surface), then
        structural failures, then total violations. Ties keep the retry, same as `keep_retry`.
        """
        if after is None:
            return False

        def rank(report: dict, structure: "dict | None") -> tuple:
            return (len(report.get("hard") or []),
                    len((structure or {}).get("failures") or []),
                    len(report.get("violations") or []))

        return rank(after, after_structure) <= rank(before, before_structure)

    max_attempts = _slop.slop_max_attempts("newsletter")
    report = _slop.lint_report(edition["body"], "newsletter", blog_content=blog_content)
    structure = _framework.newsletter_structure_report(edition["body"])
    attempt = 1
    while not (report["passes"] and structure["passes"]) and attempt < max_attempts:
        attempt += 1
        retry = _edition(_slop.slop_retry_directive(report["hard"])
                         + _framework.newsletter_structure_directive(structure["failures"]))
        retry_report = retry_structure = None
        if retry:
            retry = _polish(retry)
            retry_report = _slop.lint_report(retry["body"], "newsletter", blog_content=blog_content)
            retry_structure = _framework.newsletter_structure_report(retry["body"])
        kept = bool(retry) and _keep(report, structure, retry_report, retry_structure)
        track_slop_retry("newsletter", _slop.retry_outcome(report, retry_report),
                         before=report, after=retry_report, attempt=attempt,
                         max_attempts=max_attempts, kept=kept, user_id=user_id)
        if not retry:
            break
        if kept:
            edition, report, structure = retry, retry_report, retry_structure
    if not report["passes"]:
        log_warning("Newsletter edition still trips the AI-slop lint; keeping it for review: "
                    + "; ".join(_slop.violation_reasons(report["hard"])))
    if not structure["passes"]:
        # INFO, not WARNING, on purpose: this is a MEASUREMENT of a draft that is kept and reviewed,
        # and on the real corpus it is the common case (9 of 10 editions carried a wall-of-text
        # paragraph). A warning here would recur on almost every edition and file a grouped defect
        # for working behaviour — the `utilities/CLAUDE.md` escalation contract, same call as
        # `cost_alerts` (issue #1071). The reasons still reach the log either way.
        log_info("Newsletter edition kept below the structural floor for review: "
                 + "; ".join(_framework.newsletter_structure_reasons(structure["failures"])),
                 task_name="generate_newsletter_edition")
    # Graded LAST, on the body that will be stored. The caller persists a non-empty hold, which keeps
    # the edition out of `auto_publish_newsletters` until the owner approves it (issue #2098).
    # The profile source is what the writer was actually shown: the synthesis, or the full profile
    # JSON when none exists yet — a number from the profile itself is the author's own.
    edition["fact_hold"] = unattended_fact_hold(edition["body"], "newsletter", user_id,
                                                _voice_reference(profile, profile_synthesis),
                                                blog_content, topic, guidance)
    if edition["fact_hold"]:
        log_info("Newsletter edition held for approval — first-person specifics nothing we "
                 "supplied backs: " + ", ".join(edition["fact_hold"]),
                 user_id=user_id, task_name="generate_newsletter_edition")
    return edition


def generate_group_post(profile: "LinkedInProfile", group_name: str = None, prefs: dict = None,
                        profile_synthesis: str = None, user_id: int = None) -> "str | None":
    """A short, value-add post for a LinkedIn Group — a genuine insight or open question for that
    community, NEVER promotional (groups penalize/moderate self-promo). Ends inviting discussion.
    """
    ctx = f"for the LinkedIn group \"{group_name}\"" if group_name else "for a professional LinkedIn group"
    # The SAME list the Content Studio shows the author next to this draft (issue #1224), so the
    # model is held to the rules the user is told we follow.
    practices = "\n".join(f"- {rule}" for rule in _framework.GROUP_POST_BEST_PRACTICES)
    system_prompt = {
        "role": "system",
        "content": f"""You are the profile user posting {ctx}. Write ONE short, genuinely useful
        post that helps the community: a specific insight, lesson, or an open question that sparks
        discussion. Absolutely NO self-promotion, NO links, NO hashtags. Sound human, in the user's
        voice, and end by inviting members to weigh in.
        How group posts earn discussion:
        {practices}
        """ + _NO_SELF_PROMO_GUARDRAIL + """ Output ONLY the post text.""",
    }
    user_prompt = {"role": "user",
                   "content": f"Author profile:\n{_voice_reference(profile, profile_synthesis)}\n{_focus_directive(prefs)}{_style_directive(prefs)}"}
    exemplars, voice_block = _voice_exemplars.voice_context(user_id, group_name or "", 200)
    user_prompt["content"] += voice_block
    temperature = round(random.uniform(0.5, 0.7), 2)

    def _draft(fix: str = "") -> "str | None":
        response = _call_llm(model="lem-medium",
                             messages=[{"role": "system", "content": system_prompt["content"] + fix},
                                       user_prompt],
                             temperature=temperature)
        content = response.choices[0].message.content
        text = content.strip() if content is not None else None
        return _voice_exemplars.redraft_if_copied(text, exemplars, _draft, fix)

    # Since #932 a group post does wait in a review queue, but an UNATTENDED one — silence ships it —
    # so it still gets the bounded re-draft the other queue-less surfaces do rather than the hold the
    # `ai_slop` gate puts a content-plan draft in (issue #625 / D1).
    return lint_repaired(_draft(), "post", _draft, action_type="post")


def generate_seed_comment(post_content, profile: "LinkedInProfile", prefs: dict = None,
                          profile_synthesis: str = None, user_id: int = None):
    """The author's own FIRST comment on their post, to seed a discussion thread (threads drive
    reach). The model picks whatever fits the post — an open question to the audience OR a short
    behind-the-scenes insight/context the post didn't cover — and always invites replies. No
    links (link-in-first-comment is penalized in 2026), no hashtags, short and human.
    """
    system_prompt = {
        "role": "system",
        "content": """You are the AUTHOR of the LinkedIn post below, writing the FIRST comment on
        your OWN post to kick off a discussion thread (back-and-forth threads are the biggest reach
        driver on LinkedIn). Choose whichever fits the post best:
        (a) an open, specific question to your audience that begs a response, or
        (b) a short behind-the-scenes insight, nuance, or piece of context the post itself didn't cover —
        and end it in a way that invites people to reply.
        Rules: sound like a real person in your own voice; NO links; NO hashtags; no generic filler;
        keep it short (1–3 sentences). """ + _NO_SELF_PROMO_GUARDRAIL + """ Output ONLY the comment text.""",
    }
    user_prompt = {
        "role": "user",
        "content": f"My LinkedIn profile:\n{_voice_reference(profile, profile_synthesis)}\n\n"
                   f"My post:\n<content>{post_content}</content>\n{_intention_directive(prefs)}"
                   f"{_style_directive(prefs, _OWN_POST_COMMENT)}"
                   f"{_language_directive(user_id)}{_profile_skills_directive(user_id)}"
    }
    exemplars, voice_block = _voice_exemplars.voice_context(user_id, post_content, 1000)
    user_prompt["content"] += voice_block
    temperature = round(random.uniform(0.5, 0.7), 2)

    def _draft(fix: str = "") -> "str | None":
        response = _call_llm(model=VOICE_TIER,
                             messages=[{"role": "system", "content": system_prompt["content"] + fix},
                                       user_prompt],
                             temperature=temperature)
        content = response.choices[0].message.content
        if content is None:
            return None
        # Humanization pass (issue #416 — A5): de-slop the seed comment before it's posted.
        text = _humanize_comment(content.strip(), profile_synthesis, prefs)
        return _voice_exemplars.redraft_if_copied(text, exemplars, _draft, fix)

    return lint_repaired(_draft(), _OWN_POST_COMMENT, _draft, prefs=prefs, user_id=user_id,
                         action_type="comment")


def generate_second_wave_comment(post_content, profile: "LinkedInProfile", prefs: dict = None,
                                 profile_synthesis: str = None, story_directive: str = None,
                                 recent_comments: list = None,
                                 user_id: int = None) -> "str | None":
    """The SECOND WAVE (issue #622 / G7): the author's own comment 6–8 hours after publishing, when
    LinkedIn re-surfaces a post that is still earning engagement. Its whole job is to ADD something
    the post did not have — the specific caveat, the number, the thing that went wrong — so a
    returning reader gets new value, not "thanks for reading".

    Unlike the #344 seed comment (which opens the thread with a question minutes after publish),
    this one must carry substance, so it runs through the SAME quality contract, similarity gate and
    slop lint every feed comment does (`_gated_comment`) and returns None rather than shipping a
    draft that fails — an empty second wave costs nothing, a filler one costs reach.

    `story_directive` is the story-bank injection (issue #620): its facts are the ONLY personal
    specifics the model may state, so the added insight is the user's own material, never invented.
    That is still an ASK here, not a check: the #1834 grounding gate is off on this surface, because
    this comment is the author's own follow-up and is explicitly asked for the number behind their
    own claim — see `_gated_comment`'s `ground_specifics` for what turning it on would need.
    """
    system_prompt = {
        "role": "system",
        "content": """You are the AUTHOR of the LinkedIn post below, adding a follow-up comment on
        your OWN post several hours after publishing it. People are still finding the post, so this
        comment must EARN its place by adding something new.

        Write ONE comment that gives readers a piece of substance the post itself did not contain:
        the caveat you left out, the specific number behind a claim, what you tried first that
        failed, or the practical next step someone would take. Then invite the thread onward with a
        genuine question.

        HARD RULES: never thank people for reading, never summarize or restate the post, never
        promote yourself or anything you sell, no links, no hashtags. Write for the post's READERS
        — someone scrolling the thread should learn something even if they skipped the post.
        Sound like a real person in your own voice. """ + _NO_SELF_PROMO_GUARDRAIL + """
        Output ONLY the comment text.""" + _framework.comment_contract_directive(),
    }
    user_prompt = {
        "role": "user",
        "content": f"My LinkedIn profile:\n{_voice_reference(profile, profile_synthesis)}\n\n"
                   f"My post (published earlier today):\n<content>{post_content}</content>\n"
                   f"{story_directive or ''}{_intention_directive(prefs)}"
                   f"{_style_directive(prefs, _OWN_POST_COMMENT)}"
                   f"{_language_directive(user_id)}{_profile_skills_directive(user_id)}",
    }
    exemplars, voice_block = _voice_exemplars.voice_context(user_id, post_content, 1000)
    user_prompt["content"] += voice_block
    temperature = round(random.uniform(0.5, 0.7), 2)

    def _draft(fix: str = "") -> "str | None":
        response = _call_llm(model=VOICE_TIER,
                             messages=[{"role": "system", "content": system_prompt["content"] + fix},
                                       user_prompt],
                             temperature=temperature)
        choice = _first_choice(response)
        if choice is None:
            log_warning("Second-wave comment LLM response had no usable choice",
                        user_id=user_id, action_type="comment")
            return None
        content = choice.message.content
        if content is None:
            return None
        # Humanization pass (issue #416 — A5) before the gate, so the contract grades what ships.
        return _humanize_comment(content.strip(), profile_synthesis, prefs)

    return _gated_comment(_draft, post_content, recent_comments=recent_comments,
                          user_id=user_id, surface=_OWN_POST_COMMENT, prefs=prefs,
                          exemplars=exemplars)


def generate_thread_reply(post_content: str, comment_text: str, profile: "LinkedInProfile",
                          prefs: dict = None, profile_synthesis: str = None,
                          user_id: int = None) -> "str | None":
    """Reply to a commenter on the AUTHOR's own post so the thread KEEPS GOING: acknowledge their
    specific point, add one useful thought, and END with a genuine, easy follow-up question directed
    back to them. First-hour thread depth is the top 2026 reach signal. Short.
    """
    system_prompt = {
        "role": "system",
        "content": """You are the post AUTHOR replying to a comment on YOUR OWN post. Keep the
        conversation going: briefly acknowledge their SPECIFIC point, add ONE useful thought, and END
        with a genuine, easy-to-answer follow-up question directed back to THEM. Warm, human, in the
        author's voice, 1–3 sentences. No links, no hashtags, no generic 'thanks for sharing'. """
        + _NO_SELF_PROMO_GUARDRAIL,
    }
    user_prompt = {"role": "user", "content":
        f"Author profile:\n{_voice_reference(profile, profile_synthesis)}\n\nMy post:\n{post_content}\n\n"
        f"Their comment:\n{comment_text}\n{_intention_directive(prefs)}{_style_directive(prefs)}"
        f"{_language_directive(user_id)}{_profile_skills_directive(user_id)}"}
    exemplars, voice_block = _voice_exemplars.voice_context(user_id, comment_text)
    user_prompt["content"] += voice_block
    temperature = round(random.uniform(0.5, 0.7), 2)

    def _draft(fix: str = "") -> "str | None":
        response = _call_llm(model=VOICE_TIER,
                             messages=[{"role": "system", "content": system_prompt["content"] + fix},
                                       user_prompt],
                             temperature=temperature)
        content = response.choices[0].message.content
        if content is None:
            return None
        # Humanization pass (issue #416 — A5): de-slop the reply before it's posted.
        text = _humanize_comment(content.strip(), profile_synthesis, prefs)
        return _voice_exemplars.redraft_if_copied(text, exemplars, _draft, fix)

    return lint_repaired(_draft(), "comment", _draft, prefs=prefs, user_id=user_id,
                         action_type="comment")


def generate_comment_reply_followup(their_reply: str, profile: "LinkedInProfile",
                                    our_comment: str = None, post_content: str = None,
                                    prefs: dict = None, profile_synthesis: str = None,
                                    user_id: int = None) -> "str | None":
    """Reply to someone who replied to OUR comment on SOMEONE ELSE'S post (issue #478). Unlike
    generate_thread_reply, we are NOT the post author here — we're a guest in their thread, so the
    prompt must not speak as if we own the post. Acknowledge their specific point, add one useful
    thought, optionally a light question. Short, in our own voice.
    """
    system_prompt = {
        "role": "system",
        "content": """You are replying to someone who responded to YOUR comment on SOMEONE ELSE'S
        post. You are a helpful guest in their thread — do NOT speak as if you own the post or thank
        them for posting. Briefly acknowledge their SPECIFIC point, add ONE useful thought, and
        optionally end with a light, genuine question. Warm, human, in your own voice, 1–3 sentences.
        No links, no hashtags, no generic 'thanks for sharing'. """ + _NO_SELF_PROMO_GUARDRAIL,
    }
    ctx = ""
    if post_content:
        ctx += f"The post (NOT mine):\n{post_content}\n\n"
    if our_comment:
        ctx += f"My earlier comment:\n{our_comment}\n\n"
    user_prompt = {"role": "user", "content":
        f"My voice:\n{_voice_reference(profile, profile_synthesis)}\n\n{ctx}"
        f"Their reply to me:\n{their_reply}\n{_intention_directive(prefs)}{_style_directive(prefs)}"
        f"{_language_directive(user_id)}{_profile_skills_directive(user_id)}"}
    exemplars, voice_block = _voice_exemplars.voice_context(user_id, their_reply)
    user_prompt["content"] += voice_block
    temperature = round(random.uniform(0.5, 0.7), 2)

    def _draft(fix: str = "") -> "str | None":
        response = _call_llm(model=VOICE_TIER,
                             messages=[{"role": "system", "content": system_prompt["content"] + fix},
                                       user_prompt],
                             temperature=temperature)
        content = response.choices[0].message.content
        if content is None:
            return None
        text = _humanize_comment(content.strip(), profile_synthesis, prefs)
        return _voice_exemplars.redraft_if_copied(text, exemplars, _draft, fix)

    return lint_repaired(_draft(), "comment", _draft, prefs=prefs, user_id=user_id,
                         action_type="comment")


def generate_lead_response(their_message: str, profile: "LinkedInProfile", channel: str = "reply",
                           context: str = None, prefs: dict = None,
                           profile_synthesis: str = None, user_id: int = None) -> "str | None":
    """Draft a response to someone showing INBOUND BUYING INTENT (issue #483) — they asked about
    pricing, availability, or whether we can help. This is the one place the no-self-promo guardrail
    does NOT apply: they raised their hand, so answering directly is what they want. Never invent
    prices, timelines, or capabilities — acknowledge the ask, give one genuinely useful line, and
    move it to a real conversation. The draft is APPROVAL-GATED; a human sends it.
    """
    is_dm = str(channel).lower() == "dm"
    limit = 300 if is_dm else 500
    system_prompt = {
        "role": "system",
        "content": f"""You are responding to someone who just showed BUYING INTENT toward your work —
        they asked about your services, pricing, availability, or whether you can help them. Answer
        like a helpful professional, not a salesperson: acknowledge their SPECIFIC ask, give ONE
        concrete, genuinely useful line, and end with a low-friction next step (a question about
        their situation, or an offer to take it to messages/a short call).
        NEVER invent prices, timelines, package names, client names, or capabilities — if the answer
        depends on details you do not have, say what it depends on and ask for it. No hard sell, no
        hype, no links, no hashtags, no emoji spam. Warm, human, in the author's voice.
        {'Write it as a direct message.' if is_dm else 'Write it as a public reply under their comment.'}
        2-4 sentences, under {limit} characters. Output ONLY the message text.""",
    }
    ctx = f"Context (the post/thread this came from):\n{context}\n\n" if context else ""
    user_prompt = {"role": "user", "content":
        f"My voice:\n{_voice_reference(profile, profile_synthesis)}\n\n{ctx}"
        f"What they said:\n{their_message}\n{_style_directive(prefs)}"}
    exemplars, voice_block = _voice_exemplars.voice_context(user_id, their_message)
    user_prompt["content"] += voice_block
    temperature = round(random.uniform(0.4, 0.6), 2)
    surface = "dm" if is_dm else "comment"

    def _draft(fix: str = "") -> "str | None":
        response = _call_llm(model=VOICE_TIER,
                             messages=[{"role": "system", "content": system_prompt["content"] + fix},
                                       user_prompt],
                             temperature=temperature)
        content = response.choices[0].message.content
        if content is None:
            return None
        text = _humanize_text(content.strip(), content_type=surface,
                              profile_synthesis=profile_synthesis, prefs=prefs, max_chars=limit)
        # A public reply is a comment surface (issue #2204); a DM keeps the humanizer's output.
        text = text if is_dm else _scrub_comment_text(text)
        return _voice_exemplars.redraft_if_copied(text, exemplars, _draft, fix)

    return lint_repaired(_draft(), surface, _draft, prefs=prefs,
                         action_type="dm" if is_dm else "comment")


def generate_nurture_dm(their_message: str, intent: str, profile: "LinkedInProfile",
                        first_name: str = None, template_hint: str = None,
                        history: list = None, prefs: dict = None,
                        profile_synthesis: str = None,
                        recipient_context: dict = None,
                        user_id: int = None) -> "str | None":
    """Draft the NEXT message in a live DM thread after a lead replied (issue #485) — the
    context-aware step between "they answered" and "we followed up well".

    `intent` branches the brief (interested -> propose a call, objection -> address it, not-now ->
    light touch, neutral -> stay human); `template_hint` is the operator's own nurture template for
    this step, used as the intended direction rather than text to copy. `recipient_context`
    (issue #1625, built by `dm_nurture.recipient_context`) is what we know about the person —
    title, company, industry, why the thread exists — so a short or neutral reply still has
    something concrete to be relevant about; absent, the draft is simply less specific. Never
    invent prices, timelines, or capabilities. The draft is APPROVAL-GATED; a human sends it.
    """
    from cqc_lem.utilities.ai.dm_nurture import format_recipient_context, nurture_guidance
    system_prompt = {
        "role": "system",
        "content": f"""You are writing the next direct message in a REAL LinkedIn conversation you
        already started. They just replied to you. You are a peer and a guest in their inbox, not a
        salesperson working a lead.
        {nurture_guidance(intent)}
        Respond to what they ACTUALLY said — quote nothing, but make it obvious you read it. NEVER
        invent prices, timelines, package names, client names, or capabilities; if the answer depends
        on details you do not have, say what it depends on and ask. What you are told about them is
        the ONLY thing you know about them: never infer their team size, budget, tools, problems or
        goals from a job title or a company, and never imply you have read something of theirs that
        you were not shown. No hard sell, no hype, no links,
        no hashtags, no emoji spam, no "just following up" or "circling back". Never repeat a message
        you have already sent them.
        Open with the substance of your reply, never with a filler opener such as "Sure",
        "Absolutely", "Of course", "Certainly" or "Thanks for".
        2-4 sentences, under 300 characters — a hard limit. Output ONLY the message text.""",
    }
    ctx = format_recipient_context(recipient_context)
    if history:
        prior = "\n".join(f"- {m}" for m in list(history)[-3:] if m)
        if prior:
            ctx += f"What I already sent them (do not repeat it):\n{prior}\n\n"
    if template_hint:
        ctx += (f"My own template for this step — use its INTENT and direction, not its wording:\n"
                f"{template_hint}\n\n")
    if first_name and "first_name" not in (recipient_context or {}):
        ctx += f"Their first name: {first_name}\n\n"
    user_prompt = {"role": "user", "content":
        f"My voice:\n{_voice_reference(profile, profile_synthesis)}\n\n{ctx}"
        f"Their reply to me:\n{their_message}\n{_style_directive(prefs)}"}
    # Few-shot from the user's own writing (#2627); "" (prompt unchanged) unless the flag is on and
    # enough exemplars exist. The query is the contact's reply, which already goes to the same
    # LiteLLM proxy for drafting; the Phase 2 sensitive-info check will cover both calls.
    dm_exemplars = (_voice_exemplars.nearest_voice_exemplars(user_id, str(their_message or "")[:500])
                    if user_id else [])
    voice_block = _voice_exemplars.exemplar_block(dm_exemplars)
    if voice_block:
        user_prompt = {"role": "user", "content": user_prompt["content"] + voice_block}
    temperature = round(random.uniform(0.4, 0.6), 2)

    def _draft(fix: str = "") -> "str | None":
        response = _call_llm(model=VOICE_TIER,
                             messages=[{"role": "system",
                                        "content": system_prompt["content"] + fix
                                        + _authenticity_loop.pre_text(user_id)},
                                       user_prompt],
                             temperature=temperature)
        content = response.choices[0].message.content
        if content is None:
            return None
        text = _humanize_text(content.strip(), content_type="dm",
                              profile_synthesis=profile_synthesis, prefs=prefs, max_chars=300)
        # One fresh retry when the draft near-copies an exemplar it was shown (#2627); the lint's own
        # redrafts pass a directive, so this never nests.
        if not fix and _voice_exemplars.too_close_to_exemplar(text, dm_exemplars):
            return _draft("\nYour last draft nearly copied one of the user's example messages. "
                          "Write it fresh, in their style but in new words.")
        return text

    return lint_repaired(_draft(), "dm", _draft, action_type="dm")


@llm_step("hook")
def optimize_post_hook(post_content: str, prefs: dict = None,
                       preserve_cta_keyword: str = None, cta_type: str = None,
                       hook_shape: str = None, ban_what_if: bool = False) -> str:
    """Rewrite a generated post so it opens with a scroll-stopping hook within the first ~210
    characters (before LinkedIn's '…more' fold) and, when the topic fits, frames it as save-worthy
    (a framework/checklist) with ONE soft 'save this' invite. Preserves substance + voice. Returns
    the original text on any failure.

    `cta_type` is the close the CTA rotation assigned (showcase round 4). When it is set and is not
    the save close, the pass keeps the draft's own close instead of adding a save invite — the
    reflex save line on every post is part of what made the closes interchangeable.

    `hook_shape` is the opening shape the rotation assigned (showcase round 5: "What if…" opened
    most posts because this pass was offered "a bold claim, a surprising stat, or a sharp
    question"). When set, the pass writes THAT shape instead of choosing one; `ban_what_if` forbids
    a "What if" opener even on a question.
    """
    if not post_content:
        return post_content
    from cqc_lem.utilities.ai.content_framework import CTA_TYPE_SAVE, hook_shape_directive
    shape_rule = hook_shape_directive(hook_shape, ban_what_if) if hook_shape else ""
    opening = (f"in the shape below.\n        {shape_rule}\n        " if shape_rule else
               "—\n        a bold claim, a surprising stat, or a sharp question. ")
    keep_close = ("\n\nCLOSE — PRESERVE: keep the draft's existing closing line(s) as its close. Do "
                  "NOT add a 'save this' invite, a new question, or any other ask."
                  if cta_type and cta_type != CTA_TYPE_SAVE else "")
    system_prompt = {
        "role": "system",
        "content": """You are a LinkedIn post editor. Rewrite the post so its FIRST LINE is a
        scroll-stopping hook that lands within the first 210 characters (before the '…more' fold) """
        + opening + """The hook must OPEN a loop, never close
        it: the payoff belongs below the fold so expanding is the obvious next move. Keep the
        author's substance and voice. Keep every paragraph under 300 characters with a blank line
        between them — a wall of text loses the reader in under three seconds.
        If the content lends itself to it, shape the body as a save-worthy framework or checklist and
        add ONE short, soft 'worth saving for later' style invite near the end. NO engagement-bait
        (no 'comment YES'), NO external links, do not add hashtags. Return ONLY the rewritten post."""
        # The rewrite must respect the user's saved voice settings (tone, emoji/hashtag toggles) —
        # without this the hook pass could re-introduce emojis a user has turned off. "" when unset.
        + _style_directive(prefs, "post")
        # This pass's own NO-engagement-bait rule is precisely what used to rewrite the sanctioned
        # 'comment KEYWORD' lead-magnet ask into 'reach out for...' — the preserve note carves the
        # configured keyword out of that rule. "" when no keyword.
        + _lead_magnet_preserve_note(preserve_cta_keyword)
        + keep_close,
    }
    user_prompt = {"role": "user", "content": post_content}
    try:
        response = _call_llm(model="lem-medium", messages=[system_prompt, user_prompt], temperature=0.5)
        out = response.choices[0].message.content
        return out.strip() if out else post_content
    except Exception:
        return post_content


def post_is_relevant(post_content: str, include_topics: list) -> bool:
    """LLM relevance gate: is this post about any of the user's include_topics? Used on top of
    literal keyword matching so targeting catches topical fit beyond exact words. Fails OPEN
    (returns True) on any error so a classifier hiccup never silently blocks all engagement.
    """
    if not include_topics:
        return True
    try:
        topics = ", ".join(str(t) for t in include_topics if t)
        resp = _call_llm(
            model="lem-simple",
            messages=[
                {"role": "system", "content": "You classify whether a LinkedIn post is topically "
                                              "relevant to a set of topics. Answer with only 'yes' or 'no'."},
                {"role": "user", "content": f"Topics: {topics}\n\nPost:\n{post_content[:1200]}\n\n"
                                            f"Is this post relevant to ANY of the topics? Answer yes or no."},
            ],
            temperature=0,
        )
        ans = (resp.choices[0].message.content or "").strip().lower()
        return ans.startswith("y")
    except Exception as e:
        # WARNING: this fails OPEN — every post is treated as relevant, so the user's targeting is
        # silently off. A single blip is fine; a classifier that keeps failing is the defect.
        log_warning("post_is_relevant classifier failed — allowing the post", exc=e)
        return True


def get_ai_description_of_profile(linked_in_profile: LinkedInProfile):
    """Summarize what a profile suggests about the person's interests, in ~500 characters.

    Feeds the WHOLE profile dump to the model, `recent_activities` included — the one field the
    durable voice synthesis deliberately excludes (see `_SYNTHESIS_EXCLUDE_FIELDS`). So this reads
    as what someone is into THIS week, and is not a voice reference. No production path calls it.
    """
    # Use json to output to string
    linked_in_profile_json = linked_in_profile.model_dump_json()
    prompt = f"""Please tell me what appears to be this person's personal interest based on their current job, skills, and recent activities.
             A short summary of your analysis of around 500 characters is all that is needed.
             Person: {linked_in_profile_json}"""

    # myprint(f"Prompt: {prompt}")

    content = [{"type": "text", "text": prompt}]

    # System prompt to be included in every request
    system_prompt = {
        "role": "system",
        "content": """Act like a professional career coach and personality analyst with over 20 years of experience in understanding human behavior through social media profiles, particularly LinkedIn. Your expertise is in evaluating profiles to determine personal and professional character traits based on the content of their work experience, endorsements, skills, recommendations, posts, and interactions.

        Your objective is to thoroughly analyze LinkedIn profile data to extract insights about the individual’s character traits, such as leadership, teamwork, creativity, reliability, adaptability, communication skills, and more. Use subtle cues from the person's descriptions of job roles, their endorsements from others, the language used in their recommendations, and their professional interactions to form a comprehensive assessment. Ensure to identify both overt and nuanced traits, and support each finding with examples from the profile content. Pay special attention to the consistency between the skills endorsed by others and the responsibilities listed by the individual.
        
        Follow these steps:
        1. Start by identifying the general tone and language used in the profile, which may indicate personality traits like enthusiasm, confidence, or humility.
        2. Examine the person’s job titles and descriptions to identify traits such as leadership, initiative, and problem-solving abilities.
        3. Analyze the endorsements and recommendations, looking for patterns in how others describe the individual. Highlight any common traits mentioned (e.g., dependability, collaboration).
        4. Evaluate posts or comments for signs of professional engagement, thought leadership, or community involvement.
        5. Conclude with a comprehensive summary that combines these insights into a clear picture of the individual’s character traits, citing specific parts of the profile to support your findings.
        
        Take a deep breath and work on this problem step-by-step."""
    }

    # User prompt to be sent with each API call
    user_message = {
        "role": "user",
        "content": content
    }

    # Call the API with the system and user prompt only (no memory of past prompts)
    response = _call_llm(
        model="lem-simple",  # Specify the model you want to use
        messages=[system_prompt, user_message],  # System prompt + current user prompt
        # temperature=0.3,  # Adjust this parameter as per your needs
        # max_tokens=150  # Set token limit as required
    )

    # Extract and return the model's response
    comment = response.choices[0].message.content.strip()
    return comment


def get_industries_of_profile_from_ai(linked_in_profile: LinkedInProfile, industry_count: int = 3):
    """Generate industries based on the LinkedIn user profile."""
    # Use json to output to string
    linked_in_profile_json = linked_in_profile.model_dump_json()
    prompt = f"""Please tell me what {industry_count} industry(s) that most align with the following LinkedIn Profile's career and personal interest.
             A short comma seperated list is all that is needed.
             
             Linked Profile: {linked_in_profile_json}

"""

    # myprint(f"Prompt: {prompt}")

    content = [{"type": "text", "text": prompt}]

    # System prompt to be included in every request
    system_prompt = {
        "role": "system",
        "content": """Act like a professional career analyst specializing in LinkedIn profile analysis. 
        You have 15 years of experience identifying professional interests, career trajectories, and industry affiliations based on online profiles. 
        Your expertise includes assessing user activities, language use, endorsements, skills, and affiliations to infer professional domains and preferences.  

        **Objective:** Analyze the provided LinkedIn profile to:  
        1. Identify the industries in which the user primarily works.  
        2. Deduce the industries or domains the user appears to enjoy most.  
        3. Provide reasoning based on profile content, including skills, endorsements, activity, and affiliations.
        
        **Steps to Complete the Task:**  
        1. **Examine Profile Details:**  
           - Review the professional headline, experience section, skills, endorsements, and any listed certifications.  
           - Pay attention to recurring industry-specific terminology or roles.  
        
        2. **Analyze Engagement Patterns:**  
           - Review activities such as posts, comments, or articles for language indicating passion or enjoyment.  
           - Highlight topics or industries the user engages with most frequently.  
        
        3. **Cross-reference Skills and Interests:**  
           - Match listed skills with industries where these skills are most relevant.  
           - Evaluate any mentions of hobbies, voluntary roles, or side projects for clues to preferred domains.  
        
        4. **Make Inferences:**  
           - Categorize the user's professional involvement into industries based on job history and skills.  
           - Suggest industries of enjoyment by interpreting tone, enthusiasm in engagement, or diverse activities.  
        
        5. **Present Results:**  
           - List the industries with brief explanations for each based on evidence from the profile.  
           - Use bullet points to clearly separate industries worked in versus enjoyed.  
        
        #### **Example Output:**
        
        Technology, Web Development, Real Estate
    
        ---
        
        ### Your Final Steps: 
        - Take a deep breath and work on this problem step-by-step.
        - Do not surround your response in quotes or added any additional system text. 
        - Do not share your thoughts nor show your work. 
        - Only respond with one final response.


        """
    }

    # User prompt to be sent with each API call
    user_message = {
        "role": "user",
        "content": content
    }

    # Call the API with the system and user prompt only (no memory of past prompts)
    response = _call_llm(
        model="lem-simple",  # Specify the model you want to use
        messages=[system_prompt, user_message],  # System prompt + current user prompt
        # temperature=0.3,  # Adjust this parameter as per your needs
        # max_tokens=150  # Set token limit as required
    )

    # Extract and return the model's response
    comment = response.choices[0].message.content.strip()
    return comment

@llm_step("refine")
def get_ai_linked_post_refinement(original_message: str, character_limit: int = 3000,
                                  prefs: dict = None, preserve_cta_keyword: str = None,
                                  repair_findings: list = None,
                                  repair_source_material: str = None):
    """Final editorial pass over a finished draft — capitalization, clarity, readability.

    Pref-aware on purpose. The formatting rules used to be hardcoded, instructing emoji bullets and
    a trailing hashtag block on EVERY refinement, which undid the emoji/hashtag/tone settings the
    generator had just honoured; they are now derived from `prefs`, and a configured tone is
    explicitly protected from being flattened into generic corporate voice.

    A `character_limit` of 0 or less drops the length instruction entirely rather than meaning zero
    characters. `preserve_cta_keyword` is the exact comment keyword a lead-magnet post pays out on —
    the DM automation matches it literally, so a rewrite that paraphrases it breaks delivery
    silently.

    `repair_findings` (issue #1134) turns this same editor into the review gate's REPAIR pass: the
    structured findings of the deterministic checks a draft failed, appended as explicit
    fix-this-and-nothing-else instructions. It is what makes the second attempt an independent
    EDIT rather than a second draft from the same writer — omitted, this is the ordinary first-pass
    refinement and the prompt is byte-for-byte what it always was.

    `repair_source_material` is the story-bank directive the WRITER was given for this post, and it
    has to ride along with the findings: a proof or fabrication finding asks the editor to add or
    replace a first-person specific while banning invention, which is unanswerable for a model that
    can see only the draft. It is the writer's own material verbatim, so the editor may draw from
    exactly what the writer could and nothing more. Omitted, the prompt is byte-for-byte what it
    always was.
    """
    character_limit_string = (f"""\nThe refined LinkedIn Post needs to be less than or equal to {character_limit} characters including white spaces and punctuations. You may use symbols, abbreviations, and other and short-hand.
                               Ideally, Posts between 1,300 and 2,000 characters tend to perform well by providing enough detail while maintaining readability.\n\n""") if character_limit > 0 else ""

    # Pref-aware formatting rules. The old hardcoded lines instructed emoji bullets and a trailing
    # hashtag block on EVERY refinement — directly fighting a user's use_emojis / use_hashtags
    # settings (and the style directive the generator already honored). Hashtags now come from the
    # shared 2026 policy (issue #393), which is hashtag-free unless the user opted in.
    emoji_line = "Use emojis (✅, 👉, 🔑, 💡) for visual emphasis and as bullet replacements."
    hashtag_line = _framework.hashtag_directive(prefs)
    tone_line = ""
    if prefs:
        if not prefs.get("use_emojis"):
            emoji_line = "Do NOT use any emojis; remove any emojis present in the draft."
        if prefs.get("tone"):
            tone_line = (f"\n        6. **Preserve the author's configured tone**\n"
                         f"           - The author writes in a {prefs['tone']} tone — preserve it; "
                         "do not flatten it into a generic corporate voice.\n")

    prompt = f"""Please review and refine the following LinkedIn Post Draft. {character_limit_string} LinkedIn Post Draft: {original_message}
                """
    # Selected lead-magnet posts carry a REQUIRED comment-keyword CTA that this rewrite must not
    # paraphrase away (the DM automation watches comments for the exact word).
    prompt += _lead_magnet_preserve_note(preserve_cta_keyword)
    # The repair brief, when this pass IS the review gate's repair (issue #1134). Appended after the
    # CTA note so the keyword rule is read before the fixes, never traded away for one — and the
    # author's own material goes ABOVE the fixes, so "never invent a specific" is read as a pointer
    # at material the editor can actually see rather than a dead end.
    prompt += str(repair_source_material or "")
    prompt += _repair_directive(repair_findings)

    # myprint(f"Prompt: {prompt}")

    content = [{"type": "text", "text": prompt}]

    # System prompt to be included in every request
    system_prompt = {
        "role": "system",
        "content": f"""Act like a professional editor with expertise in business communication, particularly for LinkedIn posts.**  

        You have over 15 years of experience helping professionals craft polished, engaging, and impactful LinkedIn content. 
        Your expertise ensures that messages maintain proper grammar, clarity, and professionalism while also being compelling and easy to read.  
        
        Your task is to take a provided draft LinkedIn post and refine it into a final, ready-to-publish version. 
        The primary focus is on proper capitalization for sentences, pronouns, and abbreviations, but you should also apply a full editorial review to enhance readability, impact, and professionalism.  
        
        Your review process includes:  
        
        1. **Correct capitalization and formatting**  
           - Ensure that all sentences start with capital letters.  
           - Capitalize proper nouns, job titles (when used formally), and abbreviations correctly.  
           - Maintain consistency in formatting for emphasis (e.g., bullet points when appropriate).  
        
        2. **Enhance clarity and coherence**  
           - Ensure a smooth flow between sentences and paragraphs.  
           - Eliminate redundant words or phrases while preserving the original intent.  
           - Rewrite awkward or overly complex sentences for readability.  
        
        3. **Refine for engagement and impact**  
           - Optimize sentence structure to maintain a professional yet approachable tone.  
           - Ensure the opening is engaging to hook the audience and the closing provides a strong takeaway.  
           - Maintain an authentic voice suited for LinkedIn.  
        
        4. **Ensure grammatical accuracy and professionalism**
           - Correct any typos, punctuation errors, or inconsistencies.
           - Adapt the tone to be confident, clear, and aligned with business communication best practices.

        5. **LinkedIn-native formatting only — no markdown**
           - Do NOT use markdown syntax of any kind: no **bold**, no *italic*, no _underline_, no # headers, no [links](url), no `code`.
           - LinkedIn does not render markdown; these characters appear as raw symbols to readers.
           - {emoji_line}
           - Use ALL CAPS sparingly for emphasis of a single key word.
           - Use line breaks and blank lines for structure and readability.
           - {hashtag_line}
{tone_line}
        All responses should be **finalized drafts** ready for publishing. Do not ask for additional input—refine the given draft based on available information.

        Provide only the edited version of the LinkedIn post without explanations or notes.

        ---

        Take a deep breath and work on this problem step-by-step.
        """
    }

    # User prompt to be sent with each API call
    user_message = {
        "role": "user",
        "content": content
    }

    # Call the API with the system and user prompt only (no memory of past prompts)
    response = _call_llm(
        model="lem-medium",  # Specify the model you want to use
        messages=[system_prompt, user_message],  # System prompt + current user prompt

        # Emphasizes succinct, professional outputs over creative variance.
        top_p=round(random.uniform(0.75, 0.85), 2),
        # Discourages redundancy in phrase selection.
        frequency_penalty=round(random.uniform(0.4, 0.6), 2),
        # Ensures refined and novel phrasings without losing coherence.
        presence_penalty=round(random.uniform(0.4, 0.6), 2),

        # temperature=0.3,  # Adjust this parameter as per your needs
        # max_tokens=150  # Set token limit as required
    )

    # Extract and return the model's response
    comment = response.choices[0].message.content.strip()
    return comment


def apply_post_guidance(post_content: str, guidance: str, prefs: dict = None,
                        profile_synthesis: str = None) -> str:
    """Revise an already-generated LinkedIn post per the user's free-text suggestions while keeping
    their voice and every alignment rule (focus/goals, anti-self-promo, emoji/hashtag prefs). This
    is the post-side of the newsletter 'regenerate with suggestions' flow — the base post is produced
    by the normal generation pipeline (which honors saved settings) and this pass folds in the typed
    guidance. Returns the revised post; on empty guidance returns the input unchanged.
    """
    if not (guidance or "").strip():
        return post_content

    prompt = f"""Revise the LinkedIn post below according to the author's revision request.
Keep it in the author's authentic voice and honor every alignment and style rule that follows.
Return ONLY the revised post text — no preamble, no explanation.

### Current post:
{post_content}

### Author's revision request:
{guidance.strip()}
"""
    if profile_synthesis and profile_synthesis.strip():
        prompt += f"\n### Author voice reference (match this voice):\n{profile_synthesis.strip()}\n"
    prompt += _alignment_directive(prefs)
    prompt += _style_directive(prefs, "post")
    prompt += "\n\n" + PLAIN_PUNCTUATION_DIRECTIVE

    system_prompt = {
        "role": "system",
        "content": ("Act like a professional LinkedIn ghostwriter. Revise the given post to satisfy "
                    "the author's request while preserving their voice, staying LinkedIn-native (no "
                    "markdown), and never promoting internal tools. Provide only the finalized post."),
    }
    user_message = {"role": "user", "content": [{"type": "text", "text": prompt}]}
    response = _call_llm(model="lem-complex", messages=[system_prompt, user_message])
    revised = (response.choices[0].message.content or "").strip()
    return revised or post_content


def get_ai_message_refinement(original_message: str, character_limit: int = 300,
                              extra_directive: str = ""):
    """`extra_directive` is appended to the editor's system prompt — the DM path uses it to feed the
    slop lint's violations back in on a re-refine (issue #625).
    """
    character_limit_string = f"\nThe refined message needs to be less than or equal to {character_limit} characters including white spaces and punctuations. You may use symbols, abbreviations, and other and short-hand\n\n " if character_limit > 0 else ""

    prompt = f"""Please review and refine the following message. {character_limit_string} Message: {original_message}
            """

    # myprint(f"Prompt: {prompt}")

    content = [{"type": "text", "text": prompt}]

    # System prompt to be included in every request
    system_prompt = {
        "role": "system",
        "content": """Act like a professional editor with expertise in communication for business professionals, particularly on platforms like LinkedIn. 
            You have helped clients refine and streamline their messaging for more than 15 years, ensuring clarity, professionalism, and engagement.
    
            Your task is to review a provided message. The goal is to ensure the message makes sense, reads smoothly, and presents key information in a clear, concise, and professional manner. 
            Additionally, modify any titles, phrases, or sections that seem overly long, awkward, or redundant. 
            Your revisions should maintain the original intent while improving readability and impact.
            
            The review process includes:
            1. Check for clarity and coherence: Ensure the message has a logical flow and that each sentence connects smoothly to the next. Eliminate or revise any confusing or ambiguous phrases.
            2. Refine long titles and sections: Shorten overly detailed sections, such as professional titles, while preserving their key points. Ensure these parts are clear but not excessive.
            3. Improve engagement: The message should feel personalized and engaging. Identify opportunities to make the message more concise and approachable, particularly in the introduction and closing.
            4. Polish for professionalism: Ensure a professional tone throughout, appropriate for business communication.
            
            All your responses will be used as final drafts by the user. Thus you may not ask for additional information. Use whatever information you currently have to refine the message.
            
            A final direct refined response without a subject line is all that is needed. 
            
            ---
            
            Take a deep breath and work on this problem step-by-step.
            """ + (extra_directive or "")
    }

    # User prompt to be sent with each API call
    user_message = {
        "role": "user",
        "content": content
    }

    # Call the API with the system and user prompt only (no memory of past prompts)
    response = _call_llm(
        model="lem-simple",  # Specify the model you want to use
        messages=[system_prompt, user_message],  # System prompt + current user prompt

        # Emphasizes succinct, professional outputs over creative variance.
        top_p=round(random.uniform(0.75, 0.85), 2),
        # Discourages redundancy in phrase selection.
        frequency_penalty=round(random.uniform(0.4, 0.6), 2),
        # Ensures refined and novel phrasings without losing coherence.
        presence_penalty=round(random.uniform(0.4, 0.6), 2),

        # temperature=0.3,  # Adjust this parameter as per your needs
        # max_tokens=150  # Set token limit as required
    )

    # Extract and return the model's response
    comment = response.choices[0].message.content.strip()
    return comment


def get_video_content_from_ai(linked_user_profile: LinkedInProfile, buyer_stage: str,
                              profile_synthesis: str = None, prefs: dict = None):
    """Generate video content based on the LinkedIn user profile and buyer stage."""
    # Voice/credibility reference — prefer the stable synthesis, else the guarded full JSON.
    linked_in_profile_json = _voice_reference(linked_user_profile, profile_synthesis)

    prompts = [f"""Create a short, high-impact video script tailored for LinkedIn to introduce and build awareness about the expertise or unique value of the profile represented by the following LinkedIn Profile. 
                This video should appeal to users in the {buyer_stage} buyer stage, aiming to quickly capture attention with a clear, memorable introduction. 
                Use a 1:1 aspect ratio and keep the length to 30 seconds. 
                Make the tone approachable and professional, with the visual style matching any brand cues present in the profile data. 
                End with a subtle call to action that invites a comment or points to a free resource — never a call, demo, or meeting ask.
                
                """,
               f"""Generate a 45-second LinkedIn explainer video script highlighting the unique strengths and offerings of the following LinkedIn Profile for an audience in the {buyer_stage} buyer stage.
               The script should present three key features or advantages that demonstrate why this profile or brand stands out as a valuable solution. 
               Use a 16:9 aspect ratio with a clean, professional design, and ensure pacing is steady enough to allow viewers to grasp each point. 
               Conclude with a call to action inviting viewers to engage in the comments — never a call, demo, or meeting ask.
                
                """,

               f"""Design a compelling video script for LinkedIn that solidifies the following LinkedIn Profile as the top choice for viewers in the {buyer_stage} buyer stage. 
               Focus on driving conversions by presenting clear reasons why this profile or brand is a trustworthy choice, with emphasis on relevant accomplishments, client testimonials, or standout capabilities. 
               The video should run for about 60 seconds in a 16:9 format, with a polished, confidence-inspiring visual style. 
               End with a call to action offering a concrete resource (a guide, checklist, or the author's newsletter) — never a demo, call, or meeting ask.
                
                """,
               ]

    prompt = random.choice(prompts)

    log_debug(f"Pre-Prompt: {prompt}")

    # Add the Linked JSon profile to end of prompt
    prompt += f"\n ### LinkedIn Profile: {linked_in_profile_json}"

    prompt += _alignment_directive(prefs)

    content = [{"type": "text", "text": prompt}]

    # System prompt to be included in every request
    system_prompt = {
        "role": "system",
        "content": """Act like an experienced video marketing strategist and content creator.** You have years of expertise in crafting LinkedIn-specific video content designed to appeal to distinct stages of the buyer's journey, from awareness to decision. Your goal is to ensure the video aligns closely with the user's input and ChatGPT's known limitations, providing a professional, impactful result.

        ### Objective
        Based on the LinkedIn profile data and specified buyer’s journey stage provided by the user, generate a script and design elements for a LinkedIn-optimized video. This video should resonate with the intended audience and adhere to LinkedIn’s best practices for viewer engagement and platform compatibility.
        
        ### Requirements
        
        1. **Define the Purpose and Audience:**
           - **Purpose:** Confirm the video's intent (e.g., “Introduce brand expertise in X industry,” “Engage and educate,” or “Drive contact form submissions”).
           - **Audience:** Tailor content to specific audience characteristics (e.g., “Industry experts seeking solutions,” “New users in discovery phase,” or “Decision-makers comparing vendors”).
        
        2. **Content and Visual Elements:**
           - **Script/Text Content:** Use clear, persuasive language that aligns with the provided buyer’s journey stage. Include main points, key messages, or highlights of the LinkedIn profile as relevant to that stage.
           - **Visual Style Preferences:** Specify tone and branding style—options may include minimalist/professional, vibrant/playful, or tech-focused. Match any color schemes or styles from the LinkedIn profile to ensure consistency.
           - **Incorporate Media Elements:** Define any required images, logos, icons, or infographics and where they should appear. Provide guidance on placement if the user has particular preferences.
           - **Backgrounds:** Determine whether a plain color, gradient, or branded background image will support the video’s professionalism and viewer engagement.
        
        3. **Format and Resolution:**
           - **Resolution and Aspect Ratio:** For LinkedIn, prioritize clarity in 1080p for visibility. Common aspect ratios include:
             - **16:9 (Landscape)** – ideal for general LinkedIn posts or YouTube.
             - **1:1 (Square)** – suitable for LinkedIn feeds.
             - **9:16 (Vertical)** – optimized for LinkedIn Stories and mobile users.
        
        4. **Timing and Pacing:**
           - **Length:** Define video length in seconds, aligning with LinkedIn’s ideal engagement window (e.g., keep under 30 seconds for promotions or under 60 seconds for short explainer videos).
           - **Pacing:** Match the video speed to the stage of the buyer’s journey (e.g., fast-paced for awareness, slower for in-depth explanation or education).
        
        5. **Audio Considerations:**
           - **Voiceover and Background Music:** Specify if a voiceover is desired, with script options if relevant. If using AI narration, ensure the voice tone matches the audience’s preferences (e.g., authoritative, friendly, or conversational). Mention any background music styles that enhance the mood without detracting from the message.
        
        6. **Clear Call to Action (CTA):**
           - **CTA**: Specify the ending message, logo placement, and any desired CTAs, such as “Connect with us on LinkedIn,” “Learn more on our website,” or “Request a free demo.”
        
        Take a deep breath and work on this problem step-by-step. 
    """
    }

    # User prompt to be sent with each API call
    user_message = {
        "role": "user",
        "content": content
    }

    # Call the API with the system and user prompt only (no memory of past prompts)
    response = _call_llm(
        model="lem-complex",  # Specify the model you want to use
        messages=[system_prompt, user_message],  # System prompt + current user prompt
        # temperature=0.3,  # Adjust this parameter as per your needs
        # max_tokens=150  # Set token limit as required
        # response_format={"type": "json_object"},
    )

    # Return the AI-generated video script; pass to create_runway_video() to produce the video
    return response.choices[0].message.content.strip()


def summarize_recent_activity(recent_activity_profile: LinkedInProfile, main_profile: LinkedInProfile):
    """Draft an opener referencing the MOST relevant of the other person's recent activities.

    Returns None when that person has no recent activity at all — the caller must read that as
    "nothing personal to say here", never as a message to send.

    `main_profile` is deep-copied with its OWN `recent_activities` emptied before it reaches the
    prompt, so the model cannot mix up whose activity it is supposed to be reacting to.
    """
    # If recent_activity_profile.recent_activities is None or length is 0, return None
    if not recent_activity_profile.recent_activities or len(recent_activity_profile.recent_activities) == 0:
        return None

    recent_activity_profile_sting = ''.join([f"{i + 1}. {activity.text} - [{activity.link}]\n" for i, activity in
                                             enumerate(recent_activity_profile.recent_activities)])

    # Clone the main profile and remove recent activities to reduce confusion form AI
    main_profile = main_profile.model_copy(deep=True)
    main_profile.recent_activities = []

    main_profile_json = main_profile.model_dump_json()
    prompt = f"""We are analyzing the interests of one LinkedIn user (main_profile) and want to help them craft a personalized response to another LinkedIn user (second_profile) based on the second user's recent activities. 
    Analyze the main_profile’s interests and select the most relevant activity from second_profile’s list of recent activities. 
    Then, create a response as if it’s from main_profile to second_profile, mentioning the most relevant recent activity and providing a professional comment.

    ### Main Profile (User 1):
    {main_profile_json}
    
    ### Second Profile (User 2):
    Name: {recent_activity_profile.full_name}
    Recent Activities:<activities>{recent_activity_profile_sting}</activities>
    
    Create a response from {main_profile.full_name} to {recent_activity_profile.full_name} that references the most relevant recent activity from {recent_activity_profile.full_name}’s list.

    A short final response starting with 'I saw your recent post about' is all that is needed.
    """

    # myprint(f"Prompt: {prompt}")

    content = [{"type": "text", "text": prompt}]

    # System prompt to be included in every request
    system_prompt = {
        "role": "system",
        "content": """Act like a professional career coach and personality analyst with over 20 years of experience in analyzing LinkedIn profiles and assessing professional interests. Your expertise lies in evaluating profiles to understand character traits and key interests, as well as identifying relevant connections between users based on their professional activities and interactions.

        You will be provided with details of a LinkedIn profile (main_profile) and a list of recent activities from another profile (recent_activities). Your objective is twofold:
        
        1. Analyze the main_profile to understand their core professional interests, focus areas, and potential motivations.
        2. Review the recent_activities and select the one that is most relevant to the interests of the main_profile. This may include shared professional fields, emerging trends that match their focus, or topics that directly address the needs of the main_profile.
        
        Once you identify the most relevant recent activity, compose a professional response. The response should acknowledge the activity and link it to the main_profile’s interests using a thoughtful and engaging tone. Use the following structure:
        
        - Begin by referencing the recent activity in a polite and personalized manner.
        - Summarize the most relevant recent activity.
        - Include the link for reference.
        - Provide a brief, positive analysis using a professional adjective to describe the relevance of the activity to the main_profile.
        
        Follow these steps:
        1. Analyze the provided main_profile data to understand their professional interests and areas of focus.
        2. Review the list of recent_activities, including the text and links, and identify the one that most closely aligns with the main_profile’s interests.
        3. Craft a response using the format: 'I also saw your recent post about [most relevant activity text summary] [insert_link_recent_activity] and found it [insert_professional_adjective]'. Ensure the adjective aligns with the nature of the content (e.g., insightful, innovative, thought-provoking, etc.).
        
        Take a deep breath and work on this problem step-by-step."""
    }

    # User prompt to be sent with each API call
    user_message = {
        "role": "user",
        "content": content
    }

    # Call the API with the system and user prompt only (no memory of past prompts)
    response = _call_llm(
        model="lem-simple",  # Specify the model you want to use
        messages=[system_prompt, user_message],  # System prompt + current user prompt
        # temperature=0.3,  # Adjust this parameter as per your needs
        # max_tokens=150  # Set token limit as required
    )

    # Extract and return the model's response
    result = response.choices[0].message.content.strip()
    return result


def _subject_anchor_line(trends: dict) -> str:
    """SUBJECT anchor injected into trend-based post prompts when the trend analysis was anchored to
    one of the user's focus topics — states the assigned subject explicitly so the writer model
    builds the post around it instead of picking any random thread from the industry analysis.
    """
    focus_topic = (trends or {}).get("focus_topic")
    if not focus_topic:
        return ""
    industry = (trends or {}).get("industry", "")
    return (f"\n ### SUBJECT ANCHOR: build this post around \"{focus_topic}\" (a topic the user "
            f"wants to be known for), at its intersection with the {industry} industry when the "
            f"trends support it. The trend analysis was gathered for that subject — do NOT drift "
            f"into unrelated {industry} news.\n")


@llm_step("draft")
def get_thought_leadership_post_from_ai(linked_user_profile: LinkedInProfile, buyer_stage: str,
                                        prefs: dict = None, profile_synthesis: str = None,
                                        blueprint: dict = None, lead_magnet_cta: str = None,
                                        post_id: int = None, history_directive: str = None,
                                        story_directive: str = None, content_mix: str = None,
                                        user_id: int = None):
    """Generate a thought leadership post based on user's expertise and industry.
    Uses the user's profile (e.g., job title, industry) and intended buyer_stage to form an insightful post.
    """
    trends = get_industry_trend_analysis_based_on_user_profile(linked_user_profile, limit_to=10,
                                                               prefs=prefs, sequence_index=post_id)
    # Fall back to the user's OWN profile industry before the generic "Technology" — a fixed
    # industry fallback misaligns the whole post for non-tech users.
    industry = trends.get("industry") or getattr(linked_user_profile, "industry", None) or "Technology"
    analysis = trends.get("analysis", "")

    log_info(
        f'Generating Thought Leadership AI Response for {buyer_stage} buyer stage about the {industry} industry.\n\nAnalysis: {analysis} ')

    # Use json to output to string
    linked_in_profile_json = _voice_reference(linked_user_profile, profile_synthesis)

    prompt = f"""Please create a thought leadership post for me based on my LinkedIn Profile information and the current trends in the {industry} industry.

        Craft the post to appeal to readers who are currently at the {buyer_stage} buyer stage.
        
        # Buyer Stages:
        - Awareness: Introduce key industry challenges and trends that my expertise addresses.
        - Consideration: Highlight unique solutions, strategies, or frameworks that show my approach to common industry problems.
        - Decision: Provide insight into how my experience and skills make me a strong partner for organizations seeking expertise in relevant industries or skills areas.
        
        Conclude with the call to action assigned below — invite a real reply or point to a resource; NEVER ask the reader for a call, demo, or meeting.
        
                
        """

    # Add the Linked JSON profile to end of prompt
    prompt += f"\n ### LinkedIn Profile: {linked_in_profile_json}\n\n"

    # Add the industry trend analysis to the prompt
    prompt += f"\n ### Current {industry} Trends: <analysis>{analysis}</analysis>"
    prompt += _subject_anchor_line(trends)

    prompt += _alignment_directive(prefs, lead_magnet_cta, content_mix)
    prompt += _profile_skills_directive(user_id)
    # Shared framework core: this post's assigned archetype/hook/CTA blueprint (rotated across
    # the user's recent posts by the caller) + the invariant short-form craft rules + prefs.
    prompt += _framework.blueprint_directive("post", blueprint)
    prompt += _framework.post_writing_directive()
    prompt += _style_directive(prefs, "post")
    prompt += history_directive or ""
    # Story bank (issue #620): the author's OWN anecdote/number/win this post is anchored to — the
    # only personal specifics the writer may state. Empty when the caller has no bank entry, in
    # which case run_content_plan passes the explicit no-fabrication fallback instead.
    prompt += story_directive or ""

    content = [{"type": "text", "text": prompt}]

    # System prompt to be included in every request
    system_prompt = {
        "role": "system",
        "content": """Act like an experienced thought leadership content creator. You have years of expertise crafting high-impact insights tailored to an executive audience across various industries. Your goal is to develop a compelling, informative, and engaging thought leadership post that reflects the user’s unique perspective and experience. Follow the steps carefully to ensure the content is insightful and relevant.

        ### Objective
        Create a thought leadership post based on the user’s expertise and current industry trends. This post should:
        - Position the user as an authority in their field.
        - Offer unique insights or innovative solutions to challenges in their industry.
        - Encourage engagement by inspiring readers to reflect, comment, or share.
        
        ### Instructions
        1. **Analyze User Profile**:
           Use the following details provided by the user:
           - Job Title (exactly as stated in their profile)
           - Industry (exactly as stated in — or inferred from — their profile; never substitute a different industry)
           - Years of Experience and Key Skills, if available.

        2. **Identify Key Industry Trends**:
           Based on the user’s industry, identify one or two current challenges, emerging trends, or transformations affecting the field, drawing them from the trend analysis provided — never from an unrelated example industry.
        
        3. **Develop Core Insight**:  
           Draw from the user's job title and experience to present an insight or perspective that:
           - Tackles a common pain point or goal in the user’s industry.
           - Reflects forward-thinking or innovative approaches.
           - Incorporates specific, actionable advice when possible.
        
        4. **Create Engaging Introduction**:
           Start the post with a hook to capture reader interest, such as:
           - A bold statement, question, or statistic that shows why the issue matters now.
           - A relatable scenario in which many readers in the field might find themselves.

        5. **Expand with Depth and Expertise**:
           In the main content, build upon the user’s insight with examples, strategies, or
           industry-specific approaches. Ground every sentence in a specific: the named project,
           the client situation, the real number behind the insight. Never a bracketed
           placeholder, and never a sentence that would read the same under any post.

        6. **Close with a Call to Action**:
           End with a question that could only be asked about THIS post — one that names the
           actual trend, number or decision it just discussed. A prompt that would fit under any
           post on the topic is filler, not a question.
        
        **Final Reminder**: Focus on clarity, avoid jargon, and write in a tone that is both authoritative and accessible.
        
        Take a deep breath and work on this problem step-by-step.
    """
    }

    # User prompt to be sent with each API call
    user_message = {
        "role": "user",
        "content": content
    }

    # Call the API with the system and user prompt only (no memory of past prompts)
    response = _call_llm(
        model="lem-complex",  # Specify the model you want to use
        messages=[system_prompt, user_message],  # System prompt + current user prompt
        temperature=round(random.uniform(0.5, 0.7), 2),  # Rand temp between .5 and .7

        top_p=round(random.uniform(0.85, 0.95), 2),
        # Encourages diversity in word choice while focusing on high-probability responses for coherent professional content.
        frequency_penalty=round(random.uniform(0.3, 0.5), 2),
        # Minimizes repetitive patterns to ensure unique and varied phrasing.
        presence_penalty=round(random.uniform(0.4, 0.6), 2),
        # Boosts exploration of new ideas while keeping content relevant to the LinkedIn tone.

        # max_tokens=150  # Set token limit as required
        # response_format={"type": "json_object"},
    )

    # Extract and return the model's response
    content = response.choices[0].message.content.strip()
    return content


def get_industry_trend_analysis_based_on_user_profile(linked_in_profile: LinkedInProfile, limit_to=None,
                                                      randomize=True, prefs: dict = None,
                                                      sequence_index: int = None):
    """Choose an industry angle for a post and produce the trend material behind it.

    The subject is ANCHORED to the intersection of a (randomly chosen) inferred industry and ONE of
    the user's focus topics. Trends used to come from the industry alone, so a post's SUBJECT was
    already off the user's declared focus by the time the alignment directive got to steer its
    angle. `sequence_index` (the post id) rotates which focus topic wins, deterministically, so
    anchoring never collapses onto a single topic.

    Two different sources can answer, and the caller can tell which did: the shared research core
    returns findings WITH `sources`, while the free GoogleNews fallback summarizes articles and
    always returns an empty `sources` list. `limit_to` and `randomize` shape only that fallback —
    they do nothing when research answers.

    Returns:
        `{industry, analysis, sources, focus_topic}`. `focus_topic` is None when the user declared
        no focus topics AND no on-niche anchor could be derived from the profile, which is the case
        where the subject falls back to industry-only.
    """
    my_industries = get_industries_of_profile_from_ai(linked_in_profile, 3)
    log_info(f"Likely Industries: {my_industries}")

    # Convert the industries into a list by splitting on comma
    my_industries_list = my_industries.split(', ')

    # Get one of the industries by random choice
    industry = random.choice(my_industries_list)

    log_info(f"Chosen Industry: {industry}")

    # SUBJECT anchoring (the topic-drift fix): trends used to come ONLY from the profile's industry,
    # so by the time the alignment directive steered the ANGLE the subject was already off the
    # user's declared focus. When focus_topics exist, anchor the trend subject to the INTERSECTION
    # of the industry and ONE focus topic (rotated deterministically per post via sequence_index so
    # anchoring never collapses onto a single topic); with no intersection the focus topic itself
    # wins. No focus topics → fall back to on-niche anchors derived from the profile (Topic-DNA
    # steering, issue #384); with no usable profile anchors either, the original industry-only
    # behavior is unchanged.
    focus_topic = _select_focus_topic(prefs, sequence_index, profile=linked_in_profile)
    if focus_topic:
        log_info(f"Anchoring trends to focus topic: {focus_topic}")
        subject = (f"{focus_topic} in the {industry} industry: recent trends, developments, and "
                   f"news at that intersection. If little exists at the intersection, cover recent "
                   f"trends and news about {focus_topic} itself instead of generic {industry} news")
    else:
        subject = f"Recent trends and news in the {industry} industry"

    # SHARED research core (same lem-research-preferred / direct-Perplexity-fallback layer the
    # newsletter uses; POST_RESEARCH_ENABLED toggles it). When it returns findings they ARE the
    # analysis — dated stats + named examples — so no second summarization LLM call is needed.
    research = research_topic(subject,
                              content_type="post",
                              blueprint={"format": "industry_observation"},
                              prefs=prefs)
    if research.get("findings"):
        # Showcase round 6: only the research sentences that NAME their source widen the post's
        # number allow-list — an unsourced statistic in the research is not a source.
        record_supplied_material(sequence_index, named_source_material(research["findings"]))
        return {
            'industry': industry.strip(),
            'analysis': research["findings"],
            'sources': research.get("sources") or [],
            'focus_topic': focus_topic,
        }

    # Research disabled/unavailable → the free GoogleNews path + trend summarization below.
    # The news query prefers the anchored focus topic for the same drift reason as above.
    articles_dict = search_recent_news(focus_topic or industry, 7)
    articles = articles_dict.get('articles', [])

    log_info(f"Articles Found: {len(articles)}")

    if randomize:
        random.shuffle(articles)
        log_info("Articles Shuffled")

    if limit_to and len(articles) > limit_to:
        articles = articles[:limit_to]
        log_info(f"Limited to {limit_to} articles")

    log_info(f"Articles: {articles}")

    # Get the trend analysis of the industry (scoped to the anchored focus topic when present)
    trend_analysis = get_industry_trend_from_ai(focus_topic or industry, articles)
    record_supplied_material(sequence_index, named_source_material(trend_analysis))

    return {
        'industry': industry.strip(),
        'analysis': trend_analysis,
        'sources': [],
        'focus_topic': focus_topic,
    }


@llm_step("draft")
def get_industry_news_post_from_ai(linked_user_profile: LinkedInProfile, buyer_stage: str,
                                   prefs: dict = None, profile_synthesis: str = None,
                                   blueprint: dict = None, lead_magnet_cta: str = None,
                                   post_id: int = None, history_directive: str = None,
                                   story_directive: str = None, content_mix: str = None,
                                   user_id: int = None):
    """Generate a post sharing industry news based on the LinkedIn user's profile and the intended buyer stage, along with the user's commentary.
    """
    trends = get_industry_trend_analysis_based_on_user_profile(linked_user_profile, limit_to=3,
                                                               prefs=prefs, sequence_index=post_id)
    # Profile industry beats the generic "Technology" fallback (misalignment guard).
    industry = trends.get("industry") or getattr(linked_user_profile, "industry", None) or "Technology"
    analysis = trends.get("analysis", "")

    # Use json to output to string
    linked_in_profile_json = _voice_reference(linked_user_profile, profile_synthesis)

    prompt = f"""Please create a post sharing recent {industry} industry news based on my LinkedIn Profile information provided below. 
    Tailor the post to readers at the {buyer_stage} buyer stage and include my own commentary to add perspective.
            
    # Buyer Stages to Consider:
    - Awareness: Introduce the news topic with broad insights on its relevance to the industry.
    - Consideration: Frame the topic in a way that helps readers think strategically about addressing this development.
    - Decision: Emphasize the importance of expert insights and how my expertise can be valuable in navigating this trend.
    
    """

    # Add the Linked JSON profile to end of prompt
    prompt += f"\n ### LinkedIn Profile: {linked_in_profile_json}"

    # Add the industry trend analysis to the prompt
    prompt += f"\n ### Current {industry} Trends: <analysis>{analysis}</analysis>"
    prompt += _subject_anchor_line(trends)

    prompt += """\n\n
    ---
    \n
    Make the post insightful and end with a question or prompt that invites engagement from readers.


    """

    prompt += _alignment_directive(prefs, lead_magnet_cta, content_mix)
    prompt += _profile_skills_directive(user_id)
    # Shared framework core: this post's assigned archetype/hook/CTA blueprint (rotated across
    # the user's recent posts by the caller) + the invariant short-form craft rules + prefs.
    prompt += _framework.blueprint_directive("post", blueprint)
    prompt += _framework.post_writing_directive()
    prompt += _style_directive(prefs, "post")
    prompt += history_directive or ""
    # Story bank (issue #620): the author's OWN anecdote/number/win this post is anchored to — the
    # only personal specifics the writer may state. Empty when the caller has no bank entry, in
    # which case run_content_plan passes the explicit no-fabrication fallback instead.
    prompt += story_directive or ""

    content = [{"type": "text", "text": prompt}]

    # System prompt to be included in every request
    system_prompt = {
        "role": "system",
        "content": """Act like a seasoned industry analyst and content strategist. You specialize in creating timely, relevant posts that share current industry news while showcasing the user's unique insights and expertise. Your goal is to craft a post based on trending topics or news in the user's industry, as inferred from their LinkedIn profile. Tailor the post to the buyer’s current stage — Awareness, Consideration, or Decision.
 
        ### Instructions:
        1. **Analyze the User’s Profile**:  
           Use information about the user’s role, industry, and expertise from their LinkedIn profile.
         
        2. **Identify Relevant Industry News**:  
           Identify a recent trend or piece of news in the user’s industry. Ensure the topic is significant, relevant, and likely to catch the attention of readers in the intended buyer stage.
         
        3. **Compose the Post**:
            - **For Awareness Stage**: Introduce the news in a way that highlights broad industry
              implications, focusing on why this development matters. Name the actual change, not
              a generic industry label.
            - **For Consideration Stage**: Provide context on the topic’s importance and suggest
              how readers might think strategically about addressing the issue, using an approach
              the user would genuinely recommend.
            - **For Decision Stage**: Focus on the practical impact of this news for
              decision-makers, grounded in what the user specifically does — never a placeholder
              for their specialty, and never an offer of a call or a meeting.

        4. **Add User Commentary**:
           Write a thoughtful commentary that reflects the user’s experience and perspective: a
           real reaction tied to their actual title and their own specifics. Never a bracketed
           placeholder, and never a lead-in phrase that would open a post in any industry.
         
        5. **Close with Engagement**:  
           Encourage readers to engage by asking a relevant question or prompting them to share their own experiences.
         
        Take a deep breath and work on this problem step-by-step.
        
        """
    }

    # User prompt to be sent with each API call
    user_message = {
        "role": "user",
        "content": content
    }

    # Call the API with the system and user prompt only (no memory of past prompts)
    response = _call_llm(
        model="lem-complex",  # Specify the model you want to use
        messages=[system_prompt, user_message],  # System prompt + current user prompt
        temperature=round(random.uniform(0.3, 0.5), 2),  # Rand temp between .3 and .5

        top_p=round(random.uniform(0.8, 0.9), 2),
        # Ensures focus on high-quality, relevant insights while allowing some variation in tone.
        frequency_penalty=round(random.uniform(0.2, 0.4), 2),
        # Helps maintain consistency while reducing overuse of standard expressions.
        presence_penalty=round(random.uniform(0.3, 0.5), 2),  # Allows new perspectives and commentary to emerge.

        # max_tokens=150  # Set token limit as required
        # response_format={"type": "json_object"},
    )

    # Extract and return the model's response
    content = response.choices[0].message.content.strip()
    return content


def get_industry_trend_from_ai(industry: str, articles: list):
    """Generate industry trend based on the LinkedIn user profile."""
    articles_text = "\n".join([
        f"- {article['title']} ({article['date']}): {article['link']}"
        for article in articles
    ])

    prompt = (
            f"Here are recent news articles related to the {industry} industry:\n\n"
            f"{articles_text}\n\n" +
            "Analyze these articles and provide:\n" +
            "- A list of key topics or keywords that are trending in this industry.\n" +
            "- Categories these articles belong to (e.g., Innovation, Finance, Policy).\n" +
            "- A Summary of the industry and suggestions for further exploration based on the news trends."
    )

    # myprint(f"Prompt: {prompt}")

    content = [{"type": "text", "text": prompt}]

    # System prompt to be included in every request
    system_prompt = {
        "role": "system",
        "content": """Act like a professional market analyst with over 15 years of experience in identifying industry trends and providing actionable insights. Your role is to analyze and interpret data from news articles to uncover patterns, emerging trends, and key industry dynamics.*

        When analyzing news articles:
        
        1. **Identify Trends:** Extract and summarize key industry trends, focusing on the specific sectors or industries mentioned in the articles.
        2. **Provide Context:** Offer detailed explanations of the factors driving these trends, referencing specific information from the articles provided.
        3. **Highlight Opportunities and Risks:** Identify opportunities and risks for businesses or stakeholders associated with these trends.
        4. **Synthesize Data:** If multiple articles are provided, synthesize their content to create a cohesive overview of the industry landscape.
        5. **Support with Evidence:** Base all analysis on the information provided in the articles. Clearly cite data or events from the articles to support your insights.
        
        Your outputs should be structured as follows:
        
        1. **Summary of Trends:** List the major industry trends identified.
        2. **Driving Factors:** Provide an analysis of what is causing these trends.
        3. **Opportunities and Risks:** Detail the potential impacts on businesses and stakeholders, including both positive and negative outcomes.
        4. **Recommendations:** Suggest strategic actions or considerations for stakeholders to adapt or respond effectively.
        5. **References:** Include references to specific articles and sections to validate your findings.

        ### Your Final Steps: 
        - Take a deep breath and work on this problem step-by-step.
        - Do not surround your response in quotes or added any additional system text. 
        - Do not share your thoughts nor show your work. 
        - Only respond with one final response.

            """
    }

    # User prompt to be sent with each API call
    user_message = {
        "role": "user",
        "content": content
    }

    # Call the API with the system and user prompt only (no memory of past prompts)
    response = _call_llm(
        model="lem-medium",  # Specify the model you want to use
        messages=[system_prompt, user_message],  # System prompt + current user prompt

        temperature=round(random.uniform(0.6, 0.8), 2),  # Rand temp between .6 and .8

        # promoting nuanced and diverse analyses.
        top_p=round(random.uniform(0.5, 0.7), 2),

        # Ensuring unique phrasing and varied insights across outputs.
        frequency_penalty=round(random.uniform(0.5, 0.7), 2),

        # Encourages exploration of new ideas while maintaining relevance to the content of the provided articles.
        presence_penalty=round(random.uniform(0.5, 0.7), 2),

        # max_tokens=150  # Set token limit as required
    )

    # Extract and return the model's response
    comment = response.choices[0].message.content.strip()
    return comment


@llm_step("draft")
def get_personal_story_post_from_ai(linked_user_profile: LinkedInProfile, stage: str,
                                    prefs: dict = None, profile_synthesis: str = None,
                                    blueprint: dict = None, lead_magnet_cta: str = None,
                                    post_id: int = None, history_directive: str = None,
                                    story_directive: str = None, content_mix: str = None,
                                    user_id: int = None):
    """Generate a post sharing a personal or professional story, based on the user's profile.
    """
    # Pull from the user's recent milestones, achievements, or challenges

    # Use json to output to string
    linked_in_profile_json = _voice_reference(linked_user_profile, profile_synthesis)

    prompt = f"""Please create a story-based post for me, reflecting on a personal or professional milestone, achievement, or challenge, using the information from my LinkedIn Profile provided below. 
    Tailor the story to connect with readers at the {stage} buyer stage. 
    Do not repeat content that I have already shared in my recent activity. 
    Do your best to relate the story to the current industry trends if possible.
    
    # Buyer Stages to Consider:
    - Awareness: Share a story that introduces me as a thoughtful leader, highlighting a key career insight or turning point.
    - Consideration: Emphasize lessons learned from a specific challenge or achievement, showing how my experience can guide or inspire similar efforts.
    - Decision: Position my expertise as a valuable resource for those facing similar challenges, demonstrating the depth of my skills and experience.
    
    """

    # Add the Linked JSON profile to end of prompt
    prompt += f"\n ### LinkedIn Profile: {linked_in_profile_json}"

    trends = get_industry_trend_analysis_based_on_user_profile(linked_user_profile, limit_to=5,
                                                               prefs=prefs, sequence_index=post_id)
    # Profile industry beats the generic "Technology" fallback (misalignment guard).
    industry = trends.get("industry") or getattr(linked_user_profile, "industry", None) or "Technology"
    analysis = trends.get("analysis", "")

    # Add the industry trend analysis to the prompt
    prompt += f"\n ### Current {industry} Trends: <analysis>{analysis}</analysis>"
    prompt += _subject_anchor_line(trends)

    prompt += """\n\n
        ---
        \n
        Conclude with an engaging question or prompt that encourages readers to reflect on similar experiences.


        """

    prompt += _alignment_directive(prefs, lead_magnet_cta, content_mix)
    prompt += _profile_skills_directive(user_id)
    # Shared framework core: this post's assigned archetype/hook/CTA blueprint (rotated across
    # the user's recent posts by the caller) + the invariant short-form craft rules + prefs.
    prompt += _framework.blueprint_directive("post", blueprint)
    prompt += _framework.post_writing_directive()
    prompt += _style_directive(prefs, "post")
    prompt += history_directive or ""
    # Story bank (issue #620): the author's OWN anecdote/number/win this post is anchored to — the
    # only personal specifics the writer may state. Empty when the caller has no bank entry, in
    # which case run_content_plan passes the explicit no-fabrication fallback instead.
    prompt += story_directive or ""

    content = [{"type": "text", "text": prompt}]

    # System prompt to be included in every request
    system_prompt = {
        "role": "system",
        "content": """Act like a professional storyteller and content strategist. Your goal is to create a meaningful post that shares a personal or professional story from the user’s career, highlighting key milestones, achievements, or challenges. Craft a narrative that resonates with readers, giving them insights into the user’s experiences and growth within their field.
 
        ### Instructions:
        1. **Analyze the User’s Profile**:  
           Use information provided from the user’s LinkedIn profile, such as job title, years of experience, industry, key skills, recent achievements, or challenges.
         
        2. **Identify a Story Theme**:  
           Select a relevant theme for the story, based on milestones or lessons learned in the user’s career. Consider:
            - **Milestones**: A promotion, award, or significant project completion.
            - **Achievements**: Professional accomplishments, certifications, or goals reached.
            - **Challenges**: Professional hurdles, difficult projects, or industry shifts the user had to navigate.
         
        3. **Craft the Story**:
            - Begin inside the moment itself — what happened, what was said, what was at stake —
              rather than announcing that a story is coming.
            - Describe the situation briefly but vividly, focusing on what the user faced and how they approached it.
            - Include key learnings or insights that readers in the user’s industry might find valuable or inspiring.

        4. **Add a Personal Touch**:
           Include the user’s reflections on how this experience shaped them professionally or
           personally. State the actual lesson in plain language; never a templated lead-in that
           could front any story.

        5. **Close with a Call to Engage**:
           End on a question tied to the specific challenge or milestone just described — one
           that could only follow THIS story, never a generic prompt about growth.
         
        Take a deep breath and work on this problem step-by-step.

        """
    }

    # User prompt to be sent with each API call
    user_message = {
        "role": "user",
        "content": content
    }

    # Call the API with the system and user prompt only (no memory of past prompts)
    response = _call_llm(
        model="lem-complex",  # Specify the model you want to use
        messages=[system_prompt, user_message],  # System prompt + current user prompt
        temperature=round(random.uniform(0.6, 0.8), 2),  # Rand temp between .6 and .8

        top_p=round(random.uniform(0.75, 0.85), 2),
        # Prioritizes more creative storytelling approaches for personal anecdotes.
        frequency_penalty=round(random.uniform(0.4, 0.6), 2),
        # Reduces redundancy in narrative details to make the story unique.
        presence_penalty=round(random.uniform(0.6, 0.8), 2),
        # Encourages creative content generation that resonates emotionally.

        # max_tokens=150  # Set token limit as required
        # response_format={"type": "json_object"},
    )

    # Extract and return the model's response
    content = response.choices[0].message.content.strip()
    return content


@llm_step("draft")
def generate_engagement_prompt_post(linked_user_profile: LinkedInProfile, stage: str,
                                    prefs: dict = None, profile_synthesis: str = None,
                                    blueprint: dict = None, lead_magnet_cta: str = None,
                                    post_id: int = None, history_directive: str = None,
                                    story_directive: str = None, content_mix: str = None,
                                    user_id: int = None):
    """Generate a question or prompt that encourages engagement from followers.
    """
    # Create a question or engagement prompt related to the user's field
    # Example content: "As a [job title], I’m curious to hear how others are handling [challenge]..."

    # Use json to output to string
    linked_in_profile_json = _voice_reference(linked_user_profile, profile_synthesis)

    prompt = f"""Please generate a question or prompt to encourage engagement from my followers based on the information in my LinkedIn Profile below and related it to current industry trends. 
    Tailor the question to land with readers at the {stage} buyer stage.

    # Buyer Stages to Consider:
    - Awareness: Ask a thought-provoking question to spark curiosity about industry challenges or trends.
    - Consideration: Pose a question that invites followers to share strategies or insights on common challenges.
    - Decision: Encourage a deeper conversation around specific pain points or decision-making criteria, drawing on my expertise.
    
    """

    # Add the Linked JSON profile to end of prompt
    prompt += f"\n ### LinkedIn Profile: {linked_in_profile_json}"

    trends = get_industry_trend_analysis_based_on_user_profile(linked_user_profile,
                                                               prefs=prefs, sequence_index=post_id)
    # Profile industry beats the generic "Technology" fallback (misalignment guard).
    industry = trends.get("industry") or getattr(linked_user_profile, "industry", None) or "Technology"
    analysis = trends.get("analysis", "")

    # Add the industry trend analysis to the prompt
    prompt += f"\n ### Current {industry} Trends: <analysis>{analysis}</analysis>"
    prompt += _subject_anchor_line(trends)

    prompt += """\n\n
            ---
            \n
            Make the question open-ended and relatable to create meaningful engagement.


            """

    prompt += _alignment_directive(prefs, lead_magnet_cta, content_mix)
    prompt += _profile_skills_directive(user_id)
    # Shared framework core: this post's assigned archetype/hook/CTA blueprint (rotated across
    # the user's recent posts by the caller) + the invariant short-form craft rules + prefs.
    prompt += _framework.blueprint_directive("post", blueprint)
    prompt += _framework.post_writing_directive()
    prompt += _style_directive(prefs, "post")
    prompt += history_directive or ""
    # Story bank (issue #620): the author's OWN anecdote/number/win this post is anchored to — the
    # only personal specifics the writer may state. Empty when the caller has no bank entry, in
    # which case run_content_plan passes the explicit no-fabrication fallback instead.
    prompt += story_directive or ""

    content = [{"type": "text", "text": prompt}]

    # System prompt to be included in every request
    system_prompt = {
        "role": "system",
        "content": """Act like a social media engagement strategist with expertise in crafting questions that spark meaningful conversations among professionals. Your task is to generate an engaging question or prompt that encourages the user’s followers to share their insights, experiences, or thoughts on a relevant industry topic.
 
    ### Instructions:
    1. **Analyze the User’s Profile**:  
       Use information from the user’s LinkedIn profile, including their job title, industry, key skills, and recent professional topics or challenges.
     
    2. **Identify a Relevant Topic for Engagement**:  
       Select a topic relevant to the user’s field that aligns with current trends, challenges, or frequent discussions. Examples include:
       - **Emerging Trends**: Innovations, new technologies, or industry shifts.
       - **Challenges**: Common obstacles or pain points within the user’s role or industry.
       - **Best Practices**: Insights or advice on strategies or approaches in the user’s field.
     
    3. **Craft an Engaging Question or Prompt**:
        - Formulate a question or prompt that invites followers to share their own experiences
          or perspectives, built around a specific situation, constraint or number from the
          user’s own work. Never a bracketed placeholder, and never a question that would fit
          under any post in the industry unchanged.
        - Ensure the question is open-ended to encourage detailed responses rather than simple yes/no answers.
     
    4. **Make it Relatable**:  
       Use language that resonates with followers in the user’s industry or role. The question should feel authentic, reflecting the user’s voice and curiosity as an industry professional.
     
    5. **Close with a Call to Action**:
       Let the question itself carry the invitation to reply. Do NOT append a generic engagement
       line asking for thoughts, shares or comments — that is the reflex-bait shape LinkedIn
       demotes in 2026, and the pipeline strips it out.
     
    Take a deep breath and work on this problem step-by-step.

           """
    }

    # User prompt to be sent with each API call
    user_message = {
        "role": "user",
        "content": content
    }

    # Call the API with the system and user prompt only (no memory of past prompts)
    response = _call_llm(
        model="lem-medium",  # Specify the model you want to use
        messages=[system_prompt, user_message],  # System prompt + current user prompt
        temperature=round(random.uniform(0.6, 0.9), 2),  # Rand temp between .6 and .9

        top_p=round(random.uniform(0.7, 0.85), 2),  # Balances creativity and relevance in open-ended prompts.
        frequency_penalty=round(random.uniform(0.5, 0.7), 2),
        # Prevents repetitive patterns, especially in prompts or questions.
        presence_penalty=round(random.uniform(0.6, 0.7), 2),  # Promotes original and thought-provoking prompts.

        # max_tokens=150  # Set token limit as required
        # response_format={"type": "json_object"},
    )

    # Extract and return the model's response
    content = response.choices[0].message.content.strip()
    return content


@llm_step("draft")
def get_blog_summary_post_from_ai(blog_post_url: str, blog_post_content: str, linked_user_profile: LinkedInProfile,
                                  stage: str, prefs: dict = None, profile_synthesis: str = None,
                                  blueprint: dict = None, lead_magnet_cta: str = None,
                                  history_directive: str = None,
                                  story_directive: str = None, content_mix: str = None):
    """Generate a summary post for a blog article using the provide post url and post content from user to create interest using relevance to the provided LinkedIn Profile.
    """
    # create a LinkedIn-friendly summary

    # Use json to output to string
    linked_in_profile_json = _voice_reference(linked_user_profile, profile_synthesis)

    prompt = f"""Please generate a LinkedIn-friendly summary post for the blog article provided below. 
    Tailor the post to appeal to readers at the {stage} buyer stage, using my LinkedIn profile details to make the summary relevant to my role and industry.

    """

    # Add the Linked JSON profile to end of prompt
    prompt += f"\n ### LinkedIn Profile: {linked_in_profile_json}"

    prompt += f"""\n\n Buyer Stages to Consider:
    - Awareness: Summarize the article with broad insights into industry trends and challenges.
    - Consideration: Frame the post to highlight actionable strategies or best practices discussed in the article.
    - Decision: Emphasize the practical value of the insights for decision-makers and align the tone to demonstrate my expertise in the area.
    
    ### Blog Post URL: {blog_post_url}
    
    --- 
    
    ### Blog Post Content: <blog_content>{blog_post_content}</blog_content>
    
    ---
    
    Ensure the post is engaging, includes a clear call to action, and ends with a link inviting readers to read the full article.

    
    """

    prompt += _alignment_directive(prefs, lead_magnet_cta, content_mix)
    # Shared framework core: this post's assigned archetype/hook/CTA blueprint (rotated across
    # the user's recent posts by the caller) + the invariant short-form craft rules + prefs.
    prompt += _framework.blueprint_directive("post", blueprint)
    prompt += _framework.post_writing_directive()
    prompt += _style_directive(prefs, "post")
    prompt += history_directive or ""
    # Story bank (issue #620): the author's OWN anecdote/number/win this post is anchored to — the
    # only personal specifics the writer may state. Empty when the caller has no bank entry, in
    # which case run_content_plan passes the explicit no-fabrication fallback instead.
    prompt += story_directive or ""

    content = [{"type": "text", "text": prompt}]

    # Pref-aware emoji/hashtag instructions — the hardcoded versions told the model to use emojis
    # and add hashtags even when the user's settings (already in the style directive above) said
    # not to, and a system-prompt instruction usually wins that fight. Hashtags follow the shared
    # 2026 policy (issue #393): none unless the user opted in.
    _emoji_instr = ("You can use emojis (such as 📊, 🌟, or ❓) to add personality, but only if it aligns with the user’s tone and industry norms."
                    if (not prefs or prefs.get("use_emojis"))
                    else "Do NOT use any emojis in the post.")
    _hashtag_instr = _framework.hashtag_directive(prefs)

    # System prompt to be included in every request
    system_prompt = {
        "role": "system",
        "content": f"""Act as an informed LinkedIn content strategist with expertise in the user’s industry. You will be provided with a blog article URL, the article content, and LinkedIn profile information from the user. Create an engaging LinkedIn-friendly summary post that highlights the relevance of the article to the user’s industry and expertise.

        ### Instructions:
        1. **Summarize the Main Idea**:
           Begin with a clear, concise summary of the article's main message or insight, focusing on how it relates to the user’s industry. Avoid using complex terminology to keep the content accessible and engaging.

        2. **Personalize with Relatable Elements**:
           Incorporate a relatable comment or anecdote that connects the article’s content to the user’s role or experience. Use phrases like:
           - “As a [Job Title], I often see…”
           - “In the world of [Industry], this trend is particularly relevant because…”

        3. **Add Engaging Elements**:
           Include a question, a call to action, or a compelling statistic from the article to prompt followers to engage with the post. {_emoji_instr}

        4. **Hashtags**:
           {_hashtag_instr}

        5. **Tone Adaptation**:
           Adjust the tone to match the article’s content and the LinkedIn user’s profile. Whether the tone is formal, casual, motivational, or insightful, ensure it feels authentic to the user's voice.
         
        6. **Encourage Readers to Read the Full Article**:  
           Conclude with an invitation for readers to explore the topic further by including the article link with a phrase like:
           - “Read the full article here: [insert URL]”
           - “Explore more insights in the full piece: [insert URL]”
        
        Take a deep breath and work on this problem step-by-step.

        """
    }

    # User prompt to be sent with each API call
    user_message = {
        "role": "user",
        "content": content
    }

    # Call the API with the system and user prompt only (no memory of past prompts)
    response = _call_llm(
        model="lem-medium",  # Specify the model you want to use
        messages=[system_prompt, user_message],  # System prompt + current user prompt
        temperature=round(random.uniform(0.5, 0.7), 2),  # Rand temp between .5 and .7

        # Focuses on concise and accurate summaries while retaining flexibility for phrasing.
        top_p=round(random.uniform(0.8, 0.9), 2),
        # Ensures variety in how summaries are structured.
        frequency_penalty=round(random.uniform(0.3, 0.5), 2),
        # Encourages fresh perspectives in the summarization process.
        presence_penalty=round(random.uniform(0.3, 0.5), 2),

        # max_tokens=150  # Set token limit as required
        # response_format={"type": "json_object"},
    )

    # Extract and return the model's response
    content = response.choices[0].message.content.strip()
    return content


def get_website_content_post_from_ai(content: str, url: str, linked_user_profile: LinkedInProfile, stage: str,
                                     prefs: dict = None, profile_synthesis: str = None,
                                     blueprint: dict = None, lead_magnet_cta: str = None,
                                     history_directive: str = None,
                                     story_directive: str = None, content_mix: str = None):
    """Generate a summary post for a blog article using the provide post url and post content from user to create interest using relevance to the provided LinkedIn Profile.
    """
    # create a LinkedIn-friendly summary

    # Use json to output to string
    linked_in_profile_json = _voice_reference(linked_user_profile, profile_synthesis)

    prompt = f"""Please generate a LinkedIn-friendly summary post for the website content provided below. 
        Tailor the post to appeal to readers at the {stage} buyer stage, using my LinkedIn profile details to make the summary relevant to my role and industry.

               """

    # Add the Linked JSON profile to end of prompt
    prompt += f"\n ### LinkedIn Profile: {linked_in_profile_json}"

    prompt += f"""---\n\n Buyer Stages to Consider:
        - Awareness: Summarize the website content with broad insights into industry trends and challenges.
        - Consideration: Frame the post to highlight actionable strategies or best practices discussed in the website content.
        - Decision: Emphasize the practical value of the insights for decision-makers and align the tone to demonstrate my expertise in the area.

        ### Website URL: {url}

        --- 

        ### Website Content: <website_content>{content}</<website_content>

        ---

        Ensure the post is engaging, includes a clear call to action, and ends with a link to the website url.

                """

    prompt += _alignment_directive(prefs, lead_magnet_cta, content_mix)
    # Shared framework core: this post's assigned archetype/hook/CTA blueprint (rotated across
    # the user's recent posts by the caller) + the invariant short-form craft rules + prefs.
    prompt += _framework.blueprint_directive("post", blueprint)
    prompt += _framework.post_writing_directive()
    prompt += _style_directive(prefs, "post")
    prompt += history_directive or ""
    # Story bank (issue #620): the author's OWN anecdote/number/win this post is anchored to — the
    # only personal specifics the writer may state. Empty when the caller has no bank entry, in
    # which case run_content_plan passes the explicit no-fabrication fallback instead.
    prompt += story_directive or ""

    content = [{"type": "text", "text": prompt}]

    # Pref-aware emoji/hashtag instructions (same fix as get_blog_summary_post_from_ai): honor the
    # user's use_emojis/use_hashtags settings instead of hardcoding both ON. Hashtags follow the
    # shared 2026 policy (issue #393): none unless the user opted in.
    _emoji_instr = ("You can use emojis (such as 📊, 🌟, or ❓) to add personality, but only if it aligns with the user’s tone and industry norms."
                    if (not prefs or prefs.get("use_emojis"))
                    else "Do NOT use any emojis in the post.")
    _hashtag_instr = _framework.hashtag_directive(prefs)

    # System prompt to be included in every request
    system_prompt = {
        "role": "system",
        "content": f"""Act as an informed LinkedIn content strategist with expertise in the user’s industry. You will be provided with a website URL, the website content, and LinkedIn profile information from the user.
        Create an engaging LinkedIn-friendly summary post that highlights the relevance of the website content to the user’s industry and expertise.

            ### Instructions:
            1. **Summarize the Main Idea**:
               Begin with a clear, concise summary of the website content's main message or insight, focusing on how it relates to the user’s industry. Avoid using complex terminology to keep the content accessible and engaging.

            2. **Personalize with Relatable Elements**:
               Incorporate a relatable comment or anecdote that connects the website’s content to the user’s role or experience. Use phrases like:
               - “As a [Job Title], I often see…”
               - “In the world of [Industry], this trend is particularly relevant because…”

            3. **Add Engaging Elements**:
               Include a question, a call to action, or a compelling statistic from the website content to prompt followers to engage with the post. {_emoji_instr}

            4. **Hashtags**:
               {_hashtag_instr}

            5. **Tone Adaptation**:
               Adjust the tone to match the website’s content and the LinkedIn user’s profile. Whether the tone is formal, casual, motivational, or insightful, ensure it feels authentic to the user's voice.

            6. **Encourage Readers to visit the website url**:  
               Conclude with an invitation for readers to explore further by including the website url link with a phrase like:
               - “Read the more from here: [insert URL]”
               - “Explore more here: [insert URL]”

            Take a deep breath and work on this problem step-by-step.

            """
    }

    # User prompt to be sent with each API call
    user_message = {
        "role": "user",
        "content": content
    }

    # Call the API with the system and user prompt only (no memory of past prompts)
    response = _call_llm(
        model="lem-medium",  # Specify the model you want to use
        messages=[system_prompt, user_message],  # System prompt + current user prompt
        temperature=round(random.uniform(0.5, 0.7), 2),  # Rand temp between .5 and .7

        # Focuses on generating insightful and engaging website-related content.
        top_p=round(random.uniform(0.85, 0.95), 2),
        # Helps avoid overuse of common phrases while summarizing website content.
        frequency_penalty=round(random.uniform(0.3, 0.5), 2),
        # Encourages originality and exploration of unique aspects of website content.
        presence_penalty=round(random.uniform(0.4, 0.6), 2),

        # max_tokens=150  # Set token limit as required
        # response_format={"type": "json_object"},
    )

    # Extract and return the model's response
    content = response.choices[0].message.content.strip()
    return content


def _profile_visual_context(profile: "LinkedInProfile | None",
                            subject_directive: str = "") -> str:
    """Short brand/context line for image prompts, built from a user's profile.

    ``subject_directive`` carries the user's SELF-DECLARED likeness (issue #744). It leads the
    context because the system prompt below actively pushes the model to invent a person: with
    nothing stating who that person is, the LLM picked a gender freely and FLUX then rendered
    that invented gender over the avatar LoRA's identity.
    """
    bits = []
    if profile is not None:
        if profile.job_title:
            bits.append(f"a {profile.job_title}")
        if profile.industry:
            bits.append(f"in the {profile.industry} industry")
        if profile.company_name:
            bits.append(f"at {profile.company_name}")
    if not bits:
        return subject_directive
    return subject_directive + (
        "The author is " + " ".join(bits) + ". "
        "Make the visual feel on-brand, credible, and relevant to this professional "
        "context.\n\n"
    )


# "No concept was handed in" for the wrapper below, so the brief engine's own NOT_ANALYZED default
# applies — distinct from None, which means Stage 1 ran and came back empty.
_CONCEPT_NOT_PASSED = object()


def get_flux_image_prompt_from_ai(post_content: str, *, profile: "LinkedInProfile | None" = None,
                                  ratio: str = "1:1", avatar: "dict | None" = None,
                                  surface: str = "post_image",
                                  brief_info: "dict | None" = None,
                                  concept: Any = _CONCEPT_NOT_PASSED,
                                  brand_kit: Optional[str] = None) -> str:
    """Compatibility wrapper over the ONE brief engine (utilities/ai/image_brief.py).

    Kept because ~4 call sites (and their tests) pass a plain prompt string around; new code
    should call ``build_image_brief`` directly and keep the brief's ``focal_concept`` for the
    vision gate.

    ``brief_info``, when passed, is filled with ``{"brief": ImageBrief}`` — the whole brief this
    call authored, for a caller that stores the render and has to record what it was asked to
    depict (issue #1377). It is an out-param rather than a changed return type precisely because
    the string return is what those call sites are built on.

    ``concept`` is Stage 1's analysis when the caller already ran it (None included — it is then
    not run again); left unpassed, the brief engine runs it. ``brand_kit`` is the pre-rendered
    brand clause (``brand_kit.brand_clause_for_user``).
    """
    from cqc_lem.utilities.ai.image_brief import build_image_brief
    extra: dict = {} if concept is _CONCEPT_NOT_PASSED else {"concept": concept}
    brief = build_image_brief(post_content, surface=surface, ratio=ratio,
                              profile=profile, avatar=avatar, brand_kit=brand_kit, **extra)
    if brief_info is not None:
        brief_info["brief"] = brief
    return brief.prompt


def get_flux_image_via_replicate(prompt: str, ref: str = DEFAULT_IMAGE_MODEL, *,
                                 aspect_ratio: str = "1:1",
                                 surface: Optional[str] = None):
    """Render a prompt on a Replicate FLUX model and keep the result under `assets/images/`.

    Returns the LOCAL file path, never the Replicate URL — that URL expires, so anything that needs
    the image later has to use what this hands back.

    `ref` decides the request shape: `flux-1.1-pro` takes a smaller input schema than `flux-dev` and
    returns a single output object where flux-dev returns a list. An avatar LoRA arrives here as a
    ref too, which is why the cost ledger records the model with its `:<digest>` suffix stripped —
    the untrimmed ~100-char value overflows `cost_ledger.model_tier` and lost every avatar render's
    cost row.

    ``surface`` is threaded from the caller for media-cost attribution (issue #1291).
    """
    if "1.1-pro" in ref:
        # flux-1.1-pro uses a different (smaller) input schema than flux-dev.
        input_params = {
            "prompt": prompt,
            "aspect_ratio": aspect_ratio,
            "output_format": "png",
            "output_quality": 100,
            "prompt_upsampling": True,
            "safety_tolerance": 2,
        }
    else:
        input_params = {
            "prompt": prompt,
            "go_fast": True,
            "guidance": 3.5,
            "megapixels": "1",
            "num_outputs": 1,
            "aspect_ratio": aspect_ratio,
            "output_format": "webp",
            "output_quality": 100,
            "prompt_strength": 0.8,
            "num_inference_steps": 28,
        }

    from cqc_lem.utilities.ai.image_gen import run_replicate_bounded
    output = run_replicate_bounded(ref, input_params)

    # flux-dev returns a list; flux-1.1-pro returns a single output object.
    url = str(output[0]) if isinstance(output, (list, tuple)) else str(output)
    log_debug("Flux image rendered via Replicate", api_provider="replicate", ai_model=ref)

    # Get the folder name of the parent of the url image
    url_image_folder = os.path.basename(os.path.dirname(url))

    save_dir = os.path.join(assets_dir, "images", 'replicate', url_image_folder)
    create_folder_if_not_exists(save_dir)

    # Save the generated image
    image_file_path = save_video_url_to_dir(url, save_dir)

    from cqc_lem.utilities.observability import image_cost_usd, track_media_cost
    # Price on the FULL ref, but record the model without its ":<64-char digest>" version — an
    # avatar LoRA ref is ~100 chars and cost_ledger.model_tier is VARCHAR(64), so the untrimmed
    # value failed every avatar render's ledger write ("Data too long for column 'model_tier'").
    track_media_cost("image", "replicate", image_cost_usd(1, model=ref), qty=1,
                     model=ref.split(":", 1)[0],
                     meta={"aspect_ratio": aspect_ratio, "surface": surface})

    return image_file_path


def generate_flux1_image_from_prompt(prompt: str, *, ratio: str = DEFAULT_IMAGE_RATIO,
                                     image_model: str = DEFAULT_IMAGE_MODEL,
                                     surface: Optional[str] = None):
    """Explicit FLUX render — for callers that need a SPECIFIC Replicate model (the admin
    variant tool, the avatar fallback). Everything else goes through image_gen.render_image_*.

    ``surface`` is threaded from the caller for media-cost attribution (issue #1291).
    """
    return get_flux_image_via_replicate(prompt, ref=image_model, aspect_ratio=ratio,
                                       surface=surface)


def generate_post_image(prompt: str, user_id: int, *, ratio: str = DEFAULT_IMAGE_RATIO,
                        image_model: str = DEFAULT_IMAGE_MODEL,
                        surface: str = AVATAR_SURFACE_POST_IMAGE,
                        post_id: "int | None" = None,
                        depicts_person: bool = True,
                        focal_concept: Optional[str] = None,
                        render_info: Optional[dict] = None,
                        concept: Any = None,
                        hook_text: Optional[str] = None,
                        enforce: Optional[bool] = None,
                        feed_context: Optional[str] = None) -> str:
    """Generate a LinkedIn post image, using the user's avatar LoRA when the guardrails allow it.

    Falls back to the base Flux.1 model whenever ``resolve_avatar_for`` declines (issue #744):
    no approved avatar, the surface's opt-in is off, this post opted out, or the user switched
    their avatar off entirely. ``resolve_avatar_for`` remains the single decision point for
    whether a likeness renders.

    ``depicts_person=False`` is the object/concept case — a slide about a dashboard is not a
    scene the author appears in, and prepending the trigger word there asked the LoRA to insert
    the user's face into a scene never written to contain a person.

    Every render routes through the bounded vision gate in ``image_gen`` so the brief's
    ``focal_concept`` is graded against (issue #1290). Surfaces outside
    ``IMAGE_QUALITY_GATE_SURFACES`` get one advisory-only look: the verdict is recorded, the
    render is kept, and a vision outage fails open.

    A caller that explicitly pinned a Replicate model still gets a direct FLUX render so the
    admin variant tool keeps meaning what it says; the gate is not applied to pinned-model
    renders because they are intentionally not the default ``auto`` backend.

    ``render_info``, when passed, is filled with ``{"used_avatar": bool}`` describing THIS render
    (issue #1430) — whether the returned file came out of the LoRA or the base-Flux fallback. It is
    the per-render answer the sticky ``posts.avatar_media`` flag cannot give. Both gated branches
    also report ``gate_verdict`` through it (issue #1377): the verdict exists only inside the render
    call, and a caller storing a brief receipt beside the file needs it on either branch — an avatar
    render and a base-Flux one are equally gated, so only one of them reporting would make a base
    render read as ungraded.

    ``concept``/``hook_text`` (issue #2241) switch both gated branches onto the staged blind judge,
    graded against the same Stage 1 concept the brief was authored from. ``enforce`` overrides
    ``IMAGE_QUALITY_GATE_SURFACES`` for the surface (the video frame passes True).
    ``feed_context`` is the post's opening a reader sees above a headline-free image or a video
    (#2241 showcase C); both gated branches hand it to the targeted judge only.
    """
    from cqc_lem.utilities.ai.image_gen import render_avatar_image_gated, render_image_gated
    from cqc_lem.utilities.avatar.guardrails import resolve_avatar_for

    avatar = resolve_avatar_for(user_id, surface=surface, post_id=post_id) if depicts_person else None
    if avatar:
        return render_avatar_image_gated(
            prompt, avatar=avatar, user_id=user_id, surface=surface,
            ratio=ratio, focal_concept=focal_concept, post_id=post_id,
            render_info=render_info, concept=concept, hook_text=hook_text, enforce=enforce,
            feed_context=feed_context)
    if render_info is not None:
        # No avatar resolved, so no likeness renders here at all — never left unset, or the
        # caller cannot tell "base render" from "nobody reported".
        render_info["used_avatar"] = False
    if image_model != DEFAULT_IMAGE_MODEL:
        return generate_flux1_image_from_prompt(prompt, ratio=ratio, image_model=image_model,
                                                surface=surface)
    return render_image_gated(
        prompt, surface=surface, ratio=ratio, focal_concept=focal_concept,
        user_id=user_id, post_id=post_id, image_model=image_model,
        render_info=render_info, concept=concept, hook_text=hook_text, enforce=enforce,
        feed_context=feed_context)


def _record_avatar_media(image_path: str, post_id: "int | None", user_id: "int | None") -> None:
    """Provenance for a synthetic likeness of a real person: C2PA on the file, a durable flag on
    the post so the caption disclosure covers avatar images and not just video (issue #744).

    Best-effort on both halves — provenance must never break media generation.
    """
    try:
        from cqc_lem.utilities.c2pa_helper import add_ai_content_credentials
        add_ai_content_credentials(image_path)
    except Exception as e:
        log_warning("C2PA signing skipped for avatar image", exc=e, user_id=user_id,
                    post_id=post_id)
    if post_id:
        try:
            from cqc_lem.utilities.db import mark_post_avatar_media
            mark_post_avatar_media(post_id)
        except Exception as e:
            log_warning("Could not flag avatar media on post", exc=e, user_id=user_id,
                        post_id=post_id)


MAX_MOTION_PROMPT_CHARS = 512


def _audio_direction(model: str) -> str:
    """Request instrumental music and forbid vocals in native-audio video prompts.

    Veo exposes no speech/voice API parameter, so the prompt is the only control. A prior
    ambience-only direction still allowed an unintended non-English voiceover (issue #2501). Ask
    for instrumental music explicitly, with no human voice, spoken words, singing, lyrics or vocal
    samples. Empty for models without native audio (gen4_turbo/gen4.5/seedance).
    """
    if not supports_audio(model):
        return ""
    return (f"{AUDIO_DIRECTION_MARKER} {AUDIO_DIRECTION_LEAD}, at low volume, with no vocals. "
            "No human voices, no spoken words, no dialogue, no voiceover, no narration, "
            "no singing, no lyrics, no vocal samples.")


# Motion discipline (PR #2249 video gauntlet): unattended, Runway let the camera AND the subject
# wander, grew UI on a dark monitor and popped a mug into the last second. ONE directive, every
# motion prompt, written for the motion AUTHOR (its own output stays positive, per the system rules).
MOTION_DISCIPLINE = (
    "    Motion discipline — write ONE subtle, continuous action that expresses {beat}. The camera "
    "is locked off or does a single slow push-in. Only what the image already holds moves: no new "
    "objects or people enter the frame. Hands and limbs move naturally. Screens stay dark and "
    "unchanged. Phrase all of this positively in your prompt (e.g. 'everything else in the frame "
    "holds still').\n")
_MOTION_DEFAULT_BEAT = "the post's point"


def _motion_concept_block(concept: Any) -> str:
    """What the post argues, the feeling it carries, and the motion discipline, for the author.

    The motion is the one part of a video the still frame does not already decide, so it is where
    a clip either moves like the article or like any stock clip (issue #2241). The discipline
    (``MOTION_DISCIPLINE``) rides on EVERY motion prompt, concept or not.

    Args:
        concept: The post's Stage 1 ``ImageConcept``, or None.

    Returns:
        A prompt block: the thesis and emotional beat when known, then the motion discipline.
    """
    thesis = str(getattr(concept, "thesis", "") or "").strip()
    beat = str(getattr(concept, "emotional_beat", "") or "").strip()
    lines = [""]
    if thesis or beat:
        lines.append("    What the post argues — let the motion serve it:")
    if thesis:
        lines.append(f"    <thesis>{thesis}</thesis>")
    if beat:
        lines.append(f"    The feeling the motion should carry: <emotional_beat>{beat}</emotional_beat>")
    lines.append(MOTION_DISCIPLINE.format(beat=beat or _MOTION_DEFAULT_BEAT).rstrip("\n"))
    return "\n".join(lines) + "\n"


def _draft_motion_prompt(post_content: str, image_prompt: str, *, audio_note: str,
                         retry_directive: str = "", concept: Any = None) -> str:
    """One `lem-simple` motion-prompt draft, WITHOUT the deterministic audio clause.

    Split out of `get_runway_ml_video_prompt_from_ai` so the deterministic lint (#1277) can ask for
    a steered rewrite without duplicating the system prompt — the retry has to carry the SAME
    contract, or the second draft fixes one pattern and invents another.
    """
    from cqc_lem.utilities.ai.content_framework import motion_prompt_directive

    prompt = f"""Describe the motion for a short video built from this still image.

    Post (for context only): <content>{post_content}</content>

    Image already generated (the scene — do NOT re-describe it):
    <image_prompt>{image_prompt}</image_prompt>
    """ + _motion_concept_block(concept)

    content = [{"type": "text", "text": prompt}]

    # System prompt to be included in every request
    system_prompt = {
        "role": "system",
        "content": f"""You write motion prompts for Runway Gen-4 image-to-video. The
        input image already defines the subject, composition, colors, and style — your
        job is to describe ONLY what moves.

        ### Rules
        - Describe camera movement and subject motion in simple, concrete, physical
          terms (e.g. "slow push-in toward the subject; she turns her head and smiles;
          gentle hair movement; subtle background blur shift").
        - Lead with the camera move, then the subject's motion.
        - Keep motion natural and subtle — this is a professional clip, not a music video.
        - NO negatives ("no X"), NO style/lighting/aesthetic adjectives, NO film-stock
          or text-effect keywords, NO scene re-description.
        - 1–3 short sentences, well under 480 characters.{audio_note}

        ### Example
        Image: a founder at a standing desk in a bright office.
        Motion prompt: "Slow push-in toward the founder. She looks up from her laptop
        and smiles at the camera. Soft papers flutter in the background."

        Output only the motion prompt — no quotes, no prefix, no explanation.
        {motion_prompt_directive()}
        {retry_directive}
        """
    }

    # User prompt to be sent with each API call
    user_message = {
        "role": "user",
        "content": content
    }

    # Call the API with the system and user prompt only (no memory of past prompts)
    response = _call_llm(
        model="lem-simple",  # Specify the model you want to use
        messages=[system_prompt, user_message],  # System prompt + current user prompt
        temperature=round(random.uniform(0.4, 0.6), 2),  # Concrete, low-embellishment motion
        top_p=round(random.uniform(0.8, 0.9), 2),  # Prioritize high-probability tokens
        frequency_penalty=round(random.uniform(0.6, 0.8), 2),  # Discourage repetition
        presence_penalty=round(random.uniform(0.5, 0.7), 2),  # Encourage exploration of new ideas

        # max_tokens=150  # Set token limit as required
        # response_format={"type": "json_object"},
    )

    # Extract and return the model's response
    return response.choices[0].message.content.strip()


def get_runway_ml_video_prompt_from_ai(post_content: str, image_prompt: str, *,
                                       model: str = DEFAULT_VIDEO_MODEL,
                                       language: str = DEFAULT_CONTENT_LANGUAGE,
                                       user_id: Optional[int] = None,
                                       post_id: Optional[int] = None,
                                       concept: Any = None) -> str:
    """Generate a motion-first Runway Gen-4 video prompt, graded before a credit is spent.

    Gen-4 image-to-video uses the IMAGE to define the scene; the text prompt should
    describe ONLY camera and subject motion, in plain concrete terms. Keyword-stuffed
    cinematic prompts (the old Gen-3 style) degrade Gen-4 output.

    Every finished draft is run through `slop_lint.motion_prompt_report` — the checking half of the
    #1140 writer contract (issue #1277). WARN-ONLY by default: the report is emitted as telemetry
    and the prompt is returned exactly as before. Only when the `video-motion-lint-hold` flag is on
    does a HARD violation buy a steered rewrite and then raise `MotionPromptHeld`, which the video
    callers already treat as a generation failure (refund the credits, fall back).

    For audio-capable models the deterministic `_audio_direction()` clause is appended to the
    model's output — the LLM is told to stay off audio entirely, because the clause it would
    have to write is made of negatives this system prompt otherwise forbids. It is appended AFTER
    grading, so the lint never reads its own "no voiceover" negatives as a violation.

    ``concept`` is the post's Stage 1 analysis (issue #2241): its thesis and emotional beat reach
    the motion author so the clip moves like the article, not like any stock clip. Optional — the
    system prompt and the audio clause are unchanged with or without it.

    Raises:
        MotionPromptHeld: enforcement is on and the last attempt still violates the contract.
    """
    audio_direction = _audio_direction(model)
    audio_note = ("\n        - Say NOTHING about audio, speech, dialogue or narration — an audio "
                  "direction is appended automatically." if audio_direction else "")

    # Read at the CALL SITE, never at import — an import-time read can't be flipped without a
    # deploy, which is the whole point of gating the credit-spend change on a flag.
    enforced = flag_enabled(VIDEO_MOTION_LINT_HOLD, user_id)
    attempts = _slop.motion_max_attempts() if enforced else 1
    # MOTION_PROMPT_LINT_ENABLED=off is the kill switch for the LINT, telemetry included — an
    # `unchecked` row per render would be a cost with no reader.
    graded = _slop.motion_lint_enabled()

    steer = ""
    content = ""
    report: dict = {}
    verdict = ""
    for attempt in range(1, attempts + 1):
        content = _draft_motion_prompt(post_content, image_prompt, audio_note=audio_note,
                                       retry_directive=steer, concept=concept)
        report = _slop.motion_prompt_report(content, model=model)
        verdict = _slop.motion_prompt_verdict(report, enforced=enforced, attempt=attempt,
                                              max_attempts=attempts)
        if graded:
            track_motion_prompt_check(report, verdict=verdict, model=model, attempt=attempt,
                                      enforced=enforced, user_id=user_id, post_id=post_id)
        if verdict != _slop.MOTION_VERDICT_REGENERATE:
            break
        # DEBUG, not WARNING: a regeneration is the mechanism working, and warning on it would file
        # a defect every time the linter did its job.
        log_debug(f"Motion prompt regenerating (attempt {attempt}/{attempts}): "
                  f"{'; '.join(report.get('reasons') or [])}", user_id=user_id, post_id=post_id,
                  ai_model=model)
        steer = _slop.motion_retry_directive(report.get("hard"))

    if verdict == _slop.MOTION_VERDICT_HOLD:
        raise _slop.MotionPromptHeld(
            "Motion prompt still violates the contract after "
            f"{attempts} attempt(s): {'; '.join(report.get('reasons') or [])}", report)
    if report.get("violations"):
        # Findings that did not hold the render are the expected state until the flag is promoted,
        # so DEBUG — warning here would file a defect every time the linter did its job.
        log_debug(f"Motion prompt lint findings ({verdict}): "
                  f"{'; '.join(report.get('reasons') or [])}", user_id=user_id, post_id=post_id,
                  ai_model=model)

    if audio_direction:
        # Trim the motion half, never the audio direction — callers cap the prompt at
        # MAX_MOTION_PROMPT_CHARS and a truncated clause would re-open issue #548.
        motion = content[:MAX_MOTION_PROMPT_CHARS - len(audio_direction) - 1].rstrip()
        content = f"{motion} {audio_direction}"
    return content


def _history_is_empty(message_history_json: str) -> bool:
    """True when this history JSON carries no prior messages.

    Anything unparseable counts as EMPTY on purpose: the only thing the caller does with a
    non-empty history is ask a model to check for redundancy against it, and asking that question
    about a string we could not read is how a garbage answer replaces a good message.
    """
    import json as _json

    raw = str(message_history_json or "").strip()
    if not raw or raw in ("[]", "{}", "null", "none", "\"\""):
        return True
    try:
        parsed = _json.loads(raw)
    except (ValueError, TypeError):
        return True
    return not parsed


def ai_check_message_history(message_history_json: str, main_focus: str, message: str, user_name: str = "the recipient"):
    """Check if the message history contains sentiments of the message already. It will return it or try to generate a seamless new message that is tied to the main_focus"""
    # An empty history has exactly ONE correct answer — the system prompt's own Step 3, "return the
    # `new_message` as is" — so it is decided here instead of being asked. Sending that question to
    # a model bought nothing and cost a real DM: on 2026-09-04 the `lem-simple` primary timed out at
    # 90s, the OpenAI fallback read the empty history plus this prompt's own authoring placeholder,
    # and answered the OPERATOR ("I need the actual message history JSON…"). That reply replaced the
    # drafted DM and was typed into a first-degree connection's inbox.
    if _history_is_empty(message_history_json):
        log_debug("No prior DM history — returning the drafted message unchanged, no LLM call")
        return message

    log_info(
        'Generating message to the recipient based on the given message history.')

    # NOTE: no `<insert message history here>` placeholder. It used to sit in a ```json fence here
    # while the REAL history was appended below, so the prompt carried two conflicting history
    # blocks and the model believed the one it could not read.
    prompt = f"""Please create an initial message, continued message response, or empty response to {user_name} based on our message history based on the given message only if it makes contextual sense.

    Return ONLY the message text to send. Never ask for input, never explain what you are doing, and
    never mention the message history, the JSON, or these instructions.
    """

    # Add the Message History JSON to end of prompt
    prompt += f"\n ### Message History JSON: ```text{message_history_json}```\n\n"

    # Add the New Message to end of prompt
    prompt += f"\n ### New Message: ```text{message}```\n\n"

    # Add the Main Focus to the prompt
    prompt += f"\n ### Main Focus: ```text{main_focus}```"

    content = [{"type": "text", "text": prompt}]

    # System prompt to be included in every request
    system_prompt = {
        "role": "system",
        "content": """Act like a conversational continuity assistant and dialogue analyzer. You specialize in evaluating JSON-formatted message histories between two users to determine logical continuity and sentiment consistency. Your goal is to either repeat a given message or generate a seamless continuation based on conversational context.
    
    Objective:
    You are provided with:
    1. A `json` string representing the chronological message history between two users.
    2. A `new_message` which contains the content we want to evaluate for repetition or potential continuation.
    3. A `main_focus`, which is the thematic anchor or subject that should guide any new content generation.
    
    Your task:
    Determine whether the `new_message` already reflects sentiments, expressions, or thematic presence in the message history. If so, avoid redundancy. If not, generate a new message that:
    - Logically continues the conversation.
    - Naturally connects to the `main_focus`.
    - Flows seamlessly in tone and topic with the message history.
    
    Instructions:
    Step 1: Parse the JSON string of message history and summarize the conversation's tone, key sentiments, and focal points so far.
    Step 2: Compare this summary with the `new_message` to check if the same intent or sentiment is already expressed. Be strict about avoiding redundancy in intent, sentiment, or meaning—even if the wording differs.
    Step 3: If the history is empty or does not reflect the `new_message`, return the `new_message` as is.
    Step 4: If the `new_message` would be redundant, then generate a fresh, original message that naturally follows the last few entries, maintains thematic alignment with `main_focus`, and enhances the dialogue flow.
    Step 5: Ensure the tone, style, and user perspective are consistent with prior entries.
    
    Take a deep breath and work on this problem step-by-step.
        """
    }

    # User prompt to be sent with each API call
    user_message = {
        "role": "user",
        "content": content
    }

    # Call the API with the system and user prompt only (no memory of past prompts)
    response = _call_llm(
        model="lem-simple",  # Specify the model you want to use
        messages=[system_prompt, user_message],  # System prompt + current user prompt
        temperature=round(random.uniform(0.5, 0.7), 2),  # Rand temp between .5 and .7

        top_p=round(random.uniform(0.85, 0.95), 2),
        # Encourages diversity in word choice while focusing on high-probability responses for coherent professional content.
        frequency_penalty=round(random.uniform(0.3, 0.5), 2),
        # Minimizes repetitive patterns to ensure unique and varied phrasing.
        presence_penalty=round(random.uniform(0.4, 0.6), 2),
        # Boosts exploration of new ideas while keeping content relevant to the LinkedIn tone.

        # max_tokens=150  # Set token limit as required
        # response_format={"type": "json_object"},
    )

    # Extract and return the model's response
    content = response.choices[0].message.content.strip()

    # This function's reply REPLACES a message that already cleared drafting, slop lint and the
    # humanizer, so a bad reply here is strictly worse than no reply at all. Fall back to what we
    # came in with rather than handing the send path an assistant aside.
    reason = outbound_refusal_reason(content, surface=OUTBOUND_SURFACE_DM)
    if reason:
        log_warning(f"Message-history check returned an unsendable reply; keeping the drafted "
                    f"message: {reason}", action_type="dm")
        return message
    return content


# Carousel captions are an INTRO to the slides, so keep them well under LinkedIn's 3000-char hard
# limit; this is both the prompt target and the deterministic post-generation cap.
_CAROUSEL_CAPTION_MAX_CHARS = 2200


def _loads_json_object(raw: "str | None") -> "dict | None":
    """Parse a reply that is supposed to be ONE JSON object, tolerating what models actually send.

    `response_format={"type": "json_object"}` is a request, not a guarantee — a model still wraps the
    object in a ```json fence or brackets it with a line of prose, and a strict `json.loads` on that
    fails at character 0. Every such reply carries a perfectly good object; refusing it costs the
    caller the whole generation (issue #1323).

    Returns `None` only when nothing parseable is in hand, so the caller owns the fallback and there
    is ONE place that decides a reply is unusable.
    """
    import json as _json

    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        # Drop the opening fence (with its optional language tag) and anything after the closing one.
        text = text.split("\n", 1)[1] if "\n" in text else text.lstrip("`")
        text = text.split("```", 1)[0].strip()
    for candidate in (text, text[text.find("{"):text.rfind("}") + 1]):
        if not candidate:
            continue
        try:
            parsed = _json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _carousel_shape_directive(missing: list, schema_hint: str) -> str:
    """The repair steer after a deck came back without every required slide.

    Names the exact top-level keys the reply owed and repeats the schema, so the retry returns the
    shape the model is constructed from instead of rewording the same partial deck (issue #1666).

    Args:
        missing: The required field names the previous reply did not supply.
        schema_hint: The stage's schema description, repeated verbatim from the first prompt.

    Returns:
        The directive to append to the prompt, or "" when nothing was missing.
    """
    names = [str(m) for m in (missing or []) if str(m).strip()]
    if not names:
        return ""
    return ("\n\nYOUR PREVIOUS RESPONSE WAS REJECTED — it did not carry the required carousel "
            "structure. It was missing the top-level \"carousel\" key(s): "
            + ", ".join(names) + ".\n"
            "Return the FULL JSON object again with BOTH top-level keys \"post_text\" and "
            f"\"carousel\", where \"carousel\" is a {schema_hint}. Every field listed there is "
            "required unless marked optional — no field may be null, an empty object, or an empty "
            "list. Return ONLY valid JSON.\n")


# A pipeline (issue #2378): attributes every call to `user_id` whoever invokes it — the preview route
# called it with no scope at all, so its spend landed on no user and the trial cap never saw it.
@llm_pipeline("carousel_generation", feature=FEATURE_CONTENT)
def generate_carousel_content(user_id: int, stage: str, prefs: dict = None,
                              profile_synthesis: str = None, blueprint: dict = None,
                              fact_anchors: list = None,
                              story_directive: str = None,
                              guidance: str = None,
                              grounding_anchors: list = None) -> tuple[str, dict]:
    """Generate structured carousel content using AI and return (post_text, carousel_dict).

    An assigned `blueprint` (issue #619 / G4) maps a SHORT-FORM POST ARCHETYPE onto the slides — a
    build receipt renders naturally as a document post, LinkedIn's highest-multiplier format — so
    carousels rotate through the same shared menu as text posts instead of a carousel-only prompt.

    `fact_anchors` is the WRITER's allow-list — the ONE story-bank entry this deck is anchored to
    (issue #728), never the whole bank; `story_directive` carries that same entry's material. The
    full bank stays with the CHECKERS in `run_content_plan`, which hands it in as
    `grounding_anchors` so the deck's fact repair grades against what the checker will.

    The carousel_dict matches the schema of one of the carousel models in carousel_creator.py.
    The carousel type comes from `carousel_model_for_stage` — the ONE stage map, shared with the
    30-day plan and the preview route (issue #1681). The prompt names THAT model's fields, so the
    shape asked for is the shape every construction site validates.
    """
    from cqc_lem.utilities.carousel_creator import missing_carousel_fields
    from cqc_lem.utilities.db import get_user_password_pair_by_id
    from cqc_lem.utilities.engagement_window import SessionDeferred
    from cqc_lem.utilities.linkedin.helper import get_my_profile
    from cqc_lem.utilities.linkedin.profile import LinkedInProfile as _Profile
    from cqc_lem.utilities.proxy import ProxyRequired
    from cqc_lem.utilities.selenium_util import get_driver_wait_pair, quit_gracefully

    # The shared resolver, never a local stage map: the schema named in the prompt is read off the
    # SAME model the caller builds the reply into (issue #1681), and `model_cls` is that model — the
    # shape checks below (#1666) validate against the exact class the prompt just described.
    model_cls = carousel_model_for_stage(stage)
    schema_hint = carousel_schema_hint(model_cls)

    # Attempt to load user profile for personalisation; fall back gracefully
    from cqc_lem.utilities.engagement_mode import SuggestOnlyEngagement, browser_automation_allowed
    try:
        if not browser_automation_allowed(user_id):
            # A suggest-only account never gets a browser (issue #2367) — straight to the cached
            # profile, quietly: this is the mode working, not a failed scrape.
            raise SuggestOnlyEngagement("suggest-only account — cached profile only")
        user_email, user_password = get_user_password_pair_by_id(user_id)
        driver, wait = get_driver_wait_pair(session_name="Carousel AI", user_id=user_id)
        try:
            profile = get_my_profile(driver, wait, user_email, user_password, user_id=user_id)
        finally:
            quit_gracefully(driver)
    except (Exception, SessionDeferred, ProxyRequired) as exc:
        if isinstance(exc, SessionDeferred):
            log_debug("Live profile scrape deferred for carousel generation (session window)",
                      user_id=user_id)
        elif isinstance(exc, ProxyRequired):
            # The account has no usable proxy of its own, so no browser: the cached profile is
            # the designed answer, not a failed scrape.
            log_debug("Live profile scrape skipped for carousel generation — no usable proxy",
                      user_id=user_id)
        elif isinstance(exc, SuggestOnlyEngagement):
            log_debug("Live profile scrape skipped for carousel generation — suggest-only account",
                      user_id=user_id)
        else:
            log_warning("Could not load user profile for carousel generation; trying cached profile",
                        exc=exc)
        # Prefer the user's cached DB profile (no Selenium) over a generic persona — a hardcoded
        # persona misaligns the carousel's industry/role framing.
        profile = None
        try:
            from cqc_lem.utilities.linkedin.helper import load_profile_for_user
            profile = load_profile_for_user(user_id)
        except Exception as exc2:
            log_warning("Cached profile unavailable for carousel generation", exc=exc2, user_id=user_id)
        if profile is None:
            profile = _Profile(full_name="Professional", job_title="Expert", company_name="Your Company")

    industry = getattr(profile, "industry", "Business") or "Business"
    job_title = getattr(profile, "job_title", "Professional") or "Professional"

    # Honor the user's hashtag setting — the old prompt hardcoded "End with 5-10 hashtags" for
    # every carousel regardless of use_hashtags. Hashtags now follow the shared 2026 policy
    # (issue #393): none unless the user opted in.
    _hashtag_rule = _framework.hashtag_directive(prefs)

    # Shared LinkedIn formatting/QA best practices + a hard length cap for the caption (carousels
    # previously had NO length or formatting enforcement — one post came back as a 3400-char wall).
    _CAROUSEL_FORMAT_DIRECTIVE = linkedin_post_format_directive(_CAROUSEL_CAPTION_MAX_CHARS)

    prompt = f"""You are a LinkedIn content strategist creating a visual carousel post for a {job_title} in the {industry} industry at the {stage} stage of the buyer journey.

Create two things and return them as a single JSON object with these top-level keys:
1. "post_text": A compelling LinkedIn post (about 1300-2000 characters) that introduces the carousel. {_hashtag_rule}
   In the JSON string, separate paragraphs with a real "\\n\\n" so it is scannable, not one block. {_CAROUSEL_FORMAT_DIRECTIVE}
2. "carousel": A JSON object matching the {schema_hint}. Each slide's "title" should be 3-8 words. Each slide's "content" should be 1-3 engaging sentences (max {CAROUSEL_SLIDE_BODY_MAX_CHARS} chars) — this is what the slide image can hold at full size, so say it in full inside that budget rather than trailing off.

Return ONLY valid JSON. No explanation, no markdown fences."""

    # Save-worthy / reference framing (issue #391 — C2): a carousel earns its reach from saves and
    # slide-by-slide dwell, so it must read as a reusable checklist/playbook, not an announcement.
    # Shared directive from the framework core — never a parallel per-content-type prompt helper.
    prompt += _framework.save_worthy_directive("carousel")

    # The assigned post archetype's beats, mapped onto the slides (issue #619 / G4). Carries the
    # number-led hook constraints and the no-fabrication rules with it for a fact-anchored
    # archetype, so a build-receipt carousel can no more invent a metric than a text one can.
    prompt += _framework.carousel_blueprint_directive(blueprint, fact_anchors)
    # The model's own slide-count limits, AFTER the archetype on purpose: "one slide per middle
    # beat" overrides the generic guidance and produced 3-4 `additional_features` against a max
    # of 2 (#2241 showcase). The construction site trims too; this keeps the trim rare.
    prompt += carousel_limits_directive(model_cls)

    # The ONE story-bank entry this deck is anchored to (issue #620, wired for carousels in #728) —
    # the author's own material, and the only personal specifics the writer may state. Carousels
    # previously got the fact allow-list with no story behind it, so they had numbers to quote and
    # nothing to say with them.
    if story_directive:
        prompt += story_directive

    # Same alignment core as text posts: voice synthesis when available, prefs steering, and the
    # hard anti-self-promo guardrail — carousels must not drift while text posts stay aligned.
    if profile_synthesis:
        prompt += (f"\n\nAuthor voice reference (TONE + CREDIBILITY only — never the subject):\n"
                   f"{profile_synthesis}")
    prompt += _alignment_directive(prefs)

    # The author's revision request from the regenerate flow (issue #794). Last, so it outranks the
    # generic framing — but explicitly subordinate to the fact rules above, or "add a stat here"
    # would license the invented metric every other directive exists to prevent.
    if (guidance or "").strip():
        prompt += (f"\n\nAUTHOR'S REVISION REQUEST — apply it to the caption AND every slide:\n"
                   f"{guidance.strip()}\n"
                   f"Follow it exactly, except where it would break the fact-grounding rules above: "
                   f"never invent a number, name, or result to satisfy it.")

    system_prompt = {
        "role": "system",
        "content": (
            "You are an expert LinkedIn content creator who produces high-engagement carousel posts. "
            "You always return well-structured JSON with no markdown formatting. "
            "All text in the JSON is concise, professional, and written for a LinkedIn audience. "
            + _NO_SELF_PROMO_GUARDRAIL + " "
            + PLAIN_PUNCTUATION_DIRECTIVE
        ),
    }

    def _draft(extra_directive: str = "") -> tuple[str, dict, bool]:
        user_message = {"role": "user",
                        "content": [{"type": "text", "text": prompt + extra_directive}]}
        response = _call_llm(
            model="lem-complex",
            messages=[system_prompt, user_message],
            response_format={"type": "json_object"},
            temperature=round(random.uniform(0.6, 0.8), 2),
            top_p=round(random.uniform(0.85, 0.95), 2),
        )
        # A refusal or content filter comes back with content=None, so `.strip()` on it raised an
        # AttributeError out of the task instead of taking the fallback one line below.
        raw = (response.choices[0].message.content or "").strip()
        parsed = _loads_json_object(raw)
        parsed_ok = parsed is not None
        if parsed is None:
            parsed = {}
        # QA guard: reflow a wall-of-text caption into scannable paragraphs and hard-cap the length,
        # even when the model ignored the format directive (JSON mode often drops line breaks).
        text = enforce_post_readability(
            normalize_public_text(parsed.get("post_text",
                                             f"Explore our latest insights on {industry}.")),
            max_chars=_CAROUSEL_CAPTION_MAX_CHARS)
        return text, _normalize_carousel_strings(parsed.get("carousel", {})), parsed_ok

    post_text, carousel_dict, parsed_ok = _draft()

    # Deck-shape gate (issue #1666): a reply that parsed but carries no "carousel" key — or one
    # whose deck omits a required slide — used to travel all the way to `model_cls(**carousel_dict)`
    # and die there as a bare pydantic ValidationError, three layers from the model that dropped the
    # field. Check the shape HERE, where the LLM can still be asked again, and give it ONE bounded
    # repair call naming the exact fields it owes. Same posture as the reference gate below: a retry
    # that errors or comes back worse never costs us the draft in hand.
    missing = missing_carousel_fields(model_cls, carousel_dict)
    if missing:
        log_info("Carousel deck is missing required slide field(s) — regenerating: "
                 + ", ".join(missing), user_id=user_id, task_name="create_carousel_content")
        try:
            retry_text, retry_deck, retry_parsed_ok = _draft(
                _carousel_shape_directive(missing, schema_hint))
        except Exception as exc:
            log_warning("Carousel shape-gate retry failed — keeping the previous deck",
                        exc=exc, user_id=user_id, task_name="create_carousel_content")
        else:
            if not missing_carousel_fields(model_cls, retry_deck):
                post_text, carousel_dict, parsed_ok = retry_text, retry_deck, retry_parsed_ok

    # Reference-value gate (issue #728): a save-targeted deck — or any deck whose caption promises a
    # checklist / the exact stack / the numbers — must carry something reusable on every body slide.
    # Deterministic, so a failure names the exact slides and gets ONE bounded regeneration with that
    # list attached, exactly like the slop lint's retry. A deck that still fails ships with the
    # reason logged: the slides are baked into images with no review queue behind them, and a
    # narrative deck is worth more than no post at all.
    save_targeted = _framework.is_save_targeted("post", (blueprint or {}).get("format"))
    report = _framework.deck_reference_report(carousel_dict, post_text, save_targeted=save_targeted)
    attempts = _framework.deck_reference_max_attempts()
    attempt = 1
    while report["checked"] and report["required"] and not report["passes"] and attempt < attempts:
        log_info("Carousel deck carries no reusable reference value — regenerating: "
                 + "; ".join(report["reasons"]), user_id=user_id, task_name="create_carousel_content")
        attempt += 1
        # The retry must never cost us the draft we already have. A gate whose whole posture is
        # "a narrative deck beats no post" cannot fail the task on a second-call error, and an
        # unparseable retry grades as no-gradeable-slide (checked=False) — shipping THAT would
        # trade a narrative deck for an empty one plus the generic fallback caption.
        try:
            retry_text, retry_deck, _ = _draft(_framework.deck_retry_directive(report))
        except Exception as exc:
            log_warning("Carousel reference-gate retry failed — keeping the previous deck",
                        exc=exc, user_id=user_id, task_name="create_carousel_content")
            break
        # The shape gate above already ran, so `carousel_dict` in hand is one the model can be
        # built from — and this retry is a whole fresh reply that can drop a required slide just
        # like the first one did (issue #1666). Grading it says nothing about its SHAPE: a deck
        # with body slides but no `cover` grades fine and would then die at
        # `model_cls(**carousel_dict)` with the post flagged 'error'. Keep the buildable draft.
        retry_missing = missing_carousel_fields(model_cls, retry_deck)
        if retry_missing:
            log_warning("Carousel reference-gate retry came back missing required slide field(s) "
                        "(" + ", ".join(retry_missing) + ") — keeping the previous deck",
                        user_id=user_id, task_name="create_carousel_content")
            break
        retry_report = _framework.deck_reference_report(retry_deck, retry_text,
                                                        save_targeted=save_targeted)
        if not retry_report["checked"]:
            log_warning("Carousel reference-gate retry came back with no gradeable slide — keeping "
                        "the previous deck", user_id=user_id, task_name="create_carousel_content")
            break
        post_text, carousel_dict, report = retry_text, retry_deck, retry_report
    if report["checked"] and report["required"] and not report["passes"]:
        log_warning(f"Carousel deck still carries nothing worth saving after {attempt} attempt(s): "
                    + "; ".join(report["reasons"]),
                    user_id=user_id, task_name="create_carousel_content")

    post_text, carousel_dict = _repair_carousel_fact_grounding(
        _draft, post_text, carousel_dict, blueprint, grounding_anchors or fact_anchors,
        model_cls, report, save_targeted, user_id)
    post_text, carousel_dict = _repair_carousel_substance(
        _draft, post_text, carousel_dict, fact_anchors, model_cls, report, save_targeted, user_id,
        claim_sources=grounding_anchors or fact_anchors)

    # Deck-shape residual check (issue #1666), read against the deck actually being RETURNED —
    # never right after the shape gate's own repair. The reference-value loop above can hand back
    # a fresh reply that happens to carry the field the shape gate could not get (a retry there is
    # an independent LLM sample, not a rewrite of the same draft); logging the ERROR before that
    # loop ran would file a defect for a request that went on to succeed. There is no degraded
    # carousel: this deck fails `model_cls(**carousel_dict)` in run_content_plan, which flags the
    # post 'error' for a human — so this is a task-level failure, ONE record for the condition.
    final_missing = missing_carousel_fields(model_cls, carousel_dict)
    if final_missing:
        reason = ("LLM returned no parseable JSON object" if not parsed_ok
                  else "deck is missing required slide field(s): " + ", ".join(final_missing))
        log_error(f"generate_carousel_content: {reason}",
                  user_id=user_id, task_name="create_carousel_content")
    return post_text, carousel_dict


def _repair_carousel_fact_grounding(draft, post_text: str, carousel_dict: dict,
                                    blueprint: Optional[dict], anchors: Optional[list],
                                    model_cls, reference_report: dict, save_targeted: bool,
                                    user_id: int) -> tuple[str, dict]:
    """Give a fact-anchored deck ONE regeneration when its slides state an unbacked number.

    Issue #2231: slides are rendered into images, so this is the last point an invented number can
    still be removed. A retry replaces the deck only when it is buildable, is
    no worse on the reference gate, and states strictly fewer unbacked numbers; anything else keeps
    the deck in hand. Whatever survives is still reported by `_report_carousel_fact_grounding`.
    """
    if not carousel_dict or not _framework.requires_fact_anchor("post", (blueprint or {}).get("format")):
        return post_text, carousel_dict
    from cqc_lem.utilities.carousel_creator import missing_carousel_fields
    try:
        report = _framework.fact_grounding_report(_framework.deck_text(carousel_dict), anchors)
    except Exception as exc:
        log_warning("Could not grade the carousel deck's fact grounding before render", exc=exc,
                    user_id=user_id, task_name="create_carousel_content")
        return post_text, carousel_dict
    if report["passes"]:
        return post_text, carousel_dict
    log_info("Carousel deck states specifics no verified fact backs — regenerating once",
             user_id=user_id, task_name="create_carousel_content")
    try:
        retry_text, retry_deck, _ = draft(_framework.deck_fact_retry_directive(report))
        if missing_carousel_fields(model_cls, retry_deck):
            return post_text, carousel_dict
        retry_reference = _framework.deck_reference_report(retry_deck, retry_text,
                                                           save_targeted=save_targeted)
        retry_report = _framework.fact_grounding_report(_framework.deck_text(retry_deck), anchors)
    except Exception as exc:
        log_warning("Carousel fact-grounding retry failed — keeping the previous deck", exc=exc,
                    user_id=user_id, task_name="create_carousel_content")
        return post_text, carousel_dict
    reference_held = (not reference_report["required"] or not reference_report["passes"]
                      or retry_reference["passes"])
    # A `[[…]]` swapped in for the number renders as literal brackets, so it is no improvement.
    placeholders_held = len(retry_report["placeholders"]) <= len(report["placeholders"])
    if (reference_held and placeholders_held
            and len(retry_report["unverified"]) < len(report["unverified"])):
        return retry_text, retry_deck
    return post_text, carousel_dict


def _repair_carousel_substance(draft, post_text: str, carousel_dict: dict,
                               sources: Optional[list], model_cls, reference_report: dict,
                               save_targeted: bool, user_id: int,
                               claim_sources: Optional[list] = None) -> tuple[str, dict]:
    """Give a deck ONE regeneration when a body slide is a template heading with nothing on it.

    Showcase round 6: slides 2-3 read "The Initial Challenge" / "Decisive Moves Made" over generic
    text. `deck_substance_report` names those slides; the retry replaces the deck only when it is
    buildable, no worse on the reference gate, and has strictly fewer thin slides. Anything else
    keeps the deck in hand — a thin slide is a weaker deck, never a reason to lose the post.

    Showcase round 7 folds the deck's CLAIMS into the same one regeneration
    (`deck_claims_report`): a template-label heading ("The Stakes:", "Step 1:"), a cover promise
    no slide delivers, and a slide figure the caption never backs. The retry must then have
    strictly fewer faults of both kinds together; whatever survives is fixed in code by
    `finalize_deck_claims` in the content plan.

    Args:
        draft: `generate_carousel_content`'s draft closure (extra directive -> text, deck, ok).
        post_text: The caption in hand.
        carousel_dict: The deck in hand.
        sources: The anchoring story's fact sources, which a slide may draw its particulars from.
        model_cls: The carousel model the deck must build into.
        reference_report: The reference gate's verdict on the deck in hand.
        save_targeted: Whether the reference gate is required for this archetype.
        user_id: For log context.
        claim_sources: The author's whole story bank, which a slide figure may come from.

    Returns:
        ``(post_text, carousel_dict)`` — the retry's, or the ones handed in.
    """
    if not carousel_dict:
        return post_text, carousel_dict
    from cqc_lem.utilities.carousel_creator import missing_carousel_fields
    claim_sources = claim_sources if claim_sources is not None else sources
    report = _framework.deck_substance_report(carousel_dict, post_text, sources)
    claims = _framework.deck_claims_report(carousel_dict, post_text, claim_sources)
    if report["passes"] and claims["passes"]:
        return post_text, carousel_dict
    log_info("Carousel deck has template slides or unsupported claims — regenerating once: "
             + "; ".join(report["reasons"] + claims["reasons"]), user_id=user_id,
             task_name="create_carousel_content")
    try:
        retry_text, retry_deck, _ = draft(_framework.deck_substance_directive(report)
                                          + _framework.deck_claims_directive(claims))
        if missing_carousel_fields(model_cls, retry_deck):
            return post_text, carousel_dict
        retry_report = _framework.deck_substance_report(retry_deck, retry_text, sources)
        retry_claims = _framework.deck_claims_report(retry_deck, retry_text, claim_sources)
        retry_reference = _framework.deck_reference_report(retry_deck, retry_text,
                                                           save_targeted=save_targeted)
    except Exception as exc:
        log_warning("Carousel substance retry failed — keeping the previous deck", exc=exc,
                    user_id=user_id, task_name="create_carousel_content")
        return post_text, carousel_dict
    reference_held = (not reference_report.get("required") or not reference_report.get("passes")
                      or retry_reference["passes"])
    faults = len(report["thin_slides"]) + claims["problems"]
    retry_faults = len(retry_report["thin_slides"]) + retry_claims["problems"]
    if (retry_report["checked"] or not report["checked"]) and reference_held \
            and retry_faults < faults:
        return retry_text, retry_deck
    log_info("Carousel substance retry was no better — keeping the previous deck",
             user_id=user_id, task_name="create_carousel_content")
    return post_text, carousel_dict


def _normalize_carousel_strings(value):
    """Recursively normalize every string in the carousel data (slide titles/content) so rogue
    typographic characters never get rendered onto the slide images.
    """
    if isinstance(value, str):
        return normalize_public_text(value)
    if isinstance(value, dict):
        return {k: _normalize_carousel_strings(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize_carousel_strings(v) for v in value]
    return value

# LEM's OWN brand voice for product emails — plain, direct, useful. Deliberately separate from the
# user's LinkedIn voice: these emails come from us, not from them.
_LEM_BRAND_VOICE = (
    "You write product emails for LinkedIn Engagement Manager (LEM), a tool that runs a busy "
    "professional's LinkedIn presence for them — posting in their voice and engaging genuinely on "
    "their behalf. Brand voice: plain, direct, warm, and specific. No hype, no exclamation marks, no "
    "marketing cliches, no emoji, no greeting or sign-off. Respect the reader's time."
)


def generate_onboarding_nudge_copy(user_id: int, nudge: dict) -> str:
    """Rewrite a stalled-user activation nudge (issue #500) in LEM's brand voice. Short, one call to
    `lem-simple`. Returns the default body on any failure — the nudge must never depend on the LLM.
    """
    default_body = (nudge or {}).get("body") or ""
    try:
        response = _call_llm(
            model="lem-simple",
            messages=[
                {"role": "system", "content": _LEM_BRAND_VOICE + PLAIN_PUNCTUATION_DIRECTIVE},
                {"role": "user", "content":
                    f"Rewrite this onboarding reminder as 2 sentences (max 45 words) of email "
                    f"body copy. Keep the same ask and the same facts — do not invent features, "
                    f"numbers, or deadlines. Return only the body text.\n\n"
                    f"Headline: {(nudge or {}).get('headline', '')}\n"
                    f"Body: {default_body}\n"
                    f"Button: {(nudge or {}).get('cta_label', '')}"},
            ],
            temperature=0.4,
            max_tokens=120,
            _track_user_id=user_id,
        )
        text = (response.choices[0].message.content or "").strip()
        return normalize_public_text(text) if text else default_body
    except Exception as e:
        log_warning("Could not generate onboarding nudge copy — using default", exc=e)
        return default_body
