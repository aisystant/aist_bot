"""
Интеграция движков в основной бот.

Этот файл содержит функцию для подключения всех роутеров.
Добавьте в bot.py после создания диспетчера:

    from engines.integration import setup_routers
    setup_routers(dp)

Или вручную:

    from engines.feed import feed_router
    from engines.mode_selector import mode_router

    dp.include_router(mode_router)
    dp.include_router(feed_router)
"""

from aiogram import Dispatcher

from config import get_logger, USE_STATE_MACHINE

logger = get_logger(__name__)


def setup_routers(dp: Dispatcher):
    """Подключает все роутеры движков к диспетчеру

    Args:
        dp: Dispatcher aiogram
    """
    # Роутер выбора режима (только если State Machine выключен)
    if not USE_STATE_MACHINE:
        from .mode_selector import mode_router
        dp.include_router(mode_router)
        logger.info("✓ Подключен mode_router (/mode) [legacy]")
    else:
        # WP-262 wave 0b: old mode_* buttons in chat history get "the button is outdated"
        # instead of an endless spinner. Mounted first, in place of the legacy router.
        from handlers.stale_mode_buttons import stale_mode_router
        dp.include_router(stale_mode_router)
        logger.info("⏭ mode_router пропущен (USE_STATE_MACHINE=true), stale mode_* buttons answered")

    # Роутер режима Лента (только если State Machine выключен)
    if not USE_STATE_MACHINE:
        from .feed import feed_router
        dp.include_router(feed_router)
        logger.info("✓ Подключен feed_router (/feed) [legacy]")
    else:
        logger.info("⏭ feed_router пропущен (USE_STATE_MACHINE=true)")

    # Роутер режима Тренировка (только если State Machine выключен)
    if not USE_STATE_MACHINE:
        from .training import training_router
        dp.include_router(training_router)
        logger.info("✓ Подключен training_router (/train) [legacy]")
    else:
        logger.info("⏭ training_router пропущен (USE_STATE_MACHINE=true)")

    # TODO: Роутер режима Марафон (когда будет вынесен из bot.py)
    # from .marathon import marathon_router
    # dp.include_router(marathon_router)

    logger.info("✅ Все роутеры движков подключены")


def get_commands_list() -> list:
    """Возвращает список команд для регистрации в боте"""
    return [
        ("mode", "Выбор режима (Марафон/Лента/Тренировка)"),
        ("feed", "Режим Лента — персональные темы"),
        ("feed_status", "Статус режима Лента"),
        ("train", "Тренировка принципов мышления"),
    ]
