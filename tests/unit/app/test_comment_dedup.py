"""Unit tests for the persistent at-most-once feed-comment dedup guard.

Covers `comment_on_feed_inline` and the URL-based `comment_on_post` task.
"""

from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

_FEED = "cqc_lem.app.engagement.feed"
# The zero-walk grading moved to its own module (#1021) so scrapper/company_page_inviter can
# share it; the logger it calls lives there now.
_ZW = "cqc_lem.utilities.linkedin.zero_walk"


@pytest.fixture(autouse=True)
def _no_sleep():
    with patch(f"{_FEED}.time.sleep"):
        yield


def _box(text):
    b = MagicMock()
    b.text = text
    return b


def _messages(mock, needle):
    """Return log messages recorded on a patched logger call that mention `needle`.

    Matched on the bare word 'hash' rather than either message's own phrasing, so the #1064 guard
    still fires if the warning comes back worded the way it was before ('unstable content-hash key').
    """
    return [c.args[0] for c in mock.call_args_list if c.args and needle in c.args[0]]


def _card_for(box):
    """Return a card mock that remembers which post text it was resolved from.

    This lets a test answer the URN scan per post rather than once for the whole run.
    """
    card = MagicMock()
    card.box_text = box.text
    return card


_UNSET = object()


def _run_feed(boxes, *, claim_side_effect=None, has_commented=False, max_posts=10,
              author=None, is_me=False, react_returns=True, post_returns=True,
              prefs=None, matches=True, real_key=False, urn_scan=None, find_elements=None,
              urn_by_text=None, is_group_feed=False, click_first_return=_UNSET,
              post_composer_return=_UNSET, deadline_ts=None, roster_posted=None,
              comment_text="A thoughtful comment.", own_history=None, on_post=None,
              roster_key_sources=None):
    """Drive `comment_on_feed_inline` with all the SDUI/DB collaborators mocked.

    Returns a dict of the key mocks so assertions can inspect calls. `find_elements` overrides the
    driver's element lookup wholesale, so a test can answer the post-text selector and the zero-walk
    cross-check selector differently (issue #1013). `urn_by_text` maps a post's text to the URN its
    card carries, so one scan can mix cards that resolve a URN with cards that fall back to the
    content hash. `is_group_feed` exercises the group-feed composer-probe path (issue #1084).
    `click_first_return` / `post_composer_return` control the probe's two resolution steps; both
    default to a truthy mock so the probe succeeds unless the caller overrides one to None.
    `deadline_ts` and `roster_posted` reproduce the two ways the feed loop never reads the page at
    all — the run was already out of time, or the roster pass spent the whole budget (issue #1081).
    `own_history` is the user's logged comment history (an exception faults its 24 h read), and
    `on_post(card, text)` runs when a comment lands, so a test can re-render the feed with that
    comment in it (issue #2130).
    """
    from cqc_lem.app.engagement import feed as ra

    driver = MagicMock()
    if find_elements is not None:
        driver.find_elements.side_effect = find_elements
    else:
        driver.find_elements.return_value = boxes
    wait = MagicMock()
    # The ancestor/attribute URN scan runs through the driver; a non-str return means "no URN".
    driver.execute_script.return_value = urn_scan

    # A stable content->key map (simulates _feed_post_key: same content => same key).
    def _key(a, content):
        return f"feedpost://{hash(content) & 0xffff}"

    claim = MagicMock(side_effect=claim_side_effect) if claim_side_effect is not None \
        else MagicMock(return_value=True)
    def _post(d, w, card, text, **kw):
        if on_post is not None:
            on_post(card, text)
        return post_returns

    post_inline = MagicMock(side_effect=_post)
    mark = MagicMock(return_value=True)
    mark_reacted = MagicMock(return_value=True)
    release = MagicMock(return_value=True)
    react = MagicMock(return_value=react_returns)
    gen = MagicMock(return_value=comment_text)

    # Group-feed probe collaborators. Defaults are truthy so the "hit" path works unless a test
    # explicitly passes None to simulate a miss.
    if is_group_feed:
        if click_first_return is _UNSET:
            click_first_return = MagicMock()
        if post_composer_return is _UNSET:
            post_composer_return = MagicMock()
    else:
        click_first_return = None if click_first_return is _UNSET else click_first_return
        post_composer_return = None if post_composer_return is _UNSET else post_composer_return

    with ExitStack() as es:
        def p(name, **kw):
            return es.enter_context(patch(f"{_FEED}.{name}", **kw))
        # Reactions ship OFF by default while #816 is open; these tests exercise the reaction
        # path itself, so they opt in explicitly rather than depending on the shipped default.
        p("INLINE_REACTIONS_ENABLED", new=True)
        p("get_engagement_preferences", return_value=prefs or {"max_comments_per_day": 20})
        p("get_recent_engagers", return_value=set())
        def _history(uid, limit=50, hours=None):
            # An exception as `own_history` faults only the 24 h own-comment read (issue #2130).
            if isinstance(own_history, BaseException):
                if hours is not None:
                    raise own_history
                return []
            return list(own_history or [])

        p("get_recent_comment_texts", side_effect=_history)
        p("count_comments_today", return_value=0)
        p("_switch_feed_to_recent")
        p("_card_for_textbox", side_effect=lambda d, b: _card_for(b))
        # One author per distinct post by default: the per-walk author guard (issue #2130) would
        # otherwise fold every multi-post scan down to one comment.
        if author is None:
            p("_post_author_from_card",
              side_effect=lambda card: f"Author {hash(getattr(card, 'box_text', '')) & 0xffff}")
        else:
            p("_post_author_from_card", return_value=author)
        p("_post_permalink_from_card", return_value=None)
        if urn_by_text is not None:
            p("_feed_post_urn_from_card",
              side_effect=lambda card, driver=None: urn_by_text.get(getattr(card, "box_text", None)))
        if not real_key:
            p("_feed_post_key", side_effect=_key)
        p("_author_is_me", return_value=is_me)
        p("has_commented_post", return_value=has_commented)
        p("has_user_commented_on_post_url", return_value=False)
        p("_passes_hard_excludes", return_value=True)
        p("_post_age_minutes", return_value=10)
        p("_post_social_counts", return_value={"comments": 0, "reactions": 0})
        p("_literal_relevant", return_value=True)
        p("_score_feed_post", return_value=1.0)
        p("post_matches_preferences", return_value=matches)
        # Empty roster: the run degrades to the plain feed walk (issue #616 acceptance).
        p("get_engagement_targets", return_value=[])
        p("post_is_relevant", return_value=True)
        funnel_holder = {}
        p("set_feed_funnel", side_effect=lambda uid, f: funnel_holder.update(f))
        p("claim_post_for_comment", new=claim)
        p("generate_ai_response", new=gen)
        p("post_comment_inline", new=post_inline)
        p("react_to_post_inline", new=react)
        p("mark_post_commented", new=mark)
        p("mark_post_reacted", new=mark_reacted)
        p("release_post_claim", new=release)
        warn = p("log_warning")
        debug = p("log_debug")
        info = p("log_info")
        p("insert_new_log")
        p("pace_read", return_value=0.0)
        click_first_mock = MagicMock(return_value=click_first_return)
        p("click_first", new=click_first_mock)
        ppc = MagicMock(return_value=post_composer_return)
        p("_post_composer_for_card", new=ppc)
        if roster_posted is not None:
            p("comment_on_roster_posts",
              return_value={"posted": roster_posted, "targets_visited": 1, "examined": roster_posted,
                            "off_topic_skipped": 0, "key_sources": dict(roster_key_sources or {}),
                            "commented_key_sources": dict(roster_key_sources or {})})
            p("navigate_to_feed")
        posted = ra.comment_on_feed_inline(driver, wait, MagicMock(), user_id=1, max_posts=max_posts,
                                           is_group_feed=is_group_feed, deadline_ts=deadline_ts)

    return {"posted": posted, "claim": claim, "post_inline": post_inline, "react": react,
            "mark": mark, "mark_reacted": mark_reacted, "release": release, "gen": gen,
            "funnel": funnel_holder, "warn": warn, "debug": debug, "info": info,
            "click_first": click_first_mock, "_post_composer_for_card": ppc}


class TestFeedDedup:
    def test_two_distinct_posts_each_commented_once(self):
        r = _run_feed([_box("First post content that is long enough."),
                       _box("Second different post content long enough.")])
        assert r["posted"] == 2
        assert r["post_inline"].call_count == 2
        # Each distinct key claimed exactly once.
        keys = {c.args[1] for c in r["claim"].call_args_list}
        assert len(keys) == 2

    def test_duplicate_post_in_view_commented_only_once(self):
        # Same content twice => same stable key => at most one comment.
        same = "Identical post content appears twice in the feed view."
        r = _run_feed([_box(same), _box(same)])
        assert r["posted"] == 1
        assert r["post_inline"].call_count == 1

    def test_rerendered_truncation_does_not_earn_a_second_comment(self):
        # #580: the collapsed card truncates a long post, the expanded render carries the whole
        # body. Hashing everything made those two renders two keys -> two comments on one post.
        full = ("Most teams do not have a data problem, they have a definitions problem: three "
                "dashboards, three revenue numbers, and nobody willing to own the discrepancy in "
                "the weekly review where the very same question gets asked all over again.")
        truncated = full[:160].rsplit(" ", 1)[0] + "…see more"
        r = _run_feed([_box(truncated), _box(full)], real_key=True, author="Jane Author")
        assert r["posted"] == 1
        assert r["post_inline"].call_count == 1

    def test_urn_from_ancestor_scan_is_the_dedup_key(self):
        # With no permalink on the card, the ancestor data-* scan must still produce a feedurn://
        # key — the whole point of #580 (a hash key is the duplicate-prone fallback).
        r = _run_feed([_box("A feed post whose activity urn lives on an ancestor node.")],
                      real_key=True, urn_scan="urn:li:activity:7486221543367397377")
        assert r["posted"] == 1
        assert r["claim"].call_args[0][1] == "feedurn://urn:li:activity:7486221543367397377"
        assert r["funnel"]["commented_key_sources"] == {"card": 1}

    def test_funnel_records_hash_key_source_when_no_urn(self):
        r = _run_feed([_box("A feed post with no activity urn anywhere on the card.")],
                      real_key=True)
        assert r["posted"] == 1
        assert r["funnel"]["commented_key_sources"] == {"hash": 1}
        assert r["funnel"]["key_sources"] == {"hash": 1}

    def test_one_urnless_card_among_readable_ones_is_debug_not_a_warning(self):
        # #1064: a single URN-less card is designed degradation — the content fingerprints hold it
        # inside the scan and reconcile_recent_comment_urns upgrades the row later. Warning on it
        # escalated working behaviour into a filed PostHog issue.
        r = _run_feed([_box("A feed post whose card carries its activity urn."),
                       _box("A feed post with no activity urn anywhere on it.")],
                      real_key=True,
                      urn_by_text={"A feed post whose card carries its activity urn.":
                                   "urn:li:activity:7486221543367397377"})
        assert r["posted"] == 2
        assert r["funnel"]["commented_key_sources"] == {"card": 1, "hash": 1}
        assert not _messages(r["warn"], "hash")
        assert _messages(r["debug"], "content-hash")

    def test_no_urn_anywhere_in_the_scan_still_warns(self):
        # The #580 signature: the resolver read nothing on any post examined, so every comment
        # keyed on the volatile hash. That is drift, and it must keep escalating.
        r = _run_feed([_box("A feed post with no activity urn anywhere on the card.")],
                      real_key=True, urn_by_text={})
        assert r["posted"] == 1
        assert r["funnel"]["key_sources"] == {"hash": 1}
        assert _messages(r["warn"], "URN resolver drift")
        assert not _messages(r["debug"], "content-hash")   # the two branches are exclusive
        assert not _messages(r["info"], "#2422")

    def test_roster_only_hash_scan_is_info_not_a_warning(self):
        # #2422: the rebuilt roster activity page carries no post URN (live probe 2026-11-11), so
        # a scan that only examined roster posts keys on the hash by design. Blaming the resolver
        # for that re-filed an issue every run; it is recorded at INFO instead.
        r = _run_feed([], max_posts=1, roster_posted=1, roster_key_sources={"hash": 1})
        assert r["posted"] == 1
        assert r["funnel"]["key_sources"] == {"hash": 1}
        assert not _messages(r["warn"], "URN resolver drift")
        assert _messages(r["info"], "#2422")

    def test_all_urn_keyed_scan_says_nothing_about_hashes(self):
        r = _run_feed([_box("A feed post whose card carries its activity urn.")], real_key=True,
                      urn_by_text={"A feed post whose card carries its activity urn.":
                                   "urn:li:activity:7486221543367397377"})
        assert r["funnel"]["commented_key_sources"] == {"card": 1}
        assert not _messages(r["warn"], "hash")
        assert not _messages(r["debug"], "content-hash")

    def test_lost_claim_race_is_noop(self):
        # claim returns False (another run/worker already holds it) => no LLM, no comment.
        r = _run_feed([_box("A post that another worker already claimed here.")],
                      claim_side_effect=[False])
        assert r["posted"] == 0
        r["gen"].assert_not_called()
        r["post_inline"].assert_not_called()

    def test_already_commented_post_skipped_before_claim(self):
        r = _run_feed([_box("A post already recorded in the ledger from before.")],
                      has_commented=True)
        assert r["posted"] == 0
        r["claim"].assert_not_called()
        r["post_inline"].assert_not_called()

    def test_failed_post_releases_claim(self):
        from cqc_lem.app.engagement import feed as ra
        driver = MagicMock()
        driver.find_elements.return_value = [_box("A post whose comment submit will fail here.")]
        with ExitStack() as es:
            def p(name, **kw):
                return es.enter_context(patch(f"{_FEED}.{name}", **kw))
            p("get_engagement_preferences", return_value={"max_comments_per_day": 20})
            p("get_recent_engagers", return_value=set())
            p("get_recent_comment_texts", return_value=[])
            p("count_comments_today", return_value=0)
            p("_switch_feed_to_recent")
            p("_card_for_textbox", side_effect=lambda d, b: MagicMock())
            p("_post_author_from_card", return_value="Jane")
            p("_post_permalink_from_card", return_value=None)
            p("_feed_post_key", return_value="feedpost://fail")
            p("has_commented_post", return_value=False)
            p("has_user_commented_on_post_url", return_value=False)
            p("_passes_hard_excludes", return_value=True)
            p("_post_age_minutes", return_value=10)
            p("_post_social_counts", return_value={"comments": 0, "reactions": 0})
            p("_literal_relevant", return_value=True)
            p("_score_feed_post", return_value=1.0)
            p("post_matches_preferences", return_value=True)
            p("get_engagement_targets", return_value=[])
            p("post_is_relevant", return_value=True)
            p("_author_is_me", return_value=False)
            p("claim_post_for_comment", return_value=True)
            p("generate_ai_response", return_value="A comment.")
            p("post_comment_inline", return_value=False)  # submit fails
            p("mark_post_commented")
            p("mark_post_reacted")
            p("react_to_post_inline", return_value=True)
            p("log_warning")
            release = es.enter_context(patch(f"{_FEED}.release_post_claim"))
            p("insert_new_log")
            p("pace_read", return_value=0.0)
            posted = ra.comment_on_feed_inline(driver, MagicMock(), MagicMock(), user_id=1, max_posts=1)
        assert posted == 0
        release.assert_called_with(1, "feedpost://fail")


class TestFeedReactions:
    def test_reaction_left_on_non_own_post(self):
        r = _run_feed([_box("A non-authored post we will comment on and react to.")],
                      is_me=False)
        assert r["posted"] == 1
        r["react"].assert_called_once()
        r["mark_reacted"].assert_called_once()

    def test_no_reaction_on_own_post(self):
        r = _run_feed([_box("Our OWN post appearing in the feed — no self reaction here.")],
                      is_me=True)
        # We still comment, but never react on our own post.
        assert r["posted"] == 1
        r["react"].assert_not_called()
        r["mark_reacted"].assert_not_called()

    def test_reaction_failure_does_not_block_comment(self):
        r = _run_feed([_box("A post whose reaction fails but the comment must still post.")],
                      react_returns=False)
        assert r["posted"] == 1            # comment still posted
        r["post_inline"].assert_called_once()
        r["mark_reacted"].assert_not_called()  # reaction failed -> not marked


class TestAuthorIsMe:
    def test_matches_own_name_case_insensitively(self):
        from cqc_lem.app.engagement.feed import _author_is_me
        prof = MagicMock()
        prof.full_name = "Chris Queen"
        assert _author_is_me("chris queen", prof) is True
        assert _author_is_me("Someone Else", prof) is False

    def test_blank_profile_name_is_not_me(self):
        from cqc_lem.app.engagement.feed import _author_is_me
        prof = MagicMock()
        prof.full_name = ""
        assert _author_is_me("Anybody", prof) is False


class TestCommentOnPostTaskIdempotency:
    def test_skips_when_already_claimed(self):
        from cqc_lem.app.engagement import feed as ra
        with patch(f"{_FEED}.has_user_commented_on_post_url", return_value=False), \
             patch(f"{_FEED}.has_commented_post", return_value=False), \
             patch(f"{_FEED}.claim_post_for_comment", return_value=False) as claim, \
             patch(f"{_FEED}.get_driver_wait_pair") as gdw:
            result = ra.comment_on_post.run(user_id=1, post_link="https://x/feed/update/1/",
                                            comment_text="hi")
        assert "already claimed" in result
        claim.assert_called_once()
        gdw.assert_not_called()  # never opens a browser when it loses the claim

    def test_skips_when_already_commented(self):
        from cqc_lem.app.engagement import feed as ra
        with patch(f"{_FEED}.has_user_commented_on_post_url", return_value=False), \
             patch(f"{_FEED}.has_commented_post", return_value=True), \
             patch(f"{_FEED}.claim_post_for_comment") as claim, \
             patch(f"{_FEED}.get_driver_wait_pair") as gdw:
            result = ra.comment_on_post.run(user_id=1, post_link="https://x/feed/update/1/",
                                            comment_text="hi")
        assert "already commented" in result
        claim.assert_not_called()
        gdw.assert_not_called()

    @pytest.mark.parametrize("where", ["get_driver_wait_pair", "login_to_linkedin"])
    def test_deferred_session_releases_the_claim(self, where):
        # #3007: the account is busy, the task re-runs later; a kept claim would make that re-run skip.
        from datetime import datetime, timezone

        from cqc_lem.app.engagement import feed as ra
        from cqc_lem.utilities.engagement_window import SessionDeferred
        deferred = SessionDeferred(1, "Post Comment", "account_session_busy", datetime.now(timezone.utc))
        with patch(f"{_FEED}.skip_browser_lane", return_value=None), \
             patch(f"{_FEED}.has_user_commented_on_post_url", return_value=False), \
             patch(f"{_FEED}.has_commented_post", return_value=False), \
             patch(f"{_FEED}.claim_post_for_comment", return_value=True), \
             patch(f"{_FEED}.release_post_claim") as release, \
             patch(f"{_FEED}.get_user_password_pair_by_id", return_value=("e@x", "pw")), \
             patch(f"{_FEED}.quit_gracefully"), \
             patch(f"{_FEED}.get_driver_wait_pair", return_value=(MagicMock(), MagicMock())), \
             patch(f"{_FEED}.{where}", side_effect=deferred):
            with pytest.raises(SessionDeferred):
                ra.comment_on_post.run(user_id=1, post_link="https://x/feed/update/1/",
                                       comment_text="hi")
        release.assert_called_once_with(1, "https://x/feed/update/1/")

    def test_missing_session_cookie_defers_without_an_error(self):
        # #3121: a rejected li_at raises LinkedInSessionMissing out of login; that is a self-clearing
        # back-off, so it must release the claim and log DEBUG, never log_error.
        from cqc_lem.app.engagement import feed as ra
        from cqc_lem.utilities.linkedin.rate_limit import LinkedInSessionMissing
        missing = LinkedInSessionMissing("Not signed in: stored LinkedIn session cookie was rejected.")
        with patch(f"{_FEED}.skip_browser_lane", return_value=None), \
             patch(f"{_FEED}.has_user_commented_on_post_url", return_value=False), \
             patch(f"{_FEED}.has_commented_post", return_value=False), \
             patch(f"{_FEED}.claim_post_for_comment", return_value=True), \
             patch(f"{_FEED}.release_post_claim") as release, \
             patch(f"{_FEED}.get_user_password_pair_by_id", return_value=("e@x", "pw")), \
             patch(f"{_FEED}.quit_gracefully") as quit_, \
             patch(f"{_FEED}.get_driver_wait_pair", return_value=(MagicMock(), MagicMock())), \
             patch(f"{_FEED}.login_to_linkedin", side_effect=missing), \
             patch(f"{_FEED}.log_error") as err:
            result = ra.comment_on_post.run(user_id=1, post_link="https://x/feed/update/1/",
                                            comment_text="hi")
        err.assert_not_called()
        release.assert_called_once_with(1, "https://x/feed/update/1/")
        quit_.assert_called_once()
        assert result.startswith("Skipped")


class TestFeedFunnelAndFallback:
    def test_funnel_recorded(self):
        r = _run_feed([_box("First post content that is long enough."),
                       _box("Second different post content long enough.")])
        f = r["funnel"]
        assert f["examined"] == 2 and f["passed_filters"] == 2
        assert f["matched_topics"] == 2 and f["commented"] == 2
        assert f["fallback_used"] is False

    def test_strict_filters_zero_matches_no_fallback_when_disabled(self):
        # Include filters set, nothing matches, fallback OFF -> comment on nothing.
        boxes = [_box(f"Post number {i} with enough text to qualify here.") for i in range(9)]
        r = _run_feed(boxes, matches=False,
                      prefs={"max_comments_per_day": 20, "include_topics": ["AI"],
                             "feed_fallback_when_empty": False})
        assert r["posted"] == 0
        assert r["funnel"]["matched_topics"] == 0
        assert r["funnel"]["fallback_used"] is False

    def test_fallback_comments_when_filters_match_nothing(self):
        # Include filters set, nothing matches, fallback ON -> after enough misses it relaxes and
        # comments on the best feed posts anyway.
        boxes = [_box(f"Post number {i} with enough text to qualify here.") for i in range(9)]
        r = _run_feed(boxes, matches=False,
                      prefs={"max_comments_per_day": 20, "include_topics": ["AI"],
                             "feed_fallback_when_empty": True})
        assert r["posted"] >= 1               # fallback engaged
        assert r["funnel"]["fallback_used"] is True
        assert r["funnel"]["matched_topics"] == 0

    def test_no_include_filters_means_no_fallback_flag(self):
        # With no include filters, everything matches; fallback is irrelevant and stays False.
        r = _run_feed([_box("Just a normal post with sufficient length to pass.")],
                      prefs={"max_comments_per_day": 20})
        assert r["posted"] == 1
        assert r["funnel"]["fallback_used"] is False

    def test_empty_hard_filters_relaxes_when_enabled(self):
        # Every post fails the min-reactions gate (0 < 5), so NOTHING clears the hard filters —
        # the include-miss fallback can't help (it only triggers on posts that first passed the
        # hard gates). With fallback ON, the empty-feed path must relax recency/min-reactions and
        # comment anyway (this is the case feed_fallback_when_empty is named for).
        boxes = [_box("Sparse feed post with enough text to qualify for scanning.")]
        r = _run_feed(boxes, matches=False,
                      prefs={"max_comments_per_day": 20, "include_topics": ["AI"],
                             "feed_fallback_when_empty": True, "min_reactions": 5})
        assert r["posted"] >= 1
        assert r["funnel"]["fallback_used"] is True

    def test_empty_hard_filters_no_relax_when_disabled(self):
        # Same sparse/low-reaction feed but fallback OFF -> stays at zero comments.
        boxes = [_box("Sparse feed post with enough text to qualify for scanning.")]
        r = _run_feed(boxes, matches=False,
                      prefs={"max_comments_per_day": 20, "include_topics": ["AI"],
                             "feed_fallback_when_empty": False, "min_reactions": 5})
        assert r["posted"] == 0
        assert r["funnel"]["fallback_used"] is False


class TestGroupFeedComposerProbe:
    """Group-feed composer probe (issue #1084).

    On group feeds, the composer is resolved BEFORE the lem-medium generation is spent. A miss must
    cost zero LLM calls and be countable on the feed_scan funnel.
    """

    def test_group_feed_composer_miss_skips_without_generation(self):
        r = _run_feed([_box("A group post whose composer never opens.")], is_group_feed=True,
                      post_composer_return=None)
        # The probe fails before generation, so generate_ai_response is never called.
        r["gen"].assert_not_called()
        r["post_inline"].assert_not_called()
        # The claim must be released so a later run can retry.
        r["release"].assert_called_once()
        # The funnel carries the skip count.
        assert r["funnel"]["skipped_no_composer"] == 1
        assert r["funnel"]["commented"] == 0

    def test_group_feed_comment_action_missing_skips_without_generation(self):
        r = _run_feed([_box("A group post with no comment action at all.")], is_group_feed=True,
                      click_first_return=None)
        r["gen"].assert_not_called()
        r["post_inline"].assert_not_called()
        r["release"].assert_called_once()
        assert r["funnel"]["skipped_no_composer"] == 1

    def test_group_feed_composer_hits_calls_generator_and_posts(self):
        r = _run_feed([_box("A group post with a reachable composer.")], is_group_feed=True)
        r["gen"].assert_called_once()
        r["post_inline"].assert_called_once()
        # The pre-resolved composer is passed through so post_comment_inline does not re-open it.
        passed_composer = r["post_inline"].call_args.kwargs.get("composer")
        assert passed_composer is r["_post_composer_for_card"].return_value
        assert r["funnel"]["skipped_no_composer"] == 0
        assert r["funnel"]["commented"] == 1

    def test_home_feed_unchanged_no_probe(self):
        """The home-feed lane keeps generate-before-post ordering and never runs the group probe."""
        r = _run_feed([_box("A normal home-feed post.")], is_group_feed=False)
        r["gen"].assert_called_once()
        r["post_inline"].assert_called_once()
        # No composer probe was performed on the home feed.
        r["click_first"].assert_not_called()
        r["_post_composer_for_card"].assert_not_called()
        assert r["funnel"]["skipped_no_composer"] == 0


class TestFeedZeroWalkTripwire:
    """Zero-walk tripwire (issues #1013 / #1081).

    Zero post MARKERS across a whole scan is indistinguishable from an empty feed in every funnel
    number — which is how #964 and #1009 stayed invisible for weeks. The scan asks the page through
    a per-post control the card-marker chain does not use, and only the answer that means "the page
    has cards this walk cannot see" warns: `no_text` (image/video cards) and `not_walked` (the loop
    never read the feed) are ordinary days and stay DEBUG (#1081).
    """

    def test_a_walk_that_saw_cards_is_ok(self):
        r = _run_feed([_box("A feed post with plenty of content to comment on.")])
        assert r["funnel"]["feed_walk"] == "ok"
        assert r["funnel"]["textboxes_seen"] == 1
        assert r["funnel"]["cards_seen"] == 1

    def test_zero_textboxes_on_an_empty_feed_is_empty_not_drift(self):
        r = _run_feed([])
        assert r["funnel"]["textboxes_seen"] == 0
        assert r["funnel"]["cards_seen"] == 0
        assert r["funnel"]["feed_walk"] == "empty"

    def test_the_walks_crosscheck_anchor_is_not_one_it_counts(self):
        """The cross-check must be INDEPENDENT of every marker the walk counts (#1013/#1081).

        `_FEED_CARD_MARKER_SEL` includes the "Hide post by" control, so grading the walk against
        that same control asks one selector both questions — it could only ever answer 'empty', and
        `drift` would be unreachable in a real browser.
        """
        from cqc_lem.app.engagement.feed import _FEED_WALK_CROSSCHECK_SEL, _POST_MARKER_SELECTORS

        for marker in _POST_MARKER_SELECTORS:
            for anchor in marker.split(","):
                assert anchor.strip() not in _FEED_WALK_CROSSCHECK_SEL
        for anchor in _FEED_WALK_CROSSCHECK_SEL.split(","):
            assert anchor.strip() not in ", ".join(_POST_MARKER_SELECTORS)

    def test_zero_markers_while_the_page_renders_posts_is_drift(self):
        from cqc_lem.app.engagement.feed import _FEED_WALK_CROSSCHECK_SEL

        def _find(by, selector):
            if selector == _FEED_WALK_CROSSCHECK_SEL:
                return [MagicMock()] * 8        # the page rendered eight posts
            return []                           # ...and the walk matched no marker at all

        r = _run_feed([], find_elements=_find)
        assert r["funnel"]["cards_seen"] == 0
        assert r["funnel"]["feed_walk"] == "drift"

    def test_image_only_posts_read_as_no_text_not_drift(self):
        """Image/video-only cards must not read as drift (issue #1081).

        A card with a "Hide post by" control but no text node is still a card — and carries nothing
        to comment on. That is `no_text` at DEBUG, never a selector-drift warning.
        """
        from cqc_lem.app.engagement.feed import _FEED_CARD_MARKER_SEL, _FEED_POST_TEXT_SEL

        def _find(by, selector):
            if selector == _FEED_POST_TEXT_SEL:
                return []                       # no text nodes on these posts
            if selector == _FEED_CARD_MARKER_SEL:
                return [MagicMock()] * 4        # markers include the "Hide post by" controls
            return []

        with patch(f"{_ZW}.log_warning") as warn:
            r = _run_feed([], find_elements=_find)
        assert r["funnel"]["textboxes_seen"] == 0
        assert r["funnel"]["cards_seen"] == 4
        assert r["funnel"]["feed_walk"] == "no_text"
        warn.assert_not_called()

    def test_a_walk_that_never_ran_is_not_walked(self):
        """A loop that never read the feed claims nothing about the page (issue #1081).

        The run is already past its deadline, so the walk breaks before its first read. Both
        counters stay at zero while the page still renders cards — grading that as drift is a
        selector-drift warning for a run that never looked.
        """
        def _find(by, selector):
            return [MagicMock()] * 8            # the page has cards the walk never asked about

        with patch(f"{_ZW}.log_warning") as warn:
            r = _run_feed([], find_elements=_find, deadline_ts=1.0)
        assert r["funnel"]["cards_seen"] == 0
        assert r["funnel"]["feed_walk"] == "not_walked"
        warn.assert_not_called()

    def test_a_roster_pass_that_spent_the_budget_is_not_walked(self):
        """Same branch, the likelier live cause: the roster pass used the whole run's budget."""
        def _find(by, selector):
            return [MagicMock()] * 8

        with patch(f"{_ZW}.log_warning") as warn:
            r = _run_feed([], find_elements=_find, max_posts=2, roster_posted=2)
        assert r["funnel"]["feed_walk"] == "not_walked"
        assert r["funnel"]["roster_commented"] == 2
        warn.assert_not_called()

    def test_only_drift_warns(self):
        """Only drift warns at WARNING level.

        The log LEVEL is the contract: a warning that repeats re-emits at ERROR and files a grouped
        $exception, so an empty feed or an unreadable cross-check must stay DEBUG.
        """
        from cqc_lem.app.engagement.feed import _report_zero_walk
        driver = MagicMock()

        driver.find_elements.return_value = [MagicMock()] * 3
        with patch(f"{_ZW}.log_warning") as warn, patch(f"{_ZW}.log_debug") as debug:
            assert _report_zero_walk(driver, "sel", "Feed card walk") == "drift"
        warn.assert_called_once()
        debug.assert_not_called()

        driver.find_elements.return_value = []
        with patch(f"{_ZW}.log_warning") as warn, patch(f"{_ZW}.log_debug") as debug:
            assert _report_zero_walk(driver, "sel", "Feed card walk") == "empty"
        warn.assert_not_called()
        debug.assert_called_once()

        # "We could not ask the page" is not "the page said zero", and is never a defect.
        from selenium.common.exceptions import WebDriverException
        driver.find_elements.side_effect = WebDriverException("session gone")
        with patch(f"{_ZW}.log_warning") as warn, patch(f"{_ZW}.log_debug") as debug:
            assert _report_zero_walk(driver, "sel", "Feed card walk") == "unknown"
        warn.assert_not_called()
        debug.assert_called_once()
