"""WP-262 F12: the person's time zone lives in the platform profile, not in the bot.

Covers the gateway client calls (person_time_zone / set_person_time_zone), the settings
screen texts and buttons, and that the bot no longer sends a zone of its own to the agent.
"""

import importlib
import json
import os
import sys
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000000:AAFakeTokenForTests")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-fake-test-key")
os.environ.setdefault("DATABASE_URL", "postgresql://fake:fake@localhost:5432/fake")
os.environ.setdefault("DEVELOPER_CHAT_ID", "123456")

gw = importlib.import_module("clients.gateway_mcp")
from engines.shared import interlocutor_client as ic  # noqa: E402
from states.common import time_zone_settings as tz_screen  # noqa: E402

USER = 424242
SUMMER = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
WINTER = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _text_result(payload, **extra):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return {"content": [{"type": "text", "text": text}], **extra}


async def _run(method, result, error_code="ok", *args):
    client = gw.GatewayMCPClient("https://gw.test/mcp")
    seen = {}

    async def fake_call(tool_name, arguments, telegram_user_id=None, timeout=None, best_effort=False, bearer=None):
        seen.update(tool=tool_name, arguments=arguments, user=telegram_user_id)
        gw._last_call_error.set(error_code)
        return result

    with patch.object(client, "_call", fake_call):
        outcome = await getattr(client, method)(USER, *args)
    return outcome, seen


# ---- reading the zone


@pytest.mark.parametrize(
    ("result", "error_code", "expected"),
    [
        (_text_result({"time_zone": "Asia/Nicosia"}), "ok", (gw.TIME_ZONE_SET, "Asia/Nicosia")),
        (_text_result({"time_zone": None}), "ok", (gw.TIME_ZONE_UNSET, None)),
        (_text_result({"time_zone": None, "invalid_stored": True}), "ok", (gw.TIME_ZONE_INVALID_STORED, None)),
        (_text_result({"error": "unavailable"}, isError=True), "ok", (gw.TIME_ZONE_UNAVAILABLE, None)),
        (_text_result({"error": "User not authenticated"}, isError=True), "ok", (gw.TIME_ZONE_NO_ACCESS, None)),
        (_text_result({"unexpected": 1}), "ok", (gw.TIME_ZONE_UNAVAILABLE, None)),
        (None, "not_authorized", (gw.TIME_ZONE_NO_ACCESS, None)),
        (None, "http_error", (gw.TIME_ZONE_UNAVAILABLE, None)),
    ],
)
async def test_reading_tells_set_unset_no_access_and_failure_apart(result, error_code, expected):
    outcome, seen = await _run("person_time_zone", result, error_code)
    assert outcome == expected
    assert (seen["tool"], seen["arguments"], seen["user"]) == ("person_time_zone", {}, USER)


# ---- saving the zone


@pytest.mark.parametrize(
    ("result", "error_code", "expected"),
    [
        (_text_result({"time_zone": "Asia/Nicosia", "saved": True}), "ok", gw.TIME_ZONE_SAVED),
        (_text_result({"error": "invalid_time_zone"}, isError=True), "ok", gw.TIME_ZONE_INVALID),
        (_text_result("Для этого инструмента требуется активная подписка", isError=True), "ok", gw.TIME_ZONE_NO_ACCESS),
        (_text_result({"error": "unavailable"}, isError=True), "ok", gw.TIME_ZONE_UNAVAILABLE),
        (_text_result({"time_zone": "Asia/Nicosia"}), "ok", gw.TIME_ZONE_UNAVAILABLE),
        (None, "token_expired", gw.TIME_ZONE_NO_ACCESS),
        (None, "timeout", gw.TIME_ZONE_UNAVAILABLE),
    ],
)
async def test_saving_passes_the_choice_on_and_reports_the_platform_verdict(result, error_code, expected):
    outcome, seen = await _run("set_person_time_zone", result, error_code, "Asia/Nicosia")
    assert outcome == expected
    assert (seen["tool"], seen["arguments"]) == ("set_person_time_zone", {"time_zone": "Asia/Nicosia"})


# ---- the screen


def test_labels_show_the_offset_of_today_including_summer_time():
    assert tz_screen.zone_label("Europe/Berlin", WINTER) == "Europe/Berlin · UTC+1"
    assert tz_screen.zone_label("Europe/Berlin", SUMMER) == "Europe/Berlin · UTC+2"
    assert tz_screen.zone_label("America/New_York", WINTER) == "America/New_York · UTC-5"
    assert tz_screen.zone_label("Asia/Kolkata", WINTER) == "Asia/Kolkata · UTC+5:30"


def test_buttons_carry_a_position_never_the_zone_name():
    keyboard = tz_screen.picker_keyboard("ru", WINTER)
    data = [b.callback_data for row in keyboard.inline_keyboard for b in row]
    picks = [d for d in data if d.startswith(tz_screen.PICK_PREFIX)]
    # Callback data reaches request traces and logs: no zone name may be in it.
    assert not any(name in d for d in data for name in tz_screen.COMMON_ZONES)
    assert not any("/" in d for d in data)
    assert [tz_screen.picked_zone(p) for p in picks] == list(tz_screen.COMMON_ZONES)
    assert all(len(p.encode()) <= 64 for p in picks)  # Telegram limit for callback data
    last_rows = [row[0].callback_data for row in keyboard.inline_keyboard[-2:]]
    assert last_rows == [tz_screen.TYPE_CALLBACK, "settings_back_to_menu"]


@pytest.mark.parametrize(
    ("outcome", "name", "fragment"),
    [
        (gw.TIME_ZONE_SET, "Asia/Nicosia", "Asia/Nicosia · UTC+"),
        (gw.TIME_ZONE_UNSET, None, "по Москве"),
        (gw.TIME_ZONE_INVALID_STORED, None, "не распознан"),
        (gw.TIME_ZONE_NO_ACCESS, None, "войди в аккаунт"),
        (gw.TIME_ZONE_UNAVAILABLE, None, "Попробуй чуть позже"),
    ],
)
def test_the_screen_says_what_the_profile_holds(outcome, name, fragment):
    assert fragment in tz_screen.screen_text("ru", outcome, name)


@pytest.mark.parametrize(
    ("outcome", "fragment"),
    [
        (gw.TIME_ZONE_SAVED, "Пояс сохранён: Asia/Nicosia"),
        (gw.TIME_ZONE_INVALID, "Не знаю такого пояса"),
        (gw.TIME_ZONE_NO_ACCESS, "войди в аккаунт"),
        (gw.TIME_ZONE_UNAVAILABLE, "Попробуй чуть позже"),
    ],
)
def test_the_save_answer_names_the_outcome(outcome, fragment):
    assert fragment in tz_screen.saved_text("ru", outcome, "Asia/Nicosia")


# ---- the bot no longer sends its own zone to the agent


async def test_the_agent_request_carries_no_time_zone(monkeypatch):
    monkeypatch.setenv("INTERLOCUTOR_URL", "https://agent.test/v1/turn")
    seen = {}

    async def fake_post(url, token, payload, timeout_s):
        seen.update(payload)
        return {"outcome": "answer", "text": "ok"}

    gateway = MagicMock()
    gateway.access_token_for = AsyncMock(return_value="pass")
    gateway.is_connected = MagicMock(return_value=True)
    with patch("clients.gateway_mcp.gateway_mcp", gateway), patch.object(ic, "_post_json", fake_post):
        await ic.turn(USER, "q", None, "ru", "t1", send_history=False)
    assert seen["text"] == "q" and "timezone" not in seen


# ---- the settings state routes the screen to the platform


def _state_and_user():
    from states.common.settings import SettingsState

    state = SettingsState(bot=None, db=None, llm=None, i18n=None)
    state.send = AsyncMock()
    state.enter = AsyncMock()
    state._set_waiting = AsyncMock()
    state._save_input_state = AsyncMock()
    user = {"chat_id": USER, "language": "ru", "current_context": {}}
    return state, user


def _callback(data):
    callback = MagicMock()
    callback.data = data
    callback.answer = AsyncMock()
    callback.message.edit_text = AsyncMock()
    callback.message.delete = AsyncMock()
    return callback


async def test_a_zone_button_passes_the_choice_to_the_platform():
    state, user = _state_and_user()
    gateway = MagicMock()
    gateway.set_person_time_zone = AsyncMock(return_value=gw.TIME_ZONE_SAVED)
    with patch("clients.gateway_mcp.gateway_mcp", gateway), \
         patch("db.queries.events.log_event", AsyncMock()) as log_event:
        index = tz_screen.COMMON_ZONES.index("Asia/Nicosia")
        await state.handle_callback(user, _callback(f"{tz_screen.PICK_PREFIX}{index}"))
    gateway.set_person_time_zone.assert_awaited_once_with(USER, "Asia/Nicosia")
    assert "Пояс сохранён: Asia/Nicosia" in state.send.call_args[0][1]
    # The log names the setting and its outcome, never the zone.
    assert log_event.call_args[0][2] == {"field": "time_zone", "outcome": gw.TIME_ZONE_SAVED}


async def test_a_typed_zone_goes_to_the_platform_and_a_wrong_one_is_explained():
    state, user = _state_and_user()
    gateway = MagicMock()
    gateway.set_person_time_zone = AsyncMock(return_value=gw.TIME_ZONE_INVALID)
    with patch("clients.gateway_mcp.gateway_mcp", gateway), \
         patch("db.queries.events.log_event", AsyncMock()):
        await state._handle_text_input(user, tz_screen.WAITING_FIELD, " Mars/Olympus ")
    gateway.set_person_time_zone.assert_awaited_once_with(USER, "Mars/Olympus")
    assert "Не знаю такого пояса" in state.send.call_args[0][1]
    state._set_waiting.assert_awaited_with(user, None)
    # The answer asks for another name, so the next message is a retry, not a question.
    state._save_input_state.assert_awaited_once_with(user, None, rejected_field="time_zone")


async def test_the_screen_shows_the_profile_zone():
    state, user = _state_and_user()
    gateway = MagicMock()
    gateway.person_time_zone = AsyncMock(return_value=(gw.TIME_ZONE_SET, "Asia/Nicosia"))
    callback = _callback(tz_screen.OPEN_CALLBACK)
    with patch("clients.gateway_mcp.gateway_mcp", gateway):
        await state.handle_callback(user, callback)
    text = callback.message.edit_text.call_args[0][0]
    assert "Asia/Nicosia · UTC+" in text


@pytest.mark.parametrize("data", ["tz_pick:99", "tz_pick:x", "tz_pick:-1", "tz_pick:Asia/Nicosia", "tz_pick:²"])
def test_data_no_current_button_carries_picks_nothing(data):
    assert tz_screen.picked_zone(data) is None


async def test_a_stale_button_reopens_the_screen_instead_of_saving():
    state, user = _state_and_user()
    gateway = MagicMock()
    gateway.person_time_zone = AsyncMock(return_value=(gw.TIME_ZONE_UNSET, None))
    gateway.set_person_time_zone = AsyncMock()
    with patch("clients.gateway_mcp.gateway_mcp", gateway):
        await state.handle_callback(user, _callback("tz_pick:99"))
    gateway.set_person_time_zone.assert_not_awaited()
    gateway.person_time_zone.assert_awaited_once()


def test_an_unloadable_stored_name_still_renders_the_screen():
    # Linux refuses wrong-case names; the picker must still be shown so the person can fix it.
    assert tz_screen.zone_label("Mars/Olympus", WINTER) == "Mars/Olympus"
    assert "Mars/Olympus" in tz_screen.screen_text("ru", gw.TIME_ZONE_SET, "Mars/Olympus")


async def test_the_zone_is_not_in_the_debug_line_of_the_save_call(caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="clients.gateway_mcp")
    client = gw.GatewayMCPClient("https://gw.test/mcp")
    # A pass is found, so the call reaches its debug line; the session then fails.
    with patch.object(client, "_get_access_token", return_value="pass"), \
         patch.object(client, "_get_session", AsyncMock(side_effect=RuntimeError("no network"))):
        try:
            await client.set_person_time_zone(USER, "Asia/Nicosia")
        except RuntimeError:
            pass  # the outcome does not matter here, only what was logged on the way
    assert "set_person_time_zone(<redacted>)" in caplog.text
    assert "Asia/Nicosia" not in caplog.text


def test_traces_and_logs_keep_only_the_prefix_of_a_zone_button():
    from core.tracing import PRIVATE_CALLBACK_PREFIXES, callback_label

    assert tz_screen.PICK_PREFIX in PRIVATE_CALLBACK_PREFIXES
    assert callback_label("tz_pick:7") == "tz_pick:*"
    assert callback_label("upd_language") == "upd_language"
    assert callback_label(None) == "empty"


# ---- a question typed in the settings menu goes to the agent (F12 live check, 2026-12-01)


async def test_a_question_in_settings_goes_to_the_agent_unless_a_value_is_awaited(monkeypatch):
    from types import SimpleNamespace

    state, user = _state_and_user()
    state._handle_text_input = AsyncMock()
    dispatcher = MagicMock()
    dispatcher.go_to = AsyncMock()
    monkeypatch.setenv("INTERLOCUTOR_THREAD_MODE", "1")
    question = SimpleNamespace(text="который час?", message_id=41)
    with patch("handlers.get_dispatcher", return_value=dispatcher):
        await state.handle(user, question)
        assert dispatcher.go_to.await_args.args[1] == "common.consultation"
        assert dispatcher.go_to.await_args.kwargs["context"] == {
            "question": "который час?", "turn_ref": "m41"
        }
        state.enter.assert_not_awaited()

        # A value the screen asked for is still taken as that value, not as a question.
        dispatcher.go_to.reset_mock()
        user["current_context"]["settings_waiting_for"] = tz_screen.WAITING_FIELD
        await state.handle(user, SimpleNamespace(text="Asia/Yerevan", message_id=42))
        state._handle_text_input.assert_awaited_once()
        dispatcher.go_to.assert_not_awaited()

        # Punctuation alone redraws the menu, as before.
        user["current_context"] = {}
        await state.handle(user, SimpleNamespace(text=" . ", message_id=43))
        dispatcher.go_to.assert_not_awaited()
        state.enter.assert_awaited_once()
