"""Settings screen "Notifications" (WP-568 F19).

The switches live in the Notification Center. The bot only shows the person's own catalog and
passes a press on, through the gateway and as the person: it keeps no copy of a switch here.
Titles and descriptions come from the center, so a new kind appears without a bot release.
"""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from clients.gateway_mcp import NOTIFICATIONS_NO_ACCESS, NOTIFICATIONS_OK
from i18n import t

OPEN_CALLBACK = "upd_notifications"
SWITCH_PREFIX = "upd_nc:"


def switchable(catalog: list) -> list:
    """The kinds whose switch works now. A kind the center does not route yet only saves the
    choice for later, so a button for it would promise what does not happen."""
    return [kind for kind in catalog if kind["status"] == "controllable"]


def _mark(kind: dict) -> str:
    return "✅" if kind["enabled"] else "🔕"


def switches_keyboard(lang: str, kinds: list) -> InlineKeyboardMarkup:
    # The button carries the state to set, not "flip": a repeated press or a button of an old
    # message does what its label showed.
    rows = [
        [InlineKeyboardButton(
            text=f"{_mark(kind)} {kind['title']}",
            callback_data=f"{SWITCH_PREFIX}{0 if kind['enabled'] else 1}:{kind['kind']}",
        )]
        for kind in kinds
    ]
    rows.append([InlineKeyboardButton(text=t('buttons.back', lang), callback_data="settings_back_to_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def picked_switch(callback_data: str) -> tuple:
    """(kind, enabled) of a switch button."""
    state, _, kind = callback_data.removeprefix(SWITCH_PREFIX).partition(":")
    return kind, state == "1"


def screen_text(lang: str, outcome: str, kinds: list, nudges_off: bool, notice: str = "") -> str:
    parts = [f"🔔 {t('settings.notifications_label', lang)}"]
    if outcome != NOTIFICATIONS_OK:
        # Without the catalog there are no switches, so a notice about them would make no sense.
        return "\n\n".join([*parts, _problem(lang, outcome)])
    if notice:
        parts.append(f"⚠️ {notice}")
    parts.append(t('settings.notifications_intro', lang))
    parts += [f"{_mark(kind)} {kind['title']}\n{kind['description']}" for kind in kinds]
    if nudges_off:
        parts.append("ℹ️ " + t('settings.notifications_nudges_off', lang))
    return "\n\n".join(parts)


def _problem(lang: str, outcome: str) -> str:
    key = 'no_access' if outcome == NOTIFICATIONS_NO_ACCESS else 'unavailable'
    return t(f'settings.notifications_{key}', lang)


def failure_notice(lang: str, outcome: str) -> str:
    """What to say above the screen when a press was not saved; empty when it was."""
    if outcome == NOTIFICATIONS_OK:
        return ""
    if outcome == NOTIFICATIONS_NO_ACCESS:
        return t('settings.notifications_no_access', lang)
    return t('settings.notifications_not_saved', lang)
