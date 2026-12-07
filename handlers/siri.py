"""WP-384: /siri - personal notes key and setup steps for the «Лови мысль» shortcut.

The shortcut dictates a note on the iPhone (speech is recognised by iOS), sends the
text to POST /api/notes with this key, and speaks back where the note went.
The key is valid only for notes (service iwe_notes_shortcut), separate from the
browser extension key (/iwe). The server keeps only a fingerprint of the key, so it is
shown once: `/siri_new` replaces it (the old one stops working), `/siri_off` switches it off.
The one-word forms are shown to people because Telegram highlights and sends them whole;
`/siri new` and `/siri off` keep working.
"""

from __future__ import annotations

import html
import logging

from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from config.settings import BOT_USERNAME, WEBHOOK_URL
from core.fleeting_notes import NoteStatus, notes_blocker
from core.voice_access import voice_enabled_for
from db.queries.iwe_extension import has_notes_key, issue_notes_key, revoke_notes_key
from helpers.dual_write import resolve_ory_id_from_chat

logger = logging.getLogger(__name__)

siri_router = Router(name="siri")

_ROTATE_ARGS = {"new", "новый"}
_OFF_ARGS = {"off", "выкл", "отключить"}
_COMMAND_ARGS = {"siri_new": "new", "siri_off": "off"}
_NOT_READY_REASONS = {
    NoteStatus.NO_ACCESS: "нет подписки, которая открывает заметки",
    NoteStatus.NO_GITHUB: "не подключён GitHub, это делается командой /github",
    NoteStatus.NO_REPO: "не выбран репозиторий для заметок, это делается командой /github",
}
SHORTCUT_NAME = "Лови мысль"
# Shared iCloud copy of the shortcut (WP-262): it asks for the key on install and
# its address is fixed, so only the bot serving that address may offer the link.
SHORTCUT_TEMPLATE_URL = "https://www.icloud.com/shortcuts/e1358248b1684af5b5e6dd9b00955ab8"
SHORTCUT_TEMPLATE_ENDPOINT = "https://aistmebot-production.up.railway.app/api/notes"


def notes_endpoint() -> str:
    base = (WEBHOOK_URL or "").rstrip("/")
    return f"{base}/api/notes"


def _key_block(token: str | None) -> str:
    if token:
        return (
            "<b>Ваш ключ (показан один раз):</b>\n"
            f"<code>{html.escape(token)}</code>\n\n"
            "Вставьте его в команду сейчас, потом посмотреть его нельзя, и удалите это сообщение. "
            "Потеряли ключ или он попал к другому человеку: /siri_new выдаст новый, старый перестанет работать."
        )
    return (
        "Ключ уже выдан и больше не показывается. Нужен новый (старый перестанет работать): /siri_new\n"
        "Отключить заметки через Siri совсем: /siri_off"
    )


def _ready_shortcut_steps(token: str | None) -> str:
    get_key = "Скопируйте ключ: он в конце этого сообщения." if token else "Получите ключ командой /siri_new"
    return (
        "<b>Как настроить (один раз, на айфоне):</b>\n"
        f"1. {get_key}\n"
        f'2. Откройте <a href="{SHORTCUT_TEMPLATE_URL}">готовую команду «{SHORTCUT_NAME}»</a> и добавьте её.\n'
        "3. Когда телефон спросит ключ, вставьте его.\n"
        f"4. Скажите «Привет, Siri, {SHORTCUT_NAME}».\n\n"
        "Если телефон не на русском, откройте команду и в блоке «Продиктовать текст» выберите русский язык."
    )


def _manual_steps(endpoint: str) -> str:
    url = html.escape(endpoint)
    return (
        "<b>Как настроить (один раз, 3 минуты):</b>\n"
        "1. На айфоне откройте приложение «Команды», внизу вкладка «Команды», справа вверху «+».\n"
        "2. Нажмите «Добавить действие», найдите «Продиктовать текст» и добавьте. Язык: русский.\n"
        "3. Добавьте действие «Получить содержимое URL». В поле адреса вставьте:\n"
        f"<code>{url}</code>\n"
        "   Нажмите стрелку у действия: Метод - POST; Заголовки - «Добавить новый заголовок», "
        "ключ <code>X-IWE-Api-Key</code>, значение - ваш ключ; Текст запроса - JSON, "
        "«Добавить новое поле» → Текст, ключ <code>text</code>, значение - «Продиктованный текст».\n"
        "4. Добавьте «Получить значение из словаря»: ключ <code>say</code>.\n"
        "5. Добавьте «Произнести текст» (подставится «Значение словаря»).\n"
        f"6. Вверху нажмите имя команды и назовите её «{SHORTCUT_NAME}». Готово."
    )


def _requirements_block(blocker: NoteStatus | None) -> str:
    block = (
        "<b>Что нужно:</b> айфон, подписка и подключённый GitHub с выбранным репозиторием "
        "для заметок (/github)."
    )
    reason = _NOT_READY_REASONS.get(blocker)
    if reason:
        block += f"\n⚠️ Сейчас заметка не запишется: {reason}."
    return block


def setup_text(token: str | None, endpoint: str, blocker: NoteStatus | None = None) -> str:
    """Shortcut setup for a first-timer; token=None when already issued, blocker=what stops notes now."""
    steps = _ready_shortcut_steps(token) if endpoint == SHORTCUT_TEMPLATE_ENDPOINT else _manual_steps(endpoint)
    return (
        "🎙 <b>Заметки голосом через Siri</b>\n\n"
        f"Скажете «Привет, Siri, {SHORTCUT_NAME}», продиктуете мысль, и Siri ответит, куда записала. "
        "Заметка ляжет туда же, куда заметки с точкой, с пометкой «Siri». "
        "Команда, настроенная раньше, продолжает работать под своим названием.\n\n"
        f"{_requirements_block(blocker)}\n\n"
        f"{steps}\n\n"
        f"{_key_block(token)}"
    )


async def _current_blocker(chat_id: int) -> NoteStatus | None:
    """Best effort: a failed check must not hide the freshly issued key, which is shown only once."""
    try:
        return await notes_blocker(chat_id)
    except Exception:
        logger.exception("[siri] notes readiness check failed")
        return None


@siri_router.message(Command("siri", *_COMMAND_ARGS))
async def cmd_siri(message: Message, command: CommandObject) -> None:
    """Issue the personal notes key (once) and show the shortcut setup steps."""
    if message.from_user is None:
        return
    if message.chat.type != "private":
        username = BOT_USERNAME.lstrip("@")
        await message.answer(
            'Настройте Siri в <a href="https://t.me/'
            + html.escape(username, quote=True)
            + '">личном диалоге с ботом</a>: отправьте там /siri. Ключ показывается только вам.',
            parse_mode="HTML",
        )
        return
    chat_id = message.from_user.id
    if not voice_enabled_for(chat_id):
        await message.answer(
            "Голосовые заметки и заметки через Siri пока в закрытой проверке.\n\n"
            f"Ваш номер в Telegram: <code>{chat_id}</code>. По нему вас могут включить в проверку.",
            parse_mode="HTML",
        )
        return
    ory_id = await resolve_ory_id_from_chat(chat_id)
    if not ory_id:
        await message.answer("Сначала привяжи аккаунт Aisystant — команда /link")
        return

    arg = _COMMAND_ARGS.get(command.command) or (command.args or "").strip().lower()
    if arg in _OFF_ARGS:
        revoked = await revoke_notes_key(ory_id)
        await message.answer(
            "Заметки через Siri отключены, ключ больше не работает. Новый ключ: /siri_new"
            if revoked
            else "Активного ключа нет. Выдать ключ: /siri."
        )
        return

    if arg in _ROTATE_ARGS or not await has_notes_key(ory_id):
        token = await issue_notes_key(ory_id)
    else:
        token = None
    await message.answer(
        setup_text(token, notes_endpoint(), await _current_blocker(chat_id)), parse_mode="HTML"
    )
