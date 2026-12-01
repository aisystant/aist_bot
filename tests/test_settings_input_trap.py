"""WP-5 (09.11.2026): invalid text input must leave settings input mode.

The pilot's account sat in settings waiting for a WakaTime key; every later
message, including a question, was parsed as a key and answered with
«Невалидный API-ключ». Now one invalid entry reports the error, adds a hint
and clears the waiting field, so the next message is handled normally.
"""

from unittest.mock import AsyncMock, patch

import pytest

from states.common.settings import SettingsState


def _user(waiting: str) -> dict:
    return {"chat_id": 1, "language": "ru", "current_context": {"settings_waiting_for": waiting}}


def _state() -> SettingsState:
    state = SettingsState.__new__(SettingsState)
    state.send = AsyncMock()
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("field,text", [
    ("wakatime_key", "что такое портной?"),
    ("schedule_marathon", "завтра утром"),
    ("schedule_feed", "25:99"),
])
async def test_invalid_input_clears_waiting_and_hints(field, text):
    state = _state()
    user = _user(field)

    with patch("states.common.settings.update_intern", new=AsyncMock()) as upd:
        await state._handle_text_input(user, field, text)

    assert user["current_context"]["settings_waiting_for"] is None
    upd.assert_awaited()  # waiting field persisted, not only cleared in memory
    sent = state.send.await_args.args[1]
    assert "Ввод отменён" in sent


@pytest.mark.asyncio
async def test_invalid_donate_amount_clears_waiting():
    state = _state()
    user = _user("donate_amount")

    with patch("states.common.settings.update_intern", new=AsyncMock()):
        await state._handle_text_input(user, "donate_amount", "много")

    assert user["current_context"]["settings_waiting_for"] is None
    assert "Ввод отменён" in state.send.await_args.args[1]


@pytest.mark.asyncio
async def test_valid_time_still_saved():
    state = _state()
    state.enter = AsyncMock()
    user = _user("schedule_marathon")

    with patch("states.common.settings.update_intern", new=AsyncMock()) as upd, \
         patch("db.queries.events.log_event", new=AsyncMock()):
        await state._handle_text_input(user, "schedule_marathon", "7:30")

    upd.assert_any_await(1, schedule_time="07:30")
    assert user["current_context"]["settings_waiting_for"] is None


# ---- WP-262 F12 review: free text in Settings goes to the agent, but not a retried value


def _message(text: str, message_id: int):
    from types import SimpleNamespace

    return SimpleNamespace(text=text, message_id=message_id)


@pytest.mark.asyncio
async def test_a_retyped_key_after_a_rejection_never_reaches_the_agent(monkeypatch):
    state = _state()
    state.enter = AsyncMock()
    user = _user("wakatime_key")
    dispatcher = AsyncMock()
    monkeypatch.setenv("INTERLOCUTOR_THREAD_MODE", "1")
    bad_key = "waka_0123456789abcdef-typo"

    with patch("states.common.settings.update_intern", new=AsyncMock()), \
         patch("clients.wakatime.wakatime_client.validate_key", new=AsyncMock(return_value=None)), \
         patch("handlers.get_dispatcher", return_value=dispatcher):
        await state.handle(user, _message(bad_key, 1))   # rejected
        # Retyped once, after a question, retyped again: none of it reaches the agent, and each
        # time the person is told the input was cancelled.
        for message_id, text in enumerate([bad_key, "почему?", bad_key], start=2):
            await state.handle(user, _message(text, message_id))
        dispatcher.go_to.assert_not_awaited()
        assert state.enter.await_count == 3
        assert "Ввод отменён" in state.send.await_args.args[1]

        await state.exit(user)  # «Назад»: leaving Settings ends the rejection
        await state.handle(user, _message("который час?", 9))
        assert dispatcher.go_to.await_args.args[1] == "common.consultation"
        assert dispatcher.go_to.await_args.kwargs["context"]["question"] == "который час?"


@pytest.mark.asyncio
async def test_a_new_input_request_ends_the_rejection():
    state = _state()
    user = _user("wakatime_key")
    with patch("states.common.settings.update_intern", new=AsyncMock()):
        await state._reject_text_input(user, "settings.waka_invalid_key")
        await state._set_waiting(user, None)  # a menu redraw keeps it
        assert user["current_context"]["settings_rejected_input"] == "wakatime_key"
        await state._set_waiting(user, "schedule_feed")  # a new input starts afresh
    assert "settings_rejected_input" not in user["current_context"]


@pytest.mark.asyncio
async def test_a_retyped_zone_after_an_invalid_one_stays_in_settings(monkeypatch):
    import importlib

    gw = importlib.import_module("clients.gateway_mcp")  # the package re-exports the client object
    from states.common import time_zone_settings as tz_screen

    state = _state()
    state.enter = AsyncMock()
    user = _user(tz_screen.WAITING_FIELD)
    dispatcher = AsyncMock()
    gateway = AsyncMock()
    gateway.set_person_time_zone.return_value = gw.TIME_ZONE_INVALID
    monkeypatch.setenv("INTERLOCUTOR_THREAD_MODE", "1")

    with patch("states.common.settings.update_intern", new=AsyncMock()), \
         patch("clients.gateway_mcp.gateway_mcp", gateway), \
         patch("db.queries.events.log_event", new=AsyncMock()), \
         patch("handlers.get_dispatcher", return_value=dispatcher):
        await state.handle(user, _message("Mars/Olympus", 1))
        await state.handle(user, _message("Asia/Yerevan", 2))
        await state.handle(user, _message("Asia/Yerevan", 3))
    dispatcher.go_to.assert_not_awaited()
    assert user["current_context"]["settings_rejected_input"] == "time_zone"


@pytest.mark.asyncio
async def test_a_saved_zone_keeps_an_earlier_rejection():
    """Key rejected, zone picked by button, key pasted: the key must still not reach the agent."""
    import importlib

    gw = importlib.import_module("clients.gateway_mcp")  # the package re-exports the client object
    state = _state()
    state.enter = AsyncMock()
    user = _user("wakatime_key")
    gateway = AsyncMock()
    gateway.set_person_time_zone.return_value = gw.TIME_ZONE_SAVED
    with patch("states.common.settings.update_intern", new=AsyncMock()), \
         patch("clients.gateway_mcp.gateway_mcp", gateway), \
         patch("db.queries.events.log_event", new=AsyncMock()):
        await state._reject_text_input(user, "settings.waka_invalid_key")
        await state._save_time_zone(user, "Asia/Yerevan")
    assert user["current_context"]["settings_rejected_input"] == "wakatime_key"


@pytest.mark.asyncio
async def test_a_mistyped_zone_then_a_saved_one_lets_questions_through(monkeypatch):
    """The live-check flow with a typo first: zone rejected, zone picked, «который час?»."""
    import importlib

    gw = importlib.import_module("clients.gateway_mcp")  # the package re-exports the client object
    from states.common import time_zone_settings as tz_screen

    state = _state()
    state.enter = AsyncMock()
    user = _user(tz_screen.WAITING_FIELD)
    dispatcher = AsyncMock()
    gateway = AsyncMock()
    gateway.set_person_time_zone.side_effect = [gw.TIME_ZONE_INVALID, gw.TIME_ZONE_SAVED]
    monkeypatch.setenv("INTERLOCUTOR_THREAD_MODE", "1")
    with patch("states.common.settings.update_intern", new=AsyncMock()), \
         patch("clients.gateway_mcp.gateway_mcp", gateway), \
         patch("db.queries.events.log_event", new=AsyncMock()), \
         patch("handlers.get_dispatcher", return_value=dispatcher):
        await state.handle(user, _message("Mars/Olympus", 1))  # rejected
        await state._save_time_zone(user, "Asia/Yerevan")      # picked by button
        await state.handle(user, _message("который час?", 2))
    assert dispatcher.go_to.await_args.args[1] == "common.consultation"
    assert "settings_rejected_input" not in user["current_context"]


@pytest.mark.asyncio
async def test_entering_settings_again_drops_a_leftover_rejection():
    """The scheduler's unstick moves an idle person out of Settings without exit(); the
    rejection must not swallow questions on the next visit, while an in-state redraw keeps it."""
    state = _state()
    user = _user("wakatime_key")
    with patch("states.common.settings.update_intern", new=AsyncMock()), \
         patch("states.common.settings.get_intern", new=AsyncMock(return_value=None)):
        await state._reject_text_input(user, "settings.waka_invalid_key")
        await state.enter(user)  # redraw inside Settings
        assert user["current_context"]["settings_rejected_input"] == "wakatime_key"
        await state.enter(user, {})  # the state machine entering Settings anew
    assert "settings_rejected_input" not in user["current_context"]
