"""
Migration 057: drop public.ory_login_links (WP-578 F29, variant G — contract step).

The table (migration 054) marked "this Telegram chat logged in to this Ory account" for the
on-behalf /diagnose save. That save was removed on 06.12 (PR #537); since then nothing writes
or reads the table. This drops it together with the rows it still holds.

Database: secrets (same pool as public.ory_tokens). In production the table belongs to the
database owner, so the owner runs this before the release that removes the cleanup in
db/queries/profile.py. On databases where the bot role owns the table (pilot) the startup
call drops it; where the table is already gone it is a no-op that needs no rights.

Manual run (as the owner, SECRETS_URL pointing to the secrets database):
    python -m db.migrations.057_wp578_drop_ory_login_links
"""

import asyncio

import asyncpg


async def _table_exists(conn: asyncpg.Connection) -> bool:
    return await conn.fetchval(
        """
        SELECT EXISTS (
            SELECT 1 FROM information_schema.tables
            WHERE table_schema = 'public' AND table_name = 'ory_login_links'
        )
        """
    )


async def migrate_if_needed(pool: asyncpg.Pool) -> bool:
    """Drop the table if it exists. Returns True when it was dropped."""
    async with pool.acquire() as conn:
        if not await _table_exists(conn):
            return False
        await conn.execute("DROP TABLE IF EXISTS public.ory_login_links")
        return True


async def main() -> None:
    from db.connection import get_secrets_pool

    dropped = await migrate_if_needed(await get_secrets_pool())
    print("ory_login_links dropped" if dropped else "ory_login_links already absent")


if __name__ == "__main__":
    asyncio.run(main())
