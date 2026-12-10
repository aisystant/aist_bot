from __future__ import annotations

"""
Планировщик — отправка тем по расписанию и напоминания.

Извлечён из bot.py. Использует core.dispatcher для SM-роутинга.
"""

import asyncio
import html
import json
import logging
import math
import os
import random
import re
import time
from collections import Counter
from datetime import date, datetime, timedelta

# WP-330 С5 watchdog active window (МСК). После 31 мая функция auto-noop.
_WP330_C5_WATCHDOG_DATE = date(2026, 5, 31)
from typing import Optional

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter, TelegramServerError,
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from config import MOSCOW_TZ, MAX_TOPICS_PER_DAY, MARATHON_DAYS, MarathonStatus, MENTOR_CHANNEL_ID, DELIVERY_LAYER_ENABLED, DEVELOPER_CHAT_ID, MENTORSHIP_DISCLAIMER_DAYS
from db.connection import get_pool
from db.queries import get_intern, update_intern, get_all_scheduled_interns, get_topics_today
from db.queries.users import derive_mode
from db.queries.marathon import save_marathon_content, get_marathon_content, cleanup_expired_content, cleanup_error_questions
from db.queries.marathon_newcomer import is_on_newcomer_marathon
from states.feed.pause import PAUSE_CALLBACK
from db.queries.users import moscow_now, moscow_today, get_marathon_users_at_time, coerce_ui_lang
from core.club_publisher_events import (
    classify_publish_failure, record_publication, record_queue_low, routes_via_center,
)
from db.queries.feed import get_current_feed_week, get_feed_session, create_feed_session, expire_old_feed_sessions, update_feed_week
from i18n import t
from clients.claude import is_api_degraded

logger = logging.getLogger(__name__)

# WP-117 Ф-roles: register all nudge types in the WP-418 policy engine.
# Called at module import time so NUDGE_TYPE_CONFIG is populated before
# any 13:00 run, whether the legacy enqueue path or select_and_enqueue is used.
from core.nudge_type_registry import register_types
from core.helpers import format_pub_slot_msk
register_types()

# --- Module state ---
_scheduler: Optional[AsyncIOScheduler] = None
_aiogram_dispatcher = None  # aiogram Dispatcher (for FSM storage access)
_bot_dispatcher = None      # core.dispatcher.Dispatcher (for SM routing)
_bot_token: str = None
_bot_id: int = None          # Telegram bot ID — used to isolate reminders on shared DB

# WP-7 Ф-Bot-RateLimit: глобальный semaphore для MarathonQueue (≤20 msg/sec)
_marathon_semaphore = asyncio.Semaphore(5)

_discourse_comment_poll_lock = asyncio.Lock()
_publisher_scan_lock = asyncio.Lock()
_discourse_rate_limited_until = 0.0
_DISCOURSE_RATE_LIMIT_COOLDOWN_SECONDS = 60.0
_DISCOURSE_RATE_LIMIT_MAX_COOLDOWN_SECONDS = 3600.0
_DISCOURSE_COMMENT_REQUEST_INTERVAL_SECONDS = 1.0
DISCOURSE_RATE_LIMIT_LOG = (
    "[Discourse] Comment polling paused after rate limit; retry_after=%ss"
)

# WP-330 P1-2: warn once if MENTOR_CHANNEL_ID is not configured
_MENTOR_CHANNEL_WARNED = False


def _warn_if_no_mentor_channel():
    global _MENTOR_CHANNEL_WARNED
    if not MENTOR_CHANNEL_ID and not _MENTOR_CHANNEL_WARNED:
        logger.warning(
            "[MarathonQueue] MENTOR_CHANNEL_ID not set, mentor alerts disabled. "
            "Set env var to enable alerts for failed deliveries and missed checkins."
        )
        _MENTOR_CHANNEL_WARNED = True


_RETRY_DELAYS_MINUTES = [30, 60]  # exponential backoff: 30min, then 60min


def _schedule_retry(chat_id: int, content_type: str, attempt: int = 0):
    """Schedule a one-off retry for failed pre-generation with exponential backoff."""
    if not _scheduler:
        return
    if is_api_degraded():
        # Reschedule after pause ends + 5 min buffer instead of dropping.
        from clients.claude import get_api_pause_remaining
        delay_sec = get_api_pause_remaining() + 300  # 5 min buffer
        if delay_sec > 3600:
            delay_sec = 3600  # cap at 1h
        run_at = moscow_now() + timedelta(seconds=delay_sec)
        job_id = f"retry_{content_type}_{chat_id}"
        _scheduler.add_job(
            _execute_retry,
            'date',
            run_date=run_at,
            id=job_id,
            args=[chat_id, content_type, attempt],
            replace_existing=True,
        )
        logger.info(f"[Scheduler] API degraded, retry for {chat_id} ({content_type}) rescheduled to +{delay_sec:.0f}s")
        return
    if attempt >= len(_RETRY_DELAYS_MINUTES):
        logger.warning(f"[Scheduler] Max retries ({len(_RETRY_DELAYS_MINUTES)}) exhausted for {chat_id} ({content_type})")
        _scheduler.add_job(
            _notify_retry_exhausted,
            'date',
            run_date=moscow_now(),
            id=f"notify_exhausted_{chat_id}_{content_type}",
            replace_existing=True,
            args=[chat_id, content_type],
        )
        return
    job_id = f"retry_{content_type}_{chat_id}"
    if _scheduler.get_job(job_id):
        logger.info(f"[Scheduler] Retry already pending for {chat_id} ({content_type}), skip")
        return
    delay = _RETRY_DELAYS_MINUTES[attempt] * random.uniform(0.75, 1.25)
    run_at = moscow_now() + timedelta(minutes=delay)
    _scheduler.add_job(
        _execute_retry,
        'date',
        run_date=run_at,
        id=job_id,
        args=[chat_id, content_type, attempt],
        replace_existing=True,
    )
    logger.info(f"[Scheduler] Retry #{attempt+1} scheduled for {chat_id} ({content_type}) at +{delay:.1f}min")


async def _execute_retry(chat_id: int, content_type: str, attempt: int = 0):
    """Execute a single retry for failed pre-generation.

    'tailor' content_type удалён 11 мая 2026 (WP-301): персональное руководство
    больше не доставляется через бот, перешло на git-канал.
    """
    if is_api_degraded():
        logger.info(f"[Scheduler] API degraded, reschedule retry execution for {chat_id} ({content_type})")
        _schedule_retry(chat_id, content_type, attempt)
        return
    bot = Bot(token=_bot_token)
    try:
        if content_type == 'marathon':
            logger.warning("[Scheduler] Legacy marathon retry is no-op")
            return
        elif content_type == 'feed':
            await pre_generate_feed_digest(chat_id, bot)
        elif content_type == 'tailor':
            logger.warning(f"[Scheduler] 'tailor' retry skipped — moved to git channel (WP-301)")
            return
        logger.info(f"[Scheduler] Retry #{attempt+1} successful for {chat_id} ({content_type})")
    except Exception as e:
        logger.error(f"[Scheduler] Retry #{attempt+1} failed for {chat_id} ({content_type}): {e}")
        _schedule_retry(chat_id, content_type, attempt + 1)
    finally:
        await bot.session.close()


async def _notify_retry_exhausted(chat_id: int, content_type: str):
    """Уведомить пользователя, когда все попытки retry исчерпаны.

    §10.10 log-before-send: записываем факт ДО отправки (защита от дублей).
    Bot-blocked guard через is_suppressed() из error_classifier.
    """
    from aiogram import Bot
    from core.error_classifier import is_suppressed

    if not _bot_token:
        return

    intern = await get_intern(chat_id)
    if not intern:
        return
    lang = intern.get('language', 'ru') or 'ru'

    if content_type == 'marathon':
        key = 'scheduler.retry_exhausted_marathon'
    else:
        key = 'scheduler.retry_exhausted_feed'

    text = t(key, lang)
    logger.info(f"[Scheduler] Notifying {chat_id} retry exhausted ({content_type}): {text!r}")

    # Персистентный маркер: предотвращает новый retry-цикл после exhaustion (F2)
    try:
        from db.connection import get_pool as _get_main_pool
        _pool = await _get_main_pool()
        async with _pool.acquire() as _conn:
            await _conn.execute(
                "UPDATE development.user_state SET retry_exhausted_date = CURRENT_DATE WHERE chat_id = $1",
                chat_id
            )
        logger.info(f"[Scheduler] retry_exhausted_date set for {chat_id} ({content_type})")
    except Exception as e:
        logger.warning(f"[Scheduler] Failed to set retry_exhausted_date for {chat_id}: {e}")

    bot = Bot(token=_bot_token)
    try:
        await bot.send_message(chat_id, text)
    except Exception as e:
        if not is_suppressed(__name__, str(e)):
            logger.error(f"[Scheduler] Failed to notify {chat_id} retry exhausted: {e}")
    finally:
        await bot.session.close()


def _build_delivery_kwargs(content_spec: dict) -> tuple[str, dict]:
    """Рендер канало-нейтрального content_spec в kwargs Telegram-транспорта (Ф4).

    format: "markdown" → md_to_html + HTML (ловушка 10.2: сырой Markdown без
    parse_mode показал бы звёздочки); "html" → HTML как есть; default plain.
    actions: [{"label", "action"}] → InlineKeyboard (callback_data = action);
            [{"label", "url"}]    → InlineKeyboard (url-кнопка, открывает ссылку);
    при другом канале (Ф5) те же actions рендерятся ссылками — контракт не ломается.
    """
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    from helpers.markdown_to_html import md_to_html

    text = content_spec.get("text", "")
    fmt = content_spec.get("format", "plain")
    kwargs: dict = {}
    if fmt == "markdown":
        text = md_to_html(text)
        kwargs["parse_mode"] = "HTML"
    elif fmt == "html":
        kwargs["parse_mode"] = "HTML"
    actions = content_spec.get("actions") or []
    if actions:
        rows = []
        for a in actions:
            if a.get("url"):
                rows.append([InlineKeyboardButton(text=a["label"], url=a["url"])])
            else:
                rows.append([InlineKeyboardButton(text=a["label"], callback_data=a["action"])])
        kwargs["reply_markup"] = InlineKeyboardMarkup(inline_keyboard=rows)
    return text, kwargs


async def _classify_transport_error(chat_id: int, error: Exception) -> Exception:
    """Map a Telegram transport error to the delivery outcome taxonomy (РП-568 Ф16).

    Returns the exception the drain should see: DeliveryBlocked / DeliveryPermanent /
    DeliveryTransient, or the original error when the outcome is unknown (network
    error or timeout after the request may have left — no retry, no duplicate).
    A blocked user is marked in the database here, as direct senders did before.
    """
    from core.notification_service import (
        DeliveryBlocked, DeliveryPermanent, DeliveryTransient,
    )

    if isinstance(error, TelegramForbiddenError) or _is_user_unavailable(error):
        await _handle_unavailable_user(chat_id, "delivery")
        return DeliveryBlocked(str(error))
    if isinstance(error, (TelegramRetryAfter, TelegramServerError)):
        return DeliveryTransient(str(error))
    if isinstance(error, TelegramBadRequest):
        return DeliveryPermanent(str(error))
    return error


async def _expire_link_transfers():
    """WP-554 F17: close account-transfer requests unanswered for 24 h and tell the asking Telegram."""
    if not _bot_token:
        return
    from handlers.link_transfer import notify_expired

    bot = Bot(token=_bot_token)
    try:
        expired = await notify_expired(bot)
        if expired:
            logger.info(f"[Scheduler] link transfer requests expired: {expired}")
    except Exception as e:
        logger.error(f"[Scheduler] link transfer expiry failed: {type(e).__name__}: {e}")
    finally:
        await bot.session.close()


async def _sync_nc_kind_presses():
    """WP-568 F19 E4b: resend "do not send this" presses the center has not confirmed yet."""
    from core.nc_preferences import sync_pending

    try:
        counts = await sync_pending()
    except Exception as e:
        logger.error(f"[Scheduler] NC kind press sync failed: {type(e).__name__}: {e}")
        return
    if any(counts.values()):
        logger.info(f"[Scheduler] NC kind press sync: {counts}")


async def _drain_delivery_queue():
    """WP-418 Ф3/Ф4: разобрать очередь Доставщика и доставить через транспорт.

    see DP.SC.177, DP.ROLE.075. Регистрируется в init_scheduler только при
    DELIVERY_LAYER_ENABLED (включается в проде ДО merge волны миграции — env
    безвреден для кода без этой ветки). deliver_fn инкапсулирует транспорт
    (Bot.send_message) с suppress-guard для заблокировавших бота — политику/
    очередь держит core.notification_service.
    """
    from core.notification_service import drain

    if not _bot_token:
        return

    bot = Bot(token=_bot_token)

    async def deliver(chat_id: int, content_spec: dict):
        text, kwargs = _build_delivery_kwargs(content_spec)
        try:
            await bot.send_message(chat_id, text, **kwargs)
        except TelegramBadRequest as e:
            if kwargs.get("parse_mode") and "can't parse entities" in str(e).lower():
                # ловушка 10.2: незакрытая разметка — повторить без форматирования,
                # но С reply_markup (иначе «нажмите кнопку ниже» придёт без кнопки).
                # The first request was rejected, so nothing reached the user yet.
                retry_kwargs = {k: v for k, v in kwargs.items() if k != "parse_mode"}
                try:
                    await bot.send_message(chat_id, content_spec.get("text", ""), **retry_kwargs)
                except Exception as retry_error:
                    raise await _classify_transport_error(chat_id, retry_error) from retry_error
                return
            raise await _classify_transport_error(chat_id, e) from e
        except Exception as e:
            raise await _classify_transport_error(chat_id, e) from e

    try:
        await drain(deliver)
    finally:
        await bot.session.close()


_last_delivery_watch_alert_ts: float = 0.0


async def _watch_delivery_queue():
    """WP-418 Ф4: сторож очереди Доставщика (peer-сессия 2026-06-12-06).

    Детектит симптом «очередь не дренируется» независимо от причины (флаг
    сброшен при редеплое / drain падает) — queued старше 10 минут. Работает
    БЕЗ гейта DELIVERY_LAYER_ENABLED: именно сценарий «точки мигрированы,
    дренаж выключен» он и ловит. Алерт — ПРЯМОЙ отправкой в dev-канал:
    сторож не может зависеть от того, что сторожит. Fail-open: недоступность
    БД не алертит (это зона других мониторов). Cooldown 1 час.
    """
    global _last_delivery_watch_alert_ts

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            # Критерий = критерию дренажа (scheduled_at, не created_at): «строка
            # доступна drain 10+ минут» — будущие отложенные не дают ложный алерт.
            stuck = await conn.fetchval(
                """SELECT count(*) FROM development.notification_queue
                   WHERE status = 'queued'
                     AND scheduled_at < NOW() - INTERVAL '10 minutes'"""
            )
            # РП-568 Ф16: 'unknown' = the request may have reached Telegram; it is
            # never retried automatically, so a person has to look at it. The window is
            # keyed on the claim time and outlasts the 1 h alert cooldown + 10 min tick.
            unknown = await conn.fetchval(
                """SELECT count(*) FROM development.notification_queue
                   WHERE status = 'unknown'
                     AND COALESCE(locked_at, created_at) > NOW() - INTERVAL '90 minutes'"""
            )
    except Exception as e:
        logger.warning(f"[DeliveryWatch] fail-open, проверка пропущена: {e}")
        return

    if not stuck and not unknown:
        return
    lines = []
    if stuck:
        logger.error(f"[DeliveryWatch] {stuck} queued >10 мин — дренаж не работает")
        lines.append(
            f"⚠️ Доставщик: {stuck} сообщений висят в очереди >10 мин — "
            "дренаж не работает (DELIVERY_LAYER_ENABLED сброшен или drain падает)"
        )
    if unknown:
        logger.error(f"[DeliveryWatch] {unknown} with unknown outcome in the last 90 min")
        lines.append(
            f"❓ Доставщик: у {unknown} сообщений за полтора часа неизвестен исход "
            "(сбой связи после отправки). Повтора не будет; проверить строки "
            "status='unknown' в очереди и при необходимости вернуть в 'queued'."
        )
    if not _bot_token or not DEVELOPER_CHAT_ID:
        return
    if time.time() - _last_delivery_watch_alert_ts < 3600:
        return  # cooldown: лог уже есть, не спамить канал каждые 10 мин
    bot = Bot(token=_bot_token)
    try:
        await bot.send_message(DEVELOPER_CHAT_ID, "\n\n".join(lines))
        # метка ПОСЛЕ успешной отправки: упавший send не съедает алерт на час
        _last_delivery_watch_alert_ts = time.time()
    finally:
        await bot.session.close()


async def _drain_event_outbox():
    """WP-567 Ф3(в): дожим public.event_outbox — доставка payment_received/
    subscription_granted, отложенная транзакционным outbox в
    handlers/subscription_stars.py и handlers/payments.py.

    Тот же паттерн, что `_drain_delivery_queue` выше (FOR UPDATE SKIP LOCKED
    внутри явной транзакции — вне неё asyncpg авто-коммитит SELECT и снимает
    row-locks сразу, тогда конкурентные инстансы во время rolling deploy
    возьмут одни и те же строки). Отличие: получатель здесь не Telegram, а
    event-gateway (`post_event_or_raise`), поэтому используется `mark_delivered`/
    `mark_failed`, а не статусы очереди Доставщика.
    """
    from db.queries.event_outbox import fetch_pending_outbox, mark_delivered, mark_failed
    from helpers.dual_write import post_event_or_raise

    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await fetch_pending_outbox(conn, batch=20)
            for row in rows:
                # Savepoint per row (cold review, 2026-09-12): without it, a
                # DB hiccup on THIS row's own mark_delivered/mark_failed
                # aborts the whole outer transaction -- including rows
                # earlier in the same batch whose event-gateway POST already
                # succeeded, forcing an unnecessary re-delivery of those on
                # the next run. A savepoint confines that failure to the row
                # that caused it.
                try:
                    async with conn.transaction():
                        try:
                            await post_event_or_raise(
                                source="aist-bot",
                                external_id=row["external_id"],
                                event_type=row["event_type"],
                                schema_version="v1",
                                occurred_at=row["occurred_at"],
                                account_id=row["account_id"],
                                payload=row["payload"] if isinstance(row["payload"], dict) else json.loads(row["payload"]),
                            )
                            await mark_delivered(conn, row["id"])
                        except Exception as exc:
                            logger.warning(f"[EventOutbox] delivery failed id={row['id']} type={row['event_type']} attempts={row['attempts']}: {exc}")
                            await mark_failed(conn, row["id"], str(exc))
                except Exception as savepoint_exc:
                    logger.error(f"[EventOutbox] row id={row['id']} savepoint itself failed, will retry next run: {savepoint_exc}")


_last_outbox_watch_alert_ts: float = 0.0


async def _watch_event_outbox():
    """WP-567 Ф3(в): сторож `event_outbox` — тот же принцип, что
    `_watch_delivery_queue`: детектит «дренаж не работает» независимо от
    причины (крон снят, `_drain_event_outbox` падает целиком раньше первой
    строки и т.п.), не только по накопленным `attempts`. Fail-open (ошибка
    БД не алертит — не зона этого монитора), cooldown 1 час.
    """
    global _last_outbox_watch_alert_ts

    from core.operator_alerts import alert_event_outbox_stuck
    from db.queries.event_outbox import count_stuck_outbox

    stuck = await count_stuck_outbox(older_than_minutes=10)
    if not stuck:
        return

    logger.error(f"[EventOutboxWatch] {stuck} событий висят недоставленными >10 мин")
    if not _bot_token or not DEVELOPER_CHAT_ID:
        return
    if time.time() - _last_outbox_watch_alert_ts < 3600:
        return
    bot = Bot(token=_bot_token)
    try:
        if await alert_event_outbox_stuck(bot, stuck_count=stuck):
            _last_outbox_watch_alert_ts = time.time()
    finally:
        await bot.session.close()


async def _claude_health_probe():
    """Синтетический probe Claude API (каждые 5 мин).

    Не вызывает record_api_degradation() напрямую — _api_call() внутри
    health_check() уже регистрирует деградацию при ClientError/5xx/TimeoutError.
    Probe = чистый наблюдатель.
    """
    if is_api_degraded():
        logger.debug("[HealthProbe] API already degraded, skip probe")
        return

    from clients.claude import ClaudeClient
    client = ClaudeClient()
    ok = await client.health_check()
    if not ok:
        logger.warning("[HealthProbe] Claude API probe failed")


# ════════════════════════════════════════════════════════════════════
# WP-330: Marathon for newcomers — queue worker (cron every 10 min)
# ════════════════════════════════════════════════════════════════════

async def _process_marathon_queue():
    """Разбор очереди марафона новичков. Запускается каждые 10 минут.

    1. Выбирает pending-записи из learning.marathon_queue (scheduled_at <= NOW)
    2. Отправляет контент через Telegram Bot API
    3. Обновляет status → sent / retry / failed
    4. При 3+ failed — алерт в канал наставников (TODO: интеграция с WP-341)
    """
    from aiogram import Bot
    from db.queries.marathon_newcomer import (
        get_pending_queue_items,
        mark_queue_sent,
        schedule_queue_retry,
        mark_queue_failed,
        get_or_create_progress,
        update_progress,
        get_paused_user_ids,
    )

    if not _bot_token:
        logger.warning("[MarathonQueue] _bot_token not set, skip")
        return

    _warn_if_no_mentor_channel()

    items = await get_pending_queue_items(limit=100)
    if not items:
        return

    # P0: filter out blocked users to eliminate L1 noise (3× burst per blocked user)
    try:
        blocked_ids = await _get_blocked_chat_ids()
    except Exception as e:
        logger.warning("[MarathonQueue] _get_blocked_chat_ids failed: %s — processing without block filter", e)
        blocked_ids = set()
    if blocked_ids:
        before_count = len(items)
        blocked_in_queue = {item['user_id'] for item in items if item['user_id'] in blocked_ids}
        items = [item for item in items if item['user_id'] not in blocked_ids]
        if blocked_in_queue:
            logger.warning(
                "[MarathonQueue] Filtered %d items for %d bot-blocked users: %s",
                before_count - len(items),
                len(blocked_in_queue),
                sorted(blocked_in_queue),
            )
    if not items:
        return

    # Пауза: пропускаем участников со статусом 'paused' — очередь сохранена,
    # доставка возобновится после resume_marathon (см. /marathon_pause).
    try:
        paused_ids = await get_paused_user_ids()
    except Exception as e:
        logger.warning("[MarathonQueue] get_paused_user_ids failed: %s — processing without pause filter", e)
        paused_ids = set()
    if paused_ids:
        items = [item for item in items if item['user_id'] not in paused_ids]
    if not items:
        return

    bot = Bot(token=_bot_token)
    try:
        # Burst guard: максимум 1 lesson_practice на пользователя за запуск.
        # Если у пользователя несколько lesson_practice (retry старого дня +
        # нормальный новый день), отправляем только самый свежий (максимальный
        # day_number). Retry старого дня помечаем failed='superseded'.
        lesson_delivered_day: dict[int, int] = {}
        for item in items:
            async with _marathon_semaphore:
                try:
                    queue_id = item['id']
                    chat_id = item['user_id']
                    day = item['day_number']
                    content_type = item['content_type']
                    content_ref = item.get('content_ref')
                    content_text = item.get('content_text')
                    attempts = item['attempts']

                    if content_type == 'lesson_practice':
                        prev_day = lesson_delivered_day.get(chat_id)
                        if prev_day is not None:
                            if day < prev_day:
                                logger.info(
                                    "[MarathonQueue] Superseded: skip retry day %s for %s (delivered day %s)",
                                    day, chat_id, prev_day,
                                )
                                await mark_queue_failed(queue_id, "superseded_by_higher_day")
                            elif day == prev_day:
                                logger.info(
                                    "[MarathonQueue] Duplicate: skip day %s for %s",
                                    day, chat_id,
                                )
                                await mark_queue_failed(queue_id, "duplicate")
                            else:
                                # day > prev_day: retry старого дня пришёл раньше нового по scheduled_at.
                                # Уже отправили один урок в этом запуске — откладываем до следующего тика.
                                logger.warning(
                                    "[MarathonQueue] Burst guard: skip day %s for %s"
                                    " (already sent day %s this run, will retry next tick)",
                                    day, chat_id, prev_day,
                                )
                            continue
                        lesson_delivered_day[chat_id] = day

                    # WP-330 Ф10.C: split lesson_practice на 2 сообщения для новых записей
                    # (content_text=NULL). Legacy (content_text!=NULL) идут старым путём ниже.
                    if content_type == 'lesson_practice' and not content_text:
                        from core.marathon_content import get_day_text
                        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
                        # WP-330 С9a: подаём intern в get_day_text для routing 4 версий
                        intern_for_routing = await get_intern(chat_id)
                        lesson = (
                            get_day_text(day, 'lesson', intern=intern_for_routing)
                            or get_day_text(day, 'lesson')
                        )
                        faq = get_day_text(day, 'faq_hint')
                        if lesson:
                            lesson_text = lesson + (f"\n\n{faq}" if faq else "")
                            # Length guard для future long_complex (Шаг E)
                            if len(lesson_text) > 4000:
                                lesson_text = lesson_text[:3990] + "\n\n…"
                            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                                InlineKeyboardButton(
                                    text="✏️ Перейти к практике",
                                    callback_data=f"marathon_practice:{day}"
                                )
                            ]])
                            try:
                                await bot.send_message(chat_id, lesson_text, parse_mode="Markdown", reply_markup=keyboard)
                                await mark_queue_sent(queue_id)
                                progress = await get_or_create_progress(chat_id)
                                current_day = progress.get('current_day', 0)
                                new_day = max(current_day, day)
                                if new_day != current_day:
                                    await update_progress(chat_id, current_day=new_day)
                                    logger.info(f"[MarathonQueue] Updated current_day {current_day}→{new_day} for {chat_id}")
                                logger.info(f"[MarathonQueue] Sent lesson_practice (split) day {day} to {chat_id}")
                            except Exception as e:
                                error_msg = str(e)
                                from aiogram.exceptions import TelegramRetryAfter, TelegramForbiddenError
                                if isinstance(e, TelegramRetryAfter):
                                    retry_after = getattr(e, 'retry_after', 30)
                                    delay_minutes = math.ceil(retry_after / 60)
                                    logger.warning(
                                        f"[MarathonQueue] Rate limit (split) for {chat_id}, "
                                        f"retry_after={retry_after}s, reschedule in {delay_minutes}min"
                                    )
                                    await schedule_queue_retry(queue_id, attempts, delay_minutes=delay_minutes)
                                    await asyncio.sleep(min(retry_after, 10))
                                    continue
                                if isinstance(e, TelegramForbiddenError) or _is_user_unavailable(e):
                                    logger.info(f"[MarathonQueue] Skipped {chat_id} (blocked) split lesson day {day}")
                                    await _handle_unavailable_user(chat_id, "marathon split lesson")
                                    await mark_queue_failed(queue_id, error_msg[:200])
                                    continue
                                logger.error(
                                    f"[MarathonQueue] Failed to send split lesson day {day} to {chat_id}: "
                                    f"{type(e).__name__}: {error_msg} | repr={repr(e)[:400]}"
                                )
                                if attempts >= 2:  # 3-я попытка (0,1,2) → failed
                                    await mark_queue_failed(queue_id, error_msg[:200])
                                    if MENTOR_CHANNEL_ID:
                                        try:
                                            await bot.send_message(
                                                MENTOR_CHANNEL_ID,
                                                f"🚨 *Алерт марафона*\n\n"
                                                f"Не удалось отправить занятие участнику `{chat_id}`\n"
                                                f"День {day}, split lesson\n"
                                                f"Ошибка: `{error_msg[:200]}`",
                                                parse_mode="Markdown",
                                            )
                                        except Exception as alert_err:
                                            logger.warning(f"[MarathonQueue] Failed to send mentor alert: {alert_err}")
                                else:
                                    delay_minutes = min(30 * (2 ** attempts), 120)
                                    await schedule_queue_retry(queue_id, attempts, delay_minutes=delay_minutes)
                            continue  # пропускаем старый путь
                        # Иначе fallthrough на старый путь (safety net)

                    # Формируем текст сообщения (WP-330 С9a: intern для legacy fallback routing)
                    intern_for_build = await get_intern(chat_id) if not content_text else None
                    text = _build_marathon_message(content_type, day, content_ref, content_text, intern=intern_for_build)
                    if not text:
                        logger.warning(f"[MarathonQueue] Empty text for {chat_id} day {day} {content_type}, skip")
                        await mark_queue_failed(queue_id, "empty_text")
                        continue

                    try:
                        if content_type == 'checkin':
                            # РП406 Ф30: чек-ин теперь доступен сразу после практики
                            # (handlers/marathon.py, тот же callback marathon_checkin).
                            # Send-time guard: перепроверяем прямо перед отправкой (не
                            # раньше — очередь ставится в начале дня, когда чек-ина
                            # заведомо ещё нет), иначе push задвоит уже сделанный чек-ин.
                            from db.queries.marathon_newcomer import get_checkin_for_day
                            if await get_checkin_for_day(chat_id, day):
                                await mark_queue_sent(queue_id)
                                logger.info(
                                    f"[MarathonQueue] Skipped checkin day {day} for {chat_id} "
                                    "(already checked in via post-practice button)"
                                )
                                continue
                            from integrations.telegram.keyboards import kb_marathon_checkin
                            await bot.send_message(
                                chat_id, text, parse_mode="Markdown",
                                reply_markup=kb_marathon_checkin(day),
                            )
                        else:
                            await bot.send_message(chat_id, text, parse_mode="Markdown")
                        await mark_queue_sent(queue_id)
                        if content_type == 'lesson_practice':
                            progress = await get_or_create_progress(chat_id)
                            current_day = progress.get('current_day', 0)
                            new_day = max(current_day, day)
                            if new_day != current_day:
                                await update_progress(chat_id, current_day=new_day)
                                logger.info(f"[MarathonQueue] Updated current_day {current_day}→{new_day} for {chat_id}")
                        logger.info(f"[MarathonQueue] Sent {content_type} day {day} to {chat_id}")
                    except Exception as e:
                        error_msg = str(e)

                        # --- Specific Telegram error handling ---
                        from aiogram.exceptions import TelegramRetryAfter, TelegramForbiddenError

                        if isinstance(e, TelegramForbiddenError):
                            # TODO: нет механизма реактивации. Пользователь может разблокировать
                            # бота позже — тогда нужен фоновый periodic re-check или manual
                            # /unblock команда. Сейчас помечаем unavailable навсегда.
                            logger.info(f"[MarathonQueue] Skipped {chat_id} (blocked) {content_type} day {day}")
                            await _handle_unavailable_user(chat_id, f"marathon {content_type} day {day}")
                            await mark_queue_failed(queue_id, f"forbidden: {error_msg[:200]}")
                            continue

                        if isinstance(e, TelegramRetryAfter):
                            retry_after = getattr(e, 'retry_after', 30)
                            delay_minutes = math.ceil(retry_after / 60)
                            logger.warning(
                                f"[MarathonQueue] Rate limit for {chat_id}, retry_after={retry_after}s, "
                                f"reschedule in {delay_minutes}min"
                            )
                            await schedule_queue_retry(queue_id, attempts, delay_minutes=delay_minutes)
                            # Реактивный guard: подождать retry_after перед следующей отправкой
                            # (чтобы не спровоцировать следующий flood для других сообщений)
                            await asyncio.sleep(min(retry_after, 10))
                            continue

                        if _is_user_unavailable(e):
                            logger.info(f"[MarathonQueue] Skipped {chat_id} (unavailable) {content_type} day {day}")
                            await _handle_unavailable_user(chat_id, f"marathon {content_type} day {day}")
                            await mark_queue_failed(queue_id, f"user_unavailable: {error_msg[:200]}")
                            continue

                        logger.error(
                            f"[MarathonQueue] Failed to send {content_type} day {day} to {chat_id}: "
                            f"{type(e).__name__}: {error_msg} | repr={repr(e)[:400]}"
                        )
                        if attempts >= 2:  # 3-я попытка (0,1,2)
                            await mark_queue_failed(queue_id, error_msg[:500])
                            # WP-330 P1: алерт в канал наставников
                            if MENTOR_CHANNEL_ID:
                                try:
                                    await bot.send_message(
                                        MENTOR_CHANNEL_ID,
                                        f"🚨 *Алерт марафона*\n\n"
                                        f"Не удалось отправить сообщение участнику `{chat_id}`\n"
                                        f"День {day}, тип: {content_type}\n"
                                        f"Ошибка: `{error_msg[:200]}`",
                                        parse_mode="Markdown",
                                    )
                                except Exception as alert_err:
                                    logger.warning(f"[MarathonQueue] Failed to send mentor alert: {alert_err}")
                            logger.warning(f"[MarathonQueue] Max attempts reached for {chat_id} day {day} {content_type}")
                        else:
                            # Exponential backoff: 30min, 60min, 120min max
                            delay_minutes = min(30 * (2 ** attempts), 120)
                            await schedule_queue_retry(queue_id, attempts, delay_minutes=delay_minutes)
                except Exception as e:
                    logger.exception(f"[MarathonQueue] Unhandled error for item {item.get('id')}: {e}")
                    continue
            # WP-7 Ф-Bot-RateLimit: ≤20 msg/sec глобально для MarathonQueue
            # Sleep за пределами семафора — не блокируем слоты (peer-review fix)
            await asyncio.sleep(0.05)
    finally:
        await bot.session.close()


async def _check_marathon_missed_checkins():
    """WP-330 P1: проверить пропуски чек-инов и отправить алерты наставникам.

    Запускается каждые 6 часов. Находит активных участников с >= 2 пропущенными
    днями в окне [current_day-2 .. current_day] через marathon_state (не через
    разность колонок). Отправляет алерт в MENTOR_CHANNEL_ID.
    Деdup через notification_log: один алерт на участника в день (§10.10).
    """
    from db.queries.marathon_newcomer import get_missed_checkin_users
    from db.queries.notifications import try_insert_notification

    if not MENTOR_CHANNEL_ID or not _bot_token:
        _warn_if_no_mentor_channel()
        return

    users = await get_missed_checkin_users(min_days=2)
    if not users:
        return

    bot = Bot(token=_bot_token)
    now = moscow_now()
    today_str = now.strftime('%Y-%m-%d')
    try:
        for user in users:
            chat_id = user['user_id']
            current_day = user['current_day']
            total_checkins = user['total_checkins']
            missed = user.get('missed', max(0, current_day - total_checkins))

            # Один алерт в день на участника (§10.10 dedup)
            alert_key = f"marathon_mentor_alert:{chat_id}:{today_str}"
            if not await try_insert_notification(chat_id, 'marathon_mentor_alert', alert_key):
                continue

            try:
                await bot.send_message(
                    MENTOR_CHANNEL_ID,
                    f"⚠️ *Марафон: пропуски*\n\n"
                    f"Участник `{chat_id}` пропустил чек-ин {missed} дней подряд\n"
                    f"Текущий день: {current_day}/14, чек-инов: {total_checkins}",
                    parse_mode="Markdown",
                )
                logger.info(f"[MarathonMissed] Alert sent for user {chat_id} ({missed} days missed)")
            except Exception as e:
                logger.warning(f"[MarathonMissed] Failed to send alert for {chat_id}: {e}")
    finally:
        await bot.session.close()


async def _checkin_stage1_sent_on(chat_id: int, episode_start, today):
    """Moscow date stage 1 of this episode was delivered, or None.

    Before РП-568 Ф16 the reminder was journaled per day
    (marathon_nudge:{chat}:{YYYY-MM-DD}); such a reminder inside the episode
    counts as stage 1, otherwise the first run after deploy repeats it.
    """
    from core.checkin_nudge import journal_key
    from db.queries.notifications import get_notification_sent_at

    sent_at = await get_notification_sent_at(journal_key(chat_id, episode_start, 1))
    if sent_at is not None:
        return sent_at.astimezone(MOSCOW_TZ).date()
    day = episode_start + timedelta(days=1)
    while day < today:
        if await get_notification_sent_at(f"marathon_nudge:{chat_id}:{day.isoformat()}"):
            return day
        day += timedelta(days=1)
    return None


async def _send_marathon_nudges():
    """Missed check-in reminders: at most two per missed episode (РП-568 Ф16).

    Rule and windows — core.checkin_nudge. Runs daily at 10:00 MSK through the
    delivery layer (class capped). Without the nightly activity aggregation for
    yesterday nothing is sent: «no activity» would be indistinguishable from
    «the batch failed», and everyone would get a false reminder. In that case one
    line goes to the developer channel per day.
    """
    from core.checkin_nudge import STAGE_TEXTS, due_stage, journal_key
    from core.notification_service import enqueue, CLASS_CAPPED, CLASS_OPS_ALERT
    from db.queries.marathon_newcomer import get_checkin_episodes, was_activity_batch_done
    from db.queries.notifications import was_notification_sent

    if not _bot_token:
        return

    today = moscow_now().date()
    yesterday = today - timedelta(days=1)
    if not await was_activity_batch_done(yesterday):
        logger.error(f"[MarathonNudge] activity batch for {yesterday} missing — reminders skipped")
        if DEVELOPER_CHAT_ID:
            key = f"checkin-nudge-batch-missing:{yesterday.isoformat()}"
            await enqueue(
                int(DEVELOPER_CHAT_ID), CLASS_OPS_ALERT,
                {"text": (
                    f"⚠️ Напоминания о пропущенных чек-инах сегодня не отправлены: "
                    f"ночной подсчёт активности за {yesterday:%d.%m} не отметился. "
                    "Проверить задачу _process_marathon_activity_batch (03:00 МСК)."
                ), "format": "plain"},
                dedup_key=key, journal_key=key, journal_type="ops_alert",
            )
        return

    queued = 0
    for episode in await get_checkin_episodes(today):
        chat_id = episode["user_id"]
        start = episode["episode_start"]
        stage1_on = await _checkin_stage1_sent_on(chat_id, start, today)
        stage2_sent = stage1_on is not None and await was_notification_sent(
            journal_key(chat_id, start, 2)
        )
        stage = due_stage(today, start, stage1_on, stage2_sent)
        if stage is None:
            continue
        key = journal_key(chat_id, start, stage)
        try:
            res = await enqueue(
                chat_id, CLASS_CAPPED, {"text": STAGE_TEXTS[stage], "format": "markdown"},
                dedup_key=key, journal_key=key, journal_type="marathon_nudge",
            )
        except Exception as e:
            logger.warning(f"[MarathonNudge] Failed to enqueue for {chat_id}: {e}")
            continue
        if res["status"] == "queued":
            queued += 1
            logger.info(f"[MarathonNudge] Queued stage {stage} for {chat_id} (episode {start})")
    if queued:
        logger.info(f"[MarathonNudge] Queued total: {queued}")


async def _process_marathon_activity_batch():
    """WP-253: ночной batch агрегации календарной активности в marathon_activity.

    Peer-session 2026-06-03-16: агрегирует marathon_state за предыдущий
    календарный день (00:00–23:59 MSK) и upsert'ит в learning.marathon_activity.
    Запускается ежедневно в 03:00 MSK.
    """
    from db.queries.marathon_newcomer import record_activity_batch_done, save_marathon_activity
    from db.connection import get_learning_pool

    yesterday = (moscow_now() - timedelta(days=1)).date()
    pool = await get_learning_pool()
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                '''SELECT user_id,
                       (check_in_at AT TIME ZONE 'Europe/Moscow')::DATE AS activity_date,
                       COUNT(*)::INTEGER AS raw_count
                 FROM learning.marathon_state
                 WHERE check_in_at >= $1::timestamptz
                   AND check_in_at < $2::timestamptz
                 GROUP BY user_id, (check_in_at AT TIME ZONE 'Europe/Moscow')::DATE''',
                datetime.combine(yesterday, datetime.min.time(), tzinfo=MOSCOW_TZ),
                datetime.combine(moscow_now().date(), datetime.min.time(), tzinfo=MOSCOW_TZ),
            )
        for row in rows:
            await save_marathon_activity(
                user_id=row["user_id"],
                activity_date=row["activity_date"],
                action_type="checkin",
                raw_count=row["raw_count"],
            )
        # Marker read by the check-in reminders: «aggregated, maybe zero rows»
        # differs from «the batch did not run» (РП-568 Ф16).
        await record_activity_batch_done(yesterday, len(rows))
        if rows:
            logger.info(f"[MarathonActivityBatch] Upserted {len(rows)} rows for {yesterday}")
        else:
            logger.info(f"[MarathonActivityBatch] No activity for {yesterday}")
    except Exception as e:
        logger.exception(f"[MarathonActivityBatch] Failed for {yesterday}: {e}")


async def _send_practice_nudges():
    """WP-330 Ф10.D v2: напоминания о практике — через +30 мин и +150 мин после доставки урока.

    Запускается каждые 10 мин. Для каждого пользователя — максимум 2 нуджа в день:
    - Первый  (+30 мин): ключ ...:30m  — в окне 30–150 мин после sent_at
    - Второй  (+150 мин): ключ ...:150m — через 150+ мин после sent_at

    Условия отправки: урок доставлен сегодня, практика не открыта, чек-ин не сделан.
    """
    from core.notification_service import enqueue, CLASS_CAPPED
    from db.queries.marathon_newcomer import get_users_for_practice_nudge

    if not _bot_token:
        return

    practice_users = await get_users_for_practice_nudge()
    if not practice_users:
        return

    now = moscow_now()
    for pu in practice_users:
        chat_id = pu['user_id']
        day = pu['day_number']
        sent_at = pu['sent_at']
        minutes_elapsed = (now - sent_at).total_seconds() / 60

        if minutes_elapsed >= 150:
            nudge_slot = '150m'
            text = (
                f"⏰ Занятие Дня {day} пришло несколько часов назад, практику ещё не открыли.\n\n"
                "Последний шанс сегодня — нажмите кнопку ниже:"
            )
        else:
            nudge_slot = '30m'
            text = (
                f"📚 Занятие Дня {day} уже ждёт вас. Осталось только перейти к практике!\n\n"
                "Нажмите кнопку ниже:"
            )

        # WP-418 Ф4 волна 1б: кнопка — канало-нейтральным actions (рендер в drain).
        # The lesson date is part of the key: a participant who passes the same
        # marathon day again later gets a new key, the journal keeps keys forever.
        nudge_key = f"marathon_practice_nudge:{chat_id}:{day}:{pu['lesson_date']}:{nudge_slot}"
        try:
            res = await enqueue(
                chat_id, CLASS_CAPPED,
                {
                    "text": text,
                    "format": "markdown",
                    "actions": [{
                        "label": "✏️ Перейти к практике",
                        "action": f"marathon_practice:{day}",
                    }],
                },
                dedup_key=nudge_key, journal_key=nudge_key,
                journal_type='marathon_practice_nudge',
            )
        except Exception as e:
            logger.warning(f"[PracticeNudge] Failed to enqueue for {chat_id}: {e}")
            continue
        if res["status"] == "queued":
            logger.info(f"[PracticeNudge] Queued {nudge_slot} nudge for {chat_id} day {day}")


async def _send_marathon_weekly_digest(*, retry: bool = False):
    """Deliver Sunday's digest through exactly one route per recipient and week."""
    from core.marathon_digest_delivery import DigestCenter, finish_digest, plan_digest
    from db.queries.marathon_newcomer import get_active_marathon_users, get_checkins

    if not _bot_token:
        return
    center = DigestCenter.load()
    if retry and center is None:
        return

    users = await get_active_marathon_users()
    if not users:
        return

    bot = Bot(token=_bot_token)
    week = moscow_now().strftime('%Y-W%W')
    direct = center_completed = failed = 0
    try:
        for user in users:
            chat_id = user['user_id']
            current_day = user['current_day']
            if current_day == 0:
                continue
            try:
                plan = await plan_digest(center, chat_id, week, retry=retry)
                if plan is None:
                    continue
                route, account_id = plan
                checkins = await get_checkins(chat_id)
                last_state = checkins[-1]['state'] if checkins else None
                state_labels = {'chaos': '😵 Хаос', 'stuck': '🧱 Тупик', 'turn': '🔁 Поворот'}
                last_state_label = state_labels.get(last_state, last_state) if last_state else "ещё нет"
                total_checkins = user['total_checkins']
                missed = max(0, current_day - total_checkins)
                body = (
                    f"📅 День марафона: {current_day} / 14\n"
                    f"🌙 Чек-инов: {total_checkins}\n"
                    f"❌ Пропущено чек-инов: {missed}\n"
                    f"🎯 Последнее состояние: {last_state_label}\n\n"
                )
                if missed == 0:
                    body += "Отличная неделя! Ритм выдержан. 💪"
                elif missed <= 2:
                    body += "Неплохо, но можно добавить стабильности. Продолжаем?"
                else:
                    body += "Было сложно, но ты всё ещё в марафоне. Важно — не останавливаться."

                if route == "center":
                    assert center is not None and account_id is not None
                    await center.submit(week, account_id, "📊 Итоги недели марафона", body)
                    await finish_digest(chat_id, week, account_id)
                    center_completed += 1
                else:
                    await bot.send_message(chat_id, f"📊 *Итоги недели марафона*\n\n{body}", parse_mode="Markdown")
                    direct += 1
            except Exception as exc:
                failed += 1
                if _is_user_unavailable(exc):
                    await _handle_unavailable_user(chat_id, "marathon digest")
                else:
                    logger.warning("[MarathonDigest] Delivery attempt failed (%s)", type(exc).__name__)
    finally:
        await bot.session.close()
    if not retry or direct or center_completed or failed:
        logger.info(
            "[MarathonDigest] Week %s: direct=%d center_completed=%d failed=%d",
            week, direct, center_completed, failed,
        )


async def _send_mentorship_disclaimer():
    """WP-578: обнаружение согласия, способ 1 из 3 (решение пилота 17.09).

    Раз в MENTORSHIP_DISCLAIMER_DAYS дней публикует в каждой зарегистрированной
    группе потока (public.stream_chat) сообщение с кнопкой согласия — та же
    формулировка и клавиатура, что у /mentor_consent (handlers/mentorship.py).
    Дедуп через notification_log (§10.10): ключ меняется ровно раз в N дней
    на чат, без отдельной колонки "когда отправлено в последний раз".
    """
    from db.queries.mentorship import list_active_stream_chats
    from db.queries.notifications import try_insert_notification
    from handlers.mentorship import CONSENT_PROMPT_TEXT, consent_keyboard

    if not _bot_token:
        return

    chats = await list_active_stream_chats()
    if not chats:
        return

    bot = Bot(token=_bot_token)
    period_bucket = int(time.time() // 86400) // MENTORSHIP_DISCLAIMER_DAYS
    try:
        for telegram_chat_id, stream_id in chats:
            dedup_key = f"mentorship_disclaimer:{telegram_chat_id}:{period_bucket}"
            if not await try_insert_notification(telegram_chat_id, 'mentorship_disclaimer', dedup_key):
                continue
            try:
                await bot.send_message(telegram_chat_id, CONSENT_PROMPT_TEXT, reply_markup=consent_keyboard())
                logger.info(f"[MentorshipDisclaimer] Sent to chat={telegram_chat_id} stream={stream_id}")
            except Exception as e:
                logger.warning(f"[MentorshipDisclaimer] Failed to send to chat={telegram_chat_id}: {e}")
    finally:
        await bot.session.close()


async def _check_marathon_split_delivery():
    """WP-330 С5 watchdog: убедиться что split-формат уроков уехал утром 31 мая.

    Запускается каждые 30 мин в окне 04:00–06:30 МСК 31 мая 2026.
    Если за последние 60 мин 0 lesson_practice-доставок с content_text IS NULL
    (=split-путь) — алерт в MENTOR_CHANNEL_ID.

    Read-only для user state (§10.10b). Dedup per-window через notification_log
    (§10.10). Auto-noop после окна — функция остаётся в коде до W22-close, потом
    удаляется отдельным коммитом.
    """
    from db.queries.notifications import try_insert_notification
    from db.connection import get_learning_pool

    if not MENTOR_CHANNEL_ID or not _bot_token:
        _warn_if_no_mentor_channel()
        return

    now = moscow_now()
    if now.date() != _WP330_C5_WATCHDOG_DATE:
        return
    if not (4 <= now.hour <= 6):
        return

    # Кумулятивный счёт с 04:00 МСК сегодня — иначе sliding 60-мин окно
    # даёт false-positive в поздних слотах (06:05/06:35), если все доставки
    # прошли в 04:00–05:00. См. peer-review 2026-05-30-34, High #1.
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT
                count(*) FILTER (WHERE content_text IS NULL)     AS split,
                count(*) FILTER (WHERE content_text IS NOT NULL) AS legacy
              FROM learning.marathon_queue
             WHERE status = 'sent'
               AND content_type = 'lesson_practice'
               AND sent_at >= DATE_TRUNC('day', NOW() AT TIME ZONE 'Europe/Moscow')
                            + INTERVAL '4 hours'
        """)
    split = int(row['split'] or 0)
    legacy = int(row['legacy'] or 0)

    window_key = f"marathon_split_watchdog:{now.strftime('%Y-%m-%d-%H%M')}"
    logger.info(f"[MarathonSplitWatchdog] window={window_key} split={split} legacy={legacy}")

    if split > 0:
        return

    if not await try_insert_notification(MENTOR_CHANNEL_ID, 'marathon_split_watchdog', window_key):
        return

    bot = Bot(token=_bot_token)
    try:
        await bot.send_message(
            MENTOR_CHANNEL_ID,
            "🚨 *WP-330 С5 watchdog*\n\n"  # nosec B608 (message text, not executed SQL)
            f"Окно `{now.strftime('%H:%M')}` МСК 31 мая: с 04:00 МСК сегодня 0 split-доставок "
            f"(legacy={legacy}). Migration не сработала или cron спит. Проверь:\n"
            "• `git log -1 --oneline new-architecture` — С2 (c5820ea) на проде?\n"
            "• `SELECT count(*) FROM learning.marathon_queue WHERE status='pending' "
            "AND content_text IS NULL AND content_type='lesson_practice'` ≥ 1?\n"
            "• Railway logs `[MarathonQueue]` за последний час",
            parse_mode="Markdown",
        )
        logger.warning(f"[MarathonSplitWatchdog] Alert sent: 0 split deliveries in last 60 min (legacy={legacy})")
    finally:
        await bot.session.close()


def _build_marathon_message(content_type: str, day: int, content_ref: str | None, content_text: str | None, intern: dict | None = None) -> str | None:
    """Собрать текст сообщения из кэша или ref.

    WP-330 С9a: intern опционален; если передан — get_day_text применяет routing
    по study_duration/complexity_level и возвращает одну из 4 версий.
    """
    if content_text:
        return content_text
    if content_ref:
        return f"📚 *День {day}*\n\n[Открыть материал]({content_ref})"
    # WP-330 Ф2.6: читаем из marathon-content.json
    # WP-330 Ф10.B + С9a: routing по профилю → long_complex/short_simple/etc.
    from core.marathon_content import get_day_text
    templates = {
        'lesson_practice': f"📚 *День {day}*\n\nСегодняшнее занятие и практика готовы!",
        'checkin': f"🌙 *День {day} — Вечерний чек-ин*\n\nКак прошёл день? Нажми 😵 / 🧱 / 🔁",
    }
    if content_type == 'lesson_practice':
        lesson = (
            get_day_text(day, 'lesson', intern=intern)
            or get_day_text(day, 'lesson')
        )
        practice = (
            get_day_text(day, 'practice', intern=intern)
            or get_day_text(day, 'practice')
        )
        if lesson and practice:
            message = f"{lesson}\n\n{practice}"
            faq = get_day_text(day, 'faq_hint')
            if faq:
                message += f"\n\n{faq}"
            return message
        return lesson or practice or templates['lesson_practice']
    text = get_day_text(day, content_type)
    if text:
        return text
    return templates.get(content_type)


# --- Blocked user detection ---

_USER_UNAVAILABLE_PHRASES = (
    'blocked', 'deactivated', 'chat not found', 'forbidden',
    'user is deactivated', 'have no rights', 'bot was kicked',
    'not enough rights', 'chat_not_found', 'bot_blocked',
)


def _is_user_unavailable(error: Exception) -> bool:
    """Check if Telegram error indicates user is permanently unreachable."""
    error_msg = str(error).lower()
    return any(phrase in error_msg for phrase in _USER_UNAVAILABLE_PHRASES)


async def _handle_unavailable_user(chat_id: int, context: str = ""):
    """Mark user as blocked and log."""
    from db.queries.users import mark_bot_blocked
    await mark_bot_blocked(chat_id)
    logger.warning(f"[Scheduler] User {chat_id} unavailable ({context}), marked as blocked")
    try:
        from db.queries.marathon_newcomer import clear_marathon_queue
        await clear_marathon_queue(chat_id)
        logger.info(f"[Scheduler] Cleared marathon queue for blocked user {chat_id}")
    except Exception as e:
        logger.error(f"[Scheduler] Failed to clear marathon queue for {chat_id}: {e}")


async def _recheck_blocked_users():
    """Проверить заблокированных пользователей с истёкшим next_retry.
    
    BFS2: Без probe-сообщений — только проверяем, не написал ли пользователь
    сам (last_active_date изменился). Если написал — разблокируем.
    """
    from db.queries.users import get_users_to_recheck
    from db.queries.users import get_intern
    from db.queries.users import clear_bot_blocked

    chat_ids = await get_users_to_recheck()
    if not chat_ids:
        return

    logger.info(f"[BlockedUser] Rechecking {len(chat_ids)} blocked users")
    cleared = 0
    for chat_id in chat_ids:
        try:
            intern = await get_intern(chat_id)
            # Если last_active_date обновился после bot_blocked_at — пользователь снова активен
            blocked_at = intern.get("bot_blocked_at")
            last_active = intern.get("last_active_date")
            if blocked_at and last_active and last_active > blocked_at.date():
                await clear_bot_blocked(chat_id)
                logger.info(f"[BlockedUser] Auto-cleared block for {chat_id} (new activity {last_active})")
                cleared += 1
            else:
                # Продлеваем recheck на +1 день
                from db.connection import get_pool
                pool = await get_pool()
                async with pool.acquire() as conn:
                    await conn.execute(
                        """UPDATE development.user_state
                           SET bot_recheck_at = (NOW() AT TIME ZONE 'utc') + interval '1 day'
                           WHERE chat_id = $1""",
                        chat_id,
                    )
        except Exception as e:
            logger.error(f"[BlockedUser] Recheck failed for {chat_id}: {e}")

    logger.info(f"[BlockedUser] Recheck complete: {cleared}/{len(chat_ids)} cleared")


def init_scheduler(bot_dispatcher, aiogram_dispatcher, bot_token: str) -> AsyncIOScheduler:
    """Инициализировать и вернуть планировщик.

    Args:
        bot_dispatcher: core.dispatcher.Dispatcher (SM routing)
        aiogram_dispatcher: aiogram Dispatcher (FSM storage)
        bot_token: Telegram bot token
    """
    # DISABLE_SCHEDULER=true — отключает scheduler (для тестовых инстансов с общей БД).
    # WARNING, не INFO: флаг гасит весь планировщик разом (доставку марафона,
    # дайджесты, нуджи, health-пробы и т.д.), не только один job — незаметный
    # дрейф этого флага на живом хостинге стоил боту суток простоя рассылки,
    # прежде чем кто-то заметил строку в логе (WP-117/WP-562, 05.09.2026).
    if os.getenv("DISABLE_SCHEDULER", "false").lower() == "true":
        logger.warning("[Scheduler] DISABLE_SCHEDULER=true — ВЕСЬ планировщик отключён (все задачи, не только рассылка)")
        return None

    global _scheduler, _bot_dispatcher, _aiogram_dispatcher, _bot_token, _bot_id
    _bot_dispatcher = bot_dispatcher
    _aiogram_dispatcher = aiogram_dispatcher
    _bot_token = bot_token
    _bot_id = int(bot_token.split(':')[0])

    _scheduler = AsyncIOScheduler(timezone=MOSCOW_TZ)
    _scheduler.add_job(scheduled_check, 'cron', minute='*', max_instances=2)
    _scheduler.add_job(pre_generate_upcoming, 'cron', minute='*', max_instances=2)  # Pre-gen за 3ч до доставки
    _scheduler.add_job(_neon_keep_alive, 'cron', minute='*/2')  # Keep-alive каждые 2 мин (WP-7: 4 мин оставлял окно для cold-start алертов на /start и cb:slot_daily)
    if DELIVERY_LAYER_ENABLED:
        _scheduler.add_job(_drain_delivery_queue, 'cron', minute='*', max_instances=1)  # WP-418 Ф3: дренаж очереди Доставщика
        logger.info("[Scheduler] Delivery layer (WP-418) drain enabled")
    # WP-418 Ф4: сторож очереди — БЕЗ гейта флага: ловит именно «точки мигрированы,
    # дренаж выключен» (плюс «drain падает»). Fail-open внутри.
    _scheduler.add_job(_watch_delivery_queue, 'cron', minute='*/10', max_instances=1)
    _scheduler.add_job(_drain_event_outbox, 'cron', minute='*', max_instances=1)  # WP-567 Ф3в: дожим event_outbox
    _scheduler.add_job(_watch_event_outbox, 'cron', minute='*/10', max_instances=1)  # WP-567 Ф3в: сторож event_outbox
    _scheduler.add_job(_better_stack_heartbeat, 'cron', minute='*')  # WP-244: heartbeat ping каждую минуту
    if os.getenv("LINK_TRANSFER_ENABLED", "false").lower() == "true":
        _scheduler.add_job(_expire_link_transfers, 'cron', minute='*/15', max_instances=1)  # WP-554 Ф17
    if os.getenv("NC_KIND_STATE_ENABLED") == "true":
        _scheduler.add_job(  # WP-568 Ф19 Э4б: досылка нажатий «не присылать такое» в Центр
            _sync_nc_kind_presses, 'interval',
            seconds=int(os.getenv("NC_KIND_SYNC_INTERVAL_S", "60")), max_instances=1,
        )
    # DISABLE_DISCOURSE_PUBLISHER=true — отключает автопубликацию в клуб (systemsworld.club),
    # оставляя остальной scheduler активным. Нужно для инстансов, подключённых к общей с прод
    # базе publication/community (напр. пилотный бот) — иначе два бота публикуют один и тот же
    # пост параллельно (инцидент: дубли постов в клубе, май-июль 2026).
    if os.getenv("DISABLE_DISCOURSE_PUBLISHER", "false").lower() == "true":
        logger.info("[Scheduler] DISABLE_DISCOURSE_PUBLISHER=true — автопубликация в клуб отключена")
    else:
        _scheduler.add_job(_discourse_scheduled_publish, 'cron', minute='7,37', max_instances=1)  # Discourse: scheduled posts (offset from :00/:30)
        _scheduler.add_job(_smart_publisher_scan, 'cron', hour=5, minute=7)  # Publisher: daily scan 05:07 MSK (after strategist ~04:00)
        # Startup scan: компенсация пропущенного cron при редеплое после 05:07 MSK (cooldown предотвращает дубли)
        _scheduler.add_job(_smart_publisher_scan, 'date', run_date=datetime.now(MOSCOW_TZ) + timedelta(minutes=2), id='publisher_startup_scan', kwargs={'notify': False})
        # Publisher backfill: еженедельный проход без 14-дневного окна (P-16) — подбирает
        # посты, ставшие ready позже своего окна ежедневного скана, до этого зависавшие
        # в ready навсегда (найдено 31.08, ~40 постов с февраля). notify=False — Queue
        # Watch уже покрыт ежедневным сканом, повторное уведомление по воскресеньям лишнее.
        _scheduler.add_job(_smart_publisher_scan, 'cron', day_of_week='sun', hour=6, minute=17, kwargs={'backfill': True, 'notify': False})
    _scheduler.add_job(_discourse_check_comments, 'cron', minute='3')  # Discourse: comment polling (1x/hour, was 4x — rate limit 429)
    _scheduler.add_job(_send_slot_daily_prompt, 'cron', hour=19, minute=0)  # WP-310 Ф13c: slot prompt 22:00 МСК (= 19:00 UTC)
    _scheduler.add_job(_process_marathon_queue, 'cron', minute='*/10')  # WP-330: новичок-марафон очередь
    _scheduler.add_job(_send_practice_nudges, 'cron', minute='*/10')  # WP-330 Ф10.D: нуджи +30/+150 мин после доставки
    _scheduler.add_job(_process_marathon_activity_batch, 'cron', hour=3, minute=0)  # WP-253: nightly activity aggregation
    _scheduler.add_job(_send_mentorship_disclaimer, 'cron', hour=10, minute=13)  # WP-578: обнаружение согласия способ 1, дедуп сам держит каденцию раз в MENTORSHIP_DISCLAIMER_DAYS
    _scheduler.add_job(_check_marathon_missed_checkins, 'cron', hour='*/6')  # WP-330 P1: алерты наставникам о пропусках
    _scheduler.add_job(_send_marathon_nudges, 'cron', hour=10, minute=0)  # WP-330 P2: nudge при пропуске
    _scheduler.add_job(_send_marathon_weekly_digest, 'cron', day_of_week='sun', hour=18, minute=0)  # WP-330 P2: digest вс 18:00
    _scheduler.add_job(
        _send_marathon_weekly_digest, 'cron', day_of_week='sun', hour='18-23', minute='15,30,45',
        kwargs={'retry': True}, max_instances=1,
    )
    _scheduler.add_job(_check_marathon_split_delivery, 'cron', hour='4,5,6', minute='5,35', id='marathon_split_watchdog', max_instances=1)  # WP-330 С5: split rollout watchdog (auto-noop вне 31.05 04:00-06:30 МСК)
    _scheduler.add_job(_recheck_blocked_users, 'cron', hour=6, minute=0)  # BFS2: recheck blocked users daily 06:00
    _scheduler.add_job(_rollback_expired_burn_reservations, 'cron', minute='*/5')  # WP-327: откат «зависших» резервов баллов (>30 мин)
    _scheduler.add_job(_confirm_pending_course_payments, 'cron', minute='*/10', max_instances=1)  # WP-446 Ф3b: проактивное подтверждение курсовых резервов
    _scheduler.add_job(_check_pending_internship_payments, 'cron', minute='*/2', max_instances=1)  # WP-5: доставка ссылки на чат после оплаты INTERNSHIP (нет вебхука от Aisystant)

    _scheduler.add_job(_discourse_typing_collect, 'cron', hour=3, minute=30)   # WP-327 Phase 3б: Discourse typing collection 03:30 UTC
    _scheduler.add_job(_discourse_typing_collect, 'cron', hour=17, minute=0)  # WP-327 Phase 3б: второй запуск 20:00 МСК
    _scheduler.add_job(_wakatime_typing_collect, 'cron', hour=22, minute=0)   # WP-327 Phase 4: WakaTime typing 22:00 UTC
    _scheduler.add_job(_refresh_subscribers_snapshot, 'cron', hour=1, minute=0)  # WP-327 Этап 13: subscribers snapshot 01:00 UTC (04:00 МСК)
    _scheduler.add_job(_claude_health_probe, 'interval', minutes=5, id='claude_health_probe', max_instances=1)  # WP-7: canary probe
    _scheduler.add_job(_check_retry_storm, 'interval', minutes=5, id='check_retry_storm', max_instances=1)  # BE5: retry storm detector (id без retry_-префикса — иначе детектор считает себя в storm:1)
    # WP-268 Phase 4+: _dt_sync_engagement отключён — читает development.* views из старого aist_bot Neon
    # (development.engagement, development.user_events), которых нет в Railway Postgres bot_data.
    # Новая архитектура: projection-worker (WP-270) → indicators.calculated_profile (Neon).
    # _scheduler.add_job(_dt_sync_engagement, 'cron', hour=4, minute=30)
    _scheduler.start()

    # One-time cleanup: обнулить question_content с текстом ошибки (bug fix)
    _scheduler.add_job(cleanup_error_questions, 'date', run_date=datetime.now(MOSCOW_TZ) + timedelta(seconds=30), id='cleanup_error_questions')


    # WP-327 Этап 13: startup fallback — заполнить snapshot для сегодня если бот стартовал после полуночи до 01:00 UTC
    _scheduler.add_job(_refresh_subscribers_snapshot, 'date', run_date=datetime.now(MOSCOW_TZ) + timedelta(seconds=60), id='subscribers_snapshot_startup')

    logger.info("[Scheduler] Планировщик инициализирован (+ Neon keep-alive + pre-gen + Discourse + publisher startup scan)")
    return _scheduler


PREGEN_HOURS_AHEAD = 3


async def _generate_and_save_content(chat_id: int, intern: dict, topic_index: int) -> bool:
    """Сгенерировать урок+вопрос+практику и сохранить в marathon_content.

    Извлечённая логика из send_scheduled_topic() — используется и для пре-генерации,
    и как fallback при доставке.

    Returns:
        True если урок успешно сгенерирован и сохранён.
    """
    from clients import claude
    from core.topics import get_topic, get_topics_for_day, TOPICS

    topic = get_topic(topic_index)
    if not topic:
        return False

    bloom_level = intern.get('complexity_level', 1) or intern.get('bloom_level', 1) or 1

    # Генерируем все 3 типа параллельно (gateway_mcp используется внутри generate_content)
    lesson_task = claude.generate_content(
        topic=topic, intern=intern
    )
    question_task = claude.generate_question(
        topic=topic, intern=intern, bloom_level=bloom_level
    )
    practice_task = claude.generate_practice_intro(
        topic=topic, intern=intern
    )

    results = await asyncio.wait_for(
        asyncio.gather(lesson_task, question_task, practice_task, return_exceptions=True),
        timeout=120,
    )

    lesson_content = results[0] if not isinstance(results[0], Exception) else None
    question_content = results[1] if not isinstance(results[1], Exception) else None
    practice_content = results[2] if not isinstance(results[2], Exception) else None

    # Валидация длины: пропорциональная проверка по Content Budget Model
    # calc_words даёт целевые слова, ×5 ≈ символы, порог 30% от ожидаемого
    from config import calc_words
    study_dur = intern.get('study_duration', 15)
    expected_chars = calc_words(study_dur, bloom_level) * 5
    min_chars = max(200, int(expected_chars * 0.3))

    if lesson_content is not None and len(lesson_content) < min_chars:
        logger.error(
            f"[PreGen] Lesson too short ({len(lesson_content)} chars, "
            f"min {min_chars}, expected ~{expected_chars}) for {chat_id}, "
            f"topic {topic_index} — likely partial or error fallback"
        )
        lesson_content = None

    if isinstance(results[1], Exception):
        logger.warning(f"[PreGen] Question generation failed for {chat_id}: {results[1]}")
    if isinstance(results[2], Exception):
        logger.warning(f"[PreGen] Practice generation failed for {chat_id}: {results[2]}")

    # Сохраняем всё что удалось (вопрос/практика сохраняются даже без урока)
    has_any = lesson_content or question_content or practice_content
    if not has_any:
        return False

    await save_marathon_content(
        chat_id=chat_id,
        topic_index=topic_index,
        lesson_content=lesson_content,
        question_content=question_content,
        practice_content=practice_content,
        bloom_level=bloom_level,
    )

    if lesson_content is None:
        logger.warning(f"[PreGen] Lesson failed but saved question/practice for {chat_id}, topic {topic_index}")
        return False  # Lesson still missing — pre-gen incomplete

    # Pre-gen для парной темы того же дня (theory→practice)
    completed = set(intern.get('completed_topics', []))
    same_day_topics = get_topics_for_day(topic['day'])
    for pair_topic in same_day_topics:
        pair_idx = next(
            (i for i, t_item in enumerate(TOPICS) if t_item['id'] == pair_topic['id']),
            None,
        )
        if pair_idx is not None and pair_idx != topic_index and pair_idx not in completed:
            try:
                pair_results = await asyncio.wait_for(
                    asyncio.gather(
                        claude.generate_content(topic=pair_topic, intern=intern),
                        claude.generate_question(topic=pair_topic, intern=intern, bloom_level=bloom_level),
                        claude.generate_practice_intro(topic=pair_topic, intern=intern),
                        return_exceptions=True,
                    ),
                    timeout=120,
                )
                await save_marathon_content(
                    chat_id=chat_id,
                    topic_index=pair_idx,
                    lesson_content=pair_results[0] if not isinstance(pair_results[0], Exception) else None,
                    question_content=pair_results[1] if not isinstance(pair_results[1], Exception) else None,
                    practice_content=pair_results[2] if not isinstance(pair_results[2], Exception) else None,
                    bloom_level=bloom_level,
                )
                logger.info(f"[PreGen] Pair content saved for {chat_id}, topic {pair_idx} (day {topic['day']})")
            except Exception as e:
                logger.warning(f"[PreGen] Pair pre-gen failed for {chat_id}, topic {pair_idx}: {e}")

    return True


async def pregen_next_for_user(chat_id: int, intern: dict, current_topic_index: int):
    """Look-ahead: пре-генерация следующей темы после текущей (fire-and-forget).

    Вызывается из lesson.py / task.py после доставки контента пользователю.
    Если следующая тема уже пре-генерирована — пропускаем.
    Rule 10.19: Look-ahead pre-gen при доставке контента.
    """
    if is_api_degraded():
        logger.info(f"[LookAhead] Claude API degraded, skip look-ahead for {chat_id}")
        return

    from core.topics import get_available_topics

    try:
        available = get_available_topics(intern)
        # Найти следующие темы после текущей
        next_topics = [
            (idx, topic) for idx, topic in available
            if idx > current_topic_index
        ][:2]  # максимум 2 look-ahead

        if not next_topics:
            return

        for next_idx, _ in next_topics:
            existing = await get_marathon_content(chat_id, next_idx)
            if existing and existing.get('lesson_content') and len(existing['lesson_content']) > 200:
                continue  # уже есть
            success = await _generate_and_save_content(chat_id, intern, next_idx)
            if success:
                logger.info(f"[LookAhead] Pre-generated topic {next_idx} for {chat_id}")
            break  # генерируем только одну тему за раз (не блокировать API)

    except Exception as e:
        logger.warning(f"[LookAhead] Failed for {chat_id}: {e}")


async def pre_generate_upcoming():
    """Пре-генерация контента марафона за PREGEN_HOURS_AHEAD часов до доставки.

    Запускается каждую минуту. Находит пользователей, чьё schedule_time наступит
    через 3 часа, и генерирует контент заранее — чтобы в момент доставки
    не нагружать Claude API.
    """
    now = moscow_now()
    target = now + timedelta(hours=PREGEN_HOURS_AHEAD)

    users = await get_marathon_users_at_time(target.hour, target.minute)
    if not users:
        return

    from core.topics import get_next_topic_index

    logger.info(f"[PreGen] Found {len(users)} marathon users for {target.hour:02d}:{target.minute:02d} "
                f"(delivery in {PREGEN_HOURS_AHEAD}h)")

    sem = asyncio.Semaphore(20)

    async def _pregen_one(chat_id: int):
        async with sem:
            if is_api_degraded():
                logger.info(f"[PreGen] Claude API degraded, skip pre-gen for {chat_id}")
                return
            try:
                intern = await get_intern(chat_id)
                if not intern or intern.get('marathon_status') != 'active':
                    return

                topic_index = get_next_topic_index(intern)
                if topic_index is None:
                    return

                # Уже пре-генерирован?
                existing = await get_marathon_content(chat_id, topic_index)
                if existing and existing.get('status') == 'pending':
                    return

                success = await _generate_and_save_content(chat_id, intern, topic_index)
                if success:
                    logger.info(f"[PreGen] Content ready for {chat_id}, topic {topic_index}")
                else:
                    _schedule_retry(chat_id, 'marathon')
            except asyncio.TimeoutError:
                logger.error(f"[PreGen] Timeout for {chat_id}")
                _schedule_retry(chat_id, 'marathon')
            except Exception as e:
                logger.error(f"[PreGen] Error for {chat_id}: {e}")
                _schedule_retry(chat_id, 'marathon')

    await asyncio.gather(*[_pregen_one(cid) for cid in users])


def feed_notification_keyboard(lang: str):
    """Keyboard of the daily digest notification: open it, or pause the feed (WP-5 F76)."""
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"📖 {t('buttons.get_digest', lang)}", callback_data="feed_get_digest")],
        [InlineKeyboardButton(text=t('buttons.feed_disable_digest', lang), callback_data=PAUSE_CALLBACK)],
    ])


async def pre_generate_feed_digest(chat_id: int, bot: Bot):
    """Пре-генерация дайджеста Ленты и отправка уведомления.

    Паттерн аналогичен send_scheduled_topic() для Марафона:
    1. Validate feed active + week active
    2. Check: сессия на сегодня уже есть → skip
    3. Generate: generate_multi_topic_digest()
    4. Save: create_feed_session(status='pending')
    5. Send notification: кнопки «Получить дайджест» и «Отключить дайджест»
    """
    from engines.feed.planner import generate_multi_topic_digest
    from config import FeedWeekStatus, FEED_SESSION_DURATION_MAX, FEED_SESSION_DURATION_MIN

    intern = await get_intern(chat_id)
    if not intern:
        return

    lang = intern.get('language', 'ru') or 'ru'
    feed_status = intern.get('feed_status', 'not_started')

    if feed_status != 'active':
        return

    # Проверяем активную неделю
    week = await get_current_feed_week(chat_id)
    if not week:
        logger.info(f"[Scheduler] Feed: {chat_id} — no week, skip")
        return

    # Continuous mode: re-activate completed weeks
    if week.get('status') == FeedWeekStatus.COMPLETED:
        await update_feed_week(week['id'], {'status': FeedWeekStatus.ACTIVE})
        week['status'] = FeedWeekStatus.ACTIVE
        logger.info(f"[Scheduler] Feed: re-activated completed week {week['id']} for {chat_id}")

    if week.get('status') != FeedWeekStatus.ACTIVE:
        logger.info(f"[Scheduler] Feed: {chat_id} — week status {week.get('status')}, skip")
        return

    # Авто-экспайр незакрытых сессий за прошлые дни (замкнутый lifecycle)
    await expire_old_feed_sessions(chat_id)

    # Если сессия на сегодня уже есть — не генерируем повторно
    today = moscow_today()
    existing = await get_feed_session(week['id'], today)
    if existing:
        logger.info(f"[Scheduler] Feed: {chat_id} — session for today exists (status={existing.get('status')}), skip")
        return

    topics = week.get('accepted_topics', [])
    if not topics:
        logger.info(f"[Scheduler] Feed: {chat_id} — no topics selected, skip")
        return

    depth_level = week.get('current_day', 1)
    duration = intern.get('feed_duration', FEED_SESSION_DURATION_MAX)
    if not duration or duration < FEED_SESSION_DURATION_MIN:
        duration = (FEED_SESSION_DURATION_MIN + FEED_SESSION_DURATION_MAX) // 2

    # ─── Пре-генерация дайджеста ───
    try:
        content = await asyncio.wait_for(
            generate_multi_topic_digest(
                topics=topics,
                intern=intern,
                duration=duration,
                depth_level=depth_level,
            ),
            timeout=120,
        )

        if not content or not content.get('main_content'):
            logger.error(f"[Scheduler] Feed: digest generation returned empty for {chat_id}")
            _schedule_retry(chat_id, 'feed')
            return

        # Сохраняем как pending (не показана пользователю)
        topics_title = ", ".join(topics)
        session = await create_feed_session(
            week_id=week['id'],
            day_number=depth_level,
            topic_title=topics_title,
            content=content,
            session_date=today,
            status='pending',
        )
        if not session:
            # UPSERT returned None → active/completed session already exists (race condition guard)
            logger.info(f"[Scheduler] Feed: session already exists for {chat_id} today (UPSERT skip)")
            return
        logger.info(f"[Scheduler] Feed: pre-generated digest for {chat_id} "
                     f"(topics: {topics_title}, depth: {depth_level})")

    except asyncio.TimeoutError:
        logger.error(f"[Scheduler] Feed: pre-generation timeout (120s) for {chat_id}")
        _schedule_retry(chat_id, 'feed')
        return
    except Exception as e:
        logger.error(f"[Scheduler] Feed: pre-generation error for {chat_id}: {e}")
        _schedule_retry(chat_id, 'feed')
        return

    # Перепроверяем перед отправкой: другой поток мог уже отправить (race guard)
    recheck = await get_feed_session(week['id'], today)
    if recheck and recheck.get('status') != 'pending':
        logger.info(f"[Scheduler] Feed: {chat_id} — session already active/completed before notification, skip")
        return

    # WP-5 F76: the reader may have paused the feed while the digest was being generated.
    fresh = await get_intern(chat_id)
    if (fresh or {}).get('feed_status') != 'active':
        logger.info(f"[Scheduler] Feed: {chat_id} — feed paused during generation, notification skipped")
        return

    # WP-152: idempotency через notification_log
    from db.queries.notifications import try_insert_notification
    today_str = today.strftime('%Y-%m-%d')
    feed_key = f"feed_digest:{chat_id}:{today_str}"
    if not await try_insert_notification(chat_id, 'feed_digest', feed_key):
        logger.info(f"[Scheduler] Feed digest already sent to {chat_id} today, skip")
        return

    # Отправляем уведомление с кнопками «Получить дайджест» и «Отключить дайджест»
    keyboard = feed_notification_keyboard(lang)

    try:
        await bot.send_message(
            chat_id,
            f"*{t('reminders.feed_digest_reminder', lang)}*\n\n"
            f"{t('reminders.feed_digest_cta', lang)}",
            reply_markup=keyboard,
            parse_mode="Markdown"
        )
        logger.info(f"[Scheduler] Sent feed notification to {chat_id}")
    except Exception as e:
        if _is_user_unavailable(e):
            await _handle_unavailable_user(chat_id, "feed notification")
        else:
            logger.error(f"[Scheduler] Error sending feed notification to {chat_id}: {e}")


async def _check_retry_storm():
    """BE5: детектор retry-шторма — >10 retry jobs в очереди → TG-алерт."""
    if not _scheduler:
        return
    retry_jobs = [j for j in _scheduler.get_jobs() if j.id.startswith('retry_')]
    if len(retry_jobs) <= 10:
        return
    by_type = Counter(j.id.split('_')[1] for j in retry_jobs if '_' in j.id)
    lines = [f"  {k}: {v}" for k, v in by_type.items()]
    alert = (
        f"⚠️ <b>[Scheduler] Retry storm:</b> {len(retry_jobs)} jobs в очереди\n"
        + "\n".join(lines)
    )
    import os
    dev_chat_id = os.getenv("DEVELOPER_CHAT_ID")
    if not dev_chat_id or not _bot_token:
        logger.warning(f"[Scheduler] Retry storm detected ({len(retry_jobs)} jobs) but no dev_chat_id/token")
        return
    try:
        bot = Bot(token=_bot_token)
        await bot.send_message(int(dev_chat_id), alert, parse_mode="HTML")
        await bot.session.close()
    except Exception as e:
        logger.error(f"[Scheduler] Retry storm alert failed: {e}")
    logger.warning(f"[Scheduler] Retry storm: {len(retry_jobs)} retry jobs — {dict(by_type)}")


async def _get_blocked_chat_ids() -> set[int]:
    """WP-253 lift-and-shift: получить список заблокированных пользователей.

    После lift-and-shift таблица reminder в learning БД, user_state — в bot_data.
    Cross-DB JOIN невозможен → отдельный запрос к user_state pool.
    """
    from db.connection import get_pool as _get_user_state_pool
    user_state_pool = await _get_user_state_pool()
    async with user_state_pool.acquire() as conn:
        rows = await conn.fetch(
            'SELECT chat_id FROM development.user_state WHERE bot_blocked IS TRUE'
        )
    return {r['chat_id'] for r in rows}


async def send_user_reminder(chat_id: int, text: str, reminder_id: int) -> dict:
    """WP-320 Ф2: пользовательское напоминание (DP.SC.134) — через очередь доставки.

    see DP.SC.134, DP.ROLE.044. The user asked for it, so the class is
    transactional (no daily cap). The drain writes the journal and the
    reminder_delivered event only after Telegram accepted it (WP-568 F16 step 1b).
    """
    from core.notification_service import CLASS_TRANSACTIONAL

    key = f"user_remind:{chat_id}:{reminder_id}"
    return await _enqueue_reminder(
        chat_id, CLASS_TRANSACTIONAL, key,
        {"text": f"🔔 {text}", "format": "markdown",
         "meta": {"reminder_type": "custom", "reminder_id": reminder_id}},
    )


async def send_reminder(chat_id: int, reminder_type: str) -> Optional[dict]:
    """Legacy-напоминание «Получить урок» (+1h/+3h) — через очередь доставки.

    Returns None when nothing is due (new marathon engine, lesson already taken,
    marathon not started). An optional nudge: class capped, under the daily cap.
    """
    from core.notification_service import CLASS_CAPPED
    from core.topics import get_marathon_day, get_display_day

    intern = await get_intern(chat_id)
    lang = intern.get('language', 'ru') or 'ru' if intern else 'ru'

    # WP-330 cutover (Block MAR): пользователь на новом движке марафона → гасим legacy-напоминание.
    from db.queries.marathon_newcomer import is_on_newcomer_marathon
    if await is_on_newcomer_marathon(chat_id):
        logger.info(f"[Scheduler] {chat_id}: на новом движке марафона, гашу legacy-напоминание {reminder_type}")
        return None

    if get_topics_today(intern) > 0:
        return None

    marathon_day = get_marathon_day(intern)
    if marathon_day == 0:
        return None
    display_day = get_display_day(intern)

    if reminder_type == '+1h':
        text = (
            f"⏰ *{t('reminders.title', lang)}*\n\n"
            f"{t('reminders.day_waiting', lang, day=display_day)}\n\n"
            f"{t('reminders.two_topics_today', lang)}"
        )
    elif reminder_type == '+3h':
        text = (
            f"🔔 *{t('reminders.last_reminder', lang)}*\n\n"
            f"{t('reminders.day_not_started', lang, day=display_day)}\n\n"
            f"{t('reminders.regularity_tip', lang)}\n"
            f"{t('reminders.even_15_min', lang)}"
        )
    else:
        logger.warning(f"[Scheduler] unknown reminder type {reminder_type!r} for {chat_id}")
        return None

    key = f"reminder:{chat_id}:{moscow_now().strftime('%Y-%m-%d')}:{reminder_type}"
    return await _enqueue_reminder(
        chat_id, CLASS_CAPPED, key,
        {"text": text, "format": "markdown",
         "actions": [{"label": f"📚 {t('buttons.get_lesson', lang)}",
                      "action": "marathon_get_lesson"}],
         "meta": {"reminder_type": reminder_type, "marathon_day": marathon_day}},
    )


async def _enqueue_reminder(chat_id: int, klass: str, key: str, content_spec: dict) -> dict:
    """Queue one reminder under its stable key (the journal key of the old code).

    The key is unique per reminder, so a delivery the journal missed (its write
    failed after the send) still blocks a resend however late the retry comes.
    """
    from core.notification_service import (
        REMINDER_JOURNAL_TYPE, enqueue, was_queue_row_sent,
    )

    if await was_queue_row_sent(key):
        return {"notification_id": None, "status": "suppressed", "reason": "already-sent"}
    return await enqueue(
        chat_id, klass, content_spec,
        dedup_key=key, journal_key=key, journal_type=REMINDER_JOURNAL_TYPE,
    )


async def check_reminders():
    """Передать наступившие напоминания в очередь доставки.

    Order per reminder (WP-568 F16 step 1b): lock the row (FOR UPDATE SKIP LOCKED,
    so a concurrent scheduled_check skips it), queue it, then set sent = TRUE and
    commit. A crash after queueing leaves sent = FALSE; the retry hits the same
    key and is suppressed, so nothing is sent twice and nothing is lost.
    sent = TRUE means «handled»: queued, or finally suppressed (daily cap,
    opt-out, blocked) — the outcome of the delivery lives in the queue row.

    WP-253 lift-and-shift: таблица reminder в learning БД, user_state — в bot_data.
    Cross-DB JOIN невозможен → pre-fetch blocked chat_ids отдельным запросом.
    """
    from db.connection import get_learning_pool

    if not DELIVERY_LAYER_ENABLED:
        # Without the drain a queued reminder would be marked handled and never
        # leave; keep it unsent until the delivery layer is switched on.
        logger.error("[Scheduler] check_reminders: DELIVERY_LAYER_ENABLED is off, reminders held")
        return

    # scheduled_for is stored as UTC naive — compare with UTC, not Moscow time.
    now_naive = datetime.utcnow()

    try:
        blocked_ids = await _get_blocked_chat_ids()
    except Exception as e:
        logger.warning("[Scheduler] _get_blocked_chat_ids failed: %s — skipping block filter", e)
        blocked_ids = set()
    blocked_list = list(blocked_ids) if blocked_ids else [0]  # NULL-safe placeholder

    pool = await get_learning_pool()
    bot_data_pool = await get_pool()
    # Rows left unsent in this call (user blocked meanwhile, queueing failed):
    # without excluding them the loop would pick the same row again at once.
    skipped: list[int] = []

    async with pool.acquire() as conn:
        while True:
            async with conn.transaction():
                row = await conn.fetchrow(
                    '''SELECT r.id, r.chat_id, r.reminder_type, r.text,
                              COALESCE(r.fail_count, 0) AS fail_count
                       FROM public.reminder r
                       WHERE r.sent = FALSE AND r.scheduled_for <= $1
                         AND NOT (r.chat_id = ANY($2::bigint[]))
                         AND r.bot_id = $3
                         AND NOT (r.id = ANY($4::int[]))
                       ORDER BY r.scheduled_for
                       LIMIT 1
                       FOR UPDATE OF r SKIP LOCKED''',
                    now_naive, blocked_list, _bot_id, skipped or [0],
                )
                if not row:
                    return

                # TOCTOU guard: the user may have blocked the bot after the pre-fetch.
                # The reminder stays unsent for when they come back.
                is_blocked_now = await bot_data_pool.fetchval(
                    "SELECT bot_blocked FROM development.user_state WHERE chat_id = $1",
                    row['chat_id']
                )
                if is_blocked_now:
                    skipped.append(row['id'])
                    logger.info(f"[Scheduler] Reminder {row['id']} kept — user {row['chat_id']} blocked")
                    continue

                try:
                    if row['reminder_type'] == 'custom' and row['text']:
                        res = await send_user_reminder(row['chat_id'], row['text'], row['id'])
                    else:
                        res = await send_reminder(row['chat_id'], row['reminder_type'])
                except Exception as e:
                    # Queueing failed (database): nothing was handed over, retry later.
                    skipped.append(row['id'])
                    await _record_reminder_queue_failure(conn, row, e)
                    continue

                await conn.execute('UPDATE public.reminder SET sent = TRUE WHERE id = $1', row['id'])
                outcome = "nothing due" if res is None else f"{res['status']} {res.get('reason', '')}".rstrip()
                logger.info(f"Reminder {row['id']} ({row['reminder_type']}) to {row['chat_id']}: {outcome}")


async def _record_reminder_queue_failure(conn, row, error: Exception) -> None:
    """Count a failed hand-over; give up after the third one (as before the queue)."""
    attempt = row['fail_count'] + 1
    if attempt >= 3:
        await conn.execute(
            'UPDATE public.reminder SET sent = TRUE, fail_count = $2 WHERE id = $1',
            row['id'], attempt,
        )
        logger.error(f"Reminder {row['id']} to {row['chat_id']} failed 3 times, giving up: {error}")
    else:
        await conn.execute(
            'UPDATE public.reminder SET fail_count = $2 WHERE id = $1', row['id'], attempt,
        )
        logger.error(f"Failed to queue reminder {row['id']} for {row['chat_id']} "
                     f"(attempt {attempt}/3): {error}")


async def scheduled_check():
    """Проверка расписания каждую минуту."""
    now = moscow_now()
    time_str = f"{now.hour:02d}:{now.minute:02d}"

    # Логируем каждые 10 минут для подтверждения работы scheduler
    if now.minute % 10 == 0:
        logger.info(f"[Scheduler] Проверка в {time_str} MSK")

    scheduled = await get_all_scheduled_interns(now.hour, now.minute)

    if scheduled:
        logger.info(f"[Scheduler] {time_str} MSK — найдено {len(scheduled)} пользователей для отправки")
        bot = Bot(token=_bot_token)
        try:
            me = await bot.get_me()
            logger.info(f"[Scheduler] Bot ID: {bot.id}, username: {me.username}")

            async def _process_user(chat_id: int, send_type: str):
                """Обработка одного пользователя (marathon + feed).

                Tailor delivery (WP-149 Портной) удалена 11 мая 2026 (WP-301):
                бот = только Марафон + Лента + ссылки/напоминания. Персональное
                руководство доставляется через git-канал (личный репо пилота +
                GitHub App). См. /lesson + /lesson-close скиллы.
                """
                try:
                    if send_type in ('feed', 'both'):
                        await pre_generate_feed_digest(chat_id, bot)
                    logger.info(f"[Scheduler] Sent {send_type} to {chat_id}")
                except Exception as e:
                    if _is_user_unavailable(e):
                        await _handle_unavailable_user(chat_id, f"scheduled {send_type}")
                    else:
                        logger.error(f"[Scheduler] Ошибка отправки пользователю {chat_id}: {e}", exc_info=True)

            # Параллельная обработка пользователей (max 40 одновременно)
            # Telegram rate limit: 30 msg/sec, но Claude генерация (5-10с) stagger-ит сообщения
            sem = asyncio.Semaphore(40)

            async def _bounded(chat_id, send_type):
                async with sem:
                    await _process_user(chat_id, send_type)

            await asyncio.gather(*[_bounded(cid, st) for cid, st in scheduled])
        finally:
            await bot.session.close()

    # Проверяем напоминания. A lost database connection here must not skip the
    # feedback digests below; the next minute retries, the keys prevent duplicates.
    try:
        await check_reminders()
    except Exception as e:
        logger.exception(f"[Scheduler] check_reminders failed: {e}")

    # Дайджесты обратной связи для разработчика
    dev_chat_id = os.getenv("DEVELOPER_CHAT_ID")
    if dev_chat_id:
        try:
            dev_id = int(dev_chat_id)
            # 🟡 Ежедневный дайджест в 21:00 MSK
            if now.hour == 21 and now.minute == 0:
                await send_feedback_daily_digest(dev_id)
            # 🟢 Еженедельный дайджест Пн 10:00 MSK
            if now.weekday() == 0 and now.hour == 10 and now.minute == 0:
                await send_feedback_weekly_digest(dev_id)
        except (ValueError, Exception) as e:
            logger.error(f"[Scheduler] Feedback digest error: {e}")

    # 🎯 Milestone notifications (11:00 MSK daily — C3, DP.ARCH.002 § 12.5)
    if now.hour == 11 and now.minute == 0:
        try:
            await send_milestone_notifications()
        except Exception as e:
            logger.error(f"[Scheduler] Milestone notification error: {e}")

    # 📅 Event notifications (12:00 MSK daily — C7, DP.ARCH.002 § 12.7)
    if now.hour == 12 and now.minute == 0:
        try:
            await send_event_notifications()
        except Exception as e:
            logger.error(f"[Scheduler] Event notification error: {e}")

    # 🔔 Engagement nudges (13:00 MSK daily — WP-85 Phase 5C)
    if now.hour == 13 and now.minute == 0:
        try:
            await send_engagement_nudges()
        except Exception as e:
            logger.error(f"[Scheduler] Engagement nudge error: {e}")

    # 🔍 Schedule integrity check: 08:00 MSK daily — detect silent delivery failures
    if now.hour == 8 and now.minute == 0 and dev_chat_id:
        try:
            alert = await _check_schedule_integrity(now)
            if alert:
                bot = Bot(token=_bot_token)
                try:
                    await bot.send_message(int(dev_chat_id), alert, parse_mode="HTML")
                    logger.warning(f"[Scheduler] Schedule integrity alert sent")
                finally:
                    await bot.session.close()
        except Exception as e:
            logger.error(f"[Scheduler] Schedule integrity check error: {e}")

    # 🚨 Latency alert: проверяем каждые 15 минут
    if now.minute % 15 == 0 and dev_chat_id:
        try:
            from db.queries.traces import check_latency_alerts, check_nav_latency_alerts
            # Early-warning: nav-red precedes consultation-red by 2+ hours
            nav_alert = await check_nav_latency_alerts(minutes=15)
            if nav_alert:
                bot = Bot(token=_bot_token)
                try:
                    await bot.send_message(int(dev_chat_id), nav_alert, parse_mode="HTML")
                    logger.info("[Scheduler] Nav latency early-warning sent")
                finally:
                    await bot.session.close()
            # Main latency alert (consultation + nav)
            alert_text = await check_latency_alerts(minutes=15)
            if alert_text:
                bot = Bot(token=_bot_token)
                try:
                    await bot.send_message(int(dev_chat_id), alert_text, parse_mode="HTML")
                    logger.info("[Scheduler] Latency alert sent to developer")
                finally:
                    await bot.session.close()
        except Exception as e:
            logger.error(f"[Scheduler] Latency alert error: {e}")

    # 🚨 Error alert: проверяем каждые 15 минут (enhanced with classifier, WP-45)
    if now.minute % 15 == 0 and dev_chat_id:
        try:
            from db.queries.errors import check_error_alerts
            alert_text = await check_error_alerts(minutes=15)
            if alert_text:
                bot = Bot(token=_bot_token)
                try:
                    try:
                        await bot.send_message(int(dev_chat_id), alert_text, parse_mode="HTML")
                    except Exception:
                        # Fallback: отправить без HTML если парсинг сломан
                        await bot.send_message(int(dev_chat_id), alert_text)
                    logger.info("[Scheduler] Error alert sent to developer")
                finally:
                    await bot.session.close()
        except Exception as e:
            logger.error(f"[Scheduler] Error alert error: {e}")

    # 🚨 L4 Escalation: L3/L4/unknown ошибки → отдельный алерт (WP-45)
    if now.minute % 15 == 0 and dev_chat_id:
        try:
            from core.error_classifier import check_escalation, mark_escalation_sent
            escalation = await check_escalation()
            if escalation:
                bot = Bot(token=_bot_token)
                try:
                    try:
                        await bot.send_message(
                            int(dev_chat_id), escalation.text, parse_mode="HTML"
                        )
                    except Exception:
                        await bot.send_message(int(dev_chat_id), escalation.text)
                    await mark_escalation_sent(escalation.ids)
                    logger.info("[Scheduler] Escalation alert sent to developer")
                finally:
                    await bot.session.close()
        except Exception as e:
            logger.error(f"[Scheduler] Escalation check error: {e}")

    # 🔧 L2 Auto-Fix: detect errors → Claude diagnosis → TG approval (WP-45 Phase 3)
    if now.minute % 15 == 0 and dev_chat_id:
        try:
            from core.autofix import run_autofix_cycle
            bot = Bot(token=_bot_token)
            try:
                proposals = await run_autofix_cycle(bot, dev_chat_id)
                if proposals > 0:
                    logger.info(f"[Scheduler] AutoFix: {proposals} proposals sent")
            finally:
                await bot.session.close()
        except Exception as e:
            logger.error(f"[Scheduler] AutoFix cycle error: {e}")

    # 🚨 L3 Health Check: каскадные ошибки → Railway restart (WP-45 Phase 4)
    if now.minute % 15 == 0 and dev_chat_id:
        try:
            from core.health_check import run_l3_health_check
            bot = Bot(token=_bot_token)
            try:
                restarted = await run_l3_health_check(bot, dev_chat_id)
                if restarted:
                    logger.warning("[Scheduler] L3: Railway restart triggered")
            finally:
                await bot.session.close()
        except Exception as e:
            logger.error(f"[Scheduler] L3 health check error: {e}")

    # 🧹 Midnight cleanup: удаляем невостребованный пре-генерированный контент + старые traces
    if now.hour == 0 and now.minute == 0:
        try:
            await cleanup_expired_content()
        except Exception as e:
            logger.error(f"[Scheduler] Midnight cleanup error: {e}")
        try:
            from db.queries.traces import cleanup_old_traces
            await cleanup_old_traces(days=7)
        except Exception as e:
            logger.error(f"[Scheduler] Traces cleanup error: {e}")
        try:
            from db.queries.errors import cleanup_old_errors
            await cleanup_old_errors(days=7)
        except Exception as e:
            logger.error(f"[Scheduler] Error logs cleanup error: {e}")
        try:
            from db.queries.autofix import cleanup_old_fixes
            await cleanup_old_fixes(days=30)
        except Exception as e:
            logger.error(f"[Scheduler] AutoFix cleanup error: {e}")
        try:
            from db.queries.cache import cache_cleanup
            await cache_cleanup()
        except Exception as e:
            logger.error(f"[Scheduler] Cache cleanup error: {e}")
        try:
            from db.queries.oauth_states import cleanup_expired_oauth_states
            await cleanup_expired_oauth_states()
        except Exception as e:
            logger.error(f"[Scheduler] OAuth states cleanup error: {e}")
        try:
            # WP-268 Phase 3 Block 1: fsm_states живёт в FSM_URL (Railway-local PG, паттерн §10.10)
            from db.connection import get_fsm_pool
            pool = await get_fsm_pool()
            async with pool.acquire() as conn:
                result = await conn.execute(
                    "DELETE FROM public.fsm_states WHERE updated_at < NOW() - INTERVAL '30 days'"
                )
                count = int(result.split()[-1]) if result else 0
                if count > 0:
                    logger.info(f"[Scheduler] FSM cleanup: удалено {count} устаревших сессий (>30 дней)")
        except Exception as e:
            logger.error(f"[Scheduler] FSM cleanup error: {e}")

        # Финализация устаревших сессий
        try:
            from db.queries.sessions import finalize_stale_sessions
            await finalize_stale_sessions()
        except Exception as e:
            logger.error(f"[Scheduler] Session cleanup error: {e}")

    # 🔧 Unstick: проверяем застрявших пользователей каждые 5 минут
    if now.minute % 5 == 0:
        try:
            from core.unstick import check_and_recover_users
            await check_and_recover_users()
        except Exception as e:
            logger.error(f"[Scheduler] Unstick check error: {e}")

    # 🏷️ Error classifier: классифицируем новые ошибки каждые 5 мин (WP-45)
    if now.minute % 5 == 0:
        try:
            from core.error_classifier import classify_unprocessed
            await classify_unprocessed()
        except Exception as e:
            logger.error(f"[Scheduler] Error classifier error: {e}")

    # Повторная отправка неотправленных заметок
    from clients.github_api import github_notes
    await github_notes.retry_pending()


# ═══════════════════════════════════════════════════════════
# SCHEDULE INTEGRITY CHECK
# ═══════════════════════════════════════════════════════════

async def _check_schedule_integrity(now) -> Optional[str]:
    """Daily integrity check: detect users with broken schedule data.

    Checks:
    1. Non-zero-padded schedule_time/feed_schedule_time (e.g. '7:30' instead of '07:30')
    2. Active marathon/feed users whose delivery time already passed today but got nothing
    3. Contradictory states (e.g. marathon_status='not_started' but completed_topics > 0)
    """
    from db.connection import get_pool

    pool = await get_pool()
    issues = []

    async with pool.acquire() as conn:
        # 0. Сброс вчерашних exhaustion-маркеров (F2)
        cleared = await conn.fetchval(
            "WITH d AS (UPDATE development.user_state SET retry_exhausted_date = NULL "
            "WHERE retry_exhausted_date < CURRENT_DATE RETURNING 1) SELECT COUNT(*) FROM d"
        )
        if cleared:
            logger.info(f"[Integrity] Cleared retry_exhausted_date for {cleared} users")

        # 1. Non-zero-padded times
        bad_times = await conn.fetch('''
            SELECT s.chat_id, u.tg_username, s.schedule_time, s.feed_schedule_time
            FROM development.user_state s
            JOIN public.users u ON u.telegram_id = s.chat_id
            WHERE s.onboarding_completed = TRUE
              AND (s.schedule_time ~ '^[0-9]:' OR s.feed_schedule_time ~ '^[0-9]:')
        ''')
        if bad_times:
            for r in bad_times:
                issues.append(f"⚠️ {html.escape(str(r['tg_username'] or r['chat_id']))}: "
                              f"schedule={r['schedule_time']}, feed={r['feed_schedule_time']} (no leading zero)")
            # Auto-fix
            await conn.execute("UPDATE development.user_state SET schedule_time = LPAD(schedule_time, 5, '0') WHERE schedule_time ~ '^[0-9]:'")
            await conn.execute("UPDATE development.user_state SET feed_schedule_time = LPAD(feed_schedule_time, 5, '0') WHERE feed_schedule_time ~ '^[0-9]:'")

        # 2. Contradictory states: has progress but status = 'not_started'
        contradictions = await conn.fetch('''
            SELECT s.chat_id, u.tg_username, s.marathon_status, s.feed_status,
                   s.current_topic_index, s.completed_topics, s.marathon_start_date
            FROM development.user_state s
            JOIN public.users u ON u.telegram_id = s.chat_id
            WHERE s.onboarding_completed = TRUE
              AND (
                (s.marathon_status = 'not_started' AND s.marathon_start_date IS NOT NULL)
                OR (s.marathon_status = 'not_started' AND s.current_topic_index > 0)
              )
        ''')
        # Auto-fix: users with start_date <= today and marathon_status='not_started' → set to 'active'
        fixable = [r for r in contradictions
                   if r['marathon_start_date'] is not None
                   and r['marathon_start_date'] <= now.date()]
        if fixable:
            fix_ids = [r['chat_id'] for r in fixable]
            await conn.execute(
                "UPDATE development.user_state SET marathon_status = 'active' WHERE chat_id = ANY($1::bigint[])",
                fix_ids,
            )
            for r in fixable:
                issues.append(f"🟢 {html.escape(str(r['tg_username'] or r['chat_id']))}: "
                              f"auto-fixed marathon_status → active "
                              f"(had {r['current_topic_index']} topics)")

        # Report remaining (no progress, just start_date set)
        unfixable = [r for r in contradictions if r not in fixable]
        for r in unfixable:
            issues.append(f"🔴 {html.escape(str(r['tg_username'] or r['chat_id']))}: "
                          f"marathon_status={r['marathon_status']} but "
                          f"start_date={r['marathon_start_date']}, topic_index={r['current_topic_index']}")

    if not issues:
        return None

    header = f"🔍 <b>Schedule Integrity ({now.strftime('%d.%m %H:%M')})</b>\n\n"
    return header + "\n".join(issues[:20])  # cap at 20 issues


# ═══════════════════════════════════════════════════════════
# NEON KEEP-ALIVE
# ═══════════════════════════════════════════════════════════

async def _neon_keep_alive():
    """Пинг каждые 4 минуты — предотвращение Neon idle suspend (cold start).

    ВАЖНО (WP-330 латентность, peer-session 2026-06-03-18): get_pool() =
    DATABASE_URL = bot_data (Railway-local Postgres) — он НЕ suspend'ится,
    пинговать его для борьбы с cold-start бесполезно. Реальные cold-start'ы —
    на Neon serverless пулах (learning/journal/persona/consent/indicators/...),
    которые делят ОДИН Neon compute endpoint (ep-dark-hall). Пинг любого Neon-пула
    держит общий compute «тёплым» → нет multi-секундного wake на nav-командах
    (/settings и /start трогают persona+consent = Neon).
    """
    # 1. Neon compute (shared endpoint) — это то, что реально засыпает.
    #    Один пинг learning держит весь Neon-compute тёплым для всех Neon-БД.
    try:
        from db.connection import get_learning_pool
        npool = await get_learning_pool()
        async with npool.acquire() as conn:
            await conn.fetchval('SELECT 1')
    except Exception as e:
        logger.warning(f"[Scheduler] Neon keep-alive (learning) failed: {e}")
    # 2. bot_data (Railway-local) — поддержать пул живым (не suspend, но дёшево).
    try:
        from db.connection import get_pool
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.fetchval('SELECT 1')
    except Exception as e:
        logger.warning(f"[Scheduler] keep-alive (bot_data) failed: {e}")


async def _rollback_expired_burn_reservations():
    """WP-327: откат резервов бонусов старше 30 минут (status='reserved' без confirm/cancel).

    Защита от «зависших» резервов: пилот нажал «Применить», но не пошёл по ссылке оплаты —
    через 30 мин бонусы возвращаются. Запускается каждые 5 мин (см. start_scheduler)."""
    try:
        from db.queries.redeem import rollback_expired_reservations
        count = await rollback_expired_reservations()
        if count > 0:
            logger.info(f"[Scheduler] WP-327: rolled back {count} expired burn reservations")
    except Exception as e:
        logger.warning(f"[Scheduler] rollback_expired_burn_reservations failed: {e}")


async def _confirm_pending_course_payments():
    """WP-446 Ф3b: проактивное подтверждение курсовых резервов через check_payment.

    Без этого списание бонусов ждёт, пока пользователь сам зайдёт в «Мои программы»
    (confirm_course_reserves) — если он этого не сделает, резерв висит до 7-дневного
    отката (rollback_expired_reservations). check_payment спрашивает Aisystant напрямую,
    поэтому подтверждение происходит без участия пользователя.

    FAILED/IN_PROGRESS сознательно не откатываются здесь: check_payment.FAILED из
    Aisystant не всегда финален (см. report.md сессии) — окончательную очистку
    просроченных резервов делает rollback_expired_reservations по TTL.
    """
    try:
        from clients.aisystant import aisystant
        from db.queries.aisystant import get_aisystant_id_by_account
        from db.queries.redeem import confirm_reserve_by_payment_id, get_pending_course_reserves

        pending = await get_pending_course_reserves()
        confirmed = 0
        for row in pending:
            payment_id, account_id = row["payment_id"], row["account_id"]
            try:
                aisystant_id = await get_aisystant_id_by_account(account_id)
                if not aisystant_id:
                    logger.warning(f"[Scheduler] WP-446: no aisystant_id for account={account_id[:8]}, skip payment_id={payment_id}")
                    continue
                result = await aisystant.check_payment(payment_id, aisystant_id)
                status = (result or {}).get("paymentCheckResult")
                if status == "SUCCEEDED":
                    points = await confirm_reserve_by_payment_id(payment_id)
                    if points is not None:
                        confirmed += 1
                        logger.info(f"[Scheduler] WP-446: confirmed payment_id={payment_id}, points={points}")
                # IN_PROGRESS / FAILED / нет ответа — no-op, см. docstring
            except Exception as row_err:
                logger.warning(f"[Scheduler] WP-446: check_payment failed for payment_id={payment_id}: {row_err}")
        if confirmed:
            logger.info(f"[Scheduler] WP-446: confirmed {confirmed}/{len(pending)} pending course reserve(s)")
    except Exception as e:
        logger.warning(f"[Scheduler] confirm_pending_course_payments failed: {e}")


async def _check_pending_internship_payments():
    """WP-5: доставка ссылки на чат потока после оплаты программы (purpose=INTERNSHIP).

    create_internship_payment() отдаёт confirmationUrl, но Aisystant НЕ шлёт
    вебхук о завершении такой оплаты (в отличие от SEMINAR/WORKSHOP — см.
    oauth_server.py workshop_payment_handler, там ветки только на эти два
    purpose). Старый бот (@SystemsSchool_bot) закрывает это поллингом
    (threading.Timer + check-payment); здесь тот же поллинг — async cron,
    т.к. threading.Timer несовместим с event loop aiogram.

    Доставка — через core.notification_service.enqueue (WP-418 Доставщик),
    не напрямую bot.send_message: этот модуль — новый отправитель, не входит
    в pre-existing allowlist tests/smoke (WP-418 Ф3/Ф4), а прод уже держит
    DELIVERY_LAYER_ENABLED=true (проверено 07.09.2026).

    chatLink достаём из get_user_courses() (crm-course-passings), не из
    ответа check-payment — там его нет. Обнаружено живьём 07.09.2026:
    оплата 8000₽ за "Семинар: Интеллектуальная рабочая среда 2.0" ушла
    молча, пользователь так и не получил ссылку на вход в чат.
    """
    from clients.aisystant import aisystant, find_potok_chat_link
    from core.notification_service import enqueue, CLASS_CRITICAL
    from db.queries.internship_payments import MAX_CHECK_ATTEMPTS, get_pending_checks, record_check_attempt
    from i18n import t

    pending = await get_pending_checks()
    if not pending:
        return

    for row in pending:
        check_id = row["id"]
        lang = row["lang"] or "ru"
        course_name = row["course_name"]
        try:
            result = await aisystant.check_payment(row["payment_id"], row["aisystant_id"])
            status = (result or {}).get("paymentCheckResult")

            if status == "SUCCEEDED":
                chat_link = None
                try:
                    courses = await aisystant.get_user_courses(row["aisystant_id"])
                    chat_link, found_name = find_potok_chat_link(courses, row["code"])
                    course_name = found_name or course_name
                except Exception as lookup_err:
                    logger.warning(f"[Scheduler] WP-5: chatLink lookup failed for code={row['code']}: {lookup_err}")

                key = 'internship.payment_success_with_link' if chat_link else 'internship.payment_success_no_link'
                content_spec = {"text": t(key, lang, course=course_name), "format": "markdown"}
                if chat_link:
                    content_spec["actions"] = [{"label": t('internship.btn_join_chat', lang), "url": chat_link}]
                # enqueue() ПЕРЕД record_check_attempt: enqueue идемпотентен по
                # dedup_key (CLASS_CRITICAL, окно 24ч — core/notification_service.py
                # _is_duplicate), а resolved_status="succeeded" — нет (get_pending_checks
                # больше не вернёт эту строку). Если процесс упадёт между двумя
                # вызовами, обратный порядок навсегда терял бы уведомление; в этом
                # порядке следующий цикл просто повторит check-payment + enqueue
                # (второй enqueue задедуплицируется) и лишь затем пометит resolved.
                await enqueue(
                    row["telegram_id"], CLASS_CRITICAL, content_spec,
                    dedup_key=f"internship-payment-{row['payment_id']}",
                    journal_type="internship_payment_success",
                )
                await record_check_attempt(check_id, resolved_status="succeeded")
                logger.info(f"[Scheduler] WP-5: internship payment delivered, tg={row['telegram_id']}, code={row['code']}, has_link={bool(chat_link)}")

            elif status == "FAILED":
                content_spec = {"text": t('internship.payment_failed', lang, course=course_name), "format": "markdown"}
                await enqueue(
                    row["telegram_id"], CLASS_CRITICAL, content_spec,
                    dedup_key=f"internship-payment-failed-{row['payment_id']}",
                    journal_type="internship_payment_failed",
                )
                await record_check_attempt(check_id, resolved_status="failed")

            elif row["attempts"] + 1 >= MAX_CHECK_ATTEMPTS:
                content_spec = {"text": t('internship.payment_gave_up', lang, course=course_name), "format": "markdown"}
                await enqueue(
                    row["telegram_id"], CLASS_CRITICAL, content_spec,
                    dedup_key=f"internship-payment-gaveup-{row['payment_id']}",
                    journal_type="internship_payment_gaveup",
                )
                await record_check_attempt(check_id, resolved_status="gave_up")
                logger.warning(f"[Scheduler] WP-5: internship payment check gave up, tg={row['telegram_id']}, code={row['code']}")

            else:
                await record_check_attempt(check_id)
        except Exception as row_err:
            logger.warning(f"[Scheduler] WP-5: internship payment check failed for id={check_id}: {row_err}")


async def _better_stack_heartbeat():
    """WP-244 — пинг Better Stack heartbeat каждую минуту.

    Если бот лежит >grace (180s) — Better Stack создаёт incident,
    наш CF Worker observability-webhook постит «🔴 Бот недоступен» в @aisystant_status.
    URL берётся из env BETTER_STACK_HEARTBEAT_URL (опц.; пустой = no-op).
    """
    import os
    url = os.getenv("BETTER_STACK_HEARTBEAT_URL", "").strip()
    if not url:
        return
    try:
        import aiohttp
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            async with session.head(url) as r:
                if r.status >= 400:
                    logger.warning(f"[Heartbeat] BS returned {r.status}")
    except Exception as e:
        # Не валим scheduler из-за heartbeat. Если bot жив, но BS не отвечает — пропуск.
        logger.warning(f"[Heartbeat] BS ping failed: {e}")


async def _send_slot_daily_prompt():
    """Ф13c (WP-310): 22:00 МСК — напоминание пилотам без slot_logged за сегодня.

    Целевые пользователи: все, кто хоть раз логировал слот (пилоты), но
    НЕ залогировали сегодня (МСК). created_at + 3ч = перевод UTC → МСК.
    """
    try:
        from db.connection import get_pool
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT DISTINCT user_id
                FROM development.user_events
                WHERE event_type = 'slot_logged'
                  AND user_id NOT IN (
                    SELECT DISTINCT user_id
                    FROM development.user_events
                    WHERE event_type = 'slot_logged'
                      AND DATE_TRUNC('day', created_at + INTERVAL '3 hours')
                          = DATE_TRUNC('day', NOW() + INTERVAL '3 hours')
                  )
            """)

        if not rows:
            logger.info("[SlotPrompt] Все пилоты уже залогировали сегодня — prompt не нужен")
            return

        # WP-568 F16 step 1b: optional prompt → delivery layer (capped class:
        # daily cap, opt-out, blocked users skipped before the queue).
        from core.notification_service import enqueue, CLASS_CAPPED

        content = {
            "text": "Учился сегодня? Запиши время — оно идёт в твою ступень.",
            "format": "plain",
            "actions": [
                {"label": "30 мин", "action": "slot_daily:0.5"},
                {"label": "1 ч", "action": "slot_daily:1.0"},
                {"label": "2 ч", "action": "slot_daily:2.0"},
                {"label": "Своё время", "action": "slot_daily:custom"},
                {"label": "Не учился сегодня", "action": "slot_daily:skip"},
            ],
        }
        today = moscow_now().date().isoformat()
        queued = suppressed = failed = 0
        for row in rows:
            key = f"slot_daily_prompt:{row['user_id']}:{today}"
            try:
                res = await enqueue(
                    row["user_id"], CLASS_CAPPED, content,
                    dedup_key=key, journal_key=key, journal_type="slot_daily_prompt",
                )
            except Exception as e:
                failed += 1
                logger.warning(f"[SlotPrompt] enqueue failed user_id={row['user_id']}: {e}")
                continue
            if res["status"] == "queued":
                queued += 1
            else:
                suppressed += 1
        logger.info(
            f"[SlotPrompt] 22:00 МСК: queued={queued} suppressed={suppressed} failed={failed}"
        )
    except Exception as e:
        logger.exception(f"[SlotPrompt] Error in _send_slot_daily_prompt: {e}")


async def send_milestone_notifications():
    """Отправить milestone-уведомления (C3): 7/14/30/60/90 дней."""
    import json
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    from db.queries.conversion import (
        get_milestone_eligible_users, log_conversion_event, MILESTONE_DAYS,
    )
    from config.settings import PLATFORM_URLS

    bot = Bot(token=_bot_token)
    total_sent = 0

    try:
        for day in MILESTONE_DAYS:
            milestone = f"day_{day}"
            users = await get_milestone_eligible_users(day)

            for user in users:
                chat_id = user['chat_id']
                lang = coerce_ui_lang(user.get('language'))  # WP-440: not via get_intern

                try:
                    completed = json.loads(user.get('completed_topics', '[]') or '[]')
                except (json.JSONDecodeError, TypeError):
                    completed = []
                topics_count = len(completed)
                active_days = user.get('active_days_total', 0) or 0
                streak = user.get('longest_streak', 0) or 0
                bloom = user.get('complexity_level', 1) or 1
                events_last_7d = user.get('events_last_7d', 0) or 0

                # Базовое сообщение
                encouragement = ''
                # WP-117 Ф-cross-pipeline-contradiction (M): полярность для
                # core/claims.py; None для дней без явного active/inactive
                # деления (day 30/60/90) — conversion_event.action остаётся
                # легаси 'shown', core/claims.py такие строки игнорирует.
                milestone_polarity = None
                if day == 7:
                    if active_days > 0 or topics_count > 0:
                        encouragement = t('milestones.day_7_active', lang)
                        milestone_polarity = "active"
                    else:
                        encouragement = t('milestones.day_7_inactive', lang)
                        milestone_polarity = "inactive"
                elif day == 14:
                    # Тот же порог, что nudge_low_engagement (engagement_analyzer.py:
                    # events_7d < 2) — иначе day_14 хвалит за активность, а нудж-система
                    # через день независимо отмечает её как низкую по тем же данным
                    # (инцидент 10 сен, Лапыгин: два уведомления подряд противоречили друг другу).
                    if events_last_7d >= 2:
                        encouragement = t('milestones.day_14_active', lang)
                        milestone_polarity = "active"
                    else:
                        encouragement = t('milestones.day_14_inactive', lang)
                        milestone_polarity = "inactive"

                text = t(f'milestones.day_{day}', lang,
                         topics=topics_count,
                         active_days=active_days,
                         streak=streak,
                         bloom=bloom,
                         marathon_status='',
                         encouragement=encouragement)

                # Специальные вставки для day_14
                if day == 14:
                    marathon_done = user.get('marathon_status') == 'completed'
                    if marathon_done:
                        ms = t('milestones.day_14_marathon_done', lang)
                    else:
                        ms = t('milestones.day_14_marathon_progress', lang,
                               completed=topics_count)
                    text = text.replace('{marathon_status}', ms)

                # Кнопки: day_30 и ниже → предложить ЛР, day_60 → mydata
                keyboard = None
                if day in (30, 90):
                    keyboard = InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(
                            text=t('milestones.btn_program', lang),
                            url=PLATFORM_URLS['lr'],
                        )]
                    ])
                elif day == 60:
                    keyboard = InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(
                            text=t('milestones.btn_mydata', lang),
                            callback_data="cmd_mydata",
                        )]
                    ])
                elif day == 14:
                    marathon_done = user.get('marathon_status') == 'completed'
                    if marathon_done:
                        keyboard = InlineKeyboardMarkup(inline_keyboard=[
                            [InlineKeyboardButton(
                                text=t('milestones.btn_program', lang),
                                url=PLATFORM_URLS['lr'],
                            )]
                        ])

                try:
                    # WP-152: двойная запись в notification_log
                    from db.queries.notifications import try_insert_notification
                    milestone_key = f"milestone:{chat_id}:{milestone}"
                    if not await try_insert_notification(chat_id, 'milestone', milestone_key):
                        logger.info(f"[Scheduler] Milestone {milestone} already sent to {chat_id}, skip")
                        continue

                    # Логируем ПЕРЕД отправкой — предотвращает дубль при retry (legacy)
                    milestone_action = (
                        f"shown:{milestone_polarity}" if milestone_polarity else "shown"
                    )
                    await log_conversion_event(chat_id, 'C3', milestone, action=milestone_action)
                    await bot.send_message(
                        chat_id, text,
                        reply_markup=keyboard,
                        parse_mode="Markdown",
                    )
                    total_sent += 1
                    logger.info(f"[Scheduler] Milestone {milestone} sent to {chat_id}")
                except Exception as e:
                    if _is_user_unavailable(e):
                        await _handle_unavailable_user(chat_id, f"milestone {milestone}")
                    else:
                        logger.error(f"[Scheduler] Milestone {milestone} error for {chat_id}: {e}")
    finally:
        await bot.session.close()

    if total_sent > 0:
        logger.info(f"[Scheduler] Milestone notifications: {total_sent} sent")


# ═══════════════════════════════════════════════════════════
# ENGAGEMENT NUDGES (WP-85 Phase 5C)
# ═══════════════════════════════════════════════════════════

async def _try_send_upgrade_nudge(
    bot,
    chat_id: int,
    ory_uuid: str,
    state: dict,
    lang: str,
) -> bool:
    """Evaluate F/G upgrade markers and send rich CTA if triggered.

    F: T2+14d active, guide not opened → тайный гит (T2→T3).
    G: T3+30d active, guide opened (or ≥21d proxy) → явный гит (T3→T4).
    Returns True if a nudge was sent. Writes msg_{f|g}_sent_at atomically on success.
    See WP-349 Ф6/Ф7, peer report sessions/conversations/2026-05-22-04-wp349-markers-fg.
    """
    from handlers.tier_upgrade import UPGRADE_NUDGE_SENDERS
    from db.queries.onboarding_journey import write_upgrade_sent_at

    days = state.get("activity_days_count") or 0

    account_created_at = state.get("account_created_at")
    days_registered = (
        (datetime.utcnow() - account_created_at).days
        if account_created_at else 0
    )

    # dict в insertion order — первый сработавший маркер отправляется (F приоритетнее G)
    markers: list[tuple[str, bool]] = [
        (
            "f",
            bool(
                state.get("has_subscription") and
                days >= 14 and
                not state.get("first_use_guide_render") and
                not state.get("first_use_connect_full") and
                state.get("msg_f_sent_at") is None
            ),
        ),
        (
            "g",
            bool(
                state.get("has_subscription") and
                (state.get("first_use_guide_render") or days >= 21) and
                # FIXME-T2-leak: days>=21 не отличает T3b от стойкого T2.
                # При миграции 238 заменить на has_github_connected.
                days >= 30 and
                not state.get("first_use_connect_full") and
                state.get("msg_g_sent_at") is None
            ),
        ),
        (
            # WP-117: T2 user with subscription who got stuck before reaching F threshold.
            # Fires when: subscribed, never connected AI client, registered 7+ days ago,
            # at least 1 active day (real user, not abandoned), below F threshold (< 14 days).
            "onboarding_gap",
            bool(
                state.get("has_subscription") and
                not state.get("first_use_connect_full") and
                days_registered >= 7 and
                1 <= days < 14 and
                state.get("msg_f_sent_at") is None
            ),
        ),
    ]

    for key, fires in markers:
        if not fires:
            continue
        sender = UPGRADE_NUDGE_SENDERS.get(key)
        if sender is None:
            logger.warning("[Nudge] No sender for upgrade marker %s", key)
            continue
        sent = await sender(bot, chat_id, days, lang)
        if sent:
            await write_upgrade_sent_at(ory_uuid, key)
        return sent  # first fired marker: return True/False, don't try next

    return False


async def send_engagement_nudges():
    """Проанализировать engagement-данные T3+ и отправить nudge-уведомления.

    WP-117 Ф-decouple: producing (analyze + NudgeProducer.produce) is decoupled
    from delivery (core.nudge_delivery.select_and_enqueue) per f-decouple-contract.md.
    This function stays a thin cron-adapter: build context, call produce(), enqueue.
    """
    import json
    from core.engagement_analyzer import (
        analyze,
        generate_derived_nudge_text,
        is_ai_personalizable,
    )
    from core.nudge_delivery import get_recent_nudges_batch, select_and_enqueue
    from core.nudge_producer import (
        arbitrate_narrative,
        produce as produce_nudges,
        canonical_type_for_rule,
    )
    from core.claims import get_recent_claims, filter_cross_pipeline_candidates
    from core.nc_preferences import SUPPRESS, decide_or_allow, load_center
    from db.queries.nudges import get_nudge_candidates
    from i18n import t

    candidates = await get_nudge_candidates()
    if not candidates:
        return

    chat_ids = [u['chat_id'] for u in candidates]
    recent_nudges_by_user = await get_recent_nudges_batch(chat_ids)
    recently_sent_types = {
        uid: {r.nudge_type for r in records}
        for uid, records in recent_nudges_by_user.items()
    }

    # WP-349: batch-check onboarding_controller cooldown to prevent dual nudges.
    # onboarding_controller marks last_nudge_at in learning.onboarding_state;
    # if it nudged this pilot today, the bot should not send an additional nudge.
    onboarding_nudged_uuids: set[str] = set()
    upgrade_state_map: dict[str, dict] = {}  # ory_uuid → onboarding_state fields for F/G
    cp_profile_map: dict[str, dict] = {}  # ory_uuid → cp-профиль (WP-117 Ф-roles diagnost_bottleneck)
    ory_uuids = [u['ory_uuid'] for u in candidates if u.get('ory_uuid')]
    if ory_uuids:
        try:
            from db.connection import get_learning_pool
            learning_pool = await get_learning_pool()
            async with learning_pool.acquire() as lconn:
                cooldown_rows = await lconn.fetch(
                    "SELECT account_id::text FROM learning.onboarding_state "
                    "WHERE last_nudge_at > NOW() - INTERVAL '24 hours' "
                    "AND account_id = ANY($1::uuid[])",
                    ory_uuids,
                )
                onboarding_nudged_uuids = {r['account_id'] for r in cooldown_rows}
                # WP-349 Ф6/Ф7: batch-fetch state for F/G marker evaluation
                upgrade_rows = await lconn.fetch(
                    "SELECT account_id::text, activity_days_count, has_subscription, "
                    "first_use_guide_render, first_use_connect_full, "
                    "msg_f_sent_at, msg_g_sent_at "
                    "FROM learning.onboarding_state "
                    "WHERE account_id = ANY($1::uuid[])",
                    ory_uuids,
                )
                upgrade_state_map = {r['account_id']: dict(r) for r in upgrade_rows}
                # WP-117 Ф-roles: последний валидный cp-профиль на пользователя, одним запросом
                # (learning.cp_assessments — отдельная БД от development, correlated subquery невозможен).
                cp_rows = await lconn.fetch(
                    "SELECT DISTINCT ON (account_id) account_id::text, stage, "
                    "bottleneck_slot, recommended_stream "
                    "FROM learning.cp_assessments "
                    "WHERE account_id = ANY($1::uuid[]) "
                    "AND (valid_until IS NULL OR valid_until > NOW()) "
                    "ORDER BY account_id, assessed_at DESC",
                    ory_uuids,
                )
                cp_profile_map = {r['account_id']: dict(r) for r in cp_rows}
            if onboarding_nudged_uuids:
                logger.info(f"[Nudge] Onboarding cooldown: skipping {len(onboarding_nudged_uuids)} pilots nudged today by controller")
        except Exception as e:
            logger.warning(f"[Nudge] Onboarding cooldown check failed (fail-open): {e}")

    bot = Bot(token=_bot_token)
    total_sent = 0
    engagement_candidates = []  # NudgeCandidate list, built per-user, enqueued as one batch
    # The "do not send this" button only while the center switch check is on (WP-568 F19 E4b).
    mute_enabled = load_center() is not None

    try:
        for user in candidates:
            chat_id = user['chat_id']
            lang = coerce_ui_lang(user.get('language'))  # WP-440: not via get_intern

            # Skip if onboarding_controller already nudged today (WP-349 dual-cooldown fix)
            ory_uuid = user.get('ory_uuid')
            if ory_uuid and ory_uuid in onboarding_nudged_uuids:
                logger.debug(f"[Nudge] Skipping {chat_id}: onboarding nudge sent today")
                continue

            # WP-349 Ф6/Ф7: upgrade nudge (F/G rich CTA) takes priority over engagement nudge
            ustate = upgrade_state_map.get(ory_uuid) if ory_uuid else None
            if ustate:
                try:
                    # Augment learning-pool state with created_at from public.users
                    # (needed for onboarding_gap rule: days_since_registered).
                    ustate = dict(ustate)
                    ustate["account_created_at"] = user.get("account_created_at")
                    upgrade_sent = await _try_send_upgrade_nudge(bot, chat_id, ory_uuid, ustate, lang)
                    if upgrade_sent:
                        total_sent += 1
                        continue  # one nudge per user per day
                except Exception as e:
                    if _is_user_unavailable(e):
                        await _handle_unavailable_user(chat_id, "upgrade_nudge")
                        continue
                    logger.error(f"[Nudge] Upgrade nudge error for {chat_id}: {e}")

            # Parse engagement JSONB
            engagement = user.get('engagement')
            if engagement and isinstance(engagement, str):
                try:
                    engagement = json.loads(engagement)
                except (json.JSONDecodeError, TypeError):
                    engagement = {}
            engagement = engagement or {}

            # Parse derived JSONB (WP-151 Ф4)
            derived = user.get('derived')
            if derived and isinstance(derived, str):
                try:
                    derived = json.loads(derived)
                except (json.JSONDecodeError, TypeError):
                    derived = {}
            derived = derived or {}

            # WP-117 Ф-roles: cp-профиль Диагноста — transitional shim (не штатная
            # ЦД-проекция), см. engagement_analyzer.check_diagnost_bottleneck.
            if ory_uuid and ory_uuid in cp_profile_map:
                derived = {**derived, '_cp_profile': cp_profile_map[ory_uuid]}

            # User meta for analyzer
            user_meta = {
                'last_active_date': user.get('last_active_date'),
                'active_days_total': user.get('active_days_total'),
                'active_days_streak': user.get('active_days_streak'),
                'longest_streak': user.get('longest_streak'),
                'marathon_status': user.get('marathon_status'),
                'last_slot_date': user.get('last_slot_at'),  # WP-117 Этап 1: slot_missing_3d
                # WP-117 Ф-roles: onboarder_gap (WP-406 Х2/Х3 отметки)
                'x2_done': user.get('x2_completed_at') is not None,
                'x3_done': user.get('x3_completed_at') is not None,
                'account_created_at': user.get('account_created_at'),
                # WP-117 Ф-cross-pipeline-contradiction: тот же живой факт, что уже
                # читает milestone day_14 (db/queries/conversion.py) — не снимок
                # цифрового двойника, синхронизация которого отключена (scheduler.py
                # _dt_sync_engagement, выше). Инцидент 02-03.10: похвала и упрёк об
                # одной неделе разошлись, потому что читали два разных источника.
                'events_7d_live': user.get('events_7d_live', 0) or 0,
            }

            # Run rules (basic + derived-aware)
            nudges = analyze(engagement, user_meta, derived)
            if not nudges:
                continue

            # WP-117 Ф-narrative: arbitrate on raw rule facts before cooldown
            # filtering and before choosing the first message. A reactivation
            # cooldown must not let a contradictory recognition message pass.
            nudges = arbitrate_narrative(nudges)
            if not nudges:
                continue

            # WP-117 Ф-cross-pipeline-contradiction (S3): Ф-narrative выше видит
            # только кандидатов ЭТОГО тика нудж-движка — не видит milestone C3
            # (отдельный конвейер, свой cron в 08:00 МСК). Инцидент 02-03.10:
            # похвала day_14 в 11:00, упрёк nudge_low_engagement на следующий
            # день — ушли бы и после Ф-narrative, потому что та их не видела
            # вместе. Проверяем только если есть reactivation-кандидат —
            # пропускаем лишний запрос к двум БД для recognition-only тиков.
            if any(canonical_type_for_rule(n['rule_id']) == 'engagement_reactivation' for n in nudges):
                recent_claims = await get_recent_claims(chat_id, hours=72)
                nudges = filter_cross_pipeline_candidates(
                    nudges, recent_claims, canonical_type_for_rule,
                )
            if not nudges:
                continue

            # Drop nudge_types already sent within their cooldown window
            # (batch-fetched above via get_recent_nudges_batch — replaces the
            # old per-candidate was_nudge_sent_recently() lookup).
            already_sent = recently_sent_types.get(chat_id, set())
            nudges = [n for n in nudges if n['nudge_key'] not in already_sent]
            if not nudges:
                continue

            # WP-568 F19 E4b: a kind the person switched off must not take the
            # day's only slot from the other kinds, so drop it before choosing.
            if mute_enabled:
                nudges = [n for n in nudges
                          if await decide_or_allow(chat_id, canonical_type_for_rule(n['rule_id'])) != SUPPRESS]
                if not nudges:
                    continue

            # Build message text for the first applicable nudge only — one
            # nudge per user per day, so there is no point paying for Haiku
            # personalization (is_ai_personalizable) on candidates that will
            # never be sent.
            nudge = nudges[0]
            nudge_key = nudge['nudge_key']
            i18n_key = f'nudges.{nudge_key}'
            text = t(i18n_key, lang,
                     name=user.get('name', ''),
                     active_days=user_meta.get('active_days_total', 0),
                     streak=user_meta.get('longest_streak', 0))

            # Skip if i18n key missing (returns raw key)
            if text == i18n_key or nudge_key in text:
                logger.warning(f"[Nudge] Missing i18n key: {i18n_key}")
                continue

            # WP-117 Ф-roles: derived-aware nudges get a Haiku-personalized
            # rewrite of the static text; falls back to static on any failure.
            if is_ai_personalizable(nudge_key):
                text = await generate_derived_nudge_text(
                    nudge_key, text, user_meta, derived, lang,
                )

            last_active = user_meta.get('last_active_date')
            active_today = bool(last_active) and last_active == moscow_now().date()
            first_use_connect_full = bool((ustate or {}).get('first_use_connect_full'))

            engagement_candidates.extend(produce_nudges(
                [nudge], chat_id, {nudge_key: text},
                active_today=active_today,
                first_use_connect_full=first_use_connect_full,
                mute_label=t('notification_center.mute_kind', lang) if mute_enabled else None,
            ))
    finally:
        await bot.session.close()

    if engagement_candidates:
        results = await select_and_enqueue(engagement_candidates)
        for res in results:
            if res.enqueued:
                total_sent += 1
                logger.info(f"[Nudge] Queued {res.nudge_type} for {res.user_id}")
            else:
                logger.debug(f"[Nudge] {res.nudge_type} for {res.user_id} suppressed: {res.reason}")

    if total_sent > 0:
        logger.info(f"[Nudge] Total sent: {total_sent}")


# ═══════════════════════════════════════════════════════════
# EVENT NOTIFICATIONS (DP.ARCH.002 § 12.7, C7)
# ═══════════════════════════════════════════════════════════

async def send_event_notifications():
    """Уведомить всех активных пользователей о приближающихся событиях (C7)."""
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    from config.conversion import get_upcoming_events
    from db.queries.conversion import log_conversion_event, was_milestone_sent
    from db.connection import get_pool

    today = moscow_today()
    events = get_upcoming_events(today)
    if not events:
        return

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            '''SELECT s.chat_id, u.language
               FROM development.user_state s
               JOIN public.users u ON u.telegram_id = s.chat_id
               WHERE s.onboarding_completed = TRUE'''
        )

    bot = Bot(token=_bot_token)
    total_sent = 0

    try:
        for event in events:
            event_name = event.get("name_ru", "")
            event_url = event.get("url", "")
            days_until = event.get("days_until", 0)
            event_date = event["date"].strftime("%d.%m")
            milestone_key = f"event:{event_name[:40]}"

            for row in rows:
                chat_id = row['chat_id']
                lang = coerce_ui_lang(row.get('language'))  # WP-440: not via get_intern

                # Dedup: не отправляли ли уже C7 для этого события
                if await was_milestone_sent(chat_id, milestone_key):
                    continue

                name = event.get(f"name_{lang}", event_name)
                if lang == 'ru':
                    text = (
                        f"📅 *Событие через {days_until} дн. ({event_date})*\n\n"
                        f"*{name}*\n\n"
                        f"Зарегистрироваться можно по ссылке ниже."
                    )
                else:
                    text = (
                        f"📅 *Event in {days_until} days ({event_date})*\n\n"
                        f"*{name}*\n\n"
                        f"Register using the link below."
                    )

                keyboard = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(
                        text="📅 " + ("Зарегистрироваться" if lang == 'ru' else "Register"),
                        url=event_url,
                    )]
                ])

                try:
                    # WP-152: двойная запись в notification_log
                    from db.queries.notifications import try_insert_notification
                    event_notif_key = f"event:{chat_id}:{milestone_key}"
                    if not await try_insert_notification(chat_id, 'event', event_notif_key):
                        continue

                    # Логируем ПЕРЕД отправкой — предотвращает дубль при retry (legacy)
                    await log_conversion_event(chat_id, 'C7', milestone_key)
                    await bot.send_message(chat_id, text, reply_markup=keyboard, parse_mode="Markdown")
                    total_sent += 1
                except Exception as e:
                    if _is_user_unavailable(e):
                        await _handle_unavailable_user(chat_id, "event notification")
                    else:
                        logger.error(f"[Scheduler] Event notification error for {chat_id}: {e}")
    finally:
        await bot.session.close()

    if total_sent > 0:
        logger.info(f"[Scheduler] Event notifications: {total_sent} sent for {len(events)} events")


# ═══════════════════════════════════════════════════════════
# ДАЙДЖЕСТЫ ОБРАТНОЙ СВЯЗИ
# ═══════════════════════════════════════════════════════════

async def send_feedback_daily_digest(dev_chat_id: int):
    """Отправить 🟡 ежедневный дайджест жёлтых отчётов."""
    from db.queries.feedback import get_pending_reports, mark_notified, format_user_label

    reports = await get_pending_reports(severity='yellow', since_hours=24)
    if not reports:
        return

    bot = Bot(token=_bot_token)
    lines = [f"\U0001f7e1 <b>{len(reports)} новых отчётов за день:</b>\n"]
    for r in reports:
        scenario = r.get('scenario', 'other')
        msg = (r.get('message', '') or '')[:60]
        lines.append(f"\u2022 #{r['id']} | {format_user_label(r)} | {scenario} | \"{msg}\"")
    text = "\n".join(lines)

    try:
        await bot.send_message(dev_chat_id, text, parse_mode="HTML")
        await mark_notified([r['id'] for r in reports])
        logger.info(f"[Scheduler] Sent feedback daily digest: {len(reports)} reports")
    except Exception as e:
        logger.error(f"[Scheduler] Feedback daily digest error: {e}")
    finally:
        await bot.session.close()


async def send_feedback_weekly_digest(dev_chat_id: int):
    """Отправить 🟢 еженедельный дайджест предложений."""
    from db.queries.feedback import get_pending_reports, mark_notified, format_user_label

    reports = await get_pending_reports(severity='green', since_hours=168)
    if not reports:
        return

    bot = Bot(token=_bot_token)
    lines = [f"\U0001f7e2 <b>{len(reports)} предложений за неделю:</b>\n"]
    for r in reports:
        msg = (r.get('message', '') or '')[:60]
        lines.append(f"\u2022 #{r['id']} | {format_user_label(r)} | \"{msg}\"")
    text = "\n".join(lines)

    try:
        await bot.send_message(dev_chat_id, text, parse_mode="HTML")
        await mark_notified([r['id'] for r in reports])
        logger.info(f"[Scheduler] Sent feedback weekly digest: {len(reports)} reports")
    except Exception as e:
        logger.error(f"[Scheduler] Feedback weekly digest error: {e}")
    finally:
        await bot.session.close()


# ═══════════════════════════════════════════════════════════
# DISCOURSE: запланированные публикации + мониторинг комментариев (WP-53)
# ═══════════════════════════════════════════════════════════

async def _discourse_scheduled_publish():
    """Публиковать запланированные посты (каждые ~30 мин, в :07 и :37).

    Атомарно захватывает одну pending строку за раз через
    get_and_claim_pending_publication() (status='publishing' + FOR UPDATE
    SKIP LOCKED), чтобы исключить race condition между репликами и
    перекрывающимися запусками APScheduler.
    """
    from clients.discourse import discourse
    if not discourse:
        return

    from db.queries.discourse import (
        get_and_claim_pending_publication, mark_publication_done,
        mark_publication_failed, reset_stale_publishing, save_published_post,
    )

    # Защита от зависших строк, оставшихся в 'publishing' после краша.
    try:
        recovered = await reset_stale_publishing(max_age_minutes=10)
        if recovered:
            logger.warning(f"[Publisher] Reset {recovered} stale 'publishing' row(s) to pending")
    except Exception as e:
        logger.error(f"[Publisher] reset_stale_publishing failed: {e}")

    bot = Bot(token=_bot_token)
    try:
        while True:
            pub = await get_and_claim_pending_publication()
            if not pub:
                break

            # A failure after create_topic is not a failed publication: the
            # topic exists. Only a missing topic_id makes the fact "failed".
            topic_id = None
            published_recorded = False
            try:
                raw = pub["raw"]
                source_file = pub.get("source_file")
                gh_client = None

                # Единый GitHub-клиент для cover + frontmatter (S48 refactor)
                if source_file:
                    try:
                        from pathlib import Path as _Path
                        from clients.github_content import create_content_client, update_frontmatter_field
                        from clients.github_oauth import github_oauth
                        _token = await github_oauth.get_access_token(pub["chat_id"])
                        _repo = await github_oauth.get_knowledge_repo(pub["chat_id"])
                        if _token and _repo:
                            gh_client = create_content_client(_token, _repo)
                            # Cover (S48)
                            try:
                                cover_path = str(_Path(source_file).parent / "cover.png")
                                cover_bytes = await gh_client.read_binary_file(cover_path)
                                if cover_bytes:
                                    cover_md = await discourse.upload_image(
                                        "cover.png", cover_bytes, pub["discourse_username"]
                                    )
                                    if cover_md:
                                        raw = f"{cover_md}\n\n{raw}"
                                        logger.info(f"[Publisher] Cover image prepended: {pub['title']!r}")
                            except Exception as cover_err:
                                logger.warning(f"[Publisher] Cover skip: {cover_err}")
                    except Exception as gh_err:
                        logger.warning(f"[Publisher] GitHub client init failed: {gh_err}")

                result = await discourse.create_topic(
                    category_id=pub["category_id"],
                    title=pub["title"],
                    raw=raw,
                    username=pub["discourse_username"],
                )
                topic_id = result.get("topic_id")
                post_id = result.get("id")

                await mark_publication_done(pub["id"], topic_id)
                await save_published_post(
                    chat_id=pub["chat_id"],
                    discourse_topic_id=topic_id,
                    discourse_post_id=post_id,
                    title=pub["title"],
                    category_id=pub["category_id"],
                    source_file=source_file,
                )

                # Обновить frontmatter → published (тот же gh_client)
                if source_file and gh_client:
                    try:
                        file_result = await gh_client.read_file(source_file)
                        if file_result:
                            content, sha = file_result
                            new_content = update_frontmatter_field(content, "status", "published")
                            await gh_client.update_file(
                                source_file, new_content, sha,
                                f"Published to club: {pub['title']}"
                            )
                    except Exception as fm_err:
                        logger.warning(f"[Publisher] Frontmatter update failed for {source_file}: {fm_err}")

                # Закрыть gh_client после всех операций
                if gh_client:
                    try:
                        await gh_client.close()
                    except Exception:
                        pass

                # Уведомить пользователя
                slug = result.get("topic_slug", "")
                url = f"https://systemsworld.club/t/{slug}/{topic_id}"

                from db.queries.discourse import get_scheduled_count
                queue_count = await get_scheduled_count(pub["chat_id"])

                recorded = await record_publication(
                    pub["chat_id"], status="published", publication_id=pub["id"],
                    title=pub["title"], topic_url=url,
                )
                published_recorded = True
                if not (recorded and routes_via_center(pub["chat_id"])):
                    await bot.send_message(
                        pub["chat_id"],
                        f"Опубликовано в клуб: «{pub['title']}»\n"
                        f"{url}\n"
                        f"Осталось постов в очереди на публикацию: {queue_count}",
                    )
                logger.info(f"[Publisher] Scheduled post published: topic_id={topic_id}, queue={queue_count}")
            except Exception as e:
                logger.error(f"[Discourse] Scheduled publish error for pub_id={pub['id']}: {e}")
                if topic_id is None:
                    await mark_publication_failed(pub["id"])
                    await record_publication(
                        pub["chat_id"], status="failed", publication_id=pub["id"],
                        title=pub["title"], failure=classify_publish_failure(e),
                    )
                elif not published_recorded:
                    await record_publication(
                        pub["chat_id"], status="published", publication_id=pub["id"], title=pub["title"],
                    )
    finally:
        await bot.session.close()


async def _smart_publisher_scan(*, notify: bool = True, backfill: bool = False):
    """Обёртка с блокировкой: три job (05:07 daily, startup, вс 06:17 backfill)
    делят одну функцию — на редеплое в районе времени job'а два запуска могут
    наложиться (WP-502 code review, ход 6, Codex 31.08). Тот же паттерн, что
    `_discourse_check_comments`/`_discourse_comment_poll_lock` выше в файле.
    """
    if _publisher_scan_lock.locked():
        logger.warning("[Publisher] Previous scan still running, skipping this trigger")
        return
    async with _publisher_scan_lock:
        await _smart_publisher_scan_unlocked(notify=notify, backfill=backfill)


async def _smart_publisher_scan_unlocked(*, notify: bool = True, backfill: bool = False):
    """R21 Публикатор: ежедневный scan индекса знаний + auto-schedule (05:07 МСК).

    Цикл:
    1. Получить все discourse accounts
    2. Для каждого: scan GitHub index → найти ready+club посты
    3. Reconciliation: сверить с published_posts и scheduled_publications
    4. Auto-schedule новые посты на ближайшие свободные слоты
    5. Queue Watch: если pending < min_queue → уведомить (только при notify=True)

    Args:
        notify: Отправлять ли queue-watch уведомления. Cron (05:07) = True, startup scan = False.
        backfill: Игнорировать 14-дневное окно `_is_recent` и включить прошлый год
            в scan_paths. Пост, ставший `ready` позже чем через 14 дней после
            даты в имени файла, иначе никогда не попадёт в `all_posts` — окно
            это НЕ TTL на публикацию, а просто дневная оптимизация объёма
            сканирования, и без отдельного прохода без него пропущенные посты
            зависают в `ready` навсегда (найдено 31.08, ~40 постов с февраля).
            Еженедельный cron = True, ежедневный и startup scan = False.
    """

    from clients.github_content import create_content_client, parse_frontmatter
    from db.queries.github import get_users_with_knowledge_repo
    from db.queries.discourse import (
        get_all_discourse_accounts,
        get_all_published_source_files,
        get_all_published_titles_lower,
        get_all_scheduled_source_files,
        get_all_scheduled_titles_lower,
        get_scheduled_count,
        get_scheduled_dates,
        schedule_publication,
    )
    from config.settings import PUBLISHER_DAYS, PUBLISHER_TIME, PUBLISHER_INTERVAL, PUBLISHER_MIN_QUEUE

    knowledge_users = await get_users_with_knowledge_repo()
    if not knowledge_users:
        logger.info("[Publisher] Smart scan skipped: no users with knowledge_repo configured")
        return

    accounts = await get_all_discourse_accounts()
    if not accounts:
        logger.warning("[Publisher] Smart scan skipped: no discourse_accounts in DB")
        return

    # chat_id → discourse account для быстрого lookup
    account_map = {a["chat_id"]: a for a in accounts}

    bot = Bot(token=_bot_token)
    try:
        for ku in knowledge_users:
            chat_id = ku["chat_id"]
            token = ku["access_token"]
            knowledge_repo = ku["knowledge_repo"]

            # Нужен и Discourse аккаунт с blog_category_id
            account = account_map.get(chat_id)
            if not account:
                continue
            category_id = account.get("blog_category_id")
            if not category_id:
                continue

            # Per-user scan индекса знаний
            client = create_content_client(token, knowledge_repo)
            try:
                today = datetime.now().date()
                cutoff = today - timedelta(days=14)
                current_year = today.year
                all_posts = []

                def _is_recent(filename: str) -> bool:
                    if backfill:
                        return True
                    try:
                        match = re.search(r'\b(\d{4})-(\d{2})-(\d{2})\b', filename)
                        if not match:
                            return True
                        file_date = datetime(int(match.group(1)), int(match.group(2)), int(match.group(3))).date()
                        return file_date >= cutoff
                    except (ValueError, IndexError):
                        return True

                # Рекурсивный обход: год → месячные папки → файлы + подпапки (мультиканальные посты)
                # backfill дополнительно берёт прошлый год — иначе пост,
                # висящий в ready через границу года, тоже был бы невидим.
                year_paths = [f"docs/{current_year}"]
                if backfill:
                    year_paths.append(f"docs/{current_year - 1}")

                scan_paths = []
                for year_path in year_paths:
                    month_dirs = await client.list_dirs(year_path)
                    # Fallback: если нет подпапок — сканировать плоско (обратная совместимость)
                    scan_paths.extend([f"{year_path}/{d}" for d in month_dirs] if month_dirs else [year_path])

                all_files = []
                for scan_path in scan_paths:
                    files_in_dir = await client.list_files(scan_path)
                    all_files.extend(files_in_dir)
                    # Проверяем подпапки (мультиканальные посты)
                    sub_dirs = await client.list_dirs(scan_path)
                    for sd in sub_dirs:
                        sub_files = await client.list_files(f"{scan_path}/{sd}")
                        all_files.extend(sub_files)

                for f in all_files:
                    if f["name"] == "README.md" or not _is_recent(f["name"]):
                        continue
                    result = await client.read_file(f["path"])
                    if not result:
                        continue
                    content, sha = result
                    # Ранний выход: нет frontmatter → пропускаем
                    if not content.startswith("---"):
                        continue
                    fm = parse_frontmatter(content)
                    if fm.get("type") != "post":
                        continue
                    all_posts.append({
                        "path": f["path"],
                        "sha": sha,
                        "title": fm.get("title", f["name"]),
                        "status": fm.get("status", "draft"),
                        "target": fm.get("target", ""),
                        "tags": fm.get("tags", []),
                        "created": fm.get("created", ""),
                        "audience": fm.get("audience", ""),
                        "content": content,
                    })

                logger.info(f"[Publisher] Scanned {len(all_posts)} posts from {knowledge_repo} for chat_id={chat_id}")

                # Reconciliation: dedup by source_file AND title
                published_files = await get_all_published_source_files(chat_id)
                published_titles = await get_all_published_titles_lower(chat_id)
                scheduled_files = await get_all_scheduled_source_files(chat_id)
                scheduled_titles = await get_all_scheduled_titles_lower(chat_id)

                # Найти ready+club посты, которые ещё не опубликованы и не запланированы
                candidates = []
                for post in all_posts:
                    if post["status"] != "ready":
                        continue
                    if post["target"] != "club":
                        continue
                    title_lower = post["title"].lower()
                    if post["path"] in published_files:
                        continue
                    if title_lower in published_titles:
                        continue
                    if post["path"] in scheduled_files:
                        continue
                    if title_lower in scheduled_titles:
                        continue
                    candidates.append(post)

                if not candidates:
                    logger.info(f"[Publisher] No new candidates for chat_id={chat_id} (total posts={len(all_posts)}, published_files={len(published_files)}, published_titles={len(published_titles)}, scheduled_titles={len(scheduled_titles)})")
                    # Queue watch (только при notify=True, т.е. из cron, не из startup scan)
                    if notify:
                        queue_count = await get_scheduled_count(chat_id)
                        recorded = queue_count < PUBLISHER_MIN_QUEUE and await record_queue_low(
                            chat_id, pending_count=queue_count,
                            min_queue=PUBLISHER_MIN_QUEUE, day=moscow_today(),
                        )
                        if queue_count < PUBLISHER_MIN_QUEUE and not (recorded and routes_via_center(chat_id)):
                            drafts = [p["title"] for p in all_posts
                                      if p["status"] == "draft" and p["target"] == "club"]
                            draft_hint = ""
                            if drafts:
                                draft_hint = "\n\nДрафты для клуба:\n" + "\n".join(f"  • {t}" for t in drafts[:5])
                            await bot.send_message(
                                chat_id,
                                f"В очереди публикаций: {queue_count} (мин. {PUBLISHER_MIN_QUEUE}).\n"
                                f"Нужны новые посты со status: ready и target: club.{draft_hint}",
                            )
                    continue

                # Auto-schedule: распределить по ближайшим слотам
                from db.queries.users import moscow_now

                now_msk = moscow_now()

                # Парсинг каденции
                day_map = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
                pub_days = [day_map[d.strip()] for d in PUBLISHER_DAYS.split(",") if d.strip() in day_map]
                if not pub_days:
                    pub_days = [0, 3]  # Default: Пн/Чт

                hour, minute = 10, 0
                try:
                    parts = PUBLISHER_TIME.split(":")
                    hour, minute = int(parts[0]), int(parts[1])
                except (ValueError, IndexError):
                    pass

                # Разделить: итоги недели (тег "итоги-недели") vs обычные посты
                weekly_reviews = [p for p in candidates if "итоги-недели" in (p.get("tags") or [])]
                regular = sorted(
                    (p for p in candidates if "итоги-недели" not in (p.get("tags") or [])),
                    key=lambda p: (str(p.get("created", "")), p["path"]),
                )

                from clients.github_content import strip_frontmatter
                import json

                scheduled_posts = []

                # Понедельник закреплён за итогами прошлой недели. Берём только
                # свежий обзор: старый ready-обзор не должен занять следующий понедельник.
                monday = now_msk.date() - timedelta(days=now_msk.weekday())
                monday_time = datetime.combine(
                    monday, datetime.min.time().replace(hour=hour, minute=minute)
                )
                if now_msk.replace(tzinfo=None) < monday_time and 0 in pub_days:
                    fresh_reviews = [
                        p for p in weekly_reviews
                        if str(p.get("created", ""))[:10] >= (monday - timedelta(days=1)).isoformat()
                        and str(p.get("created", ""))[:10] <= monday.isoformat()
                    ]
                else:
                    fresh_reviews = []
                if len(fresh_reviews) > 1:
                    logger.warning("[Publisher] %d weekly reviews ready for one Monday slot; scheduling newest", len(fresh_reviews))
                for wr in sorted(fresh_reviews, key=lambda p: (str(p.get("created", "")), p["path"]), reverse=True)[:1]:
                    slot_time = monday_time - timedelta(hours=3)  # MSK→UTC
                    raw = strip_frontmatter(wr["content"])
                    tags_json = json.dumps(wr["tags"]) if isinstance(wr["tags"], list) else "[]"
                    pub_id = await schedule_publication(
                        chat_id=chat_id,
                        title=wr["title"],
                        raw=raw,
                        category_id=category_id,
                        schedule_time=slot_time,
                        tags=tags_json,
                        source_file=wr["path"],
                    )
                    if pub_id:
                        scheduled_posts.append((pub_id, wr["title"], slot_time))
                        logger.info(f"[Publisher] Auto-scheduled weekly review: {wr['title']!r} → {slot_time}")
                    else:
                        logger.info(f"[Publisher] Weekly review already scheduled (duplicate skipped): {wr['title']!r}")

                # Regular → Чт (исключить зарезервированный для итогов Пн)
                regular_pub_days = [d for d in pub_days if d != 0]
                if not regular_pub_days:
                    regular_pub_days = [3]  # Чт

                occupied_dates = await get_scheduled_dates(chat_id)
                slots = []
                check_date = now_msk.date() + timedelta(days=1)  # Начинаем с завтра
                max_check = max(60, 7 * (len(regular) + len(occupied_dates) + 2))

                for _ in range(max_check):
                    if check_date.weekday() in regular_pub_days and check_date not in occupied_dates:
                        slot_time = datetime.combine(check_date, datetime.min.time().replace(hour=hour, minute=minute)) - timedelta(hours=3)  # MSK→UTC
                        slots.append(slot_time)
                        occupied_dates.add(check_date)  # Не дублировать в рамках одного scan
                        if len(slots) >= len(regular):
                            break
                        # Пропуск по интервалу (1 раз в N дней)
                        check_date += timedelta(days=PUBLISHER_INTERVAL)
                        continue
                    check_date += timedelta(days=1)

                for post, slot in zip(regular, slots):
                    raw = strip_frontmatter(post["content"])
                    tags_json = json.dumps(post["tags"]) if isinstance(post["tags"], list) else "[]"
                    pub_id = await schedule_publication(
                        chat_id=chat_id,
                        title=post["title"],
                        raw=raw,
                        category_id=category_id,
                        schedule_time=slot,
                        tags=tags_json,
                        source_file=post["path"],
                    )
                    if pub_id:
                        scheduled_posts.append((pub_id, post["title"], slot))
                        logger.info(f"[Publisher] Auto-scheduled: {post['title']!r} → {slot}")
                    else:
                        logger.info(f"[Publisher] Regular post already scheduled (duplicate skipped): {post['title']!r}")

                # Уведомить
                recorded = [
                    await record_publication(
                        chat_id, status="scheduled", publication_id=pub_id,
                        title=title, scheduled_for=slot,
                    )
                    for pub_id, title, slot in scheduled_posts
                ]
                if scheduled_posts and not (all(recorded) and routes_via_center(chat_id)):
                    lines = [f"  • «{title}» — {format_pub_slot_msk(slot + timedelta(hours=3))}" for _, title, slot in scheduled_posts]  # UTC→MSK
                    await bot.send_message(
                        chat_id,
                        f"Добавлено в график публикаций ({len(scheduled_posts)}):\n" + "\n".join(lines),
                    )

                # Queue Watch (только при notify=True)
                if notify:
                    new_queue = await get_scheduled_count(chat_id)
                    recorded = new_queue < PUBLISHER_MIN_QUEUE and await record_queue_low(
                        chat_id, pending_count=new_queue,
                        min_queue=PUBLISHER_MIN_QUEUE, day=moscow_today(),
                    )
                    if new_queue < PUBLISHER_MIN_QUEUE and not (recorded and routes_via_center(chat_id)):
                        drafts = [p["title"] for p in all_posts
                                  if p["status"] == "draft" and p["target"] == "club"]
                        draft_hint = ""
                        if drafts:
                            draft_hint = "\n\nДрафты для клуба:\n" + "\n".join(f"  • {t}" for t in drafts[:5])
                        await bot.send_message(
                            chat_id,
                            f"В очереди: {new_queue} (мин. {PUBLISHER_MIN_QUEUE}). Нужны новые посты!{draft_hint}",
                        )

            except Exception as e:
                logger.error(f"[Publisher] Scan error for chat_id={chat_id}, repo={knowledge_repo}: {e}", exc_info=True)
            finally:
                await client.close()

    except Exception as e:
        logger.error(f"[Publisher] Smart scan error: {e}", exc_info=True)
    finally:
        await bot.session.close()


async def _discourse_check_comments():
    """Проверить новые комментарии к опубликованным постам (каждый час)."""
    if _discourse_comment_poll_lock.locked():
        logger.warning("[Discourse] Previous comment polling run is still active")
        return
    async with _discourse_comment_poll_lock:
        await _discourse_check_comments_unlocked()


async def _discourse_check_comments_unlocked():
    """Выполнить один защищённый от наложения пакет опроса Discourse."""
    global _discourse_rate_limited_until

    cooldown_remaining = _discourse_rate_limited_until - time.monotonic()
    if cooldown_remaining > 0:
        logger.info(
            "[Discourse] Comment polling skipped during rate-limit cooldown; "
            "remaining=%ss",
            round(cooldown_remaining, 1),
        )
        return

    from clients.discourse import DiscourseError, DiscourseRateLimitError, discourse
    if not discourse:
        return

    from db.queries.discourse import (
        get_posts_for_comment_check,
        update_post_comments_count,
        increment_comment_check_failures,
        mark_comment_check_attempt,
    )

    posts = await get_posts_for_comment_check()
    if not posts:
        return

    bot = Bot(token=_bot_token)
    try:
        for index, post in enumerate(posts):
            if index:
                await asyncio.sleep(_DISCOURSE_COMMENT_REQUEST_INTERVAL_SECONDS)
            topic_id = post.get("discourse_topic_id")
            try:
                topic = await discourse.get_topic(topic_id)
                if topic is None:
                    await increment_comment_check_failures(topic_id)
                    logger.info(f"[Discourse] Topic {topic_id} not found, failures incremented")
                    continue

                new_count = topic.get("posts_count")
                old_count = post.get("posts_count", 1)
                if not isinstance(new_count, int) or new_count < 1:
                    raise DiscourseError(
                        f"Discourse topic {topic_id} has invalid posts_count"
                    )

                if new_count > old_count:
                    # Есть новые комментарии
                    diff = new_count - old_count
                    slug = topic.get("slug", "")
                    url = f"https://systemsworld.club/t/{slug}/{topic_id}"
                    title = post.get("title", "")

                    word = "комментарий" if diff == 1 else "комментариев" if diff > 4 else "комментария"
                    await bot.send_message(
                        post["chat_id"],
                        f"Новый {word} ({diff}) к посту *{title}*\n\n{url}",
                        parse_mode="Markdown",
                    )
                    await update_post_comments_count(topic_id, new_count)
                    logger.info(f"[Discourse] New comments for topic {topic_id}: {old_count} -> {new_count}")
                else:
                    # В том числе после удаления/модерации комментария.
                    await update_post_comments_count(topic_id, new_count)
            except DiscourseRateLimitError as exc:
                cooldown = min(
                    max(_DISCOURSE_RATE_LIMIT_COOLDOWN_SECONDS, exc.retry_after),
                    _DISCOURSE_RATE_LIMIT_MAX_COOLDOWN_SECONDS,
                )
                _discourse_rate_limited_until = time.monotonic() + cooldown
                logger.error(
                    DISCOURSE_RATE_LIMIT_LOG,
                    cooldown,
                )
                break
            except DiscourseError as exc:
                logger.warning(
                    "[Discourse] Comment check deferred for topic %s: %s",
                    topic_id,
                    exc,
                )
                try:
                    await mark_comment_check_attempt(topic_id)
                except Exception:
                    logger.exception(
                        "[Discourse] Failed to record comment check attempt for topic %s",
                        topic_id,
                    )
            except Exception as exc:
                logger.exception(
                    "[Discourse] Unexpected comment check error for topic %s: %s",
                    topic_id,
                    exc,
                )
                try:
                    await mark_comment_check_attempt(topic_id)
                except Exception:
                    logger.exception(
                        "[Discourse] Failed to record comment check attempt for topic %s",
                        topic_id,
                    )
    finally:
        await bot.session.close()


async def _discourse_typing_collect():
    """WP-327 Phase 3б: собрать typing events из Discourse (ежедневно 03:30 UTC)."""
    try:
        from helpers.discourse_typing_collector import collect_discourse_typing
        await collect_discourse_typing()
    except Exception as exc:
        logger.error("[discourse_typing_collect] unexpected error: %s", exc, exc_info=True)


async def _wakatime_typing_collect():
    """WP-327 Phase 4: собрать typing events из WakaTime (ежедневно 22:00 UTC)."""
    try:
        from helpers.wakatime_typing_collector import collect_wakatime_typing
        await collect_wakatime_typing()
    except Exception as exc:
        logger.error("[wakatime_typing_collect] unexpected error: %s", exc, exc_info=True)


async def _refresh_subscribers_snapshot():
    """WP-327 Этап 13: обновить daily snapshot подписчиков (tier >= T2) в rewards DB.

    Запускается в 01:00 UTC (04:00 МСК) ежедневно + при старте (+60s) как fallback.
    ON CONFLICT DO NOTHING → idempotent, повторный запуск безопасен.
    Fail-open не применяется здесь: это batch-job, не критический path.
    """
    try:
        from db.connection import get_pool, get_rewards_pool

        # Шаг 1: выбрать account_id (ory_id) подписчиков T2+ из основной БД бота
        main_pool = await get_pool()
        async with main_pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT ory_id FROM public.users"
                " WHERE tier IN ('T2', 'T3', 'T4', 'T5') AND ory_id IS NOT NULL"
            )

        if not rows:
            logger.info("[SubscribersSnapshot] No T2+ users with ory_id found — snapshot skipped")
            return

        account_ids = [str(r["ory_id"]) for r in rows]

        # Шаг 2: upsert в rewards.subscribers_snapshot для CURRENT_DATE
        rewards_pool = await get_rewards_pool()
        async with rewards_pool.acquire() as conn:
            await conn.executemany(
                """
                INSERT INTO public.subscribers_snapshot (account_id, snapshot_date)
                VALUES ($1::uuid, CURRENT_DATE)
                ON CONFLICT (account_id, snapshot_date) DO NOTHING
                """,
                [(aid,) for aid in account_ids],
            )

            # Шаг 3: staleness check
            health = await conn.fetchrow(
                "SELECT status, today_count FROM public.v_subscribers_snapshot_health"
            )

            # Шаг 4: cleanup старых записей (> 3 дней)
            deleted_rows = await conn.fetch(
                "DELETE FROM public.subscribers_snapshot"
                " WHERE snapshot_date < CURRENT_DATE - 3 RETURNING account_id"
            )
            deleted = len(deleted_rows)

        status = health["status"] if health else "stale_critical"
        today_count = health["today_count"] if health else 0
        logger.info(
            "[SubscribersSnapshot] Refreshed: %d account_ids upserted, health=%s today_count=%d, cleanup=%s rows",
            len(account_ids), status, today_count, deleted,
        )

        if status != "ok":
            dev_chat_id = os.getenv("DEVELOPER_CHAT_ID")
            if dev_chat_id and _bot_token:
                bot = Bot(token=_bot_token)
                try:
                    await bot.send_message(
                        int(dev_chat_id),
                        f"⚠️ <b>[WP-327] subscribers_snapshot stale</b>\n"
                        f"status={status}, today_count={today_count}",
                        parse_mode="HTML",
                    )
                finally:
                    await bot.session.close()

    except Exception as exc:
        logger.error("[SubscribersSnapshot] refresh failed: %s", exc, exc_info=True)
