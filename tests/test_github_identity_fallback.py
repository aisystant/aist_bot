"""GitHub OAuth for an account whose persona row has no telegram_id yet (WP-542 F11).

A new Ory account gets telegram_id in persona.ory_identity only after the LMS
identity ETL, so the bot must fall back to its own record of the verified login.
"""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import oauth_server
import pytest
from db.queries import github

PERSONA_ID = uuid4()
BOT_ID = uuid4()


class _Ctx:
    def __init__(self, value):
        self._value = value

    async def __aenter__(self):
        return self._value

    async def __aexit__(self, *exc):
        return False


def _pool(**conn_methods):
    conn = MagicMock(**conn_methods)
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=_Ctx(conn))
    return AsyncMock(return_value=pool), conn


def _lookup(account_id):
    return _pool(fetchval=AsyncMock(return_value=account_id))


async def test_persona_row_wins_and_bot_db_is_not_asked():
    persona, _ = _lookup(PERSONA_ID)
    bot, bot_conn = _lookup(BOT_ID)
    with patch("db.connection.get_persona_pool", persona), patch("db.connection.get_pool", bot):
        assert await github._get_user_uuid_by_chat_id(1) == PERSONA_ID
    bot_conn.fetchval.assert_not_called()


@pytest.mark.parametrize("persona", [
    _lookup(None)[0],
    AsyncMock(side_effect=ConnectionError("persona down")),
])
async def test_bot_login_record_is_used_when_persona_has_none(persona):
    bot, _ = _lookup(BOT_ID)
    with patch("db.connection.get_persona_pool", persona), patch("db.connection.get_pool", bot):
        assert await github._get_user_uuid_by_chat_id(1) == BOT_ID


async def test_save_writes_the_token_under_the_bot_login_account():
    persona, _ = _lookup(None)
    bot, _ = _lookup(BOT_ID)
    secrets, secrets_conn = _pool(execute=AsyncMock())
    with patch("db.connection.get_persona_pool", persona), \
         patch("db.connection.get_pool", bot), \
         patch.object(github, "get_secrets_pool", secrets), \
         patch.object(github, "require_encryption_key", return_value="k1"):
        await github.save_github_connection(chat_id=1, access_token="gho_secret")
    assert secrets_conn.execute.await_args.args[1:3] == (BOT_ID, 1)


async def test_activity_hub_copy_is_stored_under_the_bot_login_account():
    persona, persona_conn = _pool(fetchval=AsyncMock(return_value=None), execute=AsyncMock())
    bot, _ = _lookup(BOT_ID)
    with patch("db.connection.get_persona_pool", persona), \
         patch("db.connection.get_pool", bot), \
         patch.object(github, "encrypt_text_token", AsyncMock(return_value="pgp:x")):
        await github.sync_github_to_user_integrations(1, "gho_secret", "octocat")
    assert persona_conn.execute.await_args.args[1:3] == (BOT_ID, "pgp:x")


async def test_save_without_any_account_writes_nothing():
    persona, _ = _lookup(None)
    bot, _ = _lookup(None)
    secrets, _ = _pool(execute=AsyncMock())
    with patch("db.connection.get_persona_pool", persona), \
         patch("db.connection.get_pool", bot), \
         patch.object(github, "get_secrets_pool", secrets), \
         patch.object(github, "require_encryption_key", return_value="k1"), \
         pytest.raises(github.GitHubAccountNotLinked):
        await github.save_github_connection(chat_id=1, access_token="gho_secret")
    secrets.assert_not_called()


async def test_user_without_account_is_told_to_connect_first():
    response = MagicMock(status=200, json=AsyncMock(return_value={"access_token": "gho_secret"}))
    session = MagicMock()
    session.post = MagicMock(return_value=_Ctx(response))
    request = MagicMock(query={"code": "c", "state": "s"})
    with patch.object(oauth_server.github_oauth, "validate_state", AsyncMock(return_value=1)), \
         patch("clients.github_oauth.aiohttp.ClientSession", return_value=_Ctx(session)), \
         patch.object(github, "save_github_connection",
                      AsyncMock(side_effect=github.GitHubAccountNotLinked("no account"))):
        page = await oauth_server.github_callback_handler(request)
    assert page.status == 409
    assert "/connect" in page.text
