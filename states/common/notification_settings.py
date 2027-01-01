"""Settings screen "Notifications" (WP-568 F19).

The switches live in the Notification Center. The bot only shows the person's own catalog and
passes a press on, through the gateway and as the person: it keeps no copy of a switch here.
Descriptions and full titles come from the center, so a new kind appears without a bot release;
the bot only adds short button names, so that two buttons fit in a row on a phone.

Views: the list of kinds, and the card of one kind (what for, what arrives, how often) with its
switch, so that a person decides after reading, not before. Turning reminders off asks once more:
it cancels for good what the person set themselves.
"""

from html import escape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from clients.gateway_mcp import NOTIFICATIONS_NO_ACCESS, NOTIFICATIONS_OK
from core.channel_mention_delivery import KIND as MENTION_KIND
from core.channel_mention_delivery import owner_chat_id
from core.nc_preferences import NUDGE_KINDS
from i18n import get_i18n, t

OPEN_CALLBACK = "upd_notifications"
CARD_PREFIX = "upd_ncard:"
SWITCH_PREFIX = "upd_nc:"
ASK_PREFIX = "upd_nask:"
# The center cancels waiting messages of a kind when it is turned off, and turning it on again does
# not bring them back. For hints that is no loss; these are the person's own.
CONFIRMED_KINDS = frozenset({"reminder"})
# A longer name is cut in half-width on a phone, so it gets a row of its own.
PAIRED_NAME_MAX = 14
# Telegram refuses a message over 4096 characters; the rest of the screen needs far less than 1000.
QUOTE_MAX = 3000


def switchable(catalog: list, chat_id: int) -> list:
    """The kinds whose switch works now for this person. A kind the center does not route yet only
    saves the choice for later, and the bot sends mentions to one person only (WP-568 F30), so a
    button for either would promise what does not happen."""
    return [
        kind for kind in catalog
        if kind["status"] == "controllable" and (kind["kind"] != MENTION_KIND or chat_id == owner_chat_id())
    ]


def _name(kind: dict, lang: str) -> str:
    key = f"settings.notification_name_{kind['kind']}"
    return t(key, lang) if key in get_i18n().get_all_keys() else kind["title"]


def _rows(kinds: list, lang: str) -> list:
    """The kinds in the center's order, two in a row where both names are short."""
    rows = []
    for kind in kinds:
        fits = len(_name(kind, lang)) <= PAIRED_NAME_MAX
        if fits and rows and len(rows[-1]) == 1 and len(_name(rows[-1][0], lang)) <= PAIRED_NAME_MAX:
            rows[-1].append(kind)
        else:
            rows.append([kind])
    return rows


def _back(lang: str, callback_data: str) -> list:
    return [InlineKeyboardButton(text=t('buttons.back', lang), callback_data=callback_data)]


def list_keyboard(lang: str, kinds: list) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            text=f"{'✅' if kind['enabled'] else '🔕'} {_name(kind, lang)}",
            callback_data=f"{CARD_PREFIX}{kind['kind']}",
        ) for kind in row]
        for row in _rows(kinds, lang)
    ]
    return InlineKeyboardMarkup(inline_keyboard=[*rows, _back(lang, "settings_back_to_menu")])


def card_keyboard(lang: str, kind: dict) -> InlineKeyboardMarkup:
    # The button carries the state to set, not "flip": a repeated press or a button of an old
    # message does what its label showed.
    if not kind['enabled']:
        label, data = 'turn_on', f"{SWITCH_PREFIX}1:{kind['kind']}"
    elif kind['kind'] in CONFIRMED_KINDS:
        label, data = 'turn_off', f"{ASK_PREFIX}{kind['kind']}"
    else:
        label, data = 'turn_off', f"{SWITCH_PREFIX}0:{kind['kind']}"
    switch = InlineKeyboardButton(text=t(f'settings.notifications_{label}', lang), callback_data=data)
    return InlineKeyboardMarkup(inline_keyboard=[[switch], _back(lang, OPEN_CALLBACK)])


def ask_text(lang: str, kind: dict) -> str:
    return f"🔔 <b>{escape(_name(kind, lang))}</b>\n\n⚠️ {t('settings.notifications_ask_reminder', lang)}"


def ask_keyboard(lang: str, kind: dict) -> InlineKeyboardMarkup:
    confirm = InlineKeyboardButton(
        text=t('settings.notifications_ask_confirm', lang), callback_data=f"{SWITCH_PREFIX}0:{kind['kind']}",
    )
    return InlineKeyboardMarkup(inline_keyboard=[[confirm], _back(lang, f"{CARD_PREFIX}{kind['kind']}")])


def picked_switch(callback_data: str) -> tuple:
    """(kind, enabled) of a switch button."""
    state, _, kind = callback_data.removeprefix(SWITCH_PREFIX).partition(":")
    return kind, state == "1"


def list_text(lang: str, outcome: str, kinds: list, nudges_off: bool, notice: str = "") -> str:
    """HTML of the list. The descriptions are in a quote Telegram shows folded."""
    parts = [f"🔔 <b>{t('settings.notifications_label', lang)}</b>"]
    if outcome != NOTIFICATIONS_OK:
        # Without the catalog there are no switches, so a notice about them would make no sense.
        return "\n\n".join([*parts, _problem(lang, outcome)])
    if notice:
        parts.append(f"⚠️ {notice}")
    parts.append(t('settings.notifications_intro', lang))
    if nudges_off:
        parts.append("ℹ️ " + t('settings.notifications_nudges_off', lang))
    quote = "\n".join([t('settings.notifications_about', lang), *(_summary(kind, lang) for kind in kinds)])
    if kinds and len(quote) <= QUOTE_MAX:  # a longer list is still readable card by card
        parts.append(f"<blockquote expandable>{quote}</blockquote>")
    return "\n\n".join(parts)


def _summary(kind: dict, lang: str) -> str:
    about = " ".join(filter(None, [kind['description'], kind.get('cadence')]))
    return f"<b>{escape(_name(kind, lang))}</b>. {escape(about)}"


def card_text(lang: str, kind: dict, nudges_off: bool, notice: str = "") -> str:
    """HTML of one kind. The center has no purpose or cadence for a kind it has just added."""
    parts = [f"🔔 <b>{escape(_name(kind, lang))}</b>"]
    if notice:
        parts.append(f"⚠️ {notice}")
    details = (('purpose', kind.get('purpose')), ('content', kind['description']), ('cadence', kind.get('cadence')))
    parts += [f"<b>{t(f'settings.notifications_{name}', lang)}:</b> {escape(text)}" for name, text in details if text]
    if kind['enabled']:
        parts.append(f"{t('settings.notifications_state_on', lang)} {t('settings.notifications_off_effect', lang)}")
    else:
        parts.append(t('settings.notifications_state_off', lang))
    if nudges_off and kind['kind'] in NUDGE_KINDS:
        # This kind also carries a message the center sends itself, which the general switch does not stop.
        key = 'nudges_off_offer' if kind['kind'] == "onboarding_lifecycle" else 'nudges_off'
        parts.append("ℹ️ " + t(f'settings.notifications_{key}', lang))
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
