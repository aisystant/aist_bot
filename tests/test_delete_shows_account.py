"""WP-554 F17: both delete confirmation screens name the platform account that will be erased.

Pilot, 09.12: a test deletion erased an account the tester did not expect to be linked to this Telegram.
"""

import asyncio
import contextlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db.connection
from states.utilities.mydata import MyDataState


class FakePool:
    def __init__(self, email=None, error=None):
        self.email, self.error = email, error

    @contextlib.asynccontextmanager
    async def acquire(self):
        pool = self

        class Conn:
            async def fetchval(self, _sql, _chat_id):
                if pool.error:
                    raise pool.error
                return pool.email

        yield Conn()


def _line(monkeypatch, pool):
    async def fake_pool():
        return pool

    monkeypatch.setattr(db.connection, "get_persona_pool", fake_pool)
    state = object.__new__(MyDataState)
    return asyncio.run(state._deleted_account_line(42, "ru"))


def test_linked_account_is_named_with_markdown_escaped(monkeypatch):
    line = _line(monkeypatch, FakePool(email="first_last@example.org"))
    assert "Будет удалён аккаунт" in line
    assert "first\\_last@example.org" in line


def test_no_linked_account_says_only_bot_data(monkeypatch):
    assert "только данные бота" in _line(monkeypatch, FakePool(email=None))


def test_lookup_failure_is_not_reported_as_no_account(monkeypatch):
    line = _line(monkeypatch, FakePool(error=RuntimeError("down")))
    assert "Не удалось узнать" in line
    assert "только данные бота" not in line
