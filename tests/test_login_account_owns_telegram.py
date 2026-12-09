"""WP-554 F17: the account the person logged in with owns the Telegram mapping in persona.

Pilot acceptance 09.12: the LMS Telegram link pointed persona.ory_identity.telegram_id at another account
than the login, and a deletion erased that other account. Pilot decision: the login account wins; the LMS
link only fills an empty mapping.
"""

import asyncio
import contextlib
import inspect
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db.connection
from db.queries import aisystant, identity
from helpers import dual_write


class FakeConn:
    def __init__(self, has_row):
        self.has_row = has_row
        self.executed = []

    async def fetchval(self, _sql, _account):
        return 1 if self.has_row else None

    async def execute(self, sql, *args):
        self.executed.append((" ".join(sql.split()), args))

    @contextlib.asynccontextmanager
    async def transaction(self):
        yield


def _claim(monkeypatch, has_row):
    conn = FakeConn(has_row)

    class Pool:
        @contextlib.asynccontextmanager
        async def acquire(self):
            yield conn

    async def fake_pool():
        return Pool()

    monkeypatch.setattr(db.connection, "get_persona_pool", fake_pool)
    dual_write._ory_cache[777] = "stale-account"
    result = asyncio.run(identity.claim_telegram_for_login_account(777, "acc-login"))
    return result, conn.executed


def test_login_account_takes_the_telegram_from_any_other_account(monkeypatch):
    result, executed = _claim(monkeypatch, has_row=True)
    assert result is True
    assert [sql.split(" SET ")[1].split(" WHERE")[0] for sql, _ in executed] == ["telegram_id = NULL", "telegram_id = $1"]
    assert executed[0][1] == (777, "acc-login")
    assert executed[1][1] == (777, "acc-login")
    assert 777 not in dual_write._ory_cache


def test_no_persona_row_changes_nothing(monkeypatch):
    result, executed = _claim(monkeypatch, has_row=False)
    assert result is False
    assert executed == []


def test_lms_link_fills_only_an_empty_mapping():
    source = inspect.getsource(aisystant.save_aisystant_link)
    assert "NOT EXISTS (SELECT 1 FROM public.ory_identity x WHERE x.telegram_id = $1)" in source
