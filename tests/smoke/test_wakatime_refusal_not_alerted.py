"""A person's refused WakaTime key is their own matter, not an alert for the operator (WP-625)."""

import pytest

from core.error_classifier import is_suppressed


@pytest.mark.parametrize(
    "message, suppressed",
    [
        ("WakaTime API error: 403", True),
        ("WakaTime API error: 401", True),
        ("WakaTime API error: 500", False),
        ("WakaTime API error: 429", False),
        ("GitHub API error: 403", False),
    ],
)
def test_only_refused_keys_are_suppressed(message, suppressed):
    assert is_suppressed("clients.wakatime", message) is suppressed
