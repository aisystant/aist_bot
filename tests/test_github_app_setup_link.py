"""WP-262 F3b Stage 0: only the bot may name the chat an installation binds to.

Before this, GET /auth/github_app/setup?telegram_user_id=X signed an install
state for any X, so whoever knew a person's Telegram id could bind their own
GitHub App installation to that person and receive the person's notes.
"""

from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

import oauth_server
from clients.github_app import (
    INSTALL_STATE_CONTEXT,
    INSTALL_STATE_MAX_AGE_SECONDS,
    SETUP_LINK_CONTEXT,
    SETUP_LINK_MAX_AGE_SECONDS,
    setup_link,
    sign_chat_token,
    verify_chat_token,
)

BASE = "https://bot.example.com"


@pytest.fixture
def secret(monkeypatch):
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "test-state-secret")
    monkeypatch.delenv("INTERNAL_NOTIFY_SECRET", raising=False)


@pytest.fixture
def no_secret(monkeypatch):
    monkeypatch.delenv("GITHUB_APP_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("INTERNAL_NOTIFY_SECRET", raising=False)


@pytest.fixture
def app_ready(monkeypatch):
    monkeypatch.setenv("GITHUB_APP_SLUG", "aisystant-personal-guide")
    with patch("clients.github_app.is_app_enabled", return_value=True), \
         patch("clients.github_app.app_identity_status", return_value=True):
        yield


def _link_token(url: str) -> str:
    return parse_qs(urlparse(url).query)["link"][0]


async def _setup(query: str):
    request = make_mocked_request("GET", f"/auth/github_app/setup?{query}")
    try:
        return await oauth_server.github_app_setup_handler(request)
    except web.HTTPFound as redirect:
        return redirect


async def test_bare_telegram_user_id_is_refused(secret, app_ready):
    resp = await _setup("telegram_user_id=999")

    assert resp.status == 400
    assert "Ссылка устарела" in resp.text
    assert "Location" not in resp.headers


async def test_signed_link_redirects_with_state_for_the_same_chat(secret, app_ready):
    url = setup_link(BASE, 999)
    resp = await _setup(f"link={_link_token(url)}")

    assert resp.status == 302
    location = urlparse(resp.headers["Location"])
    assert location.netloc == "github.com"
    assert location.path == "/apps/aisystant-personal-guide/installations/new"
    state = parse_qs(location.query)["state"][0]
    assert oauth_server._verify_app_setup_state(state) == 999


async def test_link_with_another_chat_id_spliced_in_is_refused(secret, app_ready):
    token = _link_token(setup_link(BASE, 999))
    _, ts, signature = token.split(".", 2)

    resp = await _setup(f"link=123.{ts}.{signature}")

    assert resp.status == 400


async def test_expired_link_is_refused(secret, app_ready):
    old = sign_chat_token(999, SETUP_LINK_CONTEXT, now=1_000_000)
    assert verify_chat_token(old, SETUP_LINK_CONTEXT, SETUP_LINK_MAX_AGE_SECONDS,
                             now=1_000_000 + SETUP_LINK_MAX_AGE_SECONDS + 1) is None

    resp = await _setup(f"link={old}")

    assert resp.status == 400


def test_link_and_install_state_are_not_interchangeable(secret):
    link_token = sign_chat_token(999, SETUP_LINK_CONTEXT)
    install_state = sign_chat_token(999, INSTALL_STATE_CONTEXT)

    assert verify_chat_token(link_token, INSTALL_STATE_CONTEXT, INSTALL_STATE_MAX_AGE_SECONDS) is None
    assert verify_chat_token(install_state, SETUP_LINK_CONTEXT, SETUP_LINK_MAX_AGE_SECONDS) is None
    assert oauth_server._verify_app_setup_state(link_token) is None


def test_no_secret_means_no_link_and_no_unsigned_state(no_secret):
    assert setup_link(BASE, 999) is None
    assert oauth_server._make_app_setup_state(999) is None
    # The former unsigned dev form is no longer accepted.
    assert oauth_server._verify_app_setup_state("999.1700000000.dev") is None


async def test_setup_without_secret_is_refused(no_secret, app_ready):
    resp = await _setup("link=999.1700000000.dev")

    assert resp.status == 400


@pytest.mark.parametrize("bad", ["999.1700000000.é", "９９９.1700000000.abc", "999", "", "a.b.c"])
async def test_malformed_link_is_refused_without_crashing(secret, app_ready, bad):
    resp = await _setup(f"link={bad}")

    assert resp.status == 400


def _callback_request(installation_id: int, state: str):
    return make_mocked_request(
        "GET", f"/auth/github_app/callback?installation_id={installation_id}&setup_action=install&state={state}",
    )


async def test_callback_refuses_installation_bound_to_another_chat(secret):
    from unittest.mock import AsyncMock

    attacker_state = oauth_server._make_app_setup_state(111)
    save = AsyncMock(return_value=(True, "updated"))
    make_private = AsyncMock(return_value=True)
    list_repos = AsyncMock(return_value=[{"full_name": "victim/DS-personal-guide", "private": False}])
    with patch("clients.github_app.verify_installation_belongs_to_app", AsyncMock(return_value=True)), \
         patch("clients.github_app.get_installation_repos", list_repos), \
         patch("clients.github_app.set_repo_private", make_private), \
         patch("db.queries.github_app.find_user_by_installation_id",
               AsyncMock(return_value={"chat_id": 999, "app_repo_full_name": "victim/DS-personal-guide"})), \
         patch("db.queries.github_app.save_app_installation", save):
        resp = await oauth_server.github_app_callback_handler(_callback_request(555, attacker_state))

    assert resp.status == 409
    assert "victim" not in resp.text
    list_repos.assert_not_called()
    save.assert_not_called()
    make_private.assert_not_called()


async def test_callback_does_not_accept_a_setup_link_as_state(secret):
    from unittest.mock import AsyncMock

    link_token = sign_chat_token(999, SETUP_LINK_CONTEXT)
    save = AsyncMock(return_value=(True, "updated"))
    with patch("db.queries.github_app.find_user_by_installation_id", AsyncMock(return_value=None)), \
         patch("db.queries.github_app.save_app_installation", save):
        resp = await oauth_server.github_app_callback_handler(_callback_request(555, link_token))

    assert resp.status == 400
    save.assert_not_called()


def test_internal_notify_secret_is_the_fallback_signing_secret(monkeypatch):
    monkeypatch.delenv("GITHUB_APP_WEBHOOK_SECRET", raising=False)
    monkeypatch.setenv("INTERNAL_NOTIFY_SECRET", "fallback-secret")

    token = sign_chat_token(999, SETUP_LINK_CONTEXT)

    assert verify_chat_token(token, SETUP_LINK_CONTEXT, SETUP_LINK_MAX_AGE_SECONDS) == 999


async def test_callback_rebinds_installation_for_the_same_chat(secret):
    from unittest.mock import AsyncMock

    state = oauth_server._make_app_setup_state(999)
    save = AsyncMock(return_value=(True, "updated"))
    with patch("clients.github_app.verify_installation_belongs_to_app", AsyncMock(return_value=True)), \
         patch("clients.github_app.get_installation_repos",
               AsyncMock(return_value=[{"full_name": "me/DS-personal-guide", "private": True}])), \
         patch("db.queries.github_app.find_user_by_installation_id",
               AsyncMock(return_value={"chat_id": 999, "app_repo_full_name": "me/DS-personal-guide"})), \
         patch("db.queries.github_app.save_app_installation", save), \
         patch("oauth_server._bot_instance", None):
        resp = await oauth_server.github_app_callback_handler(_callback_request(555, state))

    assert resp.status == 200
    save.assert_awaited_once_with(999, 555, "me/DS-personal-guide", "me")
