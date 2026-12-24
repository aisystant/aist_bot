"""resume_marathon against real PostgreSQL: a private disposable cluster, never a supplied DSN.

A mock cannot catch the failure this covers: the old schedule query was rejected by the
server (`date + bigint`), so nobody could leave the pause and the bot stayed silent.
"""

import importlib
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import subprocess
import tempfile

import asyncpg
import pytest
import pytest_asyncio

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000000:AAFakeTokenForTests")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-fake-test-key")

from db.queries import marathon_newcomer as marathon  # noqa: E402 -- env before bot imports

MSK = timezone(timedelta(hours=3))
USER = 42
widen_check = importlib.import_module("db.migrations.059_wp7_marathon_queue_lesson_practice")

# Columns and constraints resume_marathon touches, as in migration 025 and production.
SCHEMA = """
CREATE SCHEMA learning;
CREATE TABLE learning.marathon_progress (
    user_id BIGINT PRIMARY KEY, current_day INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE learning.marathon_queue (
    id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL,
    day_number INTEGER NOT NULL CHECK (day_number BETWEEN 1 AND 14),
    content_type TEXT NOT NULL CHECK (content_type IN ('lesson', 'practice', 'checkin')), content_text TEXT,
    status TEXT NOT NULL DEFAULT 'pending', scheduled_at TIMESTAMPTZ NOT NULL,
    sent_at TIMESTAMPTZ, error TEXT, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (user_id, day_number, content_type)
);
CREATE TABLE learning.marathon_activity (
    user_id BIGINT NOT NULL, activity_date DATE NOT NULL, action_type TEXT NOT NULL,
    raw_count INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (user_id, activity_date, action_type)
);
"""


def _postgres_bin() -> Path:
    candidates = [Path("/usr/lib/postgresql/16/bin"), Path("/opt/homebrew/opt/postgresql@16/bin")]
    if shutil.which("postgres"):
        candidates.insert(0, Path(shutil.which("postgres")).resolve().parent)  # NixOS links into the store
    for directory in candidates:
        if (directory / "initdb").is_file() and (directory / "pg_ctl").is_file():
            return directory
    pytest.skip("PostgreSQL server binaries required for disposable SQL tests")


@pytest.fixture(scope="module")
def postgres():
    binaries = _postgres_bin()
    with tempfile.TemporaryDirectory(prefix="marathon-pg-", dir="/tmp") as temporary:
        root = Path(temporary)
        data = root / "data"
        subprocess.run([binaries / "initdb", "-D", data, "--auth=trust", "-U", "marathon_test"],
                       check=True, capture_output=True)
        with (data / "postgresql.conf").open("a") as config:
            config.write(f"\nlisten_addresses = ''\nunix_socket_directories = '{root}'\n")
        pg_ctl = [binaries / "pg_ctl", "-D", data, "-w"]
        subprocess.run([*pg_ctl, "-l", root / "postgres.log", "start"], check=True, capture_output=True)
        try:
            yield {"host": str(root), "database": "postgres", "user": "marathon_test"}
        finally:
            subprocess.run([*pg_ctl, "-m", "immediate", "stop"], check=True, capture_output=True)


@pytest_asyncio.fixture
async def pool(postgres, monkeypatch):
    pool = await asyncpg.create_pool(**postgres, server_settings={"timezone": "GMT"})
    await pool.execute("DROP SCHEMA IF EXISTS learning CASCADE")
    await pool.execute(SCHEMA)
    assert await widen_check.migrate_if_needed(pool) is True
    assert await widen_check.migrate_if_needed(pool) is False  # production: already widened

    async def get_pool():
        return pool

    monkeypatch.setattr(marathon, "get_learning_pool", get_pool)
    yield pool
    await pool.close()


async def _seed(pool, *, status="paused", current_day=4, sent_days=(), pending_days=()):
    await pool.execute(
        "INSERT INTO learning.marathon_progress (user_id, current_day, status) VALUES ($1, $2, $3)",
        USER, current_day, status,
    )
    long_ago = datetime(2026, 11, 24, 1, 0, tzinfo=timezone.utc)
    for row_status, days in (("sent", sent_days), ("pending", pending_days)):
        for day in days:
            await pool.execute(
                """INSERT INTO learning.marathon_queue
                   (user_id, day_number, content_type, status, scheduled_at)
                   VALUES ($1, $2, 'lesson_practice', $3, $4)""",
                USER, day, row_status, long_ago,
            )


async def _lessons(pool, status):
    return await pool.fetch(
        """SELECT day_number, scheduled_at FROM learning.marathon_queue
           WHERE user_id = $1 AND status = $2 AND content_type = 'lesson_practice'
           ORDER BY day_number""",
        USER, status,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_days", [range(5, 15), ()], ids=["queue kept", "queue cleared"])
async def test_resume_schedules_remaining_days(pool, pending_days):
    await _seed(pool, sent_days=range(1, 5), pending_days=pending_days)

    assert await marathon.resume_marathon(USER, "04:00") is True

    assert await pool.fetchval("SELECT status FROM learning.marathon_progress") == "active"
    lessons = await _lessons(pool, "pending")
    assert [row["day_number"] for row in lessons] == list(range(5, 15))
    tomorrow = datetime.now(MSK).date() + timedelta(days=1)
    assert [row["scheduled_at"].astimezone(MSK).replace(tzinfo=None) for row in lessons] == [
        datetime(tomorrow.year, tomorrow.month, tomorrow.day, 4, 0) + timedelta(days=offset)
        for offset in range(10)
    ]
    checkins = await pool.fetch(
        """SELECT scheduled_at, content_text FROM learning.marathon_queue
           WHERE content_type = 'checkin' ORDER BY day_number"""
    )
    assert len(checkins) == 11 and all(row["content_text"] for row in checkins)  # day 4 and 5..14
    assert checkins[1]["scheduled_at"] - lessons[0]["scheduled_at"] == timedelta(hours=14)
    assert lessons[0]["scheduled_at"] - checkins[0]["scheduled_at"] == timedelta(hours=10)
    assert [row["day_number"] for row in await _lessons(pool, "sent")] == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_resume_before_first_lesson_starts_from_day_one(pool):
    await _seed(pool, current_day=1)

    assert await marathon.resume_marathon(USER, "09:30") is True

    lessons = await _lessons(pool, "pending")
    assert [row["day_number"] for row in lessons] == list(range(1, 15))


@pytest.mark.asyncio
async def test_resume_after_last_lesson_keeps_its_checkin(pool):
    await _seed(pool, current_day=14, sent_days=range(1, 15))

    assert await marathon.resume_marathon(USER) is True

    pending = await pool.fetch(
        "SELECT day_number, content_type FROM learning.marathon_queue WHERE status = 'pending'"
    )
    assert [tuple(row) for row in pending] == [(14, "checkin")]


@pytest.mark.asyncio
async def test_resume_without_pause_changes_nothing(pool):
    await _seed(pool, status="active", pending_days=(5,))

    assert await marathon.resume_marathon(USER) is False

    assert [row["day_number"] for row in await _lessons(pool, "pending")] == [5]
    assert await pool.fetchval("SELECT count(*) FROM learning.marathon_activity") == 0
