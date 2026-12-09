from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any

import aiohttp
import asyncpg
import pytz
from aiohttp import web
from aiogram.types import MessageEntity

from core.nc_answer import InvalidActions, answer_keyboard, answer_state_line, parse_actions
from db.connection import get_persona_pool, get_pool

logger = logging.getLogger(__name__)

# Fragments of Telegram error descriptions mapped to the closed set of codes the
# center stores in delivery_outcome.error_code. The raw description stays here.
_BAD_REQUEST_CODES = (
    ("chat not found", "chat_not_found"),
    ("peer_id_invalid", "peer_id_invalid"),
    ("message is too long", "message_too_long"),
)
_FORBIDDEN_CODES = (
    ("bot was blocked", "bot_blocked"),
    ("user is deactivated", "user_deactivated"),
    ("can't initiate conversation", "cannot_initiate"),
)

_KIND_RE = re.compile(r"^[a-z][a-z0-9_]{1,62}$")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
# UTC reset, then a local quiet-hours window, including a daylight-saving transition.
_MAX_CAP_RETRY_SECONDS = 3 * 24 * 60 * 60


BOT_KEY_ID = "nck_botmailman000001"


def delivery_place(chat_id: int) -> str:
    """Hash of the chat the center sees instead of the chat id (consume and answer share it)."""
    return hashlib.sha256(b"notification-center:telegram:v1:" + str(chat_id).encode()).hexdigest()


def _signature(secret: bytes, key_id: str, timestamp: str, raw: bytes) -> str:
    return hmac.new(secret, f"v1\n{key_id}\n{timestamp}\n".encode() + raw, hashlib.sha256).hexdigest()


def _secret() -> bytes | None:
    value = os.getenv("NC_DELIVERY_SECRET", "").strip()
    if not value:
        return None
    try:
        key = base64.b64decode(value, validate=True)
    except ValueError:
        return None
    return key if len(key) == 32 else None


class _LocalLimiter:
    def __init__(self) -> None:
        self._lock: asyncio.Lock | None = None
        self._global_at = 0.0
        self._chat_at: dict[int, float] = {}

    def retry_after(self, chat_id: int) -> float:
        if self._lock is None:
            self._lock = asyncio.Lock()
        now = time.monotonic()
        return max(0.0, self._global_at - now, self._chat_at.get(chat_id, 0.0) - now)

    async def admit(self, chat_id: int) -> float:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            now = time.monotonic()
            delay = max(0.0, self._global_at - now, self._chat_at.get(chat_id, 0.0) - now)
            if delay > 0:
                return delay
            self._global_at = now + 0.1
            self._chat_at[chat_id] = now + 1.0
            if len(self._chat_at) > 10_000:
                self._chat_at = {chat: at for chat, at in self._chat_at.items() if at > now}
            return 0.0


_LIMITER = _LocalLimiter()


def _reply(attempt_id: str, outcome: str, status: int = 200, **fields: Any) -> web.Response:
    retry_after = fields.get("retry_after")
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
    return web.json_response({"attempt_id": attempt_id, "outcome": outcome, **fields}, status=status, headers=headers)


def _consumed_reply(attempt_id: str, outcome: str, status: int = 200, **fields: Any) -> web.Response:
    """Only the handler that consumed and verified this attempt may prove it."""
    return _reply(attempt_id, outcome, status, permit_consumed=True, **fields)


def _telegram_error_code(error: Exception, codes: tuple[tuple[str, str], ...], fallback: str) -> str:
    description = str(getattr(error, "message", "")).lower()
    return next((code for fragment, code in codes if fragment in description), fallback)


def _log_undelivered(outcome: str, kind: str, error_code: str) -> None:
    """No chat, account or message text: the line only says why a send did not land."""
    logger.warning("[NCDelivery] outcome=%s kind=%s error_code=%s", outcome, kind, error_code)


def _telegram_delivered_at(message: Any) -> str | None:
    """Use Telegram's timestamp, never the queue or this process's clock."""
    delivered_at = getattr(message, "date", None)
    if not isinstance(delivered_at, datetime) or delivered_at.utcoffset() is None:
        return None
    return delivered_at.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _cap_retry_after(value: str | None) -> int | None:
    if value is None or not re.fullmatch(r"[0-9]{1,6}", value):
        return None
    seconds = int(value)
    return seconds if 1 <= seconds <= _MAX_CAP_RETRY_SECONDS else None


async def _recipient_language(chat_id: int) -> str:
    """Interface language for the answer state line; Russian when unknown."""
    try:
        pool = await get_pool()
        value = await asyncio.wait_for(
            pool.fetchval("SELECT language FROM public.users WHERE telegram_id = $1", chat_id), 2
        )
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, asyncio.TimeoutError) as error:
        logger.warning("[NC] language lookup failed: %s", type(error).__name__)
        return "ru"
    return value if isinstance(value, str) and value else "ru"


async def _recipient_timezone(account_id: str, chat_id: int) -> str | None:
    # public.users is the bot's profile source. A relinked chat must not use
    # the previous account's timezone. Missing or invalid data has no hint.
    pool = await get_pool()
    value = await pool.fetchval(
        "SELECT timezone FROM public.users WHERE ory_id = $1::uuid AND telegram_id = $2",
        account_id,
        chat_id,
    )
    return value if isinstance(value, str) and value in pytz.all_timezones_set else None


async def _consume(
    account_id: str, attempt_id: str, token: str, chat_id: int, recipient_timezone: str | None = None
) -> dict[str, Any] | None:
    base_url = os.getenv("NC_CENTER_BASE_URL", "").strip().rstrip("/")
    secret = _secret()
    if not base_url or not secret:
        return {"_transport_error": True}
    payload = {
        "account_id": account_id,
        "attempt_id": attempt_id,
        "token": token,
        "delivery_place": delivery_place(chat_id),
        # WP-568 F27: without this flag the center does not hand out answerable releases.
        "supports_actions": True,
    }
    if recipient_timezone is not None:
        payload["recipient_timezone"] = recipient_timezone
    raw = json.dumps(payload, separators=(",", ":")).encode()
    key_id = BOT_KEY_ID
    timestamp = str(int(time.time()))
    headers = {
        "Content-Type": "application/json",
        "X-NC-Key-Id": key_id,
        "X-NC-Timestamp": timestamp,
        "X-NC-Signature": _signature(secret, key_id, timestamp, raw),
    }
    try:
        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(f"{base_url}/internal/nc/consume", data=raw, headers=headers) as response:
                body = await response.json()
                if response.status == 429 and isinstance(body, dict) and body.get("error") == "daily_cap_exceeded":
                    retry_after = _cap_retry_after(response.headers.get("Retry-After"))
                    if retry_after is not None:
                        return {"_cap_exceeded": True, "retry_after": retry_after}
                if response.status != 200:
                    return None if response.status in (400, 409) else {"_transport_error": True}
                return body if isinstance(body, dict) else {"_transport_error": True}
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return {"_transport_error": True}


async def nc_deliver_handler(request: web.Request) -> web.Response:
    raw = await request.read()
    secret = _secret()
    key_id = request.headers.get("X-NC-Key-Id", "")
    timestamp = request.headers.get("X-NC-Timestamp", "")
    provided = request.headers.get("X-NC-Signature", "")
    if (
        not secret
        or key_id != "nck_center_dispatcher"
        or not re.fullmatch(r"\d{10}", timestamp)
        or abs(int(time.time()) - int(timestamp)) > 300
        or not hmac.compare_digest(provided, _signature(secret, key_id, timestamp, raw))
    ):
        return web.json_response({"error": "signature_rejected"}, status=401)
    try:
        body = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return web.json_response({"error": "invalid_request"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "invalid_request"}, status=400)
    attempt_id = body.get("attempt_id")
    account_id = body.get("account_id")
    kind = body.get("kind")
    if (
        not isinstance(attempt_id, str)
        or not _UUID_RE.fullmatch(attempt_id)
        or not isinstance(account_id, str)
        or not _UUID_RE.fullmatch(account_id)
        or not isinstance(kind, str)
        or not _KIND_RE.fullmatch(kind)
        or not isinstance(body.get("token"), str)
    ):
        return web.json_response({"error": "invalid_request"}, status=400)

    account_id = account_id.lower()
    attempt_id = attempt_id.lower()
    from oauth_server import _bot_instance

    if _bot_instance is None:
        return _reply(attempt_id, "rate_limited", status=429, retry_after=5, source="bot_not_ready")
    pool = await get_persona_pool()
    async with pool.acquire() as conn:
        chat_id = await conn.fetchval(
            "SELECT telegram_id FROM public.ory_identity WHERE account_id = $1::uuid",
            account_id,
        )
    if chat_id is None:
        return _reply(attempt_id, "no_channel")
    delay = await _LIMITER.admit(chat_id)
    if delay > 0:
        return _reply(attempt_id, "rate_limited", status=429, retry_after=max(1, int(delay + 0.999)), source="local")

    recipient_timezone = None
    if body.get("request_recipient_timezone") is True:
        # A temporary profile failure is not evidence that the timezone is
        # unknown. Return before consuming a permit so the center can retry.
        try:
            recipient_timezone = await asyncio.wait_for(_recipient_timezone(account_id, chat_id), timeout=2)
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, asyncio.TimeoutError):
            return _reply(attempt_id, "rate_limited", status=429, retry_after=5, source="profile")
    consumed = await _consume(account_id, attempt_id, body["token"], chat_id, recipient_timezone)
    if consumed and consumed.get("_cap_exceeded"):
        return _reply(attempt_id, "rate_limited", status=429, retry_after=consumed["retry_after"], source="center_cap")
    if consumed and consumed.get("_transport_error"):
        return _reply(attempt_id, "rate_limited", status=429, retry_after=5, source="center")
    if not consumed:
        _log_undelivered("unknown", kind, "permit_not_consumed")
        return _reply(attempt_id, "unknown", phase="pre_send", reason="permit_not_consumed", retryable=False)
    if (
        consumed.get("attempt_id") != attempt_id
        or consumed.get("account_id") != account_id
        or consumed.get("kind") != kind
    ):
        _log_undelivered("failed", kind, "consume_mismatch")
        return _reply(attempt_id, "failed", phase="pre_send", reason="consume_mismatch", retryable=False)
    payload = consumed.get("payload")
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("title"), str)
        or not isinstance(payload.get("body"), str)
    ):
        _log_undelivered("failed", kind, "invalid_payload")
        return _consumed_reply(
            attempt_id,
            "failed",
            phase="pre_send",
            reason="invalid_payload",
            error_code="invalid_payload",
            retryable=False,
        )
    text = f"{payload['title']}\n\n{payload['body']}"
    if isinstance(payload.get("link"), str):
        text += f"\n{payload['link']}"
    reply_markup = None
    if "actions" in consumed:
        # An answerable release (WP-568 F27): the sender acts only on an answer the
        # center recorded, so a release whose buttons cannot be drawn is not sent bare.
        try:
            actions = parse_actions(consumed["actions"])
        except InvalidActions as error:
            _log_undelivered("failed", kind, f"invalid_actions_{error}")
            return _consumed_reply(
                attempt_id, "failed", phase="pre_send", reason="invalid_actions",
                error_code="invalid_actions", retryable=False,
            )
        reply_markup = answer_keyboard(actions)
        if reply_markup is None:
            state_line = answer_state_line(actions, await _recipient_language(chat_id))
            if state_line:
                text += f"\n\n{state_line}"

    try:
        options: dict = {"parse_mode": None}
        if reply_markup is not None:
            options["reply_markup"] = reply_markup
        if consumed.get("kind") == "digest" and consumed.get("format_hint") == "bold_title":
            title_units = len(payload["title"].encode("utf-16-le")) // 2
            options["entities"] = [MessageEntity(type="bold", offset=0, length=title_units)]
        message = await _bot_instance.send_message(chat_id, text, **options)
        delivered_at = _telegram_delivered_at(message)
        if delivered_at is None:
            _log_undelivered("unknown", kind, "invalid_delivery_time")
            return _consumed_reply(attempt_id, "unknown", reason="invalid_delivery_time")
        return _consumed_reply(attempt_id, "sent", telegram_message_id=message.message_id, delivered_at=delivered_at)
    except Exception as error:
        from aiogram.exceptions import (
            TelegramBadRequest,
            TelegramForbiddenError,
            TelegramRetryAfter,
            TelegramUnauthorizedError,
        )

        if isinstance(error, TelegramRetryAfter):
            return _consumed_reply(
                attempt_id, "rate_limited", status=429, retry_after=error.retry_after, source="telegram"
            )
        if isinstance(error, TelegramForbiddenError):
            error_code = _telegram_error_code(error, _FORBIDDEN_CODES, "telegram_forbidden")
            _log_undelivered("blocked", kind, error_code)
            return _consumed_reply(attempt_id, "blocked", error_code=error_code)
        if isinstance(error, (TelegramBadRequest, TelegramUnauthorizedError)):
            error_code = (
                "telegram_unauthorized"
                if isinstance(error, TelegramUnauthorizedError)
                else _telegram_error_code(error, _BAD_REQUEST_CODES, "telegram_bad_request")
            )
            if error_code == "chat_not_found":
                # The account is linked, but Telegram has no such chat: a final
                # "no channel" (WP-568 F19, pilot decision 08.12). The permit is
                # consumed, the code stays so the center tells it from "no linked chat".
                _log_undelivered("no_channel", kind, error_code)
                return _consumed_reply(attempt_id, "no_channel", error_code=error_code)
            _log_undelivered("failed", kind, error_code)
            return _consumed_reply(
                attempt_id,
                "failed",
                phase="telegram",
                reason=type(error).__name__,
                error_code=error_code,
                retryable=False,
            )
        # The center records no outcome for "unknown", so the log is the only trace.
        _log_undelivered("unknown", kind, type(error).__name__)
        return _consumed_reply(attempt_id, "unknown", reason=type(error).__name__)
