"""Twin report wording: units, freshness, weights and «not measured» instead of 0 (WP-427, FMT #1796)."""
import pytest

from core import twin_report
from handlers.twin import _build_me_dashboard, _profile_text

COLLECTED = {
    "2_4_time": {"events_last_7d": 12, "events_last_30d": 40, "active_days": 15,
                 "last_event_at": "2026-12-05T17:04:36.027004+00:00",
                 "events_by_channel": {"iwe": {"7d": 9, "30d": 30}, "bot": {"7d": 3, "30d": 9},
                                       "lms": {"7d": 0, "30d": 1}, "club": {"7d": 0, "30d": 0}}},
    "2_2_courses": {"marathon_steps_total": 10},
}
DERIVED = {
    "3_10_integral": {
        "index": 71.4,
        "components": {"regularity": 100, "activity": 50, "learning": 40, "notifications": 0, "longevity": 90},
        "weights": {"regularity": 0.3, "activity": 0.25, "learning": 0.25, "notifications": 0.1, "longevity": 0.1},
    },
    "3_9_it_level": {"it_level": 0},
    "3_15_activity": {"channels": {"iwe": {"active_days": 9}, "bot": {"active_days": 7}}},
    "calculated_at": "2026-12-25T03:50:28+02:00",
    "engine_version": "2.0",
}


def _screens(collected, derived):
    return [
        _profile_text({"2_collected": collected, "3_derived": derived}, "ru"),
        _build_me_dashboard({**collected, "_derived": derived}, {"name": "Иван"}, "ru"),
    ]


@pytest.mark.parametrize("screen", [0, 1])
def test_full_report(screen):
    text = _screens(COLLECTED, DERIVED)[screen]

    assert "Индекс агентности: 71/100" in text
    assert "регулярность 100 (вес 30%)" in text and "уведомления 0 (вес 10%)" in text
    assert "(дни по Москве, с днём расчёта): IWE — 9 и 30, бот — 3 и 9, LMS — 0 и 1, клуб — нет записей" in text
    assert "за всё время: 15 (IWE — 9, бот — 7, LMS — нет записей, клуб — нет записей;" in text
    assert "занятий — 10, дайджестов — 0, тренировок — не измерено" in text
    assert "не вывод о вашем обучении" in text
    assert "ИТ-уровень: 0 из 3" in text                       # a measured zero stays a zero
    assert "Рассчитано 25.12.2026 01:50 UTC" in text           # converted to UTC, zone named
    assert "последнее учтённое событие 05.12.2026 17:04 UTC" in text
    assert "Kimi Code" in text and "Событие —" in text and "Сессия в боте —" in text


@pytest.mark.parametrize("screen", [0, 1])
def test_missing_sources_are_not_shown_as_zero(screen):
    text = _screens({}, {"3_9_it_level": {"it_level": None}})[screen]

    assert "Индекс агентности: не измерено" in text
    assert "за последние 7 суток — не измерено" in text
    assert "занятий — не измерено" in text
    assert "ИТ-уровень: не измерено" in text
    assert "Рассчитано" not in text and "последнее учтённое" not in text


@pytest.mark.parametrize("stored, shown", [(0, "не измерено"), (3, "3")])
def test_stored_training_zero_is_not_a_measurement(stored, shown):
    for text in _screens({**COLLECTED, "2_3_practice": {"training_passed_total": stored}}, DERIVED):
        assert f"тренировок — {shown}\n" in text


def test_components_without_weights_from_an_older_calculation():
    derived = {"3_10_integral": {"index": 50, "components": {"regularity": 60}}}

    assert twin_report.agency_lines(derived) == ["🎯 Индекс агентности: 50/100", "Из чего сложен: регулярность 60"]


@pytest.mark.parametrize("stamp", ["not a date", 5, None, "", "0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"])
def test_malformed_timestamps_do_not_break_the_screen(stamp):
    lines = twin_report.footer_lines({"2_4_time": {"last_event_at": stamp}}, {"calculated_at": stamp})

    assert len(lines) == 1


def test_totals_without_split_from_an_older_collection():
    lines = twin_report.activity_lines({"2_4_time": {"events_last_7d": 12, "events_last_30d": 40, "active_days": 15}}, {})

    assert lines == ["📊 События: за последние 7 суток — 12, за 30 суток — 40", "Дней с активностью за всё время: 15"]


@pytest.mark.parametrize("time_data, expected", [
    ({}, 0), ({"ai_chats_total": 4}, 4), ({"ai_chat_count_total": 156, "ai_chats_total": 4}, 156),
])
def test_ai_chats_prefers_the_live_counter(time_data, expected):
    assert twin_report.ai_chats_total(time_data) == expected


def test_naive_calculation_time_is_utc():
    assert "Рассчитано 25.12.2026 01:50 UTC" in twin_report.footer_lines({}, {"calculated_at": "2026-12-25T01:50:28"})[1]


def test_report_has_no_markdown_that_could_break_telegram():
    lines = (twin_report.agency_lines(DERIVED) + twin_report.activity_lines(COLLECTED, DERIVED)
             + twin_report.learning_lines(COLLECTED) + twin_report.footer_lines(COLLECTED, DERIVED))

    assert not set("_*`[") & set("".join(lines))
