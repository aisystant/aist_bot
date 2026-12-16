"""
OAuth callback сервер.

Обрабатывает OAuth callbacks от Linear, Digital Twin, GitHub, Google Calendar, WakaTime.
Запускается параллельно с ботом на порту 8080.

Endpoints:
- GET /auth/linear/callback — OAuth callback от Linear
- GET /auth/twin/callback — OAuth callback от Digital Twin
- GET /auth/github/callback — OAuth callback от GitHub (+ dual write в user_integrations, WP-109)
- GET /auth/google-calendar/callback — OAuth callback от Google Calendar
- GET /auth/wakatime/callback — OAuth callback от WakaTime (WP-109 Activity Hub)
- GET /health — health check для Railway
"""

import asyncio
import html
import json
import os
import re
import uuid
from contextlib import asynccontextmanager
from typing import Optional
from aiohttp import web
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from config import get_logger, OAUTH_SERVER_PORT
from clients.linear_oauth import linear_oauth
from clients.digital_twin import digital_twin
from clients.github_oauth import github_oauth
from clients.google_calendar_oauth import google_calendar_oauth
from clients.wakatime_oauth import wakatime_oauth
from clients.ory_oauth import ory_oauth

logger = get_logger(__name__)


@asynccontextmanager
async def _ory_link_write_lock(chat_id: int):
    """Serialize link and token writes for one chat across bot processes."""
    from db.connection import get_pool

    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(58, hashtext($1::text))", str(chat_id))
            yield conn

# Глобальная ссылка на бота для отправки уведомлений
_bot_instance = None


def set_bot_instance(bot):
    """Устанавливает инстанс бота для отправки уведомлений."""
    global _bot_instance
    _bot_instance = bot


async def health_handler(request: web.Request) -> web.Response:
    """Process liveness for Railway; intentionally independent from databases."""
    return web.Response(text="OK", status=200)


async def readiness_handler(request: web.Request) -> web.Response:
    """Dependency readiness for diagnostics; never use as Railway liveness."""
    from readiness import readiness_snapshot

    payload, status = await readiness_snapshot()
    return web.json_response(payload, status=status)


async def linear_callback_handler(request: web.Request) -> web.Response:
    """Обрабатывает OAuth callback от Linear.

    Linear редиректит сюда с параметрами:
    - code: authorization code
    - state: state для верификации
    """
    code = request.query.get("code")
    state = request.query.get("state")
    error = request.query.get("error")

    # Обработка ошибки
    if error:
        error_description = request.query.get("error_description", "Unknown error")
        logger.error(f"Linear OAuth error: {error} - {error_description}")
        return web.Response(
            text=f"""
            <html>
            <head><title>Ошибка авторизации</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Ошибка авторизации Linear</h1>
                <p>{html.escape(error_description)}</p>
                <p>Вернитесь в Telegram и попробуйте снова.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400
        )

    # Проверяем наличие code и state
    if not code or not state:
        logger.warning(f"Missing code or state in callback")
        return web.Response(
            text="""
            <html>
            <head><title>Ошибка</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Неверный запрос</h1>
                <p>Отсутствуют необходимые параметры.</p>
                <p>Вернитесь в Telegram и попробуйте снова.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400
        )

    # Валидируем state и получаем user_id
    telegram_user_id = await linear_oauth.validate_state(state)
    if not telegram_user_id:
        logger.warning(f"Invalid or expired state")
        return web.Response(
            text="""
            <html>
            <head><title>Сессия истекла</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Сессия авторизации истекла</h1>
                <p>Пожалуйста, вернитесь в Telegram и начните авторизацию заново.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400
        )

    # Обмениваем code на токен
    tokens = await linear_oauth.exchange_code(code, telegram_user_id)
    if not tokens:
        logger.error(f"Failed to exchange code for user {telegram_user_id}")
        return web.Response(
            text="""
            <html>
            <head><title>Ошибка</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Ошибка получения токена</h1>
                <p>Не удалось завершить авторизацию.</p>
                <p>Вернитесь в Telegram и попробуйте снова.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=500
        )

    # Успех! Получаем информацию о пользователе Linear
    viewer = await linear_oauth.get_viewer(telegram_user_id)
    linear_name = viewer.get("name", "пользователь") if viewer else "пользователь"

    logger.info(f"User {telegram_user_id} successfully connected to Linear as {linear_name}")

    # Отправляем уведомление в Telegram с кнопками
    if _bot_instance:
        try:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📋 Мои задачи", callback_data="linear_tasks")],
                [InlineKeyboardButton(text="🔌 Отключить Linear", callback_data="linear_disconnect")]
            ])

            await _bot_instance.send_message(
                chat_id=telegram_user_id,
                text=(
                    f"✅ *Linear подключён!*\n\n"
                    f"Вы авторизованы как: *{linear_name}*"
                ),
                parse_mode="Markdown",
                reply_markup=keyboard
            )
        except Exception as e:
            logger.error(f"Failed to send notification to user {telegram_user_id}: {e}")

    # Возвращаем красивую страницу успеха
    return web.Response(
        text=f"""
        <html>
        <head>
            <title>Linear подключён!</title>
            <style>
                body {{
                    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
                    text-align: center;
                    padding: 50px;
                    background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
                    min-height: 100vh;
                    margin: 0;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                }}
                .card {{
                    background: white;
                    border-radius: 16px;
                    padding: 40px;
                    box-shadow: 0 10px 40px rgba(0,0,0,0.2);
                    max-width: 400px;
                }}
                h1 {{
                    color: #5E6AD2;
                    margin-bottom: 16px;
                }}
                p {{
                    color: #666;
                    line-height: 1.6;
                }}
                .success-icon {{
                    font-size: 64px;
                    margin-bottom: 16px;
                }}
                .name {{
                    font-weight: bold;
                    color: #333;
                }}
            </style>
        </head>
        <body>
            <div class="card">
                <div class="success-icon">✅</div>
                <h1>Linear подключён!</h1>
                <p>Вы успешно авторизовались как <span class="name">{html.escape(linear_name)}</span>.</p>
                <p>Можете закрыть эту страницу и вернуться в Telegram.</p>
            </div>
        </body>
        </html>
        """,
        content_type="text/html",
        status=200
    )


async def twin_callback_handler(request: web.Request) -> web.Response:
    """Обрабатывает OAuth callback от Digital Twin MCP.

    Digital Twin MCP редиректит сюда с параметрами:
    - code: authorization code
    - state: state для верификации (содержит code_verifier)
    """
    code = request.query.get("code")
    state = request.query.get("state")
    error = request.query.get("error")

    if error:
        error_description = request.query.get("error_description", "Unknown error")
        logger.error(f"DT OAuth error: {error} - {error_description}")
        return web.Response(
            text=f"""
            <html>
            <head><title>Ошибка авторизации</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Ошибка авторизации Digital Twin</h1>
                <p>{html.escape(error_description)}</p>
                <p>Вернитесь в Telegram и попробуйте снова.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400
        )

    if not code or not state:
        return web.Response(
            text="""
            <html>
            <head><title>Ошибка</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Неверный запрос</h1>
                <p>Отсутствуют необходимые параметры.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400
        )

    telegram_user_id = digital_twin.validate_state(state)
    if not telegram_user_id:
        return web.Response(
            text="""
            <html>
            <head><title>Сессия истекла</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Сессия авторизации истекла</h1>
                <p>Вернитесь в Telegram и начните авторизацию заново (/twin).</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400
        )

    tokens = await digital_twin.exchange_code(code, state)
    if not tokens:
        return web.Response(
            text="""
            <html>
            <head><title>Ошибка</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Ошибка получения токена</h1>
                <p>Не удалось завершить авторизацию Digital Twin.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=500
        )

    logger.info(f"User {telegram_user_id} connected to Digital Twin")

    # Persist DT connection in DB (for tier detection after redeploy)
    try:
        from db import get_pool
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                'UPDATE public.users SET dt_connected_at = NOW() WHERE telegram_id = $1',
                telegram_user_id,
            )
    except Exception as e:
        logger.warning(f"Failed to persist DT connection for {telegram_user_id}: {e}")

    # WP-268 Phase 2 dual-write: DT OAuth callback завершён
    # Высокоуровневое событие — фактически "пользователь подключил DT через OAuth UI"
    # (низкоуровневая привязка id) — блок ниже эмитит dt_linked.v1 отдельно,
    # если этот путь впервые синкает ory_id (IDCOL1 Ф2, 2026-07-23).
    # Audit fix (Phase 2): (1) PII — убран raw chat_id из payload, account_id =
    # ory_id через resolve_ory_id_from_chat; (2) external_id — стабильный (один на
    # OAuth flow для пользователя), без epoch_ns, чтобы retry не дублировал событие.
    try:
        from helpers.dual_write import (
            post_event as _post_event,
            resolve_ory_id_from_chat as _resolve_ory,
        )
        from datetime import datetime as _dt
        import asyncio as _asyncio
        import hashlib as _hashlib
        _now = _dt.utcnow()
        _ory = await _resolve_ory(telegram_user_id)
        # external_id стабильный: предпочтительно ory_id (один на flow), fallback
        # для T0 — sha1 от chat_id (без timestamp; идемпотентно для retry).
        if _ory:
            _ext_id = f"dt-oauth-completed-{_ory}"
        else:
            _chat_hash = _hashlib.sha256(str(telegram_user_id).encode()).hexdigest()[:12]
            _ext_id = f"dt-oauth-completed-anon-{_chat_hash}"
        _asyncio.create_task(_post_event(
            source="aist-bot",
            external_id=_ext_id,
            event_type="dt_oauth_completed",
            schema_version="v1",
            occurred_at=_now,
            account_id=_ory,  # ory UUID если привязан, иначе None
            payload={
                # PII-инвариант: telegram_id НЕ передаётся.
                "via": "dt_oauth_callback",
            },
        ))
    except Exception as _exc:
        logger.warning(f"[dual-write] dt_oauth_completed fire failed: {_exc}")

    # Автоматический перелив профиля бота → ЦД
    # NB: sync_profile требует Ory tokens (gateway_mcp). Если пользователь подключился
    # через DT OAuth (legacy), но не через Ory — sync пропускается (вернёт 0).
    # NB: _sync_dt_connected_users удалён (a7681a2). Если нужна синхронизация —
    # подключать через gateway_mcp.get_connected_user_ids() отдельно.
    try:
        from db.queries.users import get_intern
        intern = await get_intern(telegram_user_id)
        if intern:
            from clients.gateway_mcp import gateway_mcp
            synced = await gateway_mcp.sync_profile(telegram_user_id, intern)
            logger.info(f"DT initial sync for user {telegram_user_id}: {synced} fields")
    except Exception as e:
        logger.error(f"DT initial sync failed for user {telegram_user_id}: {e}")

    # Persist Ory UUID (extracted via DT write response, see digital_twin.py sync_profile)
    # into public.users.ory_id (WP-82; WP-7 IDCOL1 Stage 2, 2026-07-23). digital_twins.user_id
    # = Ory UUID (CLAUDE.md §12b) — this is a third independent discovery channel for the
    # same canonical identity, collision-safe guard mirrors identity._sync_dt_user_id_from_uuid.
    try:
        from db.queries.dt_tokens import get_dt_user_id
        dt_uid = await get_dt_user_id(telegram_user_id)
        if dt_uid:
            # WP-554 F17: public.users.ory_id is written only as an index of persona (sync_login_link);
            # the DT token's account no longer writes it directly.
            from db.queries.login_link import sync_login_link
            synced = await sync_login_link(telegram_user_id)
            if synced.outcome in ("set", "replaced") and synced.ory_id == str(dt_uid):
                logger.info(f"DT: synced ory_id={dt_uid} to users for {telegram_user_id}")
                # WP-268 Phase 2 dual-write: dt_linked (сохранён после IDCOL1 Ф2 —
                # downstream-дашборды могут опираться на этот event_type; account_id
                # теперь = ory_id напрямую, не производный dt_user_id)
                from datetime import datetime as _dt2
                from helpers.dual_write import post_event as _post_event2
                asyncio.create_task(_post_event2(
                    source="aist-bot",
                    external_id=f"dt-linked-{dt_uid}",
                    event_type="dt_linked",
                    schema_version="v1",
                    occurred_at=_dt2.utcnow(),
                    account_id=str(dt_uid),
                    payload={},
                ))
    except Exception as e:
        logger.warning(f"Failed to persist ory_id for {telegram_user_id}: {e}")

    if _bot_instance:
        try:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Мой профиль", callback_data="twin_profile")],
                [InlineKeyboardButton(text="Отключить", callback_data="twin_disconnect")]
            ])

            await _bot_instance.send_message(
                chat_id=telegram_user_id,
                text="*Digital Twin подключён!*\n\nТеперь вы можете просматривать и редактировать свой профиль через /twin.",
                parse_mode="Markdown",
                reply_markup=keyboard
            )
        except Exception as e:
            logger.error(f"Failed to notify user {telegram_user_id}: {e}")

    return web.Response(
        text=f"""
        <html>
        <head>
            <title>Digital Twin подключён!</title>
            <style>
                body {{
                    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
                    text-align: center;
                    padding: 50px;
                    background: linear-gradient(135deg, #4facfe 0%, #00f2fe 100%);
                    min-height: 100vh;
                    margin: 0;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                }}
                .card {{
                    background: white;
                    border-radius: 16px;
                    padding: 40px;
                    box-shadow: 0 10px 40px rgba(0,0,0,0.2);
                    max-width: 400px;
                }}
                h1 {{ color: #0ea5e9; }}
                p {{ color: #666; line-height: 1.6; }}
                .success-icon {{ font-size: 64px; margin-bottom: 16px; }}
            </style>
        </head>
        <body>
            <div class="card">
                <div class="success-icon">✅</div>
                <h1>Digital Twin подключён!</h1>
                <p>Можете закрыть эту страницу и вернуться в Telegram.</p>
            </div>
        </body>
        </html>
        """,
        content_type="text/html",
        status=200
    )


async def github_callback_handler(request: web.Request) -> web.Response:
    """Обрабатывает OAuth callback от GitHub."""
    code = request.query.get("code")
    state = request.query.get("state")
    error = request.query.get("error")

    if error:
        error_description = request.query.get("error_description", "Unknown error")
        logger.error(f"GitHub OAuth error: {error} - {error_description}")
        return web.Response(
            text="""
            <html>
            <head><title>Ошибка авторизации</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Ошибка авторизации GitHub</h1>
                <p>Не удалось завершить авторизацию. Вернитесь в Telegram и попробуйте снова.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400,
        )

    if not code or not state:
        return web.Response(
            text="""
            <html>
            <head><title>Ошибка</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Неверный запрос</h1>
                <p>Отсутствуют необходимые параметры.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400,
        )

    telegram_user_id = await github_oauth.validate_state(state)
    if not telegram_user_id:
        return web.Response(
            text="""
            <html>
            <head><title>Сессия истекла</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Сессия авторизации истекла</h1>
                <p>Вернитесь в Telegram и начните авторизацию заново (/github).</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400,
        )

    from db.queries.github import GitHubAccountNotLinked

    try:
        tokens = await github_oauth.exchange_code(code, telegram_user_id)
    except GitHubAccountNotLinked as e:
        logger.warning(f"GitHub OAuth: {e}")
        return web.Response(
            text="""
            <html>
            <head><title>Нужен аккаунт Aisystant</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Сначала войдите в аккаунт Aisystant</h1>
                <p>GitHub подтвердил доступ, но бот не знает, к какому аккаунту его привязать.</p>
                <p>Вернитесь в Telegram, отправьте /connect, войдите и затем повторите /github.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=409,
        )
    if not tokens:
        return web.Response(
            text="""
            <html>
            <head><title>Ошибка</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Ошибка получения токена</h1>
                <p>Не удалось завершить авторизацию GitHub.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=500,
        )

    # Получаем имя пользователя GitHub и сохраняем в БД
    user_info = await github_oauth.get_user(telegram_user_id)
    github_login = user_info.get("login", "user") if user_info else "user"

    if user_info and github_login != "user":
        from db.queries.github import save_github_connection, sync_github_to_user_integrations
        access_token = await github_oauth.get_access_token(telegram_user_id)
        if access_token:
            await save_github_connection(
                chat_id=telegram_user_id,
                access_token=access_token,
                github_username=github_login,
            )
            # Dual write: Activity Hub IWE-адаптер (WP-109)
            try:
                await sync_github_to_user_integrations(
                    chat_id=telegram_user_id,
                    access_token=access_token,
                    github_username=github_login,
                )
            except Exception as e:
                logger.warning(f"Failed to sync GitHub to user_integrations: {e}")

    logger.info(
        f"User {telegram_user_id} connected to GitHub as {github_login}"
    )

    if _bot_instance:
        try:
            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="📝 Выбрать репо для заметок",
                            callback_data="github_select_repo",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text="📖 Выбрать репо для публикаций",
                            callback_data="github_select_knowledge_repo",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text="Отключить GitHub",
                            callback_data="github_disconnect",
                        )
                    ],
                ]
            )

            await _bot_instance.send_message(
                chat_id=telegram_user_id,
                text=(
                    f"*GitHub подключён!*\n\n"
                    f"Пользователь: *{github_login}*\n\n"
                    f"Можно подключить два разных репозитория:\n"
                    f"📝 *Заметки* — быстрый захват мыслей из Telegram\n"
                    f"📖 *Публикации* — посты в Клуб\n\n"
                    f"Выберите нужный ниже."
                ),
                parse_mode="Markdown",
                reply_markup=keyboard,
            )
        except Exception as e:
            logger.error(
                f"Failed to send GitHub notification to user {telegram_user_id}: {e}"
            )

    return web.Response(
        text=f"""
        <html>
        <head>
            <title>GitHub подключён!</title>
            <style>
                body {{
                    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
                    text-align: center;
                    padding: 50px;
                    background: linear-gradient(135deg, #24292e 0%, #40c463 100%);
                    min-height: 100vh;
                    margin: 0;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                }}
                .card {{
                    background: white;
                    border-radius: 16px;
                    padding: 40px;
                    box-shadow: 0 10px 40px rgba(0,0,0,0.2);
                    max-width: 400px;
                }}
                h1 {{ color: #24292e; }}
                p {{ color: #666; line-height: 1.6; }}
                .success-icon {{ font-size: 64px; margin-bottom: 16px; }}
                .name {{ font-weight: bold; color: #333; }}
            </style>
        </head>
        <body>
            <div class="card">
                <div class="success-icon">✅</div>
                <h1>GitHub подключён!</h1>
                <p>Вы авторизованы как <span class="name">{github_login}</span>.</p>
                <p>Можете закрыть эту страницу и вернуться в Telegram.</p>
            </div>
        </body>
        </html>
        """,
        content_type="text/html",
        status=200,
    )


async def google_calendar_callback_handler(request: web.Request) -> web.Response:
    """Обрабатывает OAuth callback от Google Calendar."""
    code = request.query.get("code")
    state = request.query.get("state")
    error = request.query.get("error")

    if error:
        error_description = request.query.get("error_description", "Unknown error")
        logger.error(f"Google Calendar OAuth error: {error} - {error_description}")
        return web.Response(
            text=f"""
            <html>
            <head><title>Ошибка авторизации</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Ошибка авторизации Google Calendar</h1>
                <p>{html.escape(error_description)}</p>
                <p>Вернитесь в Telegram и попробуйте снова.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400,
        )

    if not code or not state:
        return web.Response(
            text="""
            <html>
            <head><title>Ошибка</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Неверный запрос</h1>
                <p>Отсутствуют необходимые параметры.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400,
        )

    telegram_user_id = google_calendar_oauth.validate_state(state)
    if not telegram_user_id:
        return web.Response(
            text="""
            <html>
            <head><title>Сессия истекла</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Сессия авторизации истекла</h1>
                <p>Вернитесь в Telegram и начните авторизацию заново (/calendar).</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400,
        )

    tokens = await google_calendar_oauth.exchange_code(code, state, telegram_user_id)
    if not tokens:
        return web.Response(
            text="""
            <html>
            <head><title>Ошибка</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Ошибка получения токена</h1>
                <p>Не удалось завершить авторизацию Google Calendar.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=500,
        )

    email = tokens.get("email", "")
    logger.info(f"User {telegram_user_id} connected to Google Calendar")

    if _bot_instance:
        try:
            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="Сегодня",
                            callback_data="gcal_today",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text="Завтра",
                            callback_data="gcal_tomorrow",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text="Отключить",
                            callback_data="gcal_disconnect",
                        )
                    ],
                ]
            )

            email_line = f"\nАккаунт: *{email}*" if email else ""

            await _bot_instance.send_message(
                chat_id=telegram_user_id,
                text=(
                    f"*Google Calendar подключён!*{email_line}\n\n"
                    f"Используйте /calendar для просмотра событий."
                ),
                parse_mode="Markdown",
                reply_markup=keyboard,
            )
        except Exception as e:
            logger.error(
                f"Failed to send Google Calendar notification to user {telegram_user_id}: {e}"
            )

    return web.Response(
        text=f"""
        <html>
        <head>
            <title>Google Calendar подключён!</title>
            <style>
                body {{
                    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
                    text-align: center;
                    padding: 50px;
                    background: linear-gradient(135deg, #4285f4 0%, #34a853 100%);
                    min-height: 100vh;
                    margin: 0;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                }}
                .card {{
                    background: white;
                    border-radius: 16px;
                    padding: 40px;
                    box-shadow: 0 10px 40px rgba(0,0,0,0.2);
                    max-width: 400px;
                }}
                h1 {{ color: #4285f4; }}
                p {{ color: #666; line-height: 1.6; }}
                .success-icon {{ font-size: 64px; margin-bottom: 16px; }}
                .email {{ font-weight: bold; color: #333; }}
            </style>
        </head>
        <body>
            <div class="card">
                <div class="success-icon">✅</div>
                <h1>Google Calendar подключён!</h1>
                <p>Можете закрыть эту страницу и вернуться в Telegram.</p>
            </div>
        </body>
        </html>
        """,
        content_type="text/html",
        status=200,
    )


async def wakatime_callback_handler(request: web.Request) -> web.Response:
    """Обрабатывает OAuth callback от WakaTime (WP-109 Activity Hub)."""
    code = request.query.get("code")
    state = request.query.get("state")
    error = request.query.get("error")

    if error:
        error_description = request.query.get("error_description", "Unknown error")
        logger.error(f"WakaTime OAuth error: {error} - {error_description}")
        return web.Response(
            text=f"""
            <html>
            <head><title>Ошибка авторизации</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Ошибка авторизации WakaTime</h1>
                <p>{html.escape(error_description)}</p>
                <p>Вернитесь в Telegram и попробуйте снова.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400,
        )

    if not code or not state:
        return web.Response(
            text="""
            <html>
            <head><title>Ошибка</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Неверный запрос</h1>
                <p>Отсутствуют необходимые параметры.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400,
        )

    telegram_user_id = await wakatime_oauth.validate_state(state)
    if not telegram_user_id:
        return web.Response(
            text="""
            <html>
            <head><title>Сессия истекла</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Сессия авторизации истекла</h1>
                <p>Вернитесь в Telegram и начните авторизацию заново.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400,
        )

    tokens = await wakatime_oauth.exchange_code(code, telegram_user_id)
    if not tokens:
        return web.Response(
            text="""
            <html>
            <head><title>Ошибка</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Ошибка получения токена</h1>
                <p>Не удалось завершить авторизацию WakaTime.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=500,
        )

    logger.info(f"User {telegram_user_id} connected to WakaTime")

    # wakatime_oauth._save_connection() уже записала в user_integrations.
    # Dual write в wakatime_connections удалён (WP-109/WP-7).

    if _bot_instance:
        try:
            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="Отключить WakaTime",
                            callback_data="wakatime_disconnect",
                        )
                    ],
                ]
            )

            await _bot_instance.send_message(
                chat_id=telegram_user_id,
                text=(
                    "*WakaTime подключён!*\n\n"
                    "Теперь Activity Hub будет автоматически собирать данные о вашем времени в IDE."
                ),
                parse_mode="Markdown",
                reply_markup=keyboard,
            )
        except Exception as e:
            logger.error(
                f"Failed to send WakaTime notification to user {telegram_user_id}: {e}"
            )

    return web.Response(
        text=f"""
        <html>
        <head>
            <title>WakaTime подключён!</title>
            <style>
                body {{
                    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
                    text-align: center;
                    padding: 50px;
                    background: linear-gradient(135deg, #2595e5 0%, #2dd4bf 100%);
                    min-height: 100vh;
                    margin: 0;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                }}
                .card {{
                    background: white;
                    border-radius: 16px;
                    padding: 40px;
                    box-shadow: 0 10px 40px rgba(0,0,0,0.2);
                    max-width: 400px;
                }}
                h1 {{ color: #2595e5; }}
                p {{ color: #666; line-height: 1.6; }}
                .success-icon {{ font-size: 64px; margin-bottom: 16px; }}
            </style>
        </head>
        <body>
            <div class="card">
                <div class="success-icon">✅</div>
                <h1>WakaTime подключён!</h1>
                <p>Можете закрыть эту страницу и вернуться в Telegram.</p>
            </div>
        </body>
        </html>
        """,
        content_type="text/html",
        status=200,
    )


async def workshop_payment_handler(request: web.Request) -> web.Response:
    """Webhook от Aisystant при оплате семинара WORKSHOP (WP-181).

    POST /webhook/workshop-payment
    Body: {"telegram_id": 123, "amount": 5000, "payment_id": "...", "purpose": "WORKSHOP"}
    """
    import json

    # Аутентификация: секрет в заголовке (fail-closed, аналогично template_update_handler)
    expected_secret = os.getenv("WORKSHOP_WEBHOOK_SECRET", "")
    provided = request.headers.get("X-Webhook-Secret", "")
    if not expected_secret or provided != expected_secret:
        logger.warning(
            "[WorkshopWebhook] invalid secret" if expected_secret
            else "[WorkshopWebhook] WORKSHOP_WEBHOOK_SECRET not configured — rejecting"
        )
        return web.Response(text='{"ok":false,"error":"unauthorized"}',
                            content_type="application/json", status=403)

    try:
        data = await request.json()
    except Exception:
        return web.Response(text='{"ok":false,"error":"invalid json"}',
                            content_type="application/json", status=400)

    purpose = data.get("purpose", "")

    if not _bot_instance:
        logger.error("[WorkshopWebhook] bot instance not set")
        return web.Response(text='{"ok":false,"error":"bot not ready"}',
                            content_type="application/json", status=503)

    try:
        if purpose == "SEMINAR":
            # Оплата семинара из витрины (через Aisystant/Tilda)
            from handlers.showcase import process_seminar_aisystant_webhook
            result = await process_seminar_aisystant_webhook(data, _bot_instance)
        else:
            # Оплата workshop (по умолчанию)
            from handlers.workshop import process_workshop_webhook
            result = await process_workshop_webhook(data, _bot_instance)
        status = 200 if result.get("ok") else 400
        return web.Response(text=json.dumps(result), content_type="application/json", status=status)
    except Exception as e:
        logger.error(f"[WorkshopWebhook] error: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return web.Response(text=json.dumps({"ok": False, "error": "internal server error"}),
                            content_type="application/json", status=500)


async def yookassa_webhook_handler(request: web.Request) -> web.Response:
    """Webhook от ЮКасса при изменении статуса платежа (WP-181 Ф7).

    POST /webhook/yookassa
    Body: {"event": "payment.succeeded", "object": {"id": "...", "metadata": {"telegram_id": "123"}, ...}}
    """
    import json

    try:
        data = await request.json()
    except Exception:
        return web.Response(text='{"ok":false,"error":"invalid json"}',
                            content_type="application/json", status=400)

    if not _bot_instance:
        logger.error("[YooKassa Webhook] bot instance not set")
        return web.Response(text='{"ok":false,"error":"bot not ready"}',
                            content_type="application/json", status=503)

    event_type = data.get("event", "")
    notification_payment = data.get("object") or {}
    payment_id = notification_payment.get("id", "")
    if event_type != "payment.succeeded":
        return web.Response(
            text=json.dumps({"ok": True, "skipped": event_type}),
            content_type="application/json",
        )
    if not payment_id:
        return web.Response(text='{"ok":false,"error":"missing payment id"}',
                            content_type="application/json", status=400)

    # WP-458 КР-1: ни IP, ни тело уведомления не являются источником решения.
    # Статус, сумма и metadata перечитываются с YooKassa API по учётным данным магазина.
    from clients.yookassa import YooKassaClient
    from config import YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY

    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        logger.error("[YooKassa Webhook] API credentials are not configured")
        return web.Response(text='{"ok":false,"error":"verification unavailable"}',
                            content_type="application/json", status=503)

    try:
        canonical_payment = await YooKassaClient(
            YOOKASSA_SHOP_ID,
            YOOKASSA_SECRET_KEY,
        ).get_payment(payment_id)
    except Exception as exc:
        logger.warning(
            "[YooKassa Webhook] authoritative verification failed: %s",
            type(exc).__name__,
        )
        return web.Response(text='{"ok":false,"error":"verification unavailable"}',
                            content_type="application/json", status=503)

    if canonical_payment.get("status") != "succeeded":
        logger.warning("[YooKassa Webhook] authoritative status is not succeeded")
        return web.Response(text='{"ok":false,"error":"payment not succeeded"}',
                            content_type="application/json", status=403)

    data = {
        "type": "notification",
        "event": "payment.succeeded",
        "object": canonical_payment,
    }

    try:
        # Роутинг по metadata.purpose: SEMINAR → showcase, иначе → workshop
        payment_obj = data.get("object", {})
        purpose = payment_obj.get("metadata", {}).get("purpose", "")

        if purpose == "SEMINAR":
            from handlers.showcase import process_seminar_yookassa_webhook
            result = await process_seminar_yookassa_webhook(data, _bot_instance)
        else:
            from handlers.workshop import process_yookassa_webhook
            result = await process_yookassa_webhook(data, _bot_instance)

        return web.Response(text=json.dumps(result), content_type="application/json")
    except Exception as e:
        logger.error(f"[YooKassa Webhook] error: {type(e).__name__}: {str(e)[:200]}")
        return web.Response(text=json.dumps({"ok": False, "error": "internal server error"}),
                            content_type="application/json", status=500)


async def template_update_handler(request: web.Request) -> web.Response:
    """Webhook для GitHub Action: анонс выпуска шаблона IWE подписчикам.

    POST /api/template-update
    Headers: X-Webhook-Secret: <TEMPLATE_WEBHOOK_SECRET>
    Body JSON: {version, message_html?, preview?}

    WP-529: текст анонса собирает и проверяет CI шаблона (release-notice-build.py).
    Бот — тонкий клиент: проверяет границу (helpers.template_notice) и ставит
    сообщение в Доставщик (DP.SC.177). Нет текста или он не прошёл проверку —
    короткий анонс со ссылкой на выпуск. Старый формат {version, changelog}
    тоже получает короткий анонс. Для version="security <SHA>" changelog —
    это текст security-строк, который экранируется и сохраняется в сообщении.
    preview=true — только в DEVELOPER_CHAT_ID (предпросмотр автору перед
    рассылкой), ключ зависит от текста.
    """
    import os
    import json
    import hashlib
    from config import DEVELOPER_CHAT_ID
    from core.notification_service import enqueue, CLASS_TRANSACTIONAL
    from helpers.template_notice import (
        build_security_notice,
        build_template_notice,
        parse_release_version,
    )

    expected_secret = os.getenv('TEMPLATE_WEBHOOK_SECRET', '')
    provided_secret = request.headers.get('X-Webhook-Secret', '')
    if not expected_secret or provided_secret != expected_secret:
        logger.warning("[TemplateUpdate] Invalid or missing webhook secret")
        return web.Response(text="Forbidden", status=403)

    try:
        body = await request.json()
    except Exception:
        return web.Response(text="Bad request", status=400)

    version = parse_release_version(str(body.get('version', '')))
    if not version:
        logger.warning("[TemplateUpdate] No release version in payload")
        return web.Response(text="Bad request: version", status=400)

    if version.startswith("security "):
        changelog = body.get("changelog")
        message_text, notice_kind = build_security_notice(version, changelog if isinstance(changelog, str) else "")
    else:
        message_html = body.get('message_html')
        message_text, notice_kind = build_template_notice(version, message_html if isinstance(message_html, str) else '')
    logger.info("[TemplateUpdate] version=%s notice=%s length=%d", version, notice_kind, len(message_text))

    if body.get('preview') is True:
        if not DEVELOPER_CHAT_ID:
            return web.Response(text="Preview chat not configured", status=503)
        text_hash = hashlib.sha256(message_text.encode()).hexdigest()[:12]
        recipients = [(DEVELOPER_CHAT_ID, f"template_update_preview:{version}:{text_hash}")]
    else:
        from db.queries.users import get_template_update_subscribers
        from db.queries.notifications import get_legacy_template_update_chat_ids
        already_notified = await get_legacy_template_update_chat_ids(version)
        recipients = [(chat_id, f"template_update:{chat_id}:{version}")
                      for chat_id in await get_template_update_subscribers()
                      if chat_id not in already_notified]
        if already_notified:
            logger.info("[TemplateUpdate] %d chats already got %s under the legacy key", len(already_notified), version)

    # Idempotency (§10.10): notify-update.yml повторяет релиз, пока он в окне
    # «сегодня/вчера». Ключ (chat_id, version) = journal_key Доставщика: drain
    # подавляет повтор как journal-dup и после окна дедупа очереди.
    queued = skipped = failed = 0
    for chat_id, key in recipients:
        try:
            result = await enqueue(
                chat_id, CLASS_TRANSACTIONAL, {"text": message_text, "format": "html"},
                dedup_key=key, journal_key=key, journal_type="template_update",
            )
        except Exception as e:
            logger.warning("[TemplateUpdate] enqueue failed chat=%s: %s", chat_id, e)
            failed += 1
            continue
        if result["status"] == "queued":
            queued += 1
        else:
            skipped += 1

    logger.info("[TemplateUpdate] Enqueued: queued=%d skipped=%d failed=%d", queued, skipped, failed)
    result = {"ok": True, "version": version, "notice": notice_kind, "preview": body.get('preview') is True,
              "queued": queued, "skipped": skipped, "failed": failed}
    return web.Response(text=json.dumps(result), content_type="application/json")


async def github_workbook_webhook_handler(request: web.Request) -> web.Response:
    """GitHub webhook: события от GitHub App «Aisystant Personal Guide» (WP-301 Ф7+).

    Маршрутизирует три типа событий:
    - **push** в `workbook/YYYY-MM-DD.md` → ingest_event + sync_one_user_to_dt (Ф9-B)
    - **installation** (created/deleted/suspend/unsuspend) → save/delete App installation
    - **installation_repositories** (added/removed) → update app_repo_full_name

    Аутентификация: HMAC-SHA256, два секрета поддерживаются (App webhook > legacy):
    - `GITHUB_APP_WEBHOOK_SECRET` (приоритет; для App events)
    - `GITHUB_WORKBOOK_WEBHOOK_SECRET` (fallback; legacy per-repo webhooks)

    Маппинг пользователя:
    - App events: `installation_id` из payload → `github_connections.app_installation_id`
    - Legacy: `pusher.name` → `github_connections.github_username` (fallback)
    """
    import hashlib
    import hmac
    import json as _json
    import asyncio

    # ── Аутентификация: пробуем оба секрета ─────────────────────────────────
    body = await request.read()
    sig_header = request.headers.get("X-Hub-Signature-256", "")
    app_secret = os.getenv("GITHUB_APP_WEBHOOK_SECRET", "")
    legacy_secret = os.getenv("GITHUB_WORKBOOK_WEBHOOK_SECRET", "")

    auth_ok = False
    used_secret = None
    if app_secret:
        expected = "sha256=" + hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig_header, expected):
            auth_ok = True
            used_secret = "app"
    if not auth_ok and legacy_secret:
        expected = "sha256=" + hmac.new(legacy_secret.encode(), body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig_header, expected):
            auth_ok = True
            used_secret = "legacy"

    if not auth_ok and (app_secret or legacy_secret):
        logger.warning("[WorkbookWebhook] invalid HMAC signature")
        return web.Response(
            text='{"ok":false,"error":"unauthorized"}',
            content_type="application/json", status=403,
        )

    # ── Парсинг payload ─────────────────────────────────────────────────────
    try:
        payload = _json.loads(body)
    except Exception:
        return web.Response(
            text='{"ok":false,"error":"invalid json"}',
            content_type="application/json", status=400,
        )

    event_type = request.headers.get("X-GitHub-Event", "")
    installation = payload.get("installation") or {}
    installation_id = installation.get("id")

    # ── installation events (App установлен/удалён/suspended) ───────────────
    if event_type == "installation":
        action = payload.get("action", "")
        if not installation_id:
            return web.Response(text='{"ok":false,"error":"no installation.id"}',
                                content_type="application/json", status=400)

        from db.queries.github_app import (
            save_app_installation, mark_installation_suspended, delete_installation,
        )
        if action == "created":
            # Нужен chat_id из state (передан при /auth/github_app/setup).
            # Если установка прошла не через наш flow (пилот вручную) — installation_id
            # есть, но chat_id нет. Полагаемся на /auth/github_app/callback для
            # сохранения mapping. Здесь только логируем.
            repos = payload.get("repositories") or []
            repo_name = repos[0].get("full_name", "") if repos else ""
            logger.info(
                "[WorkbookWebhook] installation created: id=%d, repo=%s, action=%s",
                installation_id, repo_name, action,
            )
            return web.Response(text='{"ok":true,"action":"created","note":"awaiting callback"}',
                                content_type="application/json")
        elif action in ("deleted", "suspend"):
            if action == "deleted":
                await delete_installation(installation_id)
            else:
                await mark_installation_suspended(installation_id, True)
            logger.info("[WorkbookWebhook] installation %s: %d", action, installation_id)
            return web.Response(text=f'{{"ok":true,"action":"{action}"}}',
                                content_type="application/json")
        elif action == "unsuspend":
            await mark_installation_suspended(installation_id, False)
            return web.Response(text='{"ok":true,"action":"unsuspend"}',
                                content_type="application/json")
        return web.Response(text=f'{{"ok":true,"skipped":"installation/{action}"}}',
                            content_type="application/json")

    # ── push events ─────────────────────────────────────────────────────────
    if event_type != "push":
        return web.Response(
            text=f'{{"ok":true,"skipped":"event {event_type}"}}',
            content_type="application/json",
        )

    # ── Фильтр путей: workbook/ (legacy) + lesson/YYYY-MM-DD.md (WP-149 Ф4) ──
    # Еженедельные гиды (lesson/YYYY-WNN.md) не триггерят — они рендерятся
    # платформой, не пишутся учеником.
    commits = payload.get("commits") or []
    changed = [
        f for commit in commits
        for f in (commit.get("added", []) + commit.get("modified", []))
    ]
    workbook_files = [f for f in changed if f.startswith("workbook/")]
    lesson_files = [
        f for f in changed
        if re.match(r'^lesson/\d{4}-\d{2}-\d{2}\.md$', f)
    ]
    if not workbook_files and not lesson_files:
        return web.Response(
            text='{"ok":true,"skipped":"no workbook or lesson files"}',
            content_type="application/json",
        )

    # ── Маппинг user: сначала по installation_id, fallback на pusher.name ───
    # Источник user_uuid: github_connections.user_uuid (Ory UUID = dt_user_id).
    # dt_tokens используется только как fallback, если github_connections.user_uuid NULL.
    from db.connection import get_pool, get_secrets_pool
    from db.queries.dt_sync import sync_one_user_to_dt

    secrets_pool = await get_secrets_pool()
    bot_pool = await get_pool()
    chat_id = None
    user_uuid_from_gh = None
    pusher_login = (payload.get("pusher") or {}).get("name", "")

    if installation_id:
        # App path: installation_id → chat_id + user_uuid
        async with secrets_pool.acquire() as conn:
            app_row = await conn.fetchrow(
                """
                SELECT chat_id, user_uuid, app_suspended
                FROM public.github_connections
                WHERE app_installation_id = $1
                LIMIT 1
                """,
                installation_id,
            )
        if app_row and app_row.get("chat_id") and not app_row.get("app_suspended"):
            chat_id = app_row["chat_id"]
            user_uuid_from_gh = app_row["user_uuid"]

    if not chat_id and pusher_login:
        # Legacy fallback: github_username → chat_id + user_uuid
        async with secrets_pool.acquire() as conn:
            gh_row = await conn.fetchrow(
                """
                SELECT chat_id, user_uuid FROM public.github_connections
                WHERE github_username = $1 LIMIT 1
                """,
                pusher_login,
            )
        if gh_row and gh_row["chat_id"]:
            chat_id = gh_row["chat_id"]
            user_uuid_from_gh = gh_row["user_uuid"]

    if not chat_id:
        logger.warning(
            "[WorkbookWebhook] no user mapping: installation_id=%s, pusher=%s",
            installation_id, pusher_login,
        )
        return web.Response(
            text='{"ok":false,"error":"user not found"}',
            content_type="application/json", status=404,
        )

    # user_uuid: 1) из github_connections (primary), 2) fallback dt_tokens
    dt_user_id = None
    if user_uuid_from_gh:
        dt_user_id = str(user_uuid_from_gh)
    else:
        async with secrets_pool.acquire() as conn:
            dt_row = await conn.fetchrow(
                "SELECT dt_user_id FROM public.dt_tokens WHERE chat_id = $1 LIMIT 1",
                chat_id,
            )
        if dt_row and dt_row.get("dt_user_id"):
            dt_user_id = str(dt_row["dt_user_id"])

    if not dt_user_id:
        logger.warning(
            "[WorkbookWebhook] no user_uuid for chat_id=%s (installation_id=%s, pusher=%s)",
            chat_id, installation_id, pusher_login,
        )
        return web.Response(
            text='{"ok":false,"error":"user_uuid not found"}',
            content_type="application/json", status=404,
        )

    # WP-602 F16: a person who refused tracking gives no events and no twin update,
    # whatever the consent basis (explicit or by subscription).
    from db.queries.consent import has_tracking_opt_out
    if await has_tracking_opt_out(dt_user_id):
        logger.info("[WorkbookWebhook] push by chat_id=%s skipped: tracking refused", chat_id)
        return web.Response(text='{"ok":true,"skipped":"tracking_refused"}', content_type="application/json")

    commit_sha = payload.get("after", "unknown")

    # ── Activity Hub: записать событие(я) (lightweight, без импорта activity_hub) ─
    # Note: external_id колонка отсутствует в текущей схеме development.user_events.
    # Идемпотентность достигается через дедуп по (user_uuid, event_type, payload->commit_sha)
    # на потребительской стороне (engagement view может агрегировать с DISTINCT).
    # WP-149 Ф4: lesson_closed для ежедневных файлов занятий; workbook_push — legacy путь.
    all_files = workbook_files + lesson_files
    payload_json = json.dumps({
        "files": all_files,
        "repo": (payload.get("repository") or {}).get("full_name", ""),
        "commit_sha": commit_sha,
        "installation_id": installation_id,
        "via": used_secret,
    })
    sender_type = (payload.get("sender") or {}).get("type", "User")
    event_types = []
    if lesson_files and sender_type != "Bot":
        event_types.append("lesson_closed")
    elif lesson_files:
        logger.info("[WorkbookWebhook] lesson_closed skipped: sender type=Bot (renderer push)")
    if workbook_files:
        event_types.append("workbook_push")

    try:
        async with bot_pool.acquire() as conn:
            for evt in event_types:
                await conn.execute(
                    """
                    INSERT INTO development.user_events
                        (user_id, user_uuid, event_type, source, payload,
                         confidence, created_at)
                    VALUES (0, $1, $2, $3, $4, $5, NOW())
                    """,
                    uuid.UUID(dt_user_id),
                    evt,
                    "iwe",
                    payload_json,
                    1.0,
                )
        logger.info("[WorkbookWebhook] event(s) written to user_events: %s (%s)", commit_sha, event_types)
    except Exception as e:
        logger.warning("[WorkbookWebhook] ingest_event failed: %s", e)

    # ── WP-522 Ф18: писатель факта С3 чек-листа (event-gateway, не user_events) ──
    if lesson_files and sender_type != "Bot":
        lesson_dates = [
            m.group(1) for f in lesson_files
            if (m := re.match(r'^lesson/(\d{4}-\d{2}-\d{2})\.md$', f))
        ]
        try:
            from core.lesson.events import emit_lesson_closed_batch
            await emit_lesson_closed_batch(dt_user_id, lesson_dates)
        except Exception as e:
            logger.warning("[WorkbookWebhook] lesson_closed emit failed: %s", e)

    # ── On-demand пересчёт ЦД ────────────────────────────────────────────────
    asyncio.create_task(sync_one_user_to_dt(dt_user_id))

    logger.info(
        "[WorkbookWebhook] push by chat_id=%s (dt=%s, install=%s, via=%s), files=%s, dt_sync scheduled",
        chat_id, dt_user_id, installation_id, used_secret, workbook_files,
    )
    return web.Response(
        text='{"ok":true}',
        content_type="application/json",
    )


_SUPPORT_TELEGRAM = "@ssm_tg"

_ORY_ALREADY_LINKED_TEXT = (
    "Этот аккаунт уже привязан к другому Telegram в боте, поэтому подключить его здесь не получилось.\n\n"
    "Чтобы привязать его здесь, отправьте /unlink в том Telegram, где аккаунт привязан сейчас, "
    "и войдите снова. Если доступа к тому Telegram нет, напишите в "
    f"поддержку: {_SUPPORT_TELEGRAM}."
)


async def _ory_already_linked_response(telegram_user_id: int) -> web.Response:
    """Friendly answer when the Ory account belongs to another Telegram row (was a 500)."""
    if _bot_instance:
        try:
            await _bot_instance.send_message(chat_id=telegram_user_id, text=_ORY_ALREADY_LINKED_TEXT)
        except Exception as e:
            logger.error(f"[OryOAuth] Failed to notify user {telegram_user_id}: {e}")
    return web.Response(
        text=f"""
        <html>
        <head><title>Аккаунт уже привязан</title></head>
        <body style="font-family: sans-serif; text-align: center; padding: 50px;">
            <h1>Аккаунт уже привязан</h1>
            <p>Этот аккаунт уже привязан к другому Telegram в боте.</p>
            <p>Отправьте /unlink в том Telegram, где аккаунт привязан сейчас, и войдите снова.
            Если доступа к тому Telegram нет, напишите в поддержку: {_SUPPORT_TELEGRAM}.</p>
        </body>
        </html>
        """,
        content_type="text/html",
        status=409,
    )


async def _account_moved_during_login(telegram_user_id: int, ory_id: str) -> bool:
    """After the tokens are saved: did a login in the other bot take the account meanwhile (WP-554 F17)?

    The bots keep separate bot databases, so the take there is not serialized with this chat's lock. When
    persona gives the account to another Telegram now, this chat's new tokens and B for it go again.
    """
    from db.queries.login_link import _CLEAR_B_IF, _write_b, drop_gateway_tokens, read_c_telegram

    try:
        has_row, holder = await read_c_telegram(ory_id)
    except Exception as e:
        logger.warning("[OryOAuth] mapping recheck after the login unavailable (%s)", type(e).__name__)
        return False
    if not has_row or holder is None or holder == telegram_user_id:
        return False
    logger.warning("[OryOAuth] account moved to another Telegram during the login; dropping tokens")
    try:
        await drop_gateway_tokens(telegram_user_id)
        await _write_b(_CLEAR_B_IF, telegram_user_id, ory_id)
    except Exception as e:
        # The next read sync clears B (C points elsewhere); the tokens then open nothing tied to the account.
        logger.warning("[OryOAuth] cleanup after the moved account failed (%s)", type(e).__name__)
    return True


async def _account_held_elsewhere_response(telegram_user_id: int, holder: int, account_id: str) -> web.Response:
    """The account belongs to another Telegram: refuse (flag off) or ask the holder to transfer it."""
    from db.queries.link_transfer import transfer_enabled

    if not transfer_enabled():
        return await _ory_already_linked_response(telegram_user_id)
    from handlers.link_transfer import request_transfer

    try:
        text = await request_transfer(account_id, holder, telegram_user_id)
    except Exception as e:
        logger.error("[OryOAuth] Transfer request failed (%s)", type(e).__name__)
        return await _ory_already_linked_response(telegram_user_id)
    return web.Response(
        text=(
            "<html><body style='font-family:sans-serif;text-align:center;padding:50px'>"
            f"<h1>Аккаунт привязан к другому Telegram</h1><p>{html.escape(text)}</p></body></html>"
        ),
        content_type="text/html",
        status=409,
    )


async def _ory_guard_response(
    telegram_user_id: int, *, status: int, title: str, message: str,
) -> web.Response:
    """Show the same safe explanation in Telegram and the OAuth browser tab."""
    if _bot_instance:
        try:
            await _bot_instance.send_message(chat_id=telegram_user_id, text=message)
        except Exception:
            logger.warning("[OryOAuth] Guard response could not be sent to Telegram")
    return web.Response(
        text=(
            "<html><body style='font-family:sans-serif;text-align:center;padding:50px'>"
            f"<h1>{title}</h1><p>{message}</p></body></html>"
        ),
        content_type="text/html",
        status=status,
    )


async def _erased_return_response(telegram_user_id: int, email: str | None) -> web.Response:
    """WP-554 F17: the person erased their data earlier; the account is restored only by their answer."""
    account = f"Аккаунт: {email}\n\n" if email else ""
    text = (
        "Вы раньше удалили свои данные из бота. Восстановить вашу учётную запись и начать заново?\n\n"
        f"{account}"
        "Удалённое не вернётся: восстановится только вход и доступ по подписке."
    )
    if _bot_instance:
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        from db.queries.erasure import ERASED_RETURN_NO, ERASED_RETURN_YES
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Да, вернуться", callback_data=ERASED_RETURN_YES),
            InlineKeyboardButton(text="Нет", callback_data=ERASED_RETURN_NO),
        ]])
        try:
            await _bot_instance.send_message(chat_id=telegram_user_id, text=text, reply_markup=keyboard)
        except Exception:
            logger.warning("[OryOAuth] Return question could not be sent to Telegram")
    return web.Response(
        text=(
            "<html><body style='font-family:sans-serif;text-align:center;padding:50px'>"
            "<h1>Вы раньше удалили свои данные</h1>"
            "<p>Вернитесь в Telegram: там вопрос, восстановить ли вашу учётную запись.</p></body></html>"
        ),
        content_type="text/html",
        status=200,
    )


async def ory_callback_handler(request: web.Request) -> web.Response:
    """Обрабатывает OAuth callback от Ory (WP-187: бот+Ory, T0→T1).

    Ory Hydra редиректит сюда с параметрами:
    - code: authorization code
    - state: state для верификации (содержит telegram_user_id)
    """
    code = request.query.get("code")
    state = request.query.get("state")
    error = request.query.get("error")

    if error:
        error_description = request.query.get("error_description", "Unknown error")
        logger.error(f"Ory OAuth error: {error} - {error_description}")
        return web.Response(
            text="""
            <html>
            <head><title>Ошибка авторизации</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Ошибка авторизации</h1>
                <p>Не удалось завершить авторизацию. Вернитесь в Telegram и попробуйте снова.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400
        )

    if not code or not state:
        return web.Response(
            text="""
            <html>
            <head><title>Ошибка</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Неверный запрос</h1>
                <p>Отсутствуют необходимые параметры.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400
        )

    # Валидируем state и получаем user_id
    telegram_user_id = await ory_oauth.validate_state(state)
    if not telegram_user_id:
        return web.Response(
            text="""
            <html>
            <head><title>Сессия истекла</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Сессия авторизации истекла</h1>
                <p>Вернитесь в Telegram и начните авторизацию заново.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=400,
        )

    # Обмениваем code на токен
    tokens = await ory_oauth.exchange_code(code, telegram_user_id)
    if not tokens:
        return web.Response(
            text="""
            <html>
            <head><title>Ошибка</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Ошибка получения токена</h1>
                <p>Не удалось завершить авторизацию. Попробуйте снова.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=500
        )

    access_token = tokens.get("access_token")

    # Получаем профиль из Ory
    userinfo = await ory_oauth.get_userinfo(access_token) if access_token else None
    if not userinfo or not userinfo.get("sub"):
        logger.error(f"[OryOAuth] No sub in userinfo for user {telegram_user_id}")
        return web.Response(
            text="""
            <html>
            <head><title>Ошибка</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1>Ошибка получения профиля</h1>
                <p>Не удалось получить данные из Ory. Попробуйте снова.</p>
            </body>
            </html>
            """,
            content_type="text/html",
            status=500
        )

    ory_id = userinfo["sub"]
    email = userinfo.get("email")

    # WP-5 Ф58.4: the profile service verifies the token, obtains the *verified*
    # email from Kratos, and checks contracts. The bot must not infer ownership
    # from a userinfo email or write a link/tokens after any refusal.
    from config.settings import ORY_LINK_GUARD_ENABLED
    if ORY_LINK_GUARD_ENABLED:
        from clients.ory_link_guard import (
            ExistingOryAccount,
            OryLinkGuardUnavailable,
            VerifiedEmailRequired,
            check_ory_link,
        )
        try:
            approval = await check_ory_link(access_token, ory_id)
            email = approval.email
        except ExistingOryAccount:
            return await _ory_guard_response(
                telegram_user_id, status=409, title="Найден прежний аккаунт",
                message=("На эту почту найден другой аккаунт с действующей подпиской. "
                         f"Войдите через него или обратитесь в поддержку: {_SUPPORT_TELEGRAM}."),
            )
        except VerifiedEmailRequired:
            return await _ory_guard_response(
                telegram_user_id, status=422, title="Не удалось подтвердить почту",
                message=("Подтвердите почту в аккаунте Ory и попробуйте снова. "
                         f"Если нужна помощь, напишите {_SUPPORT_TELEGRAM}."),
            )
        except OryLinkGuardUnavailable:
            logger.warning("[OryOAuth] Link guard unavailable; link and tokens not saved")
            return await _ory_guard_response(
                telegram_user_id, status=503, title="Проверка временно недоступна",
                message="Не удалось завершить вход. Попробуйте позже; привязка не изменена.",
            )

    # WP-554 F17: a person who erased their data is not linked again until they explicitly choose to
    # return (pilot decision 3A); the login alone does not lift the mark.
    from db.queries.erasure import ErasureMarkUnavailable, is_erased, remember_pending_return
    # Without the link guard the userinfo e-mail is unverified: match and lift by the account only, so a
    # login with someone else's address can neither find nor lift their mark.
    erasure_email = email if ORY_LINK_GUARD_ENABLED else None
    try:
        erased = await is_erased(erasure_email, ory_id)
    except ErasureMarkUnavailable:
        logger.warning("[OryOAuth] Erasure check unavailable; link and tokens not saved")
        return await _ory_guard_response(
            telegram_user_id, status=503, title="Проверка временно недоступна",
            message="Не удалось завершить вход. Попробуйте позже; привязка не изменена.",
        )
    if erased:
        logger.info("[OryOAuth] Erased person logged in; asking whether to return")
        remember_pending_return(telegram_user_id, ory_id, erasure_email)
        return await _erased_return_response(telegram_user_id, email)

    # WP-554 F17: persona (C) decides which Telegram the account belongs to. A holder that logged in to
    # the account keeps it: the login is refused (pointing to /unlink) or, with LINK_TRANSFER_ENABLED, the
    # holder is asked to confirm a transfer; nothing is written. A holder without such a login got the
    # mapping from the LMS loader, and the login wins over it (pilot decision 10.12).
    from db.queries.login_link import find_other_holder, read_b, sync_login_link, take_from_unproven_holder
    try:
        holder = await find_other_holder(ory_id, telegram_user_id)
    except Exception as e:
        logger.warning("[OryOAuth] Holder check unavailable (%s); link and tokens not saved", type(e).__name__)
        return await _ory_guard_response(
            telegram_user_id, status=503, title="Проверка временно недоступна",
            message="Не удалось завершить вход. Попробуйте позже; привязка не изменена.",
        )

    if holder is not None and holder.logged_in:
        return await _account_held_elsewhere_response(telegram_user_id, holder.chat_id, ory_id)
    take_from = holder.chat_id if holder is not None else None

    # Fail-closed write order: C first (the login account owns this Telegram), then B, then tokens.
    from db.queries.identity import (
        CLAIM_HELD, CLAIM_NO_ROW, OryAccountAlreadyLinked, claim_telegram_for_login_account, link_ory,
    )
    from db.queries.login_link import clear_c_of_chat
    async with _ory_link_write_lock(telegram_user_id) as lock_conn:
        try:
            previous_account = await read_b(telegram_user_id)
            if take_from is not None:
                claim, claim_holder = await take_from_unproven_holder(telegram_user_id, ory_id, take_from)
            else:
                claim, claim_holder = await claim_telegram_for_login_account(telegram_user_id, ory_id)
        except Exception as e:
            logger.warning("[OryOAuth] Telegram mapping not written (%s); link and tokens not saved", type(e).__name__)
            return await _ory_guard_response(
                telegram_user_id, status=503, title="Проверка временно недоступна",
                message="Не удалось завершить вход. Попробуйте позже; привязка не изменена.",
            )

        if claim == CLAIM_HELD:
            # Another Telegram took the account after the holder check: same answer as a holder found.
            return await _account_held_elsewhere_response(telegram_user_id, claim_holder, ory_id)

        # Привязываем ory_id к telegram_id (T0→T1) ДО сохранения токенов: при конфликте
        # (аккаунт Ory уже у другой строки) у проигравшей строки не остаётся чужих токенов.
        try:
            linked = await link_ory(telegram_user_id, ory_id, email)
        except OryAccountAlreadyLinked:
            return await _ory_already_linked_response(telegram_user_id)

        if not linked:
            logger.warning(f"[OryOAuth] link_ory returned False for telegram_id={telegram_user_id}")
            return await _ory_guard_response(
                telegram_user_id, status=409, title="Не удалось привязать аккаунт",
                message=("Вернитесь в Telegram и начните вход заново. "
                         f"Если ошибка повторится, напишите {_SUPPORT_TELEGRAM}."),
            )

        # A second writer must not replace the link before its tokens are saved.
        current_sub = await lock_conn.fetchval(
            "SELECT ory_id::text FROM public.users WHERE telegram_id = $1 FOR UPDATE",
            telegram_user_id,
        )
        if current_sub != ory_id:
            return await _ory_guard_response(
                telegram_user_id, status=409, title="Не удалось привязать аккаунт",
                message="Привязка изменилась во время входа. Начните вход заново.",
            )

        if claim == CLAIM_NO_ROW:
            # Persona does not know the login account yet; the login still wins over the account this
            # Telegram had (e.g. from the LMS link). Only after the link succeeded: a failed login keeps it.
            try:
                await clear_c_of_chat(telegram_user_id)
            except Exception as e:
                logger.warning("[OryOAuth] old Telegram mapping not removed (%s); tokens not saved", type(e).__name__)
                return await _ory_guard_response(
                    telegram_user_id, status=503, title="Проверка временно недоступна",
                    message="Не удалось завершить вход. Попробуйте позже.",
                )
            logger.info("[OryOAuth] persona has no row for the login account yet; old mapping removed")

        # Сохраняем Ory tokens для Gateway MCP (WP-209 Ф0).
        refresh_token = tokens.get("refresh_token")
        expires_in = tokens.get("expires_in", 3600)
        logger.info(
            f"[OryOAuth] Token fields: access={bool(access_token)}, "
            f"refresh={bool(refresh_token)}, expires_in={expires_in}, "
            f"keys={list(tokens.keys())}"
        )
        if access_token:
            from datetime import datetime, timedelta
            from db.queries.ory_tokens import save_ory_tokens
            expires_at = datetime.utcnow() + timedelta(seconds=expires_in)
            await save_ory_tokens(
                chat_id=telegram_user_id,
                access_token=access_token,
                refresh_token=refresh_token or "",
                expires_at=expires_at,
                ory_id=ory_id,
            )
            from clients.gateway_mcp import gateway_mcp
            gateway_mcp.set_tokens(telegram_user_id, access_token, refresh_token or "", expires_at, ory_id)
            if await _account_moved_during_login(telegram_user_id, ory_id):
                return await _ory_guard_response(
                    telegram_user_id, status=409, title="Не удалось привязать аккаунт",
                    message="Привязка изменилась во время входа. Начните вход заново.",
                )
        logger.info(f"[OryOAuth] Linked ory_id={ory_id} for telegram_id={telegram_user_id}")

    # B stays an index of C (no-op when the writes above agree).
    await sync_login_link(telegram_user_id)
    # The LMS link (A) follows the account the person logged in to, not the one the LMS found by Telegram.
    from handlers.link import lms_link_follows_login
    await lms_link_follows_login(telegram_user_id, ory_id)

    # WP-227 Ф6: backfill ЦД при T0→T1 OAuth (вариант B).
    # T0 пользователь впервые получает ory_id — создаём запись в digital_twins.
    # Если запись уже существует (повторный OAuth) — не перезаписываем 2_collected.
    try:
        from db.connection import get_pool
        pool = await get_pool()
        async with pool.acquire() as dt_conn:
            await dt_conn.execute('''
                INSERT INTO public.digital_twins (user_id, data, created_at, updated_at)
                VALUES ($1, '{}'::jsonb, NOW(), NOW())
                ON CONFLICT (user_id) DO NOTHING
            ''', ory_id)
            logger.info(f"[OryOAuth] WP-227: digital_twins record ensured for ory_id={ory_id[:8]}")
    except Exception as e:
        logger.warning(f"[OryOAuth] WP-227: digital_twins backfill failed for {ory_id[:8]}: {e}")

    # One final message names the account and carries the reply keyboard (WP-554 F17); consent and next
    # steps follow only when they apply.
    if _bot_instance:
        try:
            from handlers.link import send_login_success
            await send_login_success(
                _bot_instance, telegram_user_id, ory_id, email or ory_id[:8],
                first_link=previous_account != ory_id,
            )
        except Exception as e:
            logger.error(f"[OryOAuth] Failed to notify user {telegram_user_id}: {e}")

    return web.Response(
        text="""
        <html>
        <head>
            <title>Регистрация завершена!</title>
            <style>
                body {
                    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
                    text-align: center;
                    padding: 50px;
                    background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
                    min-height: 100vh;
                    margin: 0;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                }
                .card {
                    background: white;
                    border-radius: 16px;
                    padding: 40px;
                    box-shadow: 0 10px 40px rgba(0,0,0,0.2);
                    max-width: 400px;
                }
                h1 { color: #5E6AD2; margin-bottom: 16px; }
                p { color: #666; line-height: 1.6; }
                .success-icon { font-size: 64px; margin-bottom: 16px; }
            </style>
        </head>
        <body>
            <div class="card">
                <div class="success-icon">&#10003;</div>
                <h1>Регистрация завершена!</h1>
                <p>Можете закрыть эту страницу и вернуться в Telegram.</p>
            </div>
        </body>
        </html>
        """,
        content_type="text/html",
        status=200
    )


async def internal_remind_handler(request: web.Request) -> web.Response:
    """WP-320 Ф2: пользователь-инициированные напоминания через MCP-tool send_telegram_message.
    see DP.SC.134, DP.ROLE.044

    POST /internal/remind
    Headers: X-Notify-Signature: sha256=<hmac> (same INTERNAL_NOTIFY_SECRET)
    Body JSON: {ory_user_id: str, text: str, schedule_at?: str (ISO 8601)}
    Response: {reminder_id: int, scheduled_at: str, status: "queued"|"sent"|"failed"}
    """
    import os
    import hashlib
    import hmac
    import json
    from datetime import datetime, timedelta

    secret = os.getenv('INTERNAL_NOTIFY_SECRET', '')
    if not secret:
        logger.warning("[InternalRemind] INTERNAL_NOTIFY_SECRET not configured")
        return web.Response(text="Service unavailable", status=503)

    raw_body = await request.read()

    provided_sig = request.headers.get('X-Notify-Signature', '')
    expected_mac = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    expected_sig = f"sha256={expected_mac}"
    if not hmac.compare_digest(provided_sig, expected_sig):
        logger.warning("[InternalRemind] Invalid HMAC signature")
        return web.Response(text="Forbidden", status=403)

    try:
        body = json.loads(raw_body)
    except Exception:
        return web.Response(text="Bad request", status=400)

    ory_user_id = body.get('ory_user_id')
    text = body.get('text', '').strip()
    schedule_at_str = body.get('schedule_at')

    if not ory_user_id or not text:
        return web.Response(
            text=json.dumps({"ok": False, "reason": "missing ory_user_id or text"}),
            content_type="application/json", status=400
        )

    try:
        from db.connection import get_persona_pool, get_learning_pool

        # Resolve chat_id from ory_user_id via persona.ory_identity (Neon, WP-269)
        pool = await get_persona_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                'SELECT telegram_id FROM public.ory_identity WHERE account_id = $1::uuid LIMIT 1',
                ory_user_id
            )
        if not row or not row['telegram_id']:
            logger.warning("[InternalRemind] No telegram_id for ory_user_id=%s", ory_user_id)
            return web.Response(
                text=json.dumps({"ok": False, "reason": "user_not_found"}),
                content_type="application/json", status=404
            )
        chat_id = row['telegram_id']

        # Parse schedule_at
        now_naive = datetime.utcnow()
        if schedule_at_str:
            try:
                # Accept ISO 8601, strip tzinfo for naive TIMESTAMP column (rule 10.6)
                scheduled_for = datetime.fromisoformat(schedule_at_str.replace('Z', '+00:00'))
                scheduled_for = scheduled_for.replace(tzinfo=None)
            except ValueError:
                return web.Response(
                    text=json.dumps({"ok": False, "reason": "invalid schedule_at format, use ISO 8601"}),
                    content_type="application/json", status=400
                )
        else:
            # Immediate: schedule 5s in the future so scheduler picks it up on next tick
            scheduled_for = now_naive + timedelta(seconds=5)

        # Ensure text column exists in learning.reminder (idempotent migration)
        learning_pool = await get_learning_pool()
        async with learning_pool.acquire() as conn:
            await conn.execute(
                "ALTER TABLE public.reminder ADD COLUMN IF NOT EXISTS text TEXT"
            )
            # WP-212: bot_id из TELEGRAM_BOT_TOKEN для изоляции напоминаний по инстансам
            _bot_id = int(os.getenv('TELEGRAM_BOT_TOKEN', '0').split(':')[0])
            record = await conn.fetchrow(
                '''INSERT INTO public.reminder (chat_id, reminder_type, scheduled_for, text, bot_id)
                   VALUES ($1, $2, $3, $4, $5)
                   RETURNING id, scheduled_for''',
                chat_id, 'custom', scheduled_for, text, _bot_id
            )

        reminder_id = record['id']
        scheduled_at_iso = record['scheduled_for'].isoformat()
        logger.info("[InternalRemind] reminder_id=%s chat_id=%s scheduled_for=%s", reminder_id, chat_id, scheduled_for)

        return web.Response(
            text=json.dumps({"ok": True, "reminder_id": reminder_id, "scheduled_at": scheduled_at_iso, "status": "queued"}),
            content_type="application/json"
        )

    except Exception as e:
        logger.exception("[InternalRemind] Error: %s", e)
        return web.Response(
            text=json.dumps({"ok": False, "error": str(e)}),
            content_type="application/json", status=500
        )


# WP-406 Ф33 §4: anti-replay в границах процесса (остаточный риск контракта v1:
# после рестарта окно открывается заново — принято пир-сессией 2026-08-11-25, ход 3).
_ONBOARDING_REPLAY_CACHE: dict = {}
_ONBOARDING_REPLAY_WINDOW = 300  # секунд; равно допустимому clock skew


async def onboarding_facts_handler(request: web.Request) -> web.Response:
    """WP-406 Ф33 §4: read-контракт фактов онбординга для gateway-mcp.

    GET /internal/onboarding-facts?user_id=<ory_uuid>
    Headers: X-Onboarding-Timestamp: <unix seconds>
             X-Onboarding-Signature: sha256=<hmac>
    Подпись: HMAC-SHA256 над канонической строкой
             "GET\\n/internal/onboarding-facts\\nuser_id=<uuid>\\n<timestamp>"
    Секреты: GATEWAY_ONBOARDING_READ_SECRET (+ _PREVIOUS на период ротации —
             тот же dual-key паттерн, что у workbook-webhook выше).
    Ответ: ровно 4 факта {status, source, occurred_at} + contract_version;
           бизнес-отсутствие (нет привязки/гайда) — всегда 200 с фактами,
           никаких 404 по наличию пользователя (anti-enumeration).
    """
    import os
    import hashlib
    import hmac
    import json
    import time
    import uuid as uuid_mod

    secret = os.getenv('GATEWAY_ONBOARDING_READ_SECRET', '')
    if not secret:
        logger.warning("[OnboardingFacts] GATEWAY_ONBOARDING_READ_SECRET not configured")
        return web.Response(text="Service unavailable", status=503)

    # Дешёвый DoS-предохранитель: early reject до HMAC и БД (консенсус, ход 3 п.3).
    if len(request.query_string) > 256:
        return web.Response(text="Bad request", status=400)
    user_ids = request.query.getall('user_id', [])
    if len(user_ids) != 1:  # дубли user_id = canonicalization attack, не угадываем
        return web.Response(text="Bad request", status=400)
    try:
        account_id = str(uuid_mod.UUID(user_ids[0]))
    except (ValueError, AttributeError, TypeError):
        return web.Response(text="Bad request", status=400)

    ts_raw = request.headers.get('X-Onboarding-Timestamp', '')
    # try/except, не isdigit(): isdigit() пропускает юникод-цифры (U+00B2) и
    # строки длиннее int-лимита Python 3.11 (4300 цифр) — оба варианта роняли
    # ValueError ДО аутентификации (review-01 Critical, пир-сессия 2026-08-11-25).
    if len(ts_raw) > 20:
        return web.Response(text="Forbidden", status=403)
    try:
        ts = int(ts_raw)
    except ValueError:
        return web.Response(text="Forbidden", status=403)
    if ts < 0:
        return web.Response(text="Forbidden", status=403)
    now = int(time.time())
    drift = abs(now - ts)
    if drift > _ONBOARDING_REPLAY_WINDOW:
        logger.warning("[OnboardingFacts] timestamp rejected: drift=%ss", drift)
        return web.Response(text="Forbidden", status=403)

    canonical = f"GET\n/internal/onboarding-facts\nuser_id={account_id}\n{ts_raw}"
    provided_sig = request.headers.get('X-Onboarding-Signature', '')
    valid = False
    for key in (secret, os.getenv('GATEWAY_ONBOARDING_READ_SECRET_PREVIOUS', '')):
        if not key:
            continue
        expected = "sha256=" + hmac.new(key.encode(), canonical.encode(), hashlib.sha256).hexdigest()
        if hmac.compare_digest(provided_sig, expected):
            valid = True
            break
    if not valid:
        logger.warning("[OnboardingFacts] invalid HMAC signature")
        return web.Response(text="Forbidden", status=403)

    for sig, expires in list(_ONBOARDING_REPLAY_CACHE.items()):
        if expires < now:
            _ONBOARDING_REPLAY_CACHE.pop(sig, None)
    if provided_sig in _ONBOARDING_REPLAY_CACHE:
        logger.warning("[OnboardingFacts] replayed signature rejected")
        return web.Response(text="Forbidden", status=403)
    _ONBOARDING_REPLAY_CACHE[provided_sig] = now + _ONBOARDING_REPLAY_WINDOW

    from db.queries.onboarding_facts import CONTRACT_VERSION, collect_onboarding_facts
    facts = await collect_onboarding_facts(account_id)
    return web.Response(
        text=json.dumps({
            "contract_version": CONTRACT_VERSION,
            "user_id": account_id,
            "facts": facts,
        }),
        content_type="application/json",
    )


async def internal_notify_handler(request: web.Request) -> web.Response:
    """WP-5 Ф12: внутреннее уведомление от gateway-mcp о начале индексации форкнутого репо.

    POST /internal/notify
    Headers: X-Notify-Signature: sha256=<hmac>
    Body JSON: {type, telegram_id, repo_name, user_id}
    """
    import os
    import hashlib
    import hmac
    import json

    secret = os.getenv('INTERNAL_NOTIFY_SECRET', '')
    if not secret:
        logger.warning("[InternalNotify] INTERNAL_NOTIFY_SECRET not configured")
        return web.Response(text="Service unavailable", status=503)

    raw_body = await request.read()

    # HMAC-SHA256 verification
    provided_sig = request.headers.get('X-Notify-Signature', '')
    expected_mac = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    expected_sig = f"sha256={expected_mac}"
    if not hmac.compare_digest(provided_sig, expected_sig):
        logger.warning("[InternalNotify] Invalid HMAC signature")
        return web.Response(text="Forbidden", status=403)

    try:
        body = json.loads(raw_body)
    except Exception:
        return web.Response(text="Bad request", status=400)

    notify_type = body.get('type')
    telegram_id = body.get('telegram_id')
    repo_name = body.get('repo_name', '')

    if notify_type == 'ops_alert':
        from core.reindex_alert import route_reindex_alert

        outcome, status = await route_reindex_alert(body)
        return web.json_response(outcome, status=status)

    if notify_type == 'installation_orphaned':
        import asyncio as _asyncio
        import html as _html
        from core.ops_alert_dedup import mark_alert_sent, release_reservation, reserve_installation_orphaned
        ops_chat_id = os.getenv('OPS_ALERT_CHAT_ID', '')
        if not ops_chat_id:
            logger.warning("[InternalNotify] installation_orphaned получен, но OPS_ALERT_CHAT_ID не задан: %s", body)
            return web.Response(text=json.dumps({"ok": False, "reason": "ops_chat_not_configured"}), content_type="application/json", status=503)
        if not _bot_instance:
            logger.warning("[InternalNotify] Bot instance not ready")
            return web.Response(text=json.dumps({"ok": False, "reason": "bot_not_ready"}), content_type="application/json", status=503)
        accepted, reservation, token = await reserve_installation_orphaned(body)
        if not accepted:
            logger.info("[InternalNotify] installation_orphaned deduped key=%s", reservation)
            return web.Response(text=json.dumps({"ok": True, "deduped": True}), content_type="application/json")
        installation_id = _html.escape(str(body.get('installation_id', '?')))
        github_user_id = _html.escape(str(body.get('github_user_id', '?')))
        action_text = {
            'added': 'добавление репозитория',
            'removed': 'удаление репозитория',
            'deleted': 'удаление установки',
            'suspend': 'приостановка установки',
            'unsuspend': 'возобновление установки',
        }.get(body.get('action'), 'изменение установки')
        try:
            await _bot_instance.send_message(
                chat_id=int(ops_chat_id),
                text=(
                    f"⚠️ <b>GitHub-установка не сопоставлена</b>: установка <code>{installation_id}</code> "
                    f"не связана ни с одним пользователем (github_user_id=<code>{github_user_id}</code>).\n"
                    f"Событие: {action_text}. Запись в knowledge.orphaned_installation_events ждёт разбора."
                ),
                parse_mode="HTML",
            )
            mark_alert_sent(reservation, token)
            logger.info("[InternalNotify] installation_orphaned installation_id=%s sent", installation_id)
            return web.Response(text=json.dumps({"ok": True}), content_type="application/json")
        except _asyncio.CancelledError:
            release_reservation(reservation, token)
            raise
        except Exception as e:
            release_reservation(reservation, token)
            logger.exception("[InternalNotify] Error sending installation_orphaned: %s", e)
            return web.Response(text=json.dumps({"ok": False, "error": str(e)}), content_type="application/json", status=500)

    if notify_type != 'repo_indexing_started' or not telegram_id:
        logger.warning("[InternalNotify] Unknown type or missing telegram_id: %s", body)
        return web.Response(text=json.dumps({"ok": False, "reason": "unknown_type"}), content_type="application/json")

    if not _bot_instance:
        logger.warning("[InternalNotify] Bot instance not ready")
        return web.Response(text=json.dumps({"ok": False, "reason": "bot_not_ready"}), content_type="application/json", status=503)

    try:
        from db.queries.notifications import send_idempotent

        idempotency_key = f"repo_indexing:{telegram_id}:{repo_name}"
        text = (
            f"🔄 <b>Репо {repo_name}</b> добавлен и начал индексироваться.\n"
            f"Через несколько минут его содержимое будет доступно в поиске."
        )

        async def _send():
            await _bot_instance.send_message(chat_id=telegram_id, text=text, parse_mode="HTML")

        sent = await send_idempotent(
            chat_id=telegram_id,
            notification_type="repo_indexing_started",
            idempotency_key=idempotency_key,
            send_fn=_send,
        )
        logger.info("[InternalNotify] repo=%s telegram_id=%s sent=%s", repo_name, telegram_id, sent)
        return web.Response(text=json.dumps({"ok": True, "sent": sent}), content_type="application/json")

    except Exception as e:
        logger.exception("[InternalNotify] Error sending notification: %s", e)
        return web.Response(text=json.dumps({"ok": False, "error": str(e)}), content_type="application/json", status=500)


def _make_app_setup_state(chat_id: int) -> Optional[str]:
    """Signed `state` for the GitHub install page (clients.github_app, install-state context).

    None when no signing secret is configured: the flow is refused, never run unsigned.
    """
    from clients.github_app import INSTALL_STATE_CONTEXT, sign_chat_token
    return sign_chat_token(chat_id, INSTALL_STATE_CONTEXT)


def _verify_app_setup_state(state: str) -> Optional[int]:
    """Chat id a valid, unexpired install `state` was signed for, else None."""
    from clients.github_app import (
        INSTALL_STATE_CONTEXT, INSTALL_STATE_MAX_AGE_SECONDS, verify_chat_token,
    )
    return verify_chat_token(state, INSTALL_STATE_CONTEXT, INSTALL_STATE_MAX_AGE_SECONDS)


_SETUP_LINK_REJECTED_HTML = """<!DOCTYPE html>
<html><head><title>Ссылка устарела</title><meta charset="utf-8"></head>
<body style="font-family: sans-serif; max-width: 600px; margin: 50px auto;">
<h1>Ссылка устарела</h1>
<p>Эта ссылка на подключение больше не работает.</p>
<p>Вернитесь в бот и нажмите кнопку подключения ещё раз (команда /connect_guide или /github) - бот пришлёт новую ссылку.</p>
</body></html>"""


_INSTALLATION_BOUND_ELSEWHERE_HTML = """<!DOCTYPE html>
<html><head><title>Установка уже привязана</title><meta charset="utf-8"></head>
<body style="font-family: sans-serif; max-width: 600px; margin: 50px auto;">
<h1>Эта установка уже привязана к другому аккаунту</h1>
<p>Бот не меняет владельца установки GitHub App. Если это ваша установка и вы сменили аккаунт Telegram, напишите администратору.</p>
</body></html>"""


INSTALL_CLOCK_SKEW_SECONDS = 120
_INSTALL_MAX_ATTEMPTS = 10
_INSTALL_ATTEMPT_WINDOW_SEC = 600.0


def _make_install_attempt_limiter():
    from core.attempt_limiter import FailureLimiter

    return FailureLimiter(_INSTALL_MAX_ATTEMPTS, _INSTALL_ATTEMPT_WINDOW_SEC)


# WP-262 F3b: callback/confirm attempts are counted per chat when the request carries a
# valid signed state/token (guessing installation ids with one's own state is capped), and
# per client address only when it does not - so unsigned junk, even from a shared proxy
# address, never locks out people who arrive with a valid link.
_install_attempts = _make_install_attempt_limiter()

_INSTALL_TOO_MANY_HTML = """<!DOCTYPE html>
<html><head><title>Слишком много попыток</title><meta charset="utf-8"></head>
<body style="font-family: sans-serif; max-width: 600px; margin: 50px auto;">
<h1>Слишком много попыток подключения</h1>
<p>Подождите 10 минут и начните заново по кнопке из бота (/connect_guide).</p>
</body></html>"""

_INSTALL_ACCOUNT_UNKNOWN_HTML = """<!DOCTYPE html>
<html><head><title>Не удалось показать аккаунт</title><meta charset="utf-8"></head>
<body style="font-family: sans-serif; max-width: 600px; margin: 50px auto;">
<h1>Не удалось показать, к какому аккаунту Telegram привяжется установка</h1>
<p>Без этого бот подключение не подтверждает. Попробуйте ещё раз через пару минут по кнопке из бота.</p>
</body></html>"""


def _install_attempt_blocked(request: web.Request, chat_id: Optional[int]) -> bool:
    """True if over the limit; otherwise record this attempt. Refused attempts are not
    recorded, so the window ends 10 minutes after the last allowed attempt."""
    key = f"chat:{chat_id}" if chat_id is not None else f"addr:{_client_address(request)}"
    if _install_attempts.blocked(key):
        return True
    _install_attempts.record(key)
    return False

_INSTALLATION_UNVERIFIED_HTML = """<!DOCTYPE html>
<html><head><title>Установка не проверена</title><meta charset="utf-8"></head>
<body style="font-family: sans-serif; max-width: 600px; margin: 50px auto;">
<h1>Не удалось проверить установку</h1>
<p>GitHub не ответил, когда создана эта установка. Попробуйте ещё раз через пару минут по кнопке из бота.</p>
</body></html>"""

_INSTALLATION_OLDER_THAN_FLOW_HTML = """<!DOCTYPE html>
<html><head><title>Установка создана раньше</title><meta charset="utf-8"></head>
<body style="font-family: sans-serif; max-width: 600px; margin: 50px auto;">
<h1>Эта установка создана раньше, чем вы начали подключение</h1>
<p>Бот привязывает только установку, сделанную по свежей ссылке. Удалите приложение в настройках GitHub
(Settings → Applications → Installed GitHub Apps) и установите его заново по кнопке из бота (/connect_guide).</p>
</body></html>"""


async def github_app_setup_handler(request: web.Request) -> web.Response:
    """GET /auth/github_app/setup?link=<signed token>

    Starts the install flow for the chat the bot signed the link for
    (clients.github_app.setup_link), then redirects to the GitHub install page
    with a signed `state`. A bare telegram_user_id is not accepted any more:
    it let anyone bind their own installation to another person (WP-262 F3b).

    Requires GITHUB_APP_SLUG and a signing secret
    (GITHUB_APP_WEBHOOK_SECRET or INTERNAL_NOTIFY_SECRET).
    """
    from clients.github_app import (
        SETUP_LINK_CONTEXT, SETUP_LINK_MAX_AGE_SECONDS,
        app_identity_status, is_app_enabled, verify_chat_token,
    )
    link = request.query.get("link", "").strip()
    chat_id = verify_chat_token(link, SETUP_LINK_CONTEXT, SETUP_LINK_MAX_AGE_SECONDS) if link else None
    if chat_id is None:
        logger.warning(
            "[GitHubApp] gate=setup_link_rejected has_link=%s legacy_telegram_user_id=%s",
            bool(link), "telegram_user_id" in request.query,
        )
        return web.Response(text=_SETUP_LINK_REJECTED_HTML, content_type="text/html", status=400)

    if not is_app_enabled():
        return web.Response(
            text="GitHub App ещё не включён платформой (GITHUB_APP_ENABLED)",
            status=503,
        )
    if app_identity_status() is False:
        logger.warning(
            "[GitHubApp] gate=entry_point_blocked point=github_app_setup_handler reason=identity_check_failed"
        )
        return web.Response(
            text="GitHub App настроен неверно — обратитесь к администратору",
            status=503,
        )

    app_slug = os.getenv("GITHUB_APP_SLUG", "").strip()
    if not app_slug:
        return web.Response(
            text="GITHUB_APP_SLUG не установлен (платформа ещё не зарегистрировала App)",
            status=500,
        )
    state = _make_app_setup_state(chat_id)
    install_url = f"https://github.com/apps/{app_slug}/installations/new?state={state}"
    logger.info("[GitHubApp] redirect chat_id=%d to install_url", chat_id)
    raise web.HTTPFound(install_url)


async def github_app_callback_handler(request: web.Request) -> web.Response:
    """GET /auth/github_app/callback?installation_id=Y&setup_action=install&state=<token>

    GitHub вызывает после успешной установки App. Сохраняет (chat_id, installation_id, repo).
    """
    installation_id_str = request.query.get("installation_id", "").strip()
    setup_action = request.query.get("setup_action", "").strip()
    state = request.query.get("state", "").strip()

    if not installation_id_str or not installation_id_str.isdigit():
        return web.Response(
            text="<h1>Ошибка</h1><p>Нет installation_id в callback</p>",
            content_type="text/html", status=400,
        )
    installation_id = int(installation_id_str)
    chat_id = _verify_app_setup_state(state) if state else None
    if _install_attempt_blocked(request, chat_id):
        logger.warning(
            "[GitHubApp] gate=callback_blocked installation_id=%d chat_id=%s reason=too_many_attempts",
            installation_id, chat_id,
        )
        return web.Response(text=_INSTALL_TOO_MANY_HTML, content_type="text/html", status=429)

    # Graceful fallback: state протух или невалиден, но installation_id есть в БД —
    # значит установка уже была успешно сохранена ранее. Показать success вместо ошибки.
    if not chat_id:
        from db.queries.github_app import find_user_by_installation_id
        existing = await find_user_by_installation_id(installation_id)
        if existing and existing.get("chat_id"):
            logger.info(
                "[GitHubApp] callback with stale state but installation_id=%d already mapped to chat_id=%s — graceful success",
                installation_id, existing["chat_id"],
            )
            return web.Response(
                text=f"""<!DOCTYPE html>
<html><head><title>Уже установлен</title><meta charset="utf-8"></head>
<body style="font-family: sans-serif; max-width: 600px; margin: 50px auto;">
<h1>✅ App уже установлен</h1>
<p>Установка для этого репозитория уже зарегистрирована в системе ранее.</p>
<p>Можно закрыть это окно и вернуться в Telegram или Claude Code.</p>
<p><small>Installation ID: <code>{installation_id}</code></small></p>
</body></html>""",
                content_type="text/html",
            )
        return web.Response(
            text="""<!DOCTYPE html>
<html><head><title>Сессия истекла</title><meta charset="utf-8"></head>
<body style="font-family: sans-serif; max-width: 600px; margin: 50px auto;">
<h1>⏱ Сессия установки истекла</h1>
<p>С момента запуска установки прошло больше 2 часов, ссылка стала невалидной.</p>
<p>Не страшно — запусти установку заново:</p>
<ul>
<li>В Telegram: <code>/connect_guide</code> в боте</li>
<li>В Claude Code: <code>/connect-guide</code></li>
</ul>
</body></html>""",
            content_type="text/html", status=400,
        )

    # WP-406: проверить, что installation_id принадлежит настроенному в env App,
    # ДО любого обращения к нему через GitHub API. Только для fresh-install пути —
    # graceful fallback выше (stale state, уже сохранённая установка) не зависит
    # от сети и не проходит через эту проверку.
    from clients.github_app import verify_installation_belongs_to_app
    if not await verify_installation_belongs_to_app(installation_id):
        logger.warning(
            "[GitHubApp] gate=callback_blocked installation_id=%d chat_id=%d reason=ownership_check_failed",
            installation_id, chat_id,
        )
        return web.Response(
            text="""<!DOCTYPE html>
<html><head><title>Установка отклонена</title><meta charset="utf-8"></head>
<body style="font-family: sans-serif; max-width: 600px; margin: 50px auto;">
<h1>⚠️ Установка не подтверждена</h1>
<p>Не удалось подтвердить, что это приложение принадлежит платформе. Попробуй ещё раз через
пару минут — если проблема повторится, напиши администратору.</p>
</body></html>""",
            content_type="text/html", status=503,
        )

    from db.queries.github_app import find_user_by_installation_id
    existing_for_installation = await find_user_by_installation_id(installation_id)
    refusal = _refuse_if_bound_elsewhere(existing_for_installation, installation_id, chat_id)
    if refusal is not None:
        return refusal
    if (existing_for_installation or {}).get("chat_id") == chat_id:
        # Already this person's installation (e.g. GitHub "Configure" added a repo): nothing to confirm.
        return await _bind_installation(chat_id, installation_id, existing_for_installation)

    # WP-262 F3b: an installation bound to nobody. Two more checks before it is bound:
    # 1) it was created after this flow started - old orphans (left by "Ory login
    #    required") cannot be claimed by guessing installation ids;
    # 2) the person in the browser confirms the Telegram account it will be bound to -
    #    someone who installed through another person's forwarded link sees whose it is.
    from clients.github_app import chat_token_issued_at, get_installation_facts
    facts = await get_installation_facts(installation_id)
    started_at = chat_token_issued_at(state)
    if facts is None or started_at is None:
        logger.warning(
            "[GitHubApp] gate=callback_blocked installation_id=%d chat_id=%d reason=installation_facts_unknown",
            installation_id, chat_id,
        )
        return web.Response(text=_INSTALLATION_UNVERIFIED_HTML, content_type="text/html", status=503)
    if facts.created_at < started_at - INSTALL_CLOCK_SKEW_SECONDS:
        logger.warning(
            "[GitHubApp] gate=callback_blocked installation_id=%d chat_id=%d reason=installation_older_than_flow",
            installation_id, chat_id,
        )
        return web.Response(text=_INSTALLATION_OLDER_THAN_FLOW_HTML, content_type="text/html", status=409)

    chat = await _telegram_account(chat_id)
    if chat is None:
        return web.Response(text=_INSTALL_ACCOUNT_UNKNOWN_HTML, content_type="text/html", status=503)
    logger.info(
        "[GitHubApp] confirm_requested installation_id=%d chat_id=%d", installation_id, chat_id,
    )
    return web.Response(
        text=_install_confirm_page(chat, installation_id, facts.account_login),
        content_type="text/html",
    )


async def github_app_confirm_handler(request: web.Request) -> web.Response:
    """POST /auth/github_app/confirm (form: installation_id, token)

    The person pressed "Bind" on the confirmation page. The token is signed for
    exactly this chat and installation (WP-262 F3b) and lives 30 minutes.
    """
    from clients.github_app import INSTALL_CONFIRM_MAX_AGE_SECONDS, verify_chat_token
    form = await request.post()
    installation_id_str = str(form.get("installation_id", "")).strip()
    token = str(form.get("token", "")).strip()
    if not (installation_id_str.isascii() and installation_id_str.isdigit()):
        return web.Response(text=_SETUP_LINK_REJECTED_HTML, content_type="text/html", status=400)
    installation_id = int(installation_id_str)
    chat_id = verify_chat_token(token, _install_confirm_context(installation_id), INSTALL_CONFIRM_MAX_AGE_SECONDS)
    if _install_attempt_blocked(request, chat_id):
        logger.warning("[GitHubApp] gate=confirm_rejected installation_id=%d reason=too_many_attempts", installation_id)
        return web.Response(text=_INSTALL_TOO_MANY_HTML, content_type="text/html", status=429)
    if chat_id is None:
        logger.warning("[GitHubApp] gate=confirm_rejected installation_id=%d", installation_id)
        return web.Response(text=_SETUP_LINK_REJECTED_HTML, content_type="text/html", status=400)
    from clients.github_app import verify_installation_belongs_to_app
    if not await verify_installation_belongs_to_app(installation_id):
        logger.warning(
            "[GitHubApp] gate=confirm_rejected installation_id=%d chat_id=%d reason=ownership_check_failed",
            installation_id, chat_id,
        )
        return web.Response(text=_INSTALLATION_UNVERIFIED_HTML, content_type="text/html", status=503)

    from db.queries.github_app import find_user_by_installation_id
    existing_for_installation = await find_user_by_installation_id(installation_id)
    refusal = _refuse_if_bound_elsewhere(existing_for_installation, installation_id, chat_id)
    if refusal is not None:
        return refusal
    logger.info("[GitHubApp] confirmed installation_id=%d chat_id=%d", installation_id, chat_id)
    return await _bind_installation(chat_id, installation_id, existing_for_installation)


def _refuse_if_bound_elsewhere(existing: Optional[dict], installation_id: int, chat_id: int) -> Optional[web.Response]:
    """A valid state proves who started the flow, not who owns installation_id
    (sequential, enumerable): never move an installation bound to another person."""
    bound_chat_id = (existing or {}).get("chat_id")
    if bound_chat_id is None or bound_chat_id == chat_id:
        return None
    logger.warning(
        "[GitHubApp] gate=callback_blocked installation_id=%d chat_id=%d reason=bound_to_other_chat",
        installation_id, chat_id,
    )
    return web.Response(text=_INSTALLATION_BOUND_ELSEWHERE_HTML, content_type="text/html", status=409)


def _install_confirm_context(installation_id: int) -> str:
    return f"install-confirm.{installation_id}."


async def _telegram_account(chat_id: int):
    """The Telegram chat the installation would be bound to, or None if it cannot be shown."""
    if _bot_instance is None:
        return None
    try:
        return await _bot_instance.get_chat(chat_id)
    except Exception as e:
        logger.warning("[GitHubApp] confirm page: get_chat failed chat_id=%d: %s", chat_id, e)
        return None


def _install_confirm_page(chat, installation_id: int, github_login: str) -> str:
    """Username, display name and Telegram number shown as separate fields, so a display
    name made to look like someone else's username does not pass for it."""
    import html
    from clients.github_app import sign_chat_token
    token = sign_chat_token(chat.id, _install_confirm_context(installation_id))
    name = " ".join(part for part in (chat.first_name, chat.last_name) if part)
    rows = [
        ("Ник в Telegram", f"@{chat.username}" if chat.username else "нет"),
        ("Имя в Telegram", name or "не указано"),
        ("Номер аккаунта Telegram", str(chat.id)),
    ]
    if github_login:
        rows.append(("Аккаунт GitHub с установкой", github_login))
    table = "\n".join(
        f"<tr><td>{html.escape(label)}</td><td><b>{html.escape(value)}</b></td></tr>" for label, value in rows
    )
    return f"""<!DOCTYPE html>
<html><head><title>Подтвердите подключение</title><meta charset="utf-8"></head>
<body style="font-family: sans-serif; max-width: 600px; margin: 50px auto;">
<h1>Подтвердите подключение</h1>
<p>Установка приложения будет привязана к этому аккаунту Telegram, и бот сможет писать в выбранный репозиторий от его имени:</p>
<table cellpadding="6">
{table}
</table>
<form method="post" action="/auth/github_app/confirm">
<input type="hidden" name="installation_id" value="{installation_id}">
<input type="hidden" name="token" value="{html.escape(token or '')}">
<button type="submit" style="font-size: 1.1em; padding: 10px 20px;">Да, это мой аккаунт - привязать</button>
</form>
<p style="margin-top: 24px;"><b>Если это не ваш аккаунт Telegram</b> - ничего не нажимайте: вас, вероятно, попросили установить приложение по чужой ссылке.
Удалите приложение в настройках GitHub (Settings → Applications) и подключайтесь только по кнопке из своего чата с ботом.</p>
</body></html>"""


async def _bind_installation(chat_id: int, installation_id: int, existing_for_installation: Optional[dict]) -> web.Response:
    """Bind a checked installation to the chat: pick the repo, keep it private, save, notify."""
    # Получить репо через App API (нужны installation_token + list repos)
    from clients import github_app as gha
    repos = await gha.get_installation_repos(installation_id)

    # WP-406 Ф22 (peer-сессия 2026-09-10-08, раунд 3): не перезаписывать
    # безусловно repos[0] — если этот callback сработал повторно для УЖЕ
    # привязанной установки (например, GitHub Configure добавил репозиторий
    # для заметок к installation, обслуживающей ещё и Персональное
    # руководство, WP-301), нельзя молча сменить guide-репо на первый
    # попавшийся из selection. repos[0] используется только при первой
    # привязке или если прежний репозиторий выпал из selection.
    current_repo = (existing_for_installation or {}).get("app_repo_full_name")
    repo_by_name = {r.get("full_name", ""): r for r in repos}

    if current_repo and current_repo in repo_by_name:
        selected_repo = repo_by_name[current_repo]
    else:
        selected_repo = repos[0] if repos else None
    repo_full_name = selected_repo.get("full_name", "") if selected_repo else ""

    if not repo_full_name:
        logger.warning(
            "[GitHubApp] callback: no repos for installation_id=%d (chat_id=%d)",
            installation_id, chat_id,
        )

    # github_username: попробуем получить через API
    github_username = ""
    if repo_full_name and "/" in repo_full_name:
        github_username = repo_full_name.split("/", 1)[0]

    # WP-527: пользователь создаёт репо вручную через install-flow GitHub —
    # приватность по умолчанию не гарантирована (6 из 11 проверенных
    # personal-guide-репо оказались публичными). Проверяем и принудительно
    # включаем приватность; если App не имеет прав (Administration: write) —
    # честно предупреждаем пользователя вместо тихого "всё готово".
    privacy_note = ""
    if repo_full_name and selected_repo.get("private") is False:
        made_private = await gha.set_repo_private(installation_id, repo_full_name)
        if made_private:
            logger.info("[GitHubApp] repo %s was public, switched to private", repo_full_name)
        else:
            logger.warning(
                "[GitHubApp] repo %s is public, could not enforce private "
                "(check App permission Administration:write)",
                repo_full_name,
            )
            privacy_note = (
                f"\n\n⚠️ Репозиторий сейчас публичный, бот не смог переключить его "
                f"автоматически. Сделай это вручную: github.com/{repo_full_name}/settings "
                f"→ Danger Zone → Change visibility → Private."
            )

    from db.queries.github_app import save_app_installation
    ok, status = await save_app_installation(chat_id, installation_id, repo_full_name, github_username)
    if not ok:
        if status == "bound_to_other_chat":
            return web.Response(text=_INSTALLATION_BOUND_ELSEWHERE_HTML, content_type="text/html", status=409)
        if status == "ory_login_required":
            return web.Response(
                text="""<!DOCTYPE html>
<html><head><title>Нужен Ory-логин</title><meta charset="utf-8"></head>
<body style="font-family: sans-serif; max-width: 600px; margin: 50px auto;">
<h1>⚠️ Сначала логин Ory</h1>
<p>App установлен на GitHub, но платформа ещё не знает, кто ты —
нужно завершить onboarding в боте.</p>
<p>1. Открой бот в Telegram</p>
<p>2. Нажми /start (если не делал) или /github</p>
<p>3. Удали приложение в настройках GitHub (Settings → Applications → Installed GitHub Apps)</p>
<p>4. Нажми /connect_guide в боте ещё раз и установи приложение заново по новой кнопке</p>
<p><small>Installation ID: {installation_id}. Бот привязывает только установку, сделанную по свежей ссылке.</small></p>
</body></html>""".replace("{installation_id}", str(installation_id)),
                content_type="text/html", status=409,
            )
        return web.Response(
            text=f"<h1>Ошибка сохранения</h1><p>Статус: {status}. Попробуйте ещё раз или напишите в поддержку.</p>",
            content_type="text/html", status=500,
        )

    # Уведомление в бот
    if _bot_instance:
        try:
            await _bot_instance.send_message(
                chat_id,
                f"✅ <b>GitHub App установлен</b>\n\n"
                f"Репо: <code>{repo_full_name or 'не определён'}</code>\n"
                f"Installation ID: <code>{installation_id}</code>\n\n"
                f"Теперь Портной может писать assignments в твой репо, "
                f"а твои push в <code>workbook/</code> автоматически обновляют ЦД."
                f"{privacy_note}",
                parse_mode="HTML",
            )
        except Exception as e:
            logger.warning("[GitHubApp] notify bot failed: %s", e)

    privacy_note_html = (
        f'<p style="background:#fff3cd;padding:12px;border-radius:6px;">'
        f'⚠️ Репозиторий сейчас публичный, бот не смог переключить его автоматически. '
        f'Сделай это вручную: <a href="https://github.com/{repo_full_name}/settings" '
        f'target="_blank">настройки репозитория</a> → Danger Zone → Change visibility → Private.</p>'
        if privacy_note else ""
    )
    return web.Response(
        text=f"""<!DOCTYPE html>
<html><head><title>Установка завершена</title><meta charset="utf-8"></head>
<body style="font-family: sans-serif; max-width: 600px; margin: 50px auto;">
<h1>✅ App установлен</h1>
<p>Репозиторий: <code>{repo_full_name or '(не определён)'}</code></p>
<p>Installation ID: <code>{installation_id}</code></p>
{privacy_note_html}
<p>Можно закрыть это окно и вернуться в Telegram.</p>
</body></html>""",
        content_type="text/html",
    )


async def chatwoot_webhook_handler(request: web.Request) -> web.Response:
    """Получает события от Chatwoot и пересылает ответы агентов пользователям TG.

    WP-341 Этап 2 (DP.SC.150).
    """
    body = await request.read()

    from clients.chatwoot import fetch_public_agent_reply, verify_signature
    sig = request.headers.get("X-Chatwoot-Signature", "")
    timestamp = request.headers.get("X-Chatwoot-Timestamp", "")
    # A signature we cannot verify (no shared secret, or a mismatch) is not trusted
    # and not fatal either: such requests take the same read-back path as unsigned ones.
    signed = bool(sig) and verify_signature(body, sig, timestamp)

    try:
        payload = json.loads(body)
    except Exception:
        return web.Response(status=400, text="bad json")

    event = payload.get("event")
    message_type = payload.get("message_type")
    conv_id = (payload.get("conversation") or {}).get("id") or payload.get("conversation_id")
    logger.info("[Chatwoot webhook] event=%r message_type=%r conv_id=%r keys=%s",
                event, message_type, conv_id, list(payload.keys()))

    if event != "message_created":
        return web.Response(text="ok")

    # message_type 1 = outgoing (agent → customer); also accept string "outgoing"
    if message_type not in (1, "outgoing"):
        return web.Response(text="ok")

    # Chatwoot marks internal notes as outgoing too. Forward only messages
    # explicitly marked public; a missing or malformed flag stays private.
    if payload.get("private") is not False:
        return web.Response(text="ok")

    sender = payload.get("sender")
    if not isinstance(sender, dict) or sender.get("type") != "user":
        logger.warning("[Chatwoot webhook] public reply without agent sender; skipped")
        return web.Response(text="ok")

    content = payload.get("content", "").strip()
    if not content:
        return web.Response(text="ok")

    if not conv_id:
        return web.Response(text="ok")

    if not signed:
        # Unsigned or unverifiable: forward only the text Chatwoot itself returns
        # for this message id, so a forged request cannot inject content.
        message_id = payload.get("id")
        verified = (
            await fetch_public_agent_reply(conv_id, message_id)
            if isinstance(message_id, int) else None
        )
        if verified is None:
            logger.warning("[Chatwoot webhook] message not confirmed by Chatwoot conv=%r id=%r signature=%s",
                           conv_id, message_id, "unverifiable" if sig else "absent")
            return web.Response(status=401, text="unverified")
        content = verified

    try:
        from db.queries.helpdesk import get_chat_id_by_conversation
        chat_id = await get_chat_id_by_conversation(conv_id)
        if chat_id and _bot_instance:
            await _bot_instance.send_message(
                chat_id,
                f"🛟 *Агент поддержки:*\n\n{content}",
                parse_mode="Markdown",
            )
            logger.info("[Chatwoot webhook] forwarded conv=%s → chat_id=%s", conv_id, chat_id)
    except Exception as e:
        logger.error("[Chatwoot webhook] forward error: %s", e)

    return web.Response(text="ok")


# ── Discourse events → IWE event pipeline ──────────────────────────────────

_DISCOURSE_EVENT_MAP = {
    "post_created": "club_post_created",
    "topic_created": "club_topic_created",
    "user_created": "club_user_created",
    "like_created": "club_like_created",
    "badge_granted": "club_badge_granted",
    "trust_level_changed": "club_trust_promoted",
}


async def discourse_webhook_handler(request: web.Request) -> web.Response:
    """POST /webhook/discourse — события Discourse → IWE event pipeline.

    WP-327 Этап 23 (DP.SC.154 peer-session 2026-05-28-26).
    HMAC-SHA256 через X-Discourse-Event-Signature: sha256=<hmac> + DISCOURSE_WEBHOOK_SECRET.
    Если секрет не задан — пропускаем проверку (development mode).
    """
    import hashlib
    import hmac

    body = await request.read()

    secret = os.getenv("DISCOURSE_WEBHOOK_SECRET", "")
    if secret:
        sig_header = request.headers.get("X-Discourse-Event-Signature", "")
        expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig_header, expected):
            logger.warning("[DiscourseWebhook] invalid HMAC signature")
            return web.Response(status=403, text="unauthorized")

    try:
        payload = json.loads(body)
    except Exception:
        return web.Response(status=400, text="bad json")

    discourse_event = request.headers.get("X-Discourse-Event", "")
    iwe_event_type = _DISCOURSE_EVENT_MAP.get(discourse_event)

    if iwe_event_type is None:
        return web.Response(text="ok")  # неизвестное событие — тихо игнорируем

    # trust_level_changed: пропускаем downgrade
    if discourse_event == "trust_level_changed":
        changes = payload.get("previous_changes", {}).get("trust_level", [])
        if len(changes) != 2 or changes[0] >= changes[1]:
            return web.Response(text="ok")

    # Определяем username и event_id для идентификации
    user = payload.get("user") or payload.get("post", {}).get("user") or {}
    username = (
        payload.get("username")
        or user.get("username")
        or (payload.get("post") or {}).get("username")
        or (payload.get("topic") or {}).get("last_poster_username")
    )
    if not username:
        logger.info("[DiscourseWebhook] event=%s: no username in payload", discourse_event)
        return web.Response(text="ok")

    # event_id для идемпотентности
    post_id = (payload.get("post") or {}).get("id")
    topic_id = (payload.get("topic") or {}).get("id")
    user_id = (user or {}).get("id") or payload.get("user_id")
    badge_id = (payload.get("user_badge") or {}).get("badge_id")

    if discourse_event == "post_created" and post_id:
        external_id = f"discourse-post-created-{post_id}"
    elif discourse_event == "topic_created" and topic_id:
        external_id = f"discourse-topic-created-{topic_id}"
    elif discourse_event == "user_created" and user_id:
        external_id = f"discourse-user-created-{user_id}"
    elif discourse_event == "like_created" and post_id:
        external_id = f"discourse-like-created-{post_id}-{user_id}"
    elif discourse_event == "badge_granted" and badge_id and user_id:
        external_id = f"discourse-badge-granted-{user_id}-{badge_id}"
    elif discourse_event == "trust_level_changed" and user_id:
        changes = payload.get("previous_changes", {}).get("trust_level", [0, 0])
        external_id = f"discourse-trust-promoted-{user_id}-{changes[0]}-{changes[1]}"
    else:
        external_id = f"discourse-{discourse_event}-{username}"

    try:
        from db.queries.discourse import get_chat_id_by_discourse_username
        chat_id = await get_chat_id_by_discourse_username(username)
        if chat_id is None:
            logger.info("[DiscourseWebhook] event=%s username=%r: no account mapping", discourse_event, username)
            return web.Response(text="ok")

        from helpers.dual_write import resolve_ory_id_from_chat, post_event
        from datetime import datetime, timezone
        ory_id = await resolve_ory_id_from_chat(chat_id)
        if not ory_id:
            logger.info("[DiscourseWebhook] event=%s username=%r chat_id=%s: no ory_id", discourse_event, username, chat_id)
            return web.Response(text="ok")

        # Фильтрация PII: передаём только структурные идентификаторы (B7.3)
        safe_payload: dict = {}
        if discourse_event == "post_created":
            post = payload.get("post") or {}
            safe_payload = {"post_id": post.get("id"), "topic_id": post.get("topic_id"), "post_number": post.get("post_number")}
        elif discourse_event == "topic_created":
            topic = payload.get("topic") or {}
            safe_payload = {"topic_id": topic.get("id"), "category_id": topic.get("category_id")}
        elif discourse_event == "user_created":
            safe_payload = {"user_id": user_id, "username": username, "trust_level": (payload.get("user") or {}).get("trust_level")}
        elif discourse_event == "like_created":
            safe_payload = {"post_id": post_id, "user_id": user_id}
        elif discourse_event == "badge_granted":
            safe_payload = {"badge_id": badge_id, "user_id": user_id}
        elif discourse_event == "trust_level_changed":
            changes = payload.get("previous_changes", {}).get("trust_level", [0, 0])
            safe_payload = {"user_id": user_id, "from_level": changes[0], "to_level": changes[1]}

        await post_event(
            source="discourse",
            external_id=external_id,
            event_type=iwe_event_type,
            schema_version="v1",
            occurred_at=datetime.now(timezone.utc),
            account_id=ory_id,
            payload=safe_payload,
        )
        logger.info("[DiscourseWebhook] event=%s → %s external_id=%s ory_id=%s", discourse_event, iwe_event_type, external_id, ory_id)
    except Exception as e:
        logger.error("[DiscourseWebhook] event=%s error: %s", discourse_event, e)

    return web.Response(text="ok")


_typing_rate_limit: dict[str, float] = {}  # token → last_request_ts (WP-327 Phase 4)
_notes_rate_limit: dict[str, float] = {}  # account_id → last_request_ts (WP-384 notes shortcut)
_NOTES_MIN_INTERVAL_SEC = 5.0
_NOTES_MAX_CHARS = 4000
_NOTES_MAX_BAD_KEYS = 20
_NOTES_BAD_KEY_WINDOW_SEC = 600.0


def _make_notes_failure_limiter():
    from core.attempt_limiter import FailureLimiter

    return FailureLimiter(_NOTES_MAX_BAD_KEYS, _NOTES_BAD_KEY_WINDOW_SEC)


_notes_bad_keys = _make_notes_failure_limiter()  # client address → recent wrong keys


def _client_address(request: web.Request) -> str:
    """The address the platform proxy saw: the LAST X-Forwarded-For entry (the first can be forged by the client)."""
    forwarded = request.headers.get("X-Forwarded-For", "")
    last = forwarded.split(",")[-1].strip() if forwarded else ""
    return last or request.remote or "unknown"


def _notes_say(outcome) -> str:
    """Phrase Siri speaks back for a note outcome (core.fleeting_notes.NoteOutcome)."""
    from dataclasses import replace

    from core.fleeting_notes import NoteStatus, platform_reply

    # A spoken answer carries no link.
    spoken = platform_reply(replace(outcome, url=None))
    if spoken:
        return spoken
    if outcome.status is NoteStatus.SAVED:
        return "Записано."
    return {
        NoteStatus.NO_ACCESS: "Не записал: заметки доступны по подписке. Подробности в боте.",
        NoteStatus.NO_GITHUB: "Не записал: подключите гитхаб в боте.",
        NoteStatus.NO_REPO: "Не записал: выберите в боте репозиторий для заметок.",
        NoteStatus.RECONNECT: "Не записал: переподключите гитхаб в боте.",
        NoteStatus.FAILED: "Не получилось записать. Попробуйте ещё раз.",
    }[outcome.status]


def _notes_reply(ok: bool, say: str, status: int = 200, url: str | None = None) -> web.Response:
    return web.json_response({"ok": ok, "say": say, "url": url}, status=status)


async def notes_shortcut_handler(request: web.Request) -> web.Response:
    """POST /api/notes - a fleeting note from Siri / iOS Shortcuts (WP-384).

    Auth: X-IWE-Api-Key, the personal notes key from /siri_key (valid for notes only; the
    server keeps only its fingerprint). Wrong keys are counted per client address.
    Body JSON: {"text": "<note>", "request_id": "<optional, same for a resend of one note>"}.
    Response JSON: {"ok", "say", "url"}, where "say"
    is the phrase the shortcut speaks back. No chat
    message is sent: proactive messages go only through the notification layer.
    The note text is never logged.
    """
    import time

    from core.fleeting_notes import NoteSource, NoteStatus, save_fleeting_note
    from core.voice_access import voice_enabled_for
    from db.queries.iwe_extension import get_telegram_id_for_account, validate_notes_key

    address = _client_address(request)
    if _notes_bad_keys.blocked(address):
        return _notes_reply(False, "Слишком много неверных ключей. Подождите несколько минут.", status=429)

    token = request.headers.get("X-IWE-Api-Key", "").strip()
    account_id = await validate_notes_key(token) if token else None
    if not account_id:
        _notes_bad_keys.record(address)
        return _notes_reply(False, "Ключ не подошёл. Возьмите новый в боте.", status=401)

    now = time.monotonic()
    if now - _notes_rate_limit.get(account_id, 0.0) < _NOTES_MIN_INTERVAL_SEC:
        return _notes_reply(False, "Слишком часто. Подождите несколько секунд.", status=429)
    _notes_rate_limit[account_id] = now
    for stale in [k for k, v in _notes_rate_limit.items() if v < now - 3600]:
        _notes_rate_limit.pop(stale, None)

    try:
        body = await request.json()
    except Exception:
        return _notes_reply(False, "Не понял запрос.", status=400)
    text = str(body.get("text") or "").strip() if isinstance(body, dict) else ""
    if not text:
        return _notes_reply(False, "Не расслышал заметку. Повторите.", status=400)
    if len(text) > _NOTES_MAX_CHARS:
        return _notes_reply(False, "Заметка слишком длинная. Разбейте на части.", status=413)

    chat_id = await get_telegram_id_for_account(account_id)
    if not chat_id:
        return _notes_reply(False, "Аккаунт не привязан к боту.", status=404)
    if not voice_enabled_for(chat_id):
        return _notes_reply(False, "Заметки через Siri пока недоступны.", status=403)

    request_id = str(body.get("request_id") or "")
    if request_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id):
        return _notes_reply(False, "Не понял запрос.", status=400)
    outcome = await save_fleeting_note(chat_id, text, NoteSource.SIRI, request_id=request_id or None)
    return _notes_reply(outcome.status is NoteStatus.SAVED, _notes_say(outcome), url=outcome.url)


async def typing_delta_handler(request: web.Request) -> web.Response:
    """POST /api/typing_delta — Browser Extension heartbeat endpoint.

    Auth: X-IWE-Api-Key header (32-byte hex token из user_integrations).
    Rate limit: 1 req/30s per token.
    WP-327 Phase 4 (DP.SC.NNN).
    """
    import time
    from helpers.dual_write import post_event
    from db.queries.iwe_extension import validate_extension_token
    from datetime import timezone, datetime

    token = request.headers.get("X-IWE-Api-Key", "").strip()
    if not token:
        return web.Response(status=401, text="missing X-IWE-Api-Key")

    # Validate token first — don't write invalid tokens to rate-limit dict.
    account_id = await validate_extension_token(token)
    if not account_id:
        return web.Response(status=401, text="invalid token")

    # Rate limit: 1 req/30s per token (in-memory, resets on restart).
    # TTL cleanup: evict entries older than 1h to bound dict growth.
    now = time.monotonic()
    last = _typing_rate_limit.get(token, 0.0)
    if now - last < 30.0:
        return web.Response(status=429, text="rate limit: 1 req/30s")
    _typing_rate_limit[token] = now
    cutoff = now - 3600
    for k in [k for k, v in _typing_rate_limit.items() if v < cutoff]:
        _typing_rate_limit.pop(k, None)

    try:
        body = await request.json()
    except Exception:
        return web.Response(status=400, text="bad json")

    try:
        net_typed: int = int(body.get("net_typed", 0))
        paste_events: int = int(body.get("paste_events", 0))
        interface: str = str(body.get("interface", "claude_ai"))
        duration_ms: int = int(body.get("duration_ms", 30000))
    except (ValueError, TypeError):
        return web.Response(status=400, text="invalid field types")

    if net_typed <= 0:
        return web.Response(text="ok")

    channel_weight = 0.5  # keydown без paste = medium accuracy
    weighted = round(net_typed * channel_weight, 2)
    ts = datetime.now(timezone.utc)
    date_str = ts.date().isoformat()
    # external_id в миллисекундах — уникален для каждого heartbeat (rate limit 30s >> 1ms коллизия)
    external_id = f"extension-{account_id}-{int(ts.timestamp() * 1000)}"

    await post_event(
        source="aist-bot",
        external_id=external_id,
        event_type="user_typing_tracked",
        schema_version="v1",
        occurred_at=ts.replace(tzinfo=None),
        account_id=account_id,
        payload={
            "interface": interface,
            "date": date_str,
            "net_typed": net_typed,
            "paste_events": paste_events,
            "weighted_chars": weighted,
            "channel_weight": channel_weight,
            "duration_ms": duration_ms,
        },
    )
    logger.info("[typing_delta] account=%s net_typed=%d weighted=%.1f",
                account_id, net_typed, weighted)
    return web.Response(text="ok")


_TIER_INT_TO_STR = {0: "T1", 1: "T1", 2: "T2", 3: "T3", 4: "T4", 5: "T4"}


async def external_auth_exchange_handler(request: web.Request) -> web.Response:
    """WP-262: issuing external-client tokens is closed; clients sign in via the gateway.

    POST /internal/auth/exchange -> 410. introspect/refresh keep serving issued tokens.
    """
    logger.info("[ExternalAuth] exchange refused: issuing is closed")
    return web.json_response(
        {
            "error": "external client codes are closed",
            "hint": "connect through the gateway sign-in, see /connect in the bot",
        },
        status=410,
    )


async def external_auth_introspect_handler(request: web.Request) -> web.Response:
    """WP-411 Ф2: gateway-mcp → проверка access-токена, возврат account_id.

    POST /internal/auth/introspect
    Headers: X-Introspect-Secret: <secret>
    Body JSON: {"access_token": "ict_..."}
    Response: {"account_id": "uuid", "scope": "full", "tier": "T1".."T4"}
    Errors: 401 bad secret | 400 missing token | 404 token not found/revoked
    """
    from clients.external_auth import verify_introspect_secret, hash_token
    from db.queries.external_clients import lookup_client_token, touch_client_token

    provided = request.headers.get("X-Introspect-Secret", "")
    if not verify_introspect_secret(provided):
        logger.warning("[ExternalAuth] introspect: bad secret from %s", request.remote)
        return web.json_response({"error": "unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid json"}, status=400)

    token = body.get("access_token", "").strip()
    if not token:
        return web.json_response({"error": "access_token required"}, status=400)

    token_hash = hash_token(token)
    row = await lookup_client_token(token_hash)
    if row is None:
        return web.json_response({"error": "token not found"}, status=404)

    # fire-and-forget last_used update
    asyncio.ensure_future(touch_client_token(row["id"]))

    return web.json_response({
        "account_id": row["account_id"],
        "scope": row["scope"],
        "tier": row["computed_tier"],
    })


async def external_auth_refresh_handler(request: web.Request) -> web.Response:
    """WP-411 Ф4: refresh irt_ token → new ict_+irt_ pair with recomputed tier.

    POST /internal/auth/refresh
    Headers: X-Introspect-Secret: <secret>
    Body JSON: {"refresh_token": "irt_..."}
    Response: {"access_token": "ict_...", "refresh_token": "irt_..."}
    Errors: 401 bad secret | 400 missing token | 404 not found/revoked | 500 internal
    """
    from clients.external_auth import (
        verify_introspect_secret, hash_token,
        generate_access_token, generate_refresh_token,
    )
    from db.queries.external_clients import lookup_refresh_token, refresh_client_token
    from core.tier_detector import detect_ui_tier

    provided = request.headers.get("X-Introspect-Secret", "")
    if not verify_introspect_secret(provided):
        logger.warning("[ExternalAuth] refresh: bad secret from %s", request.remote)
        return web.json_response({"error": "unauthorized"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid json"}, status=400)

    rt_plain = body.get("refresh_token", "").strip()
    if not rt_plain:
        return web.json_response({"error": "refresh_token required"}, status=400)

    rt_hash = hash_token(rt_plain)
    old = await lookup_refresh_token(rt_hash)
    if old is None:
        return web.json_response({"error": "refresh token not found"}, status=404)

    chat_id = old.get("chat_id")
    if chat_id:
        try:
            tier_int = await detect_ui_tier(chat_id)
        except Exception:
            logger.warning("[ExternalAuth] refresh: detect_ui_tier failed for chat_id=%s", chat_id)
            tier_int = 1
        computed_tier = _TIER_INT_TO_STR.get(tier_int, "T1")
    else:
        computed_tier = "T1"
        logger.warning("[ExternalAuth] refresh: no chat_id on token %s, tier defaulting T1", old["id"])

    try:
        at_plain, at_hash = generate_access_token()
        new_rt_plain, new_rt_hash = generate_refresh_token()
    except RuntimeError as e:
        logger.error("[ExternalAuth] refresh: EXTERNAL_AUTH_KEY not configured: %s", e)
        return web.json_response({"error": "server misconfigured"}, status=500)

    ok = await refresh_client_token(
        old_refresh_hash=rt_hash,
        new_access_hash=at_hash,
        new_refresh_hash=new_rt_hash,
        computed_tier=computed_tier,
    )
    if not ok:
        return web.json_response({"error": "refresh token already revoked"}, status=404)

    logger.info("[ExternalAuth] refresh: re-issued token tier=%s for account %s", computed_tier, old["account_id"])
    return web.json_response({
        "access_token": at_plain,
        "refresh_token": new_rt_plain,
    })


def create_oauth_app(dp=None, bot=None) -> web.Application:
    """Создаёт aiohttp приложение для OAuth + опционально Telegram webhook.

    Args:
        dp: aiogram Dispatcher (если передан, добавляет webhook handler)
        bot: aiogram Bot instance
    """
    app = web.Application()

    # Webhook request logging (diagnose silent failures)
    @web.middleware
    async def webhook_logging_middleware(request: web.Request, handler):
        if request.path == "/telegram" and request.method == "POST":
            has_secret = "X-Telegram-Bot-Api-Secret-Token" in request.headers
            logger.info(f"[Webhook] POST /telegram (secret_header={'yes' if has_secret else 'NO'})")
        resp = await handler(request)
        if request.path == "/telegram" and request.method == "POST":
            logger.info(f"[Webhook] Response: {resp.status}")
        return resp

    app.middlewares.append(webhook_logging_middleware)

    app.router.add_get("/health", health_handler)
    app.router.add_get("/ready", readiness_handler)
    app.router.add_get("/auth/linear/callback", linear_callback_handler)
    app.router.add_get("/auth/twin/callback", twin_callback_handler)
    app.router.add_get("/auth/github/callback", github_callback_handler)
    app.router.add_get("/auth/google-calendar/callback", google_calendar_callback_handler)
    app.router.add_get("/auth/wakatime/callback", wakatime_callback_handler)
    app.router.add_get("/auth/ory/callback", ory_callback_handler)
    app.router.add_post("/api/template-update", template_update_handler)
    app.router.add_post("/webhook/workshop-payment", workshop_payment_handler)
    app.router.add_post("/webhook/yookassa", yookassa_webhook_handler)
    app.router.add_post("/webhook/github/workbook", github_workbook_webhook_handler)
    app.router.add_get("/auth/github_app/setup", github_app_setup_handler)  # WP-301 Ф7
    app.router.add_get("/auth/github_app/callback", github_app_callback_handler)  # WP-301 Ф7
    app.router.add_post("/auth/github_app/confirm", github_app_confirm_handler)  # WP-262 F3b
    app.router.add_post("/internal/notify", internal_notify_handler)  # WP-5 Ф12
    app.router.add_get("/internal/onboarding-facts", onboarding_facts_handler)  # WP-406 Ф33 §4
    app.router.add_post("/internal/remind", internal_remind_handler)  # WP-320 Ф2 DP.SC.134
    from core.nc_delivery import nc_deliver_handler
    app.router.add_post("/internal/nc/deliver", nc_deliver_handler)  # WP-568 Ф19 Э2.3
    app.router.add_post("/internal/auth/exchange", external_auth_exchange_handler)      # WP-411 Ф2
    app.router.add_post("/internal/auth/introspect", external_auth_introspect_handler)  # WP-411 Ф2
    app.router.add_post("/internal/auth/refresh", external_auth_refresh_handler)        # WP-411 Ф4
    app.router.add_post("/webhook/chatwoot", chatwoot_webhook_handler)   # WP-341 Этап 2
    app.router.add_post("/webhook/discourse", discourse_webhook_handler) # WP-327 Этап 23
    app.router.add_post("/api/typing_delta", typing_delta_handler)       # WP-327 Phase 4: Browser Extension heartbeat
    app.router.add_post("/api/notes", notes_shortcut_handler)  # WP-384: Siri / iOS Shortcuts notes

    # Webhook route (WP-44: polling → webhooks)
    if dp is not None and bot is not None:
        try:
            from aiogram.webhook.aiohttp_server import SimpleRequestHandler
            from config.settings import WEBHOOK_PATH, WEBHOOK_SECRET

            webhook_handler = SimpleRequestHandler(
                dispatcher=dp,
                bot=bot,
                secret_token=WEBHOOK_SECRET,
            )
            webhook_handler.register(app, path=WEBHOOK_PATH)
            logger.info(f"Webhook handler registered at {WEBHOOK_PATH}")
        except Exception as e:
            logger.error(f"❌ Failed to register webhook handler: {e}")

    return app


async def start_oauth_server():
    """Запускает OAuth сервер."""
    app = create_oauth_app()
    runner = web.AppRunner(app)
    await runner.setup()

    site = web.TCPSite(runner, "0.0.0.0", OAUTH_SERVER_PORT)  # nosec B104 (Railway container)
    await site.start()

    logger.info(f"OAuth server started on port {OAUTH_SERVER_PORT}")
    return runner


async def stop_oauth_server(runner: web.AppRunner):
    """Останавливает OAuth сервер."""
    await runner.cleanup()
    logger.info("OAuth server stopped")
