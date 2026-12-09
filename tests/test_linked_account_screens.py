"""WP-554 F17: the bot names the Aisystant account it linked and asks for the login plainly.

Pilot, 09.12: "if the bot linked an account automatically it must say which one"; the old
"account linked, syncing" screen promised a sync that for most people never happens without a login.
"""

import asyncio
import os
import sys
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db.queries import aisystant as aisystant_queries
from handlers import consent
from handlers.onboarding import _found_account_text


def _found(monkeypatch, email, username):
    monkeypatch.setattr(aisystant_queries, "get_known_account_email", AsyncMock(return_value=email))
    return asyncio.run(_found_account_text(777, username))


def test_known_account_is_named_by_email(monkeypatch):
    text = _found(monkeypatch, "person@example.org", "tg_user")
    assert "person@example.org" in text
    assert "/unlink" in text


def test_email_is_html_escaped(monkeypatch):
    text = _found(monkeypatch, "a<b>@example.org", None)
    assert "a&lt;b&gt;@example.org" in text


def test_unknown_account_names_telegram_and_promises_address_after_login(monkeypatch):
    text = _found(monkeypatch, None, "tg_user")
    assert "@tg_user" in text
    assert "после входа" in text


def test_login_step_screen_asks_for_login_not_sync():
    assert "войти в Aisystant" in consent._LOGIN_STEP_TEXT
    assert "синхронизац" not in consent._LOGIN_STEP_TEXT
