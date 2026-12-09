"""WP-554 F17: the erasure mark that keeps a person who erased their data from being recreated.

Two marks, written BEFORE any data is deleted (MimEcoSys/neon-migrations mvp/330, mvp/331):
  * persona.erasure_suppression — HMAC of the e-mail and of the account id only. The LMS identity loader
    checks it before writing persona.ory_identity, so the person is not recreated from LMS.
  * learning.erased_account — the account id. The nightly subscription consent job skips it.
The marks are lifted only by the person's explicit «return» after a fresh Ory login (pilot decision 3A,
09.12.2026); payment in LMS alone does not lift them.

HMAC contract — identical to neon-migrations scripts/erasure_suppression.py (same test vector in both):
    email_hmac   = HMAC-SHA256(key, b"email\\0" + lower(strip(email)).encode("utf-8"))
    account_hmac = HMAC-SHA256(key, b"account\\0" + str(uuid.UUID(account_id)).encode("ascii"))
Keys: env ERASURE_HMAC_KEYS = "<version>:<base64 key>[,...]", every active version, each >= 32 bytes.

Behind ERASURE_MARK_ENABLED (default off): the tables are created by the database owner (mvp/330, mvp/331)
before the flag is switched on; with the flag off nothing is marked and nobody counts as erased.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Optional

from config import ERASURE_HMAC_KEYS, ERASURE_MARK_ENABLED
from db.connection import get_learning_pool, get_persona_pool

logger = logging.getLogger(__name__)

MIN_KEY_BYTES = 32
PENDING_RETURN_TTL_SECONDS = 15 * 60
ERASED_RETURN_YES = "erasure_return:yes"
ERASED_RETURN_NO = "erasure_return:no"

_ARGS = "$1::smallint[], $2::bytea[], $3::bytea[]"


class ErasureMarkUnavailable(RuntimeError):
    """The keys are missing or malformed, or a database refused: callers fail closed."""


def parse_keys(raw: Optional[str]) -> list[tuple[int, bytes]]:
    if not raw or not raw.strip():
        raise ErasureMarkUnavailable("ERASURE_HMAC_KEYS is not set")
    keys: dict[int, bytes] = {}
    for item in raw.split(","):
        version_text, sep, key_text = item.strip().partition(":")
        try:
            if not sep:
                raise ValueError("missing version")
            version = int(version_text)
            key = base64.b64decode(key_text, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ErasureMarkUnavailable("ERASURE_HMAC_KEYS is malformed") from exc
        if version <= 0 or version in keys or len(key) < MIN_KEY_BYTES:
            raise ErasureMarkUnavailable("ERASURE_HMAC_KEYS has a bad version or a short key")
        keys[version] = key
    return sorted(keys.items())


def email_hmac(key: bytes, email: str) -> bytes:
    return hmac.new(key, b"email\0" + email.strip().lower().encode("utf-8"), hashlib.sha256).digest()


def account_hmac(key: bytes, account_id: str) -> bytes:
    return hmac.new(key, b"account\0" + str(uuid.UUID(str(account_id))).encode("ascii"), hashlib.sha256).digest()


def subject_args(email: Optional[str], account_id: Optional[str]):
    keys = parse_keys(ERASURE_HMAC_KEYS)
    return (
        [version for version, _ in keys],
        [email_hmac(key, email) if email else None for _, key in keys],
        [account_hmac(key, account_id) if account_id else None for _, key in keys],
    )


async def record_erasure(chat_id: int) -> None:
    """Write both marks for the person behind chat_id. Called first by delete_all_user_data.

    No persona identity → nothing to mark: such a person was never provisioned from LMS. Raises
    ErasureMarkUnavailable on any failure, so the deletion stops before deleting anything.
    """
    if not ERASURE_MARK_ENABLED:
        return
    try:
        persona_pool = await get_persona_pool()
        async with persona_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT account_id::text AS account_id, email FROM public.ory_identity WHERE telegram_id = $1",
                chat_id,
            )
            if row is None:
                return
            args = subject_args(row["email"], row["account_id"])
            # Committed on its own before any deletion: a loader write either committed before it (the
            # deletion's last step removes it) or waits for its subject lock and sees it.
            async with conn.transaction():
                await conn.fetchval(f"SELECT public.erasure_suppression_add({_ARGS})", *args)
        learning_pool = await get_learning_pool()
        async with learning_pool.acquire() as conn:
            await conn.fetchval("SELECT learning.erased_account_add($1::uuid)", row["account_id"])
    except ErasureMarkUnavailable:
        raise
    except Exception as exc:
        raise ErasureMarkUnavailable(f"erasure mark not written ({type(exc).__name__})") from exc


async def is_erased(email: Optional[str], account_id: Optional[str]) -> bool:
    """True when this person erased their data and has not returned. Raises ErasureMarkUnavailable."""
    if not ERASURE_MARK_ENABLED:
        return False
    try:
        args = subject_args(email, account_id)
        persona_pool = await get_persona_pool()
        async with persona_pool.acquire() as conn:
            async with conn.transaction():
                return bool(await conn.fetchval(f"SELECT public.erasure_suppressed({_ARGS}, false)", *args))
    except ErasureMarkUnavailable:
        raise
    except Exception as exc:
        raise ErasureMarkUnavailable(f"erasure check failed ({type(exc).__name__})") from exc


async def lift_erasure(email: Optional[str], account_id: str) -> None:
    """The person explicitly chose to return. The learning mark goes first: if the second step fails, the
    persona mark still holds the person out of persona (fail-closed) and a retry finishes the lift."""
    try:
        args = subject_args(email, account_id)
        learning_pool = await get_learning_pool()
        async with learning_pool.acquire() as conn:
            await conn.fetchval("SELECT learning.erased_account_lift($1::uuid)", account_id)
        persona_pool = await get_persona_pool()
        async with persona_pool.acquire() as conn:
            async with conn.transaction():
                await conn.fetchval(f"SELECT public.erasure_suppression_lift({_ARGS})", *args)
    except ErasureMarkUnavailable:
        raise
    except Exception as exc:
        raise ErasureMarkUnavailable(f"erasure lift failed ({type(exc).__name__})") from exc


@dataclass(frozen=True)
class PendingReturn:
    account_id: str
    email: Optional[str]
    expires_at: float


# The Ory callback found a mark; the person answers in Telegram. In memory only: a restart drops it and
# the person simply logs in again.
_pending_returns: dict[int, PendingReturn] = {}


def remember_pending_return(chat_id: int, account_id: str, email: Optional[str]) -> None:
    _pending_returns[chat_id] = PendingReturn(account_id, email, time.monotonic() + PENDING_RETURN_TTL_SECONDS)


def take_pending_return(chat_id: int) -> Optional[PendingReturn]:
    pending = _pending_returns.pop(chat_id, None)
    if pending is None or pending.expires_at < time.monotonic():
        return None
    return pending
