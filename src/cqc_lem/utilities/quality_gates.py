"""Structured demotion reasons + remediation for the post quality gates (issue #421).

A draft that a gate demotes APPROVED -> PENDING used to be opaque in the review queue: the user saw
a pending post with no reason, no score, and nothing to do about it. Every gate now records a
FINDING here — gate name, the score against the threshold that failed it, a plain-English
explanation, and the specific remediation — which is persisted on `posts.gate_reason` and rendered
in Content Studio.

Pure and dependency-free (no DB, no LLM, no env reads) so both the content pipeline and the API can
build/parse the same shape, and so the copy is unit-testable on its own.
"""

import json
from typing import Any, Optional

GATE_AUTHENTICITY = "authenticity"
GATE_SIMILARITY = "similarity"
GATE_FOCUS = "focus_alignment"
GATE_MISSING_ASSET = "missing_asset"
GATE_MALFORMED_ASSET = "malformed_asset"
GATE_MEETING_CTA = "meeting_cta"
GATE_FACT_GROUNDING = "fact_grounding"
GATE_SLOP = "ai_slop"
GATE_SLIDE_SLOP = "slide_ai_slop"
# A deck that contradicts its own caption (issue #2106): the caption counts items the slides do not
# hold, or the slides are about a different topic. Measured where the slide text exists and re-read
# at every gate pass, like the slide slop note — but these HOLD.
GATE_DECK_COUNT = "deck_count"
GATE_DECK_TOPIC = "deck_off_topic"
GATE_AFFILIATE_PROMO = "affiliate_promo"
GATE_FORBIDDEN_CLAIM = "forbidden_claim"
GATE_PROMO_ARTIFACT_CTA = "promo_artifact_cta"
# A draft that contradicts the calendar or its own story (showcase round 6): a weekday that is not
# that date's, a deadline before the offer that set it, or more elapsed time than has passed since
# the anchoring story happened. HOLDS, like fact grounding — a reader can check every one of them.
GATE_FACT_CONSISTENCY = "fact_consistency"
# The two review-gate checks that had no finding shape until the repair pass needed one (issue
# #1134). Both are built ONLY by `_review_generated_post`, never by `evaluate_post_gates` — they
# describe why a draft was sent to the editor for repair, so nothing holds a post on them, and both
# are therefore built ADVISORY (`demoted=False`): `demoting_findings` and the SPA's
# `holdingFindings` read that flag as "this is why the draft is stuck", which these never are.
GATE_PERSONAL_PROOF = "personal_proof"
GATE_FABRICATION = "fabrication"
# Hashtags / emoji / banned phrases against the author's stored preferences (issue #2922). Advisory.
GATE_PREFERENCE_FORMAT = "preference_format"
# The judge did not produce a reading (failed, unreadable, or its spend was refused). Advisory: an
# unscored post is never a passing one and never a zero (issue #2927).
GATE_UNSCORED = "unscored"

GATE_LABELS = {
    GATE_AUTHENTICITY: "Authenticity",
    GATE_SIMILARITY: "Near-duplicate",
    GATE_FOCUS: "Off your focus topics",
    GATE_MISSING_ASSET: "Missing media",
    GATE_MALFORMED_ASSET: "Unusable media file",
    GATE_MEETING_CTA: "Meeting-ask CTA",
    GATE_FACT_GROUNDING: "Unverified specifics",
    GATE_SLOP: "AI-slop patterns",
    GATE_SLIDE_SLOP: "AI-slop patterns on the slides",
    GATE_DECK_COUNT: "Caption count ≠ slides",
    GATE_DECK_TOPIC: "Slides off the post's topic",
    GATE_AFFILIATE_PROMO: "Affiliate promotion",
    GATE_FORBIDDEN_CLAIM: "Forbidden claim",
    GATE_PROMO_ARTIFACT_CTA: "Promo without an artifact",
    GATE_FACT_CONSISTENCY: "Impossible date or timeline",
    GATE_PERSONAL_PROOF: "Missing personal proof",
    GATE_FABRICATION: "Unsourced personal specifics",
    GATE_PREFERENCE_FORMAT: "Against your account preferences",
    GATE_UNSCORED: "Not scored",
}

# The user-tunable thresholds behind these gates, in the units the SPA edits them in. Bounds are
# enforced at the API boundary AND in db.update_engagement_preferences (the V52 lesson: one bad
# value in the single-row upsert rolls back every section).
AUTHENTICITY_SCORE_MIN_BOUNDS = (0, 100)
SIMILARITY_MAX_PCT_BOUNDS = (10, 100)

# Mirrors `content_framework.SIMILARITY_MEASURE_EMBEDDING` (issue #1265). Kept as a literal — the
# same reason that module mirrors the experiment plumbing's variant name — so this pure copy module
# never imports the content core; tests/unit/utilities/test_quality_gates.py pins the two together.
SIMILARITY_MEASURE_EMBEDDING = "embedding"


def clamp_threshold(value: Any, low: int, high: int) -> Optional[int]:
    """Clamp a user-supplied threshold into [low, high]. None (and anything unparseable) stays None,
    which every reader treats as 'use the deploy default'.
    """
    if value is None or value == "":
        return None
    try:
        return min(high, max(low, int(value)))
    except (TypeError, ValueError):
        return None


def build_finding(gate: str, explanation: str, remediation: str,
                  score: Optional[float] = None, threshold: Optional[float] = None,
                  demoted: bool = True, details: Optional[list] = None) -> dict:
    """One gate result in the shape the SPA renders. `demoted` marks the findings that actually
    held the post at PENDING — the others are advisory notes shown alongside them.
    """
    return {
        "gate": gate,
        "label": GATE_LABELS.get(gate, gate),
        "score": score,
        "threshold": threshold,
        "demoted": bool(demoted),
        "explanation": explanation,
        "remediation": remediation,
        "details": [str(d) for d in (details or []) if str(d).strip()],
    }


def authenticity_finding(score: int, threshold: int, reasons: Optional[list] = None) -> dict:
    """A1 authenticity judge scored the draft below the user's minimum (issue #382)."""
    return build_finding(
        GATE_AUTHENTICITY,
        explanation=(f"The authenticity check scored this draft {score} out of 100 — below your "
                     f"{threshold} minimum. LinkedIn's 2026 ranking demotes content that reads as "
                     f"generic AI, so it is held for your review instead of auto-scheduled."),
        remediation=("Raise the personal specificity: add a first-hand detail only you could write "
                     "(a real number, a client moment, what you got wrong), cut interchangeable "
                     "thought-leader phrasing, and make sure the take is clearly yours."),
        score=score, threshold=threshold, details=reasons)


def similarity_finding(score: float, threshold: float,
                       matched_excerpt: Optional[str] = None,
                       measure: Optional[str] = None) -> dict:
    """Near-duplicate check against the user's own recent posts.

    `measure` names WHICH of the two measures fired (issue #1265) — `embedding` cosine, the semantic
    one, or the deterministic `lexical` token overlap it degrades to when the embedding endpoint is
    unavailable. The two run on different scales, so a reader comparing this score with the nightly
    trend line has to be told which one produced it; an omitted measure keeps the original
    token-overlap wording, which is what every pre-#1265 caller meant.
    """
    excerpt = (matched_excerpt or "").strip().replace("\n", " ")
    if len(excerpt) > 160:
        excerpt = excerpt[:157].rstrip() + "…"
    semantic = measure == SIMILARITY_MEASURE_EMBEDDING
    if semantic:
        # "the", not "your": the cosine ceiling is a deploy-wide knob, while the token-overlap one
        # below really is the user's own Account setting.
        explanation = (f"This draft says the same thing as one of your recent posts — {round(score * 100)}% "
                       f"semantic match, above the {round(threshold * 100)}% ceiling. Rewording an "
                       f"earlier take suppresses reach for both.")
    else:
        explanation = (f"This draft overlaps {round(score * 100)}% with one of your recent posts — "
                       f"above your {round(threshold * 100)}% ceiling. Reposting the same take "
                       f"suppresses reach for both.")
    details = [f"Closest recent post: “{excerpt}”"] if excerpt else []
    if measure:
        details.append("Measured by " + ("embedding cosine (meaning, not wording)" if semantic
                                         else "token overlap (wording)"))
    return build_finding(
        GATE_SIMILARITY,
        explanation=explanation,
        remediation=("Change the angle, not the words: pick a different example, argue the opposite "
                     "side, or move the post to a new sub-topic."),
        score=round(float(score), 4), threshold=round(float(threshold), 4),
        details=details or None)


def focus_finding(score: float, threshold: float, topics: Optional[list] = None) -> dict:
    """Topic-authority (Topic DNA) governor — advisory: an off-niche post is flagged, never held."""
    topic_list = ", ".join([str(t).strip() for t in (topics or []) if str(t).strip()])
    return build_finding(
        GATE_FOCUS,
        explanation=(f"This draft scores {round(score * 100)}% against your declared focus topics "
                     f"(target {round(threshold * 100)}%). Posting off-niche dilutes the topic "
                     f"authority that drives your reach."),
        remediation=("Tie the post back to a focus topic explicitly, or add the topic to Content "
                     "Focus & Goals if this is a direction you now want to be known for."
                     + (f" Your focus topics: {topic_list}." if topic_list else "")),
        score=round(float(score), 4), threshold=round(float(threshold), 4), demoted=False)


def missing_asset_finding(post_type: str) -> dict:
    """A video/carousel post whose media never rendered — held so it can't publish assetless."""
    kind = "video" if str(post_type).lower() == "video" else "slides"
    return build_finding(
        GATE_MISSING_ASSET,
        explanation=(f"This {str(post_type).lower()} post has no {kind} yet, so it cannot be "
                     f"published as-is."),
        remediation=("Wait for the media backfill to finish, re-generate the post, or switch it to "
                     "a text post."),
        score=None, threshold=None)


def malformed_asset_finding(post_type: str, reason: str = "", demoted: bool = True) -> dict:
    """A video file was downloaded but is empty or unparseable — held so it can't publish broken.

    The `reason` is surfaced to the review UI so a user/dev sees whether the failure was a zero-byte
    file, a missing codec signature, or an ffprobe parse failure (issue #1280).

    `demoted=False` records the same reason as an ADVISORY note (issue #1402): a rejected file is
    never stored, so the missing-asset gate is already holding that post and this only explains WHY
    the media is missing. The probe pipeline demotes it only when `VIDEO_PROBE_ENABLED` makes a
    malformed asset a hard failure.
    """
    kind = "video" if str(post_type).lower() == "video" else "media file"
    return build_finding(
        GATE_MALFORMED_ASSET,
        explanation=(f"This {str(post_type).lower()} post's {kind} failed the probe: "
                     f"{reason or 'file is empty or unparseable'}."),
        remediation=("Wait for the media backfill to retry, re-generate the post, or replace the "
                     "video manually."),
        score=None, threshold=None, demoted=demoted,
        details=[reason] if reason else [])


def meeting_cta_finding(phrases: Optional[list] = None) -> dict:
    """The draft closes on a meeting ask — the CTA shape the 70/20/10 policy bans (issue #618).
    Held, not just flagged: a call-booking close is the single biggest reach penalty in 2026 and the
    fix is a one-line edit.
    """
    return build_finding(
        GATE_MEETING_CTA,
        explanation=("This draft asks the reader for a call or meeting. Salesy CTAs cost up to 70% of "
                     "a post's reach in 2026, so it is held instead of auto-scheduled."),
        remediation=("Swap the meeting ask for an ARTIFACT the reader gets without talking to anyone "
                     "— your lead-magnet resource (comment your trigger word) or your newsletter — or "
                     "close on a specific question instead."),
        score=None, threshold=None, details=phrases)


def promo_artifact_cta_finding() -> dict:
    """The promo slot's post offers no artifact (issue #2107).

    The one post in ten that may sell has to point at something the reader gets without talking to
    anyone, so it is held.
    """
    return build_finding(
        GATE_PROMO_ARTIFACT_CTA,
        explanation=("This is your promo post, and it offers the reader nothing to take away. A "
                     "promo has to point at an artifact, so it is held instead of auto-scheduled."),
        remediation=("Close on your lead-magnet resource (ask readers to comment your trigger word) "
                     "or on your newsletter. If you have neither, set one up in Engagement "
                     "settings, or reject this post."),
        score=None, threshold=None)


def fact_grounding_finding(unverified: Optional[list] = None,
                           placeholders: Optional[list] = None) -> dict:
    """No-fabrication guard (issue #619 / G4, every post since #1971). Two shapes, both holding
    the post: a draft that stated specifics nothing verifies (it made them up), and a draft that
    honestly deferred them to placeholders the author still has to fill in.
    """
    made_up = [str(u).strip() for u in (unverified or []) if str(u).strip()]
    to_fill = [str(p).strip() for p in (placeholders or []) if str(p).strip()]
    if made_up:
        return build_finding(
            GATE_FACT_GROUNDING,
            explanation=(f"This draft states {len(made_up)} specific(s) that no verified fact backs "
                         f"— it publishes under your name, so a number nothing sources is the "
                         f"fastest way to lose the audience's trust."),
            remediation=("Replace each one with the real figure and its source, or delete it. Adding "
                         "the project to your story bank lets future drafts use these numbers "
                         "automatically."),
            details=[f"Unbacked specific: {m}" for m in made_up[:10]])
    return build_finding(
        GATE_FACT_GROUNDING,
        explanation=(f"This draft has {len(to_fill)} placeholder(s) waiting on your real numbers. "
                     f"It deliberately did not invent them, so it is held until you fill them in."),
        remediation="Edit the post, replace each [[...]] placeholder with the real detail, and re-score it.",
        details=[f"Fill in: {p}" for p in to_fill[:10]])


def fact_consistency_finding(issues: Optional[list] = None) -> dict:
    """Dates and timelines in the draft that cannot all be true (showcase round 6).

    Each issue is one plain sentence naming the claim and why it is impossible — "Wednesday, June
    22, 2026: that date is a Monday", or "a result after the first month, but the story happened 6
    days ago". Holds the post: a reader can check every one of these against a calendar.
    """
    found = [str(i).strip() for i in (issues or []) if str(i).strip()]
    return build_finding(
        GATE_FACT_CONSISTENCY,
        explanation=(f"This draft states {len(found)} date or timeline claim(s) that cannot be true "
                     f"— a reader can check each one against a calendar, and one impossible date "
                     f"makes every other claim in the post look invented."),
        remediation=("Drop the weekday, the deadline or the elapsed-time claim, or restate it so it "
                     "matches when the story actually happened. Never replace it with a different "
                     "invented date or result."),
        score=float(len(found)), threshold=0.0,
        details=found[:10])


def forbidden_claim_finding(terms: Optional[list] = None) -> dict:
    """A number attached to a subject the author has forbidden any figure for (issue #1971).

    HARD and independent of grounding: the subject is on the list precisely because no figure
    about it can be sourced, so a "grounded" one is still invented. Built for posts here; the
    comment contract refuses the same way without a finding.
    """
    hit = [str(t).strip() for t in (terms or []) if str(t).strip()]
    return build_finding(
        GATE_FORBIDDEN_CLAIM,
        explanation=(f"This draft attaches a number to {len(hit)} subject(s) on your forbidden-claim "
                     f"list — figures you have said must never be published about them."),
        remediation=("Remove the number from every sentence that names the subject, or drop the "
                     "sentence. If the subject no longer belongs on the list, remove it under "
                     "Account → Who I Engage → Advanced → \"Never attach a number to…\" (or from "
                     "FORBIDDEN_CLAIM_TERMS if it is a global one)."),
        details=[f"Forbidden subject with a figure: {t}" for t in hit[:10]])


def slop_finding(hard_reasons: Optional[list] = None,
                 warn_reasons: Optional[list] = None) -> dict:
    """Deterministic AI-slop lint (issue #625 / D1). The draft still carries a pattern LinkedIn's
    2026 ranking suppresses after its regeneration budget ran out, so it is held with the exact
    constructions named — this gate is the only one that can tell the user *which sentence* to fix.
    """
    hard = [str(r).strip() for r in (hard_reasons or []) if str(r).strip()]
    warn = [str(r).strip() for r in (warn_reasons or []) if str(r).strip()]
    return build_finding(
        GATE_SLOP,
        explanation=(f"This draft still matches {len(hard)} AI-slop pattern(s) after being rewritten. "
                     f"LinkedIn's 2026 update suppresses these constructions outright, and readers "
                     f"skim past them, so it is held instead of auto-scheduled."),
        remediation=("Rewrite the flagged lines in the words you would actually say out loud — drop "
                     "the contrastive \"it's not X, it's Y\" framing, the manufactured \"here's the "
                     "kicker\" beats, the emoji bullets, and the reflex closer. Do not swap in "
                     "invented specifics for what you cut."),
        score=float(len(hard)), threshold=0.0,
        details=hard[:10] + [f"(advisory) {w}" for w in warn[:5]])


def preference_format_finding(reasons: Optional[list] = None) -> dict:
    """Build the advisory finding for a post that breaks the author's format preferences.

    Covers hashtags, emoji and banned phrases (issue #2922). ADVISORY (`demoted=False`): it
    explains, and holds nothing by itself.
    """
    notes = [str(r).strip() for r in (reasons or []) if str(r).strip()]
    return build_finding(
        GATE_PREFERENCE_FORMAT,
        explanation="This draft does not follow the formatting preferences set for your account.",
        remediation=("Remove the flagged hashtags, emoji or phrases, or change the preference in "
                     "your LEM settings."),
        demoted=False, details=notes[:10])


def unscored_finding(reason: str) -> dict:
    """Build the advisory finding for a grade whose AI checks did not run (issue #2927).

    Args:
        reason: Why there is no reading, e.g. `judge_unavailable` or `spend_cap`.

    Returns:
        An advisory finding (`demoted=False`) whose details start with `unscored`.
    """
    return build_finding(
        GATE_UNSCORED,
        explanation=("LEM could not run its AI checks (authenticity, near-duplicate) on this draft, "
                     "so only the deterministic checks were graded. It is not a passing score."),
        remediation="Read the draft yourself, or save a new revision to have LEM grade it again.",
        demoted=False, details=["unscored", reason])


def slide_slop_finding(hard_reasons: Optional[list] = None,
                       warn_reasons: Optional[list] = None,
                       demoted: bool = False) -> dict:
    """The deterministic AI-slop lint (issue #625 / D1) read over a deck's SLIDE text (issue #1512).

    On a carousel the slides are what the reader reads, but only the caption has ever been linted,
    so a tier-1 tell pileup, a banned scaffold opener or a bait closer on a slide was recorded
    nowhere.

    ADVISORY by default, and that is a deliberate posture rather than a shortcut: slide text is baked
    into rendered images with no review queue, so a hold cannot be cleared by editing and re-scoring
    the way the caption's `ai_slop` hold can — the only remedy is regenerating the whole deck. The
    `demoted` flag exists so the holding posture is one argument away once it is decided; nothing
    passes it today.

    No `score`/`threshold`, unlike the caption's `slop_finding` — this is a count of patterns, not a
    measurement against a limit, and the SPA renders the pair as "score N · your limit M". The
    caption's finding is only ever built when a HARD check fired, so its count is always ≥ 1; a
    deck's is built on ANY violation, and on the `post` surface most of the checks that fire on the
    concatenated slide text are WARN-severity (burstiness, rule-of-three, canned scaffold), which
    would have rendered the dominant case as "score 0 · your limit 0" beside an explanation saying
    it matched a pattern. The count lives in the explanation and every reason in `details`, the same
    way the other advisory finding (`malformed_asset_finding`) carries its reading.
    """
    hard = [str(r).strip() for r in (hard_reasons or []) if str(r).strip()]
    warn = [str(r).strip() for r in (warn_reasons or []) if str(r).strip()]
    counted = len(hard) or len(warn)
    return build_finding(
        GATE_SLIDE_SLOP,
        explanation=(f"This deck's slide text matches {counted} AI-slop pattern(s). On a document "
                     f"post the slides are what the reader actually reads, and LinkedIn's 2026 "
                     f"update suppresses these constructions."
                     + ("" if demoted else " Recorded for your review — the post is not held on it.")),
        remediation=("Slide text is rendered into images, so it cannot be edited and re-scored: "
                     "regenerate the carousel if the flagged constructions matter to you."),
        score=None, threshold=None, demoted=demoted,
        details=hard[:10] + [f"(advisory) {w}" for w in warn[:5]])


def deck_count_finding(items: int, claimed: Optional[list] = None,
                       counts: Optional[list] = None) -> dict:
    """The caption promises N items and the deck holds a different number (issue #2106).

    `deck_counts` (every item count the deck supports — its body slides, and its listed lines when
    it has any) rides on the finding because the deck cannot be re-read later — it is persisted as
    images — while the caption CAN be edited, so a re-score re-checks the edited caption against
    these recorded counts and releases the hold once they agree.
    """
    phrases = [str(p).strip() for p in (claimed or []) if str(p).strip()]
    quoted = ", ".join(f"“{p}”" for p in phrases) or "a number of items"
    finding = build_finding(
        GATE_DECK_COUNT,
        explanation=(f"The post text promises {quoted}, but the deck carries {int(items)} item "
                     f"slide(s). A reader who counts the slides sees a promise the post did not "
                     f"keep, so it is held for your review."),
        remediation=(f"Edit the post text so its count matches the {int(items)} slide(s) the deck "
                     f"holds, or regenerate the carousel."),
        details=phrases)
    finding["deck_items"] = int(items)
    finding["deck_counts"] = sorted({int(c) for c in (counts or [items])})
    return finding


def deck_topic_finding(score: float, threshold: float) -> dict:
    """The slides are about something other than the caption they ship under (issue #2106)."""
    return build_finding(
        GATE_DECK_TOPIC,
        explanation=(f"The slides share {round(score * 100)}% of their topic vocabulary with the "
                     f"post text (minimum {round(threshold * 100)}%) — the deck reads as a "
                     f"different post from the caption, so it is held for your review."),
        remediation=("Slide text is rendered into images, so it cannot be edited: regenerate the "
                     "carousel, or approve it as-is if the pairing is deliberate."),
        score=round(float(score), 4), threshold=round(float(threshold), 4))


def affiliate_promo_finding(disclosure: Optional[str] = None) -> dict:
    """Affiliate promotion published from the author's own account (issue #770).

    This is the one gate that is not a quality verdict — the draft may be perfect and it is still
    held. Consent to the program is a standing yes to LEM WRITING promotion; it is not a yes to any
    particular sentence going out over the author's name, and an endorsement is the one post type
    where "I never saw it before it published" is the outcome that costs them something. So every
    affiliate post waits for an explicit approval, and re-scoring cannot clear it: only the author
    pressing approve (or deleting the referral link) can.
    """
    return build_finding(
        GATE_AFFILIATE_PROMO,
        explanation=("This post promotes LinkedIn Engagement Manager and carries your referral link, "
                     "so it is a paid endorsement published under your name. Affiliate posts are "
                     "never auto-scheduled — this one is waiting for you to read it and approve it."),
        remediation=("Read it as your audience will. Approve it to schedule it, edit anything that "
                     "does not sound like you, or delete the referral link and the disclosure line "
                     "to turn it back into an ordinary post."),
        details=[d for d in [str(disclosure or "").strip()] if d])


def proof_finding(profile_synthesis: Optional[str] = None) -> dict:
    """The A2 personal-proof slot is empty — the draft states nothing only this author could (#1134).

    The sibling of `slop_finding` for the one review-gate check that never had a finding shape: the
    repair pass needs the failure in the same structured form as the rest, so the editor is told
    what to fix in the same vocabulary the review queue would have shown the author.
    """
    voice = str(profile_synthesis or "").strip()
    return build_finding(
        GATE_PERSONAL_PROOF,
        explanation=("This draft carries no concrete first-person lived detail — the one thing in a "
                     "post that cannot be written by anyone else. Without it the post reads as "
                     "interchangeable thought leadership, which LinkedIn's 2026 ranking demotes."),
        remediation=("Add one specific thing you actually did: a real number you measured, a client "
                     "moment, the mistake you made and what it cost. Do not invent one — use a "
                     "detail already in the draft's source material."),
        # ADVISORY, never a hold: no gate builds this finding, so a post carrying it is not being
        # held by it, and the SPA paints a `demoted` finding as the reason a draft is stuck.
        demoted=False,
        details=[f"Author voice reference: {voice[:400]}"] if voice else None)


def fabrication_finding(specifics: Optional[list] = None) -> dict:
    """First-person specifics in the draft that appear in NOTHING we supplied the writer (#1134).

    The story-bank half of the no-fabrication rule (#620), as a structured finding. Distinct from
    `fact_grounding_finding`, which grades a fact-anchored archetype's NUMBERS against the verified
    anchor list: this one fires on any invented personal specific, whatever the archetype.
    """
    invented = [str(s).strip() for s in (specifics or []) if str(s).strip()]
    return build_finding(
        GATE_FABRICATION,
        explanation=(f"This draft states {len(invented)} first-person specific(s) that appear in "
                     f"none of the material it was written from — the model invented them about "
                     f"you, and an invented detail under your name is the fastest way to lose the "
                     f"audience's trust."),
        remediation=("Cut each one, or replace it with a detail from your story bank. Never swap in "
                     "a different invented specific."),
        # ADVISORY for the same reason `proof_finding` is: nothing evaluates this gate, so it must
        # never render as the finding holding the post.
        demoted=False,
        score=float(len(invented)), threshold=0.0,
        details=[f"Unsourced specific: {s}" for s in invented[:10]])


def parse_gate_findings(raw: Any) -> list[dict]:
    """Coerce a persisted `posts.gate_reason` value (JSON string, bytes, or already-decoded list)
    into a list of findings. Anything unusable reads as 'no findings' — a malformed reason must
    never break the review queue.
    """
    if raw is None or raw == "":
        return []
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [f for f in raw if isinstance(f, dict) and f.get("gate")]


def demoting_findings(findings: Optional[list[dict]]) -> list[dict]:
    """The findings that hold a post at PENDING (vs. the advisory notes)."""
    return [f for f in (findings or []) if isinstance(f, dict) and f.get("demoted")]
