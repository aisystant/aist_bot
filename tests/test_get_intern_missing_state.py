"""get_intern must create development.user_state when a public.users row has none.

WP-554 F17 live acceptance: the check ran on the converted dict, where _row_to_dict fills a default
mode, so a missing state row was never created and every SM go_to() updated zero rows.
"""

import asyncio
import contextlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db.queries import users


class FakeConn:
    def __init__(self, row):
        self.row = row
        self.executed = []

    async def fetchrow(self, _sql, *_args):
        return self.row

    async def execute(self, sql, *args):
        self.executed.append((" ".join(sql.split()), args))


def _run(monkeypatch, row):
    conn = FakeConn(row)

    @contextlib.asynccontextmanager
    async def fake_acquire(_pool, _name):
        yield conn

    async def fake_pool():
        return object()

    monkeypatch.setattr(users, "get_pool", fake_pool)
    monkeypatch.setattr(users, "traced_acquire", fake_acquire)
    result = asyncio.run(users.get_intern(555))
    return result, conn.executed


def _row(has_state):
    # Only the columns get_intern and _row_to_dict read by name; the rest default.
    return {"user_id": 42, "chat_id": 555, "mode": None if not has_state else "marathon", "has_state": has_state}


def test_missing_state_row_is_created(monkeypatch):
    result, executed = _run(monkeypatch, _row(has_state=False))
    inserts = [args for sql, args in executed if sql.startswith("INSERT INTO development.user_state")]
    assert inserts == [(42, 555)]
    assert result["user_id"] == 42


def test_existing_state_row_is_left_alone(monkeypatch):
    _result, executed = _run(monkeypatch, _row(has_state=True))
    assert executed == []


def test_joined_select_exposes_state_presence():
    assert "(s.user_id IS NOT NULL) AS has_state" in users._SELECT_JOINED
