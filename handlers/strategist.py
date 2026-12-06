"""
Хендлеры стратега — команды для просмотра планов и отчётов.

/rp     — текущий WeekPlan (рабочие продукты на неделю)
/plan   — DayPlan на сегодня
/report — итоги недели (последний WeekReport)

План берётся через платформу (шлюз), это делает helpers/plan_view.py (WP-262 Ф4).
"""

from aiogram import Router, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

from config import get_logger
from db.queries import get_intern
from helpers.plan_view import PLAN_DAY, PLAN_REPORT, PLAN_WEEK, plan_view
from helpers.telegram_format import balance_html, format_strategy_content, html_to_plain, is_entity_parse_error
from helpers.message_split import truncate_safe
from i18n import t

logger = get_logger(__name__)

strategist_router = Router(name="strategist")

# Навигация между планами (для strat_* callbacks из уведомлений)
_STRAT_NAV = {
    "strat_plan": [
        ("plans.week_plan", "strat_rp"),
        ("plans.week_report", "strat_report"),
    ],
    "strat_rp": [
        ("plans.day_plan", "strat_plan"),
        ("plans.week_report", "strat_report"),
    ],
    "strat_report": [
        ("plans.day_plan", "strat_plan"),
        ("plans.week_plan", "strat_rp"),
    ],
}


def _nav_keyboard(current: str, lang: str) -> InlineKeyboardMarkup:
    """Кнопки навигации: два других плана."""
    buttons = []
    for label_key, cb_data in _STRAT_NAV.get(current, []):
        buttons.append([InlineKeyboardButton(text=t(label_key, lang), callback_data=cb_data)])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _lang(intern) -> str:
    if not intern:
        return 'ru'
    return intern.get('language', 'ru') or 'ru'


def _truncate(text: str, lang: str = 'ru') -> str:
    return truncate_safe(text, suffix=f"\n\n{t('strategist.truncated', lang)}")


def _format(content: str, lang: str = 'ru', note: str = None) -> str:
    """Plan as Telegram HTML; the note (already escaped) goes first and is counted in the limit."""
    text = format_strategy_content(content)
    if note:
        text = f"<i>{note}</i>\n\n{text}"
    return _truncate(balance_html(text), lang)


async def _answer_html(message: Message, text: str, kind: str, **kwargs) -> None:
    """Send Telegram HTML; if Telegram cannot parse its markup, send the same text as plain text."""
    try:
        await message.answer(text, parse_mode="HTML", **kwargs)
    except TelegramBadRequest as e:
        if not is_entity_parse_error(e.message):
            raise
        logger.warning(f"[plan_view] HTML refused, resent as plain text: kind={kind} len={len(text)} error={e.message}")
        await message.answer(html_to_plain(text), parse_mode=None, **kwargs)


async def _answer_plan(message: Message, chat_id: int, kind: str, lang: str,
                       nav: InlineKeyboardMarkup = None) -> None:
    """Отправляет план вида kind (или объяснение, почему его нет) в чат сообщения."""
    view = await plan_view(chat_id, kind, lang)
    if view.content is None:
        text = view.message
        if view.monday:
            text += "\n\n" + t('plans.not_found_day_monday', lang)
        await _answer_html(message, text, kind, reply_markup=nav)
        return
    text = _format(view.content, lang, view.note)
    await _answer_html(message, text, kind, disable_web_page_preview=True, reply_markup=nav)


async def _command_plan(message: Message, kind: str) -> None:
    intern = await get_intern(message.chat.id)
    await _answer_plan(message, message.chat.id, kind, _lang(intern))


async def _callback_plan(callback: CallbackQuery, kind: str, current: str) -> None:
    intern = await get_intern(callback.from_user.id)
    lang = _lang(intern)
    await callback.answer()
    await _answer_plan(callback.message, callback.from_user.id, kind, lang, _nav_keyboard(current, lang))


@strategist_router.message(F.text == "/rp")
async def cmd_rp(message: Message):
    await _command_plan(message, PLAN_WEEK)


@strategist_router.message(F.text == "/plan")
async def cmd_plan(message: Message):
    await _command_plan(message, PLAN_DAY)


@strategist_router.message(F.text == "/report")
async def cmd_report(message: Message):
    await _command_plan(message, PLAN_REPORT)


# --- Callback-кнопки из уведомлений стратега ---

@strategist_router.callback_query(F.data == "strat_plan")
async def callback_strat_plan(callback: CallbackQuery):
    await _callback_plan(callback, PLAN_DAY, "strat_plan")


@strategist_router.callback_query(F.data == "strat_rp")
async def callback_strat_rp(callback: CallbackQuery):
    await _callback_plan(callback, PLAN_WEEK, "strat_rp")


@strategist_router.callback_query(F.data == "strat_report")
async def callback_strat_report(callback: CallbackQuery):
    await _callback_plan(callback, PLAN_REPORT, "strat_report")


@strategist_router.callback_query(F.data == "strat_day_close")
async def callback_strat_day_close(callback: CallbackQuery):
    intern = await get_intern(callback.from_user.id)
    lang = _lang(intern)
    await callback.answer()
    await callback.message.answer(
        f"{t('strategist.day_close_instruction', lang)}\n\n"
        "<code>~/IWE/DS-strategist-agent/scripts/strategist.sh day-close</code>\n\n"
        f"{t('strategist.day_close_notification', lang)}",
        parse_mode="HTML",
    )


# --- Выбор strategy_repo ---

@strategist_router.callback_query(F.data == "strategy_select_repo")
async def callback_strategy_select_repo(callback: CallbackQuery):
    from clients.github_oauth import github_oauth
    telegram_user_id = callback.from_user.id
    intern = await get_intern(telegram_user_id)
    lang = _lang(intern)

    if not await github_oauth.is_connected(telegram_user_id):
        await callback.answer(t('strategist.not_connected_alert', lang), show_alert=True)
        return

    await callback.answer()

    repos = await github_oauth.get_repos(telegram_user_id, limit=20)
    if not repos:
        await callback.message.answer(t('strategist.repos_error', lang))
        return

    buttons = []
    for repo in repos:
        buttons.append([InlineKeyboardButton(
            text=repo["name"],
            callback_data=f"strategy_repo:{repo['full_name']}",
        )])

    keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)
    await callback.message.answer(t('strategist.select_repo_title', lang), reply_markup=keyboard)


@strategist_router.callback_query(F.data.startswith("strategy_repo:"))
async def callback_strategy_repo_selected(callback: CallbackQuery):
    from clients.github_oauth import github_oauth
    telegram_user_id = callback.from_user.id
    intern = await get_intern(telegram_user_id)
    lang = _lang(intern)
    repo_full_name = callback.data.split(":", 1)[1]

    await github_oauth.set_strategy_repo(telegram_user_id, repo_full_name)
    await callback.answer(t('strategist.repo_selected', lang), show_alert=True)

    await callback.message.edit_text(
        f"<b>{t('strategist.repo_configured', lang)}</b>\n\n"
        f"{t('github.repo_label', lang)}: <code>{repo_full_name}</code>\n\n"
        f"{t('strategist.available_commands', lang)}",
        parse_mode="HTML",
    )
