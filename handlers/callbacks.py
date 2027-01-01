from __future__ import annotations

"""
Тонкие aiogram callback хендлеры.

Роутят callback queries в Dispatcher / State Machine.
"""

import logging
from datetime import datetime, timezone

from aiogram import Router, F
from aiogram.types import CallbackQuery
from aiogram.fsm.context import FSMContext

from db.queries import get_intern
from core.nc_answer import ANSWER_CALLBACK_PREFIX
from core.nc_preferences import MUTE_CALLBACK_PREFIX
from core.tracing import callback_label
from engines.shared.mentor_trace import strip_service_lines
from i18n import t
from states.feed.pause import PAUSE_CALLBACK, RESUME_CALLBACK
from states.feed.pause import handle_toggle as handle_feed_toggle

logger = logging.getLogger(__name__)

callbacks_router = Router(name="callbacks")


# === Noop (разделители меню) ===

@callbacks_router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery):
    """Разделитель в меню — без действия."""
    await callback.answer()


# === «Не присылать такое» под подсказкой (WP-568 Ф19 Э4б) ===

@callbacks_router.callback_query(F.data.startswith(MUTE_CALLBACK_PREFIX))
async def cb_nc_mute_kind(callback: CallbackQuery):
    """Switch a nudge kind off in the Notification Center for this person.

    The press is kept locally first, so it holds even while the center is down;
    the scheduler resends it until the center confirms (core.nc_preferences).
    """
    from core.nc_preferences import PILOT_KINDS, record_press, settings_available

    kind = callback.data[len(MUTE_CALLBACK_PREFIX):]
    chat_id = callback.message.chat.id
    intern = await get_intern(chat_id)
    lang = ((intern or {}).get('language') or 'ru')
    logger.info("[CB] nc mute kind=%s", kind)
    if kind not in PILOT_KINDS:
        logger.warning("[CB] nc mute: unknown kind %s", kind)
        await callback.answer()
        return
    try:
        outcome = await record_press(chat_id, kind, datetime.now(timezone.utc))
    except Exception as e:
        logger.error("[CB] nc mute failed kind=%s: %s: %s", kind, type(e).__name__, e)
        await callback.answer(t('errors.processing_error', lang), show_alert=True)
        return
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception as e:
        logger.debug("[CB] nc mute: keyboard not removed: %s", e)
    if outcome == "superseded":
        # The switch of this kind changed in another window after the press.
        await callback.message.answer(t('notification_center.mute_kind_superseded', lang))
    elif outcome in ("not_disableable", "kind_not_found"):
        await callback.message.answer(t('notification_center.mute_kind_refused', lang))
    else:  # applied, already off, kept in the bot, or waiting for the center
        title = t(f'notification_center.kind_title.{kind}', lang)
        # Only an unconfirmed press can come from a person without a linked account.
        reply = 'mute_kind_done' if outcome or await settings_available(chat_id) else 'mute_kind_done_unlinked'
        await callback.message.answer(t(f'notification_center.{reply}', lang, title=title))


# === Ответ на запрос подтверждения из Центра уведомлений (WP-568 Ф27) ===

_ANSWER_TEXT_KEYS = {
    "recorded": "notification_center.answer_recorded",
    "already_answered": "notification_center.answer_already",
    "other_answer_exists": "notification_center.answer_already",
    "expired": "notification_center.answer_expired",
}


@callbacks_router.callback_query(F.data.startswith(ANSWER_CALLBACK_PREFIX))
async def cb_nc_answer(callback: CallbackQuery):
    """Pass a press to the Notification Center; it keeps the first answer.

    The identity is the person who pressed (from_user.id), not the chat: the center
    accepts the answer only from the chat the request was delivered to, so a press
    in any other chat is refused there.
    """
    from core.nc_answer import parse_callback, post_answer

    intern = await get_intern(callback.from_user.id)
    lang = ((intern or {}).get('language') or 'ru')
    parsed = parse_callback(callback.data or "")
    if parsed is None:
        logger.warning("[CB] nc answer: malformed callback data")
        await callback.answer(t('notification_center.answer_unavailable', lang), show_alert=True)
        return
    token, option_id = parsed
    reply = await post_answer(token, option_id, callback.from_user.id)
    if reply is None:
        # Nothing was recorded: the buttons stay so the person can press again.
        await callback.answer(t('errors.processing_error', lang), show_alert=True)
        return
    result = reply["result"]
    logger.info("[CB] nc answer result=%s", result)
    key = _ANSWER_TEXT_KEYS.get(result, "notification_center.answer_unavailable")
    label = reply.get("label") if isinstance(reply.get("label"), str) else ""
    text = t(key, lang, label=label)
    await callback.answer(text)
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(text)
    except Exception as e:
        logger.warning("[CB] nc answer: message not updated: %s", type(e).__name__)


# === Сервисный реестр: единая точка входа для service:* callbacks ===

@callbacks_router.callback_query(F.data.startswith("service:"))
async def cb_service_select(callback: CallbackQuery, state: FSMContext):
    """Callback из главного меню (service registry).

    Формат callback_data: "service:{service_id}"
    Роутит в entry_state сервиса из реестра.
    """
    from handlers import get_dispatcher
    from core.registry import registry

    dispatcher = get_dispatcher()
    await callback.answer()

    intern = await get_intern(callback.message.chat.id)
    if not intern:
        return

    service = registry.resolve_callback(callback.data)
    if not service:
        logger.warning(f"[CB] Unknown service callback: {callback.data}")
        return

    if not (dispatcher and dispatcher.is_sm_active):
        lang = intern.get('language', 'ru') or 'ru'
        await callback.message.answer(t('errors.processing_error', lang))
        return

    # Определяем entry_state с учётом режима (mode-aware)
    entry_state = service.get_entry_state(intern)
    logger.info(f"[CB] Service select: {service.id} → {entry_state}")

    # Записываем аналитику использования сервиса
    await registry.record_usage(callback.message.chat.id, service.id)

    await state.clear()
    await callback.message.edit_reply_markup()
    # WP-330 cutover: сервис marathon → новый формат, не старая SM
    if service.id == 'marathon':
        from handlers.marathon import try_deliver_new_marathon
        if await try_deliver_new_marathon(callback.message.chat.id, callback.message, intern):
            return
    await dispatcher.go_to(intern, entry_state)


# === Legacy callbacks (обратная совместимость) ===

@callbacks_router.callback_query(F.data == "learn")
async def cb_learn(callback: CallbackQuery, state: FSMContext):
    """Callback 'Учиться' — mode-aware через Dispatcher."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    await callback.answer()
    await callback.message.edit_reply_markup()

    intern = await get_intern(callback.message.chat.id)
    if not intern:
        return

    if dispatcher and dispatcher.is_sm_active:
        await state.clear()
        # WP-330 cutover: марафон → новый формат, не старая SM
        from handlers.marathon import try_deliver_new_marathon
        if await try_deliver_new_marathon(callback.message.chat.id, callback.message, intern):
            return
        await dispatcher.route_learn(intern)
        return

    lang = intern.get('language', 'ru') or 'ru'
    await callback.message.answer(t('errors.processing_error', lang))


@callbacks_router.callback_query(F.data == "later")
async def cb_later(callback: CallbackQuery):
    """Callback 'Позже'."""
    intern = await get_intern(callback.message.chat.id)
    lang = intern.get('language', 'ru') or 'ru'
    await callback.answer()
    await callback.message.edit_text(t('fsm.see_you_later', lang, time=intern['schedule_time']))


@callbacks_router.callback_query(F.data == "feed")
async def cb_feed(callback: CallbackQuery, state: FSMContext):
    """Callback для входа в Ленту."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    await callback.answer()
    await callback.message.edit_reply_markup()

    intern = await get_intern(callback.message.chat.id)
    if not intern:
        return

    if dispatcher and dispatcher.is_sm_active:
        await state.clear()
        await dispatcher.route_command('feed', intern)
        return

    lang = intern.get('language', 'ru') or 'ru'
    await callback.message.answer(t('feed.not_available', lang))


# === Tailor (Портной, WP-149) — entry closed (WP-262 F3a, wave 0b) ===

@callbacks_router.callback_query(F.data.startswith("tailor_"))
async def cb_tailor_actions(callback: CallbackQuery, state: FSMContext):
    """Old Tailor buttons (Answer / Skip) still sit in chats; the engine is retired.

    Answer like any expired button: no state transition, no learning event.
    """
    logger.info(f"[CB] Retired tailor button pressed: {callback.data} from user {callback.from_user.id}")
    intern = await get_intern(callback.message.chat.id)
    lang = intern.get('language', 'ru') if intern else 'ru'
    await callback.answer(t('fsm.button_expired', lang), show_alert=True)
    try:
        await callback.message.edit_reply_markup()
    except Exception as e:
        logger.warning(f"[CB] Could not remove retired tailor buttons: {e}")


# === Marathon ===
# ВАЖНО: cb_marathon_actions — единая точка входа для ВСЕХ marathon callbacks.
# Если добавляешь новый callback_data="marathon_*" — убедись, что он либо
# обрабатывается mode_router (engines/mode_selector.py), либо попадает сюда.
# НЕ сужай фильтр обратно до marathon_get_ / marathon_catchup_ — это ломает
# in-state callbacks (next_question, next_bonus, retry, back и др.).
# Regression test: tests/smoke/test_marathon_callback_coverage.py

@callbacks_router.callback_query(F.data.startswith("marathon_"))
async def cb_marathon_actions(callback: CallbackQuery, state: FSMContext):
    """Обработка Marathon callback-ов (Получить урок/вопрос/практику)."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    chat_id = callback.message.chat.id
    data = callback.data
    intern = await get_intern(chat_id)

    if not intern or not (dispatcher and dispatcher.is_sm_active):
        await callback.answer()
        return

    logger.info(f"[CB] Marathon callback '{data}' for chat_id={chat_id}")

    try:
        # Direct entry callbacks — route via go_to (from menu / mode_select)
        if data in ("marathon_get_lesson", "marathon_get_question", "marathon_get_practice",
                     "marathon_catchup_today"):
            await callback.answer()
            try:
                await callback.message.edit_reply_markup()
            except Exception:
                pass
            await state.clear()

            # WP-151 Ф3: reminder_opened
            if data == "marathon_get_lesson":
                from db.queries.events import log_event
                await log_event(chat_id, 'reminder_opened', {
                    'source': 'marathon_get_lesson',
                })

            # WP-330 cutover (2026-06-05): кнопки-напоминания → новый формат
            # (статический урок мгновенно), не старая SM. Новый scheduler шлёт
            # только marathon_get_lesson; get_question/get_practice — legacy.
            from handlers.marathon import try_deliver_new_marathon
            # dedup_minutes=10: короткое окно позволяет получить урок по кнопке
            # catch-up уведомления даже если урок был доставлен автоматически.
            if not await try_deliver_new_marathon(chat_id, callback.message, intern, dedup_minutes=10):
                state_map = {
                    "marathon_get_lesson": "workshop.marathon.lesson",
                    "marathon_get_question": "workshop.marathon.question",
                    "marathon_get_practice": "workshop.marathon.task",
                    "marathon_catchup_today": "workshop.marathon.lesson",
                }
                await dispatcher.go_to(intern, state_map.get(data, "workshop.marathon.lesson"))

        elif data.startswith("marathon_checkin:"):
            # WP-330 P0-1: route checkin callbacks to marathon handler
            # callbacks_router catches ALL marathon_* before marathon_router,
            # so we forward checkin explicitly.
            from handlers.marathon import callback_marathon_checkin
            await callback_marathon_checkin(callback)

        elif data.startswith("marathon_practice:"):
            # WP-330 (2026-06-05): тот же shadowing, что у checkin. Handler практики
            # живёт на marathon_router (handlers/marathon.py), но callbacks_router
            # зарегистрирован раньше и перехватывает все marathon_*. Без явного
            # forward callback проваливался в else→SM, где его никто не обрабатывает
            # → callback.answer() не вызывался → кнопка «мигает и ничего».
            from handlers.marathon import callback_marathon_practice
            await callback_marathon_practice(callback)

        elif data == "marathon_catchup_no":
            # User declines catch-up
            await callback.answer()
            try:
                await callback.message.edit_reply_markup()
            except Exception:
                pass
            lang = intern.get('language', 'ru') or 'ru'
            await callback.message.answer(
                f"_{t('marathon.come_back_tomorrow', lang)}_",
                parse_mode="Markdown"
            )
        else:
            # In-state callbacks (next_question, next_bonus, retry, back, etc.)
            # Route to SM — state's handle_callback will answer() and process
            await dispatcher.route_callback(intern, callback)

    except Exception as e:
        logger.error(f"[CB] Error handling marathon callback: {e}")
        import traceback
        logger.error(traceback.format_exc())
        lang = intern.get('language', 'ru') or 'ru'
        await callback.message.answer(t('errors.try_again', lang))


# Кнопки, которые обрабатывает FeedDigestState.handle_callback (feed_get_digest, feed_topics_menu и
# feed_reset_topics разбираются в cb_feed_actions раньше). Новая кнопка дайджеста добавляется сюда.
_DIGEST_BUTTONS = (
    "feed_fixation", "feed_detail_", "feed_back_to_digest", "feed_ask_question", "feed_whats_next",
    "feed_skip", "feed_history", "feed_hist_", "feed_back_to_menu", "feed_my_progress",
)


@callbacks_router.callback_query(F.data.startswith("feed_"))
async def cb_feed_actions(callback: CallbackQuery, state: FSMContext):
    """Обработка всех Feed-специфичных callback-ов через SM."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    intern = await get_intern(callback.message.chat.id)
    if not intern:
        await callback.answer()
        return

    if not (dispatcher and dispatcher.is_sm_active):
        await callback.answer()
        lang = intern.get('language', 'ru') or 'ru'
        await callback.message.answer(t('feed.not_available', lang))
        return

    data = callback.data
    logger.info(f"[CB] Feed callback '{data}' for chat_id={callback.message.chat.id}")

    try:
        current_state = intern.get('current_state', '')

        if data in (PAUSE_CALLBACK, RESUME_CALLBACK):
            # WP-5 F76: the toggle works from any state (digest notification, feed menus).
            await handle_feed_toggle(callback, intern)

        elif data == "feed_get_digest":
            await callback.answer()
            await callback.message.edit_reply_markup()
            await state.clear()
            await dispatcher.go_to(intern, "feed.digest")

        elif data == "feed_topics_menu":
            await callback.answer()
            await callback.message.edit_reply_markup()
            await state.clear()
            await dispatcher.go_to(intern, "feed.digest", context={"show_topics_menu": True})

        elif data == "feed_reset_topics":
            # Перегенерация тем: передаём force_regenerate в feed.topics
            # enter() сам сбросит ACTIVE неделю и сгенерирует новые темы
            await callback.answer()
            try:
                await callback.message.edit_reply_markup()
            except Exception:
                pass
            await state.clear()
            await dispatcher.go_to(intern, "feed.topics", context={"force_regenerate": True})

        elif current_state.startswith("feed."):
            # Пользователь уже в Feed-стейте — передаём callback в SM
            await dispatcher.route_callback(intern, callback)

        elif current_state == "common.consultation" and data.startswith(_DIGEST_BUTTONS):
            # РП-498 Ф17: после вопроса в Ленте читатель остаётся в консультации. Кнопка дайджеста
            # возвращает его в Ленту тихо (без повторного показа дайджеста) и выполняется как обычно,
            # иначе нажатие «Фиксация» терялось бы, а следующий текст ушёл бы в консультацию как вопрос.
            # Кнопки других экранов Ленты (темы, напоминания, старт) дайджест не обрабатывает: они идут
            # в else-ветку ниже, как раньше.
            await state.clear()
            await dispatcher.go_to(intern, "feed.digest", context={"consultation_complete": True})
            intern = await get_intern(callback.message.chat.id)
            await dispatcher.route_callback(intern, callback)

        else:
            logger.warning(f"[CB] User in state '{current_state}' clicked '{data}', routing to feed.digest")
            await callback.answer()
            await callback.message.edit_reply_markup()
            await state.clear()
            await dispatcher.go_to(intern, "feed.digest")

    except Exception as e:
        logger.error(f"[CB] Error handling feed callback: {e}")
        import traceback
        logger.error(traceback.format_exc())
        await callback.answer()
        lang = intern.get('language', 'ru') or 'ru'
        await callback.message.answer(t('errors.try_again', lang))


async def _is_in_sm_mode_select_state(callback: CallbackQuery) -> bool | dict:
    """Фильтр: пользователь в common.mode_select стейте SM. Returns dict to avoid double get_intern."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    if not (dispatcher and dispatcher.is_sm_active):
        return False
    intern = await get_intern(callback.message.chat.id)
    if not intern:
        return False
    if intern.get('current_state') != "common.mode_select":
        return False
    return {"intern": intern}


@callbacks_router.callback_query(
    F.data.in_({"show_language", "lang_back"}) | F.data.startswith("lang_"),
    _is_in_sm_mode_select_state
)
async def cb_mode_select_language(callback: CallbackQuery, state: FSMContext, intern: dict):
    """Language callback из главного меню через SM."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    logger.info(f"[CB] Mode select language callback '{callback.data}' for chat_id={callback.message.chat.id}")
    try:
        await dispatcher.route_callback(intern, callback)
    except Exception as e:
        logger.error(f"[CB] Error handling mode_select language callback: {e}")
        await callback.answer()


async def _is_in_sm_profile_or_settings_state(callback: CallbackQuery) -> bool | dict:
    """Фильтр: пользователь в common.profile или common.settings стейте SM. Returns dict to avoid double get_intern."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    if not (dispatcher and dispatcher.is_sm_active):
        return False
    intern = await get_intern(callback.message.chat.id)
    if not intern:
        return False
    current = intern.get('current_state', '')
    if current not in ("common.profile", "common.settings"):
        return False
    return {"intern": intern}


@callbacks_router.callback_query(
    F.data.startswith("upd_") | F.data.startswith("settings_") | F.data.startswith("duration_") | F.data.startswith("bloom_") | F.data.startswith("lang_") | F.data.startswith("conn_") | F.data.startswith("reset_") | (F.data == "show_resets") | (F.data == "show_commands"),
    _is_in_sm_profile_or_settings_state
)
async def cb_settings_actions(callback: CallbackQuery, state: FSMContext, intern: dict):
    """Profile/Settings callback-ы через SM.

    GitHub callback-ы (github_*) намеренно исключены — их забирает
    github_router (handlers/github.py), чтобы не было дублирующей
    обработки в SM и в отдельном роутере.
    """
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    logger.info(f"[CB] Profile/Settings callback '{callback_label(callback.data)}' for chat_id={callback.message.chat.id}")
    try:
        await dispatcher.route_callback(intern, callback)
    except Exception as e:
        logger.error(f"[CB] Error handling profile/settings callback: {e}")
        import traceback
        logger.error(traceback.format_exc())
        await callback.answer()
        lang = intern.get('language', 'ru') or 'ru'
        await callback.message.answer(t('errors.try_again', lang))


@callbacks_router.callback_query(F.data == "go_update")
async def cb_go_update(callback: CallbackQuery, state: FSMContext):
    """Переход к настройкам из progress и других мест."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    await callback.answer()
    intern = await get_intern(callback.message.chat.id)

    if dispatcher and dispatcher.is_sm_active and intern:
        try:
            await state.clear()
            await callback.message.delete()
            await dispatcher.route_command('update', intern)
            return
        except Exception as e:
            logger.error(f"[CB] Error routing go_update: {e}")

    # Legacy fallback
    if not intern:
        return
    from handlers.settings import _show_update_screen
    await _show_update_screen(callback.message, intern, state)


@callbacks_router.callback_query(F.data == "go_profile")
async def cb_go_profile(callback: CallbackQuery, state: FSMContext):
    """Переход к профилю из progress и других мест."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    await callback.answer()
    intern = await get_intern(callback.message.chat.id)

    if dispatcher and dispatcher.is_sm_active and intern:
        try:
            await state.clear()
            await callback.message.delete()
            await dispatcher.route_command('profile', intern)
            return
        except Exception as e:
            logger.error(f"[CB] Error routing go_profile: {e}")

    # Legacy fallback — просто отправляем /profile
    if intern:
        await callback.message.delete()
        await callback.message.answer("/profile — используйте для перехода в профиль")


@callbacks_router.callback_query(F.data == "go_mydata")
async def cb_go_mydata(callback: CallbackQuery, state: FSMContext):
    """Переход к «Мои данные» из progress и других мест."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    await callback.answer()
    intern = await get_intern(callback.message.chat.id)

    if dispatcher and dispatcher.is_sm_active and intern:
        try:
            await state.clear()
            await callback.message.delete()
            await dispatcher.route_command('mydata', intern)
            return
        except Exception as e:
            logger.error(f"[CB] Error routing go_mydata: {e}")

    if intern:
        await callback.message.delete()
        await callback.message.answer("/mydata — используйте для просмотра данных")


async def _is_in_sm_mydata_state(callback: CallbackQuery) -> bool | dict:
    """Фильтр: пользователь в utility.mydata стейте SM."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    if not (dispatcher and dispatcher.is_sm_active):
        return False
    intern = await get_intern(callback.message.chat.id)
    if not intern:
        return False
    if intern.get('current_state') != "utility.mydata":
        return False
    return {"intern": intern}


@callbacks_router.callback_query(
    F.data.startswith("mydata_"),
    _is_in_sm_mydata_state
)
async def cb_mydata_actions(callback: CallbackQuery, state: FSMContext, intern: dict):
    """MyData callback-ы через SM (секции хаба, drill-down, manage)."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    logger.info(f"[CB] MyData callback '{callback.data}' for chat_id={callback.message.chat.id}")
    try:
        await dispatcher.route_callback(intern, callback)
    except Exception as e:
        logger.error(f"[CB] Error handling mydata callback: {e}")
        import traceback
        logger.error(traceback.format_exc())
        await callback.answer()
        lang = intern.get('language', 'ru') or 'ru'
        await callback.message.answer(t('errors.try_again', lang))


@callbacks_router.callback_query(F.data == "go_progress")
async def cb_go_progress(callback: CallbackQuery, state: FSMContext):
    """Переход к прогрессу."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    await callback.answer()
    intern = await get_intern(callback.message.chat.id)

    if dispatcher and dispatcher.is_sm_active and intern:
        try:
            await state.clear()
            await callback.message.delete()
            await dispatcher.route_command('progress', intern)
            return
        except Exception as e:
            logger.error(f"[CB] Error routing go_progress: {e}")

    from handlers.progress import cmd_progress
    await cmd_progress(callback.message)


@callbacks_router.callback_query(F.data == "progress_go_diagnose")
async def cb_progress_go_diagnose(callback: CallbackQuery, state: FSMContext):
    """Start the survey from the diagnostic profile screen; works on an old screen too, so no state filter."""
    from handlers.diagnose import cmd_diagnose

    await callback.answer()
    await cmd_diagnose(callback.message, state)


async def _is_in_sm_progress_state(callback: CallbackQuery) -> bool | dict:
    """Фильтр: пользователь в utility.progress стейте SM. Returns dict to avoid double get_intern."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    if not (dispatcher and dispatcher.is_sm_active):
        return False
    intern = await get_intern(callback.message.chat.id)
    if not intern:
        return False
    if intern.get('current_state') != "utility.progress":
        return False
    return {"intern": intern}


@callbacks_router.callback_query(
    F.data.startswith("progress_"),
    _is_in_sm_progress_state
)
async def cb_progress_actions(callback: CallbackQuery, state: FSMContext, intern: dict):
    """Progress section callback-ы через SM."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    logger.info(f"[CB] Progress callback '{callback.data}' for chat_id={callback.message.chat.id}")
    try:
        await dispatcher.route_callback(intern, callback)
    except Exception as e:
        logger.error(f"[CB] Error handling progress callback: {e}")
        import traceback
        logger.error(traceback.format_exc())
        await callback.answer()
        lang = intern.get('language', 'ru') or 'ru'
        await callback.message.answer(t('errors.try_again', lang))


async def _is_in_sm_plans_state(callback: CallbackQuery) -> bool | dict:
    """Фильтр: пользователь в common.plans стейте SM. Returns dict to avoid double get_intern."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    if not (dispatcher and dispatcher.is_sm_active):
        return False
    intern = await get_intern(callback.message.chat.id)
    if not intern:
        return False
    if intern.get('current_state') != "common.plans":
        return False
    return {"intern": intern}


@callbacks_router.callback_query(
    F.data.startswith("plans_"),
    _is_in_sm_plans_state
)
async def cb_plans_actions(callback: CallbackQuery, state: FSMContext, intern: dict):
    """Plans callback-ы через SM."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    logger.info(f"[CB] Plans callback '{callback.data}' for chat_id={callback.message.chat.id}")
    try:
        await dispatcher.route_callback(intern, callback)
    except Exception as e:
        logger.error(f"[CB] Error handling plans callback: {e}")
        import traceback
        logger.error(traceback.format_exc())
        await callback.answer()
        lang = intern.get('language', 'ru') or 'ru'
        await callback.message.answer(t('errors.try_again', lang))


async def _is_in_sm_assessment_state(callback: CallbackQuery) -> bool | dict:
    """Фильтр: пользователь в workshop.assessment.* стейте SM. Returns dict to avoid double get_intern."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    if not (dispatcher and dispatcher.is_sm_active):
        return False
    intern = await get_intern(callback.message.chat.id)
    if not intern:
        return False
    if not (intern.get('current_state') or '').startswith("workshop.assessment."):
        return False
    return {"intern": intern}


@callbacks_router.callback_query(
    F.data.startswith("assess_"),
    _is_in_sm_assessment_state
)
async def cb_assessment_actions(callback: CallbackQuery, state: FSMContext, intern: dict):
    """Assessment callback-ы через SM."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    logger.info(f"[CB] Assessment callback '{callback.data}' for chat_id={callback.message.chat.id}")
    try:
        await dispatcher.route_callback(intern, callback)
    except Exception as e:
        logger.error(f"[CB] Error handling assessment callback: {e}")
        import traceback
        logger.error(traceback.format_exc())
        await callback.answer()
        lang = intern.get('language', 'ru') or 'ru'
        await callback.message.answer(t('errors.try_again', lang))


# === Q&A Feedback: глобальный обработчик (не зависит от стейта) ===

async def _own_qa(qa_id: int, chat_id: int) -> dict | None:
    """Запись qa_history, если она принадлежит этому чату, иначе None.

    callback_data приходит от клиента и подделывается: без проверки кнопка чужой записи читала бы её
    вопрос и ответ («Подробнее»), перезаписывала замечание («Обратная связь») или ставила оценку («👍»).
    """
    from db.queries.qa import get_qa_by_id

    qa = await get_qa_by_id(qa_id)
    if not qa or qa.get('chat_id') != chat_id:
        logger.warning(f"[CB] qa_id={qa_id}: запись не найдена или чужая для chat_id={chat_id}, кнопка проигнорирована")
        return None
    return qa


@callbacks_router.callback_query(F.data.startswith("qa_"))
async def cb_qa_feedback(callback: CallbackQuery, state: FSMContext):
    """Обработка feedback-кнопок консультации.

    callback_data форматы:
    - qa_helpful_{qa_id}  → записать helpful=True, убрать кнопки
    - qa_refine_{qa_id}   → загрузить Q&A, re-enter consultation с refinement (событие qa_refine, без helpful)
    """
    from handlers import get_dispatcher
    from db.queries.events import log_event
    from db.queries.qa import update_qa_helpful

    data = callback.data
    chat_id = callback.message.chat.id

    intern = await get_intern(chat_id)
    if not intern:
        await callback.answer()
        return

    lang = intern.get('language', 'ru') or 'ru'

    try:
        if data.startswith("qa_helpful_"):
            # --- 👍 Полезно ---
            qa_id = int(data.split("_")[-1])
            if await _own_qa(qa_id, chat_id) is None:
                await callback.answer()
                return
            await callback.answer("👍")
            await update_qa_helpful(qa_id, True)
            # Убираем кнопки
            try:
                await callback.message.edit_reply_markup()
            except Exception:
                pass

            # Persistent session: если в консультации — подсказка + кнопка "Завершить"
            current_state_name = intern.get('current_state', '')
            if current_state_name == 'common.consultation':
                from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
                end_kb = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text=t('consultation.btn_end_session', lang),
                        callback_data="qa_end_session"
                    )
                ]])
                await callback.message.answer(
                    t('consultation.session_hint', lang),
                    reply_markup=end_kb,
                )

        elif data.startswith("qa_refine_"):
            # --- 🔍 Подробнее ---
            qa_id = int(data.split("_")[-1])
            await callback.answer()

            # Загружаем оригинальный Q&A (только свой: id приходит от клиента)
            qa = await _own_qa(qa_id, chat_id)
            if not qa:
                await callback.message.answer(t('consultation.error', lang))
                return

            # Убираем кнопки с текущего сообщения
            try:
                await callback.message.edit_reply_markup()
            except Exception:
                pass

            # Определяем round: считаем записи с тем же вопросом в текущей сессии
            # (в пределах 5 мин от текущего Q&A, чтобы старые тесты не раздували счётчик)
            from db.queries.qa import get_qa_history
            history = await get_qa_history(chat_id, limit=10)
            qa_time = qa['created_at']
            same_question_recent = sum(
                1 for h in history
                if h['question'] == qa['question']
                and h.get('id') != qa_id
                and abs((h['created_at'] - qa_time).total_seconds()) < 300
            )
            refinement_round = min(same_question_recent + 2, 3)

            # «Подробнее» - просьба углубить ответ, а не оценка «ответ не помог» (РП-498 Ф17):
            # helpful=false и разбор замечания не ставим, сигнал пишем отдельным событием.
            await log_event(chat_id, 'qa_refine', {'qa_id': qa_id, 'refinement_round': refinement_round})

            # Re-enter consultation с refinement контекстом
            dispatcher = get_dispatcher()
            if dispatcher and dispatcher.is_sm_active:
                await state.clear()
                await dispatcher.go_to(intern, "common.consultation", context={
                    'question': qa['question'],
                    'refinement': True,
                    # WP-498 Ф19: старые записи могли сохраниться со служебной строкой
                    'previous_answer': strip_service_lines(qa['answer'] or ''),
                    'refinement_round': refinement_round,
                })
            else:
                await callback.message.answer(t('consultation.error', lang))

        elif data.startswith("qa_comment_"):
            # --- ✏️ Замечание ---
            qa_id = int(data.split("_")[-1])
            await callback.answer()
            if await _own_qa(qa_id, chat_id) is None:
                return

            # Убираем кнопки
            try:
                await callback.message.edit_reply_markup()
            except Exception:
                pass

            # Go to consultation в comment_mode
            dispatcher = get_dispatcher()
            if dispatcher and dispatcher.is_sm_active:
                await state.clear()
                await dispatcher.go_to(intern, "common.consultation", context={
                    'comment_mode': True,
                    'comment_qa_id': qa_id,
                })
            else:
                await callback.message.answer(t('consultation.error', lang))

        elif data == "qa_forget":
            # --- Забыть разговор (РП-262 Ф10): стереть нить агента и копию бота ---
            await callback.answer()
            from states.common.consultation import forget_conversation
            erased, text = await forget_conversation(chat_id, lang)
            if erased:
                try:
                    await callback.message.edit_reply_markup()
                except Exception:
                    pass
            # On a failure the button stays: the text invites to press it again.
            await callback.message.answer(text)

        elif data == "qa_end_session":
            # --- Завершить сессию консультации ---
            await callback.answer()

            # Убираем кнопки
            try:
                await callback.message.edit_reply_markup()
            except Exception:
                pass

            # Resolve previous state and go_to it
            dispatcher = get_dispatcher()
            if dispatcher and dispatcher.is_sm_active:
                current_state_name = intern.get('current_state', '')
                if current_state_name == 'common.consultation':
                    await state.clear()
                    # Resolve _previous via SM
                    prev_state = dispatcher.sm._previous_states.get(chat_id, 'common.mode_select')
                    await dispatcher.go_to(intern, prev_state)
                else:
                    # Пользователь уже вышел из consultation
                    await callback.message.answer(t('consultation.session_ended', lang))

        else:
            await callback.answer()

    except Exception as e:
        logger.error(f"[CB] Error handling qa feedback: {e}")
        import traceback
        logger.error(traceback.format_exc())
        await callback.answer()


# === Feedback: обратная связь и баг-репорты ===

async def _is_in_sm_feedback_state(callback: CallbackQuery) -> bool | dict:
    """Фильтр: пользователь в utility.feedback стейте SM. Returns dict to avoid double get_intern."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    if not (dispatcher and dispatcher.is_sm_active):
        return False
    intern = await get_intern(callback.message.chat.id)
    if not intern:
        return False
    if intern.get('current_state') != "utility.feedback":
        return False
    return {"intern": intern}


@callbacks_router.callback_query(
    F.data.startswith("feedback:"),
    _is_in_sm_feedback_state
)
async def cb_feedback_actions(callback: CallbackQuery, state: FSMContext, intern: dict):
    """Feedback callback-ы через SM."""
    from handlers import get_dispatcher
    dispatcher = get_dispatcher()

    logger.info(f"[CB] Feedback callback '{callback.data}' for chat_id={callback.message.chat.id}")
    try:
        await dispatcher.route_callback(intern, callback)
    except Exception as e:
        logger.error(f"[CB] Error handling feedback callback: {e}")
        import traceback
        logger.error(traceback.format_exc())
        await callback.answer()
        lang = intern.get('language', 'ru') or 'ru'
        await callback.message.answer(t('errors.try_again', lang))
