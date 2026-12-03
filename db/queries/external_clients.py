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


# WP-578 F29 p.8 (V1, DS-my-strategy inbox/WP-578/DRR-f29-on-behalf-self-assessment.md):
# a one-call token that lets the bot save the participant's own /diagnose answers when they
# have not connected the account. The gateway lets this scope reach exactly one tool and marks
# the record (gateway-mcp src/ict-scope.ts); the caller revokes the token right after the call.
ON_BEHALF_SCOPE = "cp_assessment:write"
ON_BEHALF_LABEL = "diagnose-on-behalf"
ON_BEHALF_DAILY_LIMIT = 3


ON_BEHALF_TTL_MINUTES = 10  # a token the bot failed to revoke still dies by itself


async def issue_on_behalf_token(chat_id: int, account_id: str, access_hash: str, refresh_hash: str) -> Optional[str]:
    """Store a narrow token for one save; None when the account already got the daily limit."""
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        # Serialise issuance per account so a double tap cannot pass the daily limit.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"on-behalf:{account_id}")
        token_id = await conn.fetchval(
            """
            INSERT INTO public.ory_client_tokens
              (account_id, access_token_hash, refresh_token_hash, scope, client_label, computed_tier, chat_id)
            SELECT $1::uuid, $2, $3, $4, $5, 'T1', $6
            WHERE (
                SELECT count(*) FROM public.ory_client_tokens
                WHERE account_id = $1::uuid AND client_label = $5
                  AND created_at > (NOW() AT TIME ZONE 'utc') - INTERVAL '24 hours'
            ) < $7
            RETURNING id::text
            """,
            account_id, access_hash, refresh_hash, ON_BEHALF_SCOPE, ON_BEHALF_LABEL, chat_id,
            ON_BEHALF_DAILY_LIMIT,
        )
    return token_id


async def revoke_on_behalf_token(token_id: str) -> None:
    """Revoke one on-behalf token by id (idempotent; never touches an external client's token)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE public.ory_client_tokens SET revoked_at = NOW() "
            "WHERE id = $1::uuid AND client_label = $2 AND revoked_at IS NULL",
            token_id, ON_BEHALF_LABEL,
        )
