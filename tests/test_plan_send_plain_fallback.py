"""
Both plan screens resend a plan as plain text when Telegram cannot parse its markup (WP-262 F4).

/plan, /rp, /report (handlers/strategist.py) and the «Мои планы» hub (states/common/plans.py):
an entity parse error must not lose the plan; any other Telegram error is not swallowed.
"""

import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000000:AAFakeTokenForTests")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-fake-test-key")
os.environ.setdefault("DATABASE_URL", "postgresql://fake:fake@localhost:5432/fake")
os.environ.setdefault("DEVELOPER_CHAT_ID", "123456")

from aiogram.exceptions import TelegramBadRequest  # noqa: E402

import handlers.strategist as strategist  # noqa: E402
import states.common.plans as plans  # noqa: E402
from helpers.message_split import MAX_TG_LEN  # noqa: E402
from helpers.plan_view import PLAN_WEEK, PlanView  # noqa: E402

PARSE_ERROR = "Bad Request: can't parse entities: Can't find end tag corresponding to start tag b"
HTML = "<b>План</b>\nпункт &amp; ещё"
PLAIN = "План\nпункт & ещё"


def _refusal(description: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=MagicMock(), message=description)


# ---- /plan, /rp, /report


async def test_command_screen_resends_plain_text_when_markup_is_refused():
    message = SimpleNamespace(answer=AsyncMock(side_effect=[_refusal(PARSE_ERROR), None]))
    await strategist._answer_html(message, HTML, PLAN_WEEK, reply_markup="nav")
    first, second = message.answer.await_args_list
    assert first.args == (HTML,) and first.kwargs == {"parse_mode": "HTML", "reply_markup": "nav"}
    assert second.args == (PLAIN,) and second.kwargs == {"parse_mode": None, "reply_markup": "nav"}


async def test_command_screen_does_not_swallow_other_telegram_errors():
    message = SimpleNamespace(answer=AsyncMock(side_effect=_refusal("Bad Request: message is too long")))
    with pytest.raises(TelegramBadRequest):
        await strategist._answer_html(message, HTML, PLAN_WEEK)
    assert message.answer.await_count == 1


async def test_command_screen_sends_the_missing_plan_text_through_the_same_fallback(monkeypatch):
    view = PlanView(content=None, message="Плана нет &lt;b&gt;")  # plan_view escapes its messages
    monkeypatch.setattr(strategist, "plan_view", AsyncMock(return_value=view))
    message = SimpleNamespace(answer=AsyncMock(side_effect=[_refusal(PARSE_ERROR), None]))
    await strategist._answer_plan(message, 1, PLAN_WEEK, "ru")
    assert message.answer.await_args_list[1].args == ("Плана нет <b>",)


# ---- «Мои планы» hub


def _hub(send: AsyncMock) -> plans.PlansState:
    state = plans.PlansState.__new__(plans.PlansState)
    state.send = send
    return state


async def test_hub_resends_plain_text_when_markup_is_refused():
    send = AsyncMock(side_effect=[_refusal(PARSE_ERROR), None])
    await _hub(send)._send_html("user", HTML, PLAN_WEEK, reply_markup="kb")
    first, second = send.await_args_list
    assert first.args == ("user", HTML) and first.kwargs == {"parse_mode": "HTML", "reply_markup": "kb"}
    assert second.args == ("user", PLAIN) and second.kwargs == {"parse_mode": None, "reply_markup": "kb"}


async def test_hub_does_not_swallow_other_telegram_errors():
    send = AsyncMock(side_effect=_refusal("Bad Request: chat not found"))
    with pytest.raises(TelegramBadRequest):
        await _hub(send)._send_html("user", HTML, PLAN_WEEK)
    assert send.await_count == 1


async def test_hub_resends_only_the_refused_part_of_a_long_plan(monkeypatch):
    """A line longer than a Telegram message is cut mid-tag: only that part goes as plain text."""
    long_line = "x" * (MAX_TG_LEN - 5) + "<b>" + "y" * 20 + "</b>"  # the cut falls inside the bold part
    view = PlanView(content="# Plan\n\n" + long_line)
    monkeypatch.setattr(plans, "plan_view", AsyncMock(return_value=view))
    sent = []

    async def send(user, text, **kwargs):
        mode = kwargs.get("parse_mode")
        if mode == "HTML" and text.count("<b>") != text.count("</b>"):
            raise _refusal(PARSE_ERROR)
        sent.append((text, mode, kwargs.get("reply_markup")))

    state = _hub(send)
    state._get_chat_id = lambda user: 1
    state._get_lang = lambda user: "ru"
    await state._show_content("user", SimpleNamespace(), "plans_rp")

    assert [mode for _, mode, _ in sent] == ["HTML", None, None]
    assert sent[0][0] == "<b>Plan</b>"
    assert "".join(text for text, _, _ in sent[1:]) == "x" * (MAX_TG_LEN - 5) + "y" * 20
    assert [markup is not None for _, _, markup in sent] == [False, False, True]  # keyboard on the last part
