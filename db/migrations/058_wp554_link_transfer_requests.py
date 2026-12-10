"""
Migration 058: link_transfer_requests — pending moves of an account to another Telegram (WP-554 F17).

An Ory login in Telegram T2 for an account that belongs to Telegram T1 asks T1 to confirm the move.
One row per request; open while decided_at IS NULL, at most one open request per account.

Columns:
  id          request id (also in the T1 buttons' callback data)
  account_id  the account (Ory UUID)
  from_chat   Telegram that holds the account now (T1)
  to_chat     Telegram that asked for it (T2)
  created_at  time of the login in T2
  decided_at  when the request was answered or expired
  decision    yes | no | expired | superseded

Used only with LINK_TRANSFER_ENABLED=true. The production bot role cannot create tables: the database owner
applies this DDL before the flag is switched on.

Manual run:
    python -m db.migrations.058_wp554_link_transfer_requests
"""

import asyncio

import asyncpg

DDL = """
CREATE TABLE development.link_transfer_requests (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    account_id UUID NOT NULL,
    from_chat BIGINT NOT NULL,
    to_chat BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    decided_at TIMESTAMPTZ,
    decision TEXT CHECK (decision IN ('yes', 'no', 'expired', 'superseded')),
    CHECK ((decided_at IS NULL) = (decision IS NULL)),
    CHECK (from_chat <> to_chat)
);
CREATE UNIQUE INDEX link_transfer_requests_open_account_idx
    ON development.link_transfer_requests (account_id) WHERE decided_at IS NULL;
CREATE INDEX link_transfer_requests_open_created_idx
    ON development.link_transfer_requests (created_at) WHERE decided_at IS NULL;
"""


async def migrate_if_needed(pool: asyncpg.Pool) -> bool:
    async with pool.acquire() as conn:
        exists = await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM information_schema.tables
                WHERE table_schema = 'development' AND table_name = 'link_transfer_requests'
            )
            """
        )
        if exists:
            return False
        await conn.execute(DDL)
        return True


async def main() -> None:
    from db.connection import get_pool

    created = await migrate_if_needed(await get_pool())
    print("link_transfer_requests created" if created else "link_transfer_requests already exists")


if __name__ == "__main__":
    asyncio.run(main())
