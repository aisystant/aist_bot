"""Concept trainer in Telegram: /trainer (WP-629 F5).

A thin client of the platform: the task, the grading, the review and the journal all live in
learning-context-service (tools learning_ctx_trainer_*); the bot only shows a task, collects taps
and passes the answer on. Between taps the bot keeps the half-made answer in the FSM data under
the key `trainer`; the platform's journal is the only record. A new command beside the old /train
(principles training), which stays untouched until WP-629 F6.
"""

from __future__ import annotations

import logging
import uuid
from typing import Optional

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from clients.gateway_mcp import gateway_mcp
from core import trainer_view as view
from core.trainer_access import trainer_enabled_for

logger = logging.getLogger(__name__)

trainer_router = Router(name="trainer")

FSM_KEY = "trainer"
NOT_OPEN = "Тренажёр понятий пока доступен не всем."
STALE = "Это задание уже закрыто. Нажмите /trainer, чтобы взять следующее."


def _markup(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row] for row in rows])


async def _screen(message: Message, text: str, rows: list[list[tuple[str, str]]], edit: bool) -> None:
    if edit:
        try:
            await message.edit_text(text, reply_markup=_markup(rows))
        except TelegramBadRequest as error:
            if "message is not modified" not in str(error):  # a repeated identical screen is fine
                raise
    else:
        await message.answer(text, reply_markup=_markup(rows))


async def _render_task(message: Message, data: dict, edit: bool) -> None:
    task, key = data["task"], view.key_of(data["attempt_key"])
    await _screen(message, view.task_text(task, data), view.task_buttons(task, data, key), edit)


async def _next_task(message: Message, user_id: int, fsm: FSMContext, edit: bool) -> None:
    answer = await gateway_mcp.trainer_next_task(user_id)
    if answer is None:
        await _screen(message, view.failure_text(gateway_mcp.last_call_error), [], edit)
        return
    task = answer.get("task")
    if not task:
        await _screen(message, answer.get("reason") or "Заданий пока нет.",
                      [[("Моя карта понятий", view.callback("map", "-"))]], edit)
        return
    data = {"task": task, "attempt_key": str(uuid.uuid4()), "selected": [], "assigned": [], "note": ""}
    if answer.get("unfinished"):
        data["note"] = "Это незаконченное задание: продолжаем с него."
    await fsm.update_data(**{FSM_KEY: data})
    await _render_task(message, data, edit)


async def _submit(callback: CallbackQuery, fsm: FSMContext, data: dict, answer: Optional[dict],
                  dont_know: bool = False) -> None:
    task = data["task"]
    result = await gateway_mcp.trainer_submit_answer(
        callback.from_user.id, task["task_id"], task["edition"], data["attempt_key"], answer, dont_know)
    if result is None:
        # The attempt key stays: a tap repeated after a lost answer is safe (no second record).
        data["note"] = view.failure_text(gateway_mcp.last_call_error)
        await fsm.update_data(**{FSM_KEY: data})
        await _render_task(callback.message, data, edit=True)
        return
    if result["result"] == "wrong":
        data.update(attempt_key=str(uuid.uuid4()), selected=[], assigned=[],
                    note=view.wrong_note(result.get("mistakes", 0)))
        await fsm.update_data(**{FSM_KEY: data})
        await _render_task(callback.message, data, edit=True)
        return
    await fsm.update_data(**{FSM_KEY: None})
    await _screen(callback.message, view.review_text(task, result),
                  view.after_review_buttons(view.key_of(data["attempt_key"])), edit=True)


@trainer_router.message(Command("trainer"))
async def cmd_trainer(message: Message, state: FSMContext) -> None:
    if not trainer_enabled_for(message.from_user.id):
        await message.answer(NOT_OPEN)
        return
    await _next_task(message, message.from_user.id, state, edit=False)


@trainer_router.callback_query(F.data.startswith("trn:"))
async def on_trainer_tap(callback: CallbackQuery, state: FSMContext) -> None:
    parsed = view.parse_callback(callback.data or "")
    if parsed is None or not trainer_enabled_for(callback.from_user.id):
        await callback.answer()
        return
    action, arg, key = parsed
    await callback.answer()
    if action == "next":
        await _next_task(callback.message, callback.from_user.id, state, edit=False)
        return
    if action == "map":
        answer = await gateway_mcp.trainer_my_concept_map(callback.from_user.id)
        await callback.message.answer(view.map_text(answer) if answer is not None
                                      else view.failure_text(gateway_mcp.last_call_error))
        return

    data = (await state.get_data()).get(FSM_KEY)
    if not data or key != view.key_of(data["attempt_key"]):
        await callback.message.answer(STALE)
        return
    task = data["task"]
    if action == "dk":
        await _submit(callback, state, data, None, dont_know=True)
    elif action == "o" and arg is not None and task.get("options") is not None:
        selected = set(data["selected"])
        selected ^= {arg}
        data["selected"] = sorted(selected)
        await state.update_data(**{FSM_KEY: data})
        await _render_task(callback.message, data, edit=True)
    elif action == "ok" and data["selected"]:
        await _submit(callback, state, data, {"chosen": data["selected"]})
    elif action == "c" and arg is not None and task.get("items") is not None:
        if 0 <= arg < len(task["categories"]) and len(data["assigned"]) < len(task["items"]):
            data["assigned"].append(task["categories"][arg])
            if len(data["assigned"]) == len(task["items"]):
                await _submit(callback, state, data, {"assignments": data["assigned"]})
                return
            await state.update_data(**{FSM_KEY: data})
            await _render_task(callback.message, data, edit=True)
