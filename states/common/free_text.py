"""A free-text question typed in a menu goes to the platform agent (WP-262 F10 item 6, F12).

The window does not decide what counts as a question: any text with a letter or a digit is
handed over. Empty or service input, a command, or Release A switched off is left to the
calling state, which redraws its own screen.
"""

from aiogram.types import Message


def _question(message: Message) -> str | None:
    from engines.shared import interlocutor_client

    text = (getattr(message, 'text', None) or '').strip()
    if not interlocutor_client.thread_mode_enabled() or not text or text.startswith('/'):
        return None
    if not any(ch.isalnum() for ch in text):
        return None
    return text[1:].strip() if text.startswith('?') else text


async def hand_to_agent(user, message: Message) -> bool:
    """True when the text left for the consultation; the caller must then do nothing else."""
    question = _question(message)
    if question is None:
        return False
    from handlers import get_dispatcher

    dispatcher = get_dispatcher()
    if dispatcher is None:
        return False
    message_id = getattr(message, 'message_id', None)
    await dispatcher.go_to(user, "common.consultation", context={
        'question': question,
        'turn_ref': f"m{message_id}" if isinstance(message_id, int) else None,
    })
    return True
