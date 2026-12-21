"""WP-560: the bot ontology block follows pack rule 8 and keeps the bot's own items.

System and state are defined as in the communication style base (rule 8); the
bot-specific items (work product, goal, function, role, problem, vocabulary) stay.
"""

import ast
from pathlib import Path

SETTINGS = Path(__file__).resolve().parent.parent / "config" / "settings.py"


def ontology_rules() -> str:
    tree = ast.parse(SETTINGS.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            getattr(target, "id", None) == "ONTOLOGY_RULES" for target in node.targets
        ):
            return node.value.value
    raise AssertionError("ONTOLOGY_RULES not found")


def test_system_and_state_follow_the_pack():
    rules = ontology_rules()
    assert "СИСТЕМА — это то, что физически существует и работает" in rules
    assert (
        "Состояние — система в данный момент с определённым набором значений характеристик"
        in rules
    )
    assert "СИСТЕМА — это вещь" not in rules
    assert "«инструкция проверяет»" in rules


def test_bot_items_stay():
    rules = ontology_rules()
    for item in (
        "2) РАБОЧИЙ ПРОДУКТ",
        "3) ЦЕЛЬ",
        "4) ФУНКЦИЯ ≠ ЭЛЕМЕНТ",
        "5) РОЛЬ ≠ ЧЕЛОВЕК",
        "6) ПРОБЛЕМА ≠ СИМПТОМ",
        "8) ЛЕКСИКА",
    ):
        assert item in rules, item
