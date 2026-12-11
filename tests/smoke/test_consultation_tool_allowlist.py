"""The consultation must execute only tools advertised for the request."""

from unittest.mock import AsyncMock, Mock

import pytest

from engines.shared import consultation_tools, context_pipeline, question_handler


@pytest.mark.asyncio
async def test_consultation_executes_only_offered_tools(monkeypatch):
    offered = {"name": "search_knowledge"}
    read_input = {"query": "Планирование"}
    execute = AsyncMock(return_value="Найден материал")
    audit = Mock()
    monkeypatch.setattr(consultation_tools, "get_tools_for_tier", lambda _: [offered])
    monkeypatch.setattr(consultation_tools, "execute_tool", execute)
    monkeypatch.setattr(context_pipeline, "assemble_context", AsyncMock(return_value={}))
    monkeypatch.setattr(question_handler.gateway_mcp, "knowledge_search", AsyncMock(return_value=[]))
    monkeypatch.setattr(question_handler, "_fire_and_forget_audit", audit)

    async def generate_with_tools(*, tools, tool_executor, **_):
        assert tools == [offered]
        for name in ("unlisted_reader", "unlisted_action"):
            refusal = await tool_executor(name, {})
            assert "Инструмент недоступен" in refusal
        execute.assert_not_awaited()
        audit.assert_not_called()
        assert await tool_executor("search_knowledge", read_input) == "Найден материал"
        return "Ответ консультации"

    monkeypatch.setattr(question_handler.claude, "generate_with_tools", generate_with_tools)

    answer, sources = await question_handler.handle_question_with_tools(
        "Как составить план?", {}, role_prompt_override="Консультация"
    )

    assert answer == "Ответ консультации"
    assert sources == []
    execute.assert_awaited_once_with("search_knowledge", read_input, None)
    audit.assert_called_once()
