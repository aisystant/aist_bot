"""WP-554 F17: accounts listed in PROTECTED_ACCOUNT_EMAILS are never deleted through the bot.

Pilot, 09.12, after a test deletion erased an account linked to a test Telegram: block deletion of the
main account. The check runs before the erasure mark, so a refused deletion leaves no trace either.
"""

import asyncio
import contextlib
import os
import sys
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db.queries import profile
from db.queries.profile import IncompleteUserDataDeletion, ProtectedAccountDeletion


class FakeConn:
    def __init__(self, email=None, error=None):
        self.email, self.error = email, error

    async def fetchval(self, _sql, _chat_id):
        if self.error:
            raise self.error
        return self.email


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    @contextlib.asynccontextmanager
    async def acquire(self):
        yield self.conn


def _setup(monkeypatch, protected, conn):
    monkeypatch.setattr(profile, "PROTECTED_ACCOUNT_EMAILS", frozenset(protected))
    monkeypatch.setattr(profile, "get_persona_pool", AsyncMock(return_value=FakePool(conn)))
    mark = AsyncMock()
    monkeypatch.setattr(profile, "record_erasure", mark)
    return mark


def test_protected_account_is_refused_before_the_erasure_mark(monkeypatch):
    mark = _setup(monkeypatch, {"main@example.org"}, FakeConn(email=" Main@Example.org "))
    with pytest.raises(ProtectedAccountDeletion):
        asyncio.run(profile.delete_all_user_data(42))
    mark.assert_not_awaited()


def test_failed_lookup_stops_the_deletion_while_a_list_is_set(monkeypatch):
    mark = _setup(monkeypatch, {"main@example.org"}, FakeConn(error=RuntimeError("down")))
    with pytest.raises(IncompleteUserDataDeletion) as exc:
        asyncio.run(profile.delete_all_user_data(42))
    assert exc.value.failed_components == ("account.protection_check",)
    mark.assert_not_awaited()


def test_other_account_passes_the_check(monkeypatch):
    _setup(monkeypatch, {"main@example.org"}, FakeConn(email="other@example.org"))
    asyncio.run(profile._refuse_protected_account(42))


def test_empty_list_skips_the_lookup(monkeypatch):
    pool = AsyncMock(side_effect=AssertionError("persona must not be read"))
    monkeypatch.setattr(profile, "PROTECTED_ACCOUNT_EMAILS", frozenset())
    monkeypatch.setattr(profile, "get_persona_pool", pool)
    asyncio.run(profile._refuse_protected_account(42))
    pool.assert_not_awaited()
