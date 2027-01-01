"""Ask the Notification Center whether a person switched a nudge kind off (WP-568 F19 E4b).

The bot still delivers its optional nudges itself; the center owns the switch.
Design agreed in peer session 2026-12-04-08 (Claude + Kimi):

- The center's answer always wins while it answers. Every answer is copied to a
  local mirror (development.nc_kind_state), which decides only when the center is
  not asked (down, off or misconfigured, or the person has no linked account): a
  known "suppress" keeps suppressing, a person who never switched off gets the
  message as before this stage.
- A "do not send this" press is written to the mirror first (pending_sync) and
  then to the center with the press time. The center answers superseded when the
  person changed the switch elsewhere after the press, so a late press never undoes
  a later switch-on. Retries never stop (backoff 5m, 15m, 1h, 6h); after 7 days one
  error goes to the log.
- While a press is pending, a center answer "allow" triggers an immediate resend
  (3 s timeout, at most once a minute per chat and kind) instead of overwriting the
  mirror, because "allow" cannot tell "switched on later" from "never heard of it".

Without NC_KIND_STATE_ENABLED=true the center is never asked and new nudges carry no
button, but the buttons already sent still promise "no more of these": decide() then
follows the mirror alone, and a press waits there until the stage is on again. Until
then a switch-on made in the settings screen or another window is not seen.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import aiohttp
import asyncpg

from core.marathon_digest_delivery import _linked_account
from core.nc_delivery import _signature
from db.connection import get_pool

logger = logging.getLogger(__name__)

# Kinds produced by the nudge registry; the general nudge switch of the bot stops them too.
NUDGE_KINDS = frozenset({
    "engagement_reactivation", "practice_rhythm", "recognition_progress", "onboarding_lifecycle",
})
# Reminders of a missed check-in, of today's practice and, for the old marathon, of the lesson.
MARATHON_REMINDERS = "marathon_reminders"
# Every kind the bot asks the center about before delivering it itself. All are class capped.
# The missed check-in reminder may also be delivered by the center: core.checkin_nudge_center.
PILOT_KINDS = NUDGE_KINDS | {MARATHON_REMINDERS}

MUTE_CALLBACK_PREFIX = "ncm:"

ALLOW = "allow"
SUPPRESS = "suppress"

# Outcomes of a disable after which the press is settled and the mirror row goes.
_DROP_OUTCOMES = frozenset({"superseded", "not_disableable", "kind_not_found"})
_KEEP_OUTCOMES = frozenset({"applied", "already_disabled"})
# The center refused the request bytes themselves (400): resending cannot help.
_REFUSED = "refused"

STATE_TIMEOUT_S = 2.0
RESEND_TIMEOUT_S = 3.0
RESEND_COOLDOWN = timedelta(minutes=1)
BACKOFF = (timedelta(minutes=5), timedelta(minutes=15), timedelta(hours=1), timedelta(hours=6))
ALERT_AFTER = timedelta(days=7)


class KindCenterError(RuntimeError):
    """The center gave no usable answer. Never carries user data."""


class KindCenterRejected(KindCenterError):
    """The center found the request malformed (400): retrying the same bytes cannot help.

    Other refusals (401 signature, 403 kind not granted, 404 route not deployed) are
    configuration or rollout faults that get fixed: they stay retryable.
    """


class KindNotGranted(KindCenterError):
    """The center is up but this bot's key may not ask about this kind (403)."""


def mute_callback(kind: str) -> str:
    return MUTE_CALLBACK_PREFIX + kind


@dataclass(frozen=True)
class KindCenter:
    base_url: str
    key_id: str
    secret: bytes

    @classmethod
    def load(cls) -> Optional["KindCenter"]:
        if os.getenv("NC_KIND_STATE_ENABLED") != "true":
            return None
        base_url = os.getenv("NC_CENTER_BASE_URL", "").rstrip("/")
        key_id = os.getenv("NC_KIND_STATE_KEY_ID", "")
        encoded = os.getenv("NC_KIND_STATE_SECRET", "")
        if not (
            base_url.startswith("https://")
            and re.fullmatch(r"nck_[A-Za-z0-9]{16,64}", key_id)
            and re.fullmatch(r"[A-Za-z0-9_-]{43}", encoded)
        ):
            raise KindCenterError("kind state Center configuration is incomplete")
        return cls(base_url, key_id, base64.urlsafe_b64decode(encoded + "="))

    async def _post(self, path: str, body: dict, timeout_s: float) -> dict:
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        timestamp = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "X-NC-Key-Id": self.key_id,
            "X-NC-Timestamp": timestamp,
            "X-NC-Signature": _signature(self.secret, self.key_id, timestamp, raw),
        }
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_s)) as session:
                async with session.post(
                    self.base_url + path, data=raw, headers=headers, allow_redirects=False
                ) as response:
                    status = response.status
                    result = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise KindCenterError("kind state Center unavailable") from exc
        if status == 400:
            raise KindCenterRejected("kind state Center found the request malformed")
        if status in (401, 404):
            logger.error("[NCKind] center refused %s with %s: check key and rollout order", path, status)
        if status == 403:
            # Expected while a new kind waits for its grant: an error per message would raise a false alarm.
            logger.warning("[NCKind] center refused %s with 403: check granted kinds", path)
            raise KindNotGranted("kind state Center does not grant this kind to the bot")
        if status != 200 or not isinstance(result, dict):
            raise KindCenterError(f"kind state Center answered {status}")
        return result

    async def state(self, account_id: str, kind: str, timeout_s: float = STATE_TIMEOUT_S) -> str:
        reply = await self._post("/internal/nc/kind-state", {"recipient": account_id, "kinds": [kind]}, timeout_s)
        states = reply.get("states")
        if not isinstance(states, dict):
            raise KindCenterError("kind state answer has no states")
        value = states.get(kind, ALLOW)
        if value not in (ALLOW, SUPPRESS):
            raise KindCenterError("kind state answer is not allow or suppress")
        return value

    async def disable(self, account_id: str, kind: str, pressed_at: datetime, timeout_s: float) -> str:
        reply = await self._post(
            "/internal/nc/kind-disable",
            {"recipient": account_id, "kind": kind, "pressed_at": pressed_at.isoformat()},
            timeout_s,
        )
        outcome = reply.get("outcome")
        if outcome not in _DROP_OUTCOMES | _KEEP_OUTCOMES:
            raise KindCenterError("kind disable answer has an unknown outcome")
        return outcome


_config_error_logged = False
_missing_table_logged = False


def load_center() -> Optional[KindCenter]:
    """The configured center, or None when the stage is off or misconfigured (logged once)."""
    global _config_error_logged
    try:
        return KindCenter.load()
    except KindCenterError as exc:
        if not _config_error_logged:
            logger.error("[NCKind] %s — center is not asked, the mirror decides", exc)
            _config_error_logged = True
        return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _backoff(attempts: int) -> timedelta:
    return BACKOFF[min(max(attempts, 1), len(BACKOFF)) - 1]


# After a failed read the center is skipped for a short while, so a hung center
# costs one timeout per pause, not one per message of a batch.
_CENTER_PAUSE_S = 30.0
_center_paused_until = 0.0


def _center_paused() -> bool:
    return time.monotonic() < _center_paused_until


def _pause_center() -> None:
    global _center_paused_until
    _center_paused_until = time.monotonic() + _CENTER_PAUSE_S


# ─────────────────────────────────────────────────────────────────────────────
# Mirror table. Every write that settles a press is keyed by its pressed_at, so a
# late answer for an older press can never settle or delete a newer one.
# ─────────────────────────────────────────────────────────────────────────────

async def _read_mirror(chat_id: int, kind: str):
    pool = await get_pool()
    return await pool.fetchrow(
        """SELECT state, pending_sync, pressed_at, attempts, last_attempt_at
             FROM development.nc_kind_state WHERE chat_id = $1 AND kind = $2""",
        chat_id, kind,
    )


async def _store_center_answer(chat_id: int, kind: str, state: str, asked_at: datetime) -> None:
    """Copy a center answer. Never over a pending press (only its own answer settles it),
    and never over a row changed after the question was asked (a press settled meanwhile)."""
    pool = await get_pool()
    await pool.execute(
        """INSERT INTO development.nc_kind_state (chat_id, kind, state, source, updated_at)
           VALUES ($1, $2, $3, 'center', NOW())
           ON CONFLICT (chat_id, kind) DO UPDATE
              SET state = EXCLUDED.state, source = 'center', updated_at = NOW()
            WHERE NOT development.nc_kind_state.pending_sync
              AND development.nc_kind_state.updated_at <= $4""",
        chat_id, kind, state, asked_at,
    )


async def _settle(chat_id: int, kind: str, pressed_at: datetime, outcome: str) -> None:
    pool = await get_pool()
    if outcome in _KEEP_OUTCOMES:
        await pool.execute(
            """UPDATE development.nc_kind_state
                  SET pending_sync = false, state = 'suppress', source = 'button',
                      next_retry_at = NULL, updated_at = NOW()
                WHERE chat_id = $1 AND kind = $2 AND pending_sync AND pressed_at = $3""",
            chat_id, kind, pressed_at,
        )
    elif outcome == _REFUSED:
        # The center refused the request itself: the press still holds in the bot.
        await pool.execute(
            """UPDATE development.nc_kind_state
                  SET pending_sync = false, next_retry_at = NULL, updated_at = NOW()
                WHERE chat_id = $1 AND kind = $2 AND pending_sync AND pressed_at = $3""",
            chat_id, kind, pressed_at,
        )
        logger.error("[NCKind] center refused a press, kept only in the bot kind=%s", kind)
    else:
        await pool.execute(
            """DELETE FROM development.nc_kind_state
                WHERE chat_id = $1 AND kind = $2 AND pending_sync AND pressed_at = $3""",
            chat_id, kind, pressed_at,
        )
        logger.warning("[NCKind] press dropped kind=%s outcome=%s", kind, outcome)


async def _note_failed_attempt(
    chat_id: int, kind: str, pressed_at: datetime, attempts: int, next_retry_at: datetime,
) -> None:
    pool = await get_pool()
    await pool.execute(
        """UPDATE development.nc_kind_state
              SET attempts = $4, last_attempt_at = NOW(), next_retry_at = $5, updated_at = NOW()
            WHERE chat_id = $1 AND kind = $2 AND pending_sync AND pressed_at = $3""",
        chat_id, kind, pressed_at, attempts, next_retry_at,
    )


async def _resend_press(
    center: KindCenter, chat_id: int, kind: str, account_id: str, pressed_at: datetime,
    attempts: int, failure_delay: Optional[timedelta],
) -> Optional[str]:
    """Send a pending press once. Returns the settled outcome, or None when it must wait."""
    try:
        outcome = await center.disable(account_id, kind, pressed_at, RESEND_TIMEOUT_S)
    except KindCenterRejected:
        outcome = _REFUSED
    except KindCenterError as exc:
        delay = failure_delay if failure_delay is not None else _backoff(attempts + 1)
        await _note_failed_attempt(chat_id, kind, pressed_at, attempts + 1, _now() + delay)
        logger.info("[NCKind] press resend failed kind=%s attempt=%s: %s", kind, attempts + 1, exc)
        return None
    await _settle(chat_id, kind, pressed_at, outcome)
    return outcome


async def _read_mirror_without_center(chat_id: int, kind: str):
    """The mirror row while the stage is off; the database owner may not have created the table yet."""
    global _missing_table_logged
    try:
        return await _read_mirror(chat_id, kind)
    except asyncpg.UndefinedTableError:
        if not _missing_table_logged:
            logger.warning("[NCKind] no mirror table (migration 056), nudges go as before")
            _missing_table_logged = True
        return None


def _from_mirror(mirror) -> str:
    return SUPPRESS if mirror and mirror["state"] == SUPPRESS else ALLOW


# ─────────────────────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────────────────────

async def decide(chat_id: int, kind: Optional[str], center: Optional[KindCenter] = None) -> str:
    """allow or suppress for one optional message of a pilot kind to this chat."""
    if not kind or kind not in PILOT_KINDS:
        return ALLOW
    center = center if center is not None else load_center()
    if center is None:
        return _from_mirror(await _read_mirror_without_center(chat_id, kind))
    mirror = await _read_mirror(chat_id, kind)
    if _center_paused():
        return _from_mirror(mirror)
    account_id = await _linked_account(chat_id)
    if account_id is None:
        # No account: the center cannot hold a switch for this person; only their press counts.
        return _from_mirror(mirror)
    asked_at = _now()
    try:
        state = await center.state(account_id, kind)
    except KindCenterError as exc:
        if not isinstance(exc, KindNotGranted):  # a refusal of one kind says nothing about the others
            _pause_center()
        logger.info("[NCKind] center unavailable, using the mirror kind=%s: %s", kind, exc)
        return _from_mirror(mirror)

    if mirror is None or not mirror["pending_sync"]:
        await _store_center_answer(chat_id, kind, state, asked_at)
        return state
    if state == SUPPRESS:
        await _settle(chat_id, kind, mirror["pressed_at"], "already_disabled")
        return SUPPRESS
    # A pending press and "allow": the center may simply not know the press yet.
    last = mirror["last_attempt_at"]
    if last is not None and _now() - last < RESEND_COOLDOWN:
        return SUPPRESS
    outcome = await _resend_press(
        center, chat_id, kind, account_id, mirror["pressed_at"], mirror["attempts"],
        failure_delay=RESEND_COOLDOWN,
    )
    return ALLOW if outcome in _DROP_OUTCOMES else SUPPRESS


async def record_press(chat_id: int, kind: str, pressed_at: datetime, center: Optional[KindCenter] = None) -> Optional[str]:
    """Keep a "do not send this" press and try to deliver it to the center now.

    Returns the center outcome, or None when the press waits for a retry.
    """
    if kind not in PILOT_KINDS:
        raise ValueError(f"not a pilot kind: {kind!r}")
    pool = await get_pool()
    await pool.execute(
        """INSERT INTO development.nc_kind_state
               (chat_id, kind, state, source, pending_sync, pressed_at, attempts, next_retry_at, updated_at)
           VALUES ($1, $2, 'suppress', 'button', true, $3, 0, NOW(), NOW())
           ON CONFLICT (chat_id, kind) DO UPDATE
              SET state = 'suppress', source = 'button', pending_sync = true,
                  pressed_at = EXCLUDED.pressed_at, attempts = 0, next_retry_at = NOW(),
                  last_attempt_at = NULL, alerted_at = NULL, updated_at = NOW()""",
        chat_id, kind, pressed_at,
    )
    center = center if center is not None else load_center()
    if center is None:
        return None
    account_id = await _linked_account(chat_id)
    if account_id is None:
        await _note_failed_attempt(chat_id, kind, pressed_at, 1, _now() + _backoff(1))
        return None
    return await _resend_press(center, chat_id, kind, account_id, pressed_at, 0, None)


async def settings_available(chat_id: int) -> bool:
    """Whether notification settings can show this person's switches: without one linked account they cannot.

    A linked person who is not signed in still gets True; the settings screen itself asks them to sign in.
    """
    try:
        return await _linked_account(chat_id) is not None
    except Exception as exc:
        logger.warning("[NCKind] account lookup failed, keeping the usual reply: %s: %s", type(exc).__name__, exc)
        return True


async def _sync_one(center: KindCenter, row) -> str:
    chat_id, kind, pressed_at = row["chat_id"], row["kind"], row["pressed_at"]
    if row["alerted_at"] is None and _now() - pressed_at > ALERT_AFTER:
        logger.error("[NCKind] a press has waited for the center over 7 days kind=%s attempts=%s",
                     kind, row["attempts"])
        pool = await get_pool()
        await pool.execute(
            """UPDATE development.nc_kind_state SET alerted_at = NOW()
                WHERE chat_id = $1 AND kind = $2 AND pressed_at = $3""",
            chat_id, kind, pressed_at,
        )
    account_id = await _linked_account(chat_id)
    if account_id is None:
        await _note_failed_attempt(chat_id, kind, pressed_at, row["attempts"] + 1,
                                   _now() + _backoff(row["attempts"] + 1))
        return "no_account"
    outcome = await _resend_press(center, chat_id, kind, account_id, pressed_at, row["attempts"], None)
    return "waiting" if outcome is None else "settled"


async def sync_pending(center: Optional[KindCenter] = None) -> dict[str, int]:
    """Scheduler job: resend presses whose retry time has come. Returns counts per result."""
    center = center if center is not None else load_center()
    counts = {"settled": 0, "waiting": 0, "no_account": 0, "failed": 0}
    if center is None:
        return counts
    batch = int(os.getenv("NC_KIND_SYNC_BATCH", "200"))
    pool = await get_pool()
    rows = await pool.fetch(
        """SELECT chat_id, kind, pressed_at, attempts, alerted_at
             FROM development.nc_kind_state
            WHERE pending_sync AND next_retry_at <= NOW()
            ORDER BY next_retry_at
            LIMIT $1""",
        batch,
    )
    for row in rows:
        try:
            counts[await _sync_one(center, row)] += 1
        except Exception as exc:
            # One broken row must not stall the batch: push it back and go on.
            counts["failed"] += 1
            logger.error("[NCKind] press sync failed kind=%s: %s: %s", row["kind"], type(exc).__name__, exc)
            try:
                await _note_failed_attempt(row["chat_id"], row["kind"], row["pressed_at"], row["attempts"] + 1,
                                           _now() + _backoff(row["attempts"] + 1))
            except Exception as again:
                logger.error("[NCKind] could not postpone a failed press: %s: %s", type(again).__name__, again)
    return counts


async def decide_or_allow(chat_id: int, kind: Optional[str]) -> str:
    """decide() for delivery paths: an unexpected failure (no mirror table yet, database
    error) must not lose the message, so it logs and allows, as before this stage."""
    try:
        return await decide(chat_id, kind)
    except Exception as exc:
        logger.error("[NCKind] switch check failed kind=%s, sending as before: %s: %s",
                     kind, type(exc).__name__, exc)
        return ALLOW


async def drop_switched_off(chat_id: int, nudges: list, kind_of: Callable[[str], Optional[str]]) -> list:
    """Nudges whose kind the person did not switch off, in the same order."""
    return [n for n in nudges if await decide_or_allow(chat_id, kind_of(n["rule_id"])) != SUPPRESS]
