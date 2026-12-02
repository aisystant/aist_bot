"""WP-262 wave 0: «my WPs» on the old consultation path reads the platform, not GitHub.

Covers clients.gateway_mcp.GatewayMCPClient.personal_wp_list (outcome classification),
engines.shared.question_handler.wp_registry_prompt (one distinct prompt block per outcome)
and the question path end to end (no github_strategy read, the block reaches the model).
"""

import asyncio
import importlib
import json
import os
import sys
from unittest.mock import AsyncMock, patch

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000000:AAFakeTokenForTests")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-fake-test-key")
os.environ.setdefault("DATABASE_URL", "postgresql://fake:fake@localhost:5432/fake")
os.environ.setdefault("DEVELOPER_CHAT_ID", "123456")

# the module, not the `gateway_mcp` client instance that the clients package re-exports
gw = importlib.import_module("clients.gateway_mcp")
from engines.shared import question_handler as qh  # noqa: E402

USER = 424242
ROWS = [
    {"wp": 560, "status": "in_progress", "priority": "P1", "title": "Браузерная версия IWE"},
    {"wp": 568, "status": "pending", "priority": "P3", "title": "Центр уведомлений"},
]


def _text_result(payload, **extra):
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return {"content": [{"type": "text", "text": text}], **extra}


async def _wp_list(result, error_code="ok"):
    """Run personal_wp_list against a fake _call that returns `result` and sets `error_code`."""
    client = gw.GatewayMCPClient("https://gw.test/mcp")

    async def fake_call(tool_name, arguments, telegram_user_id=None, timeout=None, best_effort=False, bearer=None):
        assert tool_name == "personal_wp_list" and telegram_user_id == USER
        assert best_effort is True and timeout == 5
        gw._last_call_error.set(error_code)
        return result

    with patch.object(client, "_call", fake_call):
        return await client.personal_wp_list(USER)


# ---- outcome of the platform tool


async def test_rows_are_returned_as_they_came():
    payload = {"source": "DS-my-strategy", "total_matching": 2, "returned": 2, "rows": ROWS}
    assert await _wp_list(_text_result(payload)) == (gw.WP_LIST_OK, ROWS)


async def test_an_empty_registry_is_ok_with_no_rows():
    assert await _wp_list(_text_result({"rows": []})) == (gw.WP_LIST_OK, [])


@pytest.mark.parametrize("code", ["not_authorized", "token_expired", "no_subscription"])
async def test_no_usable_pass_is_no_access(code):
    assert await _wp_list(None, code) == (gw.WP_LIST_NO_ACCESS, [])


@pytest.mark.parametrize("code", ["timeout", "http_error", "circuit_open", "rate_limited", "rpc_error"])
async def test_a_gateway_failure_is_unavailable(code):
    assert await _wp_list(None, code) == (gw.WP_LIST_UNAVAILABLE, [])


@pytest.mark.parametrize(
    "result, outcome",
    [
        (_text_result("Pass rejected", isError=True, error_code="auth"), gw.WP_LIST_NO_ACCESS),
        (_text_result({"error": "not_found", "message": "нет"}, isError=True, error_code="not_found"),
         gw.WP_LIST_NOT_FOUND),
        # the gateway may drop error_code; the JSON body still says what happened
        (_text_result({"error": "not_found", "message": "нет"}, isError=True), gw.WP_LIST_NOT_FOUND),
        (_text_result({"error": "source_ambiguous", "sources": ["a", "b"]}, isError=True, error_code="validation"),
         gw.WP_LIST_AMBIGUOUS),
        (_text_result("Backend error: 502", isError=True), gw.WP_LIST_UNAVAILABLE),
        (_text_result("not json at all"), gw.WP_LIST_UNAVAILABLE),
        (_text_result({"rows": "broken"}), gw.WP_LIST_UNAVAILABLE),
    ],
)
async def test_tool_errors_and_odd_answers_are_classified(result, outcome):
    assert await _wp_list(result) == (outcome, [])


# Refusal texts of gateway-mcp main, verbatim (src/team-free.ts subscriptionRequiredText,
# src/tool-tiers.ts makeTierError): HTTP 200 + isError, plain text, no error_code.
GATEWAY_SUBSCRIPTION_REQUIRED = (
    "⚠️ Для использования этой функции IWE требуется активная подписка «Инженерия интеллекта».\n\n"
    "Бесплатно доступно:\n"
    "- поиск по базе знаний платформы (knowledge_search, knowledge_get_document, knowledge_list_sources);\n"
    "- файлы командного репозитория, на который у вас есть права в GitHub: чтение, запись и подключение "
    "источника вида «владелец/репозиторий» (personal_get_document, personal_list_path, personal_write, "
    "personal_connect_source) после github_connect.\n\n"
    "Для поиска по смыслу, личных источников, Цифрового Двойника и других функций — оформите подписку: "
    "https://example.test/subscribe\n\n"
    "Если подписка уже оформлена — обратитесь в поддержку (Telegram @support)."
)
GATEWAY_TIER_REFUSAL = (
    "⚠️ Функция «personal_wp_list» недоступна на твоём тире (T1). Требуется тир T3 или выше.\n\n"
    "Инструменты Hermes-агента доступны на тирах T3 (чтение) и T4 (полный доступ)."
)


@pytest.mark.parametrize("text", [GATEWAY_SUBSCRIPTION_REQUIRED, GATEWAY_TIER_REFUSAL])
async def test_gateway_subscription_and_tier_refusals_are_no_access(text):
    assert await _wp_list(_text_result(text, isError=True)) == (gw.WP_LIST_NO_ACCESS, [])


async def test_a_refusal_text_without_is_error_is_not_classified_as_refusal():
    # only isError results are refusals; a successful answer with such words is just malformed
    assert await _wp_list(_text_result(GATEWAY_TIER_REFUSAL)) == (gw.WP_LIST_UNAVAILABLE, [])


# ---- prompt block per outcome


def test_each_outcome_gives_a_distinct_prompt_marker():
    blocks = {
        "rows": qh.wp_registry_prompt(gw.WP_LIST_OK, ROWS),
        "empty": qh.wp_registry_prompt(gw.WP_LIST_OK, []),
        "no_access": qh.wp_registry_prompt(gw.WP_LIST_NO_ACCESS, []),
        "not_found": qh.wp_registry_prompt(gw.WP_LIST_NOT_FOUND, []),
        "ambiguous": qh.wp_registry_prompt(gw.WP_LIST_AMBIGUOUS, []),
        "unavailable": qh.wp_registry_prompt(gw.WP_LIST_UNAVAILABLE, []),
    }
    assert "РЕЕСТР РАБОЧИХ ПРОДУКТОВ" in blocks["rows"] and "РП560 (P1, 🔄): Браузерная версия IWE" in blocks["rows"]
    assert "<no_wp_data" not in blocks["rows"]
    assert "<wp_registry_empty/>" in blocks["empty"]
    assert '<no_wp_data reason="no_access"/>' in blocks["no_access"]
    assert "нет действующего доступа к платформе" in blocks["no_access"]
    assert "заново войти в платформу или проверить подписку" in blocks["no_access"]
    assert '<no_wp_data reason="ambiguous_source"/>' in blocks["ambiguous"] and "уточнить" in blocks["ambiguous"]
    assert '<no_wp_data reason="no_registry"/>' in blocks["not_found"]
    assert '<no_wp_data reason="temporarily_unavailable"/>' in blocks["unavailable"]
    assert "временно недоступен" in blocks["unavailable"]
    assert len(set(blocks.values())) == len(blocks)
    for name in ("empty", "no_access", "not_found", "ambiguous", "unavailable"):
        assert "ЗАПРЕЩЕНО: выдумывать РП" in blocks[name], name  # anti-hallucination kept


async def test_a_slow_platform_read_becomes_temporarily_unavailable():
    async def slow(*args, **kwargs):
        await asyncio.sleep(1)
        return gw.WP_LIST_OK, ROWS

    with patch.object(qh, "WP_REGISTRY_TIMEOUT_S", 0.01), patch.object(qh.gateway_mcp, "personal_wp_list", slow):
        block = await qh._wp_registry_prompt_for(USER)
    assert '<no_wp_data reason="temporarily_unavailable"/>' in block


# ---- the question path end to end


class StopHere(BaseException):
    """Ends handle_question_with_tools at the model call, past its `except Exception`."""


async def _system_prompt_for(question: str, wp_list: AsyncMock) -> str:
    seen = {}

    async def fake_assemble(**kwargs):
        return {}

    async def fake_generate(**kwargs):
        seen["system_prompt"] = kwargs["system_prompt"]
        raise StopHere()

    from clients.github_oauth import github_oauth
    from clients.github_strategy import github_strategy

    read_file, strategy_repo = AsyncMock(), AsyncMock(return_value="owner/DS-strategy")
    with patch("engines.shared.context_pipeline.assemble_context", new=fake_assemble), \
         patch.object(qh.gateway_mcp, "knowledge_search", AsyncMock(return_value=[])), \
         patch.object(qh.gateway_mcp, "personal_wp_list", wp_list), \
         patch.object(qh.claude, "generate_with_tools", fake_generate), \
         patch.object(github_strategy, "read_file", read_file), \
         patch.object(github_oauth, "get_strategy_repo", strategy_repo):
        with pytest.raises(StopHere):
            await qh.handle_question_with_tools(
                question=question, intern={"chat_id": USER, "language": "ru"}, tier=3,
            )
    read_file.assert_not_awaited()  # the bot's GitHub token reads nothing on this path
    strategy_repo.assert_not_awaited()
    return seen["system_prompt"]


async def test_my_wps_question_injects_the_platform_rows():
    wp_list = AsyncMock(return_value=(gw.WP_LIST_OK, ROWS))
    prompt = await _system_prompt_for("какие мои рп сейчас?", wp_list)
    wp_list.assert_awaited_once_with(USER, timeout=qh.WP_REGISTRY_TIMEOUT_S)
    assert "РП568 (P3, ⏳): Центр уведомлений" in prompt


async def test_my_wps_question_without_a_pass_says_no_access():
    prompt = await _system_prompt_for("покажи мой реестр", AsyncMock(return_value=(gw.WP_LIST_NO_ACCESS, [])))
    assert '<no_wp_data reason="no_access"/>' in prompt
    assert "РЕЕСТР РАБОЧИХ ПРОДУКТОВ ПОЛЬЗОВАТЕЛЯ" not in prompt


async def test_other_questions_do_not_read_the_registry():
    wp_list = AsyncMock()
    prompt = await _system_prompt_for("что такое системное мышление?", wp_list)
    wp_list.assert_not_awaited()
    assert "no_wp_data" not in prompt
