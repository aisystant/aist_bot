"""
WP-578 Ф29 (решение пилота 04.12, вариант Б′): один переключатель «показ наставнику потока».

Широкая область согласия mentor_stream_view: отказ = записи области есть и ни одна не действует,
записей нет = показ. Отказ всегда оставляет строку-отказ; узкая область mentor_self_assessment
не трогается.
"""

import os
import sys
from pathlib import Path

_PROJECT_ROOT = str(Path(__file__).resolve().parents[1])
if _PROJECT_ROOT not in sys.path or sys.path.index(_PROJECT_ROOT) > 0:
    sys.path.insert(0, _PROJECT_ROOT)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000000:AAFakeTokenForTests")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-fake-test-key")
os.environ.setdefault("DATABASE_URL", "postgresql://fake:fake@localhost:5432/fake")
os.environ.setdefault("DEVELOPER_CHAT_ID", "123456")

import pytest
from unittest.mock import AsyncMock, MagicMock

ACCOUNT = "11111111-2222-3333-4444-555555555555"


class _FakeConn:
    def __init__(self, rows=None, reader_ready=True):
        self.executed: list[tuple[str, tuple]] = []
        self.rows = rows or []
        self.reader_ready = reader_ready
        self.in_tx = False
        self.probe_in_tx: list[bool] = []

    async def fetchval(self, sql, *args):
        assert "hiddenByParticipant" in sql
        self.probe_in_tx.append(self.in_tx)
        return self.reader_ready

    async def execute(self, sql, *args):
        self.executed.append((" ".join(sql.split()), args))
        return "OK"

    async def fetch(self, sql, *args):
        return self.rows

    def transaction(self):
        conn = self

        class _Tx:
            async def __aenter__(self):
                conn.in_tx = True
                return conn

            async def __aexit__(self, *exc):
                conn.in_tx = False
                return False

        return _Tx()


class _FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        conn = self.conn

        class _Acq:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False

        return _Acq()


@pytest.fixture
def fake_learning(monkeypatch):
    import db.connection as connection
    import db.queries.consent as consent

    def install(rows=None, reader_ready=True):
        conn = _FakeConn(rows, reader_ready)
        monkeypatch.setattr(connection, "get_learning_pool", AsyncMock(return_value=_FakePool(conn)))
        monkeypatch.setattr(consent, "_post_consent_event", MagicMock())
        return conn, consent

    return install


@pytest.mark.asyncio
async def test_refusal_closes_open_rows_and_always_leaves_a_refusal_row(fake_learning):
    conn, consent = fake_learning()
    await consent.set_mentor_stream_view(ACCOUNT, shown=False)

    assert len(conn.executed) == 2
    update, insert = conn.executed
    assert update[0].startswith("UPDATE learning.consent_grant SET granted = false, revoked_at = NOW()")
    assert "revoked_at IS NULL" in update[0] and "consent_version" not in update[0]
    assert update[1] == (ACCOUNT, "mentor_stream_view")
    assert "ON CONFLICT (account_id, scope, consent_version) DO NOTHING" in insert[0]
    assert insert[1] == (ACCOUNT, "mentor_stream_view", "v1.0")
    consent._post_consent_event.assert_called_once_with(ACCOUNT, "mentor_stream_view", False, "v1.0")
    assert conn.probe_in_tx == [True]  # the part G probe runs in the write's transaction


@pytest.mark.asyncio
async def test_saying_yes_again_reactivates_the_wide_scope_only(fake_learning):
    conn, consent = fake_learning()
    await consent.set_mentor_stream_view(ACCOUNT, shown=True)

    assert len(conn.executed) == 1
    sql, args = conn.executed[0]
    assert "revoked_at = NULL" in sql
    assert args == (ACCOUNT, "mentor_stream_view", "v1.0")
    assert all("mentor_self_assessment" not in a for _, args in conn.executed for a in args)
    consent._post_consent_event.assert_called_once_with(ACCOUNT, "mentor_stream_view", True, "v1.0")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rows, hidden, self_hidden",
    [
        ([], False, False),  # no rows = shown
        ([{"scope": "mentor_stream_view", "active": False}], True, False),
        ([{"scope": "mentor_stream_view", "active": False}, {"scope": "mentor_stream_view", "active": True}], False, False),
        ([{"scope": "mentor_self_assessment", "active": False}], False, True),  # narrow refusal stays narrow
        ([{"scope": "mentor_self_assessment", "active": False}, {"scope": "mentor_stream_view", "active": False}], True, True),
    ],
)
async def test_state_reads_refusal_as_rows_without_an_active_one(fake_learning, rows, hidden, self_hidden):
    _, consent = fake_learning(rows)
    assert await consent.get_mentor_view_state(ACCOUNT) == {"hidden": hidden, "self_assessment_hidden": self_hidden}


def _callback(data: str):
    from aiogram.types import CallbackQuery, Message, User

    callback = MagicMock(spec=CallbackQuery)
    callback.data = data
    callback.from_user = MagicMock(spec=User)
    callback.from_user.id = 100
    callback.message = MagicMock(spec=Message)
    callback.message.edit_text = AsyncMock()
    callback.message.answer = AsyncMock()
    callback.answer = AsyncMock()
    return callback


@pytest.mark.asyncio
async def test_hide_button_writes_the_refusal_and_shows_the_show_button(monkeypatch):
    import handlers.consent as handler

    monkeypatch.setattr(handler, "resolve_ory_id_from_chat", AsyncMock(return_value=ACCOUNT))
    write = AsyncMock()
    monkeypatch.setattr(handler, "set_mentor_stream_view", write)
    monkeypatch.setattr(handler, "get_mentor_view_state", AsyncMock(return_value={"hidden": True, "self_assessment_hidden": False}))

    callback = _callback(handler.MENTOR_VIEW_HIDE)
    await handler.on_mentor_view(callback)

    write.assert_awaited_once_with(ACCOUNT, shown=False)
    text = callback.message.edit_text.await_args.args[0]
    markup = callback.message.edit_text.await_args.kwargs["reply_markup"]
    assert "отключён" in text and "Чек-лист" in text and "баллы" in text
    assert "Переписку в чате потока этот переключатель не скрывает" in text
    assert markup.inline_keyboard[0][0].callback_data == handler.MENTOR_VIEW_SHOW


@pytest.mark.asyncio
async def test_screen_offers_the_exact_hide_text_and_does_not_write(monkeypatch):
    import handlers.consent as handler

    monkeypatch.setattr(handler, "resolve_ory_id_from_chat", AsyncMock(return_value=ACCOUNT))
    write = AsyncMock()
    monkeypatch.setattr(handler, "set_mentor_stream_view", write)
    monkeypatch.setattr(handler, "get_mentor_view_state", AsyncMock(return_value={"hidden": False, "self_assessment_hidden": True}))

    callback = _callback(handler.MENTOR_VIEW_SCREEN)
    await handler.on_mentor_view(callback)

    write.assert_not_awaited()
    text = callback.message.answer.await_args.args[0]
    button = callback.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.text.endswith("Скрыть мои данные от наставника")
    # The 45-character label «…наставнику потока» was cut on phones (live check 05.12); both stay short.
    for label in (button.text, "👁 " + handler.MENTOR_VIEW_SHOW_BUTTON):
        assert len(label) <= 36, label
        assert len(label.encode("utf-8")) <= 70, label
    assert "Чек-лист" in text and "характеристики" in text  # the full list is in the screen text
    assert button.callback_data == handler.MENTOR_VIEW_HIDE
    assert "самооценку наставники не видят" in text  # the earlier narrow refusal is named, not converted


@pytest.mark.asyncio
async def test_unlinked_account_writes_nothing(monkeypatch):
    import handlers.consent as handler

    monkeypatch.setattr(handler, "resolve_ory_id_from_chat", AsyncMock(return_value=None))
    write = AsyncMock()
    monkeypatch.setattr(handler, "set_mentor_stream_view", write)

    callback = _callback(handler.MENTOR_VIEW_HIDE)
    await handler.on_mentor_view(callback)

    write.assert_not_awaited()
    assert "/link" in callback.message.answer.await_args.args[0]


def test_status_keyboard_always_offers_the_mentor_view_screen():
    import handlers.consent as handler

    for consent in (None, {"opt_in": True}, {"opt_in": False}):
        rows = handler._status_keyboard(consent).inline_keyboard
        assert rows[-1][0].callback_data == handler.MENTOR_VIEW_SCREEN


@pytest.mark.asyncio
async def test_refusal_before_part_g_writes_nothing(fake_learning):
    conn, consent = fake_learning(reader_ready=False)
    with pytest.raises(consent.StreamViewNotEnabled):
        await consent.set_mentor_stream_view(ACCOUNT, shown=False)
    assert conn.executed == []
    consent._post_consent_event.assert_not_called()


@pytest.mark.asyncio
async def test_showing_again_before_part_g_still_works(fake_learning):
    conn, consent = fake_learning(reader_ready=False)
    await consent.set_mentor_stream_view(ACCOUNT, shown=True)
    assert len(conn.executed) == 1


@pytest.mark.asyncio
async def test_handler_says_not_enabled_and_never_claims_hiding(monkeypatch):
    import handlers.consent as handler
    from db.queries.consent import StreamViewNotEnabled

    monkeypatch.setattr(handler, "resolve_ory_id_from_chat", AsyncMock(return_value=ACCOUNT))
    monkeypatch.setattr(handler, "set_mentor_stream_view", AsyncMock(side_effect=StreamViewNotEnabled()))
    state = AsyncMock()
    monkeypatch.setattr(handler, "get_mentor_view_state", state)

    callback = _callback(handler.MENTOR_VIEW_HIDE)
    await handler.on_mentor_view(callback)

    assert callback.message.answer.await_args.args[0] == "Переключатель ещё не включён, попробуйте позже."
    callback.message.edit_text.assert_not_awaited()
    state.assert_not_awaited()


@pytest.mark.asyncio
async def test_screen_refresh_failure_after_write_says_it_was_written(monkeypatch):
    import handlers.consent as handler

    monkeypatch.setattr(handler, "resolve_ory_id_from_chat", AsyncMock(return_value=ACCOUNT))
    write = AsyncMock()
    monkeypatch.setattr(handler, "set_mentor_stream_view", write)
    monkeypatch.setattr(handler, "get_mentor_view_state", AsyncMock(side_effect=RuntimeError("db down")))

    callback = _callback(handler.MENTOR_VIEW_SHOW)
    await handler.on_mentor_view(callback)

    write.assert_awaited_once_with(ACCOUNT, shown=True)
    assert callback.message.answer.await_args.args[0].startswith("Записано, не удалось обновить экран")


@pytest.mark.asyncio
async def test_screen_state_read_failure_never_shows_a_state(monkeypatch):
    import handlers.consent as handler

    monkeypatch.setattr(handler, "resolve_ory_id_from_chat", AsyncMock(return_value=ACCOUNT))
    monkeypatch.setattr(handler, "get_mentor_view_state", AsyncMock(side_effect=RuntimeError("db down")))

    callback = _callback(handler.MENTOR_VIEW_SCREEN)
    await handler.on_mentor_view(callback)

    texts = [c.args[0] for c in callback.message.answer.await_args_list]
    assert texts == ["Не удалось прочитать состояние, откройте /consent позже."]
    assert all("включён" not in t and "отключён" not in t for t in texts)


def test_screen_text_makes_no_deletion_promise():
    import handlers.consent as handler

    for hidden in (True, False):
        text = handler._mentor_view_text({"hidden": hidden, "self_assessment_hidden": False})
        assert "удален" not in text and "остаются у тебя" not in text
