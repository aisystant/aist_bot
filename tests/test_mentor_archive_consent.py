"""Consent to keep participants' texts is on by default; a refusal is always recorded (WP-578 F33)."""

from unittest.mock import AsyncMock

import pytest

from db.queries import consent as consent_queries
from tests.test_consent_mentor_view import fake_learning  # noqa: F401 - shared fixture

ACCOUNT = "11111111-1111-1111-1111-111111111111"


@pytest.mark.asyncio
async def test_refusal_leaves_a_row_for_both_scopes(fake_learning):  # noqa: F811
    conn, _ = fake_learning()

    await consent_queries.set_mentor_archive_consent(ACCOUNT, granted=False)

    refusals = [args for sql, args in conn.executed if sql.startswith("INSERT") and "false" in sql]
    assert [args[1] for args in refusals] == ["mentor_archive_dm", "mentor_archive_group"]
    closed = [args for sql, args in conn.executed if sql.startswith("UPDATE")]
    assert [args[1] for args in closed] == ["mentor_archive_dm", "mentor_archive_group"]


@pytest.mark.asyncio
async def test_accept_does_not_add_a_second_active_grant(fake_learning):  # noqa: F811
    """A bulk grant has its own version; the table allows one active row per scope."""
    conn, _ = fake_learning()

    await consent_queries.set_mentor_archive_consent(ACCOUNT, granted=True)

    assert len(conn.executed) == 2
    assert all("WHERE NOT EXISTS" in sql for sql, _ in conn.executed)


def test_notice_asks_nothing_and_offers_the_refusal():
    from handlers.mentorship import CONSENT_PROMPT_TEXT, consent_keyboard

    assert "?" not in CONSENT_PROMPT_TEXT
    assert "наставнику не показываются" in CONSENT_PROMPT_TEXT
    buttons = {b.callback_data: b.text for row in consent_keyboard().inline_keyboard for b in row}
    assert buttons["mentor_consent:revoke"] in CONSENT_PROMPT_TEXT
    assert "mentor_consent:accept" in buttons


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "own_rows_active, base_active, tracking, refused",
    [
        (None, None, None, False),
        (None, False, {"opt_in": False, "scope": []}, True),
        (None, False, None, True),
        (None, True, None, False),
        (None, False, {"opt_in": False, "scope": ["stage_evaluation"]}, False),
        (None, False, {"opt_in": True, "scope": []}, False),
        (True, False, {"opt_in": False, "scope": []}, False),
        (False, True, None, True),
    ],
    ids=[
        "nothing-recorded",
        "full-revoke",
        "full-revoke-before-11-11",
        "base-grant-active",
        "tracking-opt-out",
        "tracking-on",
        "explicit-yes-wins",
        "own-refusal",
    ],
)
async def test_who_counts_as_refused(fake_learning, monkeypatch, own_rows_active, base_active, tracking, refused):  # noqa: F811
    conn, _ = fake_learning()
    monkeypatch.setattr(conn, "fetchval", AsyncMock(side_effect=[own_rows_active, base_active]))
    monkeypatch.setattr(consent_queries, "_get_tracking_consent", AsyncMock(return_value=tracking))

    assert await consent_queries.is_mentor_archive_refused(ACCOUNT, "mentor_archive_group") is refused
