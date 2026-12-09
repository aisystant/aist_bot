"""WP-554 F17: the erasure mark in the bot (db/queries/erasure.py, delete_all_user_data, the Ory return).

No live DB: the pools are fakes that record statements. The SQL functions themselves are tested against
PostgreSQL in MimEcoSys/neon-migrations (scripts/test_wp554_f17_erasure_suppression.sh and
scripts/test_wp554_f17_loader.py), which also hold the same HMAC test vector as below.

Run: python3 -m pytest tests/test_erasure_mark.py -v
"""

import base64
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db.queries import erasure
from db.queries import profile as profile_queries
from db.queries.profile import IncompleteUserDataDeletion, delete_all_user_data
from handlers import erasure_return

KEYS = "1:" + base64.b64encode(b"k" * 32).decode()
ACCOUNT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
EMAIL_VECTOR = "4fc1ec5bb4dd0e5e0d76cdb29fb3b2453815e8735cc50f74482d247b7d6e4fab"
ACCOUNT_VECTOR = "218a9334a0acc2bf6ac4bbb75335902615633a5cb7de7f77e092ca691682d20b"


class FakeConn:
    def __init__(self, log, row=None, value=None, fail_on=None):
        self.log, self.row, self.value, self.fail_on = log, row, value, fail_on

    async def fetchrow(self, sql, *args):
        self.log.append(("fetchrow", sql))
        return self.row

    async def fetchval(self, sql, *args):
        self.log.append(("fetchval", sql))
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("refused")
        return self.value

    def transaction(self):
        return _Nothing()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Nothing:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return self.conn


@pytest.fixture()
def marks(monkeypatch):
    """Flag on, one key, persona and learning pools recording every statement into one log."""
    log = []
    persona = FakeConn(log, row={"account_id": ACCOUNT, "email": "Person@Example.org"}, value=True)
    learning = FakeConn(log, value=1)

    async def persona_pool():
        return FakePool(persona)

    async def learning_pool():
        return FakePool(learning)

    monkeypatch.setattr(erasure, "ERASURE_MARK_ENABLED", True)
    monkeypatch.setattr(erasure, "ERASURE_HMAC_KEYS", KEYS)
    monkeypatch.setattr(erasure, "get_persona_pool", persona_pool)
    monkeypatch.setattr(erasure, "get_learning_pool", learning_pool)
    return SimpleNamespace(log=log, persona=persona, learning=learning)


def test_hmac_contract_vector_matches_the_loader():
    key = bytes(range(32))
    assert erasure.email_hmac(key, " Person@Example.ORG ").hex() == EMAIL_VECTOR
    assert erasure.account_hmac(key, ACCOUNT.upper()).hex() == ACCOUNT_VECTOR


@pytest.mark.parametrize("raw", [None, "", "1", "1:short", "x:" + "a" * 44, "1:" + "a" * 44 + ",1:" + "a" * 44])
def test_bad_keys_fail_closed(raw):
    with pytest.raises(erasure.ErasureMarkUnavailable):
        erasure.parse_keys(raw)


async def test_record_writes_persona_mark_then_learning_mark(marks):
    await erasure.record_erasure(42)
    calls = [sql for kind, sql in marks.log if kind == "fetchval"]
    assert "erasure_suppression_add" in calls[0]
    assert "erased_account_add" in calls[1]


async def test_person_without_identity_needs_no_mark(marks):
    marks.persona.row = None
    await erasure.record_erasure(42)
    assert [sql for kind, sql in marks.log if kind == "fetchval"] == []


async def test_record_failure_is_reported_not_swallowed(marks):
    marks.learning.fail_on = "erased_account_add"
    with pytest.raises(erasure.ErasureMarkUnavailable, match="not written"):
        await erasure.record_erasure(42)


async def test_flag_off_marks_nothing_and_nobody_is_erased(marks, monkeypatch):
    monkeypatch.setattr(erasure, "ERASURE_MARK_ENABLED", False)
    await erasure.record_erasure(42)
    assert await erasure.is_erased("person@example.org", ACCOUNT) is False
    assert marks.log == []


async def test_lift_removes_learning_mark_first(marks):
    await erasure.lift_erasure("person@example.org", ACCOUNT)
    calls = [sql for kind, sql in marks.log if kind == "fetchval"]
    assert "erased_account_lift" in calls[0]
    assert "erasure_suppression_lift" in calls[1]


async def test_deletion_stops_before_deleting_anything_without_the_mark(monkeypatch):
    async def no_mark(chat_id):
        raise erasure.ErasureMarkUnavailable("erasure mark not written (RuntimeError)")

    async def pool_must_not_be_used():
        raise AssertionError("data was touched before the mark")

    monkeypatch.setattr(profile_queries, "record_erasure", no_mark)
    monkeypatch.setattr(profile_queries, "get_pool", pool_must_not_be_used)
    with pytest.raises(IncompleteUserDataDeletion) as info:
        await delete_all_user_data(42)
    assert info.value.failed_components == ("erasure.mark",)


def test_pending_return_expires(monkeypatch):
    erasure.remember_pending_return(7, ACCOUNT, "p@example.org")
    assert erasure.take_pending_return(7).account_id == ACCOUNT
    assert erasure.take_pending_return(7) is None  # taken once
    erasure.remember_pending_return(7, ACCOUNT, "p@example.org")
    monkeypatch.setattr(erasure.time, "monotonic", lambda: 10**12)
    assert erasure.take_pending_return(7) is None


class FakeMessage:
    def __init__(self):
        self.sent = []
        self.markup_cleared = False

    async def answer(self, text, reply_markup=None):
        self.sent.append((text, reply_markup))

    async def edit_reply_markup(self, reply_markup=None):
        self.markup_cleared = True


class FakeCallback:
    def __init__(self, user_id):
        self.from_user = SimpleNamespace(id=user_id)
        self.message = FakeMessage()
        self.alerts = []

    async def answer(self, text=None, show_alert=False):
        self.alerts.append(text)


async def test_yes_lifts_and_sends_a_fresh_login(monkeypatch):
    lifted = []

    async def lift(email, account_id):
        lifted.append((email, account_id))

    async def auth_url(chat_id):
        return f"https://auth.example/{chat_id}", "state"

    import clients.ory_oauth as ory_module

    monkeypatch.setattr(erasure_return, "lift_erasure", lift)
    monkeypatch.setattr(ory_module.ory_oauth, "get_authorization_url", auth_url)
    erasure.remember_pending_return(9, ACCOUNT, "p@example.org")
    callback = FakeCallback(9)
    await erasure_return.cb_erasure_return_yes(callback)
    assert lifted == [("p@example.org", ACCOUNT)]
    assert callback.message.markup_cleared
    text, markup = callback.message.sent[-1]
    assert "восстановлена" in text
    assert markup.inline_keyboard[0][0].url == "https://auth.example/9"


async def test_yes_without_a_pending_login_lifts_nothing(monkeypatch):
    async def lift(email, account_id):
        raise AssertionError("lifted without a login")

    monkeypatch.setattr(erasure_return, "lift_erasure", lift)
    callback = FakeCallback(10)
    await erasure_return.cb_erasure_return_yes(callback)
    assert callback.message.sent == [(erasure_return.EXPIRED_TEXT, None)]


async def test_failed_lift_keeps_the_login_for_a_retry(monkeypatch):
    async def lift(email, account_id):
        raise erasure.ErasureMarkUnavailable("erasure lift failed (RuntimeError)")

    monkeypatch.setattr(erasure_return, "lift_erasure", lift)
    erasure.remember_pending_return(11, ACCOUNT, "p@example.org")
    callback = FakeCallback(11)
    await erasure_return.cb_erasure_return_yes(callback)
    assert "Попробуйте ещё раз" in callback.alerts[-1]
    assert erasure.take_pending_return(11) is not None


async def test_no_keeps_the_marks(monkeypatch):
    async def lift(email, account_id):
        raise AssertionError("lifted on «no»")

    monkeypatch.setattr(erasure_return, "lift_erasure", lift)
    erasure.remember_pending_return(12, ACCOUNT, "p@example.org")
    callback = FakeCallback(12)
    await erasure_return.cb_erasure_return_no(callback)
    assert erasure.take_pending_return(12) is None
    assert "остаются удалёнными" in callback.message.sent[-1][0]


async def test_lifted_person_is_told_even_if_the_login_link_fails(monkeypatch):
    async def lift(email, account_id):
        return None

    async def broken_auth_url(chat_id):
        raise RuntimeError("ory down")

    import clients.ory_oauth as ory_module

    monkeypatch.setattr(erasure_return, "lift_erasure", lift)
    monkeypatch.setattr(ory_module.ory_oauth, "get_authorization_url", broken_auth_url)
    erasure.remember_pending_return(13, ACCOUNT, None)
    callback = FakeCallback(13)
    await erasure_return.cb_erasure_return_yes(callback)
    assert callback.message.sent[-1] == (erasure_return.RESTORED_NO_LINK_TEXT, None)
