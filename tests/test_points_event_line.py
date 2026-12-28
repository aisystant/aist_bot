"""/points shows what was credited, not what would have been credited (WP-5 F80)."""
from decimal import Decimal

import pytest

from handlers.points import _format_event_compact


def _event(effective, qual_mult="1.00"):
    return {
        "event_type": "club_like_received",
        "base_amount": Decimal("8.00"),
        "dom_mult": Decimal("1.00"),
        "qual_mult": Decimal(qual_mult),
        "streak_mult": Decimal("1.00"),
        "effective": None if effective is None else Decimal(effective),
        "applied_at": None,
    }


@pytest.mark.parametrize(
    ("event", "amount"),
    [
        (_event("0.00", qual_mult="0.00"), "0"),  # zero multiplier used to be shown as +8
        (_event("0.00"), "0"),  # daily cap already used up
        (_event("3.50"), "+3.5"),  # partly cut by the cap
        (_event("0.25"), "+0.3"),  # decimal half-up, not binary rounding
        (_event(None), "0"),  # nothing credited
        (_event("8.00"), "+8"),
        (_event("100.00"), "+100"),
    ],
)
def test_line_shows_credited_amount(event, amount):
    assert _format_event_compact(event) == f"• Лайк получен в клубе: <b>{amount}</b>"
