"""A group post with no readable body is a DEBUG no-op, not a warning (issue #3106)."""
from unittest.mock import MagicMock, patch

import pytest

from cqc_lem.app.engagement import feed as ra
from cqc_lem.domain.models import FeedRunContext

_FEED = "cqc_lem.app.engagement.feed"


def _ctx() -> FeedRunContext:
    return FeedRunContext(driver=MagicMock(), wait=MagicMock(), my_profile=MagicMock(),
                          user_id=1, prefs={}, profile_synthesis="synth")


@pytest.mark.parametrize("content", ["", "   ", "https://lnkd.in/abc123"])
def test_group_card_without_body_skips_quietly(content):
    with patch(f"{_FEED}.claim_post_for_comment") as claim, \
         patch(f"{_FEED}.generate_ai_response") as gen, \
         patch(f"{_FEED}.log_warning") as warn, \
         patch(f"{_FEED}.log_debug") as debug:
        ok = ra._engage_card(_ctx(), MagicMock(), "feedurn://x", content, "Jane", is_group_feed=True)
    assert ok is False
    claim.assert_not_called()
    gen.assert_not_called()
    warn.assert_not_called()
    debug.assert_called_once()


def test_home_feed_card_without_body_still_reaches_the_drafter_guard():
    with patch(f"{_FEED}.claim_post_for_comment", return_value=False) as claim:
        ok = ra._engage_card(_ctx(), MagicMock(), "feedurn://x", "", "Jane", is_group_feed=False)
    assert ok is False
    claim.assert_called_once()
