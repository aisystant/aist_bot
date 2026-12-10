"""WP-554 F17: one source of truth for "this Telegram belongs to account X" and a /link flow without
premature "linked" claims.

C = persona.ory_identity.telegram_id is the truth, B = public.users.ory_id is its strict index,
A = public.users.aisystant_id is the LMS link and never grants B. Mapping changes remove access first.
The fake database below keeps both stores in memory and logs every statement in order, so the tests
check the resulting state and the write order, not only that functions were called.
"""

import contextlib
import os
import re
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db.queries import aisystant as aisystant_queries
from db.queries import bot_profile, link_transfer, login_link
from handlers import connect, consent, link
from handlers import link_transfer as transfer_handlers
from scripts.wp554_link_audit import classify

X = "11111111-1111-1111-1111-111111111111"
Y = "22222222-2222-2222-2222-222222222222"
T1, T2 = 1001, 1002


def _norm(sql: str) -> str:
    return " ".join(sql.split())


class FakeDB:
    """Bot users (B, A) and persona rows (C) with an ordered statement log."""

    def __init__(self, users=None, persona=None, persona_down=False, lms_of=None):
        self.users = {chat: dict(row) for chat, row in (users or {}).items()}
        self.persona = dict(persona or {})  # account -> telegram_id
        self.lms_of = dict(lms_of or {})  # account -> LMS user id from the persona traits
        self.persona_down = persona_down
        self.log = []

    def writes(self):
        return [(db, sql) for db, sql, _ in self.log if sql.startswith(("UPDATE", "INSERT", "DELETE"))]

    def index_of(self, fragment):
        for i, (_db, sql, _args) in enumerate(self.log):
            if fragment in sql:
                return i
        raise AssertionError(f"statement not run: {fragment}")

    def _row(self, chat):
        return {"chat_id": chat, "ory_id": self.users[chat].get("ory"), "updated_at": None,
                **{f: None for f in bot_profile.PROFILE_MIRROR_FIELDS}}

    def bot(self, sql, args):
        self.log.append(("bot", sql, args))
        if sql.startswith("SELECT ory_id::text FROM public.users"):
            return self.users.get(args[0], {}).get("ory")
        if sql.startswith("SELECT telegram_id FROM public.users WHERE ory_id"):
            return next((c for c, r in self.users.items() if r.get("ory") == args[0] and c != args[1]), None)
        if sql.startswith("SELECT id, aisystant_id FROM public.users"):
            row = self.users.get(args[0])
            return {"id": "user-uuid", "aisystant_id": row.get("lms")} if row else None
        if sql.startswith("UPDATE public.users SET ory_id = $2::uuid"):
            chat, account = args
            taken = any(r.get("ory") == account for r in self.users.values())
            if chat in self.users and self.users[chat].get("ory") is None and not taken:
                self.users[chat]["ory"] = account
                return self._row(chat)
            return None
        if sql.startswith("UPDATE public.users SET ory_id = NULL") and "ory_id = $2::uuid" in sql:
            chat, account = args
            if self.users.get(chat, {}).get("ory") == account:
                self.users[chat]["ory"] = None
                return self._row(chat)
            return None
        if sql.startswith("UPDATE public.users SET ory_id = NULL"):
            chat = args[0]
            if self.users.get(chat, {}).get("ory"):
                self.users[chat]["ory"] = None
                return self._row(chat)
            return None
        if sql.startswith("SELECT aisystant_id FROM public.users WHERE telegram_id"):
            return self.users.get(args[0], {}).get("lms")
        if sql.startswith("UPDATE public.users SET aisystant_id = $2"):
            self.users[args[0]]["lms"] = args[1]
            return "UPDATE 1"
        if "SET aisystant_id = NULL" in sql:
            self.users[args[0]]["lms"] = None
            return "UPDATE 1"
        if sql.startswith("SELECT pg_advisory_xact_lock"):
            return None
        raise AssertionError(f"unexpected bot SQL: {sql}")

    def persona_q(self, sql, args):
        self.log.append(("persona", sql, args))
        if self.persona_down:
            raise ConnectionError("persona down")
        if sql.startswith("SELECT COALESCE(traits->>'aisystant_suser_id'"):
            return self.lms_of.get(args[0])
        if sql.startswith("SELECT account_id::text FROM public.ory_identity WHERE telegram_id"):
            return next((a for a, t in self.persona.items() if t == args[0]), None)
        if sql.startswith("SELECT telegram_id FROM public.ory_identity WHERE account_id"):
            if args[0] not in self.persona:
                return None
            return {"telegram_id": self.persona[args[0]]}
        if sql.startswith("UPDATE public.ory_identity SET telegram_id = NULL WHERE telegram_id = $1 AND account_id"):
            for account, tg in self.persona.items():
                if tg == args[0] and account != args[1]:
                    self.persona[account] = None
            return "UPDATE"
        if sql.startswith("UPDATE public.ory_identity SET telegram_id = NULL WHERE telegram_id = $1"):
            for account, tg in self.persona.items():
                if tg == args[0]:
                    self.persona[account] = None
            return "UPDATE"
        if sql.startswith("UPDATE public.ory_identity SET telegram_id = $1 WHERE account_id = $2::uuid AND telegram_id IS NULL"):
            chat, account = args
            if account in self.persona and self.persona[account] is None and chat not in self.persona.values():
                self.persona[account] = chat
                return "UPDATE 1"
            return "UPDATE 0"
        if sql.startswith("UPDATE public.ory_identity SET telegram_id = $1 WHERE account_id"):
            self.persona[args[1]] = args[0]
            return "UPDATE"
        raise AssertionError(f"unexpected persona SQL: {sql}")

    def pool(self, side):
        handler = self.bot if side == "bot" else self.persona_q

        class Conn:
            async def fetchval(self, sql, *args):
                return handler(_norm(sql), args)

            async def fetchrow(self, sql, *args):
                return handler(_norm(sql), args)

            async def execute(self, sql, *args):
                return handler(_norm(sql), args)

            @contextlib.asynccontextmanager
            async def transaction(self, **_kw):
                yield

        class Pool:
            @contextlib.asynccontextmanager
            async def acquire(self):
                yield Conn()

        async def get():
            return Pool()

        return get


@pytest.fixture
def db(monkeypatch):
    def install(tokens=None, **kwargs):
        fake = FakeDB(**kwargs)
        for module in (login_link, link_transfer):
            monkeypatch.setattr(module, "get_pool", fake.pool("bot"))
            monkeypatch.setattr(module, "get_persona_pool", fake.pool("persona"))
        monkeypatch.setattr(aisystant_queries, "get_pool", fake.pool("bot"))
        monkeypatch.setattr(bot_profile, "mirror_enabled_for", lambda _chat: False)
        monkeypatch.setattr(login_link, "drop_gateway_tokens", AsyncMock())
        monkeypatch.setattr(login_link, "token_account", AsyncMock(return_value=tokens))
        monkeypatch.setattr(login_link, "_read_breaker_until", 0.0)
        login_link._last_read_sync.clear()
        return fake
    return install


# ── sync_login_link ───────────────────────────────────────────────────────────


async def test_sync_sets_index_from_persona_and_never_reads_the_lms_link(db):
    fake = db(users={T1: {"ory": None, "lms": "lms-1"}}, persona={X: T1})
    result = await login_link.sync_login_link(T1)
    assert (result.outcome, result.ory_id) == ("set", X)
    assert fake.users[T1]["ory"] == X
    assert not [sql for _db, sql, _a in fake.log if "aisystant" in sql]


async def test_sync_clears_index_whose_account_belongs_to_another_chat(db):
    fake = db(users={T1: {"ory": Y}}, persona={Y: T2})
    result = await login_link.sync_login_link(T1)
    assert (result.outcome, result.ory_id) == ("cleared", None)
    assert fake.users[T1]["ory"] is None


async def test_sync_clears_index_whose_account_has_no_telegram(db):
    fake = db(users={T1: {"ory": Y}}, persona={Y: None})
    assert (await login_link.sync_login_link(T1)).outcome == "cleared"
    assert fake.users[T1]["ory"] is None


async def test_sync_replaces_conflicting_index(db):
    fake = db(users={T1: {"ory": Y}}, persona={X: T1, Y: None})
    result = await login_link.sync_login_link(T1)
    assert (result.outcome, result.ory_id) == ("replaced", X)
    assert fake.users[T1]["ory"] == X


async def test_sync_keeps_unknown_account_index_only_with_a_login_proof(db):
    fake = db(users={T1: {"ory": Y}}, persona={}, tokens=Y)
    assert (await login_link.sync_login_link(T1)).outcome == "unknown_account"
    assert fake.users[T1]["ory"] == Y


async def test_sync_clears_unknown_account_index_without_a_login_proof(db):
    fake = db(users={T1: {"ory": Y}}, persona={}, tokens=None)
    assert (await login_link.sync_login_link(T1)).outcome == "cleared"
    assert fake.users[T1]["ory"] is None


async def test_sync_claims_a_late_persona_row_for_a_logged_in_registrant(db):
    # H2: persona created the row later with telegram_id empty; the chat holds Ory tokens of that account.
    fake = db(users={T1: {"ory": Y}}, persona={Y: None}, tokens=Y)
    result = await login_link.sync_login_link(T1)
    assert (result.outcome, result.ory_id) == ("claimed", Y)
    assert fake.users[T1]["ory"] == Y
    assert fake.persona[Y] == T1


async def test_sync_never_clears_an_index_equal_to_persona(db):
    fake = db(users={T1: {"ory": X, "lms": "lms-1"}}, persona={X: T1}, tokens=None)
    assert (await login_link.sync_login_link(T1)).outcome == "unchanged"
    assert fake.users[T1]["ory"] == X
    assert fake.writes() == []


async def test_sync_frees_the_account_from_a_stale_index_on_another_chat(db):
    fake = db(users={T1: {"ory": None}, T2: {"ory": X}}, persona={X: T1})
    result = await login_link.sync_login_link(T1)
    assert (result.outcome, result.ory_id) == ("set", X)
    assert fake.users == {T1: {"ory": X}, T2: {"ory": None}}


async def test_sync_changes_nothing_when_persona_is_down(db):
    fake = db(users={T1: {"ory": Y}}, persona={Y: T2}, persona_down=True)
    assert (await login_link.sync_login_link(T1)).outcome == "failed"
    assert fake.users[T1]["ory"] == Y
    assert fake.writes() == []


async def test_read_path_syncs_a_chat_at_most_once_per_interval(db):
    fake = db(users={T1: {"ory": None}}, persona={X: T1})
    assert (await login_link.sync_login_link_on_read(T1)).outcome == "set"
    statements = len(fake.log)
    assert await login_link.sync_login_link_on_read(T1) is None
    assert len(fake.log) == statements


# ── /unlink ───────────────────────────────────────────────────────────────────


async def test_unlink_clears_index_then_persona_then_lms_link(db, monkeypatch):
    fake = db(users={T1: {"ory": X, "lms": "lms-1"}}, persona={X: T1})
    monkeypatch.setattr(aisystant_queries, "post_event", AsyncMock())
    await aisystant_queries.remove_aisystant_link(T1)
    b = fake.index_of("UPDATE public.users SET ory_id = NULL")
    c = fake.index_of("UPDATE public.ory_identity SET telegram_id = NULL WHERE telegram_id = $1")
    a = fake.index_of("SET aisystant_id = NULL")
    assert b < c < a
    assert fake.users[T1] == {"ory": None, "lms": None}
    assert fake.persona[X] is None
    login_link.drop_gateway_tokens.assert_awaited_once_with(T1)


async def test_unlink_stops_before_the_lms_link_when_persona_fails(db):
    fake = db(users={T1: {"ory": X, "lms": "lms-1"}}, persona={X: T1}, persona_down=True)
    with pytest.raises(ConnectionError):
        await aisystant_queries.remove_aisystant_link(T1)
    assert fake.users[T1] == {"ory": None, "lms": "lms-1"}


# ── /link ─────────────────────────────────────────────────────────────────────


def _message():
    message = MagicMock()
    message.answer = AsyncMock()
    message.chat.id = T1
    message.bot = MagicMock()
    return message


async def test_link_with_login_proof_sends_one_message_with_keyboard(monkeypatch):
    message, keyboard = _message(), object()
    find = AsyncMock()
    monkeypatch.setattr(link, "get_intern", AsyncMock(return_value={"language": "ru"}))
    monkeypatch.setattr(login_link, "login_proof", AsyncMock(return_value=X))
    monkeypatch.setattr("helpers.dual_write.get_email_from_ory_id", AsyncMock(return_value="me@example.org"))
    monkeypatch.setattr(link.aisystant, "find_user_by_tg", find)
    monkeypatch.setattr(link, "tier_reply_keyboard", AsyncMock(return_value=keyboard))
    await link.cmd_link(message)
    message.answer.assert_awaited_once()
    text = message.answer.await_args.args[0]
    assert "Привязан аккаунт Aisystant:</b> me@example.org" in text
    assert "/unlink" in text
    assert message.answer.await_args.kwargs["reply_markup"] is keyboard
    find.assert_not_awaited()


async def test_link_with_mapping_but_no_login_asks_to_log_in(monkeypatch):
    # H4: persona maps the chat (e.g. from the LMS link), but nobody logged in here: not "linked".
    message = _message()
    _no_login_account(monkeypatch, None, None)
    monkeypatch.setattr(link, "resolve_ory_id_from_chat", AsyncMock(return_value=X))
    monkeypatch.setattr("helpers.dual_write.get_email_from_ory_id", AsyncMock(return_value="anna@example.org"))
    await link.cmd_link(message)
    message.answer.assert_awaited_once()
    text = message.answer.await_args.args[0]
    assert "a***@example.org" in text and "привязан" not in text.lower()
    assert _buttons(message.answer.await_args.kwargs["reply_markup"]) == [
        (link.CONFIRM_FOUND_BUTTON_TEXT, LOGIN_URL, None),
        (link.OTHER_ACCOUNT_BUTTON_TEXT, None, "link_other"),
    ]


def _no_login_account(monkeypatch, lms_id, email):
    monkeypatch.setattr(link, "get_intern", AsyncMock(return_value={"language": "ru"}))
    monkeypatch.setattr(login_link, "login_proof", AsyncMock(return_value=None))
    monkeypatch.setattr(link, "resolve_ory_id_from_chat", AsyncMock(return_value=None))
    monkeypatch.setattr(link.aisystant, "find_user_by_tg", AsyncMock(return_value=lms_id))
    monkeypatch.setattr(link, "_migrate_workshop_payments", AsyncMock())
    monkeypatch.setattr(link, "get_lms_account_email", AsyncMock(return_value=email))
    monkeypatch.setattr(link, "login_url", AsyncMock(return_value=LOGIN_URL))


LOGIN_URL = "https://login.example.org/auth"


def _buttons(markup):
    return [(b.text, b.url, b.callback_data) for row in markup.inline_keyboard for b in row]



async def test_link_found_in_lms_asks_is_it_yours_and_writes_nothing(monkeypatch):
    # Pilot 10.12: offer the found account; "yes" is one button to the login, "no" asks for another one.
    message = _message()
    _no_login_account(monkeypatch, "lms-1", "anna@example.org")
    await link.cmd_link(message)
    message.answer.assert_awaited_once()
    text = message.answer.await_args.args[0]
    assert "a***@example.org" in text and "anna@" not in text
    assert "Это твой аккаунт?" in text
    assert "привязан" not in text.lower()
    assert _buttons(message.answer.await_args.kwargs["reply_markup"]) == [
        (link.CONFIRM_FOUND_BUTTON_TEXT, LOGIN_URL, None),
        (link.OTHER_ACCOUNT_BUTTON_TEXT, None, "link_other"),
    ]
    link._migrate_workshop_payments.assert_not_awaited()


async def test_link_unknown_to_lms_sends_one_login_message(monkeypatch):
    message = _message()
    _no_login_account(monkeypatch, None, None)
    await link.cmd_link(message)
    message.answer.assert_awaited_once()
    assert "Войди в аккаунт Aisystant или зарегистрируйся" in message.answer.await_args.args[0]
    assert _buttons(message.answer.await_args.kwargs["reply_markup"]) == [(link.LOGIN_BUTTON_TEXT, LOGIN_URL, None)]


async def test_other_account_turns_the_question_into_a_login_request(monkeypatch):
    callback = MagicMock()
    callback.from_user.id = T1
    callback.answer = AsyncMock()
    callback.message.edit_text = AsyncMock()
    login = MagicMock(name="login keyboard")
    monkeypatch.setattr(link, "login_keyboard", AsyncMock(return_value=login))
    await link.callback_link_other(callback)
    callback.message.edit_text.assert_awaited_once_with(link.OTHER_ACCOUNT_TEXT, reply_markup=login)


async def test_link_login_always_asks_for_the_password(monkeypatch):
    # A browser session of another account must not pick the account silently.
    from clients import ory_oauth as ory_module

    monkeypatch.setattr("db.queries.oauth_states.save_oauth_state", AsyncMock())
    monkeypatch.setattr("config.ORY_CLIENT_ID", "client")
    url = await link.login_url(T1)
    assert "prompt=login" in url
    plain, _state = await ory_module.ory_oauth.get_authorization_url(T1)
    assert "prompt=" not in plain


@pytest.mark.parametrize("lms_before, lms_of_login, outcome, lms_after", [
    ("lms-gmail", {X: "lms-school"}, "set", "lms-school"),
    ("lms-school", {X: "lms-school"}, "kept", "lms-school"),
    ("lms-gmail", {}, "cleared", None),
    (None, {}, "kept", None),
])
async def test_lms_link_follows_the_login_account(db, lms_before, lms_of_login, outcome, lms_after):
    fake = db(users={T1: {"lms": lms_before}}, lms_of=lms_of_login)
    assert await login_link.a_follows_login(T1, X) == (outcome, lms_after)
    assert fake.users[T1]["lms"] == lms_after


async def test_lms_link_kept_when_persona_is_down(db, monkeypatch):
    fake = db(users={T1: {"lms": "lms-gmail"}}, persona_down=True)
    monkeypatch.setattr(link, "_migrate_workshop_payments", AsyncMock())
    await link.lms_link_follows_login(T1, X)
    assert fake.users[T1]["lms"] == "lms-gmail"
    link._migrate_workshop_payments.assert_not_awaited()


async def test_new_lms_link_after_login_moves_workshop_payments(db, monkeypatch):
    db(users={T1: {"lms": "lms-gmail"}}, lms_of={X: "lms-school"})
    monkeypatch.setattr(link, "_migrate_workshop_payments", AsyncMock())
    await link.lms_link_follows_login(T1, X)
    link._migrate_workshop_payments.assert_awaited_once_with(T1, "lms-school")


def test_mask_email_keeps_first_letter_and_domain():
    assert link.mask_email("anna@example.org") == "a***@example.org"
    assert link.mask_email("broken") == "***"


async def _login_success(monkeypatch, *, onboarded, consented, first_link):
    bot = MagicMock()
    bot.send_message = AsyncMock()
    keyboard = object()
    monkeypatch.setattr(link, "get_intern", AsyncMock(return_value={"language": "ru", "onboarding_completed": onboarded}))
    monkeypatch.setattr(link, "tier_reply_keyboard", AsyncMock(return_value=keyboard))
    monkeypatch.setattr(link, "get_consent_grant", AsyncMock(return_value=consented))
    monkeypatch.setattr(link, "_link_next_steps", AsyncMock(return_value=("NEXT", None)))
    await link.send_login_success(bot, T1, X, "me@example.org", first_link=first_link)
    return bot, keyboard


async def test_login_success_is_one_message_with_keyboard_for_a_returning_person(monkeypatch):
    bot, keyboard = await _login_success(monkeypatch, onboarded=True, consented=True, first_link=False)
    bot.send_message.assert_awaited_once()
    kwargs = bot.send_message.await_args.kwargs
    assert kwargs["text"].startswith("✅ Готово! Привязан аккаунт Aisystant: me@example.org")
    assert kwargs["reply_markup"] is keyboard
    link._link_next_steps.assert_not_awaited()


async def test_first_login_of_a_newcomer_adds_next_steps_and_consent_offer(monkeypatch):
    bot, _ = await _login_success(monkeypatch, onboarded=False, consented=False, first_link=True)
    link._link_next_steps.assert_awaited_once()
    texts = [call.kwargs["text"] for call in bot.send_message.await_args_list]
    assert texts[0].startswith("✅ Готово!")
    assert texts[1:] == ["NEXT", link.CONSENT_OFFER_TEXT]
    assert not any("👌" in text for text in texts)


# ── consent ───────────────────────────────────────────────────────────────────


async def test_consent_without_login_token_says_so_with_login_button(monkeypatch):
    callback = MagicMock()
    callback.from_user.id = T1
    callback.answer = AsyncMock()
    callback.message.answer = AsyncMock()
    gateway = MagicMock()
    gateway.access_token_for = AsyncMock(return_value=None)
    gateway.grant_consent = AsyncMock()
    keyboard = object()
    monkeypatch.setattr(consent, "_resolve_account", AsyncMock(return_value=({"language": "ru"}, X)))
    monkeypatch.setattr(consent, "gateway_mcp", gateway)
    monkeypatch.setattr(consent, "_retry_keyboard", AsyncMock(return_value=keyboard))
    await consent.on_consent_accept(callback)
    callback.message.answer.assert_awaited_once_with(
        "🔑 Сначала войди в аккаунт — без входа согласие не сохранить.", reply_markup=keyboard
    )
    gateway.grant_consent.assert_not_awaited()


# ── /connect ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("c_account", "b_account", "asks_login"), [
    (X, None, False),
    (None, X, False),
    (None, None, True),
])
async def test_connect_asks_to_log_in_only_without_an_account(monkeypatch, c_account, b_account, asks_login):
    monkeypatch.setattr(connect, "ORY_CLIENT_ID", "client")
    monkeypatch.setattr(connect, "resolve_ory_id_from_chat", AsyncMock(return_value=c_account))
    monkeypatch.setattr(login_link, "read_b", AsyncMock(return_value=b_account))
    monkeypatch.setattr(connect.ory_oauth, "get_authorization_url", AsyncMock(return_value=("https://login", "s")))
    text, keyboard = await connect._build_t0_gate_message(T1)
    if asks_login:
        assert "войди в аккаунт Aisystant или зарегистрируйся" in text
        assert "создать аккаунт" not in text
        assert keyboard.inline_keyboard[0][0].text == "Войти или зарегистрироваться"
    else:
        assert (text, keyboard) == (None, None)


# ── read-path latency (H3) ────────────────────────────────────────────────────


async def test_read_path_gives_up_quickly_when_persona_hangs_and_opens_the_breaker(db, monkeypatch):
    import asyncio
    import time

    fake = db(users={T1: {"ory": Y}}, persona={Y: T2})
    calls = []

    async def hanging(_chat):
        calls.append(1)
        await asyncio.sleep(30)

    monkeypatch.setattr(login_link, "read_c_account", hanging)
    monkeypatch.setattr(login_link, "READ_PERSONA_TIMEOUT_S", 0.2)
    started = time.monotonic()
    assert await login_link.sync_login_link_on_read(T1) is None
    assert time.monotonic() - started < 1.5
    assert fake.writes() == [] and fake.users[T1]["ory"] == Y
    login_link._last_read_sync.clear()
    assert await login_link.sync_login_link_on_read(T1) is None  # breaker open: persona not asked again
    assert len(calls) == 1


async def test_get_intern_returns_promptly_when_persona_hangs(db, monkeypatch):
    import asyncio
    import time

    from db.queries import users

    db(users={T1: {"ory": Y}}, persona={Y: T2})

    async def hanging(_chat):
        await asyncio.sleep(30)

    monkeypatch.setattr(login_link, "read_c_account", hanging)
    monkeypatch.setattr(login_link, "READ_PERSONA_TIMEOUT_S", 0.2)
    monkeypatch.setattr(users, "_load_intern", AsyncMock(return_value={"chat_id": T1, "dt_user_id": Y}))
    started = time.monotonic()
    intern = await users.get_intern(T1)
    assert time.monotonic() - started < 1.5
    assert intern["dt_user_id"] == Y


async def test_failed_read_sync_retries_after_the_breaker(db, monkeypatch):
    # R3
    import asyncio

    db(users={T1: {"ory": Y}}, persona={Y: T2})

    async def hanging(_chat):
        await asyncio.sleep(30)

    monkeypatch.setattr(login_link, "read_c_account", hanging)
    monkeypatch.setattr(login_link, "READ_PERSONA_TIMEOUT_S", 0.05)
    assert await login_link.sync_login_link_on_read(T1) is None
    assert T1 not in login_link._last_read_sync
    assert login_link._read_breaker_until > 0


async def test_token_without_account_proves_login_of_the_index(monkeypatch):
    # R1: old token rows have ory_id NULL; they prove a login for this chat's users.ory_id.
    from clients.gateway_mcp import gateway_mcp
    from db.queries import ory_tokens

    monkeypatch.setattr(gateway_mcp, "_tokens", {})
    monkeypatch.setattr(ory_tokens, "load_one_ory_token", AsyncMock(return_value={"chat_id": T1, "ory_id": None}))
    monkeypatch.setattr(login_link, "read_b", AsyncMock(return_value=X))
    monkeypatch.setattr(login_link, "read_c_account", AsyncMock(return_value=X))
    assert await login_link.token_account(T1) == X
    assert await login_link.login_proof(T1) == X
    monkeypatch.setattr(login_link, "read_c_account", AsyncMock(return_value=Y))
    assert await login_link.login_proof(T1) is None  # B != C: no proof


async def test_no_tokens_is_no_login_proof(monkeypatch):
    from clients.gateway_mcp import gateway_mcp
    from db.queries import ory_tokens

    monkeypatch.setattr(gateway_mcp, "_tokens", {})
    monkeypatch.setattr(ory_tokens, "load_one_ory_token", AsyncMock(return_value=None))
    read_b = AsyncMock(return_value=X)
    monkeypatch.setattr(login_link, "read_b", read_b)
    assert await login_link.token_account(T1) is None
    read_b.assert_not_awaited()


async def test_recorded_token_account_wins_over_the_index(monkeypatch):
    from clients.gateway_mcp import gateway_mcp

    monkeypatch.setattr(gateway_mcp, "_tokens", {T1: {"access_token": "a", "ory_id": Y}})
    monkeypatch.setattr(login_link, "read_b", AsyncMock(return_value=X))
    assert await login_link.token_account(T1) == Y


# ── transfer ──────────────────────────────────────────────────────────────────


REQ = "33333333-3333-3333-3333-333333333333"
_REQUEST = link_transfer.TransferRequest(REQ, X, T1, T2, datetime(2026, 12, 10, 9, 5, tzinfo=timezone.utc))


@pytest.fixture
def queue(monkeypatch):
    """Messages queued through core.notification_service.enqueue: (chat, text, actions, class)."""
    queued = []

    async def enqueue(chat_id, klass, content_spec, **kwargs):
        queued.append((chat_id, content_spec["text"], content_spec.get("actions"), klass))
        return {"notification_id": len(queued), "status": "queued"}

    monkeypatch.setattr("core.notification_service.enqueue", enqueue)
    return queued


@pytest.fixture
def flag_on(monkeypatch):
    monkeypatch.setenv("LINK_TRANSFER_ENABLED", "true")


@contextlib.asynccontextmanager
async def _locked(_chat_id):
    yield MagicMock(fetchval=AsyncMock(return_value=X))


async def _login(monkeypatch, *, holder, claim=("claimed", None), superseded=(), link_error=None, take_error=None):
    import oauth_server

    request = MagicMock()
    request.query = {"code": "c", "state": "s"}
    link_ory, save_tokens, create = AsyncMock(return_value=True, side_effect=link_error), AsyncMock(), AsyncMock()
    bot = MagicMock()
    bot.send_message = AsyncMock()
    create.return_value = (_REQUEST, list(superseded))
    clear_c, claim_mock = AsyncMock(), AsyncMock(return_value=claim)
    take = AsyncMock(return_value=claim, side_effect=take_error)
    follow = AsyncMock()
    with patch("handlers.link.lms_link_follows_login", follow), \
            patch.object(oauth_server.ory_oauth, "validate_state", AsyncMock(return_value=T2)), \
            patch.object(oauth_server.ory_oauth, "exchange_code", AsyncMock(return_value={"access_token": "a"})), \
            patch.object(oauth_server.ory_oauth, "get_userinfo", AsyncMock(return_value={"sub": X, "email": "me@example.org"})), \
            patch("db.queries.login_link.find_other_holder", AsyncMock(return_value=holder)), \
            patch("db.queries.login_link.read_b", AsyncMock(return_value=None)), \
            patch("db.queries.login_link.sync_login_link", AsyncMock()), \
            patch("db.queries.login_link.clear_c_of_chat", clear_c), \
            patch("db.queries.login_link.take_from_unproven_holder", take), \
            patch("db.queries.identity.claim_telegram_for_login_account", claim_mock), \
            patch("db.queries.identity.link_ory", link_ory), \
            patch("db.queries.ory_tokens.save_ory_tokens", save_tokens), \
            patch("clients.gateway_mcp.gateway_mcp", MagicMock()), \
            patch("db.queries.link_transfer.create_request", create), \
            patch("helpers.dual_write.get_email_from_ory_id", AsyncMock(return_value="me@example.org")), \
            patch("db.connection.get_pool", AsyncMock(side_effect=RuntimeError("no db in test"))), \
            patch.object(oauth_server, "_ory_link_write_lock", _locked), \
            patch.object(oauth_server, "_bot_instance", bot):
        response = await oauth_server.ory_callback_handler(request)
    return SimpleNamespace(response=response, bot=bot, create=create, link_ory=link_ory,
                           save_tokens=save_tokens, clear_c=clear_c, take=take, claim=claim_mock, follow=follow)


async def test_login_without_persona_row_drops_the_lms_mapping_of_this_chat(monkeypatch, queue):
    # H1: persona has no row for login account Y while C(chat) = X from the LMS link: the login wins.
    result = await _login(monkeypatch, holder=None, claim=("no_row", None))
    assert result.response.status == 200
    result.clear_c.assert_awaited_once_with(T2)
    result.link_ory.assert_awaited_once()
    result.save_tokens.assert_awaited_once()
    result.follow.assert_awaited_once_with(T2, X)


async def test_failed_login_without_persona_row_keeps_old_mapping(monkeypatch, queue):
    # R2: the old mapping goes only after the link succeeded.
    from db.queries.identity import OryAccountAlreadyLinked

    result = await _login(monkeypatch, holder=None, claim=("no_row", None), link_error=OryAccountAlreadyLinked(T2))
    assert result.response.status == 409
    result.clear_c.assert_not_awaited()
    result.save_tokens.assert_not_awaited()
    result.follow.assert_not_awaited()


async def test_late_holder_found_by_the_claim_gets_the_holder_answer(monkeypatch, queue):
    # M3: another Telegram took the account between the holder check and the claim.
    monkeypatch.setenv("LINK_TRANSFER_ENABLED", "false")
    result = await _login(monkeypatch, holder=None, claim=("held", T1))
    assert result.response.status == 409 and "/unlink" in result.response.text
    result.link_ory.assert_not_awaited()
    result.save_tokens.assert_not_awaited()


async def test_transfer_flag_off_keeps_the_rejection_and_points_to_unlink(monkeypatch, queue):
    monkeypatch.setenv("LINK_TRANSFER_ENABLED", "false")
    result = await _login(monkeypatch, holder=login_link.OtherHolder(T1, True))
    assert result.response.status == 409
    assert "/unlink" in result.response.text
    result.create.assert_not_awaited()
    result.link_ory.assert_not_awaited()
    result.save_tokens.assert_not_awaited()
    assert queue == []
    assert [c.kwargs["chat_id"] for c in result.bot.send_message.await_args_list] == [T2]
    assert "/unlink" in result.bot.send_message.await_args.kwargs["text"]


async def test_login_wins_over_a_holder_that_never_logged_in(monkeypatch, queue, flag_on):
    # Pilot 10.12: the LMS loader gave the account to T1, T1 never logged in to it; the login in T2 takes it.
    result = await _login(monkeypatch, holder=login_link.OtherHolder(T1, False))
    assert result.response.status == 200
    result.take.assert_awaited_once_with(T2, X, T1)
    result.claim.assert_not_awaited()
    result.link_ory.assert_awaited_once()
    result.save_tokens.assert_awaited_once()
    result.create.assert_not_awaited()
    assert queue == []


async def test_holder_that_logged_in_during_the_take_keeps_the_account(monkeypatch, queue):
    # The recheck under the holder's lock found a login: same answer as a logged-in holder.
    monkeypatch.setenv("LINK_TRANSFER_ENABLED", "false")
    result = await _login(monkeypatch, holder=login_link.OtherHolder(T1, False), claim=("held", T1))
    assert result.response.status == 409 and "/unlink" in result.response.text
    result.link_ory.assert_not_awaited()
    result.save_tokens.assert_not_awaited()


async def test_failed_take_writes_nothing_more(monkeypatch, queue):
    result = await _login(monkeypatch, holder=login_link.OtherHolder(T1, False), take_error=RuntimeError("db"))
    assert result.response.status == 503
    result.link_ory.assert_not_awaited()
    result.save_tokens.assert_not_awaited()


async def test_transfer_flag_on_asks_the_holder_and_tells_the_new_telegram(monkeypatch, queue, flag_on):
    older = link_transfer.TransferRequest(
        "44444444-4444-4444-4444-444444444444", X, T1, 3003, datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc),
    )
    result = await _login(monkeypatch, holder=login_link.OtherHolder(T1, True), superseded=[older])
    result.create.assert_awaited_once_with(X, T1, T2)
    result.link_ory.assert_not_awaited()
    result.save_tokens.assert_not_awaited()
    assert result.response.status == 409
    assert "Я отправил туда запрос на перенос" in result.response.text
    result.bot.send_message.assert_not_awaited()
    sent = {chat: (text, actions, klass) for chat, text, actions, klass in queue}
    assert set(sent) == {T1, T2, 3003}
    assert sent[3003][0] == transfer_handlers.NOT_CONFIRMED_TEXT  # M5: superseded request is told
    assert "(время входа: 12:05 МСК)" in sent[T1][0]
    assert sent[T1][1] == [
        {"label": "Да, перенести", "action": f"lt:y:{REQ}"}, {"label": "Нет", "action": f"lt:n:{REQ}"},
    ]
    assert sent[T1][2] == "critical"
    assert sent[T2][0] == "Аккаунт me@example.org привязан к другому Telegram. Я отправил туда запрос на перенос."


def _press(data, chat=T1):
    callback = MagicMock()
    callback.data = data
    callback.from_user.id = chat
    callback.answer = AsyncMock()
    callback.message.answer = AsyncMock()
    callback.message.edit_reply_markup = AsyncMock()
    return callback


def _fake_link_ory(fake):
    async def link_ory(chat, account, _email):
        fake.log.append(("bot", "link_ory", (chat, account)))
        fake.users[chat]["ory"] = account
        return True
    return link_ory


async def test_yes_moves_the_account_fail_closed(db, monkeypatch, queue, flag_on):
    fake = db(users={T1: {"ory": X, "lms": "lms-1"}, T2: {"ory": None}}, persona={X: T1}, tokens=X)
    decide = AsyncMock(return_value=_REQUEST)
    monkeypatch.setattr(link_transfer, "decide", decide)
    monkeypatch.setattr("helpers.dual_write.get_email_from_ory_id", AsyncMock(return_value="me@example.org"))
    monkeypatch.setattr("db.queries.identity.link_ory", _fake_link_ory(fake))
    monkeypatch.setattr("handlers.link.login_url", AsyncMock(return_value="https://login"))
    callback = _press(f"lt:y:{REQ}")
    await transfer_handlers.on_transfer_yes(callback)

    decide.assert_awaited_once_with(REQ, T1, "yes")
    login_link.drop_gateway_tokens.assert_awaited_once_with(T1)
    locks = [i for i, (_d, sql, _a) in enumerate(fake.log) if sql.startswith("SELECT pg_advisory_xact_lock")]
    assert [fake.log[i][2] for i in locks] == [(str(T1),), (str(T2),)]  # both chats, smaller id first
    old_index = fake.index_of("UPDATE public.users SET ory_id = NULL")
    persona_move = fake.index_of("UPDATE public.ory_identity SET telegram_id = $1 WHERE account_id")
    old_lms = fake.index_of("SET aisystant_id = NULL")
    new_index = fake.index_of("link_ory")
    assert locks[-1] < old_index < persona_move < old_lms < new_index
    assert fake.persona[X] == T2
    assert fake.users == {T1: {"ory": None, "lms": None}, T2: {"ory": X}}
    assert queue == [(
        T2, transfer_handlers.done_text("me@example.org"),
        [{"label": "🔑 Войти в Aisystant", "url": "https://login"}], "critical",
    )]
    callback.message.answer.assert_awaited_once_with("Аккаунт me@example.org перенесён в другой Telegram")


async def test_yes_keeps_other_access_of_the_old_telegram(db, monkeypatch, queue, flag_on):
    # M1: the old Telegram's B and tokens belong to another account: they stay.
    fake = db(users={T1: {"ory": Y}, T2: {"ory": None}}, persona={X: T1, Y: None}, tokens=Y)
    monkeypatch.setattr(link_transfer, "decide", AsyncMock(return_value=_REQUEST))
    monkeypatch.setattr("helpers.dual_write.get_email_from_ory_id", AsyncMock(return_value=None))
    monkeypatch.setattr("db.queries.identity.link_ory", _fake_link_ory(fake))
    monkeypatch.setattr("handlers.link.login_url", AsyncMock(return_value=None))
    await transfer_handlers.on_transfer_yes(_press(f"lt:y:{REQ}"))
    login_link.drop_gateway_tokens.assert_not_awaited()
    assert fake.persona[X] == T2
    assert fake.users[T2]["ory"] == X


async def test_yes_aborts_before_any_write_when_the_account_moved_meanwhile(db, monkeypatch, queue, flag_on):
    fake = db(users={T1: {"ory": X}, T2: {"ory": None}}, persona={X: None}, tokens=X)
    monkeypatch.setattr(link_transfer, "decide", AsyncMock(return_value=_REQUEST))
    monkeypatch.setattr("helpers.dual_write.get_email_from_ory_id", AsyncMock(return_value=None))
    link_ory = AsyncMock()
    monkeypatch.setattr("db.queries.identity.link_ory", link_ory)
    callback = _press(f"lt:y:{REQ}")
    await transfer_handlers.on_transfer_yes(callback)
    link_ory.assert_not_awaited()
    login_link.drop_gateway_tokens.assert_not_awaited()
    assert fake.writes() == []
    assert fake.users[T1]["ory"] == X
    assert "Не получилось перенести" in callback.message.answer.await_args.args[0]


async def test_no_tells_both_telegrams_and_moves_nothing(monkeypatch, queue, flag_on):
    monkeypatch.setattr(link_transfer, "decide", AsyncMock(return_value=_REQUEST))
    perform = AsyncMock()
    monkeypatch.setattr(link_transfer, "perform_transfer", perform)
    callback = _press(f"lt:n:{REQ}")
    await transfer_handlers.on_transfer_no(callback)
    link_transfer.decide.assert_awaited_once_with(REQ, T1, "no")
    perform.assert_not_awaited()
    assert [(chat, text) for chat, text, _a, _k in queue] == [(T2, transfer_handlers.NOT_CONFIRMED_TEXT)]
    assert "смени пароль" in callback.message.answer.await_args.args[0]


async def test_press_on_a_closed_or_foreign_request_changes_nothing(monkeypatch, queue, flag_on):
    # decide() returns None for a repeated "Да" or a press by someone who does not hold the request.
    decide = AsyncMock(return_value=None)
    monkeypatch.setattr(link_transfer, "decide", decide)
    perform = AsyncMock()
    monkeypatch.setattr(link_transfer, "perform_transfer", perform)
    callback = _press(f"lt:y:{REQ}", chat=9999)
    await transfer_handlers.on_transfer_yes(callback)
    decide.assert_awaited_once_with(REQ, 9999, "yes")
    perform.assert_not_awaited()
    callback.message.answer.assert_awaited_once_with(transfer_handlers.REQUEST_GONE_TEXT)
    assert queue == []


@pytest.mark.parametrize("handler", ["on_transfer_yes", "on_transfer_no"])
async def test_presses_with_the_flag_off_never_touch_the_database(monkeypatch, queue, handler):
    monkeypatch.delenv("LINK_TRANSFER_ENABLED", raising=False)
    monkeypatch.setattr(link_transfer, "get_pool", AsyncMock(side_effect=AssertionError("table touched")))
    decide = AsyncMock()
    monkeypatch.setattr(link_transfer, "decide", decide)
    callback = _press(f"lt:y:{REQ}")
    await getattr(transfer_handlers, handler)(callback)
    decide.assert_not_awaited()
    callback.answer.assert_awaited_once()
    callback.message.answer.assert_awaited_once_with(transfer_handlers.REQUEST_GONE_TEXT)


async def test_malformed_request_id_is_rejected_without_a_query(monkeypatch, queue, flag_on):
    decide = AsyncMock()
    monkeypatch.setattr(link_transfer, "decide", decide)
    callback = _press("lt:y:not-a-uuid")
    await transfer_handlers.on_transfer_yes(callback)
    decide.assert_not_awaited()
    callback.message.answer.assert_awaited_once_with(transfer_handlers.REQUEST_GONE_TEXT)


async def test_expiry_tells_the_asking_telegram(monkeypatch, queue, flag_on):
    monkeypatch.setattr(link_transfer, "expire_due", AsyncMock(return_value=[_REQUEST]))
    assert await transfer_handlers.notify_expired() == 1
    assert [(chat, text) for chat, text, _a, _k in queue] == [(T2, transfer_handlers.NOT_CONFIRMED_TEXT)]


async def test_flag_off_never_touches_the_request_table(monkeypatch, queue):
    monkeypatch.delenv("LINK_TRANSFER_ENABLED", raising=False)
    get_pool = AsyncMock(side_effect=AssertionError("table touched"))
    monkeypatch.setattr(link_transfer, "get_pool", get_pool)
    assert await transfer_handlers.notify_expired() == 0
    get_pool.assert_not_awaited()
    assert queue == []


def test_decide_is_atomic_and_bound_to_the_holder():
    import inspect

    source = _norm(inspect.getsource(link_transfer.decide))
    assert "UPDATE development.link_transfer_requests" in source
    assert "WHERE id = $1::uuid AND from_chat = $2 AND decided_at IS NULL" in source
    assert "created_at > NOW() - $4 * INTERVAL '1 hour'" in source
    assert re.search(r"FOR UPDATE", inspect.getsource(link_transfer.move_persona_mapping))


# ── audit ─────────────────────────────────────────────────────────────────────


def test_audit_counts_each_class():
    b = {1: "a", 2: "b", 3: "c", 5: "z", 6: "q", 7: "r", 8: "s"}
    c = {1: "a", 4: "d", 5: "e", 9: "b"}
    tokens = {6: "q", 7: None, 8: "other"}
    counts = classify(b, c, persona_accounts={"a", "b", "c", "z"}, token_by_chat=tokens)
    # 1 consistent; 2 (C(b)=9), 3 (C(c) empty), 5 (C(z) empty) stale
    assert (counts.consistent, counts.stale) == (1, 3)
    # persona has no row for q, r, s: 6 and 7 have a login proof (7 via an unrecorded token account), 8 not
    assert (counts.unknown_with_proof, counts.unknown_without_proof) == (2, 1)
    # 4 and 9 have C but no B; 5 has C=e but B=z
    assert (counts.unfinished, counts.conflict) == (2, 1)
    assert counts.failed


def test_audit_passes_with_proven_unknown_accounts_and_unfinished_rows():
    counts = classify({1: "a", 2: "q"}, {1: "a", 3: "b"}, persona_accounts={"a", "b"}, token_by_chat={2: "q"})
    assert (counts.consistent, counts.stale, counts.unknown_with_proof, counts.unknown_without_proof) == (1, 0, 1, 0)
    assert (counts.unfinished, counts.conflict) == (1, 0)
    assert not counts.failed


def test_audit_fails_on_an_unproven_unknown_account():
    counts = classify({2: "q"}, {}, persona_accounts=set(), token_by_chat={})
    assert counts.unknown_without_proof == 1 and counts.failed


# ── other "linked" screens and writers ────────────────────────────────────────


async def test_settings_aisystant_screen_is_the_link_screen_without_linked_claim(monkeypatch):
    from states.common.settings import SettingsState

    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    button = InlineKeyboardButton(text="🔑 Войти в Aisystant", url="https://login")
    login = InlineKeyboardMarkup(inline_keyboard=[[button]])
    monkeypatch.setattr(link, "build_link_screen", AsyncMock(
        return_value=link.LinkScreen(False, "🔑 Нашёл в LMS аккаунт a***@example.org.", login)
    ))
    fake_self = SimpleNamespace(_get_lang=lambda _u: "ru", _get_chat_id=lambda _u: T1)
    callback = MagicMock()
    callback.message.edit_text = AsyncMock()
    callback.message.answer = AsyncMock()
    await SettingsState._show_aisystant_connection(fake_self, object(), callback)
    callback.message.edit_text.assert_awaited_once()
    text = callback.message.edit_text.await_args.args[0]
    rows = callback.message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert "привязан" not in text.lower()
    assert rows[0] == [button] and rows[-1][0].callback_data == "settings_back_to_menu"
    callback.message.answer.assert_not_awaited()  # no separate keyboard message


async def test_onboarding_link_button_shows_the_one_link_screen(monkeypatch):
    from handlers import onboarding

    screen = AsyncMock()
    monkeypatch.setattr(link, "send_link_screen", screen)
    monkeypatch.setattr(onboarding, "get_intern", AsyncMock(return_value={"language": "ru"}))
    save = AsyncMock()
    monkeypatch.setattr(aisystant_queries, "save_aisystant_link", save)
    callback = MagicMock()
    callback.from_user.id = T1
    callback.answer = AsyncMock()
    callback.message.edit_reply_markup = AsyncMock()
    callback.message.answer = AsyncMock()
    await onboarding.on_onboarding_link_start(callback)
    screen.assert_awaited_once_with(callback.message, T1, "ru")
    callback.message.answer.assert_not_awaited()


def test_only_the_index_sync_and_the_login_write_the_account_index():
    # M8 sweep: public.users.ory_id is written only by login_link (index of persona) and identity.link_ory.
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    writers = set()
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in {"tests", "archive", "migrations", ".venv", "__pycache__", "scripts"}]
        for name in files:
            if name.endswith(".py"):
                path = os.path.join(folder, name)
                if re.search(r"UPDATE public\.users SET ory_id", _norm(open(path, encoding="utf-8").read())):
                    writers.add(os.path.relpath(path, root))
    assert writers == {"db/queries/login_link.py", "db/queries/identity.py"}


def _holder_env(monkeypatch, *, b_holders, c_holder, logged_in):
    """b_holders: answers of b_holder before/after the sync; c_holder: C(X); logged_in: chat -> bool."""
    answers = list(b_holders)
    monkeypatch.setattr(login_link, "b_holder", AsyncMock(side_effect=lambda *_: answers.pop(0)))
    monkeypatch.setattr(login_link, "sync_login_link", AsyncMock())
    monkeypatch.setattr(login_link, "read_c_telegram", AsyncMock(return_value=(c_holder is not None, c_holder)))
    monkeypatch.setattr(login_link, "logged_in_to", AsyncMock(side_effect=lambda chat, _acc: logged_in[chat]))


async def test_holder_by_persona_with_a_login_keeps_the_account(monkeypatch):
    _holder_env(monkeypatch, b_holders=[None], c_holder=T1, logged_in={T1: True})
    assert await login_link.find_other_holder(X, T2) == login_link.OtherHolder(T1, True)


async def test_holder_by_persona_without_a_login_can_be_taken(monkeypatch):
    # The LMS loader wrote C(X) = T1; T1 never logged in to X.
    _holder_env(monkeypatch, b_holders=[None], c_holder=T1, logged_in={T1: False})
    assert await login_link.find_other_holder(X, T2) == login_link.OtherHolder(T1, False)


async def test_index_kept_by_the_sync_counts_as_a_login(monkeypatch):
    _holder_env(monkeypatch, b_holders=[T1, T1], c_holder=None, logged_in={})
    assert await login_link.find_other_holder(X, T2) == login_link.OtherHolder(T1, True)


@pytest.mark.parametrize(
    "db_row, cached, expected",
    [
        ({"ory_id": X}, None, True),
        ({"ory_id": Y}, None, False),
        ({"ory_id": None}, None, True),  # account not recorded: unknown never lets the account go
        ({"ory_id": Y}, {"ory_id": X}, False),  # the shared store wins over this process's cache
        (None, {"ory_id": X}, True),
        (None, {"ory_id": None}, True),
        (None, None, False),
    ],
)
async def test_logged_in_to_reads_the_shared_store_first(monkeypatch, db_row, cached, expected):
    import sys

    gateway = sys.modules["clients.gateway_mcp"].gateway_mcp
    monkeypatch.setattr(gateway, "_tokens", {T1: cached} if cached is not None else {})
    monkeypatch.setattr("db.queries.ory_tokens.load_one_ory_token", AsyncMock(return_value=db_row))
    assert await login_link.logged_in_to(T1, X) is expected


def _take_env(monkeypatch, *, logged_in, claim):
    from db.queries import identity
    from helpers import dual_write

    events = []

    @contextlib.asynccontextmanager
    async def write_lock(chat):
        events.append(("lock", chat))
        yield
        events.append(("unlock", chat))

    lock = MagicMock()
    lock.__aenter__, lock.__aexit__ = AsyncMock(), AsyncMock(return_value=False)
    monkeypatch.setattr(login_link, "chat_write_lock", write_lock)
    monkeypatch.setattr(bot_profile, "chat_lock", AsyncMock(return_value=lock))
    check = AsyncMock(side_effect=lambda *a: events.append(("check",)) or logged_in)
    monkeypatch.setattr(login_link, "logged_in_to", check)
    monkeypatch.setattr(login_link, "_write_b", AsyncMock(side_effect=lambda *a: events.append(("clear_b",) + a[1:])))

    async def fake_claim(chat, account, *, take_from):
        events.append(("claim", chat, account, take_from))
        return claim

    monkeypatch.setattr(identity, "claim_telegram_for_login_account", fake_claim)
    dual_write._ory_cache[T1] = X
    return events, dual_write._ory_cache


async def test_take_clears_the_holder_index_around_the_move_under_its_lock(monkeypatch):
    events, cache = _take_env(monkeypatch, logged_in=False, claim=("claimed", None))
    assert await login_link.take_from_unproven_holder(T2, X, T1) == ("claimed", None)
    assert events == [
        ("lock", T1), ("check",), ("clear_b", T1, X), ("claim", T2, X, T1), ("clear_b", T1, X), ("unlock", T1),
    ]
    assert T1 not in cache


async def test_take_rechecks_the_login_under_the_lock(monkeypatch):
    events, cache = _take_env(monkeypatch, logged_in=True, claim=("claimed", None))
    assert await login_link.take_from_unproven_holder(T2, X, T1) == ("held", T1)
    assert events == [("lock", T1), ("check",), ("unlock", T1)]
    assert cache[T1] == X
    cache.pop(T1, None)


@pytest.mark.parametrize(
    "persona, moved",
    [((True, T2), False), ((True, None), False), ((False, None), False), ((True, T1), True)],
)
async def test_login_drops_its_tokens_when_the_account_moved_meanwhile(monkeypatch, persona, moved):
    # Cross-bot race: a take in the other bot is not serialized with this chat's lock.
    import oauth_server

    drop, write_b = AsyncMock(), AsyncMock()
    monkeypatch.setattr(login_link, "read_c_telegram", AsyncMock(return_value=persona))
    monkeypatch.setattr(login_link, "drop_gateway_tokens", drop)
    monkeypatch.setattr(login_link, "_write_b", write_b)
    assert await oauth_server._account_moved_during_login(T2, X) is moved
    if moved:
        drop.assert_awaited_once_with(T2)
        write_b.assert_awaited_once_with(login_link._CLEAR_B_IF, T2, X)
    else:
        drop.assert_not_awaited()
        write_b.assert_not_awaited()


# ── M9: /unlink sticks against the silent auto-link ───────────────────────────


async def test_unlink_keeps_the_time_as_the_unlinked_by_person_mark(db, monkeypatch):
    fake = db(users={T1: {"ory": X, "lms": "lms-1"}}, persona={X: T1})
    monkeypatch.setattr(aisystant_queries, "post_event", AsyncMock())
    await aisystant_queries.remove_aisystant_link(T1)
    unlink_sql = fake.log[fake.index_of("SET aisystant_id = NULL")]
    assert "aisystant_linked_at = NOW()" in " ".join(str(unlink_sql).split())


@pytest.mark.parametrize("unlinked, expected", [(True, None), (False, "lms-1")])
async def test_start_auto_link_respects_a_person_unlink(monkeypatch, unlinked, expected):
    import importlib

    from handlers import onboarding

    client = importlib.import_module("clients.aisystant").aisystant

    save = AsyncMock()
    monkeypatch.setattr(aisystant_queries, "get_aisystant_id", AsyncMock(return_value=None))
    monkeypatch.setattr(aisystant_queries, "unlinked_by_person", AsyncMock(return_value=unlinked))
    monkeypatch.setattr(aisystant_queries, "save_aisystant_link", save)
    monkeypatch.setattr(client, "find_user_by_tg", AsyncMock(return_value="lms-1"))
    assert await onboarding._try_auto_link(T1) == expected
    assert save.await_count == (0 if unlinked else 1)
