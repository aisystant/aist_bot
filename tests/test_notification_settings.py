"""WP-568 F19: the "Notifications" screen shows and passes on switches the Notification Center owns."""

import importlib
import json
import logging
import os
import sys
from html.parser import HTMLParser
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


def test_only_kinds_whose_switch_works_get_a_button_and_it_opens_the_card():
    keyboard = screen.list_keyboard("ru", screen.switchable(CATALOG, USER)).inline_keyboard
    assert [[(b.text, b.callback_data) for b in row] for row in keyboard[:-1]] == [
        [("✅ Сводки", "upd_ncard:digest"), ("🔕 Ритм практики", "upd_ncard:practice_rhythm")],
    ]
    assert keyboard[-1][0].callback_data == "settings_back_to_menu"


@pytest.mark.parametrize(("owner", "shown"), [(str(USER), True), ("1", False), ("", False)])
async def test_mentions_are_offered_only_to_the_person_who_receives_them(monkeypatch, owner, shown):
    monkeypatch.setenv("CHANNEL_MENTIONS_OWNER_CHAT_ID", owner)
    catalog = (gw.NOTIFICATIONS_OK, [*CATALOG, _kind("channel_mention")])
    text, _, _ = await _press(screen.OPEN_CALLBACK, catalog=catalog)
    assert ("D-channel_mention" in text) is shown and "D-digest" in text
    card, _, _ = await _press("upd_ncard:channel_mention", catalog=catalog)
    assert card.startswith("🔔 <b>Упоминания</b>") is shown


@pytest.mark.parametrize(
    ("enabled", "button"), [(True, ("🔕 Выключить", "upd_nc:0:digest")), (False, ("✅ Включить", "upd_nc:1:digest"))],
)
def test_the_switch_on_a_card_carries_the_next_state(enabled, button):
    (switch,), (back,) = screen.card_keyboard("ru", _kind("digest", enabled=enabled)).inline_keyboard
    assert (switch.text, switch.callback_data) == button
    assert back.callback_data == screen.OPEN_CALLBACK
    assert screen.picked_switch("upd_nc:0:digest") == ("digest", False)
    assert screen.picked_switch("upd_nc:1:practice_rhythm") == ("practice_rhythm", True)


def test_a_kind_without_a_short_name_keeps_its_title_and_a_long_one_gets_its_own_row(caplog):
    new = {**_kind("brand_new"), "title": "Совсем новый вид уведомлений"}
    kinds = [_kind("digest"), new, _kind("practice_rhythm"), _kind("channel_mention"), _kind("action_confirmation")]
    rows = screen.list_keyboard("ru", kinds).inline_keyboard[:-1]
    assert [[b.text for b in row] for row in rows] == [
        ["✅ Сводки"], ["✅ Совсем новый вид уведомлений"], ["✅ Ритм практики", "✅ Упоминания"], ["✅ Подтверждения"],
    ]
    # A new kind is a normal case, not a missing translation to warn about.
    assert "brand_new" not in caplog.text


def test_descriptions_are_folded_and_text_of_the_center_cannot_break_the_markup():
    kind = {**_kind("brand_new"), "title": "A<b", "description": "x & <y>"}
    text = screen.list_text("ru", gw.NOTIFICATIONS_OK, [kind], nudges_off=False)
    assert "<blockquote expandable>" in text and text.endswith("</blockquote>")
    assert "<b>A&lt;b</b>. x &amp; &lt;y&gt;" in text
    card = screen.card_text("ru", {**kind, "purpose": "p<", "cadence": "c>"}, nudges_off=False)
    assert "A&lt;b" in card and "x &amp; &lt;y&gt;" in card and "p&lt;" in card and "c&gt;" in card


DETAILED = {**_kind("digest"), "purpose": "Видеть неделю.", "cadence": "Раз в неделю."}


def test_the_folded_quote_says_how_often_each_kind_comes():
    text = screen.list_text("ru", gw.NOTIFICATIONS_OK, [DETAILED], nudges_off=False)
    assert "Раскрой, чтобы узнать подробнее:\n<b>Сводки</b>. D-digest Раз в неделю.</blockquote>" in text


def test_a_card_tells_why_what_and_how_often_before_the_switch():
    assert screen.card_text("ru", DETAILED, nudges_off=False).split("\n\n") == [
        "🔔 <b>Сводки</b>",
        "<b>Зачем:</b> Видеть неделю.",
        "<b>Что приходит:</b> D-digest",
        "<b>Как часто:</b> Раз в неделю.",
        "✅ Сейчас включено. Выключение отменит и те сообщения, что уже ждут отправки.",
    ]


def test_a_card_of_a_kind_without_details_shows_only_what_the_center_told():
    # The center answers null for a kind nobody described yet, and omits the fields before its own release.
    bare = _kind("digest", enabled=False)
    for kind in (bare, {**bare, "purpose": None, "cadence": None}):
        assert screen.card_text("ru", kind, nudges_off=False).split("\n\n") == [
            "🔔 <b>Сводки</b>", "<b>Что приходит:</b> D-digest", "🔕 Сейчас выключено.",
        ]


def test_the_old_general_switch_is_named_only_on_cards_it_silences():
    warning = t("settings.notifications_nudges_off", "ru")
    assert warning in screen.card_text("ru", _kind("practice_rhythm"), nudges_off=True)
    assert warning not in screen.card_text("ru", _kind("digest"), nudges_off=True)


@pytest.mark.parametrize("lang", ["ru", "en", "es", "fr", "zh"])
def test_the_getting_started_card_says_only_the_offer_is_silenced(lang):
    text = screen.card_text(lang, _kind("onboarding_lifecycle"), nudges_off=True)
    assert t("settings.notifications_nudges_off_offer", lang) in text and "nudges_off" not in text
    assert t("settings.notifications_nudges_off", lang) not in text


def test_a_catalog_too_long_for_one_message_drops_the_quote_and_keeps_the_buttons():
    kinds = [{**_kind(f"k{i}"), "description": "d" * 300, "cadence": "c" * 200} for i in range(31)]
    text = screen.list_text("ru", gw.NOTIFICATIONS_OK, kinds, nudges_off=True, notice="n")
    assert "blockquote" not in text and len(text) < 4096
    assert len(screen.list_text("ru", gw.NOTIFICATIONS_OK, kinds[:5], nudges_off=True, notice="n")) < 4096


class _Tags(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.open = []

    def handle_starttag(self, tag, attrs):
        assert tag in ("b", "blockquote")
        self.open.append(tag)

    def handle_endtag(self, tag):
        assert self.open.pop() == tag


@pytest.mark.parametrize("lang", ["ru", "en", "es", "fr", "zh"])
@pytest.mark.parametrize("outcome", [gw.NOTIFICATIONS_OK, gw.NOTIFICATIONS_NO_ACCESS, gw.NOTIFICATIONS_UNAVAILABLE])
def test_the_markup_is_whole_in_every_language_and_outcome(lang, outcome):
    notice = screen.failure_notice(lang, gw.NOTIFICATIONS_UNAVAILABLE)
    text = screen.list_text(lang, outcome, [_kind("digest")], nudges_off=True, notice=notice)
    tags = _Tags()
    tags.feed(text)
    tags.close()
    assert tags.open == []
    assert text.count("<") == text.count(">") == (6 if outcome == gw.NOTIFICATIONS_OK else 2)
    card = _Tags()
    card.feed(screen.card_text(lang, DETAILED, nudges_off=True, notice=notice))
    card.close()
    assert card.open == []


def test_without_kinds_there_is_no_empty_quote():
    assert "blockquote" not in screen.list_text("ru", gw.NOTIFICATIONS_OK, [], nudges_off=False)


SHORT_NAMES = {
    "digest": "Сводки",
    "engagement_reactivation": "Возвращение",
    "practice_rhythm": "Ритм практики",
    "recognition_progress": "Мой прогресс",
    "onboarding_lifecycle": "Начало работы",
    "subscription_renewal_reminder": "Продление",
    "channel_mention": "Упоминания",
    "action_confirmation": "Подтверждения",
    "reminder": "Напоминания",
}


@pytest.mark.parametrize("lang", ["ru", "en", "es", "fr", "zh"])
def test_the_kinds_of_today_stand_in_pairs_in_every_language(lang):
    rows = screen.list_keyboard(lang, [_kind(name) for name in SHORT_NAMES]).inline_keyboard
    assert [len(row) for row in rows] == [2, 2, 2, 2, 1, 1]
    names = [button.text.removeprefix("✅ ") for row in rows[:-1] for button in row]
    assert not any("T-" in name for name in names) and len(set(names)) == len(SHORT_NAMES)
    if lang == "ru":
        assert names == list(SHORT_NAMES.values())


def test_button_data_leaves_room_for_a_kind_name_of_54_characters():
    # The longest name in the center today has 29; Telegram allows 64 bytes in all.
    longest = _kind("k" * 54)
    for keyboard in (screen.list_keyboard("ru", [longest]), screen.card_keyboard("ru", longest)):
        assert len(keyboard.inline_keyboard[0][0].callback_data.encode()) <= 64


@pytest.mark.parametrize("lang", ["ru", "en", "es", "fr", "zh"])
def test_every_language_has_every_text_of_the_screen(lang):
    names = ("label", "about", "intro", "nudges_off", "no_access", "unavailable", "not_saved", "purpose", "content",
             "cadence", "state_on", "state_off", "off_effect", "turn_on", "turn_off", "ask_reminder", "ask_confirm")
    for name in names:
        text = t(f"settings.notifications_{name}", lang)
        assert not text.startswith("settings.")
        if lang != "en":
            assert text != t(f"settings.notifications_{name}", "en") or name == "label"


def test_traces_and_logs_keep_only_the_prefix_of_a_switch():
    from core.tracing import callback_label

    assert callback_label("upd_nc:0:digest") == "upd_nc:*"
    assert callback_label("upd_ncard:digest") == "upd_ncard:*"
    assert callback_label("upd_nask:reminder") == "upd_nask:*"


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
    assert callback.message.edit_text.call_args.kwargs["parse_mode"] == "HTML"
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
    assert "<b>Сводки</b>. D-digest" in text and "D-practice_rhythm" in text
    assert "D-billing" not in text and "D-reminder" not in text
    assert "Подбадривание" not in text
    gateway.set_notification_enabled.assert_not_awaited()


async def test_picking_a_kind_opens_its_card_and_changes_nothing():
    text, gateway, _ = await _press("upd_ncard:practice_rhythm")
    assert text.startswith("🔔 <b>Ритм практики</b>") and "D-practice_rhythm" in text and "D-digest" not in text
    gateway.set_notification_enabled.assert_not_awaited()


@pytest.mark.parametrize("data", ["upd_ncard:gone", "upd_ncard:reminder", "upd_ncard:"])
async def test_an_old_button_of_a_kind_without_a_working_switch_opens_the_list(data):
    text, _, _ = await _press(data)
    assert t("settings.notifications_intro", "ru") in text


async def test_a_press_goes_to_the_center_and_the_card_is_read_again():
    text, gateway, log_event = await _press("upd_nc:0:digest")
    gateway.set_notification_enabled.assert_awaited_once_with(USER, "digest", False)
    gateway.notification_catalog.assert_awaited_once_with(USER)
    assert "⚠️" not in text and text.startswith("🔔 <b>Сводки</b>")
    # The log names the setting and its outcome, never the kind or the choice.
    assert log_event.call_args[0][2] == {"field": "notification_kind", "outcome": gw.NOTIFICATIONS_OK}


REMINDERS = (gw.NOTIFICATIONS_OK, [_kind("reminder")])


async def test_turning_reminders_off_asks_first_and_changes_nothing():
    (off,), _ = screen.card_keyboard("ru", _kind("reminder")).inline_keyboard
    assert (off.text, off.callback_data) == ("🔕 Выключить", "upd_nask:reminder")
    text, gateway, _ = await _press(off.callback_data, catalog=REMINDERS)
    assert "отменятся навсегда" in text and text.startswith("🔔 <b>Напоминания</b>")
    gateway.set_notification_enabled.assert_not_awaited()
    (confirm,), (back,) = screen.ask_keyboard("ru", _kind("reminder")).inline_keyboard
    assert (confirm.callback_data, back.callback_data) == ("upd_nc:0:reminder", "upd_ncard:reminder")
    _, gateway, _ = await _press(confirm.callback_data, catalog=REMINDERS)
    gateway.set_notification_enabled.assert_awaited_once_with(USER, "reminder", False)


async def test_an_old_question_about_reminders_already_off_shows_the_card():
    off = (gw.NOTIFICATIONS_OK, [_kind("reminder", enabled=False)])
    text, _, _ = await _press("upd_nask:reminder", catalog=off)
    assert "Сейчас выключено" in text and "навсегда" not in text
    (switch,), _ = screen.card_keyboard("ru", _kind("reminder", enabled=False)).inline_keyboard
    assert switch.callback_data == "upd_nc:1:reminder"


async def test_a_press_that_was_not_saved_is_said_above_the_real_state():
    text, _, _ = await _press("upd_nc:0:digest", saved=gw.NOTIFICATIONS_UNAVAILABLE)
    assert t("settings.notifications_not_saved", "ru") in text and "D-digest" in text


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


def test_marathon_reminders_do_not_claim_to_be_stopped_by_the_general_nudge_switch():
    hint = t("settings.notifications_nudges_off", "ru")
    assert hint in screen.card_text("ru", _kind("practice_rhythm"), nudges_off=True)
    assert hint not in screen.card_text("ru", _kind("marathon_reminders"), nudges_off=True)
