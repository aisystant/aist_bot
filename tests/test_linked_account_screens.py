"""WP-554 F17: the bot names the linked Aisystant account only when it can, and asks for the login plainly.

Pilot, 09.12: "if the bot linked an account it must say which one"; "address shown after the login" is
not acceptable, so before the first login the bot claims no found account and just asks for the login.
"""

import asyncio
import inspect
import os
import sys
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import oauth_server
from db.queries import aisystant as aisystant_queries
from handlers import consent
from handlers.onboarding import _linked_account_suffix, _linked_account_text


def _linked(monkeypatch, email):
    monkeypatch.setattr(aisystant_queries, "get_known_account_email", AsyncMock(return_value=email))
    return asyncio.run(_linked_account_text(777))


def test_known_account_is_named_by_email_with_unlink(monkeypatch):
    text = _linked(monkeypatch, "person@example.org")
    assert "person@example.org" in text
    assert "/unlink" in text


def test_email_is_html_escaped(monkeypatch):
    assert "a&lt;b&gt;@example.org" in _linked(monkeypatch, "a<b>@example.org")


def test_unknown_account_claims_nothing(monkeypatch):
    assert _linked(monkeypatch, None) is None
    assert asyncio.run(_linked_account_suffix(777)) == ""


def test_login_screen_asks_for_login_and_promises_only_the_account_name():
    text = consent._LOGIN_STEP_TEXT
    assert "Войди в свой аккаунт Aisystant" in text
    assert "синхронизац" not in text
    assert "сам продолжит" not in text


def test_post_login_message_names_the_account_once():
    # The single post-login message lives in handlers.link (behaviour: tests/test_wp554_link_flow.py).
    from handlers import link

    source = inspect.getsource(link.send_login_success)
    assert "Готово! Привязан аккаунт Aisystant: {display}" in source
    assert "Готово! Привязан" not in inspect.getsource(oauth_server)
