"""Screens and keyboards of the concept trainer /trainer (WP-629).

Pure functions: a task or a result from the platform in, text and button rows out. The bot keeps
no trainer data of its own; the platform's journal is the only record. The only thing the bot
holds between taps is the half-made answer (FSM data), so a tap on an old message can be refused.

Callback data (at most 64 bytes): `trn:<action>[:<arg>]:<key>`, where <key> is the first
KEY_LEN characters of the attempt key — a tap from an older task or attempt is told apart by it.
"""

from __future__ import annotations

from typing import Optional

KEY_LEN = 6
TELEGRAM_LIMIT = 3900  # below the 4096 limit of a message

_RESULT_HEAD = {
    "right": "✅ Верно.",
    "dont_know": "Разбор — это пробел, не ошибка.",
}


def key_of(attempt_key: str) -> str:
    return attempt_key[:KEY_LEN]


def callback(action: str, key: str, arg: Optional[int] = None) -> str:
    return f"trn:{action}:{arg}:{key}" if arg is not None else f"trn:{action}:{key}"


def parse_callback(data: str) -> Optional[tuple[str, Optional[int], str]]:
    """(action, arg, key) of a trainer callback, or None when it is not one."""
    parts = data.split(":")
    if parts[0] != "trn" or len(parts) not in (3, 4):
        return None
    if len(parts) == 4:
        return (parts[1], int(parts[2]), parts[3]) if parts[2].lstrip("-").isdigit() else None
    return parts[1], None, parts[2]


def _clip(text: str, limit: int = TELEGRAM_LIMIT) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _heading(task: dict) -> str:
    return f"Тренажёр понятий — {', '.join(task.get('concepts') or [])}"


def task_text(task: dict, state: dict) -> str:
    """Task screen. `state` holds the half-made answer: selected (choice) or assigned (classify)."""
    lines = [_heading(task), "", task["prompt"], ""]
    if task.get("items") is not None:
        assigned = state.get("assigned") or []
        for item in task["items"]:
            mark = f" → {assigned[item['index']]}" if item["index"] < len(assigned) else ""
            lines.append(f"{item['index'] + 1}. {item['text']}{mark}")
        if len(assigned) < len(task["items"]):
            current = task["items"][len(assigned)]
            lines += ["", f"К какому типу относится «{current['text']}»? ({len(assigned) + 1} из {len(task['items'])})"]
    else:
        selected = set(state.get("selected") or [])
        for option in task.get("options") or []:
            mark = "✅ " if option["index"] in selected else ""
            lines.append(f"{option['index'] + 1}. {mark}{option['text']}")
        lines += ["", "Отметьте номера и нажмите «Готово»."]
    if state.get("note"):
        lines += ["", state["note"]]
    return _clip("\n".join(lines))


def task_buttons(task: dict, state: dict, key: str) -> list[list[tuple[str, str]]]:
    """Rows of (label, callback data)."""
    rows: list[list[tuple[str, str]]] = []
    if task.get("items") is not None:
        assigned = state.get("assigned") or []
        if len(assigned) < len(task["items"]):
            rows += [[(category, callback("c", key, index))] for index, category in enumerate(task["categories"])]
    else:
        selected = set(state.get("selected") or [])
        numbers = [(("✅ " if option["index"] in selected else "") + str(option["index"] + 1),
                    callback("o", key, option["index"])) for option in task.get("options") or []]
        rows += [numbers[i:i + 4] for i in range(0, len(numbers), 4)]
        if selected:
            rows.append([("Готово", callback("ok", key))])
    rows.append([("Не знаю", callback("dk", key))])
    return rows


def concept_lines(concepts: list[dict]) -> str:
    return "\n".join(f"• {entry['concept']} — {entry['words']}" for entry in concepts)


def review_text(task: dict, result: dict) -> str:
    """Review after a right answer or «не знаю»: every option or item with its explanation."""
    review = result.get("review") or {}
    lines = [_RESULT_HEAD.get(result["result"], ""), "", _heading(task), task["prompt"], ""]
    for option in review.get("options") or []:
        sign = "✓" if option["correct"] else "✗"
        chosen = " (ваш выбор)" if option["chosen"] else ""
        lines.append(f"{sign} {option['text']}{chosen}\n   {option['explanation']}")
    for item in review.get("items") or []:
        chosen = item["chosen"]
        mark = "" if chosen is None else (" ✓" if chosen == item["expected"] else f" ✗ (вы: {chosen})")
        lines.append(f"• {item['text']} → {item['expected']}{mark}\n   {item['explanation']}")
    if result.get("concepts"):
        lines += ["", concept_lines(result["concepts"])]
    return _clip("\n".join(line for line in lines if line is not None))


def wrong_note(mistakes: int) -> str:
    return (f"Пока неверно: ошибок {mistakes}. Решение не показываю — попробуйте ещё раз "
            "или нажмите «Не знаю», тогда будет разбор.")


def map_text(answer: dict) -> str:
    concepts = answer.get("concepts") or []
    if not concepts:
        return "Карта понятий пока пуста: банк заданий не загружен."
    return _clip("Моя карта понятий\n\n" + "\n".join(
        f"• {entry['concept']} — {entry['words']}" + (f" (попыток: {entry['attempts']})" if entry["attempts"] else "")
        for entry in concepts))


def after_review_buttons(key: str) -> list[list[tuple[str, str]]]:
    return [[("Следующее задание", callback("next", key))], [("Моя карта понятий", callback("map", key))]]


_NO_PASS = frozenset({"not_authorized", "token_expired", "no_subscription"})


def failure_text(last_call_error: str) -> str:
    """What to tell the person when the platform did not answer."""
    if last_call_error in _NO_PASS:
        return "Тренажёру нужен вход в аккаунт МИМ. Подключите его командой /connect и вернитесь сюда."
    return "Тренажёр сейчас недоступен. Попробуйте чуть позже."
