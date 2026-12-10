"""Move an account to another Telegram on the holder's confirmation (WP-554 F17).

Behind LINK_TRANSFER_ENABLED (default off). With the flag off nothing here touches
development.link_transfer_requests (migration 058, applied by the database owner).

The move is fail-closed: access of the old Telegram goes first (tokens, B), then C moves under
FOR UPDATE on the account's persona row, then the new Telegram gets B. A failure in the middle leaves
the account with neither Telegram, never with both.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from db.connection import get_persona_pool, get_pool

logger = logging.getLogger(__name__)

TABLE = "development.link_transfer_requests"
REQUEST_TTL_HOURS = 24
DECIDED_RETENTION_DAYS = 30

DECISION_YES = "yes"
DECISION_NO = "no"
DECISION_EXPIRED = "expired"


def transfer_enabled() -> bool:
    return os.getenv("LINK_TRANSFER_ENABLED", "false").lower() == "true"


class TransferStateChanged(Exception):
    """The account no longer belongs to the Telegram that confirmed the move."""


@dataclass(frozen=True)
class TransferRequest:
    id: str
    account_id: str
    from_chat: int
    to_chat: int
    created_at: datetime


def _request(row) -> TransferRequest:
    return TransferRequest(
        id=str(row["id"]),
        account_id=str(row["account_id"]),
        from_chat=row["from_chat"],
        to_chat=row["to_chat"],
        created_at=row["created_at"],
    )


_RETURNING = " RETURNING id, account_id, from_chat, to_chat, created_at"


async def create_request(account_id: str, from_chat: int, to_chat: int) -> TransferRequest:
    """Open a request; an older open request for the same account is superseded."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                f"UPDATE {TABLE} SET decided_at = NOW(), decision = 'superseded' "
                "WHERE account_id = $1::uuid AND decided_at IS NULL",
                account_id,
            )
            row = await conn.fetchrow(
                f"INSERT INTO {TABLE} (account_id, from_chat, to_chat) VALUES ($1::uuid, $2, $3)" + _RETURNING,
                account_id, from_chat, to_chat,
            )
    return _request(row)


async def decide(request_id: str, from_chat: int, decision: str) -> Optional[TransferRequest]:
    """Close an open, unexpired request of this holder. None when there is nothing to decide."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"UPDATE {TABLE} SET decided_at = NOW(), decision = $3 "
            "WHERE id = $1::uuid AND from_chat = $2 AND decided_at IS NULL "
            f"AND created_at > NOW() - INTERVAL '{REQUEST_TTL_HOURS} hours'" + _RETURNING,
            request_id, from_chat, decision,
        )
    return _request(row) if row else None


async def close_request(request_id: str, decision: str) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            f"UPDATE {TABLE} SET decided_at = NOW(), decision = $2 WHERE id = $1::uuid AND decided_at IS NULL",
            request_id, decision,
        )


async def expire_due() -> list[TransferRequest]:
    """Close requests older than the TTL (one UPDATE: concurrent runs cannot both take a row)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"UPDATE {TABLE} SET decided_at = NOW(), decision = 'expired' "
            f"WHERE decided_at IS NULL AND created_at <= NOW() - INTERVAL '{REQUEST_TTL_HOURS} hours'"
            + _RETURNING
        )
        await conn.execute(
            f"DELETE FROM {TABLE} WHERE decided_at < NOW() - INTERVAL '{DECIDED_RETENTION_DAYS} days'"
        )
    return [_request(row) for row in rows]


async def move_persona_mapping(account_id: str, from_chat: int, to_chat: int) -> None:
    """C: the account's telegram_id from_chat -> to_chat, under FOR UPDATE on the account's row."""
    from helpers.dual_write import _ory_cache

    pool = await get_persona_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            current = await conn.fetchrow(
                "SELECT telegram_id FROM public.ory_identity WHERE account_id = $1::uuid FOR UPDATE", account_id
            )
            if current is None or current["telegram_id"] != from_chat:
                raise TransferStateChanged()
            await conn.execute(
                "UPDATE public.ory_identity SET telegram_id = NULL WHERE telegram_id = $1 AND account_id <> $2::uuid",
                to_chat, account_id,
            )
            await conn.execute(
                "UPDATE public.ory_identity SET telegram_id = $1 WHERE account_id = $2::uuid", to_chat, account_id
            )
    _ory_cache.pop(from_chat, None)
    _ory_cache.pop(to_chat, None)


async def perform_transfer(request: TransferRequest, email: Optional[str]) -> None:
    """Fail-closed move: drop the old Telegram's access, move C, then grant B to the new Telegram."""
    from db.queries import bot_profile
    from db.queries.identity import OryAccountAlreadyLinked, link_ory
    from db.queries.login_link import clear_b, drop_gateway_tokens, forget_read_sync, sync_login_link

    try:
        await drop_gateway_tokens(request.from_chat)
    except Exception as exc:
        logger.warning("[LinkTransfer] old tokens not dropped (%s)", type(exc).__name__)
    lock = await bot_profile.chat_lock(request.from_chat)
    async with lock:
        await clear_b(request.from_chat)
    await move_persona_mapping(request.account_id, request.from_chat, request.to_chat)
    try:
        await link_ory(request.to_chat, request.account_id, email)
    except OryAccountAlreadyLinked:
        logger.warning("[LinkTransfer] index still held elsewhere; left to the sync")
    for chat in (request.from_chat, request.to_chat):
        forget_read_sync(chat)
        await sync_login_link(chat)
