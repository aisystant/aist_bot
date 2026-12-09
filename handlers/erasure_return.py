"""WP-554 F17: the answer of a person who erased their data and logged in through Ory again.

The Ory callback (oauth_server.py) asked «return?» and kept the login for 15 minutes in memory
(db.queries.erasure.remember_pending_return). «Yes» lifts both erasure marks and sends a fresh login
link: the next login links the account the usual way, and the LMS loader provisions the person again.
«No» keeps the marks. The pending login is keyed by the person who pressed the button, so the callback
data carries no identifier.
"""

from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from db.queries.erasure import (
    ERASED_RETURN_NO,
    ERASED_RETURN_YES,
    ErasureMarkUnavailable,
    lift_erasure,
    remember_pending_return,
    take_pending_return,
)

logger = logging.getLogger(__name__)

erasure_return_router = Router(name="erasure_return")

RESTORED_NO_LINK_TEXT = "Готово, учётная запись восстановлена. Войдите ещё раз через «Настройки»."
EXPIRED_TEXT = "Время ответа вышло. Чтобы вернуться, войдите ещё раз через «Настройки»."


@erasure_return_router.callback_query(F.data == ERASED_RETURN_YES)
async def cb_erasure_return_yes(callback: CallbackQuery):
    chat_id = callback.from_user.id
    logger.info("[ErasureReturn] return confirmed")
    pending = take_pending_return(chat_id)
    if pending is None:
        await callback.answer()
        await callback.message.answer(EXPIRED_TEXT)
        return
    try:
        await lift_erasure(pending.email, pending.account_id)
    except ErasureMarkUnavailable as exc:
        logger.warning("[ErasureReturn] lift failed: %s", exc)
        remember_pending_return(chat_id, pending.account_id, pending.email)
        await callback.answer("Не получилось. Попробуйте ещё раз через минуту.", show_alert=True)
        return
    await callback.answer()
    from clients.ory_oauth import ory_oauth

    # The marks are already lifted: a failure below only loses the link; «Настройки» still offers the login.
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
        auth_url, _ = await ory_oauth.get_authorization_url(chat_id)
        await callback.message.answer(
            "Готово, учётная запись восстановлена. Войдите ещё раз, чтобы привязать её к боту.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Войти", url=auth_url)]]),
        )
    except Exception as exc:
        logger.warning("[ErasureReturn] login link not sent after the lift: %s", type(exc).__name__)
        await callback.message.answer(RESTORED_NO_LINK_TEXT)


@erasure_return_router.callback_query(F.data == ERASED_RETURN_NO)
async def cb_erasure_return_no(callback: CallbackQuery):
    logger.info("[ErasureReturn] return declined")
    take_pending_return(callback.from_user.id)
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer("Хорошо, учётную запись не восстанавливаем. Ваши данные остаются удалёнными.")
    await callback.answer()
