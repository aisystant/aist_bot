"""
Стейт: Планы (интеграция со Стратегом).

Хаб для просмотра плана дня, плана недели и итогов недели из репозитория стратега.
План берётся через платформу (шлюз), это делает helpers/plan_view.py (WP-262 Ф4).

Вход: по кнопке «Планы» из меню или через callback "service:plans"
Выход: back → mode_select
"""

import logging
from typing import Optional

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

from states.base import BaseState
from helpers.plan_view import PLAN_DAY, PLAN_REPORT, PLAN_WEEK, plan_view
from helpers.telegram_format import balance_html, format_strategy_content, html_to_plain, is_entity_parse_error
from helpers.message_split import truncate_safe
from i18n import t

logger = logging.getLogger(__name__)


class PlansState(BaseState):
    """
    Стейт планов — хаб с 3 кнопками.

    Показывает меню → по клику загружает план через helpers/plan_view.py.
    """

    name = "common.plans"
    display_name = {
        "ru": "Планы",
        "en": "Plans",
        "es": "Planes",
        "fr": "Plans"
    }
    allow_global = []
    callback_prefixes = ("plans_",)

    def _get_lang(self, user) -> str:
        if isinstance(user, dict):
            return user.get('language', 'ru')
        return getattr(user, 'language', 'ru') or 'ru'

    def _get_chat_id(self, user) -> int:
        if isinstance(user, dict):
            return user.get('chat_id')
        return getattr(user, 'chat_id', None)

    def _truncate(self, text: str) -> str:
        return truncate_safe(text)

    def _format_content(self, content: str) -> str:
        return format_strategy_content(content)

    async def enter(self, user, context: dict = None) -> None:
        """Показываем хаб планов с 3 кнопками."""
        lang = self._get_lang(user)

        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t('plans.day_plan', lang),
                    callback_data="plans_day",
                ),
                InlineKeyboardButton(
                    text=t('plans.week_plan', lang),
                    callback_data="plans_rp",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t('plans.week_report', lang),
                    callback_data="plans_report",
                ),
                InlineKeyboardButton(
                    text=t('buttons.back', lang),
                    callback_data="plans_back",
                ),
            ],
        ])

        await self.send(user, t('plans.title', lang), reply_markup=keyboard)

    async def handle(self, user, message: Message) -> Optional[str]:
        """Текст в стейте → показываем хаб заново."""
        await self.enter(user)
        return None

    async def handle_callback(self, user, callback: CallbackQuery) -> Optional[str]:
        """Обрабатываем нажатия inline-кнопок."""
        data = callback.data
        await callback.answer()

        if data == "plans_back":
            return "back"

        if data == "plans_back_to_hub":
            await self.enter(user)
            return None

        if data in ("plans_day", "plans_rp", "plans_report"):
            return await self._show_content(user, callback, data)

        return None

    async def _show_content(self, user, callback: CallbackQuery, action: str) -> Optional[str]:
        """Загружает и показывает план (helpers/plan_view.py решает, откуда)."""
        chat_id = self._get_chat_id(user)
        lang = self._get_lang(user)
        kind = {"plans_day": PLAN_DAY, "plans_rp": PLAN_WEEK, "plans_report": PLAN_REPORT}[action]
        view = await plan_view(chat_id, kind, lang)

        # Кнопки: два других плана + назад
        all_actions = {
            "plans_day": ("plans.day_plan", "plans_day"),
            "plans_rp": ("plans.week_plan", "plans_rp"),
            "plans_report": ("plans.week_report", "plans_report"),
        }
        nav_buttons = []
        for key, (label_key, cb_data) in all_actions.items():
            if key != action:
                nav_buttons.append([InlineKeyboardButton(
                    text=t(label_key, lang), callback_data=cb_data,
                )])
        nav_buttons.append([InlineKeyboardButton(
            text=t('buttons.back', lang), callback_data="plans_back_to_hub",
        )])
        keyboard = InlineKeyboardMarkup(inline_keyboard=nav_buttons)

        if view.content is None:
            text = view.message
            if view.monday:
                text += "\n\n" + t('plans.not_found_day_monday', lang)
            await self._send_html(user, text, kind, reply_markup=keyboard)
            return None

        text = self._format_content(view.content)
        if view.note:
            text = f"<i>{view.note}</i>\n\n{text}"

        # text уже HTML (из format_strategy_content) — только делим, не конвертируем
        from helpers.message_split import split_message_safe
        parts = split_message_safe(balance_html(text))
        for i, part in enumerate(parts):
            rm = keyboard if i == len(parts) - 1 else None
            await self._send_html(user, part, kind, reply_markup=rm)
        return None

    async def _send_html(self, user, text: str, kind: str, **kwargs) -> None:
        """Send Telegram HTML; if Telegram cannot parse its markup, send the same text as plain text."""
        try:
            await self.send(user, text, parse_mode="HTML", **kwargs)
        except TelegramBadRequest as e:
            if not is_entity_parse_error(e.message):
                raise
            logger.warning(f"[plan_view] HTML refused, resent as plain text: kind={kind} len={len(text)} error={e.message}")
            await self.send(user, html_to_plain(text), parse_mode=None, **kwargs)
