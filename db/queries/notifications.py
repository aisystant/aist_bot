from __future__ import annotations

"""
Универсальная идемпотентность доставки сообщений (WP-152).

WP-268 Phase 5 cutover: idempotency gate перенесён с notification_log (bot_data)
на learning.domain_event (UNIQUE source+external_id). Паттерн Log-before-send
теперь пишет синхронно напрямую в learning BD через insert_domain_event_direct().

Заменяет 6+ разрозненных guard-ов:
- reminders.sent
- marathon_content.notification_sent_at
- nudge_log
- conversion_events (milestone dedup)
- trial expiry (без guard → теперь с guard)
- feed digest (без guard → теперь с guard)

Формат idempotency_key: {type}:{chat_id}:{date}:{detail}
"""

import json
import logging
import uuid as _uuid_mod
from datetime import datetime, timezone
from typing import Optional, Callable, Awaitable

from db.connection import get_pool, get_learning_pool
from helpers.dual_write import resolve_ory_id_from_chat

logger = logging.getLogger(__name__)


async def ensure_notification_log():
    """Создать таблицу notification_log (idempotent)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute('''
            CREATE TABLE IF NOT EXISTS public.notification_log (
                id SERIAL PRIMARY KEY,
                chat_id BIGINT NOT NULL,
                notification_type TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                payload JSONB DEFAULT NULL,
                created_at TIMESTAMP DEFAULT NOW(),
                UNIQUE(idempotency_key)
            )
        ''')
        await conn.execute('''
            CREATE INDEX IF NOT EXISTS idx_notification_log_chat_type
            ON public.notification_log(chat_id, notification_type)
        ''')
        await conn.execute('''
            CREATE INDEX IF NOT EXISTS idx_notification_log_created
            ON public.notification_log(created_at)
        ''')


async def insert_domain_event_direct(
    source: str,
    external_id: str,
    event_type: str,
    schema_version: str,
    occurred_at: datetime,
    account_id: Optional[str],
    payload: dict,
) -> bool:
    """Синхронный INSERT в learning.domain_event (WP-268 Phase 5 cutover).

    Idempotency gate: UNIQUE(source, external_id) в domain_event.
    Заменяет async event-gateway path для notification_sent events.

    Returns True если новая запись, False если дубль (ON CONFLICT DO NOTHING).
    """
    if occurred_at.tzinfo is None:
        occurred_at = occurred_at.replace(tzinfo=timezone.utc)

    account_uuid = None
    if account_id:
        try:
            account_uuid = _uuid_mod.UUID(account_id)
        except (ValueError, AttributeError):
            pass

    lp = await get_learning_pool()
    async with lp.acquire() as conn:
        row = await conn.fetchrow(
            '''INSERT INTO public.domain_event
               (source, external_id, event_type, schema_version,
                occurred_at, account_id, payload)
               VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)
               ON CONFLICT (source, external_id) DO NOTHING
               RETURNING id''',
            source, external_id, event_type, schema_version,
            occurred_at, account_uuid,
            json.dumps(payload),
        )
    return row is not None


async def try_insert_notification(
    chat_id: int,
    notification_type: str,
    idempotency_key: str,
    payload: Optional[dict] = None,
    delivered_via: Optional[str] = None,
) -> bool:
    """Попытаться записать факт отправки уведомления.

    WP-268 Phase 5 cutover: пишет напрямую в learning.domain_event
    (синхронный INSERT через get_learning_pool()), не через notification_log.
    Idempotency gate: UNIQUE(source, external_id) в domain_event.
    external_id = f"notification-{idempotency_key}" — контракт с was_notification_sent().

    delivered_via — маркер транспортного пути (WP-418 Ф5): "notification_service"
    при доставке через Доставщик, None при прямой отправке.

    Returns:
        True если запись успешна (уведомление ещё не отправлялось).
        False если дубль (idempotency_key уже существует в domain_event).
    """
    ory = await resolve_ory_id_from_chat(chat_id)
    event_payload: dict = {
        "notification_type": notification_type,
        "idempotency_key": idempotency_key,
        "payload_keys": list(payload.keys()) if payload else [],
    }
    if delivered_via is not None:
        event_payload["delivered_via"] = delivered_via
    return await insert_domain_event_direct(
        source="aist-bot",
        external_id=f"notification-{idempotency_key}",
        event_type="notification_sent",
        schema_version="v1",
        occurred_at=datetime.utcnow(),
        account_id=ory,
        payload=event_payload,
    )


async def was_notification_sent(idempotency_key: str) -> bool:
    """Проверить, было ли уведомление уже отправлено.

    WP-269: чтение из learning.domain_event (notification_sent events).
    Idempotency через (source, external_id) UNIQUE: external_id = f"notification-{idempotency_key}".
    """
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT 1 FROM public.domain_event "
            "WHERE source = 'aist-bot' AND event_type = 'notification_sent' AND external_id = $1",
            f"notification-{idempotency_key}",
        )
        return row is not None


async def get_marathon_digest_route(key: str):
    """Read the route claimed under the legacy unique key and its completion."""
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            """SELECT event.account_id, event.payload->>'route' AS route,
                      event.payload->>'sender_id' AS sender_id,
                      EXISTS (
                          SELECT 1 FROM public.domain_event done
                           WHERE done.source='aist-bot'
                             AND done.external_id=$2
                      ) AS finished
                 FROM public.domain_event event
                WHERE event.source='aist-bot' AND event.external_id=$1""",
            f"notification-{key}", f"marathon-digest-completed:{key.removeprefix('marathon_digest:')}",
        )


CHECKIN_REMINDER_JOURNAL_TYPE = "marathon_nudge"
CHECKIN_REMINDER_PIN = "marathon_nudge_center"


def checkin_reminder_pin_id(journal_key: str) -> str:
    return f"marathon-nudge-center:{journal_key}"


def checkin_reminder_closed_id(journal_key: str) -> str:
    return f"marathon-nudge-center-closed:{journal_key}"


async def is_checkin_reminder_pinned(journal_key: str) -> bool:
    """True when this check-in reminder was handed to the Notification Center."""
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        return bool(await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM public.domain_event WHERE source = 'aist-bot' AND external_id = $1)",
            checkin_reminder_pin_id(journal_key),
        ))


async def get_unconfirmed_checkin_reminders(since: datetime) -> list[dict]:
    """Reminders handed to the center since this time, neither journaled as sent nor closed."""
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT pin.account_id,
                      pin.payload->>'journal_key' AS journal_key,
                      (pin.payload->>'chat_id')::bigint AS chat_id,
                      (pin.payload->>'episode_start')::date AS episode_start,
                      (pin.payload->>'stage')::int AS stage,
                      (pin.payload->>'until')::date AS until,
                      pin.payload->>'release_key' AS release_key,
                      pin.payload->>'sender_id' AS sender_id
                 FROM public.domain_event pin
                WHERE pin.source = 'aist-bot' AND pin.event_type = $1 AND pin.occurred_at >= $2
                  AND NOT EXISTS (
                      SELECT 1 FROM public.domain_event done
                       WHERE done.source = 'aist-bot'
                         AND done.external_id IN (
                             'notification-' || (pin.payload->>'journal_key'),
                             'marathon-nudge-center-closed:' || (pin.payload->>'journal_key')))
                ORDER BY pin.occurred_at""",
            CHECKIN_REMINDER_PIN, since,
        )
    return [dict(row) for row in rows]


async def get_notification_sent_at(idempotency_key: str) -> Optional[datetime]:
    """When the notification with this key was journaled as sent (UTC), or None.

    The drain journals only after Telegram accepted the message (РП-568 Ф16),
    so this is the delivery time, not the queueing time.
    """
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT occurred_at FROM public.domain_event "
            "WHERE source = 'aist-bot' AND event_type = 'notification_sent' AND external_id = $1",
            f"notification-{idempotency_key}",
        )


async def get_legacy_template_update_chat_ids(version: str) -> set[int]:
    """Chats that already got this release under the pre-WP-529 key.

    The old handler keyed on the raw CHANGELOG header
    ("template_update:{chat_id}:[0.41.10] — 2026-10-27"); the new one keys on
    "0.41.10". Without this lookup the switch re-sends a release still in the
    notify window. Remove once no release announced the old way can be re-sent.
    """
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT external_id FROM public.domain_event "
            "WHERE source = 'aist-bot' AND event_type = 'notification_sent' "
            "AND external_id LIKE $1",
            f"notification-template_update:%:[{version}]%",
        )
    chat_ids = set()
    for row in rows:
        chat_part = row["external_id"].split(":")[1]
        if chat_part.lstrip("-").isdigit():
            chat_ids.add(int(chat_part))
    return chat_ids


async def send_idempotent(
    chat_id: int,
    notification_type: str,
    idempotency_key: str,
    send_fn: Callable[[], Awaitable],
    payload: Optional[dict] = None,
) -> bool:
    """Log-before-send с idempotency key.

    1. Записать в domain_event (log-before-send, §10.10, WP-268 cutover)
    2. Если запись успешна — вызвать send_fn()
    3. Если дубль — пропустить

    Returns:
        True если отправлено, False если дубль.
    """
    inserted = await try_insert_notification(
        chat_id, notification_type, idempotency_key, payload
    )
    if not inserted:
        logger.debug(
            f"[Notification] Skip duplicate: {notification_type} key={idempotency_key}"
        )
        return False

    await send_fn()
    logger.info(
        f"[Notification] Sent: {notification_type} chat={chat_id} key={idempotency_key}"
    )
    return True


async def was_nudge_sent_recently(chat_id: int, nudge_key: str, cooldown_days: int) -> bool:
    """Проверить cooldown nudge через learning.domain_event (WP-253 B-port).

    WP-253 B-port (28 апр): миграция с legacy `platform.notification_log` на
    `learning.public.domain_event` (event_type='notification_sent', source='aist-bot').

    Контракт writer'а (try_insert_notification): event.external_id = f"notification-{idempotency_key}".
    Ф4 (WP-418): writer теперь drain Доставщика — отправитель передаёт прежний ключ
    через enqueue(journal_key=...), формат external_id не меняется.
    Idempotency key для nudge: f"nudge:{chat_id}:{date}:{nudge_key}".
    Поэтому LIKE-паттерн: 'notification-nudge:{chat_id}:%:{nudge_key}'.

    INVARIANT: writer ОБЯЗАН формировать external_id = f"notification-{idempotency_key}". Reader
    полагается на этот префикс. Если контракт сломается — reader даст тихо неверный результат.

    Ищет любую запись за последние cooldown_days дней. Index-friendly query через literal-prefix LIKE
    на UNIQUE indexed column external_id (verified via EXPLAIN: 0.027ms).
    """
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT 1 FROM public.domain_event
               WHERE source = 'aist-bot'
                 AND event_type = 'notification_sent'
                 AND payload->>'notification_type' = 'nudge'
                 AND external_id LIKE $1
                 AND ingested_at >= NOW() - INTERVAL '1 day' * $2
               LIMIT 1""",
            f'notification-nudge:{chat_id}:%:{nudge_key}',
            cooldown_days,
        )
        return row is not None


async def fetch_recent_nudges_by_type(
    user_ids: list[int],
    nudge_type_cooldowns: dict[str, int],
) -> dict[int, list[dict]]:
    """Низкоуровневый примитив за публичным core.nudge_delivery.get_recent_nudges_batch
    (WP-117 Ф-decouple §2.2).

    nudge_type_cooldowns — {nudge_type: cooldown_days}; lookback для каждого типа
    берётся из nudge_type_config.cooldown_days (владелец — WP-418, contract §2.2),
    поэтому один SQL-запрос на тип (не на пользователя — типов << пользователей,
    N+1 здесь означало бы N+1 по user_ids, не по типам).

    Формат idempotency_key для нуджей — nudge:{chat_id}:{date}:{nudge_type} (тот же
    контракт, что was_nudge_sent_recently). external_id = f"notification-{key}".

    Returns: {user_id: [{"nudge_type": str, "sent_at": datetime, "status": "delivered"}, ...]}
    """
    if not user_ids or not nudge_type_cooldowns:
        return {}

    result: dict[int, list[dict]] = {uid: [] for uid in user_ids}
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        for nudge_type, cooldown_days in nudge_type_cooldowns.items():
            patterns = [f"notification-nudge:{uid}:%:{nudge_type}" for uid in user_ids]
            rows = await conn.fetch(
                """SELECT external_id, ingested_at
                   FROM public.domain_event
                   WHERE source = 'aist-bot'
                     AND event_type = 'notification_sent'
                     AND ingested_at >= NOW() - INTERVAL '1 day' * $1
                     AND external_id LIKE ANY($2::text[])""",
                cooldown_days, patterns,
            )
            for row in rows:
                # external_id = notification-nudge:{chat_id}:{date}:{nudge_type}
                parts = row["external_id"].split(":")
                if len(parts) < 4:
                    continue
                try:
                    chat_id = int(parts[1])
                except ValueError:
                    continue
                if chat_id not in result:
                    continue
                result[chat_id].append({
                    "nudge_type": nudge_type,
                    "sent_at": row["ingested_at"],
                    "status": "delivered",
                })
    return result


async def fetch_recent_nudge_sends(chat_id: int, hours: int = 72) -> list[dict]:
    """Все нуджи, отправленные ЭТОМУ пользователю за последние `hours`, любого типа.

    WP-117 Ф-cross-pipeline-contradiction (S3): вход для кросс-конвейерного
    арбитра (core/claims.get_recent_claims). Отличие от fetch_recent_nudges_by_type:
    тот строит cooldown-карту по заранее известному набору типов для батча
    пользователей; здесь — один пользователь, любой тип, фиксированное окно.
    """
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            '''SELECT external_id, ingested_at
               FROM public.domain_event
               WHERE source = 'aist-bot'
                 AND event_type = 'notification_sent'
                 AND external_id LIKE $1
                 AND ingested_at > NOW() - INTERVAL '1 hour' * $2''',
            f"notification-nudge:{chat_id}:%", hours,
        )
    claims: list[dict] = []
    for row in rows:
        # external_id = notification-nudge:{chat_id}:{date}:{nudge_type}
        parts = row["external_id"].split(":")
        if len(parts) < 4:
            continue
        claims.append({"nudge_key": parts[3], "observed_at": row["ingested_at"]})
    return claims


async def get_notification_stats(chat_id: int, days: int = 30) -> dict:
    """Статистика уведомлений пользователя за N дней (WP-253 B-port).

    WP-253 B-port (28 апр): миграция на learning.public.domain_event.
    notification_type извлекается из payload jsonb (writer кладёт его в payload — см. try_insert_notification:101).

    Используется для Ф4 (notification_engagement → ЦД).
    """
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT payload->>'notification_type' AS notification_type, COUNT(*) AS cnt
               FROM public.domain_event
               WHERE source = 'aist-bot'
                 AND event_type = 'notification_sent'
                 AND payload->>'idempotency_key' LIKE $1
                 AND ingested_at >= NOW() - INTERVAL '1 day' * $2
               GROUP BY 1""",
            f'%:{chat_id}:%',
            days,
        )
        return {row['notification_type']: row['cnt'] for row in rows if row['notification_type']}
