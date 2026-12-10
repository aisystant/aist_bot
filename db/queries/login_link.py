"""Which account a Telegram chat belongs to (WP-554 F17).

Three stores hold "account <-> Telegram":
  A  public.users.aisystant_id   (bot DB)     the LMS link found by Telegram id
  B  public.users.ory_id         (bot DB)     an index used by many readers in the bot
  C  persona.ory_identity.telegram_id         the only source of truth

C says "this Telegram belongs to account X". B is kept a strict index of C by one idempotent
function, sync_login_link(), and is never granted from A. Every change of the mapping removes
access first and grants last (fail-closed): a crash between two steps leaves less access, never more.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Optional

import asyncpg

from db.connection import get_persona_pool, get_pool
from db.queries import bot_profile

logger = logging.getLogger(__name__)

# The read path (get_intern) syncs one chat at most this often per process.
READ_SYNC_INTERVAL_S = 600
_READ_SYNC_LIMIT = 50_000
_last_read_sync: dict[int, float] = {}

# nosec B608: the column list is the hard-coded whitelist bot_profile.PROFILE_MIRROR_FIELDS.
_RETURNING = (
    " RETURNING telegram_id AS chat_id, ory_id, updated_at, "  # nosec B608
    + ", ".join(bot_profile.PROFILE_MIRROR_FIELDS)
)
_UPDATED_AT = "updated_at = (NOW() AT TIME ZONE 'utc')"

_SET_B = (
    f"UPDATE public.users SET ory_id = $2::uuid, {_UPDATED_AT} "  # nosec B608
    "WHERE telegram_id = $1 AND ory_id IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM public.users u2 WHERE u2.ory_id = $2::uuid)" + _RETURNING
)
_CLEAR_B_IF = (
    f"UPDATE public.users SET ory_id = NULL, {_UPDATED_AT} "  # nosec B608
    "WHERE telegram_id = $1 AND ory_id = $2::uuid" + _RETURNING
)
_CLEAR_B_ANY = (
    f"UPDATE public.users SET ory_id = NULL, {_UPDATED_AT} "  # nosec B608
    "WHERE telegram_id = $1 AND ory_id IS NOT NULL" + _RETURNING
)


@dataclass(frozen=True)
class SyncResult:
    """outcome: unchanged | set | cleared | replaced | unknown_account | failed; ory_id: B after the sync."""

    outcome: str
    ory_id: Optional[str]


# ── single-store reads and writes ─────────────────────────────────────────────


async def read_b(chat_id: int) -> Optional[str]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        value = await conn.fetchval("SELECT ory_id::text FROM public.users WHERE telegram_id = $1", chat_id)
    return str(value) if value else None


async def read_c_account(chat_id: int) -> Optional[str]:
    """C for this chat: the account persona says this Telegram belongs to."""
    pool = await get_persona_pool()
    async with pool.acquire() as conn:
        value = await conn.fetchval(
            "SELECT account_id::text FROM public.ory_identity WHERE telegram_id = $1", chat_id
        )
    return str(value) if value else None


async def read_c_telegram(account_id: str) -> tuple[bool, Optional[int]]:
    """C for the account: (persona has a row for it, its telegram_id)."""
    pool = await get_persona_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT telegram_id FROM public.ory_identity WHERE account_id = $1::uuid", account_id
        )
    if row is None:
        return False, None
    return True, row["telegram_id"]


async def b_holder(account_id: str, except_chat: int) -> Optional[int]:
    """Another chat whose B points at the account."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT telegram_id FROM public.users WHERE ory_id = $1::uuid AND telegram_id <> $2",
            account_id, except_chat,
        )


async def _write_b(sql: str, *args) -> Optional[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(sql, *args)
    if row is None:
        return None
    row = dict(row)
    if bot_profile.mirror_enabled_for(row["chat_id"]):
        await bot_profile.mirror_profile_row(row)
    return row


async def clear_b(chat_id: int) -> bool:
    """Remove B of this chat (caller holds the chat lock). True when a value was removed."""
    return await _write_b(_CLEAR_B_ANY, chat_id) is not None


async def clear_c_of_chat(chat_id: int) -> None:
    """Remove C where telegram_id is this chat."""
    from helpers.dual_write import _ory_cache

    pool = await get_persona_pool()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE public.ory_identity SET telegram_id = NULL WHERE telegram_id = $1", chat_id)
    _ory_cache.pop(chat_id, None)


# ── the index sync ────────────────────────────────────────────────────────────


async def _sync_locked(chat_id: int) -> tuple[SyncResult, Optional[int]]:
    """One pass under the chat lock. Returns the result and a chat that blocks setting B, if any."""
    b = await read_b(chat_id)
    c = await read_c_account(chat_id)
    if b == c:
        return SyncResult("unchanged", b), None

    cleared = False
    if b:
        # b != c and telegram_id is unique in persona, so C(b) is not this chat.
        has_row, _telegram = await read_c_telegram(b)
        if not has_row and c is None:
            # Persona does not know the account yet (fresh registration): nothing proves B wrong.
            return SyncResult("unknown_account", b), None
        await _write_b(_CLEAR_B_IF, chat_id, b)
        cleared = True
        logger.info("[LoginLink] stale index removed for chat=%s", chat_id)

    if c is None:
        return SyncResult("cleared" if cleared else "unchanged", None), None

    try:
        row = await _write_b(_SET_B, chat_id, c)
    except asyncpg.UniqueViolationError:
        row = None
    if row is None:
        holder = await b_holder(c, chat_id)
        return SyncResult("cleared" if cleared else "unchanged", None), holder
    logger.info("[LoginLink] index set from persona for chat=%s", chat_id)
    return SyncResult("replaced" if cleared else "set", c), None


async def sync_login_link(chat_id: int) -> SyncResult:
    """Make B of this chat an exact index of C. Idempotent, never reads A, never raises.

    C says this chat <-> X and B is empty -> B = X. B = Y and C(Y) is not this chat -> B cleared.
    If another chat still holds X in B, that chat is synced first (its B is an orphan by definition).
    """
    try:
        lock = await bot_profile.chat_lock(chat_id)
        async with lock:
            result, holder = await _sync_locked(chat_id)
        if holder is not None and holder != chat_id:
            await sync_login_link(holder)
            async with lock:
                result, _ = await _sync_locked(chat_id)
        return result
    except Exception as exc:
        logger.warning("[LoginLink] sync failed for chat=%s (%s)", chat_id, type(exc).__name__)
        return SyncResult("failed", None)


async def sync_login_link_on_read(chat_id: int) -> Optional[SyncResult]:
    """The B read path: sync at most once per chat per READ_SYNC_INTERVAL_S in this process."""
    now = time.monotonic()
    last = _last_read_sync.get(chat_id)
    if last is not None and now - last < READ_SYNC_INTERVAL_S:
        return None
    if len(_last_read_sync) >= _READ_SYNC_LIMIT:
        _last_read_sync.clear()
    _last_read_sync[chat_id] = now
    return await sync_login_link(chat_id)


def forget_read_sync(chat_id: int) -> None:
    """The next read of this chat syncs again (after a mapping change made elsewhere)."""
    _last_read_sync.pop(chat_id, None)


# ── who else holds an account ─────────────────────────────────────────────────


async def find_other_holder(account_id: str, chat_id: int) -> Optional[int]:
    """The chat other than `chat_id` that this account belongs to, or None. Raises when persona is down.

    A stale B on another chat is cleaned first, so only a real holder (by C) or an unconfirmable one
    (persona has no row for the account) is returned.
    """
    stale = await b_holder(account_id, chat_id)
    if stale is not None:
        await sync_login_link(stale)
    has_row, telegram = await read_c_telegram(account_id)
    if has_row and telegram is not None and telegram != chat_id:
        return telegram
    if stale is not None and await b_holder(account_id, chat_id) is not None:
        return stale
    return None


# ── unlink ────────────────────────────────────────────────────────────────────


async def drop_gateway_tokens(chat_id: int) -> None:
    """Forget this chat's Ory tokens (memory and DB). Raises when the DB delete fails."""
    from clients.gateway_mcp import gateway_mcp
    from db.queries.ory_tokens import delete_ory_tokens

    gateway_mcp._tokens.pop(chat_id, None)
    await delete_ory_tokens(chat_id)


async def remove_login_link(chat_id: int) -> None:
    """Access part of /unlink, fail-closed: tokens, then B, then C. Raises on the first failed step.

    The caller clears A afterwards; a failure here leaves A in place, so the person can retry.
    """
    try:
        await drop_gateway_tokens(chat_id)
    except Exception as exc:
        # Tokens alone open nothing once B and C are gone; do not block the unlink on them.
        logger.warning("[LoginLink] tokens not dropped for chat=%s (%s)", chat_id, type(exc).__name__)
    lock = await bot_profile.chat_lock(chat_id)
    async with lock:
        await clear_b(chat_id)
    await clear_c_of_chat(chat_id)
    forget_read_sync(chat_id)
