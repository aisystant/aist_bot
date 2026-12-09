"""
Тонкие aiogram хендлеры для команд.

Каждый хендлер: получить пользователя → делегировать в Dispatcher.
Вся бизнес-логика — в State Machine (states/).
"""

import asyncio
import logging
import traceback

from aiogram import Router
from aiogram.types import Message
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext

from db.queries import get_intern
from db.queries.users import is_onboarded
from i18n import t

logger = logging.getLogger(__name__)

commands_router = Router(name="commands")


_HEAVY_SOFT_TIMEOUT = 6.0   # "updating..." notice; 3 s fired on a ready digest (WP-5 F76, 12.11)
_HEAVY_HARD_TIMEOUT = 30.0  # "taking longer, will send when ready" notice; work goes on
# Final cap: on-demand digest generation is itself bounded by 90 s (states/feed/digest.py).
_HEAVY_FINAL_TIMEOUT = 120.0


async def _safe_route(message: Message, state: FSMContext, intern: dict, route_coro):
    """Обёртка: clear FSM → route через SM → catch ошибки."""
    lang = intern.get('language', 'ru') or 'ru'
    try:
        await state.clear()
        await route_coro
    except Exception as e:
        logger.error(f"[CMD] SM routing error for chat_id={message.chat.id}: {e}")
        logger.error(traceback.format_exc())
        await message.answer(t('errors.processing_error', lang))

        # WP-151 Ф3: error_shown
        from db.queries.events import log_event
        await log_event(message.chat.id, 'error_shown', {
            'error_key': str(e)[:200],
            'handler': '_safe_route',
        })


# chat_ids with a heavy command still running: a repeated /feed must not build a second digest.
_heavy_in_flight: set[int] = set()


async def _safe_route_heavy(message: Message, state: FSMContext, intern: dict, route_coro, command: str):
    """Circuit breaker для тяжёлых команд (/feed). Защита от Neon pool contention + retry storms.

    WP-5 F77: after the hard timeout the work is no longer dropped silently. The reader is told
    it takes longer and the result arrives when ready; only the final cap cancels it, with a
    visible error message. One heavy command per chat at a time.
    """
    lang = intern.get('language', 'ru') or 'ru'
    chat_id = message.chat.id
    if chat_id in _heavy_in_flight:
        route_coro.close()  # never started; close to avoid "coroutine was never awaited"
        logger.info(f"[CMD] /{command} chat_id={chat_id}: previous run still in progress, skipped")
        await message.answer(t('feed.slow_generation', lang))
        return

    _heavy_in_flight.add(chat_id)
    task = asyncio.create_task(route_coro)
    try:
        await state.clear()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=_HEAVY_SOFT_TIMEOUT)
        except asyncio.TimeoutError:
            await message.answer(t('feed.updating', lang))
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=_HEAVY_HARD_TIMEOUT - _HEAVY_SOFT_TIMEOUT)
            except asyncio.TimeoutError:
                logger.warning(f"[CMD] SLOW /{command} chat_id={chat_id}: still working after {_HEAVY_HARD_TIMEOUT:.0f}s")
                await message.answer(t('feed.slow_generation', lang))
                try:
                    await asyncio.wait_for(task, timeout=_HEAVY_FINAL_TIMEOUT - _HEAVY_HARD_TIMEOUT)
                except asyncio.TimeoutError:
                    logger.error(f"[CMD] HARD TIMEOUT for /{command} chat_id={chat_id}")
                    await message.answer(t('errors.generation_timeout', lang))
                    from db.queries.events import log_event
                    await log_event(chat_id, 'error_shown', {
                        'error_key': f'heavy_timeout:{command}',
                        'handler': '_safe_route_heavy',
                    })
    except Exception as e:
        logger.error(f"[CMD] SM routing error for /{command} chat_id={chat_id}: {e}")
        await message.answer(t('errors.processing_error', lang))
    finally:
        _heavy_in_flight.discard(chat_id)
        if task and not task.done():
            task.cancel()


@commands_router.message(Command("mode"))
async def cmd_mode(message: Message, state: FSMContext):
    """Главное меню через Dispatcher → common.mode_select."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    intern = await get_intern(message.chat.id)
    if not await is_onboarded(intern):
        lang = intern.get('language', 'ru') if intern else 'ru'
        await message.answer(t('profile.first_start', lang))
        return

    if dispatcher and dispatcher.is_sm_active:
        await _safe_route(message, state, intern, dispatcher.route_command('mode', intern, context={'source': 'mode'}))
        return

    lang = intern.get('language', 'ru') or 'ru'
    await message.answer(t('errors.processing_error', lang))


@commands_router.message(Command("learn"))
async def cmd_learn(message: Message, state: FSMContext):
    """Начать обучение — mode-aware через Dispatcher."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    intern = await get_intern(message.chat.id)
    if not await is_onboarded(intern):
        lang = intern.get('language', 'ru') if intern else 'ru'
        await message.answer(t('profile.first_start', lang))
        return

    if dispatcher and dispatcher.is_sm_active:
        # WP-330 cutover (2026-06-05): марафон-пользователей — в новый формат,
        # не в старую SM (workshop.marathon.lesson). Лента идёт прежним путём.
        from handlers.marathon import try_deliver_new_marathon
        if await try_deliver_new_marathon(message.chat.id, message, intern):
            return
        await _safe_route(message, state, intern, dispatcher.route_learn(intern))
        return

    lang = intern.get('language', 'ru') if intern else 'ru'
    await message.answer(t('errors.processing_error', lang))


@commands_router.message(Command("feed"))
async def cmd_feed(message: Message, state: FSMContext):
    """Вход в режим Лента через Dispatcher."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    intern = await get_intern(message.chat.id)
    if not await is_onboarded(intern):
        lang = intern.get('language', 'ru') if intern else 'ru'
        await message.answer(t('profile.first_start', lang))
        return

    if dispatcher and dispatcher.is_sm_active:
        await _safe_route_heavy(message, state, intern, dispatcher.route_command('feed', intern), 'feed')
        return

    lang = intern.get('language', 'ru') or 'ru'
    await message.answer(t('feed.not_available', lang))


@commands_router.message(Command("train"))
async def cmd_train(message: Message, state: FSMContext):
    """Тренировка принципов через Dispatcher → training.dashboard."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    intern = await get_intern(message.chat.id)
    if not await is_onboarded(intern):
        lang = intern.get('language', 'ru') if intern else 'ru'
        await message.answer(t('profile.first_start', lang))
        return

    if dispatcher and dispatcher.is_sm_active:
        await _safe_route(message, state, intern, dispatcher.route_command('train', intern))
        return

    lang = intern.get('language', 'ru') or 'ru'
    await message.answer(t('errors.processing_error', lang))


@commands_router.message(Command("profile"))
async def cmd_profile(message: Message, state: FSMContext):
    """Профиль пользователя через Dispatcher → common.profile."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    intern = await get_intern(message.chat.id)
    if not await is_onboarded(intern):
        lang = intern.get('language', 'ru') if intern else 'ru'
        await message.answer(t('errors.try_again', lang) + " /start")
        return

    if dispatcher and dispatcher.is_sm_active:
        await _safe_route(message, state, intern, dispatcher.route_command('profile', intern))
        return

    lang = intern.get('language', 'ru') or 'ru'
    await message.answer(t('errors.processing_error', lang))


@commands_router.message(Command("settings"))
async def cmd_settings(message: Message, state: FSMContext):
    """Настройки системы через Dispatcher → common.settings."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    intern = await get_intern(message.chat.id)
    if not await is_onboarded(intern):
        lang = intern.get('language', 'ru') if intern else 'ru'
        await message.answer(t('errors.try_again', lang) + " /start")
        return

    if dispatcher and dispatcher.is_sm_active:
        await _safe_route(message, state, intern, dispatcher.route_command('settings', intern))
        return

    # Legacy fallback — show update screen directly
    from handlers.settings import _show_update_screen
    await _show_update_screen(message, intern, state)


_TIER_DESCRIPTIONS = {
    0: "T0 — аккаунт не подключён к Aisystant",
    1: "T1 — аккаунт подключён, активной подписки нет",
    2: "T2 — подписка «Инженерия интеллекта» активна",
    3: "T3 — подписка + цифровой двойник подключён",
    4: "T4 — подписка + цифровой двойник + GitHub",
    5: "T5 — администратор платформы",
}


@commands_router.message(Command("tier"))
async def cmd_tier(message: Message, state: FSMContext):
    """Показать реальный тир пользователя (WP-7 TIR3).

    Считает тир заново через detect_ui_tier (источник — Aisystant + contract),
    а не читает устаревший кэш public.users.tier.
    """
    from core.tier_detector import detect_ui_tier

    chat_id = message.chat.id
    tier_num = await detect_ui_tier(chat_id)
    description = _TIER_DESCRIPTIONS.get(tier_num, f"T{tier_num}")
    await message.answer(f"Твой тир: {description}")


async def _route_to_mydata(message: Message, state: FSMContext, context: dict = None) -> None:
    """Общий вход в utility.mydata для /mydata и /mydata_delete."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    intern = await get_intern(message.chat.id)
    # Deletion is open to anyone the bot knows, onboarded or not: a person who stopped mid-onboarding
    # still has data (profile, consents, Ory link) and /privacy promises this command (WP-554 F17).
    wants_delete = bool(context) and context.get('action') == 'delete'
    if not intern or not (wants_delete or await is_onboarded(intern)):
        lang = intern.get('language', 'ru') if intern else 'ru'
        await message.answer(t('profile.first_start', lang))
        return

    if dispatcher and dispatcher.is_sm_active:
        await _safe_route(message, state, intern, dispatcher.route_command('mydata', intern, context))
        return

    lang = intern.get('language', 'ru') or 'ru'
    await message.answer(t('errors.processing_error', lang))


@commands_router.message(Command("mydata"))
async def cmd_mydata(message: Message, state: FSMContext):
    """Персональный дата-центр через Dispatcher → utility.mydata."""
    await _route_to_mydata(message, state)


@commands_router.message(Command("mydata_delete"))
async def cmd_mydata_delete(message: Message, state: FSMContext):
    """Прямой вход в подтверждение удаления данных (/privacy обещает эту команду).

    Telegram не допускает дефис в именах команд — /mydata-delete из текста
    /privacy технически не парсится как команда (найдено 2026-08-07); это
    подчёркивание, /privacy поправлен на него же.
    """
    await _route_to_mydata(message, state, context={'action': 'delete'})


@commands_router.message(Command("waka"))
async def cmd_waka(message: Message, state: FSMContext):
    """WakaTime — статистика рабочего времени пользователя."""
    intern = await get_intern(message.chat.id)
    if not await is_onboarded(intern):
        lang = intern.get('language', 'ru') if intern else 'ru'
        await message.answer(t('profile.first_start', lang))
        return

    lang = intern.get('language', 'ru') or 'ru'

    # Per-user key из БД (как GitHub — каждый подключает свой)
    from db.queries.wakatime import get_wakatime_connection
    waka_conn = await get_wakatime_connection(message.chat.id)

    if not waka_conn:
        await message.answer(
            t('settings.waka_intro', lang) + "\n\n"
            + t('settings.waka_enter_key', lang).replace(':', '') + " → /settings",
            parse_mode="Markdown",
        )
        return

    api_key = waka_conn.get('api_key')
    from clients.wakatime import wakatime_client

    try:
        today_sum, yesterday_sum, week = await asyncio.gather(
            wakatime_client.get_day_summary(api_key, day=None, today=True),
            wakatime_client.get_day_summary(api_key),
            wakatime_client.get_week_summary(api_key),
        )
        text = wakatime_client.format_telegram(today_sum, yesterday_sum, week)
        await message.answer(text, parse_mode="Markdown")
    except Exception as e:
        logger.error(f"[CMD] /waka error for chat_id={message.chat.id}: {e}")
        await message.answer(t('errors.processing_error', lang))


@commands_router.message(Command("navigator"))
async def cmd_navigator(message: Message, state: FSMContext):
    """WP-156: Явная точка входа к Навигатору (MIM.R.007)."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    intern = await get_intern(message.chat.id)
    if not await is_onboarded(intern):
        lang = intern.get('language', 'ru') if intern else 'ru'
        await message.answer(t('profile.first_start', lang))
        return

    if dispatcher and dispatcher.is_sm_active:
        await _safe_route(message, state, intern, dispatcher.route_command('navigator', intern))
        return

    lang = intern.get('language', 'ru') or 'ru'
    await message.answer(t('errors.processing_error', lang))


@commands_router.message(Command("test"))
@commands_router.message(Command("assessment"))
async def cmd_assessment(message: Message, state: FSMContext):
    """Запуск теста оценки систематичности через Dispatcher."""
    logger.info(f"[CMD] /test received from chat_id={message.chat.id}")
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    try:
        intern = await get_intern(message.chat.id)
    except Exception as e:
        logger.error(f"[CMD] /test get_intern failed: {e}")
        await message.answer("⚠️ Ошибка загрузки профиля. Попробуйте позже.")
        return

    if not await is_onboarded(intern):
        lang = intern.get('language', 'ru') if intern else 'ru'
        await message.answer(t('profile.first_start', lang))
        return

    if dispatcher and dispatcher.is_sm_active:
        await _safe_route(message, state, intern, dispatcher.route_command('assessment', intern))
        return

    logger.warning(f"[CMD] /test: no active SM (dispatcher={bool(dispatcher)})")
    lang = intern.get('language', 'ru') or 'ru'
    await message.answer(t('errors.processing_error', lang))
