"""
Unit-тесты для helpers.telegram_format._inline_format.

Покрывают защиту HTML-тегов через placeholder-pattern (\x00PH{idx}\x00).

Защищённые теги (whitelist): b, i, u, s, code, pre, a, tg-spoiler.
<details>/<summary> НЕ в whitelist — обрабатываются на уровне format_strategy_content.
"""

import pytest

from helpers.telegram_format import _inline_format


# ─── <details>/<summary> — экранируются в _inline_format ───

def test_details_tag_is_escaped():
    """<details> не в whitelist _inline_format — экранируется."""
    result = _inline_format("<details>содержимое</details>")
    assert "&lt;details&gt;" in result
    assert "<details>" not in result


def test_summary_tag_is_escaped():
    """<summary> не в whitelist _inline_format — экранируется."""
    result = _inline_format("<summary>Заголовок</summary>")
    assert "&lt;summary&gt;" in result
    assert "<summary>" not in result


def test_anchor_tag_with_href_preserved():
    """<a href="https://example.com">link</a> — тег и href сохранены."""
    result = _inline_format('<a href="https://example.com">link</a>')
    assert '<a href="https://example.com">' in result
    assert "</a>" in result
    assert "&lt;a" not in result


# ─── Все 8 защищённых тегов (open + close) ───

@pytest.mark.parametrize("tag", [
    "b", "i", "u", "s", "code", "pre", "tg-spoiler"
])  # <a> keeps only with a web address: test_anchor_tag_with_href_preserved
def test_all_whitelisted_open_tags_preserved(tag):
    """Open-тег из whitelist сохраняется без экранирования."""
    result = _inline_format(f"<{tag}>текст</{tag}>")
    assert f"<{tag}>" in result, f"<{tag}> должен сохраниться, получили: {result}"
    assert f"</{tag}>" in result, f"</{tag}> должен сохраниться, получили: {result}"


# ─── Неизвестный тег — экранируется ───

def test_unknown_tag_is_escaped():
    """<unknown>tag</unknown> — не в whitelist, экранируется."""
    result = _inline_format("<unknown>tag</unknown>")
    assert "&lt;unknown&gt;" in result
    assert "&lt;/unknown&gt;" in result
    assert "<unknown>" not in result


# ─── Амперсанд в обычном тексте ───

def test_ampersand_is_escaped():
    """Амперсанд в тексте → &amp;."""
    result = _inline_format("кофе & молоко")
    assert "&amp;" in result
    assert " & " not in result


# ─── Markdown bold конвертируется ───

def test_markdown_bold_converted():
    """**текст** → <b>текст</b>."""
    result = _inline_format("**жирный**")
    assert "<b>жирный</b>" in result
    assert "**" not in result


# ─── Markdown code конвертируется ───

def test_markdown_code_converted():
    """`code` → <code>code</code>."""
    result = _inline_format("`print()`")
    assert "<code>print()</code>" in result


# ─── Идемпотентность ───

def test_idempotency_plain_text():
    """Двойной вызов _inline_format не ломает plain text."""
    text = "Привет, мир!"
    once = _inline_format(text)
    twice = _inline_format(once)
    assert once == twice


def test_idempotency_with_html_tags():
    """Двойной вызов с HTML-тегами из whitelist — теги сохраняются оба раза."""
    text = "<b>жирный</b>"
    once = _inline_format(text)
    twice = _inline_format(once)
    # После первого вызова тег уже защищён — второй не должен его сломать
    assert "<b>" in twice
    assert "</b>" in twice


# ─── Граничный кейс: буквальный placeholder в тексте ───

def test_literal_placeholder_in_text():
    """
    Текст содержит буквальный \x00PH0\x00.
    Документируем поведение: placeholder будет заменён пустой строкой
    (нет реального тега по индексу 0 при пустом тексте вокруг),
    но функция не падает.
    """
    raw = "\x00PH0\x00текст"
    result = _inline_format(raw)
    # Функция не должна бросать исключение — это основной контракт
    assert isinstance(result, str)


# ─── Table cells are plain text (WP-262 F4, 05.12: /rp failed on a "<inbox/...>" link) ───

def test_generic_table_cell_with_angle_link_is_escaped():
    """A Markdown link target in angle brackets inside a table must not reach Telegram as a tag."""
    from helpers.telegram_format import format_strategy_content
    plan = (
        "| Код | Сценарий | Что проверяем |\n"
        "|---|---|---|\n"
        "| SC-561-01 | [План дня](<inbox/WP-561/WP-561.md#SC-561-01>) | a < b & c |\n"
    )
    result = format_strategy_content(plan)
    assert "<inbox" not in result
    assert "План дня" in result and "inbox/WP-561" not in result
    assert "a &lt; b &amp; c" in result


def test_wp_table_cells_are_escaped():
    from helpers.telegram_format import format_strategy_content
    plan = (
        "| # | РП | Бюджет | Статус |\n"
        "|---|---|---|---|\n"
        "| 1 | **Ремонт <draft>** | 2h | in_progress |\n"
    )
    result = format_strategy_content(plan)
    assert "<draft>" not in result
    assert "Ремонт &lt;draft&gt;" in result


# ─── Links in plans (WP-262 F4, 06.12: /plan and /rp showed "[text](path)" raw) ───

def test_link_to_a_repository_file_shows_only_its_label():
    """A path in the person's repository cannot be opened from Telegram: the label stays, the path goes."""
    for target in ("../inbox/fleeting-notes.md", "WeekPlan%20W49%202026-11-30.md", "<inbox/WP-561/WP-561.md#SC-561-01>"):
        result = _inline_format(f"· [Разбор заметок]({target}) — наблюдение")
        assert result == "· Разбор заметок — наблюдение", target


def test_link_to_a_web_address_becomes_an_anchor():
    result = _inline_format("Изучи руководство: [DS-personal-guide](https://github.com/TserenTserenov/DS-personal-guide)")
    assert result == 'Изучи руководство: <a href="https://github.com/TserenTserenov/DS-personal-guide">DS-personal-guide</a>'


def test_ampersand_in_a_web_address_is_escaped_in_the_anchor():
    result = _inline_format("[поиск](https://example.com/?a=1&b=2)")
    assert result == '<a href="https://example.com/?a=1&amp;b=2">поиск</a>'


def test_web_address_with_a_quote_is_not_made_a_link():
    """A quote would end the href attribute: such a target is not a link, only the label stays."""
    assert _inline_format('[поиск](https://example.com/?b="2")') == "поиск"


@pytest.mark.parametrize("target", ["javascript:void0", "tg://resolve?domain=x", "ftp://host/file", "/etc/passwd"])
def test_link_with_a_non_web_target_loses_the_target(target):
    result = _inline_format(f"[клик]({target})")
    assert result == "клик"


def test_link_inside_a_code_span_stays_literal():
    """Telegram refuses entities nested inside <code>: the whole message would be dropped."""
    result = _inline_format("`[docs](https://example.com)` и [сайт](https://example.com)")
    assert result == '<code>[docs](https://example.com)</code> и <a href="https://example.com">сайт</a>'


def test_web_address_with_balanced_parentheses_is_a_link():
    result = _inline_format("[Вики](https://ru.wikipedia.org/wiki/Link_(значения)) конец")
    assert result == '<a href="https://ru.wikipedia.org/wiki/Link_(значения)">Вики</a> конец'


def test_picture_syntax_is_handled_like_a_link_without_the_exclamation_mark():
    assert _inline_format("![Схема](https://example.com/d.png)") == '<a href="https://example.com/d.png">Схема</a>'
    assert _inline_format("![Схема](pic.png)") == "Схема"


def test_two_links_in_one_line_are_both_converted():
    result = _inline_format("[а](x.md) и [б](https://example.com/b) и [в](../y.md)")
    assert result == 'а и <a href="https://example.com/b">б</a> и в'


def test_label_with_markup_is_escaped_and_formatted_inside_a_link():
    result = _inline_format("[**важно** <x>](https://example.com)")
    assert result == '<a href="https://example.com"><b>важно</b> &lt;x&gt;</a>'


def test_text_without_a_link_is_unchanged_by_link_handling():
    assert _inline_format("массив[0] и функция(x) без ссылки") == "массив[0] и функция(x) без ссылки"


def test_links_in_table_cells_follow_the_same_rule():
    from helpers.telegram_format import format_strategy_content
    plan = (
        "| Код | Сценарий |\n"
        "|---|---|\n"
        "| SC-1 | [Файл](inbox/WP-1/WP-1.md) |\n"
        "| SC-2 | [Сайт](https://example.com/a?x=1&y=2) |\n"
    )
    result = format_strategy_content(plan)
    assert "](" not in result and "inbox/WP-1" not in result
    assert "· SC-1 — Файл" in result
    assert '<a href="https://example.com/a?x=1&amp;y=2">Сайт</a>' in result


def test_link_in_a_wp_table_name_cell():
    from helpers.telegram_format import format_strategy_content
    plan = (
        "| # | РП | Бюджет | Статус |\n"
        "|---|---|---|---|\n"
        "| 1 | [Ремонт](inbox/WP-1/WP-1.md) | 2h | in_progress |\n"
    )
    result = format_strategy_content(plan)
    assert "](" not in result and "Ремонт" in result

