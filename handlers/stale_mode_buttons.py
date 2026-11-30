"""
Stale mode_* buttons on the state-machine path (WP-262 wave 0b).

The legacy mode picker (engines/mode_selector.py) drew mode_marathon / mode_training /
mode_feed buttons. With USE_STATE_MACHINE=true its router is not mounted
(engines/integration.py), and the generic fallback skips the mode_ prefix
(handlers/fallback.py), so a press on such a button from chat history got no answer and
Telegram kept the spinner. This router only answers "the button is outdated".

Mounted by engines.integration.setup_routers() in place of the legacy mode_router, so the two
never coexist, and before every other router, so a handler bound to an active FSM state
cannot take the press first. It reads no database and never touches the FSM state.
"""

import logging

from aiogram import F, Router
from aiogram.types import CallbackQuery

from db.queries.users import coerce_ui_lang
from i18n import detect_language, t

logger = logging.getLogger(__name__)

STALE_MODE_BUTTONS = frozenset({"mode_marathon", "mode_training", "mode_feed"})

stale_mode_router = Router(name="stale_mode_buttons")


@stale_mode_router.callback_query(F.data.in_(STALE_MODE_BUTTONS))
async def on_stale_mode_button(callback: CallbackQuery) -> None:
    """Answer a press on a legacy mode_* button: it is outdated, use the menu or /mode."""
    logger.info(f"[StaleModeButton] answered {callback.data}")  # no user id in the log
    lang = coerce_ui_lang(detect_language(callback.from_user.language_code))
    await callback.answer(t('fsm.mode_button_outdated', lang))
