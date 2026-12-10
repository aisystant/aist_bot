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
    def __init__(self, has_row, holder=None):
        self.has_row = has_row
        self.holder = holder
        self.executed = []

    async def fetchrow(self, sql, _account):
        assert "FOR UPDATE" in sql
        return {"telegram_id": self.holder} if self.has_row else None

    async def execute(self, sql, *args):
        self.executed.append((" ".join(sql.split()), args))

    @contextlib.asynccontextmanager
    async def transaction(self):
        yield


def _claim(monkeypatch, has_row, holder=None, take_from=None):
    conn = FakeConn(has_row, holder)

    class Pool:
        @contextlib.asynccontextmanager
        async def acquire(self):
            yield conn

    async def fake_pool():
        return Pool()

    monkeypatch.setattr(db.connection, "get_persona_pool", fake_pool)
    dual_write._ory_cache[777] = "stale-account"
    result = asyncio.run(identity.claim_telegram_for_login_account(777, "acc-login", take_from=take_from))
    return result, conn.executed


def test_login_account_takes_the_telegram_from_any_other_account(monkeypatch):
    result, executed = _claim(monkeypatch, has_row=True)
    assert result == (identity.CLAIMED, None)
    assert [sql.split(" SET ")[1].split(" WHERE")[0] for sql, _ in executed] == ["telegram_id = NULL", "telegram_id = $1"]
    assert executed[0][1] == (777, "acc-login")
    assert executed[1][1] == (777, "acc-login")
    assert 777 not in dual_write._ory_cache


def test_no_persona_row_changes_nothing(monkeypatch):
    result, executed = _claim(monkeypatch, has_row=False)
    assert result == (identity.CLAIM_NO_ROW, None)
    assert executed == []


def test_account_held_by_another_telegram_is_not_taken(monkeypatch):
    result, executed = _claim(monkeypatch, has_row=True, holder=555)
    assert result == (identity.CLAIM_HELD, 555)
    assert executed == []


def test_account_already_on_this_telegram_is_claimed_again(monkeypatch):
    result, executed = _claim(monkeypatch, has_row=True, holder=777)
    assert result == (identity.CLAIMED, None)
    assert len(executed) == 2


def test_lms_link_fills_only_an_empty_mapping():
    source = inspect.getsource(aisystant.save_aisystant_link)
    assert "NOT EXISTS (SELECT 1 FROM public.ory_identity x WHERE x.telegram_id = $1)" in source


def test_account_held_without_a_login_is_taken_from_that_telegram(monkeypatch):
    # WP-554 F17, pilot 10.12: the LMS loader gave the account to 555; the login in 777 wins over it.
    result, executed = _claim(monkeypatch, has_row=True, holder=555, take_from=555)
    assert result == (identity.CLAIMED, None)
    assert executed[1] == (
        "UPDATE public.ory_identity SET telegram_id = $1 WHERE account_id = $2::uuid", (777, "acc-login"),
    )


def test_take_from_does_not_cover_a_different_holder(monkeypatch):
    # The holder changed after the check: still held, nothing written.
    result, executed = _claim(monkeypatch, has_row=True, holder=556, take_from=555)
    assert result == (identity.CLAIM_HELD, 556)
    assert executed == []
