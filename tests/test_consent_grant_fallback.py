"""Consent read and opt-out cover learning.consent_grant (WP-578 F29).

From WP-457 F10 accepting consent wrote only consent_grant; the bot read only
tracking_consent and treated those accounts as not consenting, and an opt-out
left the data_analysis grant active, so the nightly stage recount kept counting.
"""
from datetime import datetime, timezone

import pytest

from db.queries import consent as q

ACCOUNT = "25d91dbb-0000-4000-8000-0000000000aa"
GRANTED_AT = datetime(2026, 11, 30, 8, 36, tzinfo=timezone.utc)


@pytest.fixture
def tables(monkeypatch):
    """In-memory stand-ins for the two tables behind the consent queries."""
    state = {"legacy": None, "grants": {}, "calls": []}

    async def get_tracking(account_id):
        state["calls"].append(("legacy", account_id))
        return state["legacy"]

    async def from_grant(account_id):
        state["calls"].append(("grant", account_id))
        if state["grants"].get("data_analysis"):
            return q.ConsentRow(account_id=account_id, opt_in=True,
                                scope=list(q.DEFAULT_SCOPE), opted_at=GRANTED_AT)
        return None

    async def set_consent(account_id, opt_in=True, scope=None):
        state["legacy"] = q.ConsentRow(account_id=account_id, opt_in=opt_in,
                                       scope=list(scope or []), opted_at=GRANTED_AT)
        return state["legacy"]

    async def set_grant(account_id, scope, granted, **kwargs):
        state["grants"][scope] = granted

    monkeypatch.setattr(q, "_get_tracking_consent", get_tracking)
    monkeypatch.setattr(q, "_consent_from_data_analysis_grant", from_grant)
    monkeypatch.setattr(q, "set_consent", set_consent)
    monkeypatch.setattr(q, "set_consent_grant", set_grant)
    return state


async def test_grant_only_account_reads_as_consenting(tables):
    tables["grants"]["data_analysis"] = True

    row = await q.get_consent(ACCOUNT)

    assert row["opt_in"] is True
    assert row["opted_at"] == GRANTED_AT


async def test_no_consent_anywhere_reads_as_none(tables):
    assert await q.get_consent(ACCOUNT) is None


async def test_legacy_refusal_wins_over_active_grant(tables):
    tables["legacy"] = q.ConsentRow(account_id=ACCOUNT, opt_in=False, scope=[], opted_at=GRANTED_AT)
    tables["grants"]["data_analysis"] = True

    row = await q.get_consent(ACCOUNT)

    assert row["opt_in"] is False
    assert ("grant", ACCOUNT) not in tables["calls"]


async def test_opt_out_revokes_the_data_analysis_grant(tables):
    tables["grants"]["data_analysis"] = True

    await q.opt_out_consent(ACCOUNT, ["stage_evaluation"])

    assert tables["grants"]["data_analysis"] is False
    assert tables["legacy"]["opt_in"] is False
    assert (await q.get_consent(ACCOUNT))["opt_in"] is False


async def test_event_filter_sees_only_an_explicit_refusal(tables):
    tables["grants"]["data_analysis"] = True
    assert await q.has_tracking_opt_out(ACCOUNT) is False

    tables["legacy"] = q.ConsentRow(account_id=ACCOUNT, opt_in=False, scope=[], opted_at=GRANTED_AT)
    assert await q.has_tracking_opt_out(ACCOUNT) is True
    assert all(kind == "legacy" for kind, _ in tables["calls"])
