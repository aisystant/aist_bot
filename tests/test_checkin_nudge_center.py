"""WP-568: the missed check-in reminder goes through the Notification Center.

The journal is a real temporary PostgreSQL table (PG_BIN locates the server binaries);
the center is an in-memory fake behind the signed HTTP call.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import asyncpg
import pytest

import core.checkin_nudge_center as route
import core.nc_preferences as ncp
import core.notification_service as service
import core.scheduler as scheduler
import db.queries.marathon_newcomer as newcomer
import db.queries.notifications as journal
from core.checkin_nudge import STAGE_TEXTS, journal_key
from core.marathon_digest_delivery import DigestDeliveryError, SignedCenter
from tests.test_nc_preferences import pg_dsn  # noqa: F401  (shared fixture)

CHAT = 42
ACCOUNT = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
SENDER = "dddddddd-1111-4111-8111-dddddddddddd"
TODAY = datetime.now(scheduler.MOSCOW_TZ).replace(hour=10, minute=0, second=0, microsecond=0)
MISSED = TODAY.date() - timedelta(days=1)
KEY = journal_key(CHAT, MISSED, 1)


class FakeCenter:
    """Answers the three signed routes the way the center does."""

    def __init__(self):
        self.releases: dict[str, dict] = {}
        self.delivery = "pending"
        self.refusal: str | None = None
        self.down: set[str] = set()
        self.calls: list[str] = []

    async def post(self, path: str, body: dict):
        self.calls.append(path)
        if path in self.down:
            raise DigestDeliveryError("down")
        if path == "/internal/platform-subscriptions":
            return 200, {"subscribed": True, "created": True}
        if path == "/v1/releases":
            if self.refusal:
                return 422, {"error": self.refusal}
            duplicate = body["release_key"] in self.releases
            self.releases.setdefault(body["release_key"], body)
            return (200 if duplicate else 201), {"release_id": "r1", "duplicate": duplicate}
        assert path == "/v1/releases/status"
        assert len(body["release_keys"]) <= 50
        return 200, {"results": [
            {"release_key": key, "state": "accepted", "delivery": self.delivery}
            if key in self.releases else {"release_key": key, "state": "unknown_key", "delivery": None}
            for key in body["release_keys"]
        ]}


@pytest.fixture
async def world(pg_dsn, monkeypatch):  # noqa: F811
    pool = await asyncpg.create_pool(pg_dsn, min_size=1, max_size=2)
    await pool.execute("""
        DROP TABLE IF EXISTS public.domain_event;
        CREATE TABLE public.domain_event (
            id bigserial PRIMARY KEY, source text NOT NULL, external_id text NOT NULL, event_type text NOT NULL,
            schema_version text NOT NULL, occurred_at timestamptz NOT NULL, account_id uuid,
            payload jsonb NOT NULL, UNIQUE (source, external_id));
        DROP SCHEMA IF EXISTS development CASCADE; CREATE SCHEMA development;
        CREATE TABLE development.notification_queue (
            id SERIAL PRIMARY KEY, chat_id BIGINT NOT NULL, notification_class TEXT NOT NULL, payload JSONB NOT NULL,
            priority INTEGER NOT NULL, dedup_key TEXT, journal_key TEXT, journal_type TEXT,
            status TEXT NOT NULL DEFAULT 'queued', reason TEXT, scheduled_at TIMESTAMP DEFAULT NOW(),
            locked_at TIMESTAMP, attempts INTEGER DEFAULT 0, created_at TIMESTAMP DEFAULT NOW(), sent_at TIMESTAMP);
        CREATE TABLE development.user_state (chat_id BIGINT PRIMARY KEY, bot_blocked BOOLEAN);
        CREATE TABLE development.nudge_receipt (queue_id INT, status TEXT, delivered_at TIMESTAMP)""")
    center = FakeCenter()
    center.pool = pool
    center.sent_by_bot = []
    center.episodes = [{"user_id": CHAT, "episode_start": MISSED}]
    center.now = TODAY

    async def post(_self, path, body):
        return await center.post(path, body)

    async def episodes(_today):
        return center.episodes

    monkeypatch.setattr(journal, "get_learning_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(journal, "resolve_ory_id_from_chat", AsyncMock(return_value=ACCOUNT))
    monkeypatch.setattr(SignedCenter, "_post", post)
    monkeypatch.setattr(route, "_linked_account", AsyncMock(return_value=ACCOUNT))
    monkeypatch.setattr(service, "get_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(ncp, "decide_or_allow", AsyncMock(return_value="allow"))
    monkeypatch.setattr(route, "get_checkin_episodes", episodes)
    monkeypatch.setattr(newcomer, "get_checkin_episodes", episodes)
    monkeypatch.setattr(newcomer, "was_activity_batch_done", AsyncMock(return_value=True))
    monkeypatch.setattr(scheduler, "_bot_token", "token")
    monkeypatch.setattr(scheduler, "moscow_now", lambda: center.now)
    monkeypatch.setenv("NC_CHECKIN_REMINDER_CHATS", str(CHAT))
    monkeypatch.setenv("NC_CENTER_BASE_URL", "https://center.test")
    monkeypatch.setenv("NC_MARATHON_DIGEST_KEY_ID", "nck_synthetic000000000")
    monkeypatch.setenv("NC_MARATHON_DIGEST_SECRET", "A" * 43)
    monkeypatch.setenv("NC_MARATHON_DIGEST_SENDER_ID", SENDER)
    try:
        yield center
    finally:
        await pool.close()


async def open_pins():
    return await journal.get_unconfirmed_checkin_reminders(datetime.now(timezone.utc) - timedelta(days=1))


async def drain(world, error: Exception | None = None):
    """Deliver the bot queue; the transport records every call, then optionally fails."""
    async def transport(chat_id, _spec):
        world.sent_by_bot.append(chat_id)
        if error:
            raise error

    await service.drain(transport)


async def queue_rows(world):
    return [tuple(r) for r in await world.pool.fetch(
        "SELECT journal_key, status FROM development.notification_queue ORDER BY id")]


async def test_reminder_goes_to_the_center_once_and_never_to_the_queue(world):
    await scheduler._send_marathon_nudges()
    await scheduler._send_marathon_nudges()
    assert await queue_rows(world) == []
    assert world.calls.count("/v1/releases") == 1
    (release,) = world.releases.values()
    assert (release["account_id"], release["kind"]) == (ACCOUNT, "marathon_reminders")
    assert release["payload"]["title"] == "🌤 Небольшая пауза"
    assert re.fullmatch(r"checkin-reminder:[0-9a-f]{32}", release["release_key"])


async def test_second_reminder_waits_for_a_confirmed_first_one(world):
    await scheduler._send_marathon_nudges()
    world.now = TODAY + timedelta(days=3)
    await scheduler._send_marathon_nudges()
    assert len(world.releases) == 1  # the first one is still pending: no second

    world.now = TODAY
    world.delivery = "sent"
    await scheduler._confirm_center_checkin_nudges()
    assert await journal.get_notification_sent_at(KEY) is not None

    world.now = TODAY + timedelta(days=2)
    await scheduler._send_marathon_nudges()
    assert len(world.releases) == 1
    world.now = TODAY + timedelta(days=3)
    await scheduler._send_marathon_nudges()
    assert [r["payload"]["title"] for r in world.releases.values()] == ["🌤 Небольшая пауза", "🤝 Проверка связи"]
    assert await queue_rows(world) == []


@pytest.mark.parametrize("delivery", ["pending", "unknown", "blocked", "failed", "no_channel"])
async def test_only_a_sent_outcome_is_journaled(world, delivery):
    await scheduler._send_marathon_nudges()
    world.delivery = delivery
    await scheduler._confirm_center_checkin_nudges()
    assert await journal.get_notification_sent_at(KEY) is None


@pytest.mark.parametrize("case", ["route off", "other chat", "no account", "bad setting", "center down"])
async def test_everyone_else_keeps_the_bot_queue(world, monkeypatch, case):
    if case == "route off":
        monkeypatch.delenv("NC_CHECKIN_REMINDER_CHATS")
    elif case == "other chat":
        monkeypatch.setenv("NC_CHECKIN_REMINDER_CHATS", "7,8")
    elif case == "no account":
        route._linked_account.return_value = None
    elif case == "bad setting":
        monkeypatch.setenv("NC_CHECKIN_REMINDER_CHATS", "everyone")
    else:
        world.down = {"/internal/platform-subscriptions"}
    await scheduler._send_marathon_nudges()
    assert await queue_rows(world) == [(KEY, "queued")]
    assert world.releases == {} and not await journal.is_checkin_reminder_pinned(KEY)


async def test_all_opens_the_route_for_every_linked_person(world, monkeypatch):
    monkeypatch.setenv("NC_CHECKIN_REMINDER_CHATS", "all")
    await scheduler._send_marathon_nudges()
    assert len(world.releases) == 1


@pytest.mark.parametrize("days_later", [0, 2])
async def test_lost_submission_is_repeated_within_the_stage_window(world, days_later):
    world.down = {"/v1/releases"}
    await scheduler._send_marathon_nudges()
    assert await queue_rows(world) == []  # the center may have taken it: a direct copy could be a duplicate
    world.down = set()
    world.now = TODAY + timedelta(days=days_later)
    await scheduler._confirm_center_checkin_nudges()
    await scheduler._confirm_center_checkin_nudges()
    assert len(world.releases) == 1


@pytest.mark.parametrize("case", ["checked in", "window over"])
async def test_lost_submission_is_dropped_when_it_is_out_of_date(world, case):
    world.down = {"/v1/releases"}
    await scheduler._send_marathon_nudges()
    world.down = set()
    if case == "checked in":
        world.episodes = []
    else:
        world.now = TODAY + timedelta(days=3)
    await scheduler._confirm_center_checkin_nudges()
    assert world.releases == {}
    assert await open_pins() == []


@pytest.mark.parametrize("refusal", ["kind_disabled", "not_subscribed", "no_channel"])
async def test_the_persons_refusal_in_the_center_is_not_bypassed(world, refusal):
    world.refusal = refusal
    await scheduler._send_marathon_nudges()
    assert await queue_rows(world) == []
    assert world.releases == {} and await open_pins() == []


async def test_turning_the_route_off_does_not_repeat_a_handed_over_reminder(world, monkeypatch):
    await scheduler._send_marathon_nudges()
    monkeypatch.delenv("NC_CHECKIN_REMINDER_CHATS")
    world.now = TODAY + timedelta(days=1)
    world.delivery = "sent"
    await scheduler._send_marathon_nudges()
    assert await queue_rows(world) == []
    assert await journal.get_notification_sent_at(KEY) is not None  # still followed up


async def test_row_already_queued_when_the_route_opens_is_sent_once(world, monkeypatch):
    monkeypatch.delenv("NC_CHECKIN_REMINDER_CHATS")
    await scheduler._send_marathon_nudges()
    monkeypatch.setenv("NC_CHECKIN_REMINDER_CHATS", "all")
    await scheduler._send_marathon_nudges()
    await drain(world)
    assert world.sent_by_bot == [CHAT] and world.releases == {}


async def test_row_with_an_unknown_outcome_is_not_repeated_by_the_center(world):
    world.down = {"/internal/platform-subscriptions"}
    await scheduler._send_marathon_nudges()
    await drain(world, RuntimeError("connection reset"))
    world.down = set()
    world.now = TODAY + timedelta(days=1)
    await scheduler._send_marathon_nudges()
    assert await queue_rows(world) == [(KEY, "unknown")] and world.releases == {}


async def test_row_queued_by_another_instance_during_the_hand_over_is_dropped(world, monkeypatch):
    real_statuses = service.live_queue_statuses
    first_look = [set()]

    async def statuses(key):  # the other instance queues its row right after the first look
        return first_look.pop() if first_look else await real_statuses(key)

    await service.enqueue(CHAT, service.CLASS_CAPPED, {"text": "x"}, dedup_key=KEY,
                          journal_key=KEY, journal_type="marathon_nudge")
    monkeypatch.setattr(route, "live_queue_statuses", statuses)
    await scheduler._send_marathon_nudges()
    await drain(world)
    assert world.sent_by_bot == [] and len(world.releases) == 1
    assert await queue_rows(world) == [(KEY, "suppressed")]


async def test_row_already_in_transport_wins_over_the_pin(world, monkeypatch):
    statuses = AsyncMock(side_effect=[set(), {"sending"}])
    monkeypatch.setattr(route, "live_queue_statuses", statuses)
    await scheduler._send_marathon_nudges()
    assert world.releases == {}


async def test_status_is_asked_in_batches_the_center_accepts(world, monkeypatch):
    monkeypatch.setenv("NC_CHECKIN_REMINDER_CHATS", "all")
    world.episodes = [{"user_id": chat, "episode_start": MISSED} for chat in range(1, 61)]
    await scheduler._send_marathon_nudges()
    world.delivery = "sent"
    await scheduler._confirm_center_checkin_nudges()
    assert world.calls.count("/v1/releases/status") == 2 and await open_pins() == []


async def test_one_failing_person_does_not_stop_the_others(world, monkeypatch):
    world.episodes = [{"user_id": 7, "episode_start": MISSED}, {"user_id": CHAT, "episode_start": MISSED}]
    monkeypatch.setenv("NC_CHECKIN_REMINDER_CHATS", "all")
    route._linked_account.side_effect = [OSError("database"), ACCOUNT]
    await scheduler._send_marathon_nudges()
    assert len(world.releases) == 1


def test_center_texts_carry_no_markup():
    for stage in STAGE_TEXTS:
        title, body = route.plain_text(stage)
        assert "*" not in title + body and "\n" not in title


async def test_unconfirmed_list_skips_old_pins(world):
    await scheduler._send_marathon_nudges()
    now = datetime.now(timezone.utc)
    (pin,) = await journal.get_unconfirmed_checkin_reminders(now - timedelta(days=1))
    assert (pin["chat_id"], pin["episode_start"], pin["stage"], pin["journal_key"]) == (CHAT, MISSED, 1, KEY)
    assert await journal.get_unconfirmed_checkin_reminders(now + timedelta(minutes=1)) == []
