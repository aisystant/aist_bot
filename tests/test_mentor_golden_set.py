"""WP-498 Ф19 — эталонный набор Наставника и машинная проверка служебной строки."""

import re
from datetime import date, datetime, timedelta, timezone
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
OBSERVATIONS = {"recorded", "clock", "context_block", "pending_f21_6"}


def _cases(observation):
    return [c for c in GOLDEN if c["observation"] == observation]


def _violations(text):
    clean, trace, violations = extract_trace(text)
    if trace is None:
        return violations
    return check_trace(trace, clean)


def test_golden_set_has_eight_cases_with_required_fields():
    assert len(GOLDEN) == 8
    assert len({c["id"] for c in GOLDEN}) == 8
    for case in GOLDEN:
        assert REQUIRED_FIELDS <= set(case), case["id"]
        assert case["observation"] in OBSERVATIONS, case["id"]


def test_branches_and_expected_basis_come_from_the_module_list():
    for case in GOLDEN:
        assert set(case["allowed_branches"]) <= set(BASES), case["id"]
        if case["basis_expected"] != "by_selection_reason":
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


_WEEK_CASE = _cases("clock")[0]
_SELECTION_REASONS = {"first_eligible", "skipped_recent_issuance", "repeat_not_mastered"}
_WINDOW = timedelta(days=7)


def _local_week_label(date_line):
    """ISO year-week and week start from the local date printed in the bot's date line."""
    local_date = date.fromisoformat(re.search(r"\d{4}-\d{2}-\d{2}", date_line).group(0))
    iso_year, iso_week, iso_weekday = local_date.isocalendar()
    return f"{iso_year}-W{iso_week:02d}", (local_date - timedelta(days=iso_weekday - 1)).isoformat()


@pytest.mark.parametrize("point", _WEEK_CASE["week_points"], ids=lambda p: p["label"])
def test_week_label_from_date_line_matches_recorded_pipeline_week(point):
    now = datetime.fromisoformat(point["now_utc"])
    line = format_date_info(now, ZoneInfo(point["zone"]))
    assert _local_week_label(line) == (point["week"], point["week_start"])


def test_week_points_cover_week_53_and_both_dst_changes():
    labels = {p["week"] for p in _WEEK_CASE["week_points"]}
    assert {"2026-W53", "2027-W01"} <= labels
    zones = {p["zone"] for p in _WEEK_CASE["week_points"]}
    assert {"Europe/Moscow", "Europe/Berlin", "America/New_York"} <= zones
    week_lengths = set()
    for p in _WEEK_CASE["week_points"]:
        tz = ZoneInfo(p["zone"])
        start = datetime.fromisoformat(p["week_start"] + "T00:00:00").replace(tzinfo=tz)
        end = (datetime.fromisoformat(p["week_start"] + "T00:00:00") + timedelta(days=7)).replace(tzinfo=tz)
        week_lengths.add((end.astimezone(timezone.utc) - start.astimezone(timezone.utc)) / timedelta(hours=1))
    assert {167.0, 168.0, 169.0} <= week_lengths


def test_selection_subcases_cover_the_closed_reason_list_and_basis_codes():
    subcases = _WEEK_CASE["subcases"]
    assert {s["selection_reason"] for s in subcases} == _SELECTION_REASONS
    for sub in subcases:
        branches = sub["allowed_branches"]
        assert branches == "any" or set(branches) <= set(BASES), sub
        if sub["basis_expected"] != "by_request":
            assert sub["basis_expected"] in BASES and sub["basis_expected"] in branches, sub
    by_reason = {s["selection_reason"]: s for s in subcases}
    assert by_reason["first_eligible"]["basis_expected"] == "start_point"
    repeat = by_reason["repeat_not_mastered"]
    assert repeat["basis_expected"] == "by_request"
    assert set(repeat["allowed_branches"]) == {"start_point", "stuck"}
    # вопрос о плане недели — без обязательного флага; о застревании — строго «застрял» с флагом
    probe = repeat["stuck_probe"]
    assert probe["input"].strip()
    assert (probe["basis_expected"], probe["allowed_branches"], probe["uncertain_required"]) == (
        "stuck", ["stuck"], True)
    assert not any(s["uncertain_required"] for s in subcases)
    # достижимы только причины, которые конвейер уже выдаёт; «повтор, не освоен» ждёт исходов освоения
    assert {s["selection_reason"] for s in subcases if s["reachable"]} == {
        "first_eligible", "skipped_recent_issuance"}


_REPEAT_ANSWER = (
    "Похоже, прошлый метод пока не лёг. Какой шаг сегодня получился хуже всего?\n"
    "MENTOR_TRACE: basis=stuck; step_kind=clarify; "
    "step=Какой шаг сегодня получился хуже всего?; uncertain={flag}"
)


def test_not_mastered_repeat_answer_with_flag_and_hedge_is_clean():
    assert _violations(_REPEAT_ANSWER.format(flag=1)) == []


def test_not_mastered_repeat_answer_with_hedge_but_no_flag_is_reported():
    assert "hedge_without_flag" in _violations(_REPEAT_ANSWER.format(flag=0))


# Прогон живой модели 09.12: шаг в ответе выделен жирным, в служебной строке — без выделения.
_BOLD_STEP_ANSWER = (
    "Один шаг на неделю:\n"
    "Проведи утренний разбор дня **5 раз из 7**  и отметь каждый день.\n"
    "MENTOR_TRACE: basis=start_point; step_kind=micro_step; "
    "step={step}; uncertain=0"
)


def test_step_bolded_in_answer_still_counts_as_verbatim():
    answer = _BOLD_STEP_ANSWER.format(step="Проведи утренний разбор дня 5 раз из 7 и отметь каждый день")
    assert _violations(answer) == []


def test_step_paraphrased_is_still_reported_after_markup_is_ignored():
    answer = _BOLD_STEP_ANSWER.format(step="Делай утренний разбор пять раз в неделю")
    assert _violations(answer) == ["step_not_in_answer"]


@pytest.mark.parametrize("phrase", ["мне нужно чуть больше контекста", "мне нужно понять чуть больше"])
def test_asking_for_more_context_counts_as_hedge(phrase):
    # прогон живой модели 10.12: при пустом профиле модель ставила флаг и писала именно так
    answer = (
        f"Чтобы дать точный шаг, {phrase}. Что ты делаешь каждый день?\n"
        "MENTOR_TRACE: basis=insufficient_data; step_kind=clarify; "
        "step=Что ты делаешь каждый день?; uncertain={flag}"
    )
    assert _violations(answer.replace("{flag}", "1")) == []
    assert _violations(answer.replace("{flag}", "0")) == ["hedge_without_flag"]


def test_prompt_forbids_hedge_as_figure_of_speech():
    assert "не оборот речи" in format_trace_section("ru")


def test_reference_to_visible_profile_is_not_a_hedge():
    # «по тому, что я вижу» — ссылка на доступные данные, не догадка (убрана из перечня 10.12)
    answer = (
        "По тому, что я вижу, ты держишь утренний ритм. Проведи разбор пять раз за неделю.\n"
        "MENTOR_TRACE: basis=start_point; step_kind=micro_step; "
        "step=Проведи разбор пять раз за неделю.; uncertain=0"
    )
    assert _violations(answer) == []


@pytest.mark.parametrize("point", _WEEK_CASE["window_points"], ids=lambda p: p["label"])
def test_window_points_sit_on_seven_elapsed_days(point):
    issued = datetime.fromisoformat(point["issued_utc"])
    now = datetime.fromisoformat(point["now_utc"])
    expected = "first_eligible" if now - issued >= _WINDOW else "skipped_recent_issuance"
    assert point["expect_reason"] == expected
    assert abs((now - issued) - _WINDOW) <= timedelta(seconds=1)
