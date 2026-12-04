"""
Migration 056: nc_kind_state — local mirror of Notification Center switches (WP-568 F19 E4b).

One row per (chat, kind) for the pilot nudge kinds. The center's answer is the
truth while it answers; the mirror is read only when the center is down, and
holds a "do not send this" press until the center has confirmed it.

Columns:
  state           allow | suppress — last known answer or the press
  source          center | button — who set state
  pending_sync    true while a press has not been confirmed by the center
  pressed_at      time of the press (sent to the center; a later switch change wins)
  attempts        failed resend attempts of the pending press
  next_retry_at   when the scheduler resends the pending press
  last_attempt_at last resend attempt (cooldown for the immediate resend)
  alerted_at      when the "waiting over 7 days" error was logged

No message text and no account id are stored.

Manual run:
    python -m db.migrations.056_wp568_nc_kind_state
"""

import asyncio

import asyncpg


async def migrate_if_needed(pool: asyncpg.Pool) -> bool:
    async with pool.acquire() as conn:
        exists = await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM information_schema.tables
                WHERE table_schema = 'development' AND table_name = 'nc_kind_state'
            )
            """
        )
        if exists:
            return False
        await conn.execute(
            """
            CREATE TABLE development.nc_kind_state (
                chat_id BIGINT NOT NULL,
                kind TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('allow', 'suppress')),
                source TEXT NOT NULL CHECK (source IN ('center', 'button')),
                pending_sync BOOLEAN NOT NULL DEFAULT false,
                pressed_at TIMESTAMPTZ,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_retry_at TIMESTAMPTZ,
                last_attempt_at TIMESTAMPTZ,
                alerted_at TIMESTAMPTZ,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (chat_id, kind),
                CHECK (NOT pending_sync OR (pressed_at IS NOT NULL AND state = 'suppress'))
            );
            CREATE INDEX nc_kind_state_pending_idx
                ON development.nc_kind_state (next_retry_at) WHERE pending_sync;
            """
        )
        return True


async def main() -> None:
    from db.connection import get_pool

    created = await migrate_if_needed(await get_pool())
    print("nc_kind_state created" if created else "nc_kind_state already exists")


if __name__ == "__main__":
    asyncio.run(main())
