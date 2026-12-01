"""WP-406: порядок проверок в github_app_callback_handler.

Регрессионный тест на находку code review (пир-сессия 2026-09-10-21-wp406-
github-app-slug-fix): ownership-check (сетевой, fail-closed) обязан идти
ПОСЛЕ graceful-fallback ветки «stale state, но installation уже сохранена» —
иначе транзиентная сетевая ошибка превращает дружественный «уже установлено»
в 503 для пользователя с давно и корректно подключённым приложением.
"""

import time
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp.test_utils import make_mocked_request

import oauth_server


def _request(installation_id: int = 555, state: str = "", setup_action: str = "install"):
    query = f"installation_id={installation_id}&setup_action={setup_action}"
    if state:
        query += f"&state={state}"
    return make_mocked_request("GET", f"/auth/github_app/callback?{query}")


@pytest.fixture(autouse=True)
def _fresh_attempt_limiter(monkeypatch):
    monkeypatch.setattr(oauth_server, "_install_attempts", oauth_server._make_install_attempt_limiter())


@pytest.fixture(autouse=True)
def _state_secret(monkeypatch):
    # The install state is always signed now (WP-262 F3b: no unsigned dev mode).
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "test-state-secret")


async def test_stale_state_with_existing_installation_skips_network_ownership_check():
    """Graceful fallback (installation уже в БД) не должен звать GitHub API."""
    verify_mock = AsyncMock(return_value=False)  # если бы вызвался — провалил бы запрос
    with patch("clients.github_app.verify_installation_belongs_to_app", verify_mock), \
         patch("db.queries.github_app.find_user_by_installation_id",
               AsyncMock(return_value={"chat_id": 42})):
        resp = await oauth_server.github_app_callback_handler(_request(state="garbage-invalid-state"))

    assert resp.status == 200
    assert "уже установлен" in resp.text.lower()
    verify_mock.assert_not_called()


async def test_expired_state_without_existing_installation_returns_session_expired():
    with patch("clients.github_app.verify_installation_belongs_to_app",
               AsyncMock(return_value=False)) as verify_mock, \
         patch("db.queries.github_app.find_user_by_installation_id",
               AsyncMock(return_value=None)):
        resp = await oauth_server.github_app_callback_handler(_request(state="garbage-invalid-state"))

    assert resp.status == 400
    assert "истекла" in resp.text.lower()
    verify_mock.assert_not_called()


async def test_fresh_install_ownership_check_failure_returns_503_without_saving():
    state = oauth_server._make_app_setup_state(42)
    save_mock = AsyncMock()
    with patch("clients.github_app.verify_installation_belongs_to_app",
               AsyncMock(return_value=False)) as verify_mock, \
         patch("db.queries.github_app.save_app_installation", save_mock):
        resp = await oauth_server.github_app_callback_handler(_request(state=state))

    assert resp.status == 503
    assert "не подтверждена" in resp.text.lower()
    verify_mock.assert_awaited_once_with(555)
    save_mock.assert_not_called()


async def test_fresh_install_ownership_check_success_asks_for_confirmation():
    """WP-262 F3b: a not yet bound installation is saved only after confirmation."""
    from clients.github_app import InstallationFacts

    state = oauth_server._make_app_setup_state(42)
    with patch("clients.github_app.verify_installation_belongs_to_app",
               AsyncMock(return_value=True)), \
         patch("clients.github_app.get_installation_facts",
               AsyncMock(return_value=InstallationFacts(created_at=time.time(), account_login="tseren"))), \
         patch("db.queries.github_app.find_user_by_installation_id", AsyncMock(return_value=None)), \
         patch("oauth_server._bot_instance", _named_bot()), \
         patch("db.queries.github_app.save_app_installation",
               AsyncMock(return_value=(True, "ok"))) as save_mock:
        resp = await oauth_server.github_app_callback_handler(_request(state=state))

    assert resp.status == 200
    assert "Подтвердите подключение" in resp.text
    save_mock.assert_not_called()


def _named_bot():
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    bot = MagicMock()
    bot.get_chat = AsyncMock(return_value=SimpleNamespace(id=42, username="tseren", first_name="T", last_name=None))
    return bot
