"""WP-560: every role prompt caps a standard Telegram answer at 80 words.

The channel rule comes from the communication style base (Telegram: standard
answer up to 80 words). Role prompts used to say "one screen", so role answers
ran to ~150 words while the tier prompt said 80.
"""

from pathlib import Path

import pytest

PROMPTS = Path(__file__).resolve().parent.parent / "config" / "prompts"
ROLE_PROMPTS = ["mentor.md", "navigator.md", "diagnostician.md"]


@pytest.mark.parametrize("name", ROLE_PROMPTS)
def test_role_prompt_caps_answer_at_80_words(name):
    text = (PROMPTS / name).read_text(encoding="utf-8")
    assert "до 80 слов" in text
    assert "один экран" not in text
    assert "{format_rules}" in text


def test_telegram_format_rules_cap_answer_at_80_words():
    source = (
        Path(__file__).resolve().parent.parent
        / "engines"
        / "shared"
        / "question_handler.py"
    ).read_text(encoding="utf-8")
    block = source[
        source.index("_TG_FORMAT_RULES = (") : source.index(
            "system_prompt = fill_tier_prompt("
        )
    ]
    assert "до 80 слов" in block
