"""Deliver missed check-in reminders through the Notification Center (WP-568).

The stage rules stay in core.checkin_nudge; this module only picks who delivers a due
reminder. A pin in the event journal is written before the release is submitted: from
then on the center alone owns this reminder, whatever happens to the setting or the
network, and the bot queue drops a row with the same key. Until the pin nothing was
submitted, so any failure leaves the reminder to the bot queue.

When the center reports the delivery, the usual notification_sent record is written
under the usual key. The second reminder is counted from that record, as before.

NC_CHECKIN_REMINDER_CHATS turns the route on: a comma-separated list of chat ids, or
"all". The key is the one of the weekly digest (NC_MARATHON_DIGEST_*). Reminders
already handed over are followed up whatever the setting says.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from uuid import uuid4

from core.checkin_nudge import STAGE_TEXTS, journal_key
from core.marathon_digest_delivery import DigestDeliveryError, SignedCenter, _linked_account
from core.nc_preferences import MARATHON_REMINDERS
from core.notification_service import live_queue_statuses
from db.queries.marathon_newcomer import get_checkin_episodes
from db.queries.notifications import (
    CHECKIN_REMINDER_JOURNAL_TYPE,
    CHECKIN_REMINDER_PIN,
    checkin_reminder_closed_id,
    checkin_reminder_pin_id,
    get_unconfirmed_checkin_reminders,
    insert_domain_event_direct,
    is_checkin_reminder_pinned,
    try_insert_notification,
)

logger = logging.getLogger(__name__)

STATUS_BATCH = 50  # the center's limit per status request
# A stage window (two more days) plus the three days the center keeps retrying one message.
CONFIRM_WITHIN = timedelta(days=6)

# The center will not deliver this release, and asking again cannot change that.
_FINAL_REFUSALS = frozenset({"kind_disabled", "not_subscribed", "no_channel"})


def plain_text(stage: int) -> tuple[str, str]:
    """Title and body without markup: the center delivers plain text."""
    title, body = STAGE_TEXTS[stage].split("\n\n", 1)
    return title.replace("*", ""), body


def _parse_chats(value: str) -> Optional[frozenset[int]]:
    """Chat ids from the setting; None means everyone."""
    if not value:
        return frozenset()
    if value == "all":
        return None
    items = [item.strip() for item in value.split(",")]
    if not all(re.fullmatch(r"[0-9]{1,19}", item) for item in items):
        logger.error("[CheckinReminder] NC_CHECKIN_REMINDER_CHATS is neither chat ids nor 'all': the bot queue sends")
        return frozenset()
    return frozenset(int(item) for item in items)


@dataclass(frozen=True)
class ReminderCenter(SignedCenter):
    chats: Optional[frozenset[int]] = frozenset()

    @classmethod
    def load(cls) -> Optional[ReminderCenter]:
        """The center with the chats the route is on for, or None when the center is not configured."""
        chats = _parse_chats(os.getenv("NC_CHECKIN_REMINDER_CHATS", "").strip())
        try:
            base = SignedCenter.from_env()
        except DigestDeliveryError as exc:
            if chats != frozenset():
                logger.error("[CheckinReminder] %s: the bot queue sends", exc)
            return None
        return cls(base.base_url, base.key_id, base.secret, base.sender_id, chats)

    def covers(self, chat_id: int) -> bool:
        return self.chats is None or chat_id in self.chats

    async def subscribe(self, account_id: str) -> None:
        """Terms-of-use subscription; the center never revives one the person cancelled."""
        status, reply = await self._post(
            "/internal/platform-subscriptions", {"account_id": account_id, "kind": MARATHON_REMINDERS}
        )
        if status != 200 or reply.get("subscribed") is not True:
            raise DigestDeliveryError(f"subscription was not confirmed ({status})")

    async def submit(self, account_id: str, release_key: str, stage: int) -> str:
        """Hand one reminder over. Returns 'accepted' or the center's final refusal."""
        title, body = plain_text(stage)
        status, reply = await self._post(
            "/v1/releases",
            {
                "account_id": account_id,
                "kind": MARATHON_REMINDERS,
                "release_key": release_key,
                "payload": {"title": title, "body": body},
            },
        )
        if status in (200, 201) and isinstance(reply.get("release_id"), str):
            return "accepted"
        if status == 409 and reply.get("error") == "release_key_conflict":
            return "accepted"  # accepted earlier with another wording of the same reminder
        if status == 422 and reply.get("error") in _FINAL_REFUSALS:
            return reply["error"]
        raise DigestDeliveryError(f"reminder release was not confirmed ({status})")

    async def statuses(self, release_keys: list[str]) -> dict[str, dict]:
        status, reply = await self._post("/v1/releases/status", {"release_keys": release_keys})
        results = reply.get("results")
        if status != 200 or not isinstance(results, list):
            raise DigestDeliveryError(f"release status was not answered ({status})")
        return {item["release_key"]: item for item in results}


async def hand_over(
    center: Optional[ReminderCenter], chat_id: int, episode_start: date, stage: int, until: date
) -> bool:
    """True when the center owns this reminder, so the bot must not send it itself.

    `until` is the last day this stage may still be sent.
    """
    key = journal_key(chat_id, episode_start, stage)
    if await is_checkin_reminder_pinned(key):
        return True
    if center is None or not center.covers(chat_id):
        return False
    account_id = await _linked_account(chat_id)
    if account_id is None or await live_queue_statuses(key):
        return False
    try:
        await center.subscribe(account_id)
    except DigestDeliveryError as exc:
        logger.warning("[CheckinReminder] %s: the bot queue sends this reminder", exc)
        return False

    release_key = f"checkin-reminder:{uuid4().hex}"
    pinned = await insert_domain_event_direct(
        "aist-bot",
        checkin_reminder_pin_id(key),
        CHECKIN_REMINDER_PIN,
        "v1",
        datetime.now(timezone.utc),
        account_id,
        {
            "journal_key": key,
            "chat_id": chat_id,
            "episode_start": episode_start.isoformat(),
            "stage": stage,
            "until": until.isoformat(),
            "release_key": release_key,
            "sender_id": center.sender_id,
        },
    )
    if pinned:
        await _submit(center, key, account_id, release_key, stage)
    return True


async def _submit(center: ReminderCenter, key: str, account_id: str, release_key: str, stage: int) -> None:
    """Submit a pinned reminder; after a failure confirm_deliveries repeats it with the same release key."""
    if await live_queue_statuses(key) - {"queued"}:
        # Another bot instance took its own row to Telegram before the pin appeared. A row
        # still queued is harmless: the drain sees the pin.
        logger.warning("[CheckinReminder] stage %s is already with the bot queue, not submitted", stage)
        return
    try:
        outcome = await center.submit(account_id, release_key, stage)
    except DigestDeliveryError as exc:
        logger.warning("[CheckinReminder] stage %s will be resubmitted: %s", stage, exc)
        return
    logger.info("[CheckinReminder] stage %s handed to the center: %s", stage, outcome)
    if outcome in _FINAL_REFUSALS:
        await _close(key, account_id, outcome)


async def _close(key: str, account_id: str, reason: str) -> None:
    """Stop following this reminder up: it will not be delivered."""
    await insert_domain_event_direct(
        "aist-bot", checkin_reminder_closed_id(key), "marathon_nudge_center_closed", "v1",
        datetime.now(timezone.utc), account_id, {"reason": reason},
    )


async def confirm_deliveries(center: ReminderCenter, today: date) -> None:
    """Journal what the center delivered and resubmit the reminders it never received.

    `today` is the Moscow date. A lost reminder is repeated only inside its stage window
    and only while the person still has not checked in.
    """
    since = datetime.now(timezone.utc) - CONFIRM_WITHIN
    pins = [pin for pin in await get_unconfirmed_checkin_reminders(since) if pin["sender_id"] == center.sender_id]
    lost = []
    for start in range(0, len(pins), STATUS_BATCH):
        batch = pins[start:start + STATUS_BATCH]
        statuses = await center.statuses([pin["release_key"] for pin in batch])
        for pin in batch:
            status = statuses.get(pin["release_key"], {})
            if status.get("delivery") == "sent":
                await try_insert_notification(
                    pin["chat_id"], CHECKIN_REMINDER_JOURNAL_TYPE, pin["journal_key"],
                    delivered_via="notification_center",
                )
            elif status.get("state") == "unknown_key":
                lost.append(pin)
    if not lost:
        return
    still_open = {(e["user_id"], e["episode_start"]) for e in await get_checkin_episodes(today)}
    for pin in lost:
        account_id = str(pin["account_id"])
        if (pin["chat_id"], pin["episode_start"]) not in still_open:
            await _close(pin["journal_key"], account_id, "episode_closed")
        elif today > pin["until"]:
            logger.error("[CheckinReminder] stage %s is out of date and the center never confirmed receiving it", pin["stage"])
            await _close(pin["journal_key"], account_id, "never_submitted")
        else:
            await _submit(center, pin["journal_key"], account_id, pin["release_key"], pin["stage"])
