"""A subscriber can refuse tracking before any consent row exists (WP-602 F16.4.5).

The nightly job writes the subscription consent after the first night, so on
the day the terms change a subscriber has no tracking_consent row. The refusal
must still be recorded: it is what the job and the collector read.
"""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from db.queries.consent import DEFAULT_SCOPE
from handlers import consent as consent_handlers

ACCOUNT = "11111111-1111-1111-1111-111111111111"


def _consent(opt_in: bool):
    return {"account_id": ACCOUNT, "opt_in": opt_in, "scope": ["stage_evaluation"], "opted_at": datetime(2026, 12, 1)}


def _message(args: str):
    return SimpleNamespace(
        chat=SimpleNamespace(id=42),
        from_user=SimpleNamespace(id=42),
        answer=AsyncMock(),
    )


@pytest.fixture
def wired(monkeypatch):
    """Handler dependencies replaced; `state` is what get_consent returns next."""
    state = {"consent": None, "subscription": False}
    opt_out = AsyncMock()

    async def fake_get_consent(_account):
        return state["consent"]

    monkeypatch.setattr(consent_handlers, "get_consent", fake_get_consent)
    monkeypatch.setattr(consent_handlers, "opt_out_consent", opt_out)
    monkeypatch.setattr(consent_handlers, "_resolve_account", AsyncMock(return_value=({"language": "ru"}, ACCOUNT)))
    monkeypatch.setattr(consent_handlers, "has_subscription_consent", AsyncMock(side_effect=lambda _a: state["subscription"]))
    monkeypatch.setattr(consent_handlers, "get_consent_grant", AsyncMock(return_value=False))
    return state, opt_out


def test_missing_row_is_not_a_refusal():
    assert consent_handlers._already_refused(None) is False
    assert consent_handlers._already_refused(_consent(True)) is False
    assert consent_handlers._already_refused(_consent(False)) is True


def test_refusal_scope_falls_back_to_default_when_no_row():
    assert consent_handlers._refusal_scope(None) == list(DEFAULT_SCOPE)
    assert consent_handlers._refusal_scope(_consent(True)) == ["stage_evaluation"]


@pytest.mark.asyncio
async def test_opt_out_command_records_refusal_when_no_row(wired):
    state, opt_out = wired
    message = _message("opt-out")

    await consent_handlers.cmd_consent(message, SimpleNamespace(args="opt-out"))

    opt_out.assert_awaited_once_with(ACCOUNT, list(DEFAULT_SCOPE))
    assert "Согласие отозвано" in message.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_opt_out_command_does_not_write_twice(wired):
    state, opt_out = wired
    state["consent"] = _consent(False)
    message = _message("opt-out")

    await consent_handlers.cmd_consent(message, SimpleNamespace(args="opt-out"))

    opt_out.assert_not_awaited()
    assert "уже отозвано" in message.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_deep_link_opt_out_records_refusal_when_no_row(wired):
    state, opt_out = wired
    message = _message("")

    await consent_handlers.show_consent_optout(message)

    opt_out.assert_awaited_once_with(ACCOUNT, list(DEFAULT_SCOPE))


@pytest.mark.asyncio
async def test_status_shows_subscription_line_and_refusal_button(wired):
    state, _ = wired
    state["subscription"] = True
    # get_consent turns the active subscription grant into an opt-in row: the real shape.
    state["consent"] = _consent(True)
    message = _message("status")

    await consent_handlers.cmd_consent(message, SimpleNamespace(args="status"))

    text = message.answer.await_args.args[0]
    markup = message.answer.await_args.kwargs["reply_markup"]
    assert "по условиям подписки" in text
    assert [b.callback_data for row in markup.inline_keyboard for b in row] == ["consent_goto_optout"]


@pytest.mark.asyncio
async def test_status_without_subscription_row_keeps_old_screen(wired):
    state, _ = wired
    message = _message("status")

    await consent_handlers.cmd_consent(message, SimpleNamespace(args="status"))

    assert "по условиям подписки" not in message.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_one_user_twin_sync_skips_a_refuser(monkeypatch):
    from db.queries import consent as consent_queries
    from db.queries import dt_sync

    monkeypatch.setattr(consent_queries, "has_tracking_opt_out", AsyncMock(return_value=True))
    get_pool = AsyncMock(side_effect=AssertionError("must not touch the database"))
    monkeypatch.setattr(dt_sync, "get_pool", get_pool)

    assert await dt_sync.sync_one_user_to_dt(ACCOUNT) is False
    get_pool.assert_not_awaited()
