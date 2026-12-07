"""WP-629 F5: /trainer is a thin client of the platform's trainer tools.

Checks: the access gate, the screens never carry answers, callback data fits Telegram's limit
and round-trips, a stale tap is refused, a wrong answer starts a new attempt key while a lost
answer keeps it (safe repeat), a right answer shows the review and clears the half-made answer.
"""
import os
import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000000:AAFakeTokenForTests")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-fake-test-key")
os.environ.setdefault("DATABASE_URL", "[REDACTED-DATABASE-URL]localhost:5432/fake")
os.environ.setdefault("KNOWLEDGE_MCP_URL", "https://fake-mcp.test/mcp")
os.environ.setdefault("USE_STATE_MACHINE", "false")

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core import trainer_view as view
from core.trainer_access import trainer_enabled_for
from handlers import trainer

CHOICE = {"task_id": "lr-1", "edition": 1, "format": "odd_one_out", "level": "recognize",
          "concepts": ["рабочий продукт"], "prompt": "Что лишнее?",
          "options": [{"index": 0, "text": "отчёт"}, {"index": 1, "text": "план"}, {"index": 2, "text": "нефть"}]}
CLASSIFY = {"task_id": "lr-2", "edition": 1, "format": "classify", "level": "distinguish",
            "concepts": ["агент"], "prompt": "Разбей на типы", "categories": ["агент", "метод"],
            "items": [{"index": 0, "text": "повар"}, {"index": 1, "text": "рецепт"}]}


class FakeState:
    def __init__(self):
        self.data = {}

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kwargs):
        self.data.update(kwargs)


def tap(action, key, arg=None, user=5):
    cb = MagicMock()
    cb.data = view.callback(action, key, arg)
    cb.from_user.id = user
    cb.answer = AsyncMock()
    cb.message.answer = AsyncMock()
    cb.message.edit_text = AsyncMock()
    return cb


def test_access_gate():
    assert not trainer_enabled_for(5, allowed=frozenset(), developer=0)
    assert trainer_enabled_for(5, allowed=frozenset({5}), developer=0)
    assert trainer_enabled_for(9, allowed=frozenset(), developer=9)
    assert trainer_enabled_for(5, allowed=None, developer=0)


def test_callbacks_round_trip_and_fit_the_limit():
    key = view.key_of("0f8c2a1e-aaaa-bbbb-cccc-1234567890ab")
    for action, arg in [("o", 7), ("c", 3), ("ok", None), ("dk", None)]:
        data = view.callback(action, key, arg)
        assert len(data.encode()) <= 64
        assert view.parse_callback(data) == (action, arg, key)
    assert view.parse_callback("other:data") is None
    assert view.parse_callback("trn:o:x:key") is None


def test_choice_screen_shows_marks_and_hides_the_answer():
    text = view.task_text(CHOICE, {"selected": [2]})
    assert "3. ✅ нефть" in text and "Что лишнее?" in text
    assert "correct" not in text
    rows = view.task_buttons(CHOICE, {"selected": [2]}, "abc123")
    labels = [label for row in rows for label, _ in row]
    assert "✅ 3" in labels and "Готово" in labels and "Не знаю" in labels
    assert "Готово" not in [label for row in view.task_buttons(CHOICE, {"selected": []}, "k") for label, _ in row]


def test_classify_screen_walks_item_by_item():
    first = view.task_text(CLASSIFY, {"assigned": []})
    assert "«повар»" in first and "1 из 2" in first
    second = view.task_text(CLASSIFY, {"assigned": ["агент"]})
    assert "1. повар → агент" in second and "«рецепт»" in second and "2 из 2" in second


def test_review_marks_right_and_wrong_with_explanations():
    result = {"result": "right", "concepts": [{"concept": "рабочий продукт", "words": "тренируется"}],
              "review": {"options": [
                  {"index": 0, "text": "отчёт", "correct": False, "chosen": False, "explanation": "Это продукт."},
                  {"index": 2, "text": "нефть", "correct": True, "chosen": True, "explanation": "Это сырьё."}]}}
    text = view.review_text(CHOICE, result)
    assert "✅ Верно." in text and "✓ нефть (ваш выбор)" in text and "✗ отчёт" in text
    assert "Это сырьё." in text and "рабочий продукт — тренируется" in text


@pytest.mark.asyncio
async def test_command_is_closed_for_others():
    message = MagicMock()
    message.from_user.id = 5
    message.answer = AsyncMock()
    with patch.object(trainer, "trainer_enabled_for", return_value=False):
        await trainer.cmd_trainer(message, FakeState())
    message.answer.assert_awaited_once_with(trainer.NOT_OPEN)


async def _started(next_answer):
    fsm = FakeState()
    message = MagicMock()
    message.from_user.id = 5
    message.answer = AsyncMock()
    with patch.object(trainer, "trainer_enabled_for", return_value=True), \
         patch.object(trainer.gateway_mcp, "trainer_next_task", AsyncMock(return_value=next_answer)):
        await trainer.cmd_trainer(message, fsm)
    return fsm, message


@pytest.mark.asyncio
async def test_no_pass_gives_the_connect_hint():
    fsm = FakeState()
    message = MagicMock()
    message.from_user.id = 5
    message.answer = AsyncMock()
    with patch.object(trainer, "trainer_enabled_for", return_value=True), \
         patch.object(trainer.gateway_mcp, "trainer_next_task", AsyncMock(return_value=None)), \
         patch.object(type(trainer.gateway_mcp), "last_call_error", "not_authorized", create=True):
        await trainer.cmd_trainer(message, fsm)
    assert "/connect" in message.answer.await_args.args[0]
    assert trainer.FSM_KEY not in fsm.data


@pytest.mark.asyncio
async def test_wrong_answer_starts_a_new_attempt_and_hides_the_solution():
    fsm, _ = await _started({"task": CHOICE, "unfinished": False})
    first_key = fsm.data["trainer"]["attempt_key"]
    key = view.key_of(first_key)
    with patch.object(trainer, "trainer_enabled_for", return_value=True):
        await trainer.on_trainer_tap(tap("o", key, 0), fsm)
        submit = AsyncMock(return_value={"result": "wrong", "mistakes": 2, "concepts": []})
        with patch.object(trainer.gateway_mcp, "trainer_submit_answer", submit):
            ok = tap("ok", key)
            await trainer.on_trainer_tap(ok, fsm)
    args = submit.await_args.args
    assert args[1:3] == ("lr-1", 1) and args[3] == first_key and args[4] == {"chosen": [0]}
    after = fsm.data["trainer"]
    assert after["attempt_key"] != first_key and after["selected"] == []
    shown = ok.message.edit_text.await_args.args[0]
    assert "ошибок 2" in shown and "Это сырьё" not in shown


@pytest.mark.asyncio
async def test_lost_answer_keeps_the_attempt_key():
    fsm, _ = await _started({"task": CHOICE, "unfinished": False})
    first_key = fsm.data["trainer"]["attempt_key"]
    key = view.key_of(first_key)
    with patch.object(trainer, "trainer_enabled_for", return_value=True):
        await trainer.on_trainer_tap(tap("o", key, 1), fsm)
        with patch.object(trainer.gateway_mcp, "trainer_submit_answer", AsyncMock(return_value=None)):
            await trainer.on_trainer_tap(tap("ok", key), fsm)
    assert fsm.data["trainer"]["attempt_key"] == first_key and fsm.data["trainer"]["selected"] == [1]


@pytest.mark.asyncio
async def test_right_answer_shows_review_and_clears_state():
    fsm, _ = await _started({"task": CLASSIFY, "unfinished": False})
    key = view.key_of(fsm.data["trainer"]["attempt_key"])
    right = {"result": "right", "concepts": [], "review": {"items": [
        {"index": 0, "text": "повар", "expected": "агент", "chosen": "агент", "explanation": "Действует сам."},
        {"index": 1, "text": "рецепт", "expected": "метод", "chosen": "метод", "explanation": "Способ."}]}}
    submit = AsyncMock(return_value=right)
    with patch.object(trainer, "trainer_enabled_for", return_value=True), \
         patch.object(trainer.gateway_mcp, "trainer_submit_answer", submit):
        await trainer.on_trainer_tap(tap("c", key, 0), fsm)
        last = tap("c", key, 1)
        await trainer.on_trainer_tap(last, fsm)
    assert submit.await_args.args[4] == {"assignments": ["агент", "метод"]}
    assert fsm.data["trainer"] is None
    assert "✅ Верно." in last.message.edit_text.await_args.args[0]


@pytest.mark.asyncio
async def test_stale_tap_is_refused_and_dont_know_has_no_answer():
    fsm, _ = await _started({"task": CHOICE, "unfinished": False})
    stale = tap("ok", "zzzzzz")
    await_ctx = patch.object(trainer, "trainer_enabled_for", return_value=True)
    with await_ctx:
        await trainer.on_trainer_tap(stale, fsm)
        assert stale.message.answer.await_args.args[0] == trainer.STALE
        submit = AsyncMock(return_value={"result": "dont_know", "concepts": [], "review": {"options": []}})
        key = view.key_of(fsm.data["trainer"]["attempt_key"])
        with patch.object(trainer.gateway_mcp, "trainer_submit_answer", submit):
            await trainer.on_trainer_tap(tap("dk", key), fsm)
    assert submit.await_args.args[4] is None and submit.await_args.args[5] is True
