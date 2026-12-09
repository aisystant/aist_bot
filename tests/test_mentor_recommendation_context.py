"""WP-498 Ф19: контекст выбора метода для Наставника (инструмент шлюза recommendation_context).

Проверяется клиент шлюза (исходы), блок промпта по причине выбора (подслучаи эталона
week_boundary), устойчивость к null у старых записей и выключенный по умолчанию флаг.
"""

import importlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000000:AAFakeTokenForTests")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-fake-test-key")
os.environ.setdefault("DATABASE_URL", "[REDACTED-DATABASE-URL]localhost:5432/fake")
os.environ.setdefault("DEVELOPER_CHAT_ID", "123456")

gw = importlib.import_module("clients.gateway_mcp")
from engines.shared import mentor_recommendation_context as mrc  # noqa: E402
from engines.shared.mentor_trace import check_trace, extract_trace  # noqa: E402

USER = 424242
_GOLDEN = yaml.safe_load(Path(REPO_ROOT, "tests/golden/mentor_diagnosis.yaml").read_text(encoding="utf-8"))
_SUBCASES = next(c for c in _GOLDEN["cases"] if c["id"] == "week_boundary")["subcases"]


def _payload(reason="first_eligible", outcome="recommendation", **selection):
    sel = {"outcome": outcome, "recommendation_ref": "r-1", "method_code": "PD.METHOD.999",
           "selection_reason": reason, "selection_path": "catalog", "flags": ["mastery_unknown"]}
    sel.update(selection)
    return {"tool_version": 1, "history_state": "last_issued", "flags": [],
            "now": {"computed_at": "2026-12-09T08:00:00Z",
                    "week": {"iso_year": 2026, "iso_week": 50, "week_start": "2026-12-07",
                             "local_date": "2026-12-09", "timezone": "Europe/Moscow"}},
            "last_selection": sel}


def _text(payload):
    return {"content": [{"type": "text", "text": json.dumps(payload)}]}


async def _read(result, error_code="ok"):
    client = gw.GatewayMCPClient("https://gw.test/mcp")

    async def fake_call(tool_name, arguments, telegram_user_id=None, timeout=None, best_effort=False, bearer=None):
        assert tool_name == "recommendation_context" and arguments == {} and telegram_user_id == USER
        assert best_effort is True
        gw._last_call_error.set(error_code)
        return result

    with patch.object(client, "_call", fake_call):
        return await client.recommendation_context(USER)


# ---- клиент шлюза


async def test_payload_comes_back_as_is():
    payload = _payload()
    assert await _read(_text(payload)) == (gw.RC_OK, payload)


async def test_no_pass_is_no_access():
    assert await _read(None, "token_expired") == (gw.RC_NO_ACCESS, {})


async def test_gateway_down_is_unavailable():
    assert await _read(None, "timeout") == (gw.RC_UNAVAILABLE, {})


async def test_tool_missing_on_gateway_is_unavailable():
    result = {"isError": True, "content": [{"type": "text", "text": "Unknown tool: recommendation_context"}]}
    assert await _read(result) == (gw.RC_UNAVAILABLE, {})


async def test_refusal_reason_goes_to_the_log_not_the_time_zone_message(caplog):
    result = {"isError": True, "content": [{"type": "text", "text": "Tool not found: recommendation_context"}]}
    with caplog.at_level("WARNING"):
        assert await _read(result) == (gw.RC_UNAVAILABLE, {})
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "recommendation_context isError" in text and "Tool not found" in text
    assert "time zone" not in text


async def test_subscription_refusal_is_no_access():
    result = {"isError": True, "content": [{"type": "text", "text": "Для этой функции требуется активная подписка"}]}
    assert await _read(result) == (gw.RC_NO_ACCESS, {})


async def test_answer_without_history_state_is_unavailable():
    assert await _read(_text({"now": {}})) == (gw.RC_UNAVAILABLE, {})


# ---- блок промпта по подслучаям эталона


@pytest.mark.parametrize("sub", _SUBCASES, ids=lambda s: s["selection_reason"])
def test_every_subcase_reason_gives_its_own_rule(sub):
    section = mrc.build_context_section(_payload(sub["selection_reason"]))
    assert mrc._REASON_RULES[sub["selection_reason"]] in section
    assert "2026-W50" in section
    # коды методов и идентификаторы записей модели не передаются
    assert "PD.METHOD" not in section and "r-1" not in section


def test_first_eligible_points_to_start_point_and_repeat_to_flagged_stuck():
    assert "start_point" in mrc.build_context_section(_payload("first_eligible"))
    repeat = mrc.build_context_section(_payload("repeat_not_mastered"))
    assert "basis=stuck" in repeat and "uncertain=1" in repeat


def test_skipped_recent_does_not_fix_the_basis_and_hides_the_reason():
    section = mrc.build_context_section(_payload("skipped_recent_issuance"))
    assert "определяй его по вопросу" in section and "не называй" in section


def test_repeat_rule_makes_flagged_stuck_answer_pass_the_checks():
    answer = ("Похоже, прошлый метод пока не лёг. Какой шаг сегодня получился хуже всего?\n"
              "MENTOR_TRACE: basis=stuck; step_kind=clarify; "
              "step=Какой шаг сегодня получился хуже всего?; uncertain=1")
    clean, trace, form = extract_trace(answer)
    assert form == [] and check_trace(trace, clean) == []


# ---- старые записи, отказы, мусор


def test_old_record_with_null_reason_and_week_gives_no_section():
    payload = _payload(reason=None, selection_path=None)
    payload["now"]["week"] = None
    assert mrc.build_context_section(payload) == ""


def test_old_record_still_gives_week_when_week_is_known():
    section = mrc.build_context_section(_payload(reason=None))
    assert "2026-W50" in section and "КОНТЕКСТ ВЫБОРА" in section


def test_refusal_says_no_method_was_issued():
    payload = _payload(reason=None, outcome="refused", reason_code="all_recently_issued")
    assert "не выдан" in mrc.build_context_section(payload)


@pytest.mark.parametrize("payload", [None, {}, {"history_state": "none", "last_selection": None},
                                     {"last_selection": "x"}])
def test_unusable_payload_gives_empty_section(payload):
    assert mrc.build_context_section(payload) == ""


def test_unknown_reason_gives_no_rule():
    section = mrc.build_context_section(_payload("unknown_reason"))
    assert "unknown_reason" not in section and "start_point" not in section


# ---- флаг и сбои


async def test_flag_is_off_by_default_and_gateway_is_not_called():
    assert mrc.MENTOR_RECOMMENDATION_CONTEXT_ENABLED is False
    with patch.object(mrc.gateway_mcp, "recommendation_context", AsyncMock()) as read:
        assert await mrc.fetch_context_section(USER) == ""
    read.assert_not_awaited()


async def test_enabled_flag_reads_the_tool_and_builds_the_section():
    read = AsyncMock(return_value=(gw.RC_OK, _payload()))
    with patch.object(mrc, "MENTOR_RECOMMENDATION_CONTEXT_ENABLED", True), \
         patch.object(mrc.gateway_mcp, "is_connected", return_value=True), \
         patch.object(mrc.gateway_mcp, "recommendation_context", read):
        section = await mrc.fetch_context_section(USER)
    assert "start_point" in section
    assert read.await_args.kwargs["timeout"] == mrc.CONTEXT_TIMEOUT_S


@pytest.mark.parametrize("read", [AsyncMock(return_value=(gw.RC_UNAVAILABLE, {})),
                                  AsyncMock(side_effect=RuntimeError("boom"))])
async def test_failure_gives_empty_section_and_no_exception(read):
    with patch.object(mrc, "MENTOR_RECOMMENDATION_CONTEXT_ENABLED", True), \
         patch.object(mrc.gateway_mcp, "is_connected", return_value=True), \
         patch.object(mrc.gateway_mcp, "recommendation_context", read):
        assert await mrc.fetch_context_section(USER) == ""


async def test_not_signed_in_person_is_not_read():
    with patch.object(mrc, "MENTOR_RECOMMENDATION_CONTEXT_ENABLED", True), \
         patch.object(mrc.gateway_mcp, "is_connected", return_value=False), \
         patch.object(mrc.gateway_mcp, "recommendation_context", AsyncMock()) as read:
        assert await mrc.fetch_context_section(USER) == ""
    read.assert_not_awaited()
