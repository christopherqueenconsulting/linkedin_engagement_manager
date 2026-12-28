"""Unit tests for newsletter publish task + dispatcher."""

from unittest.mock import MagicMock, patch

import pytest

from cqc_lem.app.task_outcome import LaneTaskFailed

pytestmark = pytest.mark.unit

_NL = "cqc_lem.app.engagement.newsletter"


@pytest.fixture(autouse=True)
def _no_sleep():
    with patch(f"{_NL}.time.sleep"):
        yield


class TestAutoPublishNewsletterEdition:
    def test_skips_when_disabled(self):
        from cqc_lem.app.engagement.newsletter import auto_publish_newsletter_edition
        with patch(f"{_NL}.get_newsletter_settings", return_value={"enabled": False}), \
             patch(f"{_NL}.get_current_profile") as gp:
            result = auto_publish_newsletter_edition.run(user_id=1)
        assert "not enabled" in result
        gp.assert_not_called()

    def test_publishes_and_marks(self):
        from cqc_lem.app.engagement.newsletter import auto_publish_newsletter_edition
        edition = {"title": "5 Levers", "subtitle": "The reach levers most creators miss.",
                   "body": "Hook\n\nSECTION\n\nBody."}
        with patch(f"{_NL}.get_newsletter_settings", return_value={"enabled": True, "topic": "reach", "align_with_blog": False}), \
             patch(f"{_NL}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_NL}.generate_newsletter_edition", return_value=edition), \
             patch(f"{_NL}._fill_and_publish_article", return_value=("https://x/pulse/5-levers", None)) as fill, \
             patch(f"{_NL}.mark_newsletter_published") as mark, \
             patch(f"{_NL}.quit_gracefully"):
            result = auto_publish_newsletter_edition.run(user_id=1)
        mark.assert_called_once()
        assert "Published newsletter: 5 Levers" in result
        # subtitle is threaded through to the publisher
        assert fill.call_args.kwargs.get("subtitle") == "The reach levers most creators miss."

    def test_align_with_blog_reaches_the_generator(self):
        """#967: the toggle used to change nothing — blog_content was hardcoded None."""
        from cqc_lem.app.engagement.newsletter import auto_publish_newsletter_edition
        edition = {"title": "T", "subtitle": "S", "body": "B"}
        settings = {"enabled": True, "topic": "reach", "align_with_blog": True}
        with patch(f"{_NL}.get_newsletter_settings", return_value=settings), \
             patch(f"{_NL}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_NL}.resolve_blog_source", return_value="my blog words") as resolve, \
             patch(f"{_NL}.generate_newsletter_edition", return_value=edition) as gen, \
             patch(f"{_NL}._fill_and_publish_article", return_value=("https://x/pulse/t", None)), \
             patch(f"{_NL}.mark_newsletter_published"), \
             patch(f"{_NL}.quit_gracefully"):
            auto_publish_newsletter_edition.run(user_id=1)
        resolve.assert_called_once_with(1, settings)
        assert gen.call_args.kwargs.get("blog_content") == "my blog words"


class TestFillEditionDescription:
    def test_returns_false_on_empty_subtitle(self):
        from cqc_lem.app.engagement.newsletter import _fill_edition_description
        assert _fill_edition_description(MagicMock(), MagicMock(), "") is False

    def test_non_fatal_when_field_absent(self):
        from cqc_lem.app.engagement.newsletter import _fill_edition_description
        with patch(f"{_NL}.find_first", return_value=None):
            assert _fill_edition_description(MagicMock(), MagicMock(), "about this edition") is False

    def test_fills_when_field_present(self):
        from cqc_lem.app.engagement.newsletter import _fill_edition_description
        el = MagicMock()
        with patch(f"{_NL}.find_first", return_value=el):
            assert _fill_edition_description(MagicMock(), MagicMock(), "about this edition") is True
        el.send_keys.assert_called_once()


class TestAutoPublishEdition:
    def test_skips_when_not_publishable(self):
        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        with patch(f"{_NL}.get_newsletter_edition", return_value={"user_id": 1, "status": "published"}), \
             patch(f"{_NL}.get_current_profile") as gp:
            result = auto_publish_edition.run(edition_id=9)
        assert "not publishable" in result
        gp.assert_not_called()

    def test_a_skipped_edition_is_never_published(self):
        """A skipped edition stays out of the publish path; only a restore (-> draft) re-enters it."""
        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        with patch(f"{_NL}.get_newsletter_edition", return_value={"user_id": 1, "status": "skipped"}), \
             patch(f"{_NL}.get_current_profile") as gp:
            result = auto_publish_edition.run(edition_id=9)
        assert "not publishable" in result
        gp.assert_not_called()

    def test_skips_when_missing(self):
        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        with patch(f"{_NL}.get_newsletter_edition", return_value=None), \
             patch(f"{_NL}.get_current_profile") as gp:
            result = auto_publish_edition.run(edition_id=9)
        assert "not publishable" in result
        gp.assert_not_called()

    def test_unapproved_draft_is_held_when_auto_publish_is_off(self):
        """Issue #1135 — the guard that mirrors the due-filter at the worker boundary."""
        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        edition = {"id": 9, "user_id": 1, "status": "draft", "title": "T", "body": "B"}
        with patch(f"{_NL}.get_newsletter_edition", return_value=edition), \
             patch(f"{_NL}.get_newsletter_settings",
                   return_value={"auto_publish_newsletters": False}) as settings, \
             patch(f"{_NL}.log_debug") as dbg, \
             patch(f"{_NL}.get_current_profile") as gp:
            result = auto_publish_edition.run(edition_id=9)
        assert "awaiting approval" in result
        gp.assert_not_called()                       # no Chrome slot spent on a held edition
        settings.assert_called_once_with(1)
        dbg.assert_called_once()                     # expected no-op -> DEBUG, never a warning

    def test_unapproved_draft_publishes_when_auto_publish_is_on(self):
        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        edition = {"id": 9, "user_id": 1, "status": "draft", "title": "T", "subtitle": None, "body": "B"}
        with patch(f"{_NL}.get_newsletter_edition", return_value=edition), \
             patch(f"{_NL}.get_newsletter_settings", return_value={"auto_publish_newsletters": True}), \
             patch(f"{_NL}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_NL}._fill_and_publish_article", return_value=("https://x/pulse/t", None)), \
             patch(f"{_NL}.mark_edition_published") as mark, \
             patch(f"{_NL}.quit_gracefully"):
            auto_publish_edition.run(edition_id=9)
        mark.assert_called_once_with(9, "https://x/pulse/t")

    def test_approved_edition_never_consults_the_toggle(self):
        """The toggle only decides whether an UNTOUCHED draft ships — an approval always stands."""
        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        edition = {"id": 9, "user_id": 1, "status": "approved", "title": "T", "subtitle": None, "body": "B"}
        with patch(f"{_NL}.get_newsletter_edition", return_value=edition), \
             patch(f"{_NL}.get_newsletter_settings",
                   return_value={"auto_publish_newsletters": False}) as settings, \
             patch(f"{_NL}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_NL}._fill_and_publish_article", return_value=("https://x/pulse/t", None)), \
             patch(f"{_NL}.mark_edition_published") as mark, \
             patch(f"{_NL}.quit_gracefully"):
            auto_publish_edition.run(edition_id=9)
        mark.assert_called_once_with(9, "https://x/pulse/t")
        settings.assert_not_called()

    def test_publishes_and_marks(self):
        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        edition = {"id": 9, "user_id": 1, "status": "approved", "title": "5 Levers",
                   "subtitle": "The reach levers.", "body": "Hook\n\nSECTION\n\nBody."}
        with patch(f"{_NL}.get_newsletter_edition", return_value=edition), \
             patch(f"{_NL}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_NL}._fill_and_publish_article", return_value=("https://x/pulse/5-levers", None)) as fill, \
             patch(f"{_NL}.mark_edition_published") as mark, \
             patch(f"{_NL}.mark_edition_failed") as fail, \
             patch(f"{_NL}.quit_gracefully"):
            result = auto_publish_edition.run(edition_id=9)
        mark.assert_called_once_with(9, "https://x/pulse/5-levers")
        fail.assert_not_called()
        assert "Published newsletter edition: 5 Levers" in result
        assert fill.call_args.kwargs.get("subtitle") == "The reach levers."

    def test_marks_failed_when_flow_incomplete(self):
        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        edition = {"id": 9, "user_id": 1, "status": "draft", "title": "T", "subtitle": None, "body": "B"}
        with patch(f"{_NL}.get_newsletter_edition", return_value=edition), \
             patch(f"{_NL}.get_newsletter_settings", return_value={"auto_publish_newsletters": True}), \
             patch(f"{_NL}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_NL}._fill_and_publish_article", return_value=(None, "article_publish")), \
             patch(f"{_NL}.mark_edition_published") as mark, \
             patch(f"{_NL}.mark_edition_failed") as fail, \
             patch(f"{_NL}.log_error") as log_err, \
             patch(f"{_NL}.quit_gracefully"), \
             pytest.raises(LaneTaskFailed, match="publish flow did not complete"):
            auto_publish_edition.run(edition_id=9)
        mark.assert_not_called()
        fail.assert_called_once_with(9)
        log_err.assert_called_once()
        assert log_err.call_args.kwargs.get("user_id") == 1
        assert log_err.call_args.kwargs.get("task_name") == "auto_publish_edition"
        assert log_err.call_args.kwargs.get("edition_id") == 9
        assert log_err.call_args.kwargs.get("failed_step") == "article_publish"

    def test_rate_limited_login_skips_without_filing_error(self):
        """Rate-limited login must skip quietly, not file an ERROR.

        Issue #1939: `get_current_profile` already downgrades a login rate-limit/cooldown to a
        WARNING and re-raises `LinkedInRateLimited` — the generic `except Exception` here used to
        catch it too and file a fresh ERROR (PostHog $exception) for a self-clearing back-off, 18x
        in 24h for one account. The edition must stay untouched (no `mark_edition_failed`) so it
        stays eligible for the next scheduled attempt.
        """
        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        from cqc_lem.utilities.linkedin.rate_limit import LinkedInRateLimited
        edition = {"id": 9, "user_id": 1, "status": "approved", "title": "T", "subtitle": None, "body": "B"}
        with patch(f"{_NL}.get_newsletter_edition", return_value=edition), \
             patch(f"{_NL}.get_current_profile", side_effect=LinkedInRateLimited("login cooldown")), \
             patch(f"{_NL}.mark_edition_failed") as fail, \
             patch(f"{_NL}.log_error") as log_err, \
             patch(f"{_NL}.log_debug") as dbg:
            result = auto_publish_edition.run(edition_id=9)
        fail.assert_not_called()
        log_err.assert_not_called()
        dbg.assert_called_once()
        assert "rate limited" in result

    @pytest.mark.parametrize("message,files_error", [
        ("Finding Username Field", False),
        ("Message: Waiting for Feed to load after login", False),
        ("Finding something else", True),
    ])
    def test_login_form_timeout_is_not_an_error(self, message, files_error):
        """#2905: the login-form miss already warned in `login_to_linkedin`; other timeouts still ERROR."""
        from selenium.common.exceptions import TimeoutException

        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        edition = {"id": 9, "user_id": 1, "status": "approved", "title": "T", "subtitle": None, "body": "B"}
        with patch(f"{_NL}.get_newsletter_edition", return_value=edition), \
             patch(f"{_NL}.get_current_profile", side_effect=TimeoutException(message)), \
             patch(f"{_NL}.mark_edition_failed") as fail, \
             patch(f"{_NL}.log_error") as log_err, \
             patch(f"{_NL}.log_debug") as dbg:
            with pytest.raises(LaneTaskFailed):
                auto_publish_edition.run(edition_id=9)
        fail.assert_not_called()
        assert log_err.called is files_error
        assert dbg.called is (not files_error)

    @pytest.mark.parametrize("marker", ["ERR_TUNNEL_CONNECTION_FAILED", "ERR_PROXY_AUTH_UNSUPPORTED"])
    def test_proxy_tunnel_failure_at_profile_start_is_not_an_error(self, marker):
        """#2959/#2972: get_current_profile already warned; the caller must not file an ERROR."""
        from selenium.common.exceptions import WebDriverException

        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        edition = {"id": 9, "user_id": 1, "status": "approved", "title": "T", "subtitle": None, "body": "B"}
        with patch(f"{_NL}.get_newsletter_edition", return_value=edition), \
             patch(f"{_NL}.get_current_profile",
                   side_effect=WebDriverException(f"unknown error: net::{marker}")), \
             patch(f"{_NL}.mark_edition_failed") as fail, \
             patch(f"{_NL}.log_error") as log_err, \
             patch(f"{_NL}.log_debug") as dbg:
            with pytest.raises(LaneTaskFailed):
                auto_publish_edition.run(edition_id=9)
        fail.assert_not_called()
        log_err.assert_not_called()
        dbg.assert_called()

    def test_proxy_tunnel_failure_mid_publish_warns_not_errors(self):
        """#2959: the tunnel dropping on /article/new/ is a proxy fact, warned once."""
        from selenium.common.exceptions import WebDriverException

        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        edition = {"id": 9, "user_id": 1, "status": "approved", "title": "T", "subtitle": None, "body": "B"}
        driver = MagicMock()
        driver.get.side_effect = WebDriverException("unknown error: net::ERR_TUNNEL_CONNECTION_FAILED")
        with patch(f"{_NL}.get_newsletter_edition", return_value=edition), \
             patch(f"{_NL}.get_current_profile", return_value=(driver, MagicMock(), "e", MagicMock())), \
             patch(f"{_NL}.mark_edition_failed") as fail, \
             patch(f"{_NL}.log_error") as log_err, \
             patch(f"{_NL}.log_warning") as warn, \
             patch(f"{_NL}.quit_gracefully"):
            with pytest.raises(LaneTaskFailed):
                auto_publish_edition.run(edition_id=9)
        fail.assert_called_once()
        log_err.assert_not_called()
        warn.assert_called_once()

    def test_logs_error_when_flow_incomplete_for_generated_edition(self):
        from cqc_lem.app.engagement.newsletter import NewsletterPublishIncomplete, auto_publish_newsletter_edition
        edition = {"title": "5 Levers", "subtitle": "S", "body": "B"}
        with patch(f"{_NL}.get_newsletter_settings", return_value={"enabled": True, "topic": "reach"}), \
             patch(f"{_NL}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_NL}.generate_newsletter_edition", return_value=edition), \
             patch(f"{_NL}._fill_and_publish_article", return_value=(None, "article_title")), \
             patch(f"{_NL}.mark_newsletter_published") as mark, \
             patch(f"{_NL}.log_error") as log_err, \
             patch(f"{_NL}.quit_gracefully"), \
             pytest.raises(LaneTaskFailed, match="did not complete") as info:
            auto_publish_newsletter_edition.run(user_id=1)
        mark.assert_not_called()
        log_err.assert_called_once()
        assert log_err.call_args.kwargs.get("user_id") == 1
        assert log_err.call_args.kwargs.get("task_name") == "auto_publish_newsletter_edition"
        assert log_err.call_args.kwargs.get("failed_step") == "article_title"
        exc = log_err.call_args.kwargs.get("exc")
        assert isinstance(exc, NewsletterPublishIncomplete)
        assert info.value.__cause__ is exc


class TestPublishSessionOpensWithImages:
    """#2094: `/article/new/` is fastboot, so an images-blocked session never mounts the editor."""

    def test_auto_publish_edition_requests_images(self):
        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        edition = {"id": 9, "user_id": 1, "status": "approved", "title": "T", "subtitle": None, "body": "B"}
        with patch(f"{_NL}.get_newsletter_edition", return_value=edition), \
             patch(f"{_NL}.get_current_profile",
                   return_value=(MagicMock(), MagicMock(), "e", MagicMock())) as gp, \
             patch(f"{_NL}._fill_and_publish_article", return_value=("https://x/pulse/t", None)), \
             patch(f"{_NL}.mark_edition_published"), \
             patch(f"{_NL}.quit_gracefully"):
            auto_publish_edition.run(edition_id=9)
        assert gp.call_args.kwargs.get("needs_images") is True

    def test_auto_publish_newsletter_edition_requests_images(self):
        from cqc_lem.app.engagement.newsletter import auto_publish_newsletter_edition
        with patch(f"{_NL}.get_newsletter_settings", return_value={"enabled": True, "topic": "reach"}), \
             patch(f"{_NL}.get_current_profile",
                   return_value=(MagicMock(), MagicMock(), "e", MagicMock())) as gp, \
             patch(f"{_NL}.generate_newsletter_edition", return_value={"title": "T", "body": "B"}), \
             patch(f"{_NL}._fill_and_publish_article", return_value=("https://x/pulse/t", None)), \
             patch(f"{_NL}.mark_newsletter_published"), \
             patch(f"{_NL}.quit_gracefully"):
            auto_publish_newsletter_edition.run(user_id=1)
        assert gp.call_args.kwargs.get("needs_images") is True


class TestSelectorMissFilesAnException:
    """#2094: a selector miss is an exception that is logged AND chained to the task's FAILURE.

    Before, it raised nothing, so `log_error` filed no `$exception` and the task ended in SUCCESS.
    """

    def test_selector_miss_logs_an_exception_and_fails_the_task(self):
        from cqc_lem.app.engagement.newsletter import NewsletterPublishIncomplete, auto_publish_edition
        edition = {"id": 9, "user_id": 1, "status": "approved", "title": "T", "subtitle": None, "body": "B"}
        with patch(f"{_NL}.get_newsletter_edition", return_value=edition), \
             patch(f"{_NL}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_NL}._fill_and_publish_article", return_value=(None, "article_title")), \
             patch(f"{_NL}.mark_edition_failed"), \
             patch(f"{_NL}.log_error") as log_err, \
             patch(f"{_NL}.quit_gracefully"), \
             pytest.raises(LaneTaskFailed) as info:
            auto_publish_edition.run(edition_id=9)
        exc = log_err.call_args.kwargs.get("exc")
        assert isinstance(exc, NewsletterPublishIncomplete)
        assert exc.failed_step == "article_title"
        assert "article_title" in str(exc)
        assert info.value.__cause__ is exc

    def test_the_logged_exception_reaches_posthog(self):
        """The real `log_error`, not a mock: `exc=` is what routes it to `capture_exception`."""
        from cqc_lem.app.engagement.newsletter import NewsletterPublishIncomplete, auto_publish_edition
        edition = {"id": 9, "user_id": 1, "status": "approved", "title": "T", "subtitle": None, "body": "B"}
        with patch(f"{_NL}.get_newsletter_edition", return_value=edition), \
             patch(f"{_NL}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_NL}._fill_and_publish_article", return_value=(None, "article_next")), \
             patch(f"{_NL}.mark_edition_failed"), \
             patch(f"{_NL}.quit_gracefully"), \
             patch("cqc_lem.utilities.logger._CAPTURE_EXCEPTIONS", True), \
             patch("cqc_lem.utilities.observability.capture_exception") as capture, \
             pytest.raises(LaneTaskFailed):
            auto_publish_edition.run(edition_id=9)
        capture.assert_called_once()
        assert isinstance(capture.call_args.args[0], NewsletterPublishIncomplete)

    def test_unknown_step_still_names_itself(self):
        from cqc_lem.app.engagement.newsletter import NewsletterPublishIncomplete
        assert "unknown step" in str(NewsletterPublishIncomplete(None))


def _run_generate(*, settings, pending, latest=None, gen_now=True,
                  edition=None, edition_side_effect=None, create_ret=1, create_side_effect=None,
                  user_ids=None, tz_side_effect=None, blog_side_effect=None, gen_spy=None):
    """Drive auto_generate_newsletter_drafts with the new pure-count collaborators mocked out."""
    from contextlib import ExitStack

    from cqc_lem.app.run_scheduler import auto_generate_newsletter_drafts
    if edition is None:
        edition = {"title": "T", "subtitle": "S", "body": "B"}
    if user_ids is None:
        user_ids = [1]
    blog_kw = {"side_effect": blog_side_effect} if blog_side_effect else {"return_value": None}
    gen_kw = {"side_effect": edition_side_effect} if edition_side_effect else {"return_value": edition}
    create_kw = {"side_effect": create_side_effect} if create_side_effect else {"return_value": create_ret}
    tz_kw = {"side_effect": tz_side_effect} if tz_side_effect else {"return_value": "UTC"}
    with ExitStack() as es:
        p = es.enter_context
        p(patch("cqc_lem.utilities.db.get_enabled_newsletter_user_ids", return_value=user_ids))
        p(patch("cqc_lem.utilities.db.get_newsletter_settings", return_value=settings))
        p(patch("cqc_lem.utilities.db.get_user_timezone", **tz_kw))
        p(patch("cqc_lem.utilities.db.count_pending_newsletter_editions", return_value=pending))
        p(patch("cqc_lem.utilities.db.get_latest_edition_scheduled_for", return_value=latest))
        create = p(patch("cqc_lem.utilities.db.create_newsletter_edition", **create_kw))
        p(patch("cqc_lem.utilities.db.get_pending_newsletter_editions", return_value=[]))
        p(patch("cqc_lem.utilities.db.get_recent_newsletter_subjects", return_value=[]))
        p(patch("cqc_lem.utilities.db.get_recent_newsletter_blueprint_history", return_value=[]))
        p(patch("cqc_lem.utilities.db.get_engagement_preferences", return_value={}))
        p(patch("cqc_lem.utilities.linkedin.helper.load_profile_for_user", return_value=MagicMock()))
        p(patch("cqc_lem.utilities.ai.ai_helper.get_or_create_profile_synthesis", return_value="voice brief"))
        p(patch("cqc_lem.utilities.ai.ai_helper.plan_newsletter_topics", return_value=[]))
        gen = p(patch("cqc_lem.utilities.ai.ai_helper.generate_newsletter_edition", **gen_kw))
        blog = p(patch("cqc_lem.utilities.blog_source.resolve_blog_source", **blog_kw))
        p(patch("cqc_lem.utilities.ai.content_research.research_topic",
                return_value={"findings": "", "sources": []}))
        p(patch("cqc_lem.utilities.newsletter.should_generate_now", return_value=gen_now))
        notify = p(patch("cqc_lem.utilities.notifications.notify_newsletter_draft_ready"))
        result = auto_generate_newsletter_drafts()
    if gen_spy is not None:
        gen_spy.extend([gen, blog])
    return result, create, notify


_SETTINGS = {"publish_day": 1, "publish_hour": 9, "cadence": "weekly", "last_published_at": None,
             "topic": "reach", "max_queued_drafts": 1, "generate_lead_days": 3}


def _settings(**overrides):
    return {**_SETTINGS, **overrides}


class TestGenerateNewsletterDrafts:
    def test_bootstrap_generates_one(self):
        result, create, notify = _run_generate(settings=_settings(max_queued_drafts=1), pending=0)
        create.assert_called_once()
        notify.assert_called_once()
        assert "Generated 1 newsletter draft" in result

    def test_the_draft_ready_email_carries_the_accounts_publish_gate(self):
        """Issue #1135 — "if you do nothing it auto-publishes" is only true for an opted-in user.

        This email is the ONE thing that tells an opted-out author the draft needs them, so the
        setting has to reach it; the old copy told exactly those people not to bother.
        """
        _, _, notify = _run_generate(settings=_settings(auto_publish_newsletters=False), pending=0)
        assert notify.call_args[1]["auto_publish"] is False

        _, _, notify = _run_generate(settings=_settings(auto_publish_newsletters=True), pending=0)
        assert notify.call_args[1]["auto_publish"] is True

    def test_fills_queue_to_cap(self):
        # cap 5, empty queue → generate all 5 upcoming slots in one run.
        result, create, notify = _run_generate(settings=_settings(max_queued_drafts=5), pending=0)
        assert create.call_count == 5
        assert notify.call_count == 5
        assert "Generated 5 newsletter draft" in result

    def test_skips_when_queue_full(self):
        # pending == cap → nothing to add.
        result, create, _ = _run_generate(settings=_settings(max_queued_drafts=3), pending=3)
        create.assert_not_called()
        assert "Generated 0 newsletter draft" in result

    def test_bootstrap_gate_blocks_when_not_time_yet(self):
        # First-ever draft (pending 0) waits for the lead window.
        result, create, _ = _run_generate(settings=_settings(max_queued_drafts=2), pending=0, gen_now=False)
        create.assert_not_called()
        assert "Generated 0 newsletter draft" in result

    def test_rolling_refill_ignores_lead_gate(self):
        # Queue already rolling (pending > 0) → top up to cap even though the lead gate would say "not yet".
        result, create, _ = _run_generate(settings=_settings(max_queued_drafts=3), pending=2, gen_now=False)
        create.assert_called_once()
        assert "Generated 1 newsletter draft" in result

    def test_stops_when_generation_fails_midway(self):
        result, create, notify = _run_generate(
            settings=_settings(max_queued_drafts=3), pending=0,
            edition_side_effect=[{"title": "T", "subtitle": "S", "body": "B"}, None])
        create.assert_called_once()
        assert "Generated 1 newsletter draft" in result

    def test_stops_on_duplicate_slot(self):
        # create returning 0 (uq_user_slot collision) halts this user's run.
        result, create, _ = _run_generate(
            settings=_settings(max_queued_drafts=3), pending=0, create_side_effect=[10, 0])
        assert create.call_count == 2
        assert "Generated 1 newsletter draft" in result

    def test_blog_source_resolved_per_edition(self):
        """#967: each edition repurposes a DIFFERENT recent article, not one fetched per run."""
        spy = []
        _run_generate(settings=_settings(max_queued_drafts=3, align_with_blog=True), pending=0,
                      blog_side_effect=["article one", "article two", "article three"], gen_spy=spy)
        gen, blog = spy
        assert blog.call_count == 3
        assert [c.kwargs.get("blog_content") for c in gen.call_args_list] == [
            "article one", "article two", "article three"]

    def test_blog_source_stops_refetching_once_empty(self):
        """Nothing readable on the first try means nothing readable this run — don't pay 3x for it."""
        spy = []
        _run_generate(settings=_settings(max_queued_drafts=3, align_with_blog=True), pending=0,
                      blog_side_effect=[None, "never reached"], gen_spy=spy)
        gen, blog = spy
        blog.assert_called_once()
        assert [c.kwargs.get("blog_content") for c in gen.call_args_list] == [None, None, None]

    def test_blog_source_not_resolved_when_toggle_off(self):
        spy = []
        _run_generate(settings=_settings(max_queued_drafts=2, align_with_blog=False), pending=0,
                      gen_spy=spy)
        gen, blog = spy
        blog.assert_not_called()
        assert all(c.kwargs.get("blog_content") is None for c in gen.call_args_list)

    def test_one_user_failure_does_not_stop_loop(self):
        result, create, _ = _run_generate(
            settings=_settings(max_queued_drafts=1), pending=0, user_ids=[1, 2],
            tz_side_effect=[Exception("boom"), "UTC"])
        create.assert_called_once()
        assert "Generated 1 newsletter draft" in result


def _run_generate_for_user(*, settings, pending, latest=None, gen_now=True, edition=None,
                           create_ret=1):
    """Drive generate_newsletter_drafts_for_user (the on-demand per-user top-up) with collaborators
    mocked out.
    """
    from contextlib import ExitStack

    from cqc_lem.app.run_scheduler import generate_newsletter_drafts_for_user
    if edition is None:
        edition = {"title": "T", "subtitle": "S", "body": "B"}
    with ExitStack() as es:
        p = es.enter_context
        p(patch("cqc_lem.utilities.db.get_newsletter_settings", return_value=settings))
        p(patch("cqc_lem.utilities.db.get_user_timezone", return_value="UTC"))
        p(patch("cqc_lem.utilities.db.count_pending_newsletter_editions", return_value=pending))
        p(patch("cqc_lem.utilities.db.get_latest_edition_scheduled_for", return_value=latest))
        create = p(patch("cqc_lem.utilities.db.create_newsletter_edition", return_value=create_ret))
        p(patch("cqc_lem.utilities.db.get_pending_newsletter_editions", return_value=[]))
        p(patch("cqc_lem.utilities.db.get_recent_newsletter_subjects", return_value=[]))
        p(patch("cqc_lem.utilities.db.get_recent_newsletter_blueprint_history", return_value=[]))
        p(patch("cqc_lem.utilities.db.get_engagement_preferences", return_value={}))
        p(patch("cqc_lem.utilities.linkedin.helper.load_profile_for_user", return_value=MagicMock()))
        p(patch("cqc_lem.utilities.ai.ai_helper.get_or_create_profile_synthesis", return_value="voice brief"))
        p(patch("cqc_lem.utilities.ai.ai_helper.plan_newsletter_topics", return_value=[]))
        p(patch("cqc_lem.utilities.ai.ai_helper.generate_newsletter_edition", return_value=edition))
        p(patch("cqc_lem.utilities.ai.content_research.research_topic",
                return_value={"findings": "", "sources": []}))
        p(patch("cqc_lem.utilities.newsletter.should_generate_now", return_value=gen_now))
        p(patch("cqc_lem.utilities.notifications.notify_newsletter_draft_ready"))
        result = generate_newsletter_drafts_for_user.run(user_id=1)
    return result, create


class TestGenerateNewsletterDraftsForUser:
    def test_disabled_user_generates_nothing(self):
        result, create = _run_generate_for_user(
            settings=_settings(enabled=False, max_queued_drafts=3), pending=1)
        create.assert_not_called()
        assert "disabled" in result

    def test_raising_count_adds_delta_when_one_exists(self):
        # User already has one draft; count raised to 3 → fill the two freed slots.
        result, create = _run_generate_for_user(
            settings=_settings(enabled=True, max_queued_drafts=3), pending=1)
        assert create.call_count == 2
        assert "Generated 2 newsletter draft" in result

    def test_bypasses_bootstrap_lead_gate(self):
        # Empty queue, outside the lead window: an explicit settings change still fills ahead.
        result, create = _run_generate_for_user(
            settings=_settings(enabled=True, max_queued_drafts=2), pending=0, gen_now=False)
        assert create.call_count == 2
        assert "Generated 2 newsletter draft" in result

    def test_skips_when_queue_full(self):
        result, create = _run_generate_for_user(
            settings=_settings(enabled=True, max_queued_drafts=2), pending=2)
        create.assert_not_called()
        assert "Generated 0 newsletter draft" in result


class TestTopupPlansDistinctSubjects:
    def _drive(self, planned, pending=0, existing_subjects=None, recent=None,
               shape_history=None, research=None, gen_captures=None):
        from contextlib import ExitStack

        from cqc_lem.app.run_scheduler import auto_generate_newsletter_drafts

        def _gen(profile, topic=None, prefs=None, blog_content=None, subject=None,
                 avoid_subjects=None, profile_synthesis=None, guidance=None, blueprint=None,
                 avoid_openers=None, research=None):
            if gen_captures is not None:
                gen_captures.append({"subject": subject, "blueprint": blueprint,
                                     "avoid_openers": avoid_openers, "research": research})
            # Echo the planned subject as the generated edition's canonical subject.
            base = subject.split(" — angle:")[0] if subject else "Auto"
            return {"title": f"Title for {base}", "subtitle": "S", "subject": base, "body": "B",
                    "format": (blueprint or {}).get("format"),
                    "hook_style": (blueprint or {}).get("hook_style"),
                    "opening_line": f"Opening for {base}"}

        with ExitStack() as es:
            p = es.enter_context
            p(patch("cqc_lem.utilities.db.get_enabled_newsletter_user_ids", return_value=[1]))
            p(patch("cqc_lem.utilities.db.get_newsletter_settings",
                    return_value=_settings(max_queued_drafts=max(1, len(planned)))))
            p(patch("cqc_lem.utilities.db.get_user_timezone", return_value="UTC"))
            p(patch("cqc_lem.utilities.db.count_pending_newsletter_editions", return_value=pending))
            p(patch("cqc_lem.utilities.db.get_latest_edition_scheduled_for", return_value=None))
            pending_eds = [{"id": i, "subject": s} for i, s in enumerate(existing_subjects or [])]
            p(patch("cqc_lem.utilities.db.get_pending_newsletter_editions", return_value=pending_eds))
            p(patch("cqc_lem.utilities.db.get_recent_newsletter_subjects", return_value=recent or []))
            p(patch("cqc_lem.utilities.db.get_recent_newsletter_blueprint_history",
                    return_value=shape_history or []))
            p(patch("cqc_lem.utilities.db.get_engagement_preferences", return_value={}))
            create = p(patch("cqc_lem.utilities.db.create_newsletter_edition", return_value=1))
            p(patch("cqc_lem.utilities.linkedin.helper.load_profile_for_user", return_value=MagicMock()))
            p(patch("cqc_lem.utilities.ai.ai_helper.get_or_create_profile_synthesis", return_value="brief"))
            plan = p(patch("cqc_lem.utilities.ai.ai_helper.plan_newsletter_topics", return_value=planned))
            p(patch("cqc_lem.utilities.ai.ai_helper.generate_newsletter_edition", side_effect=_gen))
            research_mock = p(patch("cqc_lem.utilities.ai.content_research.research_topic",
                                    return_value=research or {"findings": "", "sources": []}))
            p(patch("cqc_lem.utilities.newsletter.should_generate_now", return_value=True))
            p(patch("cqc_lem.utilities.notifications.notify_newsletter_draft_ready"))
            result = auto_generate_newsletter_drafts()
        self.research_mock = research_mock
        return result, create, plan

    def test_plans_then_persists_distinct_subjects(self):
        planned = [{"subject": "Alpha", "angle": "a"}, {"subject": "Beta", "angle": "b"}]
        result, create, plan = self._drive(planned)
        plan.assert_called_once()
        assert create.call_count == 2
        subjects = [c.kwargs["subject"] for c in create.call_args_list]
        assert subjects == ["Alpha", "Beta"]  # distinct, planned, and persisted
        assert "Generated 2 newsletter draft" in result

    def test_history_fed_into_planning(self):
        planned = [{"subject": "New1", "angle": "a"}]
        result, create, plan = self._drive(
            planned, pending=0, existing_subjects=["Queued Subj"], recent=["Published Subj"])
        prior = plan.call_args[0][3]  # (synthesis, description, prefs, prior_subjects, count)
        assert "Queued Subj" in prior and "Published Subj" in prior

    def test_falls_back_to_single_topic_when_planning_empty(self):
        # Planner returns [] (e.g. LLM failure) → still generate one edition per slot, subject=None ok.
        result, create, plan = self._drive([], pending=0)
        # _settings default max_queued_drafts=1 via max(1, 0)
        assert create.call_count == 1
        assert "Generated 1 newsletter draft" in result

    def test_blueprint_and_research_threaded_and_persisted(self):
        planned = [
            {"subject": "Alpha", "angle": "a", "format": "case_study", "hook_style": "micro_story",
             "cta_style": "reply_question"},
            {"subject": "Beta", "angle": "b", "format": "listicle", "hook_style": "bold_claim",
             "cta_style": "challenge"},
        ]
        captures = []
        result, create, _ = self._drive(
            planned, research={"findings": "Fresh stat: 42% (2026, Acme).", "sources": [{"url": "https://x"}]},
            gen_captures=captures)
        # Blueprint + research reach the writer for every edition.
        assert [c["blueprint"]["format"] for c in captures] == ["case_study", "listicle"]
        assert all(c["research"]["findings"].startswith("Fresh stat") for c in captures)
        # Exactly ONE research call per edition (cost guard).
        assert self.research_mock.call_count == 2
        # Shape persisted alongside the edition.
        kw = create.call_args_list[0].kwargs
        assert kw["edition_format"] == "case_study" and kw["hook_style"] == "micro_story"
        assert kw["opening_line"] == "Opening for Alpha"
        assert kw["blueprint"]["format"] == "case_study"
        assert "structure" not in kw["blueprint"]  # compact form persisted, skeleton lives in code
        assert "Generated 2 newsletter draft" in result

    def test_shape_history_fed_into_planning(self):
        history = [{"subject": "S1", "format": "deep_dive", "hook_style": "question",
                    "opening_line": "Old opener one."},
                   {"subject": "S2", "format": "framework", "hook_style": "surprising_stat",
                    "opening_line": "Old opener two."}]
        planned = [{"subject": "New", "angle": "x", "format": "case_study",
                    "hook_style": "micro_story", "cta_style": "debate"}]
        captures = []
        self._drive(planned, shape_history=history, gen_captures=captures)
        plan_kwargs = None
        # plan mock reference lives inside _drive's return; re-drive to inspect via captured kwargs
        _, _, plan = self._drive(planned, shape_history=history, gen_captures=[])
        plan_kwargs = plan.call_args.kwargs
        assert plan_kwargs["recent_formats"] == ["deep_dive", "framework"]
        assert plan_kwargs["recent_hook_styles"] == ["question", "surprising_stat"]
        # Prior openers are fed to the writer as an avoid list.
        assert "Old opener one." in captures[0]["avoid_openers"]
        assert "Old opener two." in captures[0]["avoid_openers"]

    def test_new_openers_accumulate_within_run(self):
        planned = [
            {"subject": "Alpha", "angle": "a", "format": "case_study", "hook_style": "micro_story",
             "cta_style": "reply_question"},
            {"subject": "Beta", "angle": "b", "format": "listicle", "hook_style": "bold_claim",
             "cta_style": "challenge"},
        ]
        captures = []
        self._drive(planned, gen_captures=captures)
        # The second edition must avoid the FIRST edition's just-written opening line too.
        assert "Opening for Alpha" in captures[1]["avoid_openers"]


def _run_regenerate(*, edition, guidance=None, others=None, recent=None, new_ed=None,
                    shape_history=None, research=None, settings=None, blog_content=None,
                    hold_stored=True):
    from contextlib import ExitStack

    from cqc_lem.app.run_scheduler import regenerate_newsletter_edition
    if new_ed is None:
        new_ed = {"title": "New T", "subtitle": "New S", "subject": "New Subject", "body": "New B"}
    captured = {}

    def _gen(profile, topic=None, prefs=None, blog_content=None, subject=None, avoid_subjects=None,
             profile_synthesis=None, guidance=None, blueprint=None, avoid_openers=None,
             research=None):
        captured["blog_content"] = blog_content
        captured["subject"] = subject
        captured["avoid"] = avoid_subjects
        captured["guidance"] = guidance
        captured["blueprint"] = blueprint
        captured["avoid_openers"] = avoid_openers
        captured["research"] = research
        return new_ed

    with ExitStack() as es:
        p = es.enter_context
        p(patch("cqc_lem.utilities.db.get_newsletter_edition", return_value=edition))
        p(patch("cqc_lem.utilities.db.get_newsletter_settings", return_value=settings or _settings()))
        p(patch("cqc_lem.utilities.db.get_engagement_preferences", return_value={}))
        blog = p(patch("cqc_lem.utilities.blog_source.resolve_blog_source", return_value=blog_content))
        pending_eds = [{"id": o_id, "subject": s} for o_id, s in (others or [])]
        p(patch("cqc_lem.utilities.db.get_pending_newsletter_editions", return_value=pending_eds))
        p(patch("cqc_lem.utilities.db.get_recent_newsletter_subjects", return_value=recent or []))
        p(patch("cqc_lem.utilities.db.get_recent_newsletter_blueprint_history",
                return_value=shape_history or []))
        p(patch("cqc_lem.utilities.linkedin.helper.load_profile_for_user", return_value=MagicMock()))
        p(patch("cqc_lem.utilities.ai.ai_helper.get_or_create_profile_synthesis", return_value="brief"))
        p(patch("cqc_lem.utilities.ai.ai_helper.generate_newsletter_edition", side_effect=_gen))
        research_mock = p(patch("cqc_lem.utilities.ai.content_research.research_topic",
                                return_value=research or {"findings": "", "sources": []}))
        upd = p(patch("cqc_lem.utilities.db.update_newsletter_edition", return_value=True))
        hold = p(patch("cqc_lem.utilities.db.set_edition_fact_hold", return_value=hold_stored))
        result = regenerate_newsletter_edition.run(edition_id=edition["id"], guidance=guidance)
    captured["hold"] = hold
    captured["research_calls"] = research_mock.call_count
    captured["blog_calls"] = blog.call_count
    return result, upd, captured


class TestRegenerateNewsletterEdition:
    def test_not_regenerable_when_published(self):
        result, upd, _ = _run_regenerate(
            edition={"id": 9, "user_id": 1, "status": "published", "subject": "X"})
        assert "not regenerable" in result
        upd.assert_not_called()

    def test_with_guidance_keeps_subject_and_applies_it(self):
        ed = {"id": 9, "user_id": 1, "status": "draft", "subject": "Original Subject"}
        result, upd, cap = _run_regenerate(edition=ed, guidance="Focus on hiring")
        assert cap["subject"] == "Original Subject"  # guidance -> current subject is the starting point
        assert cap["guidance"] == "Focus on hiring"
        assert upd.call_args.kwargs["status"] == "draft"  # resets to draft
        assert "Regenerated" in result

    def test_without_guidance_ai_decides_fresh(self):
        ed = {"id": 9, "user_id": 1, "status": "approved", "subject": "Original Subject"}
        result, upd, cap = _run_regenerate(edition=ed, guidance=None)
        assert cap["subject"] is None  # no guidance -> AI picks a fresh, distinct subject
        assert upd.call_args.kwargs["status"] == "draft"
        assert upd.call_args.kwargs["subject"] == "New Subject"  # persisted from the regenerated edition

    def test_blog_source_reaches_the_rewrite(self):
        """#967: a regenerated edition repurposes the blog too, not just the first draft."""
        ed = {"id": 9, "user_id": 1, "status": "draft", "subject": "Mine"}
        _, _, cap = _run_regenerate(edition=ed, settings=_settings(align_with_blog=True),
                                    blog_content="my blog words")
        assert cap["blog_calls"] == 1
        assert cap["blog_content"] == "my blog words"

    def test_avoids_other_editions_subjects(self):
        ed = {"id": 9, "user_id": 1, "status": "draft", "subject": "Mine"}
        result, upd, cap = _run_regenerate(
            edition=ed, others=[(9, "Mine"), (10, "Other Queued")], recent=["Past One"])
        assert "Other Queued" in cap["avoid"] and "Past One" in cap["avoid"]
        assert "Mine" not in cap["avoid"]  # this edition's own subject excluded

    def test_rotates_shape_away_from_history_and_persists(self):
        ed = {"id": 9, "user_id": 1, "status": "draft", "subject": "Mine"}
        history = [{"subject": "Mine", "format": "deep_dive", "hook_style": "question",
                    "opening_line": "Most founders treat X like Y."}]
        result, upd, cap = _run_regenerate(edition=ed, shape_history=history)
        # A fresh blueprint is built in code: not the edition's own previous shape.
        assert cap["blueprint"]["format"] != "deep_dive"
        assert cap["blueprint"]["hook_style"] != "question"
        assert "Most founders treat X like Y." in cap["avoid_openers"]
        # Exactly ONE research call per regenerate.
        assert cap["research_calls"] == 1
        # New shape persisted on the row (blueprint in compact form).
        kw = upd.call_args.kwargs
        assert kw["edition_format"] == cap["blueprint"]["format"] or kw["edition_format"] is None
        assert kw["blueprint"]["format"] == cap["blueprint"]["format"]
        assert "structure" not in kw["blueprint"]

    def test_guidance_format_hint_honored(self):
        ed = {"id": 9, "user_id": 1, "status": "draft", "subject": "Mine"}
        result, upd, cap = _run_regenerate(edition=ed, guidance="Rewrite this as a case study please")
        assert cap["blueprint"]["format"] == "case_study"

    def test_research_findings_reach_the_writer(self):
        ed = {"id": 9, "user_id": 1, "status": "draft", "subject": "Mine"}
        result, upd, cap = _run_regenerate(
            edition=ed, research={"findings": "In March 2026, 61% of B2B teams...", "sources": []})
        assert cap["research"]["findings"].startswith("In March 2026")


class TestPublishScheduledEditions:
    def test_dispatches_due_editions(self):
        # Two DIFFERENT users each with one due edition -> one dispatch each (<=1 per user per run).
        from datetime import datetime

        from cqc_lem.app.run_scheduler import auto_publish_scheduled_editions
        with patch("cqc_lem.utilities.db.get_editions_due_to_publish",
                   return_value=[{"id": 3, "user_id": 1}, {"id": 8, "user_id": 2}]), \
             patch("cqc_lem.utilities.db.get_pending_newsletter_editions",
                   side_effect=lambda uid: [{"id": 3 if uid == 1 else 8, "status": "approved",
                                             "scheduled_for": datetime(2026, 1, 1)}]), \
             patch("cqc_lem.utilities.db.get_newsletter_settings", return_value={}), \
             patch("cqc_lem.app.engagement.newsletter.auto_publish_edition") as task:
            result = auto_publish_scheduled_editions()
        assert task.apply_async.call_count == 2
        assert "2 newsletter edition" in result


class TestApprovedCoverPath:
    """Issue #893 — the ONE place that decides a cover may reach LinkedIn."""

    def test_pending_review_cover_is_never_published(self):
        from cqc_lem.app.engagement.newsletter import _approved_cover_path
        edition = {"user_id": 1, "cover_image_path": "images/newsletter_covers/1/a.png",
                   "cover_image_status": "pending_review"}
        with patch("cqc_lem.utilities.newsletter_cover.cover_abs_path",
                   return_value="/assets/a.png") as resolve:
            assert _approved_cover_path(edition) is None
        resolve.assert_not_called()

    def test_approved_cover_resolves_to_a_path(self):
        from cqc_lem.app.engagement.newsletter import _approved_cover_path
        edition = {"user_id": 1, "cover_image_path": "images/newsletter_covers/1/a.png",
                   "cover_image_status": "approved"}
        with patch("cqc_lem.utilities.newsletter_cover.cover_abs_path",
                   return_value="/assets/a.png"):
            assert _approved_cover_path(edition) == "/assets/a.png"

    def test_no_cover_at_all_is_none(self):
        from cqc_lem.app.engagement.newsletter import _approved_cover_path
        assert _approved_cover_path({"user_id": 1}) is None

    def test_approved_cover_whose_file_vanished_warns_and_publishes_without_it(self):
        from cqc_lem.app.engagement.newsletter import _approved_cover_path
        edition = {"user_id": 1, "cover_image_path": "images/newsletter_covers/1/gone.png",
                   "cover_image_status": "approved"}
        with patch("cqc_lem.utilities.newsletter_cover.cover_abs_path", return_value=None), \
             patch(f"{_NL}.log_warning") as warn:
            assert _approved_cover_path(edition) is None
        warn.assert_called_once()

    def test_publish_threads_the_approved_cover_to_the_editor(self):
        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        edition = {"id": 9, "user_id": 1, "status": "approved", "title": "T", "subtitle": "S",
                   "body": "B", "cover_image_path": "images/newsletter_covers/1/a.png",
                   "cover_image_status": "approved"}
        with patch(f"{_NL}.get_newsletter_edition", return_value=edition), \
             patch(f"{_NL}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch("cqc_lem.utilities.newsletter_cover.cover_abs_path", return_value="/assets/a.png"), \
             patch(f"{_NL}._fill_and_publish_article", return_value=("https://x/pulse/t", None)) as fill, \
             patch(f"{_NL}.mark_edition_published"), \
             patch(f"{_NL}.quit_gracefully"):
            auto_publish_edition.run(edition_id=9)
        assert fill.call_args.kwargs.get("cover_image_path") == "/assets/a.png"

    def test_publish_sends_no_cover_when_one_is_still_pending(self):
        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        edition = {"id": 9, "user_id": 1, "status": "approved", "title": "T", "subtitle": "S",
                   "body": "B", "cover_image_path": "images/newsletter_covers/1/a.png",
                   "cover_image_status": "pending_review"}
        with patch(f"{_NL}.get_newsletter_edition", return_value=edition), \
             patch(f"{_NL}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_NL}._fill_and_publish_article", return_value=("https://x/pulse/t", None)) as fill, \
             patch(f"{_NL}.mark_edition_published"), \
             patch(f"{_NL}.quit_gracefully"):
            auto_publish_edition.run(edition_id=9)
        assert fill.call_args.kwargs.get("cover_image_path") is None


class TestGenerateNewsletterCoverTask:
    def test_missing_edition_is_a_no_op(self):
        from cqc_lem.app.run_scheduler import generate_newsletter_cover
        with patch("cqc_lem.utilities.db.get_newsletter_edition", return_value=None), \
             patch("cqc_lem.utilities.newsletter_cover.generate_cover_for_edition") as gen:
            result = generate_newsletter_cover.run(edition_id=9)
        assert "not found" in result
        gen.assert_not_called()

    def test_a_generated_cover_lands_pending_review(self):
        from cqc_lem.app.run_scheduler import generate_newsletter_cover
        edition = {"id": 9, "user_id": 3, "title": "T", "subtitle": "S", "body": "B"}
        with patch("cqc_lem.utilities.db.get_newsletter_edition", return_value=edition), \
             patch("cqc_lem.utilities.linkedin.helper.load_profile_for_user", return_value=MagicMock()), \
             patch("cqc_lem.utilities.newsletter_cover.generate_cover_for_edition",
                   return_value=("images/newsletter_covers/3/a.png", None)), \
             patch("cqc_lem.utilities.db.set_edition_cover_image") as store:
            result = generate_newsletter_cover.run(edition_id=9)
        assert "Generated cover" in result
        assert store.call_args[0] == (9, 3, "images/newsletter_covers/3/a.png", "ai",
                                      "pending_review")

    def test_a_failed_generation_writes_nothing(self):
        from cqc_lem.app.run_scheduler import generate_newsletter_cover
        edition = {"id": 9, "user_id": 3, "title": "T", "subtitle": "S", "body": "B"}
        with patch("cqc_lem.utilities.db.get_newsletter_edition", return_value=edition), \
             patch("cqc_lem.utilities.linkedin.helper.load_profile_for_user", return_value=MagicMock()), \
             patch("cqc_lem.utilities.newsletter_cover.generate_cover_for_edition",
                   return_value=(None, "Image generation failed")), \
             patch("cqc_lem.utilities.db.set_edition_cover_image") as store:
            result = generate_newsletter_cover.run(edition_id=9)
        assert "No cover generated" in result
        store.assert_not_called()

    def test_regenerating_deletes_the_cover_it_replaced(self):
        # The row only holds one path — the file it replaced is unreachable from then on, so
        # leaving it behind grows the assets volume with every re-generation.
        from cqc_lem.app.run_scheduler import generate_newsletter_cover
        edition = {"id": 9, "user_id": 3, "title": "T", "subtitle": "S", "body": "B",
                   "cover_image_path": "images/newsletter_covers/3/old.png"}
        with patch("cqc_lem.utilities.db.get_newsletter_edition", return_value=edition), \
             patch("cqc_lem.utilities.linkedin.helper.load_profile_for_user", return_value=MagicMock()), \
             patch("cqc_lem.utilities.newsletter_cover.generate_cover_for_edition",
                   return_value=("images/newsletter_covers/3/new.png", None)), \
             patch("cqc_lem.utilities.db.set_edition_cover_image", return_value=True), \
             patch("cqc_lem.utilities.newsletter_cover.remove_cover_file") as rm:
            generate_newsletter_cover.run(edition_id=9)
        assert rm.call_args_list[0][0][0] == "images/newsletter_covers/3/old.png"

    def test_a_failed_row_write_leaves_no_orphan_render(self):
        from cqc_lem.app.run_scheduler import generate_newsletter_cover
        edition = {"id": 9, "user_id": 3, "title": "T", "subtitle": "S", "body": "B"}
        with patch("cqc_lem.utilities.db.get_newsletter_edition", return_value=edition), \
             patch("cqc_lem.utilities.linkedin.helper.load_profile_for_user", return_value=MagicMock()), \
             patch("cqc_lem.utilities.newsletter_cover.generate_cover_for_edition",
                   return_value=("images/newsletter_covers/3/a.png", None)), \
             patch("cqc_lem.utilities.db.set_edition_cover_image", return_value=False), \
             patch("cqc_lem.utilities.newsletter_cover.remove_cover_file") as rm:
            result = generate_newsletter_cover.run(edition_id=9)
        assert "not stored" in result
        assert rm.call_args[0][0] == "images/newsletter_covers/3/a.png"

    def test_a_profile_that_will_not_load_does_not_stop_the_cover(self):
        from cqc_lem.app.run_scheduler import generate_newsletter_cover
        edition = {"id": 9, "user_id": 3, "title": "T", "subtitle": "S", "body": "B"}
        with patch("cqc_lem.utilities.db.get_newsletter_edition", return_value=edition), \
             patch("cqc_lem.utilities.linkedin.helper.load_profile_for_user",
                   side_effect=RuntimeError("no session")), \
             patch("cqc_lem.utilities.newsletter_cover.generate_cover_for_edition",
                   return_value=("images/newsletter_covers/3/a.png", None)) as gen, \
             patch("cqc_lem.utilities.db.set_edition_cover_image"):
            generate_newsletter_cover.run(edition_id=9)
        assert gen.call_args[1]["profile"] is None


class TestCoverAutoQueue:
    """The account-settings opt-in: a new draft only gets a cover when the author asked for it."""

    def test_off_by_default_queues_nothing(self):
        with patch("cqc_lem.app.run_scheduler.generate_newsletter_cover") as cover:
            _run_generate(settings=_settings(max_queued_drafts=1), pending=0)
        cover.apply_async.assert_not_called()

    def test_on_queues_one_cover_per_new_draft(self):
        with patch("cqc_lem.app.run_scheduler.generate_newsletter_cover") as cover:
            _run_generate(settings=_settings(max_queued_drafts=2, cover_image_auto=True),
                          pending=0, create_ret=77)
        assert cover.apply_async.call_count == 2
        assert cover.apply_async.call_args[1]["kwargs"] == {"edition_id": 77}


class TestPendingCoverIsLegible:
    """Issue #1432 — the drop is designed, so it is reported, never escalated."""

    def test_dropping_a_pending_cover_logs_info_not_a_warning(self):
        # A repeated log_warning re-emits at ERROR and files a defect; publishing cover-less on an
        # unapproved cover is the DESIGNED outcome, so it must never take that path.
        from cqc_lem.app.engagement.newsletter import _approved_cover_path
        edition = {"user_id": 1, "cover_image_path": "images/newsletter_covers/1/a.png",
                   "cover_image_status": "pending_review"}
        with patch(f"{_NL}.log_info") as info, patch(f"{_NL}.log_warning") as warn:
            assert _approved_cover_path(edition) is None
        info.assert_called_once()
        warn.assert_not_called()

    def test_an_edition_with_no_cover_at_all_says_nothing(self):
        from cqc_lem.app.engagement.newsletter import _approved_cover_path
        with patch(f"{_NL}.log_info") as info:
            assert _approved_cover_path({"user_id": 1}) is None
        info.assert_not_called()

    def test_an_approved_cover_says_nothing(self):
        from cqc_lem.app.engagement.newsletter import _approved_cover_path
        edition = {"user_id": 1, "cover_image_path": "images/newsletter_covers/1/a.png",
                   "cover_image_status": "approved"}
        with patch("cqc_lem.utilities.newsletter_cover.cover_abs_path", return_value="/a.png"), \
             patch(f"{_NL}.log_info") as info:
            assert _approved_cover_path(edition) == "/a.png"
        info.assert_not_called()


class TestAutoNotifyPendingCovers:
    """Issue #1432 — the pre-slot half: tell the author while they can still act."""

    _SCHED = "cqc_lem.app.run_scheduler"

    def _run(self, editions, notified=True, auto_publish=True):
        from cqc_lem.app.run_scheduler import auto_notify_pending_covers
        with patch("cqc_lem.utilities.db.get_editions_with_pending_cover",
                   return_value=editions) as query, \
             patch("cqc_lem.utilities.db.get_newsletter_settings",
                   return_value={"auto_publish_newsletters": auto_publish}) as settings, \
             patch("cqc_lem.utilities.notifications.notify_newsletter_cover_pending",
                   return_value=notified) as notify:
            result = auto_notify_pending_covers.run()
        return result, query, notify, settings

    def test_reminds_each_edition_in_the_window(self):
        editions = [{"id": 5, "user_id": 1, "title": "A", "status": "draft",
                     "scheduled_for": "2026-08-20"},
                    {"id": 6, "user_id": 2, "title": "B", "status": "draft",
                     "scheduled_for": "2026-08-21"}]
        result, _, notify, _ = self._run(editions)
        assert notify.call_count == 2
        assert notify.call_args_list[0][0] == (1, 5, "A", "2026-08-20")
        assert "2 author" in result

    def test_window_runs_from_now_to_the_configured_lead(self):
        from cqc_lem.utilities.env_constants import NEWSLETTER_COVER_REMINDER_LEAD_HOURS
        _, query, _, _ = self._run([])
        now, until = query.call_args[0]
        # The slot has not arrived yet — an edition already due is the publish beat's problem.
        assert (until - now).total_seconds() == NEWSLETTER_COVER_REMINDER_LEAD_HOURS * 3600
        assert until.tzinfo is None  # naive UTC, like every other datetime compared to the DB

    def test_an_empty_sweep_is_the_normal_state(self):
        result, _, notify, _ = self._run([])
        notify.assert_not_called()
        assert "0 author" in result

    def test_a_held_draft_is_not_told_its_edition_publishes_on_time(self):
        """Issue #1135 — the reminder's reassurance is only true if the BODY reaches the slot."""
        editions = [{"id": 5, "user_id": 1, "title": "A", "status": "draft",
                     "scheduled_for": "2026-08-20"}]
        _, _, notify, _ = self._run(editions, auto_publish=False)
        assert notify.call_args[1]["edition_publishes"] is False

    def test_an_approved_edition_publishes_regardless_of_the_toggle(self):
        editions = [{"id": 5, "user_id": 1, "title": "A", "status": "approved",
                     "scheduled_for": "2026-08-20"}]
        _, _, notify, _ = self._run(editions, auto_publish=False)
        assert notify.call_args[1]["edition_publishes"] is True

    def test_the_settings_row_is_read_once_per_user_not_once_per_edition(self):
        editions = [{"id": 5, "user_id": 1, "title": "A", "status": "draft",
                     "scheduled_for": "2026-08-20"},
                    {"id": 6, "user_id": 1, "title": "B", "status": "draft",
                     "scheduled_for": "2026-08-21"}]
        _, _, _, settings = self._run(editions, auto_publish=False)
        settings.assert_called_once_with(1)

    def test_an_already_reminded_edition_is_not_counted(self):
        editions = [{"id": 5, "user_id": 1, "title": "A", "status": "draft",
                     "scheduled_for": "2026-08-20"}]
        result, _, notify, _ = self._run(editions, notified=False)
        notify.assert_called_once()
        assert "0 author" in result


class TestPendingCoverReminderBeat:
    def test_beat_runs_after_the_draft_top_up(self):
        # The cover is rendered asynchronously by the 10:00 top-up, so a reminder sweep that ran
        # WITH it would read every fresh draft as cover-less and say nothing (issue #1432).
        from cqc_lem.app.my_celery import app
        entry = app.conf.beat_schedule["notify-pending-newsletter-covers"]
        assert entry["task"] == "cqc_lem.app.run_scheduler.auto_notify_pending_covers"
        assert entry["schedule"].hour == {10}
        assert entry["schedule"].minute == {30}
        drafts = app.conf.beat_schedule["generate-newsletter-drafts"]
        assert drafts["schedule"].hour == {10} and drafts["schedule"].minute == {0}


class TestEditionAlreadyPublic:
    """A republished edition must not put a second copy out (edition 17, 2026-10-20)."""

    _OWN = "https://www.linkedin.com/pulse/30k-we-nearly-squandered-ai-content-christopher-queen-uztme/"
    _PAGE = ('<a href="https://www.linkedin.com/pulse/30k-we-nearly-squandered-ai-content-christopher-queen-uztme?x">'
             '<a href="https://www.linkedin.com/pulse/teardown-why-viral-ai-carousel-got-zero-leads-christopher-queen-huwmc">'
             '<a href="https://www.linkedin.com/pulse/your-ai-content-still-wrong-someone-else-ab12c">')

    def _guard(self, title, page=_PAGE, latest=_OWN, get_exc=None, status=200):
        from cqc_lem.app.engagement.newsletter import _edition_already_public
        resp = MagicMock(text=page, status_code=status)
        logged = []
        with patch(f"{_NL}.get_latest_published_newsletter_edition_url", return_value=latest), \
             patch(f"{_NL}.log_info", side_effect=lambda msg, **kw: logged.append(msg)), \
             patch("requests.get", side_effect=get_exc, return_value=resp) as get:
            return _edition_already_public(1, title), get, logged

    def test_a_live_article_with_the_same_title_is_found(self):
        url, _, logged = self._guard("The $30K We Nearly Squandered on AI Content")
        assert url == self._OWN.rstrip("/") + "/"
        assert logged[0].startswith("Newsletter republish guard matched a live article")

    def test_linkedins_dropped_words_still_match(self):
        """LinkedIn drops "This" from the slug; the title keeps it."""
        url, _, _ = self._guard("Teardown: Why This Viral AI Carousel Got Zero Leads")
        assert url and "teardown-why-viral-ai-carousel" in url

    def test_an_unpublished_title_is_not_found_and_says_so(self):
        url, _, logged = self._guard("Your AI content still lies, even with web search")
        assert url is None
        assert logged == ["Newsletter republish guard read 3 article links, no match; publishing"]

    def test_another_authors_article_never_matches(self):
        """Same first four words, different author token: not ours, so not a duplicate."""
        url, _, _ = self._guard("Your AI content still wrong")
        assert url is None

    def test_a_blocked_or_empty_page_is_unreadable_and_logged(self):
        for kwargs in ({"status": 999}, {"page": "<html>sign in</html>"},
                       {"get_exc": OSError("timeout")}):
            url, _, logged = self._guard("The $30K We Nearly Squandered on AI Content", **kwargs)
            assert url is None
            assert len(logged) == 1 and logged[0].startswith(
                "Newsletter republish guard could not read the article list")

    def test_no_published_edition_short_titles_and_foreign_hosts_skip_the_fetch(self):
        for title, latest in (("The $30K We Nearly Squandered on AI Content", None),
                              ("Short title", self._OWN),
                              ("The $30K We Nearly Squandered on AI Content", "https://evil.example/pulse/x-y-z/")):
            url, get, _ = self._guard(title, latest=latest)
            assert url is None and not get.called

    def test_auto_publish_records_a_live_edition_instead_of_publishing_again(self):
        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        edition = {"id": 17, "user_id": 1, "status": "approved", "title": "Your AI content still lies"}
        live = "https://www.linkedin.com/pulse/your-ai-content-still-lies-christopher-queen-abc1/"
        with patch(f"{_NL}.get_newsletter_edition", return_value=edition), \
             patch(f"{_NL}._edition_already_public", return_value=live), \
             patch(f"{_NL}.mark_edition_published") as mark, \
             patch(f"{_NL}.get_current_profile") as gp:
            result = auto_publish_edition.run(edition_id=17)
        mark.assert_called_once_with(17, live)
        gp.assert_not_called()                       # no browser, no second article
        assert "already published" in result

    def test_a_publish_that_cannot_be_recorded_is_never_marked_failed(self):
        """Live on LinkedIn but the write failed: an error, and never `failed` (it IS published)."""
        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        edition = {"id": 9, "user_id": 1, "status": "approved", "title": "T", "subtitle": None, "body": "B"}
        with patch(f"{_NL}.get_newsletter_edition", return_value=edition), \
             patch(f"{_NL}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_NL}._fill_and_publish_article", return_value=("https://x/pulse/t", None)), \
             patch(f"{_NL}.mark_edition_published", return_value=False), \
             patch(f"{_NL}.mark_edition_failed") as failed, \
             patch(f"{_NL}.log_error") as err, \
             patch(f"{_NL}.quit_gracefully"), \
             pytest.raises(LaneTaskFailed):
            auto_publish_edition.run(edition_id=9)
        failed.assert_not_called()
        assert err.call_args.args[0] == "Published newsletter edition 9 but could not record it"

    def test_a_publish_step_miss_never_records_the_edition(self):
        """`fill_article_editor` returns (None, article_publish) for a click that reached no article."""
        from cqc_lem.app.engagement.newsletter import auto_publish_edition
        edition = {"id": 9, "user_id": 1, "status": "approved", "title": "T", "subtitle": None, "body": "B"}
        with patch(f"{_NL}.get_newsletter_edition", return_value=edition), \
             patch(f"{_NL}.get_current_profile", return_value=(MagicMock(), MagicMock(), "e", MagicMock())), \
             patch(f"{_NL}._fill_and_publish_article", return_value=(None, "article_publish")), \
             patch(f"{_NL}.mark_edition_published") as mark, \
             patch(f"{_NL}.mark_edition_failed") as failed, \
             patch(f"{_NL}.quit_gracefully"), \
             pytest.raises(LaneTaskFailed):
            auto_publish_edition.run(edition_id=9)
        mark.assert_not_called()
        failed.assert_called_once_with(9)
