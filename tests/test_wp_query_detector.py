"""Unit-тесты детектора «про мои РП» и парсера реестра (WP-411 Ф7).

Покрывают четыре категории из критериев приёмки:
Strong / Weak / Negation / PERSONAL_SIGNALS, plus the formatter of personal_wp_list rows.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engines.shared.wp_query_detector import format_wp_rows, is_wp_query


# --- Strong: личное местоимение в ключевой фразе → всегда True ---
@pytest.mark.parametrize("q", [
    "какие мои рп ты знаешь?",
    "покажи мой реестр",
    "мои рабочие продукты сейчас",
    "мои задачи покажи",
    "мой план работ на месяц",
    "загляни в wp-registry",
    "реестр рп открой",
])
def test_strong_patterns_detected(q):
    assert is_wp_query(q) is True


def test_strong_my_wp_explicit():
    assert is_wp_query("Расскажи мои РП") is True
    assert is_wp_query("сколько у меня мои рп") is True


# --- Weak: слово-РП + маркер списка → True ТОЛЬКО при личном сигнале ---
def test_weak_with_personal_signal_true():
    assert is_wp_query("мои активные рп") is True
    assert is_wp_query("сколько у меня активных рп") is True
    assert is_wp_query("расскажи мои активные рп") is True  # «расскажи» НЕ негация
    assert is_wp_query("список моих текущих рп") is True


def test_weak_without_personal_signal_false():
    # «активные рп» без местоимения — может быть вопрос о системе, не личный
    assert is_wp_query("какие активные рп бывают") is False
    assert is_wp_query("список рп в системе") is False


# --- Negation: тематический вопрос о системе РП → False ---
@pytest.mark.parametrize("q", [
    "что такое рп",
    "что такое wp",
    "как работают рп в iwe",
    "как устроена система рп",
    "объясни систему рп",
    "зачем нужны рп",
])
def test_thematic_negations_false(q):
    assert is_wp_query(q) is False


def test_strong_overrides_negation():
    # сильный личный сигнал перевешивает тематическую фразу
    assert is_wp_query("что такое мой реестр рп") is True


# --- Ложные срабатывания на словах-омонимах ---
def test_no_false_positive_on_substrings():
    assert is_wp_query("перпендикуляр это что") is False   # «рп» как подстрока
    assert is_wp_query("корпус автомобиля") is False
    assert is_wp_query("привет, как дела?") is False
    assert is_wp_query("") is False


# --- Rows of the platform tool personal_wp_list (WP-262 wave 0) ---
_SAMPLE_ROWS = [
    {"wp": 419, "status": "pending", "priority": "P3", "title": "Описание метода кодирования"},
    {"wp": 418, "status": "in_progress", "priority": "P2", "title": "Доставщик сообщений",
     "progress": "Ф0-Ф3 done"},
    {"wp": 417, "status": "blocked", "priority": None, "title": "Ждёт решения"},
]


def test_format_wp_rows_lists_every_row_with_its_status_mark():
    out = format_wp_rows(_SAMPLE_ROWS)
    assert "Активных рабочих продуктов: 3" in out
    assert "РП419 (P3, ⏳): Описание метода кодирования" in out
    assert "РП418 (P2, 🔄): Доставщик сообщений" in out
    assert "РП417 (—, 🚧): Ждёт решения" in out


def test_format_wp_rows_drops_progress_and_broken_rows():
    out = format_wp_rows(_SAMPLE_ROWS + [{"wp": None, "title": "x"}, {"wp": 5, "title": "  "}])
    assert "Ф0-Ф3" not in out  # progress is not shown to the model
    assert "Активных рабочих продуктов: 3" in out


def test_format_wp_rows_of_nothing_is_empty_string():
    assert format_wp_rows([]) == ""


def test_format_wp_rows_respects_max_rows():
    rows = [{"wp": 400 + i, "status": "in_progress", "priority": "P1", "title": f"РП {i}"} for i in range(10)]
    out = format_wp_rows(rows, max_rows=3)
    # the header counts every row, the body keeps only max_rows of them
    assert "Активных рабочих продуктов: 10" in out
    assert out.count("РП4") == 3
