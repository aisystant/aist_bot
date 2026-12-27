"""/diagnose — the diagnostic survey in Telegram, a thin client of the platform (WP-602, WP-262 В1).

# see DP.SC.132, DP.ROLE.042, PD.FORM.089 §6.1

learning-context-service leads the survey: it returns the text to show with the options, takes the
option number, computes the stage and stores the result. The bot has no questions, no calculation
and no result texts of its own, so the survey is the same here, on the site and in VS Code.

A person signed in to Aisystant: the platform keeps the draft and saves the result.
Anyone else: the same survey without saving; the bot keeps the answers in the FSM data until the end.
"""
from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from clients.diagnostic_survey import anonymous_step
from clients.gateway_mcp import gateway_mcp
from helpers.message_split import split_message_safe
from helpers.typing_indicator import keep_typing

logger = logging.getLogger(__name__)
diagnose_router = Router(name="diagnose")

CB_PREFIX = "diag"
CB_ANSWER = f"{CB_PREFIX}:answer"
CB_CONTINUE = f"{CB_PREFIX}:continue"
CB_MORE = f"{CB_PREFIX}:more"
# The survey is over, although the platform may add an offer to read more.
FINAL_KINDS = ("result", "declined")
FSM_KEY = "survey"
FORMER_KEYS = {"scores", "pending_save"}  # answers left in the dialog state by the survey before WP-602
LABEL_ON_BUTTON = 25

ACCOUNT = "account"  # the platform keeps the draft and the result
ANONYMOUS = "anonymous"  # nothing is stored, the answers live in the FSM data

# "no_subscription" is not here: the survey is free, so a 403 is not fixed by a fresh login.
_AUTH_ERRORS = frozenset({"not_authorized", "token_expired"})

CONNECT_BUTTON = "🔗 Войти в аккаунт Aisystant"
CONTINUE_BUTTON = "🔁 Продолжить"

NOT_CONNECTED = "Бот не подключён к вашему аккаунту Aisystant."
OTHER_ACCOUNT = "Не удалось подтвердить, что подключённый аккаунт Aisystant — ваш профиль в боте."
WITHOUT_SAVING = (
    "Диагностику можно пройти и так, но результат не сохранится: наставник и платформа вашу ступень не увидят."
)
SESSION_EXPIRED = "Вход в аккаунт Aisystant устарел. Ответы, которые платформа успела принять, сохранены."
# The bot already knows the account: a new sign-up would relink the bot profile to an empty one.
SIGN_IN_EXISTING = "Войдите той же почтой, которой пользуетесь на платформе. Новый аккаунт не создавайте."
SIGN_IN_OR_UP = "Войдите той же почтой, что на платформе. Аккаунта нет — там же можно зарегистрироваться."
AFTER_LOGIN = (
    "Дождитесь сообщения «Готово! Привязан аккаунт Aisystant» и нажмите /diagnose. Ссылка входа действует 10 минут."
)
LOGIN_UNAVAILABLE = "Кнопка входа сейчас недоступна, попробуйте позже."
STEP_FAILED = "Не получилось связаться с платформой. Принятые ответы не потеряны. Нажмите «Продолжить» или попробуйте позже."
IN_PROGRESS = "Предыдущий шаг ещё обрабатывается."
MORE_FAILED = "Не получилось открыть подробности. Нажмите кнопку ещё раз чуть позже."
STALE = "Этот вопрос уже закрыт. Вернуться к диагностике: /diagnose"
MOVED = "Диагностика обновилась, прежние кнопки больше не работают."


_chats_in_progress: set[int] = set()


@contextmanager
def _only_one(chat_id: int) -> Iterator[bool]:
    """False while another step of this chat is on its way: neither its answer nor its screen may be repeated.

    Checked and filled without an await in between, which the state in the database cannot guarantee.
    """
    if chat_id in _chats_in_progress:
        yield False
        return
    _chats_in_progress.add(chat_id)
    try:
        yield True
    finally:
        _chats_in_progress.discard(chat_id)


def _truncate_label(label: str, max_len: int = LABEL_ON_BUTTON) -> str:
    """Cut a button label at a word boundary; the full wording is in the message text.

    Telegram on iPhone cuts inline-button text at about 30-35 characters: 25 leaves room for «N — ».
    """
    if len(label) <= max_len:
        return label
    cut = label[:max_len]
    if " " in cut:
        words = cut.rstrip().split(" ")
        if len(words[-1]) <= 3 and len(words) > 1:
            words = words[:-1]
        cut = " ".join(words)
    return cut.rstrip(",.;:") + "…"


def _button_text(option: dict, options: list[dict]) -> str:
    """The number and the beginning of the label; a single option needs no number."""
    label = _truncate_label(option["label"])
    return label if len(options) == 1 else f"{option['value']} — {label}"


def _keyboard(step: dict) -> InlineKeyboardMarkup | None:
    """One button per option."""
    if not step.get("question"):
        return None
    prefix = CB_MORE if step["kind"] in FINAL_KINDS else CB_ANSWER
    options = step.get("options", [])
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=_button_text(option, options),
                              callback_data=f"{prefix}:{step['question']}:{option['value']}")]
        for option in options
    ])


async def _login_url(chat_id: int) -> str | None:
    """Ory login link for this chat, or None when it cannot be built (the note then says so)."""
    from config import ORY_CLIENT_ID

    if not ORY_CLIENT_ID:
        logger.warning("[diagnose] ORY_CLIENT_ID is empty, no login link (chat=%s)", chat_id)
        return None
    try:
        from clients.ory_oauth import ory_oauth

        auth_url, _state = await ory_oauth.get_authorization_url(chat_id)
        return auth_url
    except Exception:
        logger.exception("[diagnose] cannot build Ory login link (chat=%s)", chat_id)
        return None


async def _send_login_note(message: Message, reason: str, how_to_sign_in: str) -> None:
    url = await _login_url(message.chat.id)
    if url is None:
        await message.answer(f"{reason}\n\n{LOGIN_UNAVAILABLE}")
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=CONNECT_BUTTON, url=url)]])
    await message.answer(f"{reason}\n\n{how_to_sign_in} {AFTER_LOGIN}", reply_markup=keyboard)


async def _profile_account(chat_id: int) -> str | None:
    """The Aisystant account the bot profile is linked to."""
    from db.queries import get_intern
    from helpers.dual_write import resolve_ory_id_from_chat

    account_id = await resolve_ory_id_from_chat(chat_id)
    if account_id:
        return str(account_id)
    intern = await get_intern(chat_id)
    linked = intern.get("dt_user_id") if intern else None
    return str(linked) if linked else None


async def _why_not_saved(chat_id: int, profile_account: str | None) -> str | None:
    """None when the result can be saved to this person's own account, else the reason to show."""
    token_account = await gateway_mcp.token_ory_id(chat_id)
    if token_account is None:
        return OTHER_ACCOUNT if gateway_mcp.is_connected(chat_id) else NOT_CONNECTED
    # The profile account may be missing because its lookup failed: then nothing proves whose token it is.
    if not profile_account or profile_account.lower() != str(token_account).lower():
        logger.warning("[diagnose] token account is not confirmed by the profile (chat=%s)", chat_id)
        return OTHER_ACCOUNT
    return None


@diagnose_router.message(Command("diagnose"))
async def cmd_diagnose(message: Message, state: FSMContext) -> None:
    """Entry point, also called from the onboarding, consent and progress screens."""
    with _only_one(message.chat.id) as is_free:
        if is_free:
            await _start(message, state)
        else:
            await message.answer(IN_PROGRESS)


async def _start(message: Message, state: FSMContext) -> None:
    profile_account = await _profile_account(message.chat.id)
    reason = await _why_not_saved(message.chat.id, profile_account)
    if reason:
        await _send_login_note(message, f"{reason} {WITHOUT_SAVING}",
                               SIGN_IN_OR_UP if reason == NOT_CONNECTED and not profile_account else SIGN_IN_EXISTING)
    survey = {"mode": ANONYMOUS if reason else ACCOUNT, "answers": {}, "question": None}
    await state.set_state(None)  # a text sent now must not land in an abandoned scenario
    if (await state.get_data()).keys() & FORMER_KEYS:
        await state.update_data(**dict.fromkeys(FORMER_KEYS))
    await _take_step(message, state, survey)


async def _take_step(message: Message, state: FSMContext, survey: dict, value: int | None = None) -> None:
    """Ask the platform for the next screen and show it. `value` answers the question in `survey`."""
    chat_id = message.chat.id
    question = survey["question"] if value is not None else None
    # "sent" survives a failure: if the reply to the last answer is lost, the result is already saved.
    survey = {**survey, "question": None, "sent": survey.get("sent", False) or question is not None}
    await state.update_data(**{FSM_KEY: survey})
    async with keep_typing(message.bot, chat_id):
        if survey["mode"] == ANONYMOUS:
            answers = {**survey["answers"], question: value} if question else survey["answers"]
            step = await anonymous_step(answers)
        else:
            answers = {}
            step = await gateway_mcp.diagnostic_step(chat_id, question=question, answer=value)
            if step is None and question and gateway_mcp.last_call_error == "rpc_error":
                # Refused: the survey was finished or dropped meanwhile, or the client's repeat came after a
                # saved result. Show where the survey is now.
                step = await gateway_mcp.diagnostic_step(chat_id)
    if step is None:
        await _show_failure(message, survey["mode"])
        return
    next_question = None if step["kind"] in FINAL_KINDS else step.get("question")
    after = {**survey, "answers": answers, "question": next_question, "sent": False} if next_question else None
    await state.update_data(**{FSM_KEY: after})
    await _show(message, step)
    is_reply_lost = survey["sent"] and step["kind"] == "recent_result"
    if next_question and not is_reply_lost:
        return
    if step.get("outcome"):
        is_saved = survey["mode"] == ACCOUNT and step["kind"] != "declined"
        await _continue_scenarios(message, step["outcome"], is_saved)
    elif step["kind"] == "result":
        logger.warning("[diagnose] the platform gave no outcome, onboarding is not continued (chat=%s)", chat_id)


async def _show(message: Message, step: dict) -> None:
    """The platform's text word for word; the buttons go under its last part."""
    *head, last = split_message_safe(step["show"])
    for part in head:
        await message.answer(part)
    await message.answer(last, reply_markup=_keyboard(step))


async def _show_failure(message: Message, mode: str) -> None:
    if mode == ACCOUNT and gateway_mcp.last_call_error in _AUTH_ERRORS:
        await _send_login_note(message, SESSION_EXPIRED, SIGN_IN_EXISTING)
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=CONTINUE_BUTTON, callback_data=CB_CONTINUE)]])
    await message.answer(STEP_FAILED, reply_markup=keyboard)


async def _continue_scenarios(message: Message, outcome: dict, is_saved: bool) -> None:
    """What the bot does with the platform's outcome: refresh the onboarding state, return to the course offer."""
    from core.onboarder.x3 import check_x3_return_to_bridge
    from db.queries.onboarding_journey import sync_cp_stage_to_onboarding_state

    chat_id = message.chat.id
    if is_saved:
        account_id = await gateway_mcp.token_ory_id(chat_id)
        if account_id:
            await sync_cp_stage_to_onboarding_state(str(account_id), outcome["stage"])
    await check_x3_return_to_bridge(message.bot, chat_id, outcome)
    logger.info("[diagnose] finished, saved=%s", is_saved)


async def _current_survey(state: FSMContext) -> dict | None:
    return (await state.get_data()).get(FSM_KEY)


@diagnose_router.callback_query(F.data.startswith(f"{CB_ANSWER}:"))
async def on_answer_button(callback: CallbackQuery, state: FSMContext) -> None:
    with _only_one(callback.message.chat.id) as is_free:
        if is_free:
            await _accept_tap(callback, state)
        else:
            await callback.answer(IN_PROGRESS)


async def _accept_tap(callback: CallbackQuery, state: FSMContext) -> None:
    question, value = callback.data.removeprefix(f"{CB_ANSWER}:").rsplit(":", 1)
    survey = await _current_survey(state)
    if not survey or survey["question"] != question:
        await callback.answer(STALE, show_alert=True)
        return
    await callback.answer()
    if isinstance(callback.message, Message):  # Telegram may not give an old message back
        try:
            await callback.message.edit_text(f"{callback.message.text}\n\n✅ Ваш ответ: {value}")
        except TelegramBadRequest:
            logger.debug("[diagnose] could not mark the answer (chat=%s)", callback.message.chat.id)
    await _take_step(callback.message, state, survey, int(value))


@diagnose_router.callback_query(F.data == CB_CONTINUE)
async def on_continue(callback: CallbackQuery, state: FSMContext) -> None:
    """After a failure: without an answer the platform returns the current question or the result."""
    with _only_one(callback.message.chat.id) as is_free:
        if not is_free:
            await callback.answer(IN_PROGRESS)
            return
        await callback.answer()
        survey = await _current_survey(state)
        if survey:
            await _take_step(callback.message, state, survey)
        else:
            await _start(callback.message, state)


@diagnose_router.callback_query(F.data.startswith(f"{CB_MORE}:"))
async def on_more(callback: CallbackQuery) -> None:
    """The offer under a finished result. It needs neither the survey nor an account, so it keeps working
    after the person has moved on; the button stays in place for another try."""
    question, value = callback.data.removeprefix(f"{CB_MORE}:").rsplit(":", 1)
    with _only_one(callback.message.chat.id) as is_free:
        if not is_free:
            await callback.answer(IN_PROGRESS)
            return
        await callback.answer()
        step = await anonymous_step({question: int(value)})
        for part in split_message_safe(step["show"]) if step else [MORE_FAILED]:
            await callback.message.answer(part)


@diagnose_router.callback_query(F.data.startswith((f"{CB_PREFIX}:", f"{CB_PREFIX}-")))
async def on_old_button(callback: CallbackQuery, state: FSMContext) -> None:
    """Buttons of the survey the bot led itself before WP-602: they may still be in the chat history."""
    await callback.answer()
    await callback.message.answer(MOVED)
    await cmd_diagnose(callback.message, state)
