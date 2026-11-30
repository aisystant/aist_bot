"""WP-262 wave 0b: an old mode_* button pressed on the state-machine path gets an answer.

Before: engines/integration.py did not mount the legacy mode_router (USE_STATE_MACHINE=true) and
handlers/fallback.py skips the mode_ prefix, so the press had no handler and Telegram kept the
spinner. These tests go through a real aiogram Dispatcher with setup_routers() as bot.py calls it.
"""

import os
import sys
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000000:AAFakeTokenForTests")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-fake-test-key")
os.environ.setdefault("DATABASE_URL", "postgresql://fake:fake@localhost:5432/fake")
os.environ.setdefault("DEVELOPER_CHAT_ID", "123456")

from aiogram import Bot, Dispatcher, Router  # noqa: E402
from aiogram.filters import Command  # noqa: E402
from aiogram.fsm.state import State, StatesGroup  # noqa: E402
from aiogram.methods import AnswerCallbackQuery  # noqa: E402
from aiogram.types import CallbackQuery, Chat, Message, Update, User  # noqa: E402

from engines import integration  # noqa: E402
from handlers.fallback import _is_main_router_callback  # noqa: E402
from handlers.stale_mode_buttons import STALE_MODE_BUTTONS  # noqa: E402
from i18n import t  # noqa: E402

NOW = datetime(2026, 11, 30, 12, 0, 0)
USER = User(id=7, is_bot=False, first_name="t", language_code="ru")
CHAT = Chat(id=7, type="private")
OUTDATED = t("fsm.mode_button_outdated", "ru")


class Editing(StatesGroup):
    choosing_field = State()


_built: list[Dispatcher] = []


@pytest.fixture(autouse=True)
def detach_module_routers():
    """The engine routers are module singletons; aiogram attaches a router to one parent only."""
    yield
    for dp in _built:
        for router in dp.sub_routers:
            router._parent_router = None
    _built.clear()


def build_dispatcher(use_state_machine: bool) -> tuple[Dispatcher, list[str]]:
    """setup_routers() first (as bot.py does), then a state-bound router and a catch-all after it."""
    dp = Dispatcher()
    _built.append(dp)
    calls: list[str] = []
    later = Router(name="later")

    @later.callback_query(Editing.choosing_field)
    async def state_bound(callback: CallbackQuery) -> None:
        calls.append("state_bound")

    @later.callback_query()
    async def catch_all(callback: CallbackQuery) -> None:
        calls.append("catch_all")

    @later.message(Command("mode"))
    async def mode_command(message: Message) -> None:
        calls.append("/mode")

    with patch.object(integration, "USE_STATE_MACHINE", use_state_machine):
        integration.setup_routers(dp)
    dp.include_router(later)
    return dp, calls


def press(data: str, update_id: int = 1) -> Update:
    message = Message(message_id=1, date=NOW, chat=CHAT, from_user=USER, text="old menu")
    callback = CallbackQuery(id=str(update_id), from_user=USER, chat_instance="c", message=message, data=data)
    return Update(update_id=update_id, callback_query=callback)


async def feed(dp: Dispatcher, update: Update, state=None):
    """Feed one update; returns the Bot API calls the handlers made and the FSM state afterwards."""
    bot = Bot(token="000000000:AAFakeTokenForTests")
    sent = AsyncMock(return_value=True)
    try:
        context = dp.fsm.get_context(bot, chat_id=CHAT.id, user_id=USER.id)
        await context.set_state(state)
        with patch.object(Bot, "__call__", sent):
            await dp.feed_update(bot, update)
        return [c.args[0] for c in sent.await_args_list], await context.get_state()
    finally:
        await bot.session.close()


@pytest.mark.parametrize("data", sorted(STALE_MODE_BUTTONS))
async def test_old_mode_button_is_answered_as_outdated(data):
    dp, calls = build_dispatcher(use_state_machine=True)

    sent, state = await feed(dp, press(data))

    assert [type(m) for m in sent] == [AnswerCallbackQuery]
    assert sent[0].text == OUTDATED and "/mode" in OUTDATED
    assert calls == []  # nothing else ran
    assert state is None


async def test_old_mode_button_is_answered_during_an_fsm_state_and_keeps_it():
    dp, calls = build_dispatcher(use_state_machine=True)

    sent, state = await feed(dp, press("mode_marathon"), state=Editing.choosing_field)

    assert [m.text for m in sent] == [OUTDATED]
    assert calls == []  # the state-bound handler did not take the press first
    assert state == Editing.choosing_field.state  # the state is left exactly as it was


@pytest.mark.parametrize("data", ["marathon_continue", "feed_go_update", "mode_other", "upd_mode"])
async def test_other_buttons_are_not_taken(data):
    dp, calls = build_dispatcher(use_state_machine=True)

    sent, _ = await feed(dp, press(data))

    assert sent == []
    assert calls == ["catch_all"]


async def test_mode_command_still_works():
    dp, calls = build_dispatcher(use_state_machine=True)
    message = Message(message_id=2, date=NOW, chat=CHAT, from_user=USER, text="/mode")

    await feed(dp, Update(update_id=2, message=message))

    assert calls == ["/mode"]


def test_stale_router_replaces_the_legacy_router_and_never_coexists():
    with_sm, _ = build_dispatcher(use_state_machine=True)
    legacy, _ = build_dispatcher(use_state_machine=False)

    with_sm_names = [r.name for r in with_sm.sub_routers]
    legacy_names = [r.name for r in legacy.sub_routers]
    assert with_sm_names[0] == "stale_mode_buttons" and "mode_selector" not in with_sm_names
    assert "mode_selector" in legacy_names and "stale_mode_buttons" not in legacy_names


def test_generic_fallback_still_excludes_the_mode_prefix():
    # The narrow handler answers the press; the fallback keeps its exclusion (legacy router path).
    message = Message(message_id=1, date=NOW, chat=CHAT, from_user=USER, text="x")
    callback = CallbackQuery(id="1", from_user=USER, chat_instance="c", message=message, data="mode_marathon")
    assert _is_main_router_callback(callback) is False
