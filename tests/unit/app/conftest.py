"""Shared fixtures for the Celery-task unit tests."""

from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _posts_are_not_agent_created():
    """`_may_auto_approve` reads `posts.created_via` (issue #2927); the default post is a person's.

    Tests of the agent-created exclusion patch `get_post_created_via` themselves.
    """
    with patch("cqc_lem.utilities.db.get_post_created_via", return_value=None):
        yield
