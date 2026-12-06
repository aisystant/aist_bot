"""
Only markup Telegram accepts reaches it (WP-262 F4, 06.12.2026).

Telegram refuses the whole message on an unclosed, stray or crossing tag, a tag nested in
<code>/<pre>, a tag with attributes or a link without a web address — and the person gets no plan.
"""

import html
import re

import pytest

from helpers.telegram_format import (
    _inline_format,
    balance_html,
    format_strategy_content,
    html_to_plain,
    is_entity_parse_error,
)

_TOKEN = re.compile(r"<[^<>]*>|&[^;\s]*;?|[<>]")
_ENTITY = re.compile(r"&(?:amp|lt|gt|quot|#\d+|#x[0-9a-fA-F]+);")
_BARE = {"b", "i", "u", "s", "code", "pre", "tg-spoiler", "blockquote"}


def _telegram_accepts(text: str) -> bool:
    """A strict reading of the Bot API HTML rules: known bare tags or <a href="http(s)://...">,
    closed in order, nothing nested in code/pre or a link in a link, no raw '<', '>' or '&'."""
    stack = []
    for token in _TOKEN.findall(text):
        if token.startswith("&"):
            if not _ENTITY.fullmatch(token):
                return False
            continue
        if token in ("<", ">"):
            return False
        close = re.fullmatch(r"</([a-z-]+)>", token)
        if close:
            if not stack or stack.pop() != close.group(1):
                return False
            continue
        anchor = re.fullmatch(r'<a href="([^"]*)">', token)
        bare = re.fullmatch(r"<([a-z-]+)>", token)
        if anchor:
            if not re.match(r"^https?://", html.unescape(anchor.group(1))) or "a" in stack:
                return False
            name = "a"
        elif bare and bare.group(1) in _BARE:
            name = bare.group(1)
        else:
            return False
        if stack and (stack[-1] in ("code", "pre") or name == "blockquote"):
            return False
        stack.append(name)
    return not stack


_BROKEN_LINES = [
    "начало <b>без конца",
    "лишний </b> закрывающий",
    "<b>a <i>b</b> c</i>",
    "**a `b** c`",
    "`a **b` c**",
    "**a x **b**",
    "<code>x <b>y</b> z</code>",
    "<pre><code>x</code></pre>",
    '<b class="x">a</b>',
    '<pre class="lang">a</pre>',
    '<tg-spoiler class="x">a</tg-spoiler>',
    "<a>без адреса</a>",
    '<a href="">пустой</a>',
    '<a href="example.com">без схемы</a>',
    '<a href="#x">якорь</a>',
    "<a href='https://x.example'>одинарные кавычки</a>",
    '<a href="https://x.example">внешняя <a href="https://y.example">внутренняя</a></a>',
    "<b x<y>",
    "<B>верхний регистр</B>",
    "</a> в начале",
    "текст & знак < и > отдельно",
    "[ссылка](https://x.example) и <b>незакрытый",
]


@pytest.mark.parametrize("line", _BROKEN_LINES)
def test_every_line_comes_out_in_markup_telegram_accepts(line):
    result = _inline_format(line)
    assert _telegram_accepts(result), result


@pytest.mark.parametrize("bad", ["<b>x", "x</b>", "<b><i>x</b></i>", "<code><b>x</b></code>", '<a href="x">y</a>', "a & b"])
def test_the_checker_itself_refuses_broken_markup(bad):
    assert not _telegram_accepts(bad)


def test_unclosed_tag_becomes_visible_text():
    assert _inline_format("начало <b>без конца") == "начало &lt;b&gt;без конца"


def test_stray_closing_tag_becomes_visible_text():
    assert _inline_format("лишний </b> закрывающий") == "лишний &lt;/b&gt; закрывающий"


def test_crossing_tags_keep_the_inner_pair():
    assert _inline_format("<b>a <i>b</b> c</i>") == "&lt;b&gt;a <i>b&lt;/b&gt; c</i>"


def test_bold_markers_around_a_code_span_do_not_cross_it():
    assert _inline_format("**a `b` c**") == "<b>a <code>b</code> c</b>"
    assert _inline_format("**a `b** c`") == "**a <code>b** c</code>"


def test_bold_markers_inside_a_code_span_stay_literal():
    assert _inline_format("`a **b` c**") == "<code>a **b</code> c**"


def test_tag_inside_code_is_shown_as_text():
    assert _inline_format("<code>x <b>y</b> z</code>") == "<code>x &lt;b&gt;y&lt;/b&gt; z</code>"


@pytest.mark.parametrize("tag", ["b", "pre", "tg-spoiler"])
def test_tag_with_attributes_is_shown_as_text(tag):
    assert _inline_format(f'<{tag} class="x">a</{tag}>') == f"&lt;{tag} class=&quot;x&quot;&gt;a&lt;/{tag}&gt;"


@pytest.mark.parametrize("line", [
    "<a>подпись</a>",
    '<a href="">подпись</a>',
    '<a href="example.com">подпись</a>',
    '<a href="#x">подпись</a>',
    "<a href='https://x.example'>подпись</a>",
])
def test_link_without_a_web_address_keeps_only_its_label(line):
    assert _inline_format(line) == "подпись"


def test_link_with_a_web_address_is_kept_with_its_address_escaped():
    result = _inline_format('<a href="https://ok.example/x?a=1&b=2">x</a>')
    assert result == '<a href="https://ok.example/x?a=1&amp;b=2">x</a>'


def test_link_inside_a_link_keeps_the_outer_one():
    result = _inline_format('<a href="https://x.example">внешняя <a href="https://y.example">внутренняя</a></a>')
    assert result == '<a href="https://x.example">внешняя внутренняя</a>'


def test_same_tag_nested_in_itself_is_closed_in_order():
    line = "<b>жирный <b>вложенный</b> текст</b>"
    assert _inline_format(line) == line


def test_tag_name_case_is_normalised():
    assert _inline_format("<B>жирный</B>") == "<b>жирный</b>"


def test_whole_plan_with_a_tag_opened_on_one_line_and_closed_on_another_is_accepted():
    plan = "# План\n<b>начало\nконец</b>\n<details>\n<summary><b>Раздел</b></summary>\n- пункт **важно**\n</details>\n"
    result = format_strategy_content(plan)
    assert _telegram_accepts(result), result
    assert "<b>важно</b>" in result


def test_balance_html_leaves_accepted_markup_unchanged():
    text = '<i>пометка &amp; «x»</i>\n\n<b>План</b>\n<a href="https://ok.example">ссылка</a> <code>код</code>'
    assert balance_html(text) == text


def test_html_to_plain_drops_tags_and_decodes_entities():
    assert html_to_plain('<b>a &lt;b&gt;</b> &amp; <a href="https://x.example">c</a>') == "a <b> & c"


@pytest.mark.parametrize("part, plain", [
    ('текст <a href="https://lo', "текст "),
    ("текст &am", "текст "),
    ('tps://x.example">подпись</a> дальше', "подпись дальше"),
])
def test_html_to_plain_drops_a_tag_or_entity_cut_at_a_part_edge(part, plain):
    assert html_to_plain(part) == plain


def test_more_than_ten_saved_tags_are_restored_in_place():
    line = " ".join(f"<b>{n}</b>" for n in range(12)) + " `код` **жирный**"
    expected = " ".join(f"<b>{n}</b>" for n in range(12)) + " <code>код</code> <b>жирный</b>"
    assert _inline_format(line) == expected


# ─── Quotes: "> text" lines become one Telegram quote (WP-262 F4, 06.12: ">" was shown even on empty lines) ───


def test_quote_lines_become_one_telegram_quote_without_markers_or_blank_lines():
    plan = "# План\n> Пул согласован `01.12`.\n>\n> **Ограничитель:** не больше 15 РП.\nдальше текст\n"
    result = format_strategy_content(plan)
    assert result == (
        "<b>План</b>\n"
        "<blockquote>Пул согласован <code>01.12</code>.\n<b>Ограничитель:</b> не больше 15 РП.</blockquote>\n"
        "дальше текст"
    )
    assert _telegram_accepts(result), result


def test_quote_of_only_empty_lines_disappears():
    assert format_strategy_content("до\n>\n> \nпосле") == "до\nпосле"


def test_quote_marker_may_be_indented_and_without_a_space():
    assert format_strategy_content("  >текст") == "<blockquote>текст</blockquote>"


def test_nested_quote_markers_are_flattened_into_the_same_quote():
    assert format_strategy_content("> первая\n>> вложенная\n> > третья") == (
        "<blockquote>первая\nвложенная\nтретья</blockquote>"
    )


def test_greater_than_inside_a_line_is_not_a_quote():
    assert format_strategy_content("a > b") == "a &gt; b"


def test_quote_with_a_link_and_an_unclosed_tag_is_accepted():
    result = format_strategy_content("> [сайт](https://x.example) и <b>незакрытый")
    assert result == '<blockquote><a href="https://x.example">сайт</a> и &lt;b&gt;незакрытый</blockquote>'


def test_quote_inside_another_tag_is_shown_as_text():
    assert balance_html("<b><blockquote>x</blockquote></b>") == "<b>&lt;blockquote&gt;x&lt;/blockquote&gt;</b>"


def test_raw_blockquote_typed_in_a_plan_is_shown_as_text():
    assert _inline_format("<blockquote>x</blockquote>") == "&lt;blockquote&gt;x&lt;/blockquote&gt;"


def test_entity_parse_error_is_recognised_by_telegram_description():
    assert is_entity_parse_error("Bad Request: can't parse entities: Can't find end tag corresponding to start tag b")
    assert not is_entity_parse_error("Bad Request: message is too long")
