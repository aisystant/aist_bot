from __future__ import annotations

"""
CRUD для public.users — единый identity layer (WP-82 Phase 2).

T0: telegram_id, без ory_id.
T1+: telegram_id + ory_id (заполняется при регистрации в Ory).
"""

import asyncio
import logging
from datetime import datetime
from typing import Optional
from uuid import UUID

import asyncpg

from db.connection import get_pool
from db.queries import bot_profile
from helpers.dual_write import post_event

logger = logging.getLogger(__name__)

_ORY_ID_UNIQUE_CONSTRAINT = "users_ory_id_key"


class OryAccountAlreadyLinked(Exception):
    """The Ory account is already attached to another Telegram row in public.users.

    One person with two Telegram accounts in the bot: the second one cannot take the
    same ory_id (unique constraint). Callers show a clear message instead of a 500.
    """



async def get_or_create_user(
    telegram_id: int,
    name: str = '',
    language: str = 'ru',
) -> dict:
    """Получить или создать запись в public.users по telegram_id.

    Вызывается при создании intern (get_intern).
    Returns dict с полями users.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            'SELECT * FROM public.users WHERE telegram_id = $1',
            telegram_id,
        )
        if row:
            return dict(row)

        row = await conn.fetchrow('''
            INSERT INTO public.users (telegram_id, name, language)
            VALUES ($1, $2, $3)
            ON CONFLICT (telegram_id) DO UPDATE SET telegram_id = EXCLUDED.telegram_id
            RETURNING *
        ''', telegram_id, name, language)
        logger.info(f"[Identity] Created user for telegram_id={telegram_id}, id={row['id']}")

        # WP-268 Phase 2 dual-write: новая регистрация через identity layer
        asyncio.create_task(post_event(
            source="aist-bot",
            external_id=f"user-registered-{row['id']}",
            event_type="user_registered",
            schema_version="v1",
            occurred_at=datetime.utcnow(),
            account_id=None,  # T0 — ory_id появится через link_ory
            payload={
                "user_id": str(row['id']),
                "registration_source": "identity_get_or_create",
                "tier": "T0",
                "language": language,
            },
        ))

        return dict(row)


async def get_user_by_telegram(telegram_id: int) -> Optional[dict]:
    """Получить пользователя по telegram_id."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            'SELECT * FROM public.users WHERE telegram_id = $1',
            telegram_id,
        )
        return dict(row) if row else None


async def get_user_uuid(telegram_id: int) -> Optional[UUID]:
    """Получить UUID пользователя по telegram_id (для log_event)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            'SELECT id FROM public.users WHERE telegram_id = $1',
            telegram_id,
        )
        return row['id'] if row else None


# nosec B608 — колонки из хардкодного whitelist (bot_profile.PROFILE_MIRROR_FIELDS,
# провалидирован regex), значения параметризованы ($1..$3), тот же паттерн, что
# db/sql_helpers.py.
_LINK_ORY_RETURNING = (
    "UPDATE public.users SET ory_id = $2, email = COALESCE($3, email), "  # nosec B608
    "tier = CASE WHEN tier = 'T0' THEN 'T1' ELSE tier END, updated_at = (NOW() AT TIME ZONE 'utc') "
    "WHERE telegram_id = $1 "
    "RETURNING telegram_id AS chat_id, ory_id, updated_at, " + ", ".join(bot_profile.PROFILE_MIRROR_FIELDS)
)


CLAIMED = "claimed"
CLAIM_NO_ROW = "no_row"
CLAIM_HELD = "held"


async def claim_telegram_for_login_account(
    telegram_id: int, account_id: str, *, take_from: Optional[int] = None,
) -> tuple[str, Optional[int]]:
    """Make the account the person just logged in with own this Telegram in persona (WP-554 F17).

    persona.ory_identity.telegram_id is the one Telegram <-> account mapping. The login account wins over
    whatever account this Telegram had (the LMS link could point it elsewhere). It takes the account from
    another Telegram only when that Telegram is `take_from`, a holder the caller found without a login to
    the account (its mapping came from the LMS loader); under FOR UPDATE on the account row the claim
    happens only when the account's telegram_id is empty, this chat or still `take_from`.

    Returns (CLAIMED, None); (CLAIM_NO_ROW, None) when persona has no row for the account yet;
    (CLAIM_HELD, holder_chat) when another Telegram holds the account. Nothing changes unless CLAIMED.
    """
    from db.connection import get_persona_pool
    from helpers.dual_write import _ory_cache

    pool = await get_persona_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT telegram_id FROM public.ory_identity WHERE account_id = $1::uuid FOR UPDATE", account_id
            )
            if row is None:
                return CLAIM_NO_ROW, None
            holder = row["telegram_id"]
            if holder is not None and holder != telegram_id and holder != take_from:
                return CLAIM_HELD, holder
            await conn.execute(
                "UPDATE public.ory_identity SET telegram_id = NULL "
                "WHERE telegram_id = $1 AND account_id <> $2::uuid",
                telegram_id, account_id,
            )
            await conn.execute(
                "UPDATE public.ory_identity SET telegram_id = $1 WHERE account_id = $2::uuid",
                telegram_id, account_id,
            )
    _ory_cache.pop(telegram_id, None)
    return CLAIMED, None


async def link_ory(telegram_id: int, ory_id: str, email: Optional[str] = None) -> bool:
    """Привязать Ory UUID при переходе T0→T1.

    Args:
        telegram_id: Telegram chat_id
        ory_id: UUID из Ory Network
        email: email из Ory (опционально)

    WP-253 Ф12.6 фаза A: это единственная штатная точка T0→T1 для зеркала —
    persona.bot_profile зеркалит только T1+ (нет владельца для RLS self_only
    у T0, peer-session 2026-09-17-07). Ровно в момент, когда ory_id впервые
    появляется, строка становится зеркалируемой. `updated_at` вычисляется
    СЕРВЕРНОЙ стороной ((NOW() AT TIME ZONE 'utc'), как и в update_intern) —
    не клиентским `datetime.utcnow()` — иначе таймстемп фиксируется ДО
    реального коммита и монотонный guard в bot_profile может молча отклонить
    более позднюю по факту запись как «устаревшую» (cold-review этой сессии).
    По той же причине — под тем же per-chat_id локом, что update_intern/
    update_tg_username: без него зеркало отсюда конкурирует с ними за
    порядок записи в persona.bot_profile без всякой сериализации.
    """
    mirror_lock = await bot_profile.chat_lock(telegram_id) if bot_profile.mirror_enabled_for(telegram_id) else None

    async def _write():
        pool = await get_pool()
        async with pool.acquire() as conn:
            try:
                return await conn.fetchrow(_LINK_ORY_RETURNING, telegram_id, ory_id, email)
            except asyncpg.UniqueViolationError as exc:
                if exc.constraint_name != _ORY_ID_UNIQUE_CONSTRAINT:
                    raise
                logger.warning(
                    f"[Identity] ory_id {ory_id[:8]}... is already linked to another "
                    f"telegram row; telegram_id={telegram_id} not linked"
                )
                raise OryAccountAlreadyLinked(telegram_id) from exc

    if mirror_lock is not None:
        async with mirror_lock:
            row = await _write()
            if row is not None:
                await bot_profile.mirror_profile_row(dict(row))
    else:
        row = await _write()
        if row is not None:
            await bot_profile.mirror_profile_row(dict(row))

    if row is not None:
        logger.info(f"[Identity] Linked ory_id={ory_id} for telegram_id={telegram_id}")
        # WP-268 Phase 2 dual-write: Ory привязан, T0→T1
        # external_id = ory_id (стабильный, идемпотентный)
        asyncio.create_task(post_event(
            source="aist-bot",
            external_id=f"ory-linked-{ory_id}",
            event_type="ory_linked",
            schema_version="v1",
            occurred_at=datetime.utcnow(),
            account_id=ory_id,
            payload={
                "tier_to": "T1",
                "email_present": bool(email),
            },
        ))

        return True
    return False


async def update_user_tier(telegram_id: int, tier: str) -> bool:
    """Update user tier in public.users and emit tier_changed event.

    Bot is the authoritative tier computer: reads subscription/github/DT state,
    writes public.users.tier, and emits tier_changed.
    Writing traits.tier in persona.ory_identity belongs exclusively to
    user-profile-service (WP-430 Ф3).
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        # Читаем текущий tier+ory_id ДО апдейта чтобы понять было ли изменение
        prev = await conn.fetchrow(
            'SELECT tier, ory_id FROM public.users WHERE telegram_id = $1',
            telegram_id,
        )
        result = await conn.execute('''
            UPDATE public.users SET tier = $2, updated_at = $3
            WHERE telegram_id = $1
        ''', telegram_id, tier, datetime.utcnow())

        if result != 'UPDATE 0':
            # WP-268 Phase 2 dual-write: tier_changed
            prev_tier = prev['tier'] if prev else None
            ory_id_str = str(prev['ory_id']) if prev and prev.get('ory_id') else None
            now = datetime.utcnow()
            asyncio.create_task(post_event(
                source="aist-bot",
                external_id=f"tier-changed-{telegram_id}-{int(now.timestamp() * 1_000_000_000)}",
                event_type="tier_changed",
                schema_version="v1",
                occurred_at=now,
                account_id=ory_id_str,
                payload={
                    "tier_from": prev_tier,
                    "tier_to": tier,
                },
            ))

            return True
        return False


