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

    def __init__(self, users=None, persona=None, persona_down=False):
        self.users = {chat: dict(row) for chat, row in (users or {}).items()}
        self.persona = dict(persona or {})  # account -> telegram_id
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
        if "SET aisystant_id = NULL" in sql:
            self.users[args[0]]["lms"] = None
            return "UPDATE 1"
        raise AssertionError(f"unexpected bot SQL: {sql}")

    def persona_q(self, sql, args):
        self.log.append(("persona", sql, args))
        if self.persona_down:
            raise ConnectionError("persona down")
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
    def install(**kwargs):
        fake = FakeDB(**kwargs)
        for module in (login_link, link_transfer):
            monkeypatch.setattr(module, "get_pool", fake.pool("bot"))
            monkeypatch.setattr(module, "get_persona_pool", fake.pool("persona"))
        monkeypatch.setattr(aisystant_queries, "get_pool", fake.pool("bot"))
        monkeypatch.setattr(bot_profile, "mirror_enabled_for", lambda _chat: False)
        monkeypatch.setattr(login_link, "drop_gateway_tokens", AsyncMock())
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


async def test_sync_keeps_index_when_persona_does_not_know_the_account_yet(db):
    fake = db(users={T1: {"ory": Y}}, persona={})
    assert (await login_link.sync_login_link(T1)).outcome == "unknown_account"
    assert fake.users[T1]["ory"] == Y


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


async def test_link_with_login_account_sends_exactly_one_message_with_keyboard(monkeypatch):
    message, keyboard = _message(), object()
    find = AsyncMock()
    monkeypatch.setattr(link, "get_intern", AsyncMock(return_value={"language": "ru"}))
    monkeypatch.setattr(link, "resolve_ory_id_from_chat", AsyncMock(return_value=X))
    monkeypatch.setattr(link.aisystant, "find_user_by_tg", find)
    monkeypatch.setattr(link, "tier_reply_keyboard", AsyncMock(return_value=keyboard))
    monkeypatch.setattr(aisystant_queries, "get_known_account_email", AsyncMock(return_value="me@example.org"))
    await link.cmd_link(message)
    message.answer.assert_awaited_once()
    text = message.answer.await_args.args[0]
    assert "Привязан аккаунт Aisystant:</b> me@example.org" in text
    assert "/unlink" in text
    assert message.answer.await_args.kwargs["reply_markup"] is keyboard
    find.assert_not_awaited()


def _no_login_account(monkeypatch, lms_id, email):
    monkeypatch.setattr(link, "get_intern", AsyncMock(return_value={"language": "ru"}))
    monkeypatch.setattr(link, "resolve_ory_id_from_chat", AsyncMock(return_value=None))
    monkeypatch.setattr(link.aisystant, "find_user_by_tg", AsyncMock(return_value=lms_id))
    monkeypatch.setattr(link, "save_aisystant_link", AsyncMock())
    monkeypatch.setattr(link, "_migrate_workshop_payments", AsyncMock())
    monkeypatch.setattr(link, "get_lms_account_email", AsyncMock(return_value=email))
    login = MagicMock(name="login keyboard")
    monkeypatch.setattr(link, "login_keyboard", AsyncMock(return_value=login))
    return login


async def test_link_found_in_lms_asks_to_log_in_and_never_says_linked(monkeypatch):
    message = _message()
    login = _no_login_account(monkeypatch, "lms-1", "anna@example.org")
    await link.cmd_link(message)
    message.answer.assert_awaited_once()
    text = message.answer.await_args.args[0]
    assert "a***@example.org" in text and "anna@" not in text
    assert "Войди" in text
    assert "привязан" not in text.lower()
    assert message.answer.await_args.kwargs["reply_markup"] is login
    link.save_aisystant_link.assert_awaited_once_with(T1, "lms-1")


async def test_link_unknown_to_lms_sends_one_login_message(monkeypatch):
    message = _message()
    login = _no_login_account(monkeypatch, None, None)
    await link.cmd_link(message)
    message.answer.assert_awaited_once()
    assert "Войди в аккаунт Aisystant или зарегистрируйся" in message.answer.await_args.args[0]
    assert message.answer.await_args.kwargs["reply_markup"] is login
    link.save_aisystant_link.assert_not_awaited()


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


# ── transfer ──────────────────────────────────────────────────────────────────


@pytest.fixture
def queue(monkeypatch):
    """Messages queued through core.notification_service.enqueue: chat -> list of (text, actions, class)."""
    queued = []

    async def enqueue(chat_id, klass, content_spec, **kwargs):
        queued.append((chat_id, content_spec["text"], content_spec.get("actions"), klass))
        return {"notification_id": len(queued), "status": "queued"}

    monkeypatch.setattr("core.notification_service.enqueue", enqueue)
    return queued


@contextlib.asynccontextmanager
async def _locked(_chat_id):
    yield MagicMock(fetchval=AsyncMock(return_value=X))


async def _login_held_elsewhere(monkeypatch, flag, queue):
    import oauth_server

    monkeypatch.setenv("LINK_TRANSFER_ENABLED", "true" if flag else "false")
    request = MagicMock()
    request.query = {"code": "c", "state": "s"}
    link_ory, save_tokens, create = AsyncMock(), AsyncMock(), AsyncMock()
    bot = MagicMock()
    bot.send_message = AsyncMock()
    created = link_transfer.TransferRequest("req-1", X, T1, T2, datetime(2026, 12, 10, 9, 5, tzinfo=timezone.utc))
    create.return_value = created
    with patch.object(oauth_server.ory_oauth, "validate_state", AsyncMock(return_value=T2)), \
            patch.object(oauth_server.ory_oauth, "exchange_code", AsyncMock(return_value={"access_token": "a"})), \
            patch.object(oauth_server.ory_oauth, "get_userinfo", AsyncMock(return_value={"sub": X, "email": "me@example.org"})), \
            patch("db.queries.login_link.find_other_holder", AsyncMock(return_value=T1)), \
            patch("db.queries.identity.link_ory", link_ory), \
            patch("db.queries.ory_tokens.save_ory_tokens", save_tokens), \
            patch("db.queries.link_transfer.create_request", create), \
            patch("helpers.dual_write.get_email_from_ory_id", AsyncMock(return_value="me@example.org")), \
            patch.object(oauth_server, "_ory_link_write_lock", _locked), \
            patch.object(oauth_server, "_bot_instance", bot):
        response = await oauth_server.ory_callback_handler(request)
    link_ory.assert_not_awaited()
    save_tokens.assert_not_awaited()
    return response, bot, create


async def test_transfer_flag_off_keeps_the_rejection_and_points_to_unlink(monkeypatch, queue):
    response, bot, create = await _login_held_elsewhere(monkeypatch, False, queue)
    assert response.status == 409
    assert "/unlink" in response.text
    create.assert_not_awaited()
    assert queue == []
    assert [c.kwargs["chat_id"] for c in bot.send_message.await_args_list] == [T2]
    assert "/unlink" in bot.send_message.await_args.kwargs["text"]


async def test_transfer_flag_on_asks_the_holder_and_tells_the_new_telegram(monkeypatch, queue):
    response, bot, create = await _login_held_elsewhere(monkeypatch, True, queue)
    create.assert_awaited_once_with(X, T1, T2)
    assert response.status == 409
    assert "Я отправил туда запрос на перенос" in response.text
    bot.send_message.assert_not_awaited()
    sent = {chat: (text, actions, klass) for chat, text, actions, klass in queue}
    assert set(sent) == {T1, T2}
    assert "(время входа: 12:05 МСК)" in sent[T1][0]
    assert sent[T1][1] == [
        {"label": "Да, перенести", "action": "lt:y:req-1"}, {"label": "Нет", "action": "lt:n:req-1"},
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


_REQUEST = link_transfer.TransferRequest("req-1", X, T1, T2, datetime(2026, 12, 10, 9, 5, tzinfo=timezone.utc))


async def test_yes_moves_the_account_fail_closed(db, monkeypatch, queue):
    fake = db(users={T1: {"ory": X}, T2: {"ory": None}}, persona={X: T1})
    decide = AsyncMock(return_value=_REQUEST)
    monkeypatch.setattr(link_transfer, "decide", decide)
    monkeypatch.setattr("helpers.dual_write.get_email_from_ory_id", AsyncMock(return_value="me@example.org"))

    async def link_ory(chat, account, _email):
        fake.log.append(("bot", "link_ory", (chat, account)))
        fake.users[chat]["ory"] = account
        return True

    monkeypatch.setattr("db.queries.identity.link_ory", link_ory)
    callback = _press("lt:y:req-1")
    await transfer_handlers.on_transfer_yes(callback)

    decide.assert_awaited_once_with("req-1", T1, "yes")
    login_link.drop_gateway_tokens.assert_awaited_once_with(T1)
    old_index = fake.index_of("UPDATE public.users SET ory_id = NULL")
    persona_move = fake.index_of("UPDATE public.ory_identity SET telegram_id = $1 WHERE account_id")
    new_index = fake.index_of("link_ory")
    assert old_index < persona_move < new_index
    assert fake.persona[X] == T2
    assert fake.users == {T1: {"ory": None}, T2: {"ory": X}}
    assert [(chat, text) for chat, text, _a, _k in queue] == [
        (T2, "Готово! Аккаунт me@example.org теперь привязан к этому Telegram")
    ]
    callback.message.answer.assert_awaited_once_with("Аккаунт me@example.org перенесён в другой Telegram")


async def test_yes_aborts_when_the_account_moved_meanwhile(db, monkeypatch, queue):
    fake = db(users={T1: {"ory": None}, T2: {"ory": None}}, persona={X: None})
    monkeypatch.setattr(link_transfer, "decide", AsyncMock(return_value=_REQUEST))
    monkeypatch.setattr("helpers.dual_write.get_email_from_ory_id", AsyncMock(return_value=None))
    link_ory = AsyncMock()
    monkeypatch.setattr("db.queries.identity.link_ory", link_ory)
    callback = _press("lt:y:req-1")
    await transfer_handlers.on_transfer_yes(callback)
    link_ory.assert_not_awaited()
    assert fake.persona[X] is None
    assert "Не получилось перенести" in callback.message.answer.await_args.args[0]


async def test_no_tells_both_telegrams_and_moves_nothing(monkeypatch, queue):
    monkeypatch.setattr(link_transfer, "decide", AsyncMock(return_value=_REQUEST))
    perform = AsyncMock()
    monkeypatch.setattr(link_transfer, "perform_transfer", perform)
    callback = _press("lt:n:req-1")
    await transfer_handlers.on_transfer_no(callback)
    link_transfer.decide.assert_awaited_once_with("req-1", T1, "no")
    perform.assert_not_awaited()
    assert [(chat, text) for chat, text, _a, _k in queue] == [(T2, transfer_handlers.NOT_CONFIRMED_TEXT)]
    assert "смени пароль" in callback.message.answer.await_args.args[0]


async def test_press_on_an_expired_request_changes_nothing(monkeypatch, queue):
    monkeypatch.setattr(link_transfer, "decide", AsyncMock(return_value=None))
    perform = AsyncMock()
    monkeypatch.setattr(link_transfer, "perform_transfer", perform)
    callback = _press("lt:y:req-1")
    await transfer_handlers.on_transfer_yes(callback)
    perform.assert_not_awaited()
    callback.message.answer.assert_awaited_once_with("Этот запрос на перенос уже не действует.")
    assert queue == []


async def test_expiry_tells_the_asking_telegram(monkeypatch, queue):
    monkeypatch.setenv("LINK_TRANSFER_ENABLED", "true")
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


def test_request_sql_closes_only_open_unexpired_requests_of_the_holder():
    import inspect

    source = _norm(inspect.getsource(link_transfer.decide))
    assert "WHERE id = $1::uuid AND from_chat = $2 AND decided_at IS NULL" in source
    assert "created_at > NOW() - INTERVAL" in source
    assert re.search(r"FOR UPDATE", inspect.getsource(link_transfer.move_persona_mapping))


# ── audit ─────────────────────────────────────────────────────────────────────


def test_audit_counts_each_class():
    b = {1: "a", 2: "b", 3: "c", 5: "z", 6: "q"}
    c = {1: "a", 4: "d", 5: "e", 9: "b"}
    counts = classify(b, c, persona_accounts={"a", "b", "c", "z"})
    # 1 consistent; 2 (C(b)=9), 3 (C(c) empty), 5 (C(z) empty) stale; 6 persona row missing
    assert (counts.consistent, counts.stale, counts.stale_unknown_account) == (1, 3, 1)
    # 4 and 9 have C but no B; 5 has C=e but B=z
    assert (counts.unfinished, counts.conflict) == (2, 1)
    assert counts.failed


def test_audit_passes_on_consistent_data_with_unfinished_rows():
    counts = classify({1: "a"}, {1: "a", 2: "b"}, persona_accounts={"a", "b"})
    assert (counts.consistent, counts.stale, counts.unfinished, counts.conflict) == (1, 0, 1, 0)
    assert not counts.failed
