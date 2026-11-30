"""Settings screen "Time zone" (WP-262 F12).

The person's zone lives in the platform profile (digital twin). The bot only shows it and passes
the person's choice on: the platform validates the name and stores it, and the platform agent
reads it there itself, so the bot keeps no zone of its own and sends none to the agent.
"""

from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from clients.gateway_mcp import (
    TIME_ZONE_INVALID,
    TIME_ZONE_INVALID_STORED,
    TIME_ZONE_NO_ACCESS,
    TIME_ZONE_SAVED,
    TIME_ZONE_SET,
    TIME_ZONE_UNSET,
)
from i18n import t

OPEN_CALLBACK = "upd_time_zone"
TYPE_CALLBACK = "tz_type"
PICK_PREFIX = "tz_pick:"
WAITING_FIELD = "time_zone"

# Zones offered as buttons, west to east; any other IANA name can be typed. Append only: a
# button on an old message carries a position in this list, so reordering would change what
# it saves.
COMMON_ZONES = (
    "America/New_York",
    "Europe/London",
    "Europe/Lisbon",
    "Europe/Berlin",
    "Europe/Kaliningrad",
    "Europe/Kyiv",
    "Europe/Minsk",
    "Asia/Nicosia",
    "Europe/Moscow",
    "Asia/Tbilisi",
    "Asia/Yerevan",
    "Europe/Samara",
    "Asia/Dubai",
    "Asia/Yekaterinburg",
    "Asia/Almaty",
    "Asia/Omsk",
    "Asia/Novosibirsk",
    "Asia/Bangkok",
    "Asia/Irkutsk",
    "Asia/Vladivostok",
)


def zone_label(name: str, now: datetime) -> str:
    """`Europe/Moscow · UTC+3`: the offset at `now`, so summer time shows as it is today. A
    name this host cannot load is shown as it is, so the screen still offers the choice."""
    try:
        zone = ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return name
    offset = now.astimezone(zone).utcoffset()
    minutes = int(offset.total_seconds() // 60) if offset is not None else 0
    hours, rest = divmod(abs(minutes), 60)
    sign = "+" if minutes >= 0 else "-"
    return f"{name} · UTC{sign}{hours}" + (f":{rest:02d}" if rest else "")


def picker_keyboard(lang: str, now: Optional[datetime] = None) -> InlineKeyboardMarkup:
    moment = now or datetime.now(timezone.utc)
    # The button carries the position in COMMON_ZONES, never the name: callback data is
    # written to request traces and logs, and the zone must not be.
    zone_buttons = [
        InlineKeyboardButton(text=zone_label(name, moment), callback_data=f"{PICK_PREFIX}{index}")
        for index, name in enumerate(COMMON_ZONES)
    ]
    rows = [zone_buttons[i:i + 2] for i in range(0, len(zone_buttons), 2)]
    rows.append([InlineKeyboardButton(text="✍️ " + t('settings.time_zone_type_btn', lang), callback_data=TYPE_CALLBACK)])
    rows.append([InlineKeyboardButton(text=t('buttons.back', lang), callback_data="settings_back_to_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def picked_zone(callback_data: str) -> Optional[str]:
    """The zone a picker button stands for, or None for data no current button carries."""
    index = callback_data.removeprefix(PICK_PREFIX)
    if not (index.isascii() and index.isdigit()) or int(index) >= len(COMMON_ZONES):
        return None
    return COMMON_ZONES[int(index)]


def screen_text(lang: str, outcome: str, name: Optional[str]) -> str:
    """Current state of the person's zone, then what to do."""
    if outcome == TIME_ZONE_SET and name:
        current = t('settings.time_zone_current', lang, zone=zone_label(name, datetime.now(timezone.utc)))
    elif outcome == TIME_ZONE_UNSET:
        current = t('settings.time_zone_unset', lang)
    elif outcome == TIME_ZONE_INVALID_STORED:
        current = t('settings.time_zone_invalid_stored', lang)
    elif outcome == TIME_ZONE_NO_ACCESS:
        current = t('settings.time_zone_no_access', lang)
    else:
        current = t('settings.time_zone_unavailable', lang)
    return f"🕐 {t('settings.time_zone_label', lang)}\n\n{current}\n\n{t('settings.time_zone_choose', lang)}"


def saved_text(lang: str, outcome: str, name: str) -> str:
    if outcome == TIME_ZONE_SAVED:
        return "✅ " + t('settings.time_zone_saved', lang, zone=name)
    if outcome == TIME_ZONE_INVALID:
        return t('settings.time_zone_invalid', lang)
    if outcome == TIME_ZONE_NO_ACCESS:
        return t('settings.time_zone_no_access', lang)
    return t('settings.time_zone_unavailable', lang)
