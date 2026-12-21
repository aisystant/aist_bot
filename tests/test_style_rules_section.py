"""WP-560: communication style rules for participants come from the gateway.

Every tier and role prompt has a {style_section} slot; the collector asks the gateway
for the "communication_style" level once per TTL and keeps the last good copy when
the gateway fails.

Run: python3 -m pytest -q tests/test_style_rules_section.py (no aiogram needed).
"""

import asyncio
import importlib.util
import logging
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parent.parent
PROMPTS = [
    "t1_expert.md",
    "t2_mentor.md",
    "t3_cothinker.md",
    "mentor.md",
    "navigator.md",
    "diagnostician.md",
]


@pytest.fixture
def pipeline(monkeypatch):
    gateway = types.SimpleNamespace(get_instructions=AsyncMock())
    config = types.ModuleType("config")
    config.get_logger = logging.getLogger
    clients = types.ModuleType("clients")
    gateway_module = types.ModuleType("clients.gateway_mcp")
    gateway_module.gateway_mcp = gateway
    for name, module in (
        ("config", config),
        ("clients", clients),
        ("clients.gateway_mcp", gateway_module),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    spec = importlib.util.spec_from_file_location(
        "context_pipeline_under_test",
        ROOT / "engines" / "shared" / "context_pipeline.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, gateway


def collect(module):
    return asyncio.run(module.collect_style_rules(intern={}, lang="ru"))


@pytest.mark.parametrize("name", PROMPTS)
def test_every_prompt_has_style_slot(name):
    assert "{style_section}" in (ROOT / "config" / "prompts" / name).read_text(
        encoding="utf-8"
    )


def test_rules_are_fetched_once_per_ttl(pipeline):
    module, gateway = pipeline
    gateway.get_instructions.return_value = "1. **Rule.**"
    assert collect(module) == ("style_section", "\n\nПРАВИЛА ОБЩЕНИЯ:\n1. **Rule.**")
    assert collect(module)[1].endswith("1. **Rule.**")
    gateway.get_instructions.assert_awaited_once_with(
        level="communication_style", best_effort=True
    )


def test_last_copy_survives_gateway_failure_after_ttl(pipeline, monkeypatch):
    module, gateway = pipeline
    gateway.get_instructions.return_value = "1. **Rule.**"
    collect(module)
    monkeypatch.setitem(module._style_rules, "fetched_at", -module.STYLE_RULES_TTL_S)
    gateway.get_instructions.side_effect = RuntimeError("gateway down")
    assert collect(module)[1].endswith("1. **Rule.**")
    assert gateway.get_instructions.await_count == 2


def test_no_copy_and_no_gateway_gives_empty_section(pipeline):
    module, gateway = pipeline
    gateway.get_instructions.return_value = None
    assert collect(module) == ("style_section", "")


def test_full_instructions_from_an_old_gateway_are_not_used(pipeline):
    module, gateway = pipeline
    gateway.get_instructions.return_value = "x" * (module.STYLE_RULES_MAX_CHARS + 1)
    assert collect(module) == ("style_section", "")


def test_failed_attempt_pauses_further_calls(pipeline, monkeypatch):
    module, gateway = pipeline
    gateway.get_instructions.return_value = None
    collect(module)
    collect(module)
    assert gateway.get_instructions.await_count == 1
    monkeypatch.setitem(module._style_rules, "failed_at", -module.STYLE_RULES_RETRY_S)
    gateway.get_instructions.return_value = "1. **Rule.**"
    assert collect(module)[1].endswith("1. **Rule.**")
    assert gateway.get_instructions.await_count == 2
