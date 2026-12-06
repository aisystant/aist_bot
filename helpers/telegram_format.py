"""
Форматирование Markdown-контента из GitHub для Telegram.

Telegram не поддерживает Markdown-таблицы.
Этот модуль конвертирует стратегические файлы
(DayPlan, WeekPlan, итоги недели) в читаемый HTML.
"""

import html
import re
from typing import Optional

# [label](target) and [label](<target with spaces>) as written in the plans.
# A picture ![label](target) is handled like a link; the target may hold one level of
# balanced parentheses (https://host/wiki/Name_(topic)).
_MD_LINK = re.compile(r"!?\[([^\[\]\n]+)\]\((<[^<>\n]*>|[^()\s]*(?:\([^()\s]*\)[^()\s]*)*)\)")
_CODE_SPAN = re.compile(r"(`[^`\n]+`)")
_WEB_URL = re.compile(r"^https?://[^\s<>\"]+$")
_MD_BOLD = re.compile(r"\*\*(.+?)\*\*")

# Telegram HTML: every "<" outside a tag is escaped by the formatter, so any "<...>" left in its
# output is a tag. Only these forms are accepted as they are; <a> needs a quoted web address.
_ANY_TAG = re.compile(r"<[^<>]*>")
_BARE_OPEN = re.compile(r"<(b|i|u|s|code|pre|tg-spoiler|blockquote)>", re.IGNORECASE)
_CLOSE = re.compile(r"</(b|i|u|s|code|pre|tg-spoiler|blockquote|a)>", re.IGNORECASE)
_ANCHOR_OPEN = re.compile(r'<a\s+href="([^"]*)"\s*>', re.IGNORECASE)
_ANY_ANCHOR = re.compile(r"</?a(?:\s[^<>]*)?>", re.IGNORECASE)
_NO_NESTING_INSIDE = frozenset({"code", "pre"})
_QUOTE_LINE = re.compile(r"^ {0,3}(?:> ?)+")  # a Markdown quote line; nested ">>" is flattened
_CUT_HEAD = re.compile(r"\A[^<>]*>")  # the rest of a tag cut at the start of a part
_CUT_TAIL = re.compile(r"(<[^<>]*|&[#\w]*)\Z")  # a tag or an entity cut at the end of a part
_ENTITY_PARSE_ERROR = "can't parse entities"


def format_strategy_content(content: str) -> str:
    """Форматирует Markdown-файл стратега для Telegram (HTML).

    - Парсит YAML frontmatter → иконку типа документа
    - Конвертирует таблицы → списки с иконками статусов
    - Heading → <b>bold</b>
    - **bold** → <b>bold</b>
    - `code` → <code>code</code>
    - Убирает --- разделители
    """
    lines = content.split("\n")
    result = []
    in_frontmatter = False
    frontmatter_seen = False
    doc_type = None

    i = 0
    while i < len(lines):
        line = lines[i]

        # --- Frontmatter ---
        if line.strip() == "---":
            if not frontmatter_seen and not result:
                in_frontmatter = True
                frontmatter_seen = True
                i += 1
                continue
            elif in_frontmatter:
                in_frontmatter = False
                # Добавляем иконку типа
                if doc_type:
                    icon = _type_icon(doc_type)
                    if icon:
                        result.append(icon)
                i += 1
                continue
            else:
                # Обычный --- разделитель
                i += 1
                continue

        if in_frontmatter:
            # Извлекаем тип документа
            if line.startswith("type:"):
                doc_type = line.split(":", 1)[1].strip()
            i += 1
            continue

        # --- <details>/<summary> — Telegram не поддерживает, рендерим плоско ---
        stripped = line.strip()
        if re.match(r'^</?details[\s>]', stripped, re.IGNORECASE) or stripped.lower() == '</details>':
            i += 1
            continue

        summary_match = re.match(r'^<summary>(.*?)</summary>\s*$', stripped, re.IGNORECASE | re.DOTALL)
        if summary_match:
            inner = _inline_format(summary_match.group(1))
            result.append(f"\n<b>{inner}</b>")
            i += 1
            continue

        # --- Цитата: "> текст" подряд → одна <blockquote>, пустые строки цитаты не показываются ---
        if _QUOTE_LINE.match(line):
            quote_lines = []
            while i < len(lines) and _QUOTE_LINE.match(lines[i]):
                quote_lines.append(_QUOTE_LINE.sub("", lines[i], count=1))
                i += 1
            formatted = _format_quote(quote_lines)
            if formatted:
                result.append(formatted)
            continue

        # --- Таблица ---
        if line.startswith("|"):
            table_lines = []
            while i < len(lines) and lines[i].startswith("|"):
                table_lines.append(lines[i])
                i += 1
            formatted = _format_table(table_lines)
            if formatted:
                result.append(formatted)
            continue

        # --- Headings ---
        if line.startswith("### "):
            text = _inline_format(line[4:])
            result.append(f"\n<b>{text}</b>")
            i += 1
            continue
        if line.startswith("## "):
            text = _inline_format(line[3:])
            result.append(f"\n<b>{text}</b>")
            i += 1
            continue
        if line.startswith("# "):
            text = _inline_format(line[2:])
            result.append(f"<b>{text}</b>")
            i += 1
            continue

        # --- Обычные строки ---
        result.append(_inline_format(line))
        i += 1

    return "\n".join(result).strip()


def _format_quote(quote_lines: list[str]) -> str:
    """Markdown quote lines (without the "> ") as one Telegram quote; empty lines are dropped,
    so the quote has no blank line inside and is never cut into two messages there."""
    body = [_inline_format(line) for line in quote_lines if line.strip()]
    return f"<blockquote>{chr(10).join(body)}</blockquote>" if body else ""


def _type_icon(doc_type: str) -> Optional[str]:
    """Иконка по типу документа из frontmatter."""
    icons = {
        "daily-plan": "📋",
        "week-plan": "📅",
        "week-report": "📊",
        "session-prep": "🎯",
    }
    return icons.get(doc_type)


def _web_url(target: str) -> Optional[str]:
    """The link target when it is a web address, else None: a file path from the person's
    repository (inbox/WP-1/WP-1.md, ../inbox/notes.md, an anchor) cannot be opened from Telegram."""
    target = target.strip()
    if target.startswith("<") and target.endswith(">"):
        target = target[1:-1].strip()
    return target if _WEB_URL.match(target) else None


def _md_links_to_html(text: str) -> str:
    """[label](web address) -> <a href="..">label</a>; any other target -> just the label.
    The label stays raw: the caller escapes it together with the rest of the text.
    `code` spans are left alone: Telegram refuses entities nested inside <code>."""
    def replace(match: re.Match) -> str:
        url = _web_url(match.group(2))
        if url is None:
            return match.group(1)
        return f'<a href="{html.escape(url, quote=True)}">{match.group(1)}</a>'
    parts = _CODE_SPAN.split(text)  # odd items are the `code` spans
    return "".join(part if i % 2 else _MD_LINK.sub(replace, part) for i, part in enumerate(parts))


def _cell_html(text: str) -> str:
    """A table cell as Telegram HTML: plain text, links kept only for web addresses."""
    text = text.replace("*", "")
    parts, pos = [], 0
    for match in _MD_LINK.finditer(text):
        parts.append(html.escape(text[pos:match.start()]))
        label = html.escape(match.group(1))
        url = _web_url(match.group(2))
        parts.append(f'<a href="{html.escape(url, quote=True)}">{label}</a>' if url else label)
        pos = match.end()
    parts.append(html.escape(text[pos:]))
    return "".join(parts)


def _inline_format(text: str) -> str:
    """Конвертирует inline Markdown → HTML.

    Если строка содержит HTML-теги (например <details>, <summary>, <b>)
    — защищаем их placeholder'ами ДО html.escape(), восстанавливаем после.
    Это предотвращает двойной escape: &lt;details&gt; вместо <details>.
    Результат проходит balance_html: каждая строка сама по себе приемлема для Telegram.
    """
    _PH = "\x00PH"
    placeholders: list[str] = []

    text = _md_links_to_html(text)

    def _save_html_tag(match: re.Match) -> str:
        idx = len(placeholders)
        placeholders.append(match.group(0))
        return f"{_PH}{idx}{_PH}"

    # Защищаем HTML-теги допустимые в Telegram + структурные (<details>, <summary>)
    # Telegram HTML: <b>, <i>, <u>, <s>, <code>, <pre>, <a>, <tg-spoiler>
    # <details>, <summary> НЕ поддерживаются Telegram — обрабатываются выше в format_strategy_content()
    text = re.sub(
        r"</?(?:b|i|u|s|code|pre|a|tg-spoiler)(?:\s[^<>]*)?>",
        _save_html_tag,
        text,
        flags=re.IGNORECASE,
    )

    # Экранируем HTML в оставшемся тексте
    text = html.escape(text)

    # `code` → <code>code</code> first, hidden behind a placeholder, then **bold** → <b>bold</b>:
    # "**a `b` c**" nests properly, "**a `b** c`" cannot produce crossing <b>/<code> tags.
    def _save_code_span(match: re.Match) -> str:
        placeholders.append(f"<code>{match.group(1)[1:-1]}</code>")
        return f"{_PH}{len(placeholders) - 1}{_PH}"

    text = _CODE_SPAN.sub(_save_code_span, text)
    text = _MD_BOLD.sub(r"<b>\1</b>", text)

    # Восстанавливаем HTML-теги; code spans were saved last and may hold earlier placeholders
    for i, tag in reversed(list(enumerate(placeholders))):
        text = text.replace(f"{_PH}{i}{_PH}", tag)

    return balance_html(text)


def balance_html(text: str) -> str:
    """Keep only the tags Telegram accepts, each closed in the right order.

    Telegram refuses the whole message on an unclosed, stray or crossing tag, a tag nested in
    <code>/<pre>, a tag with attributes or a link without a web address. Such a tag becomes
    visible text (&lt;b&gt;); a broken <a> is dropped and its label stays. Text between tags
    must already be escaped.
    """
    out: list[str] = []
    stack: list[tuple[str, int]] = []  # open tag name, its index in out
    pos = 0
    for match in _ANY_TAG.finditer(text):
        out.append(text[pos:match.start()])
        pos = match.end()
        tag = match.group(0)
        top = stack[-1][0] if stack else None
        name, opening = _accepted_tag(tag)
        if name is None or (opening and _cannot_open(name, top, stack)):
            out.append(_refused_tag(tag))
        elif opening:
            stack.append((name, len(out)))
            out.append(opening)
        elif name == top:
            stack.pop()
            out.append(f"</{name}>")
        else:
            out.append(_refused_tag(tag))
    out.append(text[pos:])
    for name, index in stack:  # opened, never closed
        out[index] = _refused_tag(out[index])
    return "".join(out)


def _accepted_tag(tag: str) -> tuple[Optional[str], Optional[str]]:
    """(name, normalised opening tag) for an accepted opening tag, (name, None) for an accepted
    closing tag, (None, None) for anything Telegram would refuse."""
    match = _BARE_OPEN.fullmatch(tag)
    if match:
        name = match.group(1).lower()
        return name, f"<{name}>"
    match = _ANCHOR_OPEN.fullmatch(tag)
    if match:
        url = html.unescape(match.group(1)).strip()
        if _WEB_URL.match(url):
            return "a", f'<a href="{html.escape(url, quote=True)}">'
        return None, None
    match = _CLOSE.fullmatch(tag)
    if match:
        return match.group(1).lower(), None
    return None, None


def _cannot_open(name: str, top: Optional[str], stack: list[tuple[str, int]]) -> bool:
    """Nesting Telegram refuses: anything in code/pre, a link in a link, a quote inside any tag."""
    if top in _NO_NESTING_INSIDE or (name == "blockquote" and stack):
        return True
    return name == "a" and any(open_name == "a" for open_name, _ in stack)


def _refused_tag(tag: str) -> str:
    """A link tag is dropped (its label stays), any other tag is shown as text."""
    return "" if _ANY_ANCHOR.fullmatch(tag) else html.escape(tag)


def html_to_plain(text: str) -> str:
    """Telegram HTML as plain text: tags removed, entities decoded.

    Expects formatter output, where every literal '<', '>' and '&' is already escaped: on raw
    text a literal "<b>" would be dropped as a tag. A part cut from a long line may start or
    end inside a tag or an entity; those fragments are dropped too."""
    text = _CUT_TAIL.sub("", _CUT_HEAD.sub("", text))
    return html.unescape(_ANY_TAG.sub("", text))


def is_entity_parse_error(description: str) -> bool:
    """True when Telegram refused a message because it could not parse its markup."""
    return _ENTITY_PARSE_ERROR in description.lower()


def _format_table(table_lines: list[str]) -> str:
    """Конвертирует Markdown-таблицу в список.

    Распознаёт таблицы РП (с колонками #, РП, Бюджет, ..., Статус)
    и другие таблицы (общий формат).
    """
    if len(table_lines) < 3:
        # Слишком маленькая таблица — пропускаем
        return ""

    # Парсим заголовок
    header_cells = _parse_row(table_lines[0])
    if not header_cells:
        return ""

    # Пропускаем разделитель (строка с ---)
    data_start = 1
    if len(table_lines) > 1 and re.match(r"^\|[\s\-:|]+\|$", table_lines[1]):
        data_start = 2

    # Определяем тип таблицы
    header_lower = [h.lower().strip() for h in header_cells]

    is_rp_table = "#" in header_lower and any(
        kw in " ".join(header_lower) for kw in ["рп", "задача", "статус"]
    )

    rows = []
    for line in table_lines[data_start:]:
        cells = _parse_row(line)
        if cells:
            rows.append(cells)

    if is_rp_table:
        return _format_rp_table(header_cells, rows)
    else:
        return _format_generic_table(header_cells, rows)


def _parse_row(line: str) -> list[str]:
    """Парсит строку таблицы в список ячеек."""
    if not line.startswith("|"):
        return []
    cells = line.split("|")
    # Убираем пустые элементы от начального и конечного |
    cells = [c.strip() for c in cells[1:-1] if c.strip() != ""]
    # Если все ячейки пустые после strip — пропускаем
    if not cells:
        return []
    return cells


def _status_icon(status: str) -> str:
    """Иконка статуса РП."""
    s = status.lower().replace("*", "")
    if "done" in s or "✅" in s:
        return "✅"
    if "in_progress" in s or "in progress" in s or "inprogress" in s or "🔄" in s:
        return "🔄"
    if "pending" in s or "⬜" in s:
        return "⬜"
    return "·"


def _format_rp_table(header: list[str], rows: list[list[str]]) -> str:
    """Форматирует таблицу РП в список."""
    # Находим индексы нужных колонок
    h_lower = [h.lower().strip() for h in header]

    idx_num = _find_col(h_lower, ["#", "№"])
    idx_rp = _find_col(h_lower, ["рп", "задача", "название"])
    idx_budget = _find_col(h_lower, ["бюджет", "время"])
    idx_status = _find_col(h_lower, ["статус", "status"])
    idx_priority = _find_col(h_lower, ["приоритет", "priority"])

    lines = []
    for cells in rows:
        num = html.escape(_get_cell(cells, idx_num, "").replace("*", ""))
        rp = _cell_html(_get_cell(cells, idx_rp, ""))
        budget = html.escape(_get_cell(cells, idx_budget, ""))
        status = _get_cell(cells, idx_status, "")
        priority = _get_cell(cells, idx_priority, "")

        icon = _status_icon(status)

        parts = [f"{icon} #{num} {rp}"]
        if budget:
            parts.append(f"({budget})")
        # Добавляем приоритет если есть красный дедлайн
        if priority and "🔴" in priority:
            parts.append("🔴")

        lines.append(" ".join(parts))

    return "\n".join(lines)


def _format_generic_table(header: list[str], rows: list[list[str]]) -> str:
    """Форматирует обычную таблицу как список."""
    lines = []
    for cells in rows:
        # Берём первые 2-3 значимых ячейки
        # Cells are plain text for Telegram HTML: a "<inbox/...>" link target must not become a tag,
        # and a link to a file in the person's repository is shown as its label only.
        clean_cells = [_cell_html(c) for c in cells if c.strip()]
        if clean_cells:
            lines.append("· " + " — ".join(clean_cells[:3]))
    return "\n".join(lines)


def _find_col(headers: list[str], keywords: list[str]) -> int:
    """Находит индекс колонки по ключевым словам."""
    for i, h in enumerate(headers):
        for kw in keywords:
            if kw in h:
                return i
    return -1


def _get_cell(cells: list[str], idx: int, default: str = "") -> str:
    """Безопасно получает ячейку по индексу."""
    if 0 <= idx < len(cells):
        return cells[idx].strip()
    return default
