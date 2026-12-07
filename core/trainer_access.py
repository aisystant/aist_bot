"""Who may use the concept trainer /trainer (WP-629).

Off for everyone except the developer (DEVELOPER_CHAT_ID) and the chats listed in
TRAINER_ALLOWED_CHAT_IDS, so promoting `pilot` to production does not open the trainer
before the release decision ("*" opens it to everyone). Same rule as core/voice_access.py.
"""

from __future__ import annotations

from config.settings import DEVELOPER_CHAT_ID, TRAINER_ALLOWED_CHAT_IDS
from core.voice_access import parse_allowed

_ALLOWED = parse_allowed(TRAINER_ALLOWED_CHAT_IDS)


def trainer_enabled_for(chat_id: int, allowed=_ALLOWED, developer: int = DEVELOPER_CHAT_ID) -> bool:
    if allowed is None:
        return True
    return chat_id in allowed or (developer != 0 and chat_id == developer)
