"""Operator events written to the Notification Center: GitHub login lookup and the event text (WP-625)."""

import aiohttp
import pytest

from core.center_events import fetch_github_login, render_installation_orphaned


class _Reply:
    def __init__(self, status, payload):
        self.status = status
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        return self._payload


def _session_returning(reply):
    class Session:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, url, **kwargs):
            assert url == "https://api.github.com/user/42"
            return reply

    return Session


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user_id, status, payload, expected",
    [
        (42, 200, {"login": "octo-user"}, "octo-user"),
        (42, 404, {}, ""),
        (42, 200, {"login": "<b>not a login"}, ""),
        (None, 200, {"login": "octo-user"}, ""),
    ],
)
async def test_github_login_lookup(monkeypatch, user_id, status, payload, expected):
    monkeypatch.setattr(
        aiohttp, "ClientSession", _session_returning(_Reply(status, payload))
    )
    assert await fetch_github_login(user_id) == expected


def test_text_names_the_account_and_gives_the_agent_a_task():
    text = render_installation_orphaned(
        {"installation_id": 7, "github_user_id": 42, "action": "added"}, "octo-user"
    )
    assert text.startswith("⚠️ GitHub-установка 7 ")
    assert "учётная запись GitHub octo-user" in text
    assert "Событие: добавление репозитория" in text
    assert "Что делать: попросите агента найти владельца" in text


def test_text_keeps_the_account_number_when_the_login_is_unknown():
    text = render_installation_orphaned({"installation_id": 7, "github_user_id": 42}, "")
    assert "номер учётной записи GitHub 42" in text


def test_text_admits_an_unknown_account():
    text = render_installation_orphaned({"installation_id": 7, "github_user_id": None}, "")
    assert "учётная запись GitHub неизвестна" in text
    assert "None" not in text


def test_deleted_installation_asks_for_nothing():
    text = render_installation_orphaned(
        {"installation_id": 7, "action": "deleted"}, "octo-user"
    )
    assert "действие не нужно" in text
    assert "Что делать" not in text
