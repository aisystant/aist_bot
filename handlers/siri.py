"""WP-384: /siri - setup of the «Лови мысль» shortcut and its personal notes key.

The shortcut dictates a note on the iPhone (speech is recognised by iOS), sends the
text to POST /api/notes with this key, and speaks back whether the note was saved.
The key is valid only for notes (service iwe_notes_shortcut), separate from the
browser extension key (/iwe). The server keeps only a fingerprint of the key.

/siri explains and never touches the key; /siri_key issues one and shows it once (the
previous one stops working); /siri_off switches it off. The one-word forms are shown to
people because Telegram highlights and sends them whole. Older spellings keep working:
/siri_new, «/siri new», «/siri off».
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
from db.queries.iwe_extension import issue_notes_key, revoke_notes_key
from helpers.dual_write import resolve_ory_id_from_chat

logger = logging.getLogger(__name__)

siri_router = Router(name="siri")

_KEY_ARGS = {"key", "ключ", "new", "новый"}
_OFF_ARGS = {"off", "выкл", "отключить"}
_COMMAND_ARGS = {"siri_key": "key", "siri_new": "key", "siri_off": "off"}
_NOT_READY_REASONS = {
    NoteStatus.NO_ACCESS: "нет подписки МИМ",
    NoteStatus.NO_GITHUB: "не подключён GitHub (/github)",
    NoteStatus.NO_REPO: "не выбран репозиторий для заметок (/github)",
}
SHORTCUT_NAME = "Лови мысль"
# Shared iCloud copy of the shortcut (WP-262): it asks for the key on install and
# its address is fixed, so only the bot serving that address may offer the link.
SHORTCUT_TEMPLATE_URL = "https://www.icloud.com/shortcuts/43c56a63760d448084c5118810c41ea6"
SHORTCUT_TEMPLATE_ENDPOINT = "https://aistmebot-production.up.railway.app/api/notes"


def notes_endpoint() -> str:
    base = (WEBHOOK_URL or "").rstrip("/")
    return f"{base}/api/notes"


def key_text(token: str, endpoint: str) -> str:
    """The key together with what to do with it: the ready shortcut, or manual assembly."""
    ready = f'<a href="{SHORTCUT_TEMPLATE_URL}">Перейдите по ссылке</a> на iPhone и вставьте ключ.'
    how = ready if endpoint == SHORTCUT_TEMPLATE_ENDPOINT else _manual_steps(endpoint)
    return (
        "🔑 <b>Ваш ключ</b> (нажмите, чтобы скопировать):\n"
        f"<code>{html.escape(token)}</code>\n\n"
        f"{how}\n\n"
        f"Проверьте: скажите «Привет, Siri, {SHORTCUT_NAME}» и продиктуйте мысль. "
        "Siri ответит «Записано».\n\n"
        "Потом удалите это сообщение. Ключ показан один раз, прежний больше не работает.\n\n"
        "Отключить: /siri_off"
    )


def _manual_steps(endpoint: str) -> str:
    url = html.escape(endpoint)
    return (
        "<b>Настройка вручную:</b>\n"
        "1. На iPhone откройте приложение «Команды», внизу вкладка «Команды», справа вверху «+».\n"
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


def setup_text(blocker: NoteStatus | None = None) -> str:
    """What the shortcut does and needs; detailed setup comes with the key. blocker=what stops notes now."""
    reason = _NOT_READY_REASONS.get(blocker)
    warning = f"\n\n⚠️ Сейчас не запишется: {reason}." if reason else ""
    return (
        "🎙 <b>Заметки голосом через Siri</b>\n\n"
        f"После настройки говорите «Привет, Siri, {SHORTCUT_NAME}» и диктуйте свою мысль, "
        "которая в виде текста попадет в ваш репозиторий GitHub."
        f"{warning}\n\n"
        "Настройка:\n"
        "1. Требуется iPhone, подписка МИМ и репозиторий GitHub (/github).\n"
        "2. Дайте боту команду /siri_key\n"
        "3. В сообщении получите ключ (прежний перестанет работать) и действуйте по инструкции.\n\n"
        "Отключить: /siri_off"
    )


async def _current_blocker(chat_id: int) -> NoteStatus | None:
    """Best effort: a failed check must not hide the instructions."""
    try:
        return await notes_blocker(chat_id)
    except Exception:
        logger.exception("[siri] notes readiness check failed")
        return None


@siri_router.message(Command("siri", *_COMMAND_ARGS))
async def cmd_siri(message: Message, command: CommandObject) -> None:
    """Explain the shortcut; issue or switch off the key only on an explicit request."""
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
        await message.answer("Сначала привяжите аккаунт Aisystant: /link")
        return

    arg = _COMMAND_ARGS.get(command.command) or (command.args or "").strip().lower()
    if arg in _OFF_ARGS:
        revoked = await revoke_notes_key(ory_id)
        await message.answer(
            "Заметки через Siri отключены, ключ больше не работает. Новый ключ: /siri_key"
            if revoked
            else "Активного ключа нет. Получить: /siri_key"
        )
        return

    if arg in _KEY_ARGS:
        await message.answer(key_text(await issue_notes_key(ory_id), notes_endpoint()), parse_mode="HTML")
        return
    await message.answer(setup_text(await _current_blocker(chat_id)), parse_mode="HTML")
