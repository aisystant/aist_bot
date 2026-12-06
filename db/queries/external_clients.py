"""
DB queries for external client token auth (WP-411 Ф2/Ф4).

Tables:
    ory_client_tokens    — persistent access+refresh pairs

Issuing through one-time codes is closed (WP-262); issued pairs keep working.
"""

import uuid
from typing import Optional

from db.connection import get_secrets_pool as get_pool
from config import get_logger

logger = get_logger(__name__)


async def lookup_client_token(access_hash: str) -> Optional[dict]:
    """Returns {id, account_id, scope, computed_tier} or None if not found / revoked."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id::text, account_id::text, scope, computed_tier
            FROM public.ory_client_tokens
            WHERE access_token_hash = $1 AND revoked_at IS NULL
              AND NOT (client_label = $2
                       AND created_at < (NOW() AT TIME ZONE 'utc') - make_interval(mins => $3))
            """,
            access_hash, ON_BEHALF_LABEL, ON_BEHALF_TTL_MINUTES,
        )
    if row is None:
        return None
    return {
        "id": row["id"],
        "account_id": row["account_id"],
        "scope": row["scope"],
        "computed_tier": row["computed_tier"] or "T1",
    }


async def lookup_refresh_token(refresh_hash: str) -> Optional[dict]:
    """Returns {id, account_id, scope, chat_id} for a valid (non-revoked) refresh token."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id::text, account_id::text, scope, chat_id
            FROM public.ory_client_tokens
            WHERE refresh_token_hash = $1 AND revoked_at IS NULL
            """,
            refresh_hash,
        )
    if row is None:
        return None
    return {
        "id": row["id"],
        "account_id": row["account_id"],
        "scope": row["scope"],
        "chat_id": int(row["chat_id"]) if row["chat_id"] else None,
    }


async def refresh_client_token(
    old_refresh_hash: str,
    new_access_hash: str,
    new_refresh_hash: str,
    computed_tier: str = "T1",
) -> bool:
    """Atomic: revoke old token row, insert new row with updated computed_tier.

    Returns True if successful, False if refresh token not found / already revoked.
    """
    new_id = str(uuid.uuid4())
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            old = await conn.fetchrow(
                """
                UPDATE public.ory_client_tokens
                SET revoked_at = NOW()
                WHERE refresh_token_hash = $1 AND revoked_at IS NULL
                RETURNING account_id::text, scope, client_label, chat_id
                """,
                old_refresh_hash,
            )
            if old is None:
                return False
            await conn.execute(
                """
                INSERT INTO public.ory_client_tokens
                  (id, account_id, access_token_hash, refresh_token_hash,
                   scope, client_label, computed_tier, chat_id)
                VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, $8)
                """,
                new_id, old["account_id"],
                new_access_hash, new_refresh_hash,
                old["scope"], old["client_label"] or "Claude Code",
                computed_tier, old["chat_id"],
            )
    return True


async def touch_client_token(token_id: str) -> None:
    """Updates last_used timestamp. Fire-and-forget safe."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE public.ory_client_tokens SET last_used = NOW() WHERE id = $1::uuid",
            token_id,
        )


async def revoke_client_token(token_id: str, account_id: str) -> bool:
    """Revokes token. Validates ownership. Returns True if revoked."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            """
            UPDATE public.ory_client_tokens
            SET revoked_at = NOW()
            WHERE id = $1::uuid AND account_id = $2::uuid AND revoked_at IS NULL
            """,
            token_id, account_id,
        )
    return result == "UPDATE 1"


async def revoke_all_client_tokens(account_id: str) -> int:
    """Revokes all active tokens for an account (DP.SC.190 Q1 — fail-secure on tier drop below T3).

    Returns count of tokens revoked.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE public.ory_client_tokens SET revoked_at = NOW() WHERE account_id = $1::uuid AND revoked_at IS NULL",
            account_id,
        )
    return int(result.split(" ")[-1])


async def list_client_tokens(account_id: str) -> list:
    """Returns active (non-revoked) tokens for an account, newest first."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id::text, client_label, scope, last_used, created_at
            FROM public.ory_client_tokens
            WHERE account_id = $1::uuid AND revoked_at IS NULL
              AND client_label IS DISTINCT FROM $2
            ORDER BY created_at DESC
            """,
            account_id, ON_BEHALF_LABEL,
        )
    return [dict(r) for r in rows]


# WP-578 F29: the on-behalf /diagnose save is gone (variant G, 06.12). The label and TTL stay
# until WP-262 removes ict_ tokens: the readers above must keep ignoring a narrow token that
# was issued before the removal and never revoked.
ON_BEHALF_LABEL = "diagnose-on-behalf"
ON_BEHALF_TTL_MINUTES = 10
