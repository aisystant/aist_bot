"""Move an account to another Telegram on the old Telegram's «yes» (WP-554 F17, LINK_TRANSFER_ENABLED).

An Ory login in T2 for an account held by T1 does not fail: T1 is asked to confirm. «Да» moves the
account (db.queries.link_transfer.perform_transfer), «Нет» or 24 hours without an answer leave it in T1.
The buttons carry only the request id; the press is accepted only from the holder (from_chat).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from config import MOSCOW_TZ
from db.queries import link_transfer
from db.queries.link_transfer import DECISION_EXPIRED, DECISION_NO, DECISION_YES, TransferRequest

logger = logging.getLogger(__name__)

link_transfer_router = Router(name="link_transfer")

CALLBACK_YES = "lt:y:"
CALLBACK_NO = "lt:n:"

NOT_CONFIRMED_TEXT = (
    "Перенос не подтверждён. Если запрос отправлял не ты — смени пароль аккаунта. "
    "Если доступа к старому Telegram нет — напиши в поддержку (укажи почту аккаунта и время попытки)"
)


def requested_text(account: str) -> str:
    return f"Аккаунт {account} привязан к другому Telegram. Я отправил туда запрос на перенос."


def question_text(account: str, created_at: datetime) -> str:
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    login_time = created_at.astimezone(MOSCOW_TZ).strftime("%H:%M")
    return (
        f"Кто-то вошёл в аккаунт {account} и просит перенести его в другой Telegram "
        f"(время входа: {login_time} МСК). Подтверждай, только если это ты сам только что вошёл "
        "на другом устройстве."
    )


def question_keyboard(request_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Да, перенести", callback_data=f"{CALLBACK_YES}{request_id}"),
        InlineKeyboardButton(text="Нет", callback_data=f"{CALLBACK_NO}{request_id}"),
    ]])


async def _account_label(account_id: str) -> str:
    from helpers.dual_write import get_email_from_ory_id

    email = await get_email_from_ory_id(account_id)
    return email or account_id[:8]


async def _send(bot, chat_id: int, text: str, reply_markup=None) -> bool:
    try:
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
        return True
    except Exception as exc:
        logger.warning("[LinkTransfer] message not delivered (%s)", type(exc).__name__)
        return False


async def request_transfer(bot, account_id: str, from_chat: int, to_chat: int) -> str:
    """Open a request and ask the holder. Returns the text for the new Telegram (also sent there)."""
    account = await _account_label(account_id)
    request = await link_transfer.create_request(account_id, from_chat, to_chat)
    logger.info("[LinkTransfer] request opened id=%s", request.id)
    asked = bot is not None and await _send(
        bot, from_chat, question_text(account, request.created_at), question_keyboard(request.id)
    )
    if not asked:
        # The holder cannot be asked (blocked the bot, Telegram down): do not keep T2 waiting a day.
        await link_transfer.close_request(request.id, DECISION_EXPIRED)
        text = NOT_CONFIRMED_TEXT
    else:
        text = requested_text(account)
    if bot is not None:
        await _send(bot, to_chat, text)
    return text


async def _decided(callback: CallbackQuery, prefix: str, decision: str) -> Optional[TransferRequest]:
    request_id = callback.data[len(prefix):]
    request = await link_transfer.decide(request_id, callback.from_user.id, decision)
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception as exc:
        logger.debug("[LinkTransfer] buttons not removed (%s)", type(exc).__name__)
    if request is None:
        await callback.answer()
        await callback.message.answer("Этот запрос на перенос уже не действует.")
    return request


@link_transfer_router.callback_query(F.data.startswith(CALLBACK_YES))
async def on_transfer_yes(callback: CallbackQuery):
    logger.info("[LinkTransfer] holder confirmed")
    request = await _decided(callback, CALLBACK_YES, DECISION_YES)
    if request is None:
        return
    await callback.answer()
    account = await _account_label(request.account_id)
    from helpers.dual_write import get_email_from_ory_id

    try:
        await link_transfer.perform_transfer(request, await get_email_from_ory_id(request.account_id))
    except Exception as exc:
        logger.error("[LinkTransfer] transfer failed (%s)", type(exc).__name__)
        await callback.message.answer(
            "Не получилось перенести аккаунт. Пусть на новом устройстве войдут в аккаунт ещё раз."
        )
        await _send(callback.bot, request.to_chat, "Перенос не получился. Войди в аккаунт ещё раз, чтобы отправить новый запрос.")
        return
    await _send(callback.bot, request.to_chat, f"Готово! Аккаунт {account} теперь привязан к этому Telegram")
    await callback.message.answer(f"Аккаунт {account} перенесён в другой Telegram")


@link_transfer_router.callback_query(F.data.startswith(CALLBACK_NO))
async def on_transfer_no(callback: CallbackQuery):
    logger.info("[LinkTransfer] holder declined")
    request = await _decided(callback, CALLBACK_NO, DECISION_NO)
    if request is None:
        return
    await callback.answer()
    await _send(callback.bot, request.to_chat, NOT_CONFIRMED_TEXT)
    await callback.message.answer(
        "Перенос отменён, аккаунт остаётся здесь. Если в аккаунт входил не ты — смени пароль аккаунта."
    )


async def notify_expired(bot) -> int:
    """Scheduler job: close requests older than 24 h and tell the asking Telegram. No-op with the flag off."""
    if not link_transfer.transfer_enabled():
        return 0
    expired = await link_transfer.expire_due()  # recorded before sending (log-before-send)
    for request in expired:
        await _send(bot, request.to_chat, NOT_CONFIRMED_TEXT)
    return len(expired)
