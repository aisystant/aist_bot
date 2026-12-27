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
    assert "Узкое место" in text and "Ваши ответы по темам" in text   # the rest of the diagnostic stays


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


async def _cp_profile_with_platform(monkeypatch, platform, degree, cp_stage=2, scores=None) -> str:
    from clients.gateway_mcp import gateway_mcp
    from states.utilities.progress import ProgressState

    monkeypatch.setattr(gateway_mcp, "get_my_stage", AsyncMock(return_value=platform))
    cp = {"stage": cp_stage, "bottleneck_slot": "cp.wld", "recommended_stream": f"S{cp_stage}",
          "cp_scores": scores or {"cp.wld": 2}}
    state = ProgressState.__new__(ProgressState)
    state._show_section = AsyncMock()
    await state._show_cp_profile({"chat_id": 42}, {"cp_profile": cp, "degree": degree}, "ru")
    return state._show_section.await_args.args[1]


async def test_cp_profile_counts_the_higher_assigned_stage(monkeypatch):
    fifth = {"status": "calculated", "stage": 5, "as_of": "2026-10-30T01:35:13Z"}

    qualified = await _cp_profile_with_platform(monkeypatch, fifth, REFORMER)
    assert "🎯 Роль Ученика: <b>Проактивный (5/5) — присвоена расчётом 30.10.2026</b>" in qualified
    assert "По самооценке ступень 2 — Практикующий; засчитана большая." in qualified
    assert "⚡ Узкое место по самооценке: <b>мировоззрение и системный взгляд</b>" in qualified
    assert "S1" not in qualified and "Рекомендуется также пройти" not in qualified

    third = {"status": "mentor", "stage": 3, "as_of": "2026-10-30T01:35:13Z"}
    learner = await _cp_profile_with_platform(monkeypatch, third, STUDENT)
    assert "🎯 Ступень: <b>Систематический (3/5)" in learner
    assert "Этап программы: <b>S2 «Агентность»" in learner


async def test_cp_profile_keeps_the_self_assessment_when_nothing_higher_is_assigned(monkeypatch):
    lower = {"status": "calculated", "stage": 1, "as_of": "2026-10-30T01:35:13Z"}
    same = {"status": "self_assessment", "stage": 4, "as_of": "2026-10-30T01:35:13Z"}
    equal = {**lower, "stage": 2}
    for platform in (lower, equal, same, None):
        text = await _cp_profile_with_platform(monkeypatch, platform, STUDENT)
        assert "🎯 Ступень: <b>2 — Практикующий</b>" in text
        assert "засчитана" not in text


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


# All fives with the attitude answer at 5: the stage-5 sign (LR.L5.REQ.07, WP-602 И-65).
_FIVES = {**{s: 5 for s in ("cp.rhy", "cp.wld", "cp.skl", "cp.int", "cp.agt")}, "cp.att": 5}


async def test_cp_profile_explains_why_all_fives_give_stage_4(monkeypatch):
    fifth = {"status": "calculated", "stage": 5, "as_of": "2026-10-30T01:35:13Z"}
    fourth = {"status": "calculated", "stage": 4, "as_of": "2026-10-30T01:35:13Z"}
    cap = "Диагност может поставить максимум 4."

    higher = await _cp_profile_with_platform(monkeypatch, fifth, REFORMER, cp_stage=4, scores=_FIVES)
    assert f"По самооценке ступень 4 — Дисциплинированный. {cap} Засчитана большая." in higher
    learner = await _cp_profile_with_platform(monkeypatch, fourth, STUDENT, cp_stage=4, scores=_FIVES)
    assert f"{cap} Пятую ступень присваивает наставник." in learner
    assert "присваивает наставник" not in higher   # next to a fifth stage assigned earlier by the calculation

    fours = dict.fromkeys(_FIVES, 4)
    for platform in (fifth, fourth):
        assert cap not in await _cp_profile_with_platform(monkeypatch, platform, STUDENT, cp_stage=4, scores=fours)


async def test_cp_profile_names_every_answer_without_codes(monkeypatch):
    fourth = {"status": "calculated", "stage": 4, "as_of": "2026-10-30T01:35:13Z"}

    text = await _cp_profile_with_platform(monkeypatch, fourth, STUDENT, cp_stage=4, scores={**_FIVES, "cp.iwe": 5})

    assert "• Отношение к своему делу: ●●●●● 5" in text
    assert "cp." not in text


def test_learner_role_has_no_gaps():
    from db.queries.cp_assessment import learner_role_has_no_gaps

    assert learner_role_has_no_gaps(5, None) and learner_role_has_no_gaps(4, _FIVES)
    assert not learner_role_has_no_gaps(4, None)
    assert not learner_role_has_no_gaps(4, {**_FIVES, "cp.agt": 4})
    assert not learner_role_has_no_gaps(4, {**_FIVES, "cp.att": 3})
    assert not learner_role_has_no_gaps(4, {**_FIVES, "cp.att": None})
    assert not learner_role_has_no_gaps(4, {k: v for k, v in _FIVES.items() if k != "cp.att"})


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
