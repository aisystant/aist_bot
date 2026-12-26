"""WP-568 F19: the "Notifications" screen shows and passes on switches the Notification Center owns."""

import importlib
import json
import logging
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000000:AAFakeTokenForTests")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-fake-test-key")
os.environ.setdefault("DEVELOPER_CHAT_ID", "123456")

gw = importlib.import_module("clients.gateway_mcp")
from i18n import t  # noqa: E402
from states.common import notification_settings as screen  # noqa: E402

USER = 424242


def _kind(kind, enabled=True, status="controllable"):
    return {"kind": kind, "title": f"T-{kind}", "description": f"D-{kind}", "enabled": enabled, "status": status}


CATALOG = [
    _kind("digest"),
    _kind("practice_rhythm", enabled=False),
    _kind("billing", status="not_disableable"),
    _kind("reminder", status="not_yet_routed"),
]


def _result(payload, **extra):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return {"content": [{"type": "text", "text": text}], **extra}


async def _run(method, result, error_code, *args):
    client = gw.GatewayMCPClient("https://gw.test/mcp")
    seen = {}

    async def fake_call(tool_name, arguments, telegram_user_id=None, timeout=None, best_effort=False, bearer=None):
        seen.update(tool=tool_name, arguments=arguments, user=telegram_user_id, best_effort=best_effort)
        gw._last_call_error.set(error_code)
        return result

    with patch.object(client, "_call", fake_call):
        return await getattr(client, method)(USER, *args), seen


# ---- gateway calls


@pytest.mark.parametrize(
    ("result", "error_code", "expected"),
    [
        (_result({"catalog": CATALOG}), "ok", (gw.NOTIFICATIONS_OK, CATALOG)),
        (_result({"unexpected": 1}), "ok", (gw.NOTIFICATIONS_UNAVAILABLE, [])),
        (_result("not json"), "ok", (gw.NOTIFICATIONS_UNAVAILABLE, [])),
        (_result({"error": "User not authenticated"}, isError=True), "ok", (gw.NOTIFICATIONS_NO_ACCESS, [])),
        (_result({"error": "unavailable"}, isError=True), "ok", (gw.NOTIFICATIONS_UNAVAILABLE, [])),
        (None, "not_authorized", (gw.NOTIFICATIONS_NO_ACCESS, [])),
        (None, "timeout", (gw.NOTIFICATIONS_UNAVAILABLE, [])),
    ],
)
async def test_reading_the_catalog_tells_no_access_and_failure_apart(result, error_code, expected):
    outcome, seen = await _run("notification_catalog", result, error_code)
    assert outcome == expected
    assert seen == {"tool": "notifications_catalog_read", "arguments": {}, "user": USER, "best_effort": True}


@pytest.mark.parametrize(
    ("result", "error_code", "expected"),
    [
        (_result({"entry": _kind("digest", enabled=False)}), "ok", gw.NOTIFICATIONS_OK),
        # The center answered, but the switch did not move: that is not a success.
        (_result({"entry": _kind("digest", enabled=True)}), "ok", gw.NOTIFICATIONS_UNAVAILABLE),
        (_result({}), "ok", gw.NOTIFICATIONS_UNAVAILABLE),
        (_result({"error": "unknown_kind"}, isError=True), "ok", gw.NOTIFICATIONS_UNAVAILABLE),
        (None, "token_expired", gw.NOTIFICATIONS_NO_ACCESS),
    ],
)
async def test_a_switch_counts_only_when_the_center_confirms_it(result, error_code, expected):
    outcome, seen = await _run("set_notification_enabled", result, error_code, "digest", False)
    assert outcome == expected
    assert seen == {
        "tool": "notifications_catalog_update", "arguments": {"kind": "digest", "enabled": False}, "user": USER,
        "best_effort": False,
    }


async def test_the_choice_is_not_in_the_debug_line_of_the_call(caplog):
    caplog.set_level(logging.DEBUG, logger="clients.gateway_mcp")
    client = gw.GatewayMCPClient("https://gw.test/mcp")
    with patch.object(client, "_get_access_token", return_value="pass"), \
         patch.object(client, "_get_session", AsyncMock(side_effect=RuntimeError("no network"))):
        try:
            await client.set_notification_enabled(USER, "practice_rhythm", False)
        except RuntimeError:
            pass  # only what was logged on the way matters here
    assert "notifications_catalog_update(<redacted>)" in caplog.text
    assert "practice_rhythm" not in caplog.text


# ---- the screen


def test_only_kinds_whose_switch_works_get_a_button_and_it_carries_the_next_state():
    keyboard = screen.switches_keyboard("ru", screen.switchable(CATALOG)).inline_keyboard
    assert [(row[0].text, row[0].callback_data) for row in keyboard[:-1]] == [
        ("✅ T-digest", "upd_nc:0:digest"),
        ("🔕 T-practice_rhythm", "upd_nc:1:practice_rhythm"),
    ]
    assert keyboard[-1][0].callback_data == "settings_back_to_menu"
    assert screen.picked_switch("upd_nc:0:digest") == ("digest", False)
    assert screen.picked_switch("upd_nc:1:practice_rhythm") == ("practice_rhythm", True)


def test_button_data_leaves_room_for_a_kind_name_of_55_characters():
    # The longest name in the center today has 29; Telegram allows 64 bytes in all.
    row = screen.switches_keyboard("ru", [_kind("k" * 55)]).inline_keyboard[0]
    assert len(row[0].callback_data.encode()) <= 64


@pytest.mark.parametrize("lang", ["ru", "en", "es", "fr", "zh"])
def test_every_language_has_every_text_of_the_screen(lang):
    for name in ("label", "intro", "nudges_off", "no_access", "unavailable", "not_saved"):
        text = t(f"settings.notifications_{name}", lang)
        assert not text.startswith("settings.")
        if lang != "en":
            assert text != t(f"settings.notifications_{name}", "en") or name == "label"


def test_traces_and_logs_keep_only_the_prefix_of_a_switch():
    from core.tracing import callback_label

    assert callback_label("upd_nc:0:digest") == "upd_nc:*"


async def test_the_settings_handler_does_not_log_the_choice(caplog):
    from handlers.callbacks import cb_settings_actions

    caplog.set_level(logging.INFO)
    dispatcher = MagicMock(route_callback=AsyncMock())
    with patch("handlers.get_dispatcher", return_value=dispatcher):
        await cb_settings_actions(_callback("upd_nc:0:digest"), MagicMock(), {"language": "ru"})
    dispatcher.route_callback.assert_awaited_once()
    assert "upd_nc:*" in caplog.text and "digest" not in caplog.text


async def test_the_fallback_handler_does_not_log_the_choice(caplog):
    from handlers import fallback

    caplog.set_level(logging.INFO)
    busy = MagicMock(get_state=AsyncMock(return_value="some:state"))
    with patch("handlers.get_dispatcher", return_value=MagicMock()):
        await fallback.on_unknown_callback(_callback("upd_nc:0:digest"), busy)
    assert "upd_nc:*" in caplog.text and "digest" not in caplog.text


# ---- the settings state


def _state_and_user():
    from states.common.settings import SettingsState

    state = SettingsState(bot=None, db=None, llm=None, i18n=None)
    return state, {"chat_id": USER, "language": "ru", "current_context": {}}


def _callback(data):
    callback = MagicMock()
    callback.data = data
    callback.answer = AsyncMock()
    callback.message.edit_text = AsyncMock()
    return callback


async def _press(data, saved=gw.NOTIFICATIONS_OK, catalog=(gw.NOTIFICATIONS_OK, CATALOG), nudges=True, edit_error=None):
    state, user = _state_and_user()
    gateway = MagicMock()
    gateway.notification_catalog = AsyncMock(return_value=catalog)
    gateway.set_notification_enabled = AsyncMock(return_value=saved)
    callback = _callback(data)
    callback.message.edit_text.side_effect = edit_error
    with patch("clients.gateway_mcp.gateway_mcp", gateway), \
         patch("states.common.settings.get_intern", AsyncMock(return_value={"notify_nudges": nudges})), \
         patch("db.queries.events.log_event", AsyncMock()) as log_event:
        await state.handle_callback(user, callback)
    return callback.message.edit_text.call_args[0][0], gateway, log_event


async def test_the_settings_menu_offers_the_screen():
    state, user = _state_and_user()
    state.send = AsyncMock()
    state._set_waiting = AsyncMock()
    with patch("states.common.settings.get_intern", AsyncMock(return_value={"language": "ru"})), \
         patch("db.queries.wakatime.get_wakatime_connection", AsyncMock(return_value=None)):
        await state.enter(user)
    rows = state.send.call_args.kwargs["reply_markup"].inline_keyboard
    assert screen.OPEN_CALLBACK in [button.callback_data for row in rows for button in row]


async def test_opening_the_screen_shows_what_the_center_holds_and_changes_nothing():
    text, gateway, _ = await _press(screen.OPEN_CALLBACK)
    assert "✅ T-digest\nD-digest" in text and "🔕 T-practice_rhythm" in text
    assert "T-billing" not in text and "T-reminder" not in text
    assert "Подбадривание" not in text
    gateway.set_notification_enabled.assert_not_awaited()


async def test_a_press_goes_to_the_center_and_the_screen_is_read_again():
    text, gateway, log_event = await _press("upd_nc:0:digest")
    gateway.set_notification_enabled.assert_awaited_once_with(USER, "digest", False)
    gateway.notification_catalog.assert_awaited_once_with(USER)
    assert "⚠️" not in text
    # The log names the setting and its outcome, never the kind or the choice.
    assert log_event.call_args[0][2] == {"field": "notification_kind", "outcome": gw.NOTIFICATIONS_OK}


async def test_a_press_that_was_not_saved_is_said_above_the_real_state():
    text, _, _ = await _press("upd_nc:0:digest", saved=gw.NOTIFICATIONS_UNAVAILABLE)
    assert t("settings.notifications_not_saved", "ru") in text and "✅ T-digest" in text


@pytest.mark.parametrize(
    ("outcome", "key"),
    [(gw.NOTIFICATIONS_NO_ACCESS, "no_access"), (gw.NOTIFICATIONS_UNAVAILABLE, "unavailable")],
)
async def test_without_a_catalog_the_screen_says_why(outcome, key):
    text, _, _ = await _press(screen.OPEN_CALLBACK, catalog=(outcome, []))
    assert t(f"settings.notifications_{key}", "ru") in text
    assert t("settings.notifications_intro", "ru") not in text


async def test_when_neither_the_save_nor_the_catalog_worked_the_screen_names_no_buttons():
    text, _, _ = await _press(
        "upd_nc:0:digest", saved=gw.NOTIFICATIONS_UNAVAILABLE, catalog=(gw.NOTIFICATIONS_UNAVAILABLE, []),
    )
    assert t("settings.notifications_unavailable", "ru") in text
    assert t("settings.notifications_not_saved", "ru") not in text


async def test_the_old_general_switch_is_named_when_it_silences_study_hints():
    text, _, _ = await _press(screen.OPEN_CALLBACK, nudges=False)
    assert t("settings.notifications_nudges_off", "ru") in text


async def test_an_unchanged_screen_is_not_an_error_but_other_telegram_refusals_are():
    same = TelegramBadRequest(method=MagicMock(), message="Bad Request: message is not modified")
    await _press("upd_nc:0:digest", edit_error=same)
    broken = TelegramBadRequest(method=MagicMock(), message="Bad Request: chat not found")
    with pytest.raises(TelegramBadRequest):
        await _press("upd_nc:0:digest", edit_error=broken)
