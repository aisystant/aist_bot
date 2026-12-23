"""Qualification instead of stage for «Работник» and above on every screen (WP-417 Ф8).

Stages 1..5 exist only inside «Ученик»; /progress got the rule in #430. These tests cover the
remaining screens: diagnostic profile, /twin, /me, «Мои данные», settings and the /diagnose result.
"""
import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

_PROJECT_ROOT = str(Path(__file__).resolve().parents[1])
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000000:AAFakeTokenForTests")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-fake-test-key")
os.environ.setdefault("KNOWLEDGE_MCP_URL", "https://fake-mcp.test/mcp")
os.environ.setdefault("USE_STATE_MACHINE", "false")

import pytest

from core.qualification import degree_from_profile, qualified_level

REFORMER = {"code": "L7", "level": "Реформатор", "numeric": 70, "source": "lms"}
STUDENT = {"level": "Ученик", "numeric": 20, "source": "lms"}
STAGE_5 = {"stage": 5}


def _profile(degree=None, lms_degree=None, stage=STAGE_5) -> dict:
    derived = {"3_4_qualification": stage} if stage else {}
    if degree is not None:
        derived["3_8_degree"] = degree
    collected = {"2_2_courses": {"qualification_level": lms_degree}} if lms_degree else {}
    return {"3_derived": derived, "2_collected": collected}


# ── core/qualification.py ──

@pytest.mark.parametrize("degree, expected", [
    (REFORMER, "Реформатор"),
    (dict(REFORMER, level="Работник", numeric=25), "Работник"),
    (dict(REFORMER, numeric="25"), "Реформатор"),         # numeric as text, as JSON may deliver it
    (STUDENT, None),
    (dict(REFORMER, numeric=24.9), None),
    (dict(REFORMER, numeric="inf"), None),
    (dict(REFORMER, numeric="nan"), None),
    (dict(REFORMER, numeric=None), None),
    (dict(REFORMER, level=""), None),
    (None, None),
    ("Реформатор", None),
])
def test_qualified_level_threshold(degree, expected):
    assert qualified_level(degree) == expected


def test_degree_from_profile_prefers_night_value_then_lms():
    assert degree_from_profile(_profile(degree=REFORMER, lms_degree=STUDENT)) == REFORMER
    # empty night value (new qualification before the night run): the LMS record
    assert degree_from_profile(_profile(degree={"level": ""}, lms_degree=REFORMER)) == REFORMER
    assert degree_from_profile({"_derived": {"3_8_degree": REFORMER}}) == REFORMER
    assert degree_from_profile(_profile()) is None
    assert degree_from_profile(None) is None


# ── /twin profile and /me dashboard ──

def test_twin_profile_hides_stage_for_reformer():
    from handlers.twin import _profile_text

    text = _profile_text(_profile(degree=REFORMER), "ru")

    assert "Реформатор" in text
    assert "Ступень" not in text and "(5/5)" not in text


def test_twin_profile_keeps_stage_for_student():
    from handlers.twin import _profile_text

    text = _profile_text(_profile(degree=STUDENT), "ru")

    assert "Проактивный (5/5)" in text


def test_me_dashboard_hides_stage_for_reformer_from_lms_record():
    from handlers.twin import _build_me_dashboard

    engagement = {"2_2_courses": {"qualification_level": REFORMER}, "_derived": {"3_4_qualification": STAGE_5}}
    text = _build_me_dashboard(engagement, {"name": "Иван"}, "ru")

    assert "Реформатор" in text
    assert "(5/5)" not in text


def test_me_dashboard_keeps_stage_for_student():
    from handlers.twin import _build_me_dashboard

    engagement = {"_derived": {"3_8_degree": STUDENT, "3_4_qualification": STAGE_5}}
    text = _build_me_dashboard(engagement, {"name": "Иван"}, "ru")

    assert "Проактивный (5/5)" in text


# ── «Мои данные» ──

async def _mydata_fields(monkeypatch, profile: dict, platform_stage: dict = None) -> dict:
    from clients.gateway_mcp import gateway_mcp
    from states.utilities.mydata import MyDataState

    monkeypatch.setattr(gateway_mcp, "is_connected", lambda chat_id: True)
    monkeypatch.setattr(gateway_mcp, "get_user_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(gateway_mcp, "get_my_stage", AsyncMock(return_value=platform_stage))
    return await MyDataState.__new__(MyDataState)._get_dt_profile(42)


async def test_mydata_has_no_stage_field_for_reformer(monkeypatch):
    fields = await _mydata_fields(monkeypatch, _profile(degree=REFORMER))

    assert fields["Степень квалификации"] == "Реформатор"
    assert "Ступень ученика" not in fields


async def test_mydata_keeps_stage_field_for_student(monkeypatch):
    fields = await _mydata_fields(monkeypatch, _profile(degree=STUDENT))

    assert fields["Ступень ученика"] == "Проактивный (5/5)"


# ── Settings → digital twin ──

async def _settings_text(monkeypatch, profile: dict, platform_stage: dict = None) -> str:
    from clients.gateway_mcp import gateway_mcp
    from states.common.settings import SettingsState

    monkeypatch.setattr(gateway_mcp, "is_connected", lambda chat_id: True)
    monkeypatch.setattr(gateway_mcp, "get_user_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(gateway_mcp, "get_my_stage", AsyncMock(return_value=platform_stage))
    callback = SimpleNamespace(message=SimpleNamespace(edit_text=AsyncMock()))
    await SettingsState.__new__(SettingsState)._handle_twin_connection({"chat_id": 42, "language": "ru"}, callback)
    return callback.message.edit_text.await_args.args[0]


async def test_settings_twin_hides_stage_for_reformer(monkeypatch):
    text = await _settings_text(monkeypatch, _profile(degree=REFORMER))

    assert "*Реформатор*" in text
    assert "📊" not in text


async def test_settings_twin_keeps_stage_for_student(monkeypatch):
    text = await _settings_text(monkeypatch, _profile(degree=STUDENT))

    assert "📊" in text and "*Проактивный (5/5)*" in text


# ── One order of stage sources on every screen (WP-417 Ф8, pilot 18.11.2026, option 1A) ──

_SELF_ASSESSMENT = {"stage": 3, "assessed_at": "2026-11-10T09:00:00+00:00", "valid_until": "2027-05-09T09:00:00+00:00"}


def _legacy_only(degree=STUDENT) -> dict:
    """Empty nightly stage, only the legacy profile field — the case where screens used to diverge."""
    return dict(_profile(degree=degree, stage=None), stage=4)


async def test_screens_fill_an_empty_nightly_stage_from_the_self_assessment(monkeypatch):
    monkeypatch.setattr("db.queries.cp_assessment.get_latest_cp_assessment", AsyncMock(return_value=_SELF_ASSESSMENT))
    monkeypatch.setattr("helpers.dual_write.resolve_ory_id_from_chat", AsyncMock(return_value="acc-1"))
    expected = "Систематический (3/5) — самооценка по диагностике от 10.11.2026"

    assert f"*{expected}*" in await _settings_text(monkeypatch, _legacy_only())
    assert (await _mydata_fields(monkeypatch, _legacy_only()))["Ступень ученика"] == expected


async def test_screens_never_show_the_legacy_stage_field(monkeypatch):
    monkeypatch.setattr("db.queries.cp_assessment.get_latest_cp_assessment", AsyncMock(return_value=None))
    monkeypatch.setattr("helpers.dual_write.resolve_ory_id_from_chat", AsyncMock(return_value="acc-1"))

    settings = await _settings_text(monkeypatch, _legacy_only())
    assert "Ступень Ученика" in settings and "*4*" not in settings
    assert "Ступень ученика" not in await _mydata_fields(monkeypatch, _legacy_only())


async def test_no_self_assessment_read_when_the_nightly_stage_exists(monkeypatch):
    read = AsyncMock(return_value=_SELF_ASSESSMENT)
    monkeypatch.setattr("db.queries.cp_assessment.get_latest_cp_assessment", read)

    await _settings_text(monkeypatch, _profile(degree=STUDENT))
    await _settings_text(monkeypatch, _profile(degree=REFORMER, stage=None))
    read.assert_not_awaited()


# ── Platform answer first (WP-602 Ф14.1, pilot 05.12.2026) ──

_PLATFORM_CALCULATED = {"status": "calculated", "stage": 4, "as_of": "2026-12-01T03:36:50Z",
                        "assigned_by": "automatic", "missing": [], "next_step": None}


async def test_screens_show_the_platform_stage_with_who_and_when(monkeypatch):
    read = AsyncMock(return_value=_SELF_ASSESSMENT)
    monkeypatch.setattr("db.queries.cp_assessment.get_latest_cp_assessment", read)
    expected = "Дисциплинированный (4/5) — присвоена расчётом 01.12.2026"

    assert f"*{expected}*" in await _settings_text(monkeypatch, _profile(degree=STUDENT), _PLATFORM_CALCULATED)
    fields = await _mydata_fields(monkeypatch, _profile(degree=STUDENT), _PLATFORM_CALCULATED)
    assert fields["Ступень ученика"] == expected
    read.assert_not_awaited()  # the platform answered: no direct self-assessment read


async def test_platform_unknown_hides_the_twin_stage(monkeypatch):
    unknown = {"status": "unknown", "stage": None, "as_of": None, "assigned_by": None,
               "missing": ["diagnostic"], "next_step": None}
    assert "Ступень ученика" not in await _mydata_fields(monkeypatch, _profile(degree=STUDENT), unknown)


# ── /progress → «Диагностический профиль» ──

_CP = {"stage": 5, "bottleneck_slot": "cp.wld", "recommended_stream": "РР", "cp_scores": {"cp.rhy": 4}}


async def _cp_profile_text(degree) -> str:
    from states.utilities.progress import ProgressState

    state = ProgressState.__new__(ProgressState)
    state._show_section = AsyncMock()
    await state._show_cp_profile(MagicMock(), {"cp_profile": _CP, "degree": degree}, "ru")
    return state._show_section.await_args.args[1]


async def test_cp_profile_shows_qualification_for_reformer():
    text = await _cp_profile_text(REFORMER)

    assert "🎓 Квалификация: <b>Реформатор</b>" in text
    assert "Ступень" not in text
    assert "Узкое место" in text and "Профиль по слотам" in text   # the rest of the diagnostic stays


async def test_cp_profile_reformer_programme_by_qualification_and_no_learner_gaps():
    text = await _cp_profile_text(REFORMER)

    assert "📚 Рекомендуется по квалификации: <b>программа «Исследовательское развитие» или «Просветительская программа»" in text
    assert "🎯 Роль Ученика: <b>пробелов нет</b>" in text
    assert "Рабочее развитие" not in text


async def test_cp_profile_qualified_with_learner_gap_shows_stage_to_add():
    from states.utilities.progress import ProgressState

    cp = {"stage": 2, "bottleneck_slot": "cp.rhy", "recommended_stream": "S2",
          "cp_scores": {"cp.rhy": 2, "cp.wld": 3}}
    state = ProgressState.__new__(ProgressState)
    state._show_section = AsyncMock()
    await state._show_cp_profile(MagicMock(), {"cp_profile": cp, "degree": REFORMER}, "ru")
    text = state._show_section.await_args.args[1]

    assert "🎯 Роль Ученика: <b>ступень 2 — " in text
    assert "📚 Рекомендуется также пройти: <b>S1 «Собранность»" in text


async def test_cp_profile_learner_stage_four_shows_both_options():
    from states.utilities.progress import ProgressState

    cp = {"stage": 4, "bottleneck_slot": "none", "recommended_stream": "S4", "cp_scores": {"cp.rhy": 4}}
    state = ProgressState.__new__(ProgressState)
    state._show_section = AsyncMock()
    await state._show_cp_profile(MagicMock(), {"cp_profile": cp, "degree": STUDENT}, "ru")
    text = state._show_section.await_args.args[1]

    assert "📚 Этап программы: <b>S3 «Системность»" in text
    assert "Можно и сразу перейти к программе «Рабочее развитие»." in text


async def test_cp_profile_keeps_stage_for_student_and_unknown():
    assert "🎯 Ступень: <b>5 — Проактивный</b>" in await _cp_profile_text(STUDENT)
    assert "🎯 Ступень: <b>5 — Проактивный</b>" in await _cp_profile_text(None)


# ── /diagnose result ──

_DIAG = {"stage": 5, "bottleneck_slot": None, "recommended_stream": "РР"}


def test_diagnose_result_shows_qualification_instead_of_stage():
    from handlers.diagnose import _format_result

    text = _format_result(_DIAG, None, "Реформатор")

    assert "🎓 Квалификация: <b>Реформатор</b>" in text
    assert "Ступень" not in text and "ступени" not in text


def test_diagnose_result_keeps_stage_without_qualification():
    from handlers.diagnose import _format_result

    assert "Ваша ступень: <b>5 «Проактивный»</b> — самооценка по диагностике" in _format_result(_DIAG, None)


# Pilot 15.11.2026 (WP-385 Ф18): the programme of a qualified person comes from the qualification;
# the learner-role result is a separate, additional recommendation.

# All fives with the attitude answer at 5: the stage-5 sign (LR.L5.REQ.07, WP-602 И-65).
_FIVES = {**{s: 5 for s in ("cp.rhy", "cp.wld", "cp.skl", "cp.int", "cp.agt")}, "cp.att": 5}


def _qualified(stage, bottleneck=None, stage5_candidate=False, qualification="Работник"):
    from handlers.diagnose import _format_result

    profile = {"stage": stage, "bottleneck_slot": bottleneck, "stage5_candidate": stage5_candidate}
    return _format_result(profile, None, qualification)


def test_reformer_with_all_fives_gets_research_programme_and_no_gaps():
    text = _qualified(4, "none", stage5_candidate=True, qualification="Реформатор")

    assert "Эта диагностика измеряет роль Ученика — умение развивать себя и свою ИИ-среду." in text
    assert "рекомендуется программа «Исследовательское развитие» или «Просветительская программа»" in text
    assert "пробелов не показала — дополнительно проходить ничего не нужно" in text
    assert "S3" not in text and "признаки пятой ступени" not in text


def test_worker_with_learner_gap_gets_work_programme_and_learner_stage():
    text = _qualified(2, "cp.rhy")

    assert "Для вашей квалификации рекомендуется программа «Рабочее развитие»." in text
    assert ("Однако диагностика по роли Ученика показала, что у вас ступень 2 «Практикующий», "
            "слабее всего — регулярность и ритм занятий. Поэтому вам рекомендуется также "
            "практикум программы «Личное развитие»: <b>S1 «Собранность» — от туриста к строителю</b>.") in text
    assert "Это самооценка" in text


def test_qualified_stage_four_may_take_s3_after_consultation():
    text = _qualified(4, "none", qualification="Мастер")

    assert "«Исследовательское развитие» или следующий круг «Рабочего развития»" in text
    assert "Можно также пройти практикум программы «Личное развитие»: <b>S3 «Системность»" in text
    assert "консультация в IWE или у наставника" in text


@pytest.mark.parametrize("name", ["Деятель (революционер)", "Революционер", "Общественный деятель"])
def test_top_degree_spellings_get_enlightenment_programme(name):
    assert "рекомендуется «Просветительская программа» (курса пока нет" in _qualified(5, "none", qualification=name)


def test_unknown_qualification_name_is_left_to_mentor():
    text = _qualified(3, "cp.int", qualification="Новая степень")

    assert "Программу для вашей квалификации подберёт наставник." in text
    assert "рекомендуется программа та" not in text


# WP-602 Ф17 (pilot 16.12.2026): the learner result follows the program's level card from the platform.
_CARD = {
    "source": {"repo": "MimEcoSys/Programs", "path": "personal-development/model", "commit": "c" * 40},
    "card": {
        "stage": 2, "name": "Практикующий", "who": "Держит внимание на развитии и делает что-то регулярно.",
        "stuck": [{"number": "2.1", "sign": "Продукты не закрываются", "hint": "Стоп-лист", "status": "готовится"},
                  {"number": "2.2", "sign": "План вытеснен", "hint": "Свой слот", "status": "готовится"}],
        "practicum": {"code": "S1", "name": "Собранность", "tagline": "t", "format": "f"},
    },
    "next": {"stage": 3, "name": "Систематический", "checklist": [], "required": [
        {"stage": 2, "name": "Слот держится", "kind": "рабочий продукт", "checked_by": ["x"], "evidence": "e"},
        {"stage": 3, "name": "Список рабочих продуктов <актуален>", "kind": "рабочий продукт",
         "checked_by": ["x"], "evidence": "e"},
    ]},
}


def test_learner_result_follows_the_level_card():
    from handlers.diagnose import SELF_ASSESSMENT_NOTE, _format_result

    text = _format_result({"stage": 2, "bottleneck_slot": "cp.rhy", "stage5_candidate": False}, None,
                          level_card=_CARD)

    assert "Ваша ступень: <b>2 «Практикующий»</b> — самооценка по диагностике" in text
    assert "Кто на этой ступени: Держит внимание" in text
    assert "Где чаще всего застревают (2.1): Продукты не закрываются\nПодсказка: Стоп-лист" in text
    assert "(2.2)" not in text                                   # only the first stuck point
    assert "Чтобы перейти" not in text                           # nothing about the next stage (pilot 19.12.2026)
    assert "Список рабочих продуктов" not in text and "Слот держится" not in text
    assert "практикум с наставником S1 «Собранность» — по желанию" in text
    assert text.rstrip().endswith(SELF_ASSESSMENT_NOTE)
    assert "этап" not in text and "Приоритет роста" not in text


def test_learner_result_without_card_shows_stage_and_weakest_slice():
    from handlers.diagnose import _format_result

    text = _format_result({"stage": 2, "bottleneck_slot": "cp.rhy", "stage5_candidate": False}, None)

    assert "Ваша ступень: <b>2 «Практикующий»</b>" in text
    assert "Слабее всего: регулярность и ритм занятий" in text
    assert "S1" not in text and "этап" not in text


def test_learner_role_has_no_gaps_and_stage5_signs():
    from db.queries.cp_assessment import learner_role_has_no_gaps, stage5_signs

    assert learner_role_has_no_gaps(5, None) and learner_role_has_no_gaps(4, _FIVES)
    assert not learner_role_has_no_gaps(4, {**_FIVES, "cp.agt": 4})
    assert not learner_role_has_no_gaps(4, {**_FIVES, "cp.att": 3})
    assert not learner_role_has_no_gaps(4, {k: v for k, v in _FIVES.items() if k != "cp.att"})
    assert not stage5_signs(4, {**_FIVES, "cp.att": 2})
    assert stage5_signs(4, _FIVES) and not stage5_signs(5, _FIVES) and not stage5_signs(4, None)


async def _fresh_screen(monkeypatch, existing, qualification):
    from datetime import datetime, timezone
    import handlers.diagnose as diag

    existing = {"assessed_at": datetime.now(timezone.utc).isoformat(), **existing}
    monkeypatch.setattr(diag, "get_latest_cp_assessment", AsyncMock(return_value=existing))
    monkeypatch.setattr(diag, "_qualification", AsyncMock(return_value=qualification))
    monkeypatch.setattr(diag, "_level_card", AsyncMock(return_value=None))
    monkeypatch.setattr("helpers.dual_write.resolve_ory_id_from_chat", AsyncMock(return_value="acc"))
    message = MagicMock()
    message.chat.id = 42
    message.answer = AsyncMock()
    message.bot.send_chat_action = AsyncMock()
    await diag.cmd_diagnose(message, MagicMock())
    return message.answer.await_args.args[0]


async def test_fresh_screen_stored_stage_five_learner_has_no_stage5_hint(monkeypatch):
    text = await _fresh_screen(monkeypatch, {"stage": 5, "bottleneck_slot": "none", "cp_scores": _FIVES}, None)

    assert "5 «Проактивный»" in text and "признаки пятой ступени" not in text


async def test_fresh_screen_qualified_all_fives_has_no_gaps(monkeypatch):
    text = await _fresh_screen(monkeypatch, {"stage": 4, "bottleneck_slot": "none", "cp_scores": _FIVES}, "Реформатор")

    assert "пробелов не показала" in text and "S3" not in text


async def test_diagnose_qualification_read_is_best_effort(monkeypatch):
    from clients.gateway_mcp import gateway_mcp
    from handlers.diagnose import _qualification

    monkeypatch.setattr(gateway_mcp, "is_connected", lambda chat_id: True)
    monkeypatch.setattr(gateway_mcp, "dt_read_degree", AsyncMock(return_value=REFORMER))
    assert await _qualification(42) == "Реформатор"

    monkeypatch.setattr(gateway_mcp, "dt_read_degree", AsyncMock(return_value=STUDENT))
    assert await _qualification(42) is None

    monkeypatch.setattr(gateway_mcp, "dt_read_degree", AsyncMock(side_effect=TimeoutError("down")))
    assert await _qualification(42) is None

    reads = AsyncMock(return_value=REFORMER)
    monkeypatch.setattr(gateway_mcp, "is_connected", lambda chat_id: False)
    monkeypatch.setattr(gateway_mcp, "dt_read_degree", reads)
    assert await _qualification(42) is None
    reads.assert_not_awaited()                     # not connected: no gateway call


# ── Slot summary: «Цель на ступени N» only inside «Ученик» ──

async def _slot_stage(monkeypatch, degree=None, lms_degree=None):
    import json
    from handlers import slot

    row = {"stage": "5",
           "degree": json.dumps(degree) if degree else None,
           "lms_degree": json.dumps(lms_degree) if lms_degree else None}
    conn = SimpleNamespace(fetchrow=AsyncMock(return_value=row))

    class _Acquire:
        async def __aenter__(self):
            return conn

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr("db.queries.get_intern", AsyncMock(return_value={"user_uuid": "u-1"}))
    monkeypatch.setattr("db.connection.get_pool", AsyncMock(return_value=SimpleNamespace(acquire=_Acquire)))
    return await slot._get_user_stage(42)


async def test_slot_stage_is_none_for_reformer(monkeypatch):
    assert await _slot_stage(monkeypatch, degree=REFORMER) is None
    assert await _slot_stage(monkeypatch, lms_degree=REFORMER) is None   # before the night run


async def test_slot_stage_kept_for_student_and_unknown(monkeypatch):
    assert await _slot_stage(monkeypatch, degree=STUDENT) == 5
    assert await _slot_stage(monkeypatch) == 5


_COUNTED = {"status": "calculated", "stage": 3, "assigned_stage": 3, "self_assessment_stage": 2}


def test_counted_higher_stage_is_named_with_its_source():
    from handlers.diagnose import SELF_ASSESSMENT_NOTE, _format_result

    text = _format_result({"stage": 2, "bottleneck_slot": "cp.rhy", "stage5_candidate": False}, None,
                          level_card=_CARD, counted=_COUNTED)

    assert "Самооценка по диагностике: 2 «Практикующий»" in text
    assert ("Засчитана ступень: <b>3 «Систематический»</b>\nПо расчёту платформы у вас уже ступень "
            "3 «Систематический» — она выше самооценки, поэтому засчитана большая.") in text
    assert "Ваша ступень:" not in text
    assert SELF_ASSESSMENT_NOTE not in text                      # «возьмём большее» already happened


def test_counted_by_mentor_and_lms_transfer_name_who_assigned():
    from handlers.diagnose import _format_result

    profile = {"stage": 2, "bottleneck_slot": None, "stage5_candidate": False}
    mentor = _format_result(profile, None, counted={**_COUNTED, "status": "mentor"})
    lms = _format_result(profile, None, counted={**_COUNTED, "status": "lms_transfer"})

    assert "Наставник присвоил вам ступень 3 «Систематический» — она выше самооценки" in mentor
    assert "Ваша ступень 3 «Систематический» перенесена с прежней платформы" in lms


def test_counted_stage5_drops_the_stage5_hint():
    from handlers.diagnose import STAGE5_HINT, _format_result

    profile = {"stage": 4, "bottleneck_slot": None, "stage5_candidate": True}
    assert STAGE5_HINT in _format_result(profile, None)
    assert STAGE5_HINT not in _format_result(profile, None, counted={**_COUNTED, "stage": 5})


@pytest.mark.parametrize("answer, expected", [
    ({"status": "calculated", "stage": 3}, 3),
    ({"status": "mentor", "stage": 4}, 4),
    ({"status": "calculated", "stage": 2}, None),        # equal to the self-assessment
    ({"status": "self_assessment", "stage": 2}, None),   # the platform counts the self-assessment
    ({"status": "unknown", "stage": None}, None),
    (None, None),                                         # platform unavailable
])
def test_counted_higher_only_when_the_platform_counts_more(answer, expected):
    from unittest.mock import AsyncMock, patch
    from handlers.diagnose import _counted_higher

    with patch("core.learner_stage.load_platform_stage", AsyncMock(return_value=answer)):
        result = asyncio.run(_counted_higher(1, 2))
    assert (result or {}).get("stage") == expected


def test_stage5_hint_does_not_promise_assignment_by_activity():
    """Stage 5 is never assigned automatically by activity (pilot 17.12.2026, PD.FORM.089 §5.1)."""
    from handlers.diagnose import STAGE5_HINT

    assert "наставником" in STAGE5_HINT
    assert "данным вашей активности" not in STAGE5_HINT


def _card_of_stage_4():
    """A card of the counted stage 4 with its own checklist, and the stage 5 as the next one."""
    return {
        **_CARD,
        "card": {
            **_CARD["card"],
            "stage": 4,
            "name": "Дисциплинированный",
            "checklist": [
                {
                    "id": "LR.L4.REQ.01",
                    "name": "Человеку нравится то, чем он занимается",
                    "evidence": "характеристика увлечённости — в <текстах>, ответах Диагносту или на защите",
                },
                {"name": "Карта заинтересованных лиц", "evidence": "Сверено ожидание участника <проекта>"},
            ],
        },
        "next": {
            "stage": 5,
            "name": "Проактивный",
            "required": [
                {"stage": 4, "name": "План по всем делам актуален"},
                {"stage": 5, "name": "Составная проверка ступени 5"},
            ],
            "checklist": [{"name": "Архитектура своей ИИ-среды", "evidence": "Описана <среда>"}],
        },
    }


def test_learner_card_shows_the_checklist_of_the_counted_stage_for_self_check():
    """Pilot 19.12.2026: the recommendations of the person's own stage, with the note that the platform
    does not verify them; nothing about the next stage is shown."""
    from handlers.diagnose import SELF_CHECK_NOTE, _format_result

    text = _format_result(
        {"stage": 4, "bottleneck_slot": "cp.rhy", "stage5_candidate": False},
        None,
        level_card=_card_of_stage_4(),
    )

    assert (
        "Рекомендации для вашей ступени 4 «Дисциплинированный». " + SELF_CHECK_NOTE + "\n"
        "• Человеку нравится то, чем он занимается. На что посмотреть: "
        "характеристика увлечённости — в &lt;текстах&gt;, ответах Диагносту или на защите\n"
        "• Карта заинтересованных лиц. На что посмотреть: Сверено ожидание участника &lt;проекта&gt;"
    ) in text
    # Nothing about the next stage is shown: neither its required items nor its tips (pilot 19.12.2026).
    assert "Чтобы перейти" not in text and "Пункты карты перехода" not in text
    assert "Составная проверка ступени 5" not in text and "План по всем делам актуален" not in text
    assert "Архитектура своей ИИ-среды" not in text
    assert "Подсказки для самооценки:" not in text


def test_learner_card_heading_names_the_counted_stage_not_the_self_assessment():
    """The platform counts stage 4 above the self-assessment 3: the card is for 4 and the heading says 4."""
    from handlers.diagnose import SELF_CHECK_NOTE, _format_result

    text = _format_result(
        {"stage": 3, "bottleneck_slot": "cp.rhy", "stage5_candidate": False},
        None,
        level_card=_card_of_stage_4(),
        counted={"status": "calculated", "stage": 4},
    )

    assert "Засчитана ступень: <b>4 «Дисциплинированный»</b>" in text
    assert "Рекомендации для вашей ступени 4 «Дисциплинированный». " + SELF_CHECK_NOTE in text
    assert "Рекомендации для вашей ступени 3" not in text


def test_learner_card_heading_drops_an_unusable_stage_or_name_without_failing():
    """A stage that is not a plain integer, or a name that is not a string, only shortens the heading."""
    from handlers.diagnose import SELF_CHECK_NOTE, _format_result

    for bad in ({"stage": [1]}, {"stage": {"a": 1}}, {"stage": True, "name": 7}, {"stage": 2.0}, {"name": 7}):
        card = _card_of_stage_4()
        for key in ("stage", "name"):
            card["card"].pop(key, None)
        card["card"].update(bad)
        text = _format_result({"stage": 4, "bottleneck_slot": "cp.rhy", "stage5_candidate": False}, None,
                              level_card=card)
        assert "Рекомендации для вашей ступени. " + SELF_CHECK_NOTE + "\n• Человеку нравится" in text, bad


def test_learner_card_with_an_empty_checklist_has_no_recommendations_block():
    """Stage 1 has no recommendations in the programme: the service sends an empty list."""
    from handlers.diagnose import _format_result

    card = {**_CARD, "card": {**_CARD["card"], "stage": 1, "name": "Начинающий", "checklist": []}}
    text = _format_result({"stage": 1, "bottleneck_slot": "cp.rhy", "stage5_candidate": False}, None,
                          level_card=card)
    assert "Рекомендации для вашей ступени" not in text
    assert "Кто на этой ступени:" in text


def test_learner_card_skips_malformed_checklist_items_and_keeps_the_screen():
    """A broken item (not a dict, no evidence, a number as the name) is skipped; the good one is shown;
    a card without a name takes the stage name from the common dictionary."""
    from handlers.diagnose import _format_result

    card = _card_of_stage_4()
    del card["card"]["name"]
    card["card"]["checklist"] = [
        None,
        "plain string",
        {"name": "Без пояснения"},
        {"name": 5, "evidence": "число вместо названия"},
        {"name": "Рабочий пункт", "evidence": "что-то видно"},
    ]
    text = _format_result({"stage": 4, "bottleneck_slot": "cp.rhy", "stage5_candidate": False}, None,
                          level_card=card)

    assert "Рекомендации для вашей ступени 4 «Дисциплинированный». " in text   # name from STAGE_NAMES
    assert "• Рабочий пункт. На что посмотреть: что-то видно" in text
    assert "Без пояснения" not in text and "число вместо названия" not in text and "plain string" not in text


def test_learner_card_without_next_stage_still_shows_the_own_checklist():
    """Stage 5 has no next stage in the service answer: the own recommendations are shown all the same."""
    from handlers.diagnose import _format_result

    card = _card_of_stage_4()
    card["card"] = {**card["card"], "stage": 5, "name": "Проактивный"}
    card["next"] = None
    text = _format_result(
        {"stage": 5, "bottleneck_slot": "cp.rhy", "stage5_candidate": False}, None, level_card=card,
    )

    assert "Рекомендации для вашей ступени 5 «Проактивный». " in text
    assert "Чтобы перейти" not in text and "Пункты карты перехода" not in text


def test_learner_card_ignores_the_next_stage_in_any_shape_of_the_service_answer():
    """The next stage is not shown, whatever the service sends (pilot 19.12.2026): a newer answer with
    a checklist, an older answer without it, and a broken `next` all give the same text."""
    from handlers.diagnose import _format_result

    stage = {"stage": 2, "bottleneck_slot": "cp.rhy", "stage5_candidate": False}
    without_next = _format_result(stage, None, level_card={**_CARD, "next": None})
    older = {key: value for key, value in _CARD["next"].items() if key != "checklist"}
    older["required"] = [{"stage": 3, "name": "Вопрос из прежней карты"}]

    for next_part in (_CARD["next"], older, {"stage": 3}, "broken"):
        text = _format_result(stage, None, level_card={**_CARD, "next": next_part})
        assert text == without_next
    assert "Систематический" not in without_next


def test_learner_card_without_a_checklist_has_no_recommendations_block():
    from handlers.diagnose import _format_result

    text = _format_result({"stage": 2, "bottleneck_slot": "cp.rhy", "stage5_candidate": False}, None,
                          level_card=_CARD)
    assert "Подсказки для самооценки:" not in text
    assert "Рекомендации для вашей ступени" not in text


def test_learner_card_ignores_an_own_checklist_that_is_not_a_list():
    """A checklist that is not a list (an older service, `null`) must not break the screen."""
    from handlers.diagnose import _format_result

    card = {**_CARD, "card": {**_CARD["card"], "checklist": None}}
    text = _format_result({"stage": 2, "bottleneck_slot": "cp.rhy", "stage5_candidate": False}, None,
                          level_card=card)
    assert "Рекомендации для вашей ступени" not in text
    assert "Кто на этой ступени:" in text
