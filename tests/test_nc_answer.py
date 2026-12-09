"""Answer buttons for Notification Center releases (WP-568 F27)."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core import nc_answer, nc_delivery
from tests.test_nc_delivery import ATTEMPT, Pool, consumed, env, request, telegram_message  # noqa: F401

TOKEN = "A" * 21 + "b"


def actions(state="open", answered=None, options=None):
    return {
        "answer_token": TOKEN,
        "options": options or [{"id": "yes", "label": "Вливать"}, {"id": "not_now", "label": "Не сейчас"}],
        "expires_at": "2026-12-13T20:59:59Z",
        "state": state,
        "answered_option": answered,
    }


def test_open_actions_draw_one_button_per_option_with_short_callback_data():
    markup = nc_answer.answer_keyboard(nc_answer.parse_actions(actions()))
    buttons = [row[0] for row in markup.inline_keyboard]
    assert [b.text for b in buttons] == ["Вливать", "Не сейчас"]
    assert [b.callback_data for b in buttons] == [f"nca:{TOKEN}:yes", f"nca:{TOKEN}:not_now"]
    assert all(len(b.callback_data.encode()) <= 64 for b in buttons)


@pytest.mark.parametrize("state, answered", [("answered", "yes"), ("expired", None), ("elsewhere", None)])
def test_closed_actions_draw_no_buttons(state, answered):
    assert nc_answer.answer_keyboard(nc_answer.parse_actions(actions(state, answered))) is None


@pytest.mark.parametrize(
    "broken",
    [
        {"answer_token": "short"},
        {"options": [{"id": "yes", "label": "Да"}]},
        {"options": [{"id": "yes", "label": "Да"}, {"id": "yes", "label": "Ещё да"}]},
        {"options": [{"id": "Yes!", "label": "Да"}, {"id": "no", "label": "Нет"}]},
        {"options": [{"id": "yes", "label": "x" * 33}, {"id": "no", "label": "Нет"}]},
        {"state": "maybe"},
        {"state": "answered", "answered_option": "other"},
    ],
)
def test_unsafe_actions_are_refused(broken):
    with pytest.raises(nc_answer.InvalidActions):
        nc_answer.parse_actions({**actions(), **broken})


@pytest.mark.parametrize(
    "data, expected",
    [
        (f"nca:{TOKEN}:yes", (TOKEN, "yes")),
        (f"nca:{TOKEN}", None),
        (f"nca:{TOKEN}:YES", None),
        ("ncm:engagement_reactivation", None),
        (f"nca:{TOKEN[:-1]}:yes", None),
    ],
)
def test_callback_parsing_accepts_only_well_formed_answer_presses(data, expected):
    assert nc_answer.parse_callback(data) == expected


async def deliver(consume_reply):
    bot = SimpleNamespace(send_message=AsyncMock(return_value=telegram_message()))
    with (
        patch("core.nc_delivery._consume", new=AsyncMock(return_value=consume_reply)),
        patch("core.nc_delivery.get_persona_pool", new=AsyncMock(return_value=Pool(42))),
        patch("core.nc_delivery._recipient_language", new=AsyncMock(return_value="ru")),
        patch("oauth_server._bot_instance", bot),
    ):
        response = await nc_delivery.nc_deliver_handler(request())
    return response, bot.send_message


async def test_answerable_release_is_sent_with_buttons(env):
    response, send = await deliver({**consumed(), "actions": actions()})
    assert json.loads(response.body)["outcome"] == "sent"
    kwargs = send.await_args.kwargs
    assert [row[0].callback_data for row in kwargs["reply_markup"].inline_keyboard] == [
        f"nca:{TOKEN}:yes",
        f"nca:{TOKEN}:not_now",
    ]
    assert send.await_args.args == (42, "Authoritative\n\nFrom center")


async def test_repeat_delivery_after_an_answer_shows_the_answer_instead_of_buttons(env):
    response, send = await deliver({**consumed(), "actions": actions("answered", "not_now")})
    assert json.loads(response.body)["outcome"] == "sent"
    assert "reply_markup" not in send.await_args.kwargs
    assert send.await_args.args[1].endswith("Ответ уже записан: Не сейчас")


async def test_release_delivered_first_elsewhere_has_no_buttons(env):
    response, send = await deliver({**consumed(), "actions": actions("elsewhere")})
    assert json.loads(response.body)["outcome"] == "sent"
    assert "reply_markup" not in send.await_args.kwargs
    assert send.await_args.args[1].endswith("Этот запрос больше нельзя подтвердить отсюда.")


async def test_release_with_broken_actions_is_not_sent_without_buttons(env):
    response, send = await deliver({**consumed(), "actions": {**actions(), "state": "maybe"}})
    body = json.loads(response.body)
    assert body["outcome"] == "failed"
    assert body["error_code"] == "invalid_actions"
    assert body["permit_consumed"] is True
    send.assert_not_awaited()


def center_reply(status, body):
    response = MagicMock()
    response.__aenter__.return_value = SimpleNamespace(status=status, json=AsyncMock(return_value=body))
    session = MagicMock()
    session.post.return_value = response
    client = MagicMock()
    client.__aenter__.return_value = session
    return client, session.post


async def test_press_is_signed_with_the_bot_key_and_carries_only_the_place_hash(env):
    client, post = center_reply(200, {"result": "recorded", "answered_option": "yes", "label": "Вливать"})
    with patch("core.nc_answer.aiohttp.ClientSession", return_value=client):
        reply = await nc_answer.post_answer(TOKEN, "yes", 42)
    assert reply["result"] == "recorded"
    url = post.call_args.args[0]
    sent = json.loads(post.call_args.kwargs["data"])
    headers = post.call_args.kwargs["headers"]
    assert url == "https://center.example/internal/nc/answer"
    assert sent == {"answer_token": TOKEN, "option_id": "yes", "delivery_place": nc_delivery.delivery_place(42)}
    assert "42" not in json.dumps(sent)
    assert headers["X-NC-Key-Id"] == "nck_botmailman000001"


@pytest.mark.parametrize("status, body", [(500, {"error": "x"}), (200, {"no_result": True}), (200, ["recorded"])])
async def test_unexpected_center_reply_is_reported_as_nothing_recorded(env, status, body):
    client, _ = center_reply(status, body)
    with patch("core.nc_answer.aiohttp.ClientSession", return_value=client):
        assert await nc_answer.post_answer(TOKEN, "yes", 42) is None


def press(data, user_id=42):
    message = SimpleNamespace(edit_reply_markup=AsyncMock(), answer=AsyncMock())
    return SimpleNamespace(data=data, from_user=SimpleNamespace(id=user_id), message=message, answer=AsyncMock())


async def run_press(callback, reply):
    from handlers import callbacks

    with (
        patch("handlers.callbacks.get_intern", new=AsyncMock(return_value={"language": "ru"})),
        patch("core.nc_answer.post_answer", new=AsyncMock(return_value=reply)) as post,
    ):
        await callbacks.cb_nc_answer(callback)
    return post


async def test_recorded_press_removes_buttons_and_confirms_the_choice():
    callback = press(f"nca:{TOKEN}:yes")
    post = await run_press(callback, {"result": "recorded", "answered_option": "yes", "label": "Вливать"})
    post.assert_awaited_once_with(TOKEN, "yes", 42)
    callback.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    callback.message.answer.assert_awaited_once_with("Ответ записан: Вливать")


async def test_press_after_another_answer_names_the_recorded_answer():
    callback = press(f"nca:{TOKEN}:yes")
    await run_press(callback, {"result": "other_answer_exists", "answered_option": "not_now", "label": "Не сейчас"})
    callback.message.answer.assert_awaited_once_with("Ответ уже записан: Не сейчас")


async def test_center_failure_keeps_the_buttons_for_another_press():
    callback = press(f"nca:{TOKEN}:yes")
    await run_press(callback, None)
    callback.message.edit_reply_markup.assert_not_awaited()
    assert callback.answer.await_args.kwargs == {"show_alert": True}


async def test_malformed_press_never_reaches_the_center():
    callback = press("nca:broken")
    post = await run_press(callback, {"result": "recorded"})
    post.assert_not_awaited()
    callback.message.edit_reply_markup.assert_not_awaited()
