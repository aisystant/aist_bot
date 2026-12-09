"""Channel mention notifications through the notification center (WP-568 F30).

A mention is a user-facing message, so it goes only through the center (pilot
directive 05.12): the bot submits a release of kind ``channel_mention`` signed
with its own platform sender key, and the center delivers it back through the
bot to the account's linked Telegram chat. There is no direct fallback: when
the center is not configured or refuses the release, the mention is logged and
not sent.

Configuration (all required, otherwise mentions are not sent):
  NC_CHANNEL_MENTION_ENABLED   "true"
  NC_CENTER_BASE_URL           https URL of the center
  NC_CHANNEL_MENTION_KEY_ID    nck_… key id of the platform sender
  NC_CHANNEL_MENTION_SECRET    base64url secret of that key (43 chars)
  CHANNEL_MENTIONS_OWNER_CHAT_ID  Telegram id of the one person whose monitors
                               are served while the feature is owner-only
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from dataclasses import dataclass

import aiohttp
import asyncpg

from core.nc_delivery import _signature
from db.connection import get_persona_pool

logger = logging.getLogger(__name__)

KIND = "channel_mention"

# Refusals that end this mention for good: the same mention was already
# accepted, the person switched the kind off, is not subscribed, or has no
# deliverable channel. None of them is retried and none falls back to a
# direct send.
_FINAL_REFUSALS = {
    (409, "release_key_conflict"),
    (422, "kind_disabled"),
    (422, "not_subscribed"),
    (422, "no_channel"),
}


class MentionDeliveryError(RuntimeError):
    """A transport failure or an unexpected center answer. Never carries user data."""


def owner_chat_id() -> int | None:
    """Telegram id of the person served by the mention assistant, or None.

    Unset or invalid means nobody is served (fail-closed): the operator alert
    chat (DEVELOPER_CHAT_ID) is deliberately not used as a fallback, it is a
    different person since the account split of 08.12.
    """
    value = os.getenv("CHANNEL_MENTIONS_OWNER_CHAT_ID", "").strip()
    return int(value) if re.fullmatch(r"-?\d{1,20}", value) else None


@dataclass(frozen=True)
class MentionCenter:
    base_url: str
    key_id: str
    secret: bytes

    @classmethod
    def load(cls) -> MentionCenter | None:
        """Center client from the environment, or None when the feature is off."""
        if os.getenv("NC_CHANNEL_MENTION_ENABLED") != "true":
            return None
        base_url = os.getenv("NC_CENTER_BASE_URL", "").rstrip("/")
        key_id = os.getenv("NC_CHANNEL_MENTION_KEY_ID", "")
        encoded = os.getenv("NC_CHANNEL_MENTION_SECRET", "")
        if not (
            base_url.startswith("https://")
            and re.fullmatch(r"nck_[A-Za-z0-9]{16,64}", key_id)
            and re.fullmatch(r"[A-Za-z0-9_-]{43}", encoded)
        ):
            raise MentionDeliveryError("channel mention center configuration is incomplete")
        return cls(base_url, key_id, base64.urlsafe_b64decode(encoded + "="))

    async def submit(self, account_id: str, release_key: str, title: str, body: str) -> str:
        """Submit one mention. Returns "accepted" or the center's final refusal code."""
        raw = json.dumps(
            {
                "account_id": account_id,
                "kind": KIND,
                "release_key": release_key,
                "payload": {"title": title, "body": body},
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        timestamp = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "X-NC-Key-Id": self.key_id,
            "X-NC-Timestamp": timestamp,
            "X-NC-Signature": _signature(self.secret, self.key_id, timestamp, raw),
        }
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as session:
                async with session.post(
                    self.base_url + "/v1/releases", data=raw, headers=headers, allow_redirects=False
                ) as response:
                    status = response.status
                    reply = await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise MentionDeliveryError("channel mention center response unavailable") from exc
        if not isinstance(reply, dict):
            raise MentionDeliveryError("invalid channel mention center response")
        if status in (200, 201) and isinstance(reply.get("release_id"), str):
            return "accepted"
        error = reply.get("error")
        if (status, error) in _FINAL_REFUSALS:
            return str(error)
        raise MentionDeliveryError(f"channel mention release refused: {status} {error}")


def release_key(channel_id: int, message_id: int, chat_id: int) -> str:
    """One key per (channel message, recipient): a repeated update cannot double-send."""
    return f"channel-mention:{channel_id}:{message_id}:{chat_id}"


def plain_title_and_body(text: str) -> tuple[str, str]:
    """Split a rendered mention text into title and body for the center.

    The center delivers plain text (no parse mode), so the bold markup of the
    shared translation is dropped; the first paragraph becomes the title.
    """
    plain = text.replace("<b>", "").replace("</b>", "")
    title, _, body = plain.partition("\n\n")
    return _cut_utf16(title.strip(), 200), _cut_utf16(body.strip() or title.strip(), 3500)


def _cut_utf16(text: str, limit: int) -> str:
    """Cut to the center's limit, which counts UTF-16 units (JS string length)."""
    return text.encode("utf-16-le")[: 2 * limit].decode("utf-16-le", "ignore")


async def account_for_chat(chat_id: int) -> str | None:
    """The one MIM account linked to this Telegram chat, or None if not exactly one."""
    try:
        pool = await get_persona_pool()
        rows = await pool.fetch(
            "SELECT DISTINCT account_id FROM public.ory_identity WHERE telegram_id = $1 LIMIT 2",
            chat_id,
        )
    except (asyncpg.PostgresError, OSError, TimeoutError) as exc:
        raise MentionDeliveryError("mention account lookup unavailable") from exc
    return str(rows[0]["account_id"]) if len(rows) == 1 else None
