"""Lines of the Digital Twin report shared by /twin, /guide and /me (WP-427, FMT issue #1796).

Rendering only: every number comes from the Profiler snapshot. A value the platform did not
measure is shown as «не измерено», never as 0, so a missing source does not read as inactivity.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

NOT_MEASURED = "не измерено"
NO_RECORDS = "нет записей"

_COMPONENT_LABELS = (
    ("regularity", "регулярность"),
    ("activity", "активность"),
    ("learning", "развитие"),
    ("notifications", "уведомления"),
    ("longevity", "стаж"),
)
_CHANNEL_LABELS = (("iwe", "IWE"), ("bot", "бот"), ("lms", "LMS"), ("club", "клуб"))


def _as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> Optional[float]:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _count(value: Any) -> str:
    number = _number(value)
    return NOT_MEASURED if number is None else str(round(number))


def _parse_utc(value: Any) -> Optional[datetime]:
    """ISO timestamp as an aware UTC datetime; the platform writes naive values in UTC."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _utc_text(moment: datetime) -> str:
    return moment.strftime("%d.%m.%Y %H:%M UTC")


def agency_lines(derived: dict) -> list[str]:
    """Agency index and its components; weights are shown when the Profiler reports them."""
    integral = _as_dict(derived.get("3_10_integral"))
    index = _number(integral.get("index"))
    if index is None:
        return [f"🎯 Индекс агентности: {NOT_MEASURED}"]
    lines = [f"🎯 Индекс агентности: {round(index)}/100"]
    components = _as_dict(integral.get("components"))
    weights = _as_dict(integral.get("weights"))
    parts = []
    for key, label in _COMPONENT_LABELS:
        value = _number(components.get(key))
        if value is None:
            continue
        weight = _number(weights.get(key))
        parts.append(f"{label} {round(value)}" + (f" (вес {round(weight * 100)}%)" if weight is not None else ""))
    if parts:
        lines.append("Из чего сложен: " + ", ".join(parts))
    return lines


def _channel_parts(texts: dict[str, Optional[str]]) -> str:
    """«IWE — 9, клуб — нет записей»: the platform cannot tell an unused channel from an unconnected one."""
    return ", ".join(f"{label} — {texts.get(key) or NO_RECORDS}" for key, label in _CHANNEL_LABELS)


def _events_line(time_data: dict) -> str:
    """Events for 7 and 30 days, split by channel when the collector reports the split."""
    by_channel = _as_dict(time_data.get("events_by_channel"))
    if not by_channel:
        return (f"📊 События: за последние 7 суток — {_count(time_data.get('events_last_7d'))}, "
                f"за 30 суток — {_count(time_data.get('events_last_30d'))}")
    texts = {}
    for key, _label in _CHANNEL_LABELS:
        windows = _as_dict(by_channel.get(key))
        if _number(windows.get("30d")):
            texts[key] = f"{_count(windows.get('7d'))} и {_count(windows.get('30d'))}"
    return f"📊 События за 7 и 30 дней (дни по Москве, с днём расчёта): {_channel_parts(texts)}"


def activity_lines(collected: dict, derived: dict) -> list[str]:
    """Event counts for 7 and 30 days and all-time active days, both per channel."""
    time_data = _as_dict(collected.get("2_4_time"))
    lines = [_events_line(time_data), f"Дней с активностью за всё время: {_count(time_data.get('active_days'))}"]
    channels = _as_dict(_as_dict(derived.get("3_15_activity")).get("channels"))
    if channels:
        days = {key: _number(_as_dict(channels.get(key)).get("active_days")) for key, _label in _CHANNEL_LABELS}
        texts = {key: _count(value) for key, value in days.items() if value}
        lines[-1] += f" ({_channel_parts(texts)}; в один день каналов бывает несколько)"
    return lines


def learning_lines(collected: dict) -> list[str]:
    """Formal actions in the bot.

    The collector omits lessons and digests while they are zero, so absent means 0 once it has
    collected the person at all (2_4_time is always written then). It does not collect passed
    trainings. A stored 0 is usually left over from the retired nightly bot sync and cannot be told
    from a count made by the on-push sync, so it reads as unknown.
    """
    courses = _as_dict(collected.get("2_2_courses"))
    practice = _as_dict(collected.get("2_3_practice"))
    missing = 0 if collected.get("2_4_time") else None
    lessons = _count(courses.get("marathon_steps_total", missing))
    digests = _count(courses.get("feed_completed_total", missing))
    training = _count(practice.get("training_passed_total") or None)
    return [
        f"📚 Пройдено в боте: занятий — {lessons}, дайджестов — {digests}, тренировок — {training}",
        "Здесь только формальные действия в боте, это не вывод о вашем обучении",
    ]


def it_level_text(derived: dict) -> str:
    level = _number(_as_dict(derived.get("3_9_it_level")).get("it_level"))
    return NOT_MEASURED if level is None else f"{round(level)} из 3"


def ai_chats_total(time_data: dict) -> int:
    """AI chats in the bot: the live counter, or the one old twins still carry (same rule as the Profiler)."""
    return max(time_data.get("ai_chat_count_total") or 0, time_data.get("ai_chats_total") or 0)


def footer_lines(collected: dict, derived: dict) -> list[str]:
    """What the numbers mean, when they were calculated and how fresh the data under them is."""
    lines = [
        "Событие — одна запись о действии в IWE, боте, LMS или клубе, например коммит, открытие дня, "
        "занятие, диалог с ИИ, пост в клубе. Сессия в боте — запросы подряд с перерывами "
        "меньше 30 минут. ИТ-уровень считается по времени кода из WakaTime, коммитам, открытиям дня "
        "и диалогам с ИИ в боте; отдельные ИИ-клиенты (Claude Code, Kimi Code и другие) не различаются.",
    ]
    stamps = []
    calculated = _parse_utc(derived.get("calculated_at"))
    if calculated:
        stamps.append(f"Рассчитано {_utc_text(calculated)}")
    last_event = _parse_utc(_as_dict(collected.get("2_4_time")).get("last_event_at"))
    if last_event:
        stamps.append(f"последнее учтённое событие {_utc_text(last_event)}")
    if derived.get("engine_version"):
        stamps.append(f"версия расчёта {derived['engine_version']}")
    if stamps:
        lines.append(" · ".join(stamps))
    return lines
