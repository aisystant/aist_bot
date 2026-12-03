"""External-client token issuing is closed (WP-262): no new codes, no new tokens."""

import asyncio
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000000:AAFakeTokenForTests")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-fake-test-key")
os.environ.setdefault("DATABASE_URL", "[REDACTED-DATABASE-URL]localhost:5432/fake")
os.environ.setdefault("DEVELOPER_CHAT_ID", "123456")

import oauth_server  # noqa: E402
from db.queries import external_clients  # noqa: E402
from handlers import connect  # noqa: E402


def test_exchange_is_refused_without_touching_the_database():
    request = MagicMock()
    request.json = AsyncMock(return_value={"code": "any"})
    with patch.object(external_clients, "get_pool", AsyncMock()) as pool:
        response = asyncio.run(oauth_server.external_auth_exchange_handler(request))
    assert response.status == 410
    assert "/connect" in json.loads(response.text)["hint"]
    pool.assert_not_called()


def test_connect_external_shows_the_regular_wizard_and_issues_no_code():
    message = MagicMock()
    message.chat.id = 1
    message.answer = AsyncMock()
    with patch.object(connect, "_build_t0_gate_message", AsyncMock(return_value=(None, None))), \
         patch.object(connect, "get_intern", AsyncMock(return_value={"language": "ru"})):
        asyncio.run(connect._handle_connect_external(message))
    text = message.answer.await_args.args[0]
    assert "Коды подключения больше не выдаются" in text
    keyboard = message.answer.await_args.kwargs["reply_markup"]
    callbacks = {b.callback_data for row in keyboard.inline_keyboard for b in row}
    assert "iwe_vscode" in callbacks
    assert not hasattr(external_clients, "create_auth_code")
