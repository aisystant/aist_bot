"""
Migration 059: allow content_type 'lesson_practice' in learning.marathon_queue.

The bot writes 'lesson_practice' for every marathon day, but migration 025 creates the
table with CHECK (content_type IN ('lesson', 'practice', 'checkin')). Production was
widened outside this repository; a database built from 025 (the pilot bot) rejects every
new schedule row, so neither a new marathon nor a resume from pause works there.

Idempotent: no DDL when the constraint already allows 'lesson_practice' (production).

Manual run:
    LEARNING_DATABASE_URL=<dsn> python -m db.migrations.059_wp7_marathon_queue_lesson_practice
"""

import asyncio
import os

import asyncpg


async def migrate_if_needed(pool: asyncpg.Pool) -> bool:
    """Widen the content_type check. Returns True if it was changed."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            checks = await conn.fetch(
                """
                SELECT conname, pg_get_constraintdef(oid) AS definition
                FROM pg_constraint
                WHERE conrelid = to_regclass('learning.marathon_queue')
                  AND contype = 'c' AND pg_get_constraintdef(oid) LIKE '%content_type%'
                """
            )
            outdated = [row["conname"] for row in checks if "lesson_practice" not in row["definition"]]
            if not outdated:
                return False
            for name in outdated:
                quoted = name.replace('"', '""')
                await conn.execute(f'ALTER TABLE learning.marathon_queue DROP CONSTRAINT "{quoted}"')
            await conn.execute(
                """
                ALTER TABLE learning.marathon_queue
                ADD CONSTRAINT marathon_queue_content_type_check
                CHECK (content_type IN ('lesson', 'practice', 'checkin', 'lesson_practice'))
                """
            )
    return True


async def _main() -> None:
    pool = await asyncpg.create_pool(os.environ["LEARNING_DATABASE_URL"])
    try:
        print("changed" if await migrate_if_needed(pool) else "nothing to do")
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(_main())
