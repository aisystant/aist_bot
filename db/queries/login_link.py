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

import asyncio
import contextlib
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
# The read path waits for persona at most this long; after a persona error it is skipped for a while
# in the whole process, so an outage does not slow every get_intern down.
READ_PERSONA_TIMEOUT_S = 1.5
READ_BREAKER_S = 60
_read_breaker_until = 0.0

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
    """outcome: unchanged | set | cleared | replaced | claimed | unknown_account | failed; ory_id: B after."""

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


async def clear_a(chat_id: int) -> None:
    """Remove the LMS link (A) of this chat. aisystant_linked_at keeps the time: the chat gave the account
    up itself, so the silent auto-link on /start does not link it again (aisystant.unlinked_by_person)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE public.users SET aisystant_id = NULL, aisystant_linked_at = NOW(), "
            "updated_at = (NOW() AT TIME ZONE 'utc') WHERE telegram_id = $1",
            chat_id,
        )


A_KEPT = "kept"
A_SET = "set"
A_CLEARED = "cleared"


async def a_follows_login(chat_id: int, account_id: str) -> tuple[str, Optional[str]]:
    """After a login the LMS link (A) points to the LMS user of the login account (pilot decision 10.12).

    Returns (outcome, LMS id now in A). The login account without an LMS user clears an A that points to
    someone else; the clear keeps the "unlinked by the person" mark, so /start does not put the old LMS
    user back. Raises on a read or write error: the caller keeps A as it was.
    """
    persona = await get_persona_pool()
    async with persona.acquire() as conn:
        lms_id = await conn.fetchval(
            "SELECT COALESCE(traits->>'aisystant_suser_id', traits->>'aisystant_id') "
            "FROM public.ory_identity WHERE account_id = $1::uuid",
            account_id,
        )
    pool = await get_pool()
    async with pool.acquire() as conn:
        current = await conn.fetchval("SELECT aisystant_id FROM public.users WHERE telegram_id = $1", chat_id)
        if lms_id:
            if current == lms_id:
                return A_KEPT, lms_id
            await conn.execute(
                "UPDATE public.users SET aisystant_id = $2, aisystant_linked_at = NOW(), "
                "updated_at = (NOW() AT TIME ZONE 'utc') WHERE telegram_id = $1",
                chat_id, lms_id,
            )
            return A_SET, lms_id
    if current is None:
        return A_KEPT, None
    await clear_a(chat_id)
    return A_CLEARED, None


async def claim_free_account(chat_id: int, account_id: str) -> bool:
    """C: give a free account (telegram_id empty) to this chat when the chat holds no other account."""
    from helpers.dual_write import _ory_cache

    pool = await get_persona_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE public.ory_identity SET telegram_id = $1 WHERE account_id = $2::uuid AND telegram_id IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM public.ory_identity x WHERE x.telegram_id = $1)",
            chat_id, account_id,
        )
    _ory_cache.pop(chat_id, None)
    return str(result).endswith(" 1")


async def token_account(chat_id: int) -> Optional[str]:
    """The account of the Ory tokens this chat holds (proof of a login in this chat), None without tokens.

    Token rows written before the account was recorded with them have ory_id NULL (save_ory_tokens keeps
    an old value with COALESCE). Such a row still proves a login in this chat; its account is the one the
    login wrote to users.ory_id (B) of the same chat.
    """
    from clients.gateway_mcp import gateway_mcp
    from db.queries.ory_tokens import load_one_ory_token

    cached = gateway_mcp._tokens.get(chat_id)
    if cached and cached.get("ory_id"):
        return str(cached["ory_id"])
    row = await load_one_ory_token(chat_id)  # only rows with a non-empty refresh token
    if row and row.get("ory_id"):
        return str(row["ory_id"])
    if row or cached:
        return await read_b(chat_id)
    return None


async def login_proof(chat_id: int) -> Optional[str]:
    """The account this chat is linked to AND logged in with (C == account of its tokens), else None.

    Only this proof lets the bot say "linked": C alone can come from the LMS link without any login.
    Never raises (a failed check is no proof).
    """
    try:
        account = await read_c_account(chat_id)
        if account and await token_account(chat_id) == account:
            return account
    except Exception as exc:
        logger.warning("[LoginLink] login proof unavailable for chat=%s (%s)", chat_id, type(exc).__name__)
    return None


@contextlib.asynccontextmanager
async def chat_write_lock(chat_id: int):
    """Cross-process lock of one chat's link writes (same key as the Ory login callback)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(58, hashtext($1::text))", str(chat_id))
            yield conn


# ── the index sync ────────────────────────────────────────────────────────────


async def _bounded(awaitable, timeout: Optional[float]):
    return await (asyncio.wait_for(awaitable, timeout) if timeout else awaitable)


async def _sync_locked(chat_id: int, timeout: Optional[float]) -> tuple[SyncResult, Optional[int]]:
    """One pass under the chat lock. Returns the result and a chat that blocks setting B, if any.

    All reads of persona and of the token store come before the first write and are bounded by
    `timeout`, so a timeout never lands between clearing and setting B.
    """
    b = await read_b(chat_id)
    c = await _bounded(read_c_account(chat_id), timeout)
    if b == c:
        return SyncResult("unchanged", b), None

    cleared = False
    if b:
        # b != c and telegram_id is unique in persona, so C(b) is not this chat.
        has_row, telegram = await _bounded(read_c_telegram(b), timeout)
        if c is None and telegram is None:
            # Nobody holds b in persona. B survives only with a login proof of b in this chat
            # (a fresh registration whose persona row came late or has no telegram_id yet).
            if await _bounded(token_account(chat_id), timeout) == b:
                if not has_row:
                    return SyncResult("unknown_account", b), None
                if await claim_free_account(chat_id, b):
                    logger.info("[LoginLink] persona mapping claimed by a logged-in chat=%s", chat_id)
                    return SyncResult("claimed", b), None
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


async def sync_login_link(chat_id: int, *, timeout: Optional[float] = None) -> SyncResult:
    """Make B of this chat an exact index of C. Idempotent, never reads A, never raises.

    C says this chat <-> X and B is empty -> B = X. B = Y and C(Y) is not this chat -> B cleared,
    unless nobody holds Y and this chat is logged in as Y (then C(Y) is claimed for it).
    If another chat still holds X in B, that chat is synced first (its B is an orphan by definition).
    """
    try:
        lock = await bot_profile.chat_lock(chat_id)
        async with lock:
            result, holder = await _sync_locked(chat_id, timeout)
        if holder is not None and holder != chat_id:
            await sync_login_link(holder, timeout=timeout)
            async with lock:
                result, _ = await _sync_locked(chat_id, timeout)
        return result
    except Exception as exc:
        logger.warning("[LoginLink] sync failed for chat=%s (%s)", chat_id, type(exc).__name__)
        return SyncResult("failed", None)


def _read_sync_failed(chat_id: int) -> None:
    """Open the breaker; the chat is retried when it closes (READ_BREAKER_S), not after the full interval."""
    global _read_breaker_until
    _read_breaker_until = time.monotonic() + READ_BREAKER_S
    _last_read_sync.pop(chat_id, None)


async def sync_login_link_on_read(chat_id: int) -> Optional[SyncResult]:
    """The B read path: at most once per chat per READ_SYNC_INTERVAL_S, bounded in time.

    C is read outside the chat lock with a short timeout; only a mismatch takes the lock. A persona
    error or timeout skips the read path in the whole process for READ_BREAKER_S.
    """
    now = time.monotonic()
    if now < _read_breaker_until:
        return None
    last = _last_read_sync.get(chat_id)
    if last is not None and now - last < READ_SYNC_INTERVAL_S:
        return None
    if len(_last_read_sync) >= _READ_SYNC_LIMIT:
        _last_read_sync.clear()
    _last_read_sync[chat_id] = now
    try:
        c = await asyncio.wait_for(read_c_account(chat_id), READ_PERSONA_TIMEOUT_S)
        b = await read_b(chat_id)
    except Exception as exc:
        logger.warning("[LoginLink] read-path sync skipped (%s); breaker open", type(exc).__name__)
        _read_sync_failed(chat_id)
        return None
    if b == c:
        return SyncResult("unchanged", b)
    result = await sync_login_link(chat_id, timeout=READ_PERSONA_TIMEOUT_S)
    if result.outcome == "failed":
        _read_sync_failed(chat_id)
    return result


def forget_read_sync(chat_id: int) -> None:
    """The next read of this chat syncs again (after a mapping change made elsewhere)."""
    _last_read_sync.pop(chat_id, None)


# ── who else holds an account ─────────────────────────────────────────────────


@dataclass(frozen=True)
class OtherHolder:
    """Another chat the account belongs to. logged_in: that chat may have logged in to the account (see
    `logged_in_to`); otherwise the mapping came from elsewhere (the LMS loader) and a login wins over it."""

    chat_id: int
    logged_in: bool


async def logged_in_to(chat_id: int, account_id: str) -> bool:
    """Whether this chat may hold a login to the account, for deciding if a login may take it away.

    Reads the token store shared by the bots, not this process's cache (another process or bot may have
    logged the chat in since). A token row without a recorded account counts as a login to it: unknown
    must not let an account go. A token cached only in this process counts the same way.
    """
    from clients.gateway_mcp import gateway_mcp
    from db.queries.ory_tokens import load_one_ory_token

    row = await load_one_ory_token(chat_id)
    if row:
        return not row.get("ory_id") or str(row["ory_id"]) == account_id
    cached = gateway_mcp._tokens.get(chat_id)
    if cached:
        return not cached.get("ory_id") or str(cached["ory_id"]) == account_id
    return False


async def find_other_holder(account_id: str, chat_id: int) -> Optional[OtherHolder]:
    """The chat other than `chat_id` that this account belongs to, or None. Raises when persona is down.

    A stale B on another chat is cleaned first, so only a real holder (by C) or an unconfirmable one
    (persona has no row for the account) is returned.
    """
    stale = await b_holder(account_id, chat_id)
    if stale is not None:
        await sync_login_link(stale)
    has_row, telegram = await read_c_telegram(account_id)
    if has_row and telegram is not None and telegram != chat_id:
        return OtherHolder(telegram, await logged_in_to(telegram, account_id))
    if stale is not None and await b_holder(account_id, chat_id) is not None:
        # sync_login_link keeps such B only with a login proof in that chat.
        return OtherHolder(stale, True)
    return None


async def take_from_unproven_holder(chat_id: int, account_id: str, holder: int) -> tuple[str, Optional[int]]:
    """Move C of the account from `holder`, which never logged in to it, to `chat_id` (the login wins).

    Runs under the holder's cross-process link lock, which the holder's own login callback also takes, and
    checks the login again under it: a holder that logged in meanwhile keeps the account (CLAIM_HELD).
    Fail-closed: the holder's B for the account goes before C moves, and once more after, in case a read
    sync elsewhere refilled it from C in between. Returns the claim result. Raises when a write fails.
    """
    from db.queries.identity import CLAIM_HELD, CLAIMED, claim_telegram_for_login_account
    from helpers.dual_write import _ory_cache

    async with chat_write_lock(holder):
        if await logged_in_to(holder, account_id):
            return CLAIM_HELD, holder
        await _clear_holder_b(holder, account_id)
        result = await claim_telegram_for_login_account(chat_id, account_id, take_from=holder)
        if result[0] == CLAIMED:
            await _clear_holder_b(holder, account_id)
            logger.info("[LoginLink] login won over a mapping without a login (holder chat=%s)", holder)
    _ory_cache.pop(holder, None)
    forget_read_sync(holder)
    return result


async def _clear_holder_b(holder: int, account_id: str) -> None:
    lock = await bot_profile.chat_lock(holder)
    async with lock:
        await _write_b(_CLEAR_B_IF, holder, account_id)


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
