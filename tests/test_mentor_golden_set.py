"""WP-498 Ф19 — эталонный набор Наставника и машинная проверка служебной строки."""

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from engines.shared import mentor_trace
from engines.shared.mentor_trace import (
    ALLOWED_STEP_KINDS,
    BASES,
    STEP_KINDS,
    V_MALFORMED,
    V_NO_TRACE,
    V_UNKNOWN_BASIS,
    check_trace,
    extract_trace,
    format_trace_section,
    process_mentor_answer,
)
from engines.shared.question_handler import format_date_info

GOLDEN = yaml.safe_load(
    (Path(__file__).parent / "golden" / "mentor_diagnosis.yaml").read_text(encoding="utf-8")
)["cases"]

REQUIRED_FIELDS = {
    "id", "title", "input", "access_state", "basis_expected", "allowed_branches",
    "expected_signs", "error_criterion", "observation",
}
OBSERVATIONS = {"recorded", "clock", "pending_f21_6"}


def _cases(observation):
    return [c for c in GOLDEN if c["observation"] == observation]


def _violations(text):
    clean, trace, violations = extract_trace(text)
    if trace is None:
        return violations
    return check_trace(trace, clean)


def test_golden_set_has_seven_cases_with_required_fields():
    assert len(GOLDEN) == 7
    assert len({c["id"] for c in GOLDEN}) == 7
    for case in GOLDEN:
        assert REQUIRED_FIELDS <= set(case), case["id"]
        assert case["observation"] in OBSERVATIONS, case["id"]


def test_branches_and_expected_basis_come_from_the_module_list():
    for case in GOLDEN:
        assert set(case["allowed_branches"]) <= set(BASES), case["id"]
        if case["basis_expected"] != "pending_wp521":
            assert case["basis_expected"] in case["allowed_branches"], case["id"]


def test_pending_cases_wait_for_the_f21_6_interface():
    assert [c["id"] for c in _cases("pending_f21_6")] == [
        "concept_link_named", "role_and_performer_mixed", "no_consent_external", "transfer_after_review",
    ]


@pytest.mark.parametrize(
    "case,answer",
    [(c, a) for c in _cases("recorded") for a in c["recorded_answers"]],
    ids=lambda v: v.get("label", v.get("id")) if isinstance(v, dict) else str(v),
)
def test_recorded_answer_gets_expected_violations(case, answer):
    assert sorted(_violations(answer["text"])) == sorted(answer["expect_violations"])


def test_each_recorded_case_has_a_clean_and_a_failing_answer():
    for case in _cases("recorded"):
        outcomes = [bool(a["expect_violations"]) for a in case["recorded_answers"]]
        assert False in outcomes and True in outcomes, case["id"]


@pytest.mark.parametrize("point", _cases("clock")[0]["clock_points"], ids=lambda p: p["label"])
def test_date_line_follows_participant_zone(point):
    now = datetime.fromisoformat(point["now_utc"])
    assert format_date_info(now, ZoneInfo(point["zone"])) == "\n" + point["expect"]


def test_same_moment_gives_same_date_line():
    now = datetime.fromisoformat("2026-12-13T20:59:59+00:00")
    assert format_date_info(now) == format_date_info(now)


def test_trace_line_is_removed_even_when_malformed():
    clean, trace, violations = extract_trace("Ответ.\n**MENTOR_TRACE: basis=stuck; step=x**")
    assert clean == "Ответ."
    assert trace is None
    assert violations == [V_MALFORMED]


def test_missing_trace_is_reported():
    assert extract_trace("Просто ответ.") == ("Просто ответ.", None, [V_NO_TRACE])


def test_unknown_basis_is_reported():
    text = "Сделай шаг.\nMENTOR_TRACE: basis=guess; step_kind=micro_step; step=Сделай шаг.; uncertain=0"
    assert _violations(text) == [V_UNKNOWN_BASIS]


def test_process_removes_trace_and_logs_codes_without_text(caplog):
    text = "Открой /progress.\nMENTOR_TRACE: basis=stuck; step_kind=micro_step; step=Открой /progress.; uncertain=0"
    with caplog.at_level("INFO", logger=mentor_trace.logger.name):
        shown = process_mentor_answer(text, user_chat_id=42)
    assert shown == "Открой /progress."
    record = caplog.records[-1].getMessage()
    assert "basis=stuck" in record and "violations=none" in record
    assert "/progress" not in record


def test_prompt_section_lists_every_basis_and_step_kind():
    section = format_trace_section()
    for code in list(BASES) + list(STEP_KINDS):
        assert code in section
    assert set(ALLOWED_STEP_KINDS) == set(BASES)
    assert all(kinds <= set(STEP_KINDS) for kinds in ALLOWED_STEP_KINDS.values())


GOOD_FIELDS = "basis=stuck; step_kind=micro_step; step=Открой /progress.; uncertain=0"


@pytest.mark.parametrize("line", [
    f"Открой /progress. MENTOR_TRACE: {GOOD_FIELDS}",
    f"Открой /progress.\n**MENTOR_TRACE**: {GOOD_FIELDS}",
    f"Открой /progress.\nmentor_trace: {GOOD_FIELDS}",
    f"Открой /progress.\n1. MENTOR_TRACE: {GOOD_FIELDS}",
    f"Открой /progress.\nMENTOR_TRACE {GOOD_FIELDS}",
    f"Открой /progress.\nMENTOR_TRACE - {GOOD_FIELDS}",
    f"Открой /progress.\nMENTOR\\_TRACE: {GOOD_FIELDS}",
])
def test_nonstandard_trace_never_reaches_participant(line):
    clean, trace, violations = extract_trace(line)
    assert "trace" not in clean.lower()
    assert clean.startswith("Открой /progress.")
    assert trace is None and violations == [V_MALFORMED]


@pytest.mark.parametrize("body", [
    "basis=stuck; step_kind=micro_step; step=а; б; uncertain=0",
    "basis=stuck; basis=motivation; step_kind=micro_step; step=а; uncertain=0",
    "basis=stuck; step_kind=micro_step; step=а; uncertain=yes",
])
def test_strict_parse_rejects_semicolon_duplicate_and_bad_flag(body):
    assert extract_trace(f"а\nMENTOR_TRACE: {body}")[1:] == (None, [V_MALFORMED])


def test_trace_in_code_block_leaves_no_empty_fence():
    clean, trace, _ = extract_trace(f"Открой /progress.\n```\nMENTOR_TRACE: {GOOD_FIELDS}\n```")
    assert clean == "Открой /progress."
    assert trace is not None


def test_log_carries_only_known_codes(caplog):
    text = "Шаг.\nMENTOR_TRACE: basis=отчёт для Ивана; step_kind=позвонить Ивану; step=Шаг.; uncertain=0"
    with caplog.at_level("INFO", logger=mentor_trace.logger.name):
        process_mentor_answer(text, user_chat_id=42)
    record = caplog.records[-1].getMessage()
    assert "basis=other" in record and "step_kind=other" in record
    assert "Иван" not in record and "user=42 " not in record


def test_strip_service_lines_removes_both_markers():
    text = f"Ответ про АрхГейт.\nCONCEPT_NAMED: AR.003\nMENTOR_TRACE: {GOOD_FIELDS}"
    assert mentor_trace.strip_service_lines(text) == "Ответ про АрхГейт."


async def test_saved_answer_has_no_service_lines_but_caller_still_gets_them():
    """Критическая находка ревью 09.12: строка не должна попасть в журнал вопросов и ответов."""
    from unittest.mock import AsyncMock, patch

    from engines.shared import question_handler as qh

    model_answer = f"Открой /progress.\nMENTOR_TRACE: {GOOD_FIELDS}"
    save = AsyncMock(return_value=None)

    async def fake_assemble(**kwargs):
        return {}

    with patch("engines.shared.context_pipeline.assemble_context", new=fake_assemble), \
         patch.object(qh.gateway_mcp, "knowledge_search", AsyncMock(return_value=[])), \
         patch.object(qh.claude, "generate_with_tools", AsyncMock(return_value=model_answer)), \
         patch.object(qh, "save_qa", save), \
         patch.object(qh, "log_event", AsyncMock(return_value=None)):
        answer, _ = await qh.handle_question_with_tools(
            question="застрял", intern={"chat_id": 424242, "language": "ru"}, tier=3,
        )

    assert save.await_args.kwargs["answer"] == "Открой /progress."
    assert "MENTOR_TRACE" in answer  # консультация снимает и проверяет строку сама
