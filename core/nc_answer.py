"""Answer buttons for Notification Center releases (WP-568 F27, contract v2).

The center delivers a release of an answerable kind with `actions`: 2-3 options,
an answer token shared by every delivery attempt of that release, a deadline and
the current answer state. The bot draws the buttons only while the answer is
open and otherwise prints the state. A press goes back to the center, which
keeps the first answer and accepts it only from the chat the release was
delivered to. The bot never decides anything itself and never executes the
action: the sender (the platform gateway) polls the center for the answer.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Any

import aiohttp
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from i18n import t

logger = logging.getLogger(__name__)

ANSWER_CALLBACK_PREFIX = "nca:"
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{22}$")
_OPTION_ID_RE = re.compile(r"^[a-z0-9_]{1,12}$")
_LABEL_MAX = 32
# elsewhere: the request was first delivered to another chat, so presses here cannot count.
_STATES = ("open", "answered", "expired", "elsewhere")
# Telegram limits callback_data to 64 bytes; prefix + token + ":" + id is at most 39.
_CALLBACK_MAX_BYTES = 64


class InvalidActions(ValueError):
    """The center sent an `actions` block the bot cannot render safely."""


def parse_actions(raw: Any) -> dict[str, Any]:
    """Validate the `actions` block of a consume response; raise InvalidActions."""
    if not isinstance(raw, dict):
        raise InvalidActions("not_object")
    token = raw.get("answer_token")
    if not isinstance(token, str) or not _TOKEN_RE.match(token):
        raise InvalidActions("token")
    options = raw.get("options")
    if not isinstance(options, list) or not 2 <= len(options) <= 3:
        raise InvalidActions("options")
    seen: set[str] = set()
    parsed: list[dict[str, str]] = []
    for option in options:
        if not isinstance(option, dict):
            raise InvalidActions("option")
        option_id, label = option.get("id"), option.get("label")
        if not isinstance(option_id, str) or not _OPTION_ID_RE.match(option_id) or option_id in seen:
            raise InvalidActions("option_id")
        if not isinstance(label, str) or not label.strip() or len(label) > _LABEL_MAX:
            raise InvalidActions("label")
        seen.add(option_id)
        parsed.append({"id": option_id, "label": label})
    state = raw.get("state")
    if state not in _STATES:
        raise InvalidActions("state")
    answered = raw.get("answered_option")
    if state == "answered" and answered not in seen:
        raise InvalidActions("answered_option")
    return {"token": token, "options": parsed, "state": state, "answered_option": answered}


def callback_data(token: str, option_id: str) -> str:
    data = f"{ANSWER_CALLBACK_PREFIX}{token}:{option_id}"
    if len(data.encode()) > _CALLBACK_MAX_BYTES:
        raise InvalidActions("callback_too_long")
    return data


def parse_callback(data: str) -> tuple[str, str] | None:
    """(token, option_id) from a pressed button, or None for foreign or broken data."""
    if not data.startswith(ANSWER_CALLBACK_PREFIX):
        return None
    token, sep, option_id = data[len(ANSWER_CALLBACK_PREFIX):].partition(":")
    if not sep or not _TOKEN_RE.match(token) or not _OPTION_ID_RE.match(option_id):
        return None
    return token, option_id


def answer_keyboard(actions: dict[str, Any]) -> InlineKeyboardMarkup | None:
    """Buttons while the answer is open; None once it is answered or expired."""
    if actions["state"] != "open":
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=o["label"], callback_data=callback_data(actions["token"], o["id"]))]
            for o in actions["options"]
        ]
    )


def answer_state_line(actions: dict[str, Any], lang: str) -> str | None:
    """Text under the message once buttons are no longer drawn."""
    if actions["state"] == "answered":
        return t("notification_center.answer_already", lang, label=label_of(actions, actions["answered_option"]))
    if actions["state"] == "expired":
        return t("notification_center.answer_expired", lang)
    if actions["state"] == "elsewhere":
        return t("notification_center.answer_unavailable", lang)
    return None


def label_of(actions: dict[str, Any], option_id: str | None) -> str:
    for option in actions["options"]:
        if option["id"] == option_id:
            return option["label"]
    return option_id or ""


async def post_answer(token: str, option_id: str, chat_id: int) -> dict[str, Any] | None:
    """Send a press to the center. None on transport failure or an unexpected reply."""
    from core.nc_delivery import BOT_KEY_ID, _secret, _signature, delivery_place

    base_url = os.getenv("NC_CENTER_BASE_URL", "").strip().rstrip("/")
    secret = _secret()
    if not base_url or not secret:
        logger.error("[NC answer] center url or signing secret missing")
        return None
    raw = json.dumps(
        {"answer_token": token, "option_id": option_id, "delivery_place": delivery_place(chat_id)},
        separators=(",", ":"),
    ).encode()
    timestamp = str(int(time.time()))
    headers = {
        "Content-Type": "application/json",
        "X-NC-Key-Id": BOT_KEY_ID,
        "X-NC-Timestamp": timestamp,
        "X-NC-Signature": _signature(secret, BOT_KEY_ID, timestamp, raw),
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
            async with session.post(f"{base_url}/internal/nc/answer", data=raw, headers=headers) as response:
                body = await response.json(content_type=None)
                if response.status != 200 or not isinstance(body, dict) or not isinstance(body.get("result"), str):
                    logger.error("[NC answer] center replied %s", response.status)
                    return None
                return body
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
        logger.error("[NC answer] transport error: %s", type(error).__name__)
        return None
