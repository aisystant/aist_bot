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


@pytest.fixture(autouse=True)
def _fresh_attempt_limiter(monkeypatch):
    # The attempt limiter is process-wide; every test starts with a clean one.
    monkeypatch.setattr(oauth_server, "_install_attempts", oauth_server._make_install_attempt_limiter())


def _bot_with_chat(chat_id=999, username="owner_tg", first_name="Ann", last_name=None):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    bot = MagicMock()
    bot.get_chat = AsyncMock(return_value=SimpleNamespace(
        id=chat_id, username=username, first_name=first_name, last_name=last_name))
    return bot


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


# --- WP-262 F3b: fresh-installation check and confirmation before binding -----

def _facts(created_at):
    from clients.github_app import InstallationFacts
    return InstallationFacts(created_at=created_at, account_login="someone")


def _confirm_request(installation_id, token):
    from unittest.mock import AsyncMock, MagicMock
    request = MagicMock()
    request.post = AsyncMock(return_value={"installation_id": str(installation_id), "token": token})
    return request


def _hidden(page: str, name: str) -> str:
    import re
    return re.search(rf'name="{name}" value="([^"]*)"', page).group(1)


async def test_unbound_installation_older_than_the_flow_is_refused(secret):
    import time
    from unittest.mock import AsyncMock

    state = oauth_server._make_app_setup_state(111)
    save = AsyncMock()
    with patch("clients.github_app.verify_installation_belongs_to_app", AsyncMock(return_value=True)), \
         patch("clients.github_app.get_installation_facts", AsyncMock(return_value=_facts(time.time() - 3 * 86400))), \
         patch("db.queries.github_app.find_user_by_installation_id", AsyncMock(return_value=None)), \
         patch("db.queries.github_app.save_app_installation", save):
        resp = await oauth_server.github_app_callback_handler(_callback_request(555, state))

    assert resp.status == 409
    assert "создана раньше" in resp.text
    save.assert_not_called()


async def test_unknown_installation_age_fails_closed(secret):
    from unittest.mock import AsyncMock

    state = oauth_server._make_app_setup_state(111)
    with patch("clients.github_app.verify_installation_belongs_to_app", AsyncMock(return_value=True)), \
         patch("clients.github_app.get_installation_facts", AsyncMock(return_value=None)), \
         patch("db.queries.github_app.find_user_by_installation_id", AsyncMock(return_value=None)):
        resp = await oauth_server.github_app_callback_handler(_callback_request(555, state))

    assert resp.status == 503


async def test_fresh_unbound_installation_shows_whose_telegram_account_it_binds_to(secret):
    import time
    from unittest.mock import AsyncMock

    bot = _bot_with_chat(first_name="<b>Ann</b>")
    state = oauth_server._make_app_setup_state(999)
    save = AsyncMock()
    with patch("clients.github_app.verify_installation_belongs_to_app", AsyncMock(return_value=True)), \
         patch("clients.github_app.get_installation_facts", AsyncMock(return_value=_facts(time.time()))), \
         patch("db.queries.github_app.find_user_by_installation_id", AsyncMock(return_value=None)), \
         patch("db.queries.github_app.save_app_installation", save), \
         patch("oauth_server._bot_instance", bot):
        resp = await oauth_server.github_app_callback_handler(_callback_request(555, state))

    assert resp.status == 200
    assert "@owner_tg" in resp.text
    assert "<b>999</b>" in resp.text  # the Telegram number is always shown
    assert "&lt;b&gt;Ann&lt;/b&gt;" in resp.text and "<b><b>Ann</b></b>" not in resp.text
    assert _hidden(resp.text, "installation_id") == "555"
    bot.get_chat.assert_awaited_once_with(999)
    save.assert_not_called()


async def test_confirmation_binds_the_installation_to_the_signed_chat(secret):
    import time
    from unittest.mock import AsyncMock

    state = oauth_server._make_app_setup_state(999)
    with patch("clients.github_app.verify_installation_belongs_to_app", AsyncMock(return_value=True)), \
         patch("clients.github_app.get_installation_facts", AsyncMock(return_value=_facts(time.time()))), \
         patch("db.queries.github_app.find_user_by_installation_id", AsyncMock(return_value=None)), \
         patch("oauth_server._bot_instance", _bot_with_chat()):
        page = (await oauth_server.github_app_callback_handler(_callback_request(555, state))).text
    token = _hidden(page, "token")

    save = AsyncMock(return_value=(True, "inserted"))
    with patch("clients.github_app.verify_installation_belongs_to_app", AsyncMock(return_value=True)), \
         patch("clients.github_app.get_installation_repos",
               AsyncMock(return_value=[{"full_name": "me/DS-personal-guide", "private": True}])), \
         patch("db.queries.github_app.find_user_by_installation_id", AsyncMock(return_value=None)), \
         patch("db.queries.github_app.save_app_installation", save), \
         patch("oauth_server._bot_instance", None):
        resp = await oauth_server.github_app_confirm_handler(_confirm_request(555, token))

    assert resp.status == 200
    save.assert_awaited_once_with(999, 555, "me/DS-personal-guide", "me")


async def test_confirmation_token_is_bound_to_its_installation(secret):
    from unittest.mock import AsyncMock

    token = sign_chat_token(999, oauth_server._install_confirm_context(555))
    save = AsyncMock()
    with patch("db.queries.github_app.save_app_installation", save):
        resp = await oauth_server.github_app_confirm_handler(_confirm_request(556, token))

    assert resp.status == 400
    save.assert_not_called()


async def test_confirmation_refused_if_installation_was_bound_elsewhere_meanwhile(secret):
    from unittest.mock import AsyncMock

    token = sign_chat_token(999, oauth_server._install_confirm_context(555))
    save = AsyncMock()
    with patch("clients.github_app.verify_installation_belongs_to_app", AsyncMock(return_value=True)), \
         patch("db.queries.github_app.find_user_by_installation_id",
               AsyncMock(return_value={"chat_id": 111, "app_repo_full_name": "x/y"})), \
         patch("db.queries.github_app.save_app_installation", save):
        resp = await oauth_server.github_app_confirm_handler(_confirm_request(555, token))

    assert resp.status == 409
    save.assert_not_called()


async def test_installation_facts_parse_github_created_at_and_login():
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock
    from clients.github_app import get_installation_facts

    body = {"app_id": 1, "created_at": "2026-12-01T16:00:00Z", "account": {"login": "someone"}}
    with patch("clients.github_app._get_own_installation", AsyncMock(return_value=body)):
        facts = await get_installation_facts(555)
    assert facts.account_login == "someone"
    assert facts.created_at == datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc).timestamp()

    with patch("clients.github_app._get_own_installation", AsyncMock(return_value={"app_id": 1})):
        assert await get_installation_facts(555) is None
    with patch("clients.github_app._get_own_installation", AsyncMock(return_value=None)):
        assert await get_installation_facts(555) is None


async def test_display_name_cannot_pass_for_a_username(secret):
    import time
    from unittest.mock import AsyncMock

    bot = _bot_with_chat(chat_id=111, username=None, first_name="@victim (Victim Name)")
    state = oauth_server._make_app_setup_state(111)
    with patch("clients.github_app.verify_installation_belongs_to_app", AsyncMock(return_value=True)), \
         patch("clients.github_app.get_installation_facts", AsyncMock(return_value=_facts(time.time()))), \
         patch("db.queries.github_app.find_user_by_installation_id", AsyncMock(return_value=None)), \
         patch("oauth_server._bot_instance", bot):
        resp = await oauth_server.github_app_callback_handler(_callback_request(555, state))

    assert "Ник в Telegram</td><td><b>нет</b>" in resp.text
    assert "<b>111</b>" in resp.text


async def test_no_confirmation_without_a_named_account(secret):
    import time
    from unittest.mock import AsyncMock

    state = oauth_server._make_app_setup_state(999)
    with patch("clients.github_app.verify_installation_belongs_to_app", AsyncMock(return_value=True)), \
         patch("clients.github_app.get_installation_facts", AsyncMock(return_value=_facts(time.time()))), \
         patch("db.queries.github_app.find_user_by_installation_id", AsyncMock(return_value=None)), \
         patch("oauth_server._bot_instance", None):
        resp = await oauth_server.github_app_callback_handler(_callback_request(555, state))

    assert resp.status == 503
    assert 'name="token"' not in resp.text


@pytest.mark.parametrize("age_seconds, allowed", [(119, True), (121, False)])
async def test_clock_skew_boundary(secret, age_seconds, allowed):
    from unittest.mock import AsyncMock
    from clients.github_app import chat_token_issued_at

    state = oauth_server._make_app_setup_state(999)
    created = chat_token_issued_at(state) - age_seconds
    with patch("clients.github_app.verify_installation_belongs_to_app", AsyncMock(return_value=True)), \
         patch("clients.github_app.get_installation_facts", AsyncMock(return_value=_facts(created))), \
         patch("db.queries.github_app.find_user_by_installation_id", AsyncMock(return_value=None)), \
         patch("oauth_server._bot_instance", _bot_with_chat()):
        resp = await oauth_server.github_app_callback_handler(_callback_request(555, state))

    assert (resp.status == 200) is allowed


async def test_expired_or_foreign_confirm_tokens_are_refused(secret):
    import time
    from unittest.mock import AsyncMock
    from clients.github_app import INSTALL_CONFIRM_MAX_AGE_SECONDS

    context = oauth_server._install_confirm_context(555)
    expired = sign_chat_token(999, context, now=time.time() - INSTALL_CONFIRM_MAX_AGE_SECONDS - 1)
    for token in (expired, oauth_server._make_app_setup_state(999), sign_chat_token(999, SETUP_LINK_CONTEXT)):
        save = AsyncMock()
        with patch("db.queries.github_app.save_app_installation", save):
            resp = await oauth_server.github_app_confirm_handler(_confirm_request(555, token))
        assert resp.status == 400
        save.assert_not_called()


async def test_signed_callback_attempts_are_rate_limited_per_chat(secret):
    from unittest.mock import AsyncMock

    state = oauth_server._make_app_setup_state(111)
    verify = AsyncMock(return_value=False)
    with patch("clients.github_app.verify_installation_belongs_to_app", verify):
        statuses = [
            (await oauth_server.github_app_callback_handler(_callback_request(1000 + i, state))).status
            for i in range(12)
        ]

    assert statuses[:10] == [503] * 10
    assert statuses[10:] == [429, 429]
    assert verify.await_count == 10


async def test_unsigned_junk_from_one_address_does_not_block_a_signed_user(secret):
    from unittest.mock import AsyncMock

    with patch("db.queries.github_app.find_user_by_installation_id", AsyncMock(return_value=None)):
        junk = [
            (await oauth_server.github_app_callback_handler(_callback_request(1, "garbage"))).status
            for _ in range(12)
        ]
    assert junk[:10] == [400] * 10
    assert junk[10:] == [429, 429]

    state = oauth_server._make_app_setup_state(999)
    with patch("clients.github_app.verify_installation_belongs_to_app", AsyncMock(return_value=False)):
        resp = await oauth_server.github_app_callback_handler(_callback_request(555, state))
    assert resp.status == 503  # reached the ownership check, not the limiter


def test_refused_attempts_do_not_extend_the_window():
    from aiohttp.test_utils import make_mocked_request

    request = make_mocked_request("GET", "/auth/github_app/callback")
    for _ in range(10):
        assert oauth_server._install_attempt_blocked(request, 42) is False
    assert oauth_server._install_attempt_blocked(request, 42) is True
    assert oauth_server._install_attempt_blocked(request, 42) is True
    assert len(oauth_server._install_attempts._recent("chat:42")) == 10


async def test_save_refuses_an_installation_another_chat_holds():
    from unittest.mock import AsyncMock, MagicMock
    from db.queries.github_app import save_app_installation

    class _Ctx:
        def __init__(self, value):
            self._value = value

        async def __aenter__(self):
            return self._value

        async def __aexit__(self, *exc):
            return False

    conn = MagicMock()
    conn.transaction = MagicMock(return_value=_Ctx(None))
    conn.execute = AsyncMock()
    conn.fetchval = AsyncMock(return_value=111)  # another chat holds installation 555
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=_Ctx(conn))
    with patch("db.queries.github_app.get_secrets_pool", AsyncMock(return_value=pool)):
        ok, status = await save_app_installation(999, 555, "me/repo", "me")

    assert (ok, status) == (False, "bound_to_other_chat")
    assert "pg_advisory_xact_lock" in conn.execute.await_args_list[0].args[0]
    assert conn.fetchval.await_count == 1  # nothing written after the refusal
