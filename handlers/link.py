"""
Хэндлер привязки Telegram ↔ аккаунт Aisystant (WP-79, WP-554 F17).

Команды:
- /link — показать привязанный аккаунт или попросить войти (кнопка «🔗 Привязать»)
- callback link_check — то же для старых сообщений с кнопкой «Проверить»
- callback link_other — «Нет, другой аккаунт»: вход без подсказки найденного аккаунта
- /unlink — отвязать аккаунт

WP-554 F17: the account a Telegram belongs to is persona.ory_identity.telegram_id (C). /link never says
"linked" before an Ory login: with C it shows the account in one message, without C it asks to log in
(the LMS lookup may only name the found account, masked, and ask "is it yours?": "yes" opens the login,
"no" asks to log in to another account). Nothing is linked before the login. The login itself (oauth_server)
sends one final "linked" message with the reply keyboard, then consent / next steps when they apply.
"""

import logging
from dataclasses import dataclass

from aiogram import Router, F
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from aiogram.filters import Command

from db.queries import get_intern
from db.queries.aisystant import (
    get_aisystant_id,
    get_lms_account_email,
    remove_aisystant_link,
)
from db.queries.consent import get_consent_grant
from clients.aisystant import aisystant
from helpers.dual_write import resolve_ory_id_from_chat
from i18n import t

logger = logging.getLogger(__name__)

link_router = Router(name="link")

LOGIN_BUTTON_TEXT = "🔑 Войти в Aisystant"
CONFIRM_FOUND_BUTTON_TEXT = "✅ Да, это мой"
OTHER_ACCOUNT_BUTTON_TEXT = "🔄 Нет, другой аккаунт"
OTHER_ACCOUNT_TEXT = (
    "🔑 Войди в свой аккаунт Aisystant: на странице входа введи его почту и пароль. "
    "Если аккаунта ещё нет — там же можно зарегистрироваться."
)
LOGIN_UNAVAILABLE_TEXT = "\n\nВход сейчас недоступен — попробуй /link чуть позже."
CONSENT_OFFER_TEXT = (
    "📊 <b>Хочешь, чтобы платформа считала твою ступень мастерства?</b>\n\n"
    "Для этого нужно одно действие — согласие на трекинг развития."
)


def _unlink_confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🔓 Да, отвязать", callback_data="unlink_confirm"),
            InlineKeyboardButton(text="↩️ Отмена", callback_data="unlink_cancel"),
        ],
    ])


def _lang(intern) -> str:
    if not intern:
        return 'ru'
    return intern.get('language', 'ru') or 'ru'


def mask_email(email: str) -> str:
    """a***@domain: enough to recognise one's own address, not enough to learn someone else's."""
    local, _, domain = email.partition("@")
    if not domain or not local:
        return "***"
    return f"{local[0]}***@{domain}"


async def login_url(chat_id: int) -> str | None:
    """The Ory login link for this chat; None when it cannot be built."""
    from config import ORY_CLIENT_ID

    if not ORY_CLIENT_ID:
        logger.warning("[Link] ORY_CLIENT_ID is empty, no login link (chat=%s)", chat_id)
        return None
    try:
        from clients.ory_oauth import ory_oauth

        auth_url, _state = await ory_oauth.get_authorization_url(chat_id, force_login=True)
    except Exception as exc:
        logger.warning("[Link] login link not built for chat=%s (%s)", chat_id, type(exc).__name__)
        return None
    return auth_url


async def login_keyboard(chat_id: int) -> InlineKeyboardMarkup | None:
    """The Ory login button for this chat; None when the login link cannot be built."""
    url = await login_url(chat_id)
    if not url:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=LOGIN_BUTTON_TEXT, url=url)]])


async def tier_reply_keyboard(bot, chat_id: int, lang: str):
    """Reply keyboard of the person's current tier (also refreshes the menu); None on failure."""
    try:
        from core.tier_detector import detect_ui_tier
        from core.tier_ui import build_reply_keyboard, sync_menu_commands

        tier = await detect_ui_tier(chat_id)
        keyboard = build_reply_keyboard(tier, lang)
        if bot is not None:
            await sync_menu_commands(bot, chat_id, tier, lang)
        return keyboard
    except Exception as exc:
        logger.error("[Link] tier keyboard not built for chat=%s: %s", chat_id, exc, exc_info=True)
        return None


async def _lms_hint(chat_id: int) -> str | None:
    """Look the chat up in the LMS; nothing is written (the login decides the account, a_follows_login).

    Returns the masked e-mail of the found account, "" when found without a known e-mail, None when the
    LMS does not know this Telegram (or is down).
    """
    try:
        aisystant_id = await aisystant.find_user_by_tg(chat_id)
    except Exception as exc:
        logger.error("[Link] find_user_by_tg error for %s: %s", chat_id, exc)
        return None
    if not aisystant_id:
        return None
    email = await get_lms_account_email(aisystant_id)
    return mask_email(email) if email else ""


def _login_text(hint: str | None) -> str:
    if hint:
        return f"🔎 В Aisystant твой Telegram записан за аккаунтом {hint}. Это твой аккаунт?"
    if hint == "":
        return "🔎 В Aisystant есть аккаунт, за которым записан твой Telegram. Это твой аккаунт?"
    return "🔑 Войди в аккаунт Aisystant или зарегистрируйся — так бот узнает, какой аккаунт твой."


def _confirm_found_keyboard(url: str) -> InlineKeyboardMarkup:
    """"Yes" opens the login (the password confirms the account); "no" asks for another account."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=CONFIRM_FOUND_BUTTON_TEXT, url=url)],
        [InlineKeyboardButton(text=OTHER_ACCOUNT_BUTTON_TEXT, callback_data="link_other")],
    ])


@dataclass(frozen=True)
class LinkScreen:
    """linked: the chat is logged in with its account (login proof); text; login button when not linked."""

    linked: bool
    text: str
    login_markup: InlineKeyboardMarkup | None


async def build_link_screen(chat_id: int) -> LinkScreen:
    """The one /link screen. "Linked" only with a login proof; otherwise the login request with a hint.

    A Telegram mapping without a login in this chat (e.g. filled from the LMS link) is not shown as
    linked: the person sees which account was found (masked) and logs in to confirm it.
    """
    from handlers.onboarding import _linked_account_text
    from helpers.dual_write import _ory_cache, get_email_from_ory_id

    _ory_cache.pop(chat_id, None)
    linked_text = await _linked_account_text(chat_id)
    if linked_text:
        return LinkScreen(True, linked_text, None)

    hint = await _lms_hint(chat_id)
    if hint is None:
        account_id = await resolve_ory_id_from_chat(chat_id)
        email = await get_email_from_ory_id(account_id) if account_id else None
        if email:
            hint = mask_email(email)
    url = await login_url(chat_id)
    if not url:
        return LinkScreen(False, _login_text(None) + LOGIN_UNAVAILABLE_TEXT, None)
    if hint is None:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=LOGIN_BUTTON_TEXT, url=url)]])
    else:
        keyboard = _confirm_found_keyboard(url)
    return LinkScreen(False, _login_text(hint), keyboard)


async def send_link_screen(message: Message, chat_id: int, lang: str) -> None:
    """Exactly one message: the linked account (with the reply keyboard) or the login request."""
    screen = await build_link_screen(chat_id)
    if screen.linked:
        keyboard = await tier_reply_keyboard(message.bot, chat_id, lang)
        await message.answer(screen.text, parse_mode="HTML", reply_markup=keyboard)
        return
    await message.answer(screen.text, parse_mode="HTML", reply_markup=screen.login_markup)


@link_router.message(Command("link"))
async def cmd_link(message: Message):
    """Команда /link — привязка аккаунта Aisystant."""
    chat_id = message.chat.id
    intern = await get_intern(chat_id)
    await send_link_screen(message, chat_id, _lang(intern))


@link_router.callback_query(F.data == "link_check")
async def callback_link_check(callback: CallbackQuery):
    """Кнопка «Проверить» из старых сообщений /link: тот же экран, что и /link."""
    chat_id = callback.from_user.id
    intern = await get_intern(chat_id)
    await callback.answer()
    await send_link_screen(callback.message, chat_id, _lang(intern))


@link_router.callback_query(F.data == "link_other")
async def callback_link_other(callback: CallbackQuery):
    """«Нет, другой аккаунт»: the same message turns into a plain login request."""
    chat_id = callback.from_user.id
    await callback.answer()
    keyboard = await login_keyboard(chat_id)
    text = OTHER_ACCOUNT_TEXT if keyboard else OTHER_ACCOUNT_TEXT + LOGIN_UNAVAILABLE_TEXT
    await callback.message.edit_text(text, reply_markup=keyboard)


async def _has_any_link(chat_id: int, intern) -> bool:
    """Any of the three stores (A, B, C) still ties this chat to an account."""
    if intern and intern.get('dt_user_id'):
        return True
    if await resolve_ory_id_from_chat(chat_id):
        return True
    return bool(await get_aisystant_id(chat_id))


@link_router.message(Command("unlink"))
async def cmd_unlink(message: Message):
    """Команда /unlink — отвязать текущий Aisystant аккаунт (для привязки другого)."""
    chat_id = message.chat.id
    intern = await get_intern(chat_id)

    if not await _has_any_link(chat_id, intern):
        await message.answer("Аккаунт Aisystant сейчас не привязан — отвязывать нечего.")
        return

    await message.answer(
        "⚠️ <b>Отвязать аккаунт Aisystant?</b>\n\n"
        "После отвязки платформа не будет связывать твою активность в боте "
        "с текущим аккаунтом. Привязать другой аккаунт можно будет командой "
        "<b>/link</b> сразу после этого.\n\n"
        "Продолжить?",
        parse_mode="HTML",
        reply_markup=_unlink_confirm_keyboard(),
    )


@link_router.callback_query(F.data == "unlink_confirm")
async def callback_unlink_confirm(callback: CallbackQuery):
    chat_id = callback.from_user.id
    try:
        await remove_aisystant_link(chat_id)
    except Exception as e:
        logger.error(f"[Unlink] remove_aisystant_link error for {chat_id}: {e}")
        await callback.answer("Не получилось отвязать. Попробуй ещё раз позже.", show_alert=True)
        return
    await callback.answer("Аккаунт отвязан.")
    await callback.message.edit_text(
        "🔓 <b>Аккаунт Aisystant отвязан.</b>\n\n"
        "Чтобы привязать другой — используй команду <b>/link</b>.",
        parse_mode="HTML",
    )


@link_router.callback_query(F.data == "unlink_cancel")
async def callback_unlink_cancel(callback: CallbackQuery):
    await callback.answer()
    await callback.message.edit_text("Отменено — привязка не изменена.")


async def send_login_success(bot, chat_id: int, account_id: str, display: str, first_link: bool) -> None:
    """After an Ory login: one final "linked" message with the reply keyboard, then what still applies.

    Next steps only for the first link of a person who has not finished onboarding; the consent offer only
    when consent is not granted yet.
    """
    intern = await get_intern(chat_id)
    lang = _lang(intern)
    keyboard = await tier_reply_keyboard(bot, chat_id, lang)
    await bot.send_message(
        chat_id=chat_id,
        text=f"✅ Готово! Привязан аккаунт Aisystant: {display}\nНе твой? /unlink",
        reply_markup=keyboard,
    )
    if first_link and not intern.get('onboarding_completed'):
        next_steps = await _link_next_steps(chat_id, lang)
        if next_steps:
            text, markup = next_steps
            await bot.send_message(chat_id=chat_id, text=text, parse_mode="Markdown", reply_markup=markup)
    try:
        consented = await get_consent_grant(account_id, "data_analysis")
    except Exception as exc:
        logger.warning("[Link] consent check failed for chat=%s (%s)", chat_id, type(exc).__name__)
        consented = False
    if not consented:
        await bot.send_message(
            chat_id=chat_id,
            text=CONSENT_OFFER_TEXT,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="📊 Согласие на трекинг", callback_data="consent_from_onboarding"),
            ]]),
        )


async def lms_link_follows_login(chat_id: int, account_id: str) -> None:
    """After a login: the LMS link (A) follows the login account; a failure keeps A and is logged."""
    from db.queries.login_link import A_SET, a_follows_login

    try:
        outcome, lms_id = await a_follows_login(chat_id, account_id)
    except Exception as exc:
        logger.warning("[Link] LMS link not aligned with the login for chat=%s (%s)", chat_id, type(exc).__name__)
        return
    logger.info("[Link] LMS link after login: %s (chat=%s)", outcome, chat_id)
    if outcome == A_SET:
        await _migrate_workshop_payments(chat_id, lms_id)


async def _migrate_workshop_payments(chat_id: int, aisystant_id: str):
    """При склейке — привязать оплаты семинара к aisystant_id (WP-181)."""
    try:
        from db.queries.workshop import migrate_payments_to_aisystant
        await migrate_payments_to_aisystant(chat_id, aisystant_id)
    except Exception as e:
        logger.error(f"[Link] workshop payment migration error: {e}")


async def _link_next_steps(chat_id: int, lang: str):
    """«Что делать дальше» после первой привязки: (text, keyboard), None on failure."""
    try:
        from core.tier_detector import detect_ui_tier
        from core.tier_config import UITier
        from config import AISYSTANT_BASE_URL

        tier = await detect_ui_tier(chat_id)

        if tier <= UITier.T1:
            text = t('link.next_steps_no_sub', lang)
            buttons = [
                [InlineKeyboardButton(text=t('link.btn_subscribe', lang), callback_data="aisystant_subscribe")],
                [InlineKeyboardButton(text=t('link.btn_connect_ai', lang), callback_data="iwe_connect_start")],
                [InlineKeyboardButton(text=t('link.btn_programs', lang), url=f"{AISYSTANT_BASE_URL}/programs")],
            ]
        else:
            text = t('link.next_steps_with_sub', lang)
            buttons = [
                [InlineKeyboardButton(text=t('link.btn_connect_ai', lang), callback_data="iwe_connect_start")],
                [InlineKeyboardButton(text=t('link.btn_programs', lang), url=f"{AISYSTANT_BASE_URL}/programs")],
            ]
        return text, InlineKeyboardMarkup(inline_keyboard=buttons)
    except Exception as e:
        logger.error(f"[Link] next steps error: {e}")
        return None
