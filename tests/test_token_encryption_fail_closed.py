"""WP-262 F3b Stage 0: without GITHUB_TOKEN_ENCRYPTION_KEY no token is stored.

Before this, a missing key silently stored tokens in plaintext (WakaTime,
extension key, the GitHub copy for Activity Hub) or a b'no-key' placeholder.
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from db.queries import token_crypto
from db.queries.token_crypto import (
    MissingEncryptionKey,
    decrypt_text_token,
    encrypt_text_token,
    log_encryption_key_status,
)

KEY_PATH = "db.queries.token_crypto.GITHUB_TOKEN_ENCRYPTION_KEY"


class _Ctx:
    """Async context manager yielding a fixed value (pool.acquire, ClientSession)."""

    def __init__(self, value):
        self._value = value

    async def __aenter__(self):
        return self._value

    async def __aexit__(self, *exc):
        return False


def _pool(conn):
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=_Ctx(conn))
    return pool


async def test_encrypt_without_key_refuses_and_never_touches_the_db():
    conn = MagicMock()
    conn.fetchval = AsyncMock()
    with patch(KEY_PATH, ""):
        with pytest.raises(MissingEncryptionKey):
            await encrypt_text_token(conn, "gho_secret")
    conn.fetchval.assert_not_called()


async def test_encrypt_with_key_returns_the_encrypted_value():
    conn = MagicMock()
    conn.fetchval = AsyncMock(return_value="pgp:abc")
    with patch(KEY_PATH, "k1"):
        stored = await encrypt_text_token(conn, "gho_secret")
    assert stored == "pgp:abc"
    assert conn.fetchval.await_args.args[1:] == ("gho_secret", "k1")


async def test_encrypt_none_stays_none_even_without_key():
    with patch(KEY_PATH, ""):
        assert await encrypt_text_token(MagicMock(), None) is None


async def test_decrypt_without_key_passes_legacy_plaintext_and_refuses_ciphertext():
    with patch(KEY_PATH, ""):
        assert await decrypt_text_token(MagicMock(), "legacy-plain") == "legacy-plain"
        with pytest.raises(MissingEncryptionKey):
            await decrypt_text_token(MagicMock(), "pgp:YWJj")


async def test_save_github_connection_without_key_writes_nothing():
    from db.queries import github

    secrets_pool = AsyncMock()
    with patch(KEY_PATH, ""), \
         patch("db.queries.github.get_secrets_pool", secrets_pool):
        with pytest.raises(MissingEncryptionKey):
            await github.save_github_connection(chat_id=1, access_token="gho_secret", user_uuid="u1")
    secrets_pool.assert_not_called()


async def test_github_copy_for_activity_hub_without_key_is_not_written():
    from db.queries import github

    conn = MagicMock()
    conn.fetchrow = AsyncMock(return_value={"account_id": "acc-1"})
    conn.fetchval = AsyncMock()
    conn.execute = AsyncMock()
    with patch(KEY_PATH, ""), \
         patch("db.connection.get_persona_pool", AsyncMock(return_value=_pool(conn))):
        with pytest.raises(MissingEncryptionKey):
            await github.sync_github_to_user_integrations(
                chat_id=1, access_token="gho_secret", github_username="someone",
            )
    conn.execute.assert_not_called()


def test_startup_check_reports_missing_key(caplog):
    with patch(KEY_PATH, ""), caplog.at_level(logging.ERROR, logger=token_crypto.logger.name):
        assert log_encryption_key_status() is False
    assert "GITHUB_TOKEN_ENCRYPTION_KEY is not set" in caplog.text

    with patch(KEY_PATH, "k1"):
        assert log_encryption_key_status() is True


async def test_github_oauth_refused_save_leaves_no_in_memory_connection():
    from clients.github_oauth import GitHubOAuthClient

    resp = MagicMock(status=200)
    resp.json = AsyncMock(return_value={"access_token": "gho_secret", "token_type": "bearer", "scope": "repo"})
    session = MagicMock()
    session.post = MagicMock(return_value=_Ctx(resp))
    client = GitHubOAuthClient()

    with patch("clients.github_oauth.aiohttp.ClientSession", return_value=_Ctx(session)), \
         patch("db.queries.github.save_github_connection",
               AsyncMock(side_effect=MissingEncryptionKey("no key"))):
        result = await client.exchange_code("code-1", telegram_user_id=42)

    assert result is None
    assert 42 not in client._cache
