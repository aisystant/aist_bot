from __future__ import annotations

"""Shared pgp_sym_encrypt/decrypt helpers for OAuth-style secrets stored in TEXT columns.

WP-554 Б4: persona.user_integrations.access_token/refresh_token and
secrets.dt_tokens.{access_token,refresh_token,token} used to be written as
plaintext by some callers while secrets.github_connections (bytea) and part of
user_integrations (github rows) already encrypted with pgp_sym_encrypt. This
module makes the TEXT-column format (already used by
github.py::sync_github_to_user_integrations) reusable instead of repeated inline
SQL: 'pgp:' + base64(pgp_sym_encrypt(plaintext, key)).

Key: GITHUB_TOKEN_ENCRYPTION_KEY (Railway env) — same key already used for
secrets.github_connections and the github rows of user_integrations; reused
here rather than introducing a second key to manage.
"""

import base64

from config import GITHUB_TOKEN_ENCRYPTION_KEY, get_logger

logger = get_logger(__name__)

_PREFIX = "pgp:"


class MissingEncryptionKey(RuntimeError):
    """GITHUB_TOKEN_ENCRYPTION_KEY is not set: tokens are neither stored nor read.

    WP-262 F3b Stage 0: storing a token in plaintext when the key is missing used to
    be a "safe degrade". It is not — it silently turns the secrets DB into plaintext
    storage. Refusing the write is the only behaviour that keeps the promise.
    """


def require_encryption_key() -> str:
    if not GITHUB_TOKEN_ENCRYPTION_KEY:
        logger.error("GITHUB_TOKEN_ENCRYPTION_KEY is not set — token write/read refused")
        raise MissingEncryptionKey("GITHUB_TOKEN_ENCRYPTION_KEY is not set")
    return GITHUB_TOKEN_ENCRYPTION_KEY


def log_encryption_key_status() -> bool:
    """Startup check: say loudly once that connections will fail without the key."""
    if GITHUB_TOKEN_ENCRYPTION_KEY:
        return True
    logger.error(
        "GITHUB_TOKEN_ENCRYPTION_KEY is not set — every encrypted token write and read "
        "is refused (GitHub, WakaTime, extension key, digital twin login) until it is configured"
    )
    return False


async def encrypt_text_token(conn, plaintext: str | None) -> str | None:
    """Encrypt a token for storage in a TEXT column: 'pgp:' + base64(pgp_sym_encrypt).

    Raises MissingEncryptionKey when no key is configured; never stores plaintext.
    """
    if plaintext is None:
        return None
    key = require_encryption_key()
    return await conn.fetchval(
        "SELECT 'pgp:' || encode(public.pgp_sym_encrypt($1::text, $2::text), 'base64')",
        plaintext, key,
    )


async def decrypt_text_token(conn, stored: str | None) -> str | None:
    """Decrypt a token read from a TEXT column.

    Legacy rows without the 'pgp:' prefix are passed through unchanged —
    same backward-compat rule as github.py::sync_github_to_user_integrations.

    Raises MissingEncryptionKey (a RuntimeError) if the row IS encrypted but no
    key is configured to read it. Silently returning the raw
    ciphertext here would hand callers a mangled 'pgp:...' string that looks
    like a real secret instead of failing loudly (found by cold review,
    WP-554 Б4: this previously reached WakaTime/DT API calls as a bogus
    credential, and made validate_extension_token silently reject every
    token instead of raising something callers already handle).
    """
    if stored is None or not stored.startswith(_PREFIX):
        return stored
    key = require_encryption_key()
    ciphertext = base64.b64decode(stored[len(_PREFIX):])
    return await conn.fetchval(
        "SELECT public.pgp_sym_decrypt($1::bytea, $2::text)::text",
        ciphertext, key,
    )
