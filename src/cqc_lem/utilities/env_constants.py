"""Every `.env` value the app reads, resolved ONCE at import into module-level constants.

Reading the environment here and nowhere else is what makes a missing variable a startup-time fact
rather than a surprise deep inside a Celery task. The cost of that is the mirror rule: because these
are bound at import, a test that mutates `os.environ` will not move them — anything an operator must
be able to retune on a live box is read at its call site instead (see `comment_outcomes`), and the
constants here are the ones that legitimately need a restart to change.

Names in `MISSING_CONSTANTS` are the ones that fell back to a default, kept for diagnostics.
"""
import os

MISSING_CONSTANTS = []


def isTrue(s: str) -> bool:
    """Parse an env string as a boolean, accepting the shapes people actually type in a `.env`.

    Anything unrecognised — including an empty string — is False, so a typo'd flag leaves a feature
    OFF rather than accidentally enabling it.
    """
    return s.lower() in ['true', '1', 't', 'y', 'yes']


def get_constant_from_env(key: str, required: bool = False, default_value: str = None) -> str:
    """Read one env var, recording it in `MISSING_CONSTANTS` when it falls back to `default_value`.

    `required=True` raises `KeyError` at import so a mandatory secret fails the container start
    instead of the first task that needs it. An empty string counts as absent, not as a deliberate
    blank — a shell that exports a variable with no value is the same accident as not setting it.
    """
    if required:
        return os.environ[key]
    else:
        const = os.environ.get(key)
        if not const:
            MISSING_CONSTANTS.append(key)
            return default_value
        else:
            return const


# Get constants from GitHub Actions
try:
    IS_GITHUB_ACTION = isTrue(get_constant_from_env('GITHUB_ACTION_TRUE', default_value='False'))
except KeyError:
    IS_GITHUB_ACTION = False

# Get constants from environment .env file
OPENAI_API_KEY = get_constant_from_env('OPENAI_API_KEY')
LI_USER = get_constant_from_env('LI_USER')
LI_PASSWORD = get_constant_from_env('LI_PASSWORD')
LI_CLIENT_ID = get_constant_from_env('LI_CLIENT_ID')
LI_CLIENT_SECRET = get_constant_from_env('LI_CLIENT_SECRET')
LI_REDIRECT_URL = get_constant_from_env('LI_REDIRECT_URL')
LI_STATE_SALT = get_constant_from_env('LI_STATE_SALT')
# LinkedIn retires versioned-API versions ~a year after issue; a retired value makes every
# /rest/* call fail 426 NONEXISTENT_VERSION. Bump this — AND LI_API_VERSION in the deployment
# .env, which overrides it — at least annually. See upload_document() in linkedin/poster.py.
LI_API_VERSION = get_constant_from_env('LI_API_VERSION', default_value='202606')
# Member post analytics is opt-in. Main-app mode needs Community Management Standard; a separate
# Development-tier app can bridge an allowlisted test user while that request is reviewed.
LI_MEMBER_POST_ANALYTICS_ENABLED = isTrue(
    get_constant_from_env('LI_MEMBER_POST_ANALYTICS_ENABLED', default_value='False'))
LI_MEMBER_POST_ANALYTICS_USER_IDS = frozenset(
    int(value.strip())
    for value in get_constant_from_env('LI_MEMBER_POST_ANALYTICS_USER_IDS', default_value='').split(',')
    if value.strip().isdigit() and int(value.strip()) > 0
)
LI_MEMBER_POST_ANALYTICS_SEPARATE_APP_ENABLED = isTrue(
    get_constant_from_env('LI_MEMBER_POST_ANALYTICS_SEPARATE_APP_ENABLED', default_value='False'))
LI_MEMBER_POST_ANALYTICS_CLIENT_ID = get_constant_from_env('LI_MEMBER_POST_ANALYTICS_CLIENT_ID')
LI_MEMBER_POST_ANALYTICS_CLIENT_SECRET = get_constant_from_env('LI_MEMBER_POST_ANALYTICS_CLIENT_SECRET')
try:
    LI_MEMBER_POST_ANALYTICS_MAX_POSTS_PER_SWEEP = max(
        0, int(get_constant_from_env('LI_MEMBER_POST_ANALYTICS_MAX_POSTS_PER_SWEEP', default_value='20')))
except ValueError:
    LI_MEMBER_POST_ANALYTICS_MAX_POSTS_PER_SWEEP = 20
# Daily API follower/connection counts (#2702 Phase 2). OFF until the owner reconnects the analytics
# app with the new scopes; a missing granted scope also falls back silently to scraping.
LI_MEMBER_AUDIENCE_API_ENABLED = isTrue(
    get_constant_from_env('LI_MEMBER_AUDIENCE_API_ENABLED', default_value='False'))
PEXELS_API_KEY = get_constant_from_env('PEXELS_API_KEY')
PERPLEXITY_API_KEY = get_constant_from_env('PERPLEXITY_API_KEY')
HF_TOKEN = get_constant_from_env('HF_TOKEN')
REPLICATE_API_TOKEN = get_constant_from_env('REPLICATE_API_TOKEN')
REPLICATE_USERNAME = get_constant_from_env('REPLICATE_USERNAME', default_value='')
RUNWAYML_API_SECRET = get_constant_from_env('RUNWAYML_API_SECRET')

# --- Media generation defaults ---
# Video model: gen4_turbo (default, cheap, drop-in for the sunsetting gen3a_turbo),
# gen4.5 (quality) and veo3.1 (realism) are opt-in per-call. Ratio is the Runway
# resolution string; 960:960 is square 1:1 to match the base image.
DEFAULT_VIDEO_MODEL = get_constant_from_env('DEFAULT_VIDEO_MODEL', default_value='gen4_turbo')
DEFAULT_VIDEO_RATIO = get_constant_from_env('DEFAULT_VIDEO_RATIO', default_value='960:960')
DEFAULT_IMAGE_MODEL = get_constant_from_env('DEFAULT_IMAGE_MODEL', default_value='black-forest-labs/flux-dev')
DEFAULT_IMAGE_RATIO = get_constant_from_env('DEFAULT_IMAGE_RATIO', default_value='1:1')

# --- Image rendering backend (issue: newsletter cover quality) ---
# auto = gpt-image (lem-image via LiteLLM) first, FLUX via Replicate on failure.
# 'flux' forces the old path; 'gpt-image' disables the FLUX fallback.
IMAGE_BACKEND = get_constant_from_env('IMAGE_BACKEND', default_value='auto')
# gpt-image quality tier for hero renders (low|medium|high|auto).
IMAGE_QUALITY = get_constant_from_env('IMAGE_QUALITY', default_value='medium')
# Vision quality gate: total render attempts per image (1 = no regenerate). Mirrors the
# COMMENT_GATE pattern — bounded, and the gate itself fails OPEN on vision outages.
IMAGE_GATE_MAX_ATTEMPTS = int(get_constant_from_env('IMAGE_GATE_MAX_ATTEMPTS', default_value='2'))
# Manual "Generate image" clicks per user per hour (issue #1030). Every click is real inference
# spend on a button that can be held down, so it is bounded like AVATAR_SAMPLE_REGEN_MAX.
POST_IMAGE_GENERATE_MAX_PER_HOUR = int(
    get_constant_from_env('POST_IMAGE_GENERATE_MAX_PER_HOUR', default_value='20'))
# Surfaces where a gate rejection actually triggers a regenerate (elsewhere it only logs).
IMAGE_QUALITY_GATE_SURFACES = tuple(
    s.strip() for s in
    get_constant_from_env('IMAGE_QUALITY_GATE_SURFACES', default_value='newsletter,post_image,video').split(',')
    if s.strip())

# Video quality tiers. STANDARD is free (included in every plan); PREMIUM tiers cost
# video credits (deducted on a successful premium render, refunded on failure).
# Premium uses Veo (realism + native audio); with an active avatar it runs Veo
# image->video on the avatar image to keep the user's likeness, else text->video.
STANDARD_VIDEO_MODEL = get_constant_from_env('STANDARD_VIDEO_MODEL', default_value='gen4_turbo')
PREMIUM_VIDEO_MODEL = get_constant_from_env('PREMIUM_VIDEO_MODEL', default_value='veo3.1_fast')   # 1 credit
PREMIUM_TOP_VIDEO_MODEL = get_constant_from_env('PREMIUM_TOP_VIDEO_MODEL', default_value='veo3.1')  # 3 credits
PREMIUM_VIDEO_CREDITS = int(get_constant_from_env('PREMIUM_VIDEO_CREDITS', default_value='1'))
PREMIUM_TOP_VIDEO_CREDITS = int(get_constant_from_env('PREMIUM_TOP_VIDEO_CREDITS', default_value='3'))

# Video asset probe (issue #1280). Before a downloaded/generated video is accepted as the
# post's media, check it is non-empty and at least head-parseable as an MP4. The probe is
# fail-open: ffprobe absence / non-zero exit only blocks when the env flag is explicitly ON.
VIDEO_PROBE_ENABLED = isTrue(get_constant_from_env('VIDEO_PROBE_ENABLED', default_value='False'))
VIDEO_PROBE_MIN_SIZE_BYTES = int(get_constant_from_env('VIDEO_PROBE_MIN_SIZE_BYTES', default_value='64'))

# Muted-autoplay captions (issue #1278). VIDEO_CAPTIONS_ENABLED is the FALLBACK for the
# `video-captions-enabled` flag (utilities/flags.py) — read at the call site, never here, so the
# toggle can move without a deploy. The rest shape the burned card: the post's first 1-2 lines,
# wrapped, held over the window LinkedIn plays muted.
VIDEO_CAPTIONS_ENABLED = isTrue(get_constant_from_env('VIDEO_CAPTIONS_ENABLED', default_value='False'))
VIDEO_CAPTION_MAX_LINES = int(get_constant_from_env('VIDEO_CAPTION_MAX_LINES', default_value='3'))
VIDEO_CAPTION_MAX_CHARS_PER_LINE = int(get_constant_from_env('VIDEO_CAPTION_MAX_CHARS_PER_LINE',
                                                             default_value='42'))
VIDEO_CAPTION_HOLD_SECONDS = float(get_constant_from_env('VIDEO_CAPTION_HOLD_SECONDS',
                                                         default_value='3.0'))
# Local ffmpeg compute for the burn-in pass, attributed per post like the tutorial renderer's.
VIDEO_CAPTION_RENDER_COST_PER_MINUTE = float(
    get_constant_from_env('VIDEO_CAPTION_RENDER_COST_PER_MINUTE', default_value='0.01'))

# Showcase round 4: a video whose AI source frame was rejected falls back to a $0 code-drawn
# branded title card (`utilities/video_title_card.py`). Pexels stock is an explicit OPT-IN
# (default off): "model retirement" came back as an elderly couple. Read at the call site.
VIDEO_PEXELS_FALLBACK_ENABLED = isTrue(get_constant_from_env('VIDEO_PEXELS_FALLBACK_ENABLED',
                                                             default_value='False'))
VIDEO_TITLE_CARD_SECONDS = float(get_constant_from_env('VIDEO_TITLE_CARD_SECONDS',
                                                       default_value='7.0'))
# The deck cover's rotation may spend ONE gated editorial_concept render per deck it picks.
DECK_AI_COVER_ENABLED = isTrue(get_constant_from_env('DECK_AI_COVER_ENABLED', default_value='True'))

# --- Carousel content-slide imagery ---
# A body slide's picture is a code-drawn element of its OWN figures/points, else a typographic
# slide (#2241 showcase). Pexels stock is an explicit OPT-IN (CAROUSEL_PEXELS_ENABLED, default
# off): keyword stock put a hand on a button and a keyboard with a "ZOOM" logo on real decks.
# Replicate generation is OFF by default (costs money + only adds value with the user's active
# avatar). Rates are 0..1 fractions applied against a per-(post_id, slide) deterministic seed so
# regeneration is stable.
CAROUSEL_IMAGES_ENABLED = isTrue(get_constant_from_env('CAROUSEL_IMAGES_ENABLED', default_value='True'))
CAROUSEL_PEXELS_ENABLED = isTrue(get_constant_from_env('CAROUSEL_PEXELS_ENABLED', default_value='False'))
CAROUSEL_REPLICATE_ENABLED = isTrue(get_constant_from_env('CAROUSEL_REPLICATE_ENABLED', default_value='False'))
# Fraction of eligible content slides that MAY use Replicate generation (only when
# CAROUSEL_REPLICATE_ENABLED and the user has an active, relevant avatar). Low by default.
CAROUSEL_REPLICATE_RATE = float(get_constant_from_env('CAROUSEL_REPLICATE_RATE', default_value='0.34'))
# Fraction of content slides that get an image at all (1.0 = every content slide).
CAROUSEL_IMAGE_RATE = float(get_constant_from_env('CAROUSEL_IMAGE_RATE', default_value='1.0'))
# Use an LLM (lem-simple) to derive visual keywords from slide meaning. When off,
# a local keyword-extraction heuristic is used (no API call).
CAROUSEL_IMAGE_QUERY_LLM = isTrue(get_constant_from_env('CAROUSEL_IMAGE_QUERY_LLM', default_value='True'))

# --- Newsletter cover approval reminder (issue #1432) ---
# How far ahead of an edition's slot the author is emailed that its generated cover is still
# unapproved. The reminder beat is daily, so anything under 24h would leave slots it never covers.
NEWSLETTER_COVER_REMINDER_LEAD_HOURS = int(
    get_constant_from_env('NEWSLETTER_COVER_REMINDER_LEAD_HOURS', default_value='36'))

# --- Avatar preview / approval gate (issue #744) ---
# Sample renders a user must see BEFORE their avatar may be used on a published post, and how
# many times they may re-roll them. The cap sits on top of the credit ledger: samples cost
# inference money but no training credit, so without it "Regenerate" is an unbounded spend.
AVATAR_SAMPLE_REGEN_MAX = int(get_constant_from_env('AVATAR_SAMPLE_REGEN_MAX', default_value='3'))

# --- Avatar likeness probe on video source frames (issue #1279) ---
# Telemetry-only by default: a cheap lem-vision check that the generated source frame still
# depicts the user's declared likeness. The hold flag is OFF by default because a false positive
# would block a user's own video posts; enable only after the telemetry proves the probe reliable.
AVATAR_LIKENESS_PROBE_ENABLED = isTrue(
    get_constant_from_env('AVATAR_LIKENESS_PROBE_ENABLED', default_value='True'))
AVATAR_LIKENESS_VIDEO_HOLD_ENABLED = isTrue(
    get_constant_from_env('AVATAR_LIKENESS_VIDEO_HOLD_ENABLED', default_value='False'))
AVATAR_LIKENESS_PROBE_MODEL = get_constant_from_env(
    'AVATAR_LIKENESS_PROBE_MODEL', default_value='lem-vision')

# Inline feed reactions. Back ON: the #816 stand-down is lifted.
#
# The real break was never the reaction anchors — it was the card walk (#901): `Comment` lost its
# aria-label, so `_card_for_textbox` returned null for every post and every card-scoped lookup ran
# against a card that was never found. With the multi-route chains in place this was verified
# END-TO-END against a live session (2026-08-02): 'Reaction button state: no reaction' ->
# 'Reaction button state: Insightful' on a real post.
#
# Kept as a flag rather than deleted: it is the tourniquet for the next SDUI rotation, and flipping
# an env var beats shipping a revert.
INLINE_REACTIONS_ENABLED = isTrue(get_constant_from_env('INLINE_REACTIONS_ENABLED', default_value='True'))

# AI disclosure: append a short caption line to AI-visual posts. Guaranteed-visible
# fallback for C2PA (which self-signed certs can't make LinkedIn trust yet).
AI_DISCLOSURE_ENABLED = isTrue(get_constant_from_env('AI_DISCLOSURE_ENABLED', default_value='True'))
AI_DISCLOSURE_TEXT = get_constant_from_env('AI_DISCLOSURE_TEXT', default_value='\n\n(Visuals created with AI)')

# C2PA Content Credentials: best-effort signing of generated assets. No-ops unless
# enabled AND a cert+key pair is present. Self-signed is valid C2PA but flagged
# untrusted by validators — swap in a CA-issued cert (no code change) to gain trust.
C2PA_ENABLED = isTrue(get_constant_from_env('C2PA_ENABLED', default_value='False'))
C2PA_CERT_PATH = get_constant_from_env('C2PA_CERT_PATH', default_value='')
C2PA_KEY_PATH = get_constant_from_env('C2PA_KEY_PATH', default_value='')

TZ = get_constant_from_env('TZ', default_value='UTC')
CQC_LEM_CHECK_SCHEDULE_DELTA_MINUTES = int(get_constant_from_env('CQC_LEM_CHECK_SCHEDULE_DELTA_MINUTES', default_value='5'))
CQC_LEM_POST_TIME_DELTA_MINUTES = int(get_constant_from_env('CQC_LEM_POST_TIME_DELTA_MINUTES', default_value='20'))
API_PORT=get_constant_from_env('API_PORT', default_value='8000')
DEVICE_FARM_PROJECT_ARN=get_constant_from_env('DEVICE_FARM_PROJECT_ARN')
TEST_GRID_PROJECT_ARN=get_constant_from_env('TEST_GRID_PROJECT_ARN')
SELENIUM_HUB_HOST=get_constant_from_env('SELENIUM_HUB_HOST', default_value='selenium-chrome')
SELENIUM_HUB_PORT=get_constant_from_env('SELENIUM_HUB_PORT', default_value='4444')
SELENIUM_REGISTRATION_SECRET=get_constant_from_env('SELENIUM_REGISTRATION_SECRET', default_value='secret')
# The Grid's watchable debug node (docker-compose.grid.yml). It is a NINTH node on top of the pool
# the lanes are sized for, so its slot must not enter the saturation denominator — see
# capacity_alerts._pool_slots(). Empty string disables the exclusion (single-topology boxes).
SELENIUM_DEBUG_NODE_HOST=get_constant_from_env('SELENIUM_DEBUG_NODE_HOST', default_value='selenium-node-debug')
SELENIUM_KEEP_VIDEOS_X_DAYS=int(get_constant_from_env('SELENIUM_KEEP_VIDEOS_X_DAYS', default_value='7'))
# How long get_docker_driver waits for the Grid to report ready before giving up (issue #1339).
# This is a per-CALL-SITE stall, not a per-run one: there are 25 call sites of
# get_driver_wait_pair/get_docker_driver, get_driver_wait_pair retries only SessionNotCreatedException
# so the TimeoutError propagates on the first attempt, and every one of them pays this in full while
# the Grid is unreachable. Default 60 preserves the value that was hard-coded before.
SELENIUM_READY_TIMEOUT = int(get_constant_from_env('SELENIUM_READY_TIMEOUT', default_value='60'))
SELENIUM_RECORD_VIDEOS=isTrue(get_constant_from_env('SELENIUM_RECORD_VIDEOS', default_value='False'))
STREAMLIT_EMAIL=get_constant_from_env('STREAMLIT_EMAIL')
HEADLESS_BROWSER = isTrue(get_constant_from_env('HEADLESS_BROWSER', default_value='True'))
WAIT_DEFAULT_TIMEOUT = float(get_constant_from_env('WAIT_DEFAULT_TIMEOUT', default_value='15'))
MAX_WAIT_RETRY = int(get_constant_from_env('MAX_WAIT_RETRY', default_value='2'))
RETRY_PARSER_MAX_RETRY = int(get_constant_from_env('RETRY_PARSER_MAX_RETRY', default_value='3'))
SHOW_ERROR_LINE_NUMBERS = isTrue(get_constant_from_env('SHOW_ERROR_LINE_NUMBERS', default_value='False'))
PURGE_TASKS = isTrue(get_constant_from_env('PURGE_TASKS', default_value='False'))
CLEAR_SELENIUM_SESSIONS = isTrue(get_constant_from_env('CLEAR_SELENIUM_SESSIONS', default_value='False'))

AWS_APPLICATION_NAME=get_constant_from_env('AWS_APPLICATION_NAME', default_value='CQC=LEM')
AWS_APPLICATION_TAG=get_constant_from_env('AWS_APPLICATION_TAG', default_value='CQC=LEM')
AWS_ENV_TAG=get_constant_from_env('AWS_ENV_TAG', default_value='dev')
AWS_REGION=get_constant_from_env('AWS_REGION')
AWS_MYSQL_SECRET_NAME=get_constant_from_env('AWS_MYSQL_SECRET_NAME')

# MySQL connection pool (see get_db_connection in utilities/db.py). The pool is per PROCESS and
# grows lazily, so MYSQL_POOL_SIZE is a per-process CEILING, not a count of connections opened at
# startup: total worst case is roughly (app processes x MYSQL_POOL_SIZE) against MySQL's
# max_connections (151 today). mysql-connector caps pool size at 32.
MYSQL_POOL_ENABLED = isTrue(get_constant_from_env('MYSQL_POOL_ENABLED', default_value='True'))
MYSQL_POOL_SIZE = int(get_constant_from_env('MYSQL_POOL_SIZE', default_value='16'))

# Riding out a MySQL that is momentarily unreachable (issue #1660). Docker's embedded DNS failed to
# resolve the `mysql_db` service name once (errno 2005, "Unknown MySQL server host ... (-3)"), and
# the caller answered with its own fallback — get_active_user_ids() returned [], so a whole
# scheduler run silently engaged for nobody. Only errnos meaning the connection was NEVER
# established are retried, so no statement can run twice. Set attempts to 1 to turn the wait off.
MYSQL_CONNECT_RETRY_ATTEMPTS = int(get_constant_from_env('MYSQL_CONNECT_RETRY_ATTEMPTS',
                                                         default_value='3'))
MYSQL_CONNECT_RETRY_BACKOFF_SECONDS = float(
    get_constant_from_env('MYSQL_CONNECT_RETRY_BACKOFF_SECONDS', default_value='2.0'))

NGROK_CUSTOM_DOMAIN=get_constant_from_env('NGROK_CUSTOM_DOMAIN')
NGROK_FREE_DOMAIN=get_constant_from_env('NGROK_FREE_DOMAIN')
NGROK_API_PREFIX=get_constant_from_env('NGROK_API_PREFIX')

# Production public base URL — full scheme+host, no port, no trailing slash
# (e.g. https://lem.example.com). Canonical prod setting; takes precedence over
# all ngrok-derived URLs (use this when NGROK_PLAN=off).
PUBLIC_BASE_URL=get_constant_from_env('PUBLIC_BASE_URL')
if PUBLIC_BASE_URL:
    PUBLIC_BASE_URL = PUBLIC_BASE_URL.rstrip('/')

# Dynamic LinkedIn redirect URL precedence:
#   PUBLIC_BASE_URL (prod) > NGROK_CUSTOM_DOMAIN (dev/ngrok) > static LI_REDIRECT_URL env.
if PUBLIC_BASE_URL:
    LI_REDIRECT_URL = f"{PUBLIC_BASE_URL}/auth/linkedin/callback"
elif NGROK_CUSTOM_DOMAIN:
    LI_REDIRECT_URL = f"https://{NGROK_CUSTOM_DOMAIN}/auth/linkedin/callback"

LI_MEMBER_POST_ANALYTICS_REDIRECT_URL = get_constant_from_env(
    'LI_MEMBER_POST_ANALYTICS_REDIRECT_URL',
    default_value=(LI_REDIRECT_URL or '').replace(
        '/auth/linkedin/callback', '/auth/linkedin/analytics/callback'))

# API base URL precedence:
#   PUBLIC_BASE_URL (prod, port-less) > NGROK_CUSTOM_DOMAIN > PREFIX.FREE_DOMAIN
#   > API_BASE_URL env with :PORT (local dev fallback).
if PUBLIC_BASE_URL:
    API_BASE_URL = PUBLIC_BASE_URL
    API_URL_FINAL = PUBLIC_BASE_URL
elif NGROK_CUSTOM_DOMAIN:
    API_BASE_URL = f"https://{NGROK_CUSTOM_DOMAIN}"
    API_URL_FINAL = API_BASE_URL
elif NGROK_FREE_DOMAIN and NGROK_API_PREFIX:
    API_BASE_URL = f"https://{NGROK_API_PREFIX}.{NGROK_FREE_DOMAIN}"
    API_URL_FINAL = API_BASE_URL
else:
    API_BASE_URL = get_constant_from_env('API_BASE_URL', default_value='http://localhost')
    API_URL_FINAL = f"{API_BASE_URL}:{API_PORT}"

SENDGRID_API_KEY     = get_constant_from_env('SENDGRID_API_KEY')
SENDGRID_FROM_EMAIL  = get_constant_from_env('SENDGRID_FROM_EMAIL', default_value='noreply@example.com')
# Friendly From display name and Reply-To for outbound transactional mail. A recognizable
# From name that matches the sending domain and a real Reply-To reduce spam/phishing scores.
EMAIL_FROM_NAME      = get_constant_from_env('EMAIL_FROM_NAME', default_value='LinkedIn Engagement Manager')
EMAIL_REPLY_TO       = get_constant_from_env('EMAIL_REPLY_TO', default_value='')

# SMTP fallback (Gmail or any STARTTLS-capable server)
SMTP_HOST     = get_constant_from_env('SMTP_HOST', default_value='smtp.gmail.com')
SMTP_PORT     = int(get_constant_from_env('SMTP_PORT', default_value='587'))
SMTP_USER     = get_constant_from_env('SMTP_USER')
SMTP_PASSWORD = get_constant_from_env('SMTP_PASSWORD')

# Persistent-login session lifetime. Sliding idle window (session stays alive as long as the
# user is active within SESSION_IDLE_HOURS) capped by an absolute maximum from first login.
SESSION_IDLE_HOURS        = int(get_constant_from_env('SESSION_IDLE_HOURS', default_value='24'))
SESSION_ABSOLUTE_MAX_DAYS = int(get_constant_from_env('SESSION_ABSOLUTE_MAX_DAYS', default_value='30'))

# Session cookie (issue #745, phase 2b). The token lives in an httpOnly cookie so a script on the
# page can never read it. Secure defaults to on; local http:// dev sets SESSION_COOKIE_SECURE=false
# or the browser silently drops the cookie and every request looks logged out.
SESSION_COOKIE_NAME       = get_constant_from_env('SESSION_COOKIE_NAME', default_value='lem_session')
SESSION_COOKIE_SECURE     = get_constant_from_env('SESSION_COOKIE_SECURE', default_value='true').lower() == 'true'
SESSION_COOKIE_SAMESITE   = get_constant_from_env('SESSION_COOKIE_SAMESITE', default_value='lax').lower()

# Auth rate limiting (issue #745, phase 2b). Windows are per-email AND per-IP; the PIN attempt
# counter is the harder, DB-backed gate against a 6-digit PIN space.
AUTH_INIT_MAX_PER_HOUR    = int(get_constant_from_env('AUTH_INIT_MAX_PER_HOUR', default_value='5'))
AUTH_VERIFY_MAX_PER_HOUR  = int(get_constant_from_env('AUTH_VERIFY_MAX_PER_HOUR', default_value='10'))
AUTH_IP_MAX_PER_HOUR      = int(get_constant_from_env('AUTH_IP_MAX_PER_HOUR', default_value='30'))
PIN_MAX_ATTEMPTS          = int(get_constant_from_env('PIN_MAX_ATTEMPTS', default_value='5'))
PIN_LOCKOUT_MINUTES       = int(get_constant_from_env('PIN_LOCKOUT_MINUTES', default_value='15'))

# On-demand profile re-scrape (issue #1076). One scrape costs a Chrome session slot out of the
# fixed pool, so the manual button is bounded per user per day the same way the auth windows are.
PROFILE_REFRESH_MAX_PER_DAY = int(get_constant_from_env('PROFILE_REFRESH_MAX_PER_DAY', default_value='1'))

# Strong authentication (issue #745, phase 2c). WebAuthn is origin-bound: the RP id must be the
# registrable domain the SPA is served from and the origin must match exactly, or the browser
# refuses the ceremony. Both are DERIVED from PUBLIC_BASE_URL so a deploy cannot end up with a
# passkey bound to a hostname the app no longer answers on; override only for a split-host setup.
# WEBAUTHN_EXTRA_ORIGINS is a comma list for the local dev origin (http://localhost:5173).
WEBAUTHN_RP_ID            = get_constant_from_env('WEBAUTHN_RP_ID', default_value='')
WEBAUTHN_RP_NAME          = get_constant_from_env('WEBAUTHN_RP_NAME',
                                                  default_value='LinkedIn Engagement Manager')
WEBAUTHN_EXTRA_ORIGINS    = get_constant_from_env('WEBAUTHN_EXTRA_ORIGINS', default_value='')
# How long a proven factor keeps a session "fresh" for a credential-touching write (design §6.5).
STEP_UP_MAX_AGE_MINUTES   = int(get_constant_from_env('STEP_UP_MAX_AGE_MINUTES', default_value='5'))
# How long a ceremony in flight stays valid — a WebAuthn challenge or a pending second-factor login.
AUTH_CHALLENGE_TTL_SECONDS = int(get_constant_from_env('AUTH_CHALLENGE_TTL_SECONDS',
                                                       default_value='300'))
RECOVERY_CODE_COUNT       = int(get_constant_from_env('RECOVERY_CODE_COUNT', default_value='10'))
# Wrong codes a pending second-factor login survives before the handle is burned. This is the
# DURABLE guessing bound (auth_challenges.attempts) — the Redis limiter in front of it fails open.
SECOND_FACTOR_MAX_ATTEMPTS = int(get_constant_from_env('SECOND_FACTOR_MAX_ATTEMPTS',
                                                       default_value='5'))
# ...and the window those attempts are counted over, PER ACCOUNT rather than per pending login.
# Starting the sign-in again issues a new handle, so a per-handle counter alone would let the same
# 6-digit space be walked five guesses at a time forever; this is what makes the budget cumulative.
SECOND_FACTOR_ATTEMPT_WINDOW_MINUTES = int(
    get_constant_from_env('SECOND_FACTOR_ATTEMPT_WINDOW_MINUTES', default_value='15'))
# Kill switch for the whole 2c surface. OFF returns the account to its 2b behaviour (email PIN is
# sufficient, no step-up gate) WITHOUT touching a single enrolled factor, so a rollback is a flag.
STRONG_AUTH_ENABLED       = isTrue(get_constant_from_env('STRONG_AUTH_ENABLED', default_value='True'))

STRIPE_API_KEY            = get_constant_from_env('STRIPE_API_KEY')
STRIPE_WEBHOOK_SECRET     = get_constant_from_env('STRIPE_WEBHOOK_SECRET')
STRIPE_PRICE_ID_STARTER       = get_constant_from_env('STRIPE_PRICE_ID_STARTER')
STRIPE_PRICE_ID_PROFESSIONAL  = get_constant_from_env('STRIPE_PRICE_ID_PROFESSIONAL')
STRIPE_PRICE_ID_ENTERPRISE    = get_constant_from_env('STRIPE_PRICE_ID_ENTERPRISE')
FREE_TRIAL_DAYS           = int(get_constant_from_env('FREE_TRIAL_DAYS', default_value='14'))

# Early-adopter extended trial (issue #499). OFF by default: it changes billing terms, so every
# environment has to opt in explicitly rather than inheriting a longer trial from a deploy.
# Cohort caps live here (not in the DB) so P0/P1 can be retuned without a migration; setting a cap
# to 0 closes that cohort. When both are exhausted the user simply keeps the standard trial.
EARLY_ADOPTER_TRIAL_ENABLED = isTrue(get_constant_from_env('EARLY_ADOPTER_TRIAL_ENABLED', default_value='False'))
EARLY_ADOPTER_TRIAL_DAYS  = int(get_constant_from_env('EARLY_ADOPTER_TRIAL_DAYS', default_value='60'))
EARLY_ADOPTER_P0_SLOTS    = int(get_constant_from_env('EARLY_ADOPTER_P0_SLOTS', default_value='25'))
EARLY_ADOPTER_P1_SLOTS    = int(get_constant_from_env('EARLY_ADOPTER_P1_SLOTS', default_value='100'))
# Optional Stripe coupon applied at conversion for grant holders. Empty = no discount, trial only.
EARLY_ADOPTER_COUPON_ID   = get_constant_from_env('EARLY_ADOPTER_COUPON_ID', default_value='')

# Rollout phase (docs/launch-and-marketing-plan.md §A.1): P0 private early-adopter / P1 open beta /
# P2 GA. It is the single knob that sets the brand account's outbound volume (see brand_account.py);
# anything unrecognized falls back to P0 so a typo can never widen outbound.
LAUNCH_PHASE              = get_constant_from_env('LAUNCH_PHASE', default_value='P0')
# P0 trial cohort cap (issue #2377): while the phase resolves to P0, a NEW account is only created
# while fewer than this many self-serve trial accounts exist; past it the signup path offers the
# join-the-list form instead. Read only in P0 — P1/P2 never consult it.
P0_TRIAL_COHORT_CAP       = int(get_constant_from_env('P0_TRIAL_COHORT_CAP', default_value='25'))
# Dogfooding self-marketing (issue #504): the LEM brand LinkedIn account IS user 1 by convention
# (issue #736) — the first account on the box is the owner's own, and it always will be. No env var
# is required for the brand engine to run; this is an OPTIONAL override for a deployment that
# genuinely seats the brand elsewhere. Empty/unparseable = the convention (see brand_account.py).
BRAND_USER_ID             = get_constant_from_env('BRAND_USER_ID', default_value='')
# Trial signup URL the brand's content/DMs steer toward. Empty falls back to PUBLIC_BASE_URL (the
# landing page IS the signup surface), so a normal deployment needs no extra config.
BRAND_SIGNUP_URL          = get_constant_from_env('BRAND_SIGNUP_URL', default_value='')
# Extra hosts whose analytics we own (marketing site, blog, docs) — comma separated, bare host or
# full URL. UTM tagging is applied to these and to PUBLIC_BASE_URL/BRAND_SIGNUP_URL ONLY: stamping
# our campaign params on a third party's link would pollute their reporting and attribute nothing
# to us (utilities/marketing/attribution.py).
MARKETING_OWNED_DOMAINS   = get_constant_from_env('MARKETING_OWNED_DOMAINS', default_value='')

# Affiliate / ambassador program (issue #737). PERMANENT, not a launch-phase promo: LEM's marketing
# arm is its own users, so the program outlives P0/P1/P2 and the kill switch below exists for
# environments (dev, CI) that should not mint referral links at all.
#
# Two toggles, deliberately separate, and the split is the whole point of the design:
#   (A) affiliate STATUS  -> default ON with a one-click opt-out. Low risk: it grants a referral
#                            link and trial time. AFFILIATE_PROGRAM_ENABLED / _DEFAULT_ENROLLED.
#   (B) promotional CONTENT published from the user's OWN LinkedIn account -> default OFF, per user,
#       and un-settable without recorded consent. It is their professional identity; there is no env
#       var that can turn it on for anybody, which is why (B) has no default here at all.
AFFILIATE_PROGRAM_ENABLED = isTrue(get_constant_from_env('AFFILIATE_PROGRAM_ENABLED', default_value='True'))
AFFILIATE_DEFAULT_ENROLLED = isTrue(get_constant_from_env('AFFILIATE_DEFAULT_ENROLLED', default_value='True'))
# Trial days granted for BEING enrolled. OFF by default (owner decision 2026-08-01): the reward is
# per-referral and capped, because a flat join bonus pays every enrollee whether or not they ever
# refer anyone. Left as a knob rather than deleted — a launch push may want a join incentive — but a
# non-zero value here is a giveaway to the whole user base, and it is revoked on opt-out, which is
# the only thing that makes the "your trial returns to the standard N days" copy necessary.
# max(0, …) so a negative typo reads as "off" rather than silently skipping the > 0 guard everywhere.
AFFILIATE_ENROLLMENT_BONUS_DAYS = max(0, int(get_constant_from_env('AFFILIATE_ENROLLMENT_BONUS_DAYS', default_value='0')))
# Trial days per referral that ACTIVATES (not per click, not per raw signup). Earned, so opting out
# never claws these back.
AFFILIATE_REFERRAL_BONUS_DAYS = int(get_constant_from_env('AFFILIATE_REFERRAL_BONUS_DAYS', default_value='14'))
# Hard ceiling on total granted days per user. Without it a referral chain is unbounded free service
# against a per-user LLM cost that is not (docs/cost-performance-margin-plan.md).
AFFILIATE_MAX_REWARD_DAYS = int(get_constant_from_env('AFFILIATE_MAX_REWARD_DAYS', default_value='90'))
# Only users with a LinkedIn company page may be enrolled. The owner floated this as a possible
# cleaner boundary; OFF by default so the program is open to every user.
AFFILIATE_REQUIRE_COMPANY_PAGE = isTrue(get_constant_from_env('AFFILIATE_REQUIRE_COMPANY_PAGE', default_value='False'))
# The FTC 16 CFR §255 material-connection disclosure stamped on affiliate content. Overridable per
# environment (jurisdiction//brand voice); blank DISABLES publishing affiliate content entirely
# rather than publishing it undisclosed.
AFFILIATE_DISCLOSURE_TEXT = get_constant_from_env(
    'AFFILIATE_DISCLOSURE_TEXT',
    default_value='#ad — I get free LinkedIn Engagement Manager trial time when people sign up through my link.')
# Bumped whenever the (B) consent copy materially changes, so a stored consent can be told apart
# from consent to a different ask.
AFFILIATE_PROMO_CONSENT_VERSION = get_constant_from_env('AFFILIATE_PROMO_CONSENT_VERSION', default_value='v1')
# The (B) GENERATOR (issue #770). This is a kill switch for the writer, NOT a way to turn (B) on:
# recorded per-user consent is still the only thing that authorises promotional content, so with
# this True and nobody consented, nothing is written. It exists so ops can stop the writer without
# revoking anybody's consent.
AFFILIATE_PROMO_CONTENT_ENABLED = isTrue(get_constant_from_env('AFFILIATE_PROMO_CONTENT_ENABLED', default_value='True'))
# How many of the 70/20/10 governor's promo slots an affiliate post may claim: 1 in N. Affiliate
# promotion never ADDS a post — it claims a slot the promo cadence already allowed — so the 10%
# ceiling holds by construction and this only makes LEM promotion rarer than the author's own
# case studies. 1 = every promo slot (still ≤10% of posts).
AFFILIATE_PROMO_EVERY_N_PROMO_SLOTS = int(get_constant_from_env('AFFILIATE_PROMO_EVERY_N_PROMO_SLOTS', default_value='3'))
# Per-day ceiling on generated promotional pieces, drawn through human_pacing like every other
# per-day cap (so a pacing rest day writes none).
AFFILIATE_PROMO_MAX_PER_DAY = int(get_constant_from_env('AFFILIATE_PROMO_MAX_PER_DAY', default_value='1'))
# What the promotional copy is allowed to call the product. The writer may state NOTHING about it
# that is not in affiliate_content.PRODUCT_FACTS, and this is the name those facts are about.
AFFILIATE_PROMO_PRODUCT_NAME = get_constant_from_env('AFFILIATE_PROMO_PRODUCT_NAME',
                                                     default_value='LinkedIn Engagement Manager')

# Unit-economics inputs for the margin report (docs/cost-performance-margin-plan.md §C.1). Monthly
# tier prices mirror the SPA pricing table — override per environment instead of editing code so a
# price change never needs a deploy.
TIER_MRR_STARTER          = float(get_constant_from_env('TIER_MRR_STARTER', default_value='29'))
TIER_MRR_PROFESSIONAL     = float(get_constant_from_env('TIER_MRR_PROFESSIONAL', default_value='79'))
TIER_MRR_ENTERPRISE       = float(get_constant_from_env('TIER_MRR_ENTERPRISE', default_value='199'))
# Total monthly fixed infra spend (VPS + containers), amortized across active users. 0 = unknown,
# which reports contribution margin only rather than guessing a fixed cost.
INFRA_FIXED_MONTHLY       = float(get_constant_from_env('INFRA_FIXED_MONTHLY', default_value='0'))
# CAC and expected lifetime are OWNED by the marketing plan; imported here only for LTV:CAC/payback.
CAC_USD                   = float(get_constant_from_env('CAC_USD', default_value='0'))
EXPECTED_LIFETIME_MONTHS  = float(get_constant_from_env('EXPECTED_LIFETIME_MONTHS', default_value='12'))
# Where the weekly margin report is emailed. Empty = generate + track only, no email.
MARGIN_REPORT_EMAIL       = get_constant_from_env('MARGIN_REPORT_EMAIL', default_value='')

# Budget/anomaly alert thresholds (docs/cost-performance-margin-plan.md §E.2). Every one is a
# threshold, never a hardcoded price — tune per environment without a deploy.
# Per-user variable+semi-variable cost as a share of that user's tier MRR (0.25 = the §C.3 ceiling).
COST_ALERT_USER_COST_PCT  = float(get_constant_from_env('COST_ALERT_USER_COST_PCT', default_value='0.25'))
# System gross-margin floor (§C.3 target 70%).
COST_ALERT_MARGIN_FLOOR   = float(get_constant_from_env('COST_ALERT_MARGIN_FLOOR', default_value='0.70'))
# Spend anomaly: daily spend above μ + N×σ of the trailing window, and/or above a hard daily budget
# (0 = no absolute budget). The noise floor keeps a few cents from tripping σ on a quiet ledger.
COST_ALERT_SPEND_SIGMA    = float(get_constant_from_env('COST_ALERT_SPEND_SIGMA', default_value='3'))
COST_ALERT_DAILY_BUDGET   = float(get_constant_from_env('COST_ALERT_DAILY_BUDGET_USD', default_value='0'))
COST_ALERT_MIN_SPEND      = float(get_constant_from_env('COST_ALERT_MIN_SPEND_USD', default_value='1'))
# Cache-hit collapse: relative drop vs the trailing baseline, plus an optional absolute floor
# (0 = floor disabled). `MIN_CALLS` gates both so a handful of calls can't fake a collapse.
COST_ALERT_CACHE_DROP     = float(get_constant_from_env('COST_ALERT_CACHE_DROP_PCT', default_value='0.5'))
COST_ALERT_CACHE_FLOOR    = float(get_constant_from_env('COST_ALERT_CACHE_HIT_FLOOR', default_value='0'))
COST_ALERT_CACHE_MIN_CALLS = int(get_constant_from_env('COST_ALERT_CACHE_MIN_CALLS', default_value='50'))
# Share of spend that carries no user (system rows) or no feature — an instrumentation regression.
COST_ALERT_UNATTRIBUTED   = float(get_constant_from_env('COST_ALERT_UNATTRIBUTED_PCT', default_value='0.10'))
# Where budget alerts are emailed. Empty falls back to MARGIN_REPORT_EMAIL.
COST_ALERT_EMAIL          = get_constant_from_env('COST_ALERT_EMAIL', default_value='')

# Cost-aware down-routing (docs/cost-performance-margin-plan.md §D.1(1)). OFF by default: this can
# change which model writes a user's content, so it ships flag-gated and cohort-scoped. The LiteLLM
# proxy has its own switch (COST_AWARE_ROUTING_ENABLED) — BOTH must be on for a call to down-route.
# The app-side switch itself is NOT read here: `COST_ROUTING_ENABLED` is a runtime feature flag
# (utilities/flags.py, issue #651) whose fallback is that same env var, resolved at CALL time so a
# flip doesn't need a deploy. Reading it here too would freeze a second copy at import.
# Days of post outcomes each weekly evaluation reads.
COST_ROUTING_WINDOW_DAYS  = int(get_constant_from_env('COST_ROUTING_WINDOW_DAYS', default_value='28'))
# Posts required PER ARM before a bucket is judged at all — below this the experiment just runs on.
COST_ROUTING_MIN_SAMPLES  = int(get_constant_from_env('COST_ROUTING_MIN_SAMPLES', default_value='20'))
# Equivalence margin: the largest RELATIVE engagement drop still counted as "indistinguishable".
COST_ROUTING_MAX_QUALITY_DROP = float(get_constant_from_env('COST_ROUTING_MAX_QUALITY_DROP',
                                                            default_value='0.05'))
# Authenticity gate (§D.3), in score points: a bigger median drop — or a median under the floor —
# rolls the bucket back regardless of engagement.
COST_ROUTING_AUTH_MAX_DROP = float(get_constant_from_env('COST_ROUTING_AUTH_MAX_DROP',
                                                         default_value='5'))
COST_ROUTING_AUTH_FLOOR   = float(get_constant_from_env('COST_ROUTING_AUTH_FLOOR', default_value='60'))
# z for the non-inferiority confidence interval (1.96 = 95%).
COST_ROUTING_CONFIDENCE_Z = float(get_constant_from_env('COST_ROUTING_CONFIDENCE_Z',
                                                        default_value='1.96'))
# Days a rolled-back bucket is left alone before it may be re-proposed.
COST_ROUTING_COOLDOWN_DAYS = int(get_constant_from_env('COST_ROUTING_COOLDOWN_DAYS',
                                                       default_value='28'))
# Share of users a new experiment starts on, and how many buckets may run at once (blast radius).
COST_ROUTING_INITIAL_COHORT = float(get_constant_from_env('COST_ROUTING_INITIAL_COHORT_PCT',
                                                          default_value='0.1'))
COST_ROUTING_MAX_EXPERIMENTS = int(get_constant_from_env('COST_ROUTING_MAX_EXPERIMENTS',
                                                         default_value='1'))

# Capacity monitor (docs/scaling-plan.md §5e, issue #552). Watches whether the Chrome session cap and
# the Selenium lane concurrencies are actually being HIT, so the lanes get reviewed on evidence
# instead of on a user complaint about late tasks.
# Share of the session cap that counts as "claimed", and the share of samples that must breach it
# before it reads as a ceiling rather than healthy utilisation of a pool we paid for.
CAPACITY_SATURATION_PCT   = float(get_constant_from_env('CAPACITY_SATURATION_PCT', default_value='0.85'))
CAPACITY_SUSTAINED_PCT    = float(get_constant_from_env('CAPACITY_SUSTAINED_PCT', default_value='0.25'))
# Messages waiting on one Selenium lane before that lane is judged backed up.
CAPACITY_BACKLOG_TASKS    = int(get_constant_from_env('CAPACITY_BACKLOG_TASKS', default_value='3'))
# Seconds a task may wait for a Chrome session (p95) before the cap is the binding constraint.
CAPACITY_WAIT_SECONDS     = float(get_constant_from_env('CAPACITY_WAIT_SECONDS', default_value='60'))
# Rolling window: samples kept, and the minimum needed before any check is judged at all.
CAPACITY_WINDOW_SAMPLES   = int(get_constant_from_env('CAPACITY_WINDOW_SAMPLES', default_value='672'))
CAPACITY_MIN_SAMPLES      = int(get_constant_from_env('CAPACITY_MIN_SAMPLES', default_value='24'))
# File a GitHub issue on a sustained breach, and how long a re-breach waits before commenting again.
CAPACITY_ISSUE_ENABLED    = isTrue(get_constant_from_env('CAPACITY_ISSUE_ENABLED', default_value='true'))
CAPACITY_ISSUE_COOLDOWN_DAYS = int(get_constant_from_env('CAPACITY_ISSUE_COOLDOWN_DAYS',
                                                         default_value='7'))

NGROK_LIPREVIEW_PREFIX=get_constant_from_env('NGROK_LIPREVIEW_PREFIX')
if NGROK_FREE_DOMAIN and NGROK_LIPREVIEW_PREFIX:
    LINKEDIN_PREVIEW_URL = f"https://{NGROK_LIPREVIEW_PREFIX}.{NGROK_FREE_DOMAIN}"
else:
    LINKEDIN_PREVIEW_URL = get_constant_from_env('LINKEDIN_PREVIEW_URL', default_value='http://localhost:8081')

ADMIN_SECRET = get_constant_from_env('ADMIN_SECRET')

# --- Feedback triage admins (issue #793) ---
# Comma-separated emails that count as admins on top of the users.is_admin column. This is the
# bootstrap path: without at least one admin, non-admin feedback parks forever and nobody can reach
# the triage panel to release it. Empty adds nobody — the gate stays closed, never open.
ADMIN_USER_EMAILS = get_constant_from_env('ADMIN_USER_EMAILS', default_value='')

# Comma-separated bearer tokens accepted on /api routes. Empty disables the gate
# (local/dev) so only deployments that set it enforce token auth.
API_ACCESS_TOKENS = get_constant_from_env('API_ACCESS_TOKENS', default_value='')

# --- Marketing video tutorials (issue #505) ---
# Fully-automated SPA how-to videos: headless capture -> grounded script -> TTS -> ffmpeg MP4 ->
# YouTube. OFF by default: it renders + uploads public marketing assets, so it only runs where
# someone deliberately turned it on. The switch itself is a runtime feature flag
# (`tutorial-videos-enabled`, utilities/flags.py) whose fallback is TUTORIAL_VIDEOS_ENABLED — not
# read here, because a value frozen at import can't be flipped without a deploy.
# Where the capture browser points. Defaults to this deployment's own public URL.
TUTORIAL_SPA_BASE_URL = get_constant_from_env('TUTORIAL_SPA_BASE_URL', default_value='')
# A real LEM session token (+ its email) for the demo account whose screens the authenticated
# flows capture. Without it, auth-only flows are skipped rather than filmed at a login modal.
TUTORIAL_DEMO_SESSION_TOKEN = get_constant_from_env('TUTORIAL_DEMO_SESSION_TOKEN', default_value='')
TUTORIAL_DEMO_EMAIL = get_constant_from_env('TUTORIAL_DEMO_EMAIL', default_value='')
# Voice-over provider: 'openai-realtime' (default since #2258: tts-1's realtime-only successor,
# routed through LiteLLM), 'openai' (tts-1 via lem-tts, sunsets 2027-01-06; the revert path) or
# 'elevenlabs' (premium, needs ELEVENLABS_API_KEY + ELEVENLABS_VOICE_ID).
TUTORIAL_TTS_PROVIDER = get_constant_from_env('TUTORIAL_TTS_PROVIDER', default_value='openai-realtime')
TUTORIAL_TTS_MODEL = get_constant_from_env('TUTORIAL_TTS_MODEL', default_value='lem-tts')
TUTORIAL_TTS_VOICE = get_constant_from_env('TUTORIAL_TTS_VOICE', default_value='alloy')
# OpenAI tts-1 list price is $15.00 / 1M characters.
TUTORIAL_TTS_COST_PER_1K_CHARS = float(get_constant_from_env('TUTORIAL_TTS_COST_PER_1K_CHARS', default_value='0.015'))
TUTORIAL_TTS_REALTIME_MODEL = get_constant_from_env('TUTORIAL_TTS_REALTIME_MODEL', default_value='lem-tts-realtime')
# gpt-realtime-2.1-mini is token-billed, not per character: $0.60 / 1M text in, $20.00 / 1M audio
# out (list price, read 2026-10-09).
# Pinned beside it in .litellm/model_prices_snapshot.json.
TUTORIAL_TTS_REALTIME_COST_PER_1M_IN = float(
    get_constant_from_env('TUTORIAL_TTS_REALTIME_COST_PER_1M_IN', default_value='0.60'))
TUTORIAL_TTS_REALTIME_COST_PER_1M_OUT = float(
    get_constant_from_env('TUTORIAL_TTS_REALTIME_COST_PER_1M_OUT', default_value='20.00'))
ELEVENLABS_API_KEY = get_constant_from_env('ELEVENLABS_API_KEY')
ELEVENLABS_VOICE_ID = get_constant_from_env('ELEVENLABS_VOICE_ID', default_value='')
ELEVENLABS_MODEL = get_constant_from_env('ELEVENLABS_MODEL', default_value='eleven_turbo_v2_5')
ELEVENLABS_COST_PER_1K_CHARS = float(get_constant_from_env('ELEVENLABS_COST_PER_1K_CHARS', default_value='0.15'))
# Hard cap on narration length — a runaway script is the one thing that makes TTS expensive.
TUTORIAL_MAX_NARRATION_CHARS = int(get_constant_from_env('TUTORIAL_MAX_NARRATION_CHARS', default_value='1400'))
# Local ffmpeg render compute, attributed per video so a tutorial's true cost is visible.
TUTORIAL_RENDER_COST_PER_MINUTE = float(get_constant_from_env('TUTORIAL_RENDER_COST_PER_MINUTE', default_value='0.01'))
# Burn captions into the frame (needs an ffmpeg with libass). The .srt sidecar is always written.
TUTORIAL_BURN_CAPTIONS = isTrue(get_constant_from_env('TUTORIAL_BURN_CAPTIONS', default_value='False'))
TUTORIAL_THUMBNAIL_ENABLED = isTrue(get_constant_from_env('TUTORIAL_THUMBNAIL_ENABLED', default_value='False'))
# Re-film a flow at most this often even when nothing in the UI changed.
TUTORIAL_REFRESH_DAYS = int(get_constant_from_env('TUTORIAL_REFRESH_DAYS', default_value='90'))
# YouTube Data API v3 upload. Publishing no-ops (the MP4 still lands in assets) unless all three
# OAuth values are present. 'unlisted' by default so nothing goes public unreviewed.
YOUTUBE_CLIENT_ID = get_constant_from_env('YOUTUBE_CLIENT_ID', default_value='')
YOUTUBE_CLIENT_SECRET = get_constant_from_env('YOUTUBE_CLIENT_SECRET')
YOUTUBE_REFRESH_TOKEN = get_constant_from_env('YOUTUBE_REFRESH_TOKEN')
YOUTUBE_PRIVACY_STATUS = get_constant_from_env('YOUTUBE_PRIVACY_STATUS', default_value='unlisted')
# Where the weekly refresh-token health probe (issue #742) alerts when the grant is provably gone.
# Empty falls back to MARGIN_REPORT_EMAIL.
YOUTUBE_ALERT_EMAIL = get_constant_from_env('YOUTUBE_ALERT_EMAIL', default_value='')
# Where the impact report (issue #2643) is emailed. Empty falls back to MARGIN_REPORT_EMAIL.
IMPACT_REPORT_EMAIL = get_constant_from_env('IMPACT_REPORT_EMAIL', default_value='')
# The user the report measures (the owner's own account) and the tracker issue the one-line
# "ready" note goes on.
IMPACT_REPORT_USER_ID = get_constant_from_env('IMPACT_REPORT_USER_ID', default_value='1')
IMPACT_REPORT_ISSUE = get_constant_from_env('IMPACT_REPORT_ISSUE', default_value='2643')

# Set other constants here
USE_DOCKER_BROWSER = isTrue(get_constant_from_env('USE_DOCKER_BROWSER', default_value='True'))

# SPA footer version display. SHOW_VERSION_FOOTER toggles the small release-version
# text in the copyright footer (default on; set to false to hide it). APP_VERSION
# overrides the auto-detected version; when empty it falls back to the installed
# package metadata, which reflects the exact release baked into the running image.
SHOW_VERSION_FOOTER = isTrue(get_constant_from_env('SHOW_VERSION_FOOTER', default_value='True'))
APP_VERSION = get_constant_from_env('APP_VERSION', default_value='')


def get_app_version() -> str:
    """The release string the SPA footer and `/api/app-info` show — what is ACTUALLY running.

    `APP_VERSION` wins when set; otherwise the installed package metadata is read, which reflects
    the version baked into the running image rather than whatever tag is checked out on disk (the
    two diverge on a partial deploy). Returns `'unknown'` if neither can be determined — never
    raises, because a version display must not be able to break the page it sits on.
    """
    if APP_VERSION:
        return APP_VERSION
    try:
        from importlib.metadata import version
        return version('linkedin-engagement-manager')
    except Exception:
        return 'unknown'
