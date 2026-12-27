from __future__ import annotations

"""
Стейт: Статистика и прогресс (/progress).

Хаб с обзорной карточкой + 6 секций (inline-кнопки, edit_text).
Prefetch: enter() загружает ВСЕ данные одним батчем → current_context.
Секции рендерят из кеша — 0 DB-запросов при переключении.

Вход: по команде /progress
Выход: продолжить обучение (marathon/feed), настройки, или _previous
"""

import asyncio
import html
import json
import logging
from datetime import timedelta
from typing import Optional

from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from config import MARATHON_DAYS, Mode
from core.activity_board import apply_ecosystem, apply_totals, last_7_days
from core.learner_stage import load_higher_assigned_stage, stage_text
from core.qualification import qualified_level
from db.queries.cp_assessment import (
    PROGRAM_STAGE_LABELS,
    STAGE_NAMES,
    admission_note,
    describe_bottleneck,
    learner_role_has_no_gaps,
    program_stage_for,
    program_stage_for_stored_stream,
    qualification_programme,
)
from i18n import t
from integrations.telegram.widgets import growth_fields
from states.base import BaseState

logger = logging.getLogger(__name__)

# Optional gateway reads on /progress (WP-417 Ф7): one 5 s attempt plus the wait for a free
# gateway slot; past this the overview is shown with the bot's own data.
OPTIONAL_GATEWAY_READ_SECONDS = 8



def whole_number(value) -> int | None:
    """Points from the cache as an int; None for a missing or unreadable value (old cache, NaN)."""
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def week_days_text(days: int, lang: str) -> str:
    """«3 дня за эту неделю»: active days since Monday with the plural form of the language.

    Russian has three forms (1 день, 2-4 дня, 5+ дней; 11-14 always дней); the other
    interface languages use «one» for exactly 1 and «many» otherwise.
    """
    if lang == "ru":
        if days % 10 == 1 and days % 100 != 11:
            form = "one"
        elif days % 10 in (2, 3, 4) and days % 100 not in (12, 13, 14):
            form = "few"
        else:
            form = "many"
    else:
        form = "one" if days == 1 else "many"
    return t(f"progress.week_days_{form}", lang, n=days)


def overview_week_line(calendar: list[dict], lang: str) -> str | None:
    """Text-card line for the last 7 days by place: same numbers as the widget's 7-days tab."""
    week = last_7_days(calendar)
    if week is None:
        return None
    counts = week["counts"]
    head = f"📍 {t('progress.week_places', lang)}, {week['range']}:"
    if not week["has_places"]:
        return f"{head} {t('progress.place_bot', lang)} {counts['bot']} · IWE, {t('progress.place_club', lang)}, LMS {t('progress.places_unavailable', lang)}"
    return (f"{head} IWE {counts['iwe']} · {t('progress.place_club', lang)} {counts['club']}"
            f" · LMS {counts['lms']} · {t('progress.place_bot', lang)} {counts['bot']}")


def overview_growth_line(cache: dict, lang: str) -> str:
    """Text-card lines for growth: qualification (Работник+) or diagnostic stage, then total points."""
    growth = growth_fields(cache, lang)
    if 'f' in growth:
        line = f"🎓 {t('progress.qualification', lang)}: {growth['f']}"
    elif growth:
        line = f"📈 {t('progress.stage_line', lang)} {growth['g']} — {growth['n']}"
        if 'd' in growth:
            line += f" ({t('progress.assessed_on', lang)} {growth['d']})"
    else:
        line = f"📈 {t('progress.no_stage', lang)}"
    earned = whole_number(cache.get('earned_total'))
    if earned is not None:
        line += f"\n🏅 {t('progress.earned_total', lang)}: {earned}"
    return line

class ProgressState(BaseState):
    """
    Стейт статистики и прогресса.

    enter() загружает все данные в current_context['progress_cache'].
    Секции рендерят из кеша — мгновенное переключение.
    """

    name = "utility.progress"
    display_name = {
        "ru": "Статистика",
        "en": "Progress",
        "es": "Progreso",
        "fr": "Progrès"
    }
    allow_global = ["consultation", "notes"]
    callback_prefixes = ("progress_",)

    def _get_lang(self, user) -> str:
        if isinstance(user, dict):
            return user.get('language', 'ru')
        return getattr(user, 'language', 'ru') or 'ru'

    def _get_chat_id(self, user) -> int:
        if isinstance(user, dict):
            return user.get('chat_id')
        return getattr(user, 'chat_id', None)

    def _get_user_name(self, user) -> str:
        if isinstance(user, dict):
            return user.get('name', '')
        return getattr(user, 'name', '') or ''

    def _get_mode(self, user) -> str:
        if isinstance(user, dict):
            return user.get('mode', Mode.MARATHON)
        return getattr(user, 'mode', Mode.MARATHON) or Mode.MARATHON

    # ─── PREFETCH ─────────────────────────────────────────────

    async def _fetch_points(self, account_id: Optional[str]) -> dict:
        """Баланс и всего начисленных баллов из rewards.point_balances одним запросом. Read-only.

        account_id = intern['dt_user_id'] (Ory UUID, хранится в public.users).
        Возвращает {'points', 'earned_total'}; значения None, если нет dt_user_id,
        нет начислений или чтение упало (ошибка пишется в журнал).
        """
        empty = {'points': None, 'earned_total': None}
        if not account_id:
            return empty
        try:
            from db.queries.rewards import get_point_totals
            return await get_point_totals(account_id) or empty
        except Exception as e:
            logger.error(f"[Progress] _fetch_points error: {e}")
            return empty

    async def _fetch_ecosystem_days(self, chat_id: int, account_id: Optional[str],
                                    weeks: int = 4) -> Optional[list]:
        """Дни активности по местам (IWE, клуб, LMS, бот) из журнала платформы (WP-417 Ф7).

        Тот же период, что у календаря бота (сегодня по Москве и 4 недели назад). Без привязанного
        аккаунта платформы (account_id = intern['dt_user_id']) шлюз не вызывается: токена всё равно
        нет. Шлюз сам проверяет подписку; любой отказ или сбой возвращает None, и табло остаётся
        на данных бота.
        """
        if not account_id:
            return None
        from clients.gateway_mcp import gateway_mcp
        from db.queries.users import moscow_today

        today = moscow_today()
        try:
            answer = await asyncio.wait_for(
                gateway_mcp.dt_read_activity(
                    chat_id, (today - timedelta(weeks=weeks)).isoformat(), today.isoformat()
                ),
                OPTIONAL_GATEWAY_READ_SECONDS,
            )
        except Exception as e:
            logger.warning(f"[Progress] ecosystem activity failed for chat {chat_id}: {e!r}")
            return None
        return answer["days"] if answer else None

    async def _fetch_activity_totals(self, chat_id: int, account_id: Optional[str]) -> Optional[dict]:
        """All-time days, streak and record from the Profiler's nightly run (WP-417 Ф7).

        None without a linked platform account (no gateway call at all), when the night run has
        not produced them yet, or when the gateway is slow or down; the overview then keeps the
        bot's own counters.
        """
        if not account_id:
            return None
        from clients.gateway_mcp import gateway_mcp

        try:
            return await asyncio.wait_for(gateway_mcp.dt_read_activity_totals(chat_id),
                                          OPTIONAL_GATEWAY_READ_SECONDS)
        except Exception as e:
            logger.warning(f"[Progress] activity totals failed for chat {chat_id}: {e!r}")
            return None

    async def _fetch_degree(self, chat_id: int, account_id: Optional[str]) -> Optional[dict]:
        """Current qualification from the twin (WP-417 Ф8: stage only inside «Ученик»).

        None without a linked account (no gateway call), when the twin has none, or when the
        gateway is slow or down; the growth line then shows the diagnostic stage.
        """
        if not account_id:
            return None
        from clients.gateway_mcp import gateway_mcp

        try:
            return await asyncio.wait_for(gateway_mcp.dt_read_degree(chat_id), OPTIONAL_GATEWAY_READ_SECONDS)
        except Exception as e:
            logger.warning(f"[Progress] qualification read failed for chat {chat_id}: {e!r}")
            return None

    async def _prefetch(self, chat_id: int) -> dict:
        """Загрузить ВСЕ данные одним батчем (asyncio.gather)."""
        from core.topics import TOPICS, get_display_day, get_marathon_day
        from db.queries import get_intern
        from db.queries.activity import get_activity_calendar, get_activity_stats
        from db.queries.answers import (
            get_theory_count_at_level,
            get_total_stats,
            get_weekly_feed_stats,
            get_weekly_marathon_stats,
            get_work_products_by_day,
        )
        from db.queries.github import get_github_connection
        from db.queries.qa import get_user_qa_stats

        intern = await get_intern(chat_id)
        if not intern:
            return {}

        (
            activity_stats,
            calendar,
            marathon_week,
            feed_week,
            total_stats,
            qa_stats,
            github,
            point_totals,
            ecosystem_days,
            activity_totals,
            degree,
        ) = await asyncio.gather(
            get_activity_stats(chat_id),
            get_activity_calendar(chat_id, weeks=4),
            get_weekly_marathon_stats(chat_id),
            get_weekly_feed_stats(chat_id),
            get_total_stats(chat_id),
            get_user_qa_stats(chat_id),
            get_github_connection(chat_id),
            self._fetch_points(intern.get('dt_user_id')),
            self._fetch_ecosystem_days(chat_id, intern.get('dt_user_id')),
            self._fetch_activity_totals(chat_id, intern.get('dt_user_id')),
            self._fetch_degree(chat_id, intern.get('dt_user_id')),
            return_exceptions=True,
        )

        # Безопасная обработка ошибок
        if isinstance(activity_stats, Exception):
            logger.error(f"[Progress] activity_stats error: {activity_stats}")
            activity_stats = {'total': 0, 'streak': 0, 'longest_streak': 0, 'days_active_this_week': 0}
        if isinstance(calendar, Exception):
            logger.error(f"[Progress] calendar error: {calendar}")
            calendar = []
        if isinstance(marathon_week, Exception):
            logger.error(f"[Progress] marathon_week error: {marathon_week}")
            marathon_week = {'work_products': 0}
        if isinstance(feed_week, Exception):
            logger.error(f"[Progress] feed_week error: {feed_week}")
            feed_week = {'digests': 0, 'fixations': 0}
        if isinstance(total_stats, Exception):
            logger.error(f"[Progress] total_stats error: {total_stats}")
            total_stats = {}
        if isinstance(qa_stats, Exception):
            logger.error(f"[Progress] qa_stats error: {qa_stats}")
            qa_stats = {'total': 0, 'helpful': 0, 'not_helpful': 0, 'this_week': 0, 'top_topics': []}
        if isinstance(github, Exception):
            logger.error(f"[Progress] github error: {github}")
            github = None
        if not isinstance(point_totals, dict):  # gather may hand back a BaseException (cancel)
            logger.error(f"[Progress] point_totals error: {point_totals!r}")
            point_totals = {'points': None, 'earned_total': None}

        # Марафон
        completed_topics = intern.get('completed_topics', [])
        if isinstance(completed_topics, str):
            try:
                completed_topics = json.loads(completed_topics)
            except Exception:
                completed_topics = []

        marathon_day = get_marathon_day(intern)
        display_day = get_display_day(intern)
        days_progress = self._get_days_progress(completed_topics, marathon_day)
        lessons_tasks = self._get_lessons_tasks_progress(completed_topics)

        try:
            wp_by_day = await get_work_products_by_day(chat_id, TOPICS)
        except Exception:
            wp_by_day = {}

        # Лента: темы
        feed_topics = []
        try:
            from engines.feed.engine import FeedEngine
            feed_engine = FeedEngine(chat_id)
            feed_status = await feed_engine.get_status()
            feed_topics = feed_status.get('topics', [])
        except Exception:
            pass

        # Feed weeks count
        feed_weeks_count = 0
        try:
            from db.connection import get_pool
            pool = await get_pool()
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """SELECT COUNT(DISTINCT fw.id) AS cnt
                       FROM public.feed_weeks fw
                       WHERE fw.chat_id = $1
                         AND EXISTS (SELECT 1 FROM public.feed_sessions fs WHERE fs.week_id = fw.id)""",
                    chat_id,
                )
                feed_weeks_count = row['cnt'] if row else 0
        except Exception:
            pass

        # Assessment
        last_assessment = None
        try:
            from db.connection import get_learning_pool
            pool = await get_learning_pool()
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    'SELECT scores, dominant_state, created_at FROM public.assessments WHERE chat_id = $1 ORDER BY created_at DESC LIMIT 1',
                    chat_id,
                )
                if row:
                    last_assessment = {
                        'scores': row['scores'],
                        'dominant_state': row['dominant_state'],
                        'created_at': row['created_at'].strftime('%d.%m.%Y') if row['created_at'] else None,
                    }
        except Exception:
            pass

        # CP-профиль (WP-318 Ф10)
        cp_profile = None
        try:
            account_id = intern.get('dt_user_id')
            if account_id:
                from db.queries.cp_assessment import get_latest_cp_assessment
                cp_profile = await get_latest_cp_assessment(account_id)
        except Exception as e:
            logger.error(f"[Progress] cp_profile error: {e}")

        assessment_date = intern.get('assessment_date')
        if assessment_date and hasattr(assessment_date, 'isoformat'):
            assessment_date = assessment_date.isoformat()

        # Registered date
        reg_date = total_stats.get('registered_at')
        reg_date_str = reg_date.strftime('%d.%m.%Y') if reg_date and hasattr(reg_date, 'strftime') else '—'

        # Calendar → serializable + most active weekday
        cal_data = []
        weekday_counts = {}
        for day in calendar:
            cal_data.append({
                'date': day['date'].isoformat() if hasattr(day['date'], 'isoformat') else str(day['date']),
                'weekday': day['weekday'],
                'active': day['active'],
            })
            if day['active']:
                wd = day['weekday']
                weekday_counts[wd] = weekday_counts.get(wd, 0) + 1
        most_active_wd = max(weekday_counts, key=weekday_counts.get) if weekday_counts else None

        # SOTA.012: вычисляем из answers (Event Sourcing), не из мутируемого счётчика
        complexity_level = intern.get('complexity_level', 1)
        topics_at_level = await get_theory_count_at_level(chat_id, complexity_level)

        cache = {
            'name': self._get_user_name(intern),
            'reg_date': reg_date_str,
            'complexity_level': complexity_level,
            'topics_at_current_complexity': topics_at_level,
            # Activity
            'streak': activity_stats.get('streak', 0),
            'longest_streak': activity_stats.get('longest_streak', 0),
            'active_days_total': activity_stats.get('total', 0),
            'days_active_week': activity_stats.get('days_active_this_week', 0),
            # Rewards (WP-253 Ф9.3 проекция)
            'points_balance': point_totals['points'],
            # Never decreases on bonus redemption; "total points" on the growth tab (WP-417 Ф8)
            'earned_total': point_totals['earned_total'],
            # Calendar
            'calendar': cal_data,
            'most_active_wd': most_active_wd,
            'calendar_active_count': sum(1 for d in calendar if d['active']),
            'calendar_total_days': len(calendar),
            # Marathon
            'marathon_day': marathon_day,
            'display_day': display_day,
            'marathon_total': MARATHON_DAYS,
            'done_count': len(completed_topics) if completed_topics else 0,
            'lessons': lessons_tasks['lessons'],
            'tasks': lessons_tasks['tasks'],
            'wp_total': total_stats.get('total_work_products', 0),
            'wp_week': marathon_week.get('work_products', 0),
            'days_progress': days_progress,
            'wp_by_day': {str(k): v for k, v in wp_by_day.items()},
            'lag': marathon_day - sum(1 for d in days_progress if d['status'] == 'completed'),
            # Feed
            'feed_topics': feed_topics,
            'feed_digests_total': total_stats.get('total_digests', 0),
            'feed_fixations_total': total_stats.get('total_fixations', 0),
            'feed_digests_week': feed_week.get('digests', 0),
            'feed_fixations_week': feed_week.get('fixations', 0),
            'feed_weeks_count': feed_weeks_count,
            # QA
            'qa': qa_stats,
            # Assessment
            'assessment_state': intern.get('assessment_state', '') or '',
            'assessment_date': assessment_date,
            'last_assessment': last_assessment,
            # CP-профиль (WP-318 Ф10)
            'cp_profile': cp_profile,
            # Qualification from the twin; a stage is shown only below «Работник» (WP-417 Ф8)
            'degree': degree if isinstance(degree, dict) else None,
            # GitHub
            'github': {
                'connected': github is not None,
                'username': github.get('github_username', '') if github else '',
                'repo': github.get('target_repo', '') if github else '',
                'notes_path': github.get('notes_path', '') if github else '',
            },
        }
        # WP-417 Ф7: places other than the bot (IWE, club, LMS) mark days too; None/Exception = bot-only
        if isinstance(ecosystem_days, list):
            apply_ecosystem(cache, ecosystem_days)
        # Nightly all-time totals after the calendar, so today's activity is already marked
        if isinstance(activity_totals, dict):
            try:
                apply_totals(cache, activity_totals)
            except (KeyError, TypeError, ValueError) as e:
                logger.warning(f"[Progress] malformed activity totals for chat {chat_id}: {e!r}")
        return cache

    # ─── ENTER ────────────────────────────────────────────────

    async def enter(self, user, context: dict = None) -> None:
        """Обзорная карточка + навигационные кнопки."""
        from db.queries.marathon_newcomer import has_active_marathon_progress
        from db.queries.users import update_intern

        lang = self._get_lang(user)
        chat_id = self._get_chat_id(user)

        # WP-330 B3: guard — если пользователь в активном WP-330 марафоне,
        # SM ProgressState показывает нулевую legacy-статистику. Редиректим.
        # Универсальная проверка: и dict, и object.
        marathon_status = user.get('marathon_status') if isinstance(user, dict) else getattr(user, 'marathon_status', None)
        if marathon_status == 'active':
            if await has_active_marathon_progress(chat_id):
                await self.send(
                    user,
                    "🏃 У тебя активный марафон «Ритмичность».\n\n"
                    "📊 Статистика марафона: /marathon_progress"
                )
                return

        try:
            cache = await self._prefetch(chat_id)
        except Exception as e:
            logger.error(f"[Progress] Prefetch error: {e}")
            import traceback
            logger.error(traceback.format_exc())
            await self.send(user, t('progress.full_report_error', lang))
            return

        # Сохраняем кеш в current_context (мержим, не перезаписываем)
        try:
            existing_ctx = {}
            ctx_raw = user.get('current_context', '{}') if isinstance(user, dict) else getattr(user, 'current_context', '{}')
            if isinstance(ctx_raw, str):
                try:
                    existing_ctx = json.loads(ctx_raw) or {}
                except Exception:
                    existing_ctx = {}
            elif isinstance(ctx_raw, dict):
                existing_ctx = ctx_raw
            existing_ctx['progress_cache'] = cache
            await update_intern(chat_id, current_context=json.dumps(
                existing_ctx, ensure_ascii=False, default=str
            ))
        except Exception as e:
            logger.error(f"[Progress] Cache save error: {e}")

        await self._render_overview(user, cache, lang)

    async def _render_overview(self, user, cache: dict, lang: str, callback: CallbackQuery = None) -> None:
        """Рендер обзорной карточки."""
        name = cache.get('name', '')
        streak = cache.get('streak', 0)
        longest = cache.get('longest_streak', 0)
        total_active = cache.get('active_days_total', 0)
        week_active = cache.get('days_active_week', 0)
        reg_date = cache.get('reg_date', '—')

        points = cache.get('points_balance')

        text = f"<b>{t('progress.title_hub', lang, name=name)}</b>\n\n"
        text += f"🔥 {t('progress.streak_line', lang)}: {streak} {t('progress.days', lang)} | {t('progress.record', lang)}: {longest} {t('progress.days', lang)}\n"
        text += f"📅 {t('progress.activity_line', lang)}: {total_active} {t('progress.total_word', lang)} | {week_days_text(week_active, lang)}\n"
        points = whole_number(points)
        if points is not None:
            text += f"🏆 {t('progress.bonuses', lang)}: {points}\n"
        week_line = overview_week_line(cache.get('calendar') or [], lang)
        if week_line:
            text += week_line + "\n"
        text += overview_growth_line(cache, lang) + "\n"
        text += f"📆 {t('progress.since', lang)}: {reg_date}"

        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text=f"📅 {t('progress.sec_calendar', lang)}", callback_data="progress_calendar"),
                InlineKeyboardButton(text=f"🏃 {t('progress.sec_marathon', lang)}", callback_data="progress_marathon"),
            ],
            [
                InlineKeyboardButton(text=f"📚 {t('progress.sec_feed', lang)}", callback_data="progress_feed"),
                InlineKeyboardButton(text=f"❓ {t('progress.sec_qa', lang)}", callback_data="progress_qa"),
            ],
            [
                InlineKeyboardButton(text=f"🧪 {t('progress.sec_assessment', lang)}", callback_data="progress_assessment"),
                InlineKeyboardButton(text=f"🔗 {t('progress.sec_integrations', lang)}", callback_data="progress_integrations"),
            ],
            [InlineKeyboardButton(text="🔬 Диагностический профиль", callback_data="progress_cp_profile")],
            [InlineKeyboardButton(text=t('buttons.back', lang), callback_data="progress_exit")],
        ])
        # WP-5 Ф72: first entry shows the overview as a Telegram widget;
        # navigation back from sections keeps editing the text card.
        if callback is None and await self._send_overview_widget(user, cache, lang, keyboard):
            return
        await self._show_section(user, text, keyboard, callback)

    async def _send_overview_widget(self, user, cache: dict, lang: str, keyboard: InlineKeyboardMarkup) -> bool:
        """Send the overview as an HTML widget. False → caller sends the text card."""
        from aiogram.exceptions import TelegramAPIError

        from integrations.telegram.widgets import (
            SendWidget,
            build_progress_chat_data,
            load_template,
            progress_widget_enabled,
            widget_breaker,
        )

        if not progress_widget_enabled() or not widget_breaker.allows():
            return False
        chat_id = self._get_chat_id(user)
        try:
            await self.bot(SendWidget(
                chat_id=chat_id,
                html=load_template("progress"),
                caption=t('progress.title_hub', lang, name=cache.get('name', '')),
                chat_data=build_progress_chat_data(cache, lang),
                reply_markup=keyboard,
            ))
        except (TelegramAPIError, OSError, ValueError) as e:
            logger.warning(f"[Progress] widget send failed for chat {chat_id}, falling back to text: {e}")
            if widget_breaker.record_failure(e, chat_id):
                logger.warning(f"[Progress] Telegram keeps refusing widgets: no widget sends for {widget_breaker.PAUSE_S:.0f} s")
            return False
        widget_breaker.record_success()
        logger.info(f"[Progress] widget sent to chat {chat_id}")
        return True

    # ─── DISPLAY HELPER ────────────────────────────────────────

    async def _show_section(self, user, text: str, reply_markup, callback: CallbackQuery = None) -> None:
        """Edit existing message (callback) or send new (enter)."""
        if callback and callback.message:
            try:
                await callback.message.edit_text(text, reply_markup=reply_markup, parse_mode="HTML")
                return
            except Exception as e:
                logger.debug(f"[Progress] edit_text failed, sending new: {e}")
        await self.send(user, text, reply_markup=reply_markup, parse_mode="HTML")

    # ─── SECTIONS ─────────────────────────────────────────────

    def _back_button(self, lang: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"« {t('progress.back_to_overview', lang)}", callback_data="progress_back")]
        ])

    async def _show_calendar(self, user, cache: dict, lang: str, callback: CallbackQuery = None) -> None:
        cal = cache.get('calendar', [])
        active_count = cache.get('calendar_active_count', 0)
        total_days = cache.get('calendar_total_days', 0)
        most_active_wd = cache.get('most_active_wd')

        wd_names = {
            'ru': ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс'],
            'en': ['Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa', 'Su'],
        }
        names = wd_names.get(lang, wd_names['en'])

        text = f"<b>📅 {t('progress.calendar_title', lang)}</b>\n\n"

        # Группировка по неделям
        from datetime import date as dt_date
        weeks = {}
        for day in cal:
            d = dt_date.fromisoformat(day['date'])
            week_start = d - timedelta(days=d.weekday())
            if week_start not in weeks:
                weeks[week_start] = ['⬜'] * 7
            weeks[week_start][d.weekday()] = '🟩' if day['active'] else '⬜'

        text += f"<code>      {' '.join(names)}</code>\n"
        for week_start in sorted(weeks.keys()):
            label = week_start.strftime('%d.%m')
            row = ' '.join(weeks[week_start])
            text += f"<code>{label}</code> {row}\n"

        text += f"\n{t('progress.active_of_total', lang)}: {active_count} / {total_days}"

        if most_active_wd is not None:
            text += f"\n{t('progress.most_active_day', lang)}: {names[most_active_wd]}"

        await self._show_section(user, text, self._back_button(lang), callback)

    async def _show_marathon(self, user, cache: dict, lang: str, callback: CallbackQuery = None) -> None:
        day = cache.get('display_day', cache.get('marathon_day', 1))
        total = cache.get('marathon_total', MARATHON_DAYS)
        lessons = cache.get('lessons', {'completed': 0, 'total': 0})
        tasks = cache.get('tasks', {'completed': 0, 'total': 0})
        wp_total = cache.get('wp_total', 0)
        wp_week = cache.get('wp_week', 0)
        complexity = cache.get('complexity_level', 1)
        topics_at = cache.get('topics_at_current_complexity', 0)
        lag = cache.get('lag', 0)
        days_progress = cache.get('days_progress', [])
        wp_by_day = cache.get('wp_by_day', {})

        text = f"<b>🏃 {t('progress.marathon_title', lang)}</b>\n\n"
        text += f"📈 {t('progress.day', lang, day=day, total=total)}\n"
        text += f"📖 {t('progress.lessons', lang)}: {lessons['completed']}/{lessons['total']}\n"
        text += f"📝 {t('progress.tasks', lang)}: {tasks['completed']}/{tasks['total']}\n"
        text += f"📦 {t('progress.work_products', lang)}: {wp_total} {t('progress.total_word', lang)} ({wp_week} {t('progress.this_week', lang)})\n"
        text += f"🎯 {t('progress.complexity_line', lang)}: {complexity} ({topics_at} {t('progress.topics_at_level', lang)})\n"
        text += f"⏱ {t('progress.lag', lang)}: {lag} {t('progress.days', lang)}\n"

        if days_progress:
            text += f"\n📋 <b>{t('progress.by_days', lang)}:</b>\n"
            for d in days_progress:
                day_num = d['day']
                if day_num > day:
                    break
                wp_count = wp_by_day.get(str(day_num), 0)
                if d['status'] == 'completed':
                    emoji = "✅"
                elif d['status'] == 'in_progress':
                    emoji = "🔄"
                elif d['status'] == 'available':
                    emoji = "📍"
                else:
                    continue
                status_text = f"{d['completed']}/{d['total']}"
                wp_text = f" | {t('progress.wp_short', lang)}: {wp_count}" if wp_count > 0 else ""
                text += f"   {emoji} {t('progress.day_text', lang, day=day_num)}: {status_text}{wp_text}\n"

        await self._show_section(user, text, self._back_button(lang), callback)

    async def _show_feed(self, user, cache: dict, lang: str, callback: CallbackQuery = None) -> None:
        digests_total = cache.get('feed_digests_total', 0)
        fixations_total = cache.get('feed_fixations_total', 0)
        digests_week = cache.get('feed_digests_week', 0)
        fixations_week = cache.get('feed_fixations_week', 0)
        weeks_count = cache.get('feed_weeks_count', 0)
        topics = cache.get('feed_topics', [])

        topics_text = ", ".join(topics) if topics else t('progress.topics_not_selected', lang)

        text = f"<b>📚 {t('progress.feed_title', lang)}</b>\n\n"
        text += f"📖 {t('progress.digests', lang)}: {digests_total} {t('progress.total_word', lang)} ({digests_week} {t('progress.this_week', lang)})\n"
        text += f"✍️ {t('progress.fixations', lang)}: {fixations_total} {t('progress.total_word', lang)} ({fixations_week} {t('progress.this_week', lang)})\n"
        text += f"📅 {t('progress.weeks_completed', lang)}: {weeks_count}\n"
        text += f"🎯 {t('progress.topics', lang)}: {topics_text}"

        await self._show_section(user, text, self._back_button(lang), callback)

    async def _show_qa(self, user, cache: dict, lang: str, callback: CallbackQuery = None) -> None:
        qa = cache.get('qa', {})
        total = qa.get('total', 0)
        helpful = qa.get('helpful', 0)
        not_helpful = qa.get('not_helpful', 0)
        this_week = qa.get('this_week', 0)
        top_topics = qa.get('top_topics', [])

        rated = helpful + not_helpful
        rate_text = f"{helpful}/{rated} ({round(helpful * 100 / rated)}%)" if rated > 0 else "—"

        text = f"<b>❓ {t('progress.qa_title', lang)}</b>\n\n"
        text += f"📊 {t('progress.qa_total', lang)}: {total}\n"
        text += f"📅 {t('progress.this_week', lang)}: {this_week}\n"
        text += f"👍 {t('progress.qa_helpful', lang)}: {rate_text}\n"

        if top_topics:
            text += f"\n{t('progress.qa_top_topics', lang)}:\n"
            for topic in top_topics:
                text += f"• {topic['topic']} ({topic['cnt']})\n"

        await self._show_section(user, text, self._back_button(lang), callback)

    def _translate_state(self, key: str, lang: str) -> str:
        from core.assessment import format_state_label
        return format_state_label(key, lang)

    async def _show_assessment(self, user, cache: dict, lang: str, callback: CallbackQuery = None) -> None:
        last = cache.get('last_assessment')

        text = f"<b>🧪 {t('progress.assessment_title', lang)}</b>\n\n"

        if last:
            dominant = last.get('dominant_state', '—')
            dominant_label = self._translate_state(dominant, lang)

            text += f"📅 {t('progress.last_assessment', lang)}: {last.get('created_at', '—')}\n"
            text += f"🏷 {t('progress.assessment_result', lang)}: {dominant_label}\n"

            scores_raw = last.get('scores', '{}')
            if isinstance(scores_raw, str):
                try:
                    scores = json.loads(scores_raw)
                except Exception:
                    scores = {}
            else:
                scores = scores_raw or {}

            if scores:
                text += f"\n📊 {t('progress.scores', lang)}:\n"
                for key, value in scores.items():
                    label = self._translate_state(key, lang)
                    text += f"• {label}: {value}\n"
        else:
            text += t('progress.no_assessment', lang)

        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"🧪 {t('progress.take_test', lang)}", callback_data="progress_go_assessment")],
            [InlineKeyboardButton(text=f"« {t('progress.back_to_overview', lang)}", callback_data="progress_back")],
        ])
        await self._show_section(user, text, keyboard, callback)

    _CP_STAGE_LABELS = STAGE_NAMES["ru"]

    @staticmethod
    def _programme_stage_line(programme_stage: str, stage, qualified: bool) -> str:
        """Personal Development stage by the admission table, worded as in /diagnose (WP-385 Ф18)."""
        label = PROGRAM_STAGE_LABELS[programme_stage]
        if not qualified:
            note = admission_note(stage)
            return f"📚 Этап программы: <b>{label}</b>\n" + (f"{note}\n" if note else "")
        if stage == 4:
            return f"📚 Можно также пройти (после консультации в IWE или у наставника): <b>{label}</b>\n"
        return f"📚 Рекомендуется также пройти: <b>{label}</b>\n"

    async def _show_cp_profile(self, user, cache: dict, lang: str, callback: CallbackQuery = None) -> None:
        cp = cache.get('cp_profile')
        text = "<b>🔬 Диагностический профиль</b>\n\n"

        if cp:
            _btn_raw = cp.get('bottleneck_slot')
            bottleneck = '' if not _btn_raw or _btn_raw == 'none' else _btn_raw  # WP-370: None/'none' при stage≥4
            # Stored code S1..S4 = stage; shown as the programme stage by the admission table (WP-385 Ф18.2)
            programme_stage = program_stage_for_stored_stream(cp.get('recommended_stream') or '')
            valid_until = cp.get('valid_until') or ''
            valid_str = valid_until[:10] if isinstance(valid_until, str) and valid_until else '—'

            # Stages exist only inside «Ученик»; from «Работник» up — the qualification (WP-417 Ф8)
            qualification = qualified_level(cache.get('degree'))
            stage = cp.get('stage', '—')
            stage_line = f"ступень {stage} — {self._CP_STAGE_LABELS.get(stage, str(stage))}"
            self_assessment_note = ""
            cap_note = "Диагност может поставить максимум 4."
            is_capped = stage == 4 and learner_role_has_no_gaps(stage, cp.get('cp_scores'))
            higher = await load_higher_assigned_stage(self._get_chat_id(user), stage)
            if higher:
                self_assessment_note = (
                    f"По самооценке {stage_line}. {cap_note} Засчитана большая.\n"
                    if is_capped else f"По самооценке {stage_line}; засчитана большая.\n")
                stage = higher["stage"]
                stage_line = stage_text(higher, "ru")
                programme_stage = program_stage_for(stage)
            # For «Работник» and above the programme comes from the qualification; the diagnostic
            # adds a separate learner-role line (pilot 15.11.2026, WP-385 Ф18)
            no_gaps = bool(qualification) and learner_role_has_no_gaps(stage, cp.get('cp_scores'))
            if qualification:
                programme = qualification_programme(qualification) or "подберёт наставник"
                text += f"🎓 Квалификация: <b>{html.escape(qualification)}</b>\n"
                text += f"📚 Рекомендуется по квалификации: <b>{programme}</b>\n"
                text += ("🎯 Роль Ученика: <b>пробелов нет</b>\n" if no_gaps and not higher
                         else f"🎯 Роль Ученика: <b>{stage_line}</b>\n")
            else:
                text += f"🎯 Ступень: <b>{stage_line.removeprefix('ступень ')}</b>\n"
                if is_capped and not higher:
                    text += f"{cap_note} Пятую ступень присваивает наставник.\n"
            text += self_assessment_note
            if bottleneck:
                text += f"⚡ Узкое место{' по самооценке' if higher else ''}: <b>{describe_bottleneck(bottleneck)}</b>\n"
            else:
                text += "⚡ Узких мест нет\n"
            if programme_stage and not no_gaps:
                text += self._programme_stage_line(programme_stage, stage, qualified=bool(qualification))
            text += f"📅 Действует до: {valid_str}\n"

            scores = cp.get('cp_scores') or {}
            if scores:
                text += "\n<b>Ваши ответы по темам:</b>\n"
                for slot, score in scores.items():
                    name = describe_bottleneck(slot)
                    label = name[:1].upper() + name[1:]
                    filled = int(score)
                    bar = "●" * filled + "○" * (5 - filled)
                    text += f"• {label}: {bar} {score}\n"
        else:
            text += "Диагностика ещё не пройдена.\n\nПройдите /diagnose — займёт около 3 минут."

        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔬 Пройти диагностику", callback_data="progress_go_diagnose")],
            [InlineKeyboardButton(text=f"« {t('progress.back_to_overview', lang)}", callback_data="progress_back")],
        ])
        await self._show_section(user, text, keyboard, callback)

    async def _show_integrations(self, user, cache: dict, lang: str, callback: CallbackQuery = None) -> None:
        gh = cache.get('github', {})

        text = f"<b>🔗 {t('progress.integrations_title', lang)}</b>\n\n"

        if gh.get('connected'):
            text += f"🐙 GitHub: ✅ {gh.get('username', '')}\n"
            if gh.get('repo'):
                text += f"   📂 {t('progress.repo', lang)}: {gh['repo']}\n"
            if gh.get('notes_path'):
                text += f"   📝 {t('progress.notes_path', lang)}: {gh['notes_path']}\n"
        else:
            text += f"🐙 GitHub: ❌ {t('progress.not_connected', lang)}\n"

        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"⚙️ {t('buttons.settings', lang)}", callback_data="progress_settings")],
            [InlineKeyboardButton(text=f"« {t('progress.back_to_overview', lang)}", callback_data="progress_back")],
        ])
        await self._show_section(user, text, keyboard, callback)

    # ─── HANDLERS ─────────────────────────────────────────────

    async def handle(self, user, message: Message) -> Optional[str]:
        # "?" questions are routed to consultation by the machine before handle()
        # (transitions.yaml allow_global). Plain text has no meaning here: say how
        # to ask the agent instead of dropping it silently (WP-262 F4 stage 1).
        text = (message.text or "").strip()
        if text and not text.startswith("/"):
            await self.send(user, t('progress.question_hint', self._get_lang(user)))
        return None

    async def handle_callback(self, user, callback: CallbackQuery) -> Optional[str]:
        data = callback.data
        await callback.answer()

        lang = self._get_lang(user)
        cache = self._load_cache(user)

        if not cache:
            await self.enter(user)
            return "shown"

        section_map = {
            "progress_back": "_render_overview",
            "progress_calendar": "_show_calendar",
            "progress_marathon": "_show_marathon",
            "progress_feed": "_show_feed",
            "progress_qa": "_show_qa",
            "progress_assessment": "_show_assessment",
            "progress_integrations": "_show_integrations",
            "progress_cp_profile": "_show_cp_profile",
            "progress_full": "_show_marathon",  # legacy
        }

        if data in section_map:
            method = getattr(self, section_map[data])
            await method(user, cache, lang, callback=callback)
            return "section_shown" if data != "progress_back" else "shown"

        if data == "progress_go_assessment":
            return "go_assessment"
        if data == "progress_settings":
            return "settings"
        if data == "progress_exit":
            return "back"
        if data == "progress_continue":
            mode = self._get_mode(user)
            return "continue_feed" if mode == Mode.FEED else "continue_marathon"

        return None

    def _load_cache(self, user) -> dict:
        if isinstance(user, dict):
            ctx_raw = user.get('current_context', '{}')
        else:
            ctx_raw = getattr(user, 'current_context', '{}')

        if isinstance(ctx_raw, str):
            try:
                ctx = json.loads(ctx_raw)
            except Exception:
                return {}
        else:
            ctx = ctx_raw or {}

        return ctx.get('progress_cache', {})

    # ─── HELPERS ──────────────────────────────────────────────

    def _get_lessons_tasks_progress(self, completed_topics: list) -> dict:
        try:
            from core.topics import TOPICS
        except ImportError:
            return {'lessons': {'completed': 0, 'total': 0}, 'tasks': {'completed': 0, 'total': 0}}

        completed_set = set(completed_topics) if completed_topics else set()
        lessons_total = sum(1 for t in TOPICS if t.get('type') == 'theory')
        lessons_completed = sum(1 for i, t in enumerate(TOPICS)
                               if t.get('type') == 'theory' and i in completed_set)
        tasks_total = sum(1 for t in TOPICS if t.get('type') == 'practice')
        tasks_completed = sum(1 for i, t in enumerate(TOPICS)
                             if t.get('type') == 'practice' and i in completed_set)
        return {
            'lessons': {'completed': lessons_completed, 'total': lessons_total},
            'tasks': {'completed': tasks_completed, 'total': tasks_total}
        }

    def _get_days_progress(self, completed_topics: list, marathon_day: int) -> list:
        try:
            from core.topics import TOPICS
        except ImportError:
            return []

        days = []
        completed_set = set(completed_topics) if completed_topics else set()
        for day in range(1, MARATHON_DAYS + 1):
            day_topics = [(i, t) for i, t in enumerate(TOPICS) if t.get('day') == day]
            completed_count = sum(1 for i, _ in day_topics if i in completed_set)
            status = 'locked'
            if day <= marathon_day:
                if completed_count == len(day_topics):
                    status = 'completed'
                elif completed_count > 0:
                    status = 'in_progress'
                else:
                    status = 'available'
            days.append({'day': day, 'total': len(day_topics), 'completed': completed_count, 'status': status})
        return days
